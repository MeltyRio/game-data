"""Generate the optional 3D catalogue inside the existing game-data build."""
from collections.abc import Collection, Iterator, Mapping
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from math import ceil
import multiprocessing
from multiprocessing.sharedctypes import Synchronized
import os
import json
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING
from time import perf_counter
from rich.progress import Progress, TimeElapsedColumn, TaskProgressColumn, TextColumn
from ..console import console, COLUMNS
from .converter.animation_cache import AnimationCache
from .converter.texture_cache import TextureCache
from xml.etree import ElementTree as ET

from ..model_associations import discover_associations, write_association_report
from ..model_catalogue import compact_animations
from ..model_paths import asset_digest, is_asset_path, model_path
from .converter import ConversionError
from .converter.export import AssetBundle, convert_native
from .converter.native import NativeInputError, load_model, read_model_mesh_names
from .selection import SelectionError, index_event_files, resolve_outfit_eye_owner, select_native_view
from .interactions import InteractionError, prepare_interactions, resolve_eye_meshes
from .native_emitter import load_native_emitter
from .princess_reward import RewardSourceError, attach_princess_rewards
from .additional import prepare_additional_actor, attach_additional_actor, native_root_ordinal
from .wardrobe import WardrobeError, interactive_wardrobe


if TYPE_CHECKING:
    from luna_kit.gameobjectdata import GameObjectData
    from luna_kit.model import RKModel
    from luna_kit.typings import DefaultGameCampaignType


def _render_override(campaign: DefaultGameCampaignType, category: str, identity: str, *,
                     fields: set[str] | None = None) -> bool:
    """Do not invent merge semantics for new visual campaign overrides."""
    data = campaign.get('game_object_data', {})
    if not isinstance(data, dict) or not isinstance(data.get(category, {}), dict):
        raise ValueError('Unsupported campaign game_object_data structure')
    override = data.get(category, {}).get(identity, {})
    if not isinstance(override, dict):
        raise ValueError('Unsupported campaign object override structure')
    all_visual_fields = fields is None
    fields = fields if fields is not None else {'Model', 'MediumLOD', 'Rig_MediumLOD', 'Animation', 'AnimationEventsXML',
              'Eyes', 'Sets', 'SubSets', 'Parts', 'ModelName', 'LinkedPart',
              'AdditionalObject', 'Conversation', 'IdleAnimation', 'AnimationIdle', 'Type',
              'AnimationWalk', 'AnimationRun', 'AnimationEditorIdle', 'Special_AI', 'UserVector'}
    def visit(value: object) -> bool:
        if isinstance(value, dict):
            return any(k in fields or (all_visual_fields and k.endswith('AnimationList')) or visit(v) for k,v in value.items())
        if isinstance(value, list):
            return any(visit(v) for v in value)
        return False
    return visit(override)


def _publish_local(stage: Path, dist: Path, catalogue: dict, staged_assets: set[str]) -> None:
    """Publish this namespace: models may be replaced before the catalogue."""
    owned = dist/'models/3d'
    if not owned.resolve().is_relative_to(dist.resolve()):
        raise ValueError('3D output leaves dist')
    owned.mkdir(parents=True, exist_ok=True)
    fixed_models = {row['path'] for identity, row in catalogue['models'].items()
                    if row['path'] == model_path(identity)}
    for key in sorted(staged_assets):
        if asset_digest(key) is None and key not in fixed_models:
            raise ValueError('Invalid staged GLB path')
        destination = dist/key
        if not destination.resolve().is_relative_to(owned.resolve()):
            raise ValueError('3D asset leaves its namespace')
        destination.parent.mkdir(parents=True, exist_ok=True)
        if key in fixed_models or not destination.exists():
            (stage/key).replace(destination)
    catalogue_path = dist/'models_3d.json'
    if catalogue_path.exists() and not catalogue_path.resolve().is_relative_to(dist.resolve()):
        raise ValueError('3D catalogue leaves dist')
    # Individual fixed models may already have changed if a later write fails.
    # No cross-file transaction or automatic restoration is promised.
    (stage/'models_3d.json').write_text(json.dumps(catalogue, ensure_ascii=False,
        allow_nan=False, separators=(',', ':')) + '\n', encoding='utf-8')
    (stage/'models_3d.json').replace(catalogue_path)


def generate_models(native_objects: GameObjectData, extracted_dir: str | Path, dist_dir: str | Path,
                    report_path: str | Path, *, campaign: DefaultGameCampaignType,
                    public_identities: Collection[str] | None = None,
                    outfit_owners: Mapping[str, str] | None = None,
                    display_profile: str = 'ponybook-preferred',
                    animation_cache: AnimationCache | None = None,
                    cache_dir: str | Path | None = None, texture_cache_bytes: int = 512 * 1024**2,
                    workers: int | None = 1) -> dict:
    """Discover and convert supported objects; all other objects get diagnostics.

    Normal callers pass Transformer inputs and public GameData IDs. There is no
    manual RK/ANIM list, downloader, archive reader, upload or event executor.
    """
    if workers is not None and workers < 1:
        raise ValueError('Model worker count must be positive')
    if not isinstance(campaign, dict):
        raise ValueError('The current parsed defaultGameCampaign is required')
    folder, dist, report_path = Path(extracted_dir), Path(dist_dir), Path(report_path)
    if report_path.resolve().is_relative_to(dist.resolve()):
        raise ValueError('Private 3D report must stay outside public dist')
    cache_dir = Path(cache_dir) if cache_dir is not None else report_path.parent/'model-cache'
    if cache_dir.resolve().is_relative_to(dist.resolve()):
        raise ValueError('Model cache must stay outside public dist')
    animation_cache = animation_cache or AnimationCache(cache_dir/'animations')
    if animation_cache.directory.resolve().is_relative_to(dist.resolve()):
        raise ValueError('Animation cache must stay outside public dist')
    texture_cache = TextureCache(cache_dir/'textures', max_bytes=texture_cache_bytes, fixed_sources=True)
    started = perf_counter()
    with console.status('Discovering native 3D associations...'):
        report = discover_associations(native_objects, folder, outfit_owners=outfit_owners)
    discovery_seconds = perf_counter() - started
    report['purpose'] = 'native-association-and-generation'
    report['summary']['discovery_blockers'] = report['summary'].pop('blockers')
    report['conversion_enabled'] = True
    report['campaign'] = {'render_overrides_reviewed': True,
                          'policy': 'unverified visual overrides exclude the affected object'}
    report['source_policy'] = 'Use the existing extractor output; no independent release inventory or downloader'
    report['generation'] = {'status': 'building', 'converted': 0, 'excluded': {},
                            'coverage': 'partial; only validated basic scenes'}
    models = {}
    eligible = len(report['identities']) if public_identities is None else len(public_identities)
    if public_identities is not None:
        for identity in sorted(set(public_identities) - report['identities'].keys()):
            report['generation']['excluded'][identity] = {
                'code': 'missing_native_identity',
                'reason': 'Public GameData identity is absent from the current native tables'}
    dist.mkdir(parents=True, exist_ok=True)
    # A sibling stage stays on the same filesystem but outside the upload tree.
    with tempfile.TemporaryDirectory(prefix='.models-3d-', dir=dist.parent) as temporary, Progress(
            *COLUMNS, TaskProgressColumn(), TimeElapsedColumn(),
            TextColumn('{task.fields[cache]}'), console=console) as progress:
        stage = Path(temporary)
        (stage/'models/3d').mkdir(parents=True)
        try:
            identities = [key for key in report['identities']
                          if public_identities is None or key in public_identities]
            inputs = _Inputs(native_objects, report, folder, stage, campaign, outfit_owners or {},
                             display_profile, index_event_files(folder))
            converter = _Converter(inputs, animation_cache, texture_cache)
            task = progress.add_task('Converting 3D', total=len(identities), cache='')
            for rows in _convert(converter, identities, workers):
                for identity, (model, error) in rows.items():
                    if error is not None:
                        report['generation']['excluded'][identity] = error
                    else:
                        models[identity] = model
                        report['generation']['converted'] += 1
                stats = animation_cache.stats
                hits = stats['memory_hits'] + stats['disk_hits'] + stats['remote_hits']
                progress.update(task, advance=len(rows), cache=f"clips: {stats['compiled']} compiled / {hits} reused")
            try:
                attach_princess_rewards(native_objects, models, folder, stage, stage)
            except RewardSourceError as error:
                report['generation']['princess_reward_unavailable'] = str(error)
                console.print('Princess reward unavailable:', str(error), markup=False)
            referenced = {p.relative_to(stage).as_posix() for p in (stage/'models/3d').rglob('*.glb')}
            report['generation']['cache'] = {
                'animations': dict(animation_cache.stats),
                'textures': {'hits': texture_cache.hits, 'misses': texture_cache.misses, 'writes': texture_cache.writes,
                             'invalid_entries': texture_cache.invalid_entries, 'io_errors': texture_cache.io_errors},
                'discovery_seconds': discovery_seconds, 'total_seconds': perf_counter() - started}
            if not models and eligible:
                raise ValueError('No verified basic 3D scenes; previous catalogue was not replaced')
            # Report unreferenced files without deleting them. Only current
            # references are uploaded; fixed model keys represent this version.
            report['generation']['unreferenced_local_assets'] = sorted(
                p.relative_to(dist).as_posix() for p in (dist/'models/3d').rglob('*.glb')
                if is_asset_path(p.relative_to(dist).as_posix()) and p.relative_to(dist).as_posix() not in referenced)
            report['generation']['asset_count'] = len(referenced)
            report['generation']['display_profiles'] = {}
            for row in report['identities'].values():
                if row.get('converted'):
                    profile = row['selection'].get('display', {}).get('selected', 'world-preview')
                    counts = report['generation']['display_profiles']
                    counts[profile] = counts.get(profile, 0) + 1
            report['generation']['status'] = 'validated-local-output'
            report['summary']['references_resolved'] = sum(row['references_resolved'] for row in report['identities'].values())
            report['summary']['converted'] = report['generation']['converted']
            report['summary']['conversion_exclusions'] = len(report['generation']['excluded'])
            # Diagnostics must be writable before switching the catalogue.
            write_association_report(native_objects, folder, report_path, public_dir=dist, report=report)
            # Animation indices follow the original identity order, independent of completion order.
            ordered = {key: models[key] for key in identities if key in models}
            # Keep the original field order for byte-stable manifest hashes.
            _publish_local(stage, dist, compact_animations({'schemaVersion': 1, 'models': ordered}), referenced)
        except BaseException:
            report['generation']['status'] = 'failed; catalogue not intentionally replaced'
            write_association_report(native_objects, folder, report_path, public_dir=dist, report=report)
            raise
    return report


class _ModelObjects(dict):
    """Keep the original parsed objects and eye schema, excluding Luna's unpicklable shop XML."""

    def __init__(self, objects: GameObjectData):
        super().__init__((name, objects.get(name, {})) for name in ('Pony', 'PonyPet', 'PonySet', 'PonyPart'))
        self.CATEGORY_DATA = getattr(objects, 'CATEGORY_DATA', {})


@dataclass
class _Inputs:
    native_objects: GameObjectData | _ModelObjects
    report: dict
    folder: Path
    stage: Path
    campaign: DefaultGameCampaignType
    outfit_owners: Mapping[str, str]
    display_profile: str
    event_files: dict[str, list[str]]


@dataclass
class _Converter:
    inputs: _Inputs
    animations: AnimationCache
    textures: TextureCache
    additional_cache: dict = field(default_factory=dict)
    emitter_cache: dict[str, tuple[dict, list[str]]] = field(default_factory=dict)
    written: set[str] = field(default_factory=set)
    model_updates: dict = field(default_factory=dict)
    last_name: str | None = None
    last_model: RKModel | None = None

    def prepare_model(self, name: str) -> RKModel:
        if self.last_name == name:
            return self.last_model
        model = load_model((self.inputs.folder/name).resolve())
        info = self.inputs.report['models'][name]
        info.update(meshes=[mesh.name for mesh in model.meshes],
                    materials=[material.name for material in model.materials])
        self.model_updates[name] = info
        self.last_name, self.last_model = name, model
        return model

    def stage_files(self, files: dict[str, bytes]) -> None:
        for key, data in files.items():
            if key in self.written:
                continue
            path = self.inputs.stage/key
            if not is_asset_path(key) or not path.resolve().is_relative_to(self.inputs.stage.resolve()):
                raise ValueError('Invalid generated asset path')
            path.parent.mkdir(parents=True, exist_ok=True)
            # Shared assets have content-addressed paths. Only the creator writes.
            # Nothing reads the stage until every writer has succeeded.
            try:
                stream = path.open('xb')
            except FileExistsError:
                if asset_digest(key) is None or not path.is_file():
                    raise
            else:
                with stream:
                    stream.write(data)
            self.written.add(key)

    def convert(self, identity: str) -> tuple[dict | None, dict | None]:
        report, folder = self.inputs.report, self.inputs.folder
        native_objects, campaign = self.inputs.native_objects, self.inputs.campaign
        display_profile = self.inputs.display_profile
        animation_cache, texture_cache = self.animations, self.textures
        association = report['identities'][identity]
        category = association['category']
        source_complete = False
        try:
            if category == 'PonySet' and not association['references_resolved'] and identity not in self.inputs.outfit_owners:
                _resolve_part_preview(association, report, folder)
            if not association['references_resolved']:
                raise SelectionError('unresolved_association', association.get('error', 'Native RK/ANIM/CSV references are unresolved'))
            if _render_override(campaign, category, identity):
                raise SelectionError('campaign_visual_override_unverified', 'Visual override merge rules require review')
            part_preview = 'preview_source' in association
            owner_id = identity
            if category == 'PonySet':
                owner_id = association['preview_source' if part_preview else 'owner']
            selection_category = 'Pony' if category == 'PonySet' else category
            if category == 'PonySet' and _render_override(campaign, selection_category, owner_id):
                raise SelectionError('campaign_visual_override_unverified', 'Owner visual override requires review')
            model_name = association['model']
            rk_model = self.prepare_model(model_name)
            if category == 'PonySet' and not part_preview:
                resolved_owner = resolve_outfit_eye_owner(identity, owner_id,
                    [oid for oid in association['owners'] if report['identities'][oid]['references_resolved']],
                    native_objects, report['models'][model_name]['meshes'])
                if resolved_owner != owner_id:
                    if _render_override(campaign, selection_category, resolved_owner):
                        raise SelectionError('campaign_visual_override_unverified', 'Render owner visual override requires review')
                    association.update(public_owner=owner_id, owner=resolved_owner,
                                       owner_source='native-model-eye-context')
                    owner_id = resolved_owner
            obj = native_objects[selection_category][owner_id]
            child = report['identities'][owner_id].get('additional_actor', {})
            child_model = None
            if child.get('references_resolved') and child['resource_stem'] not in self.additional_cache:
                child_model = self.prepare_model(child['model'])
            prepared_additional = prepare_additional_actor(obj, report['identities'][owner_id],
                report, folder, self.additional_cache, animation_cache=animation_cache, texture_cache=texture_cache,
                rk_model=child_model)
            selection = select_native_view(selection_category, obj, native_objects,
                model_stem=association['declaration']['model'],
                mesh_names=list(dict.fromkeys(report['models'][model_name]['meshes'])),
                clips=report['csv_libraries'][association['csv']['file']]['clips'],
                extracted_dir=folder, outfit_id=identity if category == 'PonySet' and not part_preview else None,
                csv_first_name=report['csv_libraries'][association['csv']['file']].get('first_declared_name'),
                csv_excluded_names=report['csv_libraries'][association['csv']['file']].get('excluded_clip_names'),
                display_profile=display_profile, event_files=self.inputs.event_files,
                **({'allow_additional_actor': True} if prepared_additional is not None else {}))
            wardrobe = selection['provenance'].get('wardrobe') or {}
            if any(_render_override(campaign, 'Pony', source, fields={'MediumLOD','Sets','SubSets'})
                   for source in wardrobe.get('shared_model', {}).get('sources', [])):
                raise SelectionError('campaign_visual_override_unverified', 'Shared model wardrobe registration requires review')
            part_ids = wardrobe.get('part_ids', [])
            if part_preview:
                part_ids = [*part_ids, *(part['id'] for part in association['parts'].values())]
            for dependency_category, dependency_ids in [('PonySet', wardrobe.get('set_ids', [])),
                                                         ('PonyPart', part_ids)]:
                if any(_render_override(campaign, dependency_category, dep) for dep in dependency_ids):
                    raise SelectionError('campaign_visual_override_unverified', 'Wardrobe dependency override requires review')
            wardrobe_profile = None
            if category == 'Pony' and wardrobe:
                try:
                    excluded = [] if association.get('display_scene') else wardrobe['alternative_only_sets']
                    wardrobe_profile = interactive_wardrobe(wardrobe, report['models'][model_name]['meshes'], excluded)
                    if excluded:
                        wardrobe['interactive_exclusions'] = {
                            sid: 'alternative actor context is not verified' for sid in excluded}
                except WardrobeError as error:
                    wardrobe['interactive_unavailable'] = str(error)
            base_selection = selection
            def resolve_emitter(attributes: dict[str, str], frame: int) -> dict:
                if set(attributes) != {'Particle'}:
                    raise ValueError('Unsupported native emitter attributes')
                name = attributes['Particle']
                if name not in self.emitter_cache:
                    profile, png, provenance = load_native_emitter(folder, name, texture_cache=texture_cache)
                    self.emitter_cache[name] = ({'profile': profile, 'png_bytes': png}, provenance)
                return {'frame': frame, 'type': 'Emitter', 'effect': name}
            try:
                selection = prepare_interactions(selection, selection_category, obj,
                    model_stem=Path(model_name).stem,
                    mesh_names=report['models'][model_name]['meshes'],
                    clips=report['csv_libraries'][association['csv']['file']]['clips'],
                    effect_resolver=resolve_emitter)
            except (InteractionError, UnicodeError, ET.ParseError) as error:
                # The already verified static scene and event-free actions
                # remain valid; never approve a failed optional controller.
                selection['provenance']['interactions'] = {
                    'diagnostics': [{'code': 'interaction-profile-unavailable', 'reason': str(error)}]}
            if part_preview:
                _check_part_preview(association, selection, report['models'][model_name]['meshes'])
            used_effects = {event['effect'] for rows in selection.get('animation_events', {}).values()
                            for event in rows if event['type'] == 'Emitter'}
            interaction_effects = {name: self.emitter_cache[name][0] for name in used_effects}
            if used_effects:
                selection['provenance']['interactions']['effects'] = {
                    name: self.emitter_cache[name][1] for name in used_effects}
            def convert_selected(selection: dict, effects: dict[str, dict]) -> AssetBundle:
                return convert_native(folder/model_name, folder/association['animation'],
                folder/association['csv']['file'], selection['clip_names'], identity=identity,
                model_filename=identity, animation_filenames=True,
                animation_cache=animation_cache, texture_cache=texture_cache,
                rk_model=rk_model, wardrobe=wardrobe_profile,
                visible_meshes=selection['visible_meshes'], rest_name=selection['rest_name'],
                rest_frame=selection.get('rest_frame'), event_path=selection['event_path'],
                events_absent=selection.get('events_absent', False),
                **({'additional_event_paths': selection['additional_event_paths']}
                   if selection.get('additional_event_paths') else {}),
                **({'user_vector': obj['UserVector']} if obj.get('UserVector') else {}),
                **({key: selection[key] for key in ('retained_meshes', 'interactions',
                    'model_interactions', 'animation_events', 'event_approvals')} if 'interactions' in selection else {}),
                **({'interaction_effects': effects} if effects else {}))
            try:
                bundle = convert_selected(selection, interaction_effects)
            except (NativeInputError, ConversionError) as error:
                if 'interactions' not in selection:
                    raise
                selection = base_selection
                selection['provenance']['interactions'] = {'diagnostics': [
                    {'code': 'interaction-assets-unavailable', 'reason': str(error)}]}
                bundle = convert_selected(selection, {})
            # Only source preparation/conversion errors are isolated.
            # Output writes below remain fatal.
            source_complete = True
            model_row = bundle.catalogue['models'][identity]
            motion_root = native_root_ordinal([bone.name for bone in rk_model.bones], obj.get('Model', {}).get('RootBone'))
            if motion_root is not None:
                model_row['motionRoot'] = motion_root
            if 'preferred_animations' in selection:
                available = {clip['id'] for clip in model_row['animations']}
                model_row['preferredAnimations'] = [name for name in selection['preferred_animations']
                    if name in available]
            bundle_files = dict(bundle.files)
            additional_provenance = None
            if prepared_additional is not None:
                child, additional_provenance = attach_additional_actor(obj, bundle, identity, prepared_additional)
                model_row = {**model_row, 'additionalActor': child}
                for key, data in prepared_additional[0].files.items():
                    if key in bundle_files and bundle_files[key] != data:
                        raise ValueError('Conflicting parent/child asset content')
                    bundle_files[key] = data
            self.stage_files(bundle_files)
            if additional_provenance is not None:
                association['additional_actor'] = {**report['identities'][owner_id]['additional_actor'],
                    'renderer_supported': True, 'converted': True,
                    'conversion_provenance': additional_provenance}
            association['converted'] = True
            association['conversion_provenance'] = bundle.provenance
            association['selection'] = selection['provenance']
            association['excluded_clips'] = [*selection['excluded_clips'],
                *(bundle.provenance or {}).get('animation_exclusions', [])]
            csv_diagnostics = report['csv_libraries'][association['csv']['file']].get('diagnostics', [])
            for excluded in association['excluded_clips']:
                invalid = [row for row in csv_diagnostics if row.get('name') == excluded['name']]
                if invalid:
                    excluded['reason'] = 'invalid_native_csv_clip'
                    excluded['csv_diagnostics'] = invalid
            association['blockers'] = []
            return model_row, None
        except (SelectionError, NativeInputError, ConversionError) as error:
            return None, {
                'code': getattr(error, 'code', type(error).__name__), 'reason': str(error)}
        except (ValueError, OSError) as error:
            if source_complete:
                raise
            return None, {
                'code': 'native_source_error', 'reason': f'{type(error).__name__}: {error}'}


_worker: _Converter


def _start_worker(inputs: _Inputs, animation_options: dict, texture_dir: Path, texture_bytes: int,
                  locks: list, shared_bytes: Synchronized) -> None:
    global _worker
    _worker = _Converter(inputs, AnimationCache(**animation_options, locks=locks),
                         TextureCache(texture_dir, texture_bytes, locks=locks, shared_bytes=shared_bytes,
                                      fixed_sources=True))


def _convert_batch(identities: list[str]) -> tuple:
    # Each worker retains its decoded inputs. Only metadata comes back through the pipe.
    rows = {key: _worker.convert(key) for key in identities}
    associations = {key: _worker.inputs.report['identities'][key] for key in identities}
    models, _worker.model_updates = _worker.model_updates, {}
    return (rows, associations, models,
            _worker.animations.take_updates(), _worker.textures.take_updates())


def _convert(converter: _Converter, identities: list[str],
             workers: int | None) -> Iterator[dict[str, tuple[dict | None, dict | None]]]:
    inputs = converter.inputs
    report = inputs.report
    animations, textures = converter.animations, converter.textures
    groups: dict[str, list[str]] = {}
    deferred = []
    for key in identities:
        row = report['identities'][key]
        # Standalone outfits can depend on mesh evidence from every pony.
        if not row['references_resolved']:
            deferred.append(key)
        else:
            groups.setdefault(row['model'], []).append(key)
    count = sum(map(len, groups.values()))
    if workers is None:
        workers = _automatic_workers(_memory_budget())
    workers = min(workers, count)
    if animations.client is not None and animations.worker_client_factory is None:
        workers = 1
    report['generation']['workers'] = max(1, workers)
    if workers < 2:
        for key in identities:
            yield {key: converter.convert(key)}
        return

    # Keep related outfits together unless one model would dominate a whole worker.
    size = ceil(count / workers)
    batches = [group[i:i + size] for group in groups.values() for i in range(0, len(group), size)]
    batches.sort(key=len, reverse=True)
    context = multiprocessing.get_context('spawn')
    locks = [context.Lock() for _ in range(workers)]
    worker_inputs = replace(inputs, native_objects=_ModelObjects(inputs.native_objects))
    pool = ProcessPoolExecutor(max_workers=workers, mp_context=context, initializer=_start_worker,
                               initargs=(worker_inputs, animations.worker_options(), textures.directory,
                                         textures.max_bytes, locks, context.Value('q', -1)))
    try:
        pending = {pool.submit(_convert_batch, batch) for batch in batches}
        for future in as_completed(pending):
            pending.remove(future)
            rows, associations, models, clips, images = future.result()
            report['identities'].update(associations)
            report['models'].update(models)
            animations.merge_updates(clips)
            textures.merge_updates(images)
            yield rows
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    for key in deferred:
        yield {key: converter.convert(key)}


def _memory_budget() -> int | None:
    try:
        physical = os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE')
    except (AttributeError, OSError, ValueError):
        return None
    limit = Path('/sys/fs/cgroup/memory.max')
    if limit.is_file():
        value = limit.read_text().strip()
        if value.isdecimal():
            return min(physical, int(value))
    return physical


def _automatic_workers(memory_bytes: int | None) -> int:
    if memory_bytes is None:
        return 1
    # Allow about 1 GiB per converter for decoded models, arrays and caches.
    # Leave half for the parent catalogue, the rest of the build and the OS.
    by_memory = max(1, (memory_bytes // 2) // 1024**3)
    return min(os.process_cpu_count() or 1, by_memory)


def _resolve_part_preview(association: dict, report: dict, folder: Path) -> None:
    """Find a native scene for explicit parts without inventing wardrobe ownership."""
    if association['owners'] or not association.get('parts'):
        return
    meshes = {part['mesh'] for part in association['parts'].values()}
    candidates = []
    for identity, row in report['identities'].items():
        if row['category'] != 'Pony':
            continue
        # Invalid dependencies cannot remove a matching scene from the
        # uniqueness check. Only known, nonmatching geometry excludes a Pony.
        if 'model' not in row:
            return
        name = row['model']
        model = report['models'].get(name)
        if model is None or 'error' in model:
            return
        if 'meshes' not in model:
            model['meshes'] = read_model_mesh_names(folder/name)
        if meshes <= set(model['meshes']):
            candidates.append(identity)
    if len(candidates) != 1:
        return
    source = report['identities'][candidates[0]]
    if not source['references_resolved'] or source.get('additional_actor'):
        return
    association.update(model=source['model'], animation=source['animation'],
                       csv=dict(source['csv']), declaration=dict(source['declaration']),
                       preview_source=candidates[0], preview_relation='standalone-parts-preview',
                       references_resolved=True)
    association.pop('error', None)


def _check_part_preview(association: dict, selection: dict, mesh_names: list[str]) -> None:
    parts = {part['mesh'] for part in association['parts'].values()}
    eyes = resolve_eye_meshes(selection, mesh_names)
    opened = {mesh_names[index] for index in eyes.get('Open', [])}
    all_eyes = {mesh_names[index] for indices in eyes.values() for index in indices}
    if parts & opened or set(selection['visible_meshes']) != parts | opened:
        raise SelectionError('incomplete_part_preview', 'Native scene is not exactly the declared parts and resolved Open eyes')
    if not set(selection.get('retained_meshes', selection['visible_meshes'])) <= parts | all_eyes:
        raise SelectionError('incomplete_part_preview', 'Native actions require meshes beyond the declared parts and eyes')
