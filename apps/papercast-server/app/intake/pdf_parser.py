"""PDF → Markdown + 图片（PyMuPDF）。

设计要点（在 arXiv:2510.05096 与 Nature 排版论文上验证过）：
  1. 正文用 pymupdf4llm 抽（它对双栏阅读顺序的处理比手写块排序稳）；
  2. 图片不用 pymupdf4llm 那套 —— 它只抽内嵌位图，学术论文里大量矢量图会整张丢掉；
     改成「图注驱动 + 连续内容带」找图区域：caption 往上（图）/ 往下（表）扩展，
     撞到正文段落就停，再渲染成 PNG。命中内嵌位图时直抽原始流（无损）。
  3. 图注格式与排版差异见 docs/01-module-intake.md「Nature/Springer 排版」一节：
     * 分隔符除 `:` / `.` 外还有出版社用的 `|`（`Fig. 2 | ...`）；
     * `Extended Data Fig. 1` / `Extended Data Table 1` 是与正文图/表并行的另一套编号；
     * 跨栏整幅图（图注只占一栏、图占满两栏）需要把带内视觉元素的横向并集并入裁剪框；
     * 纯矢量图（柱状图的窄柱）要算作视觉内容，否则带扩展没有锚点。
  4. 标题净化：pymupdf4llm 会把图注、附录 prompt 标题也标成二级标题，按章节编号/白名单过滤。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import pymupdf

# 图注首行：可选的出版社前缀（Nature 的 Extended Data / Supplementary）+ 关键字 + 编号 + 分隔符。
#   "Figure 1:" / "Fig. 2." / "TABLE 3:"  → 常规
#   "Fig. 2 | HPO-wise cross-dataset ..." / "Extended Data Fig. 1 | Overview ..."
#                                        → Nature/Springer 排版，分隔符是竖线且可能带前缀
#   "Figure 1 Complex graphic generation ..." → **无分隔符**、编号后直接空格的排版
#                                        （MOSS-Image 2610.23374 就是这么排的，2026-10-28 实测：
#                                        漏了这一支，Figure 1 的 caption 根本没被认出来，
#                                         第 2 页那张五栏对比图整张没进 figures.json）
CAP_RE = re.compile(
    r"^\s*(?P<ext>Extended\s+Data|Supplementary|Supplemental)?\s*"
    r"(?P<kw>Figure|Fig\.?|TABLE|Table|Tab\.?)\s*(?P<num>\d+|[IVX]+)\s*"
    # 注意 `(?-i:…)`：整个正则带 re.I，不加这一层的话 `[A-Z]` 会连小写一起匹配，
    # "Figure 3 illustrates ..." 这类正文句子就会被当成图注（2026-11-22 实测）。
    r"(?:[:.|](?=\s)|\s+(?-i:(?=[A-Z])))",
    re.I,
)
# 正文里引用图的句子（"Figure 3 shows ..." / "Extended Data Fig. 1 presents ..."）不是图注。
# 动词表要覆盖常见写法：大写开头的 "Figure 3 Illustrates ..." 仍可能命中 CAP_RE，
# 这里兜住；宁可不认一条图注，也不要把正文当图注、把图裁错。
REF_RE = re.compile(
    r"^\s*(?:Extended\s+Data\s+|Supplementary\s+|Supplemental\s+)?"
    r"(Figure|Fig\.?|Table|Tab\.?)\s*\d+\s+"
    r"(shows|reports|presents|gives|compares|lists|depicts|summarizes|illustrates|"
    r"highlights|provides|contains|outlines|details|describes|explains|demonstrates|"
    r"visuali[sz]es|surveys|overviews)",
    re.I,
)
SECTION_WORDS = re.compile(
    r"^(abstract|introduction|related works?|background|preliminar\w*|method\w*|approach|"
    r"experiment\w*|evaluation|result\w*|discussion|conclusion\w*|limitation\w*|references?|"
    r"bibliography|appendix|acknowledge?ments?|supplement\w*)\b",
    re.I,
)
NUMBERED_SECTION = re.compile(r"^\d+(\.\d+)*\s+\S")
APPENDIX_SECTION = re.compile(r"^[A-Z](\.\d+)*\s+\S")
MARKUP_RE = re.compile(r"[*_`]")  # * _ 反引号
GAP_TOL = 16.0  # 文本块之间：图内标签与图形、图注与续行，正常就是一个行距
# 视觉内容之间：图与图注、图内多面板之间的留白常远大于一个行距（Nature 整页图实测 20~60pt），
# 这里给一个宽松但仍有的上限，避免"顺着大片空白跳到页眉装饰"这类意外
GAP_TOL_VIS = 96.0
MIN_VIS_W = 3.0
MIN_VIS_H = 3.0
MIN_VIS_AREA = 60.0
MIN_X_OVERLAP = 12.0  # 文本块与图注列要有实质交叠才算"同栏"
MIN_X_OVERLAP_VIS = 1.0  # 视觉元素只要求碰到图注列：柱状图窄柱只有 ~10pt 宽，按 12pt 判会整类漏掉
PARA_LINE_CHARS = 55
CAP_MAX_CHARS = 700
SAFE = re.compile(r"[^A-Za-z0-9]+")

LogFn = Callable[[str, str], None]


def _noop(level: str, text: str) -> None:  # pragma: no cover
    pass


#: 图注驱动的裁剪框超过页面这个比例，基本是「整页截图」而不是一张图；
#: 标记为 page_like，poster/封面选择会跳过。2026-12-07 Recurloop fig-1 实测 78%。
MAX_FIGURE_PAGE_RATIO = 0.65


@dataclass
class Figure:
    id: str
    kind: str  # "fig" | "table" | "img"
    number: str
    caption: str
    file: str  # images/fig-4.png
    page: int
    bbox: list
    width: int
    height: int
    source: str  # "raster" | "render"
    area: float = 0.0
    page_like: bool = False

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "number": self.number,
            "caption": self.caption,
            "file": self.file,
            "page": self.page,
            "bbox": self.bbox,
            "width": self.width,
            "height": self.height,
            "source": self.source,
            "page_like": self.page_like,
        }


@dataclass
class ParseResult:
    meta: dict = field(default_factory=dict)
    markdown: str = ""
    figures: list = field(default_factory=list)
    sections: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


# --------------------------------------------------------------------------- #
# 页面元素
# --------------------------------------------------------------------------- #

def _page_items(page):
    """返回 (视觉元素矩形, 文本块列表)。视觉元素 = 位图 + 有面积的矢量路径。"""
    vis = []
    for info in page.get_image_info():
        r = pymupdf.Rect(info["bbox"])
        if r.width > 16 and r.height > 16:
            vis.append(r)
    for d in page.get_drawings():
        r = d["rect"]
        try:
            area = r.get_area()
        except Exception:
            area = r.width * r.height
        # 只看"有实体面积的图形"。原先还要求宽 >12pt，会把柱状图的窄柱（实测 10.7pt 宽）
        # 整类滤掉 —— 那类图 vis 为空，图注带扩展就失去锚点，只剩一条图注细条。
        if r.width > MIN_VIS_W and r.height > MIN_VIS_H and area > MIN_VIS_AREA:
            vis.append(r)

    blocks = []
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        lines = []
        for ln in b.get("lines", []):
            t = "".join(s.get("text", "") for s in ln.get("spans", [])).strip()
            if t:
                lines.append({"text": t, "rect": pymupdf.Rect(ln["bbox"])})
        if lines:
            blocks.append(
                {
                    "lines": lines,
                    "rect": pymupdf.Rect(b["bbox"]),
                    "maxline": max(len(x["text"]) for x in lines),
                }
            )
    return vis, blocks


def _find_captions(blocks):
    """行级 caption 识别 —— 图注常和别的文字挤在同一个 block 里，块级匹配会漏。"""
    caps = []
    for b in blocks:
        for li, ln in enumerate(b["lines"]):
            head = CAP_RE.match(ln["text"])
            if not head or REF_RE.match(ln["text"]):
                continue
            lines, total = [], 0
            for x in b["lines"][li:]:
                if lines and total + len(x["text"]) > CAP_MAX_CHARS:
                    break
                lines.append(x)
                total += len(x["text"])
            if not lines:
                continue
            text = " ".join(x["text"] for x in lines)
            # kind 取自匹配到的关键字，而不是整行开头：Nature 的
            # "Extended Data Table 1 | ..." 行首是 "Extended"，按开头判会误判成 fig。
            kw = (head.group("kw") or "").lower()
            caps.append(
                {
                    "rect": pymupdf.Rect(ln["rect"]),
                    "bottom": max(x["rect"].y1 for x in lines),
                    "text": text,
                    "number": (head.group("num") or "").strip(),
                    "kind": "table" if kw.startswith("tab") else "fig",
                    "ext": bool(head.group("ext")),
                    "block": b,
                }
            )
            break
    return caps


def _band(x0, x1, anchor, direction, vis, blocks, cap_block, cap_rects=()):
    """从 anchor 沿 direction 扩展「连续内容带」，返回 (边界, 是否命中内容)。

    候选分三类，边界规则不同（都是实测出来的）：
      * visual（位图 / 矢量图形）：图与图注之间、图内多面板之间的留白可以很大
        （Nature 整页图实测相邻面板间 20~60pt，远超一个行距），所以视觉内容之间
        不设固定间距上限 —— 边界交给下面两类硬边界去定；
      * para（正文段落，行长 >= PARA_LINE_CHARS）：图与外界的硬边界，撞上就停。
        正文段落之外不可能再是同一张图的内容，这条保证了"放宽视觉间距"不会吃进正文；
      * cap（另一条图注）：同页叠放多张图时的硬边界；
      * label（图内标签，短文本）：只在 GAP_TOL（行距量级）内吸收；够不着就跳过而不是
        中断 —— 否则一个离得稍远的刻度标签就会把带切在图中间。
    """
    others = [r for r in cap_rects if not r.intersects(pymupdf.Rect(x0, anchor - 2, x1, anchor + 2))]
    cands = [
        ("visual", r) for r in vis if min(r.x1, x1) - max(r.x0, x0) >= MIN_X_OVERLAP_VIS
    ]
    cands += [
        ("para" if b["maxline"] >= PARA_LINE_CHARS else "label", b["rect"])
        for b in blocks
        if b is not cap_block and min(b["rect"].x1, x1) - max(b["rect"].x0, x0) >= MIN_X_OVERLAP
    ]
    # 别的图注按"它自己那一行"当障碍，而不是整个文本块 ——
    # 图注常常和表格行挤在同一个 block 里，按块判会在图注前方 1pt 就误停
    cands += [
        ("cap", r) for r in others if min(r.x1, x1) - max(r.x0, x0) >= MIN_X_OVERLAP_VIS
    ]
    if direction == "up":
        cands = [(k, r) for k, r in cands if r.y1 <= anchor + 1]
        cands.sort(key=lambda kr: -kr[1].y1)
    else:
        cands = [(k, r) for k, r in cands if r.y0 >= anchor - 1]
        cands.sort(key=lambda kr: kr[1].y0)

    cur, hit = anchor, False
    for kind, r in cands:
        d = (cur - r.y1) if direction == "up" else (r.y0 - cur)
        if kind in ("para", "cap") and d >= -1:  # 正文段落 / 另一条图注 → 图边界就在这里
            break
        if kind == "visual" and d > GAP_TOL_VIS:
            break
        if kind == "label" and d > GAP_TOL:
            continue
        cur = min(cur, r.y0) if direction == "up" else max(cur, r.y1)
        hit = True
    return cur, hit


def _x_extent(x0, x1, top, bottom, vis, page_rect):
    """裁剪框的水平范围 = 图注所在栏 ∪ 纵向落在带内的视觉元素的横向并集。

    跨栏整幅图（图注只写在一栏、图占满两栏，Nature 的 Extended Data 大图就是这样）
    用图注自身的宽度去裁只会得到左半张图；而纯文本块不参与并集，
    免得把邻栏正文的宽度也并进来。判定用「元素纵向中心落在带内」而不是「有交集」，
    避免把只擦到带边缘的邻图元也并进来。
    """
    lo, hi = (top, bottom) if top <= bottom else (bottom, top)
    for r in vis:
        cy = (r.y0 + r.y1) / 2
        if not (lo - 1 <= cy <= hi + 1):
            continue
        x0 = min(x0, r.x0)
        x1 = max(x1, r.x1)
    return max(x0, page_rect.x0), min(x1, page_rect.x1)


def _figure_region(crect, cap, vis, blocks, page_rect, cap_rects=(), *, max_rounds: int = 3):
    """图注 + 邻接内容 → (裁剪框, 是否命中内容)。

    纵向带按图注自身宽度扫；扫出的带再决定横向范围（_x_extent），横向变宽后重扫，
    这样"另一栏的图更高/更宽"也能并进来。每轮只做并集（不会把上一轮的带缩回去），
    最多迭代 max_rounds 轮后收敛。
    """
    is_table = cap["kind"] == "table"
    x0, x1 = crect.x0 - 6, crect.x1 + 6
    top, bottom, hit = crect.y0, cap["bottom"], False
    for _ in range(max_rounds):
        if is_table:
            edge, h = _band(x0, x1, cap["bottom"], "down", vis, blocks, cap["block"], cap_rects)
            bottom = max(bottom, edge)
        else:
            edge, h = _band(x0, x1, crect.y0, "up", vis, blocks, cap["block"], cap_rects)
            top = min(top, edge)
        hit = hit or h
        nx0, nx1 = _x_extent(x0, x1, top, bottom, vis, page_rect)
        if abs(nx0 - x0) < 0.5 and abs(nx1 - x1) < 0.5:
            break
        x0, x1 = nx0, nx1
    # 上下都是「图注在哪头，图就在另一头」：表的图注在**上**（往下扫，bottom 会被推进），
    # 图的图注在**下**（往上扫，top 会被上推、bottom 原封不动）。
    #
    # 2026-09-26 修的真 bug：图的裁剪框下边界写的是 `max(cap["bottom"], bottom)`，
    # 而图的这一轮扫描**从不更新 bottom** —— 它一直等于图注块的底边，于是**每张抽出来的
    # 图都把英文图注一起烤进了 PNG**。实测 fig-4：图注块 y 213.4→267.3，
    # 而 bbox 是 y 82.3→**269.0**，图注整段落在框内。后果是卡片上英文出现两遍
    # （页面标题一遍、烤进图里一遍）、图被压成窄带（多出来的全是图注文字的面积）。
    # 图的裁剪框必须收在**图注顶**：crect.y0。
    if is_table:
        clip = pymupdf.Rect(x0, crect.y0 - 3, x1, max(cap["bottom"], bottom) + 4)
    elif crect.y0 > top:                      # 图注顶在图形底之下 = 真的找到图了
        # 下边界收在图注块**上方 2pt**（不是 +2）。实测 fig-4：图区内容最低 y=185.5，
        # 图注首行行框 y=213.4→223.5 —— 中间有 28pt 空白。原来写 `crect.y0 + 2`
        # 会切到 215.4，正好切进图注首行 2pt，卡片上留下一条被削掉上半截的字。
        clip = pymupdf.Rect(x0, top - 4, x1, crect.y0 - 2)
    else:                                     # 没扫到图形（hit 为假）：保持旧行为，别给零高框
        clip = pymupdf.Rect(x0, min(crect.y0, top) - 4, x1, max(cap["bottom"], bottom) + 2)
    return clip, hit


def _merge_table_boxes(rects, *, merge_gap: float = 30.0) -> list:
    """把同一张表的碎块并成一个 bbox：横向有实质重叠、纵向间隙小于 merge_gap 就合并。

    `find_tables()` 会把跨多表头的列切成几块（World Observer 的 Table 1 返回 3 块），
    逐块裁只会得到表头的一条窄带；合并后才是一整张表。
    """
    rects = [pymupdf.Rect(r) for r in rects]
    changed = True
    while changed:
        changed = False
        out: list = []
        for r in rects:
            hit = -1
            for i, o in enumerate(out):
                xov = min(r.x1, o.x1) - max(r.x0, o.x0)
                minw = min(r.width, o.width)
                vgap = max(r.y0, o.y0) - min(r.y1, o.y1)
                if xov > 0.5 * minw and vgap < merge_gap:
                    hit = i
                    break
            if hit >= 0:
                # 必须按索引回写：Rect 的 `|=` 返回新对象并重绑局部名，out 里的旧对象不会变
                out[hit] = out[hit] | r
                changed = True
            else:
                out.append(pymupdf.Rect(r))
        rects = out
    return rects


def _table_regions(page, *, merge_gap: float = 30.0) -> list:
    """页面上的表格区域：PyMuPDF 的版面表检测结果，再合并碎块。

    为什么要它：图注驱动的那套对**表格**不可靠（2026-10-02 实测 World Observer 的 Table 1）——
    表注首行只有 "Table 1:" 这么宽，`_band` 往下扫到第一行长文本数据行就当成正文段落停下，
    裁剪框只剩 45pt 宽的一条竖边，投出去/排进卡片就是一段乱码表格。
    """
    try:
        tabs = page.find_tables().tables
    except Exception:
        return []
    return _merge_table_boxes([pymupdf.Rect(t.bbox) for t in tabs], merge_gap=merge_gap)


def _match_table_region(regions, cap, page_rect) -> Optional["pymupdf.Rect"]:
    """给表注挑它正下方那张表的区域：顶边贴表注底、横向与表注块有实质重叠。

    取「最靠上」的候选，避免把后面同一页的下一张表并进来。
    """
    cb = cap["block"]["rect"]
    best = None
    for r in regions:
        if r.y0 < cap["bottom"] - 8 or r.y0 - cap["bottom"] > 140:
            continue
        if r.height > page_rect.height * 0.95:
            continue
        xov = min(r.x1, cb.x1) - max(r.x0, cb.x0)
        # 既要跟表注块有实质重叠，整张表也得占住表注宽度的相当一部分 ——
        # 否则一条窄竖边也会「重叠」而被误当成整张表（旧 bug 的产物）。
        if xov < 0.5 * min(r.width, cb.width) or xov < 0.35 * cb.width:
            continue
        if best is None or r.y0 < best.y0:
            best = r
    if best is None:
        return None
    # 顶边收到表注底，免得把表注文字带上；四周各留一点边距
    return pymupdf.Rect(best.x0 - 2, max(best.y0, cap["bottom"]), best.x1 + 2, best.y1 + 3)


def _best_raster(page, clip):
    """区域里是否有可直抽的位图（占区域 65% 以上）。返回 (xref, bbox)。"""
    best = None
    area = max(clip.get_area(), 1.0)
    for info in page.get_image_info(xrefs=True):
        xref = info.get("xref") or 0
        if not xref:
            continue
        r = pymupdf.Rect(info["bbox"])
        inter = r & clip
        if inter.is_empty:
            continue
        cover = inter.get_area() / area
        if cover > 0.65 and (best is None or cover > best[2]):
            best = (xref, r, cover)
    if best is None:
        return None
    return best[0], best[1]


def _looks_near_black(path) -> bool:
    """抽出来的图是不是「几乎全黑」。

    带 SMask/蒙版的内嵌图，`doc.extract_image` 的裸流常是全黑 —— 直接印到卡片上就是一块
    黑砖（2026-10-10 实测 OuroWorld 的 teaser）。命中就改按页面区域渲染，渲染仍全黑则丢弃。
    """
    try:
        from PIL import Image

        with Image.open(path) as im:
            px = list(im.convert("RGB").resize((64, 64)).getdata())
        dark = sum(1 for r, g, b in px if r < 16 and g < 16 and b < 16)
        return dark >= 0.98 * len(px)
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# 标题净化
# --------------------------------------------------------------------------- #

def _sanitize_headings(md: str, title: str) -> str:
    out = []
    for line in md.splitlines():
        m = re.match(r"^(#{1,6})\s+(.*?)\s*$", line)
        if not m:
            out.append(line)
            continue
        level, text = len(m.group(1)), m.group(2).strip()
        plain = MARKUP_RE.sub("", text).strip()
        if not plain:
            continue
        keep = (
            bool(NUMBERED_SECTION.match(plain))
            or bool(SECTION_WORDS.match(plain))
            or bool(APPENDIX_SECTION.match(plain))
            or (len(plain) <= 60 and plain.isupper() and re.search(r"[A-Z]{3}", plain))
            or (title and plain.lower() == title.lower())
        )
        if keep:
            out.append(f"{'#' * min(level, 4)} {plain}")
        else:
            # 图注 / 附录 prompt 标题 / 表格标题：降级成加粗行，不占标题层级
            out.append(f"**{plain}**" if len(plain) < 200 else plain)
    return "\n".join(out)


def _collect_sections(md: str, figures) -> list:
    sections = []
    current = None
    for line in md.splitlines():
        m = re.match(r"^(#{1,4})\s+(.*?)\s*$", line)
        if m:
            current = {
                "level": len(m.group(1)),
                "title": m.group(2).strip(),
                "anchor": SAFE.sub("-", m.group(2).strip().lower()).strip("-")[:60],
                "figureIds": [],
            }
            sections.append(current)
            continue
        if current is None:
            continue
        for f in figures:
            if f.file in line and f.id not in current["figureIds"]:
                current["figureIds"].append(f.id)
    return sections


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #

def parse_pdf(
    pdf_path: Path,
    work_dir: Path,
    *,
    log: LogFn = _noop,
    engine: str = "pymupdf",
    zoom: float = 3.0,
) -> ParseResult:
    """把 PDF 解析成 content.md + images/ + meta.json + sections.json。

    work_dir 形如 <工作区>/var/runs/<id>/intake/。
    """
    import pymupdf4llm

    pdf_path = Path(pdf_path)
    work_dir = Path(work_dir)
    images_dir = work_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()

    if engine == "mineru":
        # 同接口换实现的位置；本机无 GPU，明确回退而不是静默降级
        log("warn", "intake.engine=mineru 但本机无可用 GPU，回退 PyMuPDF（见 docs/01-module-intake.md）")
        engine = "pymupdf"
    elif engine != "pymupdf":
        engine = "pymupdf"

    doc = pymupdf.open(pdf_path)
    result = ParseResult()
    result.meta = {
        "sourceFile": pdf_path.name,
        "engine": engine,
        "pages": doc.page_count,
        "bytes": pdf_path.stat().st_size,
        "pdfTitle": (doc.metadata or {}).get("title", "") or "",
        "pdfAuthor": (doc.metadata or {}).get("author", "") or "",
    }
    log("info", f"PyMuPDF 打开 PDF：{doc.page_count} 页 / {result.meta['bytes'] // 1024} KB")

    # ---- 1. 图/表区域：图注驱动 + 连续内容带 ----
    taken_xrefs = set()
    for pno in range(doc.page_count):
        page = doc[pno]
        vis, blocks = _page_items(page)
        if not vis and not blocks:
            continue
        caps = _find_captions(blocks)
        cap_rects = [c["rect"] for c in caps]
        # 只在有表注时才算表格区域（find_tables 有开销）；没有检测到就退回图注驱动
        table_regions = _table_regions(page) if any(c["kind"] == "table" for c in caps) else []
        for cap in caps:
            crect = cap["rect"]
            is_table = cap["kind"] == "table"
            table_rect = _match_table_region(table_regions, cap, page.rect) if is_table else None
            if table_rect is not None:
                clip, hit = table_rect, True
            else:
                clip, hit = _figure_region(crect, cap, vis, blocks, page.rect, cap_rects)
            height = clip.height
            if not hit or height < 40 or height > page.rect.height * 0.95:
                result.warnings.append(
                    f"p{pno + 1} 图注区域未能定位（{cap['text'][:40]}），已保留图注文字"
                )
                continue
            page_like = height > page.rect.height * MAX_FIGURE_PAGE_RATIO
            if page_like:
                result.warnings.append(
                    f"p{pno + 1} 图注区域占页面 {height / page.rect.height:.0%}，"
                    f"疑似整页截图（{cap['text'][:40]}），标记 page_like，不用于封面/组图"
                )
            clip = clip & page.rect
            if clip.is_empty:
                continue

            number = cap["number"]
            if cap.get("ext"):
                # "Extended Data Fig. 1" 与正文 "Fig. 1" 是两套编号，不能共用 fig-1 这个 id
                number = f"ed{number}" if number else ""
            fid = f"{'table' if is_table else 'fig'}-{number or (len(result.figures) + 1)}"
            fname = f"{fid}.png"
            target = images_dir / fname
            raster = _best_raster(page, clip)
            source = "render"
            if raster and raster[0] not in taken_xrefs:
                xref = raster[0]
                try:
                    img = doc.extract_image(xref)
                    target.write_bytes(img["image"])
                    taken_xrefs.add(xref)
                    source = "raster"
                except Exception:
                    source = "render"
            if source == "render":
                pix = page.get_pixmap(clip=clip, matrix=pymupdf.Matrix(zoom, zoom))
                pix.save(str(target))
            if source == "raster" and _looks_near_black(target):
                # 裸抽到全黑（带 SMask/蒙版）→ 改按页面区域渲染；仍全黑就丢弃这张。
                page.get_pixmap(clip=clip, matrix=pymupdf.Matrix(zoom, zoom)).save(str(target))
                source = "render"
                if _looks_near_black(target):
                    target.unlink(missing_ok=True)
                    result.warnings.append(f"p{pno + 1} 的 {fid} 抽取结果为纯黑，已丢弃")
                    continue
            with pymupdf.open(target) as im:
                w, h = im[0].rect.width, im[0].rect.height
            result.figures.append(
                Figure(
                    id=fid,
                    kind="table" if is_table else "fig",
                    number=cap["number"],
                    caption=re.sub(r"\s+", " ", cap["text"]).strip(),
                    file=f"images/{fname}",
                    page=pno + 1,
                    bbox=[round(v, 1) for v in clip],
                    width=int(w),
                    height=int(h),
                    source=source,
                    area=round(clip.get_area(), 1),
                    page_like=page_like,
                )
            )
    log("info", f"图注驱动抽图：{len(result.figures)} 张")

    # ---- 2. 兜底：没被图注覆盖的大位图也要拿出来 ----
    known_pages = {f.page for f in result.figures}
    extra = 0
    for pno in range(doc.page_count):
        page = doc[pno]
        if (pno + 1) in known_pages:
            continue
        for i, info in enumerate(page.get_image_info(xrefs=True)):
            r = pymupdf.Rect(info["bbox"])
            xref = info.get("xref") or 0
            if r.width < 120 or r.height < 120 or not xref or xref in taken_xrefs:
                continue
            try:
                img = doc.extract_image(xref)
            except Exception:
                continue
            fname = f"img-p{pno + 1}-{i + 1}.png"
            target = images_dir / fname
            target.write_bytes(img["image"])
            if _looks_near_black(target):
                # 裸流全黑（带 SMask/蒙版）→ 改按页面区域渲染；仍全黑就丢弃，别印黑砖。
                page.get_pixmap(clip=r, matrix=pymupdf.Matrix(zoom, zoom)).save(str(target))
                if _looks_near_black(target):
                    target.unlink(missing_ok=True)
                    continue
            extra += 1
            taken_xrefs.add(xref)
            result.figures.append(
                Figure(
                    id=f"img-p{pno + 1}-{i + 1}",
                    kind="img",
                    number="",
                    caption=f"（第 {pno + 1} 页内嵌图像 {i + 1}：无文字图注，按位置归类）",
                    file=f"images/{fname}",
                    page=pno + 1,
                    bbox=[round(v, 1) for v in r],
                    width=img.get("width", 0),
                    height=img.get("height", 0),
                    source="raster",
                )
            )
    if extra:
        log(
            "warn",
            f"兜底按位置补抽 {extra} 张内嵌图像：这些页没有可识别的文字图注"
            f"（图注本身是图片、或整页是扫描图），kind=img、无 caption，仅按页面位置归类",
        )

    # ---- 3. 正文（pymupdf4llm 负责双栏阅读顺序）----
    log("info", "pymupdf4llm 抽取正文（保留公式 / 表格 / 阅读顺序）…")
    try:
        chunks = pymupdf4llm.to_markdown(str(pdf_path), page_chunks=True)
    except Exception as e:
        raise RuntimeError(f"PDF 正文抽取失败：{type(e).__name__}: {e}") from e

    by_page = {}
    for f in result.figures:
        by_page.setdefault(f.page, []).append(f)

    title = result.meta.get("pdfTitle") or ""
    page_mds = []
    for idx, chunk in enumerate(chunks):
        pno = idx + 1
        text = (chunk.get("text") or "").strip()
        for f in by_page.get(pno, []):
            embed = f"![{f.caption[:160]}]({f.file})\n"
            key = re.sub(r"\s+", " ", f.caption)[:32]
            flat = MARKUP_RE.sub("", text)
            pos = flat.find(key)
            if pos >= 0:
                # 插到图注那一行之前，读起来图文相邻
                line_start = text.rfind("\n", 0, pos)
                line_start = 0 if line_start < 0 else line_start + 1
                text = text[:line_start] + "\n" + embed + "\n" + text[line_start:]
            else:
                text += f"\n\n{embed}\n"
        page_mds.append(text)

    body = _sanitize_headings("\n\n".join(page_mds), title)
    result.markdown = body
    result.sections = _collect_sections(body, result.figures)

    # ---- 4. 落盘 ----
    (work_dir / "content.md").write_text(body, encoding="utf-8")
    (work_dir / "figures.json").write_text(
        json.dumps([f.as_dict() for f in result.figures], ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    (work_dir / "sections.json").write_text(
        json.dumps(result.sections, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    result.meta.update(
        {
            "chars": len(body),
            "figureCount": len(result.figures),
            "sectionCount": len(result.sections),
            "elapsedSec": round(time.time() - started, 1),
            "warnings": result.warnings[:50],
        }
    )
    (work_dir / "meta.json").write_text(
        json.dumps(result.meta, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    doc.close()
    log(
        "ok",
        f"解析完成：{len(body) // 1000}k 字符 / {len(result.figures)} 张图 / "
        f"{len(result.sections)} 个章节 / {result.meta['elapsedSec']}s",
    )
    return result
