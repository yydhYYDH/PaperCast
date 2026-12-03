"""两个评审 Agent：文字评审（5 维加权）+ 图片评审（首 3 张，按位置衰减加权）。

文字维度与权重（满分 10，权重和为 1）：
    novelty      新颖性   0.25
    hook         吸引力   0.25
    narrative    叙事性   0.20
    density      信息密度 0.20
    credibility  可信度   0.10

图片只评「美观程度」，只送**实际发布顺序的前 3 张**（第 1 张是封面），
位置权重按需求固定为 0.7 / 0.3 / 0.1，再按实际张数归一化：
    image = Σ(w_i × score_i) / Σ(w_i)
"""

from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

from PIL import Image

import common

TEXT_DIMENSIONS: dict[str, dict[str, Any]] = {
    "novelty": {"label": "新颖性", "weight": 0.25,
                "rubric": "选题/结论是否有信息增量，是否给出反直觉发现；复述摘要、老生常谈要低分。"},
    "hook": {"label": "吸引力", "weight": 0.25,
             "rubric": "标题 + 开头两句能否让 AI 研究者/工程师想点开并读下去；有没有具体冲突、数字或反常识钩子。"},
    "narrative": {"label": "叙事性", "weight": 0.20,
                  "rubric": "结构、节奏、起承转合是否顺；像在讲一件事，而不是堆术语/罗列段落。"},
    "density": {"label": "信息密度", "weight": 0.20,
                "rubric": "具体机制、数字、实验结论、可操作启示的密度；空话、口号、泛泛而谈要低分。"},
    "credibility": {"label": "可信度", "weight": 0.10,
                    "rubric": "表述是否克制、有依据；数字与结论能否被论文事实支撑；夸大、标题党、无依据断言要低分。"},
}

TEXT_WEIGHTS = {k: v["weight"] for k, v in TEXT_DIMENSIONS.items()}

#: 第 1/2/3 张图的位置权重（需求给定），使用时按实际张数归一化
IMAGE_POSITION_WEIGHTS = (0.7, 0.3, 0.1)

TEXT_SYSTEM = (
    "你是小红书「AI 论文解读」账号的资深内容主编，评审风格严格、可复现。"
    "只输出 JSON，不要 markdown 代码围栏，不要额外解释。"
)

IMAGE_SYSTEM = (
    "你是小红书图文的视觉设计评审，只评画面设计，不评论文内容。"
    "只输出 JSON，不要 markdown 代码围栏，不要额外解释。"
)


def _text_prompt(title: str, content: str, tags: list[str]) -> str:
    dims = "\n".join(
        f"{i}. {key} {meta['label']}：{meta['rubric']}"
        for i, (key, meta) in enumerate(TEXT_DIMENSIONS.items(), 1)
    )
    score_example = ", ".join(f'"{k}": <number>' for k in TEXT_DIMENSIONS)
    reason_example = ", ".join(f'"{k}": "<一句话>"' for k in TEXT_DIMENSIONS)
    return f"""请评审下面这条小红书图文笔记（标题、正文、话题标签均为实际发布内容）。

【标题】{title}
【正文】
{content}
【话题标签】{'、'.join(tags) if tags else '（无）'}

按以下 5 个维度各打 1–10 分（允许 0.5 步进，10 = 同类顶级）：
{dims}

输出严格 JSON（scores 的 5 个键必须齐全且为数字）：
{{"scores": {{{score_example}}}, "reasons": {{{reason_example}}}, "summary": "<一句话总评>"}}
其中 reasons 每项是一句话依据。"""


def _image_prompt(n: int) -> str:
    return f"""下面按**实际发布顺序**给出这条小红书笔记的前 {n} 张配图（第 1 张就是封面）。
请只从「美观程度」给每张图打 1–10 分（允许 0.5 步进；10 = 设计精致、在小红书信息流里很抓眼）。

评分时综合考虑：构图与视觉重心、配色与对比、字体与排版层级、留白与呼吸感、
图片清晰度与整体质感、封面在信息流里的点击吸引力。不要评价论文内容本身，只评画面设计。

输出严格 JSON：
{{"images": [{{"index": 1, "score": <number>, "reason": "<一句话>"}}, ...],
  "summary": "<一句话总评>"}}
images 数组必须按顺序包含 {n} 项。"""


def _image_data_url(path: Path, max_width: int = 720, quality: int = 85) -> tuple[str, dict[str, Any]]:
    """把图缩到 720px 宽再转 data URL（控 token，也保持足够可判断的细节）。"""
    im = Image.open(path).convert("RGB")
    original = im.size
    if im.width > max_width:
        im = im.resize((max_width, round(im.height * max_width / im.width)), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}", {
        "path": str(path),
        "name": path.name,
        "originalSize": list(original),
        "sentSize": list(im.size),
        "sentBytes": len(buf.getvalue()),
    }


def _validate_text_scores(obj: dict) -> dict:
    scores = obj.get("scores")
    if not isinstance(scores, dict):
        raise ValueError("缺少 scores 对象")
    out = {}
    for key in TEXT_DIMENSIONS:
        if key not in scores:
            raise ValueError(f"scores 缺少 {key}")
        out[key] = common.clamp_score(scores[key], 1.0, 10.0)
    reasons = obj.get("reasons") if isinstance(obj.get("reasons"), dict) else {}
    return {
        "scores": out,
        "reasons": {k: str(reasons.get(k, ""))[:400] for k in TEXT_DIMENSIONS},
        "summary": str(obj.get("summary") or "")[:400],
    }


def judge_text(cfg: common.LLMConfig, title: str, content: str, tags: list[str]) -> dict[str, Any]:
    """文字评审 Agent：返回 scores / reasons / weighted。失败抛 RuntimeError。"""
    prompt = _text_prompt(title, content, tags)
    last = ""
    for attempt in range(1, 4):
        messages = [{"role": "system", "content": TEXT_SYSTEM}, {"role": "user", "content": prompt}]
        if last:
            messages.append({"role": "user", "content": f"上次输出有问题（{last}），请只输出严格 JSON。"})
        raw = common.chat(cfg, messages, max_tokens=3000, temperature=0.0, timeout=300)
        try:
            parsed = common.extract_json(raw)
            data = _validate_text_scores(parsed)
            data["weighted"] = round(
                sum(data["scores"][k] * w for k, w in TEXT_WEIGHTS.items()), 2
            )
            data["raw"] = raw[:6000]
            return data
        except ValueError as exc:  # 格式不对就纠正重试
            last = str(exc)
            continue
    raise RuntimeError(f"文字评审连续 3 次输出不合法：{last}")


def judge_images(cfg: common.LLMConfig, image_paths: list[Path]) -> dict[str, Any]:
    """图片评审 Agent：只送前 3 张，逐张打美观分，按 0.7/0.3/0.1 归一化加权。"""
    paths = list(image_paths)[:3]
    if not paths:
        raise RuntimeError("没有可评审的图片")

    content: list[dict[str, Any]] = [{"type": "text", "text": _image_prompt(len(paths))}]
    metas: list[dict[str, Any]] = []
    for i, path in enumerate(paths, 1):
        data_url, meta = _image_data_url(path)
        metas.append(meta)
        content.append({"type": "text", "text": f"第 {i} 张（{'封面' if i == 1 else f'第 {i} 张'}）："})
        content.append({"type": "image_url", "image_url": {"url": data_url}})

    messages = [{"role": "system", "content": IMAGE_SYSTEM}, {"role": "user", "content": content}]
    last = ""
    for attempt in range(1, 4):
        raw = common.chat(cfg, messages, max_tokens=2500, temperature=0.0, timeout=360)
        try:
            parsed = common.extract_json(raw)
            items = parsed.get("images")
            if not isinstance(items, list) or len(items) < len(paths):
                raise ValueError(f"images 数组不足 {len(paths)} 项")
            cleaned = []
            for idx, item in enumerate(items[: len(paths)], 1):
                if not isinstance(item, dict):
                    raise ValueError(f"images[{idx}] 不是对象")
                cleaned.append(
                    {
                        "index": idx,
                        "score": common.clamp_score(item.get("score"), 1.0, 10.0),
                        "reason": str(item.get("reason") or "")[:300],
                    }
                )
            weights = [IMAGE_POSITION_WEIGHTS[i] for i in range(len(cleaned))]
            weighted = round(
                sum(w * it["score"] for w, it in zip(weights, cleaned)) / sum(weights), 2
            )
            return {
                "images": cleaned,
                "positionWeights": weights,
                "normalizedWeights": [round(w / sum(weights), 4) for w in weights],
                "weighted": weighted,
                "summary": str(parsed.get("summary") or "")[:400],
                "imageMeta": metas,
                "raw": raw[:6000],
            }
        except ValueError as exc:
            last = str(exc)
            # 把纠正提示追加进对话再试
            messages = messages + [
                {"role": "user", "content": f"上次输出有问题（{last}），请只输出严格 JSON，images 数组要有 {len(paths)} 项。"}
            ]
            continue
    raise RuntimeError(f"图片评审连续 3 次输出不合法：{last}")


def combined_score(text_score: float | None, image_score: float | None, text_weight: float = 0.6) -> float | None:
    """文字/图片综合分（默认文字 0.6 + 图片 0.4；缺一项就返回另一项）。"""
    if text_score is None and image_score is None:
        return None
    if text_score is None:
        return round(image_score, 2)
    if image_score is None:
        return round(text_score, 2)
    return round(text_weight * text_score + (1 - text_weight) * image_score, 2)
