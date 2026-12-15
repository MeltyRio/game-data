"""Visual world reward registered by the native Special_AI 2 controller.

The callback belongs to the game object rather than its reusable skeletal clip.
The audited client registers frame 90 (0x32f184) and emits six currency types
(0x339a14). Aurora supplies their animated sprites and particle artwork.
"""
from __future__ import annotations

from functools import cache
import hashlib
import io
import json
import math
from pathlib import Path
import re
import struct
from typing import TYPE_CHECKING
import warnings
from xml.etree import ElementTree as ET

import numpy as np
from luna_kit.pvr import PVR
from luna_kit.utils import image_has_alpha, put_alpha
from PIL import Image

from ..model_catalogue import resolve_animation
from ..model_paths import asset_path
from .converter.gltf import GLB
from .converter.native import NativeInputError, _rkm_fields, _sibling
from .native_emitter import MAX_PARTICLE_COUNT, particle_children, particle_values

if TYPE_CHECKING:
    from luna_kit.gameobjectdata import GameObjectData

ANIMATION = 'gen_interact_centre_01'
FRAME = 90
SHARDS = ('Loyalty', 'Kindness', 'Honesty', 'Generosity', 'Laughter', 'Magic')


class RewardSourceError(ValueError):
    """The shared artwork cannot be projected from this input package."""


def reward_models(native: GameObjectData, models: dict[str, dict], assets: Path,
                  animations: list[dict] | None = None) -> dict[str, float]:
    @cache
    def reaches_callback(path: str) -> bool:
        with (assets/path).open('rb') as stream:
            stream.seek(12)
            length, kind = struct.unpack('<I4s', stream.read(8))
            if kind != b'JSON':
                raise NativeInputError('Missing clip header: ' + path)
            clip = json.loads(stream.read(length))['extras']['atpClip']
        return clip['frameCount'] > FRAME

    result = {}
    for identity, pony in native.get('Pony', {}).items():
        if identity not in models or pony.get('AI', {}).get('Special_AI') != 2:
            continue
        clips = (resolve_animation(ref, animations) for ref in models[identity]['animations'])
        clip = next((entry for entry in clips if entry['id'] == ANIMATION), None)
        if clip and reaches_callback(clip['path']):
            raw_scale = pony.get('Model', {}).get('Scale', 0)
            try:
                scale = float(raw_scale) or 1
            except (TypeError, ValueError):
                scale = None
            if scale is None or not math.isfinite(scale) or scale <= 0:
                warnings.warn(f'Invalid reward model scale for {identity}: {raw_scale!r}', RuntimeWarning)
                continue
            result[identity] = scale
    return result


def attach_princess_rewards(native: GameObjectData, models: dict[str, dict], folder: Path,
                           assets: Path, output: Path, animations: list[dict] | None = None) -> dict[str, dict]:
    eligible = reward_models(native, models, assets, animations)
    if not eligible:
        return {}
    try:
        raw = reward_glb(native, folder)
    except (OSError, ValueError, KeyError, ET.ParseError) as error:
        raise RewardSourceError(str(error)) from error
    digest = hashlib.sha256(raw).hexdigest()
    path = asset_path(digest)
    (output/path).parent.mkdir(parents=True, exist_ok=True)
    (output/path).write_bytes(raw)
    common = {'animation': ANIMATION, 'frame': FRAME, 'path': path, 'bytes': len(raw), 'sha256': digest}
    rows = {}
    for identity, scale in eligible.items():
        ref = {**common, 'modelScale': scale}
        models[identity]['princessReward'] = ref
        rows[identity] = ref
    return rows


class RewardSprites:
    """One-module Aurora frames, with UVs in the sprite's logical atlas size."""
    def __init__(self, source: str) -> None:
        hex_id = r'(0x[\da-fA-F]+)'
        self.images = {int(i, 16): (Path(name.replace('\\', '/')).stem, [int(w), int(h)])
                       for i, name, w, h in re.findall(
                           r'^\s*IMAGE\s+' + hex_id + r'\s+"([^"]+)".*?size:\s*(\d+)\s*x\s*(\d+)', source, re.M)}
        self.modules = {int(i, 16): tuple(map(int, coords)) for i, *coords in re.findall(
            r'^\s*MD\s+' + hex_id + r'\s+MD_IMAGE\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)', source, re.M)}
        self.frames = {}
        self.names = {}
        for name, body in re.findall(r'^\s*FRAME\s+"([^"]+)"[^{]*\{([^}]+)}', source, re.M):
            match = re.fullmatch(r'\s*' + hex_id + r'\s+FM\s+' + hex_id + r'\s+(-?\d+)\s+(-?\d+)\s*', body)
            if match:
                fid, mid, x, y = match.groups()
                self.frames[int(fid, 16)] = (name, int(mid, 16), int(x), int(y))
                self.names[name] = int(fid, 16)
        self.animations = dict(re.findall(r'^\s*ANIM\s+"([^"]+)"[^{]*\{([^}]+)}', source, re.M))

    def frame(self, fid: int, dx: int = 0, dy: int = 0) -> tuple[str, list[int], dict]:
        name, mid, ox, oy = self.frames[fid]
        image, x, y, w, h = self.modules[mid]
        atlas, size = self.images[image]
        aw, ah = size
        if not (0 < w <= aw-x and 0 < h <= ah-y):
            raise NativeInputError('Reward sprite outside its logical atlas: ' + name)
        return atlas, size, {'name': name, 'rect': [x, y, w, h], 'offset': [ox+dx, oy+dy],
                             'uv': [x/aw, y/ah, (x+w)/aw, (y+h)/ah]}

    def animation(self, name: str) -> tuple[str, dict]:
        lines = self.animations[name].strip().splitlines()[1:]  # First line is the animation ID.
        frames = []
        atlas, size = None, None
        for line in lines:
            match = re.fullmatch(r'\s*AF\s+(0x[\da-fA-F]+)\s+(\d+)\s+(-?\d+)\s+(-?\d+)\s*', line)
            if not match:
                raise NativeInputError('Unsupported reward sprite transform: ' + name)
            fid, ticks, dx, dy = match.groups()
            image, size, frame = self.frame(int(fid, 16), int(dx), int(dy))
            if int(ticks) <= 0 or atlas is not None and image != atlas:
                raise NativeInputError('Unsupported reward sprite animation: ' + name)
            atlas = image
            frames.append({**frame, 'ticks': int(ticks)})
        if not frames:
            raise NativeInputError('Empty reward sprite animation: ' + name)
        return atlas, {'logicalSize': size, 'frames': frames, 'totalTicks': sum(f['ticks'] for f in frames),
                       'ticksPerSecond': 24, 'loop': True}


def _particle(folder: Path, name: str) -> tuple[str, dict]:
    root = ET.parse(_sibling(folder, name + '.particle')).getroot()
    texture, timing = root.find('Texture'), root.find('Timing')
    if texture is None or timing is None:
        raise NativeInputError('Missing reward emitter texture or timing: ' + name)
    mat = _rkm_fields(_sibling(folder, texture.attrib.pop('name') + '.rkm'))
    if mat.get('Shader') != 'rkshader_particle' or mat.get('BlendMode') != 'add' or mat.get('DepthTest') != '0':
        raise NativeInputError('Unsupported reward particle material: ' + name)
    count = int(timing.attrib['ParticleCount'])
    rate, life = float(timing.attrib['EmissionRate']), float(timing.attrib['Lifetime'])
    if not (count == -1 or 0 < count <= MAX_PARTICLE_COUNT) or not all(math.isfinite(n) and n > 0 for n in (rate, life)):
        raise NativeInputError('Invalid reward emitter timing: ' + name)
    # The native pool uses the ceiling of a float32 product (11.4.2a, 0x82214c).
    slots = math.ceil(float(np.float32(rate) * np.float32(life)))
    result = {'rate': rate, 'lifetime': life, 'particleCount': count, 'blend': mat['BlendMode'],
              'capacity': min(count, slots) if count > 0 else slots,
              'timeWarp': float(timing.get('TimeWarp', 1)), 'speed': float(timing.get('SpeedMultiplier', 1)),
              'force': particle_values(root.find('Force'), 'Force', list('xyzw')),
              'uv': particle_values(texture, 'Texture', ['u1', 'v1', 'u2', 'v2'])}
    for side in ('Min', 'Max'):
        deltas = particle_children(root.find(side), 'Delta0', 'Delta1')
        result[side.lower()] = [
            particle_values(node.find('Position'), 'Position', list('xyz')) + particle_values(node.find('Rotation'), 'Rotation', ['rot'])
            + particle_values(node.find('Colour'), 'Colour', list('rgba')) + particle_values(node.find('Size'), 'Size', list('xy'))
            for node in deltas]
    return mat['DiffuseTexture'], result


def _texture_png(folder: Path, name: str) -> bytes:
    pvr = folder/(name + '.pvr')
    if not pvr.is_file():
        with Image.open(_sibling(folder, name + '.png')) as source:
            image = source.convert('RGBA')
    else:
        image = PVR(str(_sibling(folder, pvr.name)), external_alpha=False).image
        alpha = folder/(name + '.alpha.pvr')
        if alpha.is_file() and not image_has_alpha(image):
            plane = PVR(str(_sibling(folder, alpha.name)), external_alpha=False).image
            if plane.size != image.size:
                raise NativeInputError('Incompatible reward texture alpha plane: ' + name)
            image = put_alpha(image, plane)
        image = image.convert('RGBA')
    output = io.BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


def reward_glb(native: GameObjectData, folder: Path) -> bytes:
    glb = GLB()
    del glb.document['accessors']
    glb.document.update(scene=0, scenes=[{}], images=[], textures=[], samplers=[
        {'magFilter': 9729, 'minFilter': 9729, 'wrapS': 33071, 'wrapT': 33071}])

    @cache
    def texture(name: str) -> int:
        try:
            png = _texture_png(folder, name)
        except (OSError, SyntaxError, AssertionError, struct.error, NotImplementedError) as error:
            raise NativeInputError(f'Cannot decode reward texture {name}: {error}') from error
        index = len(glb.document['images'])
        glb.document['images'].append({'bufferView': glb.view(png), 'mimeType': 'image/png'})
        glb.document['textures'].append({'source': index, 'sampler': 0})
        return index

    @cache
    def sprites(name: str) -> RewardSprites:
        return RewardSprites(_sibling(folder, name + '.sprite').read_text(encoding='utf-8-sig'))

    policy = ET.parse(_sibling(folder, 'global_defines.xml')).find('.//Princess')
    if policy is None:
        raise NativeInputError('Missing Princess declaration in global_defines.xml')
    count = int(policy.attrib['SpawnRewardCount'])
    shards = []
    for kind in SHARDS:
        identity = 'Consumable_Shard_' + kind
        graphic = native['Consumable'][identity]['Graphic']
        name, animation = sprites(graphic['Sprite']).animation(graphic['Frame'])
        shards.append({'id': identity, 'count': count, 'sprite': {**animation, 'texture': texture(name)},
                       'scale': {'nativeGraphic': float(graphic['Scale']) or .5, 'divideByCameraScale': True, 'maximum': 1.5}})
    firework_name, firework = _particle(folder, 'mlp_firework_burst')
    sparkle_name, sparkle = _particle(folder, 'coinidlesparkle')
    shadow_sprite = sprites('consumables')
    shadow_name, size, shadow = shadow_sprite.frame(shadow_sprite.names['shadow'])
    glb.document['extras'] = {'atpPrincessReward': {
        'revision': 'native-princess-reward-v1', 'coordinateSpace': 'native-world-2d',
        'anchor': {'reference': 'pony-position', 'offset': [0, -300], 'offsetScale': 'pony-model-scale'},
        'shards': shards, 'firework': {**firework, 'texture': texture(firework_name), 'scale': 1.5, 'ownerLifetime': 10},
        'sparkle': {**sparkle, 'texture': texture(sparkle_name), 'scale': 2, 'depthOffset': -1, 'anchor': 'shard-position'},
        'shadow': {**shadow, 'texture': texture(shadow_name), 'logicalSize': size, 'heightDivisor': 340,
                   'heightRatioClamp': [.01, 1], 'scaleMultiplier': 2.6, 'alpha': '1-heightRatio',
                   'scale': 'currencyScale*(1-heightRatio)*scaleMultiplier', 'anchor': 'shard-x-ground-y', 'depthOffset': .1},
        'lifecycle': {'autoRemoveSeconds': [10, 12], 'removal': 'instant', 'persistsAfterClip': True},
        'trajectory': {'directionX': [-1, 1], 'minimumAbsX': .5, 'directionY': [-.5, -1], 'normalizeDirection': True,
                       'speed': 170, 'timeScale': 4, 'gravityY': 130, 'horizontalMultiplier': .8,
                       'groundOffsetInteger': [-200, 199], 'bounceY': -.7, 'bounceX': .3, 'stopAfterBounces': 5,
                       'integration': 'semi-implicit-euler', 'rotation': 0, 'alpha': 1}}}
    return glb.finish()
