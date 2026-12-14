"""Custom format for this project (.mcxw)

Layout (little-endian):

    header   b"MCXW", u16 version, u16 type
    entries  each entry's raw bytes, back to back
    index    zlib-compressed msgpack map: the pack's metadata, with its entry table
                 atoms: {name: {offset, size, crc[, id]}}
    footer   u64 index offset, u32 index length, b"MCXW"

Types:
    0  TYPE_WORLD   a downloaded world, its atom list and metadata
    1  TYPE_CACHE   the app cache, the world thumbnails and world list
    2  NONE         unused / deprecated
    3  TYPE_JAVA    a Java converted world, embeds world.zip and the conversion metadata

The index sits at the end so atoms can be streamed into the file as they download
"""

from __future__ import annotations

import os
import struct
import time
import zlib
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Iterator

import msgpack

MAGIC = b"MCXW"
VERSION = 1
TYPE_WORLD = 0
TYPE_CACHE = 1
TYPE_JAVA = 3
TYPE_NAMES = {TYPE_WORLD: "world", TYPE_CACHE: "cache", TYPE_JAVA: "java"}
HEADER = struct.Struct("<4sHH")
FOOTER = struct.Struct("<QI4s")
COPY_BLOCK = 1024 * 1024
MAX_INDEX = 64 * 1024 * 1024


class PackError(ValueError):
    # Something went wrong :(
    pass


class AtomSink:
    # eat the atoms away
    def __init__(self, fh: BinaryIO) -> None:
        self._fh = fh
        self.offset = fh.tell()
        self.size = 0
        self.crc = 0

    def write(self, data: bytes) -> None:
        self._fh.write(data)
        self.size += len(data)
        self.crc = zlib.crc32(data, self.crc)

    def reset(self) -> None:
        self._fh.seek(self.offset)
        self._fh.truncate()
        self.size = self.crc = 0


class PackWriter:
    def __init__(self, path: Path, pack_type: int = TYPE_WORLD) -> None:
        self.path = Path(path)
        self.pack_type = pack_type
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh: BinaryIO | None = self.path.open("wb")
        self._fh.write(HEADER.pack(MAGIC, VERSION, pack_type))
        self.atoms: dict[str, dict[str, Any]] = {}

    @contextmanager
    def atom(self, name: str, atom_id: str | None = None) -> Iterator[AtomSink]:
        if self._fh is None:
            raise PackError("pack already closed")
        if name in self.atoms:
            raise PackError(f"duplicate atom {name!r}")
        sink = AtomSink(self._fh)
        yield sink
        entry = {"offset": sink.offset, "size": sink.size, "crc": sink.crc}
        self.atoms[name] = {"id": atom_id, **entry} if atom_id is not None else entry

    def add_bytes(self, name: str, data: bytes, atom_id: str | None = None) -> None:
        with self.atom(name, atom_id) as sink:
            sink.write(data)

    def add_file(self, name: str, atom_id: str | None, src: Path) -> int:
        with self.atom(name, atom_id) as sink, Path(src).open("rb") as fh:
            while block := fh.read(COPY_BLOCK):
                sink.write(block)
        return self.atoms[name]["size"]

    def finish(self, meta: dict[str, Any]) -> None:
        fh = self._require()
        index_offset = fh.tell()
        index = zlib.compress(msgpack.packb({"v": VERSION, **meta, "atoms": self.atoms}, use_bin_type=True), 9)
        fh.write(index)
        fh.write(FOOTER.pack(index_offset, len(index), MAGIC))
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        self._fh = None

    def abort(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        self.path.unlink(missing_ok=True)

    def _require(self) -> BinaryIO:
        if self._fh is None:
            raise PackError("pack already closed")
        return self._fh


class PackReader:
    def __init__(self, path: Path, pack_type: int | None = TYPE_WORLD) -> None:
        self.path = Path(path)
        try:
            self._fh: BinaryIO | None = self.path.open("rb")
        except OSError as exc:
            raise PackError(f"cannot open {self.path.name}: {exc}") from exc
        try:
            self.pack_type, self.meta = _read_index(self._fh)
            if pack_type is not None and self.pack_type != pack_type:
                raise PackError(f"{self.path.name} is a {TYPE_NAMES.get(self.pack_type, self.pack_type)} pack, "
                                f"expected a {TYPE_NAMES.get(pack_type, pack_type)} pack")
        except BaseException:
            self.close()
            raise
        self.atoms: dict[str, dict[str, Any]] = self.meta["atoms"]

    def __enter__(self) -> "PackReader":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def names(self) -> list[str]:
        return list(self.atoms)

    def size(self, name: str) -> int:
        return int(self.atoms[name]["size"])

    def _blocks(self, name: str) -> Iterator[bytes]:
        entry = self.atoms[name]
        if self._fh is None:
            raise PackError("pack closed")
        self._fh.seek(entry["offset"])
        left, crc = entry["size"], 0
        while left:
            block = self._fh.read(min(COPY_BLOCK, left))
            if not block:
                raise PackError(f"atom {name!r} is truncated")
            crc = zlib.crc32(block, crc)
            left -= len(block)
            yield block
        if crc != entry["crc"]:
            raise PackError(f"atom {name!r} is damaged (CRC mismatch)")

    def stream(self, name: str) -> Iterator[bytes]:
        return self._blocks(name)

    def read(self, name: str) -> bytes:
        return b"".join(self._blocks(name))

    def copy_to(self, name: str, sink: AtomSink) -> None:
        try:
            for block in self._blocks(name):
                sink.write(block)
        except PackError:
            sink.reset()
            raise


def _read_index(fh: BinaryIO) -> tuple[int, dict[str, Any]]:
    head = fh.read(HEADER.size)
    if len(head) < HEADER.size:
        raise PackError("not a pack (too short)")
    magic, version, pack_type = HEADER.unpack(head)
    if magic != MAGIC:
        raise PackError("not a pack (bad magic)")
    if version != VERSION:
        raise PackError(f"unsupported pack version {version}")
    end = fh.seek(0, os.SEEK_END)
    if end < HEADER.size + FOOTER.size:
        raise PackError("pack truncated")
    fh.seek(end - FOOTER.size)
    index_offset, index_len, magic = FOOTER.unpack(fh.read(FOOTER.size))
    if magic != MAGIC or index_offset < HEADER.size or index_offset + index_len != end - FOOTER.size \
            or index_len > MAX_INDEX:
        raise PackError("pack index is damaged")
    fh.seek(index_offset)
    try:
        meta = msgpack.unpackb(zlib.decompress(fh.read(index_len)), raw=False)
    except (zlib.error, ValueError, msgpack.ExtraData, msgpack.FormatError, msgpack.StackError) as exc:
        raise PackError(f"pack index is unreadable: {exc}") from exc
    atoms = meta.get("atoms") if isinstance(meta, dict) else None
    if not isinstance(atoms, dict):
        raise PackError("pack index has no atom table")
    for name, a in atoms.items():
        if not (isinstance(a, dict) and isinstance(a.get("offset"), int) and isinstance(a.get("size"), int)
                and HEADER.size <= a["offset"] and a["offset"] + a["size"] <= index_offset):
            raise PackError(f"atom {name!r} lies outside the pack")
    meta.pop("v", None)
    return pack_type, meta


def read_meta(path: Path, pack_type: int = TYPE_WORLD) -> dict[str, Any] | None:
    try:
        with PackReader(path, pack_type) as reader:
            return reader.meta
    except PackError:
        return None


def replace(src: Path, dst: Path) -> None:
    for attempt in range(20):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.1)

