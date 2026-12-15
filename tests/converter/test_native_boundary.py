"""Explicit native sampler policy; source files and CSV timing are never repaired."""
from pathlib import Path
import builtins
import io
import struct
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from game_data.model_gen.converter.native import NativeInputError, load_model, load_native, read_model_mesh_names
from game_data.model_gen.converter.export import convert_native
from native_fixture import write_fixture


class NativeBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        write_fixture(self.folder)
        self.csv = self.folder/'flag.csv'

    def load(self, names, **kwargs):
        return load_native(self.folder/'flag.rk', self.folder/'flag.anim', self.csv, names,
                           visible_meshes=['flag'], rest_name='rest', events_absent=True, **kwargs)

    def write_animation(self, kind):
        records = []
        for frame in range(2):
            for bone in range(2):
                x = 10 * frame + bone
                if kind == 0:
                    row = struct.pack('<8f', 0, 0, 0, 1, x, 0, 0, 1)
                elif kind == 1:
                    row = struct.pack('<4f3h', x, 0, 0, 1, 0, 0, 0)
                else:
                    row = struct.pack('<4h3b', x, 0, 0, 32767, 0, 0, 0)
                records.append(row)
        (self.folder/'flag.anim').write_bytes(struct.pack('<8sII64sIII', b'RKFORMAT', 5, 2,
                                                        b'self_created', 2, 2, kind)+b''.join(records))


    def test_invalid_mesh_references_are_native_input_failures(self):
        path = self.folder/'flag.rk'
        valid = path.read_bytes()
        sections = {tag: (offset, count) for tag, offset, count, _ in
                    struct.iter_unpack('<4I', valid[80:80 + 24 * 16])}
        for position, kind, value, reason in [
            (sections[1][0] + 8, '<I', sections[2][1], 'material index.*range'),
            (sections[4][0], '<H', sections[3][1], 'face vertex index.*range'),
        ]:
            with self.subTest(reason=reason):
                raw = bytearray(valid)
                struct.pack_into(kind, raw, position, value)
                path.write_bytes(raw)
                with self.assertRaisesRegex(NativeInputError, reason):
                    self.load(['wave'])

    def test_converter_keeps_joint_and_nonempty_geometry_requirements(self):
        path = self.folder/'flag.rk'
        valid = path.read_bytes()
        sections = {tag: (offset, count) for tag, offset, count, _ in
                    struct.iter_unpack('<4I', valid[80:80 + 24 * 16])}
        for position, kind, value, reason in [
            (sections[17][0], '<B', sections[7][1], 'Invalid native joint'),
            (sections[1][0], '<I', 0, 'empty native triangles'),
        ]:
            with self.subTest(reason=reason):
                raw = bytearray(valid)
                struct.pack_into(kind, raw, position, value)
                path.write_bytes(raw)
                with self.assertRaisesRegex(NativeInputError, reason):
                    self.load(['wave'])

    def test_rk_is_opened_once_for_parsing_and_validation(self):
        path = self.folder/'flag.rk'
        with patch('builtins.open', wraps=builtins.open) as opened, patch('io.open', wraps=io.open) as io_opened:
            model = load_model(path)
        reads = [call for call in [*opened.call_args_list, *io_opened.call_args_list]
                 if str(call.args[0]) == str(path)]
        self.assertEqual(len(reads), 1)
        self.assertEqual([mesh.name for mesh in model.meshes], ['flag'])

    def test_mesh_name_discovery_keeps_luna_section_validation(self):
        path = self.folder/'flag.rk'
        valid = path.read_bytes()
        self.assertEqual(read_model_mesh_names(path), [mesh.name for mesh in load_model(path).meshes])
        names = next(80 + i * 16 for i in range(24)
                     if struct.unpack_from('<I', valid, 80 + i * 16)[0] == 16)
        for raw in (valid[:79], valid[:463],
                    valid[:names] + struct.pack('<4I', 16, len(valid), 1, 64) + valid[names + 16:]):
            with self.subTest(length=len(raw)):
                path.write_bytes(raw)
                with self.assertRaises(NativeInputError):
                    read_model_mesh_names(path)

    def test_rk_uses_lunas_declared_face_offsets(self):
        path = self.folder/'flag.rk'
        raw = bytearray(path.read_bytes())
        offset = next(offset for tag, offset, _, _ in
                      struct.iter_unpack('<4I', raw[80:464]) if tag == 1)
        struct.pack_into('<2I', raw, offset, 1, 3)
        path.write_bytes(raw)
        native = self.load(['wave'])
        self.assertEqual(native['primitives'][0]['indices'].tolist(), [[1, 3, 2]])

    def test_converter_keeps_skin_and_uv_requirements(self):
        path = self.folder/'flag.rk'
        valid = path.read_bytes()
        cases = []
        for tag in (7, 13, 17):
            raw = bytearray(valid)
            header = next(80 + i * 16 for i in range(24)
                          if struct.unpack_from('<I', raw, 80 + i * 16)[0] == tag)
            struct.pack_into('<4I', raw, header, 0, 0, 0, 0)
            cases.append((raw, f'section layout: {tag}'))
        attributes = next(80 + i * 16 for i in range(24)
                          if struct.unpack_from('<I', valid, 80 + i * 16)[0] == 13)
        for entries in ([0], [1026, 1026]):
            raw = bytearray(valid)
            struct.pack_into('<4I', raw, attributes, 13, len(raw), len(entries), len(entries) * 4)
            raw.extend(b''.join(struct.pack('<HBB', code, 12, 0) for code in entries))
            cases.append((raw, 'UV layout'))
        for raw, reason in cases:
            with self.subTest(reason=reason):
                path.write_bytes(raw)
                with self.assertRaisesRegex(NativeInputError, reason):
                    load_model(path)

    def test_tail_export_keeps_original_declared_duration_and_input_bytes(self):
        self.csv.write_text('rest,0,0,15\ntail,46,126,15\n')
        before = {p.name:p.read_bytes() for p in self.folder.iterdir() if p.is_file()}
        bundle = convert_native(self.folder/'flag.rk',self.folder/'flag.anim',self.csv,['tail'],
                                identity='Synthetic_Flag',visible_meshes=['flag'],rest_name='rest',
                                events_absent=True,frame_boundary='native-clamp')
        clip = bundle.catalogue['models']['Synthetic_Flag']['animations'][0]
        self.assertEqual(clip['duration'],81/15)
        self.assertEqual(before,{p.name:p.read_bytes() for p in self.folder.iterdir() if p.is_file()})

    def test_native_clamp_charges_only_the_tail_of_a_source_backed_clip(self):
        source = self.folder / 'flag.anim'
        original = source.read_bytes()
        header = bytearray(original[:92])
        struct.pack_into('<I', header, 84, 10_001)
        # Two joints with eight float32 components per joint and frame.
        first, second = original[92:156], original[156:220]
        source.write_bytes(header + first * 10_000 + second)
        names = [f'action{i}' for i in range(50)]
        rows = [f'{name},0,9999,15' for name in names]
        self.csv.write_text('\n'.join(['rest,0,0,15', *rows, 'whole,0,10000,15', 'tail,0,10002,15']))
        native = self.load([*names, 'whole', 'tail'], frame_boundary='native-clamp')
        whole, tail = native['clips'][-2:]
        self.assertTrue(np.shares_memory(whole['translations'], native['clips'][0]['translations']))
        self.assertEqual(len(whole['translations']), 10_001)
        self.assertEqual(len(tail['translations']), 10_003)
        self.assertFalse(np.array_equal(whole['rotations_xyzw'][0], whole['rotations_xyzw'][-1]))
        for key in ('translations', 'rotations_xyzw'):
            np.testing.assert_array_equal(tail[key][-2:], whole[key][[-1, -1]])
        declared = native['provenance']['native_frame_boundary']['clips']
        self.assertEqual([row['clamped_samples'] for row in declared], [0] * 51 + [2])

    def test_a_low_joint_count_can_repeat_more_than_10000_tail_frames(self):
        self.csv.write_text('rest,0,0,15\ntail,46,10046,15\n')
        tail = self.load(['tail'], frame_boundary='native-clamp')['clips'][0]
        self.assertEqual(len(tail['translations']), 10_001)
        np.testing.assert_array_equal(tail['translations'][0], tail['translations'][-1])

    def test_only_selected_emitted_tails_count_toward_the_joint_frame_budget(self):
        self.csv.write_text('rest,0,2000000000,15\nfirst,44,47,15\nsecond,45,46,15\n')
        with patch('game_data.model_gen.converter.native.MAX_CLAMPED_JOINT_FRAMES', 4):
            self.assertEqual(len(self.load(['first'], frame_boundary='native-clamp')['clips']), 1)
            with self.assertRaisesRegex(NativeInputError, 'clamped joint-frame'):
                self.load(['first', 'second'], frame_boundary='native-clamp')
        self.csv.write_text('rest,0,0,15\ntail,46,2000000000,15\n')
        with self.assertRaisesRegex(NativeInputError, 'clamped joint-frame'):
            self.load(['tail'], frame_boundary='native-clamp')


if __name__ == '__main__':
    unittest.main()
