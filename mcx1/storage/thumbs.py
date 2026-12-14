from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Callable

import httpx

from . import cache
from ..xbox.auth import Session, sign_in
from ..xbox.api import BlobManifest, GameTitle, World, download_atom, get_blob_manifest

THUMB_ATOM = "THUMB"

_lock = threading.Lock()


def _read_entry(world: World) -> dict[str, Any] | None:
    entry = cache.store.world(world.file_name)
    if not isinstance(entry, dict) or not isinstance(entry.get("atoms"), dict):
        return None
    if entry.get("etag") != world.etag:
        return None  # world changed in the cloud since this entry was cached
    return entry


def find_thumb_atom(atoms: dict[str, str]) -> str | None:
    if THUMB_ATOM in atoms:
        return atoms[THUMB_ATOM]
    for name, atom_id in atoms.items():
        if name.upper() == THUMB_ATOM:
            return atom_id
    return None


class NeedsSession(Exception):
    # Cache miss + expired session
    pass


def get_manifest(
    client: httpx.Client,
    get_session: Callable[[], Session | None],
    title: GameTitle,
    world: World,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, Any]:

    cached = _read_entry(world)
    if cached is not None:
        return cached
    session = get_session()
    if session is None:
        raise NeedsSession()
    manifest: BlobManifest = get_blob_manifest(client, session, title, world.file_name, is_cancelled)
    entry = {
        "display_name": world.display_name,
        "etag": world.etag,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "atoms": manifest.atoms,
        "raw_manifest": manifest.raw,
    }
    with _lock:
        cache.store.put_world(world.file_name, entry)  # a new manifest drops the old thumbnail
    return entry


def cached_atom_count(world: World) -> int | None:
    cached = _read_entry(world)
    return len(cached["atoms"]) if cached else None


def get_thumbnail(
    client: httpx.Client,
    get_session: Callable[[], Session | None],
    title: GameTitle,
    world: World,
    is_cancelled: Callable[[], bool] = lambda: False,
) -> bytes | None:
    entry = get_manifest(client, get_session, title, world, is_cancelled)
    atom_id = find_thumb_atom(entry["atoms"])
    if atom_id is None:
        return None
    if entry.get("thumb_atom") == atom_id and isinstance(entry.get("thumb"), bytes):
        return entry["thumb"]

    if is_cancelled():
        return None
    session = get_session()
    if session is None:
        raise NeedsSession()
    data = download_atom(client, session, title, atom_id, is_cancelled)
    with _lock:
        current = _read_entry(world) or entry
        if current.get("atoms") == entry["atoms"]:
            current["thumb_atom"] = atom_id
            cache.store.put_world(world.file_name, current, thumb=data)
    return data


def make_session_provider(client: httpx.Client, session: Session | None) -> Callable[[], Session | None]:
    lock = threading.Lock()
    state: dict[str, Any] = {"session": session, "refreshed": False}

    def get_session() -> Session | None:
        with lock:
            current = state["session"]
            if current and not current.xsts.is_expired():
                return current
            if state["refreshed"]:
                return None
            state["refreshed"] = True
            try:
                state["session"] = sign_in(client, on_device_code=lambda _c: None, allow_interactive=False)
            except Exception:
                state["session"] = None
            return state["session"]

    return get_session
