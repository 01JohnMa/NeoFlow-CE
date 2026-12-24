"""verbatim_snap 单测：模型改动的字换回原文、模型独有的字删除、跳过的行不补、低重合不动。"""

from services.verbatim_snap import SourceText

SOURCE = "\n".join([
    "入选标准：",
    "1. 年龄≥20周岁且≤60周岁的患者，性别不限，并目自愿签署知情同意书",
    "2. 受试者ECOG体能状态评分为0-1分，预计生存期≥3个月",
    "马来酸示例替辛片",
    "3. 中性粒细胞计数≥1500/μL，血小板计数≥100000/μL",
    "排除标准：",
    "1. 妊娠或哺乳期妇女",
])


def test_model_edits_reverted_to_source():
    value = (
        "1. 年龄≥20周岁且≤60周岁的患者，性别不限，并且自愿签署知情同意书；\n"
        "2. 患者ECOG体能状态评分为0-1分，预计生存期≥3个月；\n"
        "3. 中性粒细胞计数≥1500/μL，血小板计数≥100000/μL。"
    )
    snapped, coverage = SourceText(SOURCE).snap(value)
    assert snapped == (
        "1. 年龄≥20周岁且≤60周岁的患者，性别不限，并目自愿签署知情同意书\n"
        "2. 受试者ECOG体能状态评分为0-1分，预计生存期≥3个月；\n"
        "3. 中性粒细胞计数≥1500/μL，血小板计数≥100000/μL"
    )
    assert coverage >= 0.85


def test_separator_between_non_adjacent_items_kept():
    source = "\n".join([
        "缓解持续时间（DOR）：首次记录到缓解起，至复发或死亡为止的天数。",
        "至缓解时间（TTR）：首次给药起，至首次记录到缓解为止的天数。",
        "无进展生存期（PFS）：入组当天起，至复发、死亡或失访为止的天数。",
    ])
    value = "缓解持续时间（DOR）；至缓解时间（TTR）；无进展生存期（PFS）"
    snapped, _ = SourceText(source).snap(value, min_coverage=0.5)
    assert snapped == value


def test_punctuation_replacing_source_whitespace_kept():
    source = "试验分组\t试验组：马来酸示例替辛片组 对照组：安慰剂组\n治疗方案\t口服1片"
    value = "试验组：马来酸示例替辛片组；对照组：安慰剂组"
    snapped, _ = SourceText(source).snap(value)
    assert snapped == value


def test_flattened_line_break_restored():
    source = "受试者经病理确诊为XYZL：\na. 未分型 XYZL（NOS）\nb. 结节示例母细胞性T-细胞瘤\nc. 弥漫性大细胞示例瘤"
    value = "受试者经病理确诊为XYZL：a. 未分型 XYZL（NOS）；b. 结节示例母细胞性T-细胞瘤；c. 弥漫性大细胞示例瘤"
    snapped, _ = SourceText(source).snap(value)
    assert snapped == (
        "受试者经病理确诊为XYZL：a. 未分型 XYZL（NOS）\nb. 结节示例母细胞性T-细胞瘤\nc. 弥漫性大细胞示例瘤"
    )


def test_model_words_at_edges_kept():
    source = "研究方案标题：示例单抗对比安慰剂的双盲、随机、三个国家参加的Ⅲ期试验\n试验产品"
    value = "双盲、随机、三个国家参加的Ⅲ期研究"
    snapped, _ = SourceText(source).snap(value)
    assert snapped == value


def test_model_layout_kept():
    value = "1. 年龄≥20周岁且≤60周岁的患者，性别不限 2. 受试者ECOG体能状态评分为0-1分"
    snapped, _ = SourceText(SOURCE).snap(value)
    assert snapped == value


def test_long_model_only_text_kept():
    value = (
        "1. 年龄≥20周岁且≤60周岁的患者，性别不限，并且自愿签署知情同意书\n"
        "安全性评估（体格检查和实验室检查）\n"
        "2. 受试者ECOG体能状态评分为0-1分，预计生存期≥3个月"
    )
    snapped, _ = SourceText(SOURCE).snap(value, min_coverage=0.5)
    assert snapped == value.replace("并且", "并目")


def test_low_coverage_value_untouched():
    snapped, coverage = SourceText(SOURCE).snap("评估示例替辛治疗季节性鼻炎的疗效和安全性")
    assert snapped is None
    assert coverage < 0.85


def test_short_value_skipped():
    assert SourceText(SOURCE).snap("III期") == (None, 0.0)


def test_empty_source_leaves_value():
    assert SourceText("").snap("1. 妊娠或哺乳期妇女") == (None, 0.0)
