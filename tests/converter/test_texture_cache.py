"""Encoded texture cache: persistent reuse, exact dependencies and safe recovery."""
import io
import multiprocessing
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
import bootstrap
from game_data.model_gen.converter.native import load_native
from game_data.model_gen.converter.texture_cache import TextureCache
from native_fixture import write_fixture


class TextureCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source.png'
        Image.new('RGBA', (3, 2), (10, 20, 30, 255)).save(self.source)
        self.decodes = 0

    def cache(self, **kwargs):
        return TextureCache(self.root / 'cache', **kwargs)

    def decode(self):
        self.decodes += 1
        with Image.open(self.source) as image:
            rgba = image.convert('RGBA')
            output = io.BytesIO()
            rgba.save(output, format='PNG')
            return output.getvalue(), rgba.width, rgba.height

    def read(self, cache, sources=None, settings='rgba-png-v1'):
        return cache.get_or_decode(sources or [self.source], settings=settings, decode=self.decode)

    def test_new_instance_reuses_encoded_bytes_without_decoding(self):
        first = self.read(self.cache())
        with patch.object(Image.Image, 'convert', side_effect=AssertionError('Decoded a cache hit')):
            second = self.read(self.cache())
        self.assertEqual(first, second)
        self.assertEqual(second[1:], (3, 2))
        self.assertEqual(self.decodes, 1)
        with Image.open(io.BytesIO(second[0])) as image:
            self.assertEqual(image.getpixel((1, 1)), (10, 20, 30, 255))

    def test_worker_updates_include_recovery_and_reset_between_batches(self):
        parent = self.cache()
        worker = self.cache()
        self.read(worker)
        parent.merge_updates(worker.take_updates())
        entry, = worker.directory.glob('*.pngcache')
        entry.write_bytes(b'broken')
        self.read(worker)
        parent.merge_updates(worker.take_updates())
        parent.merge_updates(worker.take_updates())
        self.assertEqual((parent.misses, parent.writes, parent.invalid_entries), (2, 2, 1))

    def test_source_content_alpha_content_and_settings_invalidate(self):
        alpha = self.root / 'source.alpha.pvr'
        alpha.write_bytes(b'first alpha')
        cache = self.cache()
        sources = [self.source, alpha]
        first = self.read(cache, sources)
        stamp = self.source.stat()
        Image.new('RGBA', (3, 2), (90, 20, 30, 255)).save(self.source)
        os.utime(self.source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        second = self.read(cache, sources)
        self.assertNotEqual(first[0], second[0])
        alpha.write_bytes(b'other alpha')
        self.read(cache, sources)
        self.read(cache, sources, settings='other-conversion')
        self.read(cache, [self.source])
        self.assertEqual(self.decodes, 5)

    def test_partial_entry_is_rebuilt(self):
        cache = self.cache()
        expected = self.read(cache)
        entry, = (self.root / 'cache').glob('*.pngcache')
        entry.write_bytes(entry.read_bytes()[:-1])
        self.assertEqual(self.read(cache), expected)
        self.assertEqual(self.decodes, 2)
        self.assertEqual(cache.invalid_entries, 1)

    def test_corrupt_png_payload_and_dimensions_are_rebuilt(self):
        import struct
        cache = self.cache()
        expected = self.read(cache)
        entry, = cache.directory.glob('*.pngcache')
        for corrupt in ('crc', 'dimensions', 'format'):
            with self.subTest(corrupt=corrupt):
                data = bytearray(entry.read_bytes())
                if corrupt == 'crc': data[data.index(b'IDAT')+4] ^= 1
                elif corrupt == 'dimensions': struct.pack_into('>I', data, 40, 99)
                else: data[56:64] = b'not PNG!'
                entry.write_bytes(data)
                self.assertEqual(self.read(cache), expected)
        self.assertEqual(self.decodes, 4)
        self.assertEqual(cache.misses, 4)

    def test_under_budget_writes_do_not_rescan_persisted_entries(self):
        self.read(self.cache(), settings='previous-build')
        cache = self.cache()
        previous, = cache.directory.glob('*.pngcache')
        with patch('os.stat', wraps=os.stat) as stats:
            for setting in ('one', 'two', 'three'):
                self.read(cache, settings=setting)
        self.assertEqual(len(list(cache.directory.glob('*.pngcache'))), 4)
        self.assertLessEqual(sum(call.args[0] == previous for call in stats.call_args_list), 1)

    def test_eviction_bounds_disk_bytes_and_evicts_oldest(self):
        cache = self.cache(max_bytes=400)
        self.read(cache)
        first, = cache.directory.glob('*.pngcache')
        # Some filesystems give all writes in a second the same modification time.
        os.utime(first, (1, 1))
        previous = {first}
        for tick, red in enumerate((80, 90, 100, 110), start=2):
            Image.new('RGBA', (3, 2), (red, 20, 30, 255)).save(self.source)
            self.read(cache)
            entries = set(cache.directory.glob('*.pngcache'))
            newest, = entries - previous
            os.utime(newest, (tick, tick))
            previous = entries
        self.assertGreater(len(entries), 0)
        self.assertLessEqual(sum(path.stat().st_size for path in entries), 400)
        self.assertFalse(first.exists())
        self.assertEqual(self.read(self.cache(max_bytes=400))[1:], (3, 2))
        self.assertEqual(self.decodes, 5)

    def test_workers_share_one_budget_across_writes_and_repairs(self):
        self.read(self.cache(), settings='previous-build')
        previous, = (self.root/'cache').glob('*.pngcache')
        budget = 3 * previous.stat().st_size
        shared = multiprocessing.get_context('spawn').Value('q', -1)
        first, second = [self.cache(max_bytes=budget, shared_bytes=shared) for _ in range(2)]
        self.read(first, settings='one')
        previous.write_bytes(b'bad')
        self.read(first, settings='previous-build')
        self.read(second, settings='two')
        self.assertEqual(len(list(first.directory.glob('*.pngcache'))), 3)
        os.utime(previous, (1, 1))
        self.read(first, settings='three')
        self.assertFalse(previous.exists())
        self.assertEqual(sum(p.stat().st_size for p in first.directory.glob('*.pngcache')), budget)

    def test_disabled_or_unwritable_cache_preserves_decode(self):
        cache = self.cache(max_bytes=0)
        self.read(cache)
        self.read(cache)
        self.assertEqual(self.decodes, 2)
        self.assertFalse((self.root / 'cache').exists())
        (self.root / 'cache').write_text('a file blocks the cache directory')
        self.assertEqual(self.read(self.cache())[1:], (3, 2))
        self.assertEqual(self.decodes, 3)


    def test_decoder_version_changes_invalidate_persistent_entry(self):
        self.read(self.cache())
        with patch('game_data.model_gen.converter.texture_cache._decoder_fingerprint', return_value='changed-decoder'):
            self.read(self.cache())
        self.assertEqual(self.decodes, 2)


    def test_native_pvr_alpha_changes_invalidate_and_preserve_embedded_alpha(self):
        import struct
        native = self.root / 'native'
        write_fixture(native)
        rkm = native / 'flag.rkm'
        rkm.write_text(rkm.read_text().replace('NoCompress=true', 'NoCompress=false'))
        header = struct.pack('<4sI4s4s9I', b'PVR\x03', 0, b'rgba', bytes([8] * 4),
                             0, 0, 2, 2, 1, 1, 1, 1, 0)
        primary = native / 'flag.pvr'
        alpha = native / 'flag.alpha.pvr'
        primary.write_bytes(header + bytes([255, 0, 0, 255]) * 4)
        alpha.write_bytes(header + bytes([128, 128, 128, 255]) * 4)
        args = (native / 'flag.rk', native / 'flag.anim', native / 'flag.csv', ['wave'])
        kwargs = dict(visible_meshes=['flag'], rest_name='rest', events_absent=True)
        cache = self.cache()
        def pixels():
            actual = load_native(*args, **kwargs, texture_cache=cache)['materials'][0]
            baseline = load_native(*args, **kwargs)['materials'][0]
            self.assertEqual(actual, baseline)
            with Image.open(io.BytesIO(actual['png_bytes'])) as image:
                return image.getpixel((0, 0))
        self.assertEqual(pixels(), (255, 0, 0, 128))
        self.assertEqual(pixels(), (255, 0, 0, 128))
        alpha.write_bytes(header + bytes([64, 64, 64, 255]) * 4)
        self.assertEqual(pixels(), (255, 0, 0, 64))
        primary.write_bytes(header + bytes([255, 0, 0, 96]) * 4)
        self.assertEqual(pixels(), (255, 0, 0, 96))
        self.assertEqual((cache.hits, cache.misses), (1, 3))

    def test_native_loader_cached_material_is_byte_equivalent(self):
        write_fixture(self.root / 'native')
        native = self.root / 'native'
        args = (native / 'flag.rk', native / 'flag.anim', native / 'flag.csv', ['wave'])
        kwargs = dict(visible_meshes=['flag'], rest_name='rest', events_absent=True)
        cache = self.cache()
        baseline = load_native(*args, **kwargs)
        cold = load_native(*args, **kwargs, texture_cache=cache)
        with patch.object(Image.Image, 'convert', side_effect=AssertionError('Decoded cached native PNG')):
            warm = load_native(*args, **kwargs, texture_cache=self.cache())
        self.assertEqual(baseline['materials'], cold['materials'])
        self.assertEqual(baseline['materials'], warm['materials'])
        self.assertEqual(baseline['provenance'], warm['provenance'])


if __name__ == '__main__':
    unittest.main()
