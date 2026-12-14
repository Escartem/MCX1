import os
from pathlib import Path

__version__ = "0.1.0"
APP_DIR_NAME = "MCX1"


def app_data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home()) / APP_DIR_NAME
