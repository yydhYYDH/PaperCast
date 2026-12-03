#!/usr/bin/env python3
"""对「已经发过」的论文帖子跑两个 LLM 评审 Agent，落盘评分。

- 输入：`var/state/hf-daily-job/seen.json`（发帖台账）+ `var/runs/<runId>/publish/xiaohongshu/export/`
  里的 `publish_request.json`（实际发布的标题/正文/标签/图片顺序）；
- 评审：`judges.judge_text`（5 维加权）+ `judges.judge_images`（首 3 张，0.7/0.3/0.1）；
- 输出：`var/eval/<tag>/scores.json`，支持断点续跑（已有评分的帖子默认跳过）。

用法：
    python3 ops/xhs_eval/evaluate.py                 # 全量 39 篇，并发 4
    python3 ops/xhs_eval/evaluate.py --limit 2       # 先试两篇
    python3 ops/xhs_eval/evaluate.py --force         # 全部重评
    python3 ops/xhs_eval/evaluate.py --dry-run       # 只收集帖子，不调模型
"""

from __future__ import annotations

import argparse
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common  # noqa: E402
import judges  # noqa: E402

IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")
_NUM = re.compile(r"(\d+)")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%F %T')}] {msg}", flush=True)


def _read_text(path: Path) -> str:
    try:
        return path.read_text("utf-8").strip()
    except OSError:
        return ""


def _natural_key(name: str):
    return [int(t) if t.isdigit() else t for t in _NUM.split(name)]


def _pick_images(export_dir: Path, request: dict[str, Any]) -> list[Path]:
    """优先用 publish_request.json 里的 images（真实发布顺序）；没有就回退到 p*.jpg/p*.png。"""
    names = request.get("images") or []
    paths = [export_dir / str(n) for n in names]
    paths = [p for p in paths if p.is_file()]
    if paths:
        return paths
    cand = [
        p for p in export_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMG_EXT and p.name.lower() != "cover.jpg"
    ]
    return sorted(cand, key=lambda p: _natural_key(p.name))


def collect_posts(runs_dir: Path, state_dir: Path) -> list[dict[str, Any]]:
    """从发帖台账 + run 产物里还原「实际发出去的那一版」标题/正文/标签/图片。"""
    seen = common.load_json(state_dir / "seen.json") or {}
    papers = (seen.get("papers") or {}) if isinstance(seen, dict) else {}
    posts: list[dict[str, Any]] = []
    for arxiv_id, meta in papers.items():
        run_id = meta.get("runId") or ""
        run_dir = runs_dir / run_id
        conclusion = (run_dir / "publish" / "xiaohongshu" / "export")
        request = common.load_json(conclusion / "publish_request.json") or {}
        run_json = common.load_json(run_dir / "run.json") or {}

        title = str(request.get("title") or _read_text(conclusion / "title.txt") or meta.get("title") or "")
        content = str(request.get("content") or _read_text(conclusion / "content.txt") or "")
        tags = request.get("tags")
        if not isinstance(tags, list) or not tags:
            raw_tags = _read_text(conclusion / "tags.txt")
            tags = [t for t in re.split(r"[\s,，]+", raw_tags) if t]
        tags = [str(t) for t in tags]
        images = _pick_images(conclusion, request)

        posts.append(
            {
                "arxivId": arxiv_id,
                "runId": run_id,
                "runTitle": run_json.get("title") or "",
                "publishedTitle": title,
                "content": content,
                "contentChars": len(content),
                "tags": tags,
                "scheduledAt": meta.get("scheduledAt") or "",
                "recordedAt": meta.get("recordedAt"),
                "images": [str(p) for p in images],
                "imageCount": len(images),
                "hasRequestJson": bool(request),
            }
        )
    posts.sort(key=lambda p: (p.get("scheduledAt") or "", p.get("runId") or ""))
    return posts


def _load_state(out_dir: Path) -> dict[str, Any]:
    state = common.load_json(out_dir / "scores.json") or {}
    if not isinstance(state.get("posts"), list):
        state["posts"] = []
    return state


def _save_state(out_dir: Path, state: dict[str, Any], lock: threading.Lock) -> None:
    with lock:
        state["updatedAt"] = datetime.now().astimezone().isoformat()
        common.write_json_atomic(out_dir / "scores.json", state)


def evaluate_post(cfg: common.LLMConfig, post: dict[str, Any], text_weight: float) -> dict[str, Any]:
    record: dict[str, Any] = {
        "arxivId": post["arxivId"],
        "runId": post["runId"],
        "publishedTitle": post["publishedTitle"],
        "scheduledAt": post["scheduledAt"],
        "contentChars": post["contentChars"],
        "imageCount": post["imageCount"],
        "imageFiles": [Path(p).name for p in post["images"]],
        "model": cfg.model,
    }
    t0 = time.time()
    try:
        record["text"] = judges.judge_text(cfg, post["publishedTitle"], post["content"], post["tags"])
    except Exception as exc:  # noqa: BLE001
        record["text"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        record["image"] = judges.judge_images(cfg, [Path(p) for p in post["images"]])
    except Exception as exc:  # noqa: BLE001
        record["image"] = {"error": f"{type(exc).__name__}: {exc}"}

    text_score = (record.get("text") or {}).get("weighted")
    image_score = (record.get("image") or {}).get("weighted")
    record["textScore"] = text_score
    record["imageScore"] = image_score
    record["combined"] = judges.combined_score(text_score, image_score, text_weight)
    record["elapsedSec"] = round(time.time() - t0, 1)
    return record


def _done(record: dict[str, Any]) -> bool:
    return bool((record.get("text") or {}).get("scores")) and bool((record.get("image") or {}).get("images"))


def run(out_dir: Path, concurrency: int, limit: int | None, force: bool, dry_run: bool,
        text_weight: float, cfg: common.LLMConfig | None) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    log(f"台账目录 {common.HF_STATE_DIR}")
    log(f"run 目录  {common.RUNS_DIR}")
    posts = collect_posts(common.RUNS_DIR, common.HF_STATE_DIR)
    log(f"历史发帖记录：{len(posts)} 篇")
    if limit is not None:
        posts = posts[:limit]

    if dry_run:
        for i, p in enumerate(posts, 1):
            log(f"  [{i}] {p['scheduledAt'][:16]} {p['runId']} {p['imageCount']} 张图 "
                f"{p['contentChars']} 字 · {p['publishedTitle']}")
        return 0

    if cfg is None:
        cfg = common.resolve_llm()
    log(f"评审模型：{cfg.model} @ {cfg.base_url}（{cfg.source}）")

    state = _load_state(out_dir)
    by_run = {r.get("runId"): r for r in state["posts"]}
    todo = [p for p in posts if force or not _done(by_run.get(p["runId"]) or {})]
    log(f"待评审 {len(todo)} 篇（已有评分 {len(state['posts']) - len(todo) if len(state['posts']) > len(todo) else 0} 篇，"
        f"并发 {concurrency}）")
    if not todo:
        log("没有要评的，退出。")
        return 0

    state.update(
        {
            "generatedAt": datetime.now().astimezone().isoformat(),
            "model": cfg.model,
            "baseUrl": cfg.base_url,
            "readOnlySource": "var/runs/<runId>/publish/xiaohongshu/export/publish_request.json",
            "weights": {
                "text": {k: v["weight"] for k, v in judges.TEXT_DIMENSIONS.items()},
                "imagePosition": list(judges.IMAGE_POSITION_WEIGHTS),
                "combined": {"text": text_weight, "image": round(1 - text_weight, 4)},
            },
        }
    )
    lock = threading.Lock()
    _save_state(out_dir, state, lock)

    started = time.time()
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        futures = {pool.submit(evaluate_post, cfg, p, text_weight): p for p in todo}
        done = 0
        for fut in as_completed(futures):
            post = futures[fut]
            done += 1
            try:
                record = fut.result()
            except Exception as exc:  # noqa: BLE001
                log(f"  [{done}/{len(todo)}] ✗ {post['runId']}：{type(exc).__name__}: {exc}")
                continue
            with lock:
                state["posts"] = [r for r in state["posts"] if r.get("runId") != record["runId"]]
                state["posts"].append(record)
                state["posts"].sort(key=lambda r: r.get("scheduledAt") or "")
            _save_state(out_dir, state, lock)
            log(
                f"  [{done}/{len(todo)}] {record['publishedTitle'][:32]} · "
                f"文字 {record['textScore']} / 图片 {record['imageScore']} / 综合 {record['combined']} "
                f"({record['elapsedSec']}s)"
            )

    log(f"完成 {len(todo)} 篇，用时 {time.time() - started:.0f}s → {out_dir / 'scores.json'}")
    ok_text = sum(1 for r in state["posts"] if (r.get("text") or {}).get("scores"))
    ok_img = sum(1 for r in state["posts"] if (r.get("image") or {}).get("images"))
    log(f"成功：文字 {ok_text} / 图片 {ok_img} / 共 {len(state['posts'])}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="用 wb-deepseek 评审历史小红书论文帖（文字 + 图片）")
    ap.add_argument("--out", default=str(common.DEFAULT_OUT), help="输出目录（默认 var/eval/xhs-YYYYMMDD）")
    ap.add_argument("--concurrency", type=int, default=4, help="并发评审数（默认 4）")
    ap.add_argument("--limit", type=int, default=None, help="只评前 N 篇（调试用）")
    ap.add_argument("--force", action="store_true", help="忽略 scores.json 缓存全部重评")
    ap.add_argument("--dry-run", action="store_true", help="只收集并打印帖子，不调模型")
    ap.add_argument("--text-weight", type=float, default=0.6, help="综合分里文字权重（默认 0.6）")
    ap.add_argument("--model", default=None, help="覆盖模型 id（默认 group/wb-deepseek）")
    ap.add_argument("--base-url", default=None, help="覆盖模型 API 地址")
    args = ap.parse_args()

    cfg = None
    if not args.dry_run:
        cfg = common.resolve_llm()
        if args.model:
            cfg.model = args.model
        if args.base_url:
            cfg.base_url = args.base_url.rstrip("/")

    return run(
        Path(args.out).expanduser().resolve(),
        args.concurrency,
        args.limit,
        args.force,
        args.dry_run,
        args.text_weight,
        cfg,
    )


if __name__ == "__main__":
    raise SystemExit(main())
