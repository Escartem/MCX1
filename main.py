import sys

if sys.version_info < (3, 10):
    sys.exit("Python 3.10 or newer is required.")

try:
    import cryptography  # noqa: F401
    import customtkinter  # noqa: F401
    import httpx  # noqa: F401
    import msgpack  # noqa: F401
    import numpy  # noqa: F401
    import PIL  # noqa: F401
except ImportError as exc:
    sys.exit(f"Missing dependency ({'Pillow' if exc.name == 'PIL' else exc.name}). Run: python -m pip install -r requirements.txt")

from mcx1.ui.app import run

if __name__ == "__main__":
    run()
