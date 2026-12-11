"""Small intermediate representation and validated coordinate conversion.

Global poses become parent-local TRS in native coordinates. Serialization maps
native right, up and forward (+X, -Y, -Z) to glTF (-X, +Y, +Z).
"""
from collections.abc import Sequence
from dataclasses import dataclass
import hashlib
import json
import numpy as np
from numpy.typing import ArrayLike, NDArray
from .native_animation import NativeClip


COORDINATE_SYSTEM = 'glTF'
NATIVE_TO_GLTF = np.diag([-1., -1., -1., 1.])


def gltf_positions(native: ArrayLike) -> NDArray[np.float64]:
    # The -I basis negates positions and translations. Conjugating a rotation
    # by -I gives the same rotation, including for native quaternion sampling.
    return np.negative(native, dtype=np.float64)


class ConversionError(ValueError):
    pass


def require(condition: bool | np.bool_, message: str) -> None:
    if not condition:
        raise ConversionError(message)


@dataclass
class Rig:
    key: str
    parents: list[int]
    names: list[str]


@dataclass
class Model:
    name: str
    rig: Rig
    positions: np.ndarray
    texcoords: np.ndarray
    joints: np.ndarray
    weights: np.ndarray
    bind_global: np.ndarray
    rest_global: np.ndarray
    primitives: list[dict]
    materials: list[dict]
    scale: float = 1.0
    interactions: dict | None = None
    interaction_effects: dict | None = None
    wardrobe: dict | None = None


@dataclass
class Clip:
    name: str
    rig: Rig
    global_frames: np.ndarray
    fps: float
    # Preserve decoded model-space quaternion lengths: native NLERP normalizes
    # after mixing, so matrices alone cannot recover its fractional poses.
    native_translations: np.ndarray | None = None
    native_rotations_xyzw: np.ndarray | None = None


def rig_from_native(native: dict) -> Rig:
    parents = [bone['parent'] for bone in native['bones']]
    anim_source = native['provenance']['animation_sha256']
    # This token certifies a declared source library plus its indexed hierarchy,
    # never mere equal names or bone counts. Bind matrices are model-specific.
    signature = [COORDINATE_SYSTEM, anim_source, parents]
    key = hashlib.sha256(json.dumps(signature, separators=(',', ':')).encode()).hexdigest()
    names = [bone['name'] for bone in native['bones']]
    return Rig(key, parents, names)


def pose_matrices(translations: ArrayLike, rotations: ArrayLike) -> NDArray[np.float64]:
    t, q = np.asarray(translations, dtype=float), np.asarray(rotations, dtype=float)
    require(t.shape[:-1] == q.shape[:-1] and t.shape[-1] == 3 and q.shape[-1] == 4, 'Invalid pose shape')
    require(np.isfinite(t).all() and np.isfinite(q).all(), 'Non-finite pose')
    lengths = np.linalg.norm(q, axis=-1, keepdims=True)
    require(np.all(lengths > 0) and np.isfinite(lengths).all(), 'Degenerate quaternion')
    x, y, z, w = np.moveaxis(q / lengths, -1, 0)
    m = np.zeros((*t.shape[:-1], 4, 4))
    m[..., 0, 0] = 1 - 2*(y*y + z*z); m[..., 0, 1] = 2*(x*y-z*w); m[..., 0, 2] = 2*(x*z+y*w)
    m[..., 1, 0] = 2*(x*y+z*w); m[..., 1, 1] = 1-2*(x*x+z*z); m[..., 1, 2] = 2*(y*z-x*w)
    m[..., 2, 0] = 2*(x*z-y*w); m[..., 2, 1] = 2*(y*z+x*w); m[..., 2, 2] = 1-2*(x*x+y*y)
    m[..., :3, 3] = t; m[..., 3, 3] = 1
    return m


def local_trs(globals_: ArrayLike, parents: Sequence[int]) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    values = np.asarray(globals_, dtype=float)
    require(values.shape[-3:] == (len(parents), 4, 4), 'Pose/bone layout mismatch')
    require(np.isfinite(values).all(), 'Non-finite pose matrix')
    result = values.copy()
    for bone, parent in enumerate(parents):
        require(-1 <= parent < bone, 'Unsupported parent index/cycle')
        if parent >= 0:
            result[..., bone, :, :] = np.linalg.solve(values[..., parent, :, :], values[..., bone, :, :])
    require(np.allclose(result[..., 3, :], [0, 0, 0, 1], atol=1e-6), 'Non-affine pose')
    rotations = result[..., :3, :3]
    require(np.allclose(np.swapaxes(rotations, -1, -2) @ rotations, np.eye(3), atol=2e-5)
            and np.allclose(np.linalg.det(rotations), 1, atol=2e-5), 'Pose has scale, reflection or shear; unsupported in this prototype')
    # Symmetric Davenport matrices; largest eigenvectors are XYZW quaternions.
    r = rotations
    qmat = np.empty((*r.shape[:-2], 4, 4))
    qmat[..., 0, 0] = r[..., 0, 0]-r[..., 1, 1]-r[..., 2, 2]
    qmat[..., 0, 1] = qmat[..., 1, 0] = r[..., 0, 1]+r[..., 1, 0]
    qmat[..., 0, 2] = qmat[..., 2, 0] = r[..., 0, 2]+r[..., 2, 0]
    qmat[..., 0, 3] = qmat[..., 3, 0] = r[..., 2, 1]-r[..., 1, 2]
    qmat[..., 1, 1] = r[..., 1, 1]-r[..., 0, 0]-r[..., 2, 2]
    qmat[..., 1, 2] = qmat[..., 2, 1] = r[..., 1, 2]+r[..., 2, 1]
    qmat[..., 1, 3] = qmat[..., 3, 1] = r[..., 0, 2]-r[..., 2, 0]
    qmat[..., 2, 2] = r[..., 2, 2]-r[..., 0, 0]-r[..., 1, 1]
    qmat[..., 2, 3] = qmat[..., 3, 2] = r[..., 1, 0]-r[..., 0, 1]
    qmat[..., 3, 3] = np.trace(r, axis1=-2, axis2=-1)
    qmat /= 3
    _, vectors = np.linalg.eigh(qmat)
    q = vectors[..., -1].copy()
    q[q[..., 3] < 0] *= -1
    t = result[..., :3, 3]
    return t, q


def clip_from_native(row: NativeClip, rig: Rig) -> Clip:
    """Convert the declared global native poses to the model's exact rig."""
    frames = pose_matrices(row['translations'], row['rotations_xyzw'])
    require(frames.shape[-3] == len(rig.parents), 'Native clip/bone count mismatch')
    return Clip(row['name'], rig, frames, row['fps'],
                np.asarray(row['translations']), np.asarray(row['rotations_xyzw']))


def from_native(native: dict, *, identity: str, scale: float = 1.0, include_clips: bool = True) -> tuple[Model, list[Clip]]:
    used = sorted({int(v) for p in native['primitives'] for v in np.asarray(p['indices']).reshape(-1)})
    remap = {old: new for new, old in enumerate(used)}
    weights = np.asarray(native['weights'])[used].copy()
    rig = rig_from_native(native)
    joints = np.asarray(native['joints'])[used].copy()
    positions = np.asarray(native['positions'])[used].copy()
    bind = np.array([b['bind_global'] for b in native['bones']])
    rest = pose_matrices(native['rest']['translations'], native['rest']['rotations_xyzw'])[0]
    primitives = [{**p, 'indices': np.array([[remap[int(v)] for v in tri] for tri in p['indices']])} for p in native['primitives']]
    model = Model(identity, rig, positions, np.asarray(native['texcoords'])[used], joints, weights, bind, rest,
                  primitives, native['materials'], scale)
    clips = [clip_from_native(row, rig) for row in native['clips']] if include_clips else []
    return model, clips
