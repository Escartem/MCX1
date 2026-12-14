from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont
from typing import TYPE_CHECKING, Any

from .theme import (BADGES, FONT, JOB_VERBS, ROW_BAR_FILL, ROW_BAR_TRACK, SHORT_BADGES, TABLE_COLORS, TEXT,
                    WHITE, theme_index, widget_scale)

if TYPE_CHECKING:
    from .app import App


class RowBadges:
    def __init__(self, app: "App") -> None:
        self.app = app
        self.tree = app.tree
        self._labels: list[tk.Label] = []
        self._covers: list[tk.Frame] = []
        self._bars: dict[str, tk.Canvas] = {}
        self._pending = False

    def schedule(self, *_args: Any) -> None:
        if not self._pending:
            self._pending = True
            self.tree.after(15, self.layout)

    # --- widget pools ---

    def _scroll(self, event: tk.Event) -> None:
        self.tree.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _label(self, index: int) -> tk.Label:
        while len(self._labels) <= index:
            lbl = tk.Label(self.tree, fg=WHITE, bd=0, highlightthickness=0, cursor="hand2")
            lbl.bind("<Button-1>", lambda _e, l=lbl: self.app.select(getattr(l, "world", None)))
            lbl.bind("<MouseWheel>", self._scroll)
            self._labels.append(lbl)
        return self._labels[index]

    def _cover(self, index: int) -> tk.Frame:
        while len(self._covers) <= index:
            cover = tk.Frame(self.tree, bd=0, highlightthickness=0)
            cover.bind("<MouseWheel>", self._scroll)
            self._covers.append(cover)
        return self._covers[index]

    def _bar(self, file_name: str) -> tk.Canvas:
        canvas = self._bars.get(file_name)
        if canvas is None:
            canvas = tk.Canvas(self.tree, bd=0, highlightthickness=0, cursor="hand2")
            canvas.bind("<Button-1>", lambda _e, f=file_name: self.app.select(f))
            canvas.bind("<MouseWheel>", self._scroll)
            self._bars[file_name] = canvas
        return canvas

    # --- layout ---

    def layout(self) -> None:
        self._pending = False
        tree = self.tree
        scale = widget_scale(tree)
        idx = theme_index()
        name_font = tkfont.Font(root=tree, family=FONT, size=-int(13 * scale))
        badge_font = (FONT, -int(10 * scale), "bold")
        badge_measure = tkfont.Font(root=tree, family=FONT, size=-int(10 * scale), weight="bold")
        bar_font = tkfont.Font(root=tree, family=FONT, size=-int(11 * scale))
        pad_x, short_pad, gap, spacing, cell_pad = (int(n * scale) for n in (6, 4, 6, 4, 4))
        selection = tree.selection()
        used = covers = 0
        bars_shown: set[str] = set()

        def row_bg(iid: str) -> str:
            if iid in selection:
                return TABLE_COLORS["select"][idx]
            return TABLE_COLORS["alt" if "odd" in tree.item(iid, "tags") else "bg"][idx]

        def cover_from(x: int, iid: str, cell: tuple[int, int, int, int]) -> None:
            nonlocal covers
            cell_x, cell_y, cell_w, cell_h = cell
            cover = self._cover(covers)
            cover.configure(bg=row_bg(iid))
            cover.place(x=x, y=cell_y, width=cell_x + cell_w - x, height=cell_h)
            cover.lift()
            covers += 1

        def badge(text: str, bg: str, x: int, cell: tuple[int, int, int, int], owner: str, pad: int) -> int:
            nonlocal used
            _, cell_y, _, cell_h = cell
            lbl = self._label(used)
            lbl.configure(text=text, bg=bg, font=badge_font, padx=pad, pady=0)
            lbl.world = owner
            lbl.place(x=x, y=cell_y + (cell_h - lbl.winfo_reqheight()) // 2)
            lbl.lift()
            used += 1
            return lbl.winfo_reqwidth()

        def badge_width(text: str, pad: int) -> int:
            return badge_measure.measure(text) + 2 * pad

        for file_name, iid in self.app.row_ids.items():
            dl, java = self.app.local_badges.get(file_name, (None, None))
            job = self.app.job_progress(file_name)
            if not (job or dl or java) or not tree.exists(iid):
                continue
            cell = tree.bbox(iid, "name")
            if not cell:
                continue  # scrolled out of view
            cell_x, cell_y, cell_w, cell_h = cell
            right = cell_x + cell_w - cell_pad
            after_name = cell_x + cell_pad + name_font.measure(tree.set(iid, "name")) + gap

            if job:
                full_bar = int(60 * scale)
                text_w = gap + bar_font.measure(f"{JOB_VERBS[job[0]]} 100%")
                x, bar_w, compact = after_name, full_bar, False
                if x + full_bar + text_w > right:
                    bar_w, compact = int(24 * scale), True
                    text_w = gap + bar_font.measure("100%")
                    x = right - bar_w - text_w
                    if x < cell_x + cell_pad + int(8 * scale):
                        continue
                    cover_from(x - gap, iid, cell)
                canvas = self._bar(file_name)
                canvas.configure(bg=row_bg(iid), width=bar_w + text_w, height=cell_h - 2)
                canvas.bar = (bar_w, compact, iid, bar_font, idx, scale)
                canvas.place(x=x, y=cell_y + 1)
                tk.Misc.lift(canvas)
                bars_shown.add(file_name)
                self.draw_bar(file_name)
                continue

            badges = [BADGES[kind][state] for kind, state in (("dl", dl), ("java", java)) if state]
            full = sum(badge_width(t, pad_x) for t, _ in badges) + spacing * (len(badges) - 1)
            if after_name + full <= right:
                x, pad = after_name, pad_x
            else:
                badges = [(SHORT_BADGES[t], bg) for t, bg in badges]
                pad = short_pad
                x = right - sum(badge_width(t, pad) for t, _ in badges) - spacing * (len(badges) - 1)
                if x < cell_x + cell_pad + int(24 * scale):
                    continue  # not even room for those ??
                cover_from(x - gap, iid, cell)
            for text, bg in badges:
                x += badge(text, bg, x, cell, file_name, pad) + spacing

        for lbl in self._labels[used:]:
            lbl.place_forget()
        for cover in self._covers[covers:]:
            cover.place_forget()
        for file_name, canvas in list(self._bars.items()):
            if file_name in bars_shown:
                continue
            if self.app.job_progress(file_name):
                canvas.place_forget()
            else:
                canvas.destroy()
                del self._bars[file_name]

    def draw_bar(self, file_name: str) -> None:
        canvas = self._bars.get(file_name)
        job = self.app.job_progress(file_name)
        if canvas is None or job is None or not hasattr(canvas, "bar"):
            return
        kind, fraction = job
        bar_w, compact, iid, font, idx, scale = canvas.bar
        selected = iid in self.tree.selection()
        h = int(canvas.cget("height"))
        bar_h = max(3, int(5 * scale))
        top = (h - bar_h) // 2
        canvas.delete("all")
        canvas.create_rectangle(0, top, bar_w, top + bar_h, width=0,
                                fill=ROW_BAR_TRACK["selected" if selected else "row"][idx])
        if fraction > 0:
            canvas.create_rectangle(0, top, max(1, int(bar_w * fraction)), top + bar_h, width=0,
                                    fill=ROW_BAR_FILL[kind])
        pct = f"{fraction:.0%}"
        text = pct if compact else f"{JOB_VERBS[kind]} {pct}"
        canvas.create_text(bar_w + int(6 * scale), h // 2, text=text, anchor="w", font=font,
                           fill=WHITE if selected else TEXT[idx])
