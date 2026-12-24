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

from . import pricing as P
from . import config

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


async def _deny_ws(websocket, state, user, model, in_format, code, message, err_code) -> None:
    """v2.2.3 R213 补：WS 入口门禁拒绝（余额超额 / 模型绑定越界）——与 chat 端点
    _balance_gate / _model_binding_gate 同口径：写一条 403 审计请求行（in_format=live，
    能查到「谁被拦了」）+ 下发 error JSON 帧 + 关闭连接（自定义 4403）。

    写库/关连全程兜底：门禁绝不因审计写库失败而放行（失败只记日志，仍照常拒绝）。"""
    try:
        store = state.store
        _c = getattr(websocket, "client", None)
        ip = (getattr(_c, "host", "") or "") if _c else ""
        store.record(
            platform="", model=model or "", in_format=in_format, status="error",
            http_status=403, error=f"[{err_code}] {message}"[:800], client_ip=ip,
            user_id=user.get("id"), dkey_id=user.get("_key_id"))
    except Exception:
        log.exception("live 入口门禁审计日志写入失败")
    with suppress(Exception):
        await websocket.send_text(json.dumps(
            {"error": {"code": err_code, "message": message}}, ensure_ascii=False))
    with suppress(Exception):
        await websocket.close(code=code, reason=message[:120])


def _capture_usage(state_box: dict, frame: dict) -> None:
    """v2.2.3 R213：从上游帧（已解析 dict）抓 usageMetadata（Google Live 会话级累计），
    存进 state_box["usage"]（每字段取最后非空值 = 会话累计）。

    Google Live 的 usageMetadata 字段：promptTokenCount（输入）/ **responseTokenCount（输出，
    注意不是 chat 的 candidatesTokenCount）** / cachedContentTokenCount（缓存）/ totalTokenCount。
    可能挂顶层或 serverContent 下；缺 usageMetadata 静默跳过（绝不影响透传）。"""
    um = frame.get("usageMetadata")
    if not um and isinstance(frame.get("serverContent"), dict):
        um = frame["serverContent"].get("usageMetadata")
    if not isinstance(um, dict):
        return

    def _posint(v):
        return v if (isinstance(v, int) and v > 0) else 0
    prompt = _posint(um.get("promptTokenCount"))
    response = _posint(um.get("responseTokenCount")) or _posint(um.get("candidatesTokenCount"))
    cached = _posint(um.get("cachedContentTokenCount"))
    total = _posint(um.get("totalTokenCount"))
    merged = state_box.get("usage") or {}
    if prompt:
        merged["prompt"] = prompt
    if response:
        merged["response"] = response
    if cached:
        merged["cached"] = cached
    if total:
        merged["total"] = total
    if merged:
        state_box["usage"] = merged
        if not state_box.get("_usage_logged"):
            state_box["_usage_logged"] = True
            log.warning("live 首抓 usageMetadata 累计 p=%d r=%d c=%d t=%d",
                        prompt, response, cached, total)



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

    # 1b) demo 页租户门禁（v2.2.6 R223）：租户未勾选 live demo 页（或全局开关未含 live）
    # → 拒连（/v1/demo-access 页面门禁的服务端兜底，防绕过页面 JS 直连 WS；只限 demo 访问面，
    # 勾选仅约束 demo 页 UI，下方模型绑定/余额门禁与真实 API 语义不受影响）
    if "live" not in config.demo_available() or "live" not in (reg.demo_pages or []):
        await _deny_ws(
            websocket, state, user, (websocket.query_params.get("model") or "").strip() or "live", "live", 4403,
            "该租户未开启 Live demo 页（生效 = 全局开关 RELAY_DEMO ∩ 租户在控制台「设置 → Demo 页」的勾选；"
            "账号所有者勾选开启、且 relay 管理员 .env 的 RELAY_DEMO 含 live 后热生效）。",
            "demo_disabled")
        return

    # 2) 模型路由（?model= 必填：聚合名或平台模型；?platform= 可选前缀强制路由）
    model = (websocket.query_params.get("model") or "").strip()
    if not model:
        await websocket.close(code=4400, reason="missing ?model=（聚合名或平台模型）")
        return
    # 2b) 模型绑定门禁（与 chat _model_binding_gate 同口径）：带绑定的 key 只能连白名单模型/聚合名
    _allowed = user.get("_key_models")
    if _allowed and model not in _allowed:
        _sample = "、".join(_allowed[:8]) + ("…" if len(_allowed) > 8 else "")
        await _deny_ws(
            websocket, state, user, model, "live", 4403,
            f"这把 key 未绑定模型 {model!r}（只允许 {len(_allowed)} 个模型：{_sample}）。"
            f"如需访问请在控制台「设置 → 我的 API Key」修改该 key 的模型绑定。",
            "model_not_bound")
        return
    # 2c) 余额限额预检（与 chat _balance_gate 同口径）：扣成负数 → 拒连
    _bal = user.get("_key_balance")
    if _bal is not None and float(_bal) < 0:
        await _deny_ws(
            websocket, state, user, model, "live", 4403,
            f"该 key 余额已不足（余额 ¥{float(_bal):.6f}，扣成负数）：访问已被限制。"
            f"请让账号所有者在控制台「设置 → 我的 API Key」给这把 key 充值余额。",
            "balance_exhausted")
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
    _c = getattr(websocket, "client", None)
    client_ip = (getattr(_c, "host", "") or "") if _c else ""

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

    # 价格规则在会话开始解析一次（按轮计费 + 收尾共用；改价只影响之后会话，同请求级口径）
    prices = reg.resolve_pricing(model, up.platform, up_model)
    async with up_ws:
        summary = await _bridge(websocket, up_ws, up, kidx, user, model, up_model, started,
                                prices=prices, state=state, client_ip=client_ip)
    # 计费已在 _bridge 内完成：每次 generationComplete 按增量记一条 in_format=live 行 + 扣费，
    # 会话结束再补一条 tail 收尾（所有轮之和 = 整场总用量；中途断连也结算已完成轮）
    log.debug("live 会话结算完成 [%s] model=%s turns=%d",
              up.platform, model, summary.get("turns", 0))


async def _bridge(ws, up_ws, up, kidx: int, user: dict, client_model: str,
                  up_model: str, started: float, prices: dict | None = None,
                  state=None, client_ip: str = "") -> dict:
    """双向透传 + 空闲看门狗 + 按轮计费（R213 补(3)）+ 会话结束日志。

    零缓冲设计：音频帧即时转发不积攒（Live 协议音频不可重传，缓冲只会吃内存不增益）。

    setup.model 改写（v2.2.3 R213 补(2)）：客户端可用 llmrelay 名（全名 `平台/模型` / 裸名 / 聚合名）
    连 ?model= 过路由/绑定门禁，但 Google Live 的 setup.model 必须是 `models/<真实上游模型名>`
    （Google 不认识 llmrelay 的平台前缀）——c2u 转发前把 setup.model 统一改写为 `models/<up_model>`。
    """

    idle_s = _idle_timeout()
    state_box = {"last": time.time(), "in": 0, "out": 0,
                 "in_bytes": 0, "out_bytes": 0, "usage": {}, "close_reason": "",
                 "prices": prices,
                 "bill": {"prompt": 0, "response": 0, "cached": 0, "total": 0,
                          "last_time": started, "turns": 0}}

    def _turn_settle(now: float, tail: bool = False) -> None:
        """v2.2.3 R213 补(3)：Live 按轮计费——记一条 in_format=live 请求行 + 原子扣费，
        计「本轮累计 − 上轮已计」的增量（5 维度全算：请求费/输入/缓存/输出/秒费，本轮时长×秒费）。
        所有轮之和 = 整场会话总用量（不重不漏）；tail=True 时结算到会话结束的剩余段。
        记账/扣费 try/except 兜底，失败不影响透传与关连。"""
        usage = state_box.get("usage") or {}
        bill = state_box["bill"]
        cum = {"prompt": int(usage.get("prompt") or 0),
               "response": int(usage.get("response") or 0),
               "cached": int(usage.get("cached") or 0),
               "total": int(usage.get("total") or 0)}
        d_prompt = max(0, cum["prompt"] - bill["prompt"])
        d_resp = max(0, cum["response"] - bill["response"])
        d_cached = max(0, cum["cached"] - bill["cached"])
        d_dur = max(0.0, now - bill["last_time"])
        _total, _creq, cin, ccache, cout, csec = P.cost_for(
            state_box.get("prices"),
            prompt_tokens=d_prompt, completion_tokens=d_resp,
            cached_tokens=d_cached, seconds=d_dur)
        # 收尾段无生成动作 → 不收请求费（只结剩余 token/时长增量）；正常轮才收请求费
        creq = _creq if not tail else 0.0
        total = round(creq + cin + ccache + cout + csec, 6)
        bill["prompt"], bill["response"] = cum["prompt"], cum["response"]
        bill["cached"], bill["total"] = cum["cached"], cum["total"]
        bill["last_time"] = now
        bill["turns"] += 1
        # 收尾段无费用且无未结 token 活动 → 不落行，避免噪声（免费会话若有未结 token 仍写 0 费统计行）
        if tail and total == 0 and not (d_prompt > 0 or d_resp > 0 or d_cached > 0):
            return
        usage_detail = json.dumps({
            "kind": "live", "turn": bill["turns"], "tail": tail,
            "turn_dur_s": round(d_dur, 1),
            "delta_prompt": d_prompt, "delta_completion": d_resp, "delta_cached": d_cached,
            "cum_prompt": cum["prompt"], "cum_completion": cum["response"], "cum_total": cum["total"],
            "frames_out": state_box.get("out", 0),
        }, ensure_ascii=False)
        try:
            state.store.record(
                status="ok", platform=up.platform, model=up_model, in_format="live",
                model_alias=client_model, stream=1, http_status=200,
                latency_ms=int(d_dur * 1000), client_ip=(client_ip or "")[:64],
                user_id=user.get("id"), dkey_id=user.get("_key_id"), key_index=kidx,
                prompt_tokens=d_prompt, completion_tokens=d_resp,
                total_tokens=cum["total"], cached_tokens=d_cached,
                cost=total, cost_req=creq, cost_input=cin, cost_cache=ccache,
                cost_output=cout, cost_second=csec, usage_detail=usage_detail)
        except Exception:
            log.exception("live 按轮记账失败 turn=%d", bill["turns"])
        if total > 0 and user.get("_key_id"):
            try:
                state.store.charge_key(int(user["_key_id"]), total)
            except Exception:
                log.exception("live 按轮扣费失败 key=%s turn=%d", user.get("_key_id"), bill["turns"])
        if not tail:
            log.warning(
                "live 轮结算 turn=%d 增量 p=%d r=%d c=%d 本段 %.1fs cost=%.4f",
                bill["turns"], d_prompt, d_resp, d_cached, d_dur, total)

    def _rewrite_setup_model(text: str) -> str:
        """若本帧是 Google Live setup（含 setup.model 或顶层 model），把模型值改写为
        `models/<up_model>`（真实上游模型名，去 llmrelay 平台前缀）；其余帧 / 非 JSON 原样透传。"""
        try:
            frame = json.loads(text)
        except (ValueError, TypeError):
            return text
        if not isinstance(frame, dict):
            return text
        setup = frame.get("setup")
        touched = False
        if isinstance(setup, dict) and setup.get("model") is not None:
            setup["model"] = "models/" + up_model
            touched = True
        if "model" in frame:
            frame["model"] = "models/" + up_model
        if not touched and "model" not in frame:
            return text
        return json.dumps(frame, ensure_ascii=False)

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
                    state_box["in_bytes"] += len(msg["text"])
                    out_text = _rewrite_setup_model(msg["text"])
                    try:
                        await up_ws.send(out_text)
                    except Exception as e:
                        log.warning("live c2u send error: %s", type(e).__name__)
                        state_box["close_reason"] = "upstream send error"
                        with suppress(Exception):
                            await ws.close(code=1011, reason="发送上游异常")
                        break
                    log.debug("live c2u forwarded %d bytes", len(out_text))
                elif msg.get("bytes") is not None:
                    state_box["close_reason"] = "binary frame（Live 协议只收 JSON 文本帧）"
                    await ws.close(code=1003, reason="Live 协议为 JSON 文本帧：音频请 base64 进 RealtimeInput")
                    return
                continue
            state_box["close_reason"] = "client disconnect"
            log.debug("live c2u client disconnect")
            return

    def _on_u2c_frame(text: str) -> None:
        """u2c 帧 JSON（文本帧，或二进制帧解码后）：抓 usageMetadata + 判轮结束 + 帧结构诊断。
        非 JSON（纯二进制音频）解析失败即原样放行，不影响转发。"""
        try:
            frame = json.loads(text)
        except (ValueError, TypeError):
            frame = None
        if not isinstance(frame, dict):
            return
        # 帧结构诊断（前 40 帧）：确认真实帧里 usageMetadata / turnComplete 的路径与值（生产只读自证；之后静默）
        _fd = state_box.get("_fd", 0) + 1
        state_box["_fd"] = _fd
        if _fd <= 40:
            _scd = frame.get("serverContent")
            _scd = _scd if isinstance(_scd, dict) else {}
            _um = frame.get("usageMetadata") or _scd.get("usageMetadata")
            log.warning(
                "live 帧诊断 #%d top=%s usageMetadata=%s turn=%s gen=%s",
                _fd, sorted(frame.keys()),
                ({k: _um.get(k) for k in ("promptTokenCount", "responseTokenCount",
                                           "candidatesTokenCount", "totalTokenCount",
                                           "cachedContentTokenCount")}
                 if isinstance(_um, dict) else "无"),
                "turnComplete" in frame or "turnComplete" in _scd,
                "generationComplete" in frame or "generationComplete" in _scd)
        _capture_usage(state_box, frame)
        sc = frame.get("serverContent")
        sc = sc if isinstance(sc, dict) else {}
        # 轮结束信号：turnComplete / generationComplete（protobuf 空消息序列化成 {}，必须按 key 是否存在判定）
        if ("turnComplete" in frame or "generationComplete" in frame
                or "turnComplete" in sc or "generationComplete" in sc):
            _turn_settle(time.time(), tail=False)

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
                # Google Live 的帧（含控制帧 usageMetadata/turnComplete）常以二进制下发 → 解码后同样抓 token + 判轮
                log.debug("live u2c recv BINARY %d bytes", len(raw))
                state_box["last"] = time.time()
                state_box["out"] += 1
                state_box["out_bytes"] += len(raw)
                _on_u2c_frame(raw.decode("utf-8", "replace"))
                await ws.send_bytes(raw)
            elif isinstance(raw, str):
                log.debug("live u2c recv TEXT %d bytes: %s", len(raw), raw[:120])
                state_box["last"] = time.time()
                state_box["out"] += 1
                state_box["out_bytes"] += len(raw)
                _on_u2c_frame(raw)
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
    # 收尾：结算从上一轮到会话结束的剩余段（上一轮已覆盖则 no-op）
    _turn_settle(time.time(), tail=True)
    usage = state_box.get("usage") or {}
    summary = {
        "dur": dur,
        "frames_in": state_box["in"], "frames_out": state_box["out"],
        "in_bytes": state_box["in_bytes"], "out_bytes": state_box["out_bytes"],
        "close_reason": state_box["close_reason"] or "done",
        "turns": state_box["bill"]["turns"],
        # Google Live 会话级累计用量（上游 usageMetadata，最后值；规范键 prompt/response/cached/total）
        "prompt_tokens": int(usage.get("prompt") or 0),
        "completion_tokens": int(usage.get("response") or 0),
        "cached_tokens": int(usage.get("cached") or 0),
        "total_tokens": int(usage.get("total") or 0),
    }
    log.info("live 会话结束 [%s] user=%s model=%s up=%s/%s key#%d dur=%.1fs 帧 in=%d out=%d 字节 in=%d out=%d 轮=%d tok in=%d out=%d cache=%d close=%s",
             up.platform, user.get("email") or user.get("id"), client_model,
             up.platform, up_model, kidx, dur, state_box["in"], state_box["out"],
             state_box["in_bytes"], state_box["out_bytes"], summary["turns"],
             summary["prompt_tokens"], summary["completion_tokens"], summary["cached_tokens"],
             summary["close_reason"])
    return summary
