"""app/intake/pdf_parser.py 的裁剪框几何（纯几何断言，不解析真 PDF、不联网）。

这里钉的是 2026-09-26 修的那个真 bug：**图的裁剪框把英文图注一起烤进了 PNG**。
"""

from __future__ import annotations

import pymupdf
import pytest

from app.intake import pdf_parser as pp


def _cap(y0: float, y1: float, *, kind: str = "figure") -> dict:
    return {"rect": pymupdf.Rect(100, y0, 500, y0 + 10), "y0": y0, "bottom": y1,
            "kind": kind, "block": None, "number": "1", "text": "Figure 1: …", "ext": None}


def _empty_page():
    """没有可见图形也没有文字块的页面：_band 扫不到东西。"""
    return [], [], pymupdf.Rect(0, 0, 612, 792)


def test_figure_clip_stops_above_the_caption(monkeypatch):
    """图的裁剪框下边界必须是**图注顶**，不能是图注底。

    真实数据（run_e24920f4d088 的 fig-4）：图注块 y 213.4→267.3，修好的 bbox 是
    y ~78→215 —— 图注整段在框外。修之前是 y 82.3→269.0，图注被烤进图里。
    """
    # 造一个「图在 100..200，图注在 213..267」的版面
    vis = [pymupdf.Rect(100, 100, 500, 200)]
    page_rect = pymupdf.Rect(0, 0, 612, 792)
    cap = _cap(213.0, 267.0)

    monkeypatch.setattr(pp, "_band", lambda *a, **k: (100.0, 100.0))   # 扫到图形上边界
    monkeypatch.setattr(pp, "_x_extent", lambda x0, x1, *a, **k: (x0, x1))

    clip, hit = pp._figure_region(cap["rect"], cap, vis, [], page_rect, [])
    assert hit
    # 必须停在图注块**上方**：实测 fig-4 的图注首行行框是 y 213.42→223.48，
    # 切到 +2（215.4）就会切进首行 2pt，卡片上留下一条削掉上半截的字。
    assert clip.y1 < 213.42, f"裁剪框切进了图注首行：{clip}"
    assert clip.y0 < 213.0, "图注上方的图形没被框进去"


def test_table_clip_keeps_extending_below_the_caption(monkeypatch):
    """表的图注在**上**，裁剪框要往下扫过表体 —— 这一支不能被图的那次修复带歪。"""
    vis = [pymupdf.Rect(100, 100, 500, 300)]
    page_rect = pymupdf.Rect(0, 0, 612, 792)
    cap = _cap(100.0, 130.0, kind="table")

    monkeypatch.setattr(pp, "_band", lambda *a, **k: (320.0, 220.0))   # 往下扫到 320
    monkeypatch.setattr(pp, "_x_extent", lambda x0, x1, *a, **k: (x0, x1))

    clip, hit = pp._figure_region(cap["rect"], cap, vis, [], page_rect, [])
    assert hit
    assert clip.y1 >= 320.0, f"表体没被框进去：{clip}"
    assert clip.y0 < 130.0, "表图注本身应留在框内（表就是靠图注定位的）"


def test_figure_without_detected_graphic_keeps_a_usable_box(monkeypatch):
    """扫不到图形时不能给出零高/负高的框（宁可沿用旧行为）。"""
    page_rect = pymupdf.Rect(0, 0, 612, 792)
    cap = _cap(213.0, 267.0)
    monkeypatch.setattr(pp, "_band", lambda *a, **k: (213.0, 0.0))      # 什么都没找到
    monkeypatch.setattr(pp, "_x_extent", lambda x0, x1, *a, **k: (x0, x1))

    clip, hit = pp._figure_region(cap["rect"], cap, [], [], page_rect, [])
    assert clip.height > 0, f"给出了空框：{clip}"
    assert clip.y1 > clip.y0


# --------------------------------------------------------------------------- #
# 表格区域检测（2026-10-02：World Observer 的 Table 1/2 被裁成 45pt 竖条）
# --------------------------------------------------------------------------- #

def test_merge_table_boxes_glues_wrapped_header_fragments():
    """跨多表头被 find_tables 切碎的同一张表要并回整张；隔得远的另一张表不能并进来。

    真实数据（World Observer p9）：Table 1 被切成 3 块（198/198/108 三条），
    Table 2 在 56pt 之外 —— 前 3 块要并成 [108, 132.9, 504, 223.2]，Table 2 独立。
    """
    fragments = [
        pymupdf.Rect(198.2, 132.9, 419.0, 148.3),
        pymupdf.Rect(198.2, 156.0, 419.0, 169.1),
        pymupdf.Rect(108.0, 176.8, 504.0, 223.2),
        pymupdf.Rect(108.0, 279.3, 504.0, 354.4),
    ]
    merged = pp._merge_table_boxes(fragments)
    boxes = sorted([tuple(round(v, 1) for v in r) for r in merged])
    assert boxes == [(108.0, 132.9, 504.0, 223.2), (108.0, 279.3, 504.0, 354.4)]


def _table_cap(bottom: float) -> dict:
    return {"rect": pymupdf.Rect(108, bottom - 10, 141, bottom), "bottom": bottom,
            "kind": "table", "number": "1", "text": "Table 1: …", "ext": None,
            "block": {"rect": pymupdf.Rect(108, bottom - 43, 504, bottom), "lines": [], "maxline": 90}}


def test_match_table_region_picks_the_table_below_the_caption():
    page_rect = pymupdf.Rect(0, 0, 612, 792)
    cap = _table_cap(bottom=134.0)
    regions = [pymupdf.Rect(108, 132.9, 504, 223.2), pymupdf.Rect(108, 279.3, 504, 354.4)]
    got = pp._match_table_region(regions, cap, page_rect)
    assert got is not None
    # 顶边收到表注底，不能把表注文字烤进 PNG
    assert got.y0 >= 134.0
    assert got.y1 >= 223.2


def test_match_table_region_ignores_narrow_or_far_boxes():
    page_rect = pymupdf.Rect(0, 0, 612, 792)
    cap = _table_cap(bottom=134.0)
    # 一条窄竖边（旧 bug 的产物）+ 一张离得很远的表：都不该被选中
    regions = [pymupdf.Rect(102, 132.9, 147, 151.4), pymupdf.Rect(108, 300.0, 504, 400.0)]
    assert pp._match_table_region(regions, cap, page_rect) is None


# --------------------------------------------------------------------------- #
# 图注首行的识别（2026-10-28：MOSS-Image 2610.23374 的 Figure 1 整张没进 figures.json）
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("line", [
    "Figure 1 Complex graphic generation from a concise user request.",   # 无分隔符，编号后直接空格
    "Figure 3 Pretraining recipe of MOSS-Image.",
    "Table 2 Benchmark size and target-text length (characters).",
])
def test_caption_without_separator_is_recognized(line):
    """「Figure N 空格 + 大写开头」是合法图注排版 —— 漏了这一支，那张图就整张丢掉。

    实测 2610.23374：PDF 里 Figure 1 的图注写成 "Figure 1 Complex graphic ..."（没有冒号/竖线），
    CAP_RE 要求分隔符，于是 p2 那张五栏效果对比图既不是 fig 也不是 img，figures.json 里只剩
    第 18 页一张训练曲线 —— 小红书组图于是拿训练曲线当「效果对比图」。
    """
    assert pp.CAP_RE.match(line)


@pytest.mark.parametrize("line", [
    "Figure 1: caption",
    "Fig. 2 | HPO-wise cross-dataset transfer",
    "Extended Data Fig. 1 | Overview",
    "TABLE 3: numbers",
])
def test_caption_separator_forms_still_work(line):
    """原有分隔符写法（冒号 / 句点 / 竖线 / 出版社前缀）不能因为放宽而回归。"""
    assert pp.CAP_RE.match(line)


@pytest.mark.parametrize("line", [
    "Figure 3 shows the results on three benchmarks.",
    "Figure 3 illustrates the overall pipeline of our method.",
    "Figure 4 highlights the effect of each component.",
    "Table 2 contains the benchmark sizes.",
])
def test_reference_sentence_is_not_a_caption(line):
    """`re.I` 会让 `[A-Z]` 连小写一起匹配 —— 正文句子会被误当图注（2026-11-22 实测）。"""
    assert pp.CAP_RE.match(line) is None


@pytest.mark.parametrize("line", [
    "Figure 3 Illustrates the overall pipeline of our method.",
    "Figure 4 Highlights the effect of each component.",
])
def test_capitalized_reference_sentence_is_filtered(line):
    """大写动词仍可能命中 CAP_RE，必须被 REF_RE 兜住（否则图会按正文句子裁）。"""
    assert pp.REF_RE.match(line)
