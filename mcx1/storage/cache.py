from __future__ import annotations

import atexit
import copy
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .. import app_data_dir
from ..xbox.api import GameTitle, World, WorldList
from . import mcxw

FLUSH_DELAY = 1.0


def cache_path() -> Path:
    return app_data_dir() / "cache.mcxw"


class _Store:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._loaded = False
        self._world_list: dict[str, Any] | None = None
        self._worlds: dict[str, dict[str, Any]] = {}
        self._thumbs: dict[str, bytes] = {}
        self._dirty = False
        self._generation = 0
        self._timer: threading.Timer | None = None

    # --- loading ---

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        path = cache_path()
        try:
            with mcxw.PackReader(path, mcxw.TYPE_CACHE) as reader:
                meta = reader.meta
                worlds = meta.get("worlds")
                self._worlds = {k: v for k, v in worlds.items() if isinstance(v, dict)} \
                    if isinstance(worlds, dict) else {}
                wl = meta.get("world_list")
                self._world_list = wl if isinstance(wl, dict) else None
                for name in reader.names():
                    try:
                        self._thumbs[name] = reader.read(name)
                    except mcxw.PackError:
                        self._worlds.get(name, {}).pop("thumb_atom", None)  # damaged
        except mcxw.PackError:
            if path.exists():
                path.unlink(missing_ok=True)  # unreadable

    # --- access ---

    def world_list(self) -> dict[str, Any] | None:
        with self._lock:
            self._ensure_loaded()
            return copy.deepcopy(self._world_list)

    def set_world_list(self, data: dict[str, Any]) -> None:
        with self._lock:
            self._ensure_loaded()
            self._world_list = copy.deepcopy(data)
            self._mark_dirty()

    def world(self, file_name: str) -> dict[str, Any] | None:
        with self._lock:
            self._ensure_loaded()
            entry = self._worlds.get(file_name)
            if entry is None:
                return None
            out = copy.deepcopy(entry)
            if file_name in self._thumbs:
                out["thumb"] = self._thumbs[file_name]
            return out

    def put_world(self, file_name: str, entry: dict[str, Any], thumb: bytes | None = None) -> None:
        entry = {k: v for k, v in entry.items() if k not in ("thumb", "file_name", "v")}
        with self._lock:
            self._ensure_loaded()
            if thumb is not None and entry.get("thumb_atom"):
                self._thumbs[file_name] = thumb
            else:
                entry.pop("thumb_atom", None)
                self._thumbs.pop(file_name, None)
            self._worlds[file_name] = copy.deepcopy(entry)
            self._mark_dirty()

    def clear(self) -> None:
        with self._lock:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            self._world_list = None
            self._worlds.clear()
            self._thumbs.clear()
            self._dirty = False
            self._generation += 1
            self._loaded = True
        with self._write_lock:
            cache_path().unlink(missing_ok=True)
            cache_path().with_name(cache_path().name + ".partial").unlink(missing_ok=True)

    # --- writing ---

    def _mark_dirty(self) -> None:
        self._dirty = True
        self._generation += 1
        if self._timer is None:
            self._timer = threading.Timer(FLUSH_DELAY, self._timer_flush)
            self._timer.daemon = True
            self._timer.start()

    def _timer_flush(self) -> None:
        with self._lock:
            self._timer = None
        self.flush()

    def flush(self) -> None:
        with self._write_lock:
            with self._lock:
                if not self._dirty:
                    return
                generation = self._generation
                meta: dict[str, Any] = {"worlds": copy.deepcopy(self._worlds)}
                if self._world_list is not None:
                    meta["world_list"] = copy.deepcopy(self._world_list)
                thumbs = dict(self._thumbs)
            path = cache_path()
            partial = path.with_name(path.name + ".partial")
            writer = mcxw.PackWriter(partial, mcxw.TYPE_CACHE)
            try:
                for name in sorted(thumbs):
                    writer.add_bytes(name, thumbs[name])
                writer.finish(meta)
                mcxw.replace(partial, path)
            except BaseException:
                writer.abort()
                raise
            with self._lock:
                if self._generation == generation:
                    self._dirty = False


store = _Store()


def flush() -> None:
    try:
        store.flush()
    except OSError:
        pass


atexit.register(flush)


def save_world_list(data: WorldList) -> None:
    store.set_world_list(asdict(data))


def load_world_list() -> WorldList | None:
    raw = store.world_list()
    try:
        return WorldList(
            title=GameTitle(**raw["title"]),
            worlds=[World(**w) for w in raw["worlds"]],
            refreshed_at=raw["refreshed_at"],
            gamertag=raw.get("gamertag", ""),
        )
    except (KeyError, TypeError):
        return None
