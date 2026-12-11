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


def test_result_number_count_ignores_model_names_and_process_numbers():
    text = "System 1 和 System 2；Qwen3.5-9B；GPT-6.1；H100；1024 token；3 个骨干；提升 7.5%，加速 14.0×，70.74 分"
    assert gen._result_number_count(text) == 3


def test_numeric_hotspot_flags_only_dense_paragraphs():
    hot = gen._numeric_hotspot("提升 7.5%、83%、91.0%、14.0× 都出现在同一段。")
    assert hot and hot[0][1] == 4
    assert not gen._numeric_hotspot("提升 7.5%，其余明显改善。")


def test_from_to_detector():
    assert gen.FROM_TO_NUM.search("平均分从 60.43 提升到 61.97")
    assert not gen.FROM_TO_NUM.search("平均分提升约 2.5%")


def test_cover_title_is_translated_and_fits_two_lines():
    from app.modules import cards_deck, poster_stage

    _size, lines = cards_deck.fit_title("JeVLM：让 VLM 轻松实现 System 1.5", "display", max_lines=2)
    assert len(lines) <= 2
    assert "忠实中文翻译" in poster_stage.SPEC_SYSTEM
    assert "最多 2 行" in poster_stage.SPEC_SYSTEM


def test_compose_teaser_panels(tmp_path):
    from PIL import Image
    from app.modules import cards_deck

    src = tmp_path / "wide.png"
    Image.new("RGB", (1000, 200), (255, 255, 255)).save(src)
    rel = cards_deck._compose_teaser_panels(
        src, [[0, 0, 0.3, 1], [0.7, 0, 1, 1]], tmp_path / "assets"
    )
    assert rel == "assets/cover-teaser.png"
    im = Image.open(tmp_path / "assets" / "cover-teaser.png")
    assert im.width > im.height


def test_poster_prompt_asks_for_four_items_per_panel():
    from app.modules import poster_stage

    assert "每个 panel 写 4 条" in poster_stage.SPEC_SYSTEM


def test_figure_takeaways_are_planned_and_prompted():
    from app.modules import cards_deck, poster_stage

    spec = {
        "title": "T",
        "columns": [[{"kind": "figure", "file": "fig-1.png", "number": "1"}]],
        "figureNotes": {"fig-1.png": "这张图在证明什么"},
        "figureTakeaways": {"fig-1.png": ["怎么读这条曲线", "它支撑了哪个结论"]},
    }
    pages = cards_deck.plan_pages(spec, None, {"limitations": []})
    fig = [p for p in pages if p.get("kind") == "figure"][0]
    assert fig["takeaways"] == ["怎么读这条曲线", "它支撑了哪个结论"]
    assert "figureTakeaways" in poster_stage.SPEC_SYSTEM


def test_teaser_crop_strategy_maps_to_panels():
    from app.modules import poster_stage

    cover = {"teaser": {"file": "fig-4.png", "crop": "left-right"}}
    poster_stage._apply_teaser_crop(cover)
    assert cover["teaser"]["panels"] == [[0.0, 0.0, 0.4, 1.0], [0.6, 0.0, 1.0, 1.0]]
    cover2 = {"teaser": {"file": "fig-4.png", "crop": "none"}}
    poster_stage._apply_teaser_crop(cover2)
    assert "panels" not in cover2["teaser"]
    assert "left_right" in poster_stage.SPEC_SYSTEM


def test_teaser_crop_falls_back_for_wide_comparison():
    from app.modules import poster_stage

    figs = [{"file": "fig-4.png", "width": 1836, "height": 454, "caption": "Qualitative comparison"}]
    cover = {"teaser": {"file": "fig-4.png", "crop": "none"}}
    poster_stage._apply_teaser_crop(cover, figs)
    assert cover["teaser"]["panels"] == [[0.0, 0.0, 0.4, 1.0], [0.6, 0.0, 1.0, 1.0]]


def test_page_like_figure_is_not_offered_to_poster(tmp_path):
    from app.modules import poster_stage

    intake = tmp_path / "intake"
    (intake / "images").mkdir(parents=True)
    (intake / "images" / "fig-1.png").write_bytes(b"x")
    (intake / "images" / "fig-2.png").write_bytes(b"x")
    (intake / "figures.json").write_text(
        '[{"file":"images/fig-1.png","page_like":true},'
        '{"file":"images/fig-2.png","page_like":false}]',
        encoding="utf-8",
    )
    names = [f["file"] for f in poster_stage._available_figures(intake)]
    assert names == ["fig-2.png"]


def test_safe_teaser_replaces_page_like_with_normal_figure():
    from app.modules import poster_stage

    figs = [
        {"file": "fig-1.png", "page_like": True, "kind": "fig", "width": 1086, "height": 1393},
        {"file": "fig-7.png", "page_like": False, "kind": "fig", "width": 1430, "height": 573,
         "caption": "FLOPs vs loss"},
    ]
    cover = {"teaser": {"file": "fig-1.png"}}
    poster_stage._ensure_safe_teaser(cover, figs)
    assert cover["teaser"]["file"] == "fig-7.png"


def test_emoji_moves_to_paragraph_start_only():
    body = "第一句。🔍 第二句。\n\n🛠️ 第三句。\n\n最后一句。📊"
    out = gen._normalize_emoji_positions(body)
    paras = out.split("\n\n")
    assert paras[0].startswith("🔍 ")
    assert paras[1].startswith("🛠️ ")
    assert paras[2].startswith("📊 ")
    assert "🔍" not in paras[0][2:]
    assert "📊" not in paras[2][2:]


def test_empty_closing_is_dropped():
    body = "第一段。\n\n第二段。\n\n🎮 想自己看的话，注意这里只是记录历史回放。"
    out = gen._drop_empty_closing(body)
    assert "想自己看" not in out
    assert out == "第一段。\n\n第二段。"


def test_prompt_requires_emoji_at_paragraph_start():
    s = prompts.article_system("xhs", "independent")
    assert "emoji 只能放在段首" in s
    assert "想自己看的话" in s


def test_compact_cover_title_avoids_method_only():
    from app.modules import poster_stage

    cover = {
        "title": "LoopMax：为循环 Transformer 做激进的推测解码",
        "chips": ["循环 Transformer", "推测解码", "前缀 KV 缓存复用"],
    }
    poster_stage._compact_cover_title(cover)
    assert ":" not in cover["title"] or "LoopMax" in cover["title"]
    assert len(cover["title"].replace("LoopMax", "")) > 4
    assert "循环 Transformer" in cover["title"]


def test_compact_cover_title_keeps_chinese_for_long_english_method():
    from app.modules import poster_stage

    cover = {
        "title": "Unified Continuous Diffusion：统一多模态建模",
        "chips": ["统一多模态模型", "连续扩散", "流匹配"],
    }
    poster_stage._compact_cover_title(cover)
    assert "统一多模态" in cover["title"]
    assert cover["title"] != "Unified Continuous Diffusion"


def test_table_teaser_is_replaced_with_a_real_figure():
    from app.modules import poster_stage

    figs = [
        {"file": "table-3.png", "kind": "table", "width": 1086, "height": 174},
        {"file": "fig-2.png", "kind": "fig", "width": 1086, "height": 552},
    ]
    cover = {"teaser": {"file": "table-3.png"}}
    poster_stage._ensure_safe_teaser(cover, figs)
    assert cover["teaser"]["file"] == "fig-2.png"


def test_compact_cover_title_keeps_weMM_chinese_suffix():
    from app.modules import poster_stage

    cover = {
        "title": "WeMM-Embedding-Omni：跨越模态、任务与规模的嵌入前沿",
        "chips": ["全模态嵌入", "音视频联合建模", "多教师蒸馏"],
    }
    poster_stage._compact_cover_title(cover)
    assert "：" in cover["title"]
    assert "WeMM-Embedding-Omni" in cover["title"]
