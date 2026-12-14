from __future__ import annotations

import hashlib
import re
import shutil
import threading
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from .. import app_data_dir, convert
from ..xbox.auth import Session
from ..xbox.api import Cancelled, GameTitle, World, download_atom_to_stream
from . import cache, mcxw
from .mcxw import PackError, PackReader, PackWriter
from .thumbs import NeedsSession, get_manifest

NOT_DOWNLOADED = "none"
UP_TO_DATE = "current"
OUTDATED = "outdated"

JAVA_VERSION = "1.12.2"
PACK_SUFFIX = ".mcxw"

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(file_name: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(file_name, threading.Lock())


def worlds_dir() -> Path:
    return app_data_dir() / "worlds"


PLATFORM = b"xb1"


def world_id(file_name: str) -> str:
    return hashlib.sha256(PLATFORM + file_name.encode("utf-8")).hexdigest()


def pack_path(file_name: str) -> Path:
    return worlds_dir() / f"{world_id(file_name)}{PACK_SUFFIX}"


def _partial(path: Path) -> Path:
    return path.with_name(path.name + ".partial")


def _remove_pack(pack: Path) -> None:
    for path in (pack, _partial(pack)):
        path.unlink(missing_ok=True)
    shutil.rmtree(_partial(pack.with_suffix("")), ignore_errors=True)


# --- reading ---


def _unix_ms(iso: str | None) -> int | None:
    # remote uses ISO-8601 UTC time
    if not iso:
        return None
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)?", iso.strip())
    if not m:
        return None
    dt = datetime.fromisoformat(m.group(1) + ("+00:00" if m.group(3) in (None, "Z") else m.group(3)))
    return int(dt.timestamp()) * 1000 + int((m.group(2) or "0")[:3].ljust(3, "0"))


def load_local(file_name: str) -> dict[str, Any] | None:
    meta = mcxw.read_meta(pack_path(file_name))
    return meta if meta is not None and meta.get("file_name") == file_name else None


def local_state(world: World, meta: dict[str, Any] | None = None) -> str:
    meta = meta if meta is not None else load_local(world.file_name)
    if meta is None:
        return NOT_DOWNLOADED
    return UP_TO_DATE if meta.get("etag") == world.etag else OUTDATED


def delete_local(file_name: str) -> None:
    _remove_pack(pack_path(file_name))
    _remove_pack(java_pack_path(file_name))


# --- download / update ---


def download_world(
    client: httpx.Client,
    get_session: Callable[[], Session | None],
    title: GameTitle,
    world: World,
    on_progress: Callable[[int, int, int, int], None] = lambda *_a: None,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    manifest = get_manifest(client, get_session, title, world, is_cancelled)
    atoms: dict[str, str] = manifest["atoms"]

    with _lock_for(world.file_name):
        final = pack_path(world.file_name)
        try:
            previous: PackReader | None = PackReader(final) if final.is_file() else None
        except PackError:
            previous = None  # damaged

        total = max(world.size, 1)
        done = 0
        writer = PackWriter(_partial(final))
        on_progress(0, total, 0, len(atoms))
        try:
            for index, (name, atom_id) in enumerate(sorted(atoms.items()), start=1):
                if is_cancelled():
                    raise Cancelled()
                old = previous.atoms.get(name) if previous else None
                with writer.atom(name, atom_id) as sink:
                    reused = False
                    if previous and old and old.get("id") == atom_id:
                        try:
                            previous.copy_to(name, sink)  # unchanged atom
                            reused = True
                            done += sink.size
                        except PackError:
                            pass  # damaged in the old pack
                    if not reused:
                        session = get_session()
                        if session is None:
                            raise NeedsSession()

                        def on_bytes(n: int) -> None:
                            nonlocal done
                            done += n
                            on_progress(done, max(total, done), index - 1, len(atoms))

                        download_atom_to_stream(client, session, title, atom_id, sink, on_bytes, is_cancelled)
                on_progress(done, max(total, done), index, len(atoms))

            meta = {
                "file_name": world.file_name,
                "display_name": world.display_name,
                "etag": world.etag,
                "size": world.size,
                "client_file_time": world.client_file_time,
                "downloaded_at": datetime.now(timezone.utc).isoformat(),
                "downloaded_bytes": done,
            }
            raw = manifest.get("raw_manifest")
            if isinstance(raw, dict) and set(raw) - {"atoms"}:
                meta["raw_manifest"] = raw  # the atom ids are already in the atom table
            writer.finish(meta)
        except BaseException:
            writer.abort()
            raise
        finally:
            if previous:
                previous.close()
        mcxw.replace(_partial(final), final)
    return {**meta, "atoms": writer.atoms}


# --- Java conversion ---

JAVA_PLATFORM = b"java"
ZIP_ENTRY = "world.zip"
LOG_ENTRY = "conversion.log"


def java_root() -> Path:
    return app_data_dir() / "java"


def java_id(file_name: str) -> str:
    return hashlib.sha256(JAVA_PLATFORM + file_name.encode("utf-8")).hexdigest()


def java_pack_path(file_name: str) -> Path:
    return java_root() / f"{java_id(file_name)}{PACK_SUFFIX}"


def local_usage() -> int:
    total = 0
    for root in (worlds_dir(), java_root()):
        if root.is_dir():
            total += sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    cache_file = cache.cache_path()
    if cache_file.is_file():
        total += cache_file.stat().st_size
    return total


SKIPPED_KEYS = ("unreadable_chunks", "unreadable_regions", "oversized_chunks")


def skipped_chunks(record: dict[str, Any]) -> int:
    return sum(int(record.get(k) or 0) for k in SKIPPED_KEYS)


def load_conversion(file_name: str) -> dict[str, Any] | None:
    conv = mcxw.read_meta(java_pack_path(file_name), mcxw.TYPE_JAVA)
    if conv is None or conv.get("file_name") != file_name or ZIP_ENTRY not in (conv.get("atoms") or {}):
        return None
    return conv


def conversion_state(meta: dict[str, Any] | None, conv: dict[str, Any] | None) -> str:
    if meta is None or conv is None:
        return NOT_DOWNLOADED
    if conv.get("source_etag") != meta.get("etag") or converter_outdated(conv):
        return OUTDATED
    return UP_TO_DATE


def converter_outdated(conv: dict[str, Any]) -> bool:
    return int(conv.get("converter_version") or 1) < convert.CONVERTER_VERSION


_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def _java_folder_name(name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" .")[:60].strip(" .")
    if not clean or clean.upper().split(".")[0] in _RESERVED:
        clean = f"world_{clean}" if clean else "world"
    return clean


def _zip_world(world_dir: Path, root_name: str, dest: Path, is_cancelled: Callable[[], bool],
               on_file: Callable[[int, int], None]) -> None:
    files = sorted(p for p in world_dir.rglob("*") if p.is_file())
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.writestr(zipfile.ZipInfo(root_name + "/", time.localtime()[:6]), b"")
        for i, path in enumerate(files, start=1):
            if is_cancelled():
                raise convert.ConversionCancelled()
            zf.write(path, f"{root_name}/{path.relative_to(world_dir).as_posix()}")
            on_file(i, len(files))


def _write_java_pack(file_name: str, conv: dict[str, Any], zip_path: Path, log_text: str) -> None:
    final = java_pack_path(file_name)
    writer = PackWriter(_partial(final), mcxw.TYPE_JAVA)
    try:
        writer.add_file(ZIP_ENTRY, None, zip_path)
        writer.add_bytes(LOG_ENTRY, log_text.encode("utf-8"))
        writer.finish(conv)
    except BaseException:
        writer.abort()
        raise
    mcxw.replace(_partial(final), final)


def convert_local(
    file_name: str,
    on_progress: Callable[[float, str], None] = lambda f, t: None,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:
    meta = load_local(file_name)
    if meta is None:
        raise ValueError("this world is not downloaded")
    name = meta.get("display_name") or "world"
    folder = _java_folder_name(name)
    work = _partial(java_pack_path(file_name).with_suffix(""))  # java\<id>.partial\
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        lines: list[str] = []

        result = convert.convert_world(pack_path(file_name), work / "world",
                                       lambda f, t: on_progress(0.90 * f, t), is_cancelled,
                                       level_name=meta.get("display_name") or None, log=lines.append,
                                       last_played=_unix_ms(meta.get("client_file_time")))
        zip_path = work / ZIP_ENTRY
        _zip_world(work / "world", folder, zip_path, is_cancelled,
                   lambda i, n: on_progress(0.90 + 0.09 * i / max(n, 1), f"Zipping · file {i}/{n}"))
        on_progress(0.99, "Packing")
        conv = {
            "file_name": file_name,
            "display_name": meta.get("display_name"),
            "source_etag": meta.get("etag"),
            "converted_at": datetime.now(timezone.utc).isoformat(),
            "java_version": JAVA_VERSION,
            "converter_version": convert.CONVERTER_VERSION,
            "folder": folder,
            "zip_size": zip_path.stat().st_size,
            **result.to_json(),
        }
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        log_text = f"{stamp}  {name} -> {folder}\n" + "\n".join(lines) + "\n"
        _write_java_pack(file_name, conv, zip_path, log_text)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    on_progress(1.0, "Done")
    return load_conversion(file_name) or conv


def export_java(file_name: str, dest_dir: Path, overwrite: bool = False, as_zip: bool = True) -> Path:
    with PackReader(java_pack_path(file_name), mcxw.TYPE_JAVA) as reader:
        folder = reader.meta.get("folder") or "world"
        dest = Path(dest_dir) / (f"{folder}.zip" if as_zip else folder)
        if dest.exists() and not overwrite:
            raise FileExistsError(dest)
        part = Path(dest_dir) / f"{folder}.zip.part"
        try:
            with part.open("wb") as fh:
                for block in reader.stream(ZIP_ENTRY):  # CRC-checked
                    fh.write(block)
            if as_zip:
                mcxw.replace(part, dest)
                return dest
            staging = Path(dest_dir) / f"{folder}.partial"
            shutil.rmtree(staging, ignore_errors=True)
            try:
                with zipfile.ZipFile(part) as zf:
                    zf.extractall(staging)
                shutil.rmtree(dest, ignore_errors=True)
                mcxw.replace(staging / folder, dest)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
        finally:
            part.unlink(missing_ok=True)
    return dest


def delete_java(file_name: str) -> None:
    _remove_pack(java_pack_path(file_name))


def read_java_log(file_name: str) -> str | None:
    try:
        with PackReader(java_pack_path(file_name), mcxw.TYPE_JAVA) as reader:
            return reader.read(LOG_ENTRY).decode("utf-8", "replace")
    except (PackError, KeyError):
        return None


# --- debug export ---


def _atom_file_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "atom"


def export_atoms(file_name: str, dest_dir: Path, overwrite: bool = False) -> Path:
    meta = load_local(file_name)
    if meta is None:
        raise ValueError("this world is not downloaded")
    dest = Path(dest_dir) / f"{_java_folder_name(meta.get('display_name') or 'world')} (atoms)"
    if dest.exists() and not overwrite:
        raise FileExistsError(dest)
    partial = _partial(dest)
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    try:
        with PackReader(pack_path(file_name)) as reader:
            for name in sorted(reader.names()):
                with (partial / _atom_file_name(name)).open("wb") as fh:
                    for block in reader.stream(name):  # CRC-checked
                        fh.write(block)
        shutil.rmtree(dest, ignore_errors=True)
        mcxw.replace(partial, dest)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return dest
