"""The reviewed PonyBook dizzy emitter, using Luna for native materials/textures.

This is deliberately not a general particle importer. Other event names, sound,
scene callbacks, controllers and position modes require their own evidence.
The original event anchors this finite world-2D burst at the model origin, not
at a guessed head bone. The viewer billboards that plane around the same origin.
"""
from __future__ import annotations

import io
import math
import struct
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree as ET

from PIL import Image
from luna_kit.model.rk import parse_rkm
from luna_kit.pvr import PVR
from luna_kit.utils import image_has_alpha, put_alpha

from .converter.native import NativeInputError, _sibling

if TYPE_CHECKING:
    from .converter.texture_cache import TextureCache

DIZZY_EMITTER = 'mlp_arena_pony_defeat_02'
# ParticleCount is a signed 32-bit field in the native particle template.
MAX_PARTICLE_COUNT = (1 << 31) - 1


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise NativeInputError(message)


def particle_children(node: ET.Element | None, *names: str) -> list[ET.Element]:
    """Particle fields and numbered deltas are addressed by their XML names."""
    if node is None:
        raise NativeInputError('Missing native emitter section for ' + ', '.join(names))
    children = {child.tag: child for child in node}
    _check(len(node) == len(names) and children.keys() == set(names),
           'Unsupported native emitter fields in ' + node.tag)
    return [children[name] for name in names]


def particle_values(node: ET.Element | None, tag: str, fields: list[str]) -> list[float]:
    _check(node is not None and node.tag == tag and not len(node)
           and set(node.attrib) == set(fields), 'Unsupported native emitter ' + tag)
    try:
        values = [float(node.attrib[key]) for key in fields]
    except ValueError as error:
        raise NativeInputError('Invalid native emitter number') from error
    _check(all(map(math.isfinite, values)), 'Non-finite native emitter value')
    return values


def parse_dizzy_particle(raw: bytes) -> tuple[str, dict]:
    """Retain native numeric values; reject layouts not verified by this player."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as error:
        raise NativeInputError('Malformed native emitter XML') from error
    _check(root.tag == 'ParticleTemplate' and not root.attrib, 'Unsupported native emitter template')
    texture, timing, force_node, minimum, maximum = particle_children(root, 'Texture', 'Timing', 'Force', 'Min', 'Max')
    _check(not len(texture) and
           set(texture.attrib) == {'name', 'u1', 'v1', 'u2', 'v2'},
           'Unsupported native emitter texture')
    material = texture.get('name')
    _check(bool(material) and Path(material).name == material and '/' not in material and '\\' not in material,
           'Invalid native emitter material name')
    texture.attrib.pop('name')
    uv = particle_values(texture, 'Texture', ['u1', 'v1', 'u2', 'v2'])
    _check(all(0 <= n <= 1 for n in uv) and uv[0] < uv[2] and uv[1] < uv[3],
           'Invalid native emitter UV')
    rate, lifetime, count, warp, speed = particle_values(timing, 'Timing',
        ['EmissionRate', 'Lifetime', 'ParticleCount', 'TimeWarp', 'SpeedMultiplier'])
    _check(rate == -1 and count.is_integer() and 0 < count <= MAX_PARTICLE_COUNT and
           lifetime > 0 and warp > 0 and speed > 0,
           'Unsupported native emitter timing')
    force = particle_values(force_node, 'Force', ['x', 'y', 'z', 'w'])
    _check(force == [0, 0, 0, 0], 'Unreviewed dizzy emitter force')
    result = dict(rate=rate, count=int(count), lifetime=lifetime, timeWarp=warp,
                  speed=speed, force=force, uv=uv)
    for parent in (minimum, maximum):
        side = parent.tag
        _check(not parent.attrib, 'Unsupported native emitter segments')
        rows, portions, modes = [], [], []
        for node in particle_children(parent, 'Delta0', 'Delta1', 'Delta2'):
            _check(not node.attrib, 'Unsupported native emitter segment fields')
            position, rotation, colour, size, time = particle_children(node, 'Position', 'Rotation', 'Colour', 'Size', 'Time')
            xyz_mode = particle_values(position, 'Position', ['x', 'y', 'z', 's'])
            _check(xyz_mode[2] == 0, 'Unreviewed native emitter depth')
            rows.append(xyz_mode[:3] + particle_values(rotation, 'Rotation', ['rot']) +
                        particle_values(colour, 'Colour', list('rgba')) + particle_values(size, 'Size', ['x', 'y']))
            portions.extend(particle_values(time, 'Time', ['portion']))
            modes.append(xyz_mode[3])
        _check(modes == [5, 6, 6] and portions[0] == 0 and all(x > 0 for x in portions[1:]),
               'Unreviewed dizzy emitter position/time profile')
        _check(all(all(0 <= n <= 1 for n in row[4:8]) and all(n > 0 for n in row[8:]) for row in rows),
               'Invalid native emitter colour/size')
        if side == 'Max':
            _check(result['portions'] == portions, 'Mismatched native emitter segment durations')
            _check(all(a <= b for low, high in zip(result['min'], rows) for a, b in zip(low, high)),
                   'Reversed native emitter ranges')
        result.update({side.lower(): rows, 'portions': portions, 'positionModes': [5, 6, 6]})
    return material, result


def _read_native_emitter(folder: str | Path, name: str, *,
                         texture_cache: TextureCache | None = None) -> tuple[dict, bytes, list[str]]:
    """Return (JSON profile without texture index, PNG bytes, private sources)."""
    _check(name == DIZZY_EMITTER, 'Unsupported native emitter: ' + str(name))
    folder = Path(folder)
    source = _sibling(folder, name + '.particle')
    raw = source.read_bytes()
    material_name, particle = parse_dizzy_particle(raw)
    material_path = _sibling(folder, material_name + '.rkm')
    material = parse_rkm(str(material_path))
    _check(material.Shader == 'rkshader_particle' and material.BlendMode == 'add' and
           not material.DepthTest and not material.DepthWrite and material.ClampMode == 'RK_REPEAT',
           'Unsupported native emitter material state')
    _check(not material.UseMipmaps and not material.MaterialTemplateType and not material.UserVector0_0,
           'Unreviewed native emitter material controller')
    path = _sibling(folder, material.DiffuseTexture + ('.png' if material.NoCompress else '.pvr'))
    sources = [source, material_path, path]
    alpha_path, alpha_error = None, None
    if not material.NoCompress:
        candidate = path.with_name(path.stem + '.alpha.pvr')
        try:
            if candidate.exists() or candidate.is_symlink():
                alpha_path = _sibling(folder, candidate.name)
                sources.append(alpha_path)
        except (OSError, ValueError) as error:
            # Keep primary decode errors ahead of invalid sidecar errors.
            alpha_error = error

    def decode_texture() -> tuple[bytes, int, int]:
        if material.NoCompress:
            with Image.open(path) as image:
                _check(image.format == 'PNG', 'Emitter texture must be PNG')
                image = image.convert('RGBA')
        else:
            image = PVR(str(path), external_alpha=False).image
            _check(image is not None, 'Missing native emitter decoded image')
            if alpha_error is not None:
                raise alpha_error
            if alpha_path is not None and not image_has_alpha(image):
                alpha = PVR(str(alpha_path), external_alpha=False).image
                _check(alpha is not None and alpha.size == image.size, 'Invalid emitter alpha image')
                image = put_alpha(image, alpha)
            image = image.convert('RGBA')
        output = io.BytesIO()
        image.save(output, format='PNG')
        return output.getvalue(), image.width, image.height

    if texture_cache is None or alpha_error is not None:
        png, _, _ = decode_texture()
    else:
        png, _, _ = texture_cache.get_or_decode(sources[2:],
            settings=f'emitter-png-v1/no-compress={material.NoCompress}/strict-png/external-alpha=false/embedded-preferred/strict-alpha-size/RGBA/pillow-default',
            decode=decode_texture)
    profile = {'version': 1, 'coordinateSpace': 'native-world-2d', 'anchor': 'model-origin',
               'particle': {**particle, 'blend': 'add'}}
    provenance = [p.name for p in sources]
    return profile, png, provenance


def load_native_emitter(folder: str | Path, name: str, *,
                        texture_cache: TextureCache | None = None) -> tuple[dict, bytes, list[str]]:
    """Treat a failed optional effect closure as unsupported, never as no event."""
    try:
        return _read_native_emitter(folder, name, texture_cache=texture_cache)
    except NativeInputError:
        raise
    except (OSError, ValueError, TypeError, AssertionError, struct.error, NotImplementedError) as error:
        raise NativeInputError('Native emitter dependency could not be decoded: ' + str(error)) from error
