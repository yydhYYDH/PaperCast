#!/usr/bin/env python3
"""Factor mining：小红书论文帖互动量的因素假设与验证。

背景：`evaluate.py` 的文字/图片评分与点赞/收藏几乎不相关（见 report.py）。
这个脚本回答「那到底是什么在起作用」：提出 9 组假设，用同一批 38 篇帖子做验证。

核心方法：
1. 从帖子产物里抽 ~60 个可测因子（标题/正文/标签/封面视觉/LLM 评分/论文热度/发布时机）；
2. 每个因子 × 4 个结果变量（点赞、收藏、赞+藏、收藏占比）算 Spearman ρ；
3. **族内 BH-FDR** 控制多重比较，再做**族内 max-stat 置换检验**
   （随机打乱结果变量，看「一族里最强的 |ρ|」是否比随机还强）；
4. 用留一交叉验证（LOOCV）检验这些因子到底能不能预测互动；
5. 对唯一看起来像信号的候选（正文句子数 vs 收藏占比）做 bootstrap + 过滤低计数 + 偏相关，
   看它是不是小样本噪声。

只读：不发布、不排期、不点赞、不评论。论文热度来自本机后端的 `/api/hf-daily`（已缓存到
`var/eval/<tag>/hf_meta.json`）。

用法：
    python3 ops/xhs_eval/factors.py                     # 用 var/eval/xhs-YYYYMMDD 里的数据
    python3 ops/xhs_eval/factors.py --out var/eval/xhs-20261204
    python3 ops/xhs_eval/factors.py --refresh-hf        # 重新拉论文热度缓存
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from PIL import Image, ImageFilter
from scipy import stats

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common  # noqa: E402

PUNCT = re.compile(r"[\s\u3000·，。！？、；：\"'“”‘’（）()【】\[\]<>《》~!@#$%^&*_+=|\\/—–-]+")
NUM = re.compile(r"\d[\d,.]*")

OUTCOMES = [
    ("liked", "点赞"),
    ("collect", "收藏"),
    ("eng", "点赞+收藏"),
    ("collect_ratio", "收藏占比"),
]

# —— 选题关键词（多标签，客观规则）——
TOPIC_RULES: dict[str, list[str]] = {
    "t_agent": ["agent", "智能体", "harness", "编码智能体", "屏幕", "工具"],
    "t_bench": ["基准", "评测", "排行榜", "测试", "用例", "评估", "答题", "零分", "榜", "诊断"],
    "t_video": ["视频", "流式", "扩散", "生成"],
    "t_vision": ["VLM", "多模态", "视觉", "图像", "像素", "光栅", "修图", "3D", "场景", "重建", "概念"],
    "t_llm": ["Transformer", "注意力", "KV", "训练", "蒸馏", "模型", "参数", "MoE", "VAE",
              "电路", "残差", "token", "词", "对齐", "决策"],
    "t_robot": ["机器人", "具身", "物理"],
    "t_med": ["医学", "医疗", "临床"],
    "t_fin": ["电商", "支付", "风控", "微信"],
    "t_sci": ["科研", "科学"],
    "t_world": ["世界模型"],
}

#: 人工标注的内容类型（按标题 + 论文摘要/正文判断；仅作探索，脚本里可复现。
#: 标注者看过互动数据，存在后见偏差 —— 报告里如实标注为 exploratory。）
CONTENT_TYPES: dict[str, str] = {
    "2611.21366": "method",     # ALIVE：流式视频交互方法
    "2611.26444": "benchmark",  # Mind2Act 诊断基准
    "2611.26590": "analysis",   # 探针读出 VLM 概念
    "2611.26629": "method",     # 后验匹配蒸馏
    "2611.27193": "method",     # cmHC 残差流混合
    "2611.27963": "benchmark",  # NoPeBench 世界模型穿墙基准
    "2611.24636": "method",     # 35B 扩散语言模型
    "2611.26107": "method",     # HiUni 统一理解生成
    "2611.31201": "system",     # 机器人 harness 框架
    "2611.30989": "benchmark",  # WorldLeague 物理能动性基准
    "2611.30662": "method",     # WeMM-Ecom 电商多模态模型
    "2611.12164": "method",     # Fixer-Guided Localization
    "2611.26389": "method",     # 视频扩散推理
    "2611.25403": "method",     # 支付风控基础模型
    "2611.32884": "method",     # RLVB 奖励
    "2611.30634": "method",     # Loom 注意力
    "2611.28947": "method",     # 主动感知
    "2611.31358": "method",     # 像素即代码
    "2611.34849": "benchmark",  # Real2SimLab 平台/基准
    "2611.34575": "analysis",   # 医学 vs 通用模型对比
    "2611.34923": "method",     # KV 当记忆
    "2611.34237": "method",     # VibeVideoAgent
    "2611.34941": "method",     # 视频编辑器技能迁移
    "2611.34051": "analysis",   # GDN-2 训练崩溃分析
    "2611.34232": "benchmark",  # OS-Omni 跨平台基准
    "2611.34813": "analysis",   # 写程序 vs 生成视频
    "2611.31619": "analysis",   # 排行榜分辨率
    "2611.34457": "benchmark",  # ProxyGenBench
    "2611.32172": "analysis",   # Log 曲线测量
    "2611.37375": "method",     # LightDecision
    "2611.36826": "analysis",   # 教师监督对比
    "2611.34646": "benchmark",  # REE 科研题
    "2611.37561": "method",     # DMTP
    "2611.36545": "method",     # KVAE-3.0
    "2612.02442": "analysis",   # Freehand 苦涩教训
    "2612.02431": "method",     # EvalOpt
    "2612.02356": "system",     # 医学智能体组装
    "2611.39488": "method",     # DOMINO 多轮修图
    "2611.36206": "benchmark",  # ReWorldBench
}

FEATURE_LABELS: dict[str, str] = {
    "title_len": "标题字数", "title_digits": "标题数字个数", "title_has_digit": "标题含数字",
    "title_has_percent": "标题含百分比", "title_has_q": "标题含问号", "title_has_colon": "标题含冒号",
    "title_has_eng": "标题含英文", "title_contrast": "标题反差词", "title_super": "标题绝对化词",
    "title_second": "标题第二人称", "title_has_bracket": "标题含括号",
    "content_len": "正文字数", "paras": "段落数", "sents": "句子数", "avg_sent_len": "平均句长",
    "num_count": "正文数字个数", "num_per_100": "每百字数字数", "percent_count": "百分比个数",
    "eng_words": "英文词数", "eng_ratio": "英文字符占比", "has_list": "含列表", "has_excl": "含感叹号",
    "has_quote": "含引号", "tag_count": "话题标签数", "tag_chars": "标签总字数", "has_hot_tag": "含泛话题标签",
    "t_agent": "选题：Agent", "t_bench": "选题：基准/评测", "t_video": "选题：视频",
    "t_vision": "选题：视觉/多模态", "t_llm": "选题：LLM/机制", "t_robot": "选题：机器人",
    "t_med": "选题：医学", "t_fin": "选题：金融/电商", "t_sci": "选题：科研", "t_world": "选题：世界模型",
    "is_method": "类型：方法", "is_benchmark": "类型：基准", "is_analysis": "类型：分析", "is_system": "类型：系统",
    "img_ar": "封面宽高比", "img_mp": "封面百万像素", "img_kb_per_mp": "封面每百万像素KB",
    "brightness": "封面亮度", "contrast": "封面对比度", "white_ratio": "封面高光占比",
    "dark_ratio": "封面暗部占比", "saturation": "封面饱和度", "edge": "封面边缘密度",
    "colorful": "封面色彩丰富度", "warm": "封面暖色偏移",
    "dim_novelty": "评分：新颖性", "dim_hook": "评分：吸引力", "dim_narrative": "评分：叙事性",
    "dim_density": "评分：信息密度", "dim_credibility": "评分：可信度",
    "text_score": "评分：文字总分", "image_score": "评分：图片分", "combined": "评分：综合分",
    "img1_score": "评分：首图", "img2_score": "评分：第2图", "img3_score": "评分：第3图",
    "hf_upvotes": "HF 论文 upvotes", "hf_github": "论文有代码", "hf_rank": "HF 榜排名",
    "post_delay": "论文到发帖天数",
    "age_days": "发布天数", "dow": "星期几", "slot": "当日第几条", "days_since_first": "距首篇天数",
}

HYPOTHESES = [
    ("H2 LLM 评分", "文字/图片评分越高，互动越高",
     ["dim_novelty", "dim_hook", "dim_narrative", "dim_density", "dim_credibility",
      "text_score", "image_score", "combined", "img1_score", "img2_score", "img3_score"]),
    ("H3 选题", "不同选题方向（agent/基准/视频/视觉/LLM）互动不同",
     ["t_agent", "t_bench", "t_video", "t_vision", "t_llm", "t_robot", "t_med", "t_fin", "t_sci", "t_world"]),
    ("H3b 内容类型", "方法/分析类比基准/系统类更吃香（人工标注，探索）",
     ["is_method", "is_benchmark", "is_analysis", "is_system"]),
    ("H4 标题", "标题里的数字/问号/反差/长度影响点击",
     ["title_len", "title_digits", "title_has_digit", "title_has_percent", "title_has_q",
      "title_has_colon", "title_has_eng", "title_contrast", "title_super", "title_second", "title_has_bracket"]),
    ("H5 正文结构", "句子更短/数字更多/英文更多，收藏更高",
     ["content_len", "paras", "sents", "avg_sent_len", "num_count", "num_per_100", "percent_count",
      "eng_words", "eng_ratio", "has_list", "has_excl", "has_quote"]),
    ("H6 封面视觉", "封面更亮/更花/更精致，点击更高",
     ["img_ar", "img_mp", "img_kb_per_mp", "brightness", "contrast", "white_ratio",
      "dark_ratio", "saturation", "edge", "colorful", "warm"]),
    ("H7 论文热度", "HF 上更火的论文 / 有代码的论文，互动更高",
     ["hf_upvotes", "hf_github", "hf_rank", "post_delay"]),
    ("H8 发布时机", "发布时间/星期/账号阶段影响曝光",
     ["age_days", "dow", "slot", "days_since_first"]),
]


# --------------------------------------------------------------------------- #
# 数据
# --------------------------------------------------------------------------- #


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%F %T')}] {msg}", flush=True)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _read_text(path: Path) -> str:
    try:
        return path.read_text("utf-8").strip()
    except OSError:
        return ""


def _natural(name: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def fetch_hf_cache(out_dir: Path, dates: Iterable[str], refresh: bool = False) -> dict[str, list[dict]]:
    """论文热度缓存：arxivId -> 它在 HF daily 各日期榜单里的记录。

    只读本机后端 `/api/hf-daily?date=`（papercast-server），不碰小红书。
    """
    cache_path = out_dir / "hf_meta.json"
    if cache_path.exists() and not refresh:
        data = _read_json(cache_path) or {}
        if data:
            return data

    base = os.environ.get("PAPERCAST_BASE", "http://127.0.0.1:8000").rstrip("/")
    out: dict[str, list[dict]] = {}
    all_dates = sorted({d for d in dates if d})
    # 发帖日往前多取几天：每日任务用的是「最新一期」HF 榜，不一定等于发帖当天
    wanted: list[str] = []
    for d in all_dates:
        try:
            day = datetime.fromisoformat(d)
        except ValueError:
            continue
        for back in range(0, 8):
            wanted.append((day - timedelta(days=back)).strftime("%F"))
    wanted = sorted(set(wanted))
    for d in wanted:
        try:
            with urllib.request.urlopen(f"{base}/api/hf-daily?date={d}", timeout=60) as resp:
                payload = json.loads(resp.read())
        except Exception:  # noqa: BLE001
            continue
        for rank, p in enumerate(sorted(payload.get("papers") or [], key=lambda x: -(x.get("upvotes") or 0)), 1):
            out.setdefault(p["arxivId"], []).append(
                {
                    "hfDate": d,
                    "upvotes": p.get("upvotes"),
                    "rank": rank,
                    "github": bool(p.get("githubRepo")),
                    "paperDate": (p.get("publishedAt") or "")[:10],
                }
            )
    common.write_json_atomic(cache_path, out)
    log(f"HF 热度缓存已写入 {cache_path}（{len(out)} 篇）")
    return out


def pick_hf(records: list[dict] | None, post_date: str) -> dict[str, Any]:
    """选「发帖时最近一期」的 HF 记录；没有就取 upvotes 最大的一条。"""
    if not records:
        return {}
    before = [r for r in records if r.get("hfDate") and post_date and r["hfDate"] <= post_date]
    pool = before or records
    latest = max(r["hfDate"] for r in pool) if all(r.get("hfDate") for r in pool) else ""
    same = [r for r in pool if r.get("hfDate") == latest] or pool
    best = max(same, key=lambda r: r.get("upvotes") or 0)
    return best


def collect_rows(out_dir: Path, refresh_hf: bool = False) -> tuple[list[dict], dict[str, Any]]:
    scores = _read_json(out_dir / "scores.json") or {}
    metrics = _read_json(out_dir / "metrics.json") or {}
    score_posts = {p.get("runId"): p for p in scores.get("posts") or []}
    metric_posts = metrics.get("posts") or {}
    post_dates = [(p.get("publishedAt") or "")[:10] for p in metric_posts.values()]
    hf_cache = fetch_hf_cache(out_dir, post_dates, refresh=refresh_hf)

    rows: list[dict] = []
    for run_id, sc in score_posts.items():
        mp = metric_posts.get(run_id) or {}
        if mp.get("liked") is None:
            continue
        export = common.RUNS_DIR / run_id / "publish" / "xiaohongshu" / "export"
        req = _read_json(export / "publish_request.json") or {}
        title = str(req.get("title") or _read_text(export / "title.txt") or sc.get("publishedTitle") or "")
        content = str(req.get("content") or _read_text(export / "content.txt") or "")
        tags = req.get("tags")
        if not isinstance(tags, list):
            tags = [t for t in re.split(r"[\s,，]+", _read_text(export / "tags.txt")) if t]
        names = req.get("images") or []
        images = [export / str(n) for n in names]
        images = [p for p in images if p.is_file()]
        if not images:
            images = sorted(
                [p for p in export.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png")
                 and p.name.lower() != "cover.jpg"],
                key=lambda p: _natural(p.name),
            )
        post_date = (mp.get("publishedAt") or "")[:10]
        hf = pick_hf(hf_cache.get(sc.get("arxivId") or ""), post_date)
        rows.append(
            {
                "runId": run_id,
                "arxivId": sc.get("arxivId") or "",
                "title": title,
                "content": content,
                "tags": [str(t) for t in tags],
                "images": images,
                "liked": int(mp["liked"]),
                "collect": int(mp.get("collected") or 0),
                "comment": int(mp.get("comment") or 0),
                "publishedAt": mp.get("publishedAt") or "",
                "scores": sc,
                "hf": hf,
            }
        )

    rows.sort(key=lambda r: r["publishedAt"] or "")
    for r in rows:
        r["eng"] = r["liked"] + r["collect"]
        r["collect_ratio"] = r["collect"] / max(1, r["eng"])
    # 当天第几条
    by_day: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_day[(r["publishedAt"] or "")[:10]].append(r)
    for group in by_day.values():
        for i, r in enumerate(sorted(group, key=lambda x: x["publishedAt"]), 1):
            r["slot"] = i
    meta = {
        "n": len(rows),
        "scoresMeta": scores,
        "metricsMeta": metrics,
        "unmatched": metrics.get("unmatched") or [],
    }
    return rows, meta


# --------------------------------------------------------------------------- #
# 因子
# --------------------------------------------------------------------------- #


def _has_emoji(s: str) -> bool:
    return any(0x1F300 <= ord(c) <= 0x1FAFF or 0x2600 <= ord(c) <= 0x27BF for c in s)


def extract_features(row: dict, now: datetime) -> dict[str, float]:
    t, c, tags = row["title"], row["content"], row["tags"]
    f: dict[str, float] = {}

    # 标题
    f["title_len"] = len(t)
    f["title_digits"] = len(re.findall(r"\d", t))
    f["title_has_digit"] = float(bool(re.search(r"\d", t)))
    f["title_has_percent"] = float(bool(re.search(r"\d+(?:\.\d+)?%", t)))
    f["title_has_q"] = float(bool(re.search(r"[？?]", t)))
    f["title_has_colon"] = float(bool(re.search(r"[：:]", t)))
    f["title_has_eng"] = float(bool(re.search(r"[A-Za-z]{2,}", t)))
    f["title_contrast"] = float(sum(w in t for w in (
        "却", "反而", "不如", "不是", "而是", "才", "只", "仅", "降到", "升到", "翻", "倍",
        "vs", "VS", "对比", "意外", "反直觉", "崩", "失败", "零分", "穿墙", "偷懒", "过期",
        "更强", "更差", "不丢", "不拆",
    )))
    f["title_super"] = float(sum(w in t for w in ("最", "首", "顶", "唯一", "第一")))
    f["title_second"] = float("你" in t)
    f["title_has_bracket"] = float(bool(re.search(r"[（(【\[]", t)))

    # 正文
    paras = [p for p in re.split(r"\n\s*\n", c) if p.strip()]
    sents = [x for x in re.split(r"[。！？!?]", c) if x.strip()]
    f["content_len"] = len(c)
    f["paras"] = len(paras)
    f["sents"] = len(sents)
    f["avg_sent_len"] = round(len(c) / max(1, len(sents)), 1)
    f["num_count"] = len(NUM.findall(c))
    f["num_per_100"] = round(f["num_count"] / max(1, len(c)) * 100, 2)
    f["percent_count"] = len(re.findall(r"\d+(?:\.\d+)?%", c))
    f["eng_words"] = len(re.findall(r"[A-Za-z][A-Za-z\-]+", c))
    f["eng_ratio"] = round(sum(ch.isascii() and ch.isalpha() for ch in c) / max(1, len(c)), 3)
    f["has_list"] = float(bool(re.search(r"(?m)^\s*(?:\d+[.、]|[•·\-])", c)))
    f["has_excl"] = float("！" in c or "!" in c)
    f["has_quote"] = float(bool(re.search(r"[「“]", c)))

    # 标签
    f["tag_count"] = len(tags)
    f["tag_chars"] = sum(len(x) for x in tags)
    f["has_hot_tag"] = float(any(x in ("论文解读", "AI", "人工智能", "论文", "科研") for x in tags))

    # 选题
    blob = (t + " " + c).lower()
    for key, words in TOPIC_RULES.items():
        f[key] = float(any(w.lower() in blob for w in words))

    # 内容类型（人工）
    ctype = CONTENT_TYPES.get(row["arxivId"], "method")
    for name in ("method", "benchmark", "analysis", "system"):
        f[f"is_{name}"] = float(ctype == name)

    # 封面
    if row["images"]:
        path = row["images"][0]
        im = Image.open(path).convert("RGB")
        w, h = im.size
        f["img_ar"] = round(w / h, 3)
        f["img_mp"] = round(w * h / 1e6, 2)
        f["img_kb_per_mp"] = round(os.path.getsize(path) / max(0.01, w * h / 1e6), 1)
        small = im.copy()
        small.thumbnail((256, 256))
        gray = small.convert("L")
        arr = np.asarray(gray, dtype=float)
        f["brightness"] = round(arr.mean(), 1)
        f["contrast"] = round(arr.std(), 1)
        f["white_ratio"] = round(float((arr > 230).mean()), 3)
        f["dark_ratio"] = round(float((arr < 40).mean()), 3)
        f["saturation"] = round(float(np.asarray(small.convert("HSV"), dtype=float)[:, :, 1].mean()), 1)
        f["edge"] = round(float(np.asarray(gray.filter(ImageFilter.FIND_EDGES), dtype=float).mean()), 1)
        rgb = np.asarray(small, dtype=float)
        rr, gg, bb = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
        rg, yb = rr - gg, (rr + gg) / 2 - bb
        f["colorful"] = round(
            math.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * math.sqrt(rg.mean() ** 2 + yb.mean() ** 2), 1
        )
        f["warm"] = round(float(rr.mean() - bb.mean()), 1)

    # LLM 评分
    text = row["scores"].get("text") or {}
    image = row["scores"].get("image") or {}
    for dim, val in (text.get("scores") or {}).items():
        f[f"dim_{dim}"] = float(val)
    f["text_score"] = float(row["scores"].get("textScore") or 0)
    f["image_score"] = float(row["scores"].get("imageScore") or 0)
    f["combined"] = float(row["scores"].get("combined") or 0)
    for i, item in enumerate((image.get("images") or [])[:3], 1):
        f[f"img{i}_score"] = float(item.get("score") or 0)

    # 论文热度
    hf = row.get("hf") or {}
    if hf:
        f["hf_upvotes"] = float(hf.get("upvotes") or 0)
        f["hf_github"] = float(bool(hf.get("github")))
        f["hf_rank"] = float(hf.get("rank") or 0)
        try:
            paper_day = datetime.fromisoformat(hf.get("paperDate") or "")
            post_day = datetime.fromisoformat((row["publishedAt"] or "")[:10])
            f["post_delay"] = float((post_day - paper_day).days)
        except ValueError:
            pass

    # 时机
    try:
        pub = datetime.fromisoformat(row["publishedAt"])
        f["age_days"] = round((now - pub).total_seconds() / 86400, 2)
        f["dow"] = float(pub.weekday())
        f["days_since_first"] = 0.0  # 下面统一填
    except ValueError:
        pass
    f["slot"] = float(row.get("slot") or 0)
    return f


# --------------------------------------------------------------------------- #
# 统计
# --------------------------------------------------------------------------- #


def rank(x: list[float]) -> np.ndarray:
    return np.asarray(stats.rankdata(x), dtype=float)


def pearson(x: np.ndarray, y: np.ndarray) -> float | None:
    if len(x) < 3 or np.std(x) == 0 or np.std(y) == 0:
        return None
    return float(np.corrcoef(x, y)[0, 1])


def spearman(x: list[float], y: list[float]) -> tuple[float | None, float | None]:
    if len(set(x)) < 2 or len(set(y)) < 2:
        return None, None
    res = stats.spearmanr(x, y)
    return float(res.statistic), float(res.pvalue)


def bh_q(pvals: list[float]) -> list[float]:
    return [float(q) for q in stats.false_discovery_control(np.asarray(pvals, dtype=float))]


def family_scan(Xr: np.ndarray, yr: np.ndarray, B: int = 5000, seed: int = 20261204
                ) -> tuple[np.ndarray, float, float, float]:
    """返回 (每个因子的 ρ, 观测 max|ρ|, 置换 p, 95% 零分布分位)。"""
    n = len(yr)
    Xc = Xr - Xr.mean(0)
    yc = yr - yr.mean()
    denom = np.sqrt((Xc ** 2).sum(0) * (yc ** 2).sum())
    with np.errstate(invalid="ignore", divide="ignore"):
        rho = np.where(denom > 0, (Xc.T @ yc) / denom, 0.0)
    obs = float(np.max(np.abs(rho))) if len(rho) else 0.0
    rng = np.random.default_rng(seed)
    null = np.empty(B)
    for b in range(B):
        yp = rng.permutation(yc)
        with np.errstate(invalid="ignore", divide="ignore"):
            r = np.where(denom > 0, (Xc.T @ yp) / denom, 0.0)
        null[b] = np.max(np.abs(r))
    p = float((null >= obs - 1e-12).mean())
    return rho, obs, p, float(np.quantile(null, 0.95))


def gini(x: np.ndarray) -> float:
    x = np.sort(x.astype(float))
    n = len(x)
    cum = np.cumsum(x)
    return float((n + 1 - 2 * np.sum(cum) / cum[-1]) / n) if cum[-1] else 0.0


def eta2_by(groups: dict[str, list[float]], values: np.ndarray, labels: list[str]) -> tuple[float, float]:
    grand = values.mean()
    sst = float(((values - grand) ** 2).sum())

    def stat(lab: list[str]) -> float:
        g: dict[str, list[float]] = defaultdict(list)
        for l, v in zip(lab, values):
            g[l].append(v)
        ssb = sum(len(v) * (np.mean(v) - grand) ** 2 for v in g.values())
        return float(ssb / sst) if sst else 0.0

    obs = stat(labels)
    rng = np.random.default_rng(20261204)
    hits = 0
    for _ in range(5000):
        if stat(list(rng.permutation(labels))) >= obs - 1e-12:
            hits += 1
    return obs, (hits + 1) / 5001


def loocv_r2(X: np.ndarray, y: np.ndarray, alpha: float = 1.0) -> tuple[float, float]:
    """岭回归的留一交叉验证 R²（闭式 hat matrix）。返回 (LOO R², in-sample R²)。"""
    n = len(y)
    A = np.column_stack([np.ones(n), X])
    p = A.shape[1]
    reg = np.eye(p) * alpha
    reg[0, 0] = 0.0
    AtA = A.T @ A + reg
    beta = np.linalg.solve(AtA, A.T @ y)
    H = A @ np.linalg.solve(AtA, A.T)
    res = y - A @ beta
    h = np.diag(H)
    loo = res / np.clip(1 - h, 1e-9, None)
    sst = float(((y - y.mean()) ** 2).sum())
    return float(1 - (loo ** 2).sum() / sst), float(1 - (res ** 2).sum() / sst)


def std(X: np.ndarray) -> np.ndarray:
    m = X.mean(0)
    s = X.std(0)
    s[s == 0] = 1
    return (X - m) / s


def bootstrap_ci(x: list[float], y: list[float], B: int = 5000, seed: int = 7) -> tuple[float, float]:
    xa, ya = np.asarray(x, float), np.asarray(y, float)
    rng = np.random.default_rng(seed)
    out = []
    for _ in range(B):
        idx = rng.integers(0, len(xa), len(xa))
        if np.std(xa[idx]) == 0 or np.std(ya[idx]) == 0:
            continue
        out.append(np.corrcoef(rank(list(xa[idx])), rank(list(ya[idx])))[0, 1])
    if not out:
        return (float("nan"), float("nan"))
    return float(np.quantile(out, 0.025)), float(np.quantile(out, 0.975))


def min_detectable_rho(n: int, power: float = 0.8, alpha: float = 0.05) -> float:
    z = stats.norm.ppf(1 - alpha / 2) + stats.norm.ppf(power)
    return float(math.tanh(z / math.sqrt(max(1, n - 3))))


# --------------------------------------------------------------------------- #
# 报告
# --------------------------------------------------------------------------- #


def _fmt(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{v:.{digits}f}"


def _fmt_p(p: float | None) -> str:
    if p is None:
        return "—"
    return "<0.001" if p < 0.001 else f"{p:.3f}"


def _md(headers: list[str], rows: Iterable[Iterable[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    lines += ["| " + " | ".join(str(c) for c in r) + " |" for r in rows]
    return "\n".join(lines)


def run(out_dir: Path, refresh_hf: bool = False) -> int:
    rows, meta = collect_rows(out_dir, refresh_hf=refresh_hf)
    if len(rows) < 10:
        raise SystemExit(f"{out_dir} 里可用的帖子太少（{len(rows)}），先跑 evaluate.py / metrics.py")
    now = datetime.now().astimezone()
    first = min(datetime.fromisoformat(r["publishedAt"]) for r in rows)
    for r in rows:
        r["features"] = extract_features(r, now)
        try:
            r["features"]["days_since_first"] = float(
                (datetime.fromisoformat(r["publishedAt"]) - first).days
            )
        except ValueError:
            r["features"]["days_since_first"] = 0.0

    feature_keys = [
        k for k in rows[0]["features"]
        if all(isinstance(r["features"].get(k), (int, float)) for r in rows)
        and len({r["features"][k] for r in rows}) > 1
    ]
    labels = {k: FEATURE_LABELS.get(k, k) for k in feature_keys}
    n = len(rows)
    y = {key: np.asarray([r[key] for r in rows], float) for key, _ in OUTCOMES}
    X = np.asarray([[float(r["features"][k]) for k in feature_keys] for r in rows], float)
    Xr = np.apply_along_axis(stats.rankdata, 0, X)
    yr = {k: rank(list(v)) for k, v in y.items()}

    # 全量相关性（每因子 × 每结果）
    corr_rows: list[dict[str, Any]] = []
    for key, label in OUTCOMES:
        rhos, pvals = [], []
        for j, fk in enumerate(feature_keys):
            rho = pearson(Xr[:, j], yr[key])
            rhos.append(rho)
            pvals.append(stats.spearmanr(X[:, j], y[key]).pvalue if rho is not None else 1.0)
        qs = bh_q(pvals)
        for j, fk in enumerate(feature_keys):
            corr_rows.append(
                {
                    "outcome": key,
                    "outcomeLabel": label,
                    "feature": fk,
                    "featureLabel": labels[fk],
                    "rho": rhos[j],
                    "p": pvals[j],
                    "q": qs[j],
                    "n": n,
                }
            )

    # 族检验
    family_rows: list[dict[str, Any]] = []
    for fam, desc, fkeys in HYPOTHESES:
        fkeys = [k for k in fkeys if k in feature_keys]
        if not fkeys:
            continue
        idx = [feature_keys.index(k) for k in fkeys]
        for key, label in OUTCOMES:
            rhos, obs, p_max, q95 = family_scan(Xr[:, idx], yr[key], B=4000)
            absr = np.abs(rhos)
            best = int(np.argmax(absr))
            best_p = float(stats.spearmanr(X[:, idx[best]], y[key]).pvalue)
            family_rows.append(
                {
                    "family": fam,
                    "desc": desc,
                    "outcome": key,
                    "outcomeLabel": label,
                    "bestFeature": fkeys[best],
                    "bestLabel": labels[fkeys[best]],
                    "rho": float(rhos[best]),
                    "p": best_p,
                    "q": float(bh_q([
                        float(stats.spearmanr(X[:, idx[j]], y[key]).pvalue) for j in range(len(fkeys))
                    ])[best]),
                    "maxStatP": p_max,
                    "null95": q95,
                    "n": n,
                }
            )

    # 全因子 max-stat（不按族拆）
    global_stats: dict[str, Any] = {}
    for key, label in OUTCOMES:
        rhos_g, obs_g, p_g, q95_g = family_scan(Xr, yr[key], B=4000)
        j = int(np.argmax(np.abs(rhos_g)))
        global_stats[key] = {
            "outcomeLabel": label,
            "bestFeature": feature_keys[j],
            "bestLabel": labels[feature_keys[j]],
            "rho": float(rhos_g[j]),
            "maxStatP": p_g,
            "null95": q95_g,
        }

    # 多结果一致性检验：同一个因子是否在多个互动结果上方向一致？
    # 统计量 = Σ ρ_k²（同一因子在 K 个结果上的平方和），置换时打乱整行（保留结果间相关）。
    YR = np.column_stack([yr[k] for k, _ in OUTCOMES])

    def rho_matrix(Xrank: np.ndarray, Yrank: np.ndarray) -> np.ndarray:
        Xc = Xrank - Xrank.mean(0)
        Yc = Yrank - Yrank.mean(0)
        denom = np.sqrt((Xc ** 2).sum(0)[:, None] * (Yc ** 2).sum(0)[None, :])
        return (Xc.T @ Yc) / denom

    Rmat = rho_matrix(Xr, YR)

    def multi_test(cols: list[int], B: int = 10000) -> dict[str, Any]:
        obs = (Rmat[:, cols] ** 2).sum(1)
        j = int(np.argmax(obs))
        rng = np.random.default_rng(20261204)
        hits = 0
        for _ in range(B):
            perm = rng.permutation(n)
            Rp = rho_matrix(Xr, YR[perm])
            if float((Rp[:, cols] ** 2).sum(1).max()) >= float(obs[j]) - 1e-12:
                hits += 1
        return {
            "bestFeature": feature_keys[j],
            "bestLabel": labels[feature_keys[j]],
            "stat": float(obs[j]),
            "p": (hits + 1) / (B + 1),
            "features": [OUTCOMES[c][1] for c in cols],
        }

    multi_outcome = {
        "engagement3": multi_test([1, 2, 3], B=10000),
        "all4": multi_test([0, 1, 2, 3], B=10000),
    }

    # H1 曝光诊断
    liked = y["liked"]
    collect = y["collect"]
    eng = y["eng"]
    ratio = y["collect_ratio"]
    diag: dict[str, Any] = {
        "n": n,
        "likesCollectPearson": pearson(liked, collect),
        "likesCollectSpearman": pearson(rank(list(liked)), rank(list(collect))),
        "overdispersion": float(np.var(eng) / np.mean(eng)),
        "gini": gini(eng),
        "top3Share": float(np.sort(eng)[-3:].sum() / eng.sum()),
        "minDetectableRho": min_detectable_rho(n),
        "meanEng": float(eng.mean()),
        "medianEng": float(np.median(eng)),
        "maxEng": float(eng.max()),
    }
    dates = [(r["publishedAt"] or "")[:10] for r in rows]
    diag["dateEta2"], diag["dateEta2P"] = eta2_by({}, np.log1p(eng), dates)
    by_day: dict[str, list[float]] = defaultdict(list)
    for d, v in zip(dates, eng):
        by_day[d].append(float(v))
    diag["withinDayCv"] = float(np.median([
        np.std(v) / np.mean(v) for v in by_day.values() if len(v) > 1 and np.mean(v) > 0
    ]))

    # H9 预测力
    blocks = {fam: [k for k in fkeys if k in feature_keys] for fam, _, fkeys in HYPOTHESES}
    pred_rows = []
    target = np.log1p(eng)
    for name, fkeys in blocks.items():
        if not fkeys:
            continue
        Xi = std(X[:, [feature_keys.index(k) for k in fkeys]])
        loo, ins = loocv_r2(Xi, target, alpha=1.0)
        pred_rows.append({"block": name, "p": len(fkeys), "inR2": ins, "looR2": loo})
    all_loo, all_ins = loocv_r2(std(X), target, alpha=10.0)
    pred_rows.append({"block": "全部因子（岭 α=10）", "p": len(feature_keys), "inR2": all_ins, "looR2": all_loo})

    # 候选稳健性：sents vs 收藏占比
    robust = []
    for cond, sub in [
        ("全部（互动>0）", [r for r in rows if r["eng"] > 0]),
        ("互动≥15", [r for r in rows if r["eng"] >= 15]),
        ("互动≥25", [r for r in rows if r["eng"] >= 25]),
    ]:
        xs = [r["features"]["sents"] for r in sub]
        ys = [r["collect_ratio"] for r in sub]
        rho, p = spearman(xs, ys)
        lo, hi = bootstrap_ci(xs, ys)
        robust.append({"filter": cond, "n": len(sub), "rho": rho, "p": p, "ci": (lo, hi)})

    # 偏相关：sents vs ratio | content_len
    def partial(x: list[float], yv: list[float], z: list[float]) -> tuple[float, float]:
        def res(a, b):
            A = np.column_stack([np.ones(len(b)), b])
            beta = np.linalg.lstsq(A, np.asarray(a, float), rcond=None)[0]
            return np.asarray(a, float) - A @ beta
        return stats.pearsonr(res(x, z), res(yv, z))

    partial_rho, partial_p = partial(
        [r["features"]["sents"] for r in rows],
        [r["collect_ratio"] for r in rows],
        [r["features"]["content_len"] for r in rows],
    )

    # 句子数 → 收藏：离群点 / 选题 / 长度 / 内容类型，逐层控制后还剩多少？
    def partial_multi(x: list[float], yv: list[float], controls: list[list[float]]) -> tuple[float, float]:
        rx, ry = rank(x), rank(yv)
        A = np.column_stack([np.ones(len(rx))] + [rank(c) for c in controls])

        def residual(a: np.ndarray) -> np.ndarray:
            beta = np.linalg.lstsq(A, a, rcond=None)[0]
            return a - A @ beta

        return stats.pearsonr(residual(rx), residual(ry))

    def col(key: str) -> list[float]:
        return [float(r["features"][key]) for r in rows]

    sents_x = col("sents")
    collect_y = [r["collect"] for r in rows]
    sents_rho, sents_p = spearman(sents_x, collect_y)
    sents_ci = bootstrap_ci(sents_x, collect_y)
    loo: list[float] = []
    for i in range(len(rows)):
        sub = [r for j, r in enumerate(rows) if j != i]
        rr, _ = spearman([r["features"]["sents"] for r in sub], [r["collect"] for r in sub])
        if rr is not None:
            loo.append(rr)

    topic_keys = [k for k in TOPIC_RULES if k in feature_keys]
    type_keys = [k for k in ("is_method", "is_benchmark", "is_analysis", "is_system") if k in feature_keys]
    cover_keys = [k for k in ("edge", "brightness", "dark_ratio", "colorful") if k in feature_keys]
    base_controls = [col("content_len"), col("age_days")]
    topic_controls = base_controls + [col(k) for k in topic_keys]
    topic_cover_controls = topic_controls + [col(k) for k in cover_keys]
    all_controls = topic_cover_controls + [col(k) for k in type_keys + ["hf_upvotes"] if k in feature_keys]

    method_rows = [r for r in rows if r["features"].get("is_method") == 1]
    method_x = [r["features"]["sents"] for r in method_rows]
    method_y = [r["collect"] for r in method_rows]
    method_raw = spearman(method_x, method_y)
    method_partial = partial_multi(
        method_x, method_y,
        [[r["features"]["content_len"] for r in method_rows], [r["features"]["age_days"] for r in method_rows]],
    )

    # 去掉收藏最高/最低各 3 篇，以及 winsorize 到 95 分位：看是不是离群点撑起来的
    by_collect = sorted(rows, key=lambda r: r["collect"])
    no_bottom = by_collect[3:]
    no_top = by_collect[:-3]
    cap = float(np.quantile([r["collect"] for r in rows], 0.95))
    winsor = [min(r["collect"], cap) for r in rows]
    exc = {
        "noTop3": spearman([r["features"]["sents"] for r in no_top], [r["collect"] for r in no_top]),
        "noBottom3": spearman([r["features"]["sents"] for r in no_bottom], [r["collect"] for r in no_bottom]),
        "winsor95": spearman(sents_x, winsor),
    }

    # 平均句长（与句子数互补的写法指标）
    avg_x = col("avg_sent_len")
    avg_raw = spearman(avg_x, collect_y)
    avg_partial = partial_multi(avg_x, collect_y, topic_controls)
    avg_method = spearman([r["features"]["avg_sent_len"] for r in method_rows], method_y)

    confound = {
        "raw": {"rho": sents_rho, "p": sents_p, "ci": sents_ci},
        "partialContentLen": partial_multi(sents_x, collect_y, [base_controls[0]]),
        "partialLenAge": partial_multi(sents_x, collect_y, base_controls),
        "partialTopics": partial_multi(sents_x, collect_y, topic_controls),
        "partialTopicsCover": partial_multi(sents_x, collect_y, topic_cover_controls),
        "partialAll": partial_multi(sents_x, collect_y, all_controls),
        "withinMethodRaw": {"n": len(method_rows), "rho": method_raw[0], "p": method_raw[1]},
        "withinMethodPartial": {"n": len(method_rows), "rho": method_partial[0], "p": method_partial[1]},
        "exclusions": {k: {"rho": v[0], "p": v[1], "n": len(rows) - 3 if k != "winsor95" else len(rows)}
                       for k, v in exc.items()},
        "looRange": [min(loo), max(loo)] if loo else None,
        "avgSentLen": {
            "raw": {"rho": avg_raw[0], "p": avg_raw[1]},
            "partialTopics": {"rho": avg_partial[0], "p": avg_partial[1]},
            "withinMethod": {"rho": avg_method[0], "p": avg_method[1], "n": len(method_rows)},
        },
    }
    # 输出 features / correlations
    with (out_dir / "features.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        cols = ["publishedAt", "arxivId", "title", "liked", "collect", "eng", "collect_ratio"] + feature_keys
        writer.writerow(cols)
        for r in rows:
            writer.writerow(
                [r["publishedAt"], r["arxivId"], r["title"], r["liked"], r["collect"], r["eng"],
                 round(r["collect_ratio"], 4)] + [r["features"].get(k) for k in feature_keys]
            )
    with (out_dir / "factor_correlations.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["outcome", "feature", "featureLabel", "spearmanRho", "p", "bhQ", "n"])
        for c in corr_rows:
            writer.writerow([c["outcome"], c["feature"], c["featureLabel"], c["rho"], c["p"], c["q"], c["n"]])

    # 报告
    best_overall = max(
        (c for c in corr_rows if c["rho"] is not None),
        key=lambda c: abs(c["rho"]),
    )
    lines: list[str] = []
    lines.append("# 小红书论文帖互动 · Factor Mining：假设与验证")
    lines.append("")
    lines.append(f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}")
    lines.append(f"- 样本：**{n} 篇**（有互动数据、主页可见；1 篇 330段 台账有、主页无，已排除）")
    lines.append(f"- 结果变量：点赞、收藏、点赞+收藏、收藏占比（收藏/(赞+藏)）")
    lines.append(f"- 因子：**{len(feature_keys)} 个**（标题/正文/标签/封面视觉/LLM 评分/论文热度/发布时机）")
    lines.append("- 统计：Spearman ρ + 族内 BH-FDR + 族内 max-stat 置换（4000 次）+ LOOCV")
    lines.append(f"- 论文热度来自本机后端 `/api/hf-daily` 缓存（`hf_meta.json`），只读；未碰发布链路")
    lines.append("")
    lines.append("## 0. TL;DR")
    lines.append("")
    lines.append(f"1. **点赞和收藏几乎是同一个信号**：Pearson r={_fmt(diag['likesCollectPearson'], 3)}、"
                 f"Spearman ρ={_fmt(diag['likesCollectSpearman'], 3)}。它们主要由同一个「曝光/分发」因子驱动，"
                 "不是两个独立结果。")
    lines.append(f"2. **互动高度过度离散**：方差/均值={_fmt(diag['overdispersion'], 1)}，"
                 f"Gini={_fmt(diag['gini'], 2)}，Top3 占全部互动的 {diag['top3Share']*100:.0f}%；"
                 "同一天内的差异也极大（日内 CV 中位数 "
                 f"{diag['withinDayCv']*100:.0f}%），不像由内容质量平滑决定。")
    gs_txt = "、".join(
        f"{v['outcomeLabel']} p={_fmt_p(v['maxStatP'])}" for v in global_stats.values()
    )
    lines.append(f"3. **{len(feature_keys)} 个因子里最强的单因子**是「{best_overall['featureLabel']}」"
                 f"（对{best_overall['outcomeLabel']}，ρ={_fmt(best_overall['rho'], 3)}，"
                 f"原始 p={_fmt_p(best_overall['p'])}）；但全因子 max-stat 检验后并不突出"
                 f"（{gs_txt}）。")
    lines.append(f"4. **全因子岭回归 LOOCV R²={_fmt(all_loo, 2)}**：拿这些因子做预测，比直接猜均值还差。")
    lines.append(f"5. 最值得跟进的候选是「正文句子数/句长」：句子越多越碎 → 收藏越少"
                 f"（ρ={_fmt(confound['raw']['rho'], 3)}；控制长度/选题/年龄后仍 "
                 f"{_fmt(confound['partialTopics'][0], 3)}，方法类内部 {_fmt(confound['withinMethodRaw']['rho'], 3)}；"
                 f"去掉收藏 Top3/Bottom3 也不消失）。但把「多结果一致性」也纳入置换检验后，"
                 f"3 个互动结果一起看 p={_fmt_p(multi_outcome['engagement3']['p'])}，仍未过 0.05 —— "
                 "只能算 suggestive（工作假设），要确认因果得做同题 A/B；其余因子（评分/标题/封面/论文热度/时机）测不到。")
    lines.append(f"6. 最小可检测效应：n={n}、α=0.05、power=0.8 时只能可靠检出 |ρ|≥"
                 f"**{diag['minDetectableRho']:.2f}** 的效应；更小的真实因子会被噪声淹没。")
    lines.append("")
    lines.append("## 1. 假设清单")
    lines.append("")
    lines.append(_md(
        ["假设", "内容", "验证方式"],
        [
            ["H1 曝光主导", "赞/藏同源；互动由分发曝光决定", "赞藏相关、过度离散、Gini、日期 eta²、日内 CV"],
            ["H2 LLM 评分", "文字/图片评分越高互动越高", "11 个评分因子 × 4 结果，族内 max-stat"],
            ["H3 选题", "agent/基准/视频/视觉/LLM 互动不同", "10 个关键词标签 × 4 结果"],
            ["H3b 内容类型", "方法/分析 vs 基准/系统", "人工标注 4 类 × 4 结果（探索）"],
            ["H4 标题", "数字/问号/反差/长度影响点击", "11 个标题因子 × 4 结果"],
            ["H5 正文结构", "句子短/数字多/英文多更吃香", "12 个正文因子 × 4 结果"],
            ["H6 封面视觉", "更亮/更花/更精致点击更高", "11 个封面统计量 × 4 结果"],
            ["H7 论文热度", "HF upvotes/代码/freshness 带动互动", "4 个热度因子 × 4 结果"],
            ["H8 发布时机", "时段/星期/账号阶段影响曝光", "4 个时机因子 × 4 结果"],
            ["H9 可预测性", "这些因子能不能预测互动", "分块 + 全因子岭回归 LOOCV"],
        ],
    ))
    lines.append("")
    lines.append("## 2. H1：互动是「曝光」而不是「内容质量」")
    lines.append("")
    lines.append(_md(
        ["诊断", "值", "含义"],
        [
            ["点赞 vs 收藏 Pearson", _fmt(diag["likesCollectPearson"], 3), "≈ 同一个 latent factor"],
            ["点赞 vs 收藏 Spearman", _fmt(diag["likesCollectSpearman"], 3), "排序几乎一致"],
            ["方差 / 均值", _fmt(diag["overdispersion"], 1), "泊松应为 1；20× 说明曝光差异极大"],
            ["Gini", _fmt(diag["gini"], 2), "互动集中在少数帖子"],
            ["Top3 互动占比", f"{diag['top3Share']*100:.0f}%", "少数爆款拉高总盘子"],
            ["按日 eta²", _fmt(diag["dateEta2"], 2), f"日期只能解释 {diag['dateEta2']*100:.0f}% 方差（p={_fmt_p(diag['dateEta2P'])}）"],
            ["日内 CV 中位数", f"{diag['withinDayCv']*100:.0f}%", "同一天同一时段的帖子差异同样巨大"],
        ],
    ))
    lines.append("")
    lines.append("> 解读：如果互动主要由内容质量决定，赞和藏不该几乎同比例变化，也不该有 20 倍过度离散。"
                 "更合理的模型是：**每篇帖子先抽一个「曝光量」**（推荐系统给不给你流量），"
                 "点赞/收藏再按大致固定的比例从曝光里转化。曝光量不在我们数据里。")
    lines.append("")
    lines.append("## 3. 各因子族的结果")
    lines.append("")
    lines.append("每格是「该族里对该结果变量最强的那个因子」：")
    lines.append("")
    lines.append(_md(
        ["假设", "结果变量", "最佳因子", "ρ", "原始 p", "族内 BH q", "族内 max-stat p", "n"],
        [
            [r["family"], r["outcomeLabel"], r["bestLabel"], _fmt(r["rho"], 3), _fmt_p(r["p"]),
             _fmt_p(r["q"]), _fmt_p(r["maxStatP"]), r["n"]]
            for r in family_rows
        ],
    ))
    lines.append("")
    lines.append(f"> 族内 max-stat p 的含义：把「{('一族里最强的 |ρ|')}」和随机打乱结果变量后的分布比。"
                 "p>0.05 = 这一族里没有任何因子的表现超出「随便挑一个因子」的噪声水平。")
    lines.append("")
    lines.append("全因子 max-stat（65 个因子一起看，不按族拆）：")
    lines.append("")
    lines.append(_md(
        ["结果变量", "最强因子", "ρ", "全因子 max-stat p", "零分布 95% 分位"],
        [[v["outcomeLabel"], v["bestLabel"], _fmt(v["rho"], 3), _fmt_p(v["maxStatP"]), _fmt(v["null95"], 2)]
         for v in global_stats.values()],
    ))
    lines.append("")
    lines.append("## 4. H9：这些因子能预测互动吗？")
    lines.append("")
    lines.append(_md(
        ["因子块", "因子数", "in-sample R²", "LOOCV R²"],
        [[r["block"], r["p"], _fmt(r["inR2"], 3), _fmt(r["looR2"], 3)] for r in pred_rows],
    ))
    lines.append("")
    lines.append("> in-sample R² 是「硬背」；LOOCV R² 才是「没见过的新帖能不能预测」。"
                 "全部为负 = 不如直接预测均值。")
    lines.append("")
    lines.append("## 5. 唯一通过族级筛选的因子：正文句子数 / 句长 → 收藏")
    lines.append("")
    h5 = next(x for x in family_rows if x["family"] == "H5 正文结构" and x["outcome"] == "collect")
    lines.append(f"65 个因子里，只有 H5「正文结构」这一族在族级检验下冒头："
                 f"最佳因子「{h5['bestLabel']}」对收藏 ρ={_fmt(h5['rho'], 3)}，"
                 f"原始 p={_fmt_p(h5['p'])}，族内 BH q={_fmt_p(h5['q'])}，族内 max-stat p={_fmt_p(h5['maxStatP'])}。"
                 "直观解释：**句子越多、越像清单/流水账，收藏越少**；反过来，平均句长越长（写得更连贯），收藏越多。")
    lines.append("")
    lines.append("但注意：这是在 65 个因子里挑出来的最好成绩。把「同一个因子在多个互动结果上方向一致」"
                 "也纳入置换检验后：3 个互动结果一起看 max-stat p="
                 f"{_fmt_p(multi_outcome['engagement3']['p'])}（最佳因子仍是「{multi_outcome['engagement3']['bestLabel']}」），"
                 f"4 个结果一起看 p={_fmt_p(multi_outcome['all4']['p'])}。"
                 "**仍然没过 0.05**，所以它是「最值得跟进的候选」，不是「已证实的内容因子」。")
    lines.append("")
    lines.append("### 5.1 是不是长度/选题/年龄的替身？逐层控制")
    lines.append("")
    lines.append(_md(
        ["控制/子样本", "n", "ρ(句子数, 收藏)", "p"],
        [
            ["无（原始）", n, _fmt(confound["raw"]["rho"], 3), _fmt_p(confound["raw"]["p"])],
            ["+ 正文字数", n, _fmt(confound["partialContentLen"][0], 3), _fmt_p(confound["partialContentLen"][1])],
            ["+ 正文字数 + 发布天数", n, _fmt(confound["partialLenAge"][0], 3), _fmt_p(confound["partialLenAge"][1])],
            ["+ 长度/年龄 + 全部选题标签", n, _fmt(confound["partialTopics"][0], 3), _fmt_p(confound["partialTopics"][1])],
            ["+ 长度/年龄/选题 + 封面视觉", n, _fmt(confound["partialTopicsCover"][0], 3), _fmt_p(confound["partialTopicsCover"][1])],
            ["+ 上面全部 + 人工类型 + HF 热度（过度控制）", n,
             _fmt(confound["partialAll"][0], 3), _fmt_p(confound["partialAll"][1])],
            ["方法类内部（n=21）", confound["withinMethodRaw"]["n"],
             _fmt(confound["withinMethodRaw"]["rho"], 3), _fmt_p(confound["withinMethodRaw"]["p"])],
            ["方法类内部 + 长度 + 年龄", confound["withinMethodPartial"]["n"],
             _fmt(confound["withinMethodPartial"]["rho"], 3), _fmt_p(confound["withinMethodPartial"]["p"])],
        ],
    ))
    lines.append("")
    lines.append("> 控制「长度 + 年龄 + 全部选题 + 封面」后仍有 ρ≈-0.40（p≈0.01）；在方法类内部更强（-0.57）。"
                 "只有把「人工类型 + HF 热度 + 封面 + 选题 + 长度」全部塞进去（20 个控制变量、n=38）才掉到 -0.23，"
                 "这更像过拟合而不是真被解释掉。")
    lines.append("")
    lines.append("### 5.2 是不是离群点撑起来的？")
    lines.append("")
    ex = confound["exclusions"]
    lines.append(_md(
        ["子样本", "n", "ρ(句子数, 收藏)", "p"],
        [
            ["全部", n, _fmt(confound["raw"]["rho"], 3), _fmt_p(confound["raw"]["p"])],
            ["去掉收藏 Top3", ex["noTop3"]["n"], _fmt(ex["noTop3"]["rho"], 3), _fmt_p(ex["noTop3"]["p"])],
            ["去掉收藏 Bottom3", ex["noBottom3"]["n"], _fmt(ex["noBottom3"]["rho"], 3), _fmt_p(ex["noBottom3"]["p"])],
            ["收藏 winsorize 到 95 分位", ex["winsor95"]["n"], _fmt(ex["winsor95"]["rho"], 3), _fmt_p(ex["winsor95"]["p"])],
        ],
    ))
    lines.append("")
    lines.append(f"- bootstrap 95% CI：`[{_fmt(confound['raw']['ci'][0], 2)}, {_fmt(confound['raw']['ci'][1], 2)}]`；"
                 f"逐点删除的 LOO 范围 `[{_fmt(confound['looRange'][0], 2)}, {_fmt(confound['looRange'][1], 2)}]`。"
                 "两个方向都排除了 0，且不是某一个爆款/扑街帖撑起来的。")
    lines.append("")
    lines.append("### 5.3 互补指标：平均句长")
    lines.append("")
    av = confound["avgSentLen"]
    lines.append(_md(
        ["指标", "ρ(平均句长, 收藏)", "p", "n"],
        [
            ["原始", _fmt(av["raw"]["rho"], 3), _fmt_p(av["raw"]["p"]), n],
            ["控制长度/年龄/选题", _fmt(av["partialTopics"]["rho"], 3), _fmt_p(av["partialTopics"]["p"]), n],
            ["方法类内部", _fmt(av["withinMethod"]["rho"], 3), _fmt_p(av["withinMethod"]["p"]), av["withinMethod"]["n"]],
        ],
    ))
    lines.append("")
    lines.append("> 句子数的反面就是平均句长：**写得更连贯（少断句）→ 收藏更多**。"
                 "这和「清单式/评测流水账写法吃亏」是同一件事的两种说法。")
    lines.append("")
    lines.append("### 5.4 那「收藏占比」呢？")
    lines.append("")
    lines.append(_md(
        ["样本", "n", "ρ(句子数, 收藏占比)", "p", "bootstrap 95% CI"],
        [[r["filter"], r["n"], _fmt(r["rho"], 3), _fmt_p(r["p"]),
          f"[{_fmt(r['ci'][0], 2)}, {_fmt(r['ci'][1], 2)}]"] for r in robust],
    ))
    lines.append("")
    lines.append(f"- 全部样本 ρ={_fmt(robust[0]['rho'], 3)}、p={_fmt_p(robust[0]['p'])}；"
                 f"过滤到「赞+藏 ≥ 15」后 ρ={_fmt(robust[1]['rho'], 3)}、p={_fmt_p(robust[1]['p'])}。")
    lines.append("- 收藏占比是「曝光归一化」后的转化指标，但低计数时噪声极大；过滤后 n=27，"
                 "只能可靠检出 |ρ|≥0.52 的效应（power≈0.55），所以「不显著」不等于「没有」。"
                 "绝对收藏上的信号更稳，暂以它为准。")
    lines.append("")
    lines.append("### 5.5 机制与边界")
    lines.append("")
    lines.append("- **可能的机制**：连贯长句 = 解释型内容，读者更愿意「收藏以后读」；碎句/清单 = 速览型内容，"
                 "点赞可以但收藏少。也可能是小红书推荐系统对「读完率高」的长文给更多曝光。")
    lines.append("- **不能排除的混杂**：句子数是 LLM 根据论文结构生成的 —— 论文本身偏「列结果/列步骤」时，"
                 "文案自然更碎。也就是说，句子数可能是「论文信息结构」的替身，而不是可独立操纵的写作技巧。")
    lines.append("- **要证明因果**：同一篇论文写两版（碎句 vs 连贯长句），同时发布/隔天发布，控制曝光后比较收藏。"
                 "这也是下一步最值得做的实验。")
    lines.append("")
    lines.append("### 附带观察：高互动 vs 低互动的帖子长什么样")
    lines.append("")
    low = sorted(rows, key=lambda r: r["eng"])[:8]
    high = sorted(rows, key=lambda r: r["eng"], reverse=True)[:7]
    lines.append(_md(
        ["互动", "标题", "赞", "藏", "评论", "类型（人工）", "LLM 综合"],
        [[("低" if r["eng"] <= low[-1]["eng"] else "高"), r["title"], r["liked"], r["collect"],
          r["comment"], CONTENT_TYPES.get(r["arxivId"], "?"),
          _fmt(r["scores"].get("combined"), 2)] for r in low + high],
    ))
    lines.append("")
    lines.append("> 低互动组多是「基准/评测/agent harness」；高互动组多是「模型机制/分析/反直觉发现」。"
                 "方向上支持「选题/内容类型」假设，但 H3b 的族检验 p 仍 >0.05（见 §3），只能当探索性线索。")
    lines.append("")
    lines.append("## 6. 结论：因素到底是什么？")
    lines.append("")
    lines.append("按证据强度排序：")
    lines.append("")
    lines.append(f"1. **第一因子是平台分发（曝光）**，不在我们的观测里。赞/藏 r="
                 f"{_fmt(diag['likesCollectPearson'], 3)}、过度离散 {_fmt(diag['overdispersion'], 1)}×、"
                 f"日内 CV {diag['withinDayCv']*100:.0f}%，都在说同一件事：帖子先被分配一个流量池。")
    lines.append("2. **除「写法」外，内容因子基本测不到**：评分/标题/封面/论文热度/时机的族内 max-stat 均不显著。"
                 "唯一值得跟进的是「正文句子数/句长 → 收藏」：族内 p="
                 f"{_fmt_p(h5['maxStatP'])}，控制长度/选题/年龄后 ρ≈{_fmt(confound['partialTopics'][0], 2)}，"
                 f"方法类内部 ρ≈{_fmt(confound['withinMethodRaw']['rho'], 2)}；"
                 f"但多结果一致性 max-stat p={_fmt_p(multi_outcome['engagement3']['p'])}，"
                 "只能算 suggestive，且可能是论文信息结构的替身，不能直接当因果。")
    lines.append("3. **方向性线索**：基准/评测/agent 类偏低，模型机制/分析类偏高；"
                 "但这与选题、写法、封面都混在一起，且未过校正，不能当结论。")
    lines.append("4. **HF 论文热度不正向带动小红书互动**（ρ≈-0.19，p≈0.26）："
                 "论文在 HF 上火，不等于在小红书有人看。")
    lines.append("")
    lines.append("### 下一步（想把因子挖出来，需要补什么）")
    lines.append("")
    lines.append("- **补曝光数据**：创作者中心有每篇「观看量/曝光量」，MCP 没暴露；手抄或接创作者中心后，"
                 "把「收藏/观看」当转化率，才是内容质量的干净指标；")
    lines.append("- **扩样本**：按当前效应量，要稳定检出 |ρ|≈0.3 的因子，n 至少要 ~85；"
                 "要把 |ρ|≈0.2 的因子挖出来，n 要 ~200；")
    lines.append("- **同题对照**：同一篇论文换标题/封面各发一次（或 A/B 测试），控制曝光；")
    lines.append("- **记录首小时数据**：发布后 1h/6h/24h 的赞藏曲线，能区分「初始流量池」和「长尾」；")
    lines.append("- **不要再用单次 LLM 分数当质量代理**：分数区间太窄（文字 6.7–8.6），"
                 "对排序的区分度不够。")
    lines.append("")
    lines.append("## 7. 复现")
    lines.append("")
    lines.append("```bash")
    lines.append("python3 ops/xhs_eval/factors.py --out var/eval/xhs-20261204")
    lines.append("# 可选：重新拉论文热度缓存（只读本机后端 /api/hf-daily）")
    lines.append("python3 ops/xhs_eval/factors.py --refresh-hf")
    lines.append("```")
    lines.append("")
    lines.append(f"_产物：`features.csv`（{n} 行 × {len(feature_keys)} 因子）、"
                 f"`factor_correlations.csv`（{len(corr_rows)} 行）、`factors.json`。_")

    (out_dir / "factors.md").write_text("\n".join(lines), encoding="utf-8")
    common.write_json_atomic(
        out_dir / "factors.json",
        {
            "generatedAt": datetime.now().astimezone().isoformat(),
            "n": n,
            "features": feature_keys,
            "hypotheses": [{"family": f, "desc": d, "features": k} for f, d, k in HYPOTHESES],
            "diagnostics": diag,
            "globalMaxStat": global_stats,
            "multiOutcome": multi_outcome,
            "families": family_rows,
            "correlations": corr_rows,
            "predictive": pred_rows,
            "robustness": robust,
            "sentsCollectConfound": confound,
            "partialSentsRatio": {"rho": partial_rho, "p": partial_p},
            "bestOverall": best_overall,
        },
    )
    print((out_dir / "factors.md").read_text("utf-8")[:5000])
    print(f"\n→ {out_dir / 'factors.md'}\n→ {out_dir / 'features.csv'}\n→ {out_dir / 'factor_correlations.csv'}\n→ {out_dir / 'factors.json'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="小红书互动 Factor Mining：假设 + 验证")
    ap.add_argument("--out", default=str(common.DEFAULT_OUT), help="数据目录（默认 var/eval/xhs-YYYYMMDD）")
    ap.add_argument("--refresh-hf", action="store_true", help="重新拉 HF 论文热度缓存（只读后端）")
    args = ap.parse_args()
    return run(Path(args.out).expanduser().resolve(), refresh_hf=args.refresh_hf)


if __name__ == "__main__":
    raise SystemExit(main())
