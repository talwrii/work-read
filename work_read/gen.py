"""Text written by `claude -p`, for work-read.

`generate(topic)` asks claude for a piece of plain prose about `topic`, saves it as a
text file (blank-line-separated paragraphs, which is what work-read's book mode reads)
and returns the path. The same topic gives the same file again, so a place in it is
remembered like a book's; pass `fresh=True` to write it anew.
"""
import hashlib
import os
import re
import subprocess
from pathlib import Path

CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "work-read" / "gen"
TIMEOUT = 300
RANDOM_TOPIC = "something surprising and interesting that most people don't know about"
PROMPT = """\
Write about: {topic}

Write roughly {paragraphs} paragraphs of {words} words or so each, in plain prose that is
good to read one paragraph at a time: every paragraph must stand on its own and be
interesting in itself. Separate paragraphs with a blank line. No title, headings, bullet
points, markdown, or introduction or closing remarks about the task: output only the text.
"""


def slug(topic):
    words = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")[:40] or "topic"
    return f"{words}-{hashlib.sha1(topic.encode()).hexdigest()[:8]}"


def clean(text):
    """Strip markdown the model adds despite being told not to."""
    text = re.sub(r"^\s*#+\s.*$", "", text, flags=re.M)   # headings
    text = re.sub(r"(\*\*|__|\*|`)", "", text)             # emphasis, code
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"


def run_claude(prompt, model):
    cmd = ["claude", "-p", "--model", model, "--tools", "", "--no-session-persistence", prompt]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(f"claude -p failed: {exc}")
    if done.returncode != 0 or not done.stdout.strip():
        raise OSError(f"claude -p failed: {(done.stderr or done.stdout).strip()[:200]}")
    return done.stdout


def generate(topic="", model="haiku", paragraphs=12, words=80, fresh=False):
    """The path of a text file about `topic` (anything if empty), written by claude if it
    isn't already there. OSError if claude fails."""
    topic = topic.strip() or RANDOM_TOPIC
    path = CACHE / f"{slug(topic)}.txt"
    if fresh or not path.exists():
        text = clean(run_claude(PROMPT.format(topic=topic, paragraphs=paragraphs, words=words),
                                model))
        CACHE.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return path
