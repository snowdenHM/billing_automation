"""Rebuild a bank statement PDF into the same list-of-rows an Excel read gives.

A PDF has no table markup: there are glyphs at coordinates and nothing
says "column". So this module reconstructs the grid from geometry and
then hands ``statement_parser.read_table`` exactly the shape the openpyxl
branch hands it — a ``[[cell, cell, ...], ...]`` list. Everything after
that (header detection, the column mapper's learned memory, the row hash,
classification) is the Excel path, unchanged.

Two reconstruction strategies, tried in order per page:

* **ruled** — the statement draws its table, so pdfplumber's line
  detection finds the cells and we trust it;
* **word positions** — no rules, columns are held together by whitespace
  alignment only. The *header row's* word spans become the column
  boundaries, and every other line's words are dropped into those columns
  by x-centre. Deriving boundaries from the header rather than from
  page-wide word clustering is what keeps a two-page statement
  consistent: page 2 re-uses page 1's boundaries when it has no header of
  its own.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

#: Said to the operator when the PDF carries no text layer at all. One
#: sentence by product rule; there is nothing a longer one would add,
#: because no amount of parsing recovers glyphs that are not there.
NO_TEXT_LAYER = (
    "This PDF is a scan with no text in it — upload the bank's Excel or CSV "
    "export, or use the Bill Munshi template."
)

#: Words closer than this vertically are the same visual line. Statement
#: body text is 7–10pt, so 3pt separates lines without merging a wrapped
#: description into its parent.
_LINE_TOLERANCE = 3.0

#: A horizontal gap wider than this starts a new cell when a line is split
#: without known column boundaries (i.e. while hunting for the header).
_CELL_GAP = 6.0

#: Pages read out of one PDF. A statement longer than this is a year of a
#: busy account exported wrong, not something to silently truncate badly.
_MAX_PAGES = 200

_RULED_SETTINGS = {
    "vertical_strategy": "lines",
    "horizontal_strategy": "lines",
}

#: A cell that is only a number, with Indian grouping and the bracket or
#: trailing Dr/Cr decoration banks add. Used to tell a data row from a
#: wrapped description line, never to compute with — amounts go through
#: ``parse_amount`` and reach Decimal from the string.
_MONEY = re.compile(
    r"^[\u20b9Rs.\s]*\(?-?[0-9]{1,3}(?:,[0-9]{2,3})*(?:\.[0-9]{1,2})?\)?\s*(?:cr|dr)?\.?$",
    re.IGNORECASE,
)


def _clean(value) -> str:
    return " ".join(str(value or "").split())


def looks_like_money(text: str) -> bool:
    text = _clean(text)
    return bool(text) and bool(_MONEY.match(text)) and any(c.isdigit() for c in text)


def _group_lines(words):
    """``extract_words`` output → lines, each a list of words, top to bottom."""
    lines: list[list[dict]] = []
    for word in sorted(words, key=lambda w: (round(w["top"], 1), w["x0"])):
        if lines and abs(word["top"] - lines[-1][0]["top"]) <= _LINE_TOLERANCE:
            lines[-1].append(word)
        else:
            lines.append([word])
    for line in lines:
        line.sort(key=lambda w: w["x0"])
    return lines


def _split_on_gaps(line):
    """One visual line → cells, split wherever the whitespace is wide."""
    cells = []
    current = [line[0]]
    for word in line[1:]:
        if word["x0"] - current[-1]["x1"] > _CELL_GAP:
            cells.append(current)
            current = [word]
        else:
            current.append(word)
    cells.append(current)
    return cells


def _cells_to_text(cells):
    return [" ".join(w["text"] for w in group).strip() for group in cells]


def _whitespace_gaps(words):
    """The x intervals no word anywhere on the page covers.

    A real column separator is empty on every line, so these are where a
    cut can sit without splitting anything.
    """
    spans = sorted([word["x0"], word["x1"]] for word in words)
    merged = []
    for x0, x1 in spans:
        if merged and x0 <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], x1)
        else:
            merged.append([x0, x1])
    return [(left[1], right[0]) for left, right in zip(merged, merged[1:])]


def _clear_cut(cut, low, high, gaps):
    """*cut*, moved out of any text it lands in, or unchanged.

    A header label is usually narrower than the column under it — "Date"
    over a narration of sixty characters — so a cut placed midway between
    two header labels can fall inside the text of the wider column and
    lop the tail of a narration into the next cell. Where that happens,
    move the cut into the empty corridor between the two columns, which
    is the only place a separator can honestly be. *low* and *high* bound
    the search to the two columns either side so a cut can never jump one.
    """
    if any(start <= cut <= end for start, end in gaps):
        return cut
    candidates = [
        (start, end) for start, end in gaps
        if end > low and start < high and end > start
    ]
    if not candidates:
        return cut
    best = min(candidates, key=lambda gap: abs((gap[0] + gap[1]) / 2.0 - cut))
    return (best[0] + best[1]) / 2.0


def _boundaries_from_cells(cells, words=()):
    """Header cell spans → the x cut points between columns.

    The cut starts midway between one header cell's right edge and the
    next one's left edge, which is where a right-aligned amount under a
    left-aligned header still lands in the right column, and is then
    moved off any text it happens to sit on.
    """
    spans = [(group[0]["x0"], group[-1]["x1"]) for group in cells]
    gaps = _whitespace_gaps(words) if words else []
    cuts = []
    for left, right in zip(spans, spans[1:]):
        cut = (left[1] + right[0]) / 2.0
        if gaps:
            cut = _clear_cut(cut, left[0], right[1], gaps)
        # Cuts must stay in order, whatever the snapping decided.
        if cuts and cut <= cuts[-1]:
            cut = (left[1] + right[0]) / 2.0
        cuts.append(cut)
    return cuts


def _line_into_columns(line, cuts):
    """Place each word of *line* in a column by its x-centre."""
    columns: list[list[str]] = [[] for _ in range(len(cuts) + 1)]
    for word in line:
        centre = (word["x0"] + word["x1"]) / 2.0
        index = 0
        while index < len(cuts) and centre > cuts[index]:
            index += 1
        columns[index].append(word["text"])
    return [" ".join(parts).strip() for parts in columns]


def _rows_from_words(page, cuts, is_header):
    """``(rows, cuts)`` for one page read from word positions.

    *cuts* carries page 1's columns into page 2. *is_header* is the
    caller's header test — the same one ``read_table`` uses, so the row
    this agrees on is the row the rest of the pipeline agrees on.
    """
    words = page.extract_words(keep_blank_chars=False, use_text_flow=False)
    if not words:
        return [], cuts

    rows = []
    for line in _group_lines(words):
        gap_cells = _split_on_gaps(line)
        gap_text = _cells_to_text(gap_cells)
        if cuts is None:
            if is_header(gap_text):
                cuts = _boundaries_from_cells(gap_cells, words)
                rows.append(_line_into_columns(line, cuts))
                continue
            # Before the header there is no grid to place words in; the
            # gap split is good enough for junk that gets dropped anyway.
            rows.append(gap_text)
            continue
        rows.append(_line_into_columns(line, cuts))
    return rows, cuts


def _page_rows(page, cuts, is_header):
    """One page as rows, ruled table first and word positions as fallback."""
    try:
        table = page.extract_table(_RULED_SETTINGS)
    except Exception as exc:  # a malformed page should not lose the others
        logger.warning("pdfplumber could not rule-detect a page (%s)", exc)
        table = None

    if table and len(table) > 1 and max(len(r) for r in table) > 2:
        return [[_clean(c) for c in row] for row in table], cuts
    return _rows_from_words(page, cuts, is_header)


def _is_continuation(row, description_index):
    """True when this row is the tail of the description above it.

    Deliberately narrow: text, and only text, in the description column.
    A page footer ("Page 2 of 3", "Generated on …") sits at the left
    margin and therefore lands in the date column, where this says no and
    ``parse_transactions`` drops it for having no date. Widening this to
    "any row with no amounts" would glue those footers onto a real
    narration.
    """
    if description_index is None or description_index >= len(row):
        return False
    if not _clean(row[description_index]):
        return False
    for index, cell in enumerate(row):
        text = _clean(cell)
        if not text:
            continue
        if index != description_index:
            return False
        if looks_like_money(text):
            return False
    return True


def _tidy(rows, is_header, guess_map, max_rows):
    """Drop pre-header junk and repeated headers; fold wrapped lines up."""
    header_index = None
    for index, row in enumerate(rows):
        if is_header(row):
            header_index = index
            break
    if header_index is None:
        # Hand back what we read: read_table raises the same "no header
        # row" error it raises for a spreadsheet, and the operator is
        # offered the template. One failure mode, one message.
        return rows[:max_rows]

    header = [_clean(c) for c in rows[header_index]]
    description_index = guess_map(header).get("description")

    out = [rows[header_index]]
    for row in rows[header_index + 1:]:
        cells = [_clean(c) for c in row]
        if not any(cells):
            continue
        # The header repeats at the top of every page; it is a column
        # caption, not a movement, and must not reach parse_transactions.
        if cells == header or is_header(cells):
            continue
        if len(out) > 1 and _is_continuation(cells, description_index):
            previous = out[-1]
            while len(previous) <= description_index:
                previous.append("")
            previous[description_index] = _clean(
                f"{previous[description_index]} {cells[description_index]}"
            )
            continue
        out.append(cells)
        if len(out) > max_rows:
            break
    return out


class PdfTextLayerMissing(Exception):
    """The PDF has no extractable text — a scan, or an image-only export."""


def read_pdf_rows(file_obj, *, is_header, guess_map, max_rows):
    """A statement PDF → the list-of-rows the spreadsheet branch returns.

    ``is_header`` and ``guess_map`` are injected rather than imported so
    this module cannot drift from ``statement_parser``'s idea of what a
    header row is.
    """
    import pdfplumber

    file_obj.seek(0)
    with pdfplumber.open(file_obj) as pdf:
        pages = pdf.pages[:_MAX_PAGES]
        if not pages:
            raise PdfTextLayerMissing(NO_TEXT_LAYER)
        if not any(page.chars for page in pages):
            raise PdfTextLayerMissing(NO_TEXT_LAYER)

        rows = []
        cuts = None
        for page in pages:
            page_rows, cuts = _page_rows(page, cuts, is_header)
            rows.extend(page_rows)
            if len(rows) > max_rows * 2:
                break

    return _tidy(rows, is_header, guess_map, max_rows)
