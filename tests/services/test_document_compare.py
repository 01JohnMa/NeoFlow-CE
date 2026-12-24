import time

import pytest

from services.document_compare import CompareError, compare_documents
from services.document_review import ReviewDocument
from tests.services.test_quote_boxes import make_pdf


def document(*pages, name="文档.pdf", source="native-text"):
    return ReviewDocument(name, name, None, {"pages": [
        {"page_no": number, "width": 100, "height": 100, "blocks": [
            {"id": f"p{number}-b{index}", "type": block[0] if isinstance(block, tuple) else "text",
             "text": block[1] if isinstance(block, tuple) else block, "source": source,
             "reading_order": index, "bbox": [10, 10 * index, 90, 10 * index + 5]}
            for index, block in enumerate(blocks, start=1)]}
        for number, blocks in enumerate(pages, start=1)]})


def compare(before, after):
    return compare_documents(before=before, after=after)


def pairs(result):
    return [(item["type"], item["before"]["text"], item["after"]["text"]) for item in result["changes"]]


def test_a_changed_amount_is_one_change_with_both_places():
    result = compare(document(["第一条 总价为 640,000.00 元。", "第二条 交货。"]),
                     document(["第一条 总价为 460,000.00 元。"], ["第二条 交货。"]))
    assert pairs(result) == [("changed", "640,000.00", "460,000.00")]
    change = result["changes"][0]
    assert change["before"]["places"] == [{"page": 1, "box": [0.1, 0.1, 0.9, 0.15]}]
    assert (change["before"]["context_before"], change["before"]["context_after"]) == ("第一条 总价为 ", " 元。")
    assert change["has_number"] and not change["scanned"]
    assert result["summary"] == {"changed": 1, "added": 0, "removed": 0, "moved": 0, "punctuation": 0}


def test_layout_width_and_page_furniture_are_not_changes():
    before = document([("header", "V1.0"), "甲方应当在收到发票后三十日内付款，逾期按日计算违约金。", ("page_number", "第 1 页")])
    after = document([("header", "V2.0"), "甲方应当在收到发票后"], ["三十日内付款,逾期 按日计算违约金。", ("page_number", "2")])
    result = compare(before, after)
    assert result["changes"] == [] and result["punctuation"] == []


def test_lost_spaces_in_english_are_not_changes():
    assert compare(document(["one hundred dollars per month for services"]),
                   document(["one hundred dollars permonth for services"]))["changes"] == []


def test_a_removed_clause_starts_at_its_own_beginning():
    clauses = ["乙方应当按时交货。", "乙方应当承担运费。", "乙方应当提供发票。"]
    result = compare(document(clauses), document([clauses[0], clauses[2]]))
    assert pairs(result) == [("removed", "乙方应当承担运费", "")]
    assert result["changes"][0]["after"]["places"][0]["page"] == 1  # 新文档里对应的位置


def test_an_added_sentence_and_a_moved_clause():
    first = "第一条 双方同意在合同期内对所有技术资料严格保密，不得向任何第三方披露。"
    second = "第二条 本合同自双方签字盖章之日起生效，有效期为两年，期满自动终止。"
    result = compare(document([first, second, "以下无正文"]), document([second, first, "补充：另行签订协议。", "以下无正文"]))
    kinds = sorted(item["type"] for item in result["changes"])
    assert kinds == ["added", "moved"]
    moved = next(item for item in result["changes"] if item["type"] == "moved")
    assert moved["before"]["text"] == moved["after"]["text"] and "条" in moved["before"]["text"]


def test_a_changed_number_is_told_apart_from_the_clause_deleted_after_it():
    result = compare(document(["（三）余款支付 5%。（四）每次付款前开具发票，税率 13%。第四条 验收"]),
                     document(["（三）余款支付 10%。第四条 验收"]))
    assert pairs(result)[0] == ("changed", "5", "10")
    assert [kind for kind, _, _ in pairs(result)] == ["changed", "removed"]
    assert "税率" in pairs(result)[1][1]
    back = compare(document(["（三）余款支付 10%。第四条 验收"]), document(["（三）余款支付 5%。（四）每次付款前开具发票，税率 13%。第四条 验收"]))
    assert [kind for kind, _, _ in pairs(back)] == ["changed", "added"]


def test_the_same_spot_read_in_another_order_is_not_a_move():
    table = "序号 名称 数量 单价 金额 合计 一二三四五六七八九十"
    total = "合同总价人民币大写陆拾肆万元整小写六十四万元不含运费和装卸费用"
    before, after = document([table, total]), document([total, table])
    for item, order in ((before, (1, 2)), (after, (2, 1))):
        for block, row in zip(item.parse_data["pages"][0]["blocks"], order):
            block["bbox"] = [10, 10 * row, 90, 10 * row + 5]  # 页面上的位置两份相同，只是读取顺序不同
    assert compare(before, after)["changes"] == []


def test_a_line_taken_into_the_table_beside_it_is_not_a_move():
    row, line = "序号 名称 数量 单价 金额 一 热轧带肋钢筋 120 吨 二 普通硅酸盐水泥 300 吨 三 蒸压加气混凝土砌块 200 立方米 合计", "合同总价人民币大写陆拾肆万元整小写六十四万元不含运费和装卸费用"
    before = document([("table", row), line])
    after = document([("table", f"{line} {row}")])
    after.parse_data["pages"][0]["blocks"][0]["bbox"] = [10, 10, 90, 18]
    assert compare(before, after)["changes"] == []
    swapped = compare(document([line, row]), document([row, line]))  # 普通段落真的换了位置
    assert [item["type"] for item in swapped["changes"]] == ["moved"]
    assert "one_in_table" not in swapped["changes"][0] and "table" not in swapped["changes"][0]["before"]


def test_neighbouring_edits_read_as_one():
    result = compare(document(["由甲方在三十日内支付全部价款"]), document(["由乙方在六十日内支付全部价款"]))
    assert len(result["changes"]) <= 2
    joined = compare(document(["交货期限为二零二四年三月一日前"]), document(["交货期限为二零二五年四月一日前"]))
    assert len(joined["changes"]) == 1


def test_punctuation_is_listed_apart():
    result = compare(document(["乙方不得转让，除非甲方同意。"]), document(["乙方不得转让。除非甲方同意。"]))
    assert result["changes"] == [] and result["summary"]["punctuation"] == 1
    item = result["punctuation"][0]
    assert (item["before"], item["after"]) == (",", "。")
    assert item["context_before"].endswith("不得转让") and item["context_after"].startswith("除非")


@pytest.mark.parametrize("before, after, change", [
    ("□同意 □不同意", "☑同意 □不同意", ("changed", "□", "☑")),
    ("同意□", "同意☑", ("changed", "□", "☑")),
    ("温度≥30度", "温度≤30度", ("changed", "≥", "≤")),
    ("违约金比例 5%", "违约金比例 5‰", ("changed", "%", "‰")),
    ("￥100", "$100", ("changed", "￥", "$")),
    ("储存温度 -20℃", "储存温度 20℃", ("changed", "-20", "20")),
    ("第1,2条", "第12条", ("changed", "1,2", "12")),
    ("ABC Ltd", "ABC LTD", ("changed", "Ltd", "LTD")),
])
def test_symbols_signs_and_case_are_compared_like_words(before, after, change):
    result = compare(document([before]), document([after]))
    assert pairs(result) == [change] and result["punctuation"] == []


def test_a_thousands_separator_is_not_a_change():
    result = compare(document(["总价 1,234,500 元"]), document(["总价 1234500 元"]))
    assert result["changes"] == [] and result["punctuation"] == []


@pytest.mark.parametrize("before, after, change", [
    (["交货。"], ["交货；"], ("。", ";")),                       # 段尾
    (["“交货"], ["交货"], ("“", "")),                            # 全文开头
    (["交货。", "验收"], ["交货", "验收"], ("。", "")),            # 换段处
    (["交货。乙方负责"], ["交货，丙方负责"], ("。", ",")),          # 紧挨着改动
])
def test_punctuation_is_checked_at_every_gap(before, after, change):
    result = compare(document(before), document(after))
    assert [(item["before"], item["after"]) for item in result["punctuation"]] == [change]


def test_reflowed_paragraphs_keep_their_punctuation():
    result = compare(document(["甲方付款。", "乙方交货；", "丙方验收。"]), document(["甲方付款。乙方", "交货；丙方验收", "。"]))
    assert result["changes"] == [] and result["punctuation"] == []


def test_an_inserted_or_deleted_sentence_brings_no_punctuation_noise():
    short, long = document(["甲方付款。乙方交货。"]), document(["甲方付款。丙方验收，出具报告。乙方交货。"])
    assert compare(short, long)["punctuation"] == [] and compare(long, short)["punctuation"] == []


A = "乙方承担运输、装卸和保险费用，直到货物运抵指定地点为止"
B = "甲方承担仓储和看管费用，直到全部货物验收合格为止"


@pytest.mark.parametrize("before, after", [
    ([f"{A}。{B}。"], [f"{B}。{A}。"]),   # 同一段里两句对调，框是整段的，说不准位置
])
def test_swapped_sentences_are_a_move_even_when_the_boxes_are_the_same(before, after):
    result = compare(document(before), document(after))
    assert [kind for kind, _, _ in pairs(result)] == ["moved"]


def test_swapped_columns_are_a_move_but_reading_order_is_not():
    def columns(*blocks):
        return ReviewDocument("d", "d", None, {"pages": [{"page_no": 1, "width": 100, "height": 100, "blocks": [
            {"id": f"p1-b{index}", "type": "text", "text": text, "reading_order": index, "bbox": box}
            for index, (text, box) in enumerate(blocks, start=1)]}]})
    left, right = [5, 10, 45, 30], [55, 10, 95, 30]
    original = columns((A, left), (B, right))
    assert [kind for kind, _, _ in pairs(compare(original, columns((B, left), (A, right))))] == ["moved"]
    assert compare(original, columns((B, right), (A, left)))["changes"] == []


def test_swapped_sentences_on_one_line_of_a_pdf(tmp_path):
    one, two = "the supplier pays for transport loading and insurance of all goods until they arrive on site", \
        "the client pays for storage of goods until every item has been accepted by its own staff"
    def pdf(name, first, second):
        path = make_pdf(tmp_path / name, (20, 700, first), (310, 700, second), size=6)
        return ReviewDocument(name, name, None, {"pages": [{"page_no": 1, "width": 600, "height": 800, "blocks": [
            {"id": "p1-b1", "type": "text", "text": f"{first} {second}", "reading_order": 1, "bbox": [0, 85, 600, 110]}]}]}, file_path=path)
    assert [kind for kind, _, _ in pairs(compare(pdf("a.pdf", one, two), pdf("b.pdf", two, one)))] == ["moved"]


@pytest.mark.parametrize("before, after, gone", [
    ("甲方的联系人为张三。", "甲方的联系人为李三。甲方的联系人为李三。", "张"),
    ("交付数量为 5 台。", "交付数量为 8 台。交付数量为 8 台。", "5"),
])
def test_a_change_next_to_a_repeated_sentence_is_kept(before, after, gone):
    result = compare(document([before]), document([after]))
    assert any(gone in text for _, text, _ in pairs(result))
    back = compare(document([after]), document([before]))
    assert any(gone in text for _, _, text in pairs(back))


def table(*rows):
    return "table", "\n".join("\t".join(row) for row in rows)


@pytest.mark.parametrize("before, after", [
    (table(["数量", "单价"], ["12", "3"]), table(["数量", "单价"], ["1", "23"])),
    ("面积 10² 米", "面积 102 米"),
    ("总价 1 23 元", "总价 12 3 元"),
])
def test_digits_never_run_together(before, after):
    assert compare(document([before]), document([after]))["changes"]


@pytest.mark.parametrize("before, after", [
    ("血小板 100×10⁹/L", "血小板 100×10^9/L"), ("面积 20 m²", "面积 20 m2"), ("面积 20 m^2", "面积 20 m²"),
])
def test_ways_to_write_an_exponent_are_the_same(before, after):
    result = compare(document([before]), document([after]))
    assert result["changes"] == [] and result["punctuation"] == []


@pytest.mark.parametrize("before, after", [("一月-3月", "一月—3月"), ("3 -5 台", "3-5 台"), ("10℃-20℃", "10℃~20℃"), ("GB-175", "GB175")])
def test_a_hyphen_between_numbers_is_not_a_minus_sign(before, after):
    assert all("-" not in side for _, *sides in pairs(compare(document([before]), document([after]))) for side in sides)


def test_a_tick_moved_to_another_column_is_reported():
    before = table(["检查项", "合格", "不合格"], ["外观", "√"], ["尺寸", "√"])
    after = table(["检查项", "合格", "不合格"], ["外观", "√"], ["尺寸", "", "√"])
    [change] = compare(document([before]), document([after]))["changes"]
    assert (change["type"], change["after"]["text"], change["after"]["context_before"]) == ("moved", "√", "尺寸\t\t")
    # 整张表多出一个空列，是解析的差别
    assert compare(document([before]), document([table(["", "检查项", "合格", "不合格"], ["", "外观", "√"], ["", "尺寸", "√"])]))["changes"] == []


def test_unread_pages_are_listed():
    before = document(["第一页"], [("image", "")], ["第三页"])
    before.parse_data["engine"] = {"coverage": {"expected_page_count": 4}}
    result = compare(before, document(["第一页", "第三页"]))
    assert result["changes"] == [] and [item["unread_pages"] for item in result["documents"]] == [[2, 4], []]


def test_punctuation_inside_a_moved_clause_is_compared():
    clause = "双方同意在合同期内对所有技术资料严格保密，除非对方书面同意"
    rest = "本合同自双方签字盖章之日起生效，有效期为两年，期满后自动终止，双方另有约定的从其约定。"
    result = compare(document([clause + "。", rest]), document([rest, clause.replace("，除非", "。除非") + "。"]))
    assert [kind for kind, _, _ in pairs(result)] == ["moved"]
    assert [(item["before"], item["after"]) for item in result["punctuation"]] == [(",", "。")]


def test_an_edit_among_many_identical_rows_stays_one():
    rows = [["合格", "100"]] * 3000
    changed = [list(row) for row in rows]
    changed[1500][1] = "99"
    assert pairs(compare(document([table(*rows)]), document([table(*changed)]))) == [("changed", "100", "99")]


def test_scanned_text_is_marked_because_it_may_be_misread():
    result = compare(document(["总价 100 元"]), document(["总价 108 元"], source="ocr"))
    assert result["changes"][0]["scanned"] is True


def test_long_documents_are_split_at_unique_phrases():
    lines = [f"第{index}条 双方确认编号为 {index * 37} 的事项按附件执行，并由项目组逐项登记。" for index in range(600)]
    changed = [line.replace("附件", "附录") if index == 311 else line for index, line in enumerate(lines) if index != 400]
    result = compare(document(lines), document(changed))
    assert [(kind, before[:6]) for kind, before, _ in pairs(result)] == [("changed", "件"), ("removed", "第400条")] \
        or [kind for kind, _, _ in pairs(result)] == ["changed", "removed"]


def test_places_point_at_the_changed_words_of_a_native_pdf(tmp_path):
    before = document(["Total price 640 yuan, deposit 640 yuan"])
    after = document(["Total price 640 yuan, deposit 460 yuan"])
    for item, words in ((before, "deposit 640 yuan"), (after, "deposit 460 yuan")):
        item.parse_data["pages"][0]["blocks"][0]["bbox"] = [0, 0, 100, 100]
        item.file_path = make_pdf(tmp_path / f"{words}.pdf", (50, 700, "Total price 640 yuan,"), (200, 700, words))
    [change] = compare(before, after)["changes"]
    left, top, right, bottom = change["before"]["places"][0]["box"]
    assert left > 200 / 600 and right - left < 0.06 and top < 1 - 700 / 800 < bottom
    assert change["after"]["places"][0]["box"][0] > 200 / 600


def test_a_document_without_text_is_refused():
    with pytest.raises(CompareError, match="没有读到文字"):
        compare(document(["正文"]), document([("page_number", "1")], name="空.pdf"))


def test_completely_different_long_documents_finish_quickly():
    before = document([f"甲方第{index}次会议记录编号{index * 7}" * 3 for index in range(2500)])
    after = document([f"Invoice line {index * 3} subtotal {index * 11} due" * 3 for index in range(2500)])
    started = time.monotonic()
    assert compare(before, after)["changes"]
    assert time.monotonic() - started < 10
