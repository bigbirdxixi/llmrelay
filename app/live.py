"""v2.2.3 R212：/v1/live WebSocket 透传隧道（Google Live API BidiGenerateContent 会话中继）。

客户端直接讲 Google Live JSON 协议（Setup / RealtimeInput / ClientContent …），
llmrelay 不解析业务内容，纯隧道 + 鉴权 + 模型路由 + key 钉定：

  ws(s)://host/v1/live?model=<聚合或平台模型>[&platform=<平台前缀>]
  鉴权：Authorization: Bearer <key> 头（SDK/Node 可设头）或 ?key= 查询参数
        （浏览器 WebSocket 设不了握手头 → 走 query）

语义定案（P1 立项范围，计费 v1 = 只记日志）：
- key 钉定：会话内不轮换不重选（next_key 开局选一次）；上游 401/403 记冷却，下次会话换 key
- 中途断连 = 会话结束（音频不可重传，不做 GBN/续传）；客户端/上游任一侧关闭 → 转告另一侧
- 空闲超时（RELAY_LIVE_IDLE_TIMEOUT_S，缺省 600s）主动关（nginx 侧需配套提 proxy_read_timeout，见 OPS）
- 平台限 Google（Live API 是 Gemini 专有）；model_kind 标 live 的模型放行，未标类型也放行（v1 宽容）
- base_path 说明：WS 端点不过 http 中间件——子路径部署客户端连 ws://<host>/v1/live（不带 base_path 前缀）；
  生产 nginx location /llmrelay/ 已剥前缀，两种形态都通

依赖：websockets>=17.0（上游 ws 客户端，原生支持 proxy=socks5h/http，无需 aiohttp-socks；
      生产直连 Google 无代理 = 零成本）。aiohttp 仍用于 HTTP 路由层（chat 端点），
      但 Live 中继上游侧改用 websockets 以修复代理下的收帧 Bug（R212 实测：aiohttp+socks5h 45s 静默，
      websockets 1.4s 收到 setupComplete）。
上游 URL 可用 RELAY_LIVE_WS_URL 覆盖（测试注 fake ws 上游用；缺省 = Google BidiGenerateContent）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import suppress
from urllib.parse import quote

from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import ConnectionClosed

log = logging.getLogger("relay")

_GOOGLE_LIVE_WS = ("wss://generativelanguage.googleapis.com/ws/"
                   "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")


def _live_ws_url() -> str:
    """上游 Live WS URL（运行时读 env：测试可 monkeypatch；缺省 Google BidiGenerateContent）。"""
    return (os.getenv("RELAY_LIVE_WS_URL") or _GOOGLE_LIVE_WS).strip()


def _idle_timeout() -> float:
    """会话空闲超时（双向都没有帧超过该时长 → 主动关）。缺省 600s。"""
    try:
        return float(os.getenv("RELAY_LIVE_IDLE_TIMEOUT_S") or 600)
    except ValueError:
        return 600.0


def _connect_timeout() -> float:
    """上游开局（connect 握手）限时（RELAY_LIVE_CONNECT_TIMEOUT_S，缺省 45s）。

    缺总超时时，代理节点静默丢包 / Google Live 路径对某些出口 IP 静默 drop
    会让会话永久静默——连接阶段必须限时，3 次全超时后仍发 1011 JSON 错误帧
    （relay_connect_failed），不留无帧黑洞。"""
    try:
        return float(os.getenv("RELAY_LIVE_CONNECT_TIMEOUT_S") or 45)
    except ValueError:
        return 45.0


def _ws_heartbeat() -> float:
    """上游 ws 客户端心跳间隔（缺省 60s；RELAY_LIVE_WS_HEARTBEAT=0 关闭心跳）。"""
    try:
        return float(os.getenv("RELAY_LIVE_WS_HEARTBEAT") or 60)
    except ValueError:
        return 60.0


async def handle(websocket, state) -> None:
    """app.websocket('/v1/live') 入口：鉴权 → 模型路由 → key 钉定 → 双向透传。"""
    from . import reasoning as R
    from .auth import user_for_token

    store = state.store
    reg = state.tenants

    # 1) 鉴权（ws 握手头可带 Authorization；浏览器设不了头 → ?key= 兜底）
    token = (websocket.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    token = token or (websocket.query_params.get("key") or "").strip()
    user = user_for_token(store, token) if token else None
    bad = user is None or user.pop("_key_revoked", False) or user.pop("_key_expired", False)
    if bad:
        await websocket.close(code=4401, reason="auth: 缺 key / 无效 / 已吊销或过期（Authorization Bearer 或 ?key=）")
        return
    reg = reg.get(user["id"]) if reg else None
    if reg is None:
        await websocket.close(code=4401, reason="auth: 该账号无可用的租户注册表")
        return

    # 2) 模型路由（?model= 必填：聚合名或平台模型；?platform= 可选前缀强制路由）
    model = (websocket.query_params.get("model") or "").strip()
    if not model:
        await websocket.close(code=4400, reason="missing ?model=（聚合名或平台模型）")
        return
    resolved = reg.resolve(model, (websocket.query_params.get("platform") or "").strip() or None)
    if resolved is None:
        await websocket.close(code=4404, reason=f"没有找到模型 {model!r} 对应的上游平台（未登记或全在冷却）")
        return
    up, up_model = resolved

    # 3) 平台/类型门禁：v1 仅 Google 平台 + model_kind live（未标类型放行）
    kind_map = (up.extra or {}).get("model_kind") or {}
    mk = kind_map.get(up_model)
    if mk not in (None, "live"):
        await websocket.close(code=4406, reason=f"模型 {up_model} 类型为 {mk}，/v1/live 只收 live 类型模型")
        return
    if not (R.is_gemini_family(up) or "generativelanguage" in (up.base_url or "")):
        await websocket.close(code=4406, reason=f"平台 {up.platform} 非 Google（v1 Live 中继仅支持 Gemini 上游）")
        return

    # 4) key 钉定（开局选一次，会话内不轮换；上游 401/403 记冷却 → 下次会话换 key）
    try:
        key, kidx = reg.next_key(up)
    except RuntimeError as e:
        await websocket.close(code=4400, reason=str(e)[:120])
        return

    await websocket.accept()
    started = time.time()

    # 5) 上游连接（websockets client；平台 proxy → proxy=URL；连接失败先换下一把 key，重试 3 次）
    url = _live_ws_url()
    sep = "&" if "?" in url else "?"
    proxy = up.proxy if up.proxy else None
    log.info("live [%s] upstream connect proxy=%s timeout=%ds",
             up.platform, proxy or "none", int(_connect_timeout()))

    last_err = ""
    up_ws = None
    for attempt in range(3):
        try:
            log.debug("live [%s] ws_connect attempt %d/3", up.platform, attempt + 1)
            up_ws = await asyncio.wait_for(
                ws_connect(
                    url + sep + "key=" + quote(key),
                    proxy=proxy,
                    open_timeout=_connect_timeout(),
                    ping_interval=_ws_heartbeat() or None,
                ),
                _connect_timeout()
            )
            log.info("live [%s] upstream connected ok (attempt %d)", up.platform, attempt + 1)
            break
        except asyncio.TimeoutError:
            last_err = f"上游 Live 连接超时（{int(_connect_timeout())}s/次，共 3 次）——查平台代理出口节点"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            # 鉴权类错误（401/403）：记冷却（下次会话换 key）；连接类错误也重试下一把
            status = getattr(e, "status", 0) or getattr(getattr(e, "__cause__", None), "status", 0)
            if status in (401, 403):
                reg.report(up, kidx, False, http_status=status)
                try:
                    key, kidx = reg.next_key(up)
                except RuntimeError:
                    break
            elif attempt < 2:
                await asyncio.sleep(0.5)

    if up_ws is None:
        with suppress(Exception):
            await websocket.send_text(json.dumps(
                {"error": {"code": "relay_connect_failed",
                           "message": f"上游 Live 连接失败（重试 {attempt + 1} 次）：{last_err[:200]}"}},
                ensure_ascii=False))
        await websocket.close(code=1011, reason="上游 Live 连接失败")
        log.warning("live 会话开局失败 [%s] model=%s key#%d: %s",
                    up.platform, model, kidx, last_err[:300])
        return

    async with up_ws:
        await _bridge(websocket, up_ws, up, kidx, user, model, up_model, started)


async def _bridge(ws, up_ws, up, kidx: int, user: dict, client_model: str,
                  up_model: str, started: float) -> None:
    """双向透传 + 空闲看门狗 + 会话结束日志（R212 计费 v1 = 只记日志，不进价格表）。

    零缓冲设计：音频帧即时转发不积攒（Live 协议音频不可重传，缓冲只会吃内存不增益）。
    """

    idle_s = _idle_timeout()
    state_box = {"last": time.time(), "in": 0, "out": 0, "close_reason": ""}

    async def pump_c2u() -> None:
        """客户端 → 上游（Live 协议 JSON 文本帧；二进制帧关闭——音频须 base64 进 RealtimeInput）。"""
        while True:
            try:
                msg = await ws.receive()
            except Exception as e:
                log.warning("live c2u recv error: %s", type(e).__name__)
                state_box["close_reason"] = "client recv error"
                with suppress(Exception):
                    await ws.close(code=1011, reason="客户端接收异常")
                break
            mtype = msg.get("type")
            log.debug("live c2u recv type=%s", mtype)
            if mtype == "websocket.connect":
                continue
            if mtype == "websocket.receive":
                if msg.get("text") is not None:
                    state_box["last"] = time.time()
                    state_box["in"] += 1
                    try:
                        await up_ws.send(msg["text"])
                    except Exception as e:
                        log.warning("live c2u send error: %s", type(e).__name__)
                        state_box["close_reason"] = "upstream send error"
                        with suppress(Exception):
                            await ws.close(code=1011, reason="发送上游异常")
                        break
                    log.debug("live c2u forwarded %d bytes", len(msg["text"]))
                elif msg.get("bytes") is not None:
                    state_box["close_reason"] = "binary frame（Live 协议只收 JSON 文本帧）"
                    await ws.close(code=1003, reason="Live 协议为 JSON 文本帧：音频请 base64 进 RealtimeInput")
                    return
                continue
            state_box["close_reason"] = "client disconnect"
            log.debug("live c2u client disconnect")
            return

    async def pump_u2c() -> None:
        """上游 → 客户端（转发 TEXT/BINARY；上游 CLOSE → 转告关闭码后结束）。"""
        while True:
            try:
                raw = await up_ws.recv()
            except ConnectionClosed as e:
                log.info("live u2c upstream close code=%s reason=%s", e.code, e.reason)
                state_box["close_reason"] = f"upstream close {e.code}"
                with suppress(Exception):
                    fwd_code = e.code if 1000 <= e.code <= 4999 else 1000
                    await ws.close(code=fwd_code, reason=(e.reason or "")[:100])
                break
            except Exception as e:
                log.warning("live u2c upstream error: %s", type(e).__name__)
                state_box["close_reason"] = "upstream error"
                with suppress(Exception):
                    await ws.close(code=1011, reason="上游异常断开")
                break

            if isinstance(raw, bytes):
                log.debug("live u2c recv BINARY %d bytes", len(raw))
                state_box["last"] = time.time()
                state_box["out"] += 1
                await ws.send_bytes(raw)
            elif isinstance(raw, str):
                log.debug("live u2c recv TEXT %d bytes: %s", len(raw), raw[:120])
                state_box["last"] = time.time()
                state_box["out"] += 1
                await ws.send_text(raw)
            # websockets 把 PING/PONG 内部消化，recv() 只返回 TEXT/BINARY；其它类型不可见

    async def watchdog() -> None:
        # 检查粒度：默认 10s；小超时（测试/严格场景）按 idle/2 收紧，下限 0.5s
        step = max(0.5, min(10.0, idle_s / 2))
        while True:
            await asyncio.sleep(step)
            if time.time() - state_box["last"] > idle_s:
                state_box["close_reason"] = f"idle > {idle_s:.0f}s"
                with suppress(Exception):
                    await ws.close(code=1000, reason=f"空闲超时（>{idle_s:.0f}s 无帧）")
                return

    c2u = asyncio.create_task(pump_c2u())
    u2c = asyncio.create_task(pump_u2c())
    wd = asyncio.create_task(watchdog())
    try:
        done, pending = await asyncio.wait(
            {c2u, u2c, wd}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in pending:
            with suppress(asyncio.CancelledError, Exception):
                await t
        # 收尾：上游侧正常关（重复 close 无害）
        with suppress(Exception):
            await up_ws.close()
    except Exception:
        log.exception("live 桥接异常 [%s] model=%s", up.platform, client_model)
    dur = time.time() - started
    log.info("live 会话结束 [%s] user=%s model=%s up=%s/%s key#%d dur=%.1fs 帧 in=%d out=%d close=%s",
             up.platform, user.get("email") or user.get("id"), client_model,
             up.platform, up_model, kidx, dur, state_box["in"], state_box["out"],
             state_box["close_reason"] or "done")
