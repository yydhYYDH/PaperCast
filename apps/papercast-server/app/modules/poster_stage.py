"""poster 阶段编排：digest → LLM 写 poster.spec.json → poster.py 渲染多画布 → 产物 + 几何闸门。

**为什么单独一个文件**：渲染器在 `app/modules/poster.py`（已提交，由另一条轨道维护，含二分字号、
几何自检、封面版式等 560 行）。本文件只做「把它接进 pipeline」的编排。分成两个文件是为了让
「版式实现」和「阶段编排」的改动互不冲突；渲染器稳定后可以合并进 poster.py。

对应总纲里的「可视化 Agent」：把论文核心图表做成**科普版**（会议海报 / 竖长图 / 视频封面），
而不是把原图直接搬运。

反幻觉约束（与 M2 一致）：spec 里出现的任何数字都必须能在 digest 或论文原文里检索到，
检索不到就**丢掉那一块/那条**并记日志，不允许为了版面好看而编数字。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
from pathlib import Path
from typing import Any, Optional

from .. import prompts as prompts_mod
from ..models import enabled_platforms
from . import cards_deck
from . import poster as renderer

#: intake 阶段裁好的「标题 + 作者 + 单位」截图文件名（首图出处用）。不是论文原图，见下。
TITLEBLOCK_NAME = "titleblock.png"

SPEC_SYSTEM = """你是学术传播的视觉设计编辑。给你一篇论文的事实源（digest）和它可用的原图，
你要输出一份**版面描述 JSON**（spec），交给确定性的排版器渲染成海报与信息图。

你只负责「放什么」，不负责「怎么排」（字号、栏宽、间距由排版器自己算，做不好它会报溢出并让你减内容）。

硬约束：
1. 只使用 digest 与原文里出现过的事实、数字、指标名。**一个数字都不许编**；拿不准就不写数字。
2. 中文表达，不要 markdown 符号，不要在正文里写 LaTeX/公式；不要出现具体闭源商业模型名
   （MiniMax、Seedance、Gemini 等），需要对比时写「强基线」「闭源基座」「闭源 VLM 评判器」。
3. 每栏 1-2 个块，总块数 4-6 个。窄画布（3:4）装不下三栏和长条目，所以：
   - 次要的块标 `"sizes": ["wide"]`（只在宽画布出现）；
   - 需要精简版条目的块，额外写 `items_tall`（给竖版用的短条目）。
4. 图片只能从给定清单里选（写 `file` 字段，值必须是清单里的文件名）。

**5. `subtitle` 写成一句「痛点 → 方法 → 结果」的话，spec 与 cover 用**同一句**。**
   一句话把三件事串起来，读者不用翻后面的卡就能明白这篇论文值不值得看：
   `<什么难处/缺口> → <用什么方法解决> → <拿到什么结果>`。
   - 长度 **60–130 字**（封面是 28px、904px 宽，每行 32 字，实测能放 4 行）；
     写不满 60 字通常是没把三段都写出来。
   - **禁止第三人称自称**：「本文」「该论文」「作者提出」「我们」一律不许出现 ——
     直接用方法/模型名当主语：「==双轨记忆== 把可追溯的逐字消息…」
     「==SpeakerMem-R1== 用双轨存储解决…」。没有具名方法时用中文方法名，也别退回「本文」。
   - 数字只能用 digest 里出现过的（下面第 1 条），没有把握就不写数字。
   - 三段之间用「。」「，」「→」自然连接，读起来要像一句话，不像三个标签。
   - 反例（这些是「本文」式写法，不合格）：「本文提出一种双轨记忆系统」「作者认为…」
   - 正例：「通用记忆系统记不住「谁说的、这话跟谁有关」。双轨存储把逐字消息与结构化状态分开记，
     查询时再按人物、事件、时间组合两条证据。三个多人基准全部超过主流框架最好结果，公开榜 62.33%。」

**6. 每个 `panel` 块**自己带一个 `kicker`**（4-8 字的分类词，如「难点」「做法」「对照」）。
   没有它，卡片左上角就不印东西 —— 不要写「要点 · 论文里的事实」这种每页都一样的套话。
7. 块的 title 必须是「一句能站住的判断」，不是分类标签（封面 title 例外：见下方「封面 title」）。
   这是 2026-09-26 用户直接打回的点：读者在信息流里只看到标题那一行，标签等于没说话。
   - 坏（只会分类，读者读完不知道这篇论文在解决什么）：
     「问题」「数据」「结果」「方法」「两个瓶颈」「三个提升」「实验」「消融」
   - 好（带判断，读者一眼知道难点/张力在哪）：
     「多人对话记忆系统普遍丢掉人物关系」
     「通用 LLM 记不住「这句话是谁说的」」
     「同一条消息要同时写进逐字与结构化两条轨」
   规则：标题里要出现**具体的对象或动作**（谁、在什么情况下、做不到什么），
   不许只写数量词 + 名词（"两个/三个/几个 + 瓶颈/提升/问题/结论"一律不合格）。
   标题长度 ≤18 字，超了就砍到读起来仍然是一句完整的话。
   **禁止用「场景/背景」从句起头**：像「长程任务里，智能体得学会分工与纠错」
   「在长文本中，模型会忘记前文」这种前半句（逗号前）只是铺垫、单看没有信息的写法不合格 ——
   排版时从句尾往前砍，只会把有判断的后半句砍掉，留下一个读者看不懂的短语。
   要么写成一句独立的话（「长程智能体要会自己分工和纠错」），要么让逗号两边都各自成立。

**8. 每个块声明 `"role"`，组图会按它排序 —— 你必须给出正确的逻辑次序。**
   `problem`（这有什么难的）→ `method`（怎么做的）→ `evidence`（拿什么证明）
   → `result`（做到了什么）→ `detail`（训练/消融等细节）。
   2026-09-26 实测踩过的坑：训练细节排在结果之后，而证明它的那两张图又被丢到最后，
   整组图读下来像「先讲完再补图」，不像一条论证。**训练在结果之前。**

9. 每个 `panel` 可以带 `"figure"`，写**最能证明这一组要点**的那张原图的 file；
   找不到配得上的就不写（宁缺毋滥，不要凑）。
   这张图会**紧贴在那个 panel 后面**（2026-09-26 实测：以前所有图都堆在最后，
   第 7-10 张是四张连着的纯图页）。

10. `items` 写**读者能带走的判断**，不要抄实现细节。
   - **每个 panel 写 4 条**（3 条会让页面下半页空；最多 4 条，多了自检会砍）；每条 18-40 字。
   - 坏（这是论文的规格表，不是社交卡）：「System 1 逐字轨道追加每条消息的文本、说话人、时间与频道，保留可追溯坐标」
   - 好（同一件事，讲成读者关心的后果）：「逐字轨道不用任何语言模型，原文和「谁说的」永远查得到」
   - 英文术语只留**必须认得**的那几个（方法名、模块名），其余翻成中文。
     一张卡里西文专名超过 5 个就说明在抄论文。

11. `"figureNotes"` 给**清单里的每一张图**写一句中文说明。
    必须写：图注原文是英文，直接印在卡片上等于让读者看外语（实测附录页印出过
    「Memory-path and hierarchy ablations. Labels show accuracy…」这种截断英文）。
    写「这张图在证明什么」，不是逐字翻译标题：
    - fig-4 → 「去掉逐字轨或结构化轨，三个基准都掉分；两条轨缺一不可」
    - fig-5 → 「逐字轨给得越多越准，但结构化轨的条数决定收益上限」
    40 字内、整句中文、不写「Figure N:」前缀、图上没有的信息不要编。
    另外给 `"figureTakeaways"`：每张图上 1–2 条「怎么读这张图 / 它支撑什么」，
    每条 18–32 字；图卡页会用它们补信息密度，别只写一行图注。

**12. 行内强调：`**重点**` 加粗、`==重点==` 加底色（荧光笔）。**
   每张卡最多 1-2 处，**只标真正要读者停下来的那个词**：关键数字、结论里的那个反差、
   或最容易被忽略的限制。通篇加满就等于没强调，底色也会把大标题切碎。
   - 要点条目里：`GroupMemBench 47.9%、==SocialMemBench 69.2%==，分别超出主流框架 12.4 与 9.4 个百分点`
   - 不要套在整句上，只标短语；一个标记里不要再套另一个。

只输出 JSON，结构如下：
{
  "title": "论文标题（可中文，保留英文原名）",
  "kicker": "会议或来源，如 arXiv 2510.05096",
  "subtitle": "痛点→方法→结果，一句话（60-130 字，见第 5 条）",
  "authors": ["作者1", "作者2"],
  "affiliation": "单位",
  "venue": "会议/期刊/来源",
  "chips": ["关键词1", "关键词2", "关键词3"],
  "teaser": {"file": "fig-1.png", "caption": "中文图注（一句话）"},
  "figureNotes": {"fig-1.png": "这张图在证明什么（≤40 字）", "fig-2.png": "…"},
  "figureTakeaways": {"fig-1.png": ["怎么读这条曲线", "它支撑了哪个结论"], "fig-2.png": ["…"]},
  "columns": [
    [{"kind": "panel", "role": "problem", "kicker": "难点", "title": "记忆系统普遍丢掉人物关系",
      "items": ["要点1", "要点2"], "figure": "fig-1.png", "figureCaption": "中文图注"},
     {"kind": "panel", "role": "result", "kicker": "结果", "title": "跨数据集召回还差多少",
      "items": ["要点"], "sizes": ["wide"]}],
    [{"kind": "figure", "role": "evidence", "file": "fig-2.png", "number": "2", "caption": "中文图注"}],
    [{"kind": "panel", "role": "detail", "kicker": "训练", "title": "三个基准都超最好结果",
      "items": ["要点1"], "items_tall": ["更短的要点"]}]
  ],
  "footer": "素材：arXiv xxxx · 图 1、图 2"
}

另外再输出一份**封面** spec（同一内容，版式更少更醒目，供视频封面用）：
{"cover": {"layout": "cover", "kicker": "...", "title": "论文英文标题的中文直译（最多 2 行，见下）",
           "subtitle": "与 spec.subtitle 完全相同的那一句（60-130 字，见第 5 条）",
           "chips": ["a", "b", "c"], "teaser": {"file": "fig-1.png", "crop": "none"}, "footer": "..."}}

封面 title **不是**自创结论/钩子，而是**论文英文标题的忠实中文翻译**：
- 以 digest.title 的英文原名为准，保留方法名/缩写（JeVLM、System 1.5 这类不要翻掉）；
- 不要写成「结论句」「疑问句」「标题党」，也不要只写一个方法名；
- **最多 2 行、≤20 个中文字符**（含方法名）；排版器按 2 行限行，太长会被从句尾截成只剩方法名，所以要在生成时先压短；
  直译太长时保留「方法名 + 核心对象/任务」，砍修饰词；
- 示例：`JeVLM: System 1.5 Made Easy for VLMs` → `JeVLM：让 VLM 轻松实现 System 1.5`。
- 如果英文标题本身带冒号副标题，可只译冒号后的核心短语，但方法名必须保留。
封面 subtitle **照抄 spec.subtitle**，不要另写一句短的：以前两处定义不一致，
模型给同一条 run 写出过「方法总结」和「结果总结」两种句子（SpeakerMem 那次）。

封面 teaser 的选择（**首图必须是「效果」，不是「结构」**）：
- 第一优先级：**模型自己生成的样例/效果图**（论文里那种「同一个请求下各家输出的对比」
  「生成结果示例」「定性对比」）。小红书读者划到首图只看一眼，看到作品才知道这篇值不值得点。
  2026-10-28 用户打回：MOSS-Image 的首图被选成了系统架构图 —— 架构图放第一张，读者看不出发了什么都。
- 第二优先级：主结果图（榜单/曲线/偏好对比）。
- **不要**选系统架构图、pipeline 流程图、训练配方图、标题页/摘要截图 —— 这些留给 `columns` 里
  当「方法/证据」页；架构图当首图是「讲怎么做的」，而首图要「讲做成了什么」。
- 封面会**额外嵌入论文标题/作者截图**（titleBlock），所以别选标题页那张。
- `cover.teaser` 用的这张图**不要**在下面的 `columns` 里再出现一次（避免组图里同一张图重复两次）；
  如果它同时是某页的证据图，就把证据页换成另一张，别把首图让出去。

**封面 teaser 的裁切（`crop`）**：你只判断策略，不给像素坐标。
- 先看原图尺寸与图注：宽高比 > 2.6，且图注是「多 panel / 对比 / 样例 / 左右两栏」→ `left_right`
  （左问题、右结果各裁一块再拼）；单张宽图/曲线/架构图 → `none`；只有一侧有关键信息 →
  `left` / `right`；窄图或竖图 → `none`。
- 拿不准就 `none`；默认不裁，宁可整图也不要把图裁坏。
- `crop` 只影响封面 teaser，不影响正文图卡页。

最终只输出：{"spec": {...}, "cover": {...}}"""

SPEC_USER = """论文：{title}
来源：{venue} · {year}
作者：{authors}

【事实源 digest】
{digest}

【可用的原图清单（file 只能取这里的文件名）】
{figures}

【论文正文节选（数字回溯时以它为准）】
{content}
"""

PRESETS_RENDER: list[tuple[str, str, str, str]] = [
    # (preset, 输出名, 用哪份 spec, 说明)
    # 顺序 = 掉档顺序：信息流先出（小红书首图在最前），够不着再往后掉。
    ("xhs-cover", "poster-xhs-cover", "cover", "小红书首图 1080×1440（3:4 封面：大标题 + 主图 + 标签）"),
    ("xhs-long", "poster-xhs-long", "spec", "小红书/知乎竖长图 1080×2400"),
    ("zhihu", "poster-zhihu", "spec", "知乎正文横版 1600×1200"),
    ("bili-cover", "poster-bili-cover", "cover", "B 站视频封面 1920×1080"),
    ("conf", "poster", "spec", "会议海报 48×36in（打印/存档）"),
]

# 画布归属的平台。前端作品库按命名记号推平台（`src/data/library.ts` 的 platformOf），
# 同时一直想要后端给 meta.platform —— 这里补上，省得它继续猜文件名。
PRESET_PLATFORM: dict[str, str] = {
    "xhs-cover": "xhs", "xhs-long": "xhs", "zhihu": "zhihu", "bili-cover": "bilibili", "conf": "generic",
}

NUM_RE = re.compile(r"\d+(?:\.\d+)?")

#: 封面 teaser 的裁切策略 → 归一化面板。LLM 只判断「要不要裁、往哪裁」，
#: 具体像素由这里按比例给，避免它瞎编坐标。
TEASER_CROPS: dict[str, list[list[float]]] = {
    "left_right": [[0.0, 0.0, 0.4, 1.0], [0.6, 0.0, 1.0, 1.0]],
    "left": [[0.0, 0.0, 0.58, 1.0]],
    "right": [[0.42, 0.0, 1.0, 1.0]],
    "center": [[0.2, 0.0, 0.8, 1.0]],
}


def _apply_teaser_crop(cover: dict[str, Any], figures: list[dict[str, Any]] | None = None) -> None:
    """把 LLM 给的 crop 策略换成 cards_deck 认的 panels；none/未知就保持整图。

    LLM 只看得到尺寸和图注，保守时容易一律 none。这里补一道兜底：
    宽高比 >3 且图注带对比/样例/多 panel 关键词的，自动 left_right；
    仍然只影响封面 teaser，不影响正文图卡页。
    """
    teaser = cover.get("teaser")
    if not isinstance(teaser, dict):
        return
    crop = str(teaser.pop("crop", "") or "").strip().lower().replace("-", "_")
    panels = TEASER_CROPS.get(crop)
    if panels:
        teaser["panels"] = [list(p) for p in panels]
        return
    if crop not in ("", "none", "no", "whole", "full"):
        return
    # 兜底：LLM 判断为 none，但图本身是超宽多 panel 对比图
    name = Path(str(teaser.get("file") or "")).name
    fig = next((f for f in (figures or []) if Path(str(f.get("file") or "")).name == name), None)
    if not fig or not fig.get("width") or not fig.get("height"):
        return
    ratio = float(fig["width"]) / max(1.0, float(fig["height"]))
    cap = str(fig.get("caption") or "").lower()
    if ratio > 3.0 and any(k in cap for k in (
        "comparison", "qualitative", "example", "panel", "left", "right", " vs ", "对比", "样例", "多图",
    )):
        teaser["panels"] = [list(p) for p in TEASER_CROPS["left_right"]]


def _compact_cover_title(cover: dict[str, Any]) -> None:
    """封面标题如果被 2 行限制截成只剩方法名，用方法名 + chips 兜底。"""
    title = str(cover.get("title") or "").strip()
    if not title:
        return
    _size, lines = cards_deck.fit_title(title, "display", max_lines=2)
    shown = "".join(lines).strip()
    raw_flat = re.sub(r"\s+", "", title)
    shown_flat = re.sub(r"\s+", "", shown)
    raw_suffix = re.split(r"[：:]", title, maxsplit=1)[-1]
    shown_suffix = re.split(r"[：:]", shown, maxsplit=1)[-1]
    missing_zh = bool(re.search(r"[\u4e00-\u9fff]", raw_suffix)) and not bool(
        re.search(r"[\u4e00-\u9fff]", shown_suffix)
    )
    truncated = shown_flat != raw_flat and raw_flat.startswith(shown_flat)
    if not truncated and not missing_zh and len(shown_flat) >= max(8, int(len(raw_flat) * 0.55)):
        return
    method = re.split(r"[：:]", title, maxsplit=1)[0].strip()
    chips = [str(c).strip() for c in (cover.get("chips") or []) if str(c).strip()]

    def _has_chinese_suffix(cand: str) -> bool:
        _s, _l = cards_deck.fit_title(cand, "display", max_lines=2)
        shown = "".join(_l)
        if "：" not in shown and ":" not in shown:
            return False
        suffix = re.split(r"[：:]", shown, maxsplit=1)[-1]
        return bool(re.search(r"[\u4e00-\u9fff]", suffix))

    best = shown
    for chip in chips[:3]:
        candidates = [f"{method}：{chip}"]
        if len(chip) > 5:
            candidates.append(f"{method}：{chip[:5]}")
        for cand in candidates:
            if _has_chinese_suffix(cand) and len(cand) > len(best):
                best = cand
                break
    if best and best != shown:
        cover["title"] = best


def _ensure_safe_teaser(cover: dict[str, Any], figures: list[dict[str, Any]]) -> None:
    """封面 teaser 不能是整页截图；命中就换一张正常 Figure。"""
    teaser = cover.get("teaser")
    if not isinstance(teaser, dict):
        return
    name = Path(str(teaser.get("file") or "")).name
    chosen = next((f for f in figures if Path(str(f.get("file") or "")).name == name), None)
    if not chosen:
        return
    bad = chosen.get("page_like") or chosen.get("kind") == "table" or name.startswith("table-")
    if not bad:
        return
    alt = next(
        (f for f in demo_figure_order(figures)
         if not f.get("page_like") and f.get("kind") == "fig" and f.get("width") and f.get("height")),
        None,
    )
    if alt:
        cover["teaser"] = {"file": alt["file"], "caption": (alt.get("caption") or "")[:120]}


def _numbers(text: str) -> list[str]:
    return NUM_RE.findall(text or "")


def _spec_text(spec: dict[str, Any]) -> str:
    """把 spec 里所有会渲染成文字的部分拼起来，用于数字回溯。"""
    parts: list[str] = []
    for key in ("title", "subtitle", "kicker", "venue", "affiliation", "footer"):
        parts.append(str(spec.get(key) or ""))
    parts.extend(str(x) for x in (spec.get("authors") or []))
    parts.extend(str(x) for x in (spec.get("chips") or []))
    teaser = spec.get("teaser") or {}
    parts.append(str(teaser.get("caption") or ""))
    # figureNotes 也会印在图卡页上，里面的数字同样要能回溯
    parts.extend(str(v) for v in (spec.get("figureNotes") or {}).values())
    for col in spec.get("columns") or []:
        for b in col:
            parts.append(str(b.get("title") or ""))
            parts.append(str(b.get("caption") or ""))
            parts.append(str(b.get("figureCaption") or ""))
            parts.append(str(b.get("text") or ""))
            parts.extend(str(x) for x in (b.get("items") or []))
            parts.extend(str(x) for x in (b.get("items_tall") or []))
    return "\n".join(parts)


def attach_titleblock(cover: Optional[dict[str, Any]], intake_dir: Path) -> dict[str, Any]:
    """封面附加「标题/作者/单位」截图（intake 阶段裁好的 titleblock.png，存在才嵌）。"""
    out = dict(cover or {})
    if (Path(intake_dir) / "images" / TITLEBLOCK_NAME).is_file():
        out["titleBlock"] = {"file": TITLEBLOCK_NAME}
    return out


def _available_figures(intake_dir: Path) -> list[dict[str, Any]]:
    """列 intake 里真实存在的图（figures.json 是解析产物，以磁盘为准）。"""
    out: list[dict[str, Any]] = []
    idx_path = intake_dir / "figures.json"
    meta: dict[str, dict] = {}
    if idx_path.is_file():
        try:
            data = json.loads(idx_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            data = []
        # figures.json 是 list（app/modules/intake.py 写的是 [f.as_dict(), ...]）；
        # 兼容 dict 形态的旧产物，免得换个版本就崩。
        items = data if isinstance(data, list) else (data.get("figures") or data.get("items") or [])
        for f in items:
            if isinstance(f, dict) and f.get("file"):
                meta[Path(f["file"]).name] = f
    img_dir = intake_dir / "images"
    if img_dir.is_dir():
        # 不能只认 png：知乎等源抓下来的原图是 jpg（webp 也一并收）。
        files = sorted({p for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp") for p in img_dir.glob(ext)})
        for p in files:
            # titleblock.png 是首图专用的「标题/作者/单位」截图，不是论文原图，别让模型把它当配图。
            if p.name == TITLEBLOCK_NAME:
                continue
            m = meta.get(p.name, {})
            if m.get("page_like"):
                # 整页截图（如 Recurloop fig-1）：不给模型选，避免上封面或图卡
                continue
            out.append({
                "file": p.name,
                "caption": (m.get("caption") or "")[:120],
                "kind": m.get("kind") or m.get("type") or "",
                # 同尺寸（px）也带下去：模型要靠它判断「这是不是一张竖版效果样例图」
                "width": int(m.get("width") or 0),
                "height": int(m.get("height") or 0),
                "page_like": bool(m.get("page_like")),
            })
    return out


#: 「这是一张生成效果图」的线索词（中英都认）。首图要的是「一眼看到模型画出来什么」，
#: 而不是「系统怎么搭的」。2026-10-28 用户打回：MOSS-Image 的首图被选成了架构图。
DEMO_HINT_RE = re.compile(
    r"(样例|示例|生成结果|效果|定性|可视化|对比图|输出示例|生成样例|案例)"
    r"|(qualitative|example|sample|case stud|comparison of (?:outputs|results)"
    r"|generated (?:images?|results?|outputs?)|teaser|visualization)",
    re.I,
)
#: 「这是架构/流程图」的线索词 —— 首图最不想要它（读者第一眼看不懂）。
DIAGRAM_HINT_RE = re.compile(
    r"(架构|框架图|流程图|管线|总览|系统概览|pipeline|architecture|overview|framework|schematic)",
    re.I,
)


def demo_figure_order(figures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """给封面选图排个序：生成效果/样例图在前，架构流程图在后。

    只改**顺序**不删图：模型仍然自由选，但清单里效果图排前面，选中的概率从「碰运气」
    变成「默认」。判断依据只有图注与长宽比，不额外调用模型。
    """
    def score(f: dict[str, Any]) -> tuple[int, int]:
        cap = str(f.get("caption") or "")
        demo = 1 if DEMO_HINT_RE.search(cap) else 0
        diag = 1 if DIAGRAM_HINT_RE.search(cap) else 0
        w, h = int(f.get("width") or 0), int(f.get("height") or 0)
        tall = 1 if (w and h and h / w >= 0.9) else 0      # 竖版/方版更像一栏效果样例
        return (demo - diag, tall)

    return sorted(figures, key=lambda f: (-score(f)[0], -score(f)[1], str(f.get("file") or "")))


def _digest_of(ctx) -> dict[str, Any]:
    """digest 是 understand 阶段的产物，poster 从 run 目录读（唯一事实源，不重新理解）。"""
    p = ctx.work.parent / "understand" / "digest.json"
    if not p.is_file():
        raise RuntimeError("找不到 understand/digest.json —— poster 只认既有事实源，不自己重新理解论文")
    return json.loads(p.read_text(encoding="utf-8"))


def _sanitize(data: dict[str, Any], figures: list[dict[str, Any]], haystack: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """把模型给的 spec 收敛成「引用都真实存在 + 数字都能回溯」的版本。

    纯函数：不改调用方传进来的对象（只对顶层 dict() 浅拷贝时，栏目/块仍是调用方的对象，
    被丢掉的 items 会就地删掉原 dict —— 2026-09-19 修，与 _trim_spec 的语义对齐）。
    """
    data = copy.deepcopy(data)
    names = {f["file"] for f in figures}
    dropped: list[str] = []
    bad_numbers: list[str] = []
    flat = re.sub(r"[\s,，]", "", haystack)

    def num_ok(text: str) -> bool:
        bad = [n for n in _numbers(text) if n not in flat]
        if bad:
            bad_numbers.extend(bad[:2])
            return False
        return True

    spec = dict(data or {})
    spec["title"] = str(spec.get("title") or "").strip()
    if not spec["title"]:
        raise ValueError("spec 缺 title")
    spec["columns"] = spec.get("columns") or []

    teaser = spec.get("teaser")
    if isinstance(teaser, dict):
        if Path(str(teaser.get("file") or "")).name not in names:
            dropped.append(f"teaser 引用了不存在的图：{teaser.get('file')}")
            spec.pop("teaser")
        elif not num_ok(str(teaser.get("caption") or "")):
            dropped.append("teaser 图注含无法回溯的数字，已去掉图注")
            teaser.pop("caption", None)

    cols: list[list[dict[str, Any]]] = []
    for col in spec["columns"]:
        keep: list[dict[str, Any]] = []
        for b in col or []:
            if not isinstance(b, dict):
                continue
            if b.get("kind") == "figure":
                if Path(str(b.get("file") or "")).name not in names:
                    dropped.append(f"块引用了不存在的图：{b.get('file')}")
                    continue
                b["file"] = Path(str(b["file"])).name
                if not num_ok(f"{b.get('number') or ''} {b.get('caption') or ''}"):
                    dropped.append("图注含无法回溯的数字，已去掉图注")
                    b.pop("caption", None)
            else:
                for key in ("items", "items_tall"):
                    if b.get(key):
                        kept = [str(x) for x in b[key] if num_ok(str(x))]
                        if len(kept) != len(b[key]):
                            dropped.append("有条目含无法回溯的数字，已丢掉该条目")
                        b[key] = kept
                if b.get("text") and not num_ok(str(b["text"])):
                    dropped.append("段落含无法回溯的数字，已丢掉该段")
                    b.pop("text", None)
                if not (b.get("items") or b.get("text")):
                    dropped.append(f"块「{b.get('title')}」被清空，已移除")
                    continue
            keep.append(b)
        if keep:
            cols.append(keep)
    spec["columns"] = cols
    if not cols:
        raise ValueError("所有栏目都被清空了（多半是图片引用全部不存在）")

    # figureNotes：每张图一句中文说明。丢掉指向不存在图片的键，以及含无法回溯数字的说明 ——
    # 它会印在图卡页上，数字同样要能回溯。
    notes_in = spec.get("figureNotes")
    if isinstance(notes_in, dict):
        notes: dict[str, str] = {}
        for k, v in notes_in.items():
            name = Path(str(k or "")).name
            text = str(v or "").strip()
            if not text:
                continue
            if name not in names:
                dropped.append(f"figureNotes 指向了不存在的图：{k}")
                continue
            if not num_ok(text):
                dropped.append(f"{name} 的中文说明含无法回溯的数字，已丢掉")
                continue
            notes[name] = text
        spec["figureNotes"] = notes

    stats = {"dropped": dropped, "bad_numbers": sorted(set(bad_numbers))}
    return spec, stats


async def _write_spec(ctx, digest: dict[str, Any], figures: list[dict[str, Any]], content: str) -> tuple[dict, dict, dict]:
    """让模型写 spec 与封面 spec；校验不过就带着错误再要一次。"""
    # 清单按「效果图 → 架构图」排：模型在长清单里更愿意选靠前的（见 demo_figure_order 的说明）。
    fig_lines = "\n".join(
        f"- {f['file']}" + (f"（{f['kind']}）" if f["kind"] else "")
        + (f" {int(f['width'])}×{int(f['height'])}" if f.get("width") and f.get("height") else "")
        + (f" 原图注：{f['caption']}" if f["caption"] else "")
        for f in demo_figure_order(figures)
    ) or "（这篇论文没有可用原图，请全部用文字块，不要引用图）"
    authors = digest.get("authors") or []
    user = SPEC_USER.format(
        title=digest.get("title") or ctx.run.title,
        venue=digest.get("venue") or "",
        year=digest.get("year") or "",
        authors="、".join(authors[:6]) if isinstance(authors, list) else str(authors),
        digest=json.dumps(digest, ensure_ascii=False, indent=1)[:14000],
        figures=fig_lines,
        content=(content or "")[:60000],
    ) + prompts_mod.brief_block(
        (getattr(getattr(ctx.run, "config", None), "brief", "") or "").strip(),
        stage="海报/信息图：篇幅、侧重与语气（不影响版面规则）",
    )
    haystack = json.dumps(digest, ensure_ascii=False) + "\n" + (content or "")

    last_err = ""
    for attempt in (1, 2):
        ask = user if attempt == 1 else user + f"\n\n上一次的输出有问题：{last_err}\n请修正后重新输出完整 JSON。"
        # LLM 调用也放进 try：模型偶发吐坏 JSON（LLM_BAD_JSON）时，旧实现直接掀掉整个 poster
        # 阶段，连「带上错误再要一次」的机会都没有（2026-10-07 实测 HuatuoGPT-3）。
        try:
            # 8000 不够：deepseek-v4.1-flash 是 reasoning 模型，写这份「spec + cover」JSON 前
            # 光思维链就 ~8k token，留给正文的预算被挤空 —— 输出要么为空，要么在 JSON 中间被
            # 截断成非法 JSON（2026-10-02 实测，两篇论文都卡在这里）。
            raw = await ctx.llm.chat_json(SPEC_SYSTEM, ask, max_tokens=16000)
            spec_src = raw.get("spec") if isinstance(raw.get("spec"), dict) else raw
            cover_src = raw.get("cover") if isinstance(raw.get("cover"), dict) else {}
            spec, stats = _sanitize(spec_src, figures, haystack)
            cover = dict(cover_src or {})
            if cover:
                cover["layout"] = "cover"
                cover.setdefault("title", spec.get("title", "")[:40])
                cover.setdefault("chips", (spec.get("chips") or [])[:4])
                t = cover.get("teaser")
                if isinstance(t, dict) and Path(str(t.get("file") or "")).name not in {f["file"] for f in figures}:
                    cover.pop("teaser", None)
                cover.setdefault("footer", spec.get("footer") or "")
                _compact_cover_title(cover)
                _ensure_safe_teaser(cover, figures)
                _apply_teaser_crop(cover, figures)
            return spec, cover, stats
        except Exception as e:  # 校验失败：带上原因重来一次
            last_err = f"{type(e).__name__}: {e}"
            ctx.log("warn", f"spec 第 {attempt} 次校验未过：{last_err}")
    raise RuntimeError(f"两次都没能生成可用的 spec：{last_err}")


def _trim_spec(spec: dict[str, Any], drop_n: int) -> dict[str, Any]:
    """砍掉 N 个「最次要」的块：从最后一栏往前，先丢纯文字块，图块留到最后。

    这是 docs/07 那条结论的机械化：窄画布上**必须减内容**，不是把字缩到看不清。
    """
    out = json.loads(json.dumps(spec))
    for _ in range(max(0, drop_n)):
        best: Optional[tuple[int, int, bool]] = None  # (栏序号, 块序号, 是图块) —— 越小越先丢
        for ci, col in enumerate(out.get("columns") or []):
            for bi, b in enumerate(col or []):
                key = (ci, bi, b.get("kind") == "figure")
                if best is None or key > best:
                    best = key
        if best is None:
            break
        ci, bi, _ = best
        if len(out["columns"][ci]) <= 1 and len(out["columns"]) == 1:
            break  # 最后一栏的最后一个块，再丢就空了
        out["columns"][ci].pop(bi)
        out["columns"] = [c for c in out["columns"] if c]
    return out


async def _render_with_budget(
    ctx, spec_path: Path, out_dir: Path, preset: str, out_name: str, figs_arg: str, note: str,
) -> dict[str, Any]:
    """按渠道渲染；装不下就按优先级减块重试（最多 3 次），并把「砍了什么」如实记进日志。"""
    spec = json.loads(Path(spec_path).read_text(encoding="utf-8"))
    last: dict[str, Any] = {}
    for drop in (0, 1, 2, 3):
        use = spec if drop == 0 else _trim_spec(spec, drop)
        path = spec_path if drop == 0 else (out_dir / f"poster.spec.{preset}.trim{drop}.json")
        if drop:
            path.write_text(json.dumps(use, ensure_ascii=False, indent=1), encoding="utf-8")
        rep = await asyncio.to_thread(
            renderer.make_poster, path, out_dir, preset=preset, out_name=out_name, figures_dir=figs_arg, fit=True,
        )
        rep["dropped_blocks"] = drop
        last = rep
        if rep.get("ok"):
            if drop:
                ctx.log("warn", f"{note} 装不下，砍掉 {drop} 个次要块后通过（版面已存 poster.spec.{preset}.trim{drop}.json）")
            return rep
        blocks = sum(len(c) for c in (use.get("columns") or []))
        if blocks <= 2 and not use.get("layout") == "cover":
            break  # 再减就没内容了，如实失败
    return last


DECK_KIND_CN = {"cover": "封面", "panel": "要点", "figure": "证据", "closing": "判断"}


def deck_artifact_rel(frame: dict[str, Any], out_dir: Path) -> str:
    """组图 PNG 相对 poster/ 的登记路径。

    2026-09-19 修的真 bug：这里原来硬写 `f"cards/{id}.png"`，而渲染器（`ops/shot/render_social_deck.mjs`）
    落的是 `cards/output/*.png` —— 于是 7 张组图在阶段里全部登记成「缺失」（真跑 run_77d2410986e6 实测：
    渲染 JSON 说 ok、7 张文件都在磁盘上，阶段产物却一个都点不开）。

    优先用渲染器自己报的绝对路径反推（它是唯一事实源），取不到才退到技能约定的 output/ 子目录。
    """
    path = str(frame.get("path") or "").strip()
    if path:
        try:
            return Path(path).resolve().relative_to(Path(out_dir).resolve()).as_posix()
        except (ValueError, OSError):
            pass
    return f"cards/output/{frame.get('id', '')}.png"


def deck_deliverable_rel(rel: str, out_dir: Path) -> str:
    """组图登记/投递用哪一份：有 JPEG 侧车就用 JPEG。

    PNG 是按 1080×1440 渲染出来的母版（可编辑、体积大），JPEG 侧车（q88、不抽色）才是
    真正要上传的那份 —— 同一张图 PNG ~900KB vs JPEG ~300KB，平台还会再压一遍。
    """
    p = Path(str(rel))
    if p.suffix.lower() == ".png":
        cand = p.with_suffix(".jpg")
        if (Path(out_dir) / cand).is_file():
            return cand.as_posix()
    return p.as_posix()


async def _run_deck(ctx, spec: dict[str, Any], cover: Optional[dict[str, Any]], digest: dict[str, Any],
                    figs_arg: str, out_dir: Path) -> None:
    """小红书组图：把同一份（已核过数字的）spec 用 guizang 技能重排成 3:4 组图。

    fail-closed 的三条边界：① 开关 off / 技能没装 → 记一条 run 状态、**不报 fail**（渠道画布照常交付）；
    ② 装配或渲染异常 → 记 fail，但不动已经渲染好的画布；③ 自检有 FAIL → 先减内容重排（最多 2 次），
    仍不过才如实记 fail —— 并把「砍了什么」写进日志。
    """
    mode = str(getattr(ctx.settings, "poster_deck", "auto") or "auto")
    if not cards_deck.enabled(mode):
        why = ("已关闭（PAPERCAST_POSTER_DECK=off）" if mode.lower() in ("off", "0", "false", "no")
               else "技能未安装（跑 ./ops/install_skills.sh 装 guizang-social-card-skill）")
        ctx.log("info", f"小红书组图跳过：{why}")
        ctx.check("小红书组图（guizang 技能）", "run", f"跳过：{why}")
        return

    deck_dir = out_dir / "cards"
    figures_dir = figs_arg.split(os.pathsep)[0]
    note = f"{spec.get('venue') or ''} · {spec.get('title') or ''}".strip(" ·")
    # 非论文源（知乎/长文）组图页脚不要写「论文速读」。
    is_article = getattr(getattr(getattr(ctx, "run", None), "source", None), "kind", "") in ("zhihu", "url")
    brand = "PaperCast 文章速读" if is_article else "PaperCast 论文速读"
    ctx.log("info", f"用 guizang 技能重排小红书组图（技能：{cards_deck.skill_dir()}）…")

    last: dict[str, Any] = {}
    # 减内容重排阶梯。**先减每页条目数，不减页数** —— 每页 4→3→2 条是「少说点」，
    # 砍页数是「少讲一半」。2026-09-26 实测 run_f308d04cf07a：原来是 (4,·)→(3,·)→(3,只留 3 页)，
    # 一步就把 9 页砍成 3 页 —— 图全没了，剩下封面 + 两页要点，比坏图更糟。
    for attempt, (max_items, keep) in enumerate(((4, None), (3, None), (2, None))):
        try:
            built = await asyncio.to_thread(
                cards_deck.build, spec, cover, digest, figures_dir, deck_dir,
                max_items=max_items, keep_pages=keep, note=note, brand=brand,
            )
            rep = await asyncio.to_thread(cards_deck.render, deck_dir, scale=1)
            chk = await asyncio.to_thread(cards_deck.validate, deck_dir)
        except Exception as e:
            ctx.log("warn", f"小红书组图失败：{type(e).__name__}: {str(e)[:160]}")
            ctx.check("小红书组图（guizang 技能）", "fail", f"{type(e).__name__}: {str(e)[:140]}")
            return
        last = {"built": built, "render": rep, "check": chk, "attempt": attempt,
                "max_items": max_items, "keep": keep}
        if chk.get("fails", 0) == 0 and rep.get("ok"):
            break
        bad = [d for d in chk.get("details") or [] if d["level"] == "FAIL"][:2]
        if attempt < 2:
            ctx.log("warn", f"组图自检不过（{chk.get('fails')} fail），减内容重排：{bad}")

    built, rep, chk = last["built"], last["render"], last["check"]
    if last["attempt"]:
        ctx.log("warn", f"组图第 {last['attempt'] + 1} 次尝试才通过（每页要点 {last['max_items']} 条"
                        + (f"、只留前 {last['keep']} 页" if last["keep"] else "") + "）")

    frames = rep.get("frames") or []
    plan = built.get("plan") or []
    missing: list[str] = []
    for i, fr in enumerate(frames):
        kind = (plan[i] or {}).get("kind") if i < len(plan) else ""
        label = f"小红书组图 {i + 1}/{len(frames)}" + (f" · {DECK_KIND_CN.get(kind, '')}" if kind else "")
        rel = deck_deliverable_rel(deck_artifact_rel(fr, out_dir), out_dir)
        if not (out_dir / rel).is_file():
            missing.append(rel)
        # 尺寸取渲染器报的实际像素（scale=1 时就是 1080×1440，别再手写 ×2）
        ctx.artifact("image", label, rel, preview=True,
                     meta={"width": int(fr.get("w", 0)), "height": int(fr.get("h", 0)),
                           "bytes": int(fr.get("jpegBytes") or fr.get("bytes") or 0),
                           "preset": "guizang-deck", "platform": "xhs", "theme": built.get("theme")})
    ctx.artifact("html", "组图预览（技能模板渲染的 index.html）", "cards/index.html", preview=True)

    warns, fails = chk.get("warns", 0), chk.get("fails", 0)
    detail = f"{len(frames)} 张 · 技能自检 {chk.get('sections', 0)} 张里 {chk.get('clean', 0)} 张 clean · {fails} fail · {warns} warn"
    if fails or warns:
        first = (chk.get("details") or [{}])[0]
        detail += f" · 首条：{first.get('rule', '')} {first.get('text', '')[:80]}"
    detail += f" · 主题 {built.get('theme')}"
    if missing:
        # 渲染器说 ok、登记的路径却找不到文件 —— 这条以前会被判 pass（真跑踩到过），现在如实报 fail
        detail += f" · {len(missing)} 张登记后找不到文件：{missing[:2]}"
    ctx.check("小红书组图（guizang 技能）", "pass" if (fails == 0 and rep.get("ok") and frames and not missing) else "fail",
              detail if frames else "没有渲染出任何组图")


async def run_poster(ctx) -> None:
    """poster 阶段：digest → spec → 按渠道渲染多张画布。"""
    intake = ctx.shared.get("intake") or {}
    content = intake.get("markdown") or ""
    intake_dir = Path(intake.get("work") or (ctx.work.parent / "intake"))

    ctx.log("info", "读取事实源 digest.json（不重新理解论文）…")
    digest = _digest_of(ctx)
    figures = _available_figures(intake_dir)
    ctx.log("info", f"可用原图 {len(figures)} 张；调用 LLM 写版面描述…")

    spec, cover, stats = await _write_spec(ctx, digest, figures, content)
    if stats["dropped"]:
        ctx.log("warn", f"收敛 spec：丢弃 {len(stats['dropped'])} 处（{stats['dropped'][:2]}）")

    # 首图出处截图：intake 阶段裁好的 titleblock.png（存在才嵌，不依赖模型）。
    if (intake_dir / "images" / TITLEBLOCK_NAME).is_file():
        cover = attach_titleblock(cover, intake_dir)
        ctx.log("info", "首图将嵌入标题/作者/单位截图")

    out_dir = ctx.work
    src_spec = out_dir / "poster.spec.json"
    src_spec.write_text(json.dumps(spec, ensure_ascii=False, indent=1), encoding="utf-8")
    specs = {"spec": src_spec}
    if cover:
        p = out_dir / "poster.spec.cover.json"
        p.write_text(json.dumps(cover, ensure_ascii=False, indent=1), encoding="utf-8")
        specs["cover"] = p

    # 图可能分散在两处：论文原图在 intake/images；AI 生成的 hero 在 poster/（千问出图，可选）
    figs_arg = os.pathsep.join([str(intake_dir / "images"), str(out_dir)])

    # 只渲染发布目标要用的画布（2026-09-23）：默认只发小红书 → 不再渲染知乎 / B 站封面 / 会议海报。
    # 想看某个平台的画布，就把它加进 publish.targets。
    enabled = enabled_platforms(ctx.run.config)
    wanted = [p for p in PRESETS_RENDER if PRESET_PLATFORM.get(p[0], "generic") in enabled]

    # 组图能覆盖的小红书旧画布不渲（2026-09-26，默认 PAPERCAST_LEGACY_CANVAS=auto）。
    # 依据：publish._deck_images 只认 poster/cards/xhs-*.jpg —— 旧画布**从不参与投递**，
    # 只是登记成产物给人看；而它比组图贵一个数量级（每张画布二分字号 ≤8 轮 × drop 0..3 重试，
    # 每轮一次全新 chromium）。要留着看就 PAPERCAST_LEGACY_CANVAS=on。
    deck_on = cards_deck.enabled(getattr(ctx.settings, "poster_deck", "auto"))
    legacy_mode = str(getattr(ctx.settings, "legacy_canvas", "auto") or "auto").lower()
    dropped: list[str] = []
    if legacy_mode == "off":
        dropped = [n for _p, _o, _w, n in wanted]
        wanted = []
    elif legacy_mode != "on" and deck_on and "xhs" in enabled:
        dropped = [n for p, _o, _w, n in wanted if PRESET_PLATFORM.get(p) == "xhs"]
        wanted = [p for p in wanted if PRESET_PLATFORM.get(p[0]) != "xhs"]
    if dropped:
        ctx.log("info", f"跳过旧版单张画布（{len(dropped)} 张，小红书组图已覆盖投递）："
                        f"{'、'.join(dropped)}｜要渲染就 PAPERCAST_LEGACY_CANVAS=on")
    ctx.log("info", f"按发布目标渲染画布：{('、'.join(n for _, _, _, n in wanted)) or '无'}")

    reports: list[dict[str, Any]] = []
    preview_html: Optional[str] = None
    for preset, out_name, which, note in wanted:
        if which not in specs:
            continue
        ctx.log("info", f"渲染 {note}（preset={preset}）…")
        try:
            rep = await _render_with_budget(ctx, specs[which], out_dir, preset, out_name, figs_arg, note)
        except Exception as e:
            ctx.log("warn", f"{note} 渲染失败：{type(e).__name__}: {str(e)[:160]}")
            ctx.check(f"画布 · {note}", "fail", f"{type(e).__name__}: {str(e)[:140]}")
            continue
        rep["note"] = note
        rep["preset_out_name"] = out_name
        reports.append(rep)
        state = "pass" if rep.get("ok") else "fail"
        detail = (
            f"{rep.get('px') or (rep.get('width'), rep.get('height'))} · 正文 {rep.get('body_px', 0):.1f}px · "
            f"scale {rep.get('scale')} · 溢出 {len(rep.get('overflow') or [])} 处"
        )
        if rep.get("dropped_blocks"):
            detail += f" · 已按优先级砍掉 {rep['dropped_blocks']} 个次要块"
        ctx.check(f"画布 · {note}", state, detail if rep.get("ok") else detail + f" —— {rep.get('reason', '存在溢出')}")
        ctx.artifact(
            "image", f"{note}", f"{out_name}.png", preview=True,
            meta={
                "width": rep.get("width"), "height": rep.get("height"),
                "preset": preset, "platform": PRESET_PLATFORM.get(preset, "generic"),
            },
        )
        if preview_html is None:      # 第一张画布（小红书首图）的 HTML 给查看器当预览
            preview_html = out_name
        ctx.progress(min(0.95, 0.15 + 0.8 * len(reports) / max(1, len(wanted))))

    # 组图（可选）：同一份 spec 再用 guizang 技能重排成小红书 3:4 组图。
    # 只有小红书在发布目标里才跑 —— 它是小红书的实际帖子图，别的平台用不上。
    if "xhs" in enabled:
        await _run_deck(ctx, spec, cover, digest, figs_arg, out_dir)
    else:
        ctx.log("info", "小红书不在发布目标里，跳过 guizang 组图")

    # 查看器（PosterViewer）按 kind==='html' 找预览；以前只登记 PNG，于是界面上永远是「尚未产出」。
    if preview_html:
        ctx.artifact("html", "首图预览（可读可改的 HTML 原文）", f"{preview_html}.html", preview=True)
    ctx.artifact("json", "版面描述 poster.spec.json（可复现、可换后端重排）", "poster.spec.json", preview=False)
    if cover:
        ctx.artifact("json", "封面版面描述", "poster.spec.cover.json", preview=False)

    ok_reports = [r for r in reports if r.get("ok")]
    broken = sorted({b for r in reports for b in (r.get("broken_images") or [])})
    ctx.check("几何闸门", "pass" if reports and len(ok_reports) == len(reports) else ("run" if not reports else "fail"),
              f"{len(ok_reports)}/{len(reports)} 张画布无溢出" if reports else
              (f"按配置跳过旧版画布（{legacy_mode}），小红书由组图交付" if dropped else "没有成功渲染的画布"))
    ctx.check("图片引用", "pass" if not broken else "fail",
              "全部引用图都渲染成功" if not broken else f"有 {len(broken)} 张图没渲染出来：{broken[:3]}")
    ctx.check("数字可回溯", "pass" if not stats["bad_numbers"] else "run",
              "spec 里的数字都能在 digest/原文找到" if not stats["bad_numbers"]
              else f"已丢弃含无法回溯数字的内容 {stats['bad_numbers'][:4]}")
    # 「一张都没渲」只有在该渲的时候才是故障：auto 模式下组图接管小红书是**主动跳过**，
    # 那时组图自己会 fail-closed 记一条（见 _run_deck），不该在这里把整个阶段掀了。
    if not reports and not dropped:
        raise RuntimeError("poster 一张画布都没渲染出来，检查 ops/shot/render.mjs 与 chrome-headless-shell 是否可用")

    ctx.progress(1.0)
    ctx.log("ok", f"poster 完成：{len(reports)} 张画布 / 共 {len(figures)} 张原图可选")


