"""HTTP 入口：下游 OpenAI / Anthropic 双协议 + 管理 API + Web 控制台。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import config
from . import translate as T
from .admin import router as admin_router
from .auth import _bearer as bearer_token
from .auth import authenticate, current_user, tenant_of
from .crypto import KeyCipher, resolve_master_secret
from .tenants import (TenantRegistries, has_encrypted_tenant_files,
                      migrate_one_tenant_file, migrate_tenant_files)
from .gateway import Gateway, UpstreamError, error_response, new_request_id
from . import live as live_mod
from .registry import Registry
from .db import open_store

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

# v2.2.0 R196：DB 后端开关（缺省 sqlite 零感知；RELAY_DB_BACKEND=postgres + RELAY_PG_DSN 走 PG，
# fail-fast 诊断 + SQLite 归档一次性迁移逻辑见 app/db.py open_store）
store = open_store(config.DB_FILE)
tenants = TenantRegistries(config.CONFIG_DIR / "tenants", config.UPSTREAMS_FILE, store)
gw = Gateway(tenants, store)
registry = tenants          # 兼容老代码/测试里的 registry.reload()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 密钥加密（v1.1.0 下游 key / v1.1.1 租户上游 key）：先定主密钥再开服务——
    # ① 已有加密材料（DB 加密 key 或租户配置加密 key）而 S 找不到了 → 拒绝启动（fail-fast）
    # ② 全新部署（无任何加密材料）且没配 S → 自动生成 config/master.key（0600）并大声警告
    _extra_enc = has_encrypted_tenant_files(config.CONFIG_DIR / "tenants", config.UPSTREAMS_FILE)
    _secret = resolve_master_secret(store, extra_encrypted=_extra_enc)
    _cipher = KeyCipher(_secret)
    store.set_key_cipher(_cipher)
    _n = store.migrate_keys()
    if _n:
        log.warning("已把 %d 把历史明文 API Key 迁移为加密存储（key_mac/key_enc）", _n)
    # v1.1.1：各租户上游配置里的明文 key 一次性加密（K_t 按 uid 派生，幂等）
    tenants.set_secret(_secret)
    # 老单体配置若还没被认领且已有第一个管理员 → 立即认领（拷贝会在 K_uid 域归一化）
    if tenants.legacy_file is not None and tenants.legacy_file.exists() and not tenants.claimed:
        _fa = store.first_admin()
        if _fa:
            tenants.get(int(_fa["id"]))
    _tn = migrate_tenant_files(config.CONFIG_DIR / "tenants", _secret)
    # 老 legacy 文件按 K_0 域加密（幂等；认领后它是历史遗留，get(0) 兜底实例与它同域自洽）
    if tenants.legacy_file is not None and tenants.legacy_file.exists():
        migrate_one_tenant_file(tenants.legacy_file, 0, _secret)
    if _tn:
        log.warning("已把 %d 份租户上游配置迁移为加密存储（enc_keys）", _tn)

    await gw.startup()
    watcher = asyncio.create_task(tenants.watch(5.0))
    # v2.2.2 R205：数据生命周期后台任务（每小时清理过期会话；配置保留期后 ≤24h 清理一次过期请求日志）
    lifecycle = asyncio.create_task(_lifecycle_loop(store))
    try:
        yield
    finally:
        watcher.cancel()
        lifecycle.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        with contextlib.suppress(asyncio.CancelledError):
            await lifecycle
        await gw.shutdown()
        store.close()


async def _lifecycle_loop(store, interval_s: float = 3600.0) -> None:
    """v2.2.2 R205 数据生命周期：每小时清一次过期会话；请求日志按 log.retention_days
    （settings.json，缺省 0 = 永久保留）在配置生效后 ≤24h 批量清理一次。

    异常不外抛（记日志下轮重试）——生命周期任务挂了不能拖垮进程。"""
    last_prune_at = 0.0
    while True:
        await asyncio.sleep(interval_s)
        try:
            n_sess = store.purge_expired_sessions()
            if n_sess:
                log.info("生命周期任务：清理过期会话 %d 条", n_sess)
            days = config.get_log_retention_days()
            now_s = time.time()
            if days > 0 and now_s - last_prune_at >= 86400:
                cutoff = (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")
                n_req = store.prune_old_requests(cutoff)
                last_prune_at = now_s
                if n_req:
                    log.info("生命周期任务：清理超保留期（%d 天）请求日志 %d 条", days, n_req)
            # v2.2.2 R206：防爆破计数 meta 卫生清理（值 ts 超 24h 的键）
            n_meta = store.purge_meta_prefix("login_fail:", 86400)
            if n_meta:
                log.info("生命周期任务：清理过期防爆破计数 %d 条", n_meta)
        except Exception:
            log.exception("生命周期任务异常（下轮重试）")


log = logging.getLogger("relay")

app = FastAPI(title="llm-relay", version=config.VERSION, lifespan=lifespan,
              description="本地 LLM token 中转站：多上游 · 双协议 · 用量统计")
app.state.registry = tenants
app.state.tenants = tenants
app.state.store = store
app.state.gw = gw
app.state.probes = {}   # 平台「测试」探测任务：{platform: SimpleNamespace(cancel=asyncio.Event)}

app.add_middleware(
    CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"],
    expose_headers=["x-request-id", "x-relay-platform", "x-relay-model"],
)


# ---------------------------------------------------------------- 反向代理子路径
# 站点挂在子目录时（nginx: location /llmrelay/ { proxy_pass http://127.0.0.1:8800/; }）
# 把 settings.json 里的 base_path 设成 /llmrelay，网关会额外接受 /llmrelay/** 的请求；
# 不带前缀的路径（本地直连）继续可用，两边都能打。
@app.middleware("http")
async def _base_path(request: Request, call_next):
    base = config.get_base_path()
    if not base:
        return await call_next(request)
    path = request.scope.get("path") or ""
    if path == base:
        # /llmrelay → /llmrelay/ ，否则控制台的相对路径会算错
        return RedirectResponse(base + "/", status_code=307)
    if path.startswith(base + "/"):
        request.scope["path"] = path[len(base):] or "/"
        request.scope["root_path"] = (request.scope.get("root_path") or "") + base
    return await call_next(request)


class _BasePathWS:
    """base_path 也适用于 WebSocket 升级（R221 修）。

    原因：HTTP 的 base_path 走 @app.middleware("http")（只覆盖 http），WS 升级不经过它，
    导致 /llmrelay/v1/live 直连时 403、而 root /v1/live 可用（/v1/models 走 HTTP 故前缀有效）。
    这里对 websocket scope 重复做同一套前缀 strip → 两者（root /v1/live 与
    /llmrelay/v1/live）都通。http 走上面的 _base_path，本类只动 websocket。"""
    def __init__(self, app):
        self.app = app
    async def __call__(self, scope, receive, send):
        if scope.get("type") == "websocket":
            base = config.get_base_path()
            path = scope.get("path") or ""
            if base and path.startswith(base + "/"):
                scope["path"] = path[len(base):] or "/"
                scope["root_path"] = (scope.get("root_path") or "") + base
        await self.app(scope, receive, send)

app.add_middleware(_BasePathWS)


app.include_router(admin_router)


# ---------------------------------------------------------------- 公共
@app.get("/healthz")
async def healthz():
    users = store.count_users()
    return {
        "ok": True,
        "version": config.VERSION,
        "accounts": users,
        "requests": store.record_count(),
    }


def _mask_token(tok: str) -> str:
    tok = (tok or "").strip()
    if len(tok) <= 12:
        return f"长度 {len(tok)} / 内容 {tok!r}"
    return f"{tok[:10]}…{tok[-4:]}（长度 {len(tok)}）"


def _auth_error(fmt: str, reason: str, token: str = "", path: str = "", request=None):
    """401 时说清楚原因，并把收到的 key 打码写进日志，方便比对到底是哪一步错了。

    expired / revoked：把实际过期时间 / 禁用状态回显给下游，并把这条 401
    作为一条 error 请求记录写进请求日志（带 dkey_id 归属，日志页「下游 Key」列可查）。
    """
    audit = getattr(request.state, "auth_audit", None) if request is not None else None
    if reason == "missing":
        msg = ("缺少 API Key：把「设置 → 我的 API Key」里的 sk-relay-... 放进 "
               "Authorization: Bearer *** x-api-key 头）")
        log.warning("401 %s 没有携带 API Key", path or "-")
    elif reason == "revoked":
        msg = ("该 API Key 已被禁用（吊销/删除），立即失效："
               "请让账号所有者在控制台「设置 → 我的 API Key」里重新创建一把 key")
        log.warning("401 %s 收到已禁用（吊销）的 API Key: %s", path or "-", _mask_token(token))
    elif reason == "expired":
        exp = (audit or {}).get("expires_at") or ""
        if exp:
            msg = (f"API Key 已过期（过期时间 {exp.replace('T', ' ')[:16]}，当天仍可用、次日失效）："
                   "请让账号所有者在控制台「设置 → 我的 API Key」里把过期时间改到未来，"
                   "或删除并重新创建一把 key")
        else:
            msg = ("API Key 已过期：请让账号所有者在控制台「设置 → 我的 API Key」"
                   "里把过期时间改到未来，或删除并重新创建一把 key")
        log.warning("401 %s 收到已过期的 API Key: %s（过期时间 %s）",
                    path or "-", _mask_token(token), exp or "未知")
    else:
        msg = ("API Key 无效：该 key 不存在、已被删除，或所属账号被禁用。"
               "列表里显示的是掩码，请点「复制」拿完整 key")
        log.warning("401 %s 收到无效 API Key: %s", path or "-", _mask_token(token))
    # 过期/禁用 401 写进请求日志（下游 key 归属 + 事件原因），供审计与日志页查看
    if request is not None and audit is not None and reason in ("expired", "revoked"):
        try:
            ip = request.client.host if request.client else ""
            request.app.state.store.record(
                platform="", model="", in_format=fmt,
                status="error", http_status=401, error=msg[:800],
                client_ip=ip, user_id=audit.get("user_id"), dkey_id=audit.get("dkey_id"))
        except Exception:
            log.exception("401 审计日志写入失败")
    return error_response(fmt, 401, msg, "invalid_api_key")


def _model_binding_gate(user: dict | None, request: Request, in_fmt: str, model: str):
    """v1.2.0 模型绑定门禁：带绑定的 key 只能调白名单内的模型/聚合名（原始请求串精确匹配，
    不做形式归一——绑裸名 ≠ 允许「平台/模型」全名，形式也是绑定的一部分）。

    未违规返回 None；违规写一条请求日志（403 + dkey_id 归属，审计「谁越界调了什么」）
    并返回 403 响应。"""
    allowed = (user or {}).get("_key_models")
    if not user or not allowed or not model or model in allowed:
        return None
    try:
        ip = request.client.host if request.client else ""
        request.app.state.store.record(
            platform="", model=model, in_format=in_fmt,
            status="error", http_status=403,
            error=f"模型绑定限制：该 key 未绑定模型 {model!r}",
            client_ip=ip, user_id=user.get("id"), dkey_id=user.get("_key_id"))
    except Exception:
        log.exception("模型绑定拦截审计日志写入失败")
    sample = "、".join(allowed[:8]) + ("…" if len(allowed) > 8 else "")
    return error_response(
        in_fmt, 403,
        f"这把 key 未绑定模型 {model!r}（只允许 {len(allowed)} 个模型：{sample}）。"
        f"如需访问请在控制台「设置 → 我的 API Key」修改该 key 的模型绑定。",
        "model_not_bound")


def _balance_gate(user: dict | None, request: Request, in_fmt: str, model: str):
    """v2.1.0 R154 余额限额预检：key 设了余额且已扣成负数 → 403 拦截（写一条 403
    请求日志，审计「谁被限额拦了」）。

    语义：余额模式（balance > 0 设置）下每次成功调用扣费；扣成负数后本函数拦截。
    不限额（balance 为 None/0 = 未设置）与余额非负（本笔放行、成功后再扣）→ 返回 None 放行。"""
    bal = (user or {}).get("_key_balance")
    if bal is None or bal >= 0:
        return None
    msg = (f"该 key 余额已不足（余额 ¥{float(bal):.6f}，扣成负数）：访问已被限制。"
           f"请让账号所有者在控制台「设置 → 我的 API Key」给这把 key 充值余额。")
    try:
        ip = request.client.host if request.client else ""
        request.app.state.store.record(
            platform="", model=model, in_format=in_fmt,
            status="error", http_status=403,
            error=f"余额限额拦截：{msg}"[:800],
            client_ip=ip, user_id=user.get("id"), dkey_id=user.get("_key_id"))
    except Exception:
        log.exception("余额限额拦截审计日志写入失败")
    return error_response(in_fmt, 403, msg, "balance_exhausted")


def _json_object_lenient(raw: bytes) -> dict | None:
    """请求体字节 → JSON 对象（v2.0.3 R151）：UTF-8 解析失败时按 gb18030 抢救一次。

    中文 Windows 命令行（cmd/PowerShell/git-bash 转发原生 curl）把非 ASCII 参数按
    GBK/GB18030 编码发出（如 -d 的中文请求体），而 JSON 规范只收 UTF-8 → 含中文的
    请求体首解必败；gb18030 下 ASCII 结构字符不变，只有中文会被修回正确字节。
    空 body → {}（与既往 chat 语义一致）；仍解析不了或不是对象 → None（调用方回 400）。
    生成类端点此前内联了同样逻辑（v2.0.0 R137），R151 起抽成共用 helper，
    /v1/chat/completions、/v1/embeddings、/v1/messages 与生成类端点统一抢救。"""
    if not raw:
        return {}
    try:
        body = json.loads(raw)
        if isinstance(body, dict):
            return body
        return None
    except Exception:
        pass
    try:
        cand = json.loads(raw.decode("gb18030").encode("utf-8"))
        if isinstance(cand, dict):
            return cand
    except Exception:
        pass
    return None


async def _handle(request: Request, in_fmt: str, kind: str):
    """kind: chat -> /v1/chat/completions ；messages -> /v1/messages。"""
    user, reason = authenticate(request)
    if reason:
        return _auth_error(in_fmt, reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])

    started_at = time.perf_counter()
    request_id = new_request_id()
    raw = await request.body()
    body = _json_object_lenient(raw)
    if body is None:
        return error_response(in_fmt, 400, "请求体不是合法 JSON（若命令行含中文，"
                                            "可能是 GBK 编码所致：确认终端 UTF-8，或改用 SDK/文件传参）",
                             "invalid_json")

    model = str(body.get("model") or "").strip()
    force = (request.headers.get("x-upstream-platform") or "").strip() or None
    # v1.2.0 模型绑定门禁：带绑定的 key 只能调白名单内的模型/聚合名
    gate = _model_binding_gate(user, request, in_fmt, model)
    if gate is not None:
        return gate
    # v2.1.0 R154 余额限额预检：扣成负数的 key 直接 403
    bg = _balance_gate(user, request, in_fmt, model)
    if bg is not None:
        return bg
    # 聚合模型：裸名命中聚合配置 → 在多个「平台/模型」条目间自动轮换/切换
    if model and model in reg.aggregates and not force:
        est_prompt = T.estimate_tokens(T.flatten_messages_text(body))
        client_ip = request.client.host if request.client else ""
        return await gw.relay_aggregate(
            in_fmt=in_fmt, kind=kind, body=body, agg_name=model, client_model=model,
            request_id=request_id, started_at=started_at, stream=bool(body.get("stream")),
            est_prompt=est_prompt, client_ip=client_ip,
            user_id=user["id"], client=user.get("email") or "", dkey_id=user.get("_key_id"),
        )
    resolved = reg.resolve(model, force)
    if not resolved:
        avail = reg.all_model_ids()[:20]
        return error_response(
            in_fmt, 404,
            f"没有找到模型 {model!r} 对应的上游平台。请用 'platform/model' 形式，"
            f"或先在控制台为该平台登记这个模型。当前可用示例：{', '.join(avail) or '（还没有配置上游）'}",
            "model_not_found",
        )
    upstream, up_model = resolved
    # 生成类模型误入聊天端点：直接指路，别让上游回费解的 4xx（如「不支持SSE」）
    g = _kind_guard(upstream, up_model, "chat", in_fmt)
    if g is not None:
        return g
    est_prompt = T.estimate_tokens(T.flatten_messages_text(body))
    client_ip = request.client.host if request.client else ""
    return await gw.relay(
        in_fmt=in_fmt, kind=kind, body=body, upstream=upstream, up_model=up_model,
        client_model=model or up_model, request_id=request_id, started_at=started_at,
        stream=bool(body.get("stream")), est_prompt=est_prompt, client_ip=client_ip,
        user_id=user["id"], client=user.get("email") or "", dkey_id=user.get("_key_id"),
    )


# ---------------------------------------------------------------- OpenAI 兼容入口
@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    return await _handle(request, "openai", "chat")


@app.post("/v1/completions")
async def completions(request: Request):
    """旧版 text completion：仅支持 OpenAI 兼容上游，直接透传。"""
    _u, reason = authenticate(request)
    if reason:
        return _auth_error("openai", reason, bearer_token(request), str(request.url.path), request)
    return await _handle(request, "openai", "chat")


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    """embeddings 向量端点（OpenAI 兼容透传，v2.0.2）：POST /embeddings → 上游 /embeddings
    （路径可用平台 extra.embeddings_path 覆盖，如 NVIDIA NIM 的单数 /embedding）。
    本地校验 4xx / 上游错误也记请求日志，与 chat 等端点一致（x-request-id 可关联）。"""
    user, reason = authenticate(request)
    if reason:
        return _auth_error("openai", reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])
    started_at = time.perf_counter()
    request_id = new_request_id()
    body = _json_object_lenient(await request.body())
    if body is None:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform="", model="", in_format="openai", status="error", http_status=400,
                error="请求体不是合法 JSON（含 GBK 抢救失败）：检查 JSON 格式与 UTF-8 编码"
                      "（中文 Windows 命令行跑 curl 时中文可能被 GBK 编码，改用 UTF-8 客户端或 SDK）",
                client_ip=(request.client.host if request.client else ""),
                user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return error_response("openai", 400, "请求体不是合法 JSON（若命令行含中文，"
                                            "可能是 GBK 编码所致：确认终端 UTF-8，或改用 SDK/文件传参）",
                             "invalid_json")
    model = str(body.get("model") or "").strip()
    gate = _model_binding_gate(user, request, "openai", model)
    if gate is not None:
        return gate
    bg = _balance_gate(user, request, "openai", model)
    if bg is not None:
        return bg
    ip = request.client.host if request.client else ""
    resolved = reg.resolve(model, (request.headers.get("x-upstream-platform") or "").strip() or None)
    if not resolved:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform="", model=model, in_format="openai", status="error", http_status=404,
                error=f"没有找到模型 {model!r} 对应的上游平台（embeddings 本地校验未通过）",
                client_ip=ip, user_id=user.get("id"), client=user.get("email") or "",
                dkey_id=user.get("_key_id"))
        return error_response("openai", 404, f"没有找到模型 {model!r} 对应的上游平台", "model_not_found")
    upstream, up_model = resolved
    if upstream.type != "openai":
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform=upstream.platform, model=up_model, in_format="openai", status="error",
                http_status=400,
                error="embeddings 端点仅支持 OpenAI 兼容上游（本地校验未通过）",
                client_ip=ip, user_id=user.get("id"), client=user.get("email") or "",
                dkey_id=user.get("_key_id"))
        return error_response("openai", 400, "embeddings 端点仅支持 OpenAI 兼容上游", "unsupported")
    g = _kind_guard(upstream, up_model, "embedding", "openai")
    if g is not None:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform=upstream.platform, model=up_model, in_format="openai", status="error",
                http_status=400,
                error="模型类型与所请求端点不符（model_kind 校验未通过，见响应中的指引）",
                client_ip=ip, user_id=user.get("id"), client=user.get("email") or "",
                dkey_id=user.get("_key_id"))
        return g
    if "input" not in body:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform=upstream.platform, model=up_model, in_format="openai", status="error",
                http_status=400,
                error="embeddings 请求体缺少 input 字段（本地校验未通过）",
                client_ip=ip, user_id=user.get("id"), client=user.get("email") or "",
                dkey_id=user.get("_key_id"))
        return error_response("openai", 400, "input is required", "invalid_request_error")
    try:
        return await gw.passthrough_json(
            url=upstream.url_for("embeddings"),
            body=body, upstream=upstream, up_model=up_model, client_model=model or None,
            request_id=request_id, started_at=started_at,
            user_id=user["id"], client=user.get("email") or "", dkey_id=user.get("_key_id"),
            client_ip=ip,
        )
    except UpstreamError as exc:
        status = exc.status if exc.status < 500 else 502
        return error_response("openai", status,
                              f"上游调用失败: {exc.message()}", "upstream_error")


# ---------------------------------------------------------------- 生成类端点透传（v2.0.0）/ embeddings（v2.0.2）
# 图像/视频/语音/embedding：客户端 OpenAI 风格路径 → 上游对应端点（平台 extra 可覆盖路径）。
# - images/videos/audio_speech/images_edits：JSON body（model 改写为上游名，走多 key 轮换）
# - audio_transcriptions：multipart 原样透传（model 从 form 提取做路由，别名字节级替换）
# - embeddings（v2.0.2）：JSON 透传（/embeddings → 上游 /embeddings，extra.embeddings_path 可覆盖）；
#   同走多 key 轮换，本地校验 4xx / 上游错误记请求日志
# 产物/字节数抓进请求日志 output_info；上游 4xx/5xx 记 error 行后透传错误给客户端。
#
# 模型类型（extra.model_kind：模型名 -> image|video|audio_tts|audio_trans|embedding|live）：
# - 生成类/embedding 端点：模型标了别的类型 → 400 提示正确端点（严格模式，配置即事实来源）；
# - 聊天端点：生成类/embedding/live 模型误入 chat → 400 提示改用对应端点（live 走 /v1/live WebSocket，R212）；
# - live（v2.2.3 R212）：Google Live API 实时音视频对话（BidiGenerateContent），仅 /v1/live 服务，
#   chat/embedding 等 REST 端点都不服务（探测按 live 跳过不误删）。
_GEN_KIND_LABEL = {"image": "图像", "video": "视频", "audio_tts": "音频合成(TTS)",
                   "audio_trans": "音频转写", "embedding": "embedding",
                   "live": "Live 实时对话"}
_GEN_KIND_ENDPOINT = {"image": "/v1/images", "video": "/v1/videos",
                      "audio_tts": "/v1/audio（JSON 请求体）", "audio_trans": "/v1/audio（multipart 带 file）",
                      "embedding": "/v1/embeddings", "live": "/v1/live（WebSocket 透传，?model= + Bearer 或 ?key=）"}
# 请求 kind -> model_kind 值
_REQ_KIND_MAP = {"images": "image", "images_edits": "image", "videos": "video",
                 "audio_speech": "audio_tts", "audio_trans": "audio_trans",
                 "embeddings": "embedding"}


def _kind_guard(upstream, up_model: str, req_kind: str, in_fmt: str) -> Any:
    """extra.model_kind 与请求端点不匹配 → 400；未配置 → 放行（返回 None）。"""
    mk = (upstream.extra.get("model_kind") or {}).get(up_model) if upstream.extra else None
    if mk and mk != req_kind:
        return error_response(
            in_fmt, 400,
            f"模型 {up_model} 是{_GEN_KIND_LABEL.get(mk, mk)}模型，请改用 {_GEN_KIND_ENDPOINT.get(mk, '对应')} 端点调用",
            "model_kind_mismatch")
    return None


async def _generate_endpoint(request: Request, kind: str):
    user, reason = authenticate(request)
    if reason:
        return _auth_error("openai", reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])
    started_at = time.perf_counter()
    request_id = new_request_id()
    raw = await request.body()
    ct = request.headers.get("content-type") or ""
    if kind == "audio_trans":
        m = re.search(rb'name="model"[^\r\n]*\r?\n\r?\n([^\r\n]+)', raw or b"")
        model = m.group(1).decode("utf-8", "replace").strip() if m else ""
        if not model:
            with contextlib.suppress(Exception):
                request.app.state.store.record(
                    platform="", model="",
                    in_format="openai", status="error", http_status=400,
                    error="multipart 表单缺少 model 字段（生成类端点本地校验失败）",
                    client_ip=(request.client.host if request.client else ""),
                    user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                    dkey_id=(user or {}).get("_key_id"))
            return error_response("openai", 400, "multipart 表单缺少 model 字段", "invalid_request")
        body = None
    else:
        # R151：抢救逻辑收敛到共用 helper（UTF-8 首解失败按 gb18030 救一次，体例同 R137）
        body = _json_object_lenient(raw)
        if body is None:
            with contextlib.suppress(Exception):
                request.app.state.store.record(
                    platform="", model="",
                    in_format="openai", status="error", http_status=400,
                    error="请求体不是合法 JSON（含 GBK 抢救失败）：检查 JSON 格式与 UTF-8 编码"
                          "（中文 Windows 命令行跑 curl 时中文可能被 GBK 编码，改用 UTF-8 客户端或 SDK）",
                    client_ip=(request.client.host if request.client else ""),
                    user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                    dkey_id=(user or {}).get("_key_id"))
            return error_response("openai", 400, "请求体不是合法 JSON（若命令行含中文，"
                                "可能是 GBK 编码所致：确认终端 UTF-8，或改用 SDK/文件传参）", "invalid_json")
        model = str(body.get("model") or "")
    gate = _model_binding_gate(user, request, "openai", model)
    if gate is not None:
        return gate
    bg = _balance_gate(user, request, "openai", model)
    if bg is not None:
        return bg
    resolved = reg.resolve(model, (request.headers.get("x-upstream-platform") or "").strip() or None)
    if not resolved:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform="", model=model,
                in_format="openai", status="error", http_status=404,
                error=f"没有找到模型 {model!r} 对应的上游平台（生成类端点本地校验失败）",
                client_ip=(request.client.host if request.client else ""),
                user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return error_response("openai", 404, f"没有找到模型 {model!r} 对应的上游平台", "model_not_found")
    upstream, up_model = resolved
    if upstream.type != "openai":
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform=upstream.platform, model=up_model,
                in_format="openai", status="error", http_status=400,
                error="生成类端点只支持 OpenAI 兼容上游（本地校验失败）",
                client_ip=(request.client.host if request.client else ""),
                user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return error_response("openai", 400, "生成类端点只支持 OpenAI 兼容上游", "unsupported")
    # model_kind 严格匹配：标了别的生成类（或标了生成类却来错端点）→ 400 指路
    g = _kind_guard(upstream, up_model, _REQ_KIND_MAP.get(kind, kind), "openai")
    if g is not None:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform=upstream.platform, model=up_model,
                in_format="openai", status="error", http_status=400,
                error="模型类型与请求端点不匹配（model_kind 校验失败，详见响应指路）",
                client_ip=(request.client.host if request.client else ""),
                user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return g
    ip = request.client.host if request.client else ""
    try:
        return await gw.passthrough_generate(
            kind=kind, body=body, raw=raw, content_type=ct, upstream=upstream,
            client_model=up_model, request_id=request_id, started_at=started_at,
            user_id=user["id"], client=user.get("email") or "", dkey_id=user.get("_key_id"),
            client_ip=ip,
            # v2.1.1 R176：计费/日志按客户端请求的模型名（价格表配置口径，同 chat 流）
            alias=model,
        )
    except UpstreamError as exc:
        # 错误行已由 gateway 记入请求日志（含上游报错原文）
        status = exc.status if exc.status < 500 else 502
        return error_response("openai", status, f"上游调用失败: {exc.message()}", "upstream_error")


@app.post("/v1/images/generations")
async def images_generations(request: Request):
    return await _generate_endpoint(request, "images")


@app.post("/v1/images/edits")
async def images_edits(request: Request):
    """v2.2.10 R244：图像编辑/图生图（参考图）透传——请求体同 /v1/images（model/prompt +
    参考图字段按上游契约填，如商汤 images:[{"image_url":…}]，Agnes 走 extra_body.image
    在 /v1/images 上）→ 上游 /images/edits（extra.images_edits_path 可覆盖，全 URL 同体例）。
    kind 匹配 image（_REQ_KIND_MAP）：标了 image 的模型放行、标了别的 400 指路、未标放行。"""
    return await _generate_endpoint(request, "images_edits")


@app.post("/v1/videos")
async def videos(request: Request):
    return await _generate_endpoint(request, "videos")


def _video_status_output_info(data: Any, content: bytes, ct: str) -> str:
    """R189（v2.1.3）：视频状态查询 ok 行的 output_info（日志页留痕任务生命周期）：
    捕获任务状态/进度/产物链接——扁平 Agnes 式（顶层 id/status/progress/url）取键值；
    嵌套 content[].url / data[].url 取首条链接；JSON 解析不出时回落记 bytes/ct（生成端点体例）。"""
    node = data
    if isinstance(node, list):
        node = next((it for it in node if isinstance(it, dict)), None)
    if isinstance(node, dict):
        keys = ("id", "video_id", "task_id", "model", "model_name", "status", "progress", "url", "error", "seconds")
        keep = {k: node[k] for k in keys if node.get(k) not in (None, "")}
        if "url" not in keep:
            for lk in ("content", "data"):
                arr = node.get(lk)
                if isinstance(arr, list):
                    for it in arr:
                        if isinstance(it, dict) and it.get("url"):
                            keep["url"] = it["url"]
                            break
                if "url" in keep:
                    break
        if keep:
            return json.dumps(keep, ensure_ascii=False)
    return json.dumps({"bytes": len(content or b""), "content_type": (ct or "")[:100]}, ensure_ascii=False)


@app.get("/v1/videos")
async def videos_status(request: Request):
    """视频任务状态查询（v2.0.0，GET 透传）：query 参数原样转发上游，
    model/model_name 自动替换为上游模型名（别名→上游名，与创建端点同语义）；
    查询 URL 取 extra.videos_status_path（默认与创建同路径 /videos，可给完整 URL，
    如 Agnes 的 https://apihub.agnes-ai.com/agnesapi）。
    R189（v2.1.3，生产反馈）：成功落 ok 行（output_info 捕获任务状态/产物链接）、
    上游错误落 error 行（含上游原始报错）——与创建端点对称；v2.0.0 早期「高频轮询
    不落请求日志防刷屏」废止，量大用日志页时间范围/平台筛选控制。状态查询为只读，
    不产生费用（行 cost=0）。本地校验 4xx 照旧落 error 行。"""
    user, reason = authenticate(request)
    if reason:
        return _auth_error("openai", reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])
    qp = request.query_params
    model = qp.get("model") or qp.get("model_name") or ""
    gate = _model_binding_gate(user, request, "openai", model)
    if gate is not None:
        return gate
    bg = _balance_gate(user, request, "openai", model)
    if bg is not None:
        return bg
    ip = request.client.host if request.client else ""
    if not model:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform="", model="", in_format="openai", status="error", http_status=400,
                error="视频状态查询缺少 model 参数（本地校验失败）",
                client_ip=ip, user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return error_response("openai", 400, "缺少 model 参数（query: model 或 model_name）",
                              "missing_model")
    resolved = reg.resolve(model, (request.headers.get("x-upstream-platform") or "").strip() or None)
    if not resolved:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform="", model=model, in_format="openai", status="error", http_status=404,
                error=f"没有找到模型 {model!r} 对应的上游平台（生成类端点本地校验失败）",
                client_ip=ip, user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return error_response("openai", 404, f"没有找到模型 {model!r} 对应的上游平台", "model_not_found")
    upstream, up_model = resolved
    if upstream.type != "openai":
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform=upstream.platform, model=up_model, in_format="openai",
                status="error", http_status=400,
                error="生成类端点只支持 OpenAI 兼容上游（本地校验失败）",
                client_ip=ip, user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return error_response("openai", 400, "生成类端点只支持 OpenAI 兼容上游", "unsupported")
    g = _kind_guard(upstream, up_model, "video", "openai")
    if g is not None:
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                platform=upstream.platform, model=up_model, in_format="openai",
                status="error", http_status=400,
                error="模型类型与请求端点不匹配（model_kind 校验失败，详见响应指路）",
                client_ip=ip, user_id=(user or {}).get("id"), client=(user or {}).get("email") or "",
                dkey_id=(user or {}).get("_key_id"))
        return g
    params = dict(qp)
    for k in ("model", "model_name"):
        if k in params:
            params[k] = up_model  # 别名 → 上游模型名（与上游文档里的模型名对齐）
    # v2.1.2 R180 镜像兼容（生产反馈：Agnes /agnesapi 只认 model + video_id）：
    # 传 model_name 而缺 model → 补 model 镜像（Agnes 忽略 model_name → task not found）；
    # 传 task_id（OpenAI 式通用名）而缺 video_id → 补 video_id 镜像（Agnes 报 video_id is required）。
    # 两个参数同时传则不重复镜像；上游一般忽略多余参数，OpenAI 式上游不受影响。
    if "model_name" in params and "model" not in params:
        params["model"] = params["model_name"]
    if "task_id" in params and "video_id" not in params:
        params["video_id"] = params["task_id"]
    request_id = new_request_id()
    started_at = time.perf_counter()
    try:
        resp = await gw.send_get(reg, upstream, upstream.url_for("videos_status"), params)
    except UpstreamError as exc:
        # R189（v2.1.3）：状态查询上游错误 → 落 error 行（与创建端点对称；v2.0.0「不落日志」废止），
        # 携带上游原始报错文本，客户端仍拿对应 4xx/502 透传。
        with contextlib.suppress(Exception):
            request.app.state.store.record(
                request_id=request_id, platform=upstream.platform, model=up_model,
                model_alias=model, in_format="openai", status="error",
                http_status=exc.status if exc.status < 500 else 502,
                error=exc.message()[:800],
                latency_ms=int((time.perf_counter() - started_at) * 1000),
                client_ip=ip, user_id=(user or {}).get("id"),
                client=(user or {}).get("email") or "", dkey_id=(user or {}).get("_key_id"),
                key_hint=getattr(exc, "key_hint", "") or "")
        return error_response("openai", exc.status if exc.status < 500 else 502,
                              f"上游调用失败: {exc.message()}", "upstream_error")
    ct = str(resp.headers.get("content-type") or "")
    data = None
    if "json" in ct.lower():
        with contextlib.suppress(Exception):
            data = resp.json()
    content = b""
    if data is None:
        content = await resp.aread()
        with contextlib.suppress(Exception):
            await resp.aclose()
    key_hint, key_index = "", 0
    with contextlib.suppress(Exception):
        key_hint = resp.extensions.get("relay_key_hint") or ""
        key_index = int(resp.extensions.get("relay_key_index") or 0)
    # R189（v2.1.3）：成功状态查询 → 落 ok 行（v2.0.0 早期「高频轮询不写请求日志」废止，
    # 生产反馈：拿到产物链接也要留痕）。只读查询不产生费用（直连 store.record → cost=0），
    # 与创建端点日志口径对称（平台/上游模型/客户端别名/账号/key_hint）。
    with contextlib.suppress(Exception):
        request.app.state.store.record(
            request_id=request_id, platform=upstream.platform, model=up_model,
            model_alias=model, in_format="openai", status="ok",
            http_status=resp.status_code,
            latency_ms=int((time.perf_counter() - started_at) * 1000),
            client_ip=ip, user_id=(user or {}).get("id"),
            client=(user or {}).get("email") or "", dkey_id=(user or {}).get("_key_id"),
            key_hint=key_hint, key_index=key_index,
            output_info=_video_status_output_info(data, content, ct)[:4000])
    if data is not None:
        return JSONResponse(content=data)
    return Response(content=content, media_type=ct or "application/octet-stream")


@app.post("/v1/audio/speech")
async def audio_speech(request: Request):
    return await _generate_endpoint(request, "audio_speech")


@app.post("/v1/audio/transcriptions")
async def audio_transcriptions(request: Request):
    return await _generate_endpoint(request, "audio_trans")


@app.post("/v1/images")
async def images_flat(request: Request):
    """扁平主路径（OpenAI 深路径 /v1/images/generations 保留为别名，同一 handler）。"""
    return await _generate_endpoint(request, "images")


@app.post("/v1/audio")
async def audio_flat(request: Request):
    """扁平音频端点：按 content-type 确定性分流——JSON 请求体 = TTS 合成（audio_speech），
    multipart（带 file）= 转写（audio_trans）。OpenAI 系两家（OpenAI/zhipu）的 TTS/STT 都符合此约定。"""
    kind = "audio_trans" if "multipart/form-data" in (request.headers.get("content-type") or "").lower() \
        else "audio_speech"
    return await _generate_endpoint(request, kind)
# ---------------------------------------------------------------- Anthropic 兼容入口
@app.websocket("/v1/live")
async def live_ws(websocket: WebSocket):
    """v2.2.3 R212：Google Live API WebSocket 透传隧道（BidiGenerateContent 会话中继）。

    用法：ws(s)://host/v1/live?model=<聚合或平台模型>（鉴权：Authorization Bearer 头或 ?key= 查询参数）。
    客户端直接讲 Google Live JSON 协议；llmrelay 只做鉴权/模型路由/key 钉定/透传（计费 v1 = 日志）。
    注意：/v1/live 现在同样走 base_path（R221：WS 升级也经 _BasePathWS 中间件 strip 前缀），
    所以 root `ws://<host>/v1/live` 与带前缀 `ws://<host>/llmrelay/v1/live`（直连或 nginx 剥前缀）两者都通；
    旧实现 HTTP 走 base_path、WS 不过（只覆盖 http）导致带前缀 WS 直连 403——现已修。
    """
    await live_mod.handle(websocket, websocket.app.state)


@app.post("/v1/messages")
async def messages(request: Request):
    return await _handle(request, "anthropic", "messages")


@app.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    user, reason = authenticate(request)
    if reason:
        return _auth_error("anthropic", reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])
    body = _json_object_lenient(await request.body())
    if body is None:
        return error_response("anthropic", 400, "请求体不是合法 JSON（若命令行含中文，"
                                                "可能是 GBK 编码所致：确认终端 UTF-8，或改用 SDK/文件传参）",
                             "invalid_json")
    model = str(body.get("model") or "")
    gate = _model_binding_gate(user, request, "anthropic", model)
    if gate is not None:
        return gate
    bg = _balance_gate(user, request, "anthropic", model)
    if bg is not None:
        return bg
    resolved = reg.resolve(model, (request.headers.get("x-upstream-platform") or "").strip() or None)
    if not resolved:
        return error_response("anthropic", 404, f"没有找到模型 {model!r} 对应的上游平台", "model_not_found")
    upstream, up_model = resolved
    if upstream.type == "anthropic":
        payload = {**body, "model": up_model}
        try:
            resp = await gw.send(reg, upstream, upstream.url_for("count_tokens"), payload,
                                 stream=False)
        except Exception as exc:  # noqa: BLE001
            return error_response("anthropic", 502, f"上游调用失败: {exc}", "upstream_error")
        try:
            return JSONResponse(content=resp.json())
        finally:
            with contextlib.suppress(Exception):
                await resp.aclose()
    return JSONResponse(content={
        "input_tokens": T.estimate_tokens(T.flatten_messages_text(body)),
        "estimated": True,
    })


# ---------------------------------------------------------------- 模型列表
def _is_anthropic_client(request: Request) -> bool:
    return bool(request.headers.get("anthropic-version")) or (
        "x-api-key" in request.headers and "authorization" not in request.headers
    )


@app.get("/v1/models")
async def list_models(request: Request):
    user, reason = authenticate(request)
    if reason:
        return _auth_error("anthropic" if _is_anthropic_client(request) else "openai",
                           reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])
    now = int(time.time())
    # 同时给 "platform/model" 和裸模型名（裸名由 registry.resolve 按登记顺序兜底）
    items: list[dict] = []
    seen: set[str] = set()
    for it in reg.model_index():
        if not it["enabled"]:
            continue
        for mid in (it["id"], it["model"]):
            if mid in seen:
                continue
            seen.add(mid)
            items.append({**it, "id": mid})
    # 聚合模型：以裸名暴露（owned_by=aggregation）
    for ag in reg.aggregate_info():
        if ag["name"] not in seen:
            seen.add(ag["name"])
            item = {"id": ag["name"], "platform": "aggregation",
                    "provider_name": f"聚合模型 · {ag['usable']}/{len(ag['entries'])} 可用",
                    "model": ag["name"], "type": "openai", "enabled": ag["usable"] > 0}
            # v2.2.4 R216：聚合不单独配上下文窗口——透传各条目所路由上游「配置的窗口」的
            # 最小值（任一可解析条目未配置则不暴露，保证客户端 cap 后路由到任一条目不溢出）
            agg_ctx = reg.aggregate_context_length(ag["name"])
            if agg_ctx:
                item["context_length"] = agg_ctx
            agg_out = reg.aggregate_max_output_tokens(ag["name"])   # v2.2.7 R224：聚合输出上限 = 条目 MIN
            if agg_out:
                item["max_output_tokens"] = agg_out
            item["meta_sources"] = reg.aggregate_meta_sources(ag["name"])   # v2.2.7 R226：聚合 meta 来源拆解
            items.append(item)
    # v1.2.0 模型绑定：带绑定的 key 只列白名单内的名称（id/model 任一形式命中即保留）
    allowed = user.get("_key_models")
    if allowed:
        allowed = set(allowed)
        items = [i for i in items if i["id"] in allowed or i.get("model") in allowed]
    if _is_anthropic_client(request):
        return JSONResponse(content={
            "data": [{"id": it["id"], "display_name": it["id"], "type": "model",
                      "created_at": "2025-01-01T00:00:00Z"} for it in items],
            "has_more": False,
            "first_id": items[0]["id"] if items else None,
            "last_id": items[-1]["id"] if items else None,
        })
    data = []
    for it in items:
        obj = {"id": it["id"], "object": "model", "created": now, "owned_by": it["platform"]}
        if "context_length" in it:
            obj["context_length"] = it["context_length"]
        if "max_output_tokens" in it:
            obj["max_output_tokens"] = it["max_output_tokens"]   # v2.2.7 R224：输出上限（自定义 > 上游声明）
        if "model_kind" in it:
            obj["model_kind"] = it["model_kind"]   # v2.2.5 R220：客户端据此识别 live/生成类（live 走 /v1/live）
        if "image_caps" in it:
            obj["image_caps"] = it["image_caps"]   # v2.2.10 R245：图像能力描述符（demo 页据此渲染参考图区/参数面板）
        if "vision_input" in it:
            obj["vision_input"] = it["vision_input"]   # v2.2.10 R245：支持图片输入（chat demo 显附图按钮）
        if "meta_sources" in it:
            obj["meta_sources"] = it["meta_sources"]   # v2.2.7 R226：meta 来源拆解（上游原生/自定义/最终输出）
        data.append(obj)
    return JSONResponse(content={"object": "list", "data": data})


@app.get("/v1/demo-access", include_in_schema=False)
async def demo_access(request: Request):
    """v2.2.6 R223：demo 页租户门禁（key 鉴权，与 /v1/models 同体例）。

    回该 key 所属租户当前可用的 demo 页 = 全局开关 RELAY_DEMO ∩ 已发布页 ∩ 租户勾选
    （设置页「Demo 页」自管；默认全关 = 未勾选即空列表）。demo 参考客户端的 key 门
    先调本端点决定放行/拦截；live 的 WS 另有服务端同口径硬控（/v1/live 握手 4403）。
    语义边界：只限「demo 页前端 UI」访问面，不限该 key 的真实 API 调用（/v1/* 照常）。"""
    user, reason = authenticate(request)
    if reason:
        return _auth_error("openai", reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])
    checked = set(reg.demo_pages) if reg is not None else set()
    allowed = [n for n in config.demo_available() if n in checked]
    return {"allowed": allowed}


@app.get("/v1/models/{model_id:path}")
async def get_model(model_id: str, request: Request):
    user, reason = authenticate(request)
    if reason:
        return _auth_error("openai", reason, bearer_token(request), str(request.url.path), request)
    reg = tenants.get(user["id"])
    for it in reg.model_index():
        if it["id"] == model_id:
            obj = {"id": it["id"], "object": "model",
                   "created": int(time.time()), "owned_by": it["platform"]}
            if "context_length" in it:
                obj["context_length"] = it["context_length"]
            if "max_output_tokens" in it:
                obj["max_output_tokens"] = it["max_output_tokens"]   # v2.2.7 R224
            if "model_kind" in it:
                obj["model_kind"] = it["model_kind"]   # v2.2.5 R220
            if "image_caps" in it:
                obj["image_caps"] = it["image_caps"]   # v2.2.10 R245 图像能力描述符
            if "vision_input" in it:
                obj["vision_input"] = it["vision_input"]   # v2.2.10 R245 支持图片输入（图→文）
            if "meta_sources" in it:
                obj["meta_sources"] = it["meta_sources"]   # v2.2.7 R226
            return JSONResponse(content=obj)
    # v2.2.4 R216：聚合模型按裸名单查（列表端点以裸名暴露聚合，单查也应命中）
    if model_id in reg.aggregates:
        obj = {"id": model_id, "object": "model",
               "created": int(time.time()), "owned_by": "aggregation"}
        ctx = reg.aggregate_context_length(model_id)
        if ctx:
            obj["context_length"] = ctx
        agg_out = reg.aggregate_max_output_tokens(model_id)   # v2.2.7 R224
        if agg_out:
            obj["max_output_tokens"] = agg_out
        obj["meta_sources"] = reg.aggregate_meta_sources(model_id)   # v2.2.7 R226
        return JSONResponse(content=obj)
    return error_response("openai", 404, f"没有模型 {model_id}", "model_not_found")


# ---------------------------------------------------------------- 控制台静态页
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def index():
    page = STATIC_DIR / "index.html"
    if page.exists():
        # no-store：控制台页永远取最新——服务重启后旧标签页残留的老 JS（探测进度/取消逻辑）
        # 会与服务端新行为对不上（症状：探测卡「开始…」、取消无效），刷新即愈
        return FileResponse(str(page), headers={"Cache-Control": "no-store"})
    return PlainTextResponse("llm-relay 已启动，但 app/static/index.html 缺失。", status_code=500)


# Demo 参考客户端页注册表（v2.2.6 R222；R223 挪至 config.DEMO_PAGES——live/main/tests 共用，
# 避免环引）：name -> (页面文件, 显示名)。video 为预留位（页面未发布，文件 None）——
# .env 开关已就位，后续版本落页面后在 config.DEMO_PAGES 补文件名即可（image 已于 v2.2.10 R243 落地）。
DEMO_PAGES = config.DEMO_PAGES


@app.get("/demo/{name}", include_in_schema=False)
async def demo_page(name: str):
    """v2.2.5 R219 起 /demo/live 直接 serve 官方参考客户端（免单独起静态服务）；v2.2.6 R222
    泛化为 /demo/{name} 白名单路由 + 单环境变量开关（RELAY_DEMO，config.DEMO_ENABLED）：
    RELAY_DEMO 未设/空 = 全部 demo 页 404；设 "live,chat" = 开对应已发布页。
    页面未发布（video 预留位）→ 404 带「未发布」说明。页面从自身地址推导 /v1 基址
    （留 base_path 如 /llmrelay，https→wss 同理）；key 不进页面 URL。base_path 下经
    中间件在 /llmrelay/demo/<name> 亦可达。"""
    if name not in DEMO_PAGES:
        return JSONResponse(
            {"detail": f"未知 demo 页 {name}（可用名：live,chat,image,video；.env 设 RELAY_DEMO 开启后重启）"},
            status_code=404)
    page_file, _label = DEMO_PAGES[name]
    if page_file is None:
        return JSONResponse(
            {"detail": f"demo 页 {name} 未发布（RELAY_DEMO 可设 live,chat,image,video，但 video 页面待后续版本）"},
            status_code=404)
    if name not in config.DEMO_ENABLED:
        return JSONResponse(
            {"detail": f"demo 页 {name} 已关闭（.env 设 RELAY_DEMO={name} 或逗号组合如 live,chat 开启后重启）"},
            status_code=404)
    page = STATIC_DIR / page_file
    if page.exists():
        return FileResponse(str(page), headers={"Cache-Control": "no-store"})
    return PlainTextResponse(f"llm-relay 已启动，但 app/static/{page_file} 缺失。", status_code=500)


@app.get("/api/demo", include_in_schema=False)
async def demo_status():
    """v2.2.6 R222：控制台 header「Demo」入口数据源——只列 RELAY_DEMO 开启 + 页面已发布
    的 demo 页（公开只读；页本身开启即公开，无信息增量）。"""
    demos = [
        {"name": n, "label": label, "url": f"/demo/{n}"}
        for n, (page_file, label) in DEMO_PAGES.items()
        if page_file is not None and n in config.DEMO_ENABLED and (STATIC_DIR / page_file).exists()
    ]
    return {"demos": demos}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return PlainTextResponse("", status_code=204)
