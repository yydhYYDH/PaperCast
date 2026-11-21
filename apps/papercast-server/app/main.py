"""PaperCast 后端：FastAPI 应用（实现前端 papercast 已声明的 /api/runs 契约）。"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from . import direct_publish as direct_publish_mod
from . import media_select as media_select_mod
from . import ops as ops_mod
from . import platforms as platforms_mod
from .modules import cards_deck
from .modules import publish as publish_mod
from .channels import routes as channels_routes
from .chat_api import router as chat_router
from .config_api import router as config_router
from .config import settings
from .hf_daily_api import router as hf_daily_router
from .interactions import router as interactions_router
from .skills_api import router as skills_router
from .styles_api import router as styles_router
from .models import CreateRunRequest, GateRequest, PaperRun, SourceInput, new_run
from .pipeline import Pipeline
from .store import RunStore

VERSION = "0.1.0"
STARTED_AT = time.time()

store = RunStore(settings.data_dir, settings.upload_dir)
pipeline = Pipeline(store, settings)


@asynccontextmanager
async def lifespan(app: FastAPI):
    store.load_all()
    yield


app = FastAPI(title="PaperCast API", version=VERSION, lifespan=lifespan)
# 投递渠道层（app/channels/）：GET /api/channels
app.include_router(channels_routes.router)
app.include_router(config_router)
app.include_router(chat_router)
# 互动（P1）：GET /api/interactions（只读）、POST /api/interactions/draft（只起草，不发送）
app.include_router(interactions_router)
# 技能目录（个性化层）：GET /api/skills、GET /api/skills/{name}（只读 SKILL.md）
app.include_router(skills_router)
# 文章风格清单：GET /api/styles（平台 × 讲述者人格，给风格页直接展示）
app.include_router(styles_router)
# HuggingFace Daily Papers：GET /api/hf-daily（当日/指定日期的每日论文 → arXiv 链接）
app.include_router(hf_daily_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allow_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def fail(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    """统一错误格式：{ error: { code, message, details } }"""
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message, "details": details}})


# --------------------------------------------------------------------------- #
# 契约：/api/runs
# --------------------------------------------------------------------------- #

@app.post("/api/runs")
async def create_run(req: CreateRunRequest) -> PaperRun:
    src = req.source
    if src.kind in ("pdf", "latex"):
        if store.upload_path(src.value) is None and not Path(src.value).expanduser().exists():
            raise HTTPException(status_code=400, detail=f"上传不存在或已过期：{src.value}")
    if src.kind == "arxiv" and not src.value.strip():
        raise HTTPException(status_code=400, detail="arXiv 标识为空")
    if src.kind in ("zhihu", "url"):
        if not src.value.strip().startswith("http"):
            raise HTTPException(status_code=400, detail="zhihu/url 源需要一条 http(s) 链接（如 https://zhuanlan.zhihu.com/p/xxx）")

    title = (src.title or "").strip()
    if not title:
        up = store.upload_meta(src.value) if src.kind in ("pdf", "latex") else {}
        title = up.get("filename") or (f"arXiv {src.value}" if src.kind == "arxiv" else "未命名论文")

    run = new_run(src, req.config or __import__("app.models", fromlist=["RunConfig"]).RunConfig(), title)
    store.add(run)
    pipeline.start(run, {})
    return run


@app.get("/api/runs")
async def list_runs() -> list[PaperRun]:
    return store.list()


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str) -> PaperRun:
    run = store.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    return run


@app.post("/api/runs/{run_id}/cancel", status_code=204)
async def cancel_run(run_id: str) -> Response:
    if store.get(run_id) is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    pipeline.cancel(run_id)
    # 204 不许有响应体：JSONResponse(content=None) 会渲染出 b"null"，
    # 而 Content-Length: 0 → uvicorn 抛 RuntimeError: Response content longer than
    # Content-Length（带 **空** body 的 Response 才是 204 的正确写法，见下面闸门那条）。
    return Response(status_code=204)


@app.post("/api/runs/{run_id}/stages/{stage_id}/gate", status_code=204)
async def resolve_gate(run_id: str, stage_id: str, req: GateRequest) -> Response:
    """放行人工闸门。**只有真的把等待中的协程唤醒才算成功**（app/pipeline.py 的 resolve_gate）。

    失败一律 4xx + 可读 detail（409 = 状态不允许 / 404 = run 不存在），绝不返回 204 假成功；
    resolve_gate 在「run 没有活跃任务（服务重启后必然如此）」时也会返回错误。
    """
    ok, msg = pipeline.resolve_gate(run_id, stage_id, req.optionId, req.note)
    if not ok:
        status = 404 if "不存在" in msg else 409
        return fail(status, "GATE_REJECTED", msg)
    return Response(status_code=204)


@app.get("/api/runs/{run_id}/events")
async def run_events(run_id: str) -> StreamingResponse:
    run = store.get(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="run 不存在")

    async def gen():
        q = pipeline.bus.subscribe(run_id)
        try:
            yield f"data: {json.dumps({'type': 'snapshot', 'run': run.model_dump(exclude_none=True)}, ensure_ascii=False)}\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        finally:
            pipeline.bus.unsubscribe(run_id, q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


# --------------------------------------------------------------------------- #
# 上传 / 产物 / 环境
# --------------------------------------------------------------------------- #

@app.post("/api/uploads")
async def upload(file: UploadFile = File(...)) -> dict:
    data = await file.read()
    limit = settings.max_upload_mb * 1024 * 1024
    if len(data) > limit:
        return fail(400, "UPLOAD_TOO_LARGE", f"文件超过 {settings.max_upload_mb} MB")
    if not data:
        return fail(400, "UPLOAD_EMPTY", "空文件")
    return store.store_upload(file.filename or "upload.bin", data)


@app.get("/artifacts/{run_id}/{rel:path}")
async def artifact(run_id: str, rel: str) -> FileResponse:
    if store.get(run_id) is None:
        raise HTTPException(status_code=404, detail="run 不存在")
    target = store.resolve_artifact(run_id, rel)
    if target is None:
        raise HTTPException(status_code=404, detail="产物不存在")
    media = {
        ".md": "text/markdown; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".png": "image/png",
        ".jpg": "image/jpeg",
    }.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(target, media_type=media)


@app.get("/api/health")
async def health() -> dict:
    return {"status": "ok", "version": VERSION, "uptimeSec": round(time.time() - STARTED_AT, 1)}


@app.get("/api/env")
async def api_env() -> dict:
    """引擎与环境状态：全部真实探测，不写死。"""
    from .config import find_cjk_font, has_cjk_glyphs

    latex = shutil.which("pdflatex") or shutil.which("xelatex") or shutil.which("latexmk") or ""
    gpu = _gpu_state()
    # 复用 platforms 的探测及其缓存（_xhs_probe + _XHS_CACHE），不要在这里自己再打一遍 MCP。
    # 这里原来是独立的 httpx 直连，两个问题：
    #   1. **完全绕过缓存** —— 每次 /api/env 都真打 MCP，和 /api/platforms 一起把探测次数翻倍；
    #   2. timeout=6.0 **比冷启动浏览器（8~20 秒）还短** —— 缓存未命中的那一次必然超时，
    #      环境页于是间歇显示小红书探测失败。
    # 顺带这也让 /api/env 与 /api/platforms 共用同一份结果，不会再同一瞬间双双未命中。
    mcp: dict[str, Any] = {"base": settings.xhs_mcp_base, "reachable": False, "loggedIn": False, "account": ""}
    # 素材路径映射如实上报。MCP 跑在另一台机器上（Windows）时，不配映射就只会在**发布**
    # 那一步失败，而且失败发生在起浏览器之前、界面与回执都看不出原因（2026-09-19 实测：
    # 一句 AttributeError 盖住了真原因「视频文件不存在」）。留空 = 同机部署，路径原样传。
    mcp["pathMap"] = settings.channel_path_map or ""
    try:
        ch = await platforms_mod.get_channel("xhs", force=False)
        # state: offline = MCP 不可达；login_required = 在线但未登录；ready = 已登录
        mcp["reachable"] = ch.get("state") != "offline"
        mcp["loggedIn"] = ch.get("state") == "ready"
        mcp["account"] = ch.get("account") or ""
        if not mcp["reachable"]:
            mcp["error"] = ch.get("detail") or ""
    except Exception as e:
        mcp["error"] = f"{type(e).__name__}: {e}"

    return {
        "intake": {
            "engine": settings.intake_engine,
            "gpu": gpu["usable"],
            "gpuDetail": gpu["detail"],
            "mineru": bool(shutil.which("mineru")),
            "ocr": bool(shutil.which("tesseract")),
        },
        "latex": {"engine": latex or None, "mode": "compile" if latex else "source-only"},
        "llm": {
            "configured": bool(settings.llm_api_key),
            "baseUrl": settings.llm_base_url,
            "model": settings.llm_model,
        },
        "deck": {
            "mode": settings.poster_deck,
            "skillInstalled": cards_deck.available(),
            "skillPath": str(cards_deck.skill_dir() or "") or None,
            "active": cards_deck.enabled(settings.poster_deck),
        },
        "cards": {
            "enabled": settings.cards_enabled,
            "chrome": settings.chrome or None,
            "cjkFont": settings.cjk_font or find_cjk_font() or None,
            "cjkFontUsable": has_cjk_glyphs(settings.cjk_font or find_cjk_font()),
        },
        "publish": {"xiaohongshu": mcp},
        "dataDir": str(settings.data_dir),
        "runs": len(store.list()),
    }


# --------------------------------------------------------------------------- #
# 契约：/api/platforms —— 渠道账号与登录入口
# --------------------------------------------------------------------------- #

@app.get("/api/platforms")
async def list_platforms(force: bool = False) -> list[dict[str, Any]]:
    """各渠道的账号 / 登录态。全部真实探测：没配好的渠道如实返回 unconfigured / blocked。"""
    return await platforms_mod.list_channels(force=force)


@app.get("/api/platforms/{channel_id}")
async def get_platform(channel_id: str, force: bool = True) -> dict[str, Any]:
    return await platforms_mod.get_channel(channel_id, force=force)


@app.get("/api/platforms/{channel_id}/login/qrcode")
async def platform_login_qrcode(channel_id: str) -> dict[str, Any]:
    """取扫码登录二维码。**每次调用都会新建一个 4 分钟的后台等待会话**，
    所以前端只在用户点「扫码登录」时调一次，然后再用 GET /api/platforms/xhs 轮询结果。"""
    return await platforms_mod.login_qrcode(channel_id)


@app.post("/api/platforms/{channel_id}/login/start")
async def platform_login_start(channel_id: str) -> dict[str, Any]:
    """起桌面窗口做人工登录（目前只有知乎走这条：风控会拦纯 HTTP 扫码）。

    调用后前端轮询 `GET /api/platforms/{channel_id}`，state 变成 ready 即登录成功。
    """
    return await platforms_mod.login_start(channel_id)


class PlatformDraftBody(BaseModel):
    title: str
    content: str
    images: list[str] = []
    tags: list[str] = []
    runId: Optional[str] = None


class PlatformPublishBody(PlatformDraftBody):
    confirmed: bool = False
    confirmAccount: str = ""


class RunPublishBody(BaseModel):
    """作品库直投：一个渠道一次确认（可选地改标题/正文/标签）。"""

    channelId: str
    confirmed: bool = False
    confirmAccount: str = ""
    title: Optional[str] = None
    content: Optional[str] = None
    tags: Optional[list[str]] = None
    #: 定时发布（可选）：RFC3339，如 2026-10-17T18:00:00+08:00。留空 = 立即发布。
    #: 只有支持排期的渠道（目前小红书）认它，且仍需 confirmed=true —— 排期同样是真实投递。
    scheduleAt: Optional[str] = None


class RunImagesBody(BaseModel):
    """作品配图的人工增删：`images` 为空 = 恢复自动选图顺序（删掉 poster/selected.json）。"""

    images: Optional[list[str]] = None


def _draft_payload(body: PlatformDraftBody) -> dict[str, Any]:
    data = body.model_dump()
    data["run_id"] = data.pop("runId", None)
    return data


@app.post("/api/platforms/{channel_id}/export")
async def platform_export_draft(channel_id: str, body: PlatformDraftBody) -> dict[str, Any]:
    """**无副作用**：把待发内容落到 var/artifacts/zhihu/export/<runId>/（闸门未放行走这条）。"""
    return await platforms_mod.export_draft(channel_id, _draft_payload(body))


@app.post("/api/platforms/{channel_id}/publish")
async def platform_publish(channel_id: str, body: PlatformPublishBody) -> dict[str, Any]:
    """**真实投递**：必须 `confirmed=true`（人工闸门放行）；可选 `confirmAccount` 二次校验账号。

    返回 `{url, title, publishedAt, account, receipt?}`；不支持 / 未确认时返回 4xx。
    """
    payload = _draft_payload(body)
    payload["confirmed"] = bool(body.confirmed)
    payload["confirm_account"] = body.confirmAccount or ""
    return await platforms_mod.publish(channel_id, payload)


@app.post("/api/platforms/{channel_id}/login/logout")
async def platform_logout(channel_id: str) -> dict[str, Any]:
    """退出登录（删除本机凭证，不可逆）。前端必须先经用户确认再调。

    返回真实的执行结果（删了哪些文件、重启了什么、退出后当前状态），而不是一个空洞的 204 ——
    前端会把这句话原样展示给用户，避免「点了没反应」。
    """
    return await platforms_mod.logout(channel_id)


# --------------------------------------------------------------------------- #
# 契约：/api/runs/{id}/drafts 与 /api/runs/{id}/publish —— 作品库直投
#
# 为什么要它：M3 的发布闸门是流水线里的一个内存协程，只有运行停等在 publish 阶段时才能放行；
# run 跑完或后端重启后，界面上就再也没有发布入口，作品库里的作品只能看。这两个端点让作品
# **任何时候**都能发（物料与渠道判定复用 M3 同一套渠道层，不重写变体选择逻辑）。
# --------------------------------------------------------------------------- #

@app.get("/api/runs/{run_id}/drafts")
async def run_drafts(run_id: str) -> dict[str, Any]:
    """这次运行的逐渠道待发草稿：真实物料 + 真实登录态 + 为什么投不了。"""
    return await direct_publish_mod.list_drafts(store, run_id)


@app.get("/api/runs/{run_id}/variants")
async def run_variants(run_id: str) -> dict[str, Any]:
    """这次运行写过的**全部**文案变体（同平台多份也列出来），给人挑一版再发。

    与 `/drafts` 的区别：drafts 是「这个渠道实际会投的那一份」，同平台的其它变体在投递口径里
    被丢掉了；这里只读地把它们全列出来（标题/正文/标签/字数），发哪一版由人决定。
    """
    if store.get(run_id) is None:
        raise HTTPException(status_code=404, detail=f"没有这次运行：{run_id}")
    items = publish_mod.all_variants(store.dir(run_id))
    return {"runId": run_id, "variants": items}


@app.get("/api/runs/{run_id}/images")
async def run_images(run_id: str) -> dict[str, Any]:
    """这次运行可用的配图（组图 / 卡片 / 论文原图）与当前选中的那几张。

    选图是**运行级**的（一套图，各渠道共用），写进 `poster/selected.json`，
    投递时优先于任何自动顺序（见 modules/publish.py 的 _pick_media）。
    """
    if store.get(run_id) is None:
        raise HTTPException(status_code=404, detail=f"没有这次运行：{run_id}")
    return media_select_mod.list_media(run_id, store.dir(run_id))


@app.put("/api/runs/{run_id}/images")
async def save_run_images(run_id: str, body: RunImagesBody) -> dict[str, Any]:
    """存人工选的一套配图；`images` 为空 = 恢复自动顺序。路径越界/图片不存在返回 400。"""
    if store.get(run_id) is None:
        raise HTTPException(status_code=404, detail=f"没有这次运行：{run_id}")
    try:
        return media_select_mod.save_media(run_id, store.dir(run_id), body.images)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/runs/{run_id}/publish")
async def run_publish_work(run_id: str, body: RunPublishBody) -> dict[str, Any]:
    """**把作品投到一个渠道**：`confirmed=false` 只落 export/（无副作用），`true` 才真投递。

    形态按**渠道默认**走：小红书默认图文、B 站默认视频（见 `Channel.default_media`）。
    要发成片走 `POST /api/runs/{id}/publish/video`。

    投不出去时返回 `status="blocked"` + 人话原因（不是 4xx）：界面要把「为什么投不了」原样显示。
    """
    return await direct_publish_mod.publish_work(
        store, run_id, body.channelId,
        confirmed=bool(body.confirmed),
        overrides=body.model_dump(exclude_unset=True, include={"title", "content", "tags"}),
        confirm_account=body.confirmAccount or "",
        schedule_at=body.scheduleAt or "",
    )


@app.post("/api/runs/{run_id}/publish/video")
async def run_publish_work_video(run_id: str, body: RunPublishBody) -> dict[str, Any]:
    """**把作品当视频笔记/成片投递**（小红书视频笔记、B 站投稿都走这条）。

    单独一个端点而不是给上面那个加开关：小红书里图文笔记和视频笔记是两种笔记，形态选错的
    代价是发出一条形态完全不同的内容，值得让调用方**显式**说一次"这次是视频"。
    run 里没有成片时不会 4xx —— 返回 `status="blocked"` + 「缺成片」的人话原因。
    """
    return await direct_publish_mod.publish_work(
        store, run_id, body.channelId,
        confirmed=bool(body.confirmed),
        overrides=body.model_dump(exclude_unset=True, include={"title", "content", "tags"}),
        confirm_account=body.confirmAccount or "",
        media="video",
        schedule_at=body.scheduleAt or "",
    )


# --------------------------------------------------------------------------- #
# 契约：/api/ops —— 运营维护（服务健康与起停、日志、运营数据）
# --------------------------------------------------------------------------- #

@app.get("/api/ops/services")
async def ops_services() -> list[dict[str, Any]]:
    """五个本机服务的真实状态：端口在不在听、pid 活没活、HTTP 健康、日志大小。"""
    return await ops_mod.services()


@app.post("/api/ops/services/{name}/{action}")
async def ops_service_action(name: str, action: str) -> dict[str, Any]:
    """起停服务（start / stop / restart）。动作一律交给 ops/start_all.sh、ops/stop_all.sh 执行。"""
    if action not in ("start", "stop", "restart"):
        raise ops_mod.OpsError(400, "BAD_ACTION", f"不支持的动作：{action}（只支持 start / stop / restart）")
    return ops_mod.service_action(name, action)


@app.get("/api/ops/logs")
async def ops_logs(name: str, lines: int = 200, grep: str = "") -> dict[str, Any]:
    """读 var/logs/<name>.log 的尾巴；带关键字过滤。只读，不写日志文件。"""
    return ops_mod.logs(name, lines=lines, grep=grep)


@app.get("/api/ops/metrics")
async def ops_metrics(force: bool = False) -> dict[str, Any]:
    """运营数据：本机发现到的已发布内容 + 各平台真实互动数字（60s 缓存）。"""
    return await ops_mod.metrics(force=force)


@app.exception_handler(ops_mod.OpsError)
async def _ops_error(_request: Request, exc: ops_mod.OpsError) -> JSONResponse:
    return fail(exc.status, exc.code, exc.message, exc.details)


_GPU_CACHE: dict[str, Any] = {}


def _gpu_state() -> dict:
    """nvidia-smi 存在 ≠ GPU 可用（本机就是被系统禁掉的）。真实探测一次并缓存。"""
    if _GPU_CACHE:
        return _GPU_CACHE
    smi = shutil.which("nvidia-smi")
    if not smi:
        _GPU_CACHE.update(usable=False, detail="未安装 nvidia-smi")
        return _GPU_CACHE
    try:
        p = subprocess.run([smi, "-L"], capture_output=True, text=True, timeout=8)
        if p.returncode == 0 and "GPU" in p.stdout:
            _GPU_CACHE.update(usable=True, detail=p.stdout.strip().splitlines()[0][:120])
        else:
            _GPU_CACHE.update(usable=False, detail=(p.stderr or p.stdout).strip()[:160] or "nvidia-smi 返回非 0")
    except Exception as e:
        _GPU_CACHE.update(usable=False, detail=f"{type(e).__name__}: {e}")
    return _GPU_CACHE


@app.exception_handler(HTTPException)
async def http_exc_handler(request: Request, exc: HTTPException) -> JSONResponse:
    return fail(exc.status_code, f"HTTP_{exc.status_code}", str(exc.detail))


@app.exception_handler(platforms_mod.PlatformError)
async def platform_exc_handler(request: Request, exc: platforms_mod.PlatformError) -> JSONResponse:
    return fail(exc.status, exc.code, exc.message, exc.details)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    return fail(500, type(exc).__name__, str(exc)[:400])
