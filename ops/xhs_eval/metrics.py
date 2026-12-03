#!/usr/bin/env python3
"""只读抓取历史帖子的互动数据（点赞 / 收藏 / 评论 / 分享）。

数据来源：本机 xiaohongshu-mcp（`http://127.0.0.1:18060`）的两条**只读**路由：

1. `GET  /api/v1/user/me`        —— 自己的主页 feed 列表（含 note id / xsec_token / 点赞数）；
2. `POST /api/v1/feeds/detail`   —— 单条笔记详情（含点赞、收藏、评论、分享、发布时间）。

**只读，不发布、不排期、不点赞、不评论。** 每次调用都会真开一个浏览器会话，
MCP 侧有访问预算（默认 30 会话 / 10 分钟，见 docs/xhs-account-safety.md），
所以这里默认按 `--pace 22` 秒一篇慢慢抓，并按 `metrics.json` 断点续抓。

用法：
    python3 ops/xhs_eval/metrics.py                # 默认输出到 var/eval/xhs-YYYYMMDD/metrics.json
    python3 ops/xhs_eval/metrics.py --pace 25
    python3 ops/xhs_eval/metrics.py --days 30 --force
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import common  # noqa: E402

MCP_BASE = os.environ.get("XHS_MCP_BASE", "http://127.0.0.1:18060").rstrip("/")
UA = "papercast-xhs-eval/1.0"
PUNCT = re.compile(r"[\s\u3000·，。！？、；：\"'“”‘’（）()【】\[\]<>《》~!@#$%^&*_+=|\\/—–-]+")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%F %T')}] {msg}", flush=True)


def _http(method: str, path: str, body: dict | None = None, timeout: float = 180.0) -> tuple[int, bytes]:
    url = f"{MCP_BASE}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "User-Agent": UA},
        method=method,
    )
    try:
        with common._opener(url).open(req, timeout=timeout) as resp:  # noqa: SLF001 — 复用绕代理的 opener
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def mcp_json(method: str, path: str, body: dict | None = None, *, timeout: float = 180.0,
             retries: int = 3) -> dict:
    """调 MCP，返回 JSON body；429 按预算限流处理（等 90s 再试）。"""
    last = ""
    for attempt in range(1, retries + 1):
        status, raw = _http(method, path, body, timeout=timeout)
        if status == 200:
            try:
                return json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                last = f"JSON 解析失败：{exc}"
        elif status == 429:
            last = "429 访问预算用尽"
            log("  ⚠️ MCP 429（浏览器会话预算用尽），等 90 秒再试…")
            time.sleep(90)
            continue
        else:
            last = f"HTTP {status}: {raw.decode('utf-8', 'replace')[:240]}"
            if status not in (500, 502, 503, 504):
                break
        if attempt < retries:
            time.sleep(min(3 * attempt, 15))
    raise RuntimeError(f"{method} {path} 失败：{last}")


# --------------------------------------------------------------------------- #
# 台账：哪些论文是「发过的」
# --------------------------------------------------------------------------- #


def load_posts(days: int) -> list[dict[str, Any]]:
    """从 HF 每日任务台账读取已发论文（含 runId / arXiv id / 标题 / 排期时间）。"""
    seen = common.load_json(common.HF_STATE_DIR / "seen.json") or {}
    papers = (seen.get("papers") or {}) if isinstance(seen, dict) else {}
    cutoff = datetime.now().astimezone() - timedelta(days=days)
    out: list[dict[str, Any]] = []
    for arxiv_id, meta in papers.items():
        scheduled = str(meta.get("scheduledAt") or "")
        try:
            when = datetime.fromisoformat(scheduled)
        except ValueError:
            when = None
        if when is not None and when < cutoff:
            continue
        out.append(
            {
                "arxivId": arxiv_id,
                "runId": meta.get("runId") or "",
                "title": meta.get("title") or "",
                "scheduledAt": scheduled,
                "recordedAt": meta.get("recordedAt"),
            }
        )
    out.sort(key=lambda p: p.get("scheduledAt") or "")
    return out


def _norm(title: str) -> str:
    return PUNCT.sub("", (title or "")).lower()


def match_feeds(posts: list[dict[str, Any]], feeds: list[dict[str, Any]]) -> tuple[list[dict], list[dict]]:
    """按标题把台账论文对到主页笔记。先精确、再归一化（去标点/空白）。"""
    by_exact: dict[str, dict] = {}
    by_norm: dict[str, dict] = {}
    for f in feeds:
        card = f.get("noteCard") or {}
        t = card.get("displayTitle") or ""
        if t:
            by_exact.setdefault(t, f)
            by_norm.setdefault(_norm(t), f)

    matched: list[dict] = []
    missing: list[dict] = []
    for p in posts:
        title = p.get("title") or ""
        feed = by_exact.get(title)
        kind = "exact"
        if feed is None:
            feed = by_norm.get(_norm(title))
            kind = "normalized"
        if feed is None:
            missing.append({**p, "reason": "主页 60 条笔记里没有这个标题（可能没发出去/已删除）"})
            continue
        card = feed.get("noteCard") or {}
        interact = card.get("interactInfo") or {}
        matched.append(
            {
                **p,
                "matchType": kind,
                "matchedTitle": card.get("displayTitle") or title,
                "noteId": feed.get("id") or "",
                "xsecToken": feed.get("xsecToken") or "",
                "profileLiked": _int(interact.get("likedCount")),
                "coverUrl": ((card.get("cover") or {}).get("urlDefault")
                             or (card.get("cover") or {}).get("url")
                             or ""),
            }
        )
    return matched, missing


def _int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# 抓取
# --------------------------------------------------------------------------- #


def fetch_profile() -> dict[str, Any]:
    log("GET /api/v1/user/me（只读，开一次浏览器）…")
    t0 = time.time()
    body = mcp_json("GET", "/api/v1/user/me")
    data = ((body.get("data") or {}).get("data") or {}) if isinstance(body, dict) else {}
    if not data.get("feeds"):
        raise RuntimeError(f"主页数据为空：{json.dumps(body, ensure_ascii=False)[:300]}")
    info = data.get("userBasicInfo") or {}
    log(f"  账号 {info.get('nickname')} / redId {info.get('redId')} / "
        f"主页笔记 {len(data['feeds'])} 条（{time.time() - t0:.1f}s）")
    return {
        "nickname": info.get("nickname") or "",
        "redId": info.get("redId") or "",
        "interactions": data.get("interactions") or [],
        "feedsCount": len(data["feeds"]),
        "raw": data,
    }


def fetch_detail(note_id: str, xsec_token: str) -> dict[str, Any]:
    body = mcp_json(
        "POST",
        "/api/v1/feeds/detail",
        {"feed_id": note_id, "xsec_token": xsec_token},
        timeout=240,
    )
    note = (((body.get("data") or {}).get("data") or {}).get("note") or {}) if isinstance(body, dict) else {}
    if not note:
        raise RuntimeError(f"详情为空：{json.dumps(body, ensure_ascii=False)[:300]}")
    interact = note.get("interactInfo") or {}
    ts = note.get("time")
    published_at = ""
    if isinstance(ts, (int, float)) and ts > 0:
        published_at = datetime.fromtimestamp(ts / 1000).astimezone().isoformat()
    return {
        "noteId": note.get("noteId") or note_id,
        "title": note.get("title") or "",
        "descChars": len(note.get("desc") or ""),
        "publishedAt": published_at,
        "liked": _int(interact.get("likedCount")),
        "collected": _int(interact.get("collectedCount")),
        "comment": _int(interact.get("commentCount")),
        "shared": _int(interact.get("sharedCount")),
        "rawInteract": interact,
    }


def run(out_dir: Path, days: int, pace: float, force: bool, limit: int | None) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    metrics_path = out_dir / "metrics.json"
    old = common.load_json(metrics_path) or {}
    old_posts: dict[str, Any] = old.get("posts") or {}
    if force:
        old_posts = {}

    log(f"MCP={MCP_BASE} · 输出 {metrics_path}")
    profile = fetch_profile()
    common.write_json_atomic(out_dir / "profile.json", profile)

    posts = load_posts(days=days)
    log(f"台账里过去 {days} 天的论文：{len(posts)} 篇")
    matched, missing = match_feeds(posts, profile["raw"].get("feeds") or [])
    log(f"主页能对上的：{len(matched)} 篇；对不上：{len(missing)} 篇")
    for m in missing:
        log(f"  ✗ {m['title']}（{m['runId']}）")

    if limit is not None:
        matched = matched[:limit]

    result_posts: dict[str, Any] = dict(old_posts)
    todo = [m for m in matched if force or m["runId"] not in result_posts]
    log(f"需要抓详情：{len(todo)} 篇（已有缓存 {len(result_posts)} 篇）")
    if not todo:
        log("没有要抓的，退出。")
    start = time.time()
    for i, m in enumerate(todo, 1):
        t0 = time.time()
        try:
            detail = fetch_detail(m["noteId"], m["xsecToken"])
        except Exception as exc:  # noqa: BLE001
            log(f"  [{i}/{len(todo)}] ✗ {m['title']}：{type(exc).__name__}: {exc}")
            result_posts[m["runId"]] = {**m, "error": f"{type(exc).__name__}: {exc}", "fetchedAt": int(time.time())}
            common.write_json_atomic(metrics_path, _summary(out_dir, profile, result_posts, missing, pace))
            continue

        result_posts[m["runId"]] = {
            **m,
            **detail,
            "url": f"https://www.xiaohongshu.com/explore/{m['noteId']}?xsec_token={m['xsecToken']}",
            "fetchedAt": int(time.time()),
        }
        common.write_json_atomic(metrics_path, _summary(out_dir, profile, result_posts, missing, pace))
        elapsed = time.time() - t0
        log(f"  [{i}/{len(todo)}] {detail.get('title')} · 赞 {detail.get('liked')} / 藏 "
            f"{detail.get('collected')} / 评 {detail.get('comment')} / 分享 {detail.get('shared')} "
            f"({elapsed:.1f}s，已用 {time.time() - start:.0f}s)")

        # 访问预算：按「上一条完成 → 下一条开始」的周期节流
        if i < len(todo):
            sleep_for = max(0.0, pace - elapsed)
            if sleep_for > 0:
                time.sleep(sleep_for)

    summary = _summary(out_dir, profile, result_posts, missing, pace)
    common.write_json_atomic(metrics_path, summary)
    ok = sum(1 for p in result_posts.values() if p.get("liked") is not None and not p.get("error"))
    log(f"完成：抓到 {ok} 篇详情，{len(missing)} 篇主页不可见。→ {metrics_path}")
    return 0


def _summary(out_dir: Path, profile: dict[str, Any], posts: dict[str, Any],
             missing: list[dict], pace: float) -> dict[str, Any]:
    return {
        "generatedAt": datetime.now().astimezone().isoformat(),
        "mcpBase": MCP_BASE,
        "paceSec": pace,
        "readOnly": True,
        "note": "只读抓取：GET /api/v1/user/me + POST /api/v1/feeds/detail；未发布/未排期/未点赞/未评论。",
        "account": {
            "nickname": profile.get("nickname"),
            "redId": profile.get("redId"),
            "interactions": profile.get("interactions"),
            "feedsCount": profile.get("feedsCount"),
        },
        "posts": posts,
        "unmatched": missing,
        "outDir": str(out_dir),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="只读抓取小红书历史帖子的互动数据")
    ap.add_argument("--out", default=str(common.DEFAULT_OUT), help="输出目录（默认 var/eval/xhs-YYYYMMDD）")
    ap.add_argument("--days", type=int, default=30, help="只看最近 N 天台账（默认 30）")
    ap.add_argument("--pace", type=float, default=22.0,
                    help="每篇详情之间的节流秒数（默认 22；MCP 预算 30 会话/10 分钟）")
    ap.add_argument("--force", action="store_true", help="忽略 metrics.json 缓存全部重抓")
    ap.add_argument("--limit", type=int, default=None, help="只抓前 N 篇（调试用）")
    args = ap.parse_args()
    return run(Path(args.out).expanduser().resolve(), args.days, args.pace, args.force, args.limit)


if __name__ == "__main__":
    raise SystemExit(main())
