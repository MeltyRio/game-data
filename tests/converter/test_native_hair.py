"""Native material behavior from self-authored resources."""
from __future__ import annotations

import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from game_data.model_gen.converter import from_native, model_glb
from game_data.model_gen.converter.animation_cache import AnimationCache
from game_data.model_gen.converter.export import convert_native
from game_data.model_gen.converter.native import load_native
from game_data.model_gen.converter.texture_cache import TextureCache
from converter.test_native_adapter import fixture
from converter.test_converter import unpack
from converter.test_export import accessor
from converter.test_zero_weight_triangles import add_triangles


class NativeHairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.write_hair_rig(bone_count=16)
        self.controller = {'UserVectorSpeed': .15, 'RangeMin': -2, 'RangeMax': 2}

    def write_hair_rig(self, *, bone_count):
        fixture(self.folder, bone_count=bone_count)
        add_triangles(self.folder, separate=True, weight=65533)
        path = self.folder / 'degenerate.rkm'
        path.write_text(path.read_text().replace('rkshader', 'rkponyhair0') + 'UserVector0_0=-0.528\n')

    def tearDown(self):
        self.temp.cleanup()

    def load(self, visible=('body', 'degenerate'), **kwargs):
        return load_native(self.folder / 'tiny.rk', self.folder / 'tiny.anim', self.folder / 'tiny.csv', ['move'],
                           visible_meshes=visible, rest_name='rest', event_path=self.folder / 'tiny.xml',
                           user_vector=kwargs.pop('user_vector', self.controller), **kwargs)

    def document(self, native):
        model, _ = from_native(native, identity='SyntheticHair')
        raw = model_glb(model)
        return json.loads(raw[20:20 + struct.unpack_from('<I', raw, 12)[0]])

    def programs(self, vertex=b'synthetic vertex', fragment=b'synthetic fragment'):
        pair = {'rkponyhair0.rkvs': vertex, 'rkponyhair0.rkps': fragment}
        for name, data in pair.items():
            path = self.folder / name
            if data is not None:
                path.write_bytes(data)
            else:
                path.unlink(missing_ok=True)
        return tuple(hashlib.sha256(data).hexdigest() for data in pair.values() if data is not None)

    def test_authored_gpu_offset_and_first_ordinary_cpu_clock_are_distinct(self):
        native = self.load()
        document = self.document(native)
        ordinary, hair = document['materials']
        self.assertNotIn('atpNativeUVClock', ordinary['extras'])
        self.assertNotIn('extensions', ordinary['pbrMetallicRoughness']['baseColorTexture'])
        self.assertEqual(hair['pbrMetallicRoughness']['baseColorTexture']['extensions']['KHR_texture_transform']['offset'], [0, .528])
        self.assertEqual(hair['extras']['atpNativeUVClock'], {'version': 1, 'initial': 1, 'speed': .15, 'min': -2, 'max': 2})
        self.assertIn('KHR_texture_transform', document['extensionsUsed'])
        self.assertNotIn('atpNativeMane', hair['extras'])
        self.assertEqual(native['provenance']['material_sources'][1]['hair_program']['status'], 'missing')

    def test_program_version_and_diagnostics_are_independent_of_shader_name(self):
        reviewed = self.programs()
        legacy = self.programs(vertex=b'synthetic legacy vertex')
        for vertex, fragment, status, marker in [
            (b'synthetic vertex', b'synthetic fragment', 'deformation-v1', 1),
            (b'synthetic legacy vertex', b'synthetic fragment', 'uv-only', None),
            (b'synthetic vertex', b'changed fragment', 'unverified', None),
            (b'changed vertex', b'synthetic fragment', 'unverified', None),
            (b'synthetic vertex', None, 'missing', None),
        ]:
            with self.subTest(status=status), patch.dict(
                    'game_data.model_gen.converter.native.HAIR_PROGRAM_VERSIONS', {reviewed: 1, legacy: 0}):
                hashes = self.programs(vertex, fragment)
                native = self.load()
                model, _ = from_native(native, identity='SyntheticHair')
                document, binary = unpack(model_glb(model))
                ordinary, hair = document['materials']
                self.assertNotIn('atpNativeMane', ordinary['extras'])
                self.assertEqual(hair['extras'].get('atpNativeMane'), marker)
                self.assertEqual(hair['extras']['atpNativeUVClock']['initial'], 1)
                source = native['provenance']['material_sources'][1]['hair_program']
                self.assertEqual(source['status'], status)
                self.assertEqual(tuple(source['sha256'].values()), hashes)
                files = {row['name'] for row in native['provenance']['files']}
                self.assertEqual(files.intersection({'rkponyhair0.rkvs', 'rkponyhair0.rkps'}),
                                 source['sha256'].keys())
                if marker:
                    attrs = document['meshes'][0]['primitives'][1]['attributes']
                    weights = accessor(document, binary, attrs['_NATIVE_WEIGHTS'])
                    joints = accessor(document, binary, attrs['_NATIVE_JOINTS'])
                    self.assertAlmostEqual(float(weights[-1][0]), 65533 / 65535)
                    self.assertEqual(list(joints[-1]), [0, 0, 0, 0])

    def test_exact_program_preserves_uv_if_program_bone_indices_are_unavailable(self):
        self.write_hair_rig(bone_count=15)
        shaders = self.programs()
        with patch.dict('game_data.model_gen.converter.native.HAIR_PROGRAM_VERSIONS', {shaders: 1}):
            native = self.load()
        source = native['provenance']['material_sources'][1]['hair_program']
        self.assertEqual(source['status'], 'unverified-bone-layout')
        hair = self.document(native)['materials'][1]['extras']
        self.assertNotIn('atpNativeMane', hair)
        self.assertIn('atpNativeUVClock', hair)

    def test_changed_program_refreshes_model_without_invalidating_other_caches(self):
        shaders = self.programs()
        animation_cache = AnimationCache(self.folder / 'animations')
        texture_cache = TextureCache(self.folder / 'textures')

        def convert():
            return convert_native(self.folder / 'tiny.rk', self.folder / 'tiny.anim', self.folder / 'tiny.csv',
                                  ['move'], visible_meshes=['body', 'degenerate'], rest_name='rest',
                                  event_path=self.folder / 'tiny.xml', user_vector=self.controller,
                                  identity='SyntheticHair', model_filename='SyntheticHair',
                                  animation_cache=animation_cache, texture_cache=texture_cache)

        with patch.dict('game_data.model_gen.converter.native.HAIR_PROGRAM_VERSIONS', {shaders: 1}):
            before = convert().catalogue['models']['SyntheticHair']
            self.programs(fragment=b'changed fragment')
            after = convert().catalogue['models']['SyntheticHair']
        self.assertEqual(after['path'], before['path'])
        self.assertNotEqual(after['sha256'], before['sha256'])
        self.assertEqual(after['animations'], before['animations'])
        self.assertEqual(animation_cache.stats['memory_hits'], 1)
        self.assertEqual(texture_cache.misses, 1)
