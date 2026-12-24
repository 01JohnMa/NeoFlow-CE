"""块范围切片：首尾文字核对编号并裁掉多余部分；对不上时失败，不返回半截正文。"""

import pytest

from services.verbatim_range import RangeBlock, RangeSource
from services.verbatim_slicer import VerbatimSliceError


def _blocks(*items):
    return [RangeBlock(id=block_id, page_no=int(block_id[1:].split("-")[0]), body=body, height=height)
            for block_id, body, height in ((*item, None)[:3] for item in items)]


SOURCE = _blocks(
    ("p1-b1", "入选标准："),
    ("p1-b2", "1. 年龄≥18 周岁，性别不限"),
    ("p1-b3", "2. 自愿签署知情同意书"),
    ("p2-b1", "14. 受试者处于妊娠或哺乳期。\n9.2.\n 停药标准"),
)


def _answer(start, start_text, end, end_text):
    return {"start": start, "start_text": start_text, "end": end, "end_text": end_text}


def _reason(source, answer):
    with pytest.raises(VerbatimSliceError) as caught:
        source.slice(answer)
    return caught.value.reason


def test_the_next_heading_in_the_last_block_is_cut_off():
    text, blocks, moved = RangeSource(SOURCE).slice(
        _answer("p1-b2", "1. 年龄≥18周岁", "p2-b1", "受试者处于妊娠或哺乳期。"))
    assert text == "1. 年龄≥18 周岁，性别不限\n2. 自愿签署知情同意书\n14. 受试者处于妊娠或哺乳期。"
    assert blocks == ["p1-b2", "p1-b3", "p2-b1"] and moved is False


def test_a_wrong_block_id_is_corrected_by_the_copied_words():
    # The model named the last item as the start: the id alone would have returned one line out of three.
    text, blocks, moved = RangeSource(SOURCE).slice(
        _answer("p1-b3", "1. 年龄≥18 周岁", "p2-b1", "处于妊娠或哺乳期"))
    assert text.startswith("1. 年龄≥18") and blocks[0] == "p1-b2" and moved is True


def test_repeated_words_follow_the_named_page_even_when_the_block_does_not_exist():
    source = RangeSource(_blocks(
        ("p2-b1", "1. 年龄≥18 周岁"), ("p2-b2", "2. 知情同意"), ("p9-b1", "1. 年龄≥18 周岁"), ("p9-b2", "2. 知情同意")))
    assert source.slice(_answer("p9-b7", "1. 年龄≥18", "p9-b2", "知情同意"))[1] == ["p9-b1", "p9-b2"]
    assert _reason(source, _answer("p5-b1", "1. 年龄≥18", "p9-b2", "知情同意")) == "unknown_block"


@pytest.mark.parametrize("answer, reason", [
    (_answer("p1-b2", "模型编的开头", "p1-b3", "知情同意书"), "anchor_not_found"),
    (_answer("p7-b7", "模型编的开头", "p1-b3", "知情同意书"), "unknown_block"),
    (_answer("p1-b2", "", "p1-b3", "知情同意书"), "anchor_missing"),
    (_answer("p1-b3", "2. 自愿签署", "p1-b2", "性别不限"), "bad_order"),
])
def test_unchecked_ranges_fail(answer, reason):
    assert _reason(RangeSource(SOURCE), answer) == reason


def test_words_and_ranges_only_reach_blocks_the_model_saw():
    answer = _answer("p1-b2", "1. 年龄≥18", "p2-b1", "处于妊娠或哺乳期。")
    assert _reason(RangeSource(SOURCE, {"p1-b2", "p2-b1"}), answer) == "outside_visible_source"
    assert _reason(RangeSource(SOURCE, {"p1-b2", "p1-b3"}), answer) == "anchor_not_found"


def test_item_number_and_closing_mark_left_out_by_the_model_are_kept():
    text, _, _ = RangeSource(SOURCE).slice(_answer("p1-b2", "年龄≥18 周岁", "p2-b1", "受试者处于妊娠或哺乳期"))
    assert text.startswith("1. 年龄") and text.endswith("哺乳期。")


def test_a_line_repeated_at_the_same_height_on_three_pages_is_left_out():
    footer = "此文件为英文方案的翻译稿，仅供参考"
    pages = [(f"p{page}-b9", footer, 0.88) for page in (1, 2, 3)]
    source = RangeSource(_blocks(
        ("p1-b1", "1. 年龄≥18 周岁", 0.2), pages[0], ("p2-b1", "2. 知情同意", 0.2), pages[1], pages[2]))
    answer = _answer("p1-b1", "1. 年龄", "p2-b1", "知情同意")
    assert source.slice(answer)[0] == "1. 年龄≥18 周岁\n2. 知情同意"
    # A clause repeated in the synopsis, the body and an appendix sits at other heights and stays.
    clause = [("p1-b2", "2. 知情同意", 0.3), ("p2-b2", "2. 知情同意", 0.6), ("p3-b2", "2. 知情同意", 0.9)]
    kept = RangeSource(_blocks(("p1-b1", "1. 年龄≥18 周岁", 0.2), *clause, ("p3-b3", "3. 无过敏史", 0.95)))
    assert kept.slice(_answer("p1-b1", "1. 年龄", "p3-b3", "无过敏史"))[0].count("知情同意") == 3
