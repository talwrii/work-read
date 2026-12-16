"""work-read: a paragraph of a book, or of Wikipedia, over another window, on X11.

Like work-movie, but the thing on top is text. It hides while you point at or
work in the target window and comes back once you have left it alone for a
second. Holding shift keeps it up (with buttons, and clickable links in
Wikipedia mode). With shift held, entering the box through its left edge goes
back a paragraph and through its right edge forward.

One process, one tkinter window. X events (focus changes, the pointer entering
or leaving the target, the target moving) wake it through a Tk file handler;
nothing polls except the shift key, and only while the pointer is on the target.
"""
import argparse
import datetime
import os
import signal
import sys
import time
import tkinter as tk
from pathlib import Path
from tkinter import font as tkfont

from Xlib import X, Xatom, display, error

from . import wiki
from .book import (HISTORY_LIMIT, elide, format_interval, layout_lines, load_state, paragraphs,
                   parse_interval, position, save_state, next_repeat, next_setting, DEFAULT_SPEED, REPEATS, section_menu, section_parts, section_starts, section_target,
                   skim_steps, split_spans, step_target, turn_for)

MAX_WIDTH = 620     # the box, in pixels (narrower if the target is)
PAD = 16
FOOT = 26           # the hint / button row
HIDE_DELAY = 0.15   # seconds of focus/hover before the box hides
TICK = 0.05         # shift polling interval, only while the pointer is on the target
COOLDOWN = 0.6      # seconds to ignore entries after a page turn
HOLD = 6.0          # a turn from a key shows the box this long whatever the pointer does
MENU_DWELL = 0.6    # seconds on a section heading before the list of sections opens
MENU_ROWS = 18      # rows of the list shown at once (it scrolls)
FONT_SIZES = (16, 14, 13, 12, 11, 10, 9, 8)  # tried largest first, up to --font-size
BG, FG, BORDER, DIM, KEY, RED, LINK = (
    "#1e1e2e", "#e6e6f0", "#2980b9", "#8888a0", "#3a3a5a", "#c0392b", "#5dade2")
PID_FILE = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "work-read.pid"


class Reader:
    def __init__(self, args, state, book=None):
        self.args, self.state, self.book = args, state, book
        self.wiki = state["wiki"] if args.wiki is not None else None
        # what the box shows: (text, spans) pieces, the section each is in, and where we are
        self.pieces, self.sections, self.label, self.idx = [], [], "", 0
        self.d = display.Display()
        self.xroot = self.d.screen().root
        self.net_list = self.d.intern_atom("_NET_CLIENT_LIST")
        self.net_active = self.d.intern_atom("_NET_ACTIVE_WINDOW")
        self.xroot.change_attributes(event_mask=X.PropertyChangeMask)
        self.target = None

        self.root = tk.Tk(className="work-read")
        self.root.overrideredirect(True)  # unmanaged: the window manager leaves it alone
        self.root.withdraw()
        self.canvas = tk.Canvas(self.root, bg=BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        # a raw Tcl binding, to get %s and %m: with shift held, only real crossings
        # (NotifyNormal) turn a page
        self.canvas.bind("<Enter>", f"{self.root.register(self.on_enter)} %x %y %s %m")
        for tag, action in (("back", lambda: self.go(self.idx - 1)),
                            ("next", lambda: self.go(self.idx + 1)),
                            ("stepback", lambda: self.step(-1)),
                            ("stepnext", lambda: self.step(1)),
                            ("mode", lambda: self.toggle_mode()),
                            ("auto", lambda: self.cycle_auto()),
                            ("repeat", lambda: self.cycle_repeats()),
                            ("tback", lambda: self.section_step(-1, 0)),
                            ("tnext", lambda: self.section_step(1, 0)),
                            ("sback", lambda: self.section_step(-1)),
                            ("snext", lambda: self.section_step(1)),
                            ("aback", lambda: self.article_step(-1)),
                            ("anext", lambda: self.article_step(1)),
                            ("search", lambda: self.search_toggle()),
                            ("close", self.root.destroy)):
            self.canvas.tag_bind(tag, "<Button-1>", lambda _, action=action: action())
        for tag, level in (("menu_top", 0), ("menu_sub", 1)):  # dwell on a heading: its sections
            self.canvas.tag_bind(tag, "<Enter>", lambda _, level=level: self.menu_arm(level))
            self.canvas.tag_bind(tag, "<Leave>", lambda _: self.menu_disarm())
        # the article name: hover shows all of it, a click goes to the article's first block
        self.canvas.tag_bind("crumb_art", "<Enter>", lambda _: self.tip_arm())
        self.canvas.tag_bind("crumb_art", "<Leave>", lambda _: self.tip_close())
        self.canvas.tag_bind("crumb_art", "<Button-1>", lambda _: self.article_top())
        self.tip = self.tip_timer = None
        self.menu = self.menu_timer = None   # the open list (a Toplevel) and the dwell timer
        self.menu_rect = self.menu_keep = None   # its place, and the heading it hangs from
        self.search = self.search_entry = None   # the search field (a Toplevel) while open
        self.search_timer = None   # resting on the search button opens the field after MENU_DWELL
        self.canvas.tag_bind("search", "<Enter>", lambda _: self.search_arm())
        self.canvas.tag_bind("search", "<Leave>", lambda _: self.search_disarm())
        self.canvas.tag_bind("link", "<Button-1>", self.on_link)
        self.canvas.tag_bind("link", "<Enter>", lambda _: self.canvas.config(cursor="hand2"))
        self.canvas.tag_bind("link", "<Leave>", lambda _: self.canvas.config(cursor=""))
        self.link_items = {}   # canvas item -> article title, for the current paragraph
        self.fonts = {}
        self.bold = tkfont.Font(family="Sans", size=9, weight="bold")   # the header
        self.small = tkfont.Font(family="Sans", size=9)
        self.para_of = []      # per piece: the number of the paragraph it was cut from
        self.mode = args.mode or state.get("mode", "skim")   # skim: each section's first paragraph
        self.interval = (args.autoplay if args.autoplay is not None
                         else 300.0 if args.wiki is not None else 0.0)   # seconds; 0 = no autoplay
        self.auto_on = True    # the day's choice, if any, is restored just below
        self.auto_timer = None
        self.auto_left, self.auto_started = None, 0.0   # seconds left on the clock, and since when
        self.repeats = state.get("repeats") if state.get("repeats") in REPEATS else 1
        self.pass_no = 1       # which pass through the article this is, of `repeats`
        self.autoplay_enabled = self.interval > 0
        self.refresh_speed()
        self.schedule_midnight()

        self.visible = self.pinned = False
        self.box = self.placed = None     # where the box is, and the target rect it was docked to
        self.engaged_since = self.calm_since = None
        self.hold_until = self.last_turn = 0.0
        self.timer = None

        if self.wiki is not None:
            self.start_wiki()
        else:
            self.pieces = [(p, ()) for p in paragraphs(book, args.max_chars)]
            self.sections, self.para_of = [], []   # books have none
            self.label = Path(book).stem
            self.idx = position(state, book, len(self.pieces))

    # -- Wikipedia --------------------------------------------------------
    def start_wiki(self):
        history = self.wiki["history"]
        self.wiki["at"] = max(0, min(self.wiki["at"], len(history) - 1))
        wanted = self.args.wiki
        if wanted:  # a title on the command line: go there, unless we are already there
            if not history or history[self.wiki["at"]][0].lower() != wanted.lower():
                self.push_article(wanted)
        elif not history:
            try:
                title = wiki.random_title(self.args.lang)
            except (OSError, ValueError, KeyError):
                title = "Wikipedia"
            self.push_article(title)
        self.show_article()

    def push_article(self, title):
        """Make `title` the newest history entry, dropping any "forward" ones."""
        history = self.wiki["history"]
        if history:
            history[self.wiki["at"]][1] = self.idx
        del history[self.wiki["at"] + 1:]
        history.append([title, 0])
        del history[:-HISTORY_LIMIT]
        self.wiki["at"] = len(history) - 1

    def show_article(self):
        """Load the article at the current history entry, at the paragraph we left it on."""
        entry = self.wiki["history"][self.wiki["at"]]
        title, idx = entry
        self.pass_no = 1   # a different article starts its passes again
        try:
            canonical, paras = wiki.fetch_article(title, self.args.lang)
            self.pieces, self.sections, self.para_of = [], [], []
            for number, (text, spans, section) in enumerate(paras):
                for piece in split_spans(text, spans, self.args.max_chars):
                    self.pieces.append(piece)
                    self.sections.append(section)
                    self.para_of.append(number)
            entry[0] = title = canonical
        except (OSError, ValueError, KeyError) as exc:
            self.pieces = [(f"Couldn’t load “{title}”: {exc}", ())]
            self.sections, self.para_of = [""], [0]
        self.arm_autoplay()
        self.label = title
        self.idx = max(0, min(idx, len(self.pieces) - 1))
        save_state(self.state)
        self.redraw()

    def open_article(self, title):
        self.push_article(title)
        self.show_article()

    def article_top(self):
        """To the first block of the article being read."""
        self.tip_close()
        if self.wiki is not None:
            self.go(0)

    def article_step(self, step):
        """Back (-1) or forward (+1) through the articles visited, each at the paragraph
        you left it on."""
        if self.wiki is None:
            return
        history, at = self.wiki["history"], self.wiki["at"] + step
        if 0 <= at < len(history):
            history[self.wiki["at"]][1] = self.idx
            self.wiki["at"] = at
            self.show_article()

    def section_step(self, step, level=None):
        """To the start of the next (+1) or previous (-1) section of the article; with
        `level` 0, of the next top-level section."""
        target = section_target(self.sections, self.idx, step, level)
        if target is not None:
            self.go(target)

    def section_by_key(self, step):
        self.section_step(step)
        self.hold_until = time.time() + HOLD
        self.update()

    def on_link(self, _event):
        items = self.canvas.find_withtag("current")
        title = self.link_items.get(items[0]) if items else None
        if title and self.wiki is not None:
            self.open_article(title)

    # -- the target window ------------------------------------------------
    def find_target(self):
        self.target = None
        try:
            prop = self.xroot.get_full_property(self.net_list, Xatom.WINDOW)
            for wid in (prop.value if prop else []):
                win = self.d.create_resource_object("window", wid)
                try:
                    wm = win.get_wm_class()
                except error.XError:
                    continue
                if wm and any(self.args.over.lower() in c.lower() for c in wm):
                    win.change_attributes(event_mask=X.EnterWindowMask | X.LeaveWindowMask
                                          | X.StructureNotifyMask)
                    self.target = win
                    return
        except error.XError:
            pass

    def target_rect(self):
        """(x, y, w, h) of the target in root coordinates, or None if it isn't on screen."""
        if self.target is None:
            return None
        try:
            if self.target.get_attributes().map_state != X.IsViewable:
                return None
            g = self.target.get_geometry()
            c = self.xroot.translate_coords(self.target, 0, 0)
            return (c.x, c.y, g.width, g.height)
        except error.XError:
            self.target = None
            return None

    def active_id(self):
        prop = self.xroot.get_full_property(self.net_active, Xatom.WINDOW)
        return int(prop.value[0]) if prop and len(prop.value) else None

    # -- the box ----------------------------------------------------------
    def font(self, size):
        if size not in self.fonts:
            self.fonts[size] = tkfont.Font(family="Serif", size=size)
        return self.fonts[size]

    def render(self, rect):
        """Draw the paragraph for a target at `rect`; returns the box's (width, height)."""
        rx, ry, rw, rh = rect
        c = self.canvas
        c.delete("all")
        self.link_items = {}
        width = min(MAX_WIDTH, int(rw * 0.9))
        max_height = int(rh * 0.85)
        text, spans = self.pieces[self.idx]
        top = PAD + 16
        has_sections = any(self.sections)
        grid = self.button_grid(has_sections)
        rows = len(grid) if self.pinned else 1
        sizes = [s for s in FONT_SIZES if s <= self.args.font_size] or FONT_SIZES[-1:]
        for size in sizes:  # the biggest type that fits
            font = self.font(size)
            lines = layout_lines(text, spans, font.measure, width - 2 * PAD)
            line_height = font.metrics("linespace")
            foot = top + len(lines) * line_height + 8
            if foot + FOOT * rows + PAD // 2 <= max_height:
                break
        height = min(foot + FOOT * rows + PAD // 2, max_height)
        c.create_rectangle(1, 1, width - 1, height - 1, outline=BORDER, width=2)
        count = len(self.pieces)
        counter = f"block {self.idx + 1}/{count}"
        if self.repeats > 1 and self.interval > 0:
            counter = f"pass {self.pass_no}/{self.repeats} · {counter}"
        c.create_text(width - PAD, PAD - 4, anchor="ne", fill=DIM, font=self.small, text=counter)
        right = self.small.measure(counter)   # the width taken at the right of the header
        if has_sections:  # the mode is a button: click it to switch between skim and all
            mode_w = self.small.measure(self.mode) + 12
            mx = width - PAD - right - 6 - mode_w
            c.create_rectangle(mx, PAD - 5, mx + mode_w, PAD + 11, fill=KEY, outline="",
                               tags="mode")
            c.create_text(mx + mode_w // 2, PAD + 3, text=self.mode, fill=FG, font=self.small,
                          tags="mode")
            right += 6 + mode_w
        # the breadcrumb: article, a clickable < > pair, then the section
        crumbs = [self.label]
        if has_sections:
            crumbs += section_parts(self.sections[self.idx])
        # each < > pair steps what it sits next to. In a wiki: articles after the article
        # name, top-level sections after the heading, any section after the sub-heading,
        # and blocks beside the counter. In a book: blocks.
        if self.wiki is not None:
            history, at = self.wiki["history"], self.wiki["at"]
            pairs = [("aback", "anext", at > 0, at < len(history) - 1)]
            for back, forward, level in (("tback", "tnext", 0), ("sback", "snext", None)):
                pairs.append((back, forward,
                              section_target(self.sections, self.idx, -1, level) is not None,
                              section_target(self.sections, self.idx, 1, level) is not None))
        else:
            pairs = [("stepback", "stepnext", self.step_to(-1) is not None,
                      self.step_to(1) is not None)]
        block_pair = ("stepback", "stepnext", self.step_to(-1) is not None,
                      self.step_to(1) is not None)
        crumbs_with_pairs = min(len(crumbs), len(pairs))
        counter_pair = self.wiki is not None
        room = (width - 2 * PAD - right - 16 - 8 * len(crumbs)
                - 52 * (crumbs_with_pairs + counter_pair))
        natural = [self.bold.measure(t) for t in crumbs]
        if sum(natural) <= room:
            allowed = natural
        else:  # the article may take half, the sections share the rest
            first = min(natural[0], room // 2 if len(crumbs) > 1 else room)
            allowed = [first] + [(room - first) // max(1, len(crumbs) - 1)] * (len(crumbs) - 1)
        x = PAD
        for n, crumb in enumerate(crumbs):
            crumb = elide(crumb, self.bold.measure, allowed[n])
            c.create_text(x, PAD - 4, anchor="nw", fill=BORDER, font=self.bold, text=crumb,
                          tags={0: ("crumb_art",), 1: ("menu_top",), 2: ("menu_sub",)}.get(n, ()))
            x += self.bold.measure(crumb) + 8
            if n < len(pairs):
                x = self.draw_pair(x, *pairs[n]) + 4
        if counter_pair:
            self.draw_pair(width - PAD - right - 8 - 44, *block_pair)
        # where we are: a bar along the bottom, with a tick where each section starts
        x0, x1, bar = PAD, width - PAD, height - 7
        c.create_rectangle(x0, bar, x1, bar + 3, fill=KEY, outline="")
        c.create_rectangle(x0, bar, x0 + (x1 - x0) * (self.idx + 1) / count, bar + 3,
                           fill=BORDER, outline="")
        for start in section_starts(self.sections)[1:]:
            tick = x0 + (x1 - x0) * start / count
            c.create_line(tick, bar - 2, tick, bar + 5, fill=DIM)
        ascent = font.metrics("ascent")
        for n, line in enumerate(lines):
            y = top + n * line_height
            for x, run, target in line:
                item = c.create_text(PAD + x, y, anchor="nw", text=run, font=font,
                                     fill=LINK if target else FG,
                                     tags=("link",) if target else ())
                if target:
                    self.link_items[item] = target
                    underline = c.create_line(PAD + x, y + ascent + 1,
                                              PAD + x + font.measure(run), y + ascent + 1,
                                              fill=LINK, tags=("link",))
                    self.link_items[underline] = target
        if self.pinned:
            for row, buttons in enumerate(grid):
                x, y = PAD, foot + row * FOOT
                for tag, label in buttons:
                    w = 60 if tag == "close" else 82
                    c.create_rectangle(x, y, x + w, y + FOOT - 4, outline="",
                                       fill=RED if tag == "close" else KEY, tags=tag)
                    c.create_text(x + w // 2, y + FOOT // 2 - 2, text=label, fill=FG,
                                  font=("Sans", 9), tags=tag)
                    x += w + 8
        else:
            c.create_text(PAD, foot + FOOT // 2 - 2, anchor="w", fill=DIM, font=("Sans", 9),
                          text="shift + in from the left < back   forward > in from the right"
                               + ("   ·   click links" if self.link_items else ""))
        return width, height

    # -- the list of sections ----------------------------------------------
    def menu_arm(self, level):
        """The pointer is on a heading: open its list of sections if it stays a moment."""
        self.menu_disarm()
        if self.wiki is not None and any(self.sections) and self.menu is None:
            self.menu_timer = self.root.after(int(MENU_DWELL * 1000), self.menu_open, level)

    def tip_arm(self):
        """The pointer is on the article name: show the whole title if it stays a moment."""
        self.tip_close()
        if self.wiki is not None and self.pinned:
            self.tip_timer = self.root.after(400, self.tip_open)

    def tip_open(self):
        self.tip_timer = None
        items = self.canvas.find_withtag("crumb_art")
        if not (self.visible and self.pinned) or self.tip is not None or not items:
            return
        x0, _, _, y1 = self.canvas.bbox(items[0])
        tip = tk.Toplevel(self.root)
        tip.overrideredirect(True)
        tk.Label(tip, text=self.label, font=self.bold, bg=KEY, fg=FG, padx=8, pady=3,
                 wraplength=520, justify="left", borderwidth=1, relief="solid").pack()
        tip.update_idletasks()
        x = max(0, min(self.canvas.winfo_rootx() + x0,
                       self.root.winfo_screenwidth() - tip.winfo_reqwidth()))
        tip.geometry(f"+{x}+{self.canvas.winfo_rooty() + y1 + 3}")
        tip.lift()
        self.tip = tip

    def tip_close(self):
        if self.tip_timer is not None:
            self.root.after_cancel(self.tip_timer)
            self.tip_timer = None
        if self.tip is not None:
            self.tip.destroy()
            self.tip = None

    def menu_recheck(self):
        """A redraw replaces the headings, and the pointer resting on one sends no new Enter:
        look at what is under it and start the dwell again."""
        if self.menu is not None or not self.visible:
            return
        px, py = self.root.winfo_pointerxy()
        x, y = px - self.canvas.winfo_rootx(), py - self.canvas.winfo_rooty()
        under = self.canvas.find_overlapping(x, y, x, y)
        if self.tip is None and any("crumb_art" in self.canvas.gettags(i) for i in under):
            self.tip_arm()
            return
        for tag, level in (("menu_top", 0), ("menu_sub", 1)):
            if any(tag in self.canvas.gettags(item) for item in under):
                self.menu_arm(level)
                return

    def menu_disarm(self):
        if self.menu_timer is not None:
            self.root.after_cancel(self.menu_timer)
            self.menu_timer = None

    def menu_open(self, level):
        self.menu_timer = None
        if not (self.visible and self.pinned) or self.menu is not None:
            return
        entries, current = section_menu(self.sections, self.idx, level)
        if len(entries) < 2:
            return
        # the heading the list hangs from, in screen coordinates
        items = self.canvas.find_withtag(("menu_top", "menu_sub")[level])
        if not items:
            return
        x0, y0, x1, y1 = self.canvas.bbox(items[0])
        ox, oy = self.canvas.winfo_rootx(), self.canvas.winfo_rooty()
        self.menu_keep = (ox + x0, oy + y0, ox + x1, oy + y1)
        menu = tk.Toplevel(self.root)
        menu.overrideredirect(True)
        rows = min(len(entries), MENU_ROWS)
        lb = tk.Listbox(menu, height=rows, font=self.small, bg=BG, fg=FG, selectbackground=KEY,
                        selectforeground=FG, activestyle="none", highlightthickness=1,
                        highlightbackground=BORDER, borderwidth=0, exportselection=False,
                        width=max(12, min(48, max(len(label) for label, _ in entries) + 2)))
        for label, _ in entries:
            lb.insert("end", label)
        lb.selection_set(current)
        lb.see(current)
        lb.pack()
        lb.bind("<Motion>", lambda e: (lb.selection_clear(0, "end"),
                                       lb.selection_set(lb.nearest(e.y))))
        lb.bind("<ButtonRelease-1>",
                lambda e: self.menu_pick(entries[lb.nearest(e.y)][1]))
        menu.update_idletasks()
        mx = max(0, min(self.menu_keep[0], self.root.winfo_screenwidth() - menu.winfo_reqwidth()))
        my = self.menu_keep[3] + 1
        menu.geometry(f"+{mx}+{my}")
        menu.lift()
        self.menu = menu
        self.menu_rect = (mx, my, mx + menu.winfo_reqwidth(), my + menu.winfo_reqheight())
        self.menu_watch()

    def menu_watch(self):
        """Keep the list while the pointer is on it or on its heading; close it otherwise."""
        if self.menu is None:
            return
        px, py = self.root.winfo_pointerxy()
        keep = any(x0 <= px < x1 and y0 <= py < y1
                   for x0, y0, x1, y1 in (self.menu_rect, self.menu_keep))
        if keep:
            self.root.after(120, self.menu_watch)
        else:
            self.menu_close()

    def menu_close(self):
        self.menu_disarm()
        if self.menu is not None:
            self.menu.destroy()
        self.menu = self.menu_rect = self.menu_keep = None
        self.root.after_idle(self.update)

    def menu_pick(self, idx):
        self.menu_close()
        self.go(idx)

    def draw_pair(self, x, back_tag, next_tag, back_ok, next_ok):
        """A clickable < > pair in the header at x; the arrow with nowhere to go is dim.
        Returns the x after it."""
        for tag, glyph, ok in ((back_tag, "<", back_ok), (next_tag, ">", next_ok)):
            self.canvas.create_rectangle(x, PAD - 5, x + 20, PAD + 11, fill=KEY, outline="",
                                         tags=tag)
            self.canvas.create_text(x + 10, PAD + 3, text=glyph, fill=FG if ok else DIM,
                                    font=self.bold, tags=tag)
            x += 24
        return x

    def button_grid(self, has_sections):
        """The rows of (tag, label) buttons shown while pinned. The back buttons line up in
        the left column, the forward ones beside them."""
        grid = [[("close", "close")]   # block and section steps are the < > pairs in the header
                + ([("search", "search")] if self.wiki is not None else [])]
        settings = []
        if has_sections:
            settings.append(("mode", f"mode: {self.mode}"))
        if self.interval > 0:
            settings.append(("auto", "auto: " + (format_interval(self.interval)
                                                 if self.auto_on else "off")))
            settings.append(("repeat", f"repeat: {self.repeats}x"))
        if settings:
            grid.append(settings)
        return grid

    def dock(self, rect):
        """Draw for `rect` and put the box at --align within it."""
        rx, ry, rw, rh = rect
        w, h = self.render(rect)
        align = self.args.align
        x = rx + rw - w if "right" in align else rx if "left" in align else rx + (rw - w) // 2
        y = ry if align.startswith("top") else ry + rh - h if "bottom" in align else ry + (rh - h) // 2
        self.root.geometry(f"{w}x{h}+{x}+{y}")
        self.root.update_idletasks()
        self.box, self.placed = (x, y, w, h), rect
        self.root.after_idle(self.menu_recheck)

    def redraw(self):
        if self.visible and self.placed:
            self.dock(self.placed)

    # -- search ------------------------------------------------------------
    def search_arm(self):
        """The pointer is on the search button: open the field if it stays a moment (a pass across the
        button should not take the keyboard from the window below)."""
        self.search_disarm()
        if self.search is None:
            self.search_timer = self.root.after(int(MENU_DWELL * 1000), self.search_dwelt)

    def search_disarm(self):
        if self.search_timer is not None:
            self.root.after_cancel(self.search_timer)
            self.search_timer = None

    def search_dwelt(self):
        self.search_timer = None
        if self.search is None and self.visible and self.pinned:
            self.search_toggle()

    def search_toggle(self):
        """A text field just above the box (below it at the top of the screen): Enter opens
        the article that best matches, Escape or the search button again closes it."""
        self.search_disarm()
        if self.search is not None:
            self.search_close()
            return
        if self.wiki is None or not self.box:
            return
        self.tip_close()
        # a managed dialog, not an unmanaged window like the box: the window manager gives it the keyboard when it
        # opens, so it needs no SetInputFocus (which a sandboxed display, such as pip-vm's X11 filter, refuses)
        win = tk.Toplevel(self.root)
        win.title("work-read: search Wikipedia")
        win.attributes("-type", "dialog")
        entry = tk.Entry(win, font=self.small, bg=BG, fg=FG, insertbackground=FG,
                         highlightthickness=1, highlightbackground=BORDER, highlightcolor=KEY,
                         borderwidth=4, relief="flat",
                         exportselection=False)   # claiming PRIMARY is refused in a sandbox, and Tk exits on it
        entry.pack(fill="x")
        entry.bind("<Return>", lambda _: self.search_run(entry.get()))
        entry.bind("<Escape>", lambda _: self.search_close())
        win.protocol("WM_DELETE_WINDOW", self.search_close)
        win.update_idletasks()
        bx, by, bw, bh = self.box
        h = win.winfo_reqheight()
        win.geometry(f"{bw}x{h}+{bx}+{by - h if by >= h else by + bh}")
        win.lift()
        self.search, self.search_entry = win, entry
        entry.focus_set()

    def search_run(self, query):
        query = query.strip()
        if not query:
            return
        try:
            title = wiki.search_title(query, self.args.lang)
            problem = f"nothing found for “{query}”"
        except (OSError, ValueError, KeyError) as exc:
            title, problem = None, f"search failed: {exc}"
        if title is None:
            print(f"work-read: search for {query!r}: {problem}", file=sys.stderr, flush=True)  # say so in the field, selected, so typing replaces it
            self.search_entry.delete(0, "end")
            self.search_entry.insert(0, problem)
            self.search_entry.select_range(0, "end")
            return
        self.search_close()
        self.open_article(title)

    def search_close(self):
        if self.search is not None:
            self.search.destroy()
            self.search = self.search_entry = None
            self.root.after_idle(self.update)

    def hide(self):
        self.tip_close()
        self.search_disarm()
        self.search_close()
        if self.menu is not None:
            self.menu_close()
        self.pause_autoplay()
        self.root.withdraw()
        self.visible = self.pinned = False

    # -- reading ----------------------------------------------------------
    def go(self, idx):
        self.idx = max(0, min(idx, len(self.pieces) - 1))
        if self.wiki is not None:
            self.wiki["history"][self.wiki["at"]][1] = self.idx
        else:
            self.state["positions"][self.book] = self.idx
        save_state(self.state)
        self.redraw()
        self.arm_autoplay()

    def step_to(self, delta):
        """Where a step back (-1) or forward (+1) of the current mode goes, or None."""
        if self.mode == "skim" and any(self.sections):
            return step_target(skim_steps(self.sections, self.para_of), self.idx, delta)
        return self.idx + delta if 0 <= self.idx + delta < len(self.pieces) else None

    def step(self, delta):
        """Back (-1) or forward (+1) one step of the current mode: a block, or when skimming
        the first paragraph of the next section. True if it moved."""
        target = self.step_to(delta)
        if target is not None:
            self.go(target)
        return target is not None

    def arm_autoplay(self):
        """(Re)start the countdown to the next automatic step; any move restarts it. The
        countdown only runs while the box is showing (see resume_autoplay)."""
        self.pause_autoplay()
        self.refresh_speed()   # a new day is back at 5m
        self.auto_left = self.interval if self.interval > 0 and self.auto_on else None
        self.resume_autoplay()

    def pause_autoplay(self):
        """Stop the clock, keeping the time that was left."""
        if self.auto_timer is not None:
            self.root.after_cancel(self.auto_timer)
            self.auto_timer = None
            if self.auto_left is not None:
                self.auto_left = max(0.0, self.auto_left - (time.time() - self.auto_started))

    def resume_autoplay(self):
        """Run the clock, but only while the box is showing: while it is hidden (you are
        working in the window, or pointing at it) the countdown waits."""
        if self.auto_timer is None and self.auto_left is not None and self.visible:
            self.auto_started = time.time()
            self.auto_timer = self.root.after(max(1, int(self.auto_left * 1000)),
                                              self.autoplay_tick)

    def autoplay_tick(self):
        self.auto_timer = None
        if self.pinned:  # don't change the text under your hand: look again shortly
            self.auto_left = 5.0
            self.resume_autoplay()
        elif self.step(1):
            return
        elif self.pass_no < self.repeats:  # the end of a pass: read it through again
            self.pass_no += 1
            self.go(0)
        else:  # the last pass is done: keep waiting, in case you go back
            self.arm_autoplay()

    def cycle_repeats(self):
        """Clicking the repeat button: 1, 2, 3, 5 passes through the article, then round."""
        self.repeats = next_repeat(self.repeats)
        self.pass_no = 1
        self.state["repeats"] = self.repeats
        save_state(self.state)
        self.redraw()

    def toggle_mode(self):
        self.mode = "all" if self.mode == "skim" else "skim"
        self.pass_no = 1
        self.state["mode"] = self.mode
        save_state(self.state)
        self.redraw()

    def refresh_speed(self):
        """Restore the speed and on/off picked today. A setting from an earlier day is
        dropped: each day starts at DEFAULT_SPEED (5m) with autoplay on. Returns True if it
        was dropped (so the caller can re-arm the countdown)."""
        saved = self.state.get("speed")
        if not self.autoplay_enabled or not isinstance(saved, dict):
            return False
        if saved.get("day") == time.strftime("%Y-%m-%d") and saved.get("secs", 0) > 0:
            self.interval, self.auto_on = float(saved["secs"]), bool(saved.get("on", True))
            return False
        self.interval, self.auto_on = float(DEFAULT_SPEED), True
        del self.state["speed"]
        save_state(self.state)
        return True

    def save_speed(self):
        self.state["speed"] = {"secs": self.interval, "on": self.auto_on,
                               "day": time.strftime("%Y-%m-%d")}
        save_state(self.state)

    def cycle_auto(self):
        """Clicking the auto button: 1m, 2m, 5m, off, then round again. The choice holds
        until midnight."""
        if self.interval <= 0:
            return
        interval, self.auto_on = next_setting(self.interval, self.auto_on)
        self.interval = float(interval)
        self.save_speed()
        self.arm_autoplay()
        self.redraw()

    def toggle_auto(self):
        """The key: autoplay on or off, keeping the speed."""
        if self.interval <= 0:
            return
        self.auto_on = not self.auto_on
        self.save_speed()
        self.arm_autoplay()
        self.redraw()

    def schedule_midnight(self):
        """Wake up just after the next midnight to start the new day at 5m, autoplay on."""
        now = datetime.datetime.now()
        midnight = (now + datetime.timedelta(days=1)).replace(hour=0, minute=0, second=1,
                                                              microsecond=0)
        self.midnight_timer = self.root.after(int((midnight - now).total_seconds() * 1000) + 1,
                                              self.on_midnight)

    def on_midnight(self):
        if self.refresh_speed():
            self.arm_autoplay()
            self.redraw()
        self.schedule_midnight()

    def toggle_by_key(self, what):
        (self.toggle_mode if what == "mode" else self.toggle_auto)()
        self.hold_until = time.time() + HOLD
        self.update()

    def turn_by_key(self, delta):
        self.step(delta)
        self.hold_until = time.time() + HOLD
        self.update()

    def on_enter(self, x, y, state, mode):
        """The pointer crossed into the box. With shift held, in through the left edge goes
        back a paragraph and through the right edge forward; any other entry does nothing."""
        now = time.time()
        if mode != "NotifyNormal" or not self.visible or now - self.last_turn < COOLDOWN:
            return
        if int(state) & X.ShiftMask:
            step = turn_for(int(x), int(y), self.canvas.winfo_width(),
                            self.canvas.winfo_height())
            if step:
                self.last_turn = now
                self.step(step)
        self.update()

    # -- when to show -----------------------------------------------------
    def update(self):
        """Decide whether the box should be up, and when to look again."""
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        if self.search is not None:   # typing a search: stay as we are until it closes
            return
        now = time.time()
        delay = None
        try:
            rect = self.target_rect()
            hovered = shift = over = False
            if rect:
                p = self.xroot.query_pointer()
                x, y, w, h = rect
                hovered = x <= p.root_x < x + w and y <= p.root_y < y + h
                shift = bool(p.mask & X.ShiftMask)
                if self.visible and self.box:
                    bx, by, bw, bh = self.box
                    over = bx <= p.root_x < bx + bw and by <= p.root_y < by + bh
                    if self.menu_rect:  # the list of sections hangs off the box
                        mx0, my0, mx1, my1 = self.menu_rect
                        over = over or (mx0 <= p.root_x < mx1 and my0 <= p.root_y < my1)
            held = now < self.hold_until
            pinned = self.visible and over and (shift or self.pinned)
            if pinned != self.pinned:  # the button row changes
                self.pinned = pinned
                self.redraw()
            engaged = (bool(rect) and not (shift and self.visible) and not pinned and not held
                       and (hovered or self.active_id() == self.target.id))
            if held:
                delay = self.hold_until - now
            if rect is None:
                self.engaged_since = self.calm_since = None
                if self.visible:
                    self.hide()
            elif engaged:
                self.calm_since = None
                self.engaged_since = self.engaged_since or now
                if self.visible:
                    if now - self.engaged_since >= HIDE_DELAY:
                        self.hide()
                    else:
                        delay = self.engaged_since + HIDE_DELAY - now
            else:
                self.engaged_since = None
                self.calm_since = self.calm_since or now
                if not self.visible:
                    if shift or held or now - self.calm_since >= self.args.show_delay:
                        self.dock(rect)
                        self.root.deiconify()
                        self.root.lift()
                        self.visible = True
                        self.resume_autoplay()
                    else:
                        delay = self.calm_since + self.args.show_delay - now
                elif rect != self.placed:  # the target moved or was resized
                    self.dock(rect)
            if hovered:
                delay = TICK if delay is None else min(delay, TICK)  # watch for shift
        except error.XError:
            self.hide()
            self.find_target()
            delay = 1.0
        if delay is not None:
            self.timer = self.root.after(max(1, int(delay * 1000)), self.update)
        if self.d.pending_events():  # a round trip above may have queued some
            self.root.after_idle(self.on_x)

    def on_x(self, *_):
        try:
            while self.d.pending_events():
                ev = self.d.next_event()
                if ev.type == X.PropertyNotify and ev.atom == self.net_list:
                    self.find_target()
        except error.XError:
            self.find_target()
        self.update()

    # -- running ----------------------------------------------------------
    def run(self):
        wake_r, wake_w = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        signal.set_wakeup_fd(wake_w)  # a signal wakes Tk's loop so Python can run the handler
        self.root.tk.createfilehandler(wake_r, tk.READABLE, lambda *_: os.read(wake_r, 4096))
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, lambda *_: self.root.destroy())
        signal.signal(signal.SIGUSR1, lambda *_: self.root.after_idle(self.turn_by_key, 1))
        signal.signal(signal.SIGUSR2, lambda *_: self.root.after_idle(self.turn_by_key, -1))
        signal.signal(signal.SIGRTMIN, lambda *_: self.root.after_idle(self.section_by_key, 1))
        signal.signal(signal.SIGRTMIN + 1,
                      lambda *_: self.root.after_idle(self.section_by_key, -1))
        signal.signal(signal.SIGRTMIN + 2,
                      lambda *_: self.root.after_idle(self.toggle_by_key, "mode"))
        signal.signal(signal.SIGRTMIN + 3,
                      lambda *_: self.root.after_idle(self.toggle_by_key, "auto"))
        self.root.tk.createfilehandler(self.d.fileno(), tk.READABLE, self.on_x)
        PID_FILE.write_text(str(os.getpid()))
        self.find_target()
        self.arm_autoplay()
        self.update()
        try:
            self.root.mainloop()
        finally:
            PID_FILE.unlink(missing_ok=True)


def poke(sig, what):
    """--next / --prev: tell the running work-read."""
    try:
        os.kill(int(PID_FILE.read_text()), sig)
    except (OSError, ValueError):
        sys.exit(f"work-read: not running (nothing to send {what} to)")


def main():
    ap = argparse.ArgumentParser(
        prog="work-read",
        description="Show a paragraph of a book, or of a Wikipedia article, over another "
                    "window. It hides while you point at or work in that window and returns "
                    "after a calm second; shift keeps it up, with buttons and (Wikipedia) "
                    "clickable links. With shift held, enter the box through its left edge to "
                    "go back a paragraph, through its right edge to go forward; entering "
                    "without shift, or through the top or bottom, does nothing. The place is "
                    "saved per book, and for Wikipedia per article visited.")
    ap.add_argument("--over", metavar="WM_CLASS", help="the window to sit over (part of its "
                    "WM_CLASS, case-insensitive), as in work-movie --over")
    ap.add_argument("--book", metavar="FILE", help="a plain-text book; remembered, and resumed "
                    "where you left it")
    ap.add_argument("--wiki", nargs="?", const="", metavar="TITLE", help="read Wikipedia "
                    "instead of a book: open the article TITLE, or with no title carry on "
                    "where you were (a random article the first time). Links in the text "
                    "are clickable while shift keeps the box up, and the « article and article » "
                    "buttons go back and forward through the articles you have read")
    ap.add_argument("--lang", default="en", metavar="CODE",
                    help="the Wikipedia language edition (default en)")
    ap.add_argument("--align", default="bottom-right", help="where in the target: top, bottom, "
                    "left, right combinations like bottom-left, or center (default bottom-right)")
    ap.add_argument("--font-size", type=int, default=12, metavar="POINTS",
                    help="the largest type to use; a long paragraph shrinks to fit (default 12)")
    ap.add_argument("--max-chars", type=int, default=400, metavar="N",
                    help="split longer paragraphs into pieces of at most N characters, "
                         "joined with … (0 = never split; default 400). Changing it changes "
                         "the numbering, so a saved place may land somewhere else")
    ap.add_argument("--show-delay", type=float, default=1.0, metavar="SECONDS",
                    help="calm time before the box comes back (default 1)")
    ap.add_argument("--mode", choices=("skim", "all"), help="skim: step through the first "
                    "paragraph of each section of an article; all: every block (remembered; "
                    "default skim). Back and forward, by keys, buttons, the < > pair and "
                    "autoplay, all move by one step of the mode")
    ap.add_argument("--autoplay", type=parse_interval, metavar="TIME", help="take one step "
                    "forward every TIME (like 90s, 5m, 1h; 0 = never). Not while the box is "
                    "pinned, and any move restarts the count. Default: 5m for Wikipedia, "
                    "off for books")
    ap.add_argument("--next", action="store_true", help="tell the running work-read to go "
                    "forward one step (bind it to a key), then exit")
    ap.add_argument("--prev", action="store_true", help="the same, back one step")
    ap.add_argument("--toggle-mode", action="store_true", help="the same, switching between "
                    "skim and all")
    ap.add_argument("--toggle-auto", action="store_true", help="the same, switching autoplay "
                    "on and off")
    ap.add_argument("--next-section", action="store_true", help="the same, to the start of "
                    "the next section of the article")
    ap.add_argument("--prev-section", action="store_true", help="the same, to the start of "
                    "this section, or of the previous one if you are already at the start")
    args = ap.parse_args()
    for flag, sig in (("next", signal.SIGUSR1), ("prev", signal.SIGUSR2),
                      ("next_section", signal.SIGRTMIN), ("prev_section", signal.SIGRTMIN + 1),
                      ("toggle_mode", signal.SIGRTMIN + 2), ("toggle_auto", signal.SIGRTMIN + 3)):
        if getattr(args, flag):
            poke(sig, "--" + flag.replace("_", "-"))
            return
    if not args.over:
        ap.error("--over WM_CLASS is required")
    state = load_state()
    book = None
    if args.wiki is None:
        book = str(Path(args.book).expanduser().resolve()) if args.book else state["book"]
        if not book:
            ap.error("no book yet: give --book FILE (or --wiki)")
        if not paragraphs(book, args.max_chars):
            sys.exit(f"work-read: no paragraphs found in {book}")
        state["book"] = book
        save_state(state)
    Reader(args, state, book).run()
