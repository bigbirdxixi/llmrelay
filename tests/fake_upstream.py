"""测试用的假上游：同时提供 OpenAI 兼容与 Anthropic Messages 两套接口。

启动方式由 tests/conftest.py 控制（线程里跑 uvicorn）。
所有收到的请求体都记在 RECEIVED 里，方便断言中转站有没有正确注入/翻译参数。
"""
from __future__ import annotations

import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.datastructures import UploadFile

app = FastAPI()
RECEIVED: list[dict] = []
_ONCE_503 = {"hit": False}
_TRUNC: dict[str, int] = {}  # GBN 回归：m-trunc1/m-idle1 仅首次命中截断（后续完整）、m-trunca 永远截断

USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


def _record(path: str, body: dict) -> None:
    RECEIVED.append({"path": path, "body": body, "ts": time.time()})


def _thinking_off(body: dict) -> bool:
    """模拟"遵守关闭思考指令"的上游：只有显式关闭字段才不思考。"""
    if body.get("enable_thinking") is False:
        return True
    th = body.get("thinking")
    if isinstance(th, dict) and th.get("type") == "disabled":
        return True
    ctk = body.get("chat_template_kwargs")
    if isinstance(ctk, dict) and ctk.get("enable_thinking") is False:
        return True
    if str(body.get("reasoning_effort") or "").lower() in ("none", "minimal"):
        return True
    return False


def _anthropic_thinking_on(body: dict) -> bool:
    """真实 Anthropic 语义：thinking 只在 type=enabled/adaptive 时才思考，省略＝关。"""
    th = body.get("thinking")
    if not isinstance(th, dict):
        return False
    return str(th.get("type") or "").lower() in ("enabled", "adaptive")


def _sse(obj) -> str:
    if isinstance(obj, str):
        return f"data: {obj}\n\n"
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _aevent(name: str, obj: dict) -> str:
    return f"event: {name}\ndata: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


# ---------------------------------------------------------------- OpenAI 兼容
@app.get("/v1/models")
async def models():
    return {"object": "list", "data": [{"id": "fake-gpt"}, {"id": "fake-gpt-2"}]}


# 「/x401」前缀变体：chat 与 models 都 401（模拟 key 真的坏了——
# 探测时 /models 目录也 401 → 判定 key 级错误，保留清单不写回）
@app.get("/x401/v1/models")
async def models_x401():
    return JSONResponse(status_code=401, content={
        "error": {"message": "Invalid API key", "type": "authentication_error"}})

# v2.2.4 R215：上游 /models 条目自带上下文窗口字段的形态（relay 抓取 model_context 用）——
# ctx-meta 正整数 / ctx-str 数字字符串 / ctx-max 兜底键 max_context_tokens 都抓；
# ctx-plain 无字段 / ctx-bad 非数值 / ctx-zero 非正 / ctx-in 输入输出上限（上限≠窗口，不抓）
@app.get("/ctxmeta/v1/models")
async def models_ctxmeta():
    return {"object": "list", "data": [
        {"id": "ctx-plain"},
        {"id": "ctx-meta", "context_length": 512000},
        {"id": "ctx-str", "context_length": "65536"},
        {"id": "ctx-max", "max_context_tokens": 131072},
        {"id": "ctx-bad", "context_length": "unknown"},
        {"id": "ctx-zero", "context_length": 0},
        {"id": "ctx-in", "max_input_tokens": 999999, "max_tokens": 4096},
    ]}


# v2.2.7 R224：上游 /models 条目自带的模型元数据（窗口 + 输出上限）——relay 抓取为
# extra.model_upstream_meta 快照，/v1/models 对未自定义的模型透传：
# up-both 两个顶层键 / up-out-only max_completion_tokens 字符串 / up-or OpenRouter 形态
# top_provider.max_completion_tokens / up-in-only 只有输入/输出旧键（max_tokens 不抓）/
# up-plain 无字段 / up-bad 非法值不抓
@app.get("/upmeta/v1/models")
async def models_upmeta():
    return {"object": "list", "data": [
        {"id": "up-both", "context_length": 262144, "max_output_tokens": 32768},
        {"id": "up-out-only", "max_completion_tokens": "16384"},
        {"id": "up-or", "context_length": 131072,
         "top_provider": {"max_completion_tokens": 8192}},
        {"id": "up-in-only", "max_input_tokens": 999999, "max_tokens": 4096},
        {"id": "up-plain"},
        {"id": "up-bad", "max_output_tokens": "nope"},
    ]}


@app.post("/x401/v1/chat/completions")
async def chat_x401():
    return JSONResponse(status_code=401, content={
        "error": {"message": "Invalid API key", "type": "authentication_error"}})


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    _record("/v1/chat/completions", body)
    if body.get("fail"):
        return JSONResponse(status_code=400, content={
            "error": {"message": "fake upstream rejected: " + str(body["fail"]), "type": "invalid_request_error"}})

    # 模拟真实 Google 端点行为（2026-11-09 实测）：gemini 系模型的 reasoning_effort 词汇表
    # 里没有 "none"（3.5+ 实测 400 "Request contains an invalid argument"），发 none 就拒；
    # minimal/low/medium/high 正常。
    # 真实行为按代分：2.x/3.0-3.4 收 none；3.5+（含 3.6/3.7/3.8/3.9/4.x 等未知名）不收。
    mname = str(body.get("model") or "").lower()
    if mname.startswith("gemini") and body.get("reasoning_effort") == "none":
        suffix = mname.split("gemini-", 1)[-1]
        if suffix.startswith(("3.5", "3.6", "3.7", "3.8", "3.9", "4", "5")):
            return JSONResponse(status_code=400, content={
                "error": {"message": "Request contains an invalid argument.",
                          "status": "INVALID_ARGUMENT", "code": 400}})

    # 模拟 NVIDIA NIM 按账号授权模型：key 没授权的模型 404（拉模型列表有、调用 404）
    if mname.startswith("m-x404"):
        return JSONResponse(status_code=404, content={
            "status": 404, "title": "Not Found",
            "detail": "Function: Not found for account 'TEST'"})
    # 生成类模型（图像/视频）：chat 端点 400 + 专用端点提示（模拟 agnes/zhipu 行为，
    # 探测应判「gen 保留」而非 removed）
    if mname.startswith("m-genimg"):
        return JSONResponse(status_code=400, content={
            "error": {"message": "image model 'm-genimg' 需使用 /v1/images/generations 端点调用",
                      "type": "invalid_request_error"}})
    if mname.startswith("m-genvid"):
        return JSONResponse(status_code=400, content={
            "error": {"message": "该模型为视频模型，请使用 /v1/videos 端点生成",
                      "type": "invalid_request_error"}})
    # embedding 模型：chat 端点 400 + /v1/embeddings 提示（模拟 agnes/OpenAI 行为，
    # 探测应判「embed 保留」并把 model_kind 自动回填 embedding）
    if mname.startswith("m-genemb"):
        return JSONResponse(status_code=400, content={
            "error": {"message": "embedding model 'm-genemb' 需使用 /v1/embeddings 端点调用",
                      "type": "invalid_request_error"}})
    # google gemini-embedding-* 同款签名：chat 端点 404 "models/… is not found"，
    # 报错里没有任何 /embeddings 提示（OpenAI 兼容层的 embedding-only 模型特征，
    # 探测需按模型名兜底去 /v1/embeddings 重验）；/v1/embeddings 端点正常服务该模型
    if mname.startswith("fake-gemini-embedding"):
        return JSONResponse(status_code=404, content={
            "error": {"code": 404, "message": f"models/{mname} is not found",
                      "status": "NOT_FOUND"}})
    if mname.startswith("m-400sse"):
        return JSONResponse(status_code=400, content={
            "error": {"message": "当前模型不支持SSE调用方式", "type": "invalid_request_error"}})
    # v2.1.2 R183: m-maxout* 模型有 65536 输出上限（模拟真实 agnes 平台
    # "max_tokens exceeds the limit of 65536" 的 400）：超限 400，恰好等于放行
    if mname.startswith("m-maxout"):
        _mt = body.get("max_tokens")
        if isinstance(_mt, int) and _mt > 65536:
            return JSONResponse(status_code=400, content={
                "error": {"message": "max_tokens exceeds the limit of 65536",
                          "type": "invalid_request_error"}})
    # 慢模型加长版：3s 才响应（R91 读超时区分测试用：探测短超时 1s 时触发 ReadTimeout，
    # 验证「上游响应慢」不算连接级 connfail、不触发连续 3 个放弃）
    if mname.startswith("m-slow3"):
        import asyncio as _aio
        await _aio.sleep(3.0)
    # v2.2.9 R242 慢首字心跳回归：m-hbfail 先睡 0.9s 再回 400（上游响应头晚于心跳间隔才到 → 先心跳后错误帧）
    if mname.startswith("m-hbfail"):
        import asyncio as _aio
        await _aio.sleep(0.9)
        return JSONResponse(status_code=400, content={
            "error": {"message": "fake slow fail", "type": "invalid_request_error"}})
    # 慢模型：探测取消测试用（每次调用睡 0.8s，让「停止探测」有可观察的截断效果）
    if mname.startswith("m-slow"):
        import asyncio as _aio
        await _aio.sleep(0.8)
    # GBN 回归（R185+）：m-trunc1*/m-idle1* 仅首次命中截断（后续完整流）、m-trunca* 永远截断
    trunc_hits = 0
    if mname.startswith("m-trunc") or mname.startswith("m-idle"):
        _TRUNC[mname] = _TRUNC.get(mname, 0) + 1
        trunc_hits = _TRUNC[mname]
    # key 级错误：探测时不得因此删模型
    if mname.startswith("m-x401"):
        return JSONResponse(status_code=401, content={
            "error": {"message": "Invalid API key", "type": "authentication_error"}})
    # 模拟 NVIDIA NIM 的瞬时 503（content safety screening）：首次 503、重试 200
    if mname.startswith("m-503once"):
        if not _ONCE_503["hit"]:
            _ONCE_503["hit"] = True
            return JSONResponse(status_code=503, content={
                "error": {"message": "content safety screening is temporarily unavailable"}})

    model = body.get("model")
    want_tool = bool(body.get("tools"))
    want_reasoning = ("reasoner" in (model or "")) and not _thinking_off(body)
    stream = bool(body.get("stream"))

    if not stream:
        msg = {"role": "assistant", "content": "hello from fake openai"}
        if want_reasoning:
            msg["reasoning_content"] = "fake thinking process"
        if want_tool:
            msg = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_abc", "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city":"Beijing"}'}}]}
        return {
            "id": "chatcmpl-fake", "object": "chat.completion", "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "message": msg,
                         "finish_reason": "tool_calls" if want_tool else "stop"}],
            "usage": USAGE,
        }

    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

    async def gen():
        base = {"id": "chatcmpl-fake", "object": "chat.completion.chunk",
                "created": int(time.time()), "model": model}
        yield _sse({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""},
                                         "finish_reason": None}]})
        if want_reasoning:
            for rp in ("思考", " 一下", " 再说"):
                yield _sse({**base, "choices": [{"index": 0,
                                                 "delta": {"reasoning_content": rp},
                                                 "finish_reason": None}]})
        # GBN 回归（R185-R188）：m-trunca* 永久无终止事件断流；m-trunc1*/m-idle1* 仅首次命中
        # m-idle1 首次：发前两件后挂起 30s（触发客户端 stream_idle_timeout 读超时）
        _ALWAYS_TRUNC = "m-trunca"   # 永远截断的模型（m-trunc + a）
        if mname == _ALWAYS_TRUNC or (mname in ("m-trunc1", "m-idle1") and trunc_hits == 1):
            for piece in ("hello", " from"):
                yield _sse({**base, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
            if mname == "m-idle1":
                import asyncio as _aio
                await _aio.sleep(30)
            return  # 异常断流：无 finish_reason /
        for piece in ("hello", " from", " fake"):
            yield _sse({**base, "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}]})
        if want_tool:
            yield _sse({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0, "id": "call_abc", "type": "function",
                "function": {"name": "get_weather", "arguments": ""}}]}, "finish_reason": None}]})
            yield _sse({**base, "choices": [{"index": 0, "delta": {"tool_calls": [{
                "index": 0, "function": {"arguments": '{"city":"Beijing"}'}}]}, "finish_reason": None}]})
        yield _sse({**base, "choices": [{"index": 0, "delta": {},
                                         "finish_reason": "tool_calls" if want_tool else "stop"}]})
        if include_usage:
            yield _sse({**base, "choices": [], "usage": USAGE})
        yield _sse("[DONE]")

    return StreamingResponse(gen(), media_type="text/event-stream")


# ---------------------------------------------------------------- 生成类端点（images/videos/audio，v2.0.0 透传测试）
@app.post("/v1/images/generations")
async def images_gen(request: Request):
    body = await request.json()
    _record("/v1/images/generations", body)
    m = str(body.get("model") or "")
    if m.startswith("m-genbad"):
        return JSONResponse(status_code=400, content={
            "error": {"message": "fake image gen rejected: model not enabled",
                      "type": "invalid_request_error"}})
    n = max(1, min(int(body.get("n") or 1), 8))
    return {"created": int(time.time()),
            "data": [{"url": f"https://fake.example/gen-{m}-{i}.png"} for i in range(n)]}


@app.post("/v1/images/edits")
async def images_edits(request: Request):
    """v2.2.10 R244：图像编辑/图生图端点（JSON，参考图字段原样记录供断言）。"""
    body = await request.json()
    _record("/v1/images/edits", body)
    m = str(body.get("model") or "")
    if m.startswith("m-editbad"):
        return JSONResponse(status_code=400, content={
            "error": {"message": "fake image edits rejected: model not enabled",
                      "type": "invalid_request_error"}})
    if m.startswith("m-editplain"):
        # 非 JSON 200 兜底场景（坑 16）：上游 200 但 content-type 非 json（用已 import 的 Response）
        return Response("fake plain image bytes", media_type="text/plain")
    return {"created": int(time.time()),
            "data": [{"url": f"https://fake.example/edit-{m}-0.png"}]}


@app.post("/custom_image_edits")
async def custom_image_edits(request: Request):
    """完整 URL/自定义路径覆盖（extra.images_edits_path）的目标端点（v2.2.10 R244）。"""
    body = await request.json()
    _record("/custom_image_edits", body)
    m = str(body.get("model") or "")
    return {"created": int(time.time()),
            "data": [{"url": f"https://fake.example/custom-edit-{m}-0.png"}]}


@app.post("/v1/videos")
async def videos_gen(request: Request):
    body = await request.json()
    _record("/v1/videos", body)
    m = str(body.get("model") or "")
    return {"id": f"vid-{m}", "status": "queued", "model": m,
            "expires_at": int(time.time()) + 3600}


@app.get("/v1/videos")
async def videos_status_q(request: Request):
    """视频任务状态查询（GET，v2.0.0）：echo query 参数，便于回归断言别名替换。"""
    qp = dict(request.query_params)
    _record("/v1/videos[GET]", qp)
    return {"video_id": qp.get("video_id"), "model_name": qp.get("model_name"),
            "status": "completed",
            "content": [{"url": "https://fake.example/vid-out.mp4"}]}


@app.get("/custom_video_status")
async def custom_video_status(request: Request):
    """完整 URL 覆盖（extra.videos_status_path）的目标端点。"""
    qp = dict(request.query_params)
    _record("/custom_video_status[GET]", qp)
    return {"video_id": qp.get("video_id"), "status": "completed"}


@app.get("/r189_video_status")
async def r189_video_status(request: Request):
    """R189: Agnes 式扁平任务状态（顶层 id/status/progress/url）；video_id=t-404 模拟任务不存在。"""
    qp = dict(request.query_params)
    _record("/r189_video_status[GET]", qp)
    if qp.get("video_id") == "t-404":
        return JSONResponse(status_code=404, content={"error": "task not found: t-404"})
    return {"id": f"task-{qp.get('video_id')}", "status": "completed", "progress": 100,
            "url": "https://fake.example/r189-vid.mp4", "seconds": 10}


@app.get("/r189_video_status_plain")
async def r189_video_status_plain(request: Request):
    """R189: 部分上游状态查询返回非 JSON 200（纯文本）→ 日志回落记 bytes/ct。"""
    _record("/r189_video_status_plain[GET]", dict(request.query_params))
    return Response(content=b"task t-plain: completed (10s)", media_type="text/plain")


@app.post("/v1/audio/speech")
async def audio_speech(request: Request):
    body = await request.json()
    _record("/v1/audio/speech", body)
    audio = b"ID3\x04fake-mp3-audio"
    return Response(content=audio, media_type="audio/mpeg")


@app.post("/v1/audio/transcriptions")
async def audio_trans(request: Request):
    form = await request.form()
    model = str(form.get("model") or "")
    f = form.get("file")
    nbytes = 0
    if isinstance(f, UploadFile):
        nbytes = len(f.file.read())
    _record("/v1/audio/transcriptions",
            {"model": model, "file_bytes": nbytes, "language": str(form.get("language") or "")})
    # v2.1.1 R176：模拟上游上报音频时长（OpenAI 系 usage 字段），供转写按秒计费计量
    return {"text": "hello from fake transcription", "model": model,
            "usage": {"duration_seconds": 30}}


# ---------------------------------------------------------------- embeddings（v2.0.2 透传测试）
@app.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    _record("/v1/embeddings", body)
    m = str(body.get("model") or "")
    # 模拟上游「该 embedding 模型已下线/未授权」：chat 端点 4xx 指路也救不回来的 404
    if m.startswith("m-embgone"):
        return JSONResponse(status_code=404, content={
            "error": {"message": "The model 'm-embgone' does not exist",
                      "type": "invalid_request_error"}})
    inp = body.get("input")
    texts = inp if isinstance(inp, list) else [inp]
    n = max(1, len(texts or [""]))
    return {"object": "list",
            "data": [{"object": "embedding", "index": i,
                      "embedding": [0.1] * 8} for i in range(n)],
            "model": m,
            "usage": {"prompt_tokens": 8 * n, "total_tokens": 8 * n}}


# ---------------------------------------------------------------- Anthropic
@app.post("/v1/messages")
async def messages(request: Request):
    body = await request.json()
    _record("/v1/messages", body)
    if body.get("fail"):
        return JSONResponse(status_code=400, content={
            "type": "error", "error": {"type": "invalid_request_error",
                                       "message": "fake anthropic rejected"}})
    # v2.1.2 R183: m-maxout* 在 anthropic 系端点同样有 65536 输出上限
    _m = str(body.get("model") or "")
    if _m.startswith("m-maxout"):
        _mt = body.get("max_tokens")
        if isinstance(_mt, int) and _mt > 65536:
            return JSONResponse(status_code=400, content={
                "type": "error", "error": {"type": "invalid_request_error",
                                            "message": "max_tokens exceeds the limit of 65536"}})
    model = body.get("model")
    want_tool = bool(body.get("tools"))
    want_thinking = ("thinking" in (model or "")) and _anthropic_thinking_on(body)
    stream = bool(body.get("stream"))
    usage = {"input_tokens": 12, "output_tokens": 5}

    if not stream:
        content = ([{"type": "text", "text": "hello from fake claude"}] if not want_tool else
                   [{"type": "tool_use", "id": "toolu_1", "name": "get_weather",
                     "input": {"city": "Beijing"}}])
        if want_thinking:
            content = [{"type": "thinking", "thinking": "fake claude thinking"}] + content
        return {"id": "msg_fake", "type": "message", "role": "assistant", "model": model,
                "content": content,
                "stop_reason": "tool_use" if want_tool else "end_turn",
                "stop_sequence": None, "usage": usage}

    async def gen():
        yield _aevent("message_start", {
            "type": "message_start",
            "message": {"id": "msg_fake", "type": "message", "role": "assistant", "model": model,
                        "content": [], "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": 12, "output_tokens": 1, "cache_read_input_tokens": 4}}})
        block = 0
        if want_thinking:
            yield _aevent("content_block_start", {
                "type": "content_block_start", "index": block,
                "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            for tp in ("先", "想一想"):
                yield _aevent("content_block_delta", {
                    "type": "content_block_delta", "index": block,
                    "delta": {"type": "thinking_delta", "thinking": tp}})
            yield _aevent("content_block_stop", {"type": "content_block_stop", "index": block})
            block += 1
        if want_tool:
            yield _aevent("content_block_start", {
                "type": "content_block_start", "index": block,
                "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {}}})
            for part in ('{"city"', ': "Beijing"}'):
                yield _aevent("content_block_delta", {
                    "type": "content_block_delta", "index": block,
                    "delta": {"type": "input_json_delta", "partial_json": part}})
        else:
            yield _aevent("content_block_start", {
                "type": "content_block_start", "index": block,
                "content_block": {"type": "text", "text": ""}})
            for piece in ("hello", " from", " fake claude"):
                yield _aevent("content_block_delta", {
                    "type": "content_block_delta", "index": block,
                    "delta": {"type": "text_delta", "text": piece}})
        yield _aevent("content_block_stop", {"type": "content_block_stop", "index": block})
        yield _aevent("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use" if want_tool else "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 5}})
        yield _aevent("message_stop", {"type": "message_stop"})

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/v1/messages/count_tokens")
async def count_tokens(request: Request):
    await request.json()
    return {"input_tokens": 12}


# ---------------------------------------------------------------- 假的"网页版聊天"页面
WEB_CHAT_PAGE = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>Fake Web Chat</title></head>
<body>
  <h3>Fake Web Chat</h3>
  <div id="answer"></div>
  <textarea id="prompt" placeholder="发消息"></textarea>
  <button id="send">发送</button>
  <button id="newchat">新对话</button>
<script>
const ta = document.getElementById('prompt');
const box = document.getElementById('answer');
document.getElementById('newchat').onclick = () => { box.textContent = ''; };
async function send(){
  const q = ta.value.trim();
  if(!q) return;
  ta.value = '';
  box.textContent = '';
  const reply = 'ECHO: ' + q;
  for (const ch of reply){
    box.textContent += ch;
    await new Promise(r => setTimeout(r, 15));
  }
}
document.getElementById('send').onclick = send;
ta.addEventListener('keydown', e => { if(e.key === 'Enter' && !e.shiftKey){ e.preventDefault(); send(); } });
</script>
</body></html>"""


@app.get("/webchat")
async def webchat():
    from fastapi.responses import HTMLResponse
    return HTMLResponse(WEB_CHAT_PAGE)
