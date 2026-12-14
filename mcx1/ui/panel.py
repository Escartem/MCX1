from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

import customtkinter as ctk
from PIL import Image

from .. import convert
from ..storage import downloads, thumbs
from ..xbox.api import World
from . import settings
from .formatting import format_bytes, format_created, format_local, parse_utc
from .theme import (ACCENT, BAR_BG, BORDER, BUTTON2_HOVER, BUTTON_HOVER, ERROR_FG, FONT, JOB_COLORS, MUTED_TEXT,
                    SCROLLBAR, SCROLLBAR_HOVER, TEXT, flat_button, load_pack_icon, make_secondary)

if TYPE_CHECKING:
    from .app import App


class WorldPanel(ctk.CTkFrame):
    WIDTH = 300
    IMAGE = 160
    MIN_IMAGE = 48
    INNER = WIDTH - 30

    def __init__(self, master: Any, app: "App") -> None:
        super().__init__(master, fg_color=BAR_BG, corner_radius=0, width=self.WIDTH)
        self.app = app
        self.pack_propagate(False)
        self._images: dict[tuple[str, int, int], ctk.CTkImage] = {}
        self._pack = load_pack_icon()
        self._img_size = self.IMAGE
        self.advanced_open = bool(settings.get("advanced_open", False))
        self.progress: ctk.CTkProgressBar | None = None
        self.progress_label: ctk.CTkLabel | None = None

        ctk.CTkFrame(self, fg_color=BORDER, corner_radius=0, width=1).pack(side="left", fill="y")
        content = self.content = ctk.CTkFrame(self, fg_color="transparent")
        content.pack(side="left", fill="both", expand=True, padx=14, pady=(6, 10))
        self.bind("<Configure>", lambda _e: self.after_idle(self._fit_image))

        head = ctk.CTkFrame(content, fg_color="transparent")
        head.pack(fill="x")
        ctk.CTkLabel(head, text="WORLD", font=(FONT, 11, "bold"), text_color=MUTED_TEXT).pack(side="left")
        ctk.CTkButton(head, text="✕", width=22, height=22, corner_radius=0, fg_color="transparent",
                      hover_color=BUTTON2_HOVER, text_color=MUTED_TEXT, font=(FONT, 12),
                      command=lambda: app.select(None)).pack(side="right")

        self.image_label = ctk.CTkLabel(content, text="", width=self.IMAGE, height=self.IMAGE)
        self.image_label.pack(anchor="w", pady=(6, 10))
        self.name_label = ctk.CTkLabel(content, text="", font=(FONT, 15, "bold"), text_color=TEXT,
                                       anchor="w", justify="left", wraplength=self.WIDTH - 40)
        self.name_label.pack(fill="x")

        details = ctk.CTkFrame(content, fg_color="transparent")
        details.pack(fill="x", pady=(8, 10))
        details.columnconfigure(1, weight=1)
        self.values: dict[str, ctk.CTkLabel] = {}
        for row, key in enumerate(("Last played", "Created", "Size")):
            ctk.CTkLabel(details, text=key, font=(FONT, 12), text_color=MUTED_TEXT, anchor="w",
                         height=20).grid(row=row, column=0, sticky="w", padx=(0, 12), pady=1)
            value = ctk.CTkLabel(details, text="", font=(FONT, 12), text_color=TEXT, anchor="w", height=20)
            value.grid(row=row, column=1, sticky="w", pady=1)
            self.values[key] = value

        self.status_label = ctk.CTkLabel(content, text="", font=(FONT, 12), text_color=TEXT, anchor="w",
                                         justify="left", wraplength=self.INNER)
        self.status_label.pack(fill="x", pady=(0, 8))
        self.actions = ctk.CTkFrame(content, fg_color="transparent")
        self.actions.pack(fill="x")

        advanced = ctk.CTkFrame(content, fg_color="transparent")
        advanced.pack(side="bottom", fill="x")
        ctk.CTkFrame(advanced, fg_color=BORDER, corner_radius=0, height=1).pack(fill="x")
        self.advanced_toggle = ctk.CTkLabel(advanced, text="", font=(FONT, 11, "bold"), text_color=MUTED_TEXT,
                                            anchor="w", cursor="hand2", height=26)
        self.advanced_toggle.pack(fill="x", pady=(2, 0))
        self.advanced_toggle.bind("<Button-1>", lambda _e: self._toggle_advanced())
        self.advanced_body = ctk.CTkScrollableFrame(advanced, fg_color="transparent", corner_radius=0, height=40,
                                                    scrollbar_button_color=SCROLLBAR,
                                                    scrollbar_button_hover_color=SCROLLBAR_HOVER)
        self._apply_advanced_layout()

    # --- image + layout ---

    def _image_for(self, file_name: str) -> ctk.CTkImage | None:
        thumb = self.app.thumb_full.get(file_name)
        src = thumb or self._pack
        if src is None:
            return None
        size = self._img_size
        key = (file_name if thumb else "", id(src), size)
        if key not in self._images:
            # prevent blur
            big = src.resize((self.IMAGE * 3, self.IMAGE * 3), Image.NEAREST)
            self._images[key] = ctk.CTkImage(light_image=big, dark_image=big, size=(size, size))
        return self._images[key]

    def _fit_image(self) -> None:
        if not self.winfo_ismapped() or self.winfo_height() <= 1:
            return
        scale = self._get_widget_scaling()
        self.content.update_idletasks()
        shown = bool(self.image_label.winfo_manager())
        body = self.advanced_body
        body_open = self.advanced_open and bool(body.winfo_manager())
        body_px = body._parent_frame.winfo_reqheight() if body_open else 0
        others = (self.content.winfo_reqheight() - body_px) / scale - (self._img_size + 16 if shown else 0)
        space = self.winfo_height() / scale - 16 - others - 8
        if body_open:
            needed = body.winfo_reqheight() / scale + 4
            body_h = int(max(40, min(needed, space)))
            if abs(body_h - body.cget("height")) >= 2:
                body.configure(height=body_h)
                body._scrollbar.configure(height=body_h)
            if needed <= body_h:
                body._scrollbar.grid_remove()
                body._parent_canvas.yview_moveto(0)
            else:
                body._scrollbar.grid()
            space -= body_h
        space -= 16
        if space < self.MIN_IMAGE:
            if shown:
                self.image_label.pack_forget()
            return
        if not shown:
            self.image_label.pack(anchor="w", pady=(6, 10), before=self.name_label)
        target = int(min(self.IMAGE, space))
        if abs(target - self._img_size) >= 2:
            self._img_size = target
            self.image_label.configure(width=target, height=target)
            world = self.app.world(self.app.selected)
            if world:
                self.image_label.configure(image=self._image_for(world.file_name))

    def _toggle_advanced(self) -> None:
        self.advanced_open = not self.advanced_open
        settings.save("advanced_open", self.advanced_open)
        self._apply_advanced_layout()
        self.refresh()

    def _apply_advanced_layout(self) -> None:
        self.advanced_toggle.configure(text=("▾  ADVANCED" if self.advanced_open else "▸  ADVANCED"))
        if self.advanced_open:
            self.advanced_body.pack(fill="x")
        else:
            self.advanced_body.pack_forget()
        self.after_idle(self._fit_image)

    # --- rendering ---

    def refresh(self) -> None:
        world = self.app.world(self.app.selected)
        if world is None:
            return
        fn = world.file_name
        self.image_label.configure(image=self._image_for(fn))
        self.name_label.configure(text=world.display_name)
        self.values["Last played"].configure(text=format_local(parse_utc(world.client_file_time)))
        self.values["Created"].configure(text=format_created(fn))
        self.values["Size"].configure(text=format_bytes(world.size))

        meta = downloads.load_local(fn)
        state = downloads.local_state(world, meta)
        conv = downloads.load_conversion(fn) if meta else None
        cstate = downloads.conversion_state(meta, conv) if conv else None
        self._render_actions(world, state, conv, cstate)
        if self.advanced_open:
            self._render_advanced(world, meta, state, conv)
        self.after_idle(self._fit_image)

    def update_progress(self) -> None:
        if self.progress is None or self.progress_label is None:
            return
        fn = self.app.selected or ""
        job = self.app.job_progress(fn)
        if job is None:
            return
        kind, fraction = job
        self.progress.set(fraction)
        if kind == "convert":
            text = self.app.conversions[fn]["text"]
        else:
            dl = self.app.downloads[fn]
            text = f"{format_bytes(dl['done'])} / {format_bytes(dl['total'])}"
            if dl["atoms"]:
                text += f"  ·  atom {dl['atoms_done']}/{dl['atoms']}"
        self.progress_label.configure(text=f"{fraction:.0%}  ·  {text}")

    def _progress_widgets(self, kind: str, on_cancel: Callable[[], None]) -> None:
        self.progress = ctk.CTkProgressBar(self.actions, height=4, corner_radius=0, fg_color=BORDER,
                                           progress_color=JOB_COLORS[kind])
        self.progress.pack(fill="x")
        self.progress_label = ctk.CTkLabel(self.actions, text="", font=(FONT, 11), text_color=MUTED_TEXT,
                                           anchor="w", justify="left", wraplength=self.INNER)
        self.progress_label.pack(fill="x", pady=(2, 8))
        flat_button(self.actions, "Cancel", on_cancel, primary=False, width=self.INNER).pack(anchor="w")
        self.update_progress()

    def _button_row(self, buttons: list[ctk.CTkButton]) -> None:
        if not buttons:
            return
        row = ctk.CTkFrame(self.actions, fg_color="transparent")
        row.pack(fill="x", pady=(0, 6))
        gap = 6
        width = (self.INNER - gap * (len(buttons) - 1)) // len(buttons)
        for i, btn in enumerate(buttons):
            btn.configure(width=width)
            btn.pack(in_=row, side="left", padx=(0 if i == 0 else gap, 0))
            btn.lift(row)

    def _button(self, text: str, command: Callable[[], None], primary: bool = True,
                enabled: bool = True) -> ctk.CTkButton:
        btn = flat_button(self.actions, text, command, primary=primary)
        if not enabled:
            btn.configure(state="disabled")
        return btn

    def _render_actions(self, world: World, state: str, conv: dict[str, Any] | None, cstate: str | None) -> None:
        for child in self.actions.winfo_children():
            child.destroy()
        self.progress = self.progress_label = None
        fn = world.file_name
        app = self.app
        say = lambda text: self.status_label.configure(text=text)  # noqa: E731

        if fn in app.downloads:
            say("Downloading from your Xbox cloud saves...")
            self._progress_widgets("download", lambda: app.cancel_download(fn))
            return
        if fn in app.conversions:
            say("Converting to Java Edition...")
            self._progress_widgets("convert", lambda: app.cancel_convert(fn))
            return

        signed_in = app.session is not None
        if state == downloads.NOT_DOWNLOADED:
            say("In your Xbox cloud saves. Download it to convert it for Java Edition."
                if signed_in else "In your Xbox cloud saves. Log in to download it.")
            self._button_row([self._button("Download", lambda: app.download(fn), enabled=signed_in)])
            return

        exporting = fn in app.exports
        export = None
        if conv is not None:
            export = self._button("Exporting..." if exporting else "Export...", lambda: app.export_java(fn),
                                  enabled=not exporting)

        if state == downloads.OUTDATED:
            say("This world changed on your Xbox since you downloaded it." if signed_in else
                "This world changed on your Xbox since you downloaded it. Log in to update it.")
            primary = self._button("Update", lambda: app.download(fn), enabled=signed_in)
        elif conv is None:
            say("Downloaded. Convert it to play it in Java Edition.")
            primary = self._button("Convert", lambda: app.convert(fn))
        elif cstate == downloads.OUTDATED:
            say("Converted, but an update for it is available.")
            primary = self._button("Update conversion", lambda: app.convert(fn))
        else:
            say("Ready: export it and open it with Minecraft: Java Edition 1.12.2.")
            primary, export = export, None
        self._button_row([primary])

        remove = self._button("Remove", lambda: app.delete_download(fn), primary=False,
                              enabled=fn not in app.atom_exports and not exporting)
        remove.configure(text_color=ERROR_FG)
        if export is not None:
            make_secondary(export)
        self._button_row([b for b in (export, remove) if b is not None])

        if conv is not None:
            ctk.CTkCheckBox(self.actions, text="Export as a .zip file", font=(FONT, 11), text_color=MUTED_TEXT,
                            variable=app.export_zip_var, checkbox_width=14, checkbox_height=14, border_width=1,
                            corner_radius=0, fg_color=ACCENT, hover_color=BUTTON_HOVER,
                            command=app.save_export_mode).pack(anchor="w", pady=(0, 6))

    # --- advanced ---

    def _render_advanced(self, world: World, meta: dict[str, Any] | None, state: str,
                         conv: dict[str, Any] | None) -> None:
        body = self.advanced_body
        for child in body.winfo_children():
            child.destroy()
        fn = world.file_name
        app = self.app
        wrap = self.WIDTH - 140

        def section(title: str) -> None:
            ctk.CTkLabel(body, text=title, font=(FONT, 10, "bold"), text_color=MUTED_TEXT, anchor="w",
                         height=18).pack(fill="x", pady=(6, 0))

        def rows(items: list[tuple[str, str]]) -> None:
            grid = ctk.CTkFrame(body, fg_color="transparent")
            grid.pack(fill="x")
            grid.columnconfigure(1, weight=1)
            for r, (key, value) in enumerate(items):
                ctk.CTkLabel(grid, text=key, font=(FONT, 11), text_color=MUTED_TEXT, anchor="nw",
                             height=17).grid(row=r, column=0, sticky="nw", padx=(0, 10))
                ctk.CTkLabel(grid, text=value, font=(FONT, 11), text_color=TEXT, anchor="w", justify="left",
                             height=17, wraplength=wrap).grid(row=r, column=1, sticky="w")

        def links(items: list[tuple[str, Callable[[], None] | None, Any]]) -> None:
            line = None
            for i, (text, command, color) in enumerate(items):
                if i % 2 == 0:
                    line = ctk.CTkFrame(body, fg_color="transparent")
                    line.pack(fill="x", pady=(2, 0))
                lbl = ctk.CTkLabel(line, text=text, font=(FONT, 11, "underline"), anchor="w", height=18,
                                   text_color=color if command else MUTED_TEXT, cursor="hand2" if command else "")
                lbl.pack(side="left", padx=(0, 14))
                if command:
                    lbl.bind("<Button-1>", lambda _e, c=command: c())

        section("CLOUD SAVE")
        atoms = thumbs.cached_atom_count(world)
        if atoms is None and meta and state == downloads.UP_TO_DATE:
            atoms = len(meta.get("atoms") or {})
        rows([("File", fn), ("Size", f"{world.size:,} B"), ("Atoms", str(atoms) if atoms is not None else "-"),
              ("Saved (UTC)", (world.client_file_time or "-").replace("T", " ").split(".")[0])])

        if meta is not None:
            section("ON THIS PC")
            pack = downloads.pack_path(fn)
            rows([("Downloaded", format_local(parse_utc(meta.get("downloaded_at")))),
                  ("State", "up to date" if state == downloads.UP_TO_DATE else "older than the cloud"),
                  ("Pack", f"{pack.name[:12]}…mcxw, {format_bytes(pack.stat().st_size)}" if pack.is_file() else "-")])
            busy = fn in app.atom_exports
            links([("Show file", lambda: app.reveal(downloads.pack_path(fn)), ACCENT),
                   ("Exporting raw atoms..." if busy else "Export raw atoms",
                    None if busy else (lambda: app.export_atoms(fn)), ACCENT)])

        if conv is not None:
            section("JAVA CONVERSION")
            skipped = downloads.skipped_chunks(conv)
            versions = ", ".join(f"{k}: {n:,}" for k, n in (conv.get("chunk_versions") or {}).items()) or "-"
            notes = []
            if meta is not None and conv.get("source_etag") != meta.get("etag"):
                notes.append("made from an older download")
            if downloads.converter_outdated(conv):
                notes.append(f"converter v{conv.get('converter_version') or 1}, now v{convert.CONVERTER_VERSION}")
            items = [("Converted", format_local(parse_utc(conv.get("converted_at")))),
                     ("Target", f"Java {conv.get('java_version') or downloads.JAVA_VERSION}"),
                     ("Chunks", f"{int(conv.get('chunks') or 0):,}" + (f", {skipped:,} skipped" if skipped else "")),
                     ("Versions", versions),
                     ("Zip", format_bytes(int(conv["zip_size"])) if conv.get("zip_size") else "-")]
            if notes:
                items.append(("Outdated", "; ".join(notes)))
            rows(items)
            exporting = fn in app.exports
            links([("View log", lambda: app.view_java_log(fn), ACCENT),
                   ("Show file", lambda: app.reveal(downloads.java_pack_path(fn)), ACCENT),
                   ("Reconvert", lambda: app.convert(fn), ACCENT),
                   ("Delete conversion", None if exporting else (lambda: app.delete_java(fn)), ERROR_FG)])
