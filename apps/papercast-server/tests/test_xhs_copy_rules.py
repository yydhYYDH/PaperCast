"""小红书文案规则：判断标签、派生百分比、分段要求（2026-12-06 用户要求）。"""

from __future__ import annotations

from app import prompts
from app.modules import generate as gen


def test_xhs_prompt_has_new_segmentation_and_number_rules():
    s = prompts.article_system("xhs", "independent")
    assert "5-7 个短段" in s
    assert "方法部分至少拆成 2 段" in s
    assert "从 A 提升到 B" in s
    assert "不加「我的判断」标签" in s  # 规则里明确禁止这个标签
    assert "emoji" in s
    assert "输出前自检" in s


def test_judgment_label_removed_and_last_paragraph_merged():
    body = "第一段。\n\n第二段。\n\n我的判断：这件事值得看。"
    out = gen._strip_judgment_labels(body)
    assert "我的判断" not in out
    assert out == "第一段。\n\n第二段。这件事值得看。"


def test_derived_percent_allowed_only_for_improvement_semantics():
    hay = [60.43, 61.97]
    assert gen._derived_percent_ok("2.5%", "平均分提升了 2.5%", hay)
    assert not gen._derived_percent_ok("99%", "平均分提升了 99%", hay)
    assert not gen._derived_percent_ok("2.5%", "这只猫叫 2.5%", hay)  # 没有提升/下降语义


def test_drop_untraceable_keeps_derived_percent_drops_invented():
    hay = "Qwen3.5-9B 平均分从 60.43 提升到 61.97。"
    kept, dropped = gen._drop_untraceable("平均分提升了 2.5%。", hay)
    assert kept and not dropped
    kept2, dropped2 = gen._drop_untraceable("平均分提升了 99%。", hay)
    assert not kept2 and dropped2
