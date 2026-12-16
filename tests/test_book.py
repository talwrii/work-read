import pytest

from work_read.book import (load_state, paragraphs, position, save_state, split_paragraph,
                            turn_for)

BOOK = """The Project Gutenberg eBook of Something

licence text that is long enough to count as a paragraph on its own, honestly.

*** START OF THE PROJECT GUTENBERG EBOOK SOMETHING ***

CHAPTER I

Short.

This is the first real paragraph, wrapped over
two lines, and long enough to be kept by the filter.

Another paragraph that is also comfortably longer than the fifty character minimum.

*** END OF THE PROJECT GUTENBERG EBOOK SOMETHING ***

Trailing licence text, also long enough to be a paragraph if it were not cut off.
"""


@pytest.fixture
def book(tmp_path):
    path = tmp_path / "book.txt"
    path.write_text(BOOK)
    return path


def test_paragraphs_cut_the_licence_and_join_lines(book):
    assert paragraphs(book) == [
        "This is the first real paragraph, wrapped over two lines, and long enough to be kept "
        "by the filter.",
        "Another paragraph that is also comfortably longer than the fifty character minimum.",
    ]


def test_paragraphs_without_markers_keep_everything_long_enough(tmp_path):
    path = tmp_path / "plain.txt"
    path.write_text("short\n\n" + "x" * 60 + "\n")
    assert paragraphs(path) == ["x" * 60]


LONG = ("The first sentence is here. The second sentence follows it closely. A third one comes "
        "next, and it runs on a little. Then a fourth sentence arrives. Finally the fifth ends it.")


def test_short_paragraphs_are_not_split():
    assert split_paragraph("short enough", 100) == ["short enough"]
    assert split_paragraph(LONG, 0) == [LONG]


def test_long_paragraphs_split_at_sentences_with_ellipses():
    pieces = split_paragraph(LONG, 100)
    assert len(pieces) > 1
    assert pieces[0].endswith(" …") and not pieces[0].startswith("…")
    assert pieces[-1].startswith("… ") and not pieces[-1].endswith("…")
    assert all(p.startswith("… ") and p.endswith(" …") for p in pieces[1:-1])
    bare = [p.removeprefix("… ").removesuffix(" …") for p in pieces]
    assert all(len(b) <= 100 for b in bare)
    assert all(b.rstrip().endswith(".") for b in bare)       # cut at sentence ends
    assert " ".join(bare) == LONG                            # nothing lost or added


def test_split_without_sentence_ends_cuts_at_spaces_and_survives_unbroken_text():
    words = " ".join(["word"] * 60)
    bare = [p.removeprefix("… ").removesuffix(" …") for p in split_paragraph(words, 50)]
    assert all(len(b) <= 50 and not b.startswith(" ") for b in bare)
    assert " ".join(bare) == words
    assert len(split_paragraph("x" * 205, 100)) == 3         # no space to cut at: hard cut


def test_pieces_are_about_equal():
    sizes = [len(p) for p in split_paragraph(LONG, 100)]
    assert max(sizes) - min(sizes) < 60


def test_paragraphs_splits_long_ones(tmp_path):
    path = tmp_path / "b.txt"
    path.write_text(LONG + "\n\n" + "x" * 60 + "\n")
    got = paragraphs(path, 100)
    assert got[-1] == "x" * 60 and len(got) > 2 and got[0].endswith("…")


@pytest.mark.parametrize("x, y, step", [
    (0, 50, -1),      # in through the left edge: back
    (3, 20, -1),
    (299, 50, 1),     # in through the right edge: forward
    (296, 80, 1),
    (150, 0, 0),      # in from the top: nothing
    (150, 99, 0),     # in from the bottom: nothing
    (150, 50, 0),     # the middle: nothing
    (2, 1, 0),        # a corner is a tie between edges: nothing
    (297, 98, 0)])
def test_turn_for_follows_the_edge_entered_through(x, y, step):
    assert turn_for(x, y, 300, 100) == step


def test_state_roundtrip_and_defaults(tmp_path):
    path = tmp_path / "sub" / "state.json"
    assert load_state(path) == {"book": "", "positions": {},
                                "wiki": {"history": [], "at": 0}}
    save_state({"book": "/a.txt", "positions": {"/a.txt": 4}}, path)
    assert load_state(path)["positions"] == {"/a.txt": 4}


def test_position_is_kept_inside_the_book():
    state = {"book": "b", "positions": {"b": 99}}
    assert position(state, "b", 10) == 9
    assert position(state, "other", 10) == 0
    assert position({"book": "b", "positions": {"b": -3}}, "b", 10) == 0


def test_section_steps_by_level():
    from work_read.book import section_parts, section_starts, section_target
    s = ["Introduction"] * 2 + ["History"] * 2 + ["Life › Early"] * 2 + ["Life › Later"] + ["Works"] * 2
    assert section_starts(s) == [0, 2, 4, 6, 7]
    assert section_starts(s, 0) == [0, 2, 4, 7]
    assert section_target(s, 4, 1, 0) == 7 and section_target(s, 4, 1) == 6
    assert section_target(s, 6, -1, 0) == 4 and section_target(s, 0, -1, 0) is None
    assert section_parts("Life › Early") == ["Life", "Early"]
    assert section_parts("Introduction") == ["Introduction"]


def test_section_menu_lists_the_sections_at_a_level():
    from work_read.book import section_menu
    s = ["Introduction"] * 2 + ["History"] * 2 + ["Life"] + ["Life › Early"] * 2 + ["Life › Later"] + ["Works"] * 2
    assert section_menu(s, 6, 0) == ([("Introduction", 0), ("History", 2), ("Life", 4), ("Works", 8)], 2)
    assert section_menu(s, 6, 1) == ([("(start)", 4), ("Early", 5), ("Later", 7)], 1)
    assert section_menu(s, 0, 0)[1] == 0 and section_menu(s, 9, 0)[1] == 3


def test_autoplay_speed_cycle():
    from work_read.book import AUTOPLAY_SPEEDS, DEFAULT_SPEED, next_speed
    assert AUTOPLAY_SPEEDS == (60, 120, 300) and DEFAULT_SPEED == 300
    assert [next_speed(s) for s in (60, 120, 300)] == [120, 300, 60]
    assert next_speed(90) == 120 and next_speed(3600) == 60   # not in the cycle: next one up


def test_autoplay_click_cycle_has_an_off_step():
    from work_read.book import next_setting
    state, seen = (300, True), []
    for _ in range(5):
        state = next_setting(*state)
        seen.append(state)
    assert seen == [(300, False), (60, True), (120, True), (300, True), (300, False)]
    assert next_setting(90, True) == (120, True)


def test_repeat_cycle():
    from work_read.book import REPEATS, next_repeat
    assert REPEATS == (1, 2, 3, 5)
    assert [next_repeat(n) for n in (1, 2, 3, 5)] == [2, 3, 5, 1] and next_repeat(4) == 5
