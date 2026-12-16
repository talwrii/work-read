import pytest

from work_read import wiki
from work_read.book import (elide, format_interval, layout_lines, parse_interval,
                            section_starts, section_target, skim_steps, split_spans,
                            step_target)

HTML = (
    '<div class="mw-parser-output"><p class="mw-empty-elt"></p>'
    '<p>The <a href="/wiki/Cat" title="Cat">cat</a> is a <b>small</b> animal'
    '<sup class="reference"><a href="#cite_note-1">[1]</a></sup>. See '
    '<a href="/wiki/File:X.jpg">img</a> and <a href="/wiki/Dog#Origins">dogs</a>, plus '
    '<a class="new" href="/w/index.php?title=Zed&amp;action=edit&amp;redlink=1">red</a> '
    'things   go on\nfor a while.</p>'
    '<table><tr><td><p>An infobox paragraph that is long enough to count but is in a table '
    'so it must be skipped.</p></td></tr></table>'
    '<ul><li>a list item, which is not a paragraph</li></ul>'
    '<p>Second paragraph, long enough to keep, with an '
    '<a href="https://example.org" class="external">external</a> link and '
    '<a href="./Star_Trek:_Voyager">a title with a colon</a>.</p></div>')


def test_parse_keeps_paragraph_text_and_article_links_only():
    paragraphs = wiki.parse_article(HTML)
    assert len(paragraphs) == 2
    text, spans, section = paragraphs[0]
    assert text == ("The cat is a small animal. See img and dogs, plus red things go on "
                    "for a while.")
    assert [(text[a:b], t) for a, b, t in spans] == [("cat", "Cat"), ("dogs", "Dog")]
    assert section == "Introduction"
    text, spans, _ = paragraphs[1]
    assert [(text[a:b], t) for a, b, t in spans] == [
        ("a title with a colon", "Star Trek: Voyager")]


def test_paragraphs_know_their_section():
    html = ('<p>' + 'lead paragraph text ' * 3 + '</p>'
            '<div class="mw-heading mw-heading2"><h2 id="History">History</h2></div>'
            '<p>' + 'history paragraph text ' * 3 + '</p>'
            '<h3>Early   years</h3><p>' + 'early paragraph text ' * 3 + '</p>'
            '<h3>Later</h3><p>' + 'later paragraph text ' * 3 + '</p>'
            '<h2>Legacy <span class="mw-editsection">[edit]</span></h2>'
            '<p>' + 'legacy paragraph text ' * 3 + '</p>')
    assert [section for _, _, section in wiki.parse_article(html)] == [
        "Introduction", "History", "History › Early years", "History › Later", "Legacy"]


def test_skim_visits_each_sections_first_paragraph_only():
    sections = ["A", "A", "A", "A", "B", "B", "C"]
    para_of = [0, 0, 1, 2, 3, 4, 5]      # paragraph 0 was cut into two blocks
    steps = skim_steps(sections, para_of)
    assert steps == [0, 1, 4, 6]
    assert step_target(steps, 0, 1) == 1
    assert step_target(steps, 1, 1) == 4
    assert step_target(steps, 3, 1) == 4          # from the middle of a skipped stretch
    assert step_target(steps, 6, 1) is None       # nothing after the last
    assert step_target(steps, 4, -1) == 1
    assert step_target(steps, 0, -1) is None


def test_intervals():
    assert [parse_interval(t) for t in ("300", "90s", "5m", "1.5h", " 0 ")] == [
        300, 90, 300, 5400, 0]
    assert [format_interval(s) for s in (300, 90, 7200, 45)] == ["5m", "90s", "2h", "45s"]
    with pytest.raises(ValueError):
        parse_interval("soon")
    with pytest.raises(ValueError):
        parse_interval("-5m")


def test_elide():
    assert elide("short", len, 10) == "short"
    assert elide("a longer title", len, 8) == "a longe…"
    assert len(elide("a longer title", len, 8)) <= 8
    assert elide("anything", len, 0) == "…"


def test_section_starts_and_targets():
    sections = ["A", "A", "A", "B", "B", "C"]
    assert section_starts(sections) == [0, 3, 5]
    assert section_target(sections, 0, 1) == 3      # next section
    assert section_target(sections, 3, 1) == 5
    assert section_target(sections, 5, 1) is None   # nothing after the last
    assert section_target(sections, 4, -1) == 3     # mid-section: back to its start
    assert section_target(sections, 3, -1) == 0     # at a start: the previous section
    assert section_target(sections, 0, -1) is None
    assert section_target([], 0, 1) is None


@pytest.mark.parametrize("href, title", [
    ("/wiki/Cat", "Cat"),
    ("/wiki/Ada_Lovelace#Early_life", "Ada Lovelace"),
    ("/wiki/Caf%C3%A9", "Café"),
    ("./Star_Trek:_Voyager", "Star Trek: Voyager"),
    ("/wiki/File:X.jpg", None),
    ("/wiki/Category:Cats", None),
    ("/wiki/Help:Contents", None),
    ("#cite_note-1", None),
    ("https://example.org", None),
    ("/w/index.php?title=Zed&action=edit&redlink=1", None),
    ("/wiki/", None)])
def test_link_target(href, title):
    assert wiki.link_target(href) == title


def test_build_collapses_whitespace_and_keeps_spans_aligned():
    text, spans = wiki.build([("  a  ", None), ("link", "T"), (" b\n", None)])
    assert text == "a link b"
    assert [(text[a:b], t) for a, b, t in spans] == [("link", "T")]


def test_split_spans_keeps_links_aligned_through_the_cuts():
    text = ("The first sentence names Cat here. The second sentence names Dog there. "
            "The third sentence names Cat Dog together. The fourth is plain text.")
    spans = tuple((m, m + 3, t) for t in ("Cat", "Dog")
                  for m in [i for i in range(len(text)) if text.startswith(t, i)])
    pieces = split_spans(text, spans, 80)
    assert len(pieces) > 1
    seen = 0
    for piece, piece_spans in pieces:
        for a, b, target in piece_spans:
            assert piece[a:b] == target
            seen += 1
    assert seen == len(spans)


def test_split_spans_clips_a_link_across_a_cut():
    text = "aaaa bbbb cccc dddd"
    pieces = split_spans(text, ((5, 14, "X"),), 10)  # "bbbb cccc" runs over the cut
    joined = [piece[a:b] for piece, spans in pieces for a, b, _ in spans]
    assert "".join(joined).replace(" ", "") == "bbbbcccc"


def test_split_spans_without_a_limit_changes_nothing():
    assert split_spans("hello world", ((0, 5, "H"),), 0) == [("hello world", ((0, 5, "H"),))]


def test_layout_wraps_and_marks_link_runs():
    lines = layout_lines("one two three four", ((4, 7, "T"),), len, 9)
    assert [[t for _, t, _ in line] for line in lines] == [["one", "two"], ["three"], ["four"]]
    assert lines[0][1] == (4, "two", "T") and lines[0][0] == (0, "one", None)


def test_layout_splits_a_word_where_a_link_ends():
    (line,) = layout_lines("see Cat, then", ((4, 7, "Cat"),), len, 80)
    assert [(x, t, target) for x, t, target in line] == [
        (0, "see", None), (4, "Cat", "Cat"), (7, ",", None), (9, "then", None)]


def test_layout_gives_an_overlong_word_a_line_of_its_own():
    lines = layout_lines("a bbbbbbbbbbbb c", (), len, 5)
    assert [[t for _, t, _ in line] for line in lines] == [["a"], ["bbbbbbbbbbbb"], ["c"]]
