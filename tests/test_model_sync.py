"""Offline unit tests of actual sync functions; no SDK, cloud or build calls."""
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
import hashlib
import io
import json
import math
import mimetypes
from pathlib import Path
import re
import struct
import tempfile
import threading
from types import SimpleNamespace
from typing import Literal
import unittest
from unittest.mock import Mock, patch

from rich.console import Console
from rich.progress import Progress as RichProgress

from bootstrap import ROOT
from game_data.console import track
from game_data.model_catalogue import animation_assets, animation_tables, check_event_binding, compact_animations, resolve_animation
from game_data.model_paths import asset_digest, asset_path, animation_path, is_asset_path, asset_path_matches, model_path, safe_asset_name


SOURCE = ROOT/'src/game_data/sync.py'


class ClientError(Exception):
    def __init__(self, code):
        self.response = {'Error': {'Code': code}}


class Progress:
    def __init__(self, *args, **kwargs):
        pass
    def __enter__(self):
        return self
    def __exit__(self, *args):
        pass
    def add_task(self, *args, **kwargs):
        return 1
    def advance(self, *args):
        pass


class MemoryClient:
    """Only the used S3 surface; deliberately no delete/download implementation."""
    def __init__(self):
        self.objects = {}
        self.calls = []
        self.fail_put = set()
        self.fail_copy = set()
        self.lock = threading.Lock()

    def head_object(self, Bucket, Key):
        with self.lock:
            self.calls.append(('head', Bucket, Key))
            if (Bucket, Key) not in self.objects:
                raise ClientError('404')
            return copy.deepcopy(self.objects[Bucket, Key])

    def put_object(self, Bucket, Key, Body, **kwargs):
        with self.lock:
            self.calls.append(('put', Bucket, Key))
            if Key in self.fail_put:
                raise RuntimeError('injected put failure: ' + Key)
            self.objects[Bucket, Key] = {'Body': Body, 'Metadata': kwargs.pop('Metadata', {}), **kwargs}

    def get_object(self, Bucket, Key):
        with self.lock:
            self.calls.append(('get', Bucket, Key))
            if (Bucket, Key) not in self.objects:
                raise ClientError('404')
            return {'Body': io.BytesIO(self.objects[Bucket, Key]['Body'])}

    def copy_object(self, Bucket, Key, CopySource, **kwargs):
        with self.lock:
            self.calls.append(('copy', Bucket, Key))
            if Key in self.fail_copy:
                raise RuntimeError('injected copy failure: ' + Key)
            body = self.objects[CopySource['Bucket'], CopySource['Key']]['Body']
            self.objects[Bucket, Key] = {'Body': body, **kwargs}


def load_sync(client):
    source = ast.parse(SOURCE.read_text())
    names = {'upload_file', 'upload_single_file', 'prepare_model_upload', 'upload_model_asset', 'sync'}
    functions = [item for item in source.body if isinstance(item, ast.FunctionDef) and item.name in names]
    assert len(functions) == len(names)
    context = {'animation_tables': animation_tables, 'check_event_binding': check_event_binding,
        'resolve_animation': resolve_animation, 'safe_asset_name': safe_asset_name, 'is_asset_path': is_asset_path, 'model_path': model_path, 'asset_path_matches': asset_path_matches, 'hashlib': hashlib, 'json': json, 'math': math, 'mimetypes': mimetypes,
        'Path': Path, 're': re, 'Literal': Literal, 'ThreadPoolExecutor': ThreadPoolExecutor,
        'as_completed': as_completed, 'Progress': Progress, 'track': track, 'MAX_WORKERS': 3,
        'HEADERS_TO_CHECK': ['CacheControl', 'ContentType'], 'COLUMNS': [],
        'botocore': SimpleNamespace(exceptions=SimpleNamespace(ClientError=ClientError)),
        'console': Mock(), 'DEFAULT_BUCKET': 'must-not-be-used',
        'get_s3_client': Mock(return_value=client), 'generate_diff': Mock(),
        'json_dumps_compact': lambda value: json.dumps(value, separators=(',', ':'), ensure_ascii=False),
        'get_image_metadata': Mock(side_effect=AssertionError('image handling is outside this test'))}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(SOURCE), 'exec'), context)
    return context


def glb(label):
    document = json.dumps({'asset': {'version': '2.0', 'generator': label}}).encode()
    document += b' ' * (-len(document) % 4)
    return struct.pack('<III', 0x46546C67, 2, 20+len(document)) + struct.pack('<II', len(document), 0x4E4F534A) + document


class ModelSync(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dist = Path(self.temp.name)/'dist'
        self.dist.mkdir()
        self.client = MemoryClient()
        self.code = load_sync(self.client)
        self.bucket = 'test-isolated-bucket'
        self.rig = '1'*64
        self.model = self.write_asset(glb('self-authored model'))
        self.animation = self.write_asset(glb('self-authored animation'))
        self.animation.update(id='idle', name='Idle', duration=1)
        self.model['animations'] = [self.animation]
        self.catalogue = {'schemaVersion': 1, 'models': {'Pony_Test': self.model}}
        self.save_catalogue()
        (self.dist/'game_objects.json').write_text('{ "example": true }')
        self.client.objects[self.bucket, 'manifest.json'] = {'Body': b'old manifest', 'Metadata': {}}

    def test_animation_namespace_preserves_generic_asset_paths(self):
        digest = 'a' * 64
        self.assertEqual(asset_path(digest), f'models/3d/{digest}.glb')
        self.assertEqual(asset_path(digest, 'Pony_Test'), f'models/3d/{digest}/Pony_Test.glb')
        path = animation_path(digest, 'idle')
        self.assertEqual(path, f'models/3d/anim/{digest}/idle.glb')
        self.assertTrue(is_asset_path(path))
        self.assertEqual(asset_digest(path), digest)
        self.assertTrue(asset_path_matches(path, digest, 'idle'))
        self.assertFalse(asset_path_matches(path, digest, 'idle', fixed_model=True))
        self.assertFalse(asset_path_matches(path, digest, 'other'))
        self.assertFalse(asset_path_matches(path, 'b' * 64, 'idle'))
        for invalid in [f'models/3d/anim/{digest}.glb', f'models/3d/anim/{digest}/../idle.glb',
                        f'models/3d/anim/{digest}/idle%2F.glb']:
            with self.subTest(path=invalid):
                self.assertFalse(is_asset_path(invalid))
                self.assertIsNone(asset_digest(invalid))

    def test_schema_three_native_interaction_closure(self):
        self.catalogue['schemaVersion'] = 3
        self.model['interactions'] = {'version': 1, 'clickAnimations': ['idle'], 'dizzyAnimation': 'idle', 'label': 'Idle'}
        self.save_catalogue()
        self.code['prepare_model_upload'](self.dist)
        for profile in [{'version': 1, 'clickAnimations': ['missing']},
                        {'version': 1, 'clickAnimations': ['idle', 'idle']},
                        {'version': True, 'clickAnimations': []},
                        {'version': 1, 'clickAnimations': [], 'dizzyAnimation': 'missing'},
                        {'version': 2, 'clickAnimations': []}]:
            self.model['interactions'] = profile; self.save_catalogue()
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                self.code['prepare_model_upload'](self.dist)
        self.model['interactions'] = {'version': 1, 'clickAnimations': []}
        self.catalogue['schemaVersion'] = 2; self.save_catalogue()
        with self.assertRaises(ValueError): self.code['prepare_model_upload'](self.dist)

    def test_compact_animation_table_preserves_model_events_and_child_order(self):
        child = self.add_additional_actor()
        original = copy.deepcopy(self.catalogue)
        binding = {'version': 2, 'label': 'Idle', 'events': [
            {'type': 'EyeSet', 'frame': 0, 'state': 'Open', 'enableBlink': True, 'label': 'Open'}],
            'visibility': [{'meshName': 'umbrella', 'times': [0, .5], 'values': [False, True], 'label': 'Umbrella'}]}
        self.catalogue['models']['Pony_Other'] = copy.deepcopy(self.model)
        self.catalogue['models']['Pony_Other']['animations'][0]['eventBinding'] = binding
        self.catalogue = compact_animations(self.catalogue)
        table = animation_assets(self.catalogue)
        self.assertEqual(len(table), 3)
        self.model = self.catalogue['models']['Pony_Test']
        self.assertNotIn('eventBinding', table[0])
        self.assertEqual(table[2]['eventBinding'], binding)
        self.assertEqual(self.model['animations'], [0])
        self.assertEqual(self.model['additionalActor']['model']['animations'], [1])
        self.assertEqual(self.catalogue['models']['Pony_Other']['animations'],
                         [2])
        self.assertEqual(resolve_animation(0, table), original['models']['Pony_Test']['animations'][0])
        self.assertNotIn('eventBinding', resolve_animation(0, table))
        self.save_catalogue(); self.run_sync()
        writes = self.writes()
        for ref in table:
            self.assertEqual(writes.count(ref['path']), 1)
            self.assertLess(writes.index(ref['path']), writes.index('models_3d.json'))

    def test_different_mesh_targets_share_clip_events_and_visibility_samples(self):
        events = [{'type': 'EyeSet', 'frame': 0, 'state': 'Open', 'enableBlink': True}]
        curve = {'times': [0, .5], 'values': [False, True]}
        for name in ['Apple', 'Pear']:
            model = copy.deepcopy(self.model)
            model['animations'][0]['eventBinding'] = {
                'version': 2, 'events': events, 'visibility': [{'meshName': name, **curve}]}
            self.catalogue['models'][name] = model
        wire = compact_animations(self.catalogue)
        self.assertEqual(wire['schemaVersion'], 5)
        self.assertEqual(wire['animationAssets'], [self.animation])
        self.assertEqual(wire['animationEvents'], [{'version': 2, 'events': events}])
        self.assertEqual(wire['visibilityCurves'], [curve])
        table = animation_assets(json.loads(json.dumps(wire)))
        for name, model in self.catalogue['models'].items():
            index, = wire['models'][name]['animations']
            self.assertEqual(resolve_animation(index, table), model['animations'][0])

        self.catalogue = wire
        self.save_catalogue()
        matches = Mock(wraps=asset_path_matches)
        with patch.dict(self.code, asset_path_matches=matches):
            _, assets = self.code['prepare_model_upload'](self.dist)
        self.assertIn(self.animation['path'], assets)
        self.assertEqual(sum(call.args[0] == self.animation['path'] for call in matches.call_args_list), 1)

    def test_preflight_validates_shared_and_inline_events_and_curves(self):
        events = [{'type': 'EyeSet', 'frame': 0, 'state': 'Open', 'enableBlink': True}]
        curve = {'meshName': 'wings', 'times': [0, .5], 'values': [False, True]}
        self.animation['eventBinding'] = {'version': 2, 'events': events, 'visibility': [curve]}
        inline = {'schemaVersion': 4, 'models': self.catalogue['models']}
        shared = {'schemaVersion': 4, 'models': {'Pony_Test': {**self.model, 'animations': [0]}},
                  'animationAssets': [self.animation]}
        compact = compact_animations(inline)
        for wire in (inline, shared, compact):
            self.catalogue = wire
            self.save_catalogue()
            self.code['prepare_model_upload'](self.dist)
            event = compact['animationEvents'][0]['events'][0] if wire is compact else events[0]
            samples = compact['visibilityCurves'][0] if wire is compact else curve
            for entry, bad in ((event, {'frame': -1}), (samples, {'times': [0, 0]})):
                with self.subTest(version=wire['schemaVersion'], bad=bad), patch.dict(entry, bad):
                    self.save_catalogue()
                    with self.assertRaisesRegex(ValueError, 'native event frame|visibility curve'):
                        self.run_sync()
        self.assertEqual(self.client.calls, [])

    def test_preflight_ignores_unused_clips_and_samples(self):
        omitted = self.write_asset(glb('unused clip'))
        self.catalogue = compact_animations(self.catalogue)
        self.catalogue['animationAssets'].append({**self.animation, **omitted})
        self.catalogue['animationBindings'].append([1])
        self.catalogue['visibilityCurves'].append({'times': [], 'values': []})
        (self.dist/omitted['path']).unlink()
        self.save_catalogue()
        self.assertNotIn(omitted['path'], self.run_sync())

    def test_invalid_shared_visibility_index_fails_before_upload(self):
        self.animation['eventBinding'] = {'version': 2, 'events': [], 'visibility': [
            {'meshName': 'prop', 'times': [0], 'values': [False]}]}
        self.catalogue = compact_animations(self.catalogue)
        self.catalogue['visibilityCurves'] = []
        self.save_catalogue()
        with self.assertRaises(ValueError):
            self.run_sync()
        self.assertEqual(self.client.calls, [])

    def test_reward_shares_a_rig_independent_asset_between_actors(self):
        reward = self.write_asset(glb('shared reward textures'))
        reward.pop('rigKey')
        reward.update(animation='idle', frame=90, modelScale=1.5)
        self.model['princessReward'] = reward
        self.catalogue['models']['Pony_Other'] = copy.deepcopy(self.model)
        self.catalogue = compact_animations(self.catalogue)
        self.save_catalogue()
        self.run_sync()
        self.assertEqual(self.writes().count(reward['path']), 1)
        self.assertLess(self.writes().index(reward['path']), self.writes().index('models_3d.json'))
        binding = self.catalogue['models']['Pony_Test']['princessReward']
        for field, invalid in [('animation', 'missing'), ('frame', 2**53)]:
            with self.subTest(field=field), patch.dict(binding, {field: invalid}):
                self.save_catalogue()
                with self.assertRaisesRegex(ValueError, 'reward binding'):
                    self.code['prepare_model_upload'](self.dist)

    def test_shared_animation_keeps_per_actor_constraints(self):
        self.add_additional_actor()
        self.catalogue = compact_animations(self.catalogue)
        parent = self.catalogue['models']['Pony_Test']
        child = parent['additionalActor']['model']
        child['animations'] = parent['animations'].copy()
        self.save_catalogue()
        with self.assertRaisesRegex(ValueError, 'incompatible 3D animation'):
            self.code['prepare_model_upload'](self.dist)
        child['rigKey'] = parent['rigKey']
        self.save_catalogue()
        self.code['prepare_model_upload'](self.dist)
        self.catalogue['animationAssets'][0]['duration'] = 0
        self.save_catalogue()
        with self.assertRaisesRegex(ValueError, 'incompatible 3D animation'):
            self.code['prepare_model_upload'](self.dist)

    def test_invalid_compact_animation_references_do_not_upload(self):
        self.catalogue = compact_animations(self.catalogue)
        self.model = self.catalogue['models']['Pony_Test']
        for bad in [True, -1, 1, {'asset': 0}, {'asset': 0, 'eventBinding': {}, 'unexpected': 1}]:
            self.model['animations'] = [bad]
            self.save_catalogue()
            with self.subTest(value=bad), self.assertRaises(ValueError):
                self.run_sync()
        self.model['animations'] = [0]
        self.catalogue['schemaVersion'] = 3
        self.save_catalogue()
        with self.assertRaises(ValueError): self.run_sync()
        self.assertEqual(self.client.calls, [])

    def write_asset(self, data):
        digest = hashlib.sha256(data).hexdigest()
        key = f'models/3d/{digest}.glb'
        path = self.dist/key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return {'path': key, 'sha256': digest, 'bytes': len(data), 'rigKey': self.rig}

    def save_catalogue(self):
        (self.dist/'models_3d.json').write_text(json.dumps(self.catalogue, indent=2))

    def run_sync(self):
        return self.code['sync'](self.dist, self.bucket)

    def writes(self):
        return [key for operation, bucket, key in self.client.calls if operation in {'put', 'copy'}]

    def assert_old_manifest(self):
        self.assertEqual(self.client.objects[self.bucket, 'manifest.json']['Body'], b'old manifest')

    def test_binary_catalogue_manifest_order_and_actual_bucket(self):
        paths = self.run_sync()
        self.assertEqual(paths, {self.model['path'], self.animation['path']})
        writes = self.writes()
        self.assertLess(writes.index(self.model['path']), writes.index('models_3d.json'))
        self.assertLess(writes.index(self.animation['path']), writes.index('models_3d.json'))
        self.assertLess(writes.index('models_3d.json'), writes.index('manifest.json'))
        self.assertEqual(writes[-1], 'manifest.json')
        self.assertTrue(all(bucket == self.bucket for _, bucket, _ in self.client.calls))
        remote_catalogue = self.client.objects[self.bucket, 'models_3d.json']['Body']
        manifest = json.loads(self.client.objects[self.bucket, 'manifest.json']['Body'])
        self.assertEqual(manifest['models_3d.json'], hashlib.sha256(remote_catalogue).hexdigest())
        self.assertEqual(set(manifest), {'game_objects.json', 'models_3d.json'})
        self.assertNotIn(b'\n', remote_catalogue)

    def test_model_upload_progress_counts_completed_assets(self):
        displays = []
        def progress(*args, **kwargs):
            display = RichProgress(*args, console=Console(file=io.StringIO()), auto_refresh=False)
            displays.append(display)
            return display

        with patch('game_data.console.Progress', side_effect=progress):
            self.run_sync()

        tasks = [task for display in displays for task in display.tasks]
        self.assertEqual([(task.completed, task.total) for task in tasks], [(2, 2)])
        self.assertIn((self.bucket, self.model['path']), self.client.objects)
        self.assertIn((self.bucket, self.animation['path']), self.client.objects)


    def test_missing_asset_stops_before_any_cloud_call(self):
        (self.dist/self.animation['path']).unlink()
        with self.assertRaisesRegex(ValueError, 'Missing'):
            self.run_sync()
        self.code['get_s3_client'].assert_not_called()
        self.code['generate_diff'].assert_not_called()
        self.assertEqual(self.client.calls, [])


    def test_binary_put_failure_cannot_publish_catalogue_or_manifest(self):
        self.client.fail_put.add(self.model['path'])
        with self.assertRaisesRegex(RuntimeError, 'put failure'):
            self.run_sync()
        self.assertNotIn('models_3d.json', self.writes())
        self.assert_old_manifest()


    def test_equal_size_corruption_cannot_publish_asset_or_catalogue(self):
        key = self.animation['path']
        path = self.dist/key
        original = path.read_bytes()
        path.write_bytes(original.replace(b'animation', b'altered!!'))
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.run_sync()
        self.assertNotIn(key, self.writes())
        self.assertNotIn('models_3d.json', self.writes())
        self.assert_old_manifest()


    def test_catalogue_failure_keeps_previous_manifest(self):
        self.client.fail_put.add('models_3d.json')
        with self.assertRaisesRegex(RuntimeError, 'put failure'):
            self.run_sync()
        self.assert_old_manifest()
        self.assertNotIn('manifest.json', self.writes())


    def add_additional_actor(self):
        child_model = self.write_asset(glb('self-authored additional model'))
        child_animation = self.write_asset(glb('self-authored additional animation'))
        child_model['rigKey'] = child_animation['rigKey'] = '2'*64
        child_animation.update(id='idle', name='Idle', duration=2)
        child_model['animations'] = [child_animation]
        child = {'model': child_model, 'parentRoot': 0,
                 'controller': 'native-first-then-random-v1',
                 'transform': [0, 2, 0, 0, -2, 0, 0, 0, 0, 0, 2, 0, 10, -4, 3, 1]}
        self.model['additionalActor'] = child
        self.catalogue['schemaVersion'] = 2
        self.save_catalogue()
        return child


    def test_child_has_independent_rig_and_shared_assets_upload_once_before_catalogue(self):
        child = self.add_additional_actor()
        self.catalogue['models']['Pony_Other'] = copy.deepcopy(self.model)
        self.save_catalogue()
        self.run_sync()
        writes = self.writes()
        for ref in [self.model, self.animation, child['model'], child['model']['animations'][0]]:
            self.assertEqual(writes.count(ref['path']), 1)
            self.assertLess(writes.index(ref['path']), writes.index('models_3d.json'))
        remote = json.loads(self.client.objects[self.bucket, 'models_3d.json']['Body'])
        self.assertEqual(remote['models']['Pony_Test']['additionalActor'], child)
        self.assertEqual(writes[-1], 'manifest.json')


    def make_fixed(self, ref, identity):
        data = (self.dist/ref['path']).read_bytes()
        ref['path'] = f'models/3d/{identity}.glb'
        (self.dist/ref['path']).write_bytes(data)

    def change_fixed_model(self, label):
        data = glb(label)
        (self.dist/self.model['path']).write_bytes(data)
        self.model.update(sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
        self.save_catalogue()
        return data

    def test_fixed_model_overwrite_and_cache_headers_without_duplicate_upload(self):
        self.make_fixed(self.model, 'Pony_Test')
        self.make_named(self.animation, self.animation['id'])
        child = self.add_additional_actor()
        self.make_named(child['model']['animations'][0], 'idle')
        self.save_catalogue(); self.run_sync()
        self.assertEqual(self.client.objects[self.bucket,self.model['path']]['CacheControl'], 'no-cache')
        for ref in [self.animation, child['model'], child['model']['animations'][0]]:
            self.assertEqual(self.client.objects[self.bucket,ref['path']]['CacheControl'], 'max-age=2592000')
        self.client.calls.clear(); self.run_sync()
        self.assertFalse([key for key in self.writes() if key.startswith('models/3d/')],
                         'identical 3D bytes and headers require no put or copy')
        old_catalogue = self.client.objects[self.bucket,'models_3d.json']['Body']
        updated = self.change_fixed_model('replacement current Object ID model')
        self.client.calls.clear(); self.run_sync()
        self.assertEqual(self.client.objects[self.bucket,self.model['path']]['Body'], updated)
        self.assertNotEqual(self.client.objects[self.bucket,'models_3d.json']['Body'], old_catalogue)
        self.assertNotIn(self.animation['path'], self.writes())


    def test_fixed_remote_failure_can_leave_old_catalogue_and_replaced_model(self):
        self.make_fixed(self.model, 'Pony_Test'); self.save_catalogue(); self.run_sync()
        old_catalogue = self.client.objects[self.bucket,'models_3d.json']['Body']
        old_manifest = self.client.objects[self.bucket,'manifest.json']['Body']
        old_digest = self.model['sha256']
        updated = self.change_fixed_model('replacement before another asset upload fails')
        self.animation.update(self.write_asset(glb('new failing animation')))
        self.save_catalogue(); self.client.fail_put.add(self.animation['path'])
        with self.assertRaisesRegex(RuntimeError, 'put failure'):
            self.run_sync()
        self.assertEqual(self.client.objects[self.bucket,self.model['path']]['Body'], updated)
        self.assertNotEqual(hashlib.sha256(updated).hexdigest(), old_digest)
        self.assertEqual(self.client.objects[self.bucket,'models_3d.json']['Body'], old_catalogue)
        self.assertEqual(self.client.objects[self.bucket,'manifest.json']['Body'], old_manifest)

    def test_wrong_object_paths_fail_before_cloud(self):
        self.make_fixed(self.model, 'Pony_Test')
        for path in ['models/3d/Other.glb', 'models/3d/../Pony_Test.glb', 'models/3d/Pony_Test%2F.glb']:
            self.model['path'] = path; self.save_catalogue()
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'path'):
                self.run_sync()
        self.assertEqual(self.client.calls, [])


    def make_named(self, ref, name):
        old = self.dist/ref['path']
        ref['path'] = f"models/3d/anim/{ref['sha256']}/{name}.glb"
        target = self.dist/ref['path'];target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(old.read_bytes())


    def test_cached_files_are_uploaded_by_normal_sync_and_missing_remote_asset_is_restored(self):
        from game_data.model_gen.converter.animation_cache import AnimationCache
        from game_data.model_gen.converter.export import convert_native
        from native_fixture import write_fixture
        root = Path(self.temp.name)
        write_fixture(root/'native')
        def generate(cache):
            return convert_native(root/'native/flag.rk', root/'native/flag.anim', root/'native/flag.csv', ['wave'],
                identity='Pony_Test', model_filename='Pony_Test', animation_filenames=True,
                visible_meshes=['flag'], rest_name='rest', event_path=root/'native/flag.xml', animation_cache=cache)
        first = generate(AnimationCache(root/'cache'))
        warm = AnimationCache(root/'cache')
        bundle = generate(warm)
        self.assertEqual(first, bundle)
        animation = bundle.catalogue['models']['Pony_Test']['animations'][0]
        self.assertEqual(animation['path'], f"models/3d/anim/{animation['sha256']}/wave.glb")
        self.assertEqual(warm.stats['compiled'], 0)
        self.catalogue = bundle.catalogue
        for key, data in bundle.files.items():
            path = self.dist/key
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        self.save_catalogue()
        self.run_sync()
        animation = bundle.catalogue['models']['Pony_Test']['animations'][0]
        del self.client.objects[self.bucket, animation['path']]
        self.client.calls.clear()
        self.run_sync()
        self.assertEqual(self.client.objects[self.bucket, animation['path']]['Body'], bundle.files[animation['path']])
        self.assertIn(('put', self.bucket, animation['path']), self.client.calls)
