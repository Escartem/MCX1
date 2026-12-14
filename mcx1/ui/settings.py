from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import app_data_dir

THEMES = ("Dark", "Light", "System")


def _path() -> Path:
    return app_data_dir() / "settings.json"


def load() -> dict[str, Any]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def get(key: str, default: Any = None) -> Any:
    return load().get(key, default)


def save(key: str, value: Any) -> None:
    data = load()
    data[key] = value
    try:
        _path().parent.mkdir(parents=True, exist_ok=True)
        _path().write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


def appearance() -> str:
    mode = get("appearance", "Dark")
    return mode if mode in THEMES else "Dark"


def save_appearance(mode: str) -> None:
    save("appearance", mode)
