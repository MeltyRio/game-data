"""The public native path, independent GLBs and uploader-safe catalogue."""
from pathlib import Path
import struct
import tempfile
import unittest

import numpy as np

from game_data.model_gen.converter import animation_glb, from_native, model_glb
from game_data.model_gen.converter.export import convert_native
from game_data.model_gen.converter.native import NativeInputError, load_native
from .test_converter import fixture, unpack

from native_fixture import write_fixture


def accessor(document, binary, index):
    item = document['accessors'][index]
    view = document['bufferViews'][item['bufferView']]
    dtype = {5126: '<f4', 5123: '<u2', 5125: '<u4'}[item['componentType']]
    width = {'SCALAR': 1, 'VEC2': 2, 'VEC3': 3, 'VEC4': 4, 'MAT4': 16}[item['type']]
    value = np.frombuffer(binary, dtype=dtype, count=item['count'] * width, offset=view['byteOffset'])
    value = value.reshape(item['count'], width)
    if item['type'] == 'MAT4':
        value = value.reshape(-1, 4, 4).transpose(0, 2, 1)
    return value


class ExportTests(unittest.TestCase):
    def test_wardrobe_reuses_equal_joint_indices_and_preserves_native_weights(self):
        model, _ = fixture()
        model.wardrobe = {'version': 1}
        panel = model.primitives[0]
        model.primitives = [{**panel, 'indices': np.array([[0, 2, 3]])},
                            {**panel, 'indices': np.array([[0, 1, 2]])}]
        # A nonzero joint in an unused slot survives only in the native attribute.
        model.joints[1, 1] = 1
        model.weights[1, 0] = .5
        doc, binary = unpack(model_glb(model))
        shared, distinct = [p['attributes'] for p in doc['meshes'][0]['primitives']]
        self.assertEqual(shared['JOINTS_0'], shared['_NATIVE_JOINTS'])
        self.assertNotEqual(distinct['JOINTS_0'], distinct['_NATIVE_JOINTS'])
        for attrs, rows in [(shared, [0, 2, 3]), (distinct, [0, 1, 2])]:
            self.assertNotEqual(doc['accessors'][attrs['WEIGHTS_0']]['bufferView'],
                                doc['accessors'][attrs['_NATIVE_WEIGHTS']]['bufferView'])
            np.testing.assert_array_equal(accessor(doc, binary, attrs['_NATIVE_JOINTS']), model.joints[rows])
            np.testing.assert_array_equal(accessor(doc, binary, attrs['_NATIVE_WEIGHTS']), model.weights[rows])
            np.testing.assert_array_equal(accessor(doc, binary, attrs['WEIGHTS_0']), [[1, 0, 0, 0]] * 3)
        np.testing.assert_array_equal(accessor(doc, binary, distinct['JOINTS_0']),
                                      [[0, 0, 0, 0], [0, 0, 0, 0], [1, 0, 0, 0]])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name) / 'native'
        write_fixture(self.folder)

    def tearDown(self):
        self.temp.cleanup()

    def load(self):
        return load_native(self.folder / 'flag.rk', self.folder / 'flag.anim', self.folder / 'flag.csv', ['wave'],
                           visible_meshes=['flag'], rest_name='rest', event_path=self.folder / 'flag.xml')

    def convert(self, **options):
        return convert_native(self.folder / 'flag.rk', self.folder / 'flag.anim', self.folder / 'flag.csv', ['wave'],
                              identity='Synthetic_Flag', visible_meshes=['flag'], rest_name='rest',
                              event_path=self.folder / 'flag.xml', **options)

    def test_packed_layouts_preserve_nonunit_rotations_and_native_positions_in_glb(self):
        anim = self.folder / 'flag.anim'
        header = bytearray(anim.read_bytes()[:92])
        (self.folder / 'flag.csv').write_text('rest,0,0,15\nwave,0,0,15\n')
        for kind, record, x, w in (
            (0, struct.pack('<8f', 0, 0, 0, .25, -2, 0, 0, 1), -2, .25),
            (2, struct.pack('<7h', -64, 0, 0, 8192, 0, 0, 0), -2.00006103515625, 8192/32767),
            (3, struct.pack('<4f3b', -2, 0, 0, .25, 0, 0, 0), -2, .25),
        ):
            with self.subTest(kind=kind):
                struct.pack_into('<II', header, 84, 1, kind)
                anim.write_bytes(header + 2 * record)
                bundle = self.convert()
                clip = bundle.catalogue['models']['Synthetic_Flag']['animations'][0]
                document, binary = unpack(bundle.files[clip['path']])
                sampling = document['extras']['atpClip']['nativeSampling']
                np.testing.assert_array_equal(accessor(document, binary, sampling['translations']),
                                              [[-x, 0, 0]] * 2)
                np.testing.assert_array_equal(accessor(document, binary, sampling['rotations']),
                                              [[0, 0, 0, np.float32(w)]] * 2)

    def test_small_invertible_bind_matrix_and_singular_matrix(self):
        path = self.folder / 'flag.rk'
        data = bytearray(path.read_bytes())
        offset = next(offset for tag, offset, _, _ in struct.iter_unpack('<4I', data[80:464]) if tag == 7)
        for i in (0, 5, 10):
            struct.pack_into('<f', data, offset + 12 + i * 4, 1e-5)
        path.write_bytes(data)
        bundle = self.convert()
        model = bundle.catalogue['models']['Synthetic_Flag']
        document, binary = unpack(bundle.files[model['path']])
        inverse = accessor(document, binary, document['skins'][0]['inverseBindMatrices'])
        np.testing.assert_allclose(inverse[0], np.diag([1e5, 1e5, 1e5, 1]))
        struct.pack_into('<f', data, offset + 12, 0)
        path.write_bytes(data)
        with self.assertRaisesRegex(NativeInputError, 'bind matrix'):
            self.convert()

    def test_native_two_joint_geometry_bind_uv_and_standalone_animation(self):
        native = self.load()
        model, clips = from_native(native, identity='Synthetic_Flag')
        bundle = self.convert()
        row = bundle.catalogue['models']['Synthetic_Flag']
        document, binary = unpack(bundle.files[row['path']])
        animation, _ = unpack(bundle.files[row['animations'][0]['path']])
        self.assertNotIn('animations', document)
        self.assertNotIn('meshes', animation)
        self.assertNotIn('images', animation)
        self.assertEqual(document['extras']['atpRig'], animation['extras']['atpRig'])
        self.assertEqual(row['rigKey'], document['extras']['atpRig']['key'])
        self.assertEqual(row['animations'][0]['duration'], 46 / 15)
        np.testing.assert_array_equal(native['bones'][1]['bind_global'], model.bind_global[1])
        np.testing.assert_array_equal(model.bind_global[1][:3, 3], [0, -1, 0])
        inv = accessor(document, binary, document['skins'][0]['inverseBindMatrices'])
        basis = np.diag([-1., -1., -1., 1.])
        np.testing.assert_allclose(basis @ model.bind_global @ basis @ inv, np.broadcast_to(np.eye(4), (2, 4, 4)))
        attrs = document['meshes'][0]['primitives'][0]['attributes']
        np.testing.assert_array_equal(accessor(document, binary, attrs['TEXCOORD_0']), model.texcoords)
        triangles = accessor(document, binary, document['meshes'][0]['primitives'][0]['indices']).reshape(-1, 3)
        np.testing.assert_array_equal(triangles, native['primitives'][0]['indices'])
        # Matrix skinning for the upper flag tip must actually move while root remains fixed.
        point = np.r_[accessor(document, binary, attrs['POSITION'])[-1], 1]
        posed = basis @ clips[0].global_frames[11, 1] @ basis @ inv[1] @ point
        self.assertGreater(abs(posed[0] - point[0]), .1)
        np.testing.assert_allclose(clips[0].global_frames[:, 0], np.broadcast_to(np.eye(4), (46, 4, 4)))


    def test_animation_with_a_different_bone_layout_is_rejected(self):
        path = self.folder / 'flag.anim'
        raw = bytearray(path.read_bytes())
        struct.pack_into('<I', raw, 80, 1)
        # Keep the source syntactically valid but with one joint instead of two.
        path.write_bytes(raw[:92] + b''.join(raw[92 + frame * 64:92 + frame * 64 + 32] for frame in range(46)))
        with self.assertRaisesRegex(NativeInputError, 'bone counts differ'):
            self.load()


    def test_native_right_up_forward_and_visible_faces(self):
        model, clip = fixture()
        model.scale = 2.
        model.positions[:, 2] = [1., 0, -1., 0]
        model.primitives.append({**model.primitives[0], 'name': 'rk', 'native_back_face': True})
        document, binary = unpack(model_glb(model))
        animation, _ = unpack(animation_glb(clip))

        for glb, scale in ((document, model.scale), (animation, 1.)):
            root = glb['nodes'][0]
            self.assertEqual(root['scale'], [scale] * 3)
            self.assertNotIn('rotation', root)
        primitives = document['meshes'][0]['primitives']
        positions = accessor(document, binary, primitives[0]['attributes']['POSITION'])
        np.testing.assert_array_equal(positions, -model.positions)
        np.testing.assert_allclose(document['nodes'][1]['translation'], -model.rest_global[0, :3, 3])
        for primitive, front_z in zip(primitives, (-1, 1), strict=True):
            indices = accessor(document, binary, primitive['indices']).ravel()[:3]
            a, b, c = positions[indices]
            self.assertEqual(np.sign(np.cross(b - a, c - a)[2]), front_z)

    def test_source_hash_not_bone_count_is_the_binding_key(self):
        first = self.convert().catalogue['models']['Synthetic_Flag']['rigKey']
        path = self.folder / 'flag.anim'
        raw = bytearray(path.read_bytes())
        struct.pack_into('<f', raw, 92 + 64 + 16, .2)
        path.write_bytes(raw)
        second = self.convert().catalogue['models']['Synthetic_Flag']['rigKey']
        self.assertNotEqual(first, second)


    def test_named_assets_preserve_every_glb_byte_and_reference_field(self):
        legacy = self.convert()
        named = self.convert(model_filename='Synthetic_Flag', animation_filenames=True)
        old = legacy.catalogue['models']['Synthetic_Flag']
        new = named.catalogue['models']['Synthetic_Flag']
        for before, after, name in [(old, new, 'Synthetic_Flag'),
                                   (old['animations'][0], new['animations'][0], 'wave')]:
            self.assertEqual(after['path'], (f'models/3d/{name}.glb' if name == 'Synthetic_Flag'
                                           else f"models/3d/anim/{after['sha256']}/{name}.glb"))
            self.assertEqual(named.files[after['path']], legacy.files[before['path']])
            for key in ('sha256', 'bytes', 'rigKey'):
                self.assertEqual(after[key], before[key])
        self.assertEqual(named.provenance, legacy.provenance)
        self.assertEqual(new['animations'][0]['id'], old['animations'][0]['id'])
        self.assertEqual(new['animations'][0]['duration'], old['animations'][0]['duration'])
        self.assertEqual(self.convert(), legacy, 'legacy remains the standalone API default')


if __name__ == '__main__':
    unittest.main()
