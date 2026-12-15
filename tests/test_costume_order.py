import ast
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from bootstrap import ROOT
from game_data.data_types.GameDataTypes import CostumeType, PonyType
from luna_kit.gameobjectdata import GameObject


class CostumeOrder(unittest.TestCase):
    def test_direct_and_implicit_variants_stay_with_their_set(self):
        # Load the real projection without the CLI and image conversion dependencies.
        source = ROOT/'src/game_data/transformer.py'
        cls = next(n for n in ast.parse(source.read_text()).body
                   if isinstance(n, ast.ClassDef) and n.name == 'Transformer')
        method = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'get_category_costume')
        scope = dict(CostumeType=CostumeType, track=lambda rows, **kwargs: rows)
        exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), 'exec'), scope)

        pony = PonyType(index=0, id='pony', costumes=['main', 'single', 'direct'])
        other = PonyType(index=1, id='other', costumes=['foreign'])
        objects = SimpleNamespace(pony=SimpleNamespace(objects={p.id: p for p in (pony, other)}),
                                  costume=SimpleNamespace(objects={}))
        sets = {k: GameObject(k, 'PonySet') for k in ('direct', 'single', 'main', 'implicit', 'foreign')}
        sets['main']['PonySet'] = {'SubSets': ['implicit', 'direct', 'foreign']}
        with tempfile.TemporaryDirectory() as folder:
            scope['get_category_costume'](SimpleNamespace(
                game_data=SimpleNamespace(game_objects=objects), gameObjectData={'PonySet': sets},
                game_objects_folder=Path(folder), translate_string=lambda _: {}, add_image=lambda *_: {}))

        self.assertEqual(pony.costumes, ['main', 'implicit', 'direct', 'single'])
        self.assertEqual(other.costumes, ['foreign'])
        self.assertEqual(objects.costume.objects['implicit'].pony, 'pony')
        self.assertEqual(objects.costume.objects['foreign'].pony, 'other')
