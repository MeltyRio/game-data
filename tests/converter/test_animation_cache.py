"""Shared compilation and persistent reuse, using only authored native inputs."""
from pathlib import Path
import struct
import io
import json
import multiprocessing
import tempfile
import unittest
from unittest.mock import patch

from game_data.model_gen.converter.export import convert_native
from game_data.model_gen.converter.animation_cache import AnimationCache
from game_data.model_gen.converter.texture_cache import TextureCache
from native_fixture import write_fixture


def convert_shared(source, options, locks, shared_bytes, start, results):
    animations = AnimationCache(**options, locks=locks)
    textures = TextureCache(source.parent/'textures', locks=locks, shared_bytes=shared_bytes)
    start.wait(timeout=30)
    for _ in range(2):
        bundle = convert_native(source/'flag.rk', source/'flag.anim', source/'flag.csv', ['wave'],
            identity='Synthetic', visible_meshes=['flag'], rest_name='rest', event_path=source/'flag.xml',
            animation_filenames=True, animation_cache=animations, texture_cache=textures)
        results.put((bundle.catalogue, animations.take_updates(), textures.take_updates()))


class AnimationCaching(unittest.TestCase):
    def test_processes_share_disk_entries_and_return_only_incremental_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root/'native')
            animations = AnimationCache(root/'animations', version='shared-test')
            textures = TextureCache(root/'textures')
            ctx = multiprocessing.get_context('spawn')
            results = ctx.Queue()
            args = (root/'native', animations.worker_options(), [ctx.Lock(), ctx.Lock()],
                    ctx.Value('q', -1), ctx.Barrier(2), results)
            workers = [ctx.Process(target=convert_shared, args=args) for _ in range(2)]
            for worker in workers:
                worker.start()
            catalogues = []
            records_sent = 0
            try:
                for _ in range(4):
                    catalogue, animation_delta, texture_delta = results.get(timeout=45)
                    json.dumps(animation_delta)  # No GLB bytes or client in the result.
                    records_sent += len(animation_delta[1])
                    animations.merge_updates(animation_delta)
                    textures.merge_updates(texture_delta)
                    catalogues.append(catalogue)
            finally:
                for worker in workers:
                    worker.join()
                results.close()
            self.assertTrue(all(worker.exitcode == 0 for worker in workers))
            self.assertTrue(all(row == catalogues[0] for row in catalogues))
            self.assertEqual(records_sent, 2)
            self.assertEqual(len(animations.records), 1)
            self.assertEqual(animations.stats['compiled'], 1)
            self.assertEqual(animations.stats['disk_hits'], 1)
            self.assertEqual(animations.stats['memory_hits'], 2)
            self.assertEqual((textures.writes, textures.misses, textures.hits), (1, 1, 3))

    def test_cold_warm_source_change_and_cache_version(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root/'native'
            write_fixture(source)
            def convert(cache, identity='Synthetic_A'):
                return convert_native(source/'flag.rk', source/'flag.anim', source/'flag.csv', ['wave'],
                    identity=identity, visible_meshes=['flag'], rest_name='rest', event_path=source/'flag.xml',
                    animation_filenames=True, animation_cache=cache)
            cache = AnimationCache(root/'cache')
            first = convert(cache)
            second = convert(cache, 'Synthetic_B')
            a = first.catalogue['models']['Synthetic_A']['animations'][0]
            b = second.catalogue['models']['Synthetic_B']['animations'][0]
            self.assertEqual(a, b)
            self.assertEqual(cache.stats['compiled'], 1)
            self.assertEqual(cache.stats['memory_hits'], 1)
            fresh = AnimationCache(root/'cache')
            warm_bundle = convert(fresh)
            self.assertEqual(warm_bundle, first)
            self.assertEqual(fresh.stats['compiled'], 0)
            self.assertEqual(fresh.stats['disk_hits'], 1)
            # A damaged cache entry is a miss, never a referenced invalid asset.
            next((root/'cache').glob('*.entry')).write_bytes(struct.pack('<I', 2) + b'[]')
            repaired = AnimationCache(root/'cache')
            self.assertEqual(convert(repaired), first)
            self.assertEqual(repaired.stats['compiled'], 1)
            path = source/'flag.anim'
            raw = bytearray(path.read_bytes())
            struct.pack_into('<f', raw, 92 + 64 + 16, .2)
            path.write_bytes(raw)
            changed_cache = AnimationCache(root/'cache')
            changed = convert(changed_cache).catalogue['models']['Synthetic_A']['animations'][0]
            self.assertNotEqual(a['sha256'], changed['sha256'])
            self.assertEqual(changed_cache.stats['compiled'], 1)
            version = AnimationCache(root/'cache', version='test-new-serializer')
            convert(version)
            self.assertEqual(version.stats['compiled'], 1)


    def test_old_cache_paths_reuse_bytes_without_encoding(self):
        from game_data.model_gen.converter.animation_cache import INDEX_KEY
        from game_data.model_gen.converter.native import load_native
        from game_data.model_gen.converter.core import rig_from_native
        class Bucket:
            def __init__(self, objects): self.objects = objects; self.reads = []
            def get_object(self, *, Bucket, Key):
                self.reads.append(Key)
                return {'Body': io.BytesIO(self.objects[Key])}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root/'native'
            write_fixture(source)
            native = load_native(source/'flag.rk', source/'flag.anim', source/'flag.csv', ['wave'],
                visible_meshes=['flag'], rest_name='rest', event_path=source/'flag.xml')
            rig, row = rig_from_native(native), native['clips'][0]
            cold = AnimationCache(root/'cold')
            expected, data = cold.compile(native, row, rig, named=True)
            key, = cold.records
            expected = {**expected, 'path': f"models/3d/anim/{expected['sha256']}/wave.glb"}
            self.assertEqual(cold.version[0], 'skeletal-glb-v2')
            uncached = convert_native(source/'flag.rk', source/'flag.anim', source/'flag.csv', ['wave'],
                identity='Synthetic', visible_meshes=['flag'], rest_name='rest', event_path=source/'flag.xml',
                animation_filenames=True)
            self.assertEqual(uncached.files[uncached.catalogue['models']['Synthetic']['animations'][0]['path']], data)
            old_paths = [f"models/3d/{expected['sha256']}.glb", f"models/3d/{expected['sha256']}/wave.glb"]
            for index, old_path in enumerate(old_paths):
                old_ref = {**expected, 'path': old_path}
                for layer in ('disk', 'remote'):
                    with self.subTest(path=old_path, layer=layer):
                        cache = AnimationCache(root/f'{layer}-{index}')
                        if layer == 'disk':
                            cache._write(key, old_ref, data)
                        else:
                            bucket = Bucket({INDEX_KEY: json.dumps({'version': 1, 'entries': {
                                key: {'key': key, 'asset': old_ref}}}, sort_keys=True).encode(), old_path: data})
                            cache.load_remote(bucket, 'local-test')
                        with patch('game_data.model_gen.converter.animation_cache.animation_glb',
                                   side_effect=AssertionError('cache hit must not encode')):
                            actual, reused = cache.compile(native, row, rig, named=True)
                        with patch('game_data.model_gen.converter.animation_cache._json',
                                   side_effect=AssertionError('memory hit serialized a persistent cache key')):
                            memory = cache.compile(native, row, rig, named=True)
                        self.assertEqual(actual, expected)
                        self.assertEqual(json.dumps(actual), json.dumps(expected))
                        self.assertEqual(memory, (expected, data))
                        self.assertEqual(cache.stats['memory_hits'], 1)
                        self.assertEqual(reused, data)
                        self.assertEqual(cache.stats[f'{layer}_hits'], 1)
                        self.assertEqual(cache.stats['compiled'], 0)
                        self.assertEqual(cache.records[key]['asset'], expected)
                        if layer == 'remote':
                            self.assertEqual(bucket.reads, [INDEX_KEY, old_path])
                            disk = AnimationCache(cache.directory)
                            with patch('game_data.model_gen.converter.animation_cache.animation_glb',
                                       side_effect=AssertionError('remote hit must persist reusable bytes')):
                                self.assertEqual(disk.compile(native, row, rig, named=True), (expected, data))
                            self.assertEqual(disk.stats['disk_hits'], 1)

    def test_injected_cache_cannot_write_into_public_output(self):
        from game_data.model_gen import generate_models
        from native_fixture import write_native_tables
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, dist = root/'native', root/'dist'
            write_fixture(source)
            objects = write_native_tables(source)
            with self.assertRaisesRegex(ValueError, 'cache must stay outside public dist'):
                generate_models(objects, source, dist, root/'report.json', campaign={},
                                animation_cache=AnimationCache(dist/'cache'))
            self.assertFalse(dist.exists())

    def test_csv_interval_and_incompatible_rig_do_not_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root/'native')
            cache = AnimationCache(root/'cache')
            from game_data.model_gen.converter.native import load_native
            from game_data.model_gen.converter.core import rig_from_native
            native = load_native(root/'native/flag.rk', root/'native/flag.anim', root/'native/flag.csv', ['wave'],
                visible_meshes=['flag'], rest_name='rest', event_path=root/'native/flag.xml')
            rig = rig_from_native(native)
            row = native['clips'][0]
            first, data = cache.compile(native, row, rig, named=True)
            cut = {**row, 'end': row['end']-1, 'translations':row['translations'][:-1],
                   'rotations_xyzw':row['rotations_xyzw'][:-1]}
            second, _ = cache.compile(native, cut, rig, named=True)
            self.assertNotEqual(first['path'], second['path'])
            from dataclasses import replace
            other, _ = cache.compile(native, row, replace(rig, key='b'*64, parents=[-1,-1]), named=True)
            self.assertNotEqual(first['rigKey'], other['rigKey'])
            self.assertEqual(cache.stats['compiled'], 3)

    def test_remote_index_uses_published_assets_and_missing_asset_rebuilds(self):
        from game_data.model_gen.converter.animation_cache import INDEX_KEY
        from game_data.model_gen.converter.native import load_native
        from game_data.model_gen.converter.core import rig_from_native
        class Bucket:
            def __init__(self): self.objects = {}; self.writes = []
            def get_object(self, *, Bucket, Key):
                return {'Body': io.BytesIO(self.objects[Key])}
            def put_object(self, *, Bucket, Key, Body, **kwargs):
                self.objects[Key] = Body; self.writes.append(Key)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root/'native')
            native = load_native(root/'native/flag.rk', root/'native/flag.anim', root/'native/flag.csv', ['wave'],
                visible_meshes=['flag'], rest_name='rest', event_path=root/'native/flag.xml')
            rig, row = rig_from_native(native), native['clips'][0]
            bucket = Bucket()
            first = AnimationCache(root/'first')
            with self.assertWarns(RuntimeWarning): first.load_remote(bucket, 'local-test')
            ref, data = first.compile(native, row, rig, named=True)
            self.assertEqual(bucket.writes, [], 'conversion never uploads assets or publishes its index')
            bucket.objects[ref['path']] = data  # successful ordinary sync
            catalogue_path = root/'catalogue.json'
            catalogue_path.write_text(json.dumps({'models': {'Synthetic': {'animations': [ref]}}}))
            first.records['not-published'] = {'key': 'not-published', 'asset': {**ref, 'path': 'models/3d/missing.glb'}}
            first.publish_remote(catalogue_path)
            self.assertNotIn('not-published', json.loads(bucket.objects[INDEX_KEY])['entries'])
            self.assertEqual(bucket.writes, [INDEX_KEY])
            warm = AnimationCache(root/'fresh')
            warm.load_remote(bucket, 'local-test')
            self.assertEqual(warm.compile(native, row, rig, named=True), (ref, data))
            self.assertEqual(warm.stats['remote_hits'], 1)
            self.assertEqual(warm.stats['compiled'], 0)
            def open_reader():
                clients.append(bucket)
                return bucket
            clients = []
            remote = AnimationCache(root/'worker')
            remote.load_remote(bucket, 'local-test', worker_client_factory=open_reader)
            worker = AnimationCache(**remote.worker_options())
            self.assertIsNone(worker.client)
            self.assertEqual(clients, [])
            self.assertEqual(worker.compile(native, row, rig, named=True), (ref, data))
            self.assertEqual(clients, [bucket])
            self.assertEqual(worker.stats['remote_hits'], 1)
            self.assertEqual(worker.take_updates()[1], {}, 'the parent already has this remote record')
            self.assertEqual(bucket.writes, [INDEX_KEY])
            del bucket.objects[ref['path']]
            missing = AnimationCache(root/'missing')
            missing.load_remote(bucket, 'local-test')
            with self.assertWarns(RuntimeWarning):
                rebuilt, actual = missing.compile(native, row, rig, named=True)
            self.assertEqual((rebuilt, actual), (ref, data))
            self.assertEqual(missing.stats['compiled'], 1)
            self.assertEqual(bucket.writes, [INDEX_KEY])

    def test_one_unsupported_clip_does_not_discard_valid_library_clips(self):
        from game_data.model_gen.converter import ConversionError
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            write_fixture(root/'native')
            cache = AnimationCache(root/'cache')
            original = cache.compile
            def compile(native, row, rig, *, named):
                if row['name'] == 'wave': raise ConversionError('injected unsupported clip')
                return original(native, row, rig, named=named)
            with patch.object(cache, 'compile', side_effect=compile):
                bundle = convert_native(root/'native/flag.rk', root/'native/flag.anim', root/'native/flag.csv', ['wave','rest'],
                    identity='Pony_Test', visible_meshes=['flag'], rest_name='rest', event_path=root/'native/flag.xml',
                    animation_filenames=True, animation_cache=cache)
            self.assertEqual([clip['id'] for clip in bundle.catalogue['models']['Pony_Test']['animations']], ['rest'])
            self.assertEqual(bundle.provenance['animation_exclusions'],
                             [{'name':'wave','reason':'injected unsupported clip'}])
