from __future__ import annotations

import os
import queue
import struct
import subprocess
import tempfile
import threading
import time
import webbrowser
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

import customtkinter as ctk
import httpx
from PIL import Image, ImageTk

from .. import convert
from ..storage import cache, downloads, thumbs
from ..xbox import api as xbox_api
from ..xbox import auth
from ..xbox.api import GameTitle, World, WorldList
from ..xbox.auth import DeviceCode, Session
from . import settings
from .formatting import (format_ago, format_bytes, format_created, format_local, is_special, parse_created,
                         parse_utc)
from .panel import WorldPanel
from .row_badges import RowBadges
from .theme import (ACCENT, BAR_BG, BORDER, EDITOR_BG, ERROR_BG, ERROR_FG, FONT, MONO_FONT, MUTED_TEXT, SCROLLBAR,
                    SCROLLBAR_HOVER, SPINNER, STATUS_BG, TABLE_COLORS, TEXT, WHITE, WINDOW_ICON_PATH,
                    decode_thumbnail, flat_button, load_pack_icon, make_placeholder, make_spinner_frames,
                    status_item, theme_index, widget_scale)

APP_NAME = "MCX1"
APP_TITLE = "MCX1 · Minecraft: Xbox One Edition worlds"
THUMB_WORKERS = 4
PROGRESS_INTERVAL = 0.1
THEME_ICONS = {"Dark": "☾", "Light": "☀", "System": "◐"}
COLUMNS = {"name": "World", "size": "Size", "saved": "Last saved", "created": "Created"}
COLUMN_WIDTHS = {"name": 300, "size": 110, "saved": 170, "created": 170}


def _spawn(target: Callable[..., None], *args: Any) -> None:
    threading.Thread(target=target, args=args, daemon=True).start()


def _throttled(send: Callable[..., None], is_last: Callable[..., bool]) -> Callable[..., None]:
    last = 0.0

    def call(*args: Any) -> None:
        nonlocal last
        now = time.monotonic()
        if now - last >= PROGRESS_INTERVAL or is_last(*args):
            last = now
            send(*args)

    return call


class App:
    def __init__(self, root: ctk.CTk) -> None:
        self.root = root
        self.events: queue.Queue[tuple[Callable[..., None], tuple[Any, ...]]] = queue.Queue()
        self.busy = False
        self.busy_label = ""
        self.spinner_index = 0
        self.cancel_requested = threading.Event()
        self.device_code: DeviceCode | None = None
        self.device_code_deadline = 0.0
        self.data: WorldList | None = None
        self.session: Session | None = None
        self.sort_column = "saved"
        self.sort_reverse = True

        # World icons: state per world file name ("loading" | "loaded" | "none" | "failed" | "offline")
        self.icon_px = 0
        self.thumb_state: dict[str, str] = {}
        self.thumb_etag: dict[str, str | None] = {}
        self.thumb_photos: dict[str, ImageTk.PhotoImage] = {}
        self.thumb_full: dict[str, Image.Image] = {}
        self.thumb_gen = 0
        self.thumb_cancel = threading.Event()
        self.thumb_total = 0
        self.thumb_done = 0
        self.thumb_errors: list[str] = []
        self.thumb_spin_index = 0
        self.thumb_animating = False
        self.spinner_frames: list[ImageTk.PhotoImage] = []
        self.row_ids: dict[str, str] = {}
        # Row badges
        self.local_badges: dict[str, tuple[str | None, str | None]] = {}
        self.cloud_total: int | None = None

        # Side panel and background jobs
        self.selected: str | None = None
        self.downloads: dict[str, dict[str, Any]] = {}  # live progress of a running download
        self.conversions: dict[str, dict[str, Any]] = {}  # live progress of a running Java conversion
        self.exports: set[str] = set()
        self.atom_exports: set[str] = set()
        self.export_zip_var = ctk.BooleanVar(value=bool(settings.get("export_zip", True)))
        self.export_dir: str | None = None

        root.title(APP_TITLE)

        if WINDOW_ICON_PATH.is_file():
            try:
                root.iconbitmap(str(WINDOW_ICON_PATH))
            except Exception:
                pass
        root.geometry("1040x720")
        root.minsize(820, 560)
        root.configure(fg_color=EDITOR_BG)

        self._build_ui()
        self._apply_table_style()

        self.data = cache.load_world_list()
        self.session = auth.load_session()
        self._show_account()
        self._render_worlds()
        self._set_status("Showing the cached world list. Click Refresh to update it." if self.data else "Ready.")

        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(100, self._drain_events)
        root.after(1000, self._tick)
        if self.session and not self.data:
            self.refresh()
        elif self.data:
            self._start_thumbnails()

    # --- layout ---

    def _build_ui(self) -> None:
        root = self.root

        toolbar = ctk.CTkFrame(root, fg_color=BAR_BG, corner_radius=0, height=36)
        toolbar.pack(fill="x")
        toolbar.pack_propagate(False)
        ctk.CTkLabel(toolbar, text=APP_NAME, font=(FONT, 12, "bold"),
                     text_color=TEXT).pack(side="left", padx=(12, 6))
        ctk.CTkLabel(toolbar, text="Minecraft: Xbox One Edition", font=(FONT, 12),
                     text_color=MUTED_TEXT).pack(side="left")
        right = ctk.CTkFrame(toolbar, fg_color="transparent")
        right.pack(side="right", padx=6)
        self.account_label = ctk.CTkLabel(right, text="", font=(FONT, 12), text_color=MUTED_TEXT)
        self.account_label.pack(side="left", padx=(0, 10))
        self.login_btn = flat_button(right, "Log in with Microsoft", self.login, width=150)
        self.refresh_btn = flat_button(right, "Refresh", self.refresh, width=96)
        self.logout_btn = flat_button(right, "Log out", self.logout, primary=False, width=70)

        self.bar_slot = ctk.CTkFrame(root, fg_color=BORDER, corner_radius=0, height=2)
        self.bar_slot.pack(fill="x")
        self.bar_slot.pack_propagate(False)
        self.progress = ctk.CTkProgressBar(self.bar_slot, mode="indeterminate", height=2, corner_radius=0,
                                           fg_color=BORDER, progress_color=ACCENT)

        self.error_frame = ctk.CTkFrame(root, fg_color=ERROR_BG, corner_radius=0)
        self.error_label = ctk.CTkLabel(self.error_frame, text="", text_color=ERROR_FG, font=(FONT, 12),
                                        justify="left", anchor="w", wraplength=900)
        self.error_label.pack(side="left", fill="x", expand=True, padx=12, pady=6)
        ctk.CTkButton(self.error_frame, text="✕", width=24, height=24, corner_radius=0, fg_color="transparent",
                      text_color=ERROR_FG, hover_color=ERROR_BG, command=self._hide_error).pack(side="right", padx=4)

        self._build_sign_in_panel()
        self._build_status_bar()

        # body
        body = ctk.CTkFrame(root, fg_color=EDITOR_BG, corner_radius=0)
        body.pack(fill="both", expand=True)
        self.panel = WorldPanel(body, self)
        self.table_frame = ctk.CTkFrame(body, fg_color=EDITOR_BG, corner_radius=0)
        self.table_frame.pack(side="left", fill="both", expand=True)
        self._build_table(self.table_frame)
        self._update_theme_item()

    def _build_sign_in_panel(self) -> None:
        self.code_frame = ctk.CTkFrame(self.root, fg_color=BAR_BG, corner_radius=0)
        left = ctk.CTkFrame(self.code_frame, fg_color="transparent")
        left.pack(side="left", fill="both", expand=True, padx=12, pady=8)
        self.code_hint = ctk.CTkLabel(left, text="", font=(FONT, 12), text_color=MUTED_TEXT, anchor="w")
        self.code_hint.pack(anchor="w")
        code_row = ctk.CTkFrame(left, fg_color="transparent")
        code_row.pack(anchor="w", fill="x")
        self.code_label = ctk.CTkLabel(code_row, text="", font=(MONO_FONT, 22, "bold"), text_color=ACCENT)
        self.code_label.pack(side="left")
        self.code_timer = ctk.CTkLabel(code_row, text="", font=(FONT, 11), text_color=MUTED_TEXT)
        self.code_timer.pack(side="left", padx=12)
        self.code_timer_bar = ctk.CTkProgressBar(left, height=2, corner_radius=0, fg_color=BORDER,
                                                 progress_color=ACCENT)
        self.code_timer_bar.pack(fill="x", pady=(2, 0))
        actions = ctk.CTkFrame(self.code_frame, fg_color="transparent")
        actions.pack(side="right", padx=12)
        flat_button(actions, "Open sign-in page", self._open_link, width=130).pack(side="left", padx=2)
        self.copy_btn = flat_button(actions, "Copy code", self._copy_code, primary=False, width=90)
        self.copy_btn.pack(side="left", padx=2)
        flat_button(actions, "Cancel", self._cancel_login, primary=False, width=70).pack(side="left", padx=2)

    def _build_status_bar(self) -> None:
        status = ctk.CTkFrame(self.root, fg_color=STATUS_BG, corner_radius=0, height=22)
        status.pack(side="bottom", fill="x")
        status.pack_propagate(False)
        self.spinner_label = status_item(status)
        self.spinner_label.configure(width=14)
        self.spinner_label.pack(side="left", padx=(8, 0))
        self.status_label = ctk.CTkLabel(status, text="", font=(FONT, 11), text_color=WHITE, anchor="w",
                                         height=22)
        self.status_label.pack(side="left", fill="x", expand=True, padx=(2, 8))
        self.theme_item = status_item(status, command=self._cycle_appearance)
        self.theme_item.pack(side="right", padx=(0, 4))
        self.stat_refresh = status_item(status)
        self.stat_size = status_item(status)
        self.stat_worlds = status_item(status)
        for item in (self.stat_refresh, self.stat_size, self.stat_worlds):
            item.pack(side="right", padx=6)

    def _build_table(self, frame: ctk.CTkFrame) -> None:
        self.tree = ttk.Treeview(frame, columns=tuple(COLUMNS), show=("tree", "headings"), selectmode="browse",
                                 style="Worlds.Treeview")
        self.badges = RowBadges(self)
        self.tree.heading("#0", text="")
        for col in COLUMNS:
            self.tree.heading(col, command=lambda c=col: self._sort_by(c), anchor="e" if col == "size" else "w")
        scroll = ctk.CTkScrollbar(frame, command=self.tree.yview, corner_radius=0, width=12, fg_color=EDITOR_BG,
                                  button_color=SCROLLBAR, button_hover_color=SCROLLBAR_HOVER)
        self.tree.configure(yscrollcommand=lambda *a: (scroll.set(*a), self.badges.schedule()))
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.base_row_px = 0
        self.tree.bind("<Configure>", lambda _e: (self.root.after_idle(self._fit_rows), self.badges.schedule()))
        self.tree.bind("<B1-Motion>", self.badges.schedule, add="+")
        self.tree.bind("<ButtonRelease-1>", self.badges.schedule, add="+")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Escape>", lambda _e: self.select(None))

        self.overlay = ctk.CTkFrame(frame, fg_color=EDITOR_BG, corner_radius=0)
        self.overlay_icon = ctk.CTkLabel(self.overlay, text="", font=(FONT, 28), text_color=MUTED_TEXT)
        self.overlay_icon.pack(pady=(0, 2))
        self.overlay_text = ctk.CTkLabel(self.overlay, text="", font=(FONT, 13), text_color=TEXT)
        self.overlay_text.pack()
        self.overlay_sub = ctk.CTkLabel(self.overlay, text="", font=(FONT, 12), text_color=MUTED_TEXT)
        self.overlay_sub.pack()

    def _apply_table_style(self) -> None:
        idx = theme_index()
        c = {k: v[idx] for k, v in TABLE_COLORS.items()}
        scale = widget_scale(self.tree)
        style = ttk.Style(self.root)
        style.theme_use("clam")

        style.configure("Worlds.Treeview", background=c["bg"], fieldbackground=c["bg"], foreground=c["fg"],
                        rowheight=self._fit_row_height(int(40 * scale)), borderwidth=0, relief="flat",
                        font=(FONT, -int(13 * scale)))
        style.configure("Worlds.Treeview.Heading", background=c["heading_bg"], foreground=c["muted"],
                        relief="flat", borderwidth=0, font=(FONT, -int(11 * scale)),
                        padding=(int(6 * scale), int(4 * scale)))
        for col, width in COLUMN_WIDTHS.items():
            self.tree.column(col, width=int(width * scale), minwidth=int(80 * scale), stretch=col == "name",
                             anchor="e" if col == "size" else "w")
        if not self.icon_px:
            self.icon_px = int(32 * scale)
            pack = load_pack_icon(self.icon_px)
            self.spinner_frames = [ImageTk.PhotoImage(f)
                                   for f in make_spinner_frames(self.icon_px, ACCENT[1], base=pack)]
            self.placeholder_photo = ImageTk.PhotoImage(make_placeholder(self.icon_px, base=pack))
            self.failed_photo = ImageTk.PhotoImage(make_placeholder(self.icon_px, failed=True, base=pack))
        icon_col = self.icon_px + int(16 * scale)
        self.tree.column("#0", width=icon_col, minwidth=icon_col, stretch=False, anchor="center")
        style.map("Worlds.Treeview.Heading", background=[("active", c["heading_active"])])
        style.map("Worlds.Treeview", background=[("selected", c["select"])], foreground=[("selected", WHITE)])
        style.layout("Worlds.Treeview", [("Worlds.Treeview.treearea", {"sticky": "nswe"})])
        self.tree.tag_configure("odd", background=c["alt"])
        self.tree.tag_configure("even", background=c["bg"])
        self.badges.schedule()

    def _fit_row_height(self, base: int) -> int:
        self.base_row_px = base
        children = self.tree.get_children()
        heading = next((box[1] for iid in children if (box := self.tree.bbox(iid))), None)
        if heading is None:
            return base
        available = self.tree.winfo_height() - heading
        if available < base:
            return base
        rows = available // base
        if len(children) < rows:
            return base
        return available // rows

    def _fit_rows(self) -> None:
        if not self.base_row_px:
            return
        height = self._fit_row_height(self.base_row_px)
        style = ttk.Style(self.root)
        if str(style.lookup("Worlds.Treeview", "rowheight")) != str(height):
            style.configure("Worlds.Treeview", rowheight=height)
        self.badges.schedule()

    def _cycle_appearance(self) -> None:
        themes = settings.THEMES
        mode = themes[(themes.index(settings.appearance()) + 1) % len(themes)]
        ctk.set_appearance_mode(mode)
        settings.save_appearance(mode)
        self._update_theme_item()
        self.root.after(50, self._apply_table_style)

    def _update_theme_item(self) -> None:
        mode = settings.appearance()
        self.theme_item.configure(text=f" {THEME_ICONS[mode]} {mode} ")

    # --- state rendering ---

    def _show_account(self) -> None:
        for btn in (self.login_btn, self.refresh_btn, self.logout_btn):
            btn.pack_forget()
        if self.session:
            self.account_label.configure(text=self.session.gamertag, text_color=TEXT)
            self.refresh_btn.pack(side="left", padx=(0, 4))
            self.logout_btn.pack(side="left")
        else:
            self.account_label.configure(text="not signed in", text_color=MUTED_TEXT)
            self.login_btn.pack(side="left")
        self._update_buttons()

    def _update_buttons(self) -> None:
        state = "disabled" if self.busy else "normal"
        for btn in (self.login_btn, self.refresh_btn, self.logout_btn):
            btn.configure(state=state)
        if not self.busy:
            self.login_btn.configure(text="Log in with Microsoft")
            self.refresh_btn.configure(text="Refresh")

    def _set_status(self, text: str) -> None:
        self.status_label.configure(text=text)

    def _render_headings(self) -> None:
        for col, text in COLUMNS.items():
            arrow = (" ▼" if self.sort_reverse else " ▲") if col == self.sort_column else ""
            pad = " " if col == "name" else ("   " if col in ("saved", "created") else "")
            self.tree.heading(col, text=pad + text + arrow + ("   " if col == "size" else ""))

    def _sorted_worlds(self, worlds: list[World]) -> list[World]:
        key = {
            "name": lambda w: w.display_name.lower(),
            "size": lambda w: w.size,
            "saved": lambda w: w.client_file_time or "",
            "created": lambda w: parse_created(w.file_name) or datetime.min,
        }[self.sort_column]
        out = sorted(worlds, key=key, reverse=self.sort_reverse)
        if self.sort_column == "created":
            out.sort(key=lambda w: parse_created(w.file_name) is None)
        return out

    def _render_worlds(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.row_ids.clear()
        self.badges.schedule()
        self._render_headings()

        if not self.data:
            for item in (self.stat_worlds, self.stat_size, self.stat_refresh):
                item.configure(text="")
            self.cloud_total = None
            self._update_overlay()
            self.select(None)
            return

        visible = self._visible_worlds()
        self.stat_worlds.configure(text=f"{len(visible)} worlds")
        self.cloud_total = sum(w.size for w in visible)
        self._update_sizes()
        self._update_refreshed_card()

        self.local_badges = {w.file_name: self._local_badge(w.file_name) for w in visible}
        for i, w in enumerate(self._sorted_worlds(visible)):
            self.row_ids[w.file_name] = self.tree.insert(
                "", "end",
                image=self._icon_for(w.file_name),
                values=(" " + w.display_name, format_bytes(w.size) + "   ",
                        "   " + format_local(parse_utc(w.client_file_time)), "   " + format_created(w.file_name)),
                tags=("odd" if i % 2 else "even",),
            )
        self._update_overlay()
        self.root.after_idle(self._fit_rows)
        self.badges.schedule()
        self.select(self.selected if self.selected in self.row_ids else None)

    def _local_badge(self, file_name: str) -> tuple[str | None, str | None]:
        world = self.world(file_name)
        meta = downloads.load_local(file_name) if world else None
        if world is None or meta is None:
            return None, None
        conv = downloads.load_conversion(file_name)
        return downloads.local_state(world, meta), downloads.conversion_state(meta, conv) if conv else None

    def _local_changed(self, file_name: str) -> None:
        self.local_badges[file_name] = self._local_badge(file_name)
        self.badges.schedule()
        self._update_sizes()
        self._refresh_panel(file_name)

    def _update_sizes(self) -> None:
        if self.cloud_total is None:
            return
        self.stat_size.configure(text=f"{format_bytes(self.cloud_total)} in cloud  ·  "
                                      f"{format_bytes(downloads.local_usage())} on this PC")

    def _update_overlay(self) -> None:
        if self.busy and not self._visible_worlds():
            self.overlay_icon.configure(text=SPINNER[self.spinner_index])
            self.overlay_text.configure(text=self.busy_label or "Loading...")
            self.overlay_sub.configure(text="This can take a few seconds.")
        elif not self.data:
            self.overlay_icon.configure(text="☁")
            self.overlay_text.configure(text="No world list yet")
            self.overlay_sub.configure(
                text="Click Refresh to fetch your worlds." if self.session else "Log in to see your cloud worlds."
            )
        elif not self._visible_worlds():
            self.overlay_icon.configure(text="∅")
            self.overlay_text.configure(text="No cloud worlds found")
            self.overlay_sub.configure(text="This account has no Minecraft: Xbox One Edition saves in the cloud.")
        else:
            self.overlay.place_forget()
            return
        self.overlay.place(relx=0, rely=0, relwidth=1, relheight=1)
        self.overlay.lift()

    def _update_refreshed_card(self) -> None:
        refreshed = parse_utc(self.data.refreshed_at) if self.data else None
        if refreshed:
            self.stat_refresh.configure(text=f"refreshed {format_ago(refreshed)}")

    def _sort_by(self, column: str) -> None:
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = column in {"size", "saved", "created"}
        self._render_worlds()

    def _show_error(self, message: str) -> None:
        self.error_label.configure(text=f"⚠  {message}")
        self.error_frame.pack(fill="x", after=self.bar_slot)

    def _hide_error(self) -> None:
        self.error_frame.pack_forget()

    # --- world icons ---

    def _icon_for(self, file_name: str) -> Any:
        state = self.thumb_state.get(file_name)
        if state == "loaded":
            return self.thumb_photos[file_name]
        if state == "loading":
            return self.spinner_frames[self.thumb_spin_index]
        if state == "failed":
            return self.failed_photo
        return self.placeholder_photo

    def _set_icon(self, file_name: str) -> None:
        iid = self.row_ids.get(file_name)
        if iid and self.tree.exists(iid):
            self.tree.item(iid, image=self._icon_for(file_name))

    def _cancel_thumbnails(self) -> None:
        self.thumb_cancel.set()
        self.thumb_gen += 1
        for name, state in self.thumb_state.items():
            if state == "loading":
                self.thumb_state[name] = "offline"
                self._set_icon(name)

    def _start_thumbnails(self) -> None:
        self._cancel_thumbnails()
        if not self.data:
            return
        cancel = self.thumb_cancel = threading.Event()

        todo: list[World] = []
        for w in self._visible_worlds():
            already = self.thumb_state.get(w.file_name) in {"loaded", "none"}
            if already and self.thumb_etag.get(w.file_name) == w.etag:
                continue
            self.thumb_state[w.file_name] = "loading"
            todo.append(w)
            self._set_icon(w.file_name)

        self.thumb_total = len(todo)
        self.thumb_done = 0
        self.thumb_errors = []
        if not todo:
            return
        if not self.busy:
            self._set_status(f"Loading world icons (0/{len(todo)})...")
        self._animate_thumbs()
        _spawn(self._thumb_worker, self.thumb_gen, cancel, self.data.title, todo, self.session, self.icon_px)

    def _thumb_worker(self, gen: int, cancel: threading.Event, title: GameTitle, worlds: list[World],
                      session: Session | None, icon_px: int) -> None:
        def job(world: World) -> None:
            if cancel.is_set():
                return
            try:
                data = thumbs.get_thumbnail(client, get_session, title, world, cancel.is_set)
                if data is None:
                    result: tuple[str, Any] = ("none", None)
                else:
                    try:
                        full = decode_thumbnail(data)
                        result = ("loaded", (full.resize((icon_px, icon_px), Image.LANCZOS), full))
                    except Exception as exc:
                        result = ("failed", f"{world.display_name}: thumbnail is not a readable image ({exc})")
            except thumbs.NeedsSession:
                result = ("offline", None)
            except (xbox_api.XboxApiError, httpx.HTTPError, OSError) as exc:
                result = ("failed", f"{world.display_name}: {exc}")
            except Exception as exc:
                result = ("failed", f"{world.display_name}: unexpected error {exc!r}")
            if not cancel.is_set():
                self._post(self._on_thumb, gen, world.file_name, world.etag, *result)

        with httpx.Client(timeout=60.0) as client, ThreadPoolExecutor(THUMB_WORKERS) as pool:
            get_session = thumbs.make_session_provider(client, session)
            list(pool.map(job, worlds))

    def _on_thumb(self, gen: int, file_name: str, etag: str | None, state: str, payload: Any) -> None:
        if gen != self.thumb_gen:
            return  # cancelled
        self.thumb_state[file_name] = state
        self.thumb_etag[file_name] = etag
        if state == "loaded":
            icon, full = payload
            self.thumb_photos[file_name] = ImageTk.PhotoImage(icon)
            self.thumb_full[file_name] = full
        elif state == "failed":
            self.thumb_errors.append(str(payload))
        self._set_icon(file_name)
        self._refresh_panel(file_name)

        self.thumb_done += 1
        if self.busy:
            return
        if self.thumb_done < self.thumb_total:
            self._set_status(f"Loading world icons ({self.thumb_done}/{self.thumb_total})...")
            return
        offline = sum(1 for s in self.thumb_state.values() if s == "offline")
        if self.thumb_errors:
            self._set_status(f"World icons loaded, {len(self.thumb_errors)} failed. First error: "
                             f"{self.thumb_errors[0]}")
        elif offline:
            self._set_status(f"{offline} world icon(s) not cached yet: log in or Refresh to download them.")
        else:
            self._set_status("World icons loaded.")

    def _animate_thumbs(self) -> None:
        if not self.thumb_animating:
            self.thumb_animating = True
            self._thumb_tick()

    def _thumb_tick(self) -> None:
        loading = [n for n, s in self.thumb_state.items() if s == "loading"]
        if not loading:
            self.thumb_animating = False
            return
        self.thumb_spin_index = (self.thumb_spin_index + 1) % len(self.spinner_frames)
        for name in loading:
            self._set_icon(name)
        self.root.after(80, self._thumb_tick)

    # --- busy ---

    def _set_busy(self, busy: bool, label: str = "") -> None:
        self.busy = busy
        self.busy_label = label
        if busy:
            self.progress.place(relx=0, rely=0, relwidth=1, relheight=1)
            self.progress.start()
        else:
            self.progress.stop()
            self.progress.place_forget()
            self.spinner_label.configure(text="")
        self._update_buttons()
        self._update_overlay()
        self._animate()

    def _set_step(self, text: str) -> None:
        self.busy_label = text
        self._set_status(text)
        self._update_overlay()

    def _animate(self) -> None:
        if not self.busy:
            return
        self.spinner_index = (self.spinner_index + 1) % len(SPINNER)
        frame = SPINNER[self.spinner_index]
        self.spinner_label.configure(text=frame)
        if self.session:
            self.refresh_btn.configure(text=f"{frame} Refreshing")
        else:
            self.login_btn.configure(text=f"{frame} Signing in")
        if self.overlay.winfo_ismapped():
            self.overlay_icon.configure(text=frame)
        self.root.after(90, self._animate)

    # --- sign-in + world list ---

    def login(self) -> None:
        self._start_task("Signing in...")

    def refresh(self) -> None:
        self._start_task("Refreshing world list...")

    def logout(self) -> None:
        question = "Log out and forget the cached sign-in and world list?\n\nDownloaded worlds are kept."
        if self.downloads:
            question += "\nRunning downloads will be cancelled."
        if not messagebox.askyesno(APP_TITLE, question):
            return
        self._cancel_thumbnails()
        self._cancel_jobs(self.downloads)
        auth.delete_session()
        cache.store.clear()
        for icons in (self.thumb_state, self.thumb_etag, self.thumb_photos, self.thumb_full):
            icons.clear()
        self.data = None
        self.session = None
        self._hide_error()
        self._show_account()
        self._render_worlds()
        self._set_status("Logged out.")

    def _start_task(self, label: str) -> None:
        if self.busy:
            return
        self._hide_error()
        self._cancel_thumbnails()
        self.cancel_requested.clear()
        self._set_busy(True, label)
        self._set_status(label)
        _spawn(self._worker)

    def _worker(self) -> None:
        step = lambda msg: self._post(self._set_step, msg)  # noqa: E731
        try:
            with httpx.Client(timeout=60.0) as client:
                session = auth.sign_in(
                    client,
                    on_device_code=lambda code: self._post(self._show_device_code, code),
                    is_cancelled=self.cancel_requested.is_set,
                    on_step=step,
                )
                self._post(self._on_signed_in, session)
                data = xbox_api.fetch_world_list(client, session, on_step=step)
                cache.save_world_list(data)
                self._post(self._on_worlds, data)
        except (auth.AuthError, xbox_api.XboxApiError) as exc:
            self._post(self._on_error, str(exc))
        except httpx.HTTPError as exc:
            self._post(self._on_error, f"Network error: {exc}")
        except Exception as exc:
            self._post(self._on_error, f"Unexpected error: {exc!r}")
        finally:
            self._post(self._on_done)

    # --- worker callbacks ---

    def _post(self, fn: Callable[..., None], *args: Any) -> None:
        self.events.put((fn, args))

    def _drain_events(self) -> None:
        try:
            while True:
                fn, args = self.events.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self.root.after(100, self._drain_events)

    def _tick(self) -> None:
        if self.device_code:
            remaining = max(0, int(self.device_code_deadline - time.monotonic()))
            self.code_timer.configure(text=f"Code expires in {remaining // 60}:{remaining % 60:02d}")
            self.code_timer_bar.set(remaining / max(1, self.device_code.expires_in))
        if int(time.time()) % 30 == 0:
            self._update_refreshed_card()
        self.root.after(1000, self._tick)

    def _show_device_code(self, code: DeviceCode) -> None:
        self.device_code = code
        self.device_code_deadline = time.monotonic() + code.expires_in
        self.code_hint.configure(text=f"Sign in: go to {code.verification_uri} and enter this code")
        self.code_label.configure(text=code.user_code)
        self.code_timer_bar.set(1)
        self._copy_code()
        self.code_frame.pack(fill="x", after=self.bar_slot)

    def _hide_device_code(self) -> None:
        self.device_code = None
        self.code_frame.pack_forget()

    def _on_signed_in(self, session: Session) -> None:
        self._hide_device_code()
        self.session = session
        self._show_account()

    def _on_worlds(self, data: WorldList) -> None:
        self.data = data
        self._render_worlds()
        self._set_status(f"World list updated: {len(self._visible_worlds())} world(s).")
        self._start_thumbnails()

    def _on_error(self, message: str) -> None:
        self._hide_device_code()
        if message == "Sign-in cancelled.":
            self._set_status(message)
            return
        self._set_status("Something went wrong.")
        self._show_error(message)

    def _on_done(self) -> None:
        self._set_busy(False)
        if self.thumb_total and self.thumb_done < self.thumb_total:
            self._set_status(f"Loading world icons ({self.thumb_done}/{self.thumb_total})...")
        elif self.data and any(s == "offline" for s in self.thumb_state.values()):
            self._start_thumbnails()

    def _open_link(self) -> None:
        if self.device_code:
            webbrowser.open(self.device_code.verification_uri)

    def _copy_code(self) -> None:
        if not self.device_code:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self.device_code.user_code)
        self.copy_btn.configure(text="✓ Copied")
        self.root.after(1500, lambda: self.copy_btn.configure(text="Copy code"))

    def _cancel_login(self) -> None:
        self.cancel_requested.set()
        self._set_status("Cancelling sign-in...")

    # --- selection + side panel ---

    def _visible_worlds(self) -> list[World]:
        return [w for w in self.data.worlds if not is_special(w.file_name)] if self.data else []

    def world(self, file_name: str | None) -> World | None:
        if not self.data or not file_name:
            return None
        return next((w for w in self.data.worlds if w.file_name == file_name), None)

    def _on_select(self, _event: Any = None) -> None:
        self.badges.schedule()
        selection = self.tree.selection()
        names = {iid: name for name, iid in self.row_ids.items()}
        file_name = names.get(selection[0]) if selection else None
        if file_name != self.selected or (file_name and not self.panel.winfo_ismapped()):
            self.selected = file_name
            self._show_panel()

    def select(self, file_name: str | None) -> None:
        self.selected = file_name
        iid = self.row_ids.get(file_name or "")
        current = self.tree.selection()
        if iid and current != (iid,):
            self.tree.selection_set(iid)
        elif not iid and current:
            self.tree.selection_remove(*current)
        self._show_panel()

    def _show_panel(self) -> None:
        if self.world(self.selected):
            if not self.panel.winfo_ismapped():
                self.panel.pack(side="right", fill="y", before=self.table_frame)
            self.panel.refresh()
        elif self.panel.winfo_ismapped():
            self.panel.pack_forget()

    def _refresh_panel(self, file_name: str) -> None:
        if file_name == self.selected:
            self.panel.refresh()

    def reveal(self, path: Path) -> None:
        if path.is_file():
            subprocess.Popen(["explorer", "/select,", str(path)])

    # --- background jobs ---

    def job_progress(self, file_name: str) -> tuple[str, float] | None:
        job = self.downloads.get(file_name)
        if job:
            return "download", min(1.0, job["done"] / max(job["total"], 1))
        job = self.conversions.get(file_name)
        if job:
            return "convert", float(job["fraction"])
        return None

    def _start_job(self, jobs: dict[str, dict[str, Any]], file_name: str, status: str,
                   worker: Callable[..., None], *args: Any, **progress: Any) -> None:
        cancel = threading.Event()
        jobs[file_name] = {"cancel": cancel, **progress}
        self._set_status(status)
        self._refresh_panel(file_name)
        self.badges.schedule()
        _spawn(worker, *args, cancel)

    def _on_job_progress(self, jobs: dict[str, dict[str, Any]], file_name: str, **progress: Any) -> None:
        job = jobs.get(file_name)
        if not job:
            return
        job.update(progress)
        self.badges.draw_bar(file_name)
        if file_name == self.selected:
            self.panel.update_progress()

    def _cancel_job(self, jobs: dict[str, dict[str, Any]], file_name: str, what: str) -> None:
        job = jobs.get(file_name)
        if job:
            job["cancel"].set()
            self._set_status(f"Cancelling the {what} of {job['name']}...")

    @staticmethod
    def _cancel_jobs(jobs: dict[str, dict[str, Any]]) -> None:
        for job in jobs.values():
            job["cancel"].set()

    def download(self, file_name: str) -> None:
        world = self.world(file_name)
        if not world or not self.data or file_name in self.downloads or file_name in self.conversions \
                or file_name in self.atom_exports:
            return
        if downloads.load_local(file_name) is not None:
            extra = ("\n\nIts Java conversion is kept, but will be marked as made from the older download."
                     if downloads.load_conversion(file_name) else "")
            if not messagebox.askyesno(APP_TITLE, f"Replace your local copy of {world.display_name} with the newer "
                                                  f"version from your Xbox cloud saves?\n\nThe current copy can't "
                                                  f"be recovered.{extra}", icon="warning"):
                return
        self._start_job(self.downloads, file_name, f"Downloading {world.display_name}...",
                        self._download_worker, world, self.data.title, self.session,
                        done=0, total=max(world.size, 1), atoms_done=0, atoms=0, name=world.display_name)

    def _download_worker(self, world: World, title: GameTitle, session: Session | None,
                         cancel: threading.Event) -> None:
        on_progress = _throttled(
            lambda done, total, atoms_done, atoms: self._post(
                self._on_download_progress, world.file_name, done, total, atoms_done, atoms),
            lambda _done, _total, atoms_done, atoms: atoms_done == atoms)
        error: str | None = None
        try:
            with httpx.Client(timeout=60.0) as client:
                get_session = thumbs.make_session_provider(client, session)
                downloads.download_world(client, get_session, title, world, on_progress, cancel.is_set)
        except xbox_api.Cancelled:
            pass
        except thumbs.NeedsSession:
            error = "your sign-in expired: click Refresh or log in again."
        except (xbox_api.XboxApiError, httpx.HTTPError, OSError) as exc:
            error = str(exc)
        except Exception as exc:
            error = f"unexpected error {exc!r}"
        self._post(self._on_download_done, world.file_name, world.display_name, cancel.is_set(), error)

    def _on_download_progress(self, file_name: str, done: int, total: int, atoms_done: int, atoms: int) -> None:
        self._on_job_progress(self.downloads, file_name, done=done, total=total, atoms_done=atoms_done, atoms=atoms)

    def _on_download_done(self, file_name: str, name: str, cancelled: bool, error: str | None) -> None:
        self.downloads.pop(file_name, None)
        if cancelled:
            self._set_status(f"Download of {name} cancelled.")
        elif error:
            self._set_status(f"Download of {name} failed.")
            self._show_error(f"Could not download {name}: {error}")
        else:
            self._set_status(f"Downloaded {name}.")
        self._local_changed(file_name)

    def cancel_download(self, file_name: str) -> None:
        self._cancel_job(self.downloads, file_name, "download")

    def delete_download(self, file_name: str) -> None:
        if file_name in self.conversions or file_name in self.atom_exports:
            return
        world = self.world(file_name)
        name = world.display_name if world else file_name
        extra = " and its Java conversion" if downloads.load_conversion(file_name) else ""
        if not messagebox.askyesno(APP_TITLE, f"Delete the downloaded copy of {name}{extra}?\n\n"
                                              "The world stays in your Xbox cloud saves."):
            return
        downloads.delete_local(file_name)
        self._set_status(f"Deleted the local copy of {name}.")
        self._local_changed(file_name)

    def convert(self, file_name: str) -> None:
        if file_name in self.conversions or file_name in self.downloads:
            return
        meta = downloads.load_local(file_name)
        if meta is None:
            return
        name = meta.get("display_name") or file_name
        self._start_job(self.conversions, file_name, f"Converting {name} to Java {downloads.JAVA_VERSION}...",
                        self._convert_worker, file_name, name,
                        fraction=0.0, text="Starting...", name=name)

    def _convert_worker(self, file_name: str, name: str, cancel: threading.Event) -> None:
        on_progress = _throttled(
            lambda fraction, text: self._post(self._on_convert_progress, file_name, fraction, text),
            lambda fraction, _text: fraction >= 1.0)
        result: dict[str, Any] | None = None
        error: str | None = None
        try:
            result = downloads.convert_local(file_name, on_progress, cancel.is_set)
        except convert.ConversionCancelled:
            pass
        except (ValueError, OSError, zlib.error, struct.error) as exc:
            error = str(exc) or repr(exc)
        except Exception as exc:
            error = f"unexpected error {exc!r}"
        self._post(self._on_convert_done, file_name, name, cancel.is_set(), error, result)

    def _on_convert_progress(self, file_name: str, fraction: float, text: str) -> None:
        self._on_job_progress(self.conversions, file_name, fraction=fraction, text=text)

    def _on_convert_done(self, file_name: str, name: str, cancelled: bool, error: str | None,
                         result: dict[str, Any] | None) -> None:
        self.conversions.pop(file_name, None)
        if cancelled:
            self._set_status(f"Conversion of {name} cancelled.")
        elif error or result is None:
            self._set_status(f"Conversion of {name} failed.")
            self._show_error(f"Could not convert {name}: {error}")
        else:
            skipped = downloads.skipped_chunks(result)
            note = f", {skipped} skipped" if skipped else ""
            self._set_status(f"Converted {name} to Java {downloads.JAVA_VERSION}: "
                             f"{result.get('chunks', 0):,} chunks{note} in {result.get('seconds', 0):.0f} s.")
        self._local_changed(file_name)

    def cancel_convert(self, file_name: str) -> None:
        self._cancel_job(self.conversions, file_name, "conversion")

    def delete_java(self, file_name: str) -> None:
        if file_name in self.conversions or file_name in self.exports:
            return
        conv = downloads.load_conversion(file_name)
        name = (conv or {}).get("display_name") or file_name
        if not messagebox.askyesno(APP_TITLE, f"Delete the Java conversion of {name}?\n\n"
                                              "The downloaded world is kept: you can convert it again."):
            return
        downloads.delete_java(file_name)
        self._set_status(f"Deleted the Java conversion of {name}.")
        self._local_changed(file_name)

    def view_java_log(self, file_name: str) -> None:
        text = downloads.read_java_log(file_name)
        if text is None:
            self._set_status("This conversion has no readable log.")
            return
        path = Path(tempfile.gettempdir()) / f"mcx-conversion-{downloads.java_id(file_name)[:12]}.log"
        path.write_text(text, encoding="utf-8")
        os.startfile(path)

    # --- exports ---

    def save_export_mode(self) -> None:
        settings.save("export_zip", bool(self.export_zip_var.get()))

    def _ask_folder(self, title: str) -> str | None:
        folder = filedialog.askdirectory(parent=self.root, title=title, mustexist=True,
                                         initialdir=self.export_dir or str(Path.home() / "Downloads"))
        if folder:
            self.export_dir = folder
        return folder or None

    def export_java(self, file_name: str, folder: str | None = None, overwrite: bool = False) -> None:
        conv = downloads.load_conversion(file_name)
        if conv is None or file_name in self.exports or file_name in self.conversions:
            return
        folder = folder or self._ask_folder("Export the Java world to...")
        if not folder:
            return
        as_zip = bool(self.export_zip_var.get())
        self._export(file_name, self.exports, conv.get("display_name") or file_name, folder,
                     lambda: downloads.export_java(file_name, Path(folder), overwrite, as_zip=as_zip),
                     lambda: self.export_java(file_name, folder, overwrite=True))

    def export_atoms(self, file_name: str, folder: str | None = None, overwrite: bool = False) -> None:
        meta = downloads.load_local(file_name)
        if meta is None or file_name in self.atom_exports or file_name in self.downloads:
            return
        folder = folder or self._ask_folder("Export the raw atoms to...")
        if not folder:
            return
        name = meta.get("display_name") or file_name
        self._export(file_name, self.atom_exports, f"the raw atoms of {name}", folder,
                     lambda: downloads.export_atoms(file_name, Path(folder), overwrite),
                     lambda: self.export_atoms(file_name, folder, overwrite=True))

    def _export(self, file_name: str, busy: set[str], what: str, folder: str, write: Callable[[], Path],
                replace: Callable[[], None]) -> None:
        busy.add(file_name)
        self._set_status(f"Exporting {what}...")
        self._refresh_panel(file_name)

        def work() -> None:
            try:
                result: tuple[str, str | None] = (str(write()), None)
            except FileExistsError as exc:
                result = (str(exc.args[0]), "exists")
            except (OSError, ValueError) as exc:
                result = ("", str(exc))
            self._post(self._on_exported, file_name, busy, what, replace, *result)

        _spawn(work)

    def _on_exported(self, file_name: str, busy: set[str], what: str, replace: Callable[[], None],
                     dest: str, error: str | None) -> None:
        busy.discard(file_name)
        self._refresh_panel(file_name)
        if error == "exists":
            if messagebox.askyesno(APP_TITLE, f"{dest} already exists.\n\nReplace it?"):
                replace()
            else:
                self._set_status("Export cancelled.")
        elif error:
            self._set_status(f"Export of {what} failed.")
            self._show_error(f"Could not export {what}: {error}")
        else:
            self._set_status(f"Exported {what} to {dest}")

    # --- exit ---

    def _on_close(self) -> None:
        running = [f"Downloading {job['name']}" for job in self.downloads.values()]
        running += [f"Converting {job['name']}" for job in self.conversions.values()]
        if running and not messagebox.askyesno(
                APP_TITLE, "Still running:\n\n" + "\n".join(f"  • {r}" for r in running)
                + "\n\nQuit anyway? Their progress will be lost (your existing files are kept).", icon="warning"):
            return
        self.thumb_cancel.set()
        self.cancel_requested.set()
        self._cancel_jobs(self.downloads)
        self._cancel_jobs(self.conversions)
        cache.flush()
        self.root.destroy()


def run() -> None:
    ctk.set_appearance_mode(settings.appearance())
    ctk.set_default_color_theme("green")
    root = ctk.CTk()
    App(root)
    root.mainloop()
