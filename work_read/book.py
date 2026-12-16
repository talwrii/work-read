"""The text side of work-read: paragraphs, splitting, line layout, the saved place, page turns.

No X11 or Tk in here, so it can be tested anywhere.

A *piece* is what the box shows: ``(text, spans)``, where each span is
``(start, end, target)`` marking ``text[start:end]`` as a link to `target`
(books have no spans).
"""
import json
import math
import os
import re
from pathlib import Path

CONFIG = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "work-read" / "state.json"
MIN_PARAGRAPH = 50  # characters: shorter lines are headings, verse breaks, page furniture
SENTENCE_END = re.compile(r"[.!?][\"'”’)\]]*\s")
ELLIPSIS = "…"
HISTORY_LIMIT = 200  # articles remembered for back/forward


def piece_ranges(text, limit):
    """[(start, end)] cutting `text` into pieces of at most `limit` characters (0 = no
    limit), about equal in length, at a sentence end if there is a reasonable one, else at
    a space. The spaces at the cuts belong to no piece."""
    if limit <= 0 or len(text) <= limit:
        return [(0, len(text))]
    ranges, pos = [], 0
    while len(text) - pos > limit:
        rest = text[pos:]
        target = len(rest) / math.ceil(len(rest) / limit)
        window = rest[:min(limit, int(target * 1.2) + 1)]
        ends = [m.end() for m in SENTENCE_END.finditer(window) if m.end() >= target * 0.6]
        space = window.rfind(" ")
        cut = ends[-1] if ends else space if space > target * 0.5 else len(window)
        end = pos + cut
        stop = end
        while stop > pos and text[stop - 1] == " ":
            stop -= 1
        ranges.append((pos, stop))
        pos = end
        while pos < len(text) and text[pos] == " ":
            pos += 1
    ranges.append((pos, len(text)))
    return ranges


def split_paragraph(text, limit):
    """`text` cut by piece_ranges. Every piece but the last ends with "…" and every piece
    but the first starts with it."""
    pieces = [text[s:e] for s, e in piece_ranges(text, limit)]
    last = len(pieces) - 1
    return [(ELLIPSIS + " " if i else "") + p + (" " + ELLIPSIS if i < last else "")
            for i, p in enumerate(pieces)]


def split_spans(text, spans, limit):
    """Like split_paragraph, but for a text with link spans: [(text, spans)]. A link that
    runs across a cut is kept, clipped, in both pieces."""
    ranges = piece_ranges(text, limit)
    last = len(ranges) - 1
    out = []
    for i, (start, end) in enumerate(ranges):
        prefix = ELLIPSIS + " " if i else ""
        suffix = " " + ELLIPSIS if i < last else ""
        shift = len(prefix) - start
        clipped = tuple((max(a, start) + shift, min(b, end) + shift, target)
                        for a, b, target in spans if a < end and b > start)
        out.append((prefix + text[start:end] + suffix, clipped))
    return out


def paragraphs(path, max_chars=0):
    """The book's paragraphs, each on one line.

    Project Gutenberg's licence header and footer are cut off, paragraphs are
    split on blank lines, and short ones and CHAPTER headings are dropped
    (the rules back-read and book-by-para use). Paragraphs longer than
    `max_chars` are split with split_paragraph.
    """
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    start = next((i + 1 for i, line in enumerate(lines) if line.startswith("*** START OF")), 0)
    end = next((i for i, line in enumerate(lines) if line.startswith("*** END OF")), len(lines))
    text = "\n".join(lines[start:end])
    paras = [" ".join(p.split()) for p in text.split("\n\n") if p.strip()]
    kept = [p for p in paras if len(p) >= MIN_PARAGRAPH and not p.startswith("CHAPTER")]
    return [piece for p in kept for piece in split_paragraph(p, max_chars)]


def layout_lines(text, spans, measure, width):
    """Wrap a piece into lines no wider than `width` (a word wider than that gets a line to
    itself). `measure(str)` is the width of a string in pixels.

    Returns a list of lines; each is a list of runs ``(x, text, target)``, where `target`
    is the link the run belongs to or None. A word is cut into several runs where a link
    starts or ends inside it, so the runs of one word stay together on a line.
    """
    link_at = [None] * len(text)
    for start, end, target in spans:
        for i in range(max(0, start), min(end, len(text))):
            if link_at[i] is None:
                link_at[i] = target
    words, i = [], 0
    while i < len(text):
        if text[i] == " ":
            i += 1
            continue
        runs, j = [], i
        while j < len(text) and text[j] != " ":
            k = j
            while k < len(text) and text[k] != " " and link_at[k] == link_at[j]:
                k += 1
            runs.append((text[j:k], link_at[j]))
            j = k
        words.append(runs)
        i = j
    space = measure(" ")
    lines, line, x = [], [], 0
    for runs in words:
        if line and x + space + sum(measure(t) for t, _ in runs) > width:
            lines.append(line)
            line, x = [], 0
        if line:
            x += space
        for t, target in runs:
            line.append((x, t, target))
            x += measure(t)
    if line:
        lines.append(line)
    return lines


SECTION_SEP = " › "   # between a heading and its sub-heading in a section name


def section_parts(name):
    """["Biography", "Early adulthood"] for "Biography › Early adulthood"."""
    return name.split(SECTION_SEP)


def section_starts(sections, level=None):
    """The indexes where a new section begins; `sections` has one name per piece. With
    `level` 0 only the top-level headings count (a new sub-heading is not a new section)."""
    keys = sections if level is None else [section_parts(n)[0] for n in sections]
    return [i for i, key in enumerate(keys) if i == 0 or key != keys[i - 1]]


def section_menu(sections, idx, level):
    """The sections to pick from when hovering over a heading in the header, as
    ([(label, first piece)], index of the current one). Level 0: the top-level sections.
    Level 1: the sections inside the current top-level one (its opening part, before any
    sub-heading, is labelled "(start)")."""
    top = section_parts(sections[idx])[0]
    entries = []
    for start in section_starts(sections, 0 if level == 0 else None):
        parts = section_parts(sections[start])
        if level == 0:
            entries.append((parts[0], start))
        elif parts[0] == top:
            entries.append((parts[-1] if len(parts) > 1 else "(start)", start))
    current = max((n for n, (_, start) in enumerate(entries) if start <= idx), default=0)
    return entries, current


def section_target(sections, idx, step, level=None):
    """The piece to jump to for the next (+1) or previous (-1) section: from the middle of
    a section, "previous" goes to the start of that section; None if there's nowhere to go.
    `level` 0 steps through top-level sections only."""
    starts = section_starts(sections, level)
    if step > 0:
        return next((s for s in starts if s > idx), None)
    return next((s for s in reversed(starts) if s < idx), None)


def skim_steps(sections, para_of):
    """The pieces to visit when skimming: all the blocks of the first paragraph of each
    section. `sections` and `para_of` hold, per piece, its section name and the number of
    the paragraph it was cut from."""
    steps = []
    for start in section_starts(sections):
        j = start
        while j < len(sections) and sections[j] == sections[start] and para_of[j] == para_of[start]:
            steps.append(j)
            j += 1
    return steps


def step_target(steps, idx, delta):
    """The next (+1) or previous (-1) of `steps` from piece `idx`; None past either end."""
    if delta > 0:
        return next((i for i in steps if i > idx), None)
    return next((i for i in reversed(steps) if i < idx), None)


def parse_interval(text):
    """'300', '90s', '5m', '1.5h' -> seconds (0 = off)."""
    text = str(text).strip().lower()
    units = {"s": 1, "m": 60, "h": 3600}
    seconds = float(text[:-1]) * units[text[-1]] if text[-1:] in units else float(text)
    if seconds < 0:
        raise ValueError("an interval can't be negative")
    return seconds


AUTOPLAY_SPEEDS = (60, 120, 300)   # seconds: what clicking the auto button cycles through
DEFAULT_SPEED = 300                # ... and what each new day starts at


def next_speed(current):
    """The speed after `current` in the cycle (1m, 2m, 5m, then round again); a speed that
    isn't in it, like --autoplay 90s, goes to the next one up."""
    return next((s for s in AUTOPLAY_SPEEDS if s > current), AUTOPLAY_SPEEDS[0])


REPEATS = (1, 2, 3, 5)   # passes through an article that autoplay makes; clicking cycles them


def next_repeat(current):
    """1 -> 2 -> 3 -> 5 -> 1 (anything else goes to 1)."""
    return next((r for r in REPEATS if r > current), REPEATS[0])


def next_setting(interval, on):
    """The autoplay setting after (interval, on) when clicking: 1m, 2m, 5m, off, 1m, ...
    Returns (interval, on); off keeps the interval it had."""
    if not on:
        return AUTOPLAY_SPEEDS[0], True
    if interval >= AUTOPLAY_SPEEDS[-1]:
        return interval, False
    return next_speed(interval), True


def format_interval(seconds):
    """300 -> '5m', 90 -> '90s', 7200 -> '2h'."""
    for unit, size in (("h", 3600), ("m", 60)):
        if seconds >= size and seconds % size == 0:
            return f"{int(seconds // size)}{unit}"
    return f"{int(seconds)}s"


def elide(text, measure, max_width):
    """`text` cut short with "…" so that measure(result) <= max_width."""
    if measure(text) <= max_width:
        return text
    while text and measure(text + "…") > max_width:
        text = text[:-1]
    return text.rstrip() + "…"


def turn_for(x, y, width, height):
    """Which way entering a box of width x height at (x, y) turns the page: in through the
    left edge goes back (-1), through the right edge forward (+1), through the top or
    bottom nothing (0). The edge is the nearest one; a tie counts as nothing."""
    distance = {0: min(y, height - 1 - y), -1: x, 1: width - 1 - x}
    return min(distance, key=distance.get)


def load_state(path=None):
    try:
        data = json.loads((path or CONFIG).read_text())
    except (OSError, ValueError):
        data = {}
    data.setdefault("book", "")
    data.setdefault("positions", {})
    data.setdefault("wiki", {"history": [], "at": 0})  # [[title, paragraph], ...], and where we are
    return data


def save_state(state, path=None):
    path = path or CONFIG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1) + "\n")


def position(state, book, count):
    """Where to resume `book`: the saved paragraph, kept within the book."""
    return max(0, min(int(state["positions"].get(book, 0)), count - 1))
