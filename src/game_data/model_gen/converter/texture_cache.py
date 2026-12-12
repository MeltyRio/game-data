"""Bounded, disposable disk cache of encoded native texture conversions.

Only PNG bytes survive a decode. Keys hash source content (including alpha),
conversion settings and decoder versions; paths and timestamps are not identity.
Cache I/O failure is a miss and cannot invalidate a successful native conversion.
"""
from __future__ import annotations

from collections.abc import Callable, Collection
from contextlib import nullcontext
from ctypes import c_int64
from functools import cache
import hashlib
import heapq
import io
from importlib import metadata
import json
from multiprocessing.sharedctypes import Synchronized
import os
from pathlib import Path
import struct
import tempfile

from PIL import Image, features

_HEADER = struct.Struct('>8s32sIIQ')
_MAGIC = b'ATPTEX02'
_MAX_ENTRY_BYTES = 64 * 1024 * 1024
_COUNTERS = ('hits', 'misses', 'writes', 'invalid_entries', 'io_errors')


def _decoder_fingerprint() -> str:
    versions = {name: metadata.version(name) for name in ('luna-kit', 'pillow', 'texture2ddecoder')}
    versions['luna-source'] = metadata.distribution('luna-kit').read_text('direct_url.json')
    versions['png-zlib'] = features.version_codec('zlib')
    return json.dumps(versions, sort_keys=True)


def _source_digest(path: Path) -> bytes:
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').digest()


class TextureCache:
    """One generation's handle to a persistent encoded-PNG cache directory."""

    def __init__(self, directory: str | Path, max_bytes: int = 512 * 1024 * 1024, *,
                 locks=(), shared_bytes: Synchronized | None = None, fixed_sources: bool = False) -> None:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            raise ValueError('Texture cache byte budget must be a nonnegative integer')
        self.directory = Path(directory)
        self.max_bytes = max_bytes
        self._decoder = _decoder_fingerprint()
        # A generator reads one fixed extraction. Standalone callers can edit sources between calls.
        self._source_digest = cache(_source_digest) if fixed_sources else _source_digest
        self._locks = locks
        self._cleanup_lock = shared_bytes.get_lock() if shared_bytes is not None else nullcontext()
        self._used_bytes = shared_bytes.get_obj() if shared_bytes is not None else c_int64(-1)
        self.hits = self.misses = self.writes = 0
        self.invalid_entries = self.io_errors = 0

    def take_updates(self) -> dict:
        counts = {name: getattr(self, name) for name in _COUNTERS}
        for name in counts:
            setattr(self, name, 0)
        return counts

    def merge_updates(self, updates: dict) -> None:
        for name, value in updates.items():
            setattr(self, name, getattr(self, name) + value)

    def _key(self, sources: tuple[Path, ...], settings: str) -> bytes:
        digest = hashlib.sha256()
        digest.update(json.dumps([1, self._decoder, settings, len(sources)]).encode())
        for path in sources:
            digest.update(self._source_digest(path))
        return digest.digest()

    def _read(self, path: Path, key: bytes) -> tuple[bytes, int, int] | None:
        try:
            with path.open('rb') as handle:
                if os.fstat(handle.fileno()).st_size > min(self.max_bytes, _MAX_ENTRY_BYTES):
                    raise ValueError('Cache entry exceeds its byte budget')
                magic, stored_key, width, height, length = _HEADER.unpack(handle.read(_HEADER.size))
                if magic != _MAGIC or stored_key != key or length > min(self.max_bytes, _MAX_ENTRY_BYTES):
                    raise ValueError('Invalid cache entry header')
                png = handle.read(length + 1)
            if len(png) != length:
                raise ValueError('Truncated texture cache entry')
            with Image.open(io.BytesIO(png)) as image:
                if image.format != 'PNG' or image.size != (width, height):
                    raise ValueError('Invalid cached PNG dimensions or format')
                image.verify()
        except FileNotFoundError:
            return None
        except OSError:
            self.io_errors += 1
            return None
        except (ValueError, SyntaxError, struct.error, Image.DecompressionBombError):
            self.invalid_entries += 1
            return None
        try:
            os.utime(path, None)  # Don't recreate a file evicted since the read.
        except OSError:
            self.io_errors += 1
        return png, width, height

    def _write(self, path: Path, key: bytes, result: tuple[bytes, int, int]) -> None:
        png, width, height = result
        size = _HEADER.size + len(png)
        if size > min(self.max_bytes, _MAX_ENTRY_BYTES):
            return
        temporary = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=self.directory, suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(_HEADER.pack(_MAGIC, key, width, height, len(png)))
                handle.write(png)
            with self._cleanup_lock:
                used = self._used_bytes.value
                # Count persisted entries on the first write. A damaged entry may have changed size.
                recount = used < 0 or used + size > self.max_bytes or path.exists()
                os.replace(temporary, path)
                temporary = None
                self.writes += 1
                if recount:
                    self._used_bytes.value = -1  # Retry the count after a failed cleanup.
                    self._used_bytes.value = self._prune()
                else:
                    self._used_bytes.value = used + size
        except OSError:
            self.io_errors += 1
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    self.io_errors += 1

    def _prune(self) -> int:
        entries = []
        total = 0
        for entry in self.directory.glob('*.pngcache'):
            try:
                stat = entry.stat()
            except FileNotFoundError:
                continue
            entries.append((stat.st_mtime_ns, entry, stat.st_size))
            total += stat.st_size
        if total <= self.max_bytes:
            return total
        heapq.heapify(entries)
        while total > self.max_bytes:
            _, entry, entry_size = heapq.heappop(entries)
            entry.unlink(missing_ok=True)
            total -= entry_size
        return total

    def get_or_decode(self, sources: Collection[Path], *, settings: str,
                      decode: Callable[[], tuple[bytes, int, int]]) -> tuple[bytes, int, int]:
        sources = tuple(Path(path) for path in sources)
        if not self.max_bytes:
            self.misses += 1
            return decode()
        try:
            key = self._key(sources, settings)
        except OSError:
            self.io_errors += 1
            self.misses += 1
            return decode()
        path = self.directory / (key.hex() + '.pngcache')
        locks = self._locks
        with locks[int.from_bytes(key, 'big') % len(locks)] if locks else nullcontext():
            cached = self._read(path, key)
            if cached is not None:
                self.hits += 1
                return cached
            self.misses += 1
            result = decode()
            self._write(path, key, result)
            return result
