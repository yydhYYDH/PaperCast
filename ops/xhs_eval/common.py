"""xhs_eval 共用工具：路径约定、LLM 配置、OpenAI 兼容调用、JSON 读写。

模型走 **DSH 默认的 wb-deepseek**（Magpie 本机网关）：

    http://127.0.0.1:3425/v1  ·  model=group/wb-deepseek  ·  key=MAGPIE_GATEWAY_KEY

key 不在仓库里落盘：优先读环境变量，其次读 `~/.dsh/.env`（DSH 自己的凭据文件，工作区外）。
本机网关不可用/没 key 时，退回 papercast 后端 `.env` 里的 LLM_BASE_URL / LLM_MODEL / LLM_API_KEY
（同一模型的远端中转），所以换机器也能跑。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

WS = Path(__file__).resolve().parents[2]
RUNS_DIR = Path(os.environ.get("PAPERCAST_DATA_DIR", WS / "var" / "runs"))
HF_STATE_DIR = Path(os.environ.get("HF_JOB_STATE_DIR", WS / "var" / "state" / "hf-daily-job"))
EVAL_ROOT = Path(os.environ.get("XHS_EVAL_DIR", WS / "var" / "eval"))
DEFAULT_OUT = EVAL_ROOT / time.strftime("xhs-%Y%m%d")

#: DSH 默认路由（见 ~/.dsh/profiles/web/cordis.patch.yml 的 magpie provider）
DSH_GATEWAY_BASE = "http://127.0.0.1:3425/v1"
DSH_MODEL = "group/wb-deepseek"
DSH_ENV_FILE = Path.home() / ".dsh" / ".env"
PAPERCAST_ENV_FILE = WS / "apps" / "papercast-server" / ".env"


def read_env_file(path: Path) -> dict[str, str]:
    """读最简单的 KEY=VALUE .env（容忍注释/空行/引号）。读不到返回空表。"""
    out: dict[str, str] = {}
    try:
        text = path.read_text("utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            out[k] = v
    return out


class LLMConfig:
    def __init__(self, base_url: str, model: str, api_key: str, source: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.source = source

    def __repr__(self) -> str:
        return f"LLMConfig(model={self.model!r}, base={self.base_url!r}, source={self.source})"


def resolve_llm() -> LLMConfig:
    """按「DSH 本机网关 → papercast .env」的顺序解析模型配置。"""
    # 1) 显式覆盖（调试/换模型用）
    base = (os.environ.get("XHS_EVAL_LLM_BASE") or "").strip()
    model = (os.environ.get("XHS_EVAL_LLM_MODEL") or "").strip()
    key = (os.environ.get("XHS_EVAL_LLM_KEY") or "").strip()
    if base and key:
        return LLMConfig(base, model or DSH_MODEL, key, "env:XHS_EVAL_*")

    # 2) DSH 本机 Magpie 网关（默认）
    dsh_env = read_env_file(DSH_ENV_FILE)
    dsh_key = (os.environ.get("MAGPIE_GATEWAY_KEY") or dsh_env.get("MAGPIE_GATEWAY_KEY") or "").strip()
    if dsh_key:
        return LLMConfig(
            (base or os.environ.get("DSH_LLM_BASE_URL") or DSH_GATEWAY_BASE),
            model or os.environ.get("DSH_LLM_MODEL") or DSH_MODEL,
            key or dsh_key,
            "dsh-gateway",
        )

    # 3) papercast 后端同一模型的远端中转
    pc = read_env_file(PAPERCAST_ENV_FILE)
    pc_key = (pc.get("LLM_API_KEY") or "").strip()
    if pc_key:
        return LLMConfig(
            (base or pc.get("LLM_BASE_URL") or "https://yiguzhaojin.cn/llm/v1"),
            model or pc.get("LLM_MODEL") or DSH_MODEL,
            key or pc_key,
            "papercast-.env",
        )

    raise SystemExit(
        "找不到可用的模型凭据：设 MAGPIE_GATEWAY_KEY（或 XHS_EVAL_LLM_BASE/XHS_EVAL_LLM_KEY），"
        f"或确认 {PAPERCAST_ENV_FILE} 里有 LLM_API_KEY。"
    )


def _is_local(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def _opener(url: str) -> urllib.request.OpenerDirector:
    """本机网关不走环境代理（环境里有 all_proxy 时 urllib 会把它套到 127.0.0.1 上）。"""
    if _is_local(url):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def _request(
    method: str,
    url: str,
    body: dict | None = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> tuple[int, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with _opener(url).open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def chat(
    cfg: LLMConfig,
    messages: list[dict],
    *,
    max_tokens: int = 3000,
    temperature: float = 0.0,
    timeout: float = 300.0,
    retries: int = 3,
) -> str:
    """调 /chat/completions，返回 assistant content。失败重试后抛出 RuntimeError。"""
    url = f"{cfg.base_url}/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg.api_key}",
        "User-Agent": "papercast-xhs-eval/1.0",
    }
    payload = {
        "model": cfg.model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    last_err = "unknown"
    for attempt in range(1, retries + 1):
        try:
            status, raw = _request("POST", url, payload, headers=headers, timeout=timeout)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        else:
            if status == 200:
                try:
                    data = json.loads(raw.decode("utf-8"))
                    return (data["choices"][0]["message"].get("content") or "").strip()
                except Exception as exc:  # noqa: BLE001
                    last_err = f"响应解析失败：{type(exc).__name__}: {exc}"
            else:
                text = raw.decode("utf-8", "replace")[:400]
                last_err = f"HTTP {status}: {text}"
                if status not in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"模型调用失败（不重试）：{last_err}")
        if attempt < retries:
            time.sleep(min(2 ** attempt, 20))
    raise RuntimeError(f"模型调用失败（重试 {retries} 次）：{last_err}")


_FENCE = re.compile(r"```(?:json)?\s*(.+?)```", re.S)


def extract_json(text: str) -> dict:
    """从模型输出里抠 JSON（容忍 markdown 围栏和前后解释）。"""
    if not text:
        raise ValueError("模型返回空内容")
    t = text.strip()
    m = _FENCE.search(t)
    if m:
        t = m.group(1).strip()
    try:
        obj = json.loads(t)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = t.find(opener), t.rfind(closer)
        if i >= 0 and j > i:
            try:
                obj = json.loads(t[i : j + 1])
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                return obj
            if isinstance(obj, list):  # 有些模型会直接回数组
                return {"items": obj}
    raise ValueError(f"模型输出不是合法 JSON：{t[:240]}")


def write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def clamp_score(value, lo: float = 0.0, hi: float = 10.0) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"不是数字：{value!r}")
    return round(max(lo, min(hi, v)), 2)
