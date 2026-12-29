"""转发核心：鉴权、路由、上游调用（含多 key 重试）、4 种协议组合的流式/非流式转发与用量记账。"""
from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator, Optional

import httpx
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import config
from . import translate as T
from . import pricing as P
from .config import ANTHROPIC_VERSION, CONNECT_TIMEOUT_S, SSE_HEARTBEAT_S, VERSION
from . import reasoning as R
from .registry import Registry, Upstream
from .storage import Store

# Google 官方提供的 thought_signature 哨兵值：签名确实拿不到（客户端把 extra_content 丢了、
# 跨模型迁移历史等）时填这个，Google 跳过校验（代价是模型上下文里少了那段思考）。
THOUGHT_SIGNATURE_BYPASS = "skip_thought_signature_validator"


def inject_thought_signatures(payload: dict) -> int:
    """Google 思考模型（Gemini 3/4）工具调用要求：当前轮每个 step 第一个 functionCall 必须
    带 thought_signature，缺了直接 400。客户端（OpenAI SDK/httpx）经常把响应里的
    extra_content.google.thought_signature 丢掉，这里给缺签名的 assistant tool_calls 补哨兵值。
    真实签名一律保留。返回补齐的数量。"""
    n = 0
    for m in payload.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        for tc in m.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            sig = ((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature") \
                or tc.get("thought_signature")
            if sig:
                continue
            extra = tc.get("extra_content") if isinstance(tc.get("extra_content"), dict) else {}
            gg = extra.get("google") if isinstance(extra.get("google"), dict) else {}
            gg["thought_signature"] = THOUGHT_SIGNATURE_BYPASS
            extra["google"] = gg
            tc["extra_content"] = extra
            n += 1
    return n

SSE_HEADERS = {
    "cache-control": "no-cache",
    "x-accel-buffering": "no",
    "connection": "keep-alive",
}

# v2.2.9 R242：等上游首字节期间的行内 SSE 注释心跳（冒号开头 = SSE 注释，SDK 解析自动跳过）
SSE_KEEPALIVE = ": keepalive\n\n"

log = logging.getLogger("relay.upstream")


class UpstreamError(Exception):
    def __init__(self, status: int, body: bytes | str, platform: str = "",
                 key_hint: str = "") -> None:
        self.status = status
        self.key_hint = key_hint
        self.body = body.decode("utf-8", "replace") if isinstance(body, bytes) else (body or "")
        self.platform = platform
        super().__init__(f"{status} {self.body[:200]}")

    def message(self) -> str:
        try:
            data = json.loads(self.body)
        except ValueError:
            return self.body[:500] or f"上游返回 HTTP {self.status}"
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err.get("type") or data)[:500]
            if isinstance(err, str):
                return err[:500]
            if data.get("message"):
                return str(data["message"])[:500]
        return str(data)[:500]


def new_request_id() -> str:
    return "req-" + uuid.uuid4().hex[:16]


def build_headers(up: Upstream, key: str, stream: bool) -> dict[str, str]:
    headers = {
        "content-type": "application/json",
        "accept": "text/event-stream" if stream else "application/json",
        "user-agent": f"llm-relay/{VERSION}",
    }
    if up.type == "anthropic":
        headers["x-api-key"] = key
        headers["authorization"] = f"Bearer {key}"
        headers["anthropic-version"] = str(up.extra.get("anthropic_version") or ANTHROPIC_VERSION)
        betas = up.extra.get("anthropic_beta")
        if betas:
            headers["anthropic-beta"] = ",".join(betas) if isinstance(betas, list) else str(betas)
    else:
        headers["authorization"] = f"Bearer {key}"
    for k, v in (up.extra.get("headers") or {}).items():
        headers[str(k)] = str(v)
    return headers


def error_response(fmt: str, status: int, message: str, code: str | None = None) -> JSONResponse:
    if fmt == "anthropic":
        etype = {
            400: "invalid_request_error", 401: "authentication_error",
            403: "permission_error", 404: "not_found_error",
            429: "rate_limit_error", 500: "api_error", 502: "api_error",
        }.get(status, "api_error")
        return JSONResponse(status_code=status,
                            content={"type": "error", "error": {"type": etype, "message": message}})
    return JSONResponse(status_code=status, content={
        "error": {"message": message, "type": "invalid_request_error" if status < 500 else "api_error",
                  "code": code or f"http_{status}"},
    })


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    estimated: bool = False


def mask_key(key: str) -> str:
    """把 api key 打码成可辨认的短标识，用来做用量统计的维度。"""
    key = key or ""
    if len(key) > 12:
        return f"{key[:6]}…{key[-4:]}"
    if key:
        return "…" + key[-4:]
    return ""


def normalize_reasoning_effort(up: Upstream, payload: dict) -> None:
    """线边界兼容：reasoning_effort="max" 只有 OpenAI 新模型接受，第三方 OpenAI 兼容端点
    （Google 等）会 400 INVALID_ARGUMENT（Google 只收 high/low/medium/minimal/none）——
    统一降级为 high；extra.reasoning_effort_map 可覆盖，如 {"max": "medium"}。
    OpenAI 官方 base 保持 max 不动。"""
    if up.type != "openai" or not isinstance(payload.get("reasoning_effort"), str):
        return
    key = payload["reasoning_effort"].strip().lower()
    remap = up.extra.get("reasoning_effort_map") or {}
    if key in remap:
        payload["reasoning_effort"] = remap[key]
    elif key == "max" and "api.openai.com" not in up.base_url:
        payload["reasoning_effort"] = "high"


def _classify_http_error(exc: httpx.HTTPError) -> tuple[int, bytes]:
    """把 httpx 异常分成两类，供探测/中转区分「连不上」与「响应慢」：
    - 读/写/连接池超时：请求已发出，上游只是慢（NIM 冷启动、代理慢）→ 504「上游响应超时」
    - 其余（连接被拒/代理不可用/ConnectTimeout/网络错误）→ 502「连接上游失败」"""
    if isinstance(exc, (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout)):
        detail = str(exc).strip() or "（上游响应过慢或中途断开）"
        return 504, f"上游响应超时（{type(exc).__name__}）: {detail}".encode()
    detail = str(exc).strip() or "（连接被拒/超时/代理不可用）"
    return 502, f"连接上游失败（{type(exc).__name__}）: {detail}".encode()


# v2.2.2 R209：httpx 连接池容量（/api/health 运行容量指标回显；改容量改这里）
POOL_MAIN = {"max_connections": 200, "max_keepalive_connections": 50}      # 主池（直连）
POOL_PROXY = {"max_connections": 50, "max_keepalive_connections": 20}     # 平台专用代理池（每平台一个）


class Gateway:
    def __init__(self, tenants, store: Store):
        self.tenants = tenants
        self.store = store
        self.client: httpx.AsyncClient | None = None
        self._proxy_clients: dict[str, httpx.AsyncClient] = {}   # 平台专用代理 -> 独立 client
        self._in_flight = 0     # v2.2.2 R209：在途中转请求计数（单条 relay + 聚合 relay_aggregate 同池）

    # ---------------- 在途计数（v2.2.2 R209：/api/health 运行容量指标） ----------------
    @asynccontextmanager
    async def inflight_guard(self):
        self._in_flight += 1
        try:
            yield
        finally:
            self._in_flight -= 1

    # ---------------- 生命周期 ----------------
    async def startup(self) -> None:
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(600.0, connect=CONNECT_TIMEOUT_S),
            limits=httpx.Limits(**POOL_MAIN),
            follow_redirects=True,
            trust_env=True,
        )

    async def shutdown(self) -> None:
        for cli in self._proxy_clients.values():
            with contextlib.suppress(Exception):
                await cli.aclose()
        self._proxy_clients = {}
        if self.client is not None:
            await self.client.aclose()
            self.client = None

    @property
    def http(self) -> httpx.AsyncClient:
        if self.client is None:
            raise RuntimeError("Gateway 未启动")
        return self.client

    def client_for(self, up: Upstream) -> httpx.AsyncClient:
        """平台配了 proxy 就用该代理的独立 client（socks5/socks5h 走 httpx[socks]），否则用共享 client。"""
        proxy = (up.proxy or "").strip()
        if not proxy:
            return self.http
        cli = self._proxy_clients.get(proxy)
        if cli is None:
            # 并发首次创建可能重复建一两个，多出来的实例在 shutdown 一并关闭，无害
            cli = httpx.AsyncClient(
                timeout=httpx.Timeout(600.0, connect=CONNECT_TIMEOUT_S),
                limits=httpx.Limits(**POOL_PROXY),
                follow_redirects=True,
                trust_env=True,
                proxy=proxy,
            )
            self._proxy_clients[proxy] = cli
        return cli

    # ---------------- 上游调用 ----------------
    async def send(self, reg, up: Upstream, url: str, payload: dict, *,
                   stream: bool, timeout: "httpx.Timeout | None" = None) -> httpx.Response:
        """多 key 轮换重试。只在上游还没开始回内容前重试。
        timeout：单次请求的超时覆盖（探测 ping 这类短请求用，避免 300s 默认值拖死进度）。"""
        ts = timeout if timeout is not None else httpx.Timeout(up.timeout_s, connect=CONNECT_TIMEOUT_S)
        attempts = max(1, min(len(up.api_keys), 3))
        last_status, last_body = 502, b"no available key"
        hint, key_idx = "", 0
        client = self.client_for(up)
        adapted = False
        MAX_TRANSIENT = 2   # 429/5xx 瞬时错误（NVIDIA NIM 的 503 content-safety、限流等）同 key 快速重试次数
        for i in range(attempts):
            key, idx = reg.next_key(up)
            hint, key_idx = mask_key(key), int(idx)
            headers = build_headers(up, key, stream)
            for t in range(1 + MAX_TRANSIENT):
                req = client.build_request(
                    "POST", url, json=payload, headers=headers,
                    timeout=ts,
                )
                try:
                    resp = await client.send(req, stream=stream)
                except httpx.HTTPError as exc:
                    reg.report(up, idx, False)
                    last_status, last_body = _classify_http_error(exc)
                    break  # 连接失败/超时不堆重试，直接换下一个 key
                if resp.status_code < 400:
                    reg.report(up, idx, True)
                    # 带上用了哪个 key，记账时写进 key_hint 维度
                    with contextlib.suppress(Exception):
                        resp.extensions["relay_key_hint"] = hint
                        resp.extensions["relay_key_index"] = key_idx
                    return resp
                # 400 自愈（只做一次）：Gemini 各代模型的“关闭思考”值词汇表不一样——
                # 实测 3.5+ 不认 reasoning_effort=none（400 "Request contains an invalid argument"），
                # 最低档是 minimal；2.x/3.0-3.4 认 none。表（reasoning.py）没覆盖到的新代模型
                # 也会在这里自动降级：none→minimal→去掉字段，同 key 原样重发一次；
                # 400 是参数问题不是 key 问题，key 记健康、不换 key。
                if (resp.status_code == 400 and not adapted and
                        isinstance(payload.get("reasoning_effort"), str) and
                        (R.is_gemini_family(up) or "gemini" in str(payload.get("model") or "").lower())):
                    adapted = True
                    current_effort = payload["reasoning_effort"]
                    with contextlib.suppress(Exception):
                        last_body = await resp.aread()
                    with contextlib.suppress(Exception):
                        await resp.aclose()
                    last_status = resp.status_code
                    if current_effort != "minimal":
                        payload["reasoning_effort"] = "minimal"
                    else:
                        payload.pop("reasoning_effort", None)
                    reg.report(up, idx, True)
                    req = client.build_request(
                        "POST", url, json=payload, headers=headers,
                        timeout=ts,
                    )
                    try:
                        resp = await client.send(req, stream=stream)
                    except httpx.HTTPError as exc:
                        last_status, last_body = _classify_http_error(exc)
                        break  # 连接失败/超时不堆重试，换下一个 key
                    if resp.status_code < 400:
                        reg.report(up, idx, True)
                        with contextlib.suppress(Exception):
                            resp.extensions["relay_key_hint"] = hint
                            resp.extensions["relay_key_index"] = key_idx
                        return resp
                    # 还是 400 → 走下面常规错误路径
                with contextlib.suppress(Exception):
                    last_body = await resp.aread()
                # P0：429 抓 retry-after（换 key / 定冷却用）——须在 aclose 前读头
                retry_after = resp.headers.get("retry-after") if resp.status_code == 429 else None
                with contextlib.suppress(Exception):
                    await resp.aclose()
                last_status = resp.status_code
                transient = resp.status_code in (408, 409, 425, 429) or resp.status_code >= 500
                switch_key = resp.status_code in (401, 403)
                if transient or switch_key:
                    reg.report(up, idx, False, http_status=resp.status_code, retry_after=retry_after)
                    fast = transient and t < MAX_TRANSIENT
                    if fast and retry_after:
                        try:
                            ra = float(retry_after)
                        except (TypeError, ValueError):
                            ra = 0.0
                        if ra > 2:      # 上游要求等 >2s（限流）：不堆同 key 快重试，直接换下一个 key
                            fast = False
                    if fast:
                        await asyncio.sleep(0.5 * (t + 1))   # 0.5s / 1s 退避后同 key 重试
                        continue
                    break  # 重试预算用完（或 401/403）→ 换下一个 key
                else:
                    reg.report(up, idx, True)   # 其他 4xx：参数/资源问题，key 没坏、不冷却
                    break
        raise UpstreamError(last_status, last_body, up.platform, key_hint=hint)

    async def send_get(self, reg, up: Upstream, url: str, params: dict, *,
                       timeout: "httpx.Timeout | None" = None) -> httpx.Response:
        """GET 透传（v2.0.0 生成任务状态查询）：与 send() 同一套多 key 轮换 / 健康度语义，
        无请求体，query 参数原样转发（model/model_name 的别名替换在 main 层做完）。"""
        ts = timeout if timeout is not None else httpx.Timeout(up.timeout_s, connect=CONNECT_TIMEOUT_S)
        attempts = max(1, min(len(up.api_keys), 3))
        last_status, last_body = 502, b"no available key"
        hint = ""
        client = self.client_for(up)
        MAX_TRANSIENT = 2
        for i in range(attempts):
            key, idx = reg.next_key(up)
            hint = mask_key(key)
            headers = build_headers(up, key, stream=False)
            for t in range(1 + MAX_TRANSIENT):
                req = client.build_request(
                    "GET", url, params=params, headers=headers, timeout=ts,
                )
                try:
                    resp = await client.send(req)
                except httpx.HTTPError as exc:
                    reg.report(up, idx, False)
                    last_status, last_body = _classify_http_error(exc)
                    break
                if resp.status_code < 400:
                    reg.report(up, idx, True)
                    with contextlib.suppress(Exception):
                        resp.extensions["relay_key_hint"] = hint
                        resp.extensions["relay_key_index"] = int(idx)
                    return resp
                with contextlib.suppress(Exception):
                    last_body = await resp.aread()
                # P0：与 send 同一套错误分级（GET 罕见 429，同样抓 retry-after 定冷却）
                retry_after = resp.headers.get("retry-after") if resp.status_code == 429 else None
                with contextlib.suppress(Exception):
                    await resp.aclose()
                last_status = resp.status_code
                transient = last_status in (408, 409, 425, 429) or last_status >= 500
                switch_key = last_status in (401, 403)
                if transient or switch_key:
                    reg.report(up, idx, False, http_status=last_status, retry_after=retry_after)
                    fast = transient and t < MAX_TRANSIENT
                    if fast and retry_after:
                        try:
                            ra = float(retry_after)
                        except (TypeError, ValueError):
                            ra = 0.0
                        if ra > 2:
                            fast = False
                    if fast:
                        await asyncio.sleep(0.5 * (t + 1))
                        continue
                    break  # 重试预算用完（或 401/403）→ 换下一个 key
                else:
                    reg.report(up, idx, True)   # 其他 4xx：参数/资源问题，key 没坏、不冷却
                    break
        raise UpstreamError(last_status, last_body, up.platform, key_hint=hint)

    async def relay_aggregate(self, *, in_fmt: str, kind: str, body: dict,
                              agg_name: str, client_model: str,
                              request_id: str, started_at: float, stream: bool,
                              est_prompt: int, client_ip: str = "",
                              user_id: int | None = None, client: str = "",
                              dkey_id: int | None = None):
        """v2.2.2 R209：在途计数包裹（容量指标）——实现见 _relay_aggregate_impl。"""
        async with self.inflight_guard():
            return await self._relay_aggregate_impl(
                in_fmt=in_fmt, kind=kind, body=body, agg_name=agg_name,
                client_model=client_model, request_id=request_id, started_at=started_at,
                stream=stream, est_prompt=est_prompt, client_ip=client_ip,
                user_id=user_id, client=client, dkey_id=dkey_id)

    async def _relay_aggregate_impl(self, *, in_fmt: str, kind: str, body: dict,
                              agg_name: str, client_model: str,
                              request_id: str, started_at: float, stream: bool,
                              est_prompt: int, client_ip: str = "",
                              user_id: int | None = None, client: str = "",
                              dkey_id: int | None = None):
        """聚合模型转发：在配置的多个「平台/模型」条目之间轮询 + 失败冷却自动切换
        （和多 key 轮换同一套语义：可重试错误冷却该条目 60s 并换下一个，
        不可重试错误直接返回）。"""
        reg = self.tenants.get(user_id) if user_id is not None else None
        chosen = reg.next_aggregate(agg_name) if reg else None
        if chosen is None:
            return error_response(in_fmt, 404,
                                  f"聚合模型 {agg_name!r} 没有可用条目：配置为空、条目指向上游已删的模型，"
                                  f"或全部条目都在冷却中。请检查控制台「聚合模型」卡片", "aggregate_empty")
        up, up_model, entry = chosen
        last_exc: Optional[UpstreamError] = None
        while True:
            try:
                return await self.relay(
                    in_fmt=in_fmt, kind=kind, body=body, upstream=up, up_model=up_model,
                    client_model=client_model or agg_name, request_id=request_id,
                    started_at=started_at, stream=stream, est_prompt=est_prompt,
                    client_ip=client_ip, user_id=user_id, client=client, dkey_id=dkey_id,
                    propagate_upstream_error=True,
                )
            except UpstreamError as exc:
                reg.report_aggregate(agg_name, entry, False)
                retryable = exc.status in (401, 403, 408, 409, 425, 429) or exc.status >= 500
                if not retryable:
                    raise  # 不可重试（如 400 参数错）：换条目也没用，交给 main 的统一错误处理
                last_exc = exc
                nxt = reg.next_aggregate(agg_name)
                if nxt is None or nxt[2] == entry:
                    break  # 没有别的健康条目（或全冷却回到同一个）
                up, up_model, entry = nxt
                continue
        log.warning("聚合模型 [%s] 所有条目均失败，最后错误: %s", agg_name,
                    last_exc.status if last_exc else "?")
        if last_exc is not None:
            return error_response(in_fmt, last_exc.status if last_exc.status >= 400 else 502,
                                  f"[{agg_name}] 所有条目均失败：{last_exc.message()}", "aggregate_exhausted")
        return error_response(in_fmt, 502, f"[{agg_name}] 没有可用条目", "aggregate_exhausted")

    # ---------------- 记账 ----------------
    def record(self, resp=None, **kw) -> None:
        if resp is not None:
            with contextlib.suppress(Exception):
                kw.setdefault("key_hint", resp.extensions.get("relay_key_hint") or "")
                kw.setdefault("key_index", resp.extensions.get("relay_key_index") or 0)
        # v2.1.0 R153/R154：记账时按租户当时价格配置冻结费用（成功请求才计费：
        # ok + aborted——流被客户端掐断时已消耗的 token 照计；error 一律 0），
        # 并原子扣减下游 key 余额（扣成负数 → 下一次请求入口预检拦截）。
        if kw.get("status") in ("ok", "aborted"):
            uid = kw.get("user_id")
            reg = self.tenants.get(int(uid)) if (self.tenants is not None and uid) else None
            # v2.1.2 R181：价格规则——按实际命中的 (平台, 上游模型) 绑定的规则计费；
            # 未绑定 / 规则不存在 → 免费只统计（旧按模型价格表已废弃，记账时冻结规则价格）
            prices = (reg.resolve_pricing(kw.get("model_alias") or "",
                                          kw.get("platform"), kw.get("model"))
                      if reg is not None else None)
            total, creq, cin, ccache, cout, csec = P.cost_for(
                prices,
                prompt_tokens=kw.get("prompt_tokens") or 0,
                completion_tokens=kw.get("completion_tokens") or 0,
                cached_tokens=kw.get("cached_tokens") or 0,
                seconds=kw.get("seconds") or 0,
            )
            if total > 0:
                kw["cost"], kw["cost_req"], kw["cost_input"] = total, creq, cin
                kw["cost_cache"], kw["cost_output"], kw["cost_second"] = ccache, cout, csec
                dkey = kw.get("dkey_id")
                if dkey:
                    with contextlib.suppress(Exception):
                        self.store.charge_key(int(dkey), total)
        try:
            self.store.record(**kw)
        except Exception:  # 记账失败不能影响转发
            pass

    # ---------------- 主流程 ----------------
    async def relay(
        self,
        *,
        in_fmt: str,
        kind: str,
        body: dict,
        upstream: Upstream,
        up_model: str,
        client_model: str,
        request_id: str,
        started_at: float,
        stream: bool,
        est_prompt: int,
        client_ip: str = "",
        user_id: int | None = None,
        client: str = "",
        dkey_id: int | None = None,
        propagate_upstream_error: bool = False,
    ):
        """v2.2.2 R209：在途计数包裹（容量指标）——实现见 _relay_impl。"""
        async with self.inflight_guard():
            return await self._relay_impl(
                in_fmt=in_fmt, kind=kind, body=body, upstream=upstream, up_model=up_model,
                client_model=client_model, request_id=request_id, started_at=started_at,
                stream=stream, est_prompt=est_prompt, client_ip=client_ip, user_id=user_id,
                client=client, dkey_id=dkey_id, propagate_upstream_error=propagate_upstream_error)

    async def _relay_impl(
        self,
        *,
        in_fmt: str,
        kind: str,
        body: dict,
        upstream: Upstream,
        up_model: str,
        client_model: str,
        request_id: str,
        started_at: float,
        stream: bool,
        est_prompt: int,
        client_ip: str = "",
        user_id: int | None = None,
        client: str = "",
        dkey_id: int | None = None,
        propagate_upstream_error: bool = False,
    ):
        reg = self.tenants.get(user_id) if user_id is not None else None
        out_fmt = upstream.type
        # Google AI Studio 的 OpenAI 兼容 /v1beta/openai/models 返回带 "models/" 前缀的模型 id，
        # 但 chat/completions 只收无前缀的名字（带前缀直接 400）——线边界统一剥掉。
        if out_fmt == "openai" and up_model.startswith("models/"):
            up_model = up_model[len("models/"):]
        stream = bool(body.get("stream")) if stream is None else stream
        # 模型级思考设置：off 时在**发给上游的请求字段上**显式关闭思考
        policy, off_field = Registry.reasoning_rule(upstream, up_model)
        # relay_reasoning：单请求思考档位（OpenAI 系词汇 none/minimal/low/medium/high/max，加 off）——
        # 客户端显式请求时覆盖模型级策略（平台默认关思考但用户想这一次开思考，不用改平台配置）。
        # 该键是 relay 专用载体：发上游前必须剥掉（官方 OpenAI 收到未知键直接 400）。
        rr = body.get("relay_reasoning")
        if rr is not None:
            rr_s = str(rr).strip().lower()
            if rr_s not in ("none", "minimal", "low", "medium", "high", "max", "off"):
                return error_response(in_fmt, 400,
                                      f"relay_reasoning 取值无效 {rr!r}（可选 none/minimal/low/medium/high/max/off）",
                                      "invalid_request")
            policy = "off" if rr_s == "off" else rr_s
            body.pop("relay_reasoning", None)
        payload, url = self._build_payload(in_fmt, out_fmt, kind, body, upstream, up_model,
                                          est_prompt=est_prompt, policy=policy,
                                          off_field=off_field)
        # v2.1.2 R183: 转发前把客户端 max_tokens / max_completion_tokens 钳制到平台输出上限
        # （extra.model_max_output_tokens：模型名 -> 正整数，'*' 通配，别名继承目标模型上限）。
        # 防上游 400 "max_tokens exceeds the limit of N" 被客户端（如 Hermes 的 overflow recovery）
        # 误解析成上下文窗口写回本地缓存（512k 掉到 65.5k 的事故）。未配置时完全不动行为。
        cap = reg.max_output_tokens(upstream, up_model,
                                    (upstream.model_map or {}).get(up_model, ""))
        if cap:
            for _mk in ("max_tokens", "max_completion_tokens"):
                _mv = payload.get(_mk)
                if isinstance(_mv, int) and _mv > cap:
                    payload[_mk] = cap
        # extra_body 只是 OpenAI SDK 客户端侧的载体键：raw HTTP 打上游前要摊平到请求体顶层。
        # Google 的 google.thinking_config（关思考等）必须挂在顶层，原样嵌套发出去上游会直接忽略。
        if out_fmt == "openai" and isinstance(payload.get("extra_body"), dict):
            extra = payload.pop("extra_body")
            for k, v in extra.items():
                payload.setdefault(k, v)
        # Google 思考模型：历史里缺 thought_signature 的 assistant 工具调用自动补哨兵值，
        # 避免 400 "Function call is missing a thought_signature"。平台 extra
        # thought_signature_bypass: false 可关闭补齐。
        if out_fmt == "openai" and (R.is_gemini_family(upstream)
                                     or "gemini" in (up_model or "").lower()) \
                and upstream.extra.get("thought_signature_bypass", True) is not False:
            if inject_thought_signatures(payload):
                pass  # 静默补齐；真实签名已带时不动
        # GBN 窗口重传（流式）：上游流中断 / 缺终止事件 / 空闲超时 → 整包重发，窗口内取成功的一次才转发。
        # extra.gbn 缺省 None = 只对思考档请求（policy 不在 auto/off，含 relay_reasoning 覆盖后）启用，
        # 普通对话保持实时透传不缓冲；True = 该平台上所有流式都走 GBN；False = 关闭。
        gbn_cfg = upstream.extra.get("gbn")
        if gbn_cfg is None:
            gbn = stream and policy not in ("auto", "off")
        else:
            gbn = stream and bool(gbn_cfg)
        gbn_window = max(1, min(int(upstream.extra.get("gbn_window") or 3), 5))
        gbn_idle = float(upstream.extra.get("stream_idle_timeout") or 90.0)
        resp: "httpx.Response | None" = None
        pending: "asyncio.Task | None" = None
        try:
            send_timeout = httpx.Timeout(gbn_idle, connect=CONNECT_TIMEOUT_S) if gbn else None
            hb = SSE_HEARTBEAT_S if stream else 0.0
            if hb > 0:
                # v2.2.9 R242：等上游响应头不过度久等——超过 hb 秒还没回，就把响应头先交给客户端，
                # 进入「首字前 SSE 注释心跳」模式（见 _streaming_response 的 pending 分支），
                # 避免 Cloudflare 524（边缘 ~100s 收不到源站字节即断）与中间代理 idle 超时。
                # hb 内就回 → 走 done 分支，与旧行为完全一致（含错误码 / 聚合 failover）。
                pending = asyncio.create_task(self.send(
                    reg, upstream, url, payload, stream=stream, timeout=send_timeout))
                done, _ = await asyncio.wait({pending}, timeout=hb)
                if done:
                    resp = pending.result()     # UpstreamError → 下面 except（原语义）
                    pending = None
            else:
                resp = await self.send(reg, upstream, url, payload, stream=stream,
                                       timeout=send_timeout)
        except UpstreamError as exc:
            log.warning("上游错误 [%s] HTTP %s: %s", upstream.platform, exc.status, exc.message()[:300])
            self.record(
                request_id=request_id, platform=upstream.platform, model=up_model,
                model_alias=client_model, in_format=in_fmt, stream=stream,
                status="error", http_status=exc.status, error=exc.message(),
                latency_ms=int((time.perf_counter() - started_at) * 1000),
                client_ip=client_ip, reasoning_policy=policy,
                key_hint=getattr(exc, "key_hint", ""),
                user_id=user_id, client=client or "master", dkey_id=dkey_id,
            )
            # 聚合模型 failover：让调用方（relay_aggregate）决定换不换下一个条目
            if propagate_upstream_error:
                raise
            return error_response(in_fmt, exc.status if exc.status >= 400 else 502,
                                  f"[{upstream.platform}] {exc.message()}", "upstream_error")
        except BaseException:
            # 心跳等待期间被取消（客户端断开等）：把还在飞的上游请求一起取消，别留孤儿任务
            if pending is not None and not pending.done():
                pending.cancel()
                with contextlib.suppress(BaseException):
                    await pending
            raise

        if stream:
            return self._streaming_response(
                resp=resp, pending=pending, reg=reg, upstream=upstream, url=url, payload=payload,
                in_fmt=in_fmt, out_fmt=out_fmt, up_model=up_model, client_model=client_model,
                request_id=request_id, started_at=started_at, est_prompt=est_prompt,
                body=body, policy=policy, client_ip=client_ip, user_id=user_id,
                client=client, dkey_id=dkey_id, gbn=gbn, gbn_window=gbn_window,
                gbn_idle=gbn_idle,
            )
        if resp is None:     # 非流式不会走 pending 分支；兜底防 None
            return error_response(in_fmt, 502, f"[{upstream.platform}] 上游无响应", "upstream_error")
        return await self._json_response(
            resp=resp, in_fmt=in_fmt, out_fmt=out_fmt, upstream=upstream,
            up_model=up_model, client_model=client_model, request_id=request_id,
            started_at=started_at, est_prompt=est_prompt,
            policy=policy, client_ip=client_ip, user_id=user_id, client=client, dkey_id=dkey_id,
        )

    # ---------------- 思考控制 ----------------
    # 客户端可能用到的所有“思考相关”字段。策略不是 auto 时，一律先清掉，避免客户端把思考开回来。
    THINKING_KEYS = (
        "reasoning_effort", "reasoning", "thinking", "enable_thinking",
        "thinking_budget", "thinking_budget_tokens", "thinking_config",
        "thinkingConfig", "include_thoughts", "reasoning_effort_level",
    )
    THINKING_OFF_MODES = ("auto", "reasoning_effort", "think", "enable_thinking",
                          "thinking_type", "thinking_object", "chat_template", "none")

    @classmethod
    def _strip_thinking_fields(cls, payload: dict) -> None:
        for k in cls.THINKING_KEYS:
            payload.pop(k, None)
        ctk = payload.get("chat_template_kwargs")
        if isinstance(ctk, dict):
            ctk.pop("enable_thinking", None)
            if not ctk:
                payload.pop("chat_template_kwargs", None)

    @classmethod
    def _thinking_off_payload(cls, upstream: Upstream, out_fmt: str, field: str = "",
                              model: str = "") -> dict:
        """返回要显式写进上游请求体的"关闭思考"字段。

        优先级：模型级指定的 field > extra.thinking_off_payload（自定义 dict）
                > extra.thinking_off（老的平台级写法）> 按平台自动（表见 app/reasoning.py）。
        """
        from . import reasoning

        custom = upstream.extra.get("thinking_off_payload") or upstream.extra.get("reasoning_off_payload")
        mode = str(upstream.extra.get("thinking_off") or "").lower().strip()
        use_field = (field or "").lower().strip()
        if not use_field and mode in cls.THINKING_OFF_MODES:
            use_field = mode           # 老配置继续生效
        return reasoning.off_payload(upstream, out_fmt, model=model,
                                     field=use_field, custom=custom)

    @classmethod
    def _apply_reasoning(cls, payload: dict, out_fmt: str, upstream: Upstream, policy: str,
                         off_field: str = "", model: str = "") -> dict:
        """按模型设置改写发给上游的请求体。

        off：**先清掉客户端所有思考字段，再按平台写入"关闭"字段**——上游收到的请求就是关闭状态。
        low/medium/high：同样以模型设置为准（覆盖客户端值）。
        auto：不动，听客户端的。
        """
        if policy == "auto":
            return payload

        cls._strip_thinking_fields(payload)

        if policy == "off":
            off = cls._thinking_off_payload(upstream, out_fmt, field=off_field, model=model)
            if off:
                payload.update(off)
            return payload

        if out_fmt == "openai":
            payload["reasoning_effort"] = policy
            return payload

        budget = {"low": 1024, "medium": 4096, "high": 8192}.get(policy, 4096)
        max_tokens = int(payload.get("max_tokens") or 8192)
        if max_tokens <= budget:
            payload["max_tokens"] = budget + 1024
        payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        # Anthropic 开思考时 temperature/top_p 必须为默认值
        payload.pop("temperature", None)
        payload.pop("top_p", None)
        return payload

    def _build_payload(self, in_fmt: str, out_fmt: str, kind: str, body: dict,
                       upstream: Upstream, up_model: str, est_prompt: int,
                       policy: str = "auto", off_field: str = "") -> tuple[dict, str]:
        if kind == "messages":
            path_kind = "messages" if out_fmt == "anthropic" else "chat"
        else:
            path_kind = "chat" if out_fmt == "openai" else "messages"
        url = upstream.url_for(path_kind)
        default_max = int(upstream.extra.get("default_max_tokens") or 8192)

        if in_fmt == "openai" and out_fmt == "openai":
            payload = dict(body)
            payload["model"] = up_model
            if payload.get("stream") and upstream.extra.get("inject_stream_usage", True):
                so = dict(payload.get("stream_options") or {})
                so.setdefault("include_usage", True)
                payload["stream_options"] = so
        elif in_fmt == "openai" and out_fmt == "anthropic":
            payload = T.openai_to_anthropic(body, up_model, default_max_tokens=default_max)
        elif in_fmt == "anthropic" and out_fmt == "anthropic":
            payload = {k: v for k, v in body.items() if k != "model"}
            payload["model"] = up_model
            if "max_tokens" not in payload:
                payload["max_tokens"] = default_max
        else:
            payload = T.anthropic_to_openai(body, up_model)
            if payload.get("stream") and upstream.extra.get("inject_stream_usage", True):
                payload["stream_options"] = {"include_usage": True}

        payload = self._apply_reasoning(payload, out_fmt, upstream, policy, off_field, model=up_model)
        if out_fmt == "openai":
            normalize_reasoning_effort(upstream, payload)
        return payload, url

    # ---------------- 流式 ----------------
    def _make_bridge(self, in_fmt: str, out_fmt: str, client_model: str,
                     body: dict, est_prompt: int) -> T.Bridge:
        if in_fmt == "openai" and out_fmt == "openai":
            asked = bool((body.get("stream_options") or {}).get("include_usage"))
            bridge: T.Bridge = T.OpenAIPassthrough(include_usage=asked, swallow_usage=not asked)
        elif in_fmt == "anthropic" and out_fmt == "anthropic":
            bridge = T.AnthropicPassthrough()
        elif in_fmt == "openai" and out_fmt == "anthropic":
            asked = bool((body.get("stream_options") or {}).get("include_usage"))
            bridge = T.AnthropicToOpenAIStream(client_model, include_usage=asked)
        else:
            bridge = T.OpenAIToAnthropicStream(client_model, est_input_tokens=est_prompt)
        return bridge

    def _streaming_response(self, *, resp: "httpx.Response | None",
                            pending: "asyncio.Task | None" = None,
                            reg, upstream: Upstream,
                            url: str, payload: dict, in_fmt: str, out_fmt: str,
                            up_model: str, client_model: str,
                            request_id: str, started_at: float, est_prompt: int,
                            body: dict, policy: str = "auto",
                            client_ip: str = "", user_id: int | None = None,
                            client: str = "", dkey_id: int | None = None,
                            gbn: bool = False, gbn_window: int = 1,
                            gbn_idle: float = 90.0):
        """resp 为上游响应（常规路径）；v2.2.9 R242 慢首字时 resp=None、pending=还在飞的上游
        send 任务——此时先在 gen() 里发 SSE 注释心跳，等 resp 到手再走同一套流式透传。"""
        gw = self

        def _usage_or_estimated(br) -> T.Usage:
            u = br.usage.finish() if br is not None else T.Usage()
            if u.total_tokens == 0:
                u.estimated = True
                u.prompt_tokens = est_prompt
                u.completion_tokens = T.estimate_tokens_from_chars(
                    getattr(br, "text_chars", 0) if br is not None else 0)
                u.total_tokens = u.prompt_tokens + u.completion_tokens
            return u

        def record_once(rk, st: str, err: str, br, ttft_ms: int) -> None:
            u = _usage_or_estimated(br)
            gw.record(
                resp=rk,
                request_id=request_id, platform=upstream.platform, model=up_model,
                model_alias=client_model, in_format=in_fmt, stream=True,
                status=st,
                http_status=rk.status_code if rk is not None else 502,
                error=err,
                latency_ms=int((time.perf_counter() - started_at) * 1000),
                ttft_ms=ttft_ms,
                prompt_tokens=u.prompt_tokens,
                completion_tokens=u.completion_tokens,
                total_tokens=u.total_tokens,
                cached_tokens=u.cached_tokens,
                cache_write_tokens=u.cache_write_tokens,
                reasoning_tokens=u.reasoning_tokens,
                estimated=u.estimated,
                client_ip=client_ip,
                user_id=user_id, client=client, dkey_id=dkey_id,
                reasoning_policy=policy,
            )

        async def gen() -> AsyncIterator[str]:
            nonlocal resp
            if resp is None:
                # v2.2.9 R242：上游响应头超过 SSE_HEARTBEAT_S 才回——响应头已先发给客户端，
                # 这里在等首字期间每 SSE_HEARTBEAT_S 秒吐一行 SSE 注释心跳（保活 CF 边缘/代理/客户端）。
                hb = max(0.05, SSE_HEARTBEAT_S)
                assert pending is not None
                recorded = False
                try:
                    while resp is None:
                        done, _ = await asyncio.wait({pending}, timeout=hb)
                        if not done:
                            yield SSE_KEEPALIVE
                            continue
                        try:
                            resp = pending.result()
                        except UpstreamError as exc:
                            log.warning("慢首字上游错误 [%s] HTTP %s: %s",
                                        upstream.platform, exc.status, exc.message()[:300])
                            msg = f"[{upstream.platform}] {exc.message()[:300]}"
                            if in_fmt == "anthropic":
                                frame = T.sse_frame(json.dumps(
                                    {"type": "error",
                                     "error": {"type": "api_error", "message": msg}},
                                    ensure_ascii=False), event="error")
                            else:
                                frame = T.sse_frame(json.dumps(
                                    {"error": {"message": msg, "type": "api_error",
                                               "code": "upstream_error"}},
                                    ensure_ascii=False))
                            gw.record(
                                request_id=request_id, platform=upstream.platform, model=up_model,
                                model_alias=client_model, in_format=in_fmt, stream=True,
                                status="error", http_status=exc.status, error=exc.message(),
                                latency_ms=int((time.perf_counter() - started_at) * 1000),
                                client_ip=client_ip, reasoning_policy=policy,
                                key_hint=getattr(exc, "key_hint", ""),
                                user_id=user_id, client=client or "master", dkey_id=dkey_id,
                            )
                            recorded = True
                            yield frame
                            return
                except (asyncio.CancelledError, GeneratorExit):
                    # 下游在首字节前就断开：取消还在飞的上游请求，记 aborted（同流中断口径：估算输入照计）
                    if pending is not None and not pending.done():
                        pending.cancel()
                        with contextlib.suppress(BaseException):
                            await pending
                    if not recorded:
                        elapsed_ms = int((time.perf_counter() - started_at) * 1000)
                        gw.record(
                            request_id=request_id, platform=upstream.platform, model=up_model,
                            model_alias=client_model, in_format=in_fmt, stream=True,
                            status="aborted", http_status=200, error="",
                            latency_ms=elapsed_ms, ttft_ms=elapsed_ms,
                            prompt_tokens=est_prompt, completion_tokens=0,
                            total_tokens=est_prompt, estimated=True,
                            client_ip=client_ip, reasoning_policy=policy,
                            user_id=user_id, client=client, dkey_id=dkey_id,
                        )
                    raise
            assert resp is not None
            if gbn:
                # ---- GBN 窗口重传：整包缓冲，成功才转发；窗口耗尽才报错 ----
                attempt = 0
                while True:
                    attempt += 1
                    if attempt == 1:
                        rk = resp
                    else:
                        log.warning("GBN [%s] 窗口 %d/%d 重传整包",
                                    upstream.platform, attempt, gbn_window)
                        try:
                            rk = await gw.send(reg, upstream, url, payload, stream=True,
                                              timeout=httpx.Timeout(
                                                  gbn_idle, connect=CONNECT_TIMEOUT_S))
                        except UpstreamError as exc:
                            yield T.sse_frame(json.dumps({
                                "error": {"message": f"上游流重传失败: {exc.message()[:200]}"}},
                                ensure_ascii=False))
                            record_once(None, "error",
                                        f"GBN 重传上游错误: {exc.message()[:200]}", None, 0)
                            return
                    br = gw._make_bridge(in_fmt, out_fmt, client_model, body, est_prompt)
                    parser = T.SSEParser()
                    frames: list[str] = []
                    err = ""
                    ttft_seen = 0
                    try:
                        async for text in rk.aiter_text():
                            for event, data_lines, comments in parser.feed(text):
                                if comments and not data_lines:
                                    frames.append("".join(c + "\n" for c in comments) + "\n")
                                    continue
                                for frame in br.push(event, "\n".join(data_lines)):
                                    if not ttft_seen and frame.strip():
                                        ttft_seen = int((time.perf_counter() - started_at) * 1000)
                                    frames.append(frame)
                        for event, data_lines, comments in parser.flush():
                            for frame in br.push(event, "\n".join(data_lines)):
                                frames.append(frame)
                        complete = br.finished  # close 前判定：缺终止事件即异常截断
                        for frame in br.close():
                            frames.append(frame)
                        if not complete:
                            err = "上游流未正常结束（缺终止事件）"
                    except (asyncio.CancelledError, GeneratorExit):
                        record_once(rk, "aborted", "", br, ttft_seen)
                        with contextlib.suppress(BaseException):
                            await rk.aclose()
                        raise
                    except httpx.HTTPError as exc:
                        err = f"上游流中断: {exc}"
                        for frame in br.close():
                            frames.append(frame)
                    if not err:
                        for frame in frames:
                            yield frame
                        record_once(rk, "ok", "", br,
                                    ttft_seen or int((time.perf_counter() - started_at) * 1000))
                        with contextlib.suppress(BaseException):
                            await rk.aclose()
                        return
                    with contextlib.suppress(BaseException):
                        await rk.aclose()
                    if attempt < gbn_window:
                        log.warning("GBN [%s] %d/%d: %s → 整包重传",
                                    upstream.platform, attempt, gbn_window, err[:150])
                        continue
                    err = f"{err}（GBN 窗口 {gbn_window} 次重传后仍未成功）"
                    yield T.sse_frame(json.dumps({"error": {"message": err}},
                                                 ensure_ascii=False))
                    record_once(rk, "error", err, br, ttft_seen)
                    return
            # ---- 默认实时透传（GBN 关 / 非思考请求）：零行为变化 ----
            bridge = gw._make_bridge(in_fmt, out_fmt, client_model, body, est_prompt)
            parser = T.SSEParser()
            ttft_ms = 0
            status = "ok"
            error = ""
            try:
                async for text in resp.aiter_text():
                    for event, data_lines, comments in parser.feed(text):
                        if comments and not data_lines:
                            yield "".join(c + "\n" for c in comments) + "\n"
                            continue
                        data = "\n".join(data_lines)
                        for frame in bridge.push(event, data):
                            if not ttft_ms and frame.strip():
                                ttft_ms = int((time.perf_counter() - started_at) * 1000)
                            yield frame
                for event, data_lines, comments in parser.flush():
                    data = "\n".join(data_lines)
                    for frame in bridge.push(event, data):
                        yield frame
                for frame in bridge.close():
                    yield frame
            except (asyncio.CancelledError, GeneratorExit):
                status = "aborted"
                raise
            except httpx.HTTPError as exc:
                status, error = "error", f"上游流中断: {exc}"
                yield T.sse_frame(json.dumps({"error": {"message": error}}, ensure_ascii=False))
            finally:
                usage = bridge.usage.finish()
                estimated = usage.estimated
                if usage.total_tokens == 0:
                    estimated = True
                    usage.prompt_tokens = est_prompt
                    usage.completion_tokens = T.estimate_tokens_from_chars(bridge.text_chars)
                    usage.total_tokens = usage.prompt_tokens + usage.completion_tokens
                if not ttft_ms:
                    ttft_ms = int((time.perf_counter() - started_at) * 1000)
                gw.record(
                    resp=resp,          # 必须带上，否则记账读不到用了哪把 upstream key
                    request_id=request_id, platform=upstream.platform, model=up_model,
                    model_alias=client_model, in_format=in_fmt, stream=True,
                    status=status, http_status=resp.status_code, error=error,
                    latency_ms=int((time.perf_counter() - started_at) * 1000),
                    ttft_ms=ttft_ms,
                    prompt_tokens=usage.prompt_tokens,
                    completion_tokens=usage.completion_tokens,
                    total_tokens=usage.total_tokens,
                    cached_tokens=usage.cached_tokens,
                    cache_write_tokens=usage.cache_write_tokens,
                    reasoning_tokens=usage.reasoning_tokens,
                    estimated=estimated,
                    client_ip=client_ip,
                    user_id=user_id, client=client, dkey_id=dkey_id,
                    reasoning_policy=policy,
                )
                with contextlib.suppress(BaseException):
                    await resp.aclose()

        headers = dict(SSE_HEADERS)
        headers["x-request-id"] = request_id
        headers["x-relay-platform"] = upstream.platform
        headers["x-relay-model"] = up_model
        return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)

    # ---------------- 非流式 ----------------
    async def _json_response(self, *, resp: httpx.Response, in_fmt: str, out_fmt: str,
                             upstream: Upstream, up_model: str, client_model: str,
                             request_id: str, started_at: float, est_prompt: int,
                             policy: str = "auto", client_ip: str = "",
                             user_id: int | None = None, client: str = "",
                             dkey_id: int | None = None):
        try:
            raw = await resp.aread()
        finally:
            with contextlib.suppress(Exception):
                await resp.aclose()
        if resp.status_code >= 400:
            self.record(
                resp=resp,
                request_id=request_id, platform=upstream.platform, model=up_model,
                model_alias=client_model, in_format=in_fmt, stream=False,
                status="error", http_status=resp.status_code,
                error=raw.decode("utf-8", "replace")[:800],
                latency_ms=int((time.perf_counter() - started_at) * 1000),
                client_ip=client_ip, reasoning_policy=policy,
                user_id=user_id, client=client, dkey_id=dkey_id,
            )
            return error_response(in_fmt, resp.status_code,
                                  f"[{upstream.platform}] {raw.decode('utf-8', 'replace')[:500]}",
                                  "upstream_error")
        try:
            data = json.loads(raw)
        except ValueError:
            self.record(
                resp=resp,
                request_id=request_id, platform=upstream.platform, model=up_model,
                model_alias=client_model, in_format=in_fmt, stream=False,
                status="error", http_status=502, error="上游返回非 JSON",
                latency_ms=int((time.perf_counter() - started_at) * 1000),
                client_ip=client_ip, reasoning_policy=policy,
                user_id=user_id, client=client, dkey_id=dkey_id,
            )
            return error_response(in_fmt, 502, "上游返回非 JSON 内容", "bad_upstream_response")

        if in_fmt == "openai" and out_fmt == "anthropic":
            usage = T.usage_from_anthropic((data or {}).get("usage"))
            out = T.anthropic_response_to_openai(data, client_model)
        elif in_fmt == "anthropic" and out_fmt == "openai":
            usage = T.usage_from_openai((data or {}).get("usage"))
            out = T.openai_response_to_anthropic(data, client_model)
        else:
            usage = (T.usage_from_openai if out_fmt == "openai" else T.usage_from_anthropic)(
                (data or {}).get("usage"))
            out = data
            if isinstance(out, dict):
                out["model"] = client_model

        estimated = usage.estimated
        if usage.total_tokens == 0:
            estimated = True
            usage.prompt_tokens = est_prompt
            usage.completion_tokens = T.estimate_tokens_from_chars(
                len(json.dumps(data, ensure_ascii=False)))
            usage.total_tokens = usage.prompt_tokens + usage.completion_tokens

        self.record(
            resp=resp,
            request_id=request_id, platform=upstream.platform, model=up_model,
            model_alias=client_model, in_format=in_fmt, stream=False,
            status="ok", http_status=200,
            latency_ms=int((time.perf_counter() - started_at) * 1000),
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            cached_tokens=usage.cached_tokens,
            cache_write_tokens=usage.cache_write_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            estimated=estimated,
            client_ip=client_ip,
            user_id=user_id, client=client, dkey_id=dkey_id,
            reasoning_policy=policy,
        )
        return JSONResponse(content=out, headers={
            "x-request-id": request_id,
            "x-relay-platform": upstream.platform,
            "x-relay-model": up_model,
        })

    # ---------------- 其它透传（embeddings 等） ----------------
    async def passthrough_json(self, *, url: str, body: dict, upstream: Upstream,
                               up_model: str, client_model: str | None = None,
                               request_id: str, started_at: float,
                               user_id: int | None = None, client: str = "",
                               dkey_id: int | None = None, client_ip: str = "") -> Any:
        """embeddings 透传（v2.0.2）：model 字段改写为上游模型名，走 send 多 key 轮换。
        成功记 token usage；失败记一条 error（含上游原始错误信息）再抛出，
        由入口转 上游4xx / 5xx→502（与 generate 类端点一致）。"""
        reg = self.tenants.get(user_id) if user_id is not None else None
        payload = dict(body)
        payload["model"] = up_model
        alias = client_model or up_model
        try:
            resp = await self.send(reg, upstream, url, payload, stream=False)
        except UpstreamError as exc:
            self.record(request_id=request_id, platform=upstream.platform,
                        model=up_model, model_alias=alias, in_format="openai",
                        stream=False, status="error", http_status=exc.status,
                        error=exc.message()[:800],
                        latency_ms=int((time.perf_counter() - started_at) * 1000),
                        client_ip=client_ip, user_id=user_id, client=client or "master",
                        dkey_id=dkey_id)
            raise
        try:
            data = resp.json()
        finally:
            with contextlib.suppress(Exception):
                await resp.aclose()
        usage = T.usage_from_openai((data or {}).get("usage") if isinstance(data, dict) else None)
        self.record(
            resp=resp,
            request_id=request_id, platform=upstream.platform, model=up_model,
            model_alias=alias, in_format="openai", stream=False, status="ok",
            http_status=resp.status_code,
            latency_ms=int((time.perf_counter() - started_at) * 1000),
            prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
            total_tokens=usage.total_tokens,
            client_ip=client_ip, user_id=user_id, client=client or "master", dkey_id=dkey_id,
        )
        return JSONResponse(content=data, headers={
            "x-request-id": request_id,
            "x-relay-platform": upstream.platform,
            "x-relay-model": up_model,
        })

    # ---------------- 生成类端点透传（images / videos / audio，v2.0.0） ----------------
    # JSON 类（images/videos/audio_speech）走 send（多 key 轮换 + 健康度）；
    # multipart 类（audio_trans）表单重编码易损坏二进制 file 字段，边界原样透传，
    # 只做字节级替换 model 字段值（别名 → 上游模型名）。
    _MPART_MODEL_RE = re.compile(rb'(name="model"[^\r\n]*\r?\n\r?\n)([^\r\n]+)(\r?\n)')
    @classmethod
    def gen_output_info(cls, kind: str, data: Any, resp: "httpx.Response") -> str:
        """生成结果抓进 output_info（请求日志可回看）：JSON → 产物 url/文本/任务 id；二进制 → 字节数。"""
        if isinstance(data, dict):
            items = data.get("data")
            if isinstance(items, list) and items and isinstance(items[0], dict):
                urls = [str(x["url"]) for x in items if isinstance(x, dict) and x.get("url")]
                if urls:
                    return json.dumps({"images": len(urls), "urls": urls[:16]}, ensure_ascii=False)
            for k in ("text", "output"):
                v = data.get(k)
                if isinstance(v, str) and v:
                    return json.dumps({"text": v[:2000]}, ensure_ascii=False)
            if data.get("id"):
                keep = {k: data[k] for k in ("id", "status", "model") if data.get(k)}
                return json.dumps(keep, ensure_ascii=False)
        ct = str(resp.headers.get("content-type") or "application/octet-stream")
        return json.dumps({"audio_bytes": len(resp.content), "content_type": ct}, ensure_ascii=False)

    async def _send_multipart(self, reg, up: Upstream, url: str, raw: bytes,
                              content_type: str, up_model: str) -> "httpx.Response":
        """multipart 透传（音频转写）：key 轮换语义与 send 一致；4xx 不换 key（参数问题），
        连接级失败换下一个 key；form 的 model 字段值按别名替换为上游模型名（字节级）。"""
        client = self.client_for(up)
        ts = httpx.Timeout(up.timeout_s, connect=CONNECT_TIMEOUT_S)
        attempts = max(1, min(len(up.api_keys), 3))
        last_status, last_body = 502, b"no available key"
        hint = ""
        for i in range(attempts):
            key, idx = reg.next_key(up)
            hint = mask_key(key)
            m = self._MPART_MODEL_RE.search(raw)
            if m and up_model and m.group(2).decode("utf-8", "replace") != up_model:
                raw = self._MPART_MODEL_RE.sub(
                    lambda mm: mm.group(1) + up_model.encode("utf-8") + mm.group(3), raw, count=1)
            headers = build_headers(up, key, stream=False)
            # build_headers 用小写键（content-type/accept）：先 pop 掉再设，避免大小写双头
            # 同发（h11/uvicorn 两个都收到，服务端按先到者解析 → multipart 边界丢失）
            headers.pop("content-type", None)
            headers.pop("accept", None)
            headers["Content-Type"] = content_type or "application/octet-stream"
            headers["Accept"] = "application/json"
            headers.pop("anthropic-version", None)
            req = client.build_request("POST", url, content=raw, headers=headers, timeout=ts)
            try:
                resp = await client.send(req)
            except httpx.HTTPError as exc:
                reg.report(up, idx, False)
                last_status, last_body = _classify_http_error(exc)
                break
            if resp.status_code < 400:
                reg.report(up, idx, True)
                with contextlib.suppress(Exception):
                    resp.extensions["relay_key_hint"] = hint
                    resp.extensions["relay_key_index"] = int(idx)
                return resp
            reg.report(up, idx, True)   # 上游有应答 = key 没坏，4xx 是参数问题，重试无益
            last_status = resp.status_code
            last_body = await resp.aread()
            break
        raise UpstreamError(last_status, last_body, up.platform, key_hint=hint)

    async def passthrough_generate(self, *, kind: str, body: dict | None, raw: bytes,
                                   content_type: str, upstream: Upstream,
                                   client_model: str, request_id: str, started_at: float,
                                   user_id: int | None = None, client: str = "",
                                   dkey_id: int | None = None, client_ip: str = "",
                                   alias: str = "") -> Any:
        """生成类端点透传：kind ∈ images | videos | audio_speech | audio_trans。
        - images/videos/audio_speech：JSON body，model 字段改写为上游模型名，走 send（key 轮换）；
        - audio_trans：multipart 原样透传（见 _send_multipart），别名 model 字节级替换；
        - 记账：0 token（生成类不按 token 计），产物/字节数抓进 output_info；
          上游 4xx/5xx 也记一条 status=error（请求日志可查），随后抛出由入口转 4xx/502。"""
        reg = self.tenants.get(user_id) if user_id is not None else None
        url = upstream.url_for(kind)
        # v2.1.1 R176：计费/日志 alias = 客户端请求的模型名（与 chat 流口径一致：
        # 价格表按客户端模型名配置）；未提供时退回上游模型名（老调用方兼容）
        bill_alias = alias or client_model
        try:
            if kind == "audio_trans":
                resp = await self._send_multipart(reg, upstream, url, raw, content_type, client_model)
            else:
                payload = dict(body or {})
                payload["model"] = client_model
                resp = await self.send(reg, upstream, url, payload, stream=False)
        except UpstreamError as exc:
            self.record(request_id=request_id, platform=upstream.platform,
                        model=client_model, model_alias=bill_alias, in_format="openai",
                        stream=False, status="error", http_status=exc.status,
                        error=exc.message()[:800],
                        latency_ms=int((time.perf_counter() - started_at) * 1000),
                        client_ip=client_ip, user_id=user_id, client=client or "master", dkey_id=dkey_id)
            raise
        try:
            ct = str(resp.headers.get("content-type") or "")
            data = None
            if "json" in ct.lower():
                with contextlib.suppress(Exception):
                    data = resp.json()
            out_info = self.gen_output_info(kind, data, resp) if isinstance(data, dict) else \
                (json.dumps({"audio_bytes": len(resp.content), "content_type": ct}, ensure_ascii=False)
                 if data is None else "")
            # v2.1.1 R176：可计费秒数 + TTS 输入 token 计量（记账时冻结，配合价格 second_fee/输入费）
            seconds, sec_src = 0.0, ""
            if kind == "videos":
                try:
                    seconds = max(0.0, float((body or {}).get("seconds") or 0.0))
                except (TypeError, ValueError):
                    seconds = 0.0
                sec_src = "request"
            elif kind == "audio_trans" and isinstance(data, dict):
                for u in (data.get("usage"), data):
                    if not isinstance(u, dict):
                        continue
                    for k in ("duration_seconds", "audio_duration", "duration", "seconds"):
                        v = u.get(k)
                        if isinstance(v, (int, float)) and v > 0:
                            seconds, sec_src = float(v), "response"
                            break
                    if seconds:
                        break
            usage_detail = json.dumps({"seconds": seconds, "src": sec_src}, ensure_ascii=False) \
                            if seconds > 0 else ""
            tts_prompt = T.estimate_tokens(str((body or {}).get("input") or "")) \
                if kind == "audio_speech" else 0
            self.record(resp=resp, request_id=request_id, platform=upstream.platform,
                        model=client_model, model_alias=bill_alias, in_format="openai",
                        stream=False, status="ok", http_status=resp.status_code,
                        latency_ms=int((time.perf_counter() - started_at) * 1000),
                        client_ip=client_ip, user_id=user_id, client=client or "master",
                        dkey_id=dkey_id, estimated=True, output_info=out_info[:4000],
                        seconds=seconds, usage_detail=usage_detail,
                        prompt_tokens=tts_prompt)
        finally:
            with contextlib.suppress(Exception):
                await resp.aclose()
        if isinstance(data, dict):
            return JSONResponse(content=data, headers={"x-request-id": request_id})
        return Response(content=resp.content, media_type=ct or "application/octet-stream",
                        headers={"x-request-id": request_id})
