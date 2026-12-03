#!/usr/bin/env python3
"""把 Agent 评分（scores.json）和只读抓到的互动数据（metrics.json）合成一张表，
算相关性，输出 Markdown / CSV / SVG。

相关性：
- Pearson r（线性）
- Spearman ρ（秩相关，对长尾更稳）
- 置换检验 p（双侧，10000 次，n 小的时候比 t 检验更稳）
- 年龄校正 ρ：把评分秩和互动秩分别对「发布天数」秩做线性回归取残差后的 Pearson，
  用来扣掉「新帖还没攒够赞」的混杂（n=38，只能当参考）。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common  # noqa: E402
import judges  # noqa: E402

DIM_LABELS = {k: v["label"] for k, v in judges.TEXT_DIMENSIONS.items()}
OUTCOMES = [
    ("liked", "点赞"),
    ("collected", "收藏"),
    ("engagement", "点赞+收藏"),
]


# --------------------------------------------------------------------------- #
# 基础统计
# --------------------------------------------------------------------------- #


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def pearson(x: list[float], y: list[float]) -> float | None:
    n = len(x)
    if n < 3 or n != len(y):
        return None
    mx, my = mean(x), mean(y)
    num = sum((a - mx) * (b - my) for a, b in zip(x, y))
    dx = math.sqrt(sum((a - mx) ** 2 for a in x))
    dy = math.sqrt(sum((b - my) ** 2 for b in y))
    if dx == 0 or dy == 0:
        return None
    return num / (dx * dy)


def ranks(xs: list[float]) -> list[float]:
    """平均秩（处理并列）。"""
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    out = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            out[order[k]] = avg
        i = j + 1
    return out


def spearman(x: list[float], y: list[float]) -> float | None:
    return pearson(ranks(x), ranks(y))


def _residualize_against(target: list[float], control: list[float]) -> list[float]:
    """把 target 对 control 做一元线性回归，返回残差。"""
    mc, mt = mean(control), mean(target)
    num = sum((c - mc) * (t - mt) for c, t in zip(control, target))
    den = sum((c - mc) ** 2 for c in control)
    if den == 0:
        return [t - mt for t in target]
    beta = num / den
    return [t - mt - beta * (c - mc) for t, c in zip(target, control)]


def partial_spearman(x: list[float], y: list[float], z: list[float]) -> float | None:
    if len(x) < 4:
        return None
    rx, ry, rz = ranks(x), ranks(y), ranks(z)
    return pearson(_residualize_against(rx, rz), _residualize_against(ry, rz))


def perm_p(x: list[float], y: list[float], observed: float | None, n_perm: int = 10000,
           seed: int = 20261204) -> float | None:
    """双侧置换检验：打乱 y 的配对，看 |r| 达到观测值的比例。"""
    if observed is None or len(x) < 3 or len(x) != len(y):
        return None
    rng = random.Random(seed)
    ys = list(y)
    hits = 0
    obs = abs(observed)
    for _ in range(n_perm):
        rng.shuffle(ys)
        r = pearson(x, ys)
        if r is not None and abs(r) >= obs - 1e-12:
            hits += 1
    return (hits + 1) / (n_perm + 1)


def fmt(value: float | None, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}{suffix}"


def fmt_p(p: float | None) -> str:
    if p is None:
        return "—"
    if p < 0.001:
        return "<0.001"
    return f"{p:.3f}"


# --------------------------------------------------------------------------- #
# 组装数据
# --------------------------------------------------------------------------- #


def load_rows(out_dir: Path) -> list[dict[str, Any]]:
    scores = common.load_json(out_dir / "scores.json") or {}
    metrics = common.load_json(out_dir / "metrics.json") or {}
    score_posts = {p.get("runId"): p for p in scores.get("posts") or []}
    metric_posts = metrics.get("posts") or {}
    unmatched = {m.get("runId"): m for m in (metrics.get("unmatched") or []) if isinstance(m, dict)}

    rows: list[dict[str, Any]] = []
    now = datetime.now().astimezone()
    for run_id, sp in score_posts.items():
        mp = metric_posts.get(run_id) or {}
        if not mp and run_id in unmatched:
            mp = {"error": "主页不可见（user/me 的 60 条笔记里没有这个标题）"}
        elif not mp:
            mp = {"error": "尚未抓取互动数据"} if not metrics else {}
        published_at = mp.get("publishedAt") or ""
        age_days = None
        if published_at:
            try:
                age_days = round((now - datetime.fromisoformat(published_at)).total_seconds() / 86400, 2)
            except ValueError:
                age_days = None
        liked = mp.get("liked")
        collected = mp.get("collected")
        engagement = (liked or 0) + (collected or 0) if liked is not None or collected is not None else None
        text = sp.get("text") or {}
        image = sp.get("image") or {}
        row = {
            "runId": run_id,
            "arxivId": sp.get("arxivId") or mp.get("arxivId") or "",
            "title": sp.get("publishedTitle") or mp.get("title") or "",
            "scheduledAt": sp.get("scheduledAt") or "",
            "publishedAt": published_at,
            "ageDays": age_days,
            "textScore": sp.get("textScore"),
            "imageScore": sp.get("imageScore"),
            "combined": sp.get("combined"),
            "novelty": (text.get("scores") or {}).get("novelty"),
            "hook": (text.get("scores") or {}).get("hook"),
            "narrative": (text.get("scores") or {}).get("narrative"),
            "density": (text.get("scores") or {}).get("density"),
            "credibility": (text.get("scores") or {}).get("credibility"),
            "liked": liked,
            "collected": collected,
            "comment": mp.get("comment"),
            "shared": mp.get("shared"),
            "engagement": engagement,
            "noteId": mp.get("noteId") or "",
            "url": mp.get("url") or "",
            "live": bool(mp.get("noteId")) and not mp.get("error"),
            "metricsError": mp.get("error") or "",
            "textError": ((sp.get("text") or {}).get("error") or ""),
            "imageError": ((sp.get("image") or {}).get("error") or ""),
            "textSummary": (text.get("summary") or ""),
            "imageSummary": (image.get("summary") or ""),
            "textReasons": text.get("reasons") or {},
            "imageScores": [it.get("score") for it in (image.get("images") or [])],
        }
        rows.append(row)
    rows.sort(key=lambda r: r.get("scheduledAt") or "")
    return rows


def correlate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    usable = [r for r in rows if r.get("combined") is not None and r.get("engagement") is not None
              and r.get("ageDays") is not None]
    variables = [
        ("textScore", "文字总分"),
        ("novelty", "新颖性"),
        ("hook", "吸引力"),
        ("narrative", "叙事性"),
        ("density", "信息密度"),
        ("credibility", "可信度"),
        ("imageScore", "图片分"),
        ("combined", "综合分"),
    ]
    out = []
    for key, label in variables:
        if len([r for r in usable if r.get(key) is not None]) < len(usable):
            subset = [r for r in usable if r.get(key) is not None]
        else:
            subset = usable
        x = [float(r[key]) for r in subset]
        ages = [float(r["ageDays"]) for r in subset]
        for out_key, out_label in OUTCOMES:
            y = [float(r[out_key]) for r in subset]
            r_val = pearson(x, y)
            rho = spearman(x, y)
            out.append(
                {
                    "variable": label,
                    "variableKey": key,
                    "outcome": out_label,
                    "outcomeKey": out_key,
                    "n": len(x),
                    "pearson": r_val,
                    "spearman": rho,
                    "p": perm_p(x, y, rho),
                    "partial": partial_spearman(x, y, ages),
                    "meanX": round(mean(x), 2),
                    "meanY": round(mean(y), 2),
                }
            )
    return out


# --------------------------------------------------------------------------- #
# 输出
# --------------------------------------------------------------------------- #


def write_csv(rows: list[dict[str, Any]], path: Path) -> None:
    cols = [
        ("scheduledAt", "排期时间"),
        ("publishedAt", "发布时间"),
        ("ageDays", "发布天数"),
        ("title", "标题"),
        ("textScore", "文字总分"),
        ("novelty", "新颖性"),
        ("hook", "吸引力"),
        ("narrative", "叙事性"),
        ("density", "信息密度"),
        ("credibility", "可信度"),
        ("imageScore", "图片分"),
        ("combined", "综合分"),
        ("liked", "点赞"),
        ("collected", "收藏"),
        ("comment", "评论"),
        ("engagement", "点赞+收藏"),
        ("live", "主页可见"),
        ("noteId", "noteId"),
        ("url", "链接"),
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow([label for _, label in cols])
        for r in rows:
            writer.writerow([r.get(key) if r.get(key) is not None else "" for key, _ in cols])


def _md_table(headers: list[str], rows: Iterable[Iterable[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |",
             "| " + " | ".join(["---"] * len(headers)) + " |"]
    for row in rows:
        lines.append("| " + " | ".join(str(c) for c in row) + " |")
    return "\n".join(lines)


def write_scatter(rows: list[dict[str, Any]], path: Path) -> None:
    """两张散点图（综合分 vs 点赞 / 收藏），纯 SVG，不依赖 matplotlib。"""
    usable = [r for r in rows if r.get("combined") is not None and r.get("engagement") is not None]
    if not usable:
        return
    panels = [("liked", "点赞"), ("collected", "收藏")]
    w, h = 360, 280
    pad_l, pad_r, pad_t, pad_b = 46, 18, 30, 40
    svg = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w * 2 + 30}" height="{h}" '
           f'font-family="-apple-system, PingFang SC, Microsoft YaHei, sans-serif">',
           f'<rect width="100%" height="100%" fill="#fbf8f2"/>']
    xs = [r["combined"] for r in usable]
    xmin, xmax = min(xs) - 0.2, max(xs) + 0.2
    for pi, (key, label) in enumerate(panels):
        ox = pi * (w + 10)
        plot_w = w - pad_l - pad_r
        plot_h = h - pad_t - pad_b
        ys = [r[key] for r in usable if r.get(key) is not None]
        ymax = max(ys) * 1.15 if ys else 1
        svg.append(f'<text x="{ox + w / 2}" y="18" text-anchor="middle" font-size="13" fill="#3a332b">'
                   f'综合分 vs {label}（n={len(usable)}）</text>')
        # 坐标轴
        svg.append(f'<line x1="{ox + pad_l}" y1="{h - pad_b}" x2="{ox + w - pad_r}" y2="{h - pad_b}" stroke="#8a8177"/>')
        svg.append(f'<line x1="{ox + pad_l}" y1="{pad_t}" x2="{ox + pad_l}" y2="{h - pad_b}" stroke="#8a8177"/>')
        # 刻度
        for tick in range(0, 11, 2):
            x = ox + pad_l + plot_w * (tick / 10)
            svg.append(f'<line x1="{x}" y1="{h - pad_b}" x2="{x}" y2="{h - pad_b + 4}" stroke="#8a8177"/>')
            svg.append(f'<text x="{x}" y="{h - pad_b + 16}" text-anchor="middle" font-size="9" fill="#6b6258">{tick}</text>')
        for tick in range(0, 5):
            y = h - pad_b - plot_h * (tick / 4)
            svg.append(f'<line x1="{ox + pad_l - 4}" y1="{y}" x2="{ox + pad_l}" y2="{y}" stroke="#8a8177"/>')
            svg.append(f'<text x="{ox + pad_l - 8}" y="{y + 3}" text-anchor="end" font-size="9" fill="#6b6258">'
                       f'{int(ymax * tick / 4)}</text>')
        for r in usable:
            if r.get(key) is None:
                continue
            px = ox + pad_l + plot_w * ((r["combined"] - xmin) / (xmax - xmin or 1))
            py = h - pad_b - plot_h * (r[key] / (ymax or 1))
            svg.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4" fill="#c0713a" fill-opacity="0.65"/>')
        svg.append(f'<text x="{ox + w / 2}" y="{h - 6}" text-anchor="middle" font-size="10" fill="#6b6258">综合分</text>')
    svg.append("</svg>")
    path.write_text("\n".join(svg), encoding="utf-8")


def write_report(out_dir: Path, rows: list[dict[str, Any]], corr: list[dict[str, Any]],
                 scores_meta: dict[str, Any], metrics_meta: dict[str, Any]) -> str:
    live = [r for r in rows if r.get("live")]
    scored = [r for r in rows if r.get("combined") is not None]
    with_eng = [r for r in rows if r.get("engagement") is not None]
    top = sorted(scored, key=lambda r: r["combined"], reverse=True)[:5]
    bottom = sorted(scored, key=lambda r: r["combined"])[:5]

    def avg(key: str) -> str:
        vals = [r[key] for r in scored if r.get(key) is not None]
        return f"{mean(vals):.2f}" if vals else "—"

    lines: list[str] = []
    lines.append("# 小红书历史论文帖 · Agent 评分 × 互动相关性")
    lines.append("")
    lines.append(f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}")
    lines.append(f"- 样本：发帖台账 `var/state/hf-daily-job/seen.json` 里的 **{len(rows)} 篇**"
                 f"（2026-11-23 ~ 2026-12-03），其中主页可见 **{len(live)} 篇**；"
                 f"有互动数据 **{len(with_eng)} 篇**")
    lines.append(f"- 评审模型：`{scores_meta.get('model', 'group/wb-deepseek')}`"
                 f"（DSH 默认路由，文字/图片各一个评审 Agent）")
    weights = scores_meta.get("weights") or {}
    text_w = weights.get("text") or {}
    lines.append("- 文字 5 维权重：" + "、".join(f"{DIM_LABELS.get(k, k)} {v}" for k, v in text_w.items()))
    lines.append(f"- 图片：只评实际发布顺序前 3 张，位置权重 {weights.get('imagePosition')}（按张数归一化）")
    combo = weights.get("combined") or {}
    lines.append(f"- 综合分 = 文字 {combo.get('text')} + 图片 {combo.get('image')}")
    lines.append("- 互动数据：`GET /api/v1/user/me` + `POST /api/v1/feeds/detail`（**只读**，未发布/未排期/未互动）")
    lines.append("")
    lines.append("## 1. 总览")
    lines.append("")
    lines.append(f"- 文字均分 **{avg('textScore')}**，图片均分 **{avg('imageScore')}**，"
                 f"综合均分 **{avg('combined')}**")
    if with_eng:
        lines.append(f"- 互动：点赞均 {mean([r['liked'] for r in with_eng if r['liked'] is not None]):.1f}，"
                     f"收藏均 {mean([r['collected'] for r in with_eng if r['collected'] is not None]):.1f}，"
                     f"（点赞+收藏）均 {mean([r['engagement'] for r in with_eng]):.1f}")
    if scores_meta.get("posts"):
        # 失败项
        fails = [r for r in rows if r.get("textError") or r.get("imageError")]
        if fails:
            lines.append(f"- 评审失败：{len(fails)} 篇（{', '.join(r['runId'] for r in fails)}）")
    lines.append("")
    lines.append("### Top 5 / Bottom 5（按综合分）")
    lines.append("")
    lines.append(_md_table(
        ["排名", "标题", "文字", "图片", "综合", "点赞", "收藏"],
        [[i, r["title"], fmt(r["textScore"]), fmt(r["imageScore"]), fmt(r["combined"]),
          r["liked"] if r["liked"] is not None else "—",
          r["collected"] if r["collected"] is not None else "—"]
         for i, r in enumerate(top, 1)]
        + [["…"] * 7]
        + [[len(top) + i + 1, r["title"], fmt(r["textScore"]), fmt(r["imageScore"]), fmt(r["combined"]),
            r["liked"] if r["liked"] is not None else "—",
            r["collected"] if r["collected"] is not None else "—"]
           for i, r in enumerate(bottom)]
    ))
    lines.append("")
    lines.append("## 2. 相关性（n=%d，Spearman ρ + 置换检验）" % (corr[0]["n"] if corr else 0))
    lines.append("")
    lines.append(_md_table(
        ["变量", "互动指标", "Pearson r", "Spearman ρ", "置换 p", "年龄校正 ρ", "n"],
        [[c["variable"], c["outcome"], fmt(c["pearson"]), fmt(c["spearman"]), fmt_p(c["p"]),
          fmt(c["partial"]), c["n"]] for c in corr]
    ))
    lines.append("")
    lines.append("> 置换 p：双侧，打乱互动值 10000 次，看 |ρ| 达到观测值的比例。")
    lines.append("> 年龄校正 ρ：把评分秩与互动秩分别对「发布天数」秩回归取残差后的 Pearson，"
                 "用来扣掉「新帖还没攒够赞」的混杂。")
    lines.append("")
    lines.append("## 3. 结论")
    lines.append("")
    strongest = max(corr, key=lambda c: abs(c["spearman"] or 0)) if corr else None
    significant = [c for c in corr if c["p"] is not None and c["p"] < 0.05]
    if strongest:
        lines.append(f"- 24 个「评分 × 互动」组合里，|ρ| 最大的是 **{strongest['variable']} vs "
                     f"{strongest['outcome']}：ρ={fmt(strongest['spearman'])}（置换 p={fmt_p(strongest['p'])}）**。")
    if significant:
        lines.append(f"- 达到 p<0.05 的组合："
                     + "、".join(f"{c['variable']}×{c['outcome']}（ρ={fmt(c['spearman'])}）" for c in significant))
    else:
        lines.append("- **没有任何一组在 p<0.05 下显著**；也就是说，这批 LLM 评分与点赞/收藏之间没有可检测的相关性。")
    by_key = {(c["variableKey"], c["outcomeKey"]): c for c in corr}
    if ("combined", "engagement") in by_key:
        c = by_key[("combined", "engagement")]
        lines.append(f"- 综合分 vs（点赞+收藏）：ρ={fmt(c['spearman'])}，p={fmt_p(c['p'])}；"
                     f"年龄校正后 ρ={fmt(c['partial'])}。")
    if with_eng and scored:
        best_score = max(scored, key=lambda r: r["combined"] or 0)
        best_eng = max(with_eng, key=lambda r: r["engagement"] or 0)
        lines.append(f"- 评分最高：**{best_score['title']}**（综合 {fmt(best_score['combined'])}，"
                     f"赞/藏 {best_score['liked']}/{best_score['collected']}）；"
                     f"互动最高：**{best_eng['title']}**（赞/藏 {best_eng['liked']}/{best_eng['collected']}，"
                     f"综合 {fmt(best_eng['combined'])}）。")
    lines.append("- 一个可能的解释：评分区间本身很窄"
                 f"（文字 {min(r['textScore'] for r in scored):.2f}–{max(r['textScore'] for r in scored):.2f}，"
                 f"图片 {min(r['imageScore'] for r in scored):.2f}–{max(r['imageScore'] for r in scored):.2f}），"
                 "而点赞/收藏更多由选题热度、推荐流量、发布时间等文案之外的因素决定；"
                 "这套分数目前更适合做「内容质量自检」，不宜当流量预测器。")
    lines.append("")
    lines.append("## 4. 全部帖子明细（按排期时间）")
    lines.append("")
    lines.append(_md_table(
        ["#", "日期", "标题", "文字", "图片", "综合", "赞", "藏", "评", "发布天数", "主页"],
        [[i, (r["scheduledAt"] or "")[:10], r["title"], fmt(r["textScore"]), fmt(r["imageScore"]),
          fmt(r["combined"]),
          r["liked"] if r["liked"] is not None else "—",
          r["collected"] if r["collected"] is not None else "—",
          r["comment"] if r["comment"] is not None else "—",
          fmt(r["ageDays"], 1),
          "✓" if r["live"] else "✗"]
         for i, r in enumerate(rows, 1)]
    ))
    lines.append("")
    if any(not r["live"] for r in rows):
        lines.append("主页不可见的记录：")
        for r in rows:
            if not r["live"]:
                lines.append(f"- `{r['runId']}` · {r['title']}（{r['scheduledAt'][:16]}）")
        lines.append("")
    lines.append("## 5. 怎么读这些数")
    lines.append("")
    lines.append("- **相关性 ≠ 因果**：样本只有 %d 篇，且发布时间集中在 11 天内；"
                 "点赞/收藏还会随时间继续涨，年龄校正是粗略修正。" % len(with_eng))
    lines.append("- 评审是单次 LLM 打分（temperature=0），同一篇重跑可能有 ±0.5 的抖动；"
                 "分数更适合做「相对排序」，不适合当绝对质量线。")
    lines.append("- 图片分只看了前 3 张（封面 + 2 张内页），并非整组 12 张的平均。")
    lines.append("- 互动数据是 2026-12-04 抓取时点的快照；之后赞/藏会继续变化。")
    lines.append("")
    lines.append("## 6. 复现")
    lines.append("")
    lines.append("```bash")
    lines.append("python3 ops/xhs_eval/evaluate.py --concurrency 4      # 文字 + 图片评审")
    lines.append("python3 ops/xhs_eval/metrics.py --pace 22            # 只读抓互动（约 14 分钟）")
    lines.append("python3 ops/xhs_eval/report.py                      # 汇总 + 相关性")
    lines.append("```")
    lines.append("")
    text = "\n".join(lines)
    (out_dir / "report.md").write_text(text, encoding="utf-8")
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description="汇总评分与互动，算相关性，出报告")
    ap.add_argument("--out", default=str(common.DEFAULT_OUT), help="数据目录（默认 var/eval/xhs-YYYYMMDD）")
    args = ap.parse_args()
    out_dir = Path(args.out).expanduser().resolve()
    rows = load_rows(out_dir)
    if not rows:
        raise SystemExit(f"{out_dir} 里没有 scores.json / posts，先跑 evaluate.py")
    corr = correlate(rows)
    scores_meta = common.load_json(out_dir / "scores.json") or {}
    metrics_meta = common.load_json(out_dir / "metrics.json") or {}

    write_csv(rows, out_dir / "table.csv")
    write_scatter(rows, out_dir / "scatter.svg")
    text = write_report(out_dir, rows, corr, scores_meta, metrics_meta)
    common.write_json_atomic(out_dir / "correlation.json", {"rows": rows, "correlation": corr})

    print(text[:4000])
    print(f"\n→ {out_dir / 'report.md'}\n→ {out_dir / 'table.csv'}\n→ {out_dir / 'scatter.svg'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
