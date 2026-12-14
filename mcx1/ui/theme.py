# Wow theming :O
from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Callable

import customtkinter as ctk
from PIL import Image, ImageDraw

FONT = "Segoe UI"
MONO_FONT = "Consolas"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

EDITOR_BG = ("#ffffff", "#1e1e1e")
BAR_BG = ("#f3f3f3", "#252526")
BORDER = ("#e5e5e5", "#333333")
TEXT = ("#3b3b3b", "#cccccc")
MUTED_TEXT = ("#717171", "#858585")
ACCENT = ("#007acc", "#007acc")
BUTTON = ("#007acc", "#0e639c")
BUTTON_HOVER = ("#0062a3", "#1177bb")
BUTTON2 = ("#e5e5e5", "#3a3d41")
BUTTON2_HOVER = ("#d6d6d6", "#45494e")
STATUS_BG = ("#007acc", "#007acc")
STATUS_HOVER = ("#1f8ad2", "#1f8ad2")
ERROR_BG = ("#f8e3e3", "#5a1d1d")
ERROR_FG = ("#a1260d", "#f48771")
SCROLLBAR = ("#c1c1c1", "#424242")
SCROLLBAR_HOVER = ("#a8a8a8", "#4f4f4f")
WHITE = "#ffffff"

TABLE_COLORS = {
    "bg": EDITOR_BG,
    "alt": ("#fafafa", "#212121"),
    "fg": TEXT,
    "muted": MUTED_TEXT,
    "heading_bg": BAR_BG,
    "heading_active": ("#e8e8e8", "#2a2d2e"),
    "select": ("#0060c0", "#04395e"),
}

BADGES = {
    "dl": {"current": ("Downloaded", "#0e639c"), "outdated": ("Update available", "#a86b00")},
    "java": {"current": ("Converted", "#2d7d46"), "outdated": ("Converted · old", "#a86b00")},
}
SHORT_BADGES = {"Downloaded": "↓", "Update available": "↓", "Converted": "J", "Converted · old": "J"}
JOB_VERBS = {"download": "Downloading", "convert": "Converting"}
ROW_BAR_FILL = {"download": "#3794ff", "convert": "#4ec26b"}
JOB_COLORS = {"download": ACCENT, "convert": (ROW_BAR_FILL["convert"],) * 2}
ROW_BAR_TRACK = {"row": ("#d6d6d6", "#3c3c3c"), "selected": ("#4d8fd6", "#1f5f8f")}


def theme_index() -> int:
    return 1 if ctk.get_appearance_mode() == "Dark" else 0


def widget_scale(widget: Any) -> float:
    try:
        return ctk.ScalingTracker.get_widget_scaling(widget)
    except Exception:
        return 1.0


def flat_button(master: Any, text: str, command: Callable[[], None], primary: bool = True,
                width: int = 80) -> ctk.CTkButton:
    return ctk.CTkButton(master, text=text, command=command, width=width, height=24, corner_radius=0,
                         font=(FONT, 12), fg_color=BUTTON if primary else BUTTON2,
                         hover_color=BUTTON_HOVER if primary else BUTTON2_HOVER,
                         text_color=(WHITE, WHITE) if primary else TEXT,
                         text_color_disabled=("#c8c8c8", "#8a8a8a"))


def make_secondary(button: ctk.CTkButton) -> None:
    button.configure(fg_color=BUTTON2, hover_color=BUTTON2_HOVER, text_color=TEXT)


def status_item(master: Any, text: str = "", command: Callable[[], None] | None = None) -> ctk.CTkLabel:
    label = ctk.CTkLabel(master, text=text, font=(FONT, 11), text_color=WHITE, height=22,
                         fg_color="transparent", corner_radius=0)
    if command:
        label.configure(cursor="hand2")
        label.bind("<Button-1>", lambda _e: command())
        label.bind("<Enter>", lambda _e: label.configure(fg_color=STATUS_HOVER))
        label.bind("<Leave>", lambda _e: label.configure(fg_color="transparent"))
    return label


# --- world icons ---

ASSETS = Path(__file__).resolve().parent.parent / "assets"
PACK_ICON_PATH = ASSETS / "pack.png"
WINDOW_ICON_PATH = ASSETS / "icon.ico"
SUPERSAMPLE = 4


def load_pack_icon(size: int | None = None) -> Image.Image | None:
    try:
        with Image.open(PACK_ICON_PATH) as img:
            rgba = img.convert("RGBA")
    except (OSError, ValueError):
        return None
    return rgba.resize((size, size), Image.LANCZOS) if size else rgba


def decode_thumbnail(data: bytes) -> Image.Image:
    with Image.open(io.BytesIO(data)) as img:
        return img.convert("RGBA")


def _rgba(color: str, alpha: int = 255) -> tuple[int, int, int, int]:
    color = color.lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16), alpha


def make_spinner_frames(size: int, color: str, base: Image.Image | None = None,
                        count: int = 12) -> list[Image.Image]:
    if base is not None:
        dimmed = base.copy()
        dimmed.putalpha(dimmed.getchannel("A").point(lambda a: a * 45 // 100))
    big = size * SUPERSAMPLE
    pad = int(big * 0.27)
    width = max(SUPERSAMPLE * 2, int(big * 0.08))
    box = (pad, pad, big - pad, big - pad)
    track = (128, 128, 128, 70) if base is None else (255, 255, 255, 90)
    frames = []
    for i in range(count):
        im = Image.new("RGBA", (big, big), (0, 0, 0, 0))
        draw = ImageDraw.Draw(im)
        draw.ellipse(box, outline=track, width=width)
        start = i * (360 // count)
        draw.arc(box, start, start + 110, fill=_rgba(color), width=width)
        ring = im.resize((size, size), Image.LANCZOS)
        frames.append(Image.alpha_composite(dimmed, ring) if base is not None else ring)
    return frames


def make_placeholder(size: int, failed: bool = False, base: Image.Image | None = None) -> Image.Image:
    if base is not None and not failed:
        return base
    big = size * SUPERSAMPLE
    im = Image.new("RGBA", (big, big), (0, 0, 0, 0))
    inset = SUPERSAMPLE if base is not None else int(big * 0.08)
    ImageDraw.Draw(im).rectangle(
        (inset, inset, big - inset, big - inset),
        fill=None if base is not None else (128, 128, 128, 40),
        outline=(200, 80, 80, 170) if failed else (128, 128, 128, 110),
        width=SUPERSAMPLE * 2,
    )
    overlay = im.resize((size, size), Image.LANCZOS)
    return Image.alpha_composite(base, overlay) if base is not None else overlay
