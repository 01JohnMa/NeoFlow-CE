"""Give blocks the parser left uninterpreted their text back, from the PDF's own text layer.

MinerU turns table rows without borders into empty ``equation`` blocks and
other numbers into ``image`` blocks, while the readable text is still in the
PDF text layer. This module joins the page's glyphs into single-line runs with
their own boxes and maps the runs back into the page's block reading order. Only pages
that hold an uninterpreted equation can change; the caller decides whether to
restore. Everything is in page pixel space with y growing downwards.
"""

from dataclasses import dataclass
from typing import NamedTuple, Optional, Sequence, Union

from services.pdfium_pdf import Glyph

# A wider gap between two glyphs than this share of their height starts a new
# run (a table cell) instead of a space inside the run.
RUN_GAP = 0.6
# A wider gap inside a run than this share of the run's glyph height is a space.
SPACE_GAP = 0.1
# An image block is split when at least this share of its rows sits on rows of
# non-fixed blocks beside it (its numbers are labelled by the text next to it).
VISUAL_SHARE = 0.5
# A glyph is a raised superscript when it is at most this share of the run's
# tallest glyph and its centre sits above the body midline.
RAISED_SIZE_SHARE = 0.8
RAISED_LIFT_SHARE = 0.05
# Only the most recent lines are compared when grouping glyphs into lines, so
# distant columns do not merge.
LINE_LOOKBACK = 4
# A glyph joins a line when its centre is within this share of the line height
# of the line's midline.
LINE_FIT_SHARE = 0.5
# The same glyph drawn twice to look bold overlaps backwards by more than this
# share of the glyph height; the duplicate is dropped.
BOLD_OVERLAP = -0.5
# Tolerance in page pixels when testing whether a run centre is inside a block.
INSIDE_TOLERANCE = 1.0
NATIVE_ROWS_VERSION = "native-rows-v1"

_RAISED = str.maketrans(
    "0123456789+-−",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁻",
)


@dataclass(frozen=True)
class Run:
    """One single-line piece of the page's own text, in page pixel space."""

    bbox: tuple[float, float, float, float]  # left, top, right, bottom
    text: str


@dataclass(frozen=True)
class BlockShape:
    """One provider block reduced to what the restoration needs to know."""

    bbox: Optional[tuple[float, float, float, float]]  # pixel space; None = no geometry
    lost: bool  # an equation returned as an empty image (the trigger)
    visual: bool  # image/chart: the content lives in a picture
    fixed: bool  # page decoration or table: never moved or split


@dataclass(frozen=True)
class KeepBlock:
    """The provider block at ``index`` stays whole at this point of the order."""

    index: int


@dataclass(frozen=True)
class NewBlock:
    """A new single-line text block built from run number ``run``.

    ``owner`` is the provider block whose content this run takes over — the
    uninterpreted equation, a split image or multi-line text block — or None
    for a run that fell inside no block. The caller uses it to decide which
    original blocks to drop and which to keep as placeholder-only.
    """

    run: int
    owner: Optional[int]


RestoreItem = Union[KeepBlock, NewBlock]


def page_runs(glyphs: Sequence[Glyph], width: float, height: float) -> list[Run]:
    """Single-line pieces of the page's own text in page pixels, top to bottom, left to right."""
    scaled = [
        Glyph(glyph.left * width, glyph.top * height, glyph.right * width, glyph.bottom * height, glyph.char)
        for glyph in glyphs
    ]
    return [_make_run(run) for line in _group_lines(scaled) for run in _split_runs(line)]


def restore_rows(blocks: Sequence[BlockShape], runs: Sequence[Run]) -> Optional[list[RestoreItem]]:
    """A new reading order that puts the text of uninterpreted blocks back, or None.

    The result interleaves the original blocks with new single-line blocks:
    every item is a KeepBlock (keep the original block whole, at this point of
    the order) or a NewBlock (a new text block made from one run). Split image
    blocks are kept, right after their last restored line, so the caller can
    leave them placeholder-only. None means nothing was restored and the page
    stays byte for byte as it was.
    """
    owner = _run_owners(blocks, runs)
    split = {index for index, block in enumerate(blocks) if block.lost and _runs_of(owner, index)}
    if not split:
        return None
    split |= _split_image_blocks(blocks, runs, owner)
    restored = [run for run, block in owner.items() if block in split]
    for index, block in enumerate(blocks):
        if (index not in split and not block.fixed and not block.visual
                and len(_runs_of(owner, index)) > 1
                and any(_same_line(runs[run], runs[other])
                        for run in _runs_of(owner, index) for other in restored)):
            # A multi-line text block that shares a line with a restored run is
            # placed line by line too, so its labels stay next to their rows.
            split.add(index)
    placed = [run for run, block in owner.items() if block in split] + _loose_runs(runs, owner, restored)
    whole = {
        index for index, block in enumerate(blocks)
        if index not in split and not block.fixed and not block.visual
        and len(_runs_of(owner, index)) == 1
        and any(_same_line(runs[_runs_of(owner, index)[0]], runs[other]) for other in placed)
    }
    # A block that is already one line stays whole: it only travels with its
    # line, its own text is kept.
    placed += [_runs_of(owner, index)[0] for index in whole]
    split |= whole
    lines = _order_lines(placed, runs)
    order = _reading_order(lines, blocks, owner, split, whole)
    return _insert_visual_keeps(order, blocks, split)


def _group_lines(glyphs: list[Glyph]) -> list[list[Glyph]]:
    """Glyphs into lines, top to bottom: by vertical middle, then by x.

    A glyph joins one of the most recent lines when its centre falls between
    that line's first glyph's edges and close to its midline; otherwise it
    starts a new line.
    """
    lines: list[list[Glyph]] = []
    for glyph in sorted(glyphs, key=lambda g: ((g.top + g.bottom) / 2, g.left)):
        middle = (glyph.top + glyph.bottom) / 2
        line = next((
            candidate for candidate in reversed(lines[-LINE_LOOKBACK:])
            if candidate[0].top <= middle <= candidate[0].bottom
            and abs(middle - (candidate[0].top + candidate[0].bottom) / 2)
            < LINE_FIT_SHARE * (candidate[0].bottom - candidate[0].top)
        ), None)
        if line is None:
            lines.append([glyph])
        else:
            line.append(glyph)
    return lines


def _split_runs(line: list[Glyph]) -> list[list[Glyph]]:
    """A line into runs: wide gaps start a new cell; the duplicate of a fake-bold glyph is dropped."""
    runs: list[list[Glyph]] = []
    last: Optional[Glyph] = None
    for glyph in sorted(line, key=lambda g: g.left):
        gap = None if last is None else (
            (glyph.left - last.right) / max(last.bottom - last.top, glyph.bottom - glyph.top)
        )
        if gap is None or gap > RUN_GAP:
            runs.append([glyph])
        elif gap < BOLD_OVERLAP and glyph.char == last.char:
            continue  # the same glyph drawn twice to look bold
        else:
            runs[-1].append(glyph)
        last = glyph
    return runs


def _make_run(glyphs: list[Glyph]) -> Run:
    """One Run: the union box of its glyphs and the joined text (raised digits stay superscripts)."""
    return Run(
        bbox=(min(g.left for g in glyphs), min(g.top for g in glyphs),
              max(g.right for g in glyphs), max(g.bottom for g in glyphs)),
        text=_run_text(glyphs),
    )


def _run_text(glyphs: list[Glyph]) -> str:
    """Join a run's glyphs; small raised digits keep their meaning (10⁹ is not 109)."""
    size = max(g.bottom - g.top for g in glyphs)
    body = [g for g in glyphs if g.bottom - g.top > RAISED_SIZE_SHARE * size]
    midline = sum(g.top + g.bottom for g in body) / 2 / len(body)
    pieces: list[list] = []
    last: Optional[Glyph] = None
    for glyph in glyphs:
        raised = (glyph.bottom - glyph.top <= RAISED_SIZE_SHARE * size
                  and (glyph.top + glyph.bottom) / 2 < midline - RAISED_LIFT_SHARE * size)
        space = last is not None and glyph.left - last.right > SPACE_GAP * size
        if space or not pieces or pieces[-1][0] != raised:
            pieces.append([raised, " " if space else "", glyph.char])
        else:
            pieces[-1][2] += glyph.char
        last = glyph
    return "".join(space + _show_raised(raised, text) for raised, space, text in pieces)


def _show_raised(raised: bool, text: str) -> str:
    """One piece: raised numeric pieces become superscripts, everything else stays as-is."""
    if not raised or not any(char.isdigit() for char in text):
        return text
    if all(char in "0123456789+-−" for char in text):
        return text.translate(_RAISED)
    if all(char in "0123456789+-−.," for char in text):
        return f"^{{{text}}}"
    return text


def _run_owners(blocks: Sequence[BlockShape], runs: Sequence[Run]) -> dict[int, int]:
    """For each run, the smallest-area block whose box contains its centre."""
    owner: dict[int, int] = {}
    for number, run in enumerate(runs):
        holders = [
            index for index, block in enumerate(blocks)
            if block.bbox is not None and _inside(run.bbox, block.bbox)
        ]
        if holders:
            owner[number] = min(holders, key=lambda index: _area(blocks[index].bbox))
    return owner


def _inside(bbox: tuple[float, float, float, float], box: tuple[float, float, float, float]) -> bool:
    """The run's centre lies inside the block box, with INSIDE_TOLERANCE on each edge."""
    x, y = (bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2
    return (box[0] - INSIDE_TOLERANCE <= x <= box[2] + INSIDE_TOLERANCE
            and box[1] - INSIDE_TOLERANCE <= y <= box[3] + INSIDE_TOLERANCE)


def _area(box: tuple[float, float, float, float]) -> float:
    return (box[2] - box[0]) * (box[3] - box[1])


def _runs_of(owner: dict[int, int], index: int) -> list[int]:
    return [run for run, block in owner.items() if block == index]


def _same_line(a: Run, b: Run) -> bool:
    """Two runs read as one line when either's middle falls between the other's edges."""
    a_middle, b_middle = (a.bbox[1] + a.bbox[3]) / 2, (b.bbox[1] + b.bbox[3]) / 2
    return a.bbox[1] <= b_middle <= a.bbox[3] or b.bbox[1] <= a_middle <= b.bbox[3]


def _split_image_blocks(blocks: Sequence[BlockShape], runs: Sequence[Run], owner: dict[int, int]) -> set[int]:
    """Image blocks whose rows are labelled by non-fixed text beside them join the restoration.

    A picture of numbers sits next to the column of names; when at least
    VISUAL_SHARE of its rows are shared with rows of another non-fixed block,
    its rows are put back line by line so names and numbers line up again.
    """
    result: set[int] = set()
    for index, block in enumerate(blocks):
        mine = _runs_of(owner, index)
        if not block.visual or not mine:
            continue
        shared = sum(
            any(owner.get(other) not in (None, index) and not blocks[owner[other]].fixed
                and _same_line(runs[run], runs[other])
                for other in range(len(runs)))
            for run in mine
        )
        if shared >= VISUAL_SHARE * len(mine):
            result.add(index)
    return result


def _loose_runs(runs: Sequence[Run], owner: dict[int, int], restored: list[int]) -> list[int]:
    """Runs that fell outside every block but sit on a restored line (cells of these rows)."""
    return [
        run for run in range(len(runs))
        if run not in owner and any(_same_line(runs[run], runs[other]) for other in restored)
    ]


class Line(NamedTuple):
    """One visual row of placed runs and its union box."""

    runs: list[int]
    bbox: tuple[float, float, float, float]


def _order_lines(placed: list[int], runs: Sequence[Run]) -> list[Line]:
    """The placed runs grouped into visual lines, top to bottom, x-ordered within the line."""
    lines: list[Line] = []
    left = sorted(placed, key=lambda run: runs[run].bbox[1])
    while left:
        line = [run for run in left if _same_line(runs[left[0]], runs[run])]
        left = [run for run in left if run not in line]
        line.sort(key=lambda run: runs[run].bbox[0])
        boxes = [runs[run].bbox for run in line]
        lines.append(Line(line, (min(b[0] for b in boxes), min(b[1] for b in boxes),
                                 max(b[2] for b in boxes), max(b[3] for b in boxes))))
    return lines


def _lines_above(pending: list[Line], box: tuple[float, float, float, float]) -> list[Line]:
    """Pending lines whose middle is above ``box`` in the same column, in pending order."""
    return [
        line for line in pending
        if (line.bbox[1] + line.bbox[3]) / 2 < box[1]
        and line.bbox[0] < box[2] and box[0] < line.bbox[2]
    ]


def _reading_order(lines: list[Line], blocks: Sequence[BlockShape], owner: dict[int, int],
                   split: set[int], whole: set[int]) -> list[RestoreItem]:
    """Interleave the restored lines with the kept blocks, top to bottom.

    A line with no block of its own goes before the first thing below it in the
    same column, so rows stay in their visual place relative to blocks that
    keep their provider order.
    """
    order: list[RestoreItem] = []
    pending = list(lines)

    def emit(line: Line) -> None:
        if line not in pending:
            return
        pending.remove(line)
        for above in _lines_above(pending, line.bbox):
            emit(above)
        for run in line.runs:
            block = owner.get(run)
            order.append(KeepBlock(block) if block in whole else NewBlock(run, block))

    for index, block in enumerate(blocks):
        if index not in split:
            if block.bbox is not None and not block.fixed:
                for above in _lines_above(pending, block.bbox):
                    emit(above)
            order.append(KeepBlock(index))
            continue
        for line in [line for line in pending if any(owner.get(run) == index for run in line.runs)]:
            emit(line)
    for line in list(pending):
        emit(line)
    return order


def _insert_visual_keeps(order: list[RestoreItem], blocks: Sequence[BlockShape],
                         split: set[int]) -> list[RestoreItem]:
    """Split image blocks stay in the order, right after their last restored line.

    Their text is back in the rows, but the picture is still uninterpreted, so
    the caller keeps the block as an image resource with placeholder wording.
    """
    owners = [index for index in split if blocks[index].visual]
    if not owners:
        return order
    last = {
        index: max(position for position, item in enumerate(order)
                   if isinstance(item, NewBlock) and item.owner == index)
        for index in owners
    }
    result: list[RestoreItem] = []
    for position, item in enumerate(order):
        result.append(item)
        result.extend(KeepBlock(index) for index in sorted(last) if last[index] == position)
    return result
