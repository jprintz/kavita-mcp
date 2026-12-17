"""Edits to a report's markdown source: exact replacements, applied in order."""

import re
from dataclasses import dataclass

from kavita_mcp.errors import KavitaMcpError


class EditFailed(KavitaMcpError, ValueError):
    pass


@dataclass(frozen=True)
class Edit:
    """Exactly one of old_text and paragraph_starting_with.

    old_text: text that occurs exactly once in the markdown.
    paragraph_starting_with: the start of exactly one paragraph (a block of lines
    between blank lines), ignoring leading markdown markers (*, _, #, >, -, spaces);
    the whole paragraph is replaced.
    new_text: what goes in its place ("" deletes it).
    """

    new_text: str
    old_text: str | None = None
    paragraph_starting_with: str | None = None


_MARKERS = re.compile(r"^[\s*_#>\-+]+")


def _bare(text: str) -> str:
    return " ".join(_MARKERS.sub("", text).split())


def _paragraphs(markdown: str) -> list[tuple[int, int]]:
    """(start, end) of each block of non-blank lines, without its final newline."""
    spans = []
    for m in re.finditer(r"[^\n]*\S[^\n]*(?:\n[^\n]*\S[^\n]*)*", markdown):
        spans.append((m.start(), m.end()))
    return spans


def apply_edits(markdown: str, edits: list[Edit]) -> tuple[str, list[dict]]:
    """The edited markdown and one result per edit; raises EditFailed (naming the
    edit) without changing anything if one doesn't match exactly once."""
    results = []
    for i, edit in enumerate(edits, start=1):
        if (edit.old_text is None) == (edit.paragraph_starting_with is None):
            raise EditFailed(f"Edit {i}: give exactly one of old_text and paragraph_starting_with")
        if edit.old_text is not None:
            if not edit.old_text:
                raise EditFailed(f"Edit {i}: old_text is empty")
            count = markdown.count(edit.old_text)
            if count != 1:
                raise EditFailed(_count_message(i, "old_text", count))
            start = markdown.index(edit.old_text)
            end = start + len(edit.old_text)
        else:
            prefix = _bare(edit.paragraph_starting_with or "")
            if not prefix:
                raise EditFailed(f"Edit {i}: paragraph_starting_with is empty")
            hits = [
                (s, e) for s, e in _paragraphs(markdown) if _bare(markdown[s:e]).startswith(prefix)
            ]
            if len(hits) != 1:
                raise EditFailed(_count_message(i, "paragraph_starting_with", len(hits)))
            start, end = hits[0]
        markdown = markdown[:start] + edit.new_text + markdown[end:]
        results.append({"edit": i, "replaced_chars": end - start, "new_chars": len(edit.new_text)})
    return markdown, results


def _count_message(i: int, field: str, count: int) -> str:
    if count == 0:
        what = "matches nothing"
        hint = (
            "Copy it exactly from the source you published, or use paragraph_starting_with "
            "with the first words of the paragraph"
        )
    else:
        what = f"matches {count} places"
        hint = "Make it longer, so that it matches one place only"
    return f"Edit {i}: {field} {what} in the report's markdown. {hint}. Nothing was changed."
