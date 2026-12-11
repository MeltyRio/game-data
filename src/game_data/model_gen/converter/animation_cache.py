"""Reusable skeletal GLBs; model-specific event bindings are not cached here."""
from collections import OrderedDict
from collections.abc import Callable
from contextlib import nullcontext
import hashlib
from importlib import metadata
import json
from pathlib import Path
import struct
import tempfile
from time import perf_counter
from typing import TYPE_CHECKING
import warnings

import numpy as np

from .core import Rig, clip_from_native
from .gltf import animation_glb
from .native_animation import NativeAnimation, NativeClip, read_animation
from ...model_catalogue import animation_assets, resolve_animation
from ...model_paths import animation_path, asset_path_matches

if TYPE_CHECKING:
    from types_boto3_s3.client import S3Client

INDEX_KEY = 'model_cache/animations-v1.json'


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


class AnimationCache:
    """One build's bounded memory cache and optional durable local/S3 backing.

    The remote index points at ordinary immutable GLBs published by sync. It is
    written only after sync succeeds; this class never uploads those resources.
    An explicit encoder version plus NumPy/Luna versions invalidate compiled entries.
    """
    def __init__(self, directory: str | Path, *, version: str = 'skeletal-glb-v2',
                 memory_bytes: int = 64 * 1024**2, decoded_bytes: int = 128 * 1024**2,
                 locks=(), records: dict | None = None, bucket: str | None = None,
                 worker_client_factory: Callable[[], S3Client] | None = None) -> None:
        self.directory = Path(directory)
        self.memory_bytes, self.decoded_bytes = memory_bytes, decoded_bytes
        luna = metadata.distribution('luna-kit')
        self.version = [version, np.__version__, luna.version, luna.read_text('direct_url.json')]
        self.memory: OrderedDict[tuple, tuple[dict, bytes]] = OrderedDict()
        self.memory_used = 0
        self.decoded: OrderedDict[str, NativeAnimation] = OrderedDict()
        self.fingerprints: dict[Path, str] = {}
        self.records: dict[str, dict] = dict(records or {})
        self._locks = locks
        self._updates: dict = {}
        self._collect_updates = records is not None
        self.client: S3Client | None = None
        self.bucket = bucket
        self.worker_client_factory = worker_client_factory
        self.stats = dict(memory_hits=0, disk_hits=0, remote_hits=0, misses=0,
                          compiled=0, decode_hits=0, decoded=0, corrupt=0, cache_errors=0,
                          compile_seconds=0., decode_seconds=0.)

    def worker_options(self) -> dict:
        # Send only the remote lookup table, never the live client or decoded assets.
        return dict(directory=self.directory, version=self.version[0], memory_bytes=self.memory_bytes,
                    decoded_bytes=self.decoded_bytes, records=self.records if self.worker_client_factory else {},
                    bucket=self.bucket, worker_client_factory=self.worker_client_factory)

    def take_updates(self) -> tuple[dict, dict]:
        """Drain one worker batch without discarding its decoded inputs or known references."""
        stats, records = self.stats, self._updates
        self.stats = dict.fromkeys(stats, 0)
        self._updates = {}
        return stats, records

    def merge_updates(self, updates: tuple[dict, dict]) -> None:
        stats, records = updates
        self.records.update(records)
        for key, value in stats.items():
            self.stats[key] += value

    def digest(self, path: Path) -> str:
        """Identify each ANIM once; extracted sources stay fixed during a build."""
        if path not in self.fingerprints:
            with path.open('rb') as stream:
                self.fingerprints[path] = hashlib.file_digest(stream, 'sha256').hexdigest()
        return self.fingerprints[path]

    def read_animation(self, path: Path) -> NativeAnimation:
        key = self.digest(path)
        if key in self.decoded:
            self.stats['decode_hits'] += 1
            self.decoded.move_to_end(key)
            return self.decoded[key]
        start = perf_counter()
        result = read_animation(path)
        self.stats['decode_seconds'] += perf_counter() - start
        self.stats['decoded'] += 1
        size = result.translations.nbytes + result.rotations_xyzw.nbytes
        if size <= self.decoded_bytes:
            self.decoded[key] = result
            while sum(a.translations.nbytes + a.rotations_xyzw.nbytes for a in self.decoded.values()) > self.decoded_bytes:
                self.decoded.popitem(last=False)
        return result

    def load_remote(self, client: S3Client, bucket: str, *,
                    worker_client_factory: Callable[[], S3Client] | None = None) -> None:
        self.client, self.bucket = client, bucket
        self.worker_client_factory = worker_client_factory
        try:
            response = client.get_object(Bucket=bucket, Key=INDEX_KEY)
            with response['Body'] as body:
                index = json.loads(body.read())
            if index.get('version') != 1 or not isinstance(index.get('entries'), dict):
                raise ValueError('Unsupported animation cache index')
            self.records = index['entries']
        except Exception as error:
            # An optional optimization must not prevent native conversion.
            self._error('Animation cache unavailable; converting locally', error)

    def publish_remote(self, catalogue_path: Path) -> None:
        """Call only after normal sync has uploaded the referenced GLBs."""
        if self.client is not None and self.bucket:
            try:
                catalogue = json.loads(catalogue_path.read_text())
                actors = list(catalogue['models'].values())
                actors += [actor['additionalActor']['model'] for actor in list(actors) if 'additionalActor' in actor]
                shared = animation_assets(catalogue)
                paths = {resolve_animation(clip, shared)['path'] for actor in actors for clip in actor['animations']}
                entries = {key: record for key, record in self.records.items()
                           if isinstance(record, dict) and isinstance(record.get('asset'), dict)
                           and record['asset'].get('path') in paths}
                self.client.put_object(Bucket=self.bucket, Key=INDEX_KEY,
                    Body=_json({'version': 1, 'entries': entries}),
                    ContentType='application/json', CacheControl='no-cache')
            except Exception as error:
                self._error('Could not save the optional animation cache index', error)

    def _error(self, message: str, error: Exception) -> None:
        self.stats['cache_errors'] += 1
        warnings.warn(f'{message}: {type(error).__name__}: {error}', RuntimeWarning, stacklevel=2)

    @staticmethod
    def _validate(ref: dict, data: bytes, rig: Rig, row: NativeClip, named: bool) -> dict:
        if (not isinstance(ref, dict) or set(ref) != {'path', 'sha256', 'bytes', 'rigKey', 'id', 'name', 'duration'}
                or ref.get('bytes') != len(data)
                or ref.get('rigKey') != rig.key or ref.get('id') != row['name']
                or ref.get('name') != row['name']
                or ref.get('duration') != len(row['translations']) / row['fps']
                or not asset_path_matches(ref.get('path'), ref.get('sha256'), row['name'] if named else None)
                or len(data) < 20 or struct.unpack_from('<4sII', data) != (b'glTF', 2, len(data))):
            raise ValueError('Invalid animation cache entry')
        length, kind = struct.unpack_from('<II', data, 12)
        if kind != 0x4e4f534a or length > len(data) - 20:
            raise ValueError('Invalid cached GLB JSON')
        document = json.loads(data[20:20 + length])
        if (document['extras']['atpRig']['key'] != rig.key
                or document['extras']['atpRig']['parents'] != rig.parents
                or 'events' in document['extras']['atpClip']):
            raise ValueError('Cached animation contains incompatible rig or model events')
        result = {key: ref[key] for key in ('path', 'sha256', 'bytes', 'rigKey', 'id', 'name', 'duration')}
        result['path'] = animation_path(ref['sha256'], row['name'] if named else None)
        return result

    def _write(self, key: str, ref: dict, data: bytes) -> None:
        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            header = _json({'key': key, 'asset': ref})
            with tempfile.NamedTemporaryFile(dir=self.directory, suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(struct.pack('<I', len(header)))
                handle.write(header)
                handle.write(data)
            temporary.replace(self.directory/(key + '.entry'))
        except OSError as error:
            self._error('Could not save animation cache entry', error)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as error:
                    self._error('Could not remove partial animation cache entry', error)

    def compile(self, native: dict, row: NativeClip, rig: Rig, *, named: bool) -> tuple[dict, bytes]:
        # Rig includes the exact ANIM digest and parent layout. Bone names and
        # bind matrices are model-only; the GLB uses ordinal joint names.
        # XML events/mesh masks are validated per model and emitted separately.
        memory_key = (rig.key, row['name'], row['start'], row['end'], row['fps'],
                      native['provenance'].get('native_frame_boundary', {}).get('policy', 'reject'), named)
        if memory_key in self.memory:
            self.stats['memory_hits'] += 1
            self.memory.move_to_end(memory_key)
            ref, data = self.memory[memory_key]
            return dict(ref), data

        key = hashlib.sha256(_json([self.version, *memory_key])).hexdigest()
        # A previous holder may have populated the shared disk entry while we waited.
        locks = self._locks
        with locks[int(key, 16) % len(locks)] if locks else nullcontext():
            ref, data = self._load_or_compile(key, row, rig, named)

        record = {'key': key, 'asset': ref}
        if self._collect_updates and self.records.get(key) != record:
            self._updates[key] = record
        self.records[key] = record
        if len(data) <= self.memory_bytes:
            self.memory[memory_key] = (ref, data)
            self.memory_used += len(data)
            while self.memory_used > self.memory_bytes:
                _, (_, evicted) = self.memory.popitem(last=False)
                self.memory_used -= len(evicted)
        return dict(ref), data

    def _load_or_compile(self, key: str, row: NativeClip, rig: Rig, named: bool) -> tuple[dict, bytes]:
        path = self.directory/(key + '.entry')
        try:
            with path.open('rb') as handle:
                length, = struct.unpack('<I', handle.read(4))
                if not 0 < length <= 16384:
                    raise ValueError('Invalid animation cache header')
                entry, data = json.loads(handle.read(length)), handle.read()
                if not isinstance(entry, dict) or entry.get('key') != key:
                    raise ValueError('Animation cache compilation key mismatch')
                ref = entry['asset']
            ref = self._validate(ref, data, rig, row, named)
            self.stats['disk_hits'] += 1
            return ref, data
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, IndexError, struct.error):
            self.stats['corrupt'] += 1
        if key in self.records and (self.client is not None or self.worker_client_factory is not None):
            try:
                entry = self.records[key]
                if not isinstance(entry, dict) or entry.get('key') != key:
                    raise ValueError('Remote animation cache compilation key mismatch')
                ref = entry['asset']
                if not asset_path_matches(ref.get('path'), ref.get('sha256'), row['name'] if named else None):
                    raise ValueError('Invalid remote animation cache path')
                if self.client is None:
                    self.client = self.worker_client_factory()
                response = self.client.get_object(Bucket=self.bucket, Key=ref['path'])
                with response['Body'] as body:
                    data = body.read()
                ref = self._validate(ref, data, rig, row, named)
                self.stats['remote_hits'] += 1
                self._write(key, ref, data)
                return ref, data
            except Exception as error:
                self._error('Animation cache asset unavailable; rebuilding', error)
        self.stats['misses'] += 1
        start = perf_counter()
        clip = clip_from_native(row, rig)
        data = animation_glb(clip)
        self.stats['compile_seconds'] += perf_counter() - start
        self.stats['compiled'] += 1
        digest = hashlib.sha256(data).hexdigest()
        ref = dict(path=animation_path(digest, row['name'] if named else None), sha256=digest,
                   bytes=len(data), rigKey=rig.key, id=row['name'], name=row['name'],
                   duration=len(row['translations']) / row['fps'])
        self._write(key, ref, data)
        return ref, data
