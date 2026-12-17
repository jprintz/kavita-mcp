import pytest

from kavita_mcp.edits import Edit, EditFailed, apply_edits

MD = (
    "# Title\n\nIntro text.\n\n"
    "*Diagram: Six layers over one estate. From the bottom up.*\n\n"
    "*Diagram: Every action, human or agent, goes through the broker.*\n\n"
    "Closing line.\n"
)


def test_old_text_once():
    out, results = apply_edits(MD, [Edit(old_text="Intro text.", new_text="Intro, edited.")])
    assert "Intro, edited." in out and "Intro text." not in out
    assert results == [{"edit": 1, "replaced_chars": 11, "new_chars": 14}]


def test_paragraph_starting_with_ignores_markers_and_replaces_whole_paragraph():
    out, _ = apply_edits(
        MD,
        [Edit(paragraph_starting_with="Diagram: Six layers", new_text="![Six layers](a.png)")],
    )
    assert "![Six layers](a.png)\n\n*Diagram: Every action" in out
    assert "From the bottom up" not in out


def test_paragraph_spanning_lines():
    md = "A\n\nfirst line\nsecond line\n\nB\n"
    out, _ = apply_edits(md, [Edit(paragraph_starting_with="first", new_text="X")])
    assert out == "A\n\nX\n\nB\n"


def test_edits_apply_in_order():
    edits = [
        Edit(old_text="Closing line.", new_text="Closing, v2."),
        Edit(old_text="Closing, v2.", new_text="Closing, v3."),
    ]
    out, _ = apply_edits(MD, edits)
    assert "Closing, v3." in out


@pytest.mark.parametrize(
    "edit, message",
    [
        (Edit(old_text="nowhere", new_text="x"), "matches nothing"),
        (Edit(old_text="Diagram:", new_text="x"), "matches 2 places"),
        (Edit(paragraph_starting_with="Diagram:", new_text="x"), "matches 2 places"),
        (Edit(new_text="x"), "exactly one"),
        (Edit(old_text="a", paragraph_starting_with="b", new_text="x"), "exactly one"),
        (Edit(old_text="", new_text="x"), "empty"),
    ],
)
def test_failures_name_the_edit(edit, message):
    with pytest.raises(EditFailed, match=message) as e:
        apply_edits(MD, [Edit(old_text="Intro text.", new_text="ok"), edit])
    assert str(e.value).startswith("Edit 2:")
