"""Model-specific reward bindings and logical Aurora sprite coordinates."""
import json
from pathlib import Path
import tempfile
import unittest
from xml.etree import ElementTree as ET

from bootstrap import ROOT
from game_data.model_gen.converter.gltf import GLB
from game_data.model_gen.princess_reward import reward_models, RewardSprites, _particle


class PrincessRewardTests(unittest.TestCase):
    def test_world_callback_belongs_to_actor_and_reachable_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            animations = []
            for count in (90, 91):
                glb = GLB()
                glb.document['extras'] = {'atpClip': {'frameCount': count}}
                path = f'{count}.glb'
                (root/path).write_bytes(glb.finish())
                animations.append({'id': 'gen_interact_centre_01', 'path': path})
            native = {'Pony': {key: {'AI': {'Special_AI': ai}, 'Model': {'Scale': scale}}
                              for key, ai, scale in [('A', 2, 1.5), ('B', 1, 1.5), ('C', 2, 0)]}}
            models = {key: {'animations': [clip]} for key, clip in [('A', 1), ('B', 1), ('C', 0)]}
            self.assertEqual(reward_models(native, models, root, animations), {'A': 1.5})
            models['C']['animations'] = [1]
            for bad_scale in (-1, 'invalid'):
                native['Pony']['A']['Model']['Scale'] = bad_scale
                with self.subTest(scale=bad_scale), self.assertWarnsRegex(RuntimeWarning, 'scale.*A'):
                    self.assertEqual(reward_models(native, models, root, animations), {'C': 1})

    def test_reward_emitter_pool_covers_one_lifetime_up_to_its_finite_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'spark.rkm').write_text('Shader=rkshader_particle\nDepthTest=0\nBlendMode=add\nDiffuseTexture=spark\n')
            xml = ET.fromstring('<ParticleTemplate><Texture name="spark" u1="0" v1="0" u2="1" v2="1"/>'
                '<Timing EmissionRate="2.5" Lifetime="1"/><Force x="0" y="0" z="0" w="0"/></ParticleTemplate>')
            for side in ('Min', 'Max'):
                parent = ET.SubElement(xml, side)
                for tag in ('Delta0', 'Delta1'):
                    node = ET.SubElement(parent, tag)
                    for key, fields in [('Position', 'xyz'), ('Colour', 'rgba'), ('Size', 'xy'), ('Rotation', ['rot'])]:
                        ET.SubElement(node, key, {field: '1' for field in fields})
            for count, slots in [(-1, 3), (2, 2), (129, 3)]:
                xml.find('Timing').set('ParticleCount', str(count))
                (root/'burst.particle').write_bytes(ET.tostring(xml))
                with self.subTest(count=count):
                    self.assertEqual(_particle(root, 'burst')[1]['capacity'], slots)

    def test_sprite_uses_logical_atlas_and_both_offsets(self):
        sprite = RewardSprites('''
        IMAGE 0x0000 ".\\currency.png" // size: 1024 x 1024
        MD 0x1000 MD_IMAGE 0 256 128 64 32 "a"
        FRAME "a" { 0x2000 FM 0x1000 -14 -9 }
        ANIM "turn" {
            0x3000
            AF 0x2000 3 2 -1
        }''')
        atlas, clip = sprite.animation('turn')
        self.assertEqual(atlas, 'currency')
        self.assertEqual(clip['logicalSize'], [1024, 1024])
        self.assertEqual(clip['totalTicks'], 3)
        frame, = clip['frames']
        self.assertEqual(frame['offset'], [-12, -10])
        self.assertEqual(frame['uv'], [.25, .125, .3125, .15625])
