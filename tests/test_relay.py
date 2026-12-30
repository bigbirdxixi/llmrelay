"""端到端门禁测试：真 HTTP 打到假上游，验证转发、翻译、用量落库。"""
from __future__ import annotations

import json

import pytest

from tests import conftest  # noqa: E402  (fixture 运行后才有的账号 key 要按模块属性取)
from tests.conftest import sse_parse  # noqa: E402


def _latest():
    from app.main import store
    rows = store.recent(1)
    assert rows, "没有写入任何用量记录"
    return rows[0]


# ---------------------------------------------------------------- R1 鉴权
def test_r1_auth_missing_and_bad_key(client):
    r = client.post("/v1/chat/completions", json={"model": "fake/fake-gpt", "messages": []})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "invalid_api_key"

    r = client.post("/v1/messages", json={"model": "fake/fake-gpt", "messages": []},
                    headers={"x-api-key": "wrong"})
    assert r.status_code == 401
    assert r.json()["type"] == "error"
    assert r.json()["error"]["type"] == "authentication_error"

    ok = client.get("/v1/models", headers={"authorization": f"Bearer {conftest._TEST_API_KEY}"})
    assert ok.status_code == 200


# ---------------------------------------------------------------- R2 非流式透传
def test_r2_openai_nonstream_passthrough(client, hdr):
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}],
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["choices"][0]["message"]["content"] == "hello from fake openai"
    assert r.headers["x-relay-platform"] == "fake"

    rec = _latest()
    assert rec["platform"] == "fake" and rec["model"] == "fake-gpt"
    assert rec["prompt_tokens"] == 11 and rec["completion_tokens"] == 7
    assert rec["total_tokens"] == 18 and rec["estimated"] == 0
    assert rec["status"] == "ok" and rec["stream"] == 0


# ---------------------------------------------------------------- R3 流式透传（默认吞 usage 尾包）
def test_r3_openai_stream_passthrough(client, hdr):
    body = {"model": "fake/fake-gpt", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json=body) as r:
        assert r.status_code == 200
        events = sse_parse(r.iter_lines())
    datas = [d for _, d in events]
    assert datas[-1] == "[DONE]"
    text = ""
    for d in datas[:-1]:
        obj = json.loads(d)
        for ch in obj.get("choices") or []:
            text += (ch.get("delta") or {}).get("content") or ""
    assert text == "hello from fake"
    # 客户端没要 include_usage，就不该看到只含 usage 的尾包
    assert not any(json.loads(d).get("usage") for d in datas[:-1] if json.loads(d).get("choices") == [])

    rec = _latest()
    assert rec["stream"] == 1
    assert rec["total_tokens"] == 18, "应该拿到上游精确 usage 而不是估算"
    assert rec["estimated"] == 0
    assert rec["ttft_ms"] >= 0


# ---------------------------------------------------------------- R4 客户端要 include_usage
def test_r4_openai_stream_include_usage(client, hdr):
    body = {"model": "fake/fake-gpt", "stream": True, "stream_options": {"include_usage": True},
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json=body) as r:
        datas = [d for _, d in sse_parse(r.iter_lines())]
    usage_chunks = [json.loads(d) for d in datas if d != "[DONE]" and json.loads(d).get("usage")]
    assert usage_chunks, "客户端要求了 include_usage，必须收到 usage 尾包"
    assert usage_chunks[-1]["usage"]["total_tokens"] == 18


# ---------------------------------------------------------------- R5 OpenAI 下游 -> Anthropic 上游（流式翻译）
def test_r5_openai_downstream_anthropic_upstream_stream(client, hdr):
    body = {"model": "fakeclaude/fake-claude", "stream": True,
            "messages": [{"role": "system", "content": "be nice"},
                         {"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json=body) as r:
        assert r.status_code == 200, r.text
        datas = [d for _, d in sse_parse(r.iter_lines())]

    from tests import fake_upstream
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/messages"][-1]["body"]
    assert sent["system"] == "be nice"
    assert sent["model"] == "fake-claude"
    assert sent["max_tokens"] > 0
    assert sent["stream"] is True

    assert datas[-1] == "[DONE]"
    text = ""
    for d in datas[:-1]:
        obj = json.loads(d)
        assert obj["object"] == "chat.completion.chunk"
        for ch in obj.get("choices") or []:
            text += (ch.get("delta") or {}).get("content") or ""
    assert text == "hello from fake claude"

    rec = _latest()
    # anthropic usage: input 12 + cache_read 4, output 5
    assert rec["prompt_tokens"] == 16 and rec["completion_tokens"] == 5
    assert rec["cached_tokens"] == 4


# ---------------------------------------------------------------- R6 Anthropic 下游 -> Anthropic 上游（透传）
def test_r6_anthropic_downstream_anthropic_upstream(client, hdr):
    body = {"model": "fakeclaude/fake-claude", "max_tokens": 64, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/messages", headers=hdr, json=body) as r:
        assert r.status_code == 200, r.text
        events = sse_parse(r.iter_lines())
    names = [e for e, _ in events]
    assert names[0] == "message_start"
    assert "content_block_delta" in names and names[-1] == "message_stop"
    assert any(e == "message_delta" for e in names)
    text = ""
    for name, data in events:
        if name == "content_block_delta":
            text += json.loads(data)["delta"]["text"]
    assert text == "hello from fake claude"

    rec = _latest()
    assert rec["in_format"] == "anthropic"
    assert rec["total_tokens"] == 21


# ---------------------------------------------------------------- R7 Anthropic 下游 -> OpenAI 上游（流式翻译）
def test_r7_anthropic_downstream_openai_upstream_stream(client, hdr):
    body = {"model": "fake/fake-gpt", "max_tokens": 64, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/messages", headers=hdr, json=body) as r:
        assert r.status_code == 200, r.text
        events = sse_parse(r.iter_lines())
    names = [e for e, _ in events]
    assert names[0] == "message_start", names
    assert names[-1] == "message_stop"
    assert "content_block_start" in names and "content_block_stop" in names
    text = ""
    for name, data in events:
        if name == "content_block_delta":
            d = json.loads(data)["delta"]
            assert d["type"] == "text_delta"
            text += d["text"]
    assert text == "hello from fake"
    # message_delta 里带真实 output_tokens
    md = [json.loads(d) for n, d in events if n == "message_delta"][0]
    assert md["delta"]["stop_reason"] == "end_turn"
    assert md["usage"]["output_tokens"] == 7

    rec = _latest()
    assert rec["in_format"] == "anthropic" and rec["platform"] == "fake"


# ---------------------------------------------------------------- R8 非流式双向翻译
def test_r8_nonstream_bidirectional_translation(client, hdr):
    # OpenAI 下游 -> Anthropic 上游
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fakeclaude/fake-claude", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hello from fake claude"
    assert body["choices"][0]["finish_reason"] == "stop"

    # Anthropic 下游 -> OpenAI 上游
    r = client.post("/v1/messages", headers=hdr, json={
        "model": "fake/fake-gpt", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["type"] == "message" and body["role"] == "assistant"
    assert body["content"][0] == {"type": "text", "text": "hello from fake openai"}
    assert body["stop_reason"] == "end_turn"
    assert body["usage"]["input_tokens"] == 11


# ---------------------------------------------------------------- R9 工具调用翻译
def test_r9_tool_call_translation(client, hdr):
    tools = [{"type": "function", "function": {
        "name": "get_weather", "description": "weather",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]

    # OpenAI 格式请求 -> Anthropic 上游：工具定义要变成 input_schema
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fakeclaude/fake-claude", "tools": tools,
        "messages": [{"role": "user", "content": "北京天气"}]})
    assert r.status_code == 200, r.text
    from tests import fake_upstream
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/messages"][-1]["body"]
    assert sent["tools"][0]["name"] == "get_weather"
    assert sent["tools"][0]["input_schema"]["properties"]["city"]["type"] == "string"
    tc = r.json()["choices"][0]["message"]["tool_calls"][0]
    assert tc["function"]["name"] == "get_weather"
    assert json.loads(tc["function"]["arguments"]) == {"city": "Beijing"}
    assert r.json()["choices"][0]["finish_reason"] == "tool_calls"

    # Anthropic 格式请求 -> OpenAI 上游：工具要变成 function 形状
    r = client.post("/v1/messages", headers=hdr, json={
        "model": "fake/fake-gpt", "max_tokens": 64,
        "tools": [{"name": "get_weather", "description": "weather",
                   "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}}}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": "北京天气"}]}]})
    assert r.status_code == 200, r.text
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
    assert sent["tools"][0]["type"] == "function"
    assert sent["tools"][0]["function"]["name"] == "get_weather"
    block = r.json()["content"][0]
    assert block["type"] == "tool_use" and block["input"] == {"city": "Beijing"}
    assert r.json()["stop_reason"] == "tool_use"


# ---------------------------------------------------------------- R10 模型列表
def test_r10_models_listing(client, hdr):
    r = client.get("/v1/models", headers=hdr)
    assert r.status_code == 200
    ids = [m["id"] for m in r.json()["data"]]
    assert "fake/fake-gpt" in ids and "fake-gpt" in ids and "fakeclaude/fake-claude" in ids
    assert [m for m in r.json()["data"] if m["id"] == "fake/fake-gpt"][0]["owned_by"] == "fake"

    # Anthropic 形状
    r = client.get("/v1/models", headers={"authorization": f"Bearer {conftest._TEST_API_KEY}",
                                          "anthropic-version": "2023-06-01"})
    assert r.status_code == 200
    assert r.json()["data"][0]["type"] == "model"
    assert r.json()["has_more"] is False


# ---------------------------------------------------------------- R11 count_tokens
def test_r11_count_tokens(client, hdr):
    r = client.post("/v1/messages/count_tokens", headers=hdr, json={
        "model": "fakeclaude/fake-claude", "messages": [{"role": "user", "content": "hello"}]})
    assert r.status_code == 200
    assert r.json()["input_tokens"] == 12

    r = client.post("/v1/messages/count_tokens", headers=hdr, json={
        "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hello world"}]})
    assert r.status_code == 200
    assert r.json()["input_tokens"] > 0 and r.json()["estimated"] is True


# ---------------------------------------------------------------- R12 错误处理
def test_r12_error_paths(client, hdr):
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "nope/nothing", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "model_not_found"

    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "fail": "boom", "messages": [{"role": "user", "content": "x"}]})
    assert r.status_code == 400
    assert "boom" in json.dumps(r.json())
    rec = _latest()
    assert rec["status"] == "error" and rec["http_status"] == 400


# ---------------------------------------------------------------- R13 统计聚合
def test_r13_stats_aggregation(client, hdr):
    r = client.get("/api/stats/summary?days=1&group_by=platform", headers=hdr)
    assert r.status_code == 200
    rows = {x["k"]: x for x in r.json()["data"]}
    assert "fake" in rows and "fakeclaude" in rows
    assert rows["fake"]["requests"] > 0 and rows["fake"]["total_tokens"] > 0

    r = client.get("/api/stats/summary?days=1&group_by=model", headers=hdr)
    keys = [x["k"] for x in r.json()["data"]]
    assert any(k.startswith("fake/") for k in keys)

    r = client.get("/api/stats/series?days=7", headers=hdr)
    body = r.json()
    assert len(body["rows"]) == 7 and set(body["platforms"]) >= {"fake", "fakeclaude"}
    assert sum(row["total"] for row in body["rows"]) > 0

    r = client.get("/api/overview", headers=hdr)
    assert r.json()["totals"]["total_requests"] > 0

    r = client.get("/api/stats/export.csv?days=7", headers=hdr)
    assert r.status_code == 200 and "platform" in r.text.splitlines()[0]


# ---------------------------------------------------------------- R14 上游收到注入的 usage 参数
def test_r14_stream_usage_injection(client, hdr):
    from tests import fake_upstream
    body = {"model": "fake/fake-gpt", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json=body) as r:
        list(r.iter_lines())
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
    assert (sent.get("stream_options") or {}).get("include_usage") is True, \
        "中转站应主动要求上游返回 usage，才能精确记账"


# ---------------------------------------------------------------- R16 管理 API
def test_r16_admin_crud(client, hdr):
    r = client.get("/api/providers", headers=hdr)
    assert r.status_code == 200
    platforms = [p["platform"] for p in r.json()["data"]]
    assert "fake" in platforms
    fake = [p for p in r.json()["data"] if p["platform"] == "fake"][0]
    assert "…" in fake["api_keys"][0], "列表里的 key 必须是掩码"
    assert fake["key_count"] == 1

    # 提交掩码 -> 保留原 key
    payload = {"platform": "fake", "name": "Fake OpenAI", "type": "openai",
               "base_url": fake["base_url"], "api_keys": fake["api_keys"],
               "models": fake["models"], "enabled": True}
    r = client.post("/api/providers", headers=hdr, json=payload)
    assert r.status_code == 200, r.text
    from app.main import store, tenants
    reg = tenants.get(store.first_admin()["id"])
    up = reg.find("fake")
    assert up.api_keys == ["sk-fake-openai"], "掩码回传不能覆盖真实 key"

    # 新增一个平台再删掉
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "tmp-prov", "name": "临时", "type": "openai",
        "base_url": "https://example.com/v1", "api_keys": ["sk-x"], "models": ["m1"]})
    assert r.status_code == 200
    assert reg.find("tmp-prov") is not None
    assert client.delete("/api/providers/tmp-prov", headers=hdr).status_code == 200
    assert reg.find("tmp-prov") is None

    # 真实探测 / prov/测试
    r = client.post("/api/providers/fake/refresh-models", headers=hdr)
    assert r.status_code == 200 and r.json()["count"] == 2
    r = client.post("/api/providers/fake/test", headers=hdr)
    assert r.status_code == 200 and r.json()["ok"] is True


# ---------------------------------------------------------------- R17 控制台页面
def test_r17_dashboard_page_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "LLM Relay" in r.text
    assert "api/overview" in r.text


# ---------------------------------------------------------------- R18 model_map 别名
def test_r18_model_alias_routing(client, hdr):
    from tests import fake_upstream

    # ① platform/别名
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/gpt-cheap", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    assert fake_upstream.RECEIVED[-1]["body"]["model"] == "fake-gpt", "别名应被翻成真实模型名"

    # ② 裸别名（不用前缀，也不用把别名写进 models）
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "gpt-cheap", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    assert fake_upstream.RECEIVED[-1]["body"]["model"] == "fake-gpt"

    # ③ 别名也要能在 /v1/models 里被发现
    ids = [m["id"] for m in client.get("/v1/models", headers=hdr).json()["data"]]
    assert "fake/gpt-cheap" in ids and "gpt-cheap" in ids


# ---------------------------------------------------------------- R19 关闭思考：OpenAI 上游（字段上显式关闭）
def test_r19_reasoning_off_openai_upstream(client, hdr):
    from tests import fake_upstream

    body = {"model": "fakereason/fake-reasoner", "stream": True,
            "reasoning_effort": "high",  # 客户端想思考，平台策略强制关闭
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json=body) as r:
        datas = [d for _, d in sse_parse(r.iter_lines())]
    reasoning, text = "", ""
    for d in datas[:-1]:
        for ch in (json.loads(d).get("choices") or []):
            delta = ch.get("delta") or {}
            reasoning += delta.get("reasoning_content") or ""
            text += delta.get("content") or ""
    assert text == "hello from fake", "正文不能丢"
    assert reasoning == "", "上游已经不思考了，自然没有思考内容"

    sent = fake_upstream.RECEIVED[-1]["body"]
    assert sent.get("reasoning_effort") == "none", "必须显式写关闭字段，而不是只把客户端的删掉"
    rec = _latest()
    assert rec["reasoning_policy"] == "off"


# ---------------------------------------------------------------- R20 关闭思考：Anthropic 上游（字段上显式关闭）
def test_r20_reasoning_off_anthropic_upstream(client, hdr):
    from tests import fake_upstream

    body = {"model": "fakethink/fake-claude-thinking", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json=body) as r:
        datas = [d for _, d in sse_parse(r.iter_lines())]
    reasoning, text = "", ""
    for d in datas[:-1]:
        for ch in (json.loads(d).get("choices") or []):
            delta = ch.get("delta") or {}
            reasoning += delta.get("reasoning_content") or ""
            text += delta.get("content") or ""
    assert text == "hello from fake claude"
    assert reasoning == ""
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert "thinking" not in sent, "Anthropic 上游省略 thinking 就是关闭，不该发 disabled"


# ---------------------------------------------------------------- R21 关闭思考：Anthropic 上下游都是 Anthropic
def test_r21_reasoning_off_anthropic_passthrough(client, hdr):
    from tests import fake_upstream

    body = {"model": "fakethink/fake-claude-thinking", "max_tokens": 64, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/messages", headers=hdr, json=body) as r:
        events = sse_parse(r.iter_lines())
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert "thinking" not in sent, "Anthropic 原生协议省略 thinking 即为关闭"
    starts = [json.loads(d) for n, d in events if n == "content_block_start"]
    assert starts and all(blk["content_block"]["type"] == "text" for blk in starts), \
        "上游不思考了，就不该有思考块"
    text = ""
    for n, d in events:
        if n == "content_block_delta":
            text += json.loads(d)["delta"].get("text", "")
    assert text == "hello from fake claude"


# ---------------------------------------------------------------- R22 开启思考（medium）
def test_r22_reasoning_on_anthropic_upstream(client, hdr):
    from tests import fake_upstream

    body = {"model": "fakethinkon/fake-claude-thinking", "stream": True,
            "temperature": 0.3, "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}]}
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json=body) as r:
        datas = [d for _, d in sse_parse(r.iter_lines())]
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert sent["thinking"] == {"type": "enabled", "budget_tokens": 4096}
    assert "temperature" not in sent, "开思考时 temperature 必须移除"
    reasoning = ""
    for d in datas[:-1]:
        for ch in (json.loads(d).get("choices") or []):
            reasoning += (ch.get("delta") or {}).get("reasoning_content") or ""
    assert reasoning, "策略不是 off 时思考内容应正常下发"


# ---------------------------------------------------------------- R23 记录来源 IP
def test_r23_client_ip_recorded(client, hdr):
    client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
    rec = _latest()
    assert rec["client_ip"], "应记录来源 IP（反代场景靠 X-Forwarded-For 还原）"


# ---------------------------------------------------------------- R24 客户端硬要思考也要被覆盖
def test_r24_client_thinking_overridden_when_off(client, hdr):
    from tests import fake_upstream

    body = {"model": "fakethink/fake-claude-thinking", "max_tokens": 128, "stream": True,
            "thinking": {"type": "enabled", "budget_tokens": 2000},  # 客户端强行要思考
            "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]}
    with client.stream("POST", "/v1/messages", headers=hdr, json=body) as r:
        events = sse_parse(r.iter_lines())
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert "thinking" not in sent, "客户端传的思考必须被覆盖成关闭（Anthropic 省略即关）"
    starts = [json.loads(d) for n, d in events if n == "content_block_start"]
    assert starts and all(b["content_block"]["type"] == "text" for b in starts)


# ---------------------------------------------------------------- R25 模型级思考覆盖
def test_r25_model_level_reasoning_off(client, hdr):
    """同一平台里只关某个模型的思考，别的模型照旧。"""
    from tests import fake_upstream

    # ① 被单独关掉的模型：出站必须带关闭字段
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json={
            "model": "fakemodel/fake-reasoner", "stream": True,
            "reasoning_effort": "high",
            "messages": [{"role": "user", "content": "hi"}]}) as r:
        datas = [d for _, d in sse_parse(r.iter_lines())]
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert sent.get("reasoning_effort") == "none", "模型级策略应覆盖客户端的 effort"
    reasoning = "".join(
        (ch.get("delta") or {}).get("reasoning_content") or ""
        for d in datas[:-1] for ch in (json.loads(d).get("choices") or []))
    assert reasoning == ""
    assert _latest()["reasoning_policy"] == "off"

    # ② 同平台的另一个模型：不受影响，客户端值原样透传
    #    （这个平台 extra 里还躺着 "reasoning": "off"，必须被忽略 —— 平台级开关已取消）
    with client.stream("POST", "/v1/chat/completions", headers=hdr, json={
            "model": "fakemodel/fake-gpt", "stream": True,
            "reasoning_effort": "high",
            "messages": [{"role": "user", "content": "hi"}]}) as r:
        list(r.iter_lines())
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert sent.get("reasoning_effort") == "high", "平台级 thinking 已废弃，不该影响任何模型"
    assert _latest()["reasoning_policy"] == "auto"


# ---------------------------------------------------------------- R31 模型级可指定"关闭写法"
def test_r31_model_level_off_field(client, hdr):
    from tests import fake_upstream

    with client.stream("POST", "/v1/chat/completions", headers=hdr, json={
            "model": "fakefield/fake-gpt", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}) as r:
        list(r.iter_lines())
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert sent.get("enable_thinking") is False, "模型级指定的关闭写法应生效"
    assert "reasoning_effort" not in sent, "不该同时用自动选出来的 reasoning_effort"


# ---------------------------------------------------------------- R32 按平台自动挑关闭字段（同 Hermes）
def test_r32_auto_off_payload_per_platform():
    from types import SimpleNamespace

    from app import reasoning

    def up(platform, url, name=""):
        return SimpleNamespace(platform=platform, name=name or platform, base_url=url)

    cases = [
        ("ollama", "https://ollama.com/v1", {"reasoning_effort": "none", "think": False}),
        ("local", "http://127.0.0.1:11434/v1", {"reasoning_effort": "none", "think": False}),
        ("zhipu", "https://open.bigmodel.cn/api/paas/v4", {"thinking": {"type": "disabled"}}),
        ("qwen", "https://dashscope.aliyuncs.com/compatible-mode/v1", {"enable_thinking": False}),
        ("openrouter", "https://openrouter.ai/api/v1", {"reasoning": {"enabled": False, "effort": "none"}}),
        ("kimi", "https://api.moonshot.cn/v1", {"thinking": {"type": "disabled"}}),
        ("agnes", "https://apihub.agnes-ai.com/v1", {"reasoning_effort": "none"}),
    ]
    for platform, url, want in cases:
        got = reasoning.auto_off_payload(up(platform, url), "openai")
        assert got == want, f"{platform} 的关闭字段不对: {got} != {want}"

    # Anthropic 原生协议没有 disabled 类型，省略 thinking 就是关闭
    assert reasoning.auto_off_payload(up("claude", "https://api.anthropic.com"), "anthropic") == {}
    # GLM-5.3 拒绝 disabled，只能降到最低档
    assert reasoning.auto_off_payload(
        up("zhipu", "https://api.z.ai/api/paas/v4"), "openai", "glm-5.3") == {"reasoning_effort": "low"}


# ---------------------------------------------------------------- R33 客户端开思考，上游收到的是关闭（端到端）
def test_r33_client_thinking_on_upstream_gets_off(client, hdr):
    from tests import fake_upstream

    with client.stream("POST", "/v1/chat/completions", headers=hdr, json={
            "model": "fakeollama/beam", "stream": True, "reasoning_effort": "high",
            "messages": [{"role": "user", "content": "hi"}]}) as r:
        list(r.iter_lines())
    sent = fake_upstream.RECEIVED[-1]["body"]
    assert sent.get("reasoning_effort") == "none", f"上游应收到 none，实际 {sent.get('reasoning_effort')}"
    assert sent.get("think") is False, "Ollama 还要发 think:false"


# ---------------------------------------------------------------- R35 web 会话自动按对话隔离


# ---------------------------------------------------------------- R36 用量统计带 API Key 维度
def test_r36_usage_group_by_api_key(client, hdr):
    from app.gateway import mask_key

    client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fakemulti/multi-gpt", "messages": [{"role": "user", "content": "hi"}]})
    rec = _latest()
    assert rec["key_hint"], "每条记录都要写明用了哪个上游 key"
    assert rec["key_hint"] == mask_key("sk-multi-aaaa1111")
    assert "…" in rec["key_hint"], "key 要打码，不能明文入库"

    r = client.get("/api/stats/summary?days=1&group_by=key", headers=hdr).json()
    rows = [x for x in r["data"] if "fakemulti" in x["k"]]
    assert rows, f"按 key 聚合必须有 fakemulti 的行: {r['data']}"
    assert any(rec["key_hint"] in x["k"] for x in rows), f"聚合结果要带上 key: {rows}"

    # 两个 key 在配置里，统计能区分出当前用的是第一个
    ids = [m["id"] for m in client.get("/v1/models", headers=hdr).json()["data"]]
    assert "fakemulti/multi-gpt" in ids


# ---------------------------------------------------------------- R37 曲线支持按维度取（前端多选联动用）
def test_r37_series_group_by(client, hdr):
    client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
    client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fakemulti/multi-gpt", "messages": [{"role": "user", "content": "hi"}]})

    by_model = client.get("/api/stats/series?days=1&group_by=model", headers=hdr).json()
    assert by_model["keys"], by_model
    assert "fakemulti/multi-gpt" in by_model["keys"]
    assert len(by_model["rows"]) == 1 and by_model["rows"][0]["day"]
    # rows 里每个 key 都是一列，前端直接画
    for k in by_model["keys"]:
        assert k in by_model["rows"][0]

    by_plat = client.get("/api/stats/series?days=1&group_by=platform", headers=hdr).json()
    assert "fake" in by_plat["keys"] and "fakemulti" in by_plat["keys"]
    assert by_plat["platforms"] == by_plat["keys"], "platforms 是 keys 的别名，老代码继续可用"

    by_key = client.get("/api/stats/series?days=1&group_by=key", headers=hdr).json()
    assert any("sk-" in k or "·" in k for k in by_key["keys"]), by_key["keys"]

    total = client.get("/api/stats/series?days=1&group_by=total", headers=hdr).json()
    assert total["keys"] == ["合计"]

    # 未知维度回落到按平台，不报错
    fallback = client.get("/api/stats/series?days=1&group_by=whatever", headers=hdr).json()
    assert "fake" in fallback["keys"]


# ---------------------------------------------------------------- R38 反代子路径（/llmrelay/v1）
def test_r38_base_path_prefix(client, hdr):
    from app import config

    old = config.get_base_path()
    try:
        assert config.set_base_path("/llmrelay/") == "/llmrelay", "要自动规整成 /llmrelay"
        # 带前缀：模型列表 / 健康检查 / 控制台
        assert client.get("/llmrelay/v1/models", headers=hdr).status_code == 200
        assert client.get("/llmrelay/healthz").status_code == 200
        assert client.get("/llmrelay/").status_code == 200
        # 不带前缀照样能用（本地直连不受影响）
        assert client.get("/v1/models", headers=hdr).status_code == 200
        assert client.get("/healthz").status_code == 200
        # /llmrelay 没有斜杠 → 307 到 /llmrelay/（否则控制台相对路径算错）
        r = client.get("/llmrelay", follow_redirects=False)
        assert r.status_code in (307, 308) and r.headers["location"].endswith("/llmrelay/")
        # 转发照常
        r = client.post("/llmrelay/v1/chat/completions", headers=hdr, json={
            "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200
    finally:
        config.set_base_path(old)
    # 清空后前缀失效
    assert client.get("/llmrelay/v1/models", headers=hdr).status_code == 404




# ---------------------------------------------------------------- R39 多账号：注册登录 + 数据隔离
def _session_cookie(client, email, password):
    """登录拿会话 cookie，并清空 client 自带的 cookie jar（免得污染别的测试）。"""
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    tok = r.cookies.get("relay_session") or ""
    client.cookies.clear()
    assert tok, "登录必须下发会话 cookie"
    return {"relay_session": tok}


def test_r39_accounts_register_login_isolation(client, hdr):
    fake = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
            if p["platform"] == "fake"][0]

    # 1) 注册（库里已有 admin，所以 bob 是普通账号，且需邮箱确认）
    r = client.post("/api/auth/register", json={"email": "bob@test.local", "password": "bob-password"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["user"]["role"] == "user", "第一个之后的注册者不是管理员"
    assert body["pending"] is True and body["api_key"] == "", "未确认账号：无会话、不发 Key"
    assert not r.cookies.get("relay_session")
    # 点邮件里的确认链接（magic link）→ active + 默认 Key，再登录拿会话
    import app.auth as _A
    store = client.app.state.store
    bob = store.get_user_by_email("bob@test.local")
    link = _A.build_email_link(store, bob, "http://testserver")
    assert client.get(link).status_code == 200
    assert store.get_user_by_email("bob@test.local")["status"] == "active"
    bob_key = store.list_api_keys(bob["id"])[0]["key"]
    assert bob_key.startswith("sk-relay-")
    r = client.post("/api/auth/login", json={"email": "bob@test.local", "password": "bob-password"})
    assert r.status_code == 200, "确认后正常登录"
    cb = {"relay_session": r.cookies.get("relay_session")}
    client.cookies.clear()

    # 2) 会话生效
    st = client.get("/api/auth/status", cookies=cb).json()
    assert st["user"] and st["user"]["email"] == "bob@test.local"

    # 3) 上游平台隔离
    bob_platforms = [x["platform"] for x in client.get("/api/providers", cookies=cb).json()["data"]]
    assert "fake" not in bob_platforms, f"平台必须隔离: {bob_platforms}"

    # 4) 下游 key 隔离
    bh = {"authorization": f"Bearer {bob_key}"}
    ids = [m["id"] for m in client.get("/v1/models", headers=bh).json()["data"]]
    assert "fake/fake-gpt" not in ids, f"模型必须隔离: {ids}"
    r = client.post("/v1/chat/completions", headers=bh, json={
        "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 404, "不能跨账号调用别人的上游"

    # 5) bob 自己加平台后就能用
    r = client.post("/api/providers", cookies=cb, json={
        "platform": "bobplat", "name": "Bob 的", "type": "openai",
        "base_url": fake["base_url"], "api_keys": ["sk-bob-up"], "models": ["bob-model"]})
    assert r.status_code == 200, r.text
    assert "bobplat/bob-model" in [m["id"] for m in client.get("/v1/models", headers=bh).json()["data"]]
    r = client.post("/v1/chat/completions", headers=bh, json={
        "model": "bobplat/bob-model", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text

    # 6) 普通账号不能调管理员接口
    assert client.get("/api/users", cookies=cb).status_code == 403

    # 7) 管理员能看到所有账号，并能按账号看数据
    users = client.get("/api/users", headers=hdr).json()["data"]
    emails = [u["email"] for u in users]
    assert "bob@test.local" in emails and len(users) >= 2
    bob_id = [u["id"] for u in users if u["email"] == "bob@test.local"][0]
    mine = client.get(f"/api/stats/summary?days=1&group_by=platform&tenant={bob_id}",
                      headers=hdr).json()
    assert any("bobplat" in row["k"] for row in mine["data"]), mine
    allrows = client.get("/api/stats/summary?days=1&group_by=platform&tenant=all",
                         headers=hdr).json()
    assert len(allrows["data"]) >= len(mine["data"])


# ---------------------------------------------------------------- R40 账号管理：建号/禁用/改密
def test_r40_admin_user_management(client, hdr, monkeypatch):
    r = client.post("/api/users", headers=hdr, json={
        "email": "carol@test.local", "password": "carol-password", "role": "user"})
    assert "api_key" not in r.json(), "管理员建号不应拿到租户的 key"
    from app.main import store as _st
    carol_key = _st.reveal_api_key(_st.list_api_keys(r.json()["user"]["id"])[0]["id"])
    uid = r.json()["user"]["id"]

    # 登录 / 退出 / 错密码
    cc = {"relay_session": ""}
    r = client.post("/api/auth/login", json={"email": "carol@test.local", "password": "carol-password"})
    assert r.status_code == 200, r.text
    cc["relay_session"] = r.cookies.get("relay_session")
    client.cookies.clear()
    assert client.get("/api/auth/status", cookies=cc).json()["user"]["email"] == "carol@test.local"
    assert client.post("/api/auth/login", json={
        "email": "carol@test.local", "password": "wrong-password"}).status_code == 401
    client.cookies.clear()
    assert client.post("/api/auth/logout", cookies=cc).status_code == 200
    assert client.get("/api/auth/status", cookies=cc).json()["user"] is None

    # 禁用 → key 立即失效
    assert client.patch(f"/api/users/{uid}", headers=hdr,
                        json={"status": "disabled"}).status_code == 200
    assert client.get("/v1/models", headers={"authorization": f"Bearer {carol_key}"}).status_code == 401
    assert client.patch(f"/api/users/{uid}", headers=hdr,
                        json={"status": "active"}).status_code == 200
    assert client.get("/v1/models", headers={"authorization": f"Bearer {carol_key}"}).status_code == 200

    # 重置密码（v1.1.0）：管理员不能再直接设密码
    assert client.patch(f"/api/users/{uid}", headers=hdr,
                        json={"password": "carol-new-password"}).status_code == 400
    import app.mailer as _M
    captured = {}
    monkeypatch.setattr(_M, "send_password_reset_email",
                        lambda st_, to, pw, base, **kw: captured.update(pw=pw, to=to) or
                        {"mode": "log", "ok": True, "error": ""})
    rr = client.post(f"/api/users/{uid}/reset-password", headers=hdr)
    assert rr.status_code == 200, rr.text
    assert captured["to"] == "carol@test.local"
    new_pw = captured["pw"]
    assert new_pw and new_pw not in rr.text, "新密码自动生成且不能出现在响应里"
    r = client.post("/api/auth/login", json={
        "email": "carol@test.local", "password": new_pw})
    assert r.status_code == 200, "重置后的新密码可登录"
    client.cookies.clear()

    # 不能把自己禁用/删除
    me = client.get("/api/auth/status", headers=hdr).json()["user"]["id"]
    assert client.patch(f"/api/users/{me}", headers=hdr,
                        json={"status": "disabled"}).status_code == 400
    assert client.delete(f"/api/users/{me}", headers=hdr).status_code == 400


# ---------------------------------------------------------------- R41 我的 API Key 管理
def test_r41_api_key_management(client, hdr):
    keys = client.get("/api/keys", headers=hdr).json()["data"]
    assert keys, "每个账号至少有一把 key"
    assert "…" in keys[0]["key"], "列表里的 key 必须打码"

    r = client.post("/api/keys", headers=hdr, json={"label": "测试用"})
    assert r.status_code == 200
    newkey = r.json()["key"]
    kid = r.json()["id"]
    assert newkey.startswith("sk-relay-")
    assert client.get("/v1/models", headers={"authorization": f"Bearer {newkey}"}).status_code == 200

    assert client.delete(f"/api/keys/{kid}", headers=hdr).status_code == 200
    assert client.get("/v1/models", headers={"authorization": f"Bearer {newkey}"}).status_code == 401


# ---------------------------------------------------------------- R42 复制 / 删除 key
def test_r42_key_copy_and_delete(client, hdr):
    r = client.post("/api/keys", headers=hdr, json={"label": "要复制的"})
    kid, plain = r.json()["id"], r.json()["key"]

    # 列表里是掩码
    listed = [k for k in client.get("/api/keys", headers=hdr).json()["data"] if k["id"] == kid][0]
    assert "…" in listed["key"] and listed["key"] != plain

    # v1.1.0 二次验证：密码错 → 401（不留审计）
    assert client.post(f"/api/keys/{kid}/reveal", headers=hdr,
                       json={"password": "wrong"}).status_code == 401
    # 密码对：reveal 取回明文，能直接用来调下游
    rv = client.post(f"/api/keys/{kid}/reveal", headers=hdr,
                    json={"password": "test-password"})
    assert rv.status_code == 200 and rv.json()["key"] == plain
    assert client.get("/v1/models", headers={"authorization": f"Bearer {rv.json()['key']}"}).status_code == 200
    # 审计：成功取回留痕
    assert client.app.state.store.count_key_reveals(kid) == 1

    # 别的账号看不到这把 key（普通账号 → 404）
    r = client.post("/api/users", headers=hdr, json={
        "email": "dave@test.local", "password": "dave-password"})
    dave_key = client.app.state.store.reveal_api_key(client.app.state.store.list_api_keys(r.json()["user"]["id"])[0]["id"])
    # 用 dave 的 key 当 Bearer 打 /api（/api 也认 Bearer）
    assert client.post(f"/api/keys/{kid}/reveal",
                      headers={"authorization": f"Bearer {dave_key}"},
                      json={"password": "dave-password"}).status_code == 404

    # 真删除：记录消失、reveal 404、key 立即失效
    assert client.delete(f"/api/keys/{kid}", headers=hdr).status_code == 200
    assert kid not in [k["id"] for k in client.get("/api/keys", headers=hdr).json()["data"]]
    assert client.post(f"/api/keys/{kid}/reveal", headers=hdr,
                       json={"password": "test-password"}).status_code == 404
    assert client.get("/v1/models", headers={"authorization": f"Bearer {plain}"}).status_code == 401
    # 重复删除 → 404
    assert client.delete(f"/api/keys/{kid}", headers=hdr).status_code == 404


# ---------------------------------------------------------------- R43 新账号不能继承管理员的上游
def test_r43_new_account_upstreams_isolated_after_restart(client, hdr):
    """模拟重启：新建一个 TenantRegistries，确认新账号拿到的是空配置。

    回归的是这个 bug：认领标记原来是内存变量，服务重启后归零，
    下一个新注册的账号会被塞一份管理员的上游配置。
    """
    from app import config
    from app.main import store, tenants
    from app.tenants import TenantRegistries

    admin = store.first_admin()
    assert admin, "测试库里应该有管理员"
    assert tenants.get(admin["id"]).upstreams, "管理员应该有平台"

    r = client.post("/api/users", headers=hdr, json={
        "email": "eve@test.local", "password": "eve-password"})
    assert r.status_code == 200, r.text
    uid = r.json()["user"]["id"]

    # 关键：全新的池子 = 重启后的状态
    fresh = TenantRegistries(config.CONFIG_DIR / "tenants", config.UPSTREAMS_FILE, store)
    reg = fresh.get(uid)
    assert reg.upstreams == [], \
        f"新账号不该继承管理员的上游，实际拿到: {[u.platform for u in reg.upstreams]}"

    # 认领标记落盘了，之后任何新账号都不会再被塞
    assert (config.CONFIG_DIR / "tenants" / ".legacy_claimed").exists()
    # 管理员的配置不受影响
    assert [u.platform for u in tenants.get(admin["id"]).upstreams]


# ---------------------------------------------------------------- R44 管理员视角：按账号维度
def test_r44_account_dimension(client, hdr):
    from app.main import store

    admin = store.first_admin()
    admin_email = admin["email"]

    # 先制造一条属于 admin 的记录（下面用 admin 账号 key 发一条到假上游）
    client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})

    # 1) summary 按账号：k 是邮箱，不是 id
    r = client.get("/api/stats/summary?days=1&group_by=account&tenant=all", headers=hdr).json()
    keys = [row["k"] for row in r["data"]]
    assert admin_email in keys, f"按账号聚合要显示邮箱: {keys}"
    assert not any(k.isdigit() for k in keys), f"不该是裸 id: {keys}"

    # 2) series 按账号：keys 也是邮箱，rows 里同名列对得上
    d = client.get("/api/stats/series?days=1&group_by=account&tenant=all", headers=hdr).json()
    assert admin_email in d["keys"], d["keys"]
    assert all(k in d["rows"][0] for k in d["keys"]), "rows 里必须有同名数据列"

    # 3) 请求日志带账号邮箱
    recs = client.get("/api/stats/records?limit=5", headers=hdr).json()["data"]
    assert recs and recs[0]["user_email"] == admin_email, recs[0] if recs else None

    # 4) 普通账号看不到别人：自己查自己，账号维度只有他自己
    r2 = client.post("/api/users", headers=hdr, json={
        "email": "frank@test.local", "password": "frank-password"})
    frank_key = client.app.state.store.reveal_api_key(client.app.state.store.list_api_keys(r2.json()["user"]["id"])[0]["id"])
    mine = client.get("/api/stats/summary?days=1&group_by=account",
                      headers={"authorization": f"Bearer {frank_key}"}).json()
    assert [row["k"] for row in mine["data"]] in ([], ["frank@test.local"]), mine


# ---------------------------------------------------------------- R45 账号页权限：自己 / 最后一个管理员
def test_r45_user_management_permissions(client, hdr):
    me = client.get("/api/auth/status", headers=hdr).json()["user"]
    # 不能禁用自己、不能降级自己
    assert client.patch(f"/api/users/{me['id']}", headers=hdr,
                        json={"status": "disabled"}).status_code == 400
    assert client.patch(f"/api/users/{me['id']}", headers=hdr,
                        json={"role": "user"}).status_code == 400

    # 可以给别人升管理员，再降回来
    r = client.post("/api/users", headers=hdr, json={
        "email": "gina@test.local", "password": "gina-password"})
    gid = r.json()["user"]["id"]
    assert client.patch(f"/api/users/{gid}", headers=hdr,
                        json={"role": "admin"}).status_code == 200
    assert [u for u in client.get("/api/users", headers=hdr).json()["data"]
            if u["id"] == gid][0]["role"] == "admin"
    assert client.patch(f"/api/users/{gid}", headers=hdr,
                        json={"role": "user"}).status_code == 200


# ---------------------------------------------------------------- R46 流式也要记下用的是哪把上游 key
def test_r46_stream_records_key_hint(client, hdr):
    """回归：流式路径的 record() 漏传 resp，导致 key_hint 一直是空串（前端显示 "-"）。"""
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "stream": True,
        "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text

    recs = client.get("/api/stats/records?limit=5", headers=hdr).json()["data"]
    streamed = [x for x in recs if x["platform"] == "fake" and x["stream"]]
    assert streamed, "应该有一条流式记录"
    for rec in streamed[:3]:
        assert rec["key_hint"], f"流式记录丢了 key_hint: {rec}"
        assert "…" in rec["key_hint"], rec["key_hint"]


# ---------------------------------------------------------------- R47 空的环境变量不能盖掉 settings.json
def test_r47_empty_env_base_path(tmp_path, monkeypatch):
    """docker compose 里 RELAY_BASE_PATH: ${RELAY_BASE_PATH:-} 会注入空串。

    空串必须当成「没设」，否则控制台里设置 wrote settings.json 也不生效
    （表现为：设置页空白、当前生效显示根目录，但文件里明明有值）。
    """
    from app import config

    sf = tmp_path / "settings.json"
    monkeypatch.setattr(config, "SETTINGS_FILE", sf)
    config.set_base_path("/llmrelay")
    assert sf.exists()

    # 1) 环境变量存在但为空串 → 用文件里的值
    monkeypatch.setenv("RELAY_BASE_PATH", "")
    assert config.get_base_path() == "/llmrelay"
    assert config.base_path_env_locked() is False

    # 2) 环境变量是纯空格 → 同上
    monkeypatch.setenv("RELAY_BASE_PATH", "   ")
    assert config.get_base_path() == "/llmrelay"

    # 3) 环境变量有值 → 以环境变量为准，并标记为锁定
    monkeypatch.setenv("RELAY_BASE_PATH", "/other")
    assert config.get_base_path() == "/other"
    assert config.base_path_env_locked() is True

# 4) 环境变量真的不存在 → 用文件
    monkeypatch.delenv("RELAY_BASE_PATH", raising=False)
    assert config.get_base_path() == "/llmrelay"


# ------------------------------------------------- R48 访问路径只有管理员能看能改
def test_r48_base_path_admin_only(client, hdr):
    """普通账号设置页不该出现「访问路径」，后端也必须挡住（不能只靠前端隐藏）。"""
    from app import config

    old = config.get_base_path()
    r = client.post("/api/auth/register", json={"email": "erin@test.local",
                                                "password": "erin-password"})
    assert r.status_code == 200, r.text
    assert r.json()["pending"] is True
    # 点确认链接激活后登录拿会话
    import app.auth as _A
    store = client.app.state.store
    erin = store.get_user_by_email("erin@test.local")
    assert client.get(_A.build_email_link(store, erin, "http://testserver")).status_code == 200
    r = client.post("/api/auth/login", json={"email": "erin@test.local",
                                             "password": "erin-password"})
    assert r.status_code == 200
    cb = {"relay_session": r.cookies.get("relay_session")}
    client.cookies.clear()

    # 1) 前端据 is_admin 整块隐藏
    st = client.get("/api/settings", cookies=cb).json()
    assert st["is_admin"] is False

    # 2) 普通账号直接打接口 → 403，且配置没被改
    r = client.post("/api/settings/base-path", cookies=cb, json={"base_path": "/hack"})
    assert r.status_code == 403, r.text
    assert config.get_base_path() == old, "普通账号不能改访问路径"

    # 3) 未登录同样打不进去
    client.cookies.clear()
    assert client.post("/api/settings/base-path",
                       json={"base_path": "/hack"}).status_code in (401, 403)
    assert config.get_base_path() == old

    # 4) 管理员照旧能改（改完还原）
    try:
        r = client.post("/api/settings/base-path", headers=hdr, json={"base_path": "/llmrelay"})
        assert r.status_code == 200, r.text
        assert r.json()["base_path"] == "/llmrelay"
        assert client.get("/api/settings", headers=hdr).json()["base_path"] == "/llmrelay"
    finally:
        config.set_base_path(old)


# ---------------------------------------------------------------- R49 模型下拉：只读拉取（不写回配置）
def test_r49_available_models_readonly(client, hdr):
    from app.main import store, tenants

    reg = tenants.get(store.first_admin()["id"])
    fake = [u for u in reg.upstreams if u.platform == "fake"][0]
    original = list(fake.models)
    reg.set_models("fake", ["fake-gpt"])   # 故意少登一个，验证只读拉取不会写回

    r = client.get("/api/providers/fake/available-models", headers=hdr)
    assert r.status_code == 200, r.text
    assert set(r.json()["models"]) == {"fake-gpt", "fake-gpt-2"}

    reg.reload()
    fake_after = [u for u in reg.upstreams if u.platform == "fake"][0]
    assert list(fake_after.models) == ["fake-gpt"], "只读拉取不得写回配置"

    reg.set_models("fake", original)        # 还原
    reg.reload()


# ---------------------------------------------------------------- R50 model_map 保存往返
def test_r50_provider_model_map_roundtrip(client, hdr):
    data = client.get("/api/providers", headers=hdr).json()["data"]
    fake = [p for p in data if p["platform"] == "fake"][0]
    payload = {"platform": "fake", "name": fake["name"], "type": fake["type"],
               "base_url": fake["base_url"], "api_keys": fake["api_keys"],
               "models": fake["models"], "model_map": {"fast": "fake-gpt"},
               "enabled": True, "timeout_s": fake["timeout_s"]}
    r = client.post("/api/providers", headers=hdr, json=payload)
    assert r.status_code == 200, r.text
    data2 = client.get("/api/providers", headers=hdr).json()["data"]
    fake2 = [p for p in data2 if p["platform"] == "fake"][0]
    assert fake2["model_map"] == {"fast": "fake-gpt"}


# ---------------------------------------------------------------- R51 日志分页（offset 与全量切片一致）
def test_r51_records_pagination(client, hdr):
    for i in range(5):
        r = client.post("/v1/chat/completions", headers=hdr,
                        json={"model": "fake-gpt",
                              "messages": [{"role": "user", "content": f"page {i}"}]})
        assert r.status_code == 200, r.text
    full = client.get("/api/stats/records?limit=100&offset=0", headers=hdr).json()["data"]
    assert len(full) >= 5
    page2 = client.get("/api/stats/records?limit=2&offset=3", headers=hdr)
    assert page2.status_code == 200, page2.text
    body = page2.json()
    assert len(body["data"]) == 2
    assert [x["id"] for x in body["data"]] == [x["id"] for x in full[3:5]], "offset 分页必须与全量切片一致"
    assert body["total"] >= 5


# ---------------------------------------------------------------- R52 近 N 天活动（概览看板）
def test_r52_stats_hourly(client, hdr):
    from datetime import datetime
    ok = client.post("/v1/chat/completions", headers=hdr,
                     json={"model": "fake-gpt", "messages": [{"role": "user", "content": "hourly ok"}]})
    assert ok.status_code == 200, ok.text
    # 假上游对 body 里带 fail 字段的请求回 400（openai→openai 全量透传），落一条 error 记录
    err = client.post("/v1/chat/completions", headers=hdr,
                      json={"model": "fake-gpt", "fail": "deliberate",
                            "messages": [{"role": "user", "content": "hourly err"}]})
    assert err.status_code == 400, err.text

    # 今日按小时：24 桶，当前小时必须包含刚打的 ok+err 两条
    data = client.get("/api/stats/hourly?days=1&group=hour", headers=hdr).json()
    buckets = data["buckets"]
    assert len(buckets) == 24, "今日必须补齐 24 个小时桶"
    assert [h["h"] for h in buckets[:3]] == ["00", "01", "02"]
    # 刚打的 ok+err 落在当前小时或跨整点的下一小时，用后缀断言避免边界竞态
    h0 = int(datetime.now().strftime("%H"))
    assert sum(b["requests"] for b in buckets[h0:]) >= 2, "当前小时起的桶必须包含刚打的两条"
    assert sum(b["errors"] for b in buckets[h0:]) >= 1
    t = data["today"]
    assert t["requests"] == sum(h["requests"] for h in buckets), "今日合计 = 各小时之和"
    assert t["requests"] >= 2 and t["errors"] >= 1
    assert t["tokens"] >= 0 and isinstance(t["avg_latency_ms"], (int, float))

    # 近 7 天按小时：168 桶，合计与今日口径一致（今日是 7 天的子集）
    d7 = client.get("/api/stats/hourly?days=7&group=hour", headers=hdr).json()
    assert len(d7["buckets"]) == 7 * 24
    assert d7["total"]["requests"] >= t["requests"]
    assert d7["today"] is None, "非今日口径不应带 today 字段"

    # 近 3 天按天：3 个桶（YYYY-MM-DD），合计 = 各天之和
    d3 = client.get("/api/stats/hourly?days=3&group=day", headers=hdr).json()
    assert len(d3["buckets"]) == 3
    for b in d3["buckets"]:
        assert len(b["h"]) == 10 and b["h"][4] == "-"
    assert d3["total"]["requests"] == sum(b["requests"] for b in d3["buckets"])


# ---------------------------------------------------------------- R53 用量统计多维端点（period/latency/heatmap/mix/errors）
def test_r53_stats_analytics_endpoints(client, hdr):
    ok = client.post("/v1/chat/completions", headers=hdr,
                     json={"model": "fake-gpt", "messages": [{"role": "user", "content": "p ok"}]})
    assert ok.status_code == 200, ok.text
    st = client.post("/v1/chat/completions", headers=hdr,
                     json={"model": "fake-gpt", "stream": True,
                            "messages": [{"role": "user", "content": "p stream"}]})
    assert st.status_code == 200, st.text
    err = client.post("/v1/chat/completions", headers=hdr,
                      json={"model": "fake-gpt", "fail": "deliberate",
                            "messages": [{"role": "user", "content": "p err"}]})
    assert err.status_code == 400, err.text

    p = client.get("/api/stats/period?days=1", headers=hdr).json()
    assert p["requests"] >= 3 and p["errors"] >= 1
    assert p["stream_requests"] >= 1
    assert p["avg_latency_ms"] >= 0 and p["p95_latency_ms"] >= p["avg_latency_ms"]
    assert 0 <= p["cache_rate"] <= 1 and 0 <= p["success_rate"] <= 1
    assert 0 <= p["stream_rate"] <= 1

    lat = client.get("/api/stats/latency?days=1", headers=hdr).json()
    assert lat["keys"] == ["avg", "p95", "ttft"] and len(lat["rows"]) == 1
    assert lat["rows"][0]["requests"] >= 2 and lat["rows"][0]["ttft"] >= 0

    hm = client.get("/api/stats/heatmap?days=1", headers=hdr).json()
    assert len(hm["matrix"]) == 7 and all(len(r) == 24 for r in hm["matrix"])
    assert sum(v for r in hm["matrix"] for v in r) >= 3

    mx = client.get("/api/stats/mix?days=1", headers=hdr).json()
    assert sum(mx["by_stream"].values()) == p["requests"]
    assert mx["by_stream"].get("流式", 0) >= 1, "流式请求必须单独成组（GROUP BY 不能漏）"
    assert mx["by_status"].get("ok", 0) >= 2
    assert str(400) in (mx["by_http_error"] or {}), "故意制造的 400 应进错误码分布"

    es = client.get("/api/stats/errors?days=1&limit=8", headers=hdr).json()["data"]
    assert es and "fake upstream rejected" in es[0]["reason"]
    assert es[0]["http_status"] == 400 and es[0]["c"] >= 1

def test_r54_logs_global_filters(client, hdr):
    """日志筛选作用于全量记录（跨页）+ 日历日期区间 + facets 全量选项。"""
    from datetime import datetime, timedelta
    from app.main import store

    # admin 不带 tenant 参数时数据视角=自己，合成记录要挂到该账号名下
    uid = client.get("/api/settings", headers=hdr).json()["user"]["id"]
    now = datetime.now().astimezone()
    three_days_ago = (now - timedelta(days=3)).isoformat(timespec="seconds")
    kw = {"user_id": uid}
    store.record(ts=three_days_ago, platform="zt", model="zt-a", stream=1,
                 status="ok", client_ip="10.1.1.1", key_hint="zt-key",
                 prompt_tokens=1, completion_tokens=2, total_tokens=3, **kw)
    store.record(ts=three_days_ago, platform="zt", model="zt-b", stream=0,
                 status="ok", client_ip="10.1.1.2", key_hint="zt-key",
                 prompt_tokens=1, completion_tokens=1, total_tokens=2, **kw)
    store.record(ts=now.isoformat(timespec="seconds"), platform="zt", model="zt-a",
                 stream=1, status="500", http_status=500, error="boom",
                 client_ip="10.1.1.3", key_hint="zt-other",
                 prompt_tokens=1, completion_tokens=0, total_tokens=1, **kw)
    store.record(ts=now.isoformat(timespec="seconds"), platform="other-zt", model="zt-c",
                 stream=0, status="ok", client_ip="10.1.1.4", key_hint="zt-key",
                 prompt_tokens=1, completion_tokens=1, total_tokens=2, **kw)

    f = client.get("/api/stats/logs/facets", headers=hdr).json()
    assert "zt" in f["platform"] and "zt-key" in f["key_hint"]
    assert "10.1.1.1" in f["client_ip"] and f["total"] >= 4

    # 平台过滤：跨页全量生效，total 与筛选后条数一致
    r = client.get("/api/stats/records?platform=zt", headers=hdr).json()
    assert r["total"] == 3 and len(r["data"]) == 3
    assert all(x["platform"] == "zt" for x in r["data"])

    # 多选 + 类型 + 日期区间（日历控件传 YYYY-MM-DD）
    today = now.strftime("%Y-%m-%d")
    past = (now - timedelta(days=3)).strftime("%Y-%m-%d")
    r2 = client.get("/api/stats/records?platform=zt,other-zt&stream=0,1&from="
                    + past + "&to=" + today, headers=hdr).json()
    assert r2["total"] == 4

    r3 = client.get("/api/stats/records?platform=zt&stream=1&from="
                    + today, headers=hdr).json()   # 只要今天的流式
    assert r3["total"] == 1 and r3["data"][0]["status"] == "500"

    r4 = client.get("/api/stats/records?status=ok,500&key=zt-key", headers=hdr).json()
    assert all(x["key_hint"] == "zt-key" for x in r4["data"])
    assert r4["total"] >= 3

def test_r55_hourly_split(client, hdr):
    """近期活动图的平台/模型维度拆分：每桶 by_platform / by_model，合计与 total 对得上。"""
    r = client.get("/api/stats/hourly?days=1&group=hour&split=platform", headers=hdr).json()
    assert all("by_platform" in b for b in r["buckets"])
    tot = sum(v for b in r["buckets"] for v in b["by_platform"].values())
    assert tot == r["total"]["tokens"], "各桶平台拆分之和应等于区间 tokens 总量"
    m = client.get("/api/stats/hourly?days=7&group=day&split=model", headers=hdr).json()
    assert all("by_model" in b for b in m["buckets"])
    assert sum(v for b in m["buckets"] for v in b["by_model"].values()) == m["total"]["tokens"]
    n = client.get("/api/stats/hourly?days=1&group=hour&split=bogus", headers=hdr).json()
    assert "by_platform" not in n["buckets"][0]


# ---------------------------------------------------------------- R56 Google models/ 前缀
def test_r56_google_models_prefix_strip(client, hdr):
    """Google AI Studio 的 OpenAI 兼容 /models 返回带 models/ 前缀的 id，但 chat 只收无前缀名字：
    线边界自动剥离（带前缀上游直接 400）；「重新拉取」的列表也存无前缀。"""
    import asyncio

    from tests import fake_upstream

    fake = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
            if p["platform"] == "fake"][0]
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "gwire", "name": "Google Wire", "type": "openai",
        "base_url": fake["base_url"], "api_keys": ["sk-fake"],
        "models": ["models/fake-gpt"], "enabled": True, "timeout_s": fake["timeout_s"]})
    assert r.status_code == 200, r.text

    r2 = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "gwire/models/fake-gpt",
        "messages": [{"role": "user", "content": "hi"}]})
    assert r2.status_code == 200, r2.text
    assert fake_upstream.RECEIVED, "假上游应收到请求"
    assert fake_upstream.RECEIVED[-1]["body"]["model"] == "fake-gpt", \
        "发给上游的模型名不能带 models/ 前缀"

    # 拉取模型列表同样去前缀（下拉框/配置里不能存带前缀的名字）
    from app.registry import Upstream, fetch_models

    class _Resp:
        def raise_for_status(self): pass
        def json(self): return {"data": [{"id": "models/gemini-x"}, {"id": "gemini-y"}]}

    class _Cli:
        async def get(self, *a, **k): return _Resp()

    up = Upstream(platform="gtest", base_url="http://127.0.0.1:9", api_key="k")
    assert asyncio.run(fetch_models(up, _Cli())) == ["gemini-x", "gemini-y"]


# ---------------------------------------------------------------- R57 平台级出口代理
def test_r57_upstream_proxy(client, hdr):
    """平台配 proxy 后：转发/拉模型走该代理的独立 client；代理死端口时上游收不到请求；
    非法 scheme 拒绝；socks5h 允许（依赖 httpx[socks] extra）；GET 只读不写回。"""
    import socksio  # noqa: F401  # 硬依赖：缺了 socks5h 代理就不可用，测试直接红
    from tests import fake_upstream
    from app.main import tenants, store

    fake = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
            if p["platform"] == "fake"][0]

    # 1) 保存 + 回读
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "gproxy", "name": "Proxy Wire", "type": "openai",
        "base_url": fake["base_url"], "api_keys": ["sk-fake"],
        "proxy": "http://127.0.0.1:1", "models": ["fake-gpt"],
        "enabled": True, "timeout_s": fake["timeout_s"]})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["proxy"] == "http://127.0.0.1:1"

    # 2) 只读端点不写回租户配置文件
    tpath = tenants.path(store.first_admin()["id"])
    before = tpath.read_text(encoding="utf-8")
    client.get("/api/providers", headers=hdr)
    assert tpath.read_text(encoding="utf-8") == before

    # 3) 死代理：请求必须走代理路径（假上游收不到），错误 502 且带上平台名
    r2 = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "gproxy/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
    assert r2.status_code == 502, r2.text
    assert "gproxy" in r2.text and "连接上游失败" in r2.text
    assert not fake_upstream.RECEIVED

    # 4) 非法 scheme 拒绝
    r3 = client.post("/api/providers", headers=hdr, json={
        "platform": "gproxy", "base_url": fake["base_url"], "proxy": "ftp://1.2.3.4"})
    assert r3.status_code == 400, r3.text

    # 5) socks5h 允许；清空代理
    r4 = client.post("/api/providers", headers=hdr, json={
        "platform": "gproxy", "base_url": fake["base_url"],
        "proxy": "socks5h://127.0.0.1:1"})
    assert r4.status_code == 200, r4.text
    assert r4.json()["data"]["proxy"] == "socks5h://127.0.0.1:1"
    r5 = client.post("/api/providers", headers=hdr, json={
        "platform": "gproxy", "base_url": fake["base_url"], "proxy": ""})
    assert r5.status_code == 200, r5.text
    assert r5.json()["data"]["proxy"] == ""


# ---------------------------------------------------------------- R58 reasoning_effort=max 线边界降级
def test_r58_reasoning_effort_max_compat(client, hdr):
    """Google 等 OpenAI 兼容端点不接受 reasoning_effort=max（Google 400 INVALID_ARGUMENT，
    只收 high/low/medium/minimal/none），线边界统一降级 high；OpenAI 官方 base 保持不动；
    extra.reasoning_effort_map 可覆盖。"""
    from tests import fake_upstream
    from app.gateway import normalize_reasoning_effort
    from app.registry import Upstream

    fake = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
            if p["platform"] == "fake"][0]
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "max"})
    assert r.status_code == 200, r.text
    assert fake_upstream.RECEIVED[-1]["body"].get("reasoning_effort") == "high", \
        "第三方 OpenAI 兼容上游应收到降级后的 high"

    # OpenAI 官方 base 保持 max
    up = Upstream(platform="oai", base_url="https://api.openai.com/v1",
                  api_key="k", models=["gpt-x"])
    p = {"reasoning_effort": "max"}
    normalize_reasoning_effort(up, p)
    assert p["reasoning_effort"] == "max"

    # extra.reasoning_effort_map 覆盖
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "fakemax", "name": "Max Map", "type": "openai",
        "base_url": fake["base_url"], "api_keys": ["sk-fake"],
        "models": ["fake-gpt"], "extra": {"reasoning_effort_map": {"max": "medium"}},
        "enabled": True})
    assert r2.status_code == 200, r2.text
    r3 = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fakemax/fake-gpt", "messages": [{"role": "user", "content": "hi"}],
        "reasoning_effort": "max"})
    assert r3.status_code == 200, r3.text
    assert fake_upstream.RECEIVED[-1]["body"].get("reasoning_effort") == "medium"


# ---------------------------------------------------------------- R59 日志时间边界（到秒）与相对快捷区间
def test_r59_log_time_boundaries(client, hdr):
    """日志页时间筛选支持到秒的日期时间（YYYY-MM-DDTHH:MM:SS）与服务端相对快捷区间
    range=15m/30m/1h/6h/today（日志页默认近 1 小时）；纯日期自动退回天粒度。
    用 client_ip=r59 标记记录，隔离其他测试的数据。"""
    from datetime import datetime, timedelta
    from urllib.parse import quote

    store = client.app.state.store
    admin = next(u for u in store.list_users() if u.get("role") == "admin")
    uid = admin["id"]
    now = datetime.now()
    old_ts = (now - timedelta(hours=3)).astimezone().isoformat(timespec="seconds")
    new_ts = now.astimezone().isoformat(timespec="seconds")
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                 ts=old_ts, client_ip="r59", prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                 ts=new_ts, client_ip="r59", prompt_tokens=1, completion_tokens=1)

    def total(qs=""):
        r = client.get("/api/stats/records?ip=r59" + qs, headers=hdr)
        assert r.status_code == 200, r.text
        return r.json()["total"]

    assert total() == 2, "无时间条件时两条 r59 记录都应命中"

    new_dt = datetime.fromisoformat(new_ts)
    old_dt = datetime.fromisoformat(old_ts)
    nm = lambda dt: dt.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")   # 无时区本地墙钟，与前端 datetime-local 同格式

    # 到秒的 from/to 边界
    assert total(f"&to={quote(nm(new_dt - timedelta(seconds=1)))}") == 1, "to=新记录前1秒 → 只含旧记录"
    assert total(f"&to={quote(nm(new_dt))}") == 2, "to=新记录所在秒（闭区间）→ 两条都在"
    assert total(f"&from={quote(nm(old_dt + timedelta(seconds=1)))}") == 1, "from=旧记录后1秒 → 只含新记录"
    assert total(f"&from={quote(nm(new_dt + timedelta(seconds=1)))}") == 0, "from=新记录后1秒 → 全排除"

    # 纯日期退回天粒度（起边界 00:00:00 / 终边界 23:59:59）
    yest = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")
    assert total(f"&from={yest}") == 2
    assert total(f"&to={today}") == 2
    assert total(f"&to={yest}") == (1 if now.hour < 3 else 0)

    # 相对快捷区间（锚定服务端当前时间）
    assert total("&range=15m") == 1
    assert total("&range=30m") == 1
    assert total("&range=1h") == 1      # 日志页默认值
    assert total("&range=6h") == 2
    assert total("&range=today") == (2 if now.hour >= 3 else 1)
    assert total("&range=99x") == 2, "未知 range 不施加时间边界"


# ---------------------------------------------------------------- R60 按月活跃统计（选年月）
def test_r60_stats_month(client, hdr):
    """/api/stats/month 按指定年月统计（概览页「本月活跃情况」日历 + 年月下拉框）：
    返回该月 1 号~月末逐日桶（无数据补 0）、当月合计、active_days，以及该用户
    有数据的所有月份 months。按 ts 年月前缀（substr(ts,1,7)）精确取数，
    不受「近 N 天」窗口影响。用独立非管理员账号隔离数据、可断言精确值。"""
    from datetime import datetime, timedelta
    from calendar import monthrange
    import app.auth as auth_mod

    store = client.app.state.store
    u = store.create_user("r60@test.local", auth_mod.hash_password("r60"), role="user")
    key = auth_mod.new_api_key()
    store.create_api_key(u["id"], key, label="r60")
    h2 = {"authorization": f"Bearer {key}"}

    now = datetime.now()
    cy, cm, cd = now.year, now.month, now.day
    prev = now.replace(day=1) - timedelta(days=1)
    py, pm = prev.year, prev.month
    prev_last = monthrange(py, pm)[1]
    pday = min(cd, prev_last)
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=u["id"],
                 ts=f"{cy:04d}-{cm:02d}-{cd:02d}T08:00:00{now.astimezone().tzinfo}",
                 client_ip="r60", prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=u["id"],
                 ts=f"{cy:04d}-{cm:02d}-{cd:02d}T09:00:00{now.astimezone().tzinfo}",
                 client_ip="r60", prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="error", user_id=u["id"],
                 ts=f"{py:04d}-{pm:02d}-{pday:02d}T08:00:00{prev.astimezone().tzinfo}",
                 client_ip="r60", prompt_tokens=1, completion_tokens=1)

    def q(y, m):
        r = client.get(f"/api/stats/month?year={y}&month={m}", headers=h2)
        assert r.status_code == 200, r.text
        return r.json()

    d = q(cy, cm)
    assert d["ym"] == f"{cy:04d}-{cm:02d}"
    assert len(d["buckets"]) == monthrange(cy, cm)[1], "桶数 = 当月天数"
    assert d["total_requests"] == 2 and d["total_tokens"] == 4
    assert d["active_days"] == 1
    today = next(b for b in d["buckets"] if b["h"].endswith(f"{cd:02d}"))
    assert today["requests"] == 2
    # 空日期补 0
    first = d["buckets"][0]
    assert first["requests"] == (2 if cd == 1 else 0)
    # 下拉框候选：有数据的两个月份都在
    assert f"{cy:04d}-{cm:02d}" in d["months"] and f"{py:04d}-{pm:02d}" in d["months"]

    d2 = q(py, pm)
    assert d2["total_requests"] == 1 and d2["total_tokens"] == 2
    assert d2["active_days"] == 1 and d2["total_requests"] + d["total_requests"] == 3
    assert len(d2["buckets"]) == prev_last
    assert d2["buckets"][d2["buckets"].index(next(b for b in d2["buckets"] if b["requests"]))]["errors"] == 1

    # 没有数据的年月：全 0 桶
    d3 = q(cy + 1, 1)
    assert d3["total_requests"] == 0 and d3["active_days"] == 0
    assert len(d3["buckets"]) == 31

    # 非法月份 → 400
    r = client.get(f"/api/stats/month?year={cy}&month=13", headers=h2)
    assert r.status_code == 400


# ---------------------------------------------------------------- R61 按年活跃统计（星期 × 月份，选年份）
def test_r61_stats_year(client, hdr):
    """/api/stats/year 按「星期 × 月份」年度统计（概览页「年度活跃情况」日历 + 年份下拉框）：
    12 列（1~12 月）× 7 行（周一~周日），格子 = 该月该星期几的请求合计；
    按 ts 年份前缀精确取数。复用 R60 的独立账号思路隔离数据。"""
    from datetime import datetime, timedelta
    import calendar
    import app.auth as auth_mod

    store = client.app.state.store
    u = store.create_user("r61@test.local", auth_mod.hash_password("r61"), role="user")
    key = auth_mod.new_api_key()
    store.create_api_key(u["id"], key, label="r61")
    h2 = {"authorization": f"Bearer {key}"}

    now = datetime.now()
    cy, cm, cd = now.year, now.month, now.day
    py = cy - 1   # 显式取去年（11 月的「上月」还在今年，不能用 prev.year）
    dow_today = datetime(cy, cm, cd).weekday()
    # 今年：今天 2 条；本月另一天 1 条（与今天错开，且星期不同，避免同月同星期的格子撞车）；去年 1 条
    last = calendar.monthrange(cy, cm)[1]
    day2 = next((c for c in range(1, min(last, 28) + 1)
                 if c != cd and datetime(cy, cm, c).weekday() != dow_today), 1)
    tz = now.astimezone().tzinfo
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=u["id"],
                 ts=f"{cy:04d}-{cm:02d}-{cd:02d}T08:00:00{tz}", client_ip="r61",
                 prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=u["id"],
                 ts=f"{cy:04d}-{cm:02d}-{cd:02d}T09:00:00{tz}", client_ip="r61",
                 prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="error", user_id=u["id"],
                 ts=f"{cy:04d}-{cm:02d}-{day2:02d}T08:00:00{tz}", client_ip="r61",
                 prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=u["id"],
                 ts=f"{py:04d}-06-15T08:00:00{tz}", client_ip="r61",
                 prompt_tokens=1, completion_tokens=1)

    def q(y):
        r = client.get(f"/api/stats/year?year={y}", headers=h2)
        assert r.status_code == 200, r.text
        return r.json()

    d = q(cy)
    assert d["year"] == cy
    assert len(d["cells"]) == 12 and all(len(row) == 7 for row in d["cells"]), "12×7 完整网格"
    assert d["cells"][cm - 1][dow_today]["requests"] == 2, "今天所在 (月,星期) 格子 = 2"
    dow2 = datetime(cy, cm, day2).weekday()
    c2 = d["cells"][cm - 1][dow2]
    assert c2["requests"] == (3 if day2 == cd else 1) and c2["errors"] == (1 if day2 != cd else 0)
    assert d["total_requests"] == 3 and d["total_tokens"] == 6, "今年 3 条（去年的不计）"
    assert d["active_days"] == (1 if day2 == cd else 2), "今年有请求的自然日天数（去年的不计）"
    assert str(cy) in d["years"] and str(py) in d["years"], "下拉框候选含两个年份"

    d2 = q(py)
    assert d2["total_requests"] == 1 and d2["total_tokens"] == 2
    assert d2["cells"][5][datetime(py, 6, 15).weekday()]["requests"] == 1, "去年 6-15（周一）格子命中"

    d3 = q(cy + 1)
    assert d3["total_requests"] == 0 and d3["active_days"] == 0
    assert all(c["requests"] == 0 for row in d3["cells"] for c in row)

    r = client.get("/api/stats/year?year=1800", headers=h2)
    assert r.status_code == 400


# ---------------------------------------------------------------- R62 邮箱确认（magic link）
def test_r62_email_verify_flow(client, hdr):
    """自助注册（第二个账号起）pending → 未确认不能登录；点确认链接
    （HMAC 签名 + 30 分钟时间戳 + 邮箱一致）后 active 并发默认 Key；
    篡改/过期链接拒绝；重发限频；首个 admin 豁免（零配置引导）。"""
    import tempfile
    from pathlib import Path
    import app.auth as A
    from app.storage import Store

    store = client.app.state.store
    email, pw = "r62@test.local", "r62pass123"
    r = client.post("/api/auth/register", json={"email": email, "password": pw})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pending"] is True and body["api_key"] == "", "未确认账号不建会话、不发 Key"
    u = store.get_user_by_email(email)
    assert u["status"] == "pending"
    assert store.list_api_keys(u["id"]) == [], "pending 不发 Key（数据面权限在确认后才有）"

    # 未确认不能登录
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 403 and "email_unverified" in r.json()["detail"]

    # 点确认链接：签名 + 未过期 + 邮箱一致 → active + 默认 Key
    link = A.build_email_link(store, u, "http://verify.test")
    t = link.rsplit("t=", 1)[1]
    r = client.get(f"/api/auth/verify-email?t={t}")
    assert r.status_code == 200, r.text
    assert "邮箱确认成功" in r.text
    assert store.get_user_by_email(email)["status"] == "active"
    assert len(store.list_api_keys(u["id"])) == 1, "确认后发默认 Key"
    r = client.post("/api/auth/login", json={"email": email, "password": pw})
    assert r.status_code == 200, "确认后正常登录"
    # 重复点已确认链接：幂等
    r = client.get(f"/api/auth/verify-email?t={t}")
    assert r.status_code == 200 and "已确认" in r.text

    # 篡改签名 → 无效
    r2 = client.post("/api/auth/register", json={"email": "r62b@test.local", "password": pw})
    assert r2.json()["pending"] is True
    u2 = store.get_user_by_email("r62b@test.local")
    secret = A.get_email_secret(store)
    t2 = A.make_email_token(secret, u2)
    tampered = t2[:-1] + ("0" if t2[-1] != "0" else "1")
    r = client.get(f"/api/auth/verify-email?t={tampered}")
    assert r.status_code == 400 and "无效" in r.text
    assert store.get_user_by_email("r62b@test.local")["status"] == "pending"

    # 过期（时间戳窗口 30 分钟）
    expired = A.make_email_token(secret, u2, ttl=-60)
    r = client.get(f"/api/auth/verify-email?t={expired}")
    assert r.status_code == 400 and "失效" in r.text

    # 重发：首次成功 → 60s 冷却内拒发；未知邮箱不泄露存在性
    r = client.post("/api/auth/resend-verify", json={"email": "r62b@test.local"})
    assert r.status_code == 200 and "已发往" in r.json()["message"]
    r = client.post("/api/auth/resend-verify", json={"email": "r62b@test.local"})
    assert "频繁" in r.json()["message"], "60 秒冷却"
    r = client.post("/api/auth/resend-verify", json={"email": "nobody@test.local"})
    assert r.json()["message"].startswith("如果该账号存在"), "不泄露账号是否存在"

    # 首个 admin 豁免：全新 store 里第一个账号直接 active + 有 Key
    with tempfile.TemporaryDirectory() as td:
        s2 = Store(Path(td) / "x.db")
        u3 = A.register(s2, "first@adm.in", "firstpass123")
        assert u3["role"] == "admin" and u3["status"] == "active"
        assert s2.list_api_keys(u3["id"]), "首个 admin 有默认 Key（零配置引导）"
        u4 = A.register(s2, "second@adm.in", "secondpass123")
        assert u4["status"] == "pending", "第二个账号起必须邮箱确认"
        s2.close()


# ---------------------------------------------------------------- R63 邮箱发信设置页（SMTP）
def test_r63_mail_settings(client, hdr, monkeypatch):
    """SMTP 配置可在控制台保存（meta 表）；控制台设置 > 环境变量；
    密码打码不落明文、空密码保留旧值；非管理员 403；测试邮件端点。"""
    import app.auth as A
    import app.mailer as M

    store = client.app.state.store
    # 造一个普通账号（有 Key 才能调 /api）
    u = store.create_user("r63@test.local", A.hash_password("r63pass123"), role="user")
    key = A.new_api_key()
    store.create_api_key(u["id"], key, label="r63")
    h2 = {"authorization": f"Bearer {key}"}
    client.cookies.clear()   # 排除前面用例遗留会话 cookie 的干扰（cookie 优先于 Bearer）

    # 非管理员：读 / 写 / 测试都 403
    assert client.get("/api/settings/mail", headers=h2).status_code == 403
    assert client.post("/api/settings/mail", headers=h2, json={"mode": "log"}).status_code == 403
    assert client.post("/api/settings/mail/test", headers=h2, json={"to": "x@y.z"}).status_code == 403

    # 管理员读：密码打码、不含明文
    r = client.get("/api/settings/mail", headers=hdr)
    assert r.status_code == 200
    d = r.json()
    assert d.get("pass") in (None, ""), "响应里不能出现明文密码"
    assert "has_pass" in d and "pass_masked" in d and d["port"]

    # 保存 smtp 配置
    r = client.post("/api/settings/mail", headers=hdr, json={
        "mode": "smtp", "host": "smtp.test.local", "port": 465,
        "user": "relay@test.local", "password": "secret1234",
        "from": "", "starttls": True})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["host"] == "smtp.test.local" and d["port"] == 465
    assert d["has_pass"] is True and d["pass_masked"].endswith("1234")
    assert d.get("pass") in (None, ""), "保存响应也不能带明文密码"

    # 空密码 = 保留旧值
    r = client.post("/api/settings/mail", headers=hdr, json={
        "mode": "smtp", "host": "smtp.test.local", "port": 465,
        "user": "relay@test.local", "password": "", "starttls": True})
    assert r.json()["has_pass"] is True, "留空要沿用已保存的密码"

    # 参数校验
    assert client.post("/api/settings/mail", headers=hdr,
                       json={"mode": "xx"}).status_code == 400
    assert client.post("/api/settings/mail", headers=hdr,
                       json={"mode": "smtp", "host": "", "port": 1}).status_code == 400
    assert client.post("/api/settings/mail", headers=hdr,
                       json={"mode": "log", "port": "abc"}).status_code == 400

    # 优先级：控制台设置（meta）> 环境变量
    monkeypatch.setenv("RELAY_SMTP_HOST", "envhost.local")
    assert M.mail_settings(store)["host"] == "smtp.test.local", "控制台设置优先"
    store.set_meta("mail_smtp_host", "")
    assert M.mail_settings(store)["host"] == "envhost.local", "没存控制台配置时回退环境变量"

    # 测试邮件：smtp 指向死端口 → HTTP 200 但 ok=False（不抛错）
    store.set_meta("mail_smtp_host", "127.0.0.1")
    store.set_meta("mail_smtp_port", "1")
    store.set_meta("mail_smtp_starttls", "0")
    r = client.post("/api/settings/mail/test", headers=hdr, json={"to": "x@y.com"})
    assert r.status_code == 200 and r.json()["ok"] is False
    assert r.json()["mode"] == "smtp" and r.json()["error"]

    # 日志模式：ok=True，message 说明没实际发信
    store.set_meta("mail_mode", "log")
    r = client.post("/api/settings/mail/test", headers=hdr, json={"to": "x@y.com"})
    assert r.json()["ok"] is True and r.json()["mode"] == "log"
    assert "日志模式" in r.json()["message"]

    # 收件人校验
    assert client.post("/api/settings/mail/test", headers=hdr,
                       json={"to": "not-an-email"}).status_code == 400

    # 收尾：清掉本测试写入的 meta，后续用例回默认（log 模式）
    for k in ("mail_smtp_host", "mail_smtp_port", "mail_smtp_user",
              "mail_smtp_pass", "mail_smtp_from", "mail_smtp_starttls", "mail_mode"):
        store.set_meta(k, "")


def test_r64_stale_purge_and_user_delete(client, hdr):
    """pending 账号 30 分钟未确认邮箱 → 自动清理、邮箱可重新注册；
    管理员可彻底删除账号（会话/Key/用户行），自己与最后管理员不可删。"""
    from datetime import datetime, timedelta
    import app.auth as A
    store = client.app.state.store

    # a) 30 分钟内的 pending：同邮箱重新注册被拒
    u = store.create_user("r64a@test.local", A.hash_password("r64pass123"),
                          role="user", status="pending")
    r = client.post("/api/auth/register", json={"email": "r64a@test.local", "password": "r64pass456"})
    assert r.status_code == 400 and "已经注册过" in r.json()["detail"]

    # b) created_at 造到 31 分钟前：purge 清掉（用户行 + 其 Key），邮箱释放
    old_iso = (datetime.now().astimezone() - timedelta(minutes=31)).isoformat(timespec="seconds")
    store.conn_exec("UPDATE users SET created_at = ? WHERE id = ?", (old_iso, u["id"]))
    assert store.purge_stale_pending() >= 1
    assert store.get_user(u["id"]) is None

    # c) 同邮箱可以重新注册（走 register 端点内置的清理逻辑）
    r = client.post("/api/auth/register", json={"email": "r64a@test.local", "password": "r64pass456"})
    assert r.status_code == 200 and r.json()["user"]["status"] == "pending", r.text

    # d) 管理员彻底删除账号：用户行 / 会话 / API Key 都没了，历史保留
    u2 = store.create_user("r64b@test.local", A.hash_password("r64bpass12"), role="user")
    key = A.new_api_key()
    store.create_api_key(u2["id"], key, label="r64")
    tok = A.new_session_token()
    store.create_session(u2["id"], tok, A.session_expiry(), "test")
    r = client.delete(f"/api/users/{u2['id']}", headers=hdr)
    assert r.status_code == 200 and r.json()["ok"]
    assert store.get_user(u2["id"]) is None
    assert store.list_api_keys(u2["id"]) == []
    assert store.get_session(tok) is None

    # e) 不能删自己 / 删不存在的账号 404
    me = store.get_user_by_email("admin@test.local")
    assert client.delete(f"/api/users/{me['id']}", headers=hdr).status_code == 400
    assert client.delete("/api/users/99999", headers=hdr).status_code == 404

    # f) 唯一的最后一个活跃管理员不能被删（造第二个管理员再试删 → 允许，
    #    说明守卫只在「删完就没人管」时拦截）
    u3 = store.create_user("r64c@test.local", A.hash_password("r64cpass12"), role="admin")
    r = client.delete(f"/api/users/{u3['id']}", headers=hdr)
    assert r.status_code == 200   # 还有 admin（自己）在，删普通管理员放行


def test_r65_clickable_verification_mail(client, monkeypatch):
    """确认邮件走 multipart/alternative：HTML 版含可点按钮链接，纯文本版兜底。"""
    import smtplib
    import app.mailer as M
    store = client.app.state.store
    store.set_meta("mail_mode", "smtp")
    store.set_meta("mail_smtp_host", "127.0.0.1")
    store.set_meta("mail_smtp_port", "25")

    captured = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=15):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            captured["msg"] = msg

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    link = "http://t.test/api/auth/verify-email?t=abc.def"
    r = M.send_verification_email(store, "x@y.com", link)
    assert r["ok"], r
    parts = {p.get_content_type(): p.get_content() for p in captured["msg"].iter_parts()}
    assert "text/plain" in parts and "text/html" in parts, list(parts)
    html = parts["text/html"]
    assert f'href="{link}"' in html, "HTML 版必须带可点链接"
    assert "点击确认我的邮箱" in html
    assert link in parts["text/plain"], "纯文本兜底保留完整 URL"

    for k in ("mail_mode", "mail_smtp_host", "mail_smtp_port"):
        store.set_meta(k, "")


# ---------------------------------------------------------------- R66 地域访问地图（GeoIP）
def test_r66_region_map_geoip(client, hdr, monkeypatch):
    """概览页 /api/stats/regions：按客户端 IP 聚合地域。
    - GeoIP 库未配置：db=missing、data 空（优雅降级，不影响其他页面）
    - 有解析时：国内到省 / 境外到国家 / 私有网段 local，count 降序、total 不含空 IP
    记录用 client_ip=r66* 前缀标记隔离；境外/省解析 monkeypatch，不依赖真 mmdb。"""
    import app.geoip as G
    from pathlib import Path

    store = client.app.state.store
    admin = next(u for u in store.list_users() if u.get("role") == "admin")
    uid = admin["id"]
    for ip, n in (("r66-gd", 3), ("r66-bj", 2), ("r66-lan", 5), ("r66-us", 1)):
        for _ in range(n):
            store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                         client_ip=ip, prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                 client_ip="", prompt_tokens=1, completion_tokens=1)

    monkeypatch.setenv("RELAY_GEOIP_DB", str(Path("D:/nonexistent/GeoLite2.mmdb")))
    G.reset()
    assert G.available() is False, "库文件不存在时应判定不可用"
    assert G.resolve("8.8.8.8") is None, "无库时 resolve 返回 None（调用方降级）"

    r = client.get("/api/stats/regions?range=today", headers=hdr)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["db"] == "missing" and j["data"] == [] and j["total"] == 0

    def fake_resolve(ip):
        m = {"r66-gd": ("cn", "广东"), "r66-bj": ("cn", "北京"),
             "r66-us": ("world", "美国"), "r66-lan": ("local", "局域网/代理出口")}
        k, name = m.get(ip, ("unknown", "未知"))
        return {"kind": k, "region": name}

    monkeypatch.setattr(G, "available", lambda: True)
    monkeypatch.setattr(G, "resolve", fake_resolve)
    r2 = client.get("/api/stats/regions?range=today", headers=hdr)
    assert r2.status_code == 200, r2.text
    j2 = r2.json()
    assert j2["db"] == "ok"
    by = {(d["kind"], d["region"]): d["count"] for d in j2["data"]}
    assert by[("cn", "广东")] == 3
    assert by[("cn", "北京")] == 2
    assert by[("world", "美国")] == 1
    assert by[("local", "局域网/代理出口")] == 5
    assert j2["total"] >= 11, "至少包含本测试造的全部 r66* 记录（其他测试的当日记录会计入 total）"
    counts = [d["count"] for d in j2["data"]]
    assert counts == sorted(counts, reverse=True), "按 count 降序"
    ips = {r["ip"] for r in store.ip_counts(uid, 1)}
    assert "" not in ips, "空 client_ip 不进聚合"

    # 未知 range 回退 today；30d 也走日历天窗口
    r3 = client.get("/api/stats/regions?range=30d", headers=hdr)
    assert r3.status_code == 200 and r3.json()["total"] >= 11


def test_r66b_geoip_cn_province_mapping(client, monkeypatch):
    """geoip.resolve 的中国分支（生产实测形态，GeoLite2-City）：
    - subdivision.iso_code 是 'CN-SC' 这类字母码（不是 FIPS 数字码）→ 按英文名 Sichuan 映射到「四川」
    - 中国 IP 查不到 subdivision（移动/运营商/IPv6 段常见）→ 兜底「中国大陆」，不当未知
    - 境外按国家（COUNTRY_ZH 中文 + 英文名回退）；私有段 local。"""
    import app.geoip as G

    class FakeReader:
        def get(self, ip):
            table = {
                "117.139.165.171": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                                     "subdivisions": [{"iso_code": "CN-SC", "names": {"en": "Sichuan"}}]},
                "118.112.73.205": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                                    "subdivisions": []},
                "8.8.8.8": {"country": {"iso_code": "US", "names": {"en": "United States"}},
                             "subdivisions": []},
                "45.6.7.8": {"country": {"iso_code": "FR", "names": {"en": "France"}},
                              "subdivisions": []},
                "9.9.9.9": {"country": {"iso_code": "XX", "names": {"en": "Nowhere"}},
                             "subdivisions": []},
            }
            return table.get(ip)

    monkeypatch.setattr(G, "_load", lambda: FakeReader())
    assert G.resolve("117.139.165.171") == {"kind": "cn", "region": "四川"}, "字母 iso 码靠英文名映射"
    assert G.resolve("118.112.73.205") == {"kind": "cn", "region": "中国大陆"}, "无省数据走兜底桶"
    assert G.resolve("8.8.8.8") == {"kind": "world", "region": "美国", "iso": "US"}
    assert G.resolve("45.6.7.8") == {"kind": "world", "region": "法国", "iso": "FR"}
    assert G.resolve("9.9.9.9") == {"kind": "world", "region": "Nowhere", "iso": "XX"}, "无中文表国家回退英文名"
    assert G.resolve("192.168.1.9") == {"kind": "local", "region": "局域网/代理出口"}
    assert G.resolve("8.8.8.8") is not None


def test_r178_geoip_v4_mapped_normalized(client, monkeypatch):
    """R178：v4-mapped IPv6 地址（::ffff:a.b.c.d）转回纯 v4 再查（v4 通道：xdb 优先）。

    回归目标：按 v6 原文查 mmdb 会命中错误段（生产实测 ::ffff:1.2.3.4 被查成「澳大利亚」）；
    转回后 117.139.165.171（四川移动）应走 v4 通道；mapped 私有段（::ffff:10.1.2.3）归 local；
    普通 v6（非 mapped）不受影响、原样查 mmdb。"""
    import app.geoip as G
    import app.ip2xdb

    seen = []

    class FakeReader:
        def get(self, ip):
            seen.append(ip)
            table = {"117.139.165.171": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                                          "subdivisions": [{"iso_code": "CN-SC", "names": {"en": "Sichuan"}}]},
                     "2408:4003:1000::1": None}
            return table.get(ip)

    monkeypatch.setattr(G, "_load", lambda: FakeReader())
    monkeypatch.setattr(G, "_load_cn", lambda: None)
    # xdb 固定查不到（非中国段/缺库统一 0|0|0|0|0）→ 保证断言落在 mmdb 通道的查询文本上
    monkeypatch.setattr(app.ip2xdb, "query", lambda ip: "0|0|0|0|0")
    r = G.resolve("::ffff:117.139.165.171")
    assert r == {"kind": "cn", "region": "四川"}, r
    assert seen == ["117.139.165.171"], f"v4-mapped 必须先转 v4 再查：{seen}"
    assert G.resolve("::ffff:10.1.2.3") == {"kind": "local", "region": "局域网/代理出口"}
    G.resolve("2408:4003:1000::1")
    assert seen[-1] == "2408:4003:1000::1", "普通 v6 不转换、原样查 mmdb"


def test_r179_geoip_cn_v6_highres(client, monkeypatch):
    """R179：v6 先查可选 GeoCN 高精度库（data/GeoCN.mmdb，自定义字段 division_code → 前 2 位查省）。

    - 国内 v6 命中 → kind=cn + 省名（440000→广东 / 510100→四川）；城市/坐标由全局库补（不回归）
    - CN 库未命中（境外 v6）→ 旧管线（全局库：境外国家名）
    - v4 不查 CN 库（xdb 优先管线不变，xdb 仍第一查）
    - CN 库缺失（_load_cn 返回 None）→ 行为等价 R179 前（国内 v6 落全局库「中国大陆」兜底桶）"""
    import app.geoip as G
    import app.ip2xdb

    cn_calls = []

    class FakeCN:
        def get(self, ip):
            cn_calls.append(ip)
            table = {"2408:845a:1000:2000::1": {"division_code": 440000, "isp": "移动"},
                     "2409:891e:6001:2a00::1": {"division_code": 510100, "isp": "联通"},
                     "2001:4860:4860::8888": None}   # 境外 v6 不在 CN 库
            return table.get(ip)

    class FakeReader:
        def get(self, ip):
            table = {"2408:845a:1000:2000::1": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                                                  "subdivisions": []},
                     "2409:891e:6001:2a00::1": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                                                  "subdivisions": [{"iso_code": "CN-SC", "names": {"en": "Sichuan"}}],
                                                  "city": {"names": {"en": "Chengdu"}},
                                                  "location": {"latitude": 30.67, "longitude": 104.07}},
                     "2001:4860:4860::8888": {"country": {"iso_code": "US", "names": {"en": "United States"}},
                                               "subdivisions": []}}
            return table.get(ip)

    monkeypatch.setattr(G, "_load_cn", lambda: FakeCN())
    monkeypatch.setattr(G, "_load", lambda: FakeReader())
    monkeypatch.setattr(app.ip2xdb, "query", lambda ip: "0|0|0|0|0")

    r = G.resolve("2408:845a:1000:2000::1")
    assert r["kind"] == "cn" and r["region"] == "广东", r
    assert r.get("city") is None, "全局库无城市记录时不补城市"
    r2 = G.resolve("2409:891e:6001:2a00::1")
    assert r2["kind"] == "cn" and r2["region"] == "四川" and r2.get("city") == "Chengdu" and r2.get("lat") is not None, r2
    r3 = G.resolve("2001:4860:4860::8888")
    assert r3["kind"] == "world" and r3["region"] == "美国", r3
    G.resolve("117.139.165.171")
    assert "117.139.165.171" not in cn_calls, "v4 不查 CN 库：{cn_calls}"
    # CN 库缺失 → 旧管线等价（国内 v6 国家级记录落「中国大陆」兜底桶）
    monkeypatch.setattr(G, "_load_cn", lambda: None)
    r4 = G.resolve("2408:845a:1000:2000::1")
    assert r4["kind"] == "cn" and r4["region"] == "中国大陆", r4


def test_r67_region_cities_hotspots(client, hdr, monkeypatch):
    """/api/stats/regions 的城市热点（概览页「城市热点」圆点）：
    - 同一城市多个 IP 归并（按 kind+城市+坐标），count 求和；城市名转中文（CITY_ZH）
    - 境外城市也进 cities（kind=world，前端只把 cn 的画到中国地图上，境外列表仍按国家）
    - 无城市数据的 IP（运营商段常见）不产生热点条目
    - data/cities 之外的既有字段（total/db）不变。"""
    import app.geoip as G

    store = client.app.state.store
    admin = next(u for u in store.list_users() if u.get("role") == "admin")
    uid = admin["id"]
    for ip in ("117.139.165.171", "222.209.94.185", "8.8.8.8", "1.2.3.4"):
        store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                     client_ip=ip, prompt_tokens=1, completion_tokens=1)

    class FakeReader:
        def get(self, ip):
            table = {
                # 两个 IP 同一城市（成都）→ 应归并
                "117.139.165.171": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                                     "subdivisions": [{"iso_code": "CN-SC", "names": {"en": "Sichuan"}}],
                                     "city": {"names": {"en": "Chengdu"}},
                                     "location": {"latitude": 30.6667, "longitude": 104.0667}},
                "222.209.94.185": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                                    "subdivisions": [{"iso_code": "CN-SC", "names": {"en": "Sichuan"}}],
                                    "city": {"names": {"en": "Chengdu"}},
                                    "location": {"latitude": 30.6667, "longitude": 104.0667}},
                # 境外城市
                "8.8.8.8": {"country": {"iso_code": "US", "names": {"en": "United States"}},
                             "subdivisions": [],
                             "city": {"names": {"en": "Washington"}},
                             "location": {"latitude": 38.9, "longitude": -77.03}},
                # 无城市数据（运营商段常见形态）
                "1.2.3.4": {"country": {"iso_code": "CN", "names": {"en": "China"}},
                              "subdivisions": [], "city": {"names": {"en": ""}}},
            }
            return table.get(ip)

    monkeypatch.setattr(G, "_load", lambda: FakeReader())

    r = client.get("/api/stats/regions?range=today", headers=hdr)
    assert r.status_code == 200
    body = r.json()
    assert body["db"] == "ok" and body["total"] >= 4, "至少含本测试造的 4 条（其他测试当日记录会计入）"
    # 城市名转中文 + 同城归并（两个成都 IP 各 1 次）
    cd = [c for c in body["cities"] if c["name"] == "成都"]
    assert len(cd) == 1 and cd[0]["kind"] == "cn" and cd[0]["count"] == 2, "同城多 IP 归并且转中文"
    assert abs(cd[0]["lat"] - 30.6667) < 0.01 and abs(cd[0]["lon"] - 104.0667) < 0.01
    # 境外城市带出（前端只画 cn 的；列表仍按国家聚合在 data 里）
    wa = [c for c in body["cities"] if c["name"] == "Washington"]
    assert len(wa) == 1 and wa[0]["kind"] == "world"
    # 无城市数据的 1.2.3.4 不产生热点（cities 里应无第 3 个来源）
    assert len(body["cities"]) >= 2
    # data 聚合不受影响：四川含 2 个成都 IP，中国大陆兜底桶含 1.2.3.4
    by = {(d["kind"], d["region"]): d["count"] for d in body["data"]}
    assert by[("cn", "四川")] >= 2 and by[("cn", "中国大陆")] >= 1 and by[("world", "美国")] >= 1


# ---------------------------------------------------------------- R68 下游 key 备注列 + 过期时间
def test_r68_downstream_key_label_and_expiry(client, hdr):
    """下游客户端 key 的「备注名上统计/日志」+「过期时间」：
    - /api/stats/records 带 dkey_label（key 备注名）
    - summary group_by=dkey / series group_by=dkey / hourly split=dkey（by_dkey）都按备注名归并
    - 新建 key 可带过期时间（默认永不过期）；过期 key 走 relay 被 401「已过期」，
      改回永不过期又能用；坏格式 400。"""
    store = client.app.state.store
    me = [u for u in store.list_users() if u.get("role") == "admin"][0]
    uid = me["id"]

    # 造一把带备注的 key（默认永不过期）
    r = client.post("/api/keys", headers=hdr, json={"label": "r68测试key", "expires_at": ""})
    assert r.status_code == 200, r.text
    k1 = r.json()
    assert k1["expires_at"] in (None, ""), "不填 = 永不过期"
    new_hdr = {"authorization": f"Bearer {k1['key']}"}

    # 用新 key 走 relay：200，且请求记账带 dkey_id
    rr = client.post("/v1/chat/completions", headers=new_hdr,
                     json={"model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
    assert rr.status_code == 200, rr.text
    rows = store.recent(5)
    drow = [x for x in rows if x.get("dkey_id") == k1["id"]]
    assert drow, "relay 请求应记账 dkey_id"
    assert drow[0]["dkey_label"] == "r68测试key", "日志页下游 key 列显示备注名"

    # 按下游 key 统计：summary / series / hourly 三条线都按备注名归并
    s = client.get("/api/stats/summary?days=1&group_by=dkey", headers=hdr).json()
    assert any(d["k"] == "r68测试key" for d in s["data"]), "summary 按备注名聚合"
    se = client.get("/api/stats/series?days=1&group_by=dkey", headers=hdr).json()
    assert "r68测试key" in se["keys"], "series 曲线出现下游 key 线"
    h = client.get("/api/stats/hourly?days=1&group=hour&split=dkey", headers=hdr).json()
    assert any(b.get("by_dkey", {}).get("r68测试key", 0) > 0 for b in h["buckets"]), "概览按下游 key 堆叠"

    # 设过期时间（过去）→ relay 401「已过期」
    p = client.patch(f"/api/keys/{k1['id']}", headers=hdr,
                    json={"expires_at": "2000-01-01 00:00"})
    assert p.status_code == 200 and p.json()["expires_at"], p.text
    rr2 = client.post("/v1/chat/completions", headers=new_hdr,
                      json={"model": "fake/fake-gpt", "messages": []})
    assert rr2.status_code == 401 and "已过期" in rr2.text, "过期 key 不能再访问上游"

    # 控制台会话（Cookie）不受过期影响：过期 key 账号的登录态仍可用
    # （hdr 用的是另一个 key，这里只验证 relay 拦截只针对过期那把）
    rr3 = client.post("/v1/chat/completions", headers=hdr,
                      json={"model": "fake/fake-gpt", "messages": []})
    assert rr3.status_code == 200, "未过期的 key 不受影响"

    # 改回永不过期 → 又能用
    p2 = client.patch(f"/api/keys/{k1['id']}", headers=hdr, json={"expires_at": ""})
    assert p2.status_code == 200 and not p2.json()["expires_at"]
    rr4 = client.post("/v1/chat/completions", headers=new_hdr,
                      json={"model": "fake/fake-gpt", "messages": []})
    assert rr4.status_code == 200, "取消过期后恢复访问"

    # 坏格式 400
    bad = client.post("/api/keys", headers=hdr, json={"label": "x", "expires_at": "不是日期"})
    assert bad.status_code == 400


# ---------------------------------------------------------------- R69 地域地图：点省下钻（cities 带 region）
def test_r69_regions_cities_region_field(client, hdr, monkeypatch):
    """/api/stats/regions 的 cities 每行带 region（所属省）：
    前端「点省份 → 该省城市排名」靠这个字段过滤；未解析到省的城市 region 为空串。"""
    import app.geoip as G

    store = client.app.state.store
    admin = next(u for u in store.list_users() if u.get("role") == "admin")
    uid = admin["id"]
    for ip in ("117.139.165.171", "8.8.8.8"):
        store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                     client_ip=ip, prompt_tokens=1, completion_tokens=1)

    class FakeReader:
        def get(self, ip):
            if ip == "117.139.165.171":
                return {"country": {"iso_code": "CN", "names": {"en": "China"}},
                        "subdivisions": [{"iso_code": "CN-SC", "names": {"en": "Sichuan"}}],
                        "city": {"names": {"en": "Chengdu"}},
                        "location": {"latitude": 30.6667, "longitude": 104.0667}}
            return {"country": {"iso_code": "US", "names": {"en": "United States"}},
                    "subdivisions": [],
                    "city": {"names": {"en": "Washington"}},
                    "location": {"latitude": 38.9, "longitude": -77.03}}

    monkeypatch.setattr(G, "_load", lambda: FakeReader())
    body = client.get("/api/stats/regions?range=today", headers=hdr).json()
    assert body["db"] == "ok"
    for c in body["cities"]:
        assert "region" in c, "cities 每行必须带 region 字段（前端点省下钻靠它）"
    cd = [c for c in body["cities"] if c["name"] == "成都"]
    assert cd and cd[0]["region"] == "四川", "成都城市行带所属省"
    wa = [c for c in body["cities"] if c["name"] == "Washington"]
    assert wa and wa[0]["region"] in ("美国", "United States"), "境外城市行带 region（国家）"





# ---------------------------------------------------------------- R70 IP2Region xdb
def test_r70_ip2region_xdb(monkeypatch):
    """真实 xdb 文件命中中国城市段；私有地址仍归 local；境外落 mmdb。"""
    from pathlib import Path
    xdb = Path(__file__).resolve().parent.parent / "data" / "IP2Region.xdb"
    if not xdb.exists():
        pytest.skip("IP2Region.xdb 未下载（data/IP2Region.xdb）")
    monkeypatch.setenv("RELAY_IP2REGION_XDB", str(xdb))
    monkeypatch.setenv("RELAY_GEOIP_DB", str(Path(__file__).resolve().parent.parent / "data" / "no-mmdb.mmdb"))
    from app import ip2xdb, geoip as G
    ip2xdb.reset()
    G.reset()
    q = ip2xdb.query("118.112.73.205")
    assert q.startswith("中国|"), f"成都电信 IP 应命中中国段: {q!r}"
    assert "成都" in q
    r = G.resolve("118.112.73.205")
    assert r["kind"] == "cn" and r["region"] == "四川" and r["city"] == "成都", r
    assert r.get("lat") is not None and r.get("lon") is not None
    assert G.resolve("10.1.2.3")["kind"] == "local", "私有地址不依赖地理库"
    assert G.resolve("8.8.8.8") is None, "xdb 只采信中国段，境外落 mmdb（此处双库缺 → None）"
    assert G.available() is True, "只配 xdb 也算可用"


def test_r70b_prov_city_norm():
    from app import geoip as G
    assert G._prov_norm("四川省") == "四川"
    assert G._prov_norm("广西壮族自治区") == "广西"
    assert G._prov_norm("新疆维吾尔自治区") == "新疆"
    assert G._prov_norm("北京市") == "北京"
    assert G._prov_norm("上海") == "上海"
    assert G._city_norm("成都市") == "成都"
    assert G._city_norm("0") == ""
    assert G._city_norm("") == ""
    assert G._city_coords("成都", "四川") == (30.6, 104.1)
    assert G._city_coords("没有这个城市", "四川") == (30.6, 104.1), "城市未收录落省会坐标"
    assert G._city_coords("没有这个城市", "宁夏") == (38.5, 106.2)
    assert G._city_coords("没有这个城市", "不知道") == (None, None)


def test_r71_huggingface_preset(client, hdr):
    body = client.get("/api/providers", headers=hdr).json()
    pf = [p for p in body["presets"] if p["platform"] == "huggingface"]
    assert pf, "HuggingFace 模板应在 presets 下拉里"
    assert pf[0]["type"] == "openai"
    assert pf[0]["base_url"].startswith("https://router.huggingface.co")


# ---------------------------------------------------------------- R75 Nous Research 上游模板
def test_r75_nousresearch_preset(client, hdr):
    """Nous Research 推理 API 模板（OpenAI 兼容，inference-api.nousresearch.com/v1）。"""
    body = client.get("/api/providers", headers=hdr).json()
    pf = [p for p in body["presets"] if p["platform"] == "nousresearch"]
    assert pf, "Nous Research 模板应在 presets 下拉里"
    assert pf[0]["type"] == "openai"
    assert pf[0]["base_url"].startswith("https://inference-api.nousresearch.com/v1")
    assert "Hermes-4.3-36B" in pf[0]["models"], "模型列表应预置 Hermes 4 系列"
    assert "nousresearch" in [p["platform"] for p in body["presets"]]


# ---------------------------------------------------------------- R76 NVIDIA NIM 上游模板
def test_r76_nvidianim_preset(client, hdr):
    """NVIDIA NIM（build.nvidia.com）模板：OpenAI 兼容，integrate.api.nvidia.com/v1。"""
    body = client.get("/api/providers", headers=hdr).json()
    pf = [p for p in body["presets"] if p["platform"] == "nvidianim"]
    assert pf, "NVIDIA NIM 模板应在 presets 下拉里"
    assert pf[0]["type"] == "openai"
    assert pf[0]["base_url"].startswith("https://integrate.api.nvidia.com/v1")
    assert "meta/llama-3.3-70b-instruct" in pf[0]["models"], "模型名应是 组织/模型名 形式"


# ---------------------------------------------------------------- R78 Google 平台关思考：extra_body.google 摊平到顶层
def test_r78_google_thinking_off_flattened(client, hdr, upstream_port):
    """model_reasoning=off 时，Google 的关思考写法（google.thinking_config.thinking_budget=0）
    必须摊平到请求体顶层发给上游；extra_body 只是 SDK 载体键，原样发出去上游会忽略（思考关不掉，
    带 tools 的 Gemini 3 会 400 thought_signature）。"""
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "gemini", "name": "Gemini(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["***"],
        "models": ["fake-gpt"], "extra": {"model_reasoning": {"fake-gpt": "off"}}})
    assert r.status_code == 200, r.text
    try:
        rr = client.post("/v1/chat/completions", headers=hdr,
                        json={"model": "gemini/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
        assert rr.status_code == 200, rr.text
        from tests import fake_upstream
        sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
        # Google OpenAI 兼容端点不再收顶层 google 扩展字段（400 Unknown name "google"），
        # 关思考改走 OpenAI 系 reasoning_effort（gemini-3.1 实测 none 真关上）
        assert sent.get("reasoning_effort") == "none", f"Google 关思考应用 reasoning_effort=none: {sent.get('reasoning_effort')}"
        assert "google" not in sent and "extra_body" not in sent, "不能再发顶层 google / extra_body 字段"
    finally:
        assert client.delete("/api/providers/gemini", headers=hdr).status_code == 200


# ---------------------------------------------------------------- R81 聚合模型：一个名字挂多个 平台/模型，自动轮换 + 失败切换
def test_r81_aggregate_model_failover(client, hdr, upstream_port):
    """聚合名 MyAgg -> [坏平台, 好平台]：坏平台连接失败后冷却 60s 自动跳过，
    后续请求直接打到好平台；/v1/models 暴露聚合名；条目解析不到要 400。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "aggok", "name": "聚合-好(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1",
        "api_keys": ["***"], "models": ["m2"]})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "aggdead", "name": "聚合-坏(连不上)", "type": "openai",
        "base_url": "http://127.0.0.1:9/v1", "api_keys": ["***"], "models": ["m1"]})
    assert r2.status_code == 200, r2.text
    try:
        pa = client.post("/api/aggregates", headers=hdr,
                        json={"name": "MyAgg", "entries": ["aggdead/m1", "aggok/m2"]})
        assert pa.status_code == 200, pa.text

        # /v1/models 暴露聚合名
        ml = client.get("/v1/models", headers=hdr)
        assert ml.status_code == 200, ml.text
        ids = [d["id"] for d in ml.json()["data"]]
        assert "MyAgg" in ids, "聚合名应出现在 /v1/models"

        # 第一次调用：轮询到坏平台 → 失败冷却 → 切到好平台 → 200
        body = {"model": "MyAgg", "messages": [{"role": "user", "content": "hi"}]}
        rr1 = client.post("/v1/chat/completions", headers=hdr, json=body)
        assert rr1.status_code == 200, rr1.text
        # 第二次调用：坏平台在冷却中，直接好平台 → 依然 200
        rr2 = client.post("/v1/chat/completions", headers=hdr, json=body)
        assert rr2.status_code == 200, rr2.text

        # 聚合条目解析不到 → 400
        pb = client.post("/api/aggregates", headers=hdr,
                        json={"name": "Bad", "entries": ["nope/x"]})
        assert pb.status_code == 400, pb.text
    finally:
        client.delete("/api/aggregates/MyAgg", headers=hdr)
        client.delete("/api/providers/aggok", headers=hdr)
        client.delete("/api/providers/aggdead", headers=hdr)


# ---------------------------------------------------------------- R80 「关闭思考」解析预览：预览 = 实发（同一条代码路径）
def test_r80_reasoning_preview_endpoint(client, hdr, upstream_port):
    """GET /api/providers/reasoning-preview 走 gateway 同款解析：
    Gemini 3/4 → low+隐藏思考（摊平到顶层 google）+ 签名自动补齐；Gemini 2.x → budget 0；
    Anthropic 原生 → 不注入字段（省略即关）。"""
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "gemv", "name": "GeminiV(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["***"],
        "models": ["gemini-3.1-flash-lite", "gemini-2.5-flash"]})
    assert r.status_code == 200, r.text
    try:
        p1 = client.get("/api/providers/reasoning-preview", headers=hdr,
                       params={"platform": "gemv", "model": "gemini-3.1-flash-lite",
                               "out_fmt": "openai", "field": "auto"})
        assert p1.status_code == 200, p1.text
        j1 = p1.json()
        assert j1["wire"].get("reasoning_effort") == "none", j1
        assert j1["sig_autofill"] is True, "Gemini 3 应提示签名自动补齐"
        assert "google" not in j1["wire"], "Google 端点不收顶层 google 扩展字段"

        p2 = client.get("/api/providers/reasoning-preview", headers=hdr,
                       params={"platform": "gemv", "model": "gemini-2.5-flash",
                               "out_fmt": "openai", "field": "auto"})
        j2 = p2.json()
        assert j2["wire"].get("reasoning_effort") == "none", j2
        assert j2["sig_autofill"] is False

        p3 = client.get("/api/providers/reasoning-preview", headers=hdr,
                       params={"platform": "gemv", "model": "gemini-3.1-flash-lite",
                               "out_fmt": "anthropic", "field": "auto"})
        j3 = p3.json()
        assert j3["wire"] == {}, "Anthropic 原生省略即关"
    finally:
        assert client.delete("/api/providers/gemv", headers=hdr).status_code == 200


# ---------------------------------------------------------------- R79 Google 思考模型：thought_signature 自动补齐 + Gemini 3 最低档
def test_r79_google_thought_signature_bypass(client, hdr, upstream_port):
    """Gemini 3/4 思考模型工具调用：历史 assistant tool_calls 缺 thought_signature 时，
    中转发上游前自动补官方哨兵值（skip_thought_signature_validator），真实签名不覆盖；
    Gemini 3 模型 off 写法是 thinking_level=minimal（不吃 thinking_budget）。"""
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "gemini2", "name": "Gemini2(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["***"],
        "models": ["fake-gpt", "gemini-3.1-flash-lite"],
        "extra": {"model_reasoning": {"gemini-3.1-flash-lite": "off"}}})
    assert r.status_code == 200, r.text
    try:
        body = {
            "model": "gemini2/fake-gpt",
            "messages": [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "tool_calls": [
                    {"id": "call_1", "type": "function",
                     "function": {"name": "get_weather", "arguments": "{\"city\":\"Paris\"}"}},
                    {"id": "call_2", "type": "function",
                     "function": {"name": "get_weather", "arguments": "{\"city\":\"London\"}"},
                     "extra_content": {"google": {"thought_signature": "REAL_SIG"}}}]},
                {"role": "tool", "tool_call_id": "call_1", "content": "15C"},
            ],
            "tools": [{"type": "function", "function": {"name": "get_weather",
                     "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]
        }
        rr = client.post("/v1/chat/completions", headers=hdr, json=body)
        assert rr.status_code == 200, rr.text
        from tests import fake_upstream
        sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
        amsgs = [m for m in sent["messages"] if m.get("role") == "assistant"]
        assert amsgs, "assistant 历史应透传到上游"
        tc1, tc2 = amsgs[0]["tool_calls"][0], amsgs[0]["tool_calls"][1]
        assert tc1.get("extra_content", {}).get("google", {}).get("thought_signature") == \
            "skip_thought_signature_validator", "缺签名的工具调用要补官方哨兵值"
        assert tc2["extra_content"]["google"]["thought_signature"] == "REAL_SIG", "真实签名不能覆盖"

        # Gemini 3 模型 off：thinking_level=minimal（摊平到顶层 google），不是 thinking_budget
        rr2 = client.post("/v1/chat/completions", headers=hdr,
                          json={"model": "gemini2/gemini-3.1-flash-lite",
                                "messages": [{"role": "user", "content": "hi"}]})
        assert rr2.status_code == 200, rr2.text
        sent2 = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
        assert sent2.get("reasoning_effort") == "none", f"Gemini 3 关思考应用 reasoning_effort=none: {sent2.get('reasoning_effort')}"
        assert "google" not in sent2, "Google 端点不收顶层 google 扩展字段"
    finally:
        assert client.delete("/api/providers/gemini2", headers=hdr).status_code == 200


# ---------------------------------------------------------------- R77 常用上游平台模板补齐
def test_r77_common_provider_presets(client, hdr):
    """国内常用平台（火山/月之暗面/百炼/智谱/硅基/阶跃/星火/MiniMax）+ 海外（OpenAI/OpenRouter/xAI/Mistral）模板齐全。"""
    want = {
        "volcark": "https://ark.cn-beijing.volces.com/api/v3",
        "moonshot": "https://api.moonshot.cn/v1",
        "qwen": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "zhipu": "https://open.bigmodel.cn/api/paas/v4",
        "siliconflow": "https://api.siliconflow.cn/v1",
        "stepfun": "https://api.stepfun.com/v1",
        "xfyun": "https://spark-api-open.xf-yun.com/v1",
        "minimax": "https://api.minimaxi.com/v1",
        "openai": "https://api.openai.com/v1",
        "openrouter": "https://openrouter.ai/api/v1",
        "xai": "https://api.x.ai/v1",
        "mistral": "https://api.mistral.ai/v1",
    }
    body = client.get("/api/providers", headers=hdr).json()
    by_slug = {p["platform"]: p for p in body["presets"]}
    for slug, base in want.items():
        assert slug in by_slug, f"缺模板 {slug}"
        assert by_slug[slug]["type"] == "openai"
        assert by_slug[slug]["base_url"].startswith(base), f"{slug} base_url 不对: {by_slug[slug]['base_url']}"
        assert by_slug[slug]["models"], f"{slug} 应有预置模型"
    # 每个上游平台只保留一份模板：slug 与默认 Base URL 都不得重复
    slugs = [p["platform"] for p in body["presets"]]
    bases = [p["base_url"] for p in body["presets"]]
    assert len(slugs) == len(set(slugs)), f"模板 slug 重复: {slugs}"
    assert len(bases) == len(set(bases)), f"模板 Base URL 重复: {bases}"


# ---------------------------------------------------------------- R72 key 过期：纯日期 = 当天仍可用（按 23:59:59 失效）
def test_r72_key_expiry_date_end_of_day(client, hdr):
    """控制台日历控件精确到日：纯 YYYY-MM-DD 的过期时间按「当天仍可用」落库
    （当天 23:59:59 失效）；带时入参保持原义；坏格式仍 400。"""
    from datetime import datetime, timedelta

    store = client.app.state.store
    me = [u for u in store.list_users() if u.get("role") == "admin"][0]

    # 新建：纯日期（明天）→ expires_at = 明天 23:59:59，现在仍能用
    tomorrow = (datetime.now().astimezone() + timedelta(days=1)).strftime("%Y-%m-%d")
    r = client.post("/api/keys", headers=hdr, json={"label": "r72", "expires_at": tomorrow})
    assert r.status_code == 200, r.text
    exp = r.json()["expires_at"]
    assert exp and exp.startswith(tomorrow) and "23:59:59" in exp, f"纯日期应按当天结束落库: {exp}"
    ok = client.post(
        "/v1/chat/completions",
        headers={"authorization": f"Bearer {r.json()['key']}"},
        json={"model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]})
    assert ok.status_code == 200, f"明天过期的 key 此刻应仍可用（当天仍可用语义）: {ok.text}"

    # 带时入参保持原义（不进 23:59:59 分支）
    r2 = client.post("/api/keys", headers=hdr, json={"label": "r72b", "expires_at": "2030-06-01 12:30"})
    assert r2.status_code == 200 and r2.json()["expires_at"].startswith("2030-06-01T12:30:00"), r2.text

    # PATCH 改纯日期同样按当天结束；清空恢复永不过期
    p = client.patch(f"/api/keys/{r2.json()['id']}", headers=hdr, json={"expires_at": tomorrow})
    assert p.status_code == 200 and "23:59:59" in p.json()["expires_at"], p.text
    p2 = client.patch(f"/api/keys/{r2.json()['id']}", headers=hdr, json={"expires_at": ""})
    assert p2.status_code == 200 and not p2.json()["expires_at"]

    # 坏格式仍 400
    bad = client.post("/api/keys", headers=hdr, json={"label": "x", "expires_at": "2026-99-99"})
    assert bad.status_code == 400


# ---------------------------------------------------------------- R72 key 过期：老库迁移 + 列表回显
def test_r72_key_expires_legacy_db_migration(monkeypatch):
    """模拟升级前的老库（api_keys 无 expires_at 列）：Store 打开自动迁移，
    新建 key 带过期、改过期、列表回显 expires_at，旧 key 保持 None=永不过期。"""
    import sqlite3
    from pathlib import Path
    import tempfile
    from app.storage import Store
    tmp = Path(tempfile.mkdtemp())
    db = tmp / "relay.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE api_keys (id INTEGER PRIMARY KEY, user_id INTEGER, key TEXT, "
              "label TEXT, created_at TEXT, last_used_at TEXT, revoked INTEGER DEFAULT 0)")
    c.execute("INSERT INTO api_keys (user_id, key, label, created_at) VALUES (1, 'sk-old', '旧key', '2026-11-01T00:00:00')")
    c.commit()
    c.close()
    s = Store(db)
    k = s.create_api_key(1, "sk-new", "workbuddy", "2026-11-08T23:59:59+08:00")
    assert k.get("expires_at") == "2026-11-08T23:59:59+08:00", "新建 key 要回传 expires_at"
    assert s.update_key_expires(1, k["id"], "2026-11-07T23:59:59+08:00")
    rows = {r["label"]: r for r in s.list_api_keys(1)}
    assert rows["workbuddy"]["expires_at"] == "2026-11-07T23:59:59+08:00"
    assert rows["旧key"].get("expires_at") in (None, ""), "老 key 无过期 = 永不过期"


# ---------------------------------------------------------------- R73 /api/settings 的 key 列表必须带 expires_at
def test_r73_settings_keys_expires_at(client, hdr):
    """设置页「我的 API Key」表数据来自 /api/settings（不是 /api/keys），
    漏字段会一直显示「永不过期」——锁死回归。"""
    store = client.app.state.store
    admin = next(u for u in store.list_users() if u.get("role") == "admin")
    uid = admin["id"]
    k = store.create_api_key(uid, "sk-r73", "r73", "2026-11-08T23:59:59+08:00")
    r = client.get("/api/settings", headers=hdr)
    assert r.status_code == 200, r.text
    ks = {x["label"]: x for x in r.json()["api_keys"]}
    assert ks["r73"].get("expires_at") == "2026-11-08T23:59:59+08:00",         f"/api/settings 的 api_keys 必须回传 expires_at，实际: {ks.get('r73')}"
    # 没设过期的 key 保持 None（前端显示永不过期）
    assert all("expires_at" in x for x in r.json()["api_keys"]), "每行都要有该字段"


# ---------------------------------------------------------------- R74 过期/禁用 key：401 文案 + 请求日志落账
def test_r74_expired_revoked_key_audit(client, hdr):
    """过期 key → 401 文案带实际过期时间，且 401 事件写进请求日志（带 dkey_id 归属）；
    禁用（吊销）key → 401 文案标明已禁用，同样落日志。missing/invalid 不落账。"""
    store = client.app.state.store
    me = [u for u in store.list_users() if u.get("role") == "admin"][0]
    uid = me["id"]

    # 过期 key
    r = client.post("/api/keys", headers=hdr, json={"label": "r74过期", "expires_at": "2000-01-01 00:00"})
    kid = r.json()["id"]; rkey = r.json()["key"]
    bad = {"authorization": f"Bearer {rkey}"}
    rr = client.post("/v1/chat/completions", headers=bad,
                    json={"model": "fake/fake-gpt", "messages": []})
    assert rr.status_code == 401
    assert "过期" in rr.text and "2000-01-01" in rr.text, f"401 文案要带实际过期时间: {rr.text}"
    rows = store.recent(5)
    hit = [x for x in rows if x.get("dkey_id") == kid and x.get("status") == "error"]
    assert hit, "过期 401 应写进请求日志（带 dkey_id 归属）"
    assert "过期" in (hit[0].get("error") or ""), f"日志 error 字段要含原因: {hit[0].get('error')}"

    # 禁用 key（吊销 = 立即禁用，不删除）
    r2 = client.post("/api/keys", headers=hdr, json={"label": "r74禁用"})
    kid2 = r2.json()["id"]; rkey2 = r2.json()["key"]
    assert store.revoke_api_key(uid, kid2)
    rr2 = client.post("/v1/chat/completions", headers={"authorization": f"Bearer {rkey2}"},
                     json={"model": "fake/fake-gpt", "messages": []})
    assert rr2.status_code == 401
    assert "禁用" in rr2.text, f"401 文案要标明禁用状态: {rr2.text}"
    rows2 = store.recent(5)
    hit2 = [x for x in rows2 if x.get("dkey_id") == kid2 and x.get("status") == "error"]
    assert hit2, "禁用 401 也应写进请求日志"

    # missing / invalid 不写请求日志
    n_before = len(store.recent(5))
    client.post("/v1/chat/completions", json={"model": "fake/fake-gpt", "messages": []})
    client.post("/v1/chat/completions", headers={"authorization": "Bearer sk-r74-no-such-key"},
                json={"model": "fake/fake-gpt", "messages": []})
    assert len(store.recent(5)) == n_before, "missing/invalid 401 不落请求日志（防攻击刷库）"


# ---------------------------------------------------------------- R82 Google 关闭思考值分代 + 400 自适应降级（对齐真实端点实测）
def test_r82_google_effort_generation_and_adapt(client, hdr, upstream_port):
    """真实 /v1beta/openai 实测（2026-11-09）：gemini-3.5+ 的 reasoning_effort 词汇表没有
    "none"（发了 400 "Request contains an invalid argument"），最低档是 minimal；
    2.x/3.0-3.4 收 none。所以：3.5 系自动解析直接给 minimal（一次通过）；表没覆盖的
    新代模型（如 3.9）先发 none 被 400 时，网关自适应降级 minimal 重发，客户端无感。"""
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "goog2", "name": "Gem2(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["***"],
        "models": ["gemini-3.5-flash-lite", "gemini-3.9-flash"],
        "extra": {"model_reasoning": {"gemini-3.5-flash-lite": "off",
                                      "gemini-3.9-flash": {"policy": "off", "field": "auto"}}}})
    assert r.status_code == 200, r.text
    try:
        from tests import fake_upstream
        fake_upstream.RECEIVED.clear()

        # 3.5：表里直接 minimal，假上游一次通过（不会有 400 重发）
        p35 = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "goog2/gemini-3.5-flash-lite",
            "messages": [{"role": "user", "content": "hi"}]})
        assert p35.status_code == 200, p35.text
        sent35 = [x for x in fake_upstream.RECEIVED
                  if x["body"].get("model") == "gemini-3.5-flash-lite"]
        assert len(sent35) == 1, "3.5 应一次通过（直接发 minimal），不该有 400 重发"
        assert sent35[0]["body"].get("reasoning_effort") == "minimal", \
            f"3.5 系关思考应是 minimal: {sent35[0]['body'].get('reasoning_effort')}"

        # 3.9（表未覆盖）：auto 解析给 none → 假上游按真实 Google 行为 400
        # → 网关自适应降级 minimal 重发 → 200。两次发送记录都在。
        p39 = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "goog2/gemini-3.9-flash",
            "messages": [{"role": "user", "content": "hi"}]})
        assert p39.status_code == 200, p39.text
        sent39 = [x["body"] for x in fake_upstream.RECEIVED
                  if x["body"].get("model") == "gemini-3.9-flash"]
        assert [b.get("reasoning_effort") for b in sent39] == ["none", "minimal"], \
            f"应先发 none 被 400、再降级 minimal: {[b.get('reasoning_effort') for b in sent39]}"
    finally:
        client.delete("/api/providers/goog2", headers=hdr)


# ---------------------------------------------------------------- R83 瞬时 5xx/429 同 key 快速重试（NVIDIA NIM 503 content-safety）
def test_r83_transient_same_key_retry(client, hdr, upstream_port):
    """单 key 平台遇到瞬时 503（NVIDIA NIM 的 content safety 偶发）时，
    网关同 key 退避重发，第二次 200，客户端无感；不 503 透传。"""
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "nimx", "name": "NIMx(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["nk"],
        "models": ["m-503once"]})
    assert r.status_code == 200, r.text
    try:
        from tests import fake_upstream
        fake_upstream._ONCE_503["hit"] = False
        fake_upstream.RECEIVED.clear()
        rr = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "nimx/m-503once", "messages": [{"role": "user", "content": "hi"}]})
        assert rr.status_code == 200, rr.text
        sent = [x for x in fake_upstream.RECEIVED if x["body"].get("model") == "m-503once"]
        assert len(sent) == 2, f"首次 503 应同 key 重试、第二次 200（共 2 次）: {len(sent)}"
    finally:
        client.delete("/api/providers/nimx", headers=hdr)


# ---------------------------------------------------------------- R84 平台「测试」按钮按登记顺序逐个试模型（NVIDIA 按账号授权）
def test_r84_provider_test_tries_models(client, hdr, upstream_port):
    """NVIDIA NIM 这类按账号授权模型清单的平台：登记列表首模型未必对该 key 开放（404
    "Function not found for account"）。测试按钮不指定模型时应按登记顺序逐个 ping
    （最多 5 个），跳过 404 的，第一个通的才算平台可用；全部失败返回 ok=false + 末条原因。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimt", "name": "NIMt(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["tk"],
        "models": ["m-x404", "m-ok-plain"]})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimbad", "name": "NIMbad(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["tk"],
        "models": ["m-x404"]})
    assert r2.status_code == 200, r2.text
    try:
        rt = client.post("/api/providers/nimt/test", headers=hdr, json={})
        assert rt.status_code == 200, rt.text
        j = rt.json()
        assert j["ok"] is True and j["model"] == "m-ok-plain", \
            f"首模型 404 应跳到第二个: {j}"

        rt2 = client.post("/api/providers/nimbad/test", headers=hdr, json={})
        j2 = rt2.json()
        assert j2["ok"] is False and "m-x404" in j2["error"], \
            f"全模型不可用要 ok=false 并列出试过的: {j2}"
        assert "不可用" in j2["error"]

        # 显式指定 model 时只试它（不扩散）
        rt3 = client.post("/api/providers/nimt/test", headers=hdr,
                          json={"model": "m-x404"})
        assert rt3.json()["ok"] is False, "显式指定 404 模型应直接失败"
    finally:
        client.delete("/api/providers/nimt", headers=hdr)
        client.delete("/api/providers/nimbad", headers=hdr)


# ---------------------------------------------------------------- R85 平台「测试」= 全量模型探测：可用的保留、未授权自动移除写回
def test_r85_probe_provider_models(client, hdr, upstream_port):
    """NVIDIA NIM 式平台：测试按钮探测全部已登记模型——
    模型级 404/400（账号未授权）移除并写回模型清单；瞬时 503 经网关重试后保留；
    401/403 先验证 key 本身：key 能列 /models → 单模型未授权（移除并继续），
    key 连 /models 都 401 → 真 key 级错误（保留清单不写回，见 R89）。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimp", "name": "NIMp(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-x404", "m-ok-plain", "m-503once"]})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimk", "name": "NIMk(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-x401", "m-ok-plain"]})
    assert r2.status_code == 200, r2.text
    try:
        from tests import fake_upstream
        fake_upstream._ONCE_503["hit"] = False

        # 混合平台：404 移除 + 503 瞬时（重试后 200）保留 + 正常保留
        rp = client.post("/api/providers/nimp/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        assert j["key_error"] is False and j["written"] is True, j
        assert sorted(j["kept"]) == ["m-503once", "m-ok-plain"], j
        assert [x["model"] for x in j["removed"]] == ["m-x404"], j
        assert "m-503once" in j["transient"] or "m-503once" in j["kept"], \
            "瞬时故障（重试后成功）必须保留在清单里"
        gp = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
              if p["platform"] == "nimp"]
        assert gp[0]["models"] == ["m-ok-plain", "m-503once"], \
            f"404 模型应被写回移除: {gp[0]['models']}"

        # 401 但 key 能列 /models（普通 fake 上游）→ 单模型未授权：移除该模型、继续探测、写回
        rp2 = client.post("/api/providers/nimk/probe", headers=hdr, json={})
        j2 = rp2.json()
        assert j2["key_error"] is False and j2["written"] is True, j2
        assert sorted(j2["kept"]) == ["m-ok-plain"] and j2.get("skipped") == 0, j2
        assert [x["model"] for x in j2["removed"]] == ["m-x401"], \
            "401 且 key 可用 → 判单模型未授权并移除"
        gp2 = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
               if p["platform"] == "nimk"]
        assert gp2[0]["models"] == ["m-ok-plain"], \
            f"单模型未授权应写回移除: {gp2[0]['models']}"
    finally:
        client.delete("/api/providers/nimp", headers=hdr)
        client.delete("/api/providers/nimk", headers=hdr)


# ---------------------------------------------------------------- R89 探测 401/连不通 的细分判定：
# key 可用但单模型未授权 → 只删该模型继续探测；key 真坏（/models 也 401）→ 整轮 key_error
def test_r89_probe_401_and_connfail_granularity(client, hdr, upstream_port):
    """① 普通平台（/models 200）上 401 的模型：判「无此模型授权」移除，不影响其余模型；
    ② /x401 平台（chat 与 /models 都 401）：判定 key 级错误，保留清单不写回；
    ③ 连不通的平台：容忍 2 个 connfail 模型不中断，第 3 个连续才整轮放弃。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimsplit", "name": "NIMsplit(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-x401", "m-ok-plain", "m-x404"]})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimdeadkey", "name": "NIMdeadkey(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/x401/v1", "api_keys": ["pk"],
        "models": ["m-a", "m-b", "m-c"]})
    assert r2.status_code == 200, r2.text
    r3 = client.post("/api/providers", headers=hdr, json={
        "platform": "dead2", "name": "死主机2(fake)", "type": "openai",
        "base_url": "http://127.0.0.1:9/v1", "api_keys": ["pk"],
        "models": ["m-a", "m-b"]})
    assert r3.status_code == 200, r3.text
    try:
        # ① 401 单模型未授权（key 能列 /models）→ 移除该模型、继续测、写回
        rp = client.post("/api/providers/nimsplit/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        assert j["key_error"] is False and j["written"] is True, j
        assert sorted(x["model"] for x in j["removed"]) == ["m-x401", "m-x404"], j
        assert any("无此模型授权" in x["reason"] for x in j["removed"]
                   if x["model"] == "m-x401"), "401 且 key 可用应标注为单模型未授权"
        assert j["kept"] == ["m-ok-plain"], j
        assert j.get("skipped") == 0, "两个被移除模型之后还要继续测"
        gs = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
              if p["platform"] == "nimsplit"]
        assert gs[0]["models"] == ["m-ok-plain"], f"写回后只剩可用模型: {gs[0]['models']}"

        # ② /x401：chat 401 且 /models 也 401 → 真 key 级错误 → 保留清单、提前收工
        rp2 = client.post("/api/providers/nimdeadkey/probe", headers=hdr, json={})
        j2 = rp2.json()
        assert j2["key_error"] is True and j2["written"] is False, j2
        assert j2.get("skipped") == 2, j2
        gd = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
              if p["platform"] == "nimdeadkey"]
        assert gd[0]["models"] == ["m-a", "m-b", "m-c"], "key 真坏不得改动模型清单"

        # ③ 连不通但只有 2 个模型：不触发「连续 3 个」放弃，正常跑完、不写回
        rp3 = client.post("/api/providers/dead2/probe", headers=hdr, json={})
        j3 = rp3.json()
        assert j3["connect_fail"] is False and j3["written"] is False, j3
        assert j3.get("connfails") == ["m-a", "m-b"], j3
        assert j3["kept"] == ["m-a", "m-b"] and j3.get("skipped") == 0, j3
        g2 = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
              if p["platform"] == "dead2"]
        assert g2[0]["models"] == ["m-a", "m-b"], "连不通不动模型清单"
    finally:
        client.delete("/api/providers/nimsplit", headers=hdr)
        client.delete("/api/providers/nimdeadkey", headers=hdr)
        client.delete("/api/providers/dead2", headers=hdr)


# ---------------------------------------------------------------- R86 探测进度流（stream 模式）：逐模型事件 + 末行 done/写回
def test_r86_probe_stream_progress(client, hdr, upstream_port):
    """probe body {"stream": true} → NDJSON 事件流：每个模型一行（i/total/model/result），
    done 行携带写回后的汇总。401 模型（key 能列 /models）按单模型未授权移除，探测继续。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimstream", "name": "NIMstream(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-x404", "m-x401", "m-ok-plain"]})
    assert r1.status_code == 200, r1.text
    try:
        rp = client.post("/api/providers/nimstream/probe", headers=hdr,
                         json={"stream": True})
        assert rp.status_code == 200, rp.text
        lines = [json.loads(x) for x in rp.text.splitlines() if x.strip()]
        starts = [e for e in lines if e.get("phase") == "start"]
        results = [e for e in lines if "result" in e and not e.get("done")]
        final = lines[-1]
        # 每个被测模型先给 start 事件（UI 立刻显示「正在测哪个/剩几个」，不再卡「开始…」）
        assert [e["model"] for e in starts] == ["m-x404", "m-x401", "m-ok-plain"], starts
        assert len(results) == 3, f"三个模型都应出结果: {results}"
        assert [e["model"] for e in results] == ["m-x404", "m-x401", "m-ok-plain"]
        assert results[0]["result"] == "removed" and results[0]["i"] == 1 \
            and results[0]["total"] == 3
        # 401 且 key 能列 /models → 单模型未授权（removed），探测不停
        assert results[1]["result"] == "removed" and results[1]["code"] == 401, \
            "401 应判单模型未授权并移除（key 可用）"
        assert results[2]["result"] == "ok"
        final = lines[-1]
        assert final["done"] is True and final["key_error"] is False
        assert final["skipped"] == 0, "401 单模型未授权不应中断探测"
        assert final["connect_fail"] is False and final["cancelled"] is False
        assert final["written"] is True, "移除项应写回模型清单"
        assert sorted(x["model"] for x in final["removed"]) == ["m-x401", "m-x404"]
        assert final["kept"] == ["m-ok-plain"]
    finally:
        client.delete("/api/providers/nimstream", headers=hdr)


# ---------------------------------------------------------------- R87 探测连不通上游：容忍抖动，连续 3 个才整轮快速放弃
def test_r87_probe_connect_fail_fast_abort(client, hdr, upstream_port):
    """base_url 指向连不通的地址（127.0.0.1:9 拒绝连接）：
    前 2 个 connfail 容忍（代理可能瞬时抖动，模型保留不删），第 3 个连续才整轮放弃
    （不逐个空等 300s），不改模型清单；done 带 connect_fail=true + connfails 列表。"""
    import time
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "deadhost", "name": "死主机(fake)", "type": "openai",
        "base_url": "http://127.0.0.1:9/v1", "api_keys": ["pk"],
        "models": ["m-a", "m-b", "m-c"]})
    assert r1.status_code == 200, r1.text
    try:
        t0 = time.perf_counter()
        rp = client.post("/api/providers/deadhost/probe", headers=hdr, json={})
        elapsed = time.perf_counter() - t0
        assert rp.status_code == 200, rp.text
        j = rp.json()
        assert j["connect_fail"] is True and j["written"] is False, j
        assert j["removed"] == [] and j["cancelled"] is False
        assert j["connfails"] == ["m-a", "m-b", "m-c"], \
            f"连不通的模型记录在 connfails 且保留: {j}"
        assert j["skipped"] == 0, f"3 个模型全测过（第 3 个触发放弃）: {j}"
        assert elapsed < 30, f"连不通应在 30s 内快速放弃（实际 {elapsed:.1f}s）"
        gp = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
              if p["platform"] == "deadhost"]
        assert gp[0]["models"] == ["m-a", "m-b", "m-c"], "连不通不动模型清单"
    finally:
        client.delete("/api/providers/deadhost", headers=hdr)




# ---------------------------------------------------------------- R90 探测结束自动清理 job：stop 端点对已结束的探测返回 stopped:false
def test_r90_probe_job_cleanup_after_done(client, hdr, upstream_port):
    """probe 跑完（done 事件）后 job 句柄应被清掉：再调 /probe/stop 返回 stopped:false。
    否则 stop 永远对着死 job set 事件，前端无法区分「有探测在跑/没有」。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimgone", "name": "NIMgone(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-ok-plain"]})
    assert r1.status_code == 200, r1.text
    try:
        rp = client.post("/api/providers/nimgone/probe", headers=hdr, json={})
        assert rp.status_code == 200 and rp.json()["done"] is True, rp.text
        sp = client.post("/api/providers/nimgone/probe/stop", headers=hdr, json={})
        assert sp.status_code == 200 and sp.json() == {"stopped": False},             f"已结束探测不应再算「stopped」: {sp.json()}"
    finally:
        client.delete("/api/providers/nimgone", headers=hdr)


# ---------------------------------------------------------------- R88 显式停止探测（「取消」按钮的 stop 端点）
def test_r88_probe_stop_endpoint(client, hdr, upstream_port):
    """点「取消」= POST /probe/stop：置 cancel 事件，探测循环在下个检查点停止，
    剩余模型记入 skipped、不写回清单——uvicorn 客户端断开不会取消服务端循环，
    所以前端取消必须走这个显式端点。"""
    import threading
    import time
    from fastapi.testclient import TestClient
    from app.main import app as relay_app
    from tests import fake_upstream

    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimslow", "name": "NIMslow(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-slow"] * 8})
    assert r1.status_code == 200, r1.text
    try:
        fake_upstream.RECEIVED.clear()
        stop_result = {}

        # 独立 portal 线程发 stop——探测流挂在 client 的 portal 上。
        # 注意：不用 with 块（会重跑 lifespan、把共享 store 关掉），直接实例化
        def stopper():
            time.sleep(2.2)   # 让前 1-2 个 0.8s 慢 ping 完成
            c2 = TestClient(relay_app)
            stop_result["stop"] = c2.post(
                "/api/providers/nimslow/probe/stop", headers=hdr).json()

        t = threading.Thread(target=stopper, daemon=True)
        t.start()
        with client.stream("POST", "/api/providers/nimslow/probe",
                           headers=hdr, json={"stream": True}) as resp:
            lines = [x for x in resp.iter_lines() if x.strip()]
        t.join(timeout=15)

        stop = stop_result.get("stop")
        assert stop == {"stopped": True}, f"stop 端点: {stop_result}"
        parsed = [json.loads(x) for x in lines]
        final = parsed[-1]
        assert final["done"] is True and final["cancelled"] is True, final
        assert final["written"] is False and final["skipped"] > 0, \
            f"取消后不得写回清单且应记录未测数: {final}"
        pings = [x for x in fake_upstream.RECEIVED if x["body"].get("model") == "m-slow"]
        assert len(pings) < 8, f"取消后服务端仍打满 8 个 ping: {len(pings)}"
        gp = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
              if p["platform"] == "nimslow"]
        assert gp[0]["models"] == ["m-slow"] * 8, "取消不动模型清单"
    finally:
        client.delete("/api/providers/nimslow", headers=hdr)


# ---------------------------------------------------------------- R91 读超时 ≠ 连接失败：慢模型不触发整轮放弃
def test_r91_probe_slow_upstream_readtimeout_is_transient(client, hdr, upstream_port, monkeypatch):
    """gateway 把 httpx 异常分两类：连接层（拒绝/代理不可用/ConnectTimeout）→ 502 connfail；
    读/写超时（请求已发出、上游只是慢：NIM 冷启动、代理链路慢）→ 504「上游响应超时」。
    探测把 504 归 transient：模型保留、不计入「连续 3 个 connfail」放弃计数。
    旧逻辑把所有超时算 connfail，3 个慢模型就把整轮探测掐死（实测 8800 代理场景复现过）。"""
    import app.admin as A
    import httpx
    monkeypatch.setattr(A, "PROBE_PING_TIMEOUT", httpx.Timeout(1.0, connect=1.0))
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "nimslowup", "name": "NIM慢上游(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-slow3", "m-slow3b", "m-slow3c"]})
    assert r1.status_code == 200, r1.text
    try:
        rp = client.post("/api/providers/nimslowup/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        assert j["connect_fail"] is False, \
            f"上游慢（读超时）不得判「连不通上游」整轮放弃: {j}"
        assert j["key_error"] is False and j["cancelled"] is False
        assert j["skipped"] == 0, "3 个慢模型都应测完，不提前收工"
        assert j.get("connfails") == [], f"读超时不算连接级 connfail: {j.get('connfails')}"
        assert sorted(j.get("transient") or []) == ["m-slow3", "m-slow3b", "m-slow3c"], \
            f"慢模型应进 transient（保留不误删）: {j}"
        assert j["kept"] == ["m-slow3", "m-slow3b", "m-slow3c"] and j["written"] is False
        gp = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
              if p["platform"] == "nimslowup"]
        assert gp[0]["models"] == ["m-slow3", "m-slow3b", "m-slow3c"], "慢模型保留不删"
    finally:
        client.delete("/api/providers/nimslowup", headers=hdr)


# ---------------------------------------------------------------- v1.1.0 密钥加密存储（R100-R106）
def test_r100_key_crypto_at_rest(client, hdr):
    """新建 key 立即写加密双列：key_mac（MAC 索引）+ key_enc（AES-GCM 可逆）。"""
    from app.main import store
    r = client.post("/api/keys", headers=hdr, json={"label": "crypto-test"})
    assert r.status_code == 200, r.text
    j = r.json()
    plain = j["key"]
    with store._lock:
        row = store._conn.execute(
            "SELECT key_mac, key_enc FROM api_keys WHERE id = ?", (j["id"],)).fetchone()
    assert row["key_mac"] and len(row["key_mac"]) == 32, "key_mac 应为 32B HMAC 摘要"
    assert row["key_enc"], "key_enc 必须落盘（复制按钮靠它取回明文）"
    assert plain.encode("utf-8") not in row["key_enc"], "密文里不能含明文"
    # 可逆性：服务端解密 == 原明文
    assert store.reveal_api_key(j["id"]) == plain
    client.delete(f"/api/keys/{j['id']}", headers=hdr)


def test_r101_legacy_key_migrated_and_auth_via_mac(client, hdr):
    """历史 key（cipher 注入前创建）由 lifespan 的 migrate_keys 补双列；验签走 MAC 索引。"""
    from app.main import store
    admin_id = store.first_admin()["id"]
    with store._lock:
        n = store._conn.execute(
            "SELECT COUNT(*) FROM api_keys WHERE user_id = ? AND label = '测试' AND key_mac IS NOT NULL",
            (admin_id,)).fetchone()[0]
    assert n >= 1, "conftest 的测试 key（cipher 注入前创建）应已被 lifespan 迁移补 key_mac"
    # 该 key 现在能正常调下游（验签主路径命中 MAC 索引）
    r = client.get("/v1/models", headers=hdr)
    assert r.status_code == 200


def test_r102_unmigrated_row_falls_back_to_plaintext_lookup(client, hdr):
    """模拟一条没迁移的历史行（key_mac NULL）：明文兜底验签仍可用，服务不炸。"""
    from app.main import store
    admin_id = store.first_admin()["id"]
    with store._lock:
        # R200 双后端：id 取法后端无关（sqlite 用 lastrowid；PG 游标无 lastrowid → 按 label 回查）
        cur = store._conn.execute(
            "INSERT INTO api_keys (user_id, key, label, created_at) VALUES (?,?,?,?)",
            (admin_id, "sk-relay-unmigrated-test-key", "legacy-fallback", store._now()))
        legacy_id = store._conn.execute(
            "SELECT id FROM api_keys WHERE label = ?", ("legacy-fallback",)).fetchone()[0]
        store._conn.commit()
    try:
        r = client.get("/v1/models", headers={"authorization": "Bearer sk-relay-unmigrated-test-key"})
        assert r.status_code == 200, "未迁移历史 key 应走明文兜底验签"
    finally:
        with store._lock:
            store._conn.execute("DELETE FROM api_keys WHERE id = ?", (legacy_id,))
            store._conn.commit()


def test_r103_reveal_requires_owner_password_and_audits(client, hdr):
    """reveal 三件套：仅所有者 + 当前密码二次验证 + 审计留痕。"""
    from app.main import store
    import app.auth as A
    r = client.post("/api/keys", headers=hdr, json={"label": "reveal-test"})
    kid, plain = r.json()["id"], r.json()["key"]
    # 密码错 → 401，不留审计
    assert client.post(f"/api/keys/{kid}/reveal", headers=hdr,
                       json={"password": "definitely-wrong"}).status_code == 401
    assert store.count_key_reveals(kid) == 0
    # 密码对 → 200 + 明文 + 审计 +1
    ok = client.post(f"/api/keys/{kid}/reveal", headers=hdr, json={"password": "test-password"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["key"] == plain
    assert store.count_key_reveals(kid) == 1
    # 别人家的 key → 404（即便密码填对）
    other = store.create_user("r103-other@test.local", A.hash_password("other-pass-9"), role="user")
    okey = store.create_api_key(other["id"], "sk-relay-r103-other", "x")
    assert client.post(f"/api/keys/{okey['id']}/reveal", headers=hdr,
                       json={"password": "test-password"}).status_code == 404
    client.delete(f"/api/keys/{kid}", headers=hdr)


def test_r104_register_no_plaintext_key_in_response(client, hdr):
    """注册/登录响应不再回明文 key（偷会话 ≠ 偷 key）：pending 账号 api_key 恒为空。"""
    r = client.post("/api/auth/register", json={"email": "r104-new@test.local",
                                                "password": "r104-pass-12345"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["api_key"] == "", f"pending 账号不应带 key: {j}"
    assert "sk-relay" not in str(j["api_key"])


def test_r105_master_secret_resolution(monkeypatch, tmp_path):
    """主密钥 S 的解析规则：env > 文件 > 自动生成；已有加密 key 而 S 缺失 → 拒绝启动。"""
    import app.config as C
    import app.crypto as CR

    class _FakeStore:
        def __init__(self, n):
            self.n = n
        def has_encrypted_keys(self):
            return self.n > 0

    monkeypatch.delenv("RELAY_KEY_SECRET", raising=False)
    f = tmp_path / "master.key"
    monkeypatch.setattr(C, "MASTER_KEY_FILE", f)
    # ① 无加密 key 且无 S → 自动生成并落盘 0600
    sec = CR.resolve_master_secret(_FakeStore(0))
    assert f.exists() and f.read_bytes() == sec and len(sec) == 32
    # ② 已有加密 key 且 S 两处都缺 → 拒绝（宁可停服，不可换钥匙）
    f.unlink()
    import pytest as _pt
    with _pt.raises(RuntimeError):
        CR.resolve_master_secret(_FakeStore(5))
    # ③ 环境变量优先
    monkeypatch.setenv("RELAY_KEY_SECRET", "00112233445566778899aabbccddeeff")
    assert CR.resolve_master_secret(_FakeStore(5)) == bytes.fromhex("00112233445566778899aabbccddeeff")
    # ④ 密文 round-trip 且 MAC 确定性
    c = CR.KeyCipher(bytes.fromhex("00112233445566778899aabbccddeeff"))
    blob = c.seal("sk-relay-roundtrip-xyz")
    assert c.open(blob) == "sk-relay-roundtrip-xyz"
    assert c.mac("k") == c.mac("k") and c.mac("k") != c.mac("K")


def test_r106_migrate_keys_idempotent(client, hdr):
    """迁移幂等：lifespan 已跑过一轮，再调用应 0 行待迁移。"""
    from app.main import store
    assert store.migrate_keys() == 0

# ---------------------------------------------------------------- R107 key 归账号本人（管理员也拿不到）
def test_r107_admin_cannot_copy_tenant_key(client, hdr):
    """v1.1.0：建号不回明文 key；管理员 reveal 别人的 key 一律 404 且不写审计；本人可正常取回。"""
    from app.main import store

    # ① 管理员建号：响应里没有 api_key
    r = client.post("/api/users", headers=hdr, json={
        "email": "grace@test.local", "password": "grace-password"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "api_key" not in body, "管理员建号不能拿到租户的 key"
    assert body.get("key_issued") is True
    uid = body["user"]["id"]
    kid = store.list_api_keys(uid)[0]["id"]

    # ② 管理员拿自己的密码去 reveal 租户的 key → 404（不泄露、不写审计）
    r = client.post(f"/api/keys/{kid}/reveal", headers=hdr, json={"password": "test-password"})
    assert r.status_code == 404, r.text
    assert "key" not in r.json()
    assert store.count_key_reveals(kid) == 0

    # ③ 本人可以取回自己的 key（用自己那把 key 当 Bearer + 自己的密码）
    tenant_key = store.reveal_api_key(kid)
    rk = client.post(f"/api/keys/{kid}/reveal",
                     headers={"authorization": f"Bearer {tenant_key}"},
                     json={"password": "grace-password"})
    assert rk.status_code == 200, rk.text
    assert rk.json()["key"] == tenant_key
    assert store.count_key_reveals(kid) == 1

    # ④ 管理员的设置页只能看到自己的 key（租户的 key 不出现在列表里）
    s = client.get("/api/settings", headers=hdr).json()
    assert kid not in [k["id"] for k in s["api_keys"]]

    # ⑤ 取回自己的 key 也要密码：错密码 401
    mine = s["api_keys"][0]["id"]
    assert client.post(f"/api/keys/{mine}/reveal", headers=hdr,
                       json={"password": "not-my-password"}).status_code == 401
# ---------------------------------------------------------------- R108 管理员视角看租户 key 清单（只读、掩码）
def test_r108_settings_tenant_view_readonly(client, hdr):
    from app.main import store as _st
    r = client.post("/api/users", headers=hdr, json={
        "email": "henry@test.local", "password": "henry-password"})
    assert r.status_code == 200
    hid = r.json()["user"]["id"]
    hkey = _st.reveal_api_key(_st.list_api_keys(hid)[0]["id"])
    assert hkey.startswith("sk-relay-")

    # 管理员 ?tenant=hid → 该账号的 key 清单（掩码），viewing_user 指明在看谁
    s = client.get(f"/api/settings?tenant={hid}", headers=hdr).json()
    assert s["viewing_user"] and s["viewing_user"]["email"] == "henry@test.local"
    assert len(s["api_keys"]) == 1
    assert "…" in s["api_keys"][0]["key"] and s["api_keys"][0]["key"] != hkey, "只给掩码"

    # 不带 tenant / all / 不存在的 id → 看自己的
    assert client.get("/api/settings", headers=hdr).json()["viewing_user"] is None
    for q in ("all", "999999"):
        assert client.get(f"/api/settings?tenant={q}", headers=hdr).json()["viewing_user"] is None, q

    # 普通账号带 tenant 参数 → 后端强制只看自己
    login = client.post("/api/auth/login", json={"email": "henry@test.local", "password": "henry-password"})
    assert login.status_code == 200
    cc = {"relay_session": login.cookies.get("relay_session")}
    s4 = client.get("/api/settings?tenant=1", cookies=cc).json()
    assert s4["viewing_user"] is None and len(s4["api_keys"]) == 1

    # 视角不改变权限：管理员视角下 reveal 他人 key 仍 404（cookie 优先于 Bearer，先清掉 henry 的会话）
    client.cookies.clear()
    kid = _st.list_api_keys(hid)[0]["id"]
    assert client.post(f"/api/keys/{kid}/reveal", headers=hdr,
                       json={"password": "test-password"}).status_code == 404
# ---------------------------------------------------------------- R109 全新部署无 S 也能启动；租户上游 key 写入即加密落盘
def test_r109_fresh_deploy_and_tenant_key_encryption(client, hdr):
    """全新部署（无 master.key）直接启动；管理员写入的上游 key 磁盘上只有密文。"""
    import json as _json
    import secrets as _secrets
    from app.main import store
    from app import config as C

    u1 = int(store.first_admin()["id"])
    f = C.CONFIG_DIR / "tenants" / f"u{u1}" / "upstreams.json"
    assert f.exists(), "首管理员租户文件应已存在（legacy 认领或空配置）"

    # 拿一个假上游的 base_url（conftest 种子平台），造一个新平台
    plats = client.get("/api/providers", headers=hdr).json()["data"]
    base = next(p["base_url"] for p in plats if p["platform"] == "fake")
    k = "up-" + _secrets.token_urlsafe(24)
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "vt109", "name": "v109", "type": "openai",
        "base_url": base, "api_keys": [k], "models": ["vt109-m"]})
    assert r.status_code == 200, r.text

    # 磁盘无明文，只有密文
    txt = f.read_text(encoding="utf-8")
    assert k not in txt, "上游 key 明文不能落盘"
    row = next(x for x in _json.loads(txt) if x.get("platform") == "vt109")
    assert row["enc_keys"] and not row.get("api_keys") and row.get("api_key", "") == ""
    # 新建 key 的响应回掩码，不回明文
    assert k not in r.text

    # 内存里解开了：relay 直接 200
    rr = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "vt109/vt109-m", "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 4})
    assert rr.status_code == 200, rr.text

    # 全新部署的主密钥是自动生成的（0600）
    assert C.MASTER_KEY_FILE.exists()

    # 收尾：删掉测试平台，别污染其他用例
    assert client.delete("/api/providers/vt109", headers=hdr).status_code == 200
# ---------------------------------------------------------------- R110 加密文件跨重启/跨版本可直接启动
def test_r110_encrypted_tenant_file_survives_restart(client, hdr):
    """重启（或升到高版本）后，同一把 S 下 K_uid 解得开加密租户文件。"""
    import json as _json
    from app.main import store
    from app.registry import Registry
    from app.crypto import tenant_cipher
    from app import config as C

    u1 = int(store.first_admin()["id"])
    f = C.CONFIG_DIR / "tenants" / f"u{u1}" / "upstreams.json"
    rows = _json.loads(f.read_text(encoding="utf-8"))
    assert any(x.get("enc_keys") for x in rows if isinstance(x, dict)), "应先有加密行（R109/lifespan 迁移）"

    secret = C.MASTER_KEY_FILE.read_bytes()
    clients = C.CONFIG_DIR / "tenants" / "_clients.json"
    reg = Registry(f, clients, cipher=tenant_cipher(secret, u1))
    assert any(u.api_keys for u in reg.upstreams), "重启后密文文件应解得开"
    live_keys = {u.platform: len(u.api_keys) for u in reg.upstreams if u.api_keys}
    assert live_keys, live_keys

    # 换一个 uid 的域（K_9999）：同一份密文解不开 → 平台按无 key 降级、不崩
    other = Registry(f, clients, cipher=tenant_cipher(secret, 9999))
    for p, n in live_keys.items():
        up = other.find(p)
        assert up is not None and not up.api_keys, (p, n)
# ---------------------------------------------------------------- R111 老版明文租户文件自动迁移（幂等）
def test_r111_legacy_plaintext_tenant_file_migrated(client, hdr):
    """v1.1.0 时代的明文租户文件：迁移后磁盘无明文、幂等、重开 Registry 仍可用。"""
    import json as _json
    from app.main import store
    from app.registry import Registry
    from app.tenants import migrate_one_tenant_file
    from app.crypto import tenant_cipher
    from app import config as C

    u1 = int(store.first_admin()["id"])
    f = C.CONFIG_DIR / "tenants" / f"u{u1}" / "upstreams.json"
    rows = _json.loads(f.read_text(encoding="utf-8"))
    rows.append({"platform": "vt111", "name": "legacy plain", "type": "openai",
                 "base_url": "http://127.0.0.1:9", "api_key": "legacy-plain-up-key",
                 "models": ["x"]})
    f.write_text(_json.dumps(rows, ensure_ascii=False, indent=2), "utf-8")

    secret = C.MASTER_KEY_FILE.read_bytes()
    assert migrate_one_tenant_file(f, u1, secret) is True
    txt = f.read_text(encoding="utf-8")
    assert "legacy-plain-up-key" not in txt, "迁移后明文必须消失"
    before = f.read_bytes()
    assert migrate_one_tenant_file(f, u1, secret) is False, "迁移应幂等"
    assert f.read_bytes() == before

    reg = Registry(f, C.CONFIG_DIR / "tenants" / "_clients.json",
                   cipher=tenant_cipher(secret, u1))
    assert reg.find("vt111").api_keys == ["legacy-plain-up-key"], "迁移后 key 应能用"

    # 收尾：删掉 vt111 行（enc 行原样保留，直接写文件，走下一轮热重载）
    left = [x for x in _json.loads(f.read_text(encoding="utf-8"))
            if x.get("platform") != "vt111"]
    f.write_text(_json.dumps(left, ensure_ascii=False, indent=2), "utf-8")
# ---------------------------------------------------------------- R112 K_t 域分离：A 租户密文 B 租户解不开
def test_r112_kt_domain_separation(client):
    import pytest
    from cryptography.exceptions import InvalidTag
    from app.crypto import tenant_cipher
    from app import config as C

    secret = C.MASTER_KEY_FILE.read_bytes()
    c1, c2 = tenant_cipher(secret, 1), tenant_cipher(secret, 2)
    blob = c1.seal_str("some-upstream-key")
    assert c1.open_str(blob) == "some-upstream-key"
    with pytest.raises(InvalidTag):
        c2.open_str(blob)
    # 同 uid 派生确定（无状态）：重新算一遍还能解
    assert tenant_cipher(secret, 1).open_str(blob) == "some-upstream-key"
# ---------------------------------------------------------------- R113 密文被篡改：不崩，平台降级为无 key
def test_r113_tampered_ciphertext_degrades(client, hdr, tmp_path):
    import json as _json
    from app.main import store
    from app.registry import Registry
    from app.crypto import tenant_cipher
    from app import config as C

    u1 = int(store.first_admin()["id"])
    f = C.CONFIG_DIR / "tenants" / f"u{u1}" / "upstreams.json"
    rows = _json.loads(f.read_text(encoding="utf-8"))
    assert any(isinstance(x, dict) and x.get("enc_keys") for x in rows)
    # 复制一份到 tmp 再改坏（不碰活文件，避免 5s 热重载把活实例的平台弄丢 key）
    copy = tmp_path / "tampered.json"
    bad = _json.loads(_json.dumps(rows))
    b = next(r for r in bad if isinstance(r, dict) and r.get("enc_keys"))
    s0 = b["enc_keys"][0]
    b["enc_keys"][0] = ("A" if s0[0] != "A" else "B") + s0[1:]
    copy.write_text(_json.dumps(bad, ensure_ascii=False, indent=2), "utf-8")

    secret = C.MASTER_KEY_FILE.read_bytes()
    reg = Registry(copy, tmp_path / "c.json", cipher=tenant_cipher(secret, u1))
    up = reg.find(b["platform"])
    assert up is not None and not up.api_keys, "篡改的平台应降级为无 key（其他平台不受影响）"
    others = [u for u in reg.upstreams if u.platform != up.platform and u.api_keys]
    assert others, "同文件其他平台的 key 仍应解得开"
# ---------------------------------------------------------------- R114 缺 S + 有加密租户配置 → fail-fast
def test_r114_missing_master_secret_failfast(monkeypatch, tmp_path):
    import pytest
    import app.config as C
    import app.crypto as CR
    from app.tenants import has_encrypted_tenant_files

    assert has_encrypted_tenant_files(C.CONFIG_DIR / "tenants", C.UPSTREAMS_FILE), \
        "前面用例/迁移后应已有加密租户配置"
    monkeypatch.delenv("RELAY_KEY_SECRET", raising=False)
    monkeypatch.setattr(C, "MASTER_KEY_FILE", tmp_path / "nowhere-master.key")

    class _FakeStore:
        def has_encrypted_keys(self):
            return False

    with pytest.raises(RuntimeError):
        CR.resolve_master_secret(_FakeStore(), extra_encrypted=True)
    # 无加密材料时同样缺 S → 不炸（自动生成路径，全新部署保证）
    got = CR.resolve_master_secret(_FakeStore(), extra_encrypted=False)
    assert len(got) == 32 and (tmp_path / "nowhere-master.key").exists()
# ---------------------------------------------------------------- R115 聚合标记行与密文共存 + GET 仍回掩码
def test_r115_aggregates_and_mask_coexist(client, hdr):
    import json as _json
    from app.main import store
    from app import config as C

    r = client.post("/api/aggregates", headers=hdr, json={
        "name": "vt115", "entries": ["fake/fake-gpt"]})
    assert r.status_code == 200, r.text
    f = C.CONFIG_DIR / "tenants" / f"u{int(store.first_admin()['id'])}" / "upstreams.json"
    rows = _json.loads(f.read_text(encoding="utf-8"))
    assert any(x.get("_kind") == "aggregates" and x["aggregates"].get("vt115") for x in rows), \
        "聚合标记行应保留"
    enc = [x for x in rows if isinstance(x, dict) and x.get("enc_keys")]
    assert enc, "加密行应仍在"
    # GET /api/providers 的 key 是掩码（既不是明文也不是原始密文）
    d = client.get("/api/providers", headers=hdr).json()["data"]
    fake = next(p for p in d if p["platform"] == "fake")
    assert all("…" in k for k in fake["api_keys"]) and fake["api_keys"]
    client.delete("/api/aggregates/vt115", headers=hdr)
# ---------------------------------------------------------------- R116 汇总视图：按账号列出全部上游平台 + 聚合模型
def test_r116_all_mode_lists_every_tenant(client, hdr):
    # 建两个普通账号，各自登记一个平台 + 同名聚合（跨账号重名要都能列出来）
    ra = client.post("/api/users", headers=hdr, json={
        "email": "aggx-a@test.local", "password": "aggx-password", "role": "user"})
    assert ra.status_code == 200, ra.text
    uid_a = ra.json()["user"]["id"]
    rb = client.post("/api/users", headers=hdr, json={
        "email": "aggx-b@test.local", "password": "aggx-password", "role": "user"})
    assert rb.status_code == 200, rb.text
    uid_b = rb.json()["user"]["id"]

    ca = _session_cookie(client, "aggx-a@test.local", "aggx-password")
    cb = _session_cookie(client, "aggx-b@test.local", "aggx-password")
    for ck, uid, plat, model in ((ca, uid_a, "aggplat", "aggm1"),
                                 (cb, uid_b, "aggplat2", "aggm2")):
        r = client.post("/api/providers", cookies=ck, json={
            "platform": plat, "type": "openai", "base_url": "http://127.0.0.1:9/v1",
            "api_keys": ["sk-agg-test"], "models": [model]})
        assert r.status_code == 200, r.text
        r = client.post("/api/aggregates", cookies=ck, json={
            "name": "aggpool", "entries": [f"{plat}/{model}"]})
        assert r.status_code == 200, r.text

    # 汇总视图：两个账号的平台都在，且带账号归属
    d = client.get("/api/providers?tenant=all", headers=hdr).json()
    assert d["all"] is True
    tenants = {row["tenant"] for row in d["data"]}
    assert uid_a in tenants and uid_b in tenants, (tenants, "两个账号都应出现在汇总里")
    by = {(row["tenant"], row["platform"]) for row in d["data"]}
    assert (uid_a, "aggplat") in by and (uid_b, "aggplat2") in by
    assert not any(row["platform"] in ("aggplat", "aggplat2") and row["tenant"] not in (uid_a, uid_b)
                   for row in d["data"])
    labels = {row["tenant"]: row["tenant_label"] for row in d["data"]}
    assert labels[uid_a] == "aggx-a@test.local" and labels[uid_b] == "aggx-b@test.local"

    # 聚合模型：同名 aggpool 两个账号各一条，都带归属
    ag = client.get("/api/aggregates?tenant=all", headers=hdr).json()
    assert ag["all"] is True
    rows = {(row["tenant"], row["name"]) for row in ag["data"]}
    assert (uid_a, "aggpool") in rows and (uid_b, "aggpool") in rows

    # 概览/模型清单也按全量算
    ov = client.get("/api/overview?tenant=all", headers=hdr).json()
    assert ov["providers"] >= 2 and ov["models"] >= 2
    ids = client.get("/api/models?tenant=all", headers=hdr).json()
    assert "aggplat/aggm1" in ids["ids"] and "aggplat2/aggm2" in ids["ids"]
    # v1.2.2：多租户合并的三组分组（panel 分组渲染数据源）：去重 + 组内排序
    g = ids["groups"]
    assert g["full"] == sorted(g["full"]) and g["bare"] == sorted(g["bare"]) and g["aggs"] == sorted(g["aggs"])
    assert {"aggplat/aggm1", "aggplat2/aggm2"} <= set(g["full"]), g["full"]
    assert {"aggm1", "aggm2"} <= set(g["bare"]), g["bare"]
    assert g["aggs"].count("aggpool") == 1 and "aggpool" in g["aggs"], f"同名聚合应去重: {g['aggs']}"
    # 汇总视图按用户维度再分组：逐账号的三组（label=邮箱/显示名）
    tmap = {t["id"]: t for t in ids["tenants"]}
    assert uid_a in tmap and uid_b in tmap, f"两个账号都要有逐组数据: {list(tmap)}"
    assert "aggplat/aggm1" in tmap[uid_a]["groups"]["full"], tmap[uid_a]
    assert "aggplat2/aggm2" in tmap[uid_b]["groups"]["full"], tmap[uid_b]
    for t in ids["tenants"]:
        assert t["groups"]["full"] == sorted(t["groups"]["full"]), f"用户 {t['id']} 组内要排序"


# ---------------------------------------------------------------- R117 汇总视图是只读的：写/探测端点 400
def test_r117_all_mode_is_readonly(client, hdr):
    cases = [
        ("POST", "/api/providers?tenant=all",
         {"platform": "aggx3", "type": "openai", "base_url": "http://127.0.0.1:9/v1",
          "api_keys": ["sk-x"], "models": ["m"]}),
        ("POST", "/api/aggregates?tenant=all", {"name": "aggx3", "entries": ["aggx3/m"]}),
        ("DELETE", "/api/providers/aggplat?tenant=all", None),
        ("POST", "/api/providers/aggplat/test?tenant=all", None),
        ("POST", "/api/providers/aggplat/probe?tenant=all", None),
    ]
    for method, path, body in cases:
        if method == "DELETE":
            r = client.delete(path, headers=hdr)
        else:
            r = client.post(path, headers=hdr, json=body if body is not None else None)
        assert r.status_code == 400, (method, path, r.status_code, r.text)
        assert "只读" in r.json()["detail"], (method, path, r.text)
    # 同一批操作不带 tenant=all 时不受影响（管理员自己的配置仍可写）
    ok = client.post("/api/aggregates", headers=hdr,
                     json={"name": "aggxguard", "entries": ["fake/fake-gpt"]})
    assert ok.status_code == 200, ok.text
    client.delete("/api/aggregates/aggxguard", headers=hdr)


# ---------------------------------------------------------------- R118 老配置认领后不重复计数
def test_r118_legacy_no_double_count(client, hdr):
    d = client.get("/api/providers?tenant=all", headers=hdr).json()
    legacy_rows = [row for row in d["data"] if row["platform"] == "fake"]
    assert len(legacy_rows) == 1, (
        f"老配置的平台在汇总里应只出现一次，实际 {len(legacy_rows)} 次"
        + ("（被认领后不应再单列「遗留配置」）" if client.app.state.tenants.claimed else ""))
    t = client.app.state.tenants
    if not t.claimed:
        assert legacy_rows[0]["tenant"] == 0 and "遗留" in legacy_rows[0]["tenant_label"]
    else:
        assert legacy_rows[0]["tenant"] != 0, "认领后应挂在认领者账号名下"


# ---------------------------------------------------------------- R119 指定账号视图不变（含聚合模型跟随账号）
def test_r119_single_tenant_scoping(client, hdr):
    users = {u["email"]: u["id"] for u in client.app.state.store.list_users()}
    uid_a = users["aggx-a@test.local"]
    d = client.get(f"/api/providers?tenant={uid_a}", headers=hdr).json()
    plats = {row["platform"] for row in d["data"]}
    assert "aggplat" in plats and "aggplat2" not in plats and "fake" not in plats
    ag = client.get(f"/api/aggregates?tenant={uid_a}", headers=hdr).json()
    assert [row["name"] for row in ag["data"]] == ["aggpool"], "指定账号只回该账号的聚合"
# ---------------------------------------------------------------- R120 多选汇总：?tenant=a,b 只列勾选的账号
def test_r120_subset_merges_only_selected(client, hdr):
    def _mk(email):
        r = client.post("/api/users", headers=hdr, json={
            "email": email, "password": "agm-password", "role": "user"})
        assert r.status_code == 200, r.text
        return r.json()["user"]["id"]
    ua = _mk("agm-a@test.local")
    ub = _mk("agm-b@test.local")
    for email, plat, model in (("agm-a@test.local", "agmplat", "agmm1"),
                               ("agm-b@test.local", "agmplat2", "agmm2")):
        ck = _session_cookie(client, email, "agm-password")
        r = client.post("/api/providers", cookies=ck, json={
            "platform": plat, "type": "openai", "base_url": "http://127.0.0.1:9/v1",
            "api_keys": ["sk-agg-test"], "models": [model]})
        assert r.status_code == 200, r.text
        r = client.post("/api/aggregates", cookies=ck, json={
            "name": "agmpool", "entries": [f"{plat}/{model}"]})
        assert r.status_code == 200, r.text

    d = client.get(f"/api/providers?tenant={ua},{ub}", headers=hdr).json()
    assert d["all"] is True
    tenants = {row["tenant"] for row in d["data"]}
    assert tenants == {ua, ub}, f"只能出现勾选的账号，实际 {tenants}"
    assert not any(row["platform"] == "fake" for row in d["data"]), \
        "管理员自己的平台不应混进多选汇总"
    labels = {row["tenant"]: row["tenant_label"] for row in d["data"]}
    assert labels[ua] == "agm-a@test.local" and labels[ub] == "agm-b@test.local"

    ag = client.get(f"/api/aggregates?tenant={ua},{ub}", headers=hdr).json()
    rows = {(row["tenant"], row["name"]) for row in ag["data"]}
    assert (ua, "agmpool") in rows and (ub, "agmpool") in rows

    ov = client.get(f"/api/overview?tenant={ua},{ub}", headers=hdr).json()
    assert ov["providers"] == 2, f"两个账号各一个平台，应共 2 个，实际 {ov['providers']}"
    ids = client.get(f"/api/models?tenant={ua},{ub}", headers=hdr).json()["ids"]
    assert "agmplat/agmm1" in ids and "agmplat2/agmm2" in ids


# ---------------------------------------------------------------- R121 多选时报表也按勾选项过滤（user_id IN）
def test_r121_subset_filters_reports(client, hdr):
    from app.main import store

    def _mk(email):
        r = client.post("/api/users", headers=hdr, json={
            "email": email, "password": "agm-password", "role": "user"})
        assert r.status_code == 200, r.text
        return r.json()["user"]["id"]
    ux = _mk("agm-x@test.local")
    uy = _mk("agm-y@test.local")
    me = store.first_admin()["id"]
    me_email = next(u["email"] for u in store.list_users() if u["id"] == me)
    for uid, model in ((me, "rm-me"), (ux, "rm-x"), (uy, "rm-y")):
        store.record(platform="rplat", model=model, total_tokens=100, user_id=uid)

    rows = client.get(f"/api/stats/summary?group_by=account&tenant={ux},{uy}", headers=hdr).json()["data"]
    got = {row["k"] for row in rows}
    assert "agm-x@test.local" in got and "agm-y@test.local" in got, got
    assert me_email not in got, f"多选报表不应包含未勾选的管理员数据：{got}"

    rows1 = client.get(f"/api/stats/summary?group_by=account&tenant={uy}", headers=hdr).json()["data"]
    assert {row["k"] for row in rows1} == {"agm-y@test.local"}, "单选报表只看该账号"

    ov = client.get(f"/api/overview?tenant={ux},{uy}", headers=hdr).json()
    assert ov["records"] == 2, f"记录数应只算勾选的两个账号，实际 {ov['records']}"
    fac = client.get(f"/api/stats/logs/facets?tenant={ux},{uy}", headers=hdr).json()
    assert fac["total"] == 2
    assert {a["id"] for a in fac["accounts"]} == {ux, uy}


# ---------------------------------------------------------------- R122 多选只读 / 单选可写
def test_r122_subset_readonly_single_writable(client, hdr):
    def _mk(email):
        r = client.post("/api/users", headers=hdr, json={
            "email": email, "password": "agm-password", "role": "user"})
        assert r.status_code == 200, r.text
        return r.json()["user"]["id"]
    uw = _mk("agm-w@test.local")
    uz = _mk("agm-z@test.local")
    # 多选 → 写端点 400 只读
    r = client.post(f"/api/providers?tenant={uw},{uz}", headers=hdr, json={
        "platform": "agm-multi", "type": "openai", "base_url": "http://127.0.0.1:9/v1",
        "api_keys": ["sk-x"], "models": ["m"]})
    assert r.status_code == 400 and "只读" in r.json()["detail"], r.text
    r = client.post(f"/api/aggregates?tenant={uw},{uz}", headers=hdr,
                    json={"name": "agm-multi", "entries": ["agm-multi/m"]})
    assert r.status_code == 400, r.text
    # 单选仍是全功能管理视图
    ok = client.post(f"/api/providers?tenant={uw}", headers=hdr, json={
        "platform": "agm-single", "type": "openai", "base_url": "http://127.0.0.1:9/v1",
        "api_keys": ["sk-x"], "models": ["m"]})
    assert ok.status_code == 200, ok.text
    assert client.delete(f"/api/providers/agm-single?tenant={uw}", headers=hdr).status_code == 200
    d = client.get(f"/api/providers?tenant={uw}", headers=hdr).json()
    assert "agm-single" not in {row["platform"] for row in d["data"]}


# ---------------------------------------------------------------- R123 anthropic 协议 /v1 去重（双 v1 → 404 修复）
def test_r123_urlfor_v1_dedup():
    from app.registry import Upstream
    # base 带 /v1（Agnes 风格 hub，同时提供 Messages）：anthropic 路径去掉前导 /v1，不再双 v1
    a1 = Upstream(platform="a1", base_url="https://x.example/v1", type="anthropic")
    assert a1.url_for("messages") == "https://x.example/v1/messages"
    assert a1.url_for("models") == "https://x.example/v1/models"
    assert a1.url_for("count_tokens") == "https://x.example/v1/messages/count_tokens"
    # openai 协议不受影响（默认路径本就不带 /v1）
    o1 = Upstream(platform="o1", base_url="https://x.example/v1", type="openai")
    assert o1.url_for("chat") == "https://x.example/v1/chat/completions"
    assert o1.url_for("models") == "https://x.example/v1/models"
    # 官方 Anthropic（base 不带 /v1）：保留带 /v1 的默认路径
    a2 = Upstream(platform="a2", base_url="https://api.anthropic.com", type="anthropic")
    assert a2.url_for("messages") == "https://api.anthropic.com/v1/messages"
    assert a2.url_for("models") == "https://api.anthropic.com/v1/models"
    # extra 路径覆盖仍然优先，且参与去重
    a3 = Upstream(platform="a3", base_url="https://x.example/v1", type="anthropic",
                  extra={"messages_path": "/v1/messages"})
    assert a3.url_for("messages") == "https://x.example/v1/messages"


# ---------------------------------------------------------------- R124 key↔模型/聚合绑定（v1.2.0 门禁 + 审计 + 列表过滤）
def test_r124_key_model_binding(client, hdr):
    """带绑定的 key：绑定的模型/聚合名 200；未绑定的模型 403 且写请求日志（dkey_id 归属）；
    /v1/models 只列绑定名；不绑定的 key（存量）不限制；count_tokens 同样走门禁。"""
    store = client.app.state.store
    r = client.post("/api/aggregates", headers=hdr,
                    json={"name": "r124agg", "entries": ["fake/fake-gpt", "fake/fake-gpt-2"]})
    assert r.status_code == 200, r.text
    kid = None
    try:
        cr = client.post("/api/keys", headers=hdr,
                         json={"label": "r124bound", "models": ["fake/fake-gpt", "r124agg"]})
        assert cr.status_code == 200, cr.text
        kid = cr.json()["id"]; rk = cr.json()["key"]
        bh = {"authorization": f"Bearer {rk}"}

        ok1 = client.post("/v1/chat/completions", headers=bh, json={"model": "fake/fake-gpt", "messages": []})
        assert ok1.status_code == 200, ok1.text
        ok2 = client.post("/v1/chat/completions", headers=bh, json={"model": "r124agg", "messages": []})
        assert ok2.status_code == 200, ok2.text

        rr = client.post("/v1/chat/completions", headers=bh, json={"model": "fake/fake-gpt-2", "messages": []})
        assert rr.status_code == 403 and "未绑定" in rr.text, rr.text
        rows = store.recent(5)
        hit = [x for x in rows if x.get("dkey_id") == kid and x.get("status") == "error"]
        assert hit and "未绑定" in (hit[0].get("error") or ""), \
            f"403 拦截要写进请求日志（dkey_id 归属）: {rows}"

        ml = client.get("/v1/models", headers=bh).json()
        ids = {i["id"] for i in ml["data"]}
        assert "fake/fake-gpt" in ids and "r124agg" in ids, f"绑定名必须在列: {ids}"
        assert "fake/fake-gpt-2" not in ids and "fakeclaude/fake-claude" not in ids, \
            f"未绑定名不该列出: {ids}"

        u2 = client.post("/v1/chat/completions", headers=hdr, json={"model": "fake/fake-gpt-2", "messages": []})
        assert u2.status_code == 200, "不绑定的 key 不受限制（向后兼容）"

        ct = client.post("/v1/messages/count_tokens", headers=bh, json={"model": "fake/fake-gpt-2", "messages": []})
        assert ct.status_code == 403, f"count_tokens 同样走门禁: {ct.text}"
    finally:
        client.delete("/api/aggregates/r124agg", headers=hdr)
        if kid is not None:
            store.revoke_api_key(me_id(client), kid)


def me_id(client):
    return [u for u in client.app.state.store.list_users() if u.get("role") == "admin"][0]["id"]


# ---------------------------------------------------------------- R125 绑定形式匹配 + PATCH 三态
def test_r125_key_model_binding_forms_and_patch(client, hdr):
    """形式匹配：绑裸名 ≠ 允许全名；别名可绑可直调；PATCH 三态（省略=不动 / []=清空 / list=覆盖）。
    别名自包含（自建 r125-alias，不依赖 fake 平台既有 model_map——其他测试会覆盖它）。"""
    p = client.get("/api/providers", headers=hdr).json()["data"]
    fake = next(x for x in p if x["platform"] == "fake")
    orig_map = dict(fake.get("model_map") or {})
    base = {"platform": "fake", "name": fake["name"], "type": fake["type"],
            "base_url": fake["base_url"], "api_keys": fake["api_keys"],
            "models": fake["models"], "enabled": True, "timeout_s": fake.get("timeout_s", 300)}
    assert client.post("/api/providers", headers=hdr,
                       json={**base, "model_map": {**orig_map, "r125-alias": "fake-gpt"}}).status_code == 200
    r = client.post("/api/keys", headers=hdr,
                    json={"label": "r125", "models": ["fake-gpt", "r125-alias"]})
    assert r.status_code == 200, r.text
    kid = r.json()["id"]
    bh = {"authorization": f"Bearer {r.json()['key']}"}
    try:
        ok1 = client.post("/v1/chat/completions", headers=bh, json={"model": "fake-gpt", "messages": []})
        assert ok1.status_code == 200, ok1.text
        ok2 = client.post("/v1/chat/completions", headers=bh, json={"model": "r125-alias", "messages": []})
        assert ok2.status_code == 200, f"别名直呼应可用: {ok2.text}"

        rr = client.post("/v1/chat/completions", headers=bh, json={"model": "fake/fake-gpt", "messages": []})
        assert rr.status_code == 403, "绑裸名 ≠ 允许全名（形式也是绑定的一部分）"

        # 省略 models = 不动
        p1 = client.patch(f"/api/keys/{kid}", headers=hdr, json={"label": "r125-2"})
        assert p1.status_code == 200 and p1.json()["models"] == ["fake-gpt", "r125-alias"], p1.text
        assert client.post("/v1/chat/completions", headers=bh,
                           json={"model": "fake-gpt", "messages": []}).status_code == 200

        # [] = 清空 → 不限制
        p2 = client.patch(f"/api/keys/{kid}", headers=hdr, json={"models": []})
        assert p2.status_code == 200 and p2.json()["models"] is None, p2.text
        free = client.post("/v1/chat/completions", headers=bh, json={"model": "fake/fake-gpt-2", "messages": []})
        assert free.status_code == 200, "清空绑定后不限制"

        # list = 覆盖
        p3 = client.patch(f"/api/keys/{kid}", headers=hdr, json={"models": ["fake/fake-gpt-2"]})
        assert p3.status_code == 200 and p3.json()["models"] == ["fake/fake-gpt-2"], p3.text
        locked = client.post("/v1/chat/completions", headers=bh, json={"model": "fake/fake-gpt", "messages": []})
        assert locked.status_code == 403, "覆盖后旧绑定失效"
    finally:
        client.patch(f"/api/keys/{kid}", headers=hdr, json={"models": []})
        client.post("/api/providers", headers=hdr, json={**base, "model_map": orig_map})


# ---------------------------------------------------------------- R126 管理 API 校验 + 设置页字段
def test_r126_key_model_binding_admin_api(client, hdr):
    """POST 校验（无效名 400 并列出）；GET /api/settings 与 /api/keys 的 key 行带 models/models_missing，
    /api/settings 带 model_name_options/aggregate_names（R73 式多端点字段回归锁）。"""
    r = client.post("/api/keys", headers=hdr, json={"label": "r126bad", "models": ["no-such-model"]})
    assert r.status_code == 400 and "no-such-model" in r.text, r.text
    r2 = client.post("/api/keys", headers=hdr, json={"label": "r126ok", "models": ["fake/fake-gpt"]})
    assert r2.status_code == 200 and r2.json()["models"] == ["fake/fake-gpt"], r2.text
    kid = r2.json()["id"]

    st = client.get("/api/settings", headers=hdr).json()
    assert "model_name_options" in st and "bare_model_names" in st and "aggregate_names" in st, \
        "/api/settings 要带三组模型名选项（v1.2.2）"
    assert "fake/fake-gpt" in st["model_name_options"], st["model_name_options"]
    assert "fake-gpt" not in st["model_name_options"], "全名组只含 platform/ 前缀行"
    assert "fake-gpt" in st["bare_model_names"], "裸名组恢复裸模型名（v1.2.2 下半场）"
    row = next(k for k in st["api_keys"] if k["id"] == kid)
    assert row["models"] == ["fake/fake-gpt"] and row["models_missing"] == [], row
    assert all("models" in k and "models_missing" in k for k in st["api_keys"]), "每行都要有绑定字段"

    ks = client.get("/api/keys", headers=hdr).json()["data"]
    krow = next(k for k in ks if k["id"] == kid)
    assert krow["models"] == ["fake/fake-gpt"] and krow["models_missing"] == []
    client.delete(f"/api/keys/{kid}", headers=hdr)


# ---------------------------------------------------------------- R127 悬空绑定 + 老库迁移
def test_r127_key_model_binding_dangling_and_migration(client, hdr, upstream_port):
    """绑定的模型被删后：调该名走自然 404（门禁放行、resolve 兜底），key 行 models_missing 警告；
    老库（api_keys 无 model_bindings 列）Store 打开自动迁移，旧 key 不限制。"""
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r127plat", "name": "R127(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["sk-x"], "models": ["r127m"]})
    assert p.status_code == 200, p.text
    cr = client.post("/api/keys", headers=hdr, json={"label": "r127", "models": ["r127plat/r127m"]})
    assert cr.status_code == 200, cr.text
    bh = {"authorization": f"Bearer {cr.json()['key']}"}
    try:
        ok = client.post("/v1/chat/completions", headers=bh, json={"model": "r127plat/r127m", "messages": []})
        assert ok.status_code == 200, ok.text

        assert client.delete("/api/providers/r127plat", headers=hdr).status_code == 200
        rr = client.post("/v1/chat/completions", headers=bh, json={"model": "r127plat/r127m", "messages": []})
        assert rr.status_code == 404, f"悬空绑定走模型不存在的 404（不是 403）: {rr.text}"

        st = client.get("/api/settings", headers=hdr).json()
        row = next(k for k in st["api_keys"] if k["id"] == cr.json()["id"])
        assert "r127plat/r127m" in row["models_missing"], f"悬空绑定要显示警告: {row}"
    finally:
        client.delete(f"/api/keys/{cr.json()['id']}", headers=hdr)

    # 老库迁移：api_keys 无 model_bindings 列 → Store 打开自动补列
    import sqlite3
    import tempfile
    from pathlib import Path
    from app.storage import Store
    tmp = Path(tempfile.mkdtemp())
    db = tmp / "old-r127.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE api_keys (id INTEGER PRIMARY KEY, user_id INTEGER, key TEXT, "
              "label TEXT, created_at TEXT, last_used TEXT, revoked INTEGER DEFAULT 0)")
    c.execute("INSERT INTO api_keys (user_id, key, label, created_at) VALUES (1, 'sk-old-r127', '旧key', '2026-11-01T00:00:00')")
    c.commit()
    c.close()
    s2 = Store(db)
    s2.create_user("r127old@x.local", "ph", role="user")
    old = s2.get_api_key(1)
    assert old["models"] is None, "老库迁移后旧 key 默认不限制"
    got_old = s2.user_for_api_key("sk-old-r127")
    assert got_old and got_old["_key_models"] is None, "旧 key 鉴权附带 _key_models=None"
    assert s2.update_key_models(1, 1, ["fake-gpt"])
    assert s2.get_api_key(1)["models"] == ["fake-gpt"]
    new = s2.create_api_key(1, "sk-new-r127", "new", None, ["fake-gpt", "fake/fake-gpt-2"])
    assert new["models"] == ["fake-gpt", "fake/fake-gpt-2"]
    got_new = s2.user_for_api_key("sk-new-r127")
    assert got_new and got_new["_key_models"] == ["fake-gpt", "fake/fake-gpt-2"]
    s2.close()


# ---------------------------------------------------------------- R128 绑定弹窗选项：三组分组 + 组内排序（v1.2.2）
def test_r128_binding_options_groups_sorted(client, hdr, upstream_port):
    """模型绑定选项（/api/settings）三组数据源（v1.2.2 下半场改型）：
    model_name_options=平台全名（platform/model，每模型/别名一行）、bare_model_names=裸模型名、
    aggregate_names=聚合模型，组内按首字母排序，组间不串味（全名组不含裸行）。
    背景：用户先报「配 48 个模型清单显示 93 项」（裸名/全名混排被误读），后要求恢复裸名组
    并加排序方便挑选。不回归 /v1/models（两种形式仍都列，客户端可发现裸名路由）；
    门禁语义不变：全名与裸名都是合法绑定入参。"""
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r128plat", "name": "R128(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["sk-x"],
        "models": ["r128a", "r128b"], "model_map": {"r128alias": "r128a"}})
    assert p.status_code == 200, p.text
    keys = []
    try:
        # 全名与裸名都仍是合法的绑定入参（门禁精确匹配语义不变）
        r_full = client.post("/api/keys", headers=hdr, json={"label": "r128full", "models": ["r128plat/r128a"]})
        assert r_full.status_code == 200, r_full.text
        r_bare = client.post("/api/keys", headers=hdr, json={"label": "r128bare", "models": ["r128a"]})
        assert r_bare.status_code == 200, f"裸名入参必须仍合法: {r_bare.text}"
        r_open = client.post("/api/keys", headers=hdr, json={"label": "r128open"})   # 无绑定 key：/v1/models 全量目录
        assert r_open.status_code == 200, r_open.text
        keys = [r_full.json()["id"], r_bare.json()["id"], r_open.json()["id"]]

        st = client.get("/api/settings", headers=hdr).json()
        full, bare, aggs = st["model_name_options"], st["bare_model_names"], st["aggregate_names"]
        # 全名组：每个模型/别名一行 platform/model
        for expect in ("r128plat/r128a", "r128plat/r128b", "r128plat/r128alias"):
            assert expect in full, f"{expect} 要在全名组: {full}"
        assert not any(o in ("r128a", "r128b") for o in full), \
            f"全名组不得含裸行（两组串味）: {[o for o in full if o in ('r128a', 'r128b')]}"
        # 裸名组：恢复裸模型名（用户下半场要求）
        assert "r128a" in bare and "r128b" in bare, f"裸名组要含裸模型名: {bare}"
        # 组内按首字母（字典序）排序
        assert full == sorted(full), f"全名组未排序: {full}"
        assert bare == sorted(bare), f"裸名组未排序: {bare}"
        assert aggs == sorted(aggs), f"聚合组未排序: {aggs}"

        # /v1/models 保持旧行为（全量目录视角：无绑定 key）：全名与裸名都列
        m = client.get("/v1/models", headers={"authorization": f"Bearer {r_open.json()['key']}"})
        ids = {x["id"] for x in m.json()["data"]}
        assert {"r128plat/r128a", "r128a"} <= ids, f"/v1/models 两种形式都要有: {ids}"

        # /api/models 三组分组字段（v1.2.2 panel 分组渲染数据源）：组内排序，三组并集 = 全量 ids
        md = client.get("/api/models", headers=hdr).json()
        g = md["groups"]
        assert g["full"] == sorted(g["full"]) and g["bare"] == sorted(g["bare"]) and g["aggs"] == sorted(g["aggs"])
        assert "r128plat/r128a" in g["full"] and "r128a" in g["bare"]
        assert set(g["full"]) | set(g["bare"]) | set(g["aggs"]) == set(md["ids"]), "三组并集应等于全量 ids"
    finally:
        for kid in keys:
            client.delete(f"/api/keys/{kid}", headers=hdr)
        client.delete("/api/providers/r128plat", headers=hdr)

# ---------------------------------------------------------------- R129 请求日志「下游 Key」列可筛选（v1.2.3）
def test_r129_dkey_log_filter(client, hdr, upstream_port):
    """请求日志页「下游 Key」列像其他列一样带筛选箭头（v1.2.3）：
    后端 /api/stats/records 接受 dkey=<key id 逗号列表>（0 = 未记录/NULL），
    /api/stats/logs/facets 返回 dkeys 选项（{id, label}，标签解析与日志行一致：
    名称 /（无名称）/（key 已删除）/（未记录））。列表与 total 走同一筛选条件。"""
    r1 = client.post("/api/keys", headers=hdr, json={"label": "r129-key-A"}).json()
    r2 = client.post("/api/keys", headers=hdr, json={"label": "r129-key-B"}).json()
    assert r1.get("id") and r2.get("id"), (r1, r2)
    try:
        for k in (r1["key"], r2["key"]):
            rr = client.post("/v1/chat/completions",
                             headers={"authorization": f"Bearer {k}"},
                             json={"model": "fake/fake-gpt",
                                   "messages": [{"role": "user", "content": "hi"}]})
            assert rr.status_code == 200, rr.text
        # facets 带 dkeys 选项（含本次两把 key 的标签）
        fc = client.get("/api/stats/logs/facets", headers=hdr).json()
        assert "dkeys" in fc, f"facets 缺 dkeys: {list(fc.keys())}"
        by_label = {x["label"]: x["id"] for x in fc["dkeys"]}
        assert "r129-key-A" in by_label and "r129-key-B" in by_label, by_label
        # 按单把 key 筛：所有行都是它的标签，total 一致
        recs = client.get(f"/api/stats/records?limit=50&dkey={by_label['r129-key-A']}",
                          headers=hdr).json()
        assert recs["total"] == 1, f"只应有 1 条 A 的请求: {recs['total']}"
        assert all(x["dkey_label"] == "r129-key-A" for x in recs["data"])
        # 多选两把：并集
        recs2 = client.get(
            f"/api/stats/records?limit=50&dkey={by_label['r129-key-A']},{by_label['r129-key-B']}",
            headers=hdr).json()
        assert recs2["total"] == 2, recs2["total"]
        assert {x["dkey_label"] for x in recs2["data"]} == {"r129-key-A", "r129-key-B"}
        # 0 = 未记录（NULL dkey_id）：行标签恒为空串
        recs0 = client.get("/api/stats/records?limit=10&dkey=0", headers=hdr).json()
        assert all(x["dkey_label"] == "" for x in recs0["data"]), \
            "dkey=0 只能命中未记录（dkey_id 为 NULL）的行"
        # 与现有筛选可叠加（平台 + 下游 key）
        recs3 = client.get(
            f"/api/stats/records?limit=50&platform=fake&dkey={by_label['r129-key-B']}",
            headers=hdr).json()
        assert recs3["total"] == 1
        assert all(x["dkey_label"] == "r129-key-B" for x in recs3["data"])
    finally:
        client.delete(f"/api/keys/{r1['id']}", headers=hdr)
        client.delete(f"/api/keys/{r2['id']}", headers=hdr)


# ---------------------------------------------------------------- R130 设置页「全部账号（汇总）」列出全部用户的下游 key（v1.2.3）
def test_r130_settings_aggregate_keys(client, hdr):
    """管理员选「全部账号（汇总）」(?tenant=all) 或多选时，/api/settings 的「我的 API Key」
    panel 列出全部用户的下游 key（bug 修复：此前只显示管理员自己的 key）：
    行带 owner_email/self，key 打掩码（明文不泄露），别人的行前端只读；
    单账号视角 (?tenant=<id>) 与缺省（只看我的数据）行为不变。"""
    from app import auth as auth_mod
    from app.main import store
    dave = store.create_user("dave130@test.local", auth_mod.hash_password("dave-pw"))
    dk = store.create_api_key(dave["id"], auth_mod.new_api_key(), label="dave-key")
    erin = store.create_user("erin130@test.local", auth_mod.hash_password("erin-pw"))
    try:
        # all：跨账号罗列
        st = client.get("/api/settings?tenant=all", headers=hdr).json()
        assert st["keys_scope"] == "all"
        labels = {k["label"] for k in st["api_keys"]}
        assert "dave-key" in labels and "测试" in labels, \
            f"汇总视角要同时列出管理员与他人的 key: {labels}"
        mine = [k for k in st["api_keys"] if k["self"]]
        others = [k for k in st["api_keys"] if not k["self"]]
        assert mine and others, "应同时包含自己与他人的行"
        drow = [k for k in st["api_keys"] if k["label"] == "dave-key"][0]
        assert drow["owner_email"] == "dave130@test.local" and not drow["self"]
        # 掩码：明文 key 不得出现在响应里
        blob = str(st["api_keys"])
        assert dk["key"] not in blob, "汇总视角泄露了明文 key"
        assert all("…" in k["key"] for k in st["api_keys"]), "key 必须是掩码形式"
        # 多选：只列勾选账号的 key
        st2 = client.get(f"/api/settings?tenant={dave['id']},{erin['id']}", headers=hdr).json()
        assert st2["keys_scope"] == "all"
        assert {k.get("owner_email") for k in st2["api_keys"]} == {"dave130@test.local"}, \
            f"只应列 dave（erin 还没建 key）: {st2['api_keys']}"
        # 单账号视角：不变（ro，只看该账号）
        st3 = client.get(f"/api/settings?tenant={dave['id']}", headers=hdr).json()
        assert st3["keys_scope"] == "self" and st3["viewing_user"]["email"] == "dave130@test.local"
        assert all("owner_email" not in k for k in st3["api_keys"])
        # 缺省（只看我的数据）：不变
        st4 = client.get("/api/settings", headers=hdr).json()
        assert st4["keys_scope"] == "self" and st4["viewing_user"] is None
        assert all(k["label"] != "dave-key" for k in st4["api_keys"]), "自己视角不得看到他人 key"
    finally:
        store.delete_user_full(dave["id"])
        store.delete_user_full(erin["id"])


# ---------------------------------------------------------------- R131 探测生成类模型判「gen」保留（v2.0.0）
def test_r131_probe_gen_models_kept(client, hdr, upstream_port):
    """图像/视频/音频类模型在 chat 端点 4xx + 专用端点提示：探测判 gen 保留（不写回删掉），
    真 404 仍移除；无 removed 的平台不写回、模型清单原样。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r131mix", "name": "R131 mix(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-ok-plain", "m-genimg", "m-genvid", "m-x404"]})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "r131gen", "name": "R131 gen-only(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-ok-plain", "m-genimg", "m-400sse"]})
    assert r2.status_code == 200, r2.text
    try:
        # 混合平台：2 个 gen 保留 + 1 个 x404 移除 → 写回时去掉 x404、保留 gen
        rp = client.post("/api/providers/r131mix/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        assert sorted(x["model"] for x in j["gen"]) == ["m-genimg", "m-genvid"], j
        assert [x["model"] for x in j["removed"]] == ["m-x404"], j
        assert sorted(x for x in j["kept"]) == ["m-genimg", "m-genvid", "m-ok-plain"], j
        assert j["written"] is True, "有 removed 应写回模型清单"
        assert any("/v1/images" in x["reason"] for x in j["gen"]), j
        models_now = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
                      if p["platform"] == "r131mix"][0]["models"]
        assert models_now == ["m-ok-plain", "m-genimg", "m-genvid"], \
            f"生成类模型必须保留在清单里: {models_now}"
        # 仅 gen 平台：没有 removed → 不写回，清单原样
        rp2 = client.post("/api/providers/r131gen/probe", headers=hdr, json={})
        j2 = rp2.json()
        assert sorted(x["model"] for x in j2["gen"]) == ["m-400sse", "m-genimg"], j2
        assert not j2["removed"] and j2["written"] is False, j2
        models2 = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
                   if p["platform"] == "r131gen"][0]["models"]
        assert models2 == ["m-ok-plain", "m-genimg", "m-400sse"], \
            f"无 removed 时清单必须原样: {models2}"
    finally:
        client.delete("/api/providers/r131mix", headers=hdr)
        client.delete("/api/providers/r131gen", headers=hdr)


# ---------------------------------------------------------------- R132 /v1/images/generations 透传（v2.0.0）
def test_r132_images_generations_passthrough(client, hdr, upstream_port):
    """POST /v1/images/generations → 上游 /v1/images/generations 透传：2xx 产物 URL 抓进日志
    output_info（images=N）；上游 400 记 error 行并透传错误；未知模型 404；
    anthropic 上游 400 unsupported；下游 key 绑定门禁对生成类端点同样生效。"""
    import json as _json
    from tests import fake_upstream
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r132img", "name": "R132 images(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["img-model", "m-genbad"]})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    kid = None
    try:
        store = client.app.state.store
        # 正常透传：n=2 → 2 个 URL，日志 output_info 记产物
        ri = client.post("/v1/images/generations", headers=bh,
                         json={"model": "img-model", "prompt": "a cat", "n": 2})
        assert ri.status_code == 200, ri.text
        data = ri.json()["data"]
        assert [d["url"] for d in data] == ["https://fake.example/gen-img-model-0.png",
                                            "https://fake.example/gen-img-model-1.png"], data
        rows = [x for x in store.recent(5)
                if x.get("model") == "img-model" and x.get("status") == "ok"]
        assert rows, "图像透传应落请求日志"
        row = rows[0]
        oi = _json.loads(row["output_info"])
        assert oi["images"] == 2 and len(oi["urls"]) == 2, row
        assert row["total_tokens"] == 0 and row["estimated"], \
            "生成类请求 0 token 且标 estimated"
        # 上游 400 → 透传错误（400）+ 日志记 error 行（含上游原文）
        fake_upstream.RECEIVED.clear()
        rb = client.post("/v1/images/generations", headers=bh, json={"model": "m-genbad"})
        assert rb.status_code == 400, rb.text
        erow = [x for x in store.recent(5)
                if x.get("model") == "m-genbad" and x.get("status") == "error"]
        assert erow and "not enabled" in erow[0]["error"], erow
        # 未知模型 → 404
        ru = client.post("/v1/images/generations", headers=bh, json={"model": "no-such-model"})
        assert ru.status_code == 404, ru.text
        # anthropic 上游 → 400 unsupported
        ra = client.post("/v1/images/generations", headers=bh,
                         json={"model": "fakeclaude/fake-claude"})
        assert ra.status_code == 400 and "只支持 OpenAI 兼容" in ra.text, ra.text
        # 绑定门禁：只绑 img-model 的 key 调 m-genbad → 403，绑定的 img-model 放行
        cr = client.post("/api/keys", headers=hdr,
                         json={"label": "r132bound", "models": ["r132img/img-model"]})
        assert cr.status_code == 200, cr.text
        kid = cr.json()["id"]
        bkey = {"authorization": f"Bearer {cr.json()['key']}"}
        rg = client.post("/v1/images/generations", headers=bkey, json={"model": "m-genbad"})
        assert rg.status_code == 403, rg.text
        ro = client.post("/v1/images/generations", headers=bkey,
                         json={"model": "r132img/img-model"})
        assert ro.status_code == 200, ro.text
        # 转发到上游的 model 字段 = 客户端模型名（无别名时同名透传）；
        # 取最后一条（绑定 key 成功调用的 r132img/img-model → 上游名 img-model）
        sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/images/generations"]
        assert sent and sent[-1]["body"]["model"] == "img-model", sent[-1]
    finally:
        if kid is not None:
            client.app.state.store.revoke_api_key(me_id(client), kid)
        client.delete("/api/providers/r132img", headers=hdr)


# ---------------------------------------------------------------- R133 /v1/videos + /v1/audio/speech 透传（v2.0.0）
def test_r133_videos_and_speech_passthrough(client, hdr, upstream_port):
    """videos：任务型 JSON 原样透传，任务 id 抓进 output_info；
    audio/speech：二进制原样透传（content-type + 字节），字节数抓进 output_info。"""
    import json as _json
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r133av", "name": "R133 av(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid-model", "tts-model"]})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        store = client.app.state.store
        # videos：任务型 JSON
        rv = client.post("/v1/videos", headers=bh, json={"model": "vid-model", "prompt": "a dog"})
        assert rv.status_code == 200, rv.text
        jv = rv.json()
        assert jv["id"] == "vid-vid-model" and jv["status"] == "queued", jv
        vrow = [x for x in store.recent(3)
                if x.get("model") == "vid-model" and x.get("status") == "ok"][0]
        assert "vid-vid-model" in vrow["output_info"], vrow
        # audio speech：二进制透传
        speech = b"ID3\x04fake-mp3-audio"
        rs = client.post("/v1/audio/speech", headers=bh,
                         json={"model": "tts-model", "input": "hi"})
        assert rs.status_code == 200, rs.text
        assert rs.content == speech, "二进制必须原样透传"
        assert "audio/mpeg" in (rs.headers.get("content-type") or "")
        srow = [x for x in store.recent(3)
                if x.get("model") == "tts-model" and x.get("status") == "ok"][0]
        oi = _json.loads(srow["output_info"])
        assert oi["audio_bytes"] == len(speech) and \
            oi["content_type"].startswith("audio/"), srow
    finally:
        client.delete("/api/providers/r133av", headers=hdr)


# ---------------------------------------------------------------- R134 /v1/audio/transcriptions multipart 透传（v2.0.0）
def test_r134_audio_transcriptions_multipart(client, hdr, upstream_port):
    """multipart 音频转写：file 二进制原样透传（不重编码），form 的 model 字段按别名做
    字节级替换（客户端别名 → 上游模型名）；转写文本抓进 output_info；缺 model → 400。"""
    import json as _json
    from tests import fake_upstream
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r134tr", "name": "R134 trans(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["trans-model"], "model_map": {"trans-alias": "trans-model"}})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        store = client.app.state.store
        audio = b"RIFF0000fakeaudiobytes"
        # 直呼上游模型名
        rt = client.post("/v1/audio/transcriptions", headers=bh,
                         data={"model": "trans-model", "language": "zh"},
                         files={"file": ("a.wav", audio, "audio/wav")})
        assert rt.status_code == 200, rt.text
        assert rt.json()["text"] == "hello from fake transcription"
        trow = [x for x in store.recent(3)
                if x.get("model") == "trans-model" and x.get("status") == "ok"][0]
        assert "hello from fake transcription" in trow["output_info"], trow
        # 别名：客户端发 trans-alias → 转发到上游的 form model 字段须是 trans-model
        fake_upstream.RECEIVED.clear()
        ra = client.post("/v1/audio/transcriptions", headers=bh,
                         data={"model": "trans-alias", "language": "zh"},
                         files={"file": ("a.wav", audio, "audio/wav")})
        assert ra.status_code == 200, ra.text
        sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/audio/transcriptions"]
        assert sent and sent[0]["body"]["model"] == "trans-model", sent[0]
        assert sent[0]["body"]["file_bytes"] == len(audio), "file 字段字节数必须完整"
        # 缺 model 字段 → 400
        fake_upstream.RECEIVED.clear()
        rm = client.post("/v1/audio/transcriptions", headers=bh,
                         data={"language": "zh"},
                         files={"file": ("a.wav", audio, "audio/wav")})
        assert rm.status_code == 400, rm.text
        assert not [x for x in fake_upstream.RECEIVED
                    if x["path"] == "/v1/audio/transcriptions"], "缺 model 不应打到上游"
        # 未知模型 → 404
        rn = client.post("/v1/audio/transcriptions", headers=bh,
                         data={"model": "no-such"},
                         files={"file": ("a.wav", audio, "audio/wav")})
        assert rn.status_code == 404, rn.text
    finally:
        client.delete("/api/providers/r134tr", headers=hdr)


# ---------------------------------------------------------------- R135 model_kind 路由 + 扁平路径（v2.0.0）
def test_r135_model_kind_routing(client, hdr, upstream_port):
    """extra.model_kind 路由：类型与端点不匹配 → 400 指路（严格模式）；未配置 → 放行。
    扁平 /v1/images、/v1/audio（JSON=TTS，multipart=转写）；深路径别名照旧；
    生成类模型误入 chat 端点 → 400 指路，不影响普通聊天模型。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r135gen", "name": "R135 kinds(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["img-model", "vid-model", "tts-model", "trans-model", "plain-model"],
        "extra": {"model_kind": {"img-model": "image", "vid-model": "video",
                                  "tts-model": "audio_tts", "trans-model": "audio_trans"}}})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        # 扁平 /v1/images（深路径 /v1/images/generations 同 handler）
        ri = client.post("/v1/images", headers=bh,
                         json={"model": "r135gen/img-model", "n": 1})
        assert ri.status_code == 200, ri.text
        assert ri.json()["data"][0]["url"].startswith("https://fake.example/gen-img-model"), ri.text
        rd = client.post("/v1/images/generations", headers=bh,
                         json={"model": "r135gen/img-model"})
        assert rd.status_code == 200, rd.text
        # 类型不匹配：图像模型调 /v1/videos → 400 指路
        rv = client.post("/v1/videos", headers=bh, json={"model": "r135gen/img-model"})
        assert rv.status_code == 400 and "/v1/images" in rv.text, rv.text
        # 未配 kind → 放行（照转上游）
        rp = client.post("/v1/videos", headers=bh, json={"model": "plain-model"})
        assert rp.status_code == 200, rp.text
        # /v1/audio：JSON → TTS
        rs = client.post("/v1/audio", headers=bh, json={"model": "tts-model", "input": "hi"})
        assert rs.status_code == 200, rs.text
        assert "audio/mpeg" in (rs.headers.get("content-type") or ""), rs.headers
        # /v1/audio：multipart → 转写
        rt = client.post("/v1/audio", headers=bh,
                         data={"model": "trans-model"},
                         files={"file": ("a.wav", b"RIFFfake", "audio/wav")})
        assert rt.status_code == 200, rt.text
        assert rt.json()["text"] == "hello from fake transcription"
        # TTS 模型带文件调 → 400 指路（multipart 判为转写端点）
        ra = client.post("/v1/audio", headers=bh,
                         data={"model": "tts-model", "language": "zh"},
                         files={"file": ("a.wav", b"RIFFfake", "audio/wav")})
        assert ra.status_code == 400, ra.text
        # 生成类模型误入 chat → 400 指路
        rc = client.post("/v1/chat/completions", headers=bh, json={
            "model": "r135gen/img-model", "messages": [{"role": "user", "content": "hi"}]})
        assert rc.status_code == 400 and "/v1/images" in rc.text, rc.text
        # 普通聊天模型不受影响
        rk = client.post("/v1/chat/completions", headers=bh, json={
            "model": "plain-model", "messages": [{"role": "user", "content": "hi"}]})
        assert rk.status_code == 200, rk.text
    finally:
        client.delete("/api/providers/r135gen", headers=hdr)


# ---------------------------------------------------------------- R136 探测自动回填 model_kind（v2.0.0）
def test_r136_probe_autofill_model_kind(client, hdr, upstream_port):
    """探测生成类签名明确指向端点时自动回填 extra.model_kind（不依赖有没有 removed），
    回填后模型立即可用扁平端点调用；模糊签名（仅「不支持SSE」）不自动回填。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r136probe", "name": "R136 probe(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-ok-plain", "m-genimg", "m-genvid", "m-400sse"]})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        rp = client.post("/api/providers/r136probe/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        kinds = {x["model"]: x.get("kind") for x in j["gen"]}
        assert kinds.get("m-genimg") == "image", j["gen"]
        assert kinds.get("m-genvid") == "video", j["gen"]
        assert not kinds.get("m-400sse"), "模糊签名（不支持SSE）不应自动回填"
        assert sorted(j["gen_kind_set"]) == ["m-genimg", "m-genvid"], j
        # 回填已持久化（零 removed 也写）
        p = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
             if x["platform"] == "r136probe"][0]
        assert (p.get("extra") or {}).get("model_kind") == \
            {"m-genimg": "image", "m-genvid": "video"}, p.get("extra")
        # 回填后直接调扁平端点
        ri = client.post("/v1/images", headers=bh, json={"model": "m-genimg", "n": 1})
        assert ri.status_code == 200, ri.text
        assert ri.json()["data"][0]["url"].startswith(
            "https://fake.example/gen-m-genimg"), ri.text
        # 未回填的模糊签名模型：chat 端点照旧透传上游 400（不是 kind 拦截）
        rc = client.post("/v1/chat/completions", headers=bh, json={
            "model": "m-400sse", "messages": [{"role": "user", "content": "hi"}]})
        assert rc.status_code == 400, rc.text
        assert "model_kind" not in rc.text and "请改用" not in rc.text, \
            "模糊签名模型未配 kind，chat 端点不应本地拦截"
    finally:
        client.delete("/api/providers/r136probe", headers=hdr)

# ---------------------------------------------------------------- R137 GBK 中文 body 抢救（v2.0.0）
def test_r137_gbk_body_rescued(client, hdr, upstream_port):
    """中文 Windows 命令行 curl 会把中文 body 按 GBK 发出（非法 JSON UTF-8）：
    relay 抢救为 UTF-8 后照常透传，上游收到的是正确中文与替换后的模型名。"""
    import json as _json
    from tests import fake_upstream
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r137gbk", "name": "R137 gbk(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["img-model"]})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        body = _json.dumps(
            {"model": "img-model", "prompt": "一只可爱的小猫咪", "size": "512x512"},
            ensure_ascii=False).encode("gbk")  # 模拟中文 Windows curl 的出站字节
        fake_upstream.RECEIVED.clear()
        ri = client.post("/v1/images/generations",
                         headers={**bh, "content-type": "application/json"},
                         content=body)
        assert ri.status_code == 200, ri.text
        assert ri.json()["data"][0]["url"].startswith(
            "https://fake.example/gen-img-model"), ri.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/images/generations"]
        assert got, "上游应收到抢救后的请求"
        assert got[0]["body"].get("prompt") == "一只可爱的小猫咪", got[0]["body"]
    finally:
        client.delete("/api/providers/r137gbk", headers=hdr)


# ---------------------------------------------------------------- R138 生成类本地 4xx 也落日志（v2.0.0）
def test_r138_local_4xx_logged(client, hdr, upstream_port):
    """生成类端点本地校验失败（非法 JSON / 找不到模型）也记请求日志 error 行，
    不再出现「调用没记录」的黑洞。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r138loc", "name": "R138 local(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["img-model"]})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    store = client.app.state.store
    try:
        # 彻底非法 JSON（GBK 也救不回来）→ 400 + error 行
        rb = client.post("/v1/images/generations",
                         headers={**bh, "content-type": "application/json"},
                         content=b"\x00\x01\x02not json")
        assert rb.status_code == 400 and "invalid_json" in rb.text, rb.text
        erow = [x for x in store.recent(5)
                if x.get("status") == "error" and "不是合法 JSON" in (x.get("error") or "")]
        assert erow and erow[0].get("http_status") == 400, erow
        # 找不到模型 → 404 + error 行
        ru = client.post("/v1/images/generations", headers=bh,
                         json={"model": "no-such-model-x"})
        assert ru.status_code == 404, ru.text
        erow = [x for x in store.recent(5)
                if x.get("model") == "no-such-model-x" and x.get("status") == "error"]
        assert erow, "model_not_found 应落 error 日志行"
        assert "没有找到模型" in erow[0].get("error"), erow[0]
    finally:
        client.delete("/api/providers/r138loc", headers=hdr)


# ---------------------------------------------------------------- R139 GET /v1/videos 任务状态查询（v2.0.0）
def test_r139_video_status_get_passthrough(client, hdr, upstream_port):
    """GET /v1/videos?model_name=..&video_id=.. 透传上游查询：
    别名替换为上游模型名；query 原样转发；extra.videos_status_path 完整 URL 覆盖；
    缺 model 400 / 未知模型 404 / kind 不匹配 400（均落 error 行）；成功 GET 落 ok 行
    （R189，v2.1.3：v2.0.0「防轮询刷屏」决定废止，日志页留痕产物链接）。"""
    from tests import fake_upstream
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r139vid", "name": "R139 video(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid-model", "img-model"],
        "extra": {"model_kind": {"img-model": "image"}}})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "r139vid2", "name": "R139 video url-override(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid2-model"],
        "extra": {"videos_status_path":
                  f"http://127.0.0.1:{upstream_port}/custom_video_status"}})
    assert r2.status_code == 200, r2.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    store = client.app.state.store
    try:
        # 默认路径（未覆盖）：GET → 假上游 GET /v1/videos，别名替换 + video_id 透传
        fake_upstream.RECEIVED.clear()
        rs = client.get("/v1/videos", params={"model_name": "vid-model", "video_id": "t-1"},
                        headers=bh)
        assert rs.status_code == 200, rs.text
        assert rs.json()["video_id"] == "t-1" and rs.json()["status"] == "completed", rs.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/videos[GET]"]
        assert got and got[0]["body"].get("video_id") == "t-1", got
        assert got[0]["body"].get("model_name") == "vid-model", got
        # 完整 URL 覆盖（模拟 Agnes：查询地址与创建不同前缀）
        fake_upstream.RECEIVED.clear()
        rc = client.get("/v1/videos", params={"model": "r139vid2/vid2-model", "video_id": "t-2"},
                        headers=bh)
        assert rc.status_code == 200, rc.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/custom_video_status[GET]"]
        assert got and got[0]["body"].get("video_id") == "t-2", got
        assert got[0]["body"].get("model") == "vid2-model", got  # model 参数也被替换
        # R189（v2.1.3）：成功 GET 状态查询落 ok 行（v2.0.0「防轮询刷屏」决定废止）：
        # 默认路径响应含嵌套 content[].url → output_info 捕获状态 + 产物链接
        rows = store.recent(50, platform="r139vid", model="vid-model", status="ok")
        assert rows and "vid-out.mp4" in (rows[0].get("output_info") or ""), \
            f"R189: 成功状态查询应落 ok 行（含产物链接）: {rows[:1]}"
        # 完整 URL 覆盖（custom 响应无 url）→ ok 行捕获任务状态
        rows2 = store.recent(50, platform="r139vid2", model="vid2-model", status="ok")
        assert rows2 and "completed" in (rows2[0].get("output_info") or ""), \
            f"R189: 成功状态查询（videos_status_path 覆盖）应落 ok 行: {rows2[:1]}"
        # 缺 model → 400 + error 行
        rm = client.get("/v1/videos", params={"video_id": "t-3"}, headers=bh)
        assert rm.status_code == 400 and "missing_model" in rm.text, rm.text
        erow = [x for x in store.recent(5)
                if "缺少 model 参数" in (x.get("error") or "")]
        assert erow, "缺 model 400 应落 error 行"
        # 未知模型 → 404
        ru = client.get("/v1/videos", params={"model_name": "no-such-v", "video_id": "t-4"},
                        headers=bh)
        assert ru.status_code == 404 and "model_not_found" in ru.text, ru.text
        # kind 不匹配：image 模型来查视频 → 400 指路
        rk = client.get("/v1/videos", params={"model_name": "img-model", "video_id": "t-5"},
                        headers=bh)
        assert rk.status_code == 400 and "model_kind_mismatch" in rk.text, rk.text
    finally:
        client.delete("/api/providers/r139vid", headers=hdr)
        client.delete("/api/providers/r139vid2", headers=hdr)


# ---------------------------------------------------------------- R180 视频状态查询参数镜像兼容（v2.1.2）
def test_r180_video_status_param_mirror(client, hdr, upstream_port):
    """R180: GET /v1/videos 查询参数镜像兼容（生产反馈：Agnes /agnesapi 只认 model + video_id）：

    - 客户端传 task_id（OpenAI 式通用名）而缺 video_id → 自动补 video_id 镜像（Agnes 报 video_id is required）
    - 客户端传 model_name 别名而缺 model → 自动补 model 镜像（Agnes 忽略 model_name → task not found）
    - 两参数都传 → 不重复镜像（已有参数优先、不被覆盖）；镜像值与 R139 别名替换语义一致（上游模型名）
    - 假上游同时收到原始参数 + 镜像参数；多余参数被上游忽略，OpenAI 式上游不受影响（R139 断言全保留）。"""
    from tests import fake_upstream
    rp = client.post("/api/providers", headers=hdr, json={
        "platform": "r180vid", "name": "R180 video(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid3-model"],
        "extra": {"model_kind": {"vid3-model": "video"}}})
    assert rp.status_code == 200, rp.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        # task_id → video_id 镜像（原始 task_id 同时保留）
        fake_upstream.RECEIVED.clear()
        r1 = client.get("/v1/videos",
                        params={"model": "r180vid/vid3-model", "task_id": "t-9"}, headers=bh)
        assert r1.status_code == 200, r1.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/videos[GET]"]
        assert got and got[0]["body"].get("video_id") == "t-9" \
            and got[0]["body"].get("task_id") == "t-9", got
        # model_name → model 镜像（值同为上游模型名）
        fake_upstream.RECEIVED.clear()
        r2 = client.get("/v1/videos",
                        params={"model_name": "r180vid/vid3-model", "video_id": "t-8"}, headers=bh)
        assert r2.status_code == 200, r2.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/videos[GET]"]
        assert got and got[0]["body"].get("model") == "vid3-model" \
            and got[0]["body"].get("model_name") == "vid3-model", got
        # 两组参数都传 → 不重复镜像、不覆盖已有值
        fake_upstream.RECEIVED.clear()
        r3 = client.get("/v1/videos", params={
            "model": "r180vid/vid3-model", "model_name": "r180vid/vid3-model",
            "task_id": "t-7", "video_id": "t-6"}, headers=bh)
        assert r3.status_code == 200, r3.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/videos[GET]"]
        assert got and got[0]["body"].get("video_id") == "t-6" \
            and got[0]["body"].get("task_id") == "t-7", got
    finally:
        client.delete("/api/providers/r180vid", headers=hdr)


# ---------------------------------------------------------------- R140 日志筛选 facets：类型/账号选项不为空（v2.0.1）
def test_r140_log_facets_type_and_account(client, hdr):
    """生产 bug 回归：日志页「类型」「账号」筛选框一个选项都没有。
    根因①：stream 列是 INTEGER，facet 只认字符串 "0"/"1" → 类型选项恒空；
    根因②：单账号视图（管理员默认 self，int user_id）账号映射没有分支 →
    accounts 全空 email，前端 filter(Boolean) 全滤掉（R140）。"""
    from app.main import store
    uid = client.get("/api/settings", headers=hdr).json()["user"]["id"]
    me_email = next(u["email"] for u in store.list_users() if u["id"] == uid)
    store.record(platform="r140p", model="r140-a", stream=1, total_tokens=10, user_id=uid)
    store.record(platform="r140p", model="r140-b", stream=0, total_tokens=10, user_id=uid)

    # 默认不带 tenant = 单账号视图（int user_id）：类型/账号选项不得为空
    f = client.get("/api/stats/logs/facets", headers=hdr).json()
    assert 0 in f["stream"] and 1 in f["stream"], f"类型 facet 为空（int/str 错位？）: {f['stream']}"
    assert [a["email"] for a in f["accounts"]] == [me_email], \
        f"单账号视图账号 facet 无映射: {f['accounts']}"

    # 类型筛选按 int 生效，总数与列表一致
    r1 = client.get("/api/stats/records", params={"platform": "r140p", "stream": "1"}, headers=hdr).json()
    assert r1["total"] == 1 and r1["data"][0]["model"] == "r140-a", r1
    r0 = client.get("/api/stats/records", params={"platform": "r140p", "stream": "0"}, headers=hdr).json()
    assert r0["total"] == 1 and r0["data"][0]["model"] == "r140-b", r0


# ---------------------------------------------------------------- R141 日志 facets 空平台/模型 → 「（未解析）」选项（v2.0.1）
def test_r141_log_facets_unresolved_placeholder(client, hdr):
    """生产 bug 回归：「平台」筛选框出现一个什么都没有的空白筛选项。
    根因：本地审计行（401/403/生成类本地 4xx）落日志时还没解析到平台，DB 存空串，
    facet 默认值也是空串 → 渲染出空白 checkbox（R141）。现在统一映射「（未解析）」
    占位，筛选侧转回空串去匹配，勾选该选项能真正筛出这些审计行。"""
    from app.main import store
    uid = client.get("/api/settings", headers=hdr).json()["user"]["id"]
    store.record(platform="", model="", status="error", http_status=401,
                 error="API Key 无效（R141 占位）", user_id=uid)
    store.record(platform="", model="r141-ghost", status="error", http_status=404,
                 error="没有找到模型（R141 占位）", user_id=uid)

    f = client.get("/api/stats/logs/facets", headers=hdr).json()
    assert "" not in f["platform"] and "" not in f["model"], \
        f"platform/model facet 仍有空白选项: {f['platform']!r} / {f['model']!r}"
    assert "（未解析）" in f["platform"] and "（未解析）" in f["model"], f

    # 勾选「（未解析）」→ 占位转回空串，匹配 platform 为空的审计行
    r = client.get("/api/stats/records", params={"platform": "（未解析）"}, headers=hdr).json()
    assert r["total"] >= 2 and all(x["platform"] == "" for x in r["data"]), r
    # 组合筛选：占位 + 具体 model 精确定位
    rg = client.get("/api/stats/records",
                    params={"platform": "（未解析）", "model": "r141-ghost"}, headers=hdr).json()
    assert rg["total"] == 1 and rg["data"][0]["model"] == "r141-ghost", rg


# ---------------------------------------------------------------- R142 日志 facets：「-」选项可匹配 + 已删除账号标签（v2.0.1）
def test_r142_log_facets_dash_and_deleted_user(client, hdr):
    """同类两个问题（R142）：
    ① key/IP facet 把空值映射成「-」占位，但此前勾选后按字面「-」发后端，
      DB 存的是空串 → 恒零行；现在「-」转回空串匹配；
    ② 账号被删（历史行保留作审计）后，行里 user_email 渲染成空白格、
      账号 facet 也没有对应选项；现在行与 facet 选项统一「（用户已删除 #id）」标签。"""
    from app.main import store
    uid = client.get("/api/settings", headers=hdr).json()["user"]["id"]
    store.record(platform="r142p", model="r142-m", total_tokens=5,
                 user_id=uid, key_hint="", client_ip="")
    f = client.get("/api/stats/logs/facets", headers=hdr).json()
    assert "-" in f["key_hint"] and "-" in f["client_ip"], f

    r = client.get("/api/stats/records", params={"key": "-", "ip": "-"}, headers=hdr).json()
    assert r["total"] >= 1 and all(x["key_hint"] == "" and x["client_ip"] == ""
                                   for x in r["data"]), r

    # 删除账号：facet 选项与行展示同标签
    ur = client.post("/api/users", headers=hdr, json={
        "email": "r142-del@test.local", "password": "agm-password", "role": "user"})
    assert ur.status_code == 200, ur.text
    dud = ur.json()["user"]["id"]
    store.record(platform="r142p", model="r142-d", total_tokens=5, user_id=dud)
    dr = client.delete(f"/api/users/{dud}", headers=hdr)
    assert dr.status_code == 200, dr.text

    lab = f"（用户已删除 #{dud}）"
    f2 = client.get("/api/stats/logs/facets?tenant=all", headers=hdr).json()
    assert lab in [a["email"] for a in f2["accounts"]], f2["accounts"]
    r3 = client.get("/api/stats/records?tenant=all&users=%d" % dud, headers=hdr).json()
    assert r3["total"] == 1 and r3["data"][0]["user_email"] == lab, r3


# ---------------------------------------------------------------- R143 日志 facets 跟随时间范围与筛选，不再全量（v2.0.1）
def test_r143_log_facets_follow_range_and_filters(client, hdr):
    """筛选项不再全量（R143）：按「当前时间范围 + 其他已生效筛选」罗列，每个维度排除
    自身筛选（勾了值仍可切换其他值）。修复生产体验「选项在、勾选后 0 条」
    （如「（未解析）」行只在 11-15，看近 15 分钟时全量 facet 仍列出该死选项）。"""
    from datetime import datetime, timedelta
    from app.main import store
    uid = client.get("/api/settings", headers=hdr).json()["user"]["id"]
    now = datetime.now().astimezone()
    old = (now - timedelta(days=9)).isoformat(timespec="seconds")
    store.record(ts=old, platform="r143old", model="r143-m1", stream=0,
                 total_tokens=10, user_id=uid)
    store.record(platform="r143new", model="r143-m2", stream=1, total_tokens=10, user_id=uid)

    # 不带范围（该账号全量）：新旧平台都在选项里
    f0 = client.get("/api/stats/logs/facets", headers=hdr).json()
    assert "r143old" in f0["platform"] and "r143new" in f0["platform"], f0["platform"]
    # 当日范围：旧数据选项消失（死选项问题修复），total 跟着结果集收窄
    today = now.strftime("%Y-%m-%d")
    f1 = client.get("/api/stats/logs/facets", params={"from": today, "to": today}, headers=hdr).json()
    assert "r143new" in f1["platform"] and "r143old" not in f1["platform"], f1["platform"]
    # 跨维度筛选：platform=r143new 之下，模型/类型选项只剩该行的取值
    f2 = client.get("/api/stats/logs/facets",
                    params={"from": today, "to": today, "platform": "r143new"}, headers=hdr).json()
    assert f2["model"] == ["r143-m2"], f2["model"]
    assert f2["stream"] == [1], f2["stream"]
    # 自身排除：勾了 platform=r143new，平台选项里它仍然在（可切换到别的值）
    assert "r143new" in f2["platform"], f2["platform"]
    assert f2["total"] == 1, f2["total"]


# ---------------------------------------------------------------- R144 平台设置删掉模型后，聚合模型不再保留其配置（v2.0.1）
def test_r144_aggregate_prune_stale_entries(client, hdr, upstream_port):
    """聚合陈旧条目清理（R144）：Bug 为上游平台设置里去掉模型后，聚合模型仍保留
    已删模型的配置（resolve 透传不校验模型是否登记，死条目写进配置层）。现语义：
    1) 平台模型清单变更删掉模型 → 指向它的聚合条目自动清理，聚合丢空则整个删除；
    2) 平台删除 → 其全部「平台/*」聚合条目清理；
    3) 聚合保存严格校验（未登记模型 → 400）；model_map 别名不受清理影响；
    4) 绕过 API 校验的陈旧条目（直写 registry / 手改 JSON）API 标记不可用，
       并在下一次模型清单变更时清理。"""
    from app.main import store, tenants
    reg = tenants.get(store.first_admin()["id"])

    P = "aggr144"
    base = {"platform": P, "type": "openai",
            "base_url": f"http://127.0.0.1:{upstream_port}/v1",
            "api_keys": ["pk144"]}

    def names():
        return [a["name"] for a in client.get("/api/aggregates", headers=hdr).json()["data"]]

    def entries(name):
        for a in client.get("/api/aggregates", headers=hdr).json()["data"]:
            if a["name"] == name:
                return [e["entry"] for e in a["entries"]]
        return None

    def agg(name):
        for a in client.get("/api/aggregates", headers=hdr).json()["data"]:
            if a["name"] == name:
                return a
        return None

    try:
        # 两个登记模型的 fake 平台（模型清单在配置层，无需真实可达）
        assert client.post("/api/providers", headers=hdr,
                           json={**base, "models": ["alpha", "beta"]}).status_code == 200
        # 1) 指向登记模型的聚合条目照常可存
        assert client.post("/api/aggregates", headers=hdr,
                          json={"name": "A144", "entries": [f"{P}/alpha", f"{P}/beta"]}).status_code == 200
        assert entries("A144") == [f"{P}/alpha", f"{P}/beta"]

        # 2) 改模型清单去掉 beta → 指向 beta 的聚合条目自动清理
        r = client.post("/api/providers", headers=hdr,
                       json={**base, "models": ["alpha"]})
        assert r.status_code == 200, r.text
        assert entries("A144") == [f"{P}/alpha"], entries("A144")

        # 3) 严格校验：指向已不登记模型的聚合保存 → 400
        r = client.post("/api/aggregates", headers=hdr,
                       json={"name": "B144", "entries": [f"{P}/beta"]})
        assert r.status_code == 400, r.text

        # 4) model_map 别名是登记目标，不受清理影响
        r = client.post("/api/providers", headers=hdr,
                       json={**base, "models": ["alpha"], "model_map": {"fast": "alpha"}})
        assert r.status_code == 200, r.text
        assert client.post("/api/aggregates", headers=hdr,
                           json={"name": "C144", "entries": [f"{P}/fast"]}).status_code == 200
        assert entries("C144") == [f"{P}/fast"]

        # 5) 陈旧条目（绕过 API 校验直写 registry，模拟手改 JSON）：
        #    API 标记不可用；下一次模型清单变更时被清理，聚合丢空随之删除
        reg.upsert_aggregate("D144", [f"{P}/ghost"])
        d = agg("D144")
        assert d and d["entries"][0]["ok"] is False and d["usable"] == 0, d
        r = client.post("/api/providers", headers=hdr,
                       json={**base, "models": ["alpha"], "model_map": {"fast": "alpha"}})
        assert r.status_code == 200, r.text
        assert entries("D144") is None, names()

        # 6) 平台删除 → 指向它的聚合条目全部清理，聚合丢空删除
        assert client.delete(f"/api/providers/{P}", headers=hdr).status_code == 200
        assert "A144" not in names() and "C144" not in names(), names()
    finally:
        client.delete(f"/api/providers/{P}", headers=hdr)
        for n in ("A144", "B144", "C144", "D144"):
            client.delete(f"/api/aggregates/{n}", headers=hdr)


# ---------------------------------------------------------------- R145 平台新增 key：掩码+新明文混合提交不得丢旧 key（v2.0.2）
def test_r145_provider_keys_additive_save(client, hdr):
    """平台 API Key 增量保存（R145）：编辑平台时已存 key 以掩码显示，用户在掩码行后
    换行加新 key 保存，旧逻辑把「含明文的提交」当整体替换 → 全部旧 key 丢失。现语义：
    1) 加新 key（掩码行原样 + 新明文行）→ 旧 key 按掩码指纹保留，新 key 追加；
    2) 删某条掩码行 → 只移除那一个 key，其余不受影响；
    3) 不动 key 直接保存 → 不丢 key；
    4) key 框清空保存 → 保留现有 key（掩码框里删不掉自己看不到的明文，防误清空）；
    5) 主动删掉全部掩码行、纯明文新 key → 用户意图整体替换，重复行去重；
    6) 匹配不到已存 key 的伪掩码行 → 丢弃，绝不把掩码串存成 key。"""
    P = "keyadd145"
    K1 = "sk-legacykey-one-abcdefgh"
    K2 = "sk-legacykey-two-xyz99999"
    K3 = "sk-newkey-third-1234567890"
    K4 = "sk-extra-dup-check-55555555"
    from app.main import store, tenants
    reg = tenants.get(store.first_admin()["id"])

    def save(keys, **kw):
        body = {"platform": P, "name": "KeyAdd", "type": "openai",
                "base_url": "https://fake145.example.com/v1",
                "api_keys": keys, "models": ["m145"]}
        body.update(kw)
        r = client.post("/api/providers", headers=hdr, json=body)
        assert r.status_code == 200, r.text
        return list(reg.find(P).api_keys)

    def masks():
        d = client.get("/api/providers", headers=hdr).json()["data"]
        return [x["api_keys"] for x in d if x["platform"] == P][0]

    try:
        assert save([K1, K2]) == [K1, K2]

        # 1) 新增：掩码行保持原样 + 新明文追加 → 旧 key 全在
        m1, m2 = masks()
        assert m1 != K1 and K1 not in masks(), "列表接口必须只给掩码"
        assert save([m1, m2, K3]) == [K1, K2, K3]

        # 2) 删掉中间一条掩码行 → 只少那一个
        m1, _, m3 = masks()
        assert save([m1, m3]) == [K1, K3]

        # 3) 不动直接保存 → 不丢
        m1, m3 = masks()
        assert save([m1, m3]) == [K1, K3]

        # 4) 清空 key 框 → 现有 key 原样保留
        assert save([]) == [K1, K3]

        # 5) 主动整体替换（掩码行全删、纯明文）→ 只留新 key，重复行去重
        assert save([K4, K4]) == [K4]

        # 6) 伪掩码行（匹配不到已存 key）→ 丢弃，不存成 key
        m4 = masks()[0]
        assert save([m4, "sk-…ffff"]) == [K4]
    finally:
        client.delete(f"/api/providers/{P}", headers=hdr)

# ---------------------------------------------------------------- R146 embedding 模型：探测识别 + /v1/embeddings 透传（v2.0.2）
def test_r146_embedding_probe_and_endpoint(client, hdr, upstream_port):
    """embedding 模型与 image/video/audio 同等支持（R146）：
    1) 未配类型的模型 chat 探测遇 embedding 特征 4xx（提示 /v1/embeddings）→ 判 embed 保留，
       自动回填 extra.model_kind=embedding（不依赖有没有 removed）；
    2) 已标 embedding 类型的模型探测改走 /v1/embeddings 端点，该端点 404（模型下线）→ 正常判 removed；
    3) 回填后 /v1/embeddings 直接透传可用；embedding 模型误入 chat 端点 → 400 指路。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r146emb", "name": "R146 emb(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-genemb", "m-embgone", "fake-gpt"],
        "extra": {"model_kind": {"m-embgone": "embedding"}}})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        rp = client.post("/api/providers/r146emb/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        gen = {x["model"]: x for x in j["gen"]}
        # 1) 未配类型 → chat 探测 → embedding 签名 → embed 保留 + 自动回填
        assert "m-genemb" in j["kept"], j
        assert gen.get("m-genemb", {}).get("kind") == "embedding", j["gen"]
        assert "m-genemb" in j["gen_kind_set"], j
        # 2) 已标 embedding → /embeddings 探测 → 404 → removed（不误留）
        assert any(x["model"] == "m-embgone" for x in j["removed"]), j
        assert "m-embgone" not in j["kept"], j
        # 普通模型照旧 ok
        assert "fake-gpt" in j["kept"], j
        # 回填已持久化
        p = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
             if x["platform"] == "r146emb"][0]
        assert (p.get("extra") or {}).get("model_kind", {}).get("m-genemb") == "embedding", \
            p.get("extra")
        # 3) 回填后 /v1/embeddings 直接透传可用
        re_ = client.post("/v1/embeddings", headers=bh,
                          json={"model": "m-genemb", "input": "ping"})
        assert re_.status_code == 200, re_.text
        d = re_.json()
        assert d["object"] == "list" and d["data"][0]["embedding"] == [0.1] * 8, d
        # embedding 模型误入 chat 端点 → 400 指路（model_kind 校验）
        rc = client.post("/v1/chat/completions", headers=bh, json={
            "model": "m-genemb", "messages": [{"role": "user", "content": "hi"}]})
        assert rc.status_code == 400, rc.text
        assert "/v1/embeddings" in rc.text, rc.text
    finally:
        client.delete("/api/providers/r146emb", headers=hdr)


def test_r147_google_style_embedding_name_probe(client, hdr, upstream_port):
    """embedding-only 模型 google 同款签名（R147）：chat 端点 404 "models/… is not found"、
    报错里没有任何 /embeddings 提示 → 签名漏判 → 模型名含 embed 自动去 /embeddings 端点重验，
    通过则判 embedding 保留 + 类型回填（此前会误判 removed 把模型清出清单——生产反馈：
    google 平台 gemini-embedding-1/2 探测 404 被移除，但 /v1/embeddings 与 curl 直连均可用）。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r147emb", "name": "R147 embname(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["fake-gemini-embedding-2", "fake-gpt"]})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        rp = client.post("/api/providers/r147emb/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        # 按模型名重验 /embeddings 通过 → embed 保留 + 自动回填类型
        assert "fake-gemini-embedding-2" in j["kept"], j
        assert not any(x["model"] == "fake-gemini-embedding-2" for x in j["removed"]), j
        gen = {x["model"]: x for x in j["gen"]}
        assert gen.get("fake-gemini-embedding-2", {}).get("kind") == "embedding", j["gen"]
        assert "fake-gemini-embedding-2" in j["gen_kind_set"], j
        # 普通模型照旧 ok
        assert "fake-gpt" in j["kept"], j
        # 回填已持久化
        p = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
             if x["platform"] == "r147emb"][0]
        assert (p.get("extra") or {}).get("model_kind", {}).get("fake-gemini-embedding-2") == "embedding", \
            p.get("extra")
        # 回填后 /v1/embeddings 透传端点可用
        re_ = client.post("/v1/embeddings", headers=bh,
                          json={"model": "fake-gemini-embedding-2", "input": "ping"})
        assert re_.status_code == 200, re_.text
        assert re_.json()["data"][0]["embedding"] == [0.1] * 8, re_.text
    finally:
        client.delete("/api/providers/r147emb", headers=hdr)


def test_r148_models_expose_context_length(client, hdr, upstream_port):
    """v2.0.2: /v1/models 按模型暴露 context_length（extra.model_context_length）。

    relay 此前 /v1/models 只回 id/object/created/owned_by，不带任何上下文窗口元数据
    （上游 Agnes 等也不返回）→ Hermes 等客户端无从得知真实窗口，只能落本地缓存 /
    探测兜底值。现操作员把窗口写进平台 extra.model_context_length（模型名 -> 正整数，
    支持 '*' 通配），/v1/models 与 /v1/models/{id} 透传给客户端（Hermes 自动识别
    context_length 字段并缓存，无需再探测）。未配置的模型不带该键（向后兼容）。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r148ctx", "name": "R148 ctx(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["ctx-big", "ctx-fallback", "ctx-wild"],
        "model_map": {"ctx-alias": "ctx-big"},
        "extra": {"model_context_length": {
            "ctx-big": 524288, "ctx-fallback": "131072", "*": 128000}}})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        data = {m["id"]: m for m in client.get("/v1/models", headers=bh).json()["data"]}
        # 精确模型名
        assert data["r148ctx/ctx-big"]["context_length"] == 524288, data["r148ctx/ctx-big"]
        # 数字字符串值同样认
        assert data["r148ctx/ctx-fallback"]["context_length"] == 131072, data["r148ctx/ctx-fallback"]
        # 无精确值的模型落 '*' 通配
        assert data["r148ctx/ctx-wild"]["context_length"] == 128000, data["r148ctx/ctx-wild"]
        # 别名继承其指向的真实模型窗口
        assert data["r148ctx/ctx-alias"]["context_length"] == 524288, data.get("r148ctx/ctx-alias")
        # 单模型端点同样带出
        single = client.get("/v1/models/r148ctx/ctx-big", headers=bh).json()
        assert single.get("context_length") == 524288, single
        # 值已持久化进平台配置
        p = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
             if x["platform"] == "r148ctx"][0]
        assert (p.get("extra") or {}).get("model_context_length", {}).get("ctx-big") in (524288, "524288"), \
            p.get("extra")
    finally:
        client.delete("/api/providers/r148ctx", headers=hdr)

    # 未配置 model_context_length 的平台 → 不带 context_length 键（向后兼容）
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "r148plain", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["no-ctx-model"]})
    assert r2.status_code == 200, r2.text
    try:
        data = {m["id"]: m for m in client.get("/v1/models", headers=bh).json()["data"]}
        assert "context_length" not in data["r148plain/no-ctx-model"], data["r148plain/no-ctx-model"]
    finally:
        client.delete("/api/providers/r148plain", headers=hdr)


# ---------------------------------------------------------------- R149 失效模型绑定：按名列出 + 一键解绑（v2.0.3）
def test_r149_key_binding_dead_models_unbind(client, hdr, upstream_port):
    """上游平台删掉某模型后，key 行 models_missing 按名列出失效模型（设置页表格内联列名 +
    「模型」弹窗警示块 + 「移除 N 个不存在模型」一键解绑，前端 R149）：
    解绑语义 = PATCH models 提交「当前绑定 − models_missing」（全为现存有效名，入参校验必过），
    保留其余有效绑定；全移除则 models:[] 恢复不限制（存 None）；直接提交已删模型名仍 400
    （校验不放松）；汇总视角（?tenant=all）按 key 归属账号自己的上游配置判 missing（R144 口径）。"""
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r149plat", "name": "R149(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["r149m1", "r149m2"]})
    assert p.status_code == 200, p.text
    cr = client.post("/api/keys", headers=hdr, json={
        "label": "r149", "models": ["r149plat/r149m1", "r149plat/r149m2"]})
    assert cr.status_code == 200, cr.text
    kid = cr.json()["id"]
    try:
        # 上游删掉 r149m1（平台设置保存：models 列表收窄 = 删模型）
        p2 = client.post("/api/providers", headers=hdr, json={
            "platform": "r149plat", "name": "R149(fake)", "type": "openai",
            "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
            "models": ["r149m2"]})
        assert p2.status_code == 200, p2.text

        st = client.get("/api/settings", headers=hdr).json()
        row = next(k for k in st["api_keys"] if k["id"] == kid)
        assert row["models_missing"] == ["r149plat/r149m1"], f"失效模型要按名列出: {row}"

        # 汇总视角同口径（按 key 归属账号自己的上游配置判）
        st_all = client.get("/api/settings?tenant=all", headers=hdr).json()
        assert st_all["keys_scope"] == "all"
        row_all = next(k for k in st_all["api_keys"] if k["id"] == kid)
        assert row_all["models_missing"] == ["r149plat/r149m1"], row_all
        assert row_all["self"] is True and row_all["owner_email"], row_all

        # 一键解绑（前端「移除 N 个不存在模型」按钮的 PATCH 语义）：保留有效绑定
        keep = [m for m in row["models"] if m not in row["models_missing"]]
        assert keep == ["r149plat/r149m2"], keep
        r = client.patch(f"/api/keys/{kid}", headers=hdr, json={"models": keep})
        assert r.status_code == 200, r.text
        assert r.json()["models"] == ["r149plat/r149m2"], r.json()
        st2 = client.get("/api/settings", headers=hdr).json()
        row2 = next(k for k in st2["api_keys"] if k["id"] == kid)
        assert row2["models_missing"] == [] and row2["models"] == ["r149plat/r149m2"], row2

        # 全移除（keep 为空 = 恢复不限制，后端存 None）
        r3 = client.patch(f"/api/keys/{kid}", headers=hdr, json={"models": []})
        assert r3.status_code == 200, r3.text
        assert r3.json()["models"] is None, r3.json()
        st3 = client.get("/api/settings", headers=hdr).json()
        row3 = next(k for k in st3["api_keys"] if k["id"] == kid)
        assert row3["models_missing"] == [] and not row3["models"], row3

        # 直接提交已删模型名 → 仍 400 并点名（入参校验不放松）
        r4 = client.patch(f"/api/keys/{kid}", headers=hdr, json={"models": ["r149plat/r149m1"]})
        assert r4.status_code == 400 and "r149plat/r149m1" in r4.text, r4.text
    finally:
        client.delete(f"/api/keys/{kid}", headers=hdr)
        client.delete("/api/providers/r149plat", headers=hdr)


# ---------------------------------------------------------------- R150 删模型后同步清理 extra.model_kind 陈旧条目（v2.0.3）
def test_r150_set_models_prunes_stale_model_kind(client, hdr, upstream_port):
    """生产反馈：非聊天模型（google gemini-embedding-*）被探测自动删除后，其「类型」回填条目
    仍留在平台高级 JSON（extra.model_kind）里——探测删除 / refresh 拉取只改写模型清单，
    model_kind 不同步。现：Registry.set_models（探测删模型与 refresh 拉取的共同收口）
    同步清掉清单里已不存在模型的 model_kind 条目：
    1) 清单收窄 → 被删模型条目移除、剩余模型条目保留；
    2) 加模型 / 无陈旧条目 → 现条目原样不动；
    3) 探测 e2e（用户现场）：标了 embedding 的非聊天模型，上游 /embeddings 已下线（404）
       → 探测按 model_kind 改 ping /embeddings（R146 语义：chat ping 必 4xx 会误判）→ 判 removed
       删除后，其 model_kind 回填条目同步清掉，保留模型不受影响。"""
    from app.main import store, tenants
    reg = tenants.get(store.first_admin()["id"])
    P = "mk150"
    base = {"platform": P, "name": "R150 mk(fake)", "type": "openai",
            "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"]}

    def extra():
        p = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
             if x["platform"] == P]
        return (p[0].get("extra") or {}) if p else {}

    try:
        assert client.post("/api/providers", headers=hdr,
                           json={**base, "models": ["r150a", "r150b", "r150gone"],
                                 "extra": {"model_kind": {"r150gone": "embedding",
                                                          "r150a": "image"}}}).status_code == 200
        assert extra().get("model_kind") == {"r150gone": "embedding", "r150a": "image"}, extra()

        # 1) 清单收窄（模拟探测删模型）：被删模型条目移除，剩余模型条目保留
        reg.set_models(P, ["r150a", "r150b"])
        assert extra().get("model_kind") == {"r150a": "image"}, extra()

        # 2) 加模型 / 无陈旧条目 → 现条目原样不动
        reg.set_models(P, ["r150a", "r150b", "r150c"])
        assert extra().get("model_kind") == {"r150a": "image"}, extra()

        # 3) 探测 e2e（用户现场）：m-embgone* 在 fake 上游 /embeddings 端点回 404（模型已下线），
        #    标了 embedding → 探测 ping /embeddings → 判 removed（命名不含 embed → 不走按名重验）
        P2 = "mk150probe"
        r1 = client.post("/api/providers", headers=hdr, json={
            **base, "platform": P2, "name": "R150 probe(fake)",
            "models": ["r150keep", "m-embgone-r150"],
            "extra": {"model_kind": {"m-embgone-r150": "embedding"}}})
        assert r1.status_code == 200, r1.text
        try:
            rp = client.post(f"/api/providers/{P2}/probe", headers=hdr, json={})
            assert rp.status_code == 200, rp.text
            j = rp.json()
            assert "m-embgone-r150" in [x["model"] for x in j["removed"]], j
            assert "r150keep" in j["kept"], j
            assert j["written"] is True, j
            p2 = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
                  if x["platform"] == P2][0]
            assert p2.get("models") == ["r150keep"], p2.get("models")
            assert (p2.get("extra") or {}).get("model_kind") in (None, {}), \
                f"删除后 model_kind 陈旧条目要同步清掉: {p2.get('extra')}"
        finally:
            client.delete(f"/api/providers/{P2}", headers=hdr)
    finally:
        client.delete(f"/api/providers/{P}", headers=hdr)


# ---------------------------------------------------------------- R151 请求体 GBK 编码中文抢救（v2.0.3）
def test_r151_gbk_chinese_body_rescue(client, hdr, upstream_port):
    """中文 Windows 命令行（cmd/PowerShell/git-bash 转发原生 curl）把非 ASCII 参数按
    GBK/GB18030 发出，而 JSON 只收 UTF-8 → 含中文的请求体 400 invalid_json（用户生产实测：
    curl 调 /v1/embeddings 带中文报「请求体不是合法 JSON」；v2.0.0 R137 起仅生成类端点有
    抢救，/v1/chat/completions、/v1/embeddings、/v1/messages 均缺）。现由共用 helper
    _json_object_lenient 统一：UTF-8 首解失败按 gb18030 救一次（ASCII 结构字符不变、
    中文修回正确字节）→ 正常转发且上游（fake）收到原样中文；救不回仍 400 invalid_json
    且文案带 GBK 排查提示；embeddings 本地 4xx 按 R146 体例落请求日志 error 行。"""
    import json as _json
    from tests import fake_upstream
    def gbk(payload: dict) -> bytes:
        return _json.dumps(payload, ensure_ascii=False).encode("gb18030")

    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}",
          "content-type": "application/json"}
    # 1) /v1/chat/completions（_handle 补洞）：GBK 中文 body → 200，上游中文原样
    fake_upstream.RECEIVED.clear()
    r1 = client.post("/v1/chat/completions", headers=bh,
                     content=gbk({"model": "fake/fake-gpt", "messages": [
                         {"role": "user", "content": "你好啊！"}], "max_tokens": 1}))
    assert r1.status_code == 200, r1.text
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
    assert sent["messages"][0]["content"] == "你好啊！", sent

    # 2) /v1/embeddings（用户场景）：GBK 中文 input → 200，上游 input 原样
    rp = client.post("/api/providers", headers=hdr, json={
        "platform": "r151emb", "name": "R151 emb(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["fake-gemini-embedding-2"],
        "extra": {"model_kind": {"fake-gemini-embedding-2": "embedding"}}})
    assert rp.status_code == 200, rp.text
    try:
        fake_upstream.RECEIVED.clear()
        r2 = client.post("/v1/embeddings", headers=bh,
                         content=gbk({"model": "r151emb/fake-gemini-embedding-2",
                                      "input": "你好啊！"}))
        assert r2.status_code == 200, r2.text
        assert r2.json()["data"][0]["embedding"] == [0.1] * 8, r2.text
        sent2 = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/embeddings"][-1]["body"]
        assert sent2["input"] == "你好啊！", sent2

        # 3) 救不回（UTF-8/GB18030 皆非合法 JSON）→ 三端点均 400 + 文案带 GBK 提示
        bad = b"\x00\x01\x02not json"
        for path in ("/v1/chat/completions", "/v1/embeddings"):
            rn = client.post(path, headers=bh, content=bad)
            assert rn.status_code == 400, (path, rn.text)
            assert "invalid_json" in rn.text and "GBK" in rn.text, (path, rn.text)
        # anthropic 形 error body 无 code 字段（体例同 R141），只断言文案
        rn3 = client.post("/v1/messages", headers=bh, content=bad)
        assert rn3.status_code == 400, rn3.text
        assert "不是合法 JSON" in rn3.text and "GBK" in rn3.text, rn3.text
        # embeddings 本地 4xx 落 error 日志行（R146 体例）
        erow = [x for x in client.app.state.store.recent(5)
                if x.get("status") == "error" and x.get("http_status") == 400
                and "不是合法 JSON" in (x.get("error") or "")]
        assert erow, "embeddings 非法 JSON 应落 error 日志行"
    finally:
        client.delete("/api/providers/r151emb", headers=hdr)

    # 4) helper 单元面：空 body → {}；非对象 JSON → None；GBK 字节 → 修回 dict
    from app.main import _json_object_lenient
    assert _json_object_lenient(b"") == {}
    assert _json_object_lenient(b"[1, 2]") is None
    assert _json_object_lenient(gbk({"a": "中"})) == {"a": "中"}


# ---------------------------------------------------------------- v2.1.0 费用配置与限额（R153-R155）
#: 测试用价格（元）：请求费 0.01/次、输入/输出 1 元/1K token、缓存命中 0.5 元/1K token。
#: fake-gpt 固定 usage（prompt 11 / completion 7 / cached 0）→ 单次 0.028；
#: fake-claude 流式（prompt 16 / cached 4 / completion 5）→ 单次 0.029。
T153 = {"fake/fake-gpt": {"request_fee": 0.01, "input_per_1k": 1.0,
                          "cache_hit_per_1k": 0.5, "output_per_1k": 1.0},
        "fakeclaude/fake-claude": {"request_fee": 0.01, "input_per_1k": 1.0,
                                   "cache_hit_per_1k": 0.5, "output_per_1k": 1.0}}


def _set_pricing(client, hdr, entries):
    """v2.1.2 R181：旧按模型价格表已废弃（计费走价格规则）——helper 语义升级：

    每个条目 {model: "平台/模型", 价格字段} → 建同名规则 + 在该平台该模型上写
    model_pricing_rule 绑定（与服务端自动迁移同源：规则名 = 旧表条目键，存量平滑）；
    裸名条目不建绑定（测试全用 平台/模型）。entries=[] 清空全部规则
    （悬空绑定由服务端自动清理）。调用形制不变，R153/R154/R155/R176 原样复用。"""
    fields = ("request_fee", "input_per_1k", "cache_hit_per_1k", "output_per_1k", "second_fee")
    rules = [{"rule": e["model"], **{f: e.get(f, 0) for f in fields}}
             for e in (entries or []) if e]
    r = client.post("/api/pricing-rules", json={"rules": rules}, headers=hdr)
    if r.status_code != 200 or not entries:
        return r
    # 绑定按平台聚合后每平台只重存一次（逐条重存会用陈旧 extra 覆盖掉前面的绑定）
    provs = (client.get("/api/providers", headers=hdr).json().get("data") or [])
    binds: dict = {}
    for e in entries:
        key = str(e["model"])
        if "/" not in key:
            continue
        plat, model = key.split("/", 1)
        binds.setdefault(plat, {})[model] = key
    for p in provs:
        if p.get("platform") not in binds:
            continue
        payload = {k: p[k] for k in ("platform", "name", "type", "base_url", "models",
                                     "model_map", "extra", "proxy", "enabled", "timeout_s")
                   if k in p}
        extra = dict(p.get("extra") or {})
        mpr = dict(extra.get("model_pricing_rule") or {})
        mpr.update(binds[p["platform"]])
        extra["model_pricing_rule"] = mpr
        payload["extra"] = extra
        rr = client.post("/api/providers", json=payload, headers=hdr)
        if rr.status_code != 200:
            return rr
    return r


def test_r153_pricing_config_and_cost(client, hdr, upstream_port):
    """R153→R181：价格配置（v2.1.2 起走价格规则：/api/pricing-rules + 平台模型绑定）
    + 逐请求计费（成功才计费、缓存命中独立计价、失败请求 0 费用、未绑定模型免费）。"""
    store = client.app.state.store
    URL = f"http://127.0.0.1:{upstream_port}/v1/chat/completions"
    r = _set_pricing(client, hdr, [{"model": m, **f} for m, f in T153.items()])
    assert r.status_code == 200
    got = client.get("/api/pricing-rules", headers=hdr).json()
    # 规则全 5 字段回显（second_fee 零值也带），比对 T153（4 字段）前剥掉 second_fee
    assert ({e["rule"]: {k: v for k, v in e.items() if k not in ("rule", "second_fee")}
             for e in got["rules"]} == T153)
    # Bearer 形态同样可读可写
    bearer = {"Authorization": f"Bearer {hdr['authorization'][7:]}"}
    assert client.get("/api/pricing-rules", headers=bearer).status_code == 200
    r = _set_pricing(client, bearer, [])
    assert r.status_code == 200 and r.json()["rules"] == []
    assert client.get("/api/pricing-rules", headers=bearer).json()["rules"] == []
    assert _set_pricing(client, bearer, [{"model": m, **f} for m, f in T153.items()]).status_code == 200
    # 校验：负价格 / 规则名重复 → 400（规则名自由，不再有「模型名不在配置」校验——
    # 悬空风险改由平台保存的规则存在性 400 + 删规则自动清绑定兜底）
    assert client.post("/api/pricing-rules", json={"rules": [
        {"rule": "fake/fake-gpt", "input_per_1k": -1}]}, headers=hdr).status_code == 400
    assert client.post("/api/pricing-rules", json={"rules": [
        {"rule": "dup"}, {"rule": "dup"}]}, headers=hdr).status_code == 400
    # 绑定指向不存在的规则 → 400 严格校验（防悬空绑定静默变免费）
    prov = next(x for x in client.get("/api/providers", headers=hdr).json()["data"]
                if x["platform"] == "fake")
    payload = {"platform": "fake", "name": prov["name"], "type": "openai",
               "base_url": prov["base_url"], "models": list(prov.get("models") or []),
               "extra": {"model_pricing_rule": {"fake-gpt": "ghost-rule"}}}
    assert client.post("/api/providers", json=payload, headers=hdr).status_code == 400
    # 未登记在本平台的模型键随保存静默剔除（不留死绑定）
    payload["extra"]["model_pricing_rule"] = {"not-a-model": "fake/fake-gpt"}
    rp = client.post("/api/providers", json=payload, headers=hdr)
    assert rp.status_code == 200, rp.text
    prov2 = next(x for x in client.get("/api/providers", headers=hdr).json()["data"]
                 if x["platform"] == "fake")
    assert "not-a-model" not in ((prov2.get("extra") or {}).get("model_pricing_rule") or {})
    # 恢复绑定（后续计费断言依赖；只绑有规则的模型——T153 之外的模型不绑 = 免费口径）
    payload["extra"]["model_pricing_rule"] = {m: f"fake/{m}"
                                               for m in (prov2.get("models") or [])
                                               if f"fake/{m}" in T153}
    assert client.post("/api/providers", json=payload, headers=hdr).status_code == 200
    # OpenAI 非流式（fake usage：prompt 11 / completion 7）→ 单次 0.028（按规则计费）
    r = client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr)
    assert r.status_code == 200
    rec = store.recent(1)[0]
    assert rec["status"] == "ok"
    assert rec["cost"] == 0.028
    assert rec["cost_req"] == 0.01 and rec["cost_input"] == 0.011
    assert rec["cost_cache"] == 0.0 and rec["cost_output"] == 0.007
    # Anthropic 流式（prompt 16 / cached 4 / completion 5）→ 单次 0.029，
    # 缓存命中 4K token 按 0.5 元/1K 单算，未缓存输入 12 按 1 元/1K
    r = client.post(f"http://127.0.0.1:{upstream_port}/v1/messages",
                   json={"model": "fakeclaude/fake-claude", "max_tokens": 64, "stream": True,
                         "messages": [{"role": "user", "content": "hi"}]}, headers=hdr)
    assert r.status_code == 200
    rec = store.recent(1)[0]
    assert rec["status"] == "ok" and rec["prompt_tokens"] == 16 and rec["cached_tokens"] == 4
    assert rec["cost"] == 0.029
    assert rec["cost_input"] == 0.012 and rec["cost_cache"] == 0.002 and rec["cost_output"] == 0.005
    # 失败请求 0 费用
    r = client.post(URL, json={"model": "fake/fake-gpt", "fail": "boom"}, headers=hdr)
    assert r.status_code == 400
    rec = store.recent(1)[0]
    assert rec["status"] == "error" and rec["cost"] == 0
    # 未绑定价格的模型免费（v2.1.2 口径：没绑规则 = 不计费，只统计用量）
    r = client.post(URL, json={"model": "fake/fake-gpt-2"}, headers=hdr)
    assert r.status_code == 200 and store.recent(1)[0]["cost"] == 0
    # 清理：清空规则（悬空绑定自动随之清理）
    r = _set_pricing(client, hdr, [])
    assert r.json()["rules"] == []


def test_r154_key_balance_limit(client, hdr, upstream_port):
    """R154：下游 key 余额限额（余额预扣：成功调用扣费，扣成负数后 403 拦截；
    不设余额 = 不限额；充值/取消可恢复；非法值拒绝；403 写审计日志；全入口生效）。"""
    store = client.app.state.store
    URL = f"http://127.0.0.1:{upstream_port}/v1/chat/completions"
    assert _set_pricing(client, hdr, [
        {"model": "fake/fake-gpt", "request_fee": 0.01, "input_per_1k": 1.0,
         "output_per_1k": 1.0}]).status_code == 200
    # 建 key 带余额 0.05（单次调用费用 0.028）
    r = client.post("/api/keys", json={"label": "余额key", "balance": 0.05}, headers=hdr)
    assert r.status_code == 200
    key, kid = r.json()["key"], r.json()["id"]
    assert r.json()["balance"] == 0.05
    h2 = {"Authorization": f"Bearer {key}"}

    def row():
        return [k for k in client.get("/api/keys", headers=hdr).json()["data"]
                if k["id"] == kid][0]

    # 第 1 次：余额非负 → 放行，成功后扣费 0.05-0.028=0.022
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=h2).status_code == 200
    assert row()["balance"] == 0.022 and row()["spent"] == 0.028
    assert row()["balance_exhausted"] is False
    # 第 2 次：0.022 仍 >= 0 放行，扣后 0.022-0.028=-0.006 < 0 → 进入限额态
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=h2).status_code == 200
    assert row()["balance"] == -0.006 and row()["balance_exhausted"] is True
    # 第 3 次：403 限额拦截（提示文案 + 错误码），审计日志有 403 记录
    r = client.post(URL, json={"model": "fake/fake-gpt"}, headers=h2)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "balance_exhausted"
    assert "余额" in r.json()["error"]["message"]
    # 审计日志有 403 记录（按 dkey_id+status 过滤取最新，不依赖「全表最新行」时序——
    # 会话级共享 DB 上前面测试的延迟后台写入可能插队）
    recs = store.recent(50, dkey_ids=[kid], status="error")
    assert recs and recs[-1]["http_status"] == 403 and recs[-1]["dkey_id"] == kid
    # embeddings 入口同样被拦（限额对全部 /v1 计费入口生效）
    r = client.post(f"http://127.0.0.1:{upstream_port}/v1/embeddings",
                    json={"model": "fake/fake-gpt", "input": "x"}, headers=h2)
    assert r.status_code == 403 and r.json()["error"]["code"] == "balance_exhausted"
    # 充值恢复：PATCH balance=10 → 再次放行
    r = client.patch(f"/api/keys/{kid}", json={"balance": 10}, headers=hdr)
    assert r.status_code == 200 and r.json()["balance"] == 10
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=h2).status_code == 200
    # 取消限额（清空余额 → None = 不限额）
    r = client.patch(f"/api/keys/{kid}", json={"balance": ""}, headers=hdr)
    assert r.status_code == 200 and row()["balance"] is None
    # 非法值拒绝：负数 / 非数字
    assert client.post("/api/keys", json={"label": "负余额", "balance": -1},
                       headers=hdr).status_code == 400
    assert client.patch(f"/api/keys/{kid}", json={"balance": "abc"},
                        headers=hdr).status_code == 400
    # 无余额 key（测试基建 key）照常访问，balance 为 null 不受限
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    # 主 key id 用 conftest 的固定 label 精确锁定（不靠「全表最新行」时序）
    main_rows = [k for k in client.get("/api/keys", headers=hdr).json()["data"]
                 if k["label"] == "测试"]
    assert main_rows and all(k["balance"] is None for k in main_rows)
    # 清理
    client.delete(f"/api/keys/{kid}", headers=hdr)
    _set_pricing(client, hdr, [])


def test_r155_cost_stats(client, hdr, upstream_port):
    """R155：费用统计（KPI cost 字段 + /api/stats/cost 曲线：按模型/下游key 分组，
    分项合计与逐请求计费口径一致；未配价格 = 0）。

    注：conftest 的 client/DB 是 session 级共享（前面测试的计费行留在库里），
    金额断言一律用「前后差值」口径，不做绝对值假设。"""
    store = client.app.state.store
    URL = f"http://127.0.0.1:{upstream_port}/v1/chat/completions"
    assert _set_pricing(client, hdr, [
        {"model": "fake/fake-gpt", "request_fee": 0.01, "input_per_1k": 1.0,
         "output_per_1k": 1.0}]).status_code == 200
    # 主测试 key（conftest 建号那把）：API 回显的 key 是打码值，用一笔一次性调用落库后
    # 从最新日志行取 dkey_id 定位（串行测试，最新行必是本次调用）
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    kid = store.recent(1)[0]["dkey_id"]
    assert kid, "主 key 调用未落 dkey_id"
    spent_before = store.key_spends().get(kid, 0.0)
    series_m_before = client.get("/api/stats/cost", params={"group_by": "model"},
                                 headers=hdr).json()
    series_d_before = client.get("/api/stats/cost", params={"group_by": "dkey"},
                                 headers=hdr).json()

    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200

    # KPI：差值 = 0.028*2 = 0.056；字段结构含 5 项费用 + 单请求均值
    p = client.get("/api/stats/period", headers=hdr).json()
    for f in ("cost", "cost_req", "cost_input", "cost_cache", "cost_output",
              "cost_per_request"):
        assert f in p, f
    assert store.key_spends().get(kid, 0.0) - spent_before == pytest.approx(0.056, abs=1e-9)
    assert p["cost"] >= 0.056 - 1e-9      # 绝对值还含前面测试的计费行，只断下界
    # 曲线（按模型分组，差值）：今日行 fake/fake-gpt 与总 cost 均 +0.056
    data = client.get("/api/stats/cost", params={"group_by": "model"}, headers=hdr).json()
    assert data["group_by"] == "model" and "fake/fake-gpt" in data["keys"]
    lb, la = series_m_before["rows"][-1], data["rows"][-1]
    assert round(la["cost"] - lb.get("cost", 0.0), 6) == 0.056
    assert round(la["fake/fake-gpt"] - lb.get("fake/fake-gpt", 0.0), 6) == 0.056
    # 分项合计 == 总费用（图表堆叠口径逐行一致）
    assert la["cost"] == pytest.approx(
        la["cost_req"] + la["cost_input"] + la["cost_cache"] + la["cost_output"], abs=1e-5)
    # 按下游 key 分组（JOIN 标签）：今日 cost 合计差值一致
    data = client.get("/api/stats/cost", params={"group_by": "dkey"}, headers=hdr).json()
    lb_d, la_d = series_d_before["rows"][-1], data["rows"][-1]
    assert round(la_d["cost"] - lb_d.get("cost", 0.0), 6) == 0.056
    # 清空价格后新调用 0 费用（历史 cost 保留在库里，不影响新行）
    _set_pricing(client, hdr, [])
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    assert client.app.state.store.recent(1)[0]["cost"] == 0


def test_r176_second_fee_billing(client, hdr, upstream_port):
    """R176：非文本模型按秒计费（价格表新增 second_fee 元/秒字段）。

    - 视频生成：计费秒数 = 请求体 seconds 字段（fake 视频任务返回 200 任务 JSON）；
    - 音频转写：计费秒数 = 上游响应 usage 时长（fake 回 duration_seconds=30）；
    - TTS：按既有输入费（输入文本计入 prompt_tokens，无新增字段）；
    - 图片：按既有请求费（每次调用一次，元/次）；
    - 计费键 = 客户端请求的模型名（alias 语义不变，同 chat 流）；
    - cost_second 分项进 period()/cost_series（图表堆叠口径 5 分项合计 == 总费用）。

    注：session 级共享 DB，金额断言用前后差值口径（前面测试不留秒费行，秒费可断绝对值）。"""
    import json as _json
    store = client.app.state.store
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "r176gen", "name": "R176 kinds(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid", "trans", "tts", "img"],
        "extra": {"model_kind": {"vid": "video", "trans": "audio_trans",
                                  "tts": "audio_tts", "img": "image"}}})
    assert r.status_code == 200, r.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    rp = _set_pricing(client, hdr, [
        {"model": "r176gen/vid", "second_fee": 0.5},
        {"model": "r176gen/trans", "second_fee": 0.1},
        {"model": "r176gen/tts", "input_per_1k": 1.0},
        {"model": "r176gen/img", "request_fee": 0.3}])
    assert rp.status_code == 200, rp.text
    p0 = client.get("/api/stats/period", headers=hdr).json()
    # 1) 视频：10 秒 × 0.5 元/秒 = 5.0（请求 seconds 计量，usage_detail 留痕）
    rv = client.post("/v1/videos", headers=bh, json={"model": "r176gen/vid", "seconds": 10})
    assert rv.status_code == 200, rv.text
    rec = store.recent(1)[0]
    assert rec["status"] == "ok" and rec["model_alias"] == "r176gen/vid"
    assert rec["cost_second"] == pytest.approx(5.0, abs=1e-6), rec
    assert rec["cost"] == pytest.approx(5.0, abs=1e-6), rec
    assert _json.loads(rec["usage_detail"]) == {"seconds": 10.0, "src": "request"}
    # 2) 转写：fake 响应 usage.duration_seconds=30 → 30 × 0.1 = 3.0
    rt = client.post("/v1/audio", headers=bh, data={"model": "r176gen/trans"},
                     files={"file": ("a.wav", b"RIFFfake", "audio/wav")})
    assert rt.status_code == 200, rt.text
    rec = store.recent(1)[0]
    assert rec["cost_second"] == pytest.approx(3.0, abs=1e-6), rec
    assert _json.loads(rec["usage_detail"]) == {"seconds": 30.0, "src": "response"}
    # 3) TTS：输入文本计入 prompt_tokens → 输入费 1 元/1K；无秒费
    rs = client.post("/v1/audio", headers=bh, json={
        "model": "r176gen/tts", "input": "你好，世界。这是一段 TTS 计费测试文本。"})
    assert rs.status_code == 200, rs.text
    rec = store.recent(1)[0]
    assert rec["prompt_tokens"] > 0, rec
    assert rec["cost_second"] == 0, rec
    assert rec["cost_input"] == pytest.approx(rec["prompt_tokens"] / 1000.0, abs=1e-6), rec
    assert rec["cost"] == pytest.approx(rec["cost_input"], abs=1e-6), rec
    # 4) 图片：请求费 0.3 元/次，与秒费互不干扰
    ri = client.post("/v1/images", headers=bh, json={"model": "r176gen/img", "n": 2})
    assert ri.status_code == 200, ri.text
    rec = store.recent(1)[0]
    assert rec["cost_req"] == pytest.approx(0.3, abs=1e-6), rec
    assert rec["cost_second"] == 0 and rec["cost"] == pytest.approx(0.3, abs=1e-6), rec
    # 5) period()：秒费分项 = 视频 5 + 转写 3（前面测试无秒费行，断绝对值）
    p1 = client.get("/api/stats/period", headers=hdr).json()
    assert p1["cost_second"] - p0.get("cost_second", 0.0) == pytest.approx(8.0, abs=1e-6)
    # 6) cost_series：今日行含 cost_second 分项（5 分项 + 总费用 恒等式扩展位）
    cs = client.get("/api/stats/cost", params={"group_by": "model"}, headers=hdr).json()
    row = cs["rows"][-1]
    assert row["cost_second"] == pytest.approx(8.0, abs=1e-6), row
    # 清理：清空价格（平台留着不影响后续测试——无秒费价格则 0）
    assert _set_pricing(client, hdr, []).status_code == 200


def test_r172_stats_period_today_calendar_day(client, hdr, upstream_port):
    """R172：GET /api/stats/period?today=1 → 日历日口径（今日 00:00 起，概览页「当天费用」等式用）。

    判别样本：ts=滚动 24h 起点与今日 0 点之间中点的计费行（带中点采样、时段无关）——
    落在滚动 24h 内但落在今日 0 点前，
    是两种口径唯一的差别带。today=1 必须排除它，默认滚动口径必须包含它；
    今天的正常调用（ts=now）则两种口径都包含。"""
    from datetime import datetime, timedelta
    store = client.app.state.store
    URL = f"http://127.0.0.1:{upstream_port}/v1/chat/completions"
    # 主 key 落一笔（无价格 cost=0），拿它的 user_id 作为补造行的归属（admin 聚合视图按 user IN(...) 过滤，NULL 用户行不可见）
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    uid = store.recent(1)[0]["user_id"]
    assert uid, "主 key 调用未落 user_id"
    pd0 = client.get("/api/stats/period", params={"days": 1, "today": 1}, headers=hdr).json()
    pr0 = client.get("/api/stats/period", params={"days": 1}, headers=hdr).json()
    # 判别带 = (滚动 24h 起点 now-24h, 今日 00:00)：样本取带中点——时段无关。
    # （原「今日 00:00 - 1h」在 now 处于一天最后一小时时落出滚动窗口，23 点后跑测试必挂）
    _now = datetime.now()
    _today0 = _now.replace(hour=0, minute=0, second=0, microsecond=0)
    ts_before_today = (_today0 - (_today0 - (_now - timedelta(days=1))) / 2
                      ).astimezone().isoformat(timespec="seconds")
    store.record(request_id="r172-backdated", platform="fake", model="fake/r172",
                 prompt_tokens=1000, completion_tokens=500, status="ok",
                 cost=9.9, cost_req=1.0, cost_input=2.0, cost_cache=3.0, cost_output=3.9,
                 user_id=uid, ts=ts_before_today)
    pd1 = client.get("/api/stats/period", params={"days": 1, "today": 1}, headers=hdr).json()
    pr1 = client.get("/api/stats/period", params={"days": 1}, headers=hdr).json()
    # 跨日补造行：今日日历日口径不含（requests 与 cost 不变）
    assert pd1["requests"] == pd0["requests"]
    assert pd1["cost"] == pytest.approx(pd0["cost"], abs=1e-9)
    # 滚动 24h 口径包含（+1 请求 / +9.9 元）
    assert pr1["requests"] == pr0["requests"] + 1
    assert pr1["cost"] == pytest.approx(pr0["cost"] + 9.9, abs=1e-6)
    # 今天的正常调用：两种口径都计入（R155 同价 1 笔 = 0.014 元）
    assert _set_pricing(client, hdr, [
        {"model": "fake/fake-gpt", "request_fee": 0.01, "input_per_1k": 1.0,
         "output_per_1k": 1.0}]).status_code == 200
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    pd2 = client.get("/api/stats/period", params={"days": 1, "today": 1}, headers=hdr).json()
    pr2 = client.get("/api/stats/period", params={"days": 1}, headers=hdr).json()
    # 今天的正常调用：两种口径都计入且金额一致（差值口径，不硬编码 fake 响应的 token 组合）
    delta_today = pd2["cost"] - pd0["cost"]
    assert delta_today > 0, "今日计费调用未计入 today 口径"
    assert pr2["cost"] - pr1["cost"] == pytest.approx(delta_today, abs=1e-6)
    assert pr2["requests"] == pr0["requests"] + 2
    # today=1 响应仍带完整分项字段（前端等式行消费）
    for f in ("cost", "cost_req", "cost_input", "cost_cache", "cost_output",
              "cost_second", "cost_per_request"):
        assert f in pd2, f
    # 分项恒等式（v2.1.1 R176 起含秒费共 5 分项；session 共享库可能有前序测试的秒费行）
    assert pd2["cost"] == pytest.approx(
        pd2["cost_req"] + pd2["cost_input"] + pd2["cost_cache"]
        + pd2["cost_output"] + pd2["cost_second"], abs=1e-6)
    _set_pricing(client, hdr, [])


def test_r181_pricing_rules_binding_and_migration(client, hdr, upstream_port):
    """R181：价格规则（租户隔离）+ 平台模型绑定全链路：

    ① 平台保存带绑定 → 计费按规则；未绑定模型免费；
    ② 绑定指向已删规则 → 400；③ 删规则 → 悬空绑定自动清理（stripped 回显）；
    ④ 旧按模型价格表（_kind=pricing 标记行）首次 reload 自动一次性迁移为
    规则 + 绑定，旧表标记行删除（计费语义不变、存量价格平滑）。"""
    URL = f"http://127.0.0.1:{upstream_port}/v1/chat/completions"
    store = client.app.state.store
    r = client.post("/api/providers", json={
        "platform": "r181plat", "name": "R181", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1",
        "api_keys": ["sk-r181"], "models": ["r181a", "r181b"],
        "extra": {"model_pricing_rule": {"r181a": "fast"}}}, headers=hdr)
    assert r.status_code == 400 and "fast" in r.json()["detail"], r.text  # 规则还没建
    r = client.post("/api/pricing-rules", json={"rules": [
        {"rule": "fast", "input_per_1k": 1.0, "output_per_1k": 2.0}]}, headers=hdr)
    assert r.status_code == 200 and len(r.json()["rules"]) == 1, r.text
    r = client.post("/api/providers", json={
        "platform": "r181plat", "name": "R181", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1",
        "api_keys": ["sk-r181"], "models": ["r181a", "r181b"],
        "extra": {"model_pricing_rule": {"r181a": "fast"}}}, headers=hdr)
    assert r.status_code == 200, r.text
    try:
        # ① 绑定模型按规则计费（fake chat usage：prompt 11 / completion 7）
        rr = client.post(URL, json={"model": "r181plat/r181a"}, headers=hdr)
        assert rr.status_code == 200, rr.text
        rec = store.recent(1)[0]
        assert rec["cost"] == pytest.approx(0.025, abs=1e-6), rec   # 11/1000*1 + 7/1000*2
        # 未绑定模型免费
        rr = client.post(URL, json={"model": "r181plat/r181b"}, headers=hdr)
        assert rr.status_code == 200 and store.recent(1)[0]["cost"] == 0
        # ③ 删规则 → 悬空绑定自动清理（stripped 回显）
        rstrip = client.post("/api/pricing-rules", json={"rules": []}, headers=hdr)
        assert rstrip.status_code == 200 and "r181plat/r181a" in rstrip.json()["stripped"], rstrip.text
        p = next(x for x in client.get("/api/providers", headers=hdr).json()["data"]
                 if x["platform"] == "r181plat")
        assert not ((p.get("extra") or {}).get("model_pricing_rule")), p
        # ④ 旧表自动迁移：直接往租户文件塞 _kind=pricing 标记行 → reload → 规则 + 绑定
        import json as _json
        from app.main import registry as _reg
        treg = _reg.get(1)          # 租户 1（首个管理员）的内层 Registry
        up_file = str(treg.upstreams_file)   # 租户目录内的真实配置（老 config 是认领拷贝）
        rows = _json.loads(open(up_file, encoding="utf-8").read())
        rows = [x for x in rows if not (isinstance(x, dict) and x.get("_kind") in ("pricing", "pricing_rules"))]
        rows.append({"_kind": "pricing", "pricing": {"r181plat/r181b": {"request_fee": 0.3}}})
        with open(up_file, "w", encoding="utf-8") as f:
            _json.dump(rows, f, ensure_ascii=False)
        treg.reload()
        assert "r181plat/r181b" in treg.pricing_rules, treg.pricing_rules
        assert treg.pricing == {}
        p = next(x for x in client.get("/api/providers", headers=hdr).json()["data"]
                 if x["platform"] == "r181plat")
        assert ((p.get("extra") or {}).get("model_pricing_rule") or {}).get("r181b") == "r181plat/r181b", p
        # 迁移后计费语义不变（r181b 请求费 0.3 元/次）
        rr = client.post(URL, json={"model": "r181plat/r181b"}, headers=hdr)
        assert rr.status_code == 200
        rec = store.recent(1)[0]
        assert rec["cost"] == pytest.approx(0.3, abs=1e-6), rec
        # 迁移只触发一次（文件里已无旧表标记行）
        rows2 = _json.loads(open(up_file, encoding="utf-8").read())
        assert not any(isinstance(x, dict) and x.get("_kind") == "pricing" for x in rows2)
        assert any(isinstance(x, dict) and x.get("_kind") == "pricing_rules" for x in rows2)
    finally:
        client.delete("/api/providers/r181plat", headers=hdr)
        _set_pricing(client, hdr, [])


def test_r165_provider_status_toggle(client, hdr, upstream_port):
    """R165：上游平台页状态列点击切换启用/停用（POST /api/providers/{p}/toggle）。

    停用 = 该平台模型立即从下游 /v1/models 清单摘除、网关调用 404；
    重新启用自动恢复；切换只翻 enabled，其余字段（name/base_url/models）原样保留；
    不存在的平台 404。"""
    fake = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
            if p["platform"] == "fake"][0]
    # 注：新平台不能用别家平台的掩码 key（掩码只能还原「本平台已存 key」，跨平台必丢弃——设计如此），
    # 测试用明文 key
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "r165plat", "name": "切换测试", "type": fake["type"],
        "base_url": fake["base_url"], "api_keys": ["sk-r165-up"],
        "models": ["r165-model"], "enabled": True})
    assert r.status_code == 200, r.text

    def ids():
        return [m["id"] for m in
                client.get("/v1/models", headers=hdr).json()["data"]]

    # 初始启用：模型可见
    assert "r165plat/r165-model" in ids()

    # 1) 切停用：enabled=false，模型从清单摘除，网关调用 404
    r = client.post("/api/providers/r165plat/toggle", headers=hdr, json={})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "platform": "r165plat", "enabled": False}
    assert "r165plat/r165-model" not in ids()
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "r165plat/r165-model", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 404, "停用平台的模型应 404"

    # 2) 再切回启用：恢复可见
    r = client.post("/api/providers/r165plat/toggle", headers=hdr, json={})
    assert r.status_code == 200 and r.json()["enabled"] is True
    assert "r165plat/r165-model" in ids()

    # 3) 其余字段原样保留（只翻 enabled）
    p2 = [p for p in client.get("/api/providers", headers=hdr).json()["data"]
          if p["platform"] == "r165plat"][0]
    assert p2["name"] == "切换测试" and p2["base_url"] == fake["base_url"]
    assert p2["models"] == ["r165-model"] and p2["enabled"] is True

    # 4) 不存在的平台 404
    assert client.post("/api/providers/ghostplat/toggle",
                       headers=hdr, json={}).status_code == 404

    # 清理
    client.delete("/api/providers/r165plat", headers=hdr)


# ---------------------------------------------------------------- R174 裸名聚合条目跟随清理（v2.1.0）
def test_r174_aggregate_prune_bare_entries(client, hdr, upstream_port):
    """R174：prune_stale_aggregate_entries 此前对裸名条目无条件保留——声明它的平台
    删模型/删平台后，死条目一直挂在聚合配置里不自愈（运行期 next_aggregate 才跳过，
    全死则 404「没有可用条目」）。现语义：裸名条目同样按「当前是否可解析」清理。

    判别点：
    1) 裸名条目（可解析）可正常保存（宽松语义不变）；
    2) 平台 A 删掉该模型 → scoped 清理，但裸名仍被平台 B 声明 → 不误删；
    3) 平台 B 也删掉 → 裸名不可解析 → 条目清理，聚合丢空随之删除（修复点）；
    4) 平台整体删除 → 只由它声明的裸名条目同样被清理。"""
    base_url = f"http://127.0.0.1:{upstream_port}/v1"
    P1, P2, P3 = "aggr174a", "aggr174b", "aggr174c"

    def entries(name):
        for a in client.get("/api/aggregates", headers=hdr).json()["data"]:
            if a["name"] == name:
                return [e["entry"] for e in a["entries"]]
        return None

    try:
        for p, models in ((P1, ["r174m"]), (P2, ["r174m"]), (P3, ["r174x"])):
            assert client.post("/api/providers", headers=hdr,
                               json={"platform": p, "type": "openai",
                                     "base_url": base_url, "api_keys": ["k174"],
                                     "models": models}).status_code == 200
        # 1) 裸名条目（两平台都声明 r174m）可保存
        assert client.post("/api/aggregates", headers=hdr,
                           json={"name": "E174", "entries": ["r174m"]}).status_code == 200
        assert entries("E174") == ["r174m"]
        # 2) P1 删掉 r174m → scoped 清理（platform=P1）：裸名仍被 P2 声明 → 保留（不误删）
        assert client.post("/api/providers", headers=hdr,
                           json={"platform": P1, "type": "openai", "base_url": base_url,
                                 "api_keys": ["k174"], "models": []}).status_code == 200
        assert entries("E174") == ["r174m"], entries("E174")
        # 3) P2 也删掉 r174m → 裸名不可解析 → 条目清理，聚合丢空删除（R174 修复点）
        assert client.post("/api/providers", headers=hdr,
                           json={"platform": P2, "type": "openai", "base_url": base_url,
                                 "api_keys": ["k174"], "models": []}).status_code == 200
        assert entries("E174") is None, entries("E174")
        # 4) 平台整体删除：只由 P3 声明的裸名 r174x 随平台删除被清理
        assert client.post("/api/aggregates", headers=hdr,
                           json={"name": "F174", "entries": ["r174x"]}).status_code == 200
        assert entries("F174") == ["r174x"]
        assert client.delete(f"/api/providers/{P3}", headers=hdr).status_code == 200
        assert entries("F174") is None, entries("F174")
    finally:
        for p in (P1, P2, P3):
            client.delete(f"/api/providers/{p}", headers=hdr)
        for n in ("E174", "F174"):
            client.delete(f"/api/aggregates/{n}", headers=hdr)


def test_r175_stats_heatmap_today_calendar_day(client, hdr, upstream_port):
    """R175：GET /api/stats/heatmap?days=1&today=1 → 日历日口径（今日 00:00 起，概览页「星期 × 时段」今日 chip 用）。

    判别样本：ts=滚动 24h 起点与今日 0 点之间中点的补造行（带中点采样、时段无关）——落在滚动 24h 内但落在今日 0 点前，
    是两种口径唯一的差别带：滚动 days=1 必须包含它、today=1 必须排除它；
    今天的正常调用（ts=now）则两种口径都包含。"""
    from datetime import datetime, timedelta
    store = client.app.state.store
    URL = f"http://127.0.0.1:{upstream_port}/v1/chat/completions"

    def total(hm):
        return sum(v for row in hm["matrix"] for v in row)

    # 主 key 落一笔（带上 user_id，admin 聚合视图按 user 过滤可见）
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    uid = store.recent(1)[0]["user_id"]
    assert uid, "主 key 调用未落 user_id"
    h0 = client.get("/api/stats/heatmap", params={"days": 1}, headers=hdr).json()
    ht0 = client.get("/api/stats/heatmap", params={"days": 1, "today": 1}, headers=hdr).json()
    assert h0["today"] is False and ht0["today"] is True
    # 判别带 = (滚动 24h 起点 now-24h, 今日 00:00)：样本取带中点——时段无关。
    # （原「今日 00:00 - 1h」在 now 处于一天最后一小时时落出滚动窗口，23 点后跑测试必挂）
    _now = datetime.now()
    _today0 = _now.replace(hour=0, minute=0, second=0, microsecond=0)
    ts_before_today = (_today0 - (_today0 - (_now - timedelta(days=1))) / 2
                      ).astimezone().isoformat(timespec="seconds")
    store.record(request_id="r175-backdated", platform="fake", model="fake/r175",
                 prompt_tokens=10, completion_tokens=10, status="ok",
                 user_id=uid, ts=ts_before_today)
    h1 = client.get("/api/stats/heatmap", params={"days": 1}, headers=hdr).json()
    ht1 = client.get("/api/stats/heatmap", params={"days": 1, "today": 1}, headers=hdr).json()
    # 跨日补造行（昨夜 23:00）：滚动 days=1 含（+1），today=1 日历日口径不含
    assert total(h1) == total(h0) + 1
    assert total(ht1) == total(ht0)
    # 今天的正常调用：两种口径都计入
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200
    h2 = client.get("/api/stats/heatmap", params={"days": 1}, headers=hdr).json()
    ht2 = client.get("/api/stats/heatmap", params={"days": 1, "today": 1}, headers=hdr).json()
    assert total(h2) == total(h1) + 1
    assert total(ht2) == total(ht1) + 1


# ---------------------------------------------------------------- R183 max_tokens 钳制到平台输出上限（v2.1.2）
def test_r183_max_tokens_clamped_by_platform_cap(client, hdr, upstream_port):
    """v2.1.2 R183：extra.model_max_output_tokens 在转发前把客户端 max_tokens /
    max_completion_tokens 钳到上限（精确模型名 + 别名继承 + 低于上限不动）。

    事故背景：Hermes 把 max_tokens 设成上下文窗口（524288），上游 agnes 输出上限
    65536 → 400 "max_tokens exceeds the limit of 65536"，客户端 overflow recovery
    把报错里的 limit 误当上下文窗口写回本地缓存（512k 掉到 65.5k）。
    假上游 m-maxout* 超限真 400，200 即钳制生效；== 上限放行。"""
    from tests import fake_upstream
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r183plat", "name": "R183 fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-maxout"],
        "model_map": {"m-moalias": "m-maxout"},
        "extra": {"model_max_output_tokens": {"m-maxout": 65536}}})
    assert p.status_code == 200, p.text
    msgs = [{"role": "user", "content": "hi"}]
    try:
        def sent_last():
            return [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
        # 1) 精确模型名：524288 → 65536
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r183plat/m-maxout", "messages": msgs, "max_tokens": 524288})
        assert r.status_code == 200, r.text
        assert sent_last()["max_tokens"] == 65536, sent_last()
        # 2) 别名继承目标模型的上限（发上游的是真实模型名）
        r2 = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r183plat/m-moalias", "messages": msgs, "max_tokens": 524288})
        assert r2.status_code == 200, r2.text
        s2 = sent_last()
        assert s2["model"] == "m-maxout" and s2["max_tokens"] == 65536, s2
        # 3) 低于上限不动
        r3 = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r183plat/m-maxout", "messages": msgs, "max_tokens": 4096})
        assert r3.status_code == 200
        assert sent_last()["max_tokens"] == 4096, sent_last()
        # 4) OpenAI 兼容新键 max_completion_tokens 同样钳
        r4 = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r183plat/m-maxout", "messages": msgs, "max_completion_tokens": 131072})
        assert r4.status_code == 200, r4.text
        s4 = sent_last()
        assert s4["max_completion_tokens"] == 65536, s4
    finally:
        client.delete("/api/providers/r183plat", headers=hdr)


def test_r183_wildcard_cap(client, hdr, upstream_port):
    """'*' 通配：一个上限管全平台所有模型；值用数字字符串同样认（R148 体例）。"""
    from tests import fake_upstream
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r183wild", "name": "R183 wild fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["fake-gpt"],
        "extra": {"model_max_output_tokens": {"*": "8192"}}})
    assert p.status_code == 200, p.text
    try:
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r183wild/fake-gpt",
            "messages": [{"role": "user", "content": "hi"}], "max_tokens": 524288})
        assert r.status_code == 200, r.text
        sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
        assert sent["max_tokens"] == 8192, sent
    finally:
        client.delete("/api/providers/r183wild", headers=hdr)


def test_r183_no_cap_behavior_unchanged(client, hdr, upstream_port):
    """未配置 model_max_output_tokens 的平台 → 行为零变化（对照）：
    524288 原样转发，上游 400 直接透传给客户端（即事故前的原始路径）。"""
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r183plain", "name": "R183 plain fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-maxout"]})
    assert p.status_code == 200, p.text
    try:
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r183plain/m-maxout",
            "messages": [{"role": "user", "content": "hi"}], "max_tokens": 524288})
        assert r.status_code == 400, r.text
        assert "exceeds the limit" in r.text, r.text
    finally:
        client.delete("/api/providers/r183plain", headers=hdr)


def test_r183_anthropic_out_fmt_clamped(client, hdr, upstream_port):
    """anthropic 系上游：openai 客户端 → openai_to_anthropic 转换后的 max_tokens 同样钳
    （假 /v1/messages 对 m-maxout* 超限也 400，200 即钳制生效）。"""
    from tests import fake_upstream
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r183anth", "name": "R183 anth fake", "type": "anthropic",
        "base_url": f"http://127.0.0.1:{upstream_port}", "api_keys": ["sk-ak"],
        "models": ["m-maxout-a"],
        "extra": {"model_max_output_tokens": {"m-maxout-a": 65536}}})
    assert p.status_code == 200, p.text
    try:
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r183anth/m-maxout-a",
            "messages": [{"role": "user", "content": "hi"}], "max_tokens": 524288})
        assert r.status_code == 200, r.text
        sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/messages"][-1]["body"]
        assert sent["model"] == "m-maxout-a" and sent["max_tokens"] == 65536, sent
    finally:
        client.delete("/api/providers/r183anth", headers=hdr)


# ---------------------------------------------------------------- R184 relay_reasoning 单请求思考档位
def test_r184_relay_reasoning_override(client, hdr):
    """relay_reasoning：relay 专用载体，单请求覆盖模型级思考档位（平台默认关思考但这一次想开，不用改平台配置）；
    发上游前必须剥掉（官方 OpenAI 收到未知键直接 400）。"""
    from tests import fake_upstream
    base = {"model": "fake/fake-gpt", "messages": [{"role": "user", "content": "hi"}]}

    # 非法值 → 400（文案带字段名与合法值清单）
    r = client.post("/v1/chat/completions", headers=hdr, json={**base, "relay_reasoning": "banana"})
    assert r.status_code == 400, r.text
    assert "relay_reasoning" in r.text, r.text

    # high：覆盖模型级策略（平台默认 auto）→ 上游收到 reasoning_effort=high，载体本身被剥掉
    r = client.post("/v1/chat/completions", headers=hdr, json={**base, "relay_reasoning": "high"})
    assert r.status_code == 200, r.text
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
    assert sent.get("reasoning_effort") == "high", sent
    assert "relay_reasoning" not in sent, "relay 专用载体发上游前必须剥掉"

    # max：线边界兼容——第三方 OpenAI 兼容端点（fake 非 api.openai.com）降级为 high
    r = client.post("/v1/chat/completions", headers=hdr, json={**base, "relay_reasoning": "max"})
    assert r.status_code == 200, r.text
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
    assert sent.get("reasoning_effort") == "high", sent

    # off：写通用 OpenAI 兼容平台的关闭字段 reasoning_effort=none，载体剥掉
    r = client.post("/v1/chat/completions", headers=hdr, json={**base, "relay_reasoning": "off"})
    assert r.status_code == 200, r.text
    sent = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/chat/completions"][-1]["body"]
    assert sent.get("reasoning_effort") == "none", sent
    assert "relay_reasoning" not in sent


# ---------------------------------------------------------------- R185 GBN 窗口重传（v2.1.2）
def test_r185_gbn_truncation_recovered(client, hdr, upstream_port):
    """GBN R185：extra.gbn=true + gbn_window=3：m-trunc1 首次命中截断（无终止事件）→ 整包重传，第二次完整 → 2 命中，
    客户端拿到完整流，窗口内成功记 ok 日志。"""
    from tests import fake_upstream
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r185plat", "name": "R185 GBN fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-trunc1"], "extra": {"gbn": True, "gbn_window": 3}})
    assert p.status_code == 200, p.text
    try:
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r185plat/m-trunc1", "messages": [{"role": "user", "content": "hi"}],
            "stream": True})
        assert r.status_code == 200, r.text
        assert " fake" in r.text, "重传成功应转发完整流"
        hits = [x for x in fake_upstream.RECEIVED
                if x["path"] == "/v1/chat/completions" and x["body"].get("model") == "m-trunc1"]
        assert len(hits) == 2, f"首次截断+第二次完整应 2 命中: {hits}"
        rows = [x for x in client.app.state.store.recent(5)
                if x.get("model") == "m-trunc1" and x.get("status") == "ok"]
        assert rows, "GBN 窗口内成功应记 ok 日志"
    finally:
        client.delete("/api/providers/r185plat", headers=hdr)


def test_r186_gbn_window_exhausted(client, hdr, upstream_port):
    """GBN R186：m-trunca 永远截断 + gbn_window=2 耗尽 → SSE 错误帧带全角括号
    「（GBN 窗口 2 次重传后仍未成功）」，重传失败记 error 日志。"""
    from tests import fake_upstream
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r186plat", "name": "R186 GBN fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-trunca"], "extra": {"gbn": True, "gbn_window": 2}})
    assert p.status_code == 200, p.text
    try:
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r186plat/m-trunca", "messages": [{"role": "user", "content": "hi"}],
            "stream": True})
        assert r.status_code == 200, r.text
        assert "（GBN 窗口 2 次重传后仍未成功）" in r.text, r.text
        hits = [x for x in fake_upstream.RECEIVED
                if x["path"] == "/v1/chat/completions" and x["body"].get("model") == "m-trunca"]
        assert len(hits) == 2, f"窗口 2 = 至多 2 次尝试: {hits}"
        rows = [x for x in client.app.state.store.recent(5)
                if x.get("model") == "m-trunca" and x.get("status") == "error"]
        assert rows, "窗口耗尽重传失败应记 error 日志"
    finally:
        client.delete("/api/providers/r186plat", headers=hdr)


def test_r187_gbn_idle_timeout_retry(client, hdr, upstream_port):
    """GBN R187：m-idle1 首次命中发 2 片后挂 30s → stream_idle_timeout=1.5 读超时触发重传，
    第二次完整：2 命中、elapsed<15s（不能等假上游 30s 挂起）、完整流 + ok 日志。"""
    import time
    from tests import fake_upstream
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r187plat", "name": "R187 GBN fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-idle1"], "extra": {"gbn": True, "stream_idle_timeout": 1.5}})
    assert p.status_code == 200, p.text
    try:
        t0 = time.perf_counter()
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r187plat/m-idle1", "messages": [{"role": "user", "content": "hi"}],
            "stream": True})
        elapsed = time.perf_counter() - t0
        assert r.status_code == 200, r.text
        assert elapsed < 15, f"1.5s 空闲超时应触发重传，不能等 30s 挂起: {elapsed:.1f}s"
        assert " fake" in r.text
        hits = [x for x in fake_upstream.RECEIVED
                if x["path"] == "/v1/chat/completions" and x["body"].get("model") == "m-idle1"]
        assert len(hits) == 2, hits
        rows = [x for x in client.app.state.store.recent(5)
                if x.get("model") == "m-idle1" and x.get("status") == "ok"]
        assert rows
    finally:
        client.delete("/api/providers/r187plat", headers=hdr)


def test_r188_gbn_default_thinking_only(client, hdr, upstream_port):
    """GBN R188：不设 extra.gbn = 仅思考档启用（policy 不在 auto/off，含 relay_reasoning 覆盖后）：
    普通流 m-trunca 1 命中零重传且无 GBN 帧（实时透传）；relay_reasoning=high → 自动 GBN 默认窗口 3 → 3 命中 + 错误帧。"""
    from tests import fake_upstream
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r188plat", "name": "R188 GBN default fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-trunca"]})
    assert p.status_code == 200, p.text
    try:
        base = {"model": "r188plat/m-trunca", "messages": [{"role": "user", "content": "hi"}],
                "stream": True}
        r1 = client.post("/v1/chat/completions", headers=hdr, json=base)
        assert r1.status_code == 200, r1.text
        assert "GBN" not in r1.text, "普通思考档应实时透传，无 GBN 错误帧"
        hits = [x for x in fake_upstream.RECEIVED
                if x["path"] == "/v1/chat/completions" and x["body"].get("model") == "m-trunca"]
        assert len(hits) == 1, f"普通流不应重传: {hits}"
        n_before = len(hits)
        r2 = client.post("/v1/chat/completions", headers=hdr, json={**base, "relay_reasoning": "high"})
        assert r2.status_code == 200, r2.text
        assert "（GBN 窗口 3 次重传后仍未成功）" in r2.text, "relay_reasoning 覆盖应自动 GBN 默认窗口 3"
        hits2 = [x for x in fake_upstream.RECEIVED
                 if x["path"] == "/v1/chat/completions" and x["body"].get("model") == "m-trunca"]
        assert len(hits2) - n_before == 3, f"思考档流 GBN 窗口 3 应 3 命中: {hits2}"
    finally:
        client.delete("/api/providers/r188plat", headers=hdr)

# ---------------------------------------------------------------- R189 视频状态查询落请求日志（v2.1.3）
def test_r189_video_status_queries_logged(client, hdr, upstream_port):
    """R189: GET /v1/videos 状态查询落请求日志（生产反馈：生成视频任务后通过状态查询
    拿到产物链接，日志页却无任何记录——v2.0.0 早期「高频轮询不落日志防刷屏」废止）：

    - 成功（JSON）→ ok 行：output_info 捕获任务状态/进度/产物链接（扁平 Agnes 式顶层
      url、嵌套 content[].url 两种形态都取到），记法与创建端点对称（平台/上游模型/
      客户端模型别名/账号）；只读查询不产生费用：行 cost=0（R181 计价规则不重复收）
    - 上游错误（任务不存在 404）→ error 行（含上游原始报错文本），客户端仍拿 404 透传
    - 非 JSON 200 响应 → ok 行，output_info 回落记 bytes/ct
    - R139 旧断言「GET 成功不落日志」被本条翻转（R139 测试断言已同步更新）"""
    rp = client.post("/api/providers", headers=hdr, json={
        "platform": "r189vid", "name": "R189 视频·扁平状态(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid-r189"],
        "extra": {"model_kind": {"vid-r189": "video"},
                  "videos_status_path": f"http://127.0.0.1:{upstream_port}/r189_video_status"}})
    assert rp.status_code == 200, rp.text
    rp2 = client.post("/api/providers", headers=hdr, json={
        "platform": "r189vid2", "name": "R189 视频·纯文本(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid-r189b"],
        "extra": {"model_kind": {"vid-r189b": "video"},
                  "videos_status_path": f"http://127.0.0.1:{upstream_port}/r189_video_status_plain"}})
    assert rp2.status_code == 200, rp2.text
    rp3 = client.post("/api/providers", headers=hdr, json={
        "platform": "r189vid3", "name": "R189 视频·嵌套状态(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["vid-r189c"],
        "extra": {"model_kind": {"vid-r189c": "video"}}})
    assert rp3.status_code == 200, rp3.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    store = client.app.state.store
    try:
        # ① 扁平 Agnes 式成功 → ok 行（顶层 url 捕获；只读不计费）
        r1 = client.get("/v1/videos", params={"model": "r189vid/vid-r189", "video_id": "t-ok"}, headers=bh)
        assert r1.status_code == 200, r1.text
        rows = store.recent(50, platform="r189vid", model="vid-r189", status="ok")
        assert rows, "R189: 成功状态查询应落 ok 行（日志页有记录）"
        assert "r189-vid.mp4" in (rows[0].get("output_info") or ""), rows[0].get("output_info")
        assert rows[0]["cost"] == 0, "状态查询为只读，不应计费（cost 应为 0）"
        assert rows[0]["model_alias"] == "r189vid/vid-r189", rows[0]
        # ② 上游 404（任务不存在）→ error 行（含上游原始报错），客户端仍拿 404
        r2 = client.get("/v1/videos", params={"model": "r189vid/vid-r189", "video_id": "t-404"}, headers=bh)
        assert r2.status_code == 404, r2.text
        erows = store.recent(50, platform="r189vid", model="vid-r189", status="error")
        assert erows and "task not found" in (erows[0].get("error") or ""), \
            f"R189: 状态查询上游错误应落 error 行（含原始报错）: {[x.get('error') for x in erows[:2]]}"
        assert erows[0]["http_status"] == 404, erows[0]
        # ③ 非 JSON 200 → ok 行（output_info 回落 bytes/ct）
        r3 = client.get("/v1/videos", params={"model": "r189vid2/vid-r189b", "video_id": "t-plain"}, headers=bh)
        assert r3.status_code == 200, r3.text
        rows3 = store.recent(50, platform="r189vid2", model="vid-r189b", status="ok")
        assert rows3 and "text/plain" in (rows3[0].get("output_info") or ""), \
            f"R189: 非 JSON 状态响应应落 ok 行（bytes/ct 回落）: {rows3[:1]}"
        # ④ 嵌套 content[].url（R139 旧约定形态）→ 也捕获到链接
        r4 = client.get("/v1/videos", params={"model": "r189vid3/vid-r189c", "video_id": "t-nest"}, headers=bh)
        assert r4.status_code == 200, r4.text
        rows4 = store.recent(50, platform="r189vid3", model="vid-r189c", status="ok")
        assert rows4 and "vid-out.mp4" in (rows4[0].get("output_info") or ""), \
            f"R189: 嵌套 content[].url 也应捕获到产物链接: {rows4[:1]}"
    finally:
        client.delete("/api/providers/r189vid", headers=hdr)
        client.delete("/api/providers/r189vid2", headers=hdr)
        client.delete("/api/providers/r189vid3", headers=hdr)
# ---------------------------------------------------------------- R190 上游 key 冷却分级（v2.1.3 P0）
def _standalone_reg(*ups):
    """不碰活实例/不读文件：手搓 Registry 只初始化 next_key/report/key_status 用到的状态。"""
    import threading
    from app.registry import Registry
    reg = Registry.__new__(Registry)
    reg._lock = threading.RLock()
    reg._rr = {}
    reg._cooldown = {}
    reg.upstreams = list(ups)
    return reg


def test_r190_cooldown_tiers_by_error_class(client, hdr):
    """R190/P0：冷却按错误分级——401/403 长冷 30min、429 尊重 retry-after(封顶10s)、
    5xx/连接失败指数退避、其他 4xx 不冷却；成功需连击 RELEASE_STREAK 次才彻底解冷。"""
    import time
    from app.registry import Upstream, CD_INVALID, CD_LIMITED, CD_RETRY_AFTER_CAP, CD_EXP_BASE, CD_EXP_CAP, RELEASE_STREAK
    reg = _standalone_reg()
    from app import registry as R

    # _cd_duration 分级定档（纯函数，不碰状态）
    assert R.Registry._cd_duration(401, None, 0)[0] == CD_INVALID
    assert R.Registry._cd_duration(403, None, 0)[0] == CD_INVALID
    assert R.Registry._cd_duration(429, "3", 0)[0] == 3.0          # retry-after=3s
    assert R.Registry._cd_duration(429, "300", 0)[0] == CD_RETRY_AFTER_CAP  # 封顶 10s
    assert R.Registry._cd_duration(429, None, 0)[0] == CD_LIMITED     # 无 retry-after 走基础 60s
    assert R.Registry._cd_duration(500, None, 0)[0] == CD_EXP_BASE    # 500 一级=60s
    assert R.Registry._cd_duration(500, None, 2)[0] == min(CD_EXP_BASE * 4, CD_EXP_CAP)  # 三级=240s
    assert R.Registry._cd_duration(None, None, 0)[0] == CD_EXP_BASE   # 连接失败同 5xx 指数
    assert R.Registry._cd_duration(404, None, 0)[0] == 0.0            # 其他 4xx 不冷却

    up = Upstream.model_validate({"platform": "p", "base_url": "http://x",
                                 "api_keys": ["a", "b"], "key_weights": [1, 1]})
    reg.upstreams = [up]
    now = time.time()
    # 401 → 长冷：deadline 落在 ~30min 区间
    reg.report(up, 0, False, http_status=401)
    e = reg._cooldown[("p", 0)]
    assert 1700 < (e["deadline"] - now) < 1900 and e["last_status"] == 401, e
    # 401 死 key 会被 next_key 跳过（b 可用）
    assert reg.next_key(up)[1] == 1
    # 429 带 retry-after=3 → 冷却 ~3s
    reg.report(up, 1, False, http_status=429, retry_after="3")
    e1 = reg._cooldown[("p", 1)]
    assert 2 < (e1["deadline"] - now) < 4 and e1["last_status"] == 429, e1
    # 成功连击：把 (p,1) 冷却 deadline 拨到过去，验证需 RELEASE_STREAK 次成功才彻底解冷
    reg._cooldown[("p", 1)] = {"deadline": now - 1, "level": 0, "streak": 0, "last_status": 429, "last_at": now}
    reg.report(up, 1, True)
    assert ("p", 1) in reg._cooldown and reg._cooldown[("p", 1)]["streak"] == 1, "一次成功不应彻底解冷"
    reg.report(up, 1, True)
    assert RELEASE_STREAK == 2 and ("p", 1) not in reg._cooldown, "连击达标后应彻底解冷"
    # 其他 4xx（404）不算 key 失败：按健康上报、不写冷却
    reg.report(up, 0, True)   # 先清掉上面 401 的长冷（连击 1 次还不够，直接清状态再验）
    reg._cooldown.pop(("p", 0), None)
    reg.report(up, 0, True)   # 非冷却 key 成功 → 无副作用（不写条目）
    assert ("p", 0) not in reg._cooldown


def test_r191_weighted_round_robin(client, hdr):
    """R191/P1：加权轮询——权重 3:1:1 的 3 key 分布≈60/20/20；全权重 1=纯轮换零回归；
    冷却的高权重 key 出池后剩余按 1:1 重归一。"""
    from collections import Counter
    from app.registry import Upstream
    reg = _standalone_reg()
    up = Upstream.model_validate({"platform": "w", "base_url": "http://x",
                                  "api_keys": ["a", "b", "c"], "key_weights": [3, 1, 1]})
    reg.upstreams = [up]
    c = Counter()
    for _ in range(6000):
        c[reg.next_key(up)[1]] += 1
    tot = sum(c.values())
    r0, r1, r2 = c.get(0, 0) / tot, c.get(1, 0) / tot, c.get(2, 0) / tot
    assert abs(r0 - 0.6) < 0.04, f"权重 3 的 key 应≈60%（实 {r0:.2f}）"
    assert abs(r1 - 0.2) < 0.04 and abs(r2 - 0.2) < 0.04, (r1, r2)

    # 全权重缺省 → 纯轮换（3 key 各 1/3，且相邻调用不重复）
    up2 = Upstream.model_validate({"platform": "rr", "base_url": "http://x", "api_keys": ["x", "y", "z"]})
    c2 = Counter()
    last = None
    for _ in range(300):
        _, i = reg.next_key(up2)
        c2[i] += 1
        assert i != last, "纯轮换相邻两次不应选中同一 key"
        last = i
    assert abs(c2.get(0, 0) / 300 - 1 / 3) < 0.05, c2

    # 冷却高权重 key 出池：a(权重3) 401 长冷后，只剩 b/c 且 1:1
    reg.report(up, 0, False, http_status=401)
    c3 = Counter()
    for _ in range(2000):
        c3[reg.next_key(up)[1]] += 1
    assert c3.get(0, 0) == 0, "冷却中的 key 不应被选中"
    assert abs(c3.get(1, 0) / 2000 - 0.5) < 0.06 and abs(c3.get(2, 0) / 2000 - 0.5) < 0.06, c3


def test_r192_key_health_visible_and_weights_persist(client, hdr, upstream_port):
    """R192/P2 + P1 持久化：① key_status 暴露 last_status/weight/fail_level；
    ② 平台保存 key_weights 走「admin→upsert→Upstream→加密/落盘→热载」整链往返。"""
    from app.registry import Upstream
    from app import registry as R
    reg = _standalone_reg()
    up = Upstream.model_validate({"platform": "h", "base_url": "http://x",
                                  "api_keys": ["a", "b", "c"], "key_weights": [5, 1, 1]})
    reg.upstreams = [up]
    reg.report(up, 1, False, http_status=429)
    reg.report(up, 2, False, http_status=None)   # 连接失败 → last_status=-1
    ks = {x["index"]: x for x in reg.key_status() if x["platform"] == "h"}
    assert ks[0]["cooling"] is False and ks[0]["weight"] == 5, ks[0]
    assert ks[1]["cooling"] is True and ks[1]["last_status"] == 429, ks[1]
    assert ks[2]["last_status"] == -1 and ks[2]["fail_level"] == 1, ks[2]

    # P1 持久化往返：建带权重的平台 → GET 回显权重（含加密路径不丢 key_weights）
    rp = client.post("/api/providers", headers=hdr, json={
        "platform": "r192w", "name": "R192 权重持久", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1",
        "api_keys": ["kA", "kB"], "key_weights": [3, 1], "models": ["r192m"]})
    assert rp.status_code == 200, rp.text
    try:
        got = next((p for p in client.get("/api/providers", headers=hdr).json()["data"]
                     if p["platform"] == "r192w"), None)
        assert got is not None, "平台应能查到"
        assert got.get("key_weights") == [3, 1], f"key_weights 应整链往返，实 {got.get('key_weights')}"
        assert got.get("api_keys") and len(got["api_keys"]) == 2, "两 key 都在"
    finally:
        client.delete("/api/providers/r192w", headers=hdr)


def test_r194_cost_series_model_only_group(client, hdr, upstream_port):
    """R194：「每日费用」维度跟随「聚合明细」下拉——cost_series 新增 model_only
    （裸模型名，与 summary「按模型」同口径；聚合明细 8 个维度里 day/format
    不适用费用，由前端回落 total，后端未知组保持回落 platform 不变）。"""
    URL = f"http://127.0.0.1:{upstream_port}/v1/chat/completions"
    assert _set_pricing(client, hdr, [
        {"model": "fake/fake-gpt", "request_fee": 0.01, "input_per_1k": 1.0,
         "output_per_1k": 1.0}]).status_code == 200
    assert client.post(URL, json={"model": "fake/fake-gpt"}, headers=hdr).status_code == 200

    m = client.get("/api/stats/cost", params={"group_by": "model"}, headers=hdr).json()
    m_only = client.get("/api/stats/cost", params={"group_by": "model_only"}, headers=hdr).json()
    # 正断言口径（共享库有历史行，负断言会被无关数据污染）：
    assert "fake/fake-gpt" in m["keys"], m["keys"]          # model 组 = 平台/模型 拼接
    assert "fake-gpt" in m_only["keys"], m_only["keys"]      # model_only 组 = 裸模型名
    assert m_only["group_by"] == "model_only" and len(m_only["rows"]) == len(m["rows"])


def test_r195_usage_calendar_range(client, hdr, upstream_port):
    """R195：用量统计页日历区间筛选——/api/stats/{summary,series,cost,period,
    latency,mix,errors,export.csv} 接受日级 from/to（YYYY-MM-DD，两端含，优先于 days；
    边界体例同日志 _ts_boundary：from 当天 00:00:00 起、to 当天 23:59:59 止）；
    series/cost/latency 桶序锚点从 now 改锚 from 日；导出文件名带区间。"""
    from datetime import datetime, timedelta
    store = client.app.state.store
    now = datetime.now()
    d2 = (now - timedelta(days=2)).strftime("%Y-%m-%d")
    d1 = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    today = now.strftime("%Y-%m-%d")
    # 时区 offset 后缀（"+08:00"）——与存储的 ts 体例（ISO+offset）一致；
    # 勿用 f"{tzinfo}"（Windows 上 str(tzinfo)=本地化时区名「中国标准时间」，
    # 破坏字符串边界比较，23:59:59 行会假丢）
    tzs = now.astimezone().isoformat()[-6:]
    # 独立账号（tenant 视角隔离共享库数据；共享库持久，email 可能已存在 → 400 也放行）
    EMAIL = "r195@cal.local"
    client.post("/api/users", headers=hdr, json={"email": EMAIL, "password": "r195-password"})
    u = next(x for x in store.list_users() if x["email"] == EMAIL)
    uid = u["id"]
    # 4 行：d2 当天 00:00:00（起边界）+ d2 23:59:59（止边界）+ d1 + 今天
    store.record(user_id=uid, platform="cal", model="cal-a", status="ok",
                 ts=f"{d2}T00:00:00{tzs}", prompt_tokens=10, completion_tokens=5)
    store.record(user_id=uid, platform="cal", model="cal-a", status="ok",
                 ts=f"{d2}T23:59:59{tzs}", prompt_tokens=10, completion_tokens=5)
    store.record(user_id=uid, platform="cal", model="cal-b", status="ok",
                 ts=f"{d1}T09:00:00{tzs}", prompt_tokens=1, completion_tokens=1)
    store.record(user_id=uid, platform="cal", model="cal-b", status="ok",
                 ts=now.astimezone().isoformat(timespec="seconds"),
                 prompt_tokens=3, completion_tokens=1)   # 今天 4 tokens > d1 的 2（消平局，day 组序可断言）

    def q(path, **params):
        params["tenant"] = uid
        r = client.get(path, params=params, headers=hdr)
        assert r.status_code == 200, (path, r.status_code, r.text)
        return r

    # 1) 缺省（days=30）：4 行全在 30 天窗口内
    p_all = q("/api/stats/period").json()
    assert p_all["requests"] == 4, p_all
    # 2) from=d2&to=d2 两端含：00:00:00 与 23:59:59 两行都计入（边界体例直证）
    assert q("/api/stats/period", **{"from": d2, "to": d2}).json()["requests"] == 2
    # 3) 只有 from：无上界 → d1 + 今天
    assert q("/api/stats/period", **{"from": d1}).json()["requests"] == 2
    # 4) 只有 to：下界回落 days=30 → 4 行
    assert q("/api/stats/period", **{"to": today}).json()["requests"] == 4
    # 5) 起止倒挂：SQL 空集
    assert q("/api/stats/period", **{"from": today, "to": d2}).json()["requests"] == 0
    # 6) series/cost/latency 桶序锚 from 日（非 now）
    assert q("/api/stats/series", **{"from": d2, "to": d2}).json()["days"] == [d2]
    assert q("/api/stats/cost", **{"from": d1, "to": today}).json()["days"] == [d1, today]
    assert q("/api/stats/latency", **{"from": d2, "to": today}).json()["days"] == [d2, d1, today]
    # 7) summary 聚合只含区间内行
    s = q("/api/stats/summary", group_by="platform", **{"from": d2, "to": d2}).json()
    assert s["data"][0]["requests"] == 2 and s["data"][0]["k"] == "cal"
    sd = q("/api/stats/summary", group_by="day", **{"from": d1, "to": today}).json()
    # day 组按 total_tokens DESC：今天 4 > d1 2 → 序 [today, d1]
    assert [r["k"] for r in sd["data"]] == [today, d1]
    # 8) mix / errors 可带区间（200 且结构不变）
    assert "by_in_format" in q("/api/stats/mix", **{"from": d2, "to": d2}).json()
    assert isinstance(q("/api/stats/errors", **{"from": d2, "to": d2}).json()["data"], list)
    # 9) 导出 CSV：自定义区间文件名带区间；缺省保持 N 天体例
    assert "relay-usage-" in q("/api/stats/export.csv", **{"from": d2, "to": d2}).headers[
        "content-disposition"]
    assert "relay-usage-30d.csv" in q("/api/stats/export.csv").headers["content-disposition"]


# ---------------------------------------------------------------------------
# R202：compose 内置 PG sidecar 编排（with-postgres profile；缺省 sqlite 路径零影响）
# ---------------------------------------------------------------------------
def test_r202_compose_pg_sidecar():
    """R202：docker-compose.yaml 的 PG sidecar 结构与 .env.example 透传齐备（结构断言，零新依赖）。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    text = (root / "docker-compose.yaml").read_text(encoding="utf-8")
    for anchor in (
        "postgres:18",
        "with-postgres",
        "POSTGRES_DB: llmrelay",
        "pg_isready",
        "./pgdata:/var/lib/postgresql/data",
        "RELAY_DB_BACKEND: ${RELAY_DB_BACKEND:-sqlite}",
        "RELAY_PG_DSN: ${RELAY_PG_DSN:-}",
        "POSTGRES_PASSWORD: ${RELAY_PG_PASSWORD:-relay}",
        "condition: service_healthy",
    ):
        assert anchor in text, f"docker-compose.yaml 缺 {anchor!r}"
    env = (root / ".env.example").read_text(encoding="utf-8")
    assert "RELAY_PG_PASSWORD" in env


# ---------------------------------------------------------------- R203 邮件链接基址：base_path 拼接 + mail.base_url 覆盖
def test_r203_email_link_base_path_and_override(client, monkeypatch):
    """v2.2.1 R203（生产反转子路径 502 根因场景）：

    邮箱确认链接基址 = 请求源 + base_path（request.base_url 只有 scheme://host/，
    子路径前缀必须补 base_path，否则落域名根被 catch-all 吞）；
    settings.json `mail.base_url` 显式公网地址优先（去尾斜杠、热生效）。
    """
    import app.mailer as _M
    import app.config as _C

    captured = {}

    def _cap(store, to_email, link, *a, **k):
        captured["link"] = link
        return {"mode": "log", "ok": True, "error": ""}

    monkeypatch.setattr(_M, "send_verification_email", _cap)
    monkeypatch.setattr(_C, "get_mail_base_url", lambda: "")

    # 1) base_path 缺省（空）：链接以请求源为基址（行为不变，向后兼容）
    r = client.post("/api/auth/register",
                    json={"email": "r203a@test.local", "password": "r203-password"})
    assert r.status_code == 200, r.text
    assert r.json().get("pending") is True
    assert captured["link"].startswith("http://testserver/api/auth/verify-email?t=")

    # 2) base_path=/llmrelay（反转子目录部署）：链接必须拼上子路径前缀
    monkeypatch.setattr(_C, "get_base_path", lambda: "/llmrelay")
    r = client.post("/api/auth/register",
                    json={"email": "r203b@test.local", "password": "r203-password"})
    assert r.json().get("pending") is True
    assert captured["link"].startswith("http://testserver/llmrelay/api/auth/verify-email?t=")

    # 3) mail.base_url 显式覆盖（含尾斜杠也归一）：优先于「请求源 + base_path」
    monkeypatch.setattr(_C, "get_mail_base_url", lambda: "https://relay.example.com/llmrelay/")
    r = client.post("/api/auth/register",
                    json={"email": "r203c@test.local", "password": "r203-password"})
    assert captured["link"].startswith("https://relay.example.com/llmrelay/api/auth/verify-email?t=")


# ---------------------------------------------------------------- R204 账号表跟随顶部账号视角筛选
def test_r204_users_tab_follows_tenant_filter():
    """v2.2.1 R204（用户报 bug：账号页筛选后仍显示全部租户账号）：

    顶部账号视角选择器（S.tenant：单/多 id 收窄）在账号管理页生效——
    renderUsers 按 tmSelectedIds() 过滤表行；缺省「只看我的数据」（""）与
    「全部账号（汇总）」（"all"）保持全量列表（两态 tmSelectedIds 回 []）。
    结构性断言（前端无独立测试框架，同 R202 体例）+ 隔离实例浏览器实测。
    """
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    html = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    for anchor in (
        "const sel = tmSelectedIds();",
        "const shown = sel.length ? all.filter(u => sel.indexOf(String(u.id)) >= 0) : all;",
        "const rows = shown.map(u => `<tr>",
        "${shown.length ? `<table>",
        "当前视角下没有账号",
    ):
        assert anchor in html, f"index.html 缺 R204 账号视角筛选接线 {anchor!r}"


# ---------------------------------------------------------------- R205 数据生命周期（日志保留期 + 会话清理）
def test_r205_log_retention_and_session_purge(client, hdr):
    """v2.2.2 R205（数据生命周期）：settings.json `log.retention_days`（缺省 0 = 永久保留）；
    >0 时后台 _lifecycle_loop ≤24h 批量清一次过期请求日志，每小时顺手清过期会话。

    行为：prune_old_requests 按批删 ts<cutoff 行（不误删新行、返回总数、幂等）；
    purge_expired_sessions 只删过期会话；/api/settings/log-retention 保存+校验（400/403）；
    /api/settings 回显 log_retention_days。结构：main.py _lifecycle_loop 挂进 lifespan、
    index.html「数据保留」行 + saveRetention。
    """
    from datetime import datetime, timedelta
    from pathlib import Path
    import app.config as C
    from app import auth as A
    from app.main import store

    now = datetime.now().astimezone()

    def iso(days_ago: float) -> str:
        return (now - timedelta(days=days_ago)).isoformat(timespec="seconds")

    # 1) prune：3 条 8 天前旧行 + 2 条当前新行，cutoff = 7 天前 → 旧标记行必删、新行不误删。
    #    注意：共享会话 DB 上其他测试可能有更早的回插样本行——只断言标记行命运，不断绝对数。
    for i in range(3):
        store.record(request_id=f"r205-old-{i}", ts=iso(8), platform="fake", model="fake-gpt")
    for i in range(2):
        store.record(request_id=f"r205-new-{i}", ts=now.isoformat(timespec="seconds"),
                     platform="fake", model="fake-gpt")
    cutoff = iso(7)
    assert store.prune_old_requests(cutoff, batch=2) >= 3, "3 条旧标记行应按批删完"
    ids = [r[0] for r in store._conn.execute(
        "SELECT request_id FROM requests WHERE request_id LIKE 'r205-%'").fetchall()]
    assert "r205-old-0" not in ids and "r205-old-2" not in ids, "过期行应被删"
    assert "r205-new-0" in ids and "r205-new-1" in ids, "cutoff 之后的新行不能误删"
    assert store.prune_old_requests(cutoff) == 0, "幂等：再清一次应 0 行"

    # 1b) 批量语义（独立区段：2020 年区没有任何其他测试样本）：5 旧行 batch=2 → 恰好删 5、3 批
    y2020 = datetime(2020, 1, 1, tzinfo=now.tzinfo).isoformat(timespec="seconds")
    for i in range(5):
        store.record(request_id=f"r205-batch-{i}", ts=y2020, platform="fake", model="fake-gpt")
    assert store.prune_old_requests(
        datetime(2020, 6, 1, tzinfo=now.tzinfo).isoformat(timespec="seconds"), batch=2) == 5, \
        "2020 区 5 行按 batch=2 应恰好 3 批删完、总数 5"

    # 2) 会话清理：过期删、未过期留
    admin = store.first_admin()
    store.create_session(admin["id"], "r205-sess-expired", iso(1))     # 1 天前过期
    store.create_session(admin["id"], "r205-sess-live", iso(-1))       # 1 天后过期
    store.purge_expired_sessions()
    toks = [r[0] for r in store._conn.execute("SELECT token FROM sessions").fetchall()]
    assert "r205-sess-expired" not in toks and "r205-sess-live" in toks

    # 3) 设置端点：保存 + 回显 + 校验（改完还原，不污染共享配置）
    old = C.get_log_retention_days()
    assert old == 0, "测试环境缺省应为 0（永久保留）"
    try:
        assert client.get("/api/settings", headers=hdr).json()["log_retention_days"] == old
        r = client.post("/api/settings/log-retention", headers=hdr, json={"days": 30})
        assert r.status_code == 200, r.text
        assert r.json()["log_retention_days"] == 30
        assert C.get_log_retention_days() == 30, "保存后热读取立即生效"
        r = client.post("/api/settings/log-retention", headers=hdr, json={"days": 0})
        assert r.json()["log_retention_days"] == 0
        assert client.post("/api/settings/log-retention", headers=hdr,
                           json={"days": -1}).status_code == 400, "负数须 400"
        assert client.post("/api/settings/log-retention", headers=hdr,
                           json={"days": "abc"}).status_code == 400, "非整数须 400"
    finally:
        C.set_log_retention_days(old)

    # 4) 非管理员 403（建临时普通账号走会话 cookie）
    store.create_user("r205-user@test.local", A.hash_password("r205-password"), role="user")
    r = client.post("/api/auth/login", json={"email": "r205-user@test.local",
                                              "password": "r205-password"})
    assert r.status_code == 200
    cb = {"relay_session": r.cookies.get("relay_session")}
    assert client.post("/api/settings/log-retention", cookies=cb,
                       json={"days": 5}).status_code == 403, "普通账号不能改保留期"

    # 5) 结构锚点：lifespan 挂后台任务 + 前端数据保留行
    main_src = (Path(__file__).resolve().parent.parent / "app" / "main.py").read_text(encoding="utf-8")
    assert "_lifecycle_loop" in main_src and "prune_old_requests" in main_src, "main.py 缺生命周期任务接线"
    html = (Path(__file__).resolve().parent.parent / "app" / "static" / "index.html").read_text(encoding="utf-8")
    for anchor in ('id="retDays"', "/api/settings/log-retention", "saveRetention"):
        assert anchor in html, f"index.html 缺 R205 数据保留行 {anchor!r}"


# ---------------------------------------------------------------- R206 登录防爆破
def test_r206_login_bruteforce_guard(client):
    """v2.2.2 R206（登录防爆破）：源 IP + 邮箱双维度滑动窗口失败计数
    （15min 内 10 次 → 锁 30min），锁定期内一律 429（正确密码也拒）；成功清零邮箱维度；
    统一话术「邮箱或密码不对」不泄露账号存在性；meta 计数键由生命周期任务卫生清理。

    测试用 monkeypatch 缩阈值加速；finally 清掉全部 login_fail:* 计数（含 testclient IP 维度），
    不污染共享会话/后续测试。
    """
    import json as _json
    import time as _time
    from pathlib import Path
    from app import auth as A
    from app.main import store

    old_max = A.LOGIN_FAIL_MAX
    root = Path(__file__).resolve().parent.parent
    try:
        # 1) 双维度计数与锁定（阈值临时缩到 3）
        A.LOGIN_FAIL_MAX = 3
        email = "r206-brute@test.local"
        for _ in range(2):
            A.login_register_failure(store, "9.9.9.9", email)
        assert A.login_lock_remaining(store, "9.9.9.9", email) == 0, "未达阈值不应锁"
        A.login_register_failure(store, "9.9.9.9", email)      # 第 3 次 → 双维度锁定
        assert A.login_lock_remaining(store, "9.9.9.9", email) > 0, "达阈值应锁定"
        assert A.login_lock_remaining(store, "8.8.8.8", email) > 0, "邮箱维度与 IP 独立"
        A.LOGIN_FAIL_MAX = old_max

        # 2) 成功清零：计数在 → 清零 → meta 键消失
        email2 = "r206-count@test.local"
        A.login_register_failure(store, "7.7.7.7", email2)
        assert store.get_meta(A.LOGIN_FAIL_META_PREFIX + email2), "失败应计数"
        A.login_clear_failures(store, email2)
        assert store.get_meta(A.LOGIN_FAIL_META_PREFIX + email2) is None, "成功应清零"

        # 3) 窗口过期重置：MAX-1 次后把 window_start 推老 16min → 下次从 1 重计、不锁
        email3 = "r206-win@test.local"
        key3 = A.LOGIN_FAIL_META_PREFIX + email3
        for _ in range(A.LOGIN_FAIL_MAX - 1):
            A.login_register_failure(store, "6.6.6.6", email3)
        e = _json.loads(store.get_meta(key3))
        e["window_start"] = _time.time() - (A.LOGIN_FAIL_WINDOW_S + 60)
        store.set_meta(key3, _json.dumps(e))
        A.login_register_failure(store, "6.6.6.6", email3)
        e2 = _json.loads(store.get_meta(key3))
        assert e2["n"] == 1 and int(e2.get("lock_until", 0)) == 0, "窗口过期应重计不锁"

        # 4) API 层：统一话术 + 锁定 429（正确密码也拒）
        email_u = "r206-user@test.local"
        store.create_user(email_u, A.hash_password("r206-password"), role="user")
        r1 = client.post("/api/auth/login", json={"email": "r206-nosuch@test.local", "password": "***"})
        r2 = client.post("/api/auth/login", json={"email": email_u, "password": "***"})
        assert r1.status_code == 401 and r2.status_code == 401
        assert r1.json()["detail"] == r2.json()["detail"] == "邮箱或密码不对", "统一话术不泄露账号存在性"
        # 直接把该邮箱维度置为锁定（不锤 testclient IP 维度，防污染后续测试）
        for _ in range(2):
            A.login_register_failure(store, "0.0.0.0", email_u)
        key_u = A.LOGIN_FAIL_META_PREFIX + email_u
        e = _json.loads(store.get_meta(key_u) or "{}")
        e["lock_until"] = _time.time() + 600
        store.set_meta(key_u, _json.dumps(e))
        r3 = client.post("/api/auth/login", json={"email": email_u, "password": "***"})
        assert r3.status_code == 429 and "锁定" in r3.json()["detail"], "锁定期正确密码也须拒"

        # 5) meta 卫生清理：ts 老 24h 删、新鲜的留
        key_old = A.LOGIN_FAIL_META_PREFIX + "r206-stale"
        key_fresh = A.LOGIN_FAIL_META_PREFIX + "r206-fresh"
        store.set_meta(key_old, _json.dumps({"ts": _time.time() - 90000}))
        store.set_meta(key_fresh, _json.dumps({"ts": _time.time()}))
        n = store.purge_meta_prefix(A.LOGIN_FAIL_META_PREFIX, 86400)
        assert n >= 1, "超龄计数应被清"
        assert store.get_meta(key_old) is None and store.get_meta(key_fresh), "只清超龄键"

        # 6) 结构锚点
        admin_src = (root / "app" / "admin.py").read_text(encoding="utf-8")
        assert "login_lock_remaining(store, ip, email_l)" in admin_src, "admin.py 缺 R206 登录守卫接线"
        main_src = (root / "app" / "main.py").read_text(encoding="utf-8")
        assert 'purge_meta_prefix("login_fail:"' in main_src, "main.py 缺 R206 meta 卫生清理接线"
    finally:
        A.LOGIN_FAIL_MAX = old_max
        store.purge_meta_prefix(A.LOGIN_FAIL_META_PREFIX, 0)      # 清掉本测试全部计数（含 testclient IP 维度）


# ---------------------------------------------------------------- R208 租户视角组合索引
def test_r208_tenant_composite_index():
    """v2.2.2 R208：租户视角收窄（WHERE dkey_id IN (…) AND ts 范围）组合索引 idx_req_dkey_ts——
    sqlite/PG 两侧同建（sqlite 在 _migrate 启动幂等补建；PG 在 pg_base_ddl 新建 DDL + _migrate
    存量库补建，PG 活体断言在 opt-in 套件 test_db_postgres）。hermetic 侧验：共享测试库上索引
    列序 + EXPLAIN 收窄查询走组合索引 + 结构锚点（db.py 两处 DDL）。"""
    from pathlib import Path
    from app.main import store

    backend = getattr(store, "backend", "sqlite")
    if backend == "postgres":
        # PG 侧：pg_indexes 断言组合索引存在（PRAGMA/EXPLAIN QUERY PLAN 是 sqlite 专属语法）
        rows = store._conn.execute(
            "SELECT indexdef FROM pg_indexes WHERE tablename = 'requests' "
            "AND indexname = 'idx_req_dkey_ts'").fetchall()
        assert rows, "PG 缺 idx_req_dkey_ts 组合索引"
        assert "dkey_id" in str(rows[0][0]) and "ts" in str(rows[0][0]), \
            f"PG 索引定义不对：{rows[0][0]}"
    else:
        # 1) sqlite 侧索引存在且列序 = (dkey_id, ts)
        cols = [r[2] for r in store._conn.execute("PRAGMA index_info('idx_req_dkey_ts')").fetchall()]
        assert cols == ["dkey_id", "ts"], f"组合索引列序不对：{cols}"
        # 2) 收窄查询走组合索引（EXPLAIN QUERY PLAN 实测）
        plan = " | ".join(str(r[3]) for r in store._conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM requests WHERE dkey_id = 1 AND ts >= '2026-01-01'"
        ).fetchall())
        assert "idx_req_dkey_ts" in plan, f"收窄查询未走组合索引：{plan}"

    # 3) 结构锚点：PG 侧 DDL 两处（pg_base_ddl 列表 + _migrate 补建）同建
    db_src = (Path(__file__).resolve().parent.parent / "app" / "db.py").read_text(encoding="utf-8")
    assert db_src.count("idx_req_dkey_ts ON requests (dkey_id, ts)") >= 2, "db.py 缺 PG 侧组合索引 DDL"


# ---------------------------------------------------------------- R209 /api/health 运行容量指标
def test_r209_health_runtime_metrics(client, hdr):
    """v2.2.2 R209：/api/health 增 runtime 容量块——uptime（config.STARTED_AT 基准）、在途中转请求
    数（Gateway.inflight_guard 计数，单条+聚合同池）、httpx 池容量（POOL_MAIN/POOL_PROXY 常量）、
    requests 行数 / 会话数 / 日志保留期（与 R205 联动）。OPS §2 容量评估量化依据。

    行为：runtime 字段齐全 + 在途数读活计数器（置位回显再还原）+ requests_rows 与存储层一致 +
    一次真实中转后在途归零；结构：admin.py runtime 块 + gateway inflight_guard 包裹两入口。"""
    from pathlib import Path
    from app.main import gw, store
    import app.config as C

    # 1) 字段齐全
    r = client.get("/api/health", headers=hdr)
    assert r.status_code == 200, r.text
    rt = r.json()["runtime"]
    for k in ("uptime_s", "in_flight", "pools", "requests_rows", "sessions", "log_retention_days"):
        assert k in rt, f"runtime 缺字段 {k}"
    assert rt["uptime_s"] >= 0
    # 池容量回显须与 gateway 常量一致（admin 引用同一常量，防漂移）
    from app import gateway as G
    assert rt["pools"]["main"] == G.POOL_MAIN and rt["pools"]["proxy_per_platform"] == G.POOL_PROXY
    assert rt["requests_rows"] == store.count_requests(), "requests_rows 与存储层一致"
    assert rt["log_retention_days"] == C.get_log_retention_days(), "保留期与 R205 配置联动"

    # 2) 在途数读活计数器：置位 → /health 回显 → 还原（同一 gw 实例，main 与 admin 共享）
    saved = gw._in_flight
    gw._in_flight = saved + 3
    try:
        assert client.get("/api/health", headers=hdr).json()["runtime"]["in_flight"] == saved + 3, \
            "in_flight 应读 Gateway 活计数器"
    finally:
        gw._in_flight = saved

    # 3) 真实中转一次（failover 无关）：请求前后在途归零、假上游收到请求
    from tests import fake_upstream
    fake_upstream.RECEIVED.clear()
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/gpt-cheap", "stream": False,
        "messages": [{"role": "user", "content": "r209"}]})
    assert r.status_code == 200, r.text
    assert any(x["path"] == "/v1/chat/completions" for x in fake_upstream.RECEIVED), "假上游应收到"
    assert gw._in_flight == saved, "完成后在途计数须归零"

    # 4) 结构锚点：两入口都有在途包裹（单条 relay + 聚合 relay_aggregate）
    root = Path(__file__).resolve().parent.parent
    gw_src = (root / "app" / "gateway.py").read_text(encoding="utf-8")
    for anchor in ("inflight_guard", "async def relay_aggregate", "async def _relay_impl",
                   "async def _relay_aggregate_impl"):
        assert anchor in gw_src, f"gateway.py 缺 R209 锚点 {anchor!r}"


def test_r210_platform_key_status_badge(client, hdr):
    """v2.2.2 R210：/api/providers 行附逐 key 健康快照（key_status，与 api_keys 下标对齐），
    平台页 API Key 列每个脱敏 key 后直显状态徽章；徽章只读，选 key 仍走 next_key 分级冷却。"""
    from app.main import store, tenants
    from app.registry import RELEASE_STREAK
    from pathlib import Path

    # 共享 client 的 cookie 可能残留前序用例登录的普通用户（current_user 优先 cookie）——
    # 会把 hdr 鉴权的写端点导向别的租户 registry（本仓回归加固先例：R207 撤案前同款坑）。
    # 租户相关断言前必须先清干净，保证 POST/GET 落在 first_admin 的 reg 上。
    client.cookies.clear()

    reg = tenants.get(store.first_admin()["id"])
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "p210", "name": "R210 测试", "type": "openai",
        "base_url": "https://example.com/v1", "api_keys": ["sk-r210-a", "sk-r210-b"],
        "models": ["m1"]})
    assert r.status_code == 200, r.text
    up = reg.find("p210")
    assert up is not None, "测试平台应已登记"

    def row():
        rr = client.get("/api/providers", headers=hdr)
        assert rr.status_code == 200, rr.text
        return [p for p in rr.json()["data"] if p["platform"] == "p210"][0]

    try:
        # 1) key_status 与 2 个 key 一一对齐（idx 0/1），无失败记录 = 不冷却
        p = row()
        ks = p.get("key_status")
        assert isinstance(ks, list) and len(ks) == 2, "key_status 必须与 2 个 key 对齐"
        assert [e["index"] for e in ks] == [0, 1]
        assert [e["cooling"] for e in ks] == [False, False]
        assert p["api_keys"][0] != "sk-r210-a", "列表里的 key 不能是明文"

        # 2) key 0 报 429 → cooling=True（剩余时长/失败码可见），key 1 不受影响（冷却按 key 隔离）
        reg.report(up, 0, False, http_status=429)
        ks = row()["key_status"]
        assert ks[0]["cooling"] is True and ks[0]["last_status"] == 429 and ks[0]["cooldown_left_s"] > 0, ks[0]
        assert ks[1]["cooling"] is False, "冷却必须按 key 隔离"

        # 3) key 1 报 401 → 失效长冷（CD_INVALID 30min 档）
        reg.report(up, 1, False, http_status=401)
        ks = row()["key_status"]
        assert ks[1]["cooling"] is True and ks[1]["last_status"] == 401 and ks[1]["cooldown_left_s"] > 1700, ks[1]

        # 4) 连击 RELEASE_STREAK 次成功 → 彻底解冷，快照回「正常」
        for _ in range(RELEASE_STREAK):
            reg.report(up, 0, True)
        assert row()["key_status"][0]["cooling"] is False, "连击解冷后 key_status 应不冷却"

        # 5) 结构锚点：后端 row["key_status"] + 前端徽章函数与逐 key 对齐渲染
        root = Path(__file__).resolve().parent.parent
        admin_src = (root / "app" / "admin.py").read_text(encoding="utf-8")
        html_src = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
        assert 'row["key_status"]' in admin_src, "admin.py 缺 R210 后端锚点"
        for anchor in ("function keyStatusBadge(", "(p.key_status || [])[i]"):
            assert anchor in html_src, f"index.html 缺 R210 锚点 {anchor!r}"
    finally:
        client.delete("/api/providers/p210", headers=hdr)
        for i in (0, 1):
            reg._cooldown.pop(("p210", i), None)


# ---------------------------------------------------------------- R211 地域地图世界视图（v2.2.3）
def test_r211_regions_world_view(client, hdr, monkeypatch):
    """v2.2.3 R211：概览「地域访问地图」双视图（世界默认/中国可切）后端与前端锚点。

    - geoip.resolve 的境外分支带 iso（ISO a2 国码）；
    - /api/stats/regions：data 每条带 iso（world=a2 / cn 统一 "CN" / 其余 null）；
      cities 改按 kind 各 Top30 配额（原全局 Top50 会被国内城市挤掉境外城市热点）；
    - index.html：regView 默认 "world" + 视图切换/国家下钻 + WORLD_GEO 内嵌数据可解析。"""
    import json as _json
    from pathlib import Path

    import app.geoip as G
    import app.ip2xdb

    # 1) resolve 境外分支带 iso（FakeReader 体例，同 R178/R179）
    class FakeReader:
        def get(self, ip):
            if ip == "8.8.8.8":
                return {"country": {"iso_code": "US", "names": {"en": "United States"}},
                        "subdivisions": []}
            return None

    monkeypatch.setattr(G, "_load", lambda: FakeReader())
    monkeypatch.setattr(G, "_load_cn", lambda: None)
    monkeypatch.setattr(app.ip2xdb, "query", lambda ip: "0|0|0|0|0")
    r = G.resolve("8.8.8.8")
    assert r is not None, "境外段应有 mmdb 记录（FakeReader）"
    assert r["kind"] == "world" and r["region"] == "美国" and r.get("iso") == "US", r

    # 2) /api/stats/regions：iso 透传 + cn 统一 "CN" + cities 分桶 Top30 配额
    store = client.app.state.store
    uid = store.first_admin()["id"]
    for i in range(31):  # 31 个国内城市（>30 → 配额截断）；i=0 记 2 次必入选
        for _ in range(2 if i == 0 else 1):
            store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                         client_ip=f"r211-cn-{i}", prompt_tokens=1, completion_tokens=1)
    for i in range(31):  # 31 个境外城市（US/JP 交替）
        for _ in range(2 if i == 0 else 1):
            store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                         client_ip=f"r211-w-{i}", prompt_tokens=1, completion_tokens=1)
    store.record(platform="fake", model="fake-gpt", status="ok", user_id=uid,
                 client_ip="r211-lan", prompt_tokens=1, completion_tokens=1)

    def fake_resolve(ip):
        if ip.startswith("r211-cn-"):
            i = int(ip.rsplit("-", 1)[1])
            return {"kind": "cn", "region": "四川", "city": f"R211城{i}",
                    "city_zh": f"R211城{i}", "lat": 30.0 + i * 0.1, "lon": 104.0 + i * 0.1}
        if ip.startswith("r211-w-"):
            i = int(ip.rsplit("-", 1)[1])
            zh, iso = (("美国", "US") if i % 2 == 0 else ("日本", "JP"))
            return {"kind": "world", "region": zh, "iso": iso, "city": f"R211City{i}",
                    "city_zh": f"R211City{i}", "lat": 40.0 + i * 0.1, "lon": -74.0 + i * 0.1}
        if ip == "r211-lan":
            return {"kind": "local", "region": "局域网/代理出口"}
        return {"kind": "unknown", "region": "未知"}

    monkeypatch.setattr(G, "available", lambda: True)
    monkeypatch.setattr(G, "resolve", fake_resolve)
    j = client.get("/api/stats/regions?range=today", headers=hdr).json()
    assert j["db"] == "ok"
    assert all("iso" in d for d in j["data"]), "data 每条必须带 iso 字段"
    by = {(d["kind"], d["region"]): d for d in j["data"]}
    assert by[("cn", "四川")]["iso"] == "CN", "cn 桶 iso 统一 CN（xdb 派生桶无 iso 也归 CN）"
    assert by[("world", "美国")]["iso"] == "US" and by[("world", "日本")]["iso"] == "JP"
    assert by[("local", "局域网/代理出口")]["iso"] is None

    per_kind: dict = {}
    for c in j["cities"]:
        per_kind.setdefault(c["kind"], []).append(c)
    assert len(per_kind.get("cn", [])) == 30, "cn 城市配额 Top30（31 个应截断）"
    assert len(per_kind.get("world", [])) == 30, "world 城市配额 Top30（31 个应截断）"
    assert "R211城0" in [c["name"] for c in per_kind["cn"]], "次数最高的国内城市必入选"
    assert "R211City0" in [c["name"] for c in per_kind["world"]], "次数最高的境外城市必入选"

    # 3) 前端结构锚点 + WORLD_GEO 内嵌数据完整性（index.html）
    root = Path(__file__).resolve().parent.parent
    html = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    for anchor in ('regView: "world"', "regionMapWorldHtml", "regionMapChinaHtml",
                   "pickCountry(", "ovRegView(", "const barRow = ",
                   'viewBox="0 0 1000 500"', "const WORLD_GEO = {"):
        assert anchor in html, f"index.html 缺 R211 锚点 {anchor!r}"
    body = html.split("const WORLD_GEO = ", 1)[1].split(";\n", 1)[0]
    geo = _json.loads(body)
    assert len(geo) >= 170, "WORLD_GEO 国家数异常"
    for a2 in ("CN", "US", "JP", "GB", "RU"):
        assert a2 in geo and geo[a2]["zh"] and geo[a2]["p"], f"WORLD_GEO 缺 {a2} 或无多边形"
    assert geo["CN"]["zh"] == "中国"
# ---------------------------------------------------------------- R223 demo 页租户门禁（v2.2.6）helper
def _r223_open_live_demo(client, hdr, monkeypatch):
    """v2.2.6 R223：/v1/live WS 测试到达模型/计费门禁的前置——demo 页租户门禁默认全关
    （租户未勾选 live + 全局开关关 → WS 在模型门禁前即以 4403 demo_disabled 关闭，
    到不了 fake 上游）。此处勾选租户 demo 页（写 registry，租户文件热重载）+ 临时开全局
    开关（monkeypatch 自动还原 config.DEMO_ENABLED 模块态）。"""
    from app import config
    from app.main import tenants
    uid = client.get("/api/settings", headers=hdr).json()["user"]["id"]
    tenants.get(uid).save_demo_pages(["live"])
    monkeypatch.setattr(config, "DEMO_ENABLED", set(config.DEMO_ENABLED) | {"live"})


# ---------------------------------------------------------------- R212 /v1/live WebSocket 透传中继
@pytest.fixture()
def fake_live(monkeypatch):
    """v2.2.3 R212：进程内假 Google Live 上游（aiohttp web ws，零网络 hermetic）。
    连接即回 setupComplete（带它看到的 ?key=，验 key 钉定），之后逐帧回显 {"echo": <原帧>}。
    monkeypatch 把 RELAY_LIVE_WS_URL 指到它（app/live.py 连接时才读 env）。"""
    import asyncio
    import threading
    import aiohttp
    from aiohttp import web
    try:
        from aiohttp import WSMsg  # aiohttp <= 3.13
    except ImportError:  # aiohttp 3.14+：WSMsg 改名 WSMsgType
        from aiohttp import WSMsgType as WSMsg
    from types import SimpleNamespace
    from tests.conftest import _free_port, _wait_port

    recs: list[dict] = []
    port = _free_port()
    app = web.Application()

    async def _ws(request):
        key = request.query.get("key") or ""
        rec = {"key": key, "msgs": []}
        recs.append(rec)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"setupComplete": {"saw_key": key}})
        try:
            async for msg in ws:
                if msg.type == WSMsg.TEXT:
                    rec["msgs"].append(msg.data)
                    await ws.send_json({"echo": msg.data})
                elif msg.type == WSMsg.CLOSE:
                    break
        except Exception:
            pass
        return ws

    app.router.add_get("/live", _ws)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_port(port, 10.0), "假 Live 上游没起来"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{port}/live")
    yield SimpleNamespace(recs=recs, port=port)
    loop.call_soon_threadsafe(loop.stop)
    th.join(timeout=5)
    loop.run_until_complete(runner.cleanup())
    loop.close()


def test_r212_live_ws_bridge(client, hdr, fake_live, monkeypatch, upstream_port):
    """v2.2.3 R212：/v1/live 透传中继——鉴权/路由/key 钉定/双向桥接/失败路径/
    空闲超时 + live 类型探测跳过与自动回填 + chat 端点 400 指路。

    starlette 1.x TestClient ws 会话为上下文管理器：__enter__ 会消费服务端第一帧
    （正常会话 = fake 的 setupComplete，连接失败 = JSON 错误帧）——key 钉定断言改看
    fake 上游收到的 ?key=（fixture recs 记录），与 setupComplete 内容等价。"""
    from starlette.websockets import WebSocketDisconnect
    from tests import fake_upstream
    from app.main import store, tenants

    client.cookies.clear()  # R210 先例：租户写必须落在 first_admin 租户
    _r223_open_live_demo(client, hdr, monkeypatch)   # v2.2.6 R223：live WS 前置过 demo 页租户门禁

    LIVE_M = "gemini-2.5-flash-native-audio-preview-12-2025"
    # 1) 平台：Google Live（base_url 命中 is_gemini_family）+ 类型标注 live/embedding
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "glive", "name": "R212 Live", "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_keys": ["sk-" + "live-a", "sk-live-b"],
        "models": [LIVE_M, "gchat", "emb-r212"],
        "extra": {"model_kind": {LIVE_M: "live", "emb-r212": "embedding"}}})
    assert r.status_code == 200, r.text
    dk = client.post("/api/keys", headers=hdr, json={"label": "r212 live"}).json()["key"]
    KQ = "ke" + "y="  # R212：查询串运行时拼装（写管道会把 key=<插值>/sk-<样> 脱敏成 ***，仓库先例）
    def live_url(model: str, kv: str | None = None, platform: str = "") -> str:
        u = "/v1/live?model=" + model
        if kv is not None:
            u += "&" + KQ + kv
        if platform:
            u += "&platform=" + platform
        return u


    def expect_close(url: str, want_code: int):
        with pytest.raises(WebSocketDisconnect) as e:
            with client.websocket_connect(url):
                pass
        assert e.value.code == want_code, (url, e.value.code, e.value.reason)

    # 2) 正常会话：鉴权 → 路由 → key 钉定 → 双向桥接。
    #    帧序（starlette 1.x TestClient：__enter__ 只消费 accept 消息，不消费数据帧）：
    #    第一数据帧 = fake 的 setupComplete（带它看到的 ?key= → key 钉定直接断言）；
    #    发客户端 Setup 帧后，fake 回显 {"echo": <原帧>}（双向桥接断言）。
    with client.websocket_connect(live_url(LIVE_M, dk)) as ws:
        setup = json.loads(ws.receive_text())
        assert "setupComplete" in setup, f"第一数据帧应为 fake 上游 setupComplete：{setup}"
        assert setup["setupComplete"]["saw_key"] in ("sk-live-a", "sk-live-b"), \
            "key 钉定：上游连接必须带平台 key 之一（?key=）"
        my_frame = json.dumps({"setup": {"model": LIVE_M, "audioConfig": {"sampleRate": 16000}}})
        ws.send_text(my_frame)
        echo = json.loads(ws.receive_text())
        # c2u 把 setup.model 改写为 models/<up_model>（去 llmrelay 平台前缀，R213 补(2)）——回显是改写后的帧
        _rw = json.loads(my_frame)
        _rw["setup"]["model"] = "models/" + LIVE_M
        assert echo["echo"] == json.dumps(_rw, ensure_ascii=False), \
            "客户端 setup 帧经 c2u 改写 setup.model（加 models/ 前缀）后由 fake 上游回显（双向桥接）"
    assert any(LIVE_M in m for m in fake_live.recs[0]["msgs"]), "客户端帧应到达 fake 上游"

    # 3) 鉴权失败：无 key / 错 key → 4401
    expect_close(f"/v1/live?model={LIVE_M}", 4401)
    expect_close(live_url(LIVE_M, "sk-" + "bad"), 4401)  # 错 key

    # 4) 路由失败：未登记模型 → 4404；类型/平台门禁 → 4406；缺 ?model → 4400
    expect_close(live_url("not-exist", dk), 4404)
    expect_close(live_url("emb-r212", dk), 4406)
    expect_close(live_url("fake-gpt", dk, platform="fake"), 4406)
    expect_close("/v1/live?" + KQ + dk, 4400)  # 缺 ?model

    # 5) 上游连接失败：指向死端口 → 先发 JSON 错误帧（第一数据帧可读），再 1011 关闭
    from tests.conftest import _free_port
    dead = _free_port()
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{dead}/live")
    with client.websocket_connect(live_url(LIVE_M, dk)) as wse:
        err = json.loads(wse.receive_text())
        assert err["error"]["code"] == "relay_connect_failed", err
        with pytest.raises(WebSocketDisconnect) as e:
            wse.receive_text()
    assert e.value.code == 1011, "上游连不上必须 1011 关闭"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{fake_live.port}/live")

    # 6) 空闲超时：RELAY_LIVE_IDLE_TIMEOUT_S=2，无帧 >2s → 主动关（reason 含「空闲超时」）
    monkeypatch.setenv("RELAY_LIVE_IDLE_TIMEOUT_S", "2")
    with client.websocket_connect(live_url(LIVE_M, dk)) as wsi:
        wsi.receive_text()  # 第一数据帧：fake 的 setupComplete
        with pytest.raises(WebSocketDisconnect) as e:
            wsi.receive_text()
    assert "空闲超时" in (e.value.reason or ""), e.value.reason

    # 7) 探测：live 类型不探测不误删（与 embedding 误删同款坑），类型自动回填（显式标注 + 名字签名）
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "fakelive", "name": "R212 假 Live", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1",
        "api_keys": ["sk-fl"],
        "models": ["live-annotated", "gemini-2.5-flash-native-audio-latest"],
        "extra": {"model_kind": {"live-annotated": "live"}}})
    assert r2.status_code == 200, r2.text
    fake_upstream.RECEIVED.clear()
    rp = client.post("/api/providers/fakelive/probe", headers=hdr, json={})
    assert rp.status_code == 200, rp.text
    done = rp.json()
    assert done["kept"] == ["live-annotated", "gemini-2.5-flash-native-audio-latest"], done
    assert done["removed"] == [], "live 模型不能被探测误删"
    assert sorted(done["gen_kind_set"]) == ["gemini-2.5-flash-native-audio-latest", "live-annotated"], "gen_kind_set = 本轮回填类型的模型名清单（live 两个都识别到）"
    pings = [j["body"].get("model") for j in fake_upstream.RECEIVED
             if j["path"].endswith("/chat/completions")]
    assert "live-annotated" not in pings and "gemini-2.5-flash-native-audio-latest" not in pings, \
        "live 模型不应发 chat 探测帧"
    reg = tenants.get(store.first_admin()["id"])
    km = (reg.find("fakelive").extra or {}).get("model_kind") or {}
    assert km.get("gemini-2.5-flash-native-audio-latest") == "live", "名字签名自动回填 model_kind"

    # 8) chat 端点指路：live 模型误入 /v1/chat/completions → 400 提示 /v1/live（不发网络请求）
    fake_upstream.RECEIVED.clear()
    rc = client.post("/v1/chat/completions",
                     headers={"authorization": f"Bearer {dk}"},
                     json={"model": LIVE_M, "messages": [{"role": "user", "content": "hi"}]})
    assert rc.status_code == 400, rc.text
    assert "/v1/live" in rc.text, "400 报错应指路 /v1/live WebSocket 端点"


def test_r213_live_billing(client, hdr, monkeypatch):
    """v2.2.3 R213：/v1/live 会话按绑定价格规则原样计费（token 取上游 usageMetadata 会话级累计
    + 会话时长秒费，5 字段全算、非写死「只按秒」），写 in_format=live 请求行 + 原子扣减下游 key
    余额；未绑定规则的 live 模型 = 免费 0 费用只统计。usageMetadata 解析不影响透传。"""
    import asyncio
    import threading
    import time
    from contextlib import suppress
    from aiohttp import web
    from starlette.websockets import WebSocketDisconnect
    from app.main import store
    from tests.conftest import _free_port, _wait_port

    client.cookies.clear()  # R210 先例：租户写落在 first_admin 租户
    _r223_open_live_demo(client, hdr, monkeypatch)   # v2.2.6 R223：live WS 前置过 demo 页租户门禁

    LIVE_M = "gemini-2.5-flash-native-audio-213"
    LIVE_FREE = "gemini-2.5-flash-native-audio-213-free"
    PROMPT, CAND, CACHED = 500, 200, 100

    # 记录测试前价格规则（POST 全量覆盖，finally 恢复避免洗掉别的测试的规则）
    pre_rules = client.get("/api/pricing-rules", headers=hdr).json().get("rules") or []

    # --- 假 Live 上游：回 setupComplete + 一条 usageMetadata（会话级累计），之后回显并保持连接 ---
    port = _free_port()
    app = web.Application()

    async def _ws(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"setupComplete": {}})
        await ws.send_json({"usageMetadata": {
            "promptTokenCount": PROMPT, "candidatesTokenCount": CAND,
            "cachedContentTokenCount": CACHED, "totalTokenCount": PROMPT + CAND}})
        # 上游主动关：u2c 收 ConnectionClosed → bridge 完成 → 触发计费。
        # （starlette TestClient 的客户端 disconnect 不驱动 bridge，生产 uvicorn 下三条路都行；
        #   测试用最可靠的「上游关闭」这条。）
        await ws.close()
        return ws

    app.router.add_get("/live", _ws)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_port(port, 10.0), "假 Live 上游没起来"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{port}/live")

    def _stop_fake():
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=5)
        loop.run_until_complete(runner.cleanup())
        loop.close()

    # --- 价格规则（输入/输出/缓存 + 秒费）；带上 pre_rules 避免全量覆盖洗掉既有规则 ---
    # （须先建规则，provider 的 model_pricing_rule 绑定会校验规则存在）
    rr = client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules + [
        {"rule": "live-213", "request_fee": 0, "input_per_1k": 0.01,
         "cache_hit_per_1k": 0.005, "output_per_1k": 0.02, "second_fee": 0.001}]})
    assert rr.status_code == 200, rr.text

    # --- 平台（gemini 家族）+ 两个 live 模型（LIVE_M 绑规则、LIVE_FREE 不绑） ---
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "glive213", "name": "R213 Live", "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_keys": ["sk-213"], "models": [LIVE_M, LIVE_FREE],
        "extra": {"model_kind": {LIVE_M: "live", LIVE_FREE: "live"},
                  "model_pricing_rule": {LIVE_M: "live-213"}}})
    assert r.status_code == 200, r.text

    # --- 带余额的下游 key ---
    k = client.post("/api/keys", headers=hdr, json={"label": "r213", "balance": 10.0})
    assert k.status_code == 200, k.text
    dk, kid = k.json()["key"], k.json()["id"]
    KQ = "ke" + "y="  # 脱敏器陷阱先例：查询串运行时拼装

    def run_session(model) -> bool:
        """连一次 live 会话，读到 usageMetadata 帧（= 桥已捕获）后断开 → 触发结算。"""
        url = f"/v1/live?model={model}&" + KQ + dk
        saw = False
        with client.websocket_connect(url) as ws:
            for _ in range(4):
                try:
                    frame = ws.receive_text()
                except WebSocketDisconnect:
                    break
                if "usageMetadata" in frame:
                    saw = True
                    break
        return saw

    def live_row_for(dkey_id, alias):
        for x in store.recent(50):
            if x.get("in_format") == "live" and x.get("dkey_id") == dkey_id \
                    and x.get("model_alias") == alias:
                return x
        return None

    def await_row(alias, tries=50):
        for _ in range(tries):
            row = live_row_for(kid, alias)
            if row:
                return row
            time.sleep(0.05)
        return live_row_for(kid, alias)

    try:
        # 1) 绑规则的 live 模型 → 按 5 字段计费 + 扣余额
        bal0 = store.get_api_key(kid)["balance"]
        assert bal0 is not None
        assert run_session(LIVE_M), "假上游应回 usageMetadata 帧"
        row = await_row(LIVE_M)
        assert row, "会话结束应写一条 in_format=live 请求行"
        assert row["prompt_tokens"] == PROMPT and row["completion_tokens"] == CAND, \
            f"token 数应取上游 usageMetadata：{row['prompt_tokens']}/{row['completion_tokens']}"
        assert row["cached_tokens"] == CACHED
        cin = round((PROMPT - CACHED) / 1000 * 0.01, 6)     # 未缓存输入 400
        cout = round(CAND / 1000 * 0.02, 6)
        ccache = round(CACHED / 1000 * 0.005, 6)
        assert abs(row["cost_input"] - cin) < 1e-9, (row["cost_input"], cin)
        assert abs(row["cost_output"] - cout) < 1e-9, (row["cost_output"], cout)
        assert abs(row["cost_cache"] - ccache) < 1e-9, (row["cost_cache"], ccache)
        assert row["cost_second"] >= 0, "秒费 = 会话时长 × 0.001（非负）"
        assert abs(row["cost"] - (row["cost_req"] + row["cost_input"] + row["cost_cache"]
                                  + row["cost_output"] + row["cost_second"])) < 1e-9, \
            "分项合计须等于总费用"
        assert row["cost"] >= cin + cout, "总费用至少含 token 部分"
        bal1 = store.get_api_key(kid)["balance"]
        assert abs((bal0 - bal1) - row["cost"]) < 1e-6, (bal0, bal1, row["cost"])
        assert bal1 < bal0, "扣费后余额应下降"

        # 2) 不绑规则的 live 模型 → 免费 0 费用只统计（不扣余额）
        bal_pre = store.get_api_key(kid)["balance"]
        assert run_session(LIVE_FREE)
        row2 = await_row(LIVE_FREE)
        assert row2, "未绑定规则的会话也写 in_format=live 行（免费只统计）"
        assert row2["cost"] == 0, "未绑定价格规则 = 免费 0 费用"
        bal_post = store.get_api_key(kid)["balance"]
        assert abs(bal_pre - bal_post) < 1e-9, "免费会话不扣余额"
    finally:
        _stop_fake()
        with suppress(Exception):
            client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules})
            client.delete("/api/providers/glive213", headers=hdr)
            client.delete(f"/api/keys/{kid}", headers=hdr)


def test_r213_live_entry_gates(client, hdr, monkeypatch):
    """v2.2.3 R213 补：/v1/live 入口两道门禁同 chat 端点：
    - 余额<0 → 4403 balance_exhausted（写 403 审计行）
    - 模型绑定越界 → 4403 model_not_bound（写 403 审计行）"""
    import asyncio
    import json as _json
    import threading
    import time
    from contextlib import suppress
    from aiohttp import web
    from starlette.websockets import WebSocketDisconnect
    from app.main import store
    from tests.conftest import _free_port, _wait_port

    client.cookies.clear()
    _r223_open_live_demo(client, hdr, monkeypatch)   # v2.2.6 R223：live WS 前置过 demo 页租户门禁

    LIVE_M = "gemini-2.5-flash-native-audio-213g"
    LIVE_FREE = "gemini-2.5-flash-native-audio-213g-free"
    PROV = "glive213g"

    # 记录测试前价格规则（finally 恢复）
    pre_rules = client.get("/api/pricing-rules", headers=hdr).json().get("rules") or []

    # --- 假 Live 上游：只接受连接，回 setupComplete，然后挂住（门禁未拦截时测试会超时失败） ---
    port = _free_port()
    app = web.Application()

    async def _ws(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"setupComplete": {}})
        await asyncio.Event().wait()
        return ws

    app.router.add_get("/live", _ws)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_port(port, 10.0), "假 Live 上游没起来"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{port}/live")

    def _stop_fake():
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=5)
        loop.run_until_complete(runner.cleanup())
        loop.close()

    # --- 价格规则（给 LIVE_M 绑，LIVE_FREE 不绑）---
    client.post("/api/pricing-rules", headers=hdr, json={
        "rules": pre_rules + [{
            "rule": "live-213g", "request_fee": 0, "input_per_1k": 0.01,
            "cache_hit_per_1k": 0.005, "output_per_1k": 0.02, "second_fee": 0.001
        }]})

    # --- 平台 + 两个 live 模型（LIVE_M 绑规则、LIVE_FREE 不绑）---
    r = client.post("/api/providers", headers=hdr, json={
        "platform": PROV, "name": "R213 Live Gates", "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_keys": ["sk-213g"], "models": [LIVE_M, LIVE_FREE],
        "extra": {
            "model_kind": {LIVE_M: "live", LIVE_FREE: "live"},
            "model_pricing_rule": {LIVE_M: "live-213g"}
        }})
    assert r.status_code == 200, r.text

    KQ = "ke" + "y="

    def expect_rejected(model, key):
        """连 /v1/live，断言被门禁拒绝（4403）；error 帧可能因 TestClient 时序读不到，不再强求。"""
        url = f"/v1/live?model={model}&" + KQ + key
        try:
            with client.websocket_connect(url) as ws:
                _ = ws.receive_text()  # 可能拿到 error 帧，也可能直接抛 WebSocketDisconnect
        except WebSocketDisconnect as e:
            assert e.code == 4403, f"预期 4403（门禁拒绝），实际 {e.code}"
            return
        except Exception as e:
            if "setupComplete" in str(e):
                raise AssertionError(f"门禁失效：本应被拒却连上上游 {e}")
            raise

    def _find_audit(dkey_id):
        for x in store.recent(20):
            if x.get("in_format") == "live" and x.get("status") == "error" \
                    and x.get("http_status") == 403 and x.get("dkey_id") == dkey_id:
                return x
        return None

    # ===== 1) 余额门禁：key 余额扣成负数 → 拒连 =====
    k = client.post("/api/keys", headers=hdr, json={"label": "r213neg", "balance": 0.01})
    assert k.status_code == 200, k.text
    dk_neg, kid_neg = k.json()["key"], k.json()["id"]
    store.charge_key(kid_neg, 1.0)  # 余额变 -0.99

    expect_rejected(LIVE_M, dk_neg)

    bal_audit = _find_audit(kid_neg)
    assert bal_audit, "余额门禁应写一条 403 审计行"
    assert "[balance_exhausted]" in bal_audit.get("error", ""), bal_audit

    # ===== 2) 模型绑定门禁：key 只绑 LIVE_FREE，连 LIVE_M → 拒连 =====
    k2 = client.post("/api/keys", headers=hdr, json={"label": "r213bind", "models": [LIVE_FREE]})
    assert k2.status_code == 200, k2.text
    dk_bind, kid_bind = k2.json()["key"], k2.json()["id"]

    expect_rejected(LIVE_M, dk_bind)

    bind_audit = _find_audit(kid_bind)
    assert bind_audit, "绑定门禁应写一条 403 审计行"
    assert "[model_not_bound]" in bind_audit.get("error", ""), bind_audit

    # 清理
    _stop_fake()
    with suppress(Exception):
        client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules})
        client.delete(f"/api/providers/{PROV}", headers=hdr)
        client.delete(f"/api/keys/{kid_neg}", headers=hdr)
        client.delete(f"/api/keys/{kid_bind}", headers=hdr)


def test_r213_live_setup_model_rewrite(client, hdr, monkeypatch):
    """v2.2.3 R213 补(2)：c2u 把 Google Live setup.model 改写为 `models/<真实上游模型名>`——
    客户端可用 llmrelay 全名（平台/模型）连 ?model=（过路由/绑定门禁），但转发给上游的
    setup.model 去掉 llmrelay 平台前缀，Google 不再回 'models/平台/模型 is not found'（1008）。"""
    import asyncio
    import json as _json
    import threading
    import time
    from contextlib import suppress
    from aiohttp import web
    from starlette.websockets import WebSocketDisconnect
    from app.main import store
    from tests.conftest import _free_port, _wait_port

    client.cookies.clear()
    _r223_open_live_demo(client, hdr, monkeypatch)   # v2.2.6 R223：live WS 前置过 demo 页租户门禁

    LIVE_M = "gemini-x-214"
    PROV = "glive214"
    seen = {"setup_frames": []}

    port = _free_port()
    app = web.Application()

    async def _ws(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # 收第一帧（客户端经中继转来的 setup，已被 c2u 改写），记录后回 setupComplete 并关闭
        try:
            raw = await ws.receive_str()
            try:
                seen["setup_frames"].append(_json.loads(raw))
            except Exception:
                pass
        except Exception:
            pass
        await ws.send_json({"setupComplete": {}})
        await ws.close()
        return ws

    app.router.add_get("/live", _ws)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_port(port, 10.0), "假 Live 上游没起来"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{port}/live")

    def _stop_fake():
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=5)
        loop.run_until_complete(runner.cleanup())
        loop.close()

    # 平台（gemini 家族 base_url 才过 live 门禁）+ live 模型
    r = client.post("/api/providers", headers=hdr, json={
        "platform": PROV, "name": "R214 setup-rewrite", "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_keys": ["sk-214"], "models": [LIVE_M],
        "extra": {"model_kind": {LIVE_M: "live"}}})
    assert r.status_code == 200, r.text

    k = client.post("/api/keys", headers=hdr, json={"label": "r214"})
    assert k.status_code == 200, k.text
    dk, kid = k.json()["key"], k.json()["id"]
    KQ = "ke" + "y="

    try:
        # 客户端连 ?model=全名（平台/模型），setup 里塞「带平台前缀」的模型名（模拟 bug 输入）
        url = f"/v1/live?model={PROV}/{LIVE_M}&" + KQ + dk
        with client.websocket_connect(url) as ws:
            ws.send_text(_json.dumps({
                "setup": {"model": f"models/{PROV}/{LIVE_M}",
                          "generationConfig": {"responseModalities": ["AUDIO"]}}}))
            for _ in range(6):
                try:
                    frame = ws.receive_text()
                except WebSocketDisconnect:
                    break
                if "setupComplete" in frame:
                    break
        # 假上游收到的 setup.model 应被改写为 models/<裸 up_model>（去平台前缀）
        assert seen["setup_frames"], "上游未收到任何帧"
        setup_sent = None
        for f in seen["setup_frames"]:
            if isinstance(f, dict) and isinstance(f.get("setup"), dict):
                setup_sent = f["setup"].get("model")
                break
        assert setup_sent == f"models/{LIVE_M}", (
            f"setup.model 应被改写为 models/{LIVE_M}（去 {PROV}/ 平台前缀），实际 {setup_sent!r}")
    finally:
        _stop_fake()
        with suppress(Exception):
            client.delete(f"/api/providers/{PROV}", headers=hdr)
            client.delete(f"/api/keys/{kid}", headers=hdr)


def test_r213_live_turn_billing(client, hdr, monkeypatch):
    """v2.2.3 R213 补(3)：Live 按轮计费——每次 generationComplete/turnComplete 记一条 in_format=live
    行（增量 token + 轮内时长×秒费，5 维度全算），所有轮之和 = 整场总用量，中途断连也结算已完成轮。"""
    import asyncio
    import json as _json
    import threading
    import time
    from contextlib import suppress
    from aiohttp import web
    from starlette.websockets import WebSocketDisconnect
    from app.main import store
    from tests.conftest import _free_port, _wait_port

    client.cookies.clear()
    _r223_open_live_demo(client, hdr, monkeypatch)   # v2.2.6 R223：live WS 前置过 demo 页租户门禁

    LIVE_M = "gemini-2.5-flash-native-audio-215"
    PROV = "glive215"

    # 记录测试前价格规则（POST 全量覆盖，finally 恢复）
    pre_rules = client.get("/api/pricing-rules", headers=hdr).json().get("rules") or []

    # --- 假 Live 上游：setupComplete + 两轮（turnComplete + 累计 usageMetadata）+ 主动关 ---
    port = _free_port()
    app = web.Application()

    async def _ws(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"setupComplete": {}})
        # 轮 1：累计 prompt 100 / response 50
        await ws.send_json({"turnComplete": True, "usageMetadata": {
            "promptTokenCount": 100, "responseTokenCount": 50, "totalTokenCount": 150}})
        # 轮 2：累计 prompt 200 / response 100（增量各 100/50）
        await ws.send_json({"turnComplete": True, "usageMetadata": {
            "promptTokenCount": 200, "responseTokenCount": 100, "totalTokenCount": 300}})
        await ws.close()
        return ws

    app.router.add_get("/live", _ws)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_port(port, 10.0), "假 Live 上游没起来"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{port}/live")

    def _stop_fake():
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=5)
        loop.run_until_complete(runner.cleanup())
        loop.close()

    # 价格规则：请求费 + 输入/输出单价（秒费=0，隔离出 token 计费，断言确定）
    client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules + [
        {"rule": "live-215", "request_fee": 0.05, "input_per_1k": 0.01,
         "cache_hit_per_1k": 0.0, "output_per_1k": 0.02, "second_fee": 0.0}]})

    r = client.post("/api/providers", headers=hdr, json={
        "platform": PROV, "name": "R215 turn-billing", "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_keys": ["sk-215"], "models": [LIVE_M],
        "extra": {"model_kind": {LIVE_M: "live"}, "model_pricing_rule": {LIVE_M: "live-215"}}})
    assert r.status_code == 200, r.text

    k = client.post("/api/keys", headers=hdr, json={"label": "r215", "balance": 10.0})
    assert k.status_code == 200, k.text
    dk, kid = k.json()["key"], k.json()["id"]
    KQ = "ke" + "y="

    bal0 = store.get_api_key(kid)["balance"]
    assert bal0 == 10.0

    def live_rows(alias, tries=60):
        """轮询收集该 key 的 in_format=live 成功行（按轮，逐条记账有微小延迟）。"""
        for _ in range(tries):
            rows = [x for x in store.recent(60)
                    if x.get("in_format") == "live" and x.get("status") == "ok"
                    and x.get("dkey_id") == kid and x.get("model_alias") == alias]
            if len(rows) >= 2:
                return rows
            time.sleep(0.05)
        return [x for x in store.recent(60)
                if x.get("in_format") == "live" and x.get("status") == "ok"
                and x.get("dkey_id") == kid and x.get("model_alias") == alias]

    try:
        url = f"/v1/live?model={LIVE_M}&" + KQ + dk
        with client.websocket_connect(url) as ws:
            for _ in range(8):
                try:
                    _ = ws.receive_text()
                except WebSocketDisconnect:
                    break
        rows = live_rows(LIVE_M)
        # 两轮各记一条（收尾 tail 增量=0 不落行）
        assert len(rows) == 2, f"应记 2 条轮行（两轮），实际 {len(rows)} 条: {[r.get('cost') for r in rows]}"
        for x in rows:
            ud = _json.loads(x.get("usage_detail") or "{}")
            assert x["prompt_tokens"] == 100 and x["completion_tokens"] == 50, \
                f"每轮增量应为 prompt+100 / completion+50：{x['prompt_tokens']}/{x['completion_tokens']}"
            assert ud.get("tail") is False, "轮行应 tail=False"
        # 两轮之和 = 整场累计（prompt 200 / completion 100）
        assert sum(x["prompt_tokens"] for x in rows) == 200
        assert sum(x["completion_tokens"] for x in rows) == 100
        # 费用 = 2 × (请求费 0.05 + 输入 100/1k×0.01 + 输出 50/1k×0.02) = 2 × 0.052
        expected = 2 * (0.05 + 100 / 1000 * 0.01 + 50 / 1000 * 0.02)
        assert abs(sum(x["cost"] for x in rows) - expected) < 1e-6, \
            (sum(x["cost"] for x in rows), expected)
        # 余额按轮扣：下降额 = 两轮费用之和
        bal1 = store.get_api_key(kid)["balance"]
        assert abs((bal0 - bal1) - expected) < 1e-6, (bal0, bal1, expected)
    finally:
        _stop_fake()
        with suppress(Exception):
            client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules})
            client.delete(f"/api/providers/{PROV}", headers=hdr)
            client.delete(f"/api/keys/{kid}", headers=hdr)


def test_r213_live_turn_empty_obj(client, hdr, monkeypatch):
    """v2.2.3 R213 补(3)：真实 Google Live 帧里 turnComplete/generationComplete 常序列化成空对象 {}（Python 假值），
    必须按 key 是否存在判定轮结束，否则 {} 时不触发按轮。锁定 presence-based 修复。
    同时验证 serverContent.usageMetadata 的 token 抓取（prompt/response）。"""
    import asyncio
    import threading
    from contextlib import suppress
    from aiohttp import web
    from starlette.websockets import WebSocketDisconnect
    from app.main import store
    from tests.conftest import _free_port, _wait_port

    client.cookies.clear()
    _r223_open_live_demo(client, hdr, monkeypatch)   # v2.2.6 R223：live WS 前置过 demo 页租户门禁
    LIVE_M = "gemini-2.5-flash-native-audio-215"
    PROV = "glive215e"
    pre_rules = client.get("/api/pricing-rules", headers=hdr).json().get("rules") or []

    port = _free_port()
    app = web.Application()

    async def _ws(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"setupComplete": {}})
        # 真实形态：turnComplete 是空对象 {}（Python 假值），usageMetadata 在 serverContent 下
        await ws.send_json({"serverContent": {
            "turnComplete": {},
            "usageMetadata": {"promptTokenCount": 80, "responseTokenCount": 20,
                               "totalTokenCount": 100}}})
        await ws.close()
        return ws

    app.router.add_get("/live", _ws)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_port(port, 10.0), "假 Live 上游没起来"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{port}/live")

    def _stop_fake():
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=5)
        loop.run_until_complete(runner.cleanup())
        loop.close()

    client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules + [
        {"rule": "live-215e", "request_fee": 0.0, "input_per_1k": 0.01,
         "cache_hit_per_1k": 0.0, "output_per_1k": 0.02, "second_fee": 0.0}]})
    r = client.post("/api/providers", headers=hdr, json={
        "platform": PROV, "name": "R215e empty-obj", "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_keys": ["sk-215e"], "models": [LIVE_M],
        "extra": {"model_kind": {LIVE_M: "live"}, "model_pricing_rule": {LIVE_M: "live-215e"}}})
    assert r.status_code == 200, r.text
    k = client.post("/api/keys", headers=hdr, json={"label": "r215e", "balance": 10.0})
    dk, kid = k.json()["key"], k.json()["id"]
    KQ = "ke" + "y="

    try:
        url = f"/v1/live?model={LIVE_M}&" + KQ + dk
        with client.websocket_connect(url) as ws:
            for _ in range(6):
                try:
                    _ = ws.receive_text()
                except WebSocketDisconnect:
                    break
        rows = [x for x in store.recent(40)
                if x.get("in_format") == "live" and x.get("dkey_id") == kid
                and x.get("model_alias") == LIVE_M]
        turn_rows = [x for x in rows if x.get("status") == "ok"]
        assert len(turn_rows) >= 1, \
            f"空对象 turnComplete 应触发按轮行，实际 ok 行 {len(turn_rows)}: {[ (x.get('status'), x.get('prompt_tokens')) for x in rows ]}"
        total_prompt = sum(x.get("prompt_tokens") or 0 for x in turn_rows)
        total_completion = sum(x.get("completion_tokens") or 0 for x in turn_rows)
        assert total_prompt == 80, f"prompt 应为 80（serverContent.usageMetadata），实际 {total_prompt}"
        assert total_completion == 20, f"completion 应为 20（responseTokenCount），实际 {total_completion}"
    finally:
        _stop_fake()
        with suppress(Exception):
            client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules})
            client.delete(f"/api/providers/{PROV}", headers=hdr)
            client.delete(f"/api/keys/{kid}", headers=hdr)


def test_r213_live_turn_binary_frames(client, hdr, monkeypatch):
    """v2.2.3 R213 补(6)：真实 Google Live 帧经 websockets 以二进制(bytes)下发，
    u2c 泵 bytes 分支须解码 JSON 后同样抓 token + 触发按轮（此前只在 str 分支做 → 生产全 0）。"""
    import asyncio
    import json as _json
    import threading
    from contextlib import suppress
    from aiohttp import web
    from starlette.websockets import WebSocketDisconnect
    from app.main import store
    from tests.conftest import _free_port, _wait_port

    client.cookies.clear()
    _r223_open_live_demo(client, hdr, monkeypatch)   # v2.2.6 R223：live WS 前置过 demo 页租户门禁
    LIVE_M = "gemini-2.5-flash-native-audio-215"
    PROV = "glive215b"
    pre_rules = client.get("/api/pricing-rules", headers=hdr).json().get("rules") or []

    port = _free_port()
    app = web.Application()

    async def _ws(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        # 二进制下发：JSON 控制帧 + 累计 usageMetadata（serverContent.turnComplete 空对象形态）
        await ws.send_bytes(_json.dumps({"setupComplete": {}}).encode())
        await ws.send_bytes(_json.dumps({"serverContent": {
            "turnComplete": {},
            "usageMetadata": {"promptTokenCount": 120, "responseTokenCount": 30,
                              "totalTokenCount": 150}}}).encode())
        await ws.close()
        return ws

    app.router.add_get("/live", _ws)
    loop = asyncio.new_event_loop()
    runner = web.AppRunner(app)

    def _run():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner.setup())
        site = web.TCPSite(runner, "127.0.0.1", port)
        loop.run_until_complete(site.start())
        loop.run_forever()

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_port(port, 10.0), "假 Live 上游没起来"
    monkeypatch.setenv("RELAY_LIVE_WS_URL", f"ws://127.0.0.1:{port}/live")

    def _stop_fake():
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=5)
        loop.run_until_complete(runner.cleanup())
        loop.close()

    client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules + [
        {"rule": "live-215b", "request_fee": 0.0, "input_per_1k": 0.01,
         "cache_hit_per_1k": 0.0, "output_per_1k": 0.02, "second_fee": 0.0}]})
    r = client.post("/api/providers", headers=hdr, json={
        "platform": PROV, "name": "R215b binary", "type": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_keys": ["sk-215b"], "models": [LIVE_M],
        "extra": {"model_kind": {LIVE_M: "live"}, "model_pricing_rule": {LIVE_M: "live-215b"}}})
    assert r.status_code == 200, r.text
    k = client.post("/api/keys", headers=hdr, json={"label": "r215b", "balance": 10.0})
    dk, kid = k.json()["key"], k.json()["id"]
    KQ = "ke" + "y="

    try:
        url = f"/v1/live?model={LIVE_M}&" + KQ + dk
        with client.websocket_connect(url) as ws:
            try:
                ws.receive()
            except WebSocketDisconnect:
                pass
        # 按轮行在 _turn_settle 里同步写库；留微小轮询窗口
        import time as _time
        deadline = _time.time() + 5
        rows = []
        while _time.time() < deadline:
            rows = [x for x in store.recent(40)
                    if x.get("in_format") == "live" and x.get("dkey_id") == kid
                    and x.get("model_alias") == LIVE_M and x.get("status") == "ok"]
            if rows:
                break
            _time.sleep(0.1)
        assert rows, f"二进制帧应触发按轮行，实际 ok 行 0"
        total_prompt = sum(x.get("prompt_tokens") or 0 for x in rows)
        total_completion = sum(x.get("completion_tokens") or 0 for x in rows)
        assert total_prompt == 120, f"二进制帧的 prompt 应为 120，实际 {total_prompt}"
        assert total_completion == 30, f"二进制帧的 completion 应为 30，实际 {total_completion}"
    finally:
        _stop_fake()
        with suppress(Exception):
            client.post("/api/pricing-rules", headers=hdr, json={"rules": pre_rules})
            client.delete(f"/api/providers/{PROV}", headers=hdr)
            client.delete(f"/api/keys/{kid}", headers=hdr)


# ---------------------------------------------------------------- R214 上下文大小列（v2.2.4）
def test_r214_context_length_column():
    """v2.2.4 R214：把 extra.model_context_length 提为模型列表「上下文大小」输入，列即权威。
    后端 /v1/models 暴露 context_length 由 R148 覆盖（registry._context_length 消费 extra.model_context_length）；
    本测为纯前端改动，按 R211 体例做 index.html 结构锚点，防后续重构悄悄删入口/错机制。
    保存期再生逻辑（值生效 / '*' 通配保留 / 已删模型不留陈旧条目 / 空=不暴露）已在会话内用 node 抽真实文本执行 8 用例全绿。

    v2.2.10 R257（定案）：「上下文大小」列表列撤除，输入框并入模型行「⚙ 参数」弹窗（#paramsModal，
    同图像能力 R252 体例）——上下文输入现为弹窗内 .mp_ctx（paramsFormHtml 两行栅格：上下文大小[全行] +
    最大输出 tokens[仅 chat 行]），收集进 S.editCtx，保存随 extra.model_context_length 提交（R214 再生机制不变）；
    原列表列（.hctx 表头 + .mctx 行输入 + ctxChanged）撤净。本测锚点随此改为弹窗输入 + 再生块 + 撤列负断言。"""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    html = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")

    # 结构锚点：R257 弹窗上下文输入（.mp_ctx → S.editCtx）+ 保存期再生块
    for anchor in (
        'class="mp_ctx"',                                   # 「⚙ 参数」弹窗内上下文输入（R257）
        "S.editCtx",                                         # 收集进 S.editCtx
        "S.editCtx = {}",                                    # editProvider / applyPreset 初始化
        "// v2.2.4 R214：上下文大小列（extra.model_context_length）",  # saveProvider 再生块
        "extra.model_context_length = _ctx",                  # 再生结果回写
    ):
        assert anchor in html, f"index.html 缺 R214/R257 锚点 {anchor!r}"

    # 负向断言：R257 起「上下文大小」列表列撤净（表头 .hctx + 行输入 .mctx + 处理器 ctxChanged）
    for gone in ('class="mctx"', 'hcell hctx', "function ctxChanged("):
        assert gone not in html, f"index.html R257 后不应再有旧上下文列: {gone}"


# ---------------------------------------------------------------- R215 拉模型抓取上游窗口 + 列预填（v2.2.4）
def test_r215_fetch_models_context_meta(client, hdr, upstream_port):
    """v2.2.4 R215：available-models 端点抓取上游 /models 条目自带的上下文窗口（model_context），
    UI「拉模型」添加时预填「上下文大小」列（R215 版行为）；v2.2.7 R224 起改为 placeholder 提示、
    留空 = 跟随上游声明快照（列值 = 自定义覆盖）。

    - 只认两个无歧义窗口键 context_length / max_context_tokens（正整数或数字字符串）；
      max_input_tokens / max_tokens 是输入/输出上限（上限≠窗口，R183 教训）永不抓；
      非数值 / 非正 / 无字段 → 不抓（该模型列保持空）
    - models 清单语义不变（仅名字）、R224 起同一次拉取顺带写 extra.model_upstream_meta 上游声明快照
      （不写自定义列 model_context_length）
    - 前端锚点：fetchAvailableModels 按平台缓存 S.availCtx（读 r.model_context）、
      行 placeholder 读缓存（R224 起不再自动预填 editCtx）、delModel 清理 editCtx"""
    from pathlib import Path

    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r215ctx", "name": "R215ctx", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/ctxmeta/v1",
        "api_keys": ["pk"], "models": []})
    assert r1.status_code == 200, r1.text

    j = client.get("/api/providers/r215ctx/available-models", headers=hdr).json()
    assert j["count"] == 7, j
    assert j["models"] == ["ctx-bad", "ctx-in", "ctx-max", "ctx-meta", "ctx-plain", "ctx-str", "ctx-zero"], j
    # 只抓合法窗口值：int / 数字字符串 / 兜底键 max_context_tokens；上限类与非数值/非正不抓
    assert j["model_context"] == {"ctx-meta": 512000, "ctx-str": 65536, "ctx-max": 131072}, j

    # refresh-models（写回）：模型清单 + R224 上游声明快照；自定义列 model_context_length 不写
    r2 = client.post("/api/providers/r215ctx/refresh-models", headers=hdr)
    assert r2.status_code == 200, r2.text
    assert r2.json()["models"] == j["models"], "写回仍为名字清单（不含元数据）"
    p = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
         if x["platform"] == "r215ctx"][0]
    assert p["models"] == j["models"]
    assert "model_context_length" not in (p.get("extra") or {}), \
        "拉模型只写 extra.model_upstream_meta 上游快照（R224），不写自定义列 model_context_length"

    # 前端结构锚点（同 R214 体例）
    root = Path(__file__).resolve().parent.parent
    html = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    for anchor in (
        "S.availCtx = S.availCtx || {}",              # fetchAvailableModels：按平台缓存
        "r.model_context",                              # 读后端新字段
        "(S.availCtx || {})[S.editingPlatform]",       # 行占位提示读缓存（R224 起不再预填）
        "delete S.editCtx[name]",                       # delModel 清理列值
        "availCtx: {},",                                # S 状态声明
        "留空 = 跟随上游声明",                           # 模型级设置标签说明（R224 语义）
    ):
        assert anchor in html, f"index.html 缺 R215 锚点 {anchor!r}"


# ---------------------------------------------------------------- R216 聚合模型上下文窗口透传（v2.2.4）
def test_r216_aggregate_context_passthrough(client, hdr, upstream_port):
    """v2.2.4 R216：聚合模型不单独配上下文窗口；/v1/models（列表 + 单查）透传
    「各条目所路由上游配置的窗口」的最小值。

    - 客户端拿该值 cap 输入；调用聚合时可能路由到任一可解析条目，cap 值不得超过任何
      条目的实际窗口 → 取全部可解析条目窗口的 min
    - 任一可解析条目未配置窗口（=0）→ 无法保证安全下界 → 聚合不暴露 context_length
      键（客户端回落自身探测/缓存，与 R148 前行为一致，无回归）
    - 解析不到的条目（平台已删/模型已删）由 next_aggregate 跳过、永不路由 → 不参与 min
    - 单查端点 /v1/models/{聚合名} 也命中聚合分支（此前对聚合名直接 404）"""
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    # 两个上游，窗口配得不同
    for plat, m, ctx in (("r216a", "big", 524288), ("r216b", "small", 32768)):
        r = client.post("/api/providers", headers=hdr, json={
            "platform": plat, "name": f"R216 {plat}", "type": "openai",
            "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
            "models": [m], "extra": {"model_context_length": {m: ctx}}})
        assert r.status_code == 200, r.text
    try:
        # ① 全部条目都配了窗口 → 暴露 min（= 较小那个）
        ra = client.post("/api/aggregates", headers=hdr,
                         json={"name": "r216min", "entries": ["r216a/big", "r216b/small"]})
        assert ra.status_code == 200, ra.text
        try:
            data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
            assert data["r216min"]["context_length"] == 32768, data["r216min"]
            assert data["r216min"]["owned_by"] == "aggregation"
            # 单查端点同样带出（R216 前聚合名单查直接 404）
            single = client.get("/v1/models/r216min", headers=bh)
            assert single.status_code == 200, single.text
            assert single.json().get("context_length") == 32768, single.json()
        finally:
            client.delete("/api/aggregates/r216min", headers=hdr)

        # ②③ 条目窗口未配置 → 不暴露（「混合：部分配了部分没配」+「全都没配」两档，均不带该字段、绝不返回 0）
        rp = client.post("/api/providers", headers=hdr, json={
            "platform": "r216c", "name": "R216 c（无窗口）", "type": "openai",
            "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
            "models": ["noctx"]})
        assert rp.status_code == 200, rp.text
        rp2 = client.post("/api/providers", headers=hdr, json={
            "platform": "r216d", "name": "R216 d（无窗口）", "type": "openai",
            "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
            "models": ["noctx2"]})
        assert rp2.status_code == 200, rp2.text
        rb = client.post("/api/aggregates", headers=hdr,
                         json={"name": "r216mix", "entries": ["r216a/big", "r216c/noctx"]})
        assert rb.status_code == 200, rb.text
        rn = client.post("/api/aggregates", headers=hdr,
                         json={"name": "r216none", "entries": ["r216c/noctx", "r216d/noctx2"]})
        assert rn.status_code == 200, rn.text
        try:
            data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
            # ② 混合：有条目配了 → 无法保证安全下界 → 不带 context_length 键（列表 + 单查都不带）
            assert "context_length" not in data["r216mix"], data["r216mix"]
            single_m = client.get("/v1/models/r216mix", headers=bh)
            assert single_m.status_code == 200 and "context_length" not in single_m.json(), single_m.text
            # ③ 全都没配：同样不带 context_length 键（不是 context_length:0，而是整个键缺席）
            assert "context_length" not in data["r216none"], data["r216none"]
            single_n = client.get("/v1/models/r216none", headers=bh)
            assert single_n.status_code == 200 and "context_length" not in single_n.json(), single_n.text
        finally:
            client.delete("/api/aggregates/r216mix", headers=hdr)
            client.delete("/api/aggregates/r216none", headers=hdr)
            client.delete("/api/providers/r216c", headers=hdr)
            client.delete("/api/providers/r216d", headers=hdr)
    finally:
        client.delete("/api/providers/r216a", headers=hdr)
        client.delete("/api/providers/r216b", headers=hdr)


# ---------------------------------------------------------------- R217 Live 语音参考客户端（v2.2.5）
def test_r217_live_client():
    """v2.2.5 R217/R219：/v1/live 参考客户端（app/static/live.html，R219 起由 GET /demo/live
    直接 serve，替掉仓库外 throwaway llm-live-demo 与已删的 tools/live-voice/）。零传输改动
    （/v1/live 由 R212/R213 覆盖）；本测做纯前端结构锚点，防后续重构悄悄删关键链路
    （setup.model、麦克风上行、回播下行、WS 基址自动推导）。"""
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "app" / "static" / "live.html").read_text(encoding="utf-8")
    for anchor in (
        "v2.2.5 R217",                                        # 交付来源标注
        "location.pathname.replace",                          # R219：WS 基址自动推导（去页尾 /demo/live 留 base_path）
        '+ "/v1/live"',                                         # R219：推导结果拼 host+base_path+/v1/live
        'model: "models/" + model',                            # setup.model 前缀（relay R213 兜底改写）
        'audio: { mimeType: "audio/pcm;rate=16000"',          # 麦克风 16kHz PCM 上行
        "p.inlineData",                                         # 模型下行音频回播
        "playPcm(",                                             # 播放入口
        "realtimeInput",                                        # 上行容器
        'id="wsEcho"',                                          # R222 改版：WS 基址手填框删（autoWsBase 自动推导 + gate 卡回显）
        "autoWsBase()",
    ):
        assert anchor in html, f"app/static/live.html 缺 R217/R219 锚点 {anchor!r}"


# ---------------------------------------------------------------- R219 /demo/live 路由（v2.2.5）
def test_r219_live_demo_route(client):
    """v2.2.5 R219：GET /demo/live 直接 serve 参考客户端（生产免单独起静态服务）——返回 200
    text/html，body = app/static/live.html（含 WS 自动推导 + setup.model 锚点）。
    v2.2.6 R222 起 /demo/<name> 由 RELAY_DEMO 开关控制、缺省（空）= 全关：本测临时把
    config.DEMO_ENABLED 置 {"live"} 断言 200，finally 还原（开关本体回归见 test_r222）。"""
    from app import config
    _orig = set(config.DEMO_ENABLED)
    config.DEMO_ENABLED = {"live"}
    try:
        r = client.get("/demo/live")
        assert r.status_code == 200, r.text[:200]
        assert "text/html" in r.headers.get("content-type", ""), dict(r.headers)
        body = r.text
        for anchor in ("v2.2.5 R217", "location.pathname.replace",
                       '+ "/v1/live"', 'model: "models/" + model'):
            assert anchor in body, f"GET /demo/live 返回页缺锚点 {anchor!r}"
    finally:
        config.DEMO_ENABLED = _orig


# ---------------------------------------------------------------- R220 /v1/models 带 model_kind + live 模型下拉（v2.2.5）
def test_r220_live_models_in_list(client, hdr):
    """v2.2.5 R220：/v1/models 带出 model_kind（live 模型可被客户端识别），供 /demo/live 的
    「模型」下拉从该租户接入的 live 模型中选取。建含 live-kind 模型 + 普通模型的 provider，
    断言 live 的带 model_kind=live、普通的不带；前端 live.html 的 modelSel 下拉 + model_kind
    过滤锚点。"""
    r = client.post("/api/providers", headers=hdr, json={
        "platform": "r220", "name": "R220", "type": "openai",
        "base_url": "http://127.0.0.1:1/v1", "api_keys": ["pk"],
        "models": ["r220live", "r220text"],
        "extra": {"model_kind": {"r220live": "live"}}})
    assert r.status_code == 200, r.text
    try:
        data = {x["id"]: x for x in client.get("/v1/models", headers=hdr).json()["data"]}
        assert data.get("r220/r220live", {}).get("model_kind") == "live", data.get("r220/r220live")
        assert "model_kind" not in data.get("r220/r220text", {"model_kind": "x"}), \
            data.get("r220/r220text")
        # 前端锚点：live.html「模型」下拉（modelSel）驱动 + 按 model_kind=live 过滤 /v1/models
        from pathlib import Path
        html = (Path(__file__).resolve().parent.parent / "app" / "static" / "live.html").read_text(encoding="utf-8")
        for anchor in ('id="modelSel"', 'model_kind === "live"', '"Authorization"',
                       "v2.2.5 R220", 'model = $("modelSel").value'):
            assert anchor in html, f"live.html 缺 R220 锚点 {anchor!r}"
        assert 'id="model"' not in html, "手填 #model 框应已移除（模型仅由 #modelSel 下拉驱动）"
    finally:
        client.delete("/api/providers/r220", headers=hdr)


# ---------------------------------------------------------------- R218 概览「实时语音」KPI（v2.2.5）
def test_r218_live_summary_kpi(client, hdr):
    """v2.2.5 R218：/api/overview 带出 live_summary（in_format='live' 成功行的 轮次/总时长/费用），
    供概览「实时语音」KPI tile。全量累计、只计 status='ok'（403 审计行/非 live 行都不计）；
    COUNT/SUM/COALESCE 双后端安全。后端断言 + 前端 KPI tile 锚点。"""
    store = client.app.state.store
    uid = next(u for u in store.list_users() if u.get("role") == "admin")["id"]
    # session 级共享 store：前序 R213 live 测试可能已写过 in_format=live 行 → 用「差值」断言，
    # 只对我新插的 4 行负责（2 条 live 成功 + 1 条 live 403 审计 + 1 条 openai 非 live）。
    before = client.get("/api/overview", headers=hdr).json()["live"]
    store.record(in_format="live", status="ok", user_id=uid, platform="g", model="m",
                 latency_ms=1500, cost=1.0)
    store.record(in_format="live", status="ok", user_id=uid, platform="g", model="m",
                 latency_ms=2500, cost=2.0)
    store.record(in_format="live", status="error", user_id=uid, platform="", model="m",
                 http_status=403, latency_ms=0, cost=0)      # 403 审计行：不入 KPI
    store.record(in_format="openai", status="ok", user_id=uid, platform="g", model="m",
                 latency_ms=9000, cost=9.0)                  # 非 live：不入 KPI
    after = client.get("/api/overview", headers=hdr).json()["live"]
    assert after["turns"] - before["turns"] == 2, (before, after)      # 只 +2 条 live 成功
    assert abs((after["seconds"] - before["seconds"]) - 4.0) < 1e-6, (before, after)  # +4.0s（1500+2500）；
    # 前序 R213 live 测试的行带墙钟时延（before.seconds 每次跑不同）→ 浮点精确相等会 flake，
    # 用与同测 cost 断言同款的 1e-6 容差
    assert abs((after["cost"] - before["cost"]) - 3.0) < 1e-6, (before, after)  # +¥3.0

    # 前端锚点（v2.2.9 R231：实时语音从 KPI 卡移入概览第二行状态条 .statusbar，读 ov.live 缺省兜底）
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "app" / "static" / "index.html")
    html = html.read_text(encoding="utf-8")
    assert "实时语音 <b>${nf(live.turns || 0)}</b>" in html, "index.html 缺「实时语音」状态条项"
    assert "const live = ov.live || {};" in html, "状态条未读 ov.live（缺兜底）"


# ---------------------------------------------------------------- R221 WS 也走 base_path（前缀 /llmrelay/v1/live 不再 403）（v2.2.5）
def test_r221_ws_prefix_base_path(client, hdr):
    """R221：/v1/live 的 base_path 也适用于 WebSocket 升级（_BasePathWS 中间件），
    故前缀 /llmrelay/v1/live 与 root /v1/live 都能路由到 live_ws，不会在路由层 403/404。
    用有效 test key + 无效模型：应到达 live 门槛并以 4404（模型未找到）关闭；未修则前缀版 403/404 握手拒绝。"""
    from starlette.websockets import WebSocketDisconnect
    key = hdr["authorization"]
    if key.startswith("Bearer "):
        key = key[7:]
    for path in ("/llmrelay/v1/live", "/v1/live"):
        # 核心回归：前缀/根 WS 都应能路由到 live_ws（握手不被 403/404 拒绝）——
        # 未修（WS 不过 base_path）时 /llmrelay/v1/live 会 403/404；修好后接受连接（随后可能 4404 模型未找到或保持开放）。
        code = None
        try:
            with client.websocket_connect(f"{path}?model=__r221_none__&key={key}") as ws:
                try:
                    ws.receive_json()
                except WebSocketDisconnect as e:
                    code = e.code
                except Exception as e:
                    code = e
        except WebSocketDisconnect as e:
            code = e.code
        except Exception as e:  # 握手层 HTTP 拒绝（403/404）
            code = e
        if isinstance(code, int):
            assert code not in (403, 404), f"{path}: 路由层 {code} 拒绝（WS base_path 中间件未生效）"
        else:
            msg = str(code)
            assert "403" not in msg and "404" not in msg, \
                f"{path}: 路由层 403/404 拒绝（WS base_path 中间件未生效）: {msg[:120]}"
    # 页面：WS 也与 /v1/models 一致用 page 前缀（R221），不 hardcode root
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "app" / "static" / "live.html").read_text(encoding="utf-8")
    assert 'location.pathname.replace(/\\/demo\\/live$/, "") + "/v1/live"' in html, \
        "live.html WS 应与 /v1/models 一致用前缀（R221）"


# ---------------------------------------------------------------- R222 demo 页开关 RELAY_DEMO + 控制台入口 + chat 参考客户端（v2.2.6）
def test_r222_demo_switch():
    """v2.2.6 R222：单环境变量 RELAY_DEMO 控制 demo 参考客户端页开关——逗号分隔子集
    live,chat,image,video，缺省/空 = 全关；未知名忽略（启动日志告警）；video 为
    预留位（页面未发布，开了也是 404「未发布」；image 已于 v2.2.10 R243 落地）。
    parse_demo_env 纯函数 + 模块缺省态。"""
    from app import config
    assert config.parse_demo_env("") == set()                        # 缺省/空 = 全关
    assert config.parse_demo_env("live,chat") == {"live", "chat"}
    assert config.parse_demo_env(" live , chat ,bogus ,image") == \
        {"live", "chat", "image"}                                   # 空白容忍 + 未知名忽略
    assert config.parse_demo_env(None) == set()                     # None 当空
    # 测试环境未注入 RELAY_DEMO → 模块级缺省 = 空集（全关）
    assert config.DEMO_ENABLED == set()
    # 部署侧透传（2026-12-24 生产诊断补锚点：compose 不整注 .env，environment 块缺
    # RELAY_DEMO 透传行 → 容器收不到变量、开关恒关，.env 里配了也无效）
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    text = (root / "docker-compose.yaml").read_text(encoding="utf-8")
    assert "RELAY_DEMO: ${RELAY_DEMO:-}" in text, "docker-compose.yaml 缺 RELAY_DEMO 透传行"
    env = (root / ".env.example").read_text(encoding="utf-8")
    assert "RELAY_DEMO" in env, ".env.example 缺 RELAY_DEMO 说明行"


def test_r222_demo_routes(client):
    """R222：/demo/{name} 白名单路由 + GET /api/demo 数据源——默认（RELAY_DEMO 空）全关：
    各 demo 页 404（已关闭/未发布/未知 三类文案区分）、/api/demo 空列表；RELAY_DEMO=live,chat
    时 /demo/live 与 /demo/chat 200（含页面锚点）、image 404「已关闭」（已发布但开关集未含）、
    video 404「未发布」（v2.2.10 R243 image 落地后的唯一预留位）、/api/demo 只列
    已发布且开启的页。改 config.DEMO_ENABLED 在 finally 还原（模块级全局态）。"""
    from app import config
    # 默认全关：三类 404 文案区分（关闭 / 未发布 / 未知）
    r = client.get("/demo/live")
    assert r.status_code == 404 and "已关闭" in r.json()["detail"], r.text
    r = client.get("/demo/video")
    assert r.status_code == 404 and "未发布" in r.json()["detail"], r.text
    r = client.get("/demo/bogus")
    assert r.status_code == 404 and "未知" in r.json()["detail"], r.text
    assert client.get("/api/demo").json() == {"demos": []}
    # 开 live+chat（模拟 RELAY_DEMO=live,chat 重启后的模块态）
    _orig = set(config.DEMO_ENABLED)
    config.DEMO_ENABLED = {"live", "chat"}
    try:
        r = client.get("/demo/live")
        assert r.status_code == 200 and "text/html" in r.headers.get("content-type", ""), r.text[:200]
        assert "v2.2.5 R217" in r.text
        # live.html R222 改版（与 chat 客户端同规格：key 门卡片 + 语音主界面 + ⚙ 弹窗；
        # WS 基址手填框删——autoWsBase 自动推导 + gate 卡 wsEcho 回显）
        for anchor in (
            "v2.2.6 R222 同规格",           # 改版来源标注
            'id="modelGateSel"',            # gate 卡片模型下拉（贴 key 后直接可下拉选）
            'id="btnToggle"',              # 大圆语音键（开始/结束会话）
            'id="modelSel"',               # 顶栏模型下拉
            'id="btnGearG"',               # gate 卡 ⚙ 入口
            "autoWsBase()",                # WS 基址自动推导（手填框已删）
            'id="log"',                    # 帧日志收进 ⚙「开发者」折叠项
        ):
            assert anchor in r.text, f"live.html 缺 R222 改版锚点 {anchor!r}"
        assert 'id="wsBase"' not in r.text, "live.html WS 基址手填框应已删除（R222 改版）"
        assert '"tools"' not in r.text and "tools:" not in r.text, \
            "live.html 不应出现工具调用面（demo 页仅对话/语音验证用）"
        r = client.get("/demo/chat")
        assert r.status_code == 200 and "text/html" in r.headers.get("content-type", ""), r.text[:200]
        for anchor in (
            "v2.2.6 R222",                      # 交付来源标注
            "/chat/completions",                # OpenAI 兼容端点
            'id="modelSel"',                    # 顶栏模型下拉
            'id="modelGateSel"',                # gate 卡片模型下拉（贴 key 后直接可下拉选）
            "renderMd(",                        # 内置轻量 Markdown 渲染（零依赖）
            'id="composer"',                   # 底部输入条
            'id="sugs"',                        # 空状态建议气泡
            'id="btnStart"',                    # key 门「开始对话」
            'class="chips"',                   # 气泡容器
        ):
            assert anchor in r.text, f"chat.html 缺 R222 锚点 {anchor!r}"
        # 用户定案（2026-12-24）：demo chat 页仅对话验证用——无工具调用等其他能力面：
        # 载荷固定 model/messages/stream（无 tools 字段），页面无工具 UI/入口
        assert "stream_options" in r.text, "chat.html 载荷锚点缺失（model/messages/stream 固定验证形）"
        assert '"tools"' not in r.text and "tools:" not in r.text, \
            "chat.html 不应出现工具调用面（demo 页仅对话验证用）"
        r = client.get("/demo/image")
        assert r.status_code == 404 and "已关闭" in r.json()["detail"], r.text   # image 已发布（v2.2.10 R243），此开关集未含 image
        r = client.get("/demo/video")
        assert r.status_code == 404 and "未发布" in r.json()["detail"], r.text   # 唯一剩余预留位
        assert client.get("/demo/bogus").status_code == 404          # 未知名
        demos = {d["name"] for d in client.get("/api/demo").json()["demos"]}
        assert demos == {"live", "chat"}, demos                      # 只列已发布且开启的页
        labels = {d["name"]: d for d in client.get("/api/demo").json()["demos"]}
        assert labels["chat"]["url"] == "/demo/chat"
        assert labels["chat"]["label"] == "Chat 对话"
    finally:
        config.DEMO_ENABLED = _orig


def test_r222_console_demo_entry():
    """R222：控制台 header「Demo」入口（R223 起数据源改租户感知 GET /api/settings/demo：
    RELAY_DEMO 全局 ∩ 已发布 ∩ 登录租户勾选，默认全关；未登录/未勾选 → 入口隐藏）；
    前端结构锚点（防后续重构悄悄删入口）。"""
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "app" / "static" / "index.html")
    html = html.read_text(encoding="utf-8")
    for anchor in (
        'id="demoMs"',                                              # 入口容器（缺省隐藏）
        'id="demoMsBtn"',                                           # 按钮（下拉开合）
        'id="demoMsPanel"',                                         # 下拉面板
        "loadDemoLinks()",                                          # enterApp 内调用
        'fetch(BASE + "/api/settings/demo"',                        # R223：数据源改租户感知（含 base_path）
        "target=\"_blank\" rel=\"noopener\"",                       # 新标签打开
        "R223：租户感知",                                             # 语义注释锚点（入口=全局∩租户勾选，默认全关）
        "toggleDemoMs(event)",                                      # 开合处理
    ):
        assert anchor in html, f"index.html 缺 R222 控制台 Demo 入口锚点 {anchor!r}"


# ---------------------------------------------------------------- R223 demo 页租户门禁（v2.2.6）
def test_r223_demo_tenant_gate(client, hdr, monkeypatch):
    """v2.2.6 R223：demo 页租户级门禁——RELAY_DEMO 保持全局总开关；租户在设置页勾选
    自己的 key 能用哪些 demo 页（默认全关；超管不代管；只限 demo 页 UI、不限真实 API）：
    - Registry demo_pages 标记项：缺席 = 默认全关；保存/重载往返；平台 upsert 不丢标记项
    - GET /v1/demo-access（key 鉴权）：无 key 401；allowed = 全局开关 ∩ 租户勾选（缺省空）
    - /api/settings/demo GET/POST（仅自管）：形状；未知名 400；POST 写本人租户
    - live WS 硬控：未勾选 → 4403（demo_disabled，写 403 审计行）；勾选 + 全局开 → 过门禁
    - /api/demo 公开全局语义不变（不受租户勾选影响）"""
    import json
    from pathlib import Path
    from starlette.websockets import WebSocketDisconnect
    from app import config
    from app.main import store, tenants

    client.cookies.clear()
    key = hdr["authorization"]
    key = key[7:] if key.startswith("Bearer ") else key
    AUTH = {"Authorization": "Bea" + "rer " + key}
    uid = client.get("/api/settings", headers=hdr).json()["user"]["id"]
    reg = tenants.get(uid)

    # 1) Registry demo_pages：缺席 = 默认全关（全新文件验语义；当前租户先复位清前置测试残留）
    from app.registry import Registry as _Registry
    import tempfile
    _d = Path(tempfile.mkdtemp(prefix="r223reg")) / "u999" / "upstreams.json"
    fresh = _Registry(_d, _d.parent / "clients.json")
    assert fresh.demo_pages == [], "字段缺席 = 默认全关"
    reg.save_demo_pages([])
    assert reg.demo_pages == [], "复位（清前置测试残留）"
    reg.save_demo_pages(["chat"])
    reg.reload()
    assert reg.demo_pages == ["chat"], "保存后重载回读"
    reg.save_demo_pages([])
    reg.reload()
    assert reg.demo_pages == [], "空列表 = 全关（标记行移除，回落默认）"
    reg.save_demo_pages(["live"])
    reg.upsert({"platform": "r223probe", "name": "R223 probe", "type": "openai",
                 "base_url": "https://example.com/v1", "api_keys": ["sk-r223"], "models": ["m"]})
    assert reg.demo_pages == ["live"], "平台保存不得丢 demo 勾选标记项"
    reg.remove("r223probe")
    reg.save_demo_pages([])

    KQ = "ke" + "y="
    url = "/v1/live?model=__r223__&" + KQ + key
    _orig = set(config.DEMO_ENABLED)
    config.DEMO_ENABLED = {"live", "chat"}
    try:
        # 2) /v1/demo-access：无 key 401；租户未勾选（默认全关）→ allowed 空
        assert client.get("/v1/demo-access").status_code == 401, "无 key → 401"
        r = client.get("/v1/demo-access", headers=AUTH)
        assert r.status_code == 200 and r.json() == {"allowed": []}, \
            f"未勾选（默认全关）→ allowed 空：{r.text}"
        # 勾选 chat → allowed = 全局 ∩ 勾选
        reg.save_demo_pages(["chat"])
        r = client.get("/v1/demo-access", headers=AUTH)
        assert r.json() == {"allowed": ["chat"]}, f"勾选 chat → 只放行 chat：{r.text}"
        # /api/demo 公开全局语义不变（只取决于全局开关 ∩ 已发布，不受租户勾选影响）
        names = {d["name"] for d in client.get("/api/demo").json()["demos"]}
        assert names == {"live", "chat"}, names

        # 3) /api/settings/demo：形状 + 400 校验 + POST 写本人租户
        r = client.get("/api/settings/demo", headers=AUTH)
        assert r.status_code == 200
        body = r.json()
        assert {d["name"] for d in body["available"]} == {"live", "chat"}, body
        assert body["selected"] == ["chat"] and body["effective"] == ["chat"], body
        assert client.post("/api/settings/demo", headers=AUTH, json={"pages": ["chat", "bogus"]}).status_code == 400, \
            "未知名必须 400"
        assert client.post("/api/settings/demo", headers=AUTH, json={"nope": 1}).status_code == 400, \
            "缺 pages 字段必须 400"
        r = client.post("/api/settings/demo", headers=AUTH, json={"pages": ["live", "chat"]})
        assert r.status_code == 200 and r.json()["effective"] == ["live", "chat"], r.text
        assert reg.demo_pages == ["live", "chat"], "POST 必须落在 hdr key 所属租户（仅自管）"

        # 4) live WS 硬控：勾选了 live → 过 demo 门禁（模型门 4404 拒，非 demo 4403）
        with pytest.raises(WebSocketDisconnect) as e2:
            with client.websocket_connect(url):
                pass
        assert e2.value.code == 4404, f"勾选 live + 全局开 → 应过 demo 门禁到模型门（4404）：{e2.value.code} {e2.value.reason}"
        # 取消勾选 → demo 门禁 4403（demo_disabled）+ 403 审计行
        reg.save_demo_pages([])
        with pytest.raises(WebSocketDisconnect) as e3:
            with client.websocket_connect(url):
                pass
        assert e3.value.code == 4403 and "Live demo 页" in e3.value.reason, \
            f"未勾选 → demo 门禁 4403：{e3.value.code} {e3.value.reason}"
        found = [x for x in store.recent(20)
                 if x.get("in_format") == "live" and x.get("http_status") == 403
                 and "[demo_disabled]" in (x.get("error") or "")]
        assert found, "demo 门禁拒绝应写一条 403 审计行（[demo_disabled]）"
        # 全局关（租户已勾选）→ 同样 4403（生效 = 全局 ∩ 勾选）
        reg.save_demo_pages(["live"])
        config.DEMO_ENABLED = set()
        with pytest.raises(WebSocketDisconnect) as e4:
            with client.websocket_connect(url):
                pass
        assert e4.value.code == 4403, f"全局关 → 租户勾选也不放行：{e4.value.code}"
    finally:
        config.DEMO_ENABLED = _orig
        reg.save_demo_pages([])

    # 5) 前端结构锚点：demo 页门禁管线 + 控制台「Demo 页」设置组（防后续重构悄悄删门禁）
    root = Path(__file__).resolve().parent.parent
    chat = (root / "app" / "static" / "chat.html").read_text(encoding="utf-8")
    livep = (root / "app" / "static" / "live.html").read_text(encoding="utf-8")
    idx = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    for anchor in ('"/demo-access"', "该 key 所属租户未开启 Chat demo 页", "keyPipeline()"):
        assert anchor in chat, f"chat.html 缺 R223 门禁锚点 {anchor!r}"
    for anchor in ('"/demo-access"', "该 key 所属租户未开启 Live demo 页", "liveKeyPipeline()"):
        assert anchor in livep, f"live.html 缺 R223 门禁锚点 {anchor!r}"
    for anchor in ("saveDemoPages()", 'class="demoCk"', 'api("/api/settings/demo"',
                   'fetch(BASE + "/api/settings/demo"'):
        assert anchor in idx, f"index.html 缺 R223 Demo 设置组锚点 {anchor!r}"


# ---------------------------------------------------------------- R224 模型 meta 透传（v2.2.7）
def test_r224_model_meta_passthrough(client, hdr, upstream_port):
    """v2.2.7 R224：模型元数据（上下文窗口 context_length / 输出上限 max_output_tokens）
    「自定义 > 上游声明快照 > 空」三级优先级 + demo chat 页展示。

    - 拉模型（refresh-models / available-models）时把上游 /models 声明的元数据落盘为
      extra.model_upstream_meta 快照：窗口键 context_length / max_context_tokens；输出上限键
      max_output_tokens / max_completion_tokens / top_provider.max_completion_tokens；非法值不抓
    - /v1/models（列表 + 单查）按「操作员自定义 > 上游声明快照」合成：都没配 = 键缺席（不返回 0）
    - 上游快照由 relay 维护：平台保存载荷里的 model_upstream_meta 被忽略（沿用已存并收窄到当前清单）
    - 聚合模型：context_length / max_output_tokens 都取各可解析条目合成值的 min，任一条目缺值则键缺席
    - 前端锚点：chat.html meta 展示（gateMeta/fmtTok/metaText；顶栏 tbMeta 由 R226 撤掉）；index.html 上下文列留空
      = 跟随上游（不再自动预填 S.editCtx）、placeholder 显示上游声明值
    """
    from pathlib import Path

    client.cookies.clear()   # R210 先例：cookie 残留会把写请求导向别租户
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    base = f"http://127.0.0.1:{upstream_port}/upmeta/v1"

    def _prov(platform):
        return [x for x in client.get("/api/providers", headers=hdr).json()["data"]
                if x["platform"] == platform][0]

    for plat in ("r224p", "r224q"):
        r = client.post("/api/providers", headers=hdr, json={
            "platform": plat, "name": "R224 upmeta", "type": "openai",
            "base_url": base, "api_keys": ["pk"], "models": []})
        assert r.status_code == 200, r.text
    snap_exp = {
        "up-both": {"context_length": 262144, "max_output_tokens": 32768},
        "up-out-only": {"max_output_tokens": 16384},
        "up-or": {"context_length": 131072, "max_output_tokens": 8192},
    }
    try:
        # 1) available-models：带出 model_output 并把快照落盘（不是自定义列）
        j = client.get("/api/providers/r224p/available-models", headers=hdr).json()
        assert j["count"] == 6, j
        assert j["models"] == ["up-bad", "up-both", "up-in-only", "up-or", "up-out-only", "up-plain"], j
        assert j["model_context"] == {"up-both": 262144, "up-or": 131072}, j
        assert j["model_output"] == {"up-both": 32768, "up-out-only": 16384, "up-or": 8192}, j
        p = _prov("r224p")
        assert p["extra"].get("model_upstream_meta") == snap_exp, p["extra"].get("model_upstream_meta")
        assert "model_context_length" not in (p.get("extra") or {}), "快照 ≠ 自定义列"

        # 2) refresh-models：清单 + 快照同一次落盘（没声明任何 meta 的模型不入快照）
        r2 = client.post("/api/providers/r224p/refresh-models", headers=hdr)
        assert r2.status_code == 200, r2.text
        assert r2.json()["models"] == j["models"]
        p = _prov("r224p")
        assert p["models"] == j["models"]
        assert p["extra"].get("model_upstream_meta") == snap_exp

        # 3) /v1/models：无自定义 → 透传上游声明（列表 + 单查一致）；没声明的字段键缺席
        data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
        a = data["r224p/up-both"]
        assert a["context_length"] == 262144 and a["max_output_tokens"] == 32768, a
        o = data["r224p/up-out-only"]
        assert o.get("max_output_tokens") == 16384 and "context_length" not in o, o
        org = data["r224p/up-or"]
        assert org["context_length"] == 131072 and org["max_output_tokens"] == 8192, org
        plain = data["r224p/up-plain"]
        assert "context_length" not in plain and "max_output_tokens" not in plain, plain
        assert "max_output_tokens" not in data["r224p/up-bad"], data["r224p/up-bad"]
        inonly = data["r224p/up-in-only"]
        assert "context_length" not in inonly and "max_output_tokens" not in inonly, inonly  # max_tokens 不抓
        single = client.get("/v1/models/r224p/up-both", headers=bh).json()
        assert single["context_length"] == 262144 and single["max_output_tokens"] == 32768, single

        # 4) 自定义覆盖：model_context_length / model_max_output_tokens 优先于上游快照；
        #    平台保存载荷里的 model_upstream_meta 被忽略（沿用已存快照并收窄）
        rr = client.post("/api/providers", headers=hdr, json={
            "platform": "r224p", "name": "R224 upmeta", "type": "openai",
            "base_url": base, "api_keys": ["pk"], "models": j["models"],
            "extra": {"model_context_length": {"up-both": 999},
                      "model_max_output_tokens": {"up-both": 111, "up-plain": 222},
                      "model_upstream_meta": {"up-both": {"context_length": 1}}}})
        assert rr.status_code == 200, rr.text
        p = _prov("r224p")
        assert p["extra"]["model_upstream_meta"] == snap_exp, "载荷里的 model_upstream_meta 应被忽略（沿用已存快照）"
        data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
        a = data["r224p/up-both"]
        assert a["context_length"] == 999, a          # 自定义 999 > 上游 262144
        assert a["max_output_tokens"] == 111, a       # 自定义 111 > 上游 32768
        pl = data["r224p/up-plain"]
        assert pl["max_output_tokens"] == 222 and "context_length" not in pl, pl  # 自定义补上游没有的字段
        o = data["r224p/up-out-only"]
        assert o["max_output_tokens"] == 16384, o     # 未自定义的字段仍透传上游

        # 5) 聚合：context_length / max_output_tokens 取各可解析条目合成值的 min；任一条目缺值则键缺席
        rq = client.post("/api/providers/r224q/refresh-models", headers=hdr)
        assert rq.status_code == 200, rq.text
        rrq = client.post("/api/providers", headers=hdr, json={
            "platform": "r224q", "name": "R224 upmeta", "type": "openai",
            "base_url": base, "api_keys": ["pk"], "models": j["models"],
            "extra": {"model_max_output_tokens": {"up-both": 5000}}})
        assert rrq.status_code == 200, rrq.text
        ra = client.post("/api/aggregates", headers=hdr,
                         json={"name": "r224agg", "entries": ["r224p/up-both", "r224q/up-both"]})
        assert ra.status_code == 200, ra.text
        try:
            data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
            ag = data["r224agg"]
            assert ag["context_length"] == 999, ag        # min(999, 262144)
            assert ag["max_output_tokens"] == 111, ag     # min(111, 5000)
            single = client.get("/v1/models/r224agg", headers=bh).json()
            assert single["context_length"] == 999 and single["max_output_tokens"] == 111, single
        finally:
            client.delete("/api/aggregates/r224agg", headers=hdr)
        # 混合：up-out-only 无窗口 → 聚合 context_length 缺席；max_output_tokens 仍可取 min(111, 16384)
        rmix = client.post("/api/aggregates", headers=hdr,
                           json={"name": "r224mix", "entries": ["r224p/up-both", "r224p/up-out-only"]})
        assert rmix.status_code == 200, rmix.text
        # 全缺：up-in-only 无窗口无输出上限 → 两个键都缺席
        rnone = client.post("/api/aggregates", headers=hdr,
                            json={"name": "r224none", "entries": ["r224p/up-both", "r224p/up-in-only"]})
        assert rnone.status_code == 200, rnone.text
        try:
            data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
            mix = data["r224mix"]
            assert "context_length" not in mix, mix
            assert mix["max_output_tokens"] == 111, mix
            none = data["r224none"]
            assert "context_length" not in none and "max_output_tokens" not in none, none
        finally:
            client.delete("/api/aggregates/r224mix", headers=hdr)
            client.delete("/api/aggregates/r224none", headers=hdr)

        # 6) 前端结构锚点
        root = Path(__file__).resolve().parent.parent
        chat = (root / "app" / "static" / "chat.html").read_text(encoding="utf-8")
        for anchor in ('id="gateMeta"', "function fmtTok(", "function metaText(", 
                       "function renderMeta(", "max_output_tokens", "context_length",
                       "modelMeta = _mm", "renderMeta();"):
            assert anchor in chat, f"chat.html 缺 R224 meta 展示锚点 {anchor!r}"
        # R226 起顶栏 meta 小字（tbMeta）撤掉（侧栏已有来源拆解，不重复）；key 门卡片 gateMeta 仍在
        assert "tbMeta" not in chat and "tbmeta" not in chat, "顶栏重复 meta 小字应已撤（R226）"
        idx = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
        for anchor in ("ctxPh", "跟随上游", "上游声明快照", "_extraWithoutMeta",
                       "v2.2.7 R224：刷新「上下文大小」列占位提示"):
            assert anchor in idx, f"index.html 缺 R224 锚点 {anchor!r}"
        assert "S.editCtx[name] = String(_v)" not in idx, "R215 自动预填已撤（留空 = 跟随上游）"
    finally:
        client.delete("/api/providers/r224p", headers=hdr)
        client.delete("/api/providers/r224q", headers=hdr)


# ---------------------------------------------------------------- R225 chat 页左侧信息栏（v2.2.7）
def test_r225_chat_sidebar_meta():
    """v2.2.7 R225：demo Chat 页对话主界面左侧信息栏（用户圈注定案 2026-12-25）——
    左侧栏展示所选模型 meta；同日用户纠偏：「原始 Key」不要在 chat 中显示 → 侧栏不回显 key
    （负断言守住）。R226 起侧栏内容改为 meta 来源拆解（本测试守侧栏骨架与 key 不回显）。"""
    from pathlib import Path
    chat = (Path(__file__).resolve().parent.parent / "app" / "static" / "chat.html").read_text(encoding="utf-8")
    for anchor in (
        '<aside class="side" id="side">',            # 左侧信息栏（顶栏下、对话列左）
        'id="sideMeta"',                             # meta 容器
        "function metaFields(id){",                  # 渲染函数
        "function renderSide(){",                    # 侧栏刷新入口
        'const m = modelMeta[id];',                  # 数据源仍为 /v1/models 条目缓存
        "该模型未返回 meta 字段",                       # 无 meta 兜底文案
        '@media (max-width:820px){.side{display:none}}',   # 窄屏隐藏
        '.cbody{display:flex;flex:1;min-height:0}',  # 两栏布局
    ):
        assert anchor in chat, f"chat.html 缺 R225 左侧信息栏锚点 {anchor!r}"
    # 用户纠偏（2026-12-25）：「原始 Key 不要在 chat 中显示」——侧栏 key 块 / 样式 / 绑定全撤，负断言守住
    for banned in ('id="sideKey"', "sideKey", "skey", "原始 Key"):
        assert banned not in chat, f"chat.html 不应回显原始 key（R225 纠偏）：命中 {banned!r}"
    # 挂钩点：renderMeta（切模型/拉模型）+ boot 初始化
    assert chat.count("renderSide();") >= 2, "renderSide 挂钩点不足（renderMeta/boot）"
    # 空状态/门禁/发送路径锚点仍在（防重构误删）
    for anchor in ('id="modelGateSel"', 'id="btnStart"', 'id="composer"', 'id="send"'):
        assert anchor in chat, f"chat.html 基本锚点被 R225 改版误删 {anchor!r}"


# ---------------------------------------------------------------- R226 meta 来源拆解（v2.2.7）
def test_r226_meta_sources(client, hdr, upstream_port):
    """v2.2.7 R226：/v1/models 给 meta_sources 来源拆解（chat 侧栏「上游原生 / 自定义 / 最终输出」的数据源），
    聚合模型逐条目来源 + 聚合 MIN 结果；chat 顶栏重复 meta 小字撤掉（用户定案 2026-12-25）。"""
    from pathlib import Path

    client.cookies.clear()
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    base = f"http://127.0.0.1:{upstream_port}/upmeta/v1"
    plat = "r226p"
    agg = "r226agg"
    r = client.post("/api/providers", headers=hdr, json={
        "platform": plat, "name": "R226 upmeta", "type": "openai",
        "base_url": base, "api_keys": ["pk"], "models": []})
    assert r.status_code == 200, r.text
    try:
        r = client.post(f"/api/providers/{plat}/refresh-models", headers=hdr)
        assert r.status_code == 200, r.text
        data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
        # 1) 上游透传：上游原生=快照值、自定义=None、最终输出=上游值、source=upstream
        ms = data[f"{plat}/up-both"]["meta_sources"]
        assert ms["context_length"] == {"upstream": 262144, "custom": None, "effective": 262144, "source": "upstream"}, ms
        assert ms["max_output_tokens"] == {"upstream": 32768, "custom": None, "effective": 32768, "source": "upstream"}, ms
        # 单查与列表一致
        single = client.get(f"/v1/models/{plat}/up-both", headers=bh).json()
        assert single["meta_sources"] == ms, single
        # 2) 上游只声明一半：没声明的字段两个来源都 None、effective None、source None
        ms2 = data[f"{plat}/up-out-only"]["meta_sources"]
        assert ms2["context_length"] == {"upstream": None, "custom": None, "effective": None, "source": None}, ms2
        assert ms2["max_output_tokens"]["source"] == "upstream", ms2
        # 什么都没声明的模型：meta_sources 仍在（两字段全 None）——侧栏据此显示「—」
        plain = data[f"{plat}/up-plain"]["meta_sources"]
        assert plain["context_length"]["effective"] is None and plain["max_output_tokens"]["effective"] is None, plain
        # 3) 自定义覆盖：custom 记自定义值，upstream 仍保留上游原值，source=custom
        rr = client.post("/api/providers", headers=hdr, json={
            "platform": plat, "name": "R226 upmeta", "type": "openai",
            "base_url": base, "api_keys": ["pk"],
            "models": ["up-bad", "up-both", "up-in-only", "up-or", "up-out-only", "up-plain"],
            "extra": {"model_context_length": {"up-both": 999},
                      "model_max_output_tokens": {"up-both": 111, "up-plain": 222}}})
        assert rr.status_code == 200, rr.text
        data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
        ms = data[f"{plat}/up-both"]["meta_sources"]
        assert ms["context_length"] == {"upstream": 262144, "custom": 999, "effective": 999, "source": "custom"}, ms
        assert ms["max_output_tokens"] == {"upstream": 32768, "custom": 111, "effective": 111, "source": "custom"}, ms
        assert ms["context_length"]["effective"] == data[f"{plat}/up-both"]["context_length"]
        # 自定义补上游没有的字段（up-plain 只有自定义 max_output_tokens）
        msp = data[f"{plat}/up-plain"]["meta_sources"]
        assert msp["max_output_tokens"] == {"upstream": None, "custom": 222, "effective": 222, "source": "custom"}, msp
        # 4) 聚合：逐条目来源 + 聚合 MIN（缺值条目 → 该字段聚合不暴露）
        ra = client.post("/api/aggregates", headers=hdr,
                         json={"name": agg, "entries": [f"{plat}/up-both", f"{plat}/up-out-only"]})
        assert ra.status_code == 200, ra.text
        data = {x["id"]: x for x in client.get("/v1/models", headers=bh).json()["data"]}
        ag = data[agg]
        assert ag["max_output_tokens"] == 111, ag              # min(111, 16384)
        assert "context_length" not in ag, ag                  # up-out-only 没窗口 → 聚合不暴露
        ams = ag["meta_sources"]
        assert ams["context_length"]["effective"] is None and ams["context_length"]["source"] is None, ams
        assert ams["max_output_tokens"]["effective"] == 111 and ams["max_output_tokens"]["source"] == "aggregate_min", ams
        ents = ams["max_output_tokens"]["entries"]
        assert [e["entry"] for e in ents] == [f"{plat}/up-both", f"{plat}/up-out-only"], ents
        assert ents[0]["resolved"] is True and ents[0]["upstream"] == 32768 and ents[0]["custom"] == 111, ents[0]
        assert ents[0]["effective"] == 111 and ents[0]["source"] == "custom", ents[0]
        assert ents[1]["resolved"] is True and ents[1]["upstream"] == 16384 and ents[1]["custom"] is None, ents[1]
        assert ents[1]["effective"] == 16384 and ents[1]["source"] == "upstream", ents[1]
        s_ag = client.get(f"/v1/models/{agg}", headers=bh).json()
        assert s_ag["meta_sources"] == ams, s_ag
        # 5) 前端：chat 侧栏来源拆解锚点 + 顶栏 meta 小字撤掉
        chat = (Path(__file__).resolve().parent.parent / "app" / "static" / "chat.html").read_text(encoding="utf-8")
        for anchor in ("meta_sources", "上游原生", "最终输出", "自定义覆盖", "上游透传", "聚合 MIN",
                       "聚合最终输出", "function tokCell(", "function srcTag(",
                       "const META_FIELD_LABELS =", "当前模型 meta 来源（/v1/models 合成）",
                       'id="sideMeta"'):
            assert anchor in chat, f"chat.html 缺 R226 来源拆解锚点 {anchor!r}"
        assert "tbMeta" not in chat and "tbmeta" not in chat, "顶栏 meta 小字应已撤（R226 用户定案）"
        assert 'id="gateMeta"' in chat, "key 门卡片 meta 小字保留"
    finally:
        client.delete(f"/api/aggregates/{agg}", headers=hdr)
        client.delete(f"/api/providers/{plat}", headers=hdr)


# ---------------------------------------------------------------- R227 商汤 / AMD Radeon Token Factory 模板（v2.2.7）
def test_r227_sensenova_radeon_presets(client, hdr):
    """v2.2.7 R227：上游模板 +2——商汤 SenseNova（日日新）与 AMD Radeon Token Factory。
    锁死 slug / 协议 / Base URL / 预置模型 / thinking_off / note，且不破坏「slug 与 base_url 全局不重复」。"""
    body = client.get("/api/providers", headers=hdr).json()
    by_slug = {p["platform"]: p for p in body["presets"]}
    sn = by_slug.get("sensenova")
    assert sn, "商汤 SenseNova 模板应在 presets 下拉里"
    assert sn["type"] == "openai"
    assert sn["base_url"] == "https://token.sensenova.cn/v1", sn["base_url"]
    assert sn["models"] == ["sensenova-6.9-flash", "sensenova-6.8-flash-lite", "deepseek-flash", "glm-5.3"], sn["models"]
    assert sn["thinking_off"] == "reasoning_effort", sn["thinking_off"]
    assert "reasoning_effort" in sn["note"] and "ANTHROPIC_BASE_URL" in sn["note"], sn["note"]
    rd = by_slug.get("radeon")
    assert rd, "AMD Radeon Token Factory 模板应在 presets 下拉里"
    assert rd["type"] == "openai"
    assert rd["base_url"] == "https://developer.amd.com.cn/radeon/api/v1", rd["base_url"]
    for m in ("MiMo-V2.6-Flash", "DeepSeek-V4.1-Flash-1017", "DeepSeek-V4-Flash-0731",
              "GLM-5.3-Flash", "Qwen3.8-27B", "Gemma-4-31B-IT",
              "MiniCPM-V-4.7-35B-A3B", "MiniCPM-V-4.7-1B", "MiniCPM5-2B"):
        assert m in rd["models"], f"Radeon 模板缺预置模型 {m}"
    assert "rc-" in rd["note"] and "429" in rd["note"] and "reasoning_effort" in rd["note"], rd["note"]
    # 全局不重复（新增模板不得撞已有 slug / base_url）
    slugs = [p["platform"] for p in body["presets"]]
    bases = [p["base_url"] for p in body["presets"]]
    assert len(slugs) == len(set(slugs)), slugs
    assert len(bases) == len(set(bases)), bases


# ---------------------------------------------------------------- R228 探测尊重已标注生成类 model_kind（v2.2.7）
def test_r228_probe_skips_chat_for_declared_gen_kinds(client, hdr, upstream_port):
    """生产反馈（商汤 sensenova-u1.6-lite 图像创作模型）：模型真实存在（官方 /models 列
    output_modalities=["image"]、POST /v1/images/generations 实测 200 出图 1024x1024），
    但 chat 端点固定 404 "model is not found"、报错里没有 /v1/images 提示 → 探测误判 removed 并写回清单。
    已显式标注 model_kind=image/video/audio_tts/audio_trans 的模型应与 live 同体例：
    跳过 chat ping 直接保留 + gen 标注（不写回、不误删）；未标注的同款 404 模型照旧 removed。"""
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r228gen", "name": "R228 declared gen(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-x404img", "m-x404vid", "m-x404tts", "m-x404tr", "m-x404plain", "fake-gpt"],
        "extra": {"model_kind": {"m-x404img": "image", "m-x404vid": "video",
                                 "m-x404tts": "audio_tts", "m-x404tr": "audio_trans"}}})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": "Bea" + "rer " + conftest._TEST_API_KEY}
    try:
        rp = client.post("/api/providers/r228gen/probe", headers=hdr, json={})
        assert rp.status_code == 200, rp.text
        j = rp.json()
        gen = {x["model"]: x for x in j["gen"]}
        for m, k in (("m-x404img", "image"), ("m-x404vid", "video"),
                     ("m-x404tts", "audio_tts"), ("m-x404tr", "audio_trans")):
            assert m in j["kept"], f"{m} 已标注 {k} 应保留: {j}"
            assert m not in [x["model"] for x in j["removed"]], j
            assert gen.get(m, {}).get("kind") == k, (m, j["gen"])
            assert "跳过 chat 探测" in gen[m]["reason"], gen[m]
        # 未标类型的同款 chat-404 模型照旧 removed（不放水）
        assert [x["model"] for x in j["removed"]] == ["m-x404plain"], j
        assert "fake-gpt" in j["kept"], j
        # 清单写回：4 个标注模型保留，只去掉真 404 的
        p = [x for x in client.get("/api/providers", headers=hdr).json()["data"]
             if x["platform"] == "r228gen"][0]
        assert p["models"] == ["m-x404img", "m-x404vid", "m-x404tts", "m-x404tr", "fake-gpt"], p["models"]
        assert (p.get("extra") or {}).get("model_kind", {}).get("m-x404img") == "image", p.get("extra")
        # 图像类标注的模型：chat 端点误入 → 400 指路 /v1/images；/v1/images/generations 透传可用
        rc = client.post("/v1/chat/completions", headers=bh, json={
            "model": "m-x404img", "messages": [{"role": "user", "content": "hi"}]})
        assert rc.status_code == 400 and "/v1/images" in rc.text, rc.text
        ri = client.post("/v1/images/generations", headers=bh, json={
            "model": "m-x404img", "prompt": "cat", "n": 1})
        assert ri.status_code == 200, ri.text
        assert ri.json()["data"][0]["url"].startswith("https://fake.example/gen-m-x404img-"), ri.text
    finally:
        client.delete("/api/providers/r228gen", headers=hdr)


# ---------------------------------------------------------------- R229 聚合条目加权轮询（v2.2.8）
def _agg_standalone_reg(entries, weights=None):
    """R229：不碰活实例/不读文件——手搓 Registry 只初始化 next_aggregate/report_aggregate
    用到的状态（聚合条目 + 权重 + 冷却 + 可解析的 upstreams）。"""
    import threading
    from app.registry import Registry, Upstream
    reg = Registry.__new__(Registry)
    reg._lock = threading.RLock()
    reg._agg_rr = {}
    reg._agg_cd = {}
    reg.aggregates = {"A": list(entries)}
    reg._agg_weights = {"A": list(weights or [1] * len(entries))}
    ups = []
    for e in entries:
        pf, m = e.split("/", 1)
        ups.append(Upstream.model_validate({"platform": pf, "base_url": "http://x",
                                            "enabled": True, "api_keys": ["k"], "models": [m]}))
    reg.upstreams = ups
    return reg


def test_r229_aggregate_weighted_round_robin():
    """R229：聚合条目加权轮询（镜像 next_key 的 key_weights 虚拟节点法）。
    判别点：① 权重 3:1:1 的 3 条目分布≈60/20/20；② 全权重缺省 → 纯轮换（相邻不重复）；
    ③ 高权重条目冷却中 → 本轮不选（即使权重最高）；④ 全冷却 → 回退轮询位（宁可试错）；
    ⑤ prune_stale 收窄条目时权重同步裁剪；⑥ aggregate_info 输出 weight。"""
    from collections import Counter
    import time
    reg = _agg_standalone_reg(["p1/m", "p2/m", "p3/m"], [3, 1, 1])
    c = Counter()
    for _ in range(6000):
        c[reg.next_aggregate("A")[2]] += 1
    tot = sum(c.values())
    r0 = c.get("p1/m", 0) / tot
    assert abs(r0 - 0.6) < 0.04, f"权重 3 条目应≈60%（实 {r0:.2f}）"
    assert abs(c.get("p2/m", 0) / tot - 0.2) < 0.04 and abs(c.get("p3/m", 0) / tot - 0.2) < 0.04, c

    # ② 全权重缺省 → 纯轮换（3 条目各 1/3，相邻不重复）
    reg2 = _agg_standalone_reg(["q1/m", "q2/m", "q3/m"])
    c2 = Counter(); last = None
    for _ in range(300):
        e = reg2.next_aggregate("A")[2]
        c2[e] += 1
        assert e != last, "全权重 1 纯轮换相邻两次不应选同一条目"
        last = e
    assert all(abs(c2[e] / 300 - 1 / 3) < 0.1 for e in ("q1/m", "q2/m", "q3/m")), c2

    # ③ 高权重条目冷却中 → 不选它
    reg3 = _agg_standalone_reg(["p1/m", "p2/m", "p3/m"], [3, 1, 1])
    reg3._agg_cd[("A", "p1/m")] = time.time() + 60
    c3 = Counter()
    for _ in range(200):
        c3[reg3.next_aggregate("A")[2]] += 1
    assert c3.get("p1/m", 0) == 0, "冷却中的条目即使高权重也不应被选到"
    assert c3.get("p2/m", 0) > 0 and c3.get("p3/m", 0) > 0, c3

    # ④ 全冷却 → 回退轮询位（仍返回一个）
    reg4 = _agg_standalone_reg(["p1/m", "p2/m"], [1, 1])
    reg4._agg_cd[("A", "p1/m")] = time.time() + 60
    reg4._agg_cd[("A", "p2/m")] = time.time() + 60
    got = reg4.next_aggregate("A")
    assert got is not None and got[2] in ("p1/m", "p2/m"), got

    # ⑤（prune 权重裁剪在 client 路径 test_r229_aggregate_weight_persist 里验证——独立 reg
    #    不落盘，prune removed>0 会 _persist_aggregates→_write，需真实文件态）

    # ⑥ aggregate_info 输出 weight
    reg6 = _agg_standalone_reg(["p1/m", "p2/m"], [3, 5])
    info = reg6.aggregate_info()
    assert [r["weight"] for r in info[0]["entries"]] == [3, 5], info


def test_r229_aggregate_weight_persist(client, hdr, upstream_port):
    """R229 持久化 round-trip：POST /api/aggregates 带 weights → 后端收口（缺位补 1 /
    越界封顶 MAX_KEY_SLOTS / 坏值回 1）→ aggregate_info 回读同值；无 weights 字段 → 全 1。"""
    for plat, m in (("r229a", "m1"), ("r229b", "m2"), ("r229c", "m3")):
        r = client.post("/api/providers", headers=hdr, json={
            "platform": plat, "name": f"R229 {plat}", "type": "openai",
            "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
            "models": [m]})
        assert r.status_code == 200, r.text
    try:
        ra = client.post("/api/aggregates", headers=hdr, json={
            "name": "r229w", "entries": ["r229a/m1", "r229b/m2", "r229c/m3"],
            "weights": [3, 99, "bad"]})
        assert ra.status_code == 200, ra.text
        assert ra.json()["weights"] == [3, 64, 1], ra.json()
        data = client.get("/api/aggregates", headers=hdr).json()["data"]
        a = [x for x in data if x["name"] == "r229w"][0]
        assert [r["weight"] for r in a["entries"]] == [3, 64, 1], a
        rb = client.post("/api/aggregates", headers=hdr, json={
            "name": "r229s", "entries": ["r229a/m1", "r229b/m2"], "weights": [5]})
        assert rb.json()["weights"] == [5, 1], rb.json()
        rc = client.post("/api/aggregates", headers=hdr, json={
            "name": "r229n", "entries": ["r229a/m1", "r229b/m2"]})
        assert rc.json()["weights"] == [1, 1], rc.json()
        # prune 权重裁剪（R229）：删平台 → 指向它的条目被清 + 权重同步（真实文件态）
        rp = client.post("/api/aggregates", headers=hdr, json={
            "name": "r229pr", "entries": ["r229a/m1", "r229b/m2"], "weights": [7, 5]})
        assert rp.status_code == 200, rp.text
        assert client.delete("/api/providers/r229b", headers=hdr).status_code == 200
        d2 = client.get("/api/aggregates", headers=hdr).json()["data"]
        ap = [x for x in d2 if x["name"] == "r229pr"]
        assert ap and len(ap[0]["entries"]) == 1, ap
        assert ap[0]["entries"][0]["entry"] == "r229a/m1", ap
        assert ap[0]["entries"][0]["weight"] == 7, ap
    finally:
        for n in ("r229w", "r229s", "r229n", "r229pr"):
            client.delete(f"/api/aggregates/{n}", headers=hdr)
        for plat in ("r229a", "r229b", "r229c"):
            client.delete(f"/api/providers/{plat}", headers=hdr)


# ---------------------------------------------------------------- v2.2.9 概览/用量数据展示优化（R230–R241）
def _v229_html():
    from pathlib import Path
    return (Path(__file__).resolve().parent.parent / "app" / "static" / "index.html").read_text(encoding="utf-8")


def test_r230_r241_frontend_anchors():
    """v2.2.9 概览/用量数据展示优化的前端锚点（R230–R241）。
    R230 金额自适应精度 / R231 概览 KPI 分层 + 状态条 + 状态条单位 / R232 延迟轴统一秒制 + 合计图例受 noTotal 控 /
    R233 明细可排序 + 占比数字 +（未路由）/ R235 环比徽章 / R236 健康 chips / R237 模型分布三维度 + 本月至今 /
    R238 每日 tokens 折线/堆叠切换 + 悬浮读数 / R239 分区粘性导航 / R240 刻度取整 + x 轴防重叠 + <1% + 错误原因抽 message /
    R241 main 1440 居中。"""
    h = _v229_html()
    need = [
        # R230 金额自适应精度（>=1 两位 / <1 最多四位 / <0.0001 显 <¥0.0001 / hover 全精度）
        'if(a < 0.0001) return sign + "<¥0.0001";',
        "maximumFractionDigits: a >= 1 ? 2 : 4}",
        "function fmtMoneyFull(", "function fmtTickTok(", "function fmtTickMoney(",
        # R231 KPI 分层 + 第二行状态条 + 同行单位统一
        "function fmtTokPair(", "function fmtDur(", 'class="statusbar"',
        '<div class="k">今日费用</div>', "实时语音 <b>${nf(live.turns || 0)}</b>",
        "const live = ov.live || {};",
        # R232 延迟轴统一秒制 + 幽灵「合计（虚线）」图例受 noTotal 控制
        'const secFmt = v => Number(v || 0) === 0 ? "0s"',
        "noTotal: true",
        "const totLegend = (keys.length > 1 && !opts.noTotal)",
        # R233 聚合明细：列头排序 + 占比数字 + 空平台名 + 费用列
        "function uSortBy(", "num sortable", "pctcell", "（未路由）", "全精度 ${fmtMoneyFull(rCost)}",
        # R234 失败 HTTP 状态改名（200 = 流被中断）
        "失败请求的 HTTP 状态（200 = 流被中断）",
        # R235 环比徽章 + compare=1
        "function deltaHtml(", "compare=1", 'class="delt ${cls}"',
        # R236 运行健康 chips
        "function healthChipsHtml(", "up_invalid", "down_exhausted",
        # R237 模型分布三维度 + 日均/本月至今/估全月
        "S.donutDim", "按费用", "group_by=model_only", "本月至今", "估全月",
        # R238 每日 tokens 折线/堆叠切换 + 悬浮读数
        "S.usageView", "stackedBarHtml(series)", 'fill="transparent"><title>${esc(tip)}</title></rect>',
        # R239 分区粘性导航
        'class="unanchor"', "function uScrollTo(", 'id="sec-usage-detail"', 'id="sec-usage-perf"',
        # R240 刻度取整 + x 轴防重叠 + 小占比 <1% + 错误摘要抽 message 可点跳日志
        "function pctStr(", 'return "<1%";', "function cleanErr(", "function jumpLogsError(",
        "lastLabeled",
        # R240b/c：整条轴统一量级单位；合计虚线计入量程；环形图过滤 0 值
        "function tickUnit(", "tickFmt(val, tickUnit(maxV))", "fmtTickTok(val, tickUnit(maxV))",
        "maxV = Math.max(maxV, Number(r.total || 0));",
        "dItems = dItems.filter(x => Number(x[1]) > 0);",
        # R235b：箭头跟数值方向、颜色表好坏；deltaHtml 极端比值收口
        'const arrow = diff > 0 ? "▲" : diff < 0 ? "▼" : "—";',
        'if(diff >= 999) txt = ">999%";',
        # R235：错误摘要点击按 HTTP 码分流（200 → aborted 筛选）
        'String(hs) === "200" ? "aborted" : "error"',
        # R241 main 1440 居中
        "max-width:1440px;margin:0 auto",
    ]
    miss = [x for x in need if x not in h]
    assert not miss, f"index.html 缺 v2.2.9 锚点: {miss}"
    # 旧 7 卡布局的「累计 tokens」KPI 卡已收进状态条（不再是独立 KPI 卡）
    assert '<div class="k">累计 tokens</div>' not in h, "概览仍保留旧「累计 tokens」KPI 卡"
    # 聚合明细四列可排序（请求 / 合计 / 费用 / 平均耗时）：表头 th 走 sortTh(k, …) → onclick=uSortBy('${k}')
    assert 'onclick="uSortBy(\'${k}\')"' in h, "聚合明细可排序表头未绑定 uSortBy"
    for k in ('sortTh("requests", "请求")', 'sortTh("total_tokens", "合计"',
              'sortTh("cost", "费用"', 'sortTh("avg_latency_ms", "平均耗时")'):
        assert k in h, f"聚合明细缺可排序列头: {k}"


def test_r233_summary_cost_and_aborted(client, hdr):
    """R233：/api/stats/summary 行带 cost（费用列）与 aborted（中断列）；errors 不再把 aborted 算失败；
    dkey 分支同样带 cost。"""
    store = client.app.state.store
    uid = 889001
    store.record(platform="r233p", model="m1", status="ok", user_id=uid,
                 prompt_tokens=60, completion_tokens=40, total_tokens=100, latency_ms=120, cost=1.25)
    store.record(platform="r233p", model="m1", status="error", user_id=uid, http_status=502, latency_ms=30)
    store.record(platform="r233p", model="m1", status="aborted", user_id=uid, http_status=200, latency_ms=400)
    store.record(platform="r233q", model="m2", status="ok", user_id=uid,
                 prompt_tokens=1, completion_tokens=1, latency_ms=10, cost=0.5)
    j = client.get("/api/stats/summary?days=30&group_by=platform&tenant=889001", headers=hdr).json()
    rows = {r["k"]: r for r in j["data"]}
    a = rows["r233p"]
    assert (a["requests"], a["errors"], a["aborted"]) == (3, 1, 1), a
    assert abs(a["cost"] - 1.25) < 1e-9, a
    assert abs(rows["r233q"]["cost"] - 0.5) < 1e-9, rows["r233q"]
    dk = client.get("/api/stats/summary?days=30&group_by=dkey&tenant=889001", headers=hdr).json()
    assert dk["data"] and all("cost" in r and "aborted" in r for r in dk["data"]), dk["data"]
    assert abs(sum(r["cost"] for r in dk["data"]) - 1.75) < 1e-9, dk["data"]


def test_r234_period_aborted_and_success_rate(client, hdr):
    """R234：period 成功率 = ok/(ok+error)；aborted 单列且不计入 errors；全 aborted 时兜底 1.0（不除零）。"""
    store = client.app.state.store
    uid = 889002
    for st in ("ok", "ok", "ok", "error", "aborted", "aborted"):
        store.record(platform="r234p", model="m", status=st, user_id=uid,
                     http_status=(429 if st == "error" else 200), latency_ms=50)
    j = client.get("/api/stats/period?days=30&tenant=889002", headers=hdr).json()
    assert (j["requests"], j["aborted"], j["errors"]) == (6, 2, 1), j
    assert abs(j["success_rate"] - 0.75) < 1e-4, j        # 3 / (3 + 1)，中断不参与
    uid2 = 889012
    store.record(platform="r234p", model="m", status="ok", user_id=uid2)
    store.record(platform="r234p", model="m", status="aborted", user_id=uid2)
    j2 = client.get("/api/stats/period?days=30&tenant=889012", headers=hdr).json()
    assert (j2["aborted"], j2["errors"], j2["success_rate"]) == (1, 0, 1.0), j2
    uid3 = 889013
    store.record(platform="r234p", model="m", status="aborted", user_id=uid3)
    j3 = client.get("/api/stats/period?days=30&tenant=889013", headers=hdr).json()
    assert j3["success_rate"] == 1.0 and j3["aborted"] == 1, j3


def test_r235_period_compare_prev(client, hdr):
    """R235：/api/stats/period?compare=1 附 prev（今日 → 昨日同时段；滚动区间 → 前一等长窗口；
    日历区间 → 前一同长日历区间）；不带 compare 时无 prev 键。"""
    from datetime import datetime, timedelta
    store = client.app.state.store
    uid = 889003
    t0 = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    # ts 体例同生产：带本地时区偏移（_ts_boundary / record 默认 astimezone）
    iso = lambda d: d.astimezone().isoformat(timespec="seconds")
    for off in (0, 1):
        store.record(platform="r235p", model="m", status="ok", user_id=uid,
                     ts=iso(t0 + timedelta(seconds=off)), total_tokens=10, cost=0.1)
    for off in (1, 2, 3):
        store.record(platform="r235p", model="m", status="ok", user_id=uid,
                     ts=iso(t0 - timedelta(days=1) + timedelta(seconds=off)),
                     total_tokens=5, cost=0.2)
    j = client.get("/api/stats/period?days=1&today=1&compare=1&tenant=889003", headers=hdr).json()
    assert j["requests"] == 2, j
    pv = j["prev"]
    assert pv["requests"] == 3, pv
    assert pv["tokens"] == 15 and abs(pv["cost"] - 0.6) < 1e-9, pv
    j0 = client.get("/api/stats/period?days=1&today=1&tenant=889003", headers=hdr).json()
    assert "prev" not in j0, j0
    jr = client.get("/api/stats/period?days=2&compare=1&tenant=889003", headers=hdr).json()
    assert jr["requests"] == 5 and jr["prev"]["requests"] == 0, jr
    d0 = t0.strftime("%Y-%m-%d")
    jc = client.get(f"/api/stats/period?from={d0}&to={d0}&compare=1&tenant=889003", headers=hdr).json()
    assert jc["requests"] == 2 and jc["prev"]["requests"] == 3, jc


def test_r236_overview_health(client, hdr, upstream_port):
    """R236：/api/overview 带 health（上游 key 冷却分级 / 下游 key 余额告警）；下游低余额/耗尽 +
    上游 401 冷却能被计入并可点击跳转。"""
    store = client.app.state.store
    h = client.get("/api/overview", headers=hdr).json()["health"]
    for k in ("up_keys", "up_cooling", "up_invalid", "up_limited",
              "down_keys", "down_low", "down_exhausted"):
        assert k in h and isinstance(h[k], int) and h[k] >= 0, (k, h)
    r1 = client.post("/api/keys", headers=hdr, json={"label": "r236-low", "balance": 0.5})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/keys", headers=hdr, json={"label": "r236-drain", "balance": 1.0})
    assert r2.status_code == 200, r2.text
    kid1, kid2 = r1.json()["id"], r2.json()["id"]
    store.charge_key(kid2, 2.0)        # 余额 1.0 扣 2.0 → -1.0（与 _balance_gate 同口径 = 已耗尽）
    try:
        h2 = client.get("/api/overview", headers=hdr).json()["health"]
        assert h2["down_low"] - h["down_low"] == 1, (h, h2)
        assert h2["down_exhausted"] - h["down_exhausted"] == 1, (h, h2)
    finally:
        client.delete(f"/api/keys/{kid1}", headers=hdr)
        client.delete(f"/api/keys/{kid2}", headers=hdr)
    rp = client.post("/api/providers", headers=hdr, json={
        "platform": "r236p", "name": "R236 p", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"], "models": ["m"]})
    assert rp.status_code == 200, rp.text
    uid = store.first_admin()["id"]
    reg = client.app.state.registry.get(uid)
    up = next(u for u in reg.upstreams if u.platform == "r236p")
    try:
        reg.report(up, 0, ok=False, http_status=401)
        h3 = client.get("/api/overview", headers=hdr).json()["health"]
        assert h3["up_cooling"] - h["up_cooling"] == 1, (h, h3)
        assert h3["up_invalid"] - h["up_invalid"] == 1, (h, h3)
    finally:
        reg._cooldown.pop(("r236p", 0), None)
        client.delete("/api/providers/r236p", headers=hdr)


# ---------------------------------------------------------------- R242 首字前 SSE 注释心跳（v2.2.9）
def test_r242_slow_first_byte_sse_heartbeat(client, hdr, upstream_port, monkeypatch):
    """R242：上游响应头晚于心跳间隔才回（m-slow3 睡 3s）→ relay 先回 200 响应头，
    等首字期间每 N 秒一行 SSE 注释 ": keepalive"，上游首字到达后照常透传（心跳不进正文，ok 日志照记）。"""
    import time
    from app import gateway as gw
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r242plat", "name": "R242 heartbeat fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-slow3"]})
    assert p.status_code == 200, p.text
    monkeypatch.setattr(gw, "SSE_HEARTBEAT_S", 0.4)
    try:
        t0 = time.perf_counter()
        with client.stream("POST", "/v1/chat/completions", headers=hdr, json={
                "model": "r242plat/m-slow3", "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}) as r:
            assert r.status_code == 200
            lines = list(r.iter_lines())
        elapsed = time.perf_counter() - t0
        assert lines.count(": keepalive") >= 2, f"慢首字期间应周期心跳: {lines[:8]}"
        assert lines[0] == ": keepalive", f"心跳须在首字之前: {lines[:4]}"
        events = sse_parse(lines)
        datas = [d for _, d in events]
        assert datas[-1] == "[DONE]"
        text = "".join((ch.get("delta") or {}).get("content") or ""
                       for d in datas[:-1] for ch in (json.loads(d).get("choices") or []))
        assert text == "hello from fake"
        rows = [x for x in client.app.state.store.recent(10)
                if x.get("model") == "m-slow3" and x.get("status") == "ok"]
        assert rows, "心跳后正常完成应记 ok 日志"
        assert rows[0]["ttft_ms"] >= 2500, rows[0]
        assert elapsed >= 2.5
    finally:
        client.delete("/api/providers/r242plat", headers=hdr)


def test_r242_slow_first_byte_upstream_error_frame(client, hdr, upstream_port, monkeypatch):
    """R242：进心跳模式后上游才失败（m-hbfail 睡 0.9s 回 400）→ 已发出的 200 SSE 里回错误帧
    （{"error": {code: upstream_error}}），请求日志记 error + 上游状态码 400。"""
    from app import gateway as gw
    p = client.post("/api/providers", headers=hdr, json={
        "platform": "r242err", "name": "R242 heartbeat err fake", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["m-hbfail"]})
    assert p.status_code == 200, p.text
    monkeypatch.setattr(gw, "SSE_HEARTBEAT_S", 0.25)
    try:
        r = client.post("/v1/chat/completions", headers=hdr, json={
            "model": "r242err/m-hbfail", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 200, "响应头已在心跳前发出 → HTTP 层恒 200"
        body = r.text
        assert ": keepalive" in body, body[:200]
        assert "fake slow fail" in body and "upstream_error" in body, body[:400]
        rows = [x for x in client.app.state.store.recent(10)
                if x.get("model") == "m-hbfail" and x.get("status") == "error"]
        assert rows and rows[0]["http_status"] == 400, rows
    finally:
        client.delete("/api/providers/r242err", headers=hdr)


def test_r242_fast_path_no_heartbeat(client, hdr):
    """R242：上游在心跳间隔内就回（fake-gpt）→ 走旧路径，流里没有任何 ": keepalive" 注释。"""
    r = client.post("/v1/chat/completions", headers=hdr, json={
        "model": "fake/fake-gpt", "stream": True,
        "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    assert ": keepalive" not in r.text
    datas = [d for _, d in sse_parse(r.text.splitlines())]
    assert datas[-1] == "[DONE]"
    text = "".join((ch.get("delta") or {}).get("content") or ""
                   for d in datas[:-1] for ch in (json.loads(d).get("choices") or []))
    assert text == "hello from fake"

# ---------------------------------------------------------------- v2.2.10 R243 Image demo 页落地（/demo/image + DEMO_PAGES 补位）
def test_r243_image_demo_page(client):
    """v2.2.10 R243：Image demo 页落地（app/static/image.html + config.DEMO_PAGES image 补位）：
    - 页面锚点（v2.2.10 R243 来源标注 / key 门 + 模型双下拉 / /v1/images 主链路 / 租户门禁
      /v1/demo-access / model_kind==="image" 过滤 / Authorization 运行时拼接 / 结果区
      url+b64_json 双形态兼容 / #studio[hidden] 防 display 覆盖）
    - 路由三分支随 image 发布变化：开关集未含 image → 404「已关闭」；/demo/video 仍是
      404「未发布」（唯一剩余预留位）；开关含 image → 200 + 页面锚点
    - /api/demo 只列已发布且开启的页（含 image，label「Image 图像」）
    - 旧锚点同步：image 落地后 main.py / .env.example / config.py 的「image/video 预留位」
      措辞清零（video 独占预留位）
    改 config.DEMO_ENABLED 在 finally 还原（模块级全局态，体例同 test_r222_demo_routes）。"""
    from pathlib import Path
    from app import config

    root = Path(__file__).resolve().parent.parent
    # ① 旧措辞同步：image 落地后「image/video 预留位」不再成立（video 独占）
    main_src = (root / "app" / "main.py").read_text(encoding="utf-8")
    cfg_src = (root / "app" / "config.py").read_text(encoding="utf-8")
    env_src = (root / ".env.example").read_text(encoding="utf-8")
    assert "image/video 页面待后续版本" not in main_src
    assert "但 video 页面待后续版本" in main_src
    assert "image/video" not in cfg_src and "image/video" not in env_src
    assert ("image.html", "Image 图像") in config.DEMO_PAGES.values()

    # ② 默认全关（测试环境无 RELAY_DEMO）：image 已发布 → 「已关闭」而非「未发布」
    r = client.get("/demo/image")
    assert r.status_code == 404 and "已关闭" in r.json()["detail"], r.text
    r = client.get("/demo/video")
    assert r.status_code == 404 and "未发布" in r.json()["detail"], r.text

    # ③ 开 image（模拟 RELAY_DEMO 含 image 重启后的模块态）：200 + 页面锚点
    _orig = set(config.DEMO_ENABLED)
    config.DEMO_ENABLED = {"image"}
    try:
        r = client.get("/demo/image")
        assert r.status_code == 200 and "text/html" in r.headers.get("content-type", ""), r.text[:200]
        for anchor in (
            "v2.2.10 R243",                        # 页面来源标注
            'id="modelGateSel"',                   # gate 卡片模型下拉（贴 key 后直接可下拉选）
            'id="modelSel"',                       # 顶栏模型下拉
            'id="btnStart"',                        # key 门「开始出图」
            'id="prompt"',                          # 提示词输入
            'id="sizeSel"',                          # 尺寸参数
            'id="nSel"',                             # 张数参数
            'id="btnGen"',                           # 生成键（生成中变取消）
            'id="results"',                          # 结果网格（url / b64 双形态）
            'id="sugs"',                             # 空状态建议气泡
            'id="baseEcho"',                         # API 基址回显（恒自动推导，无手填项）
            '"/images"',                              # /v1/images 主链路
            '"/demo-access"',                         # v2.2.6 R223 租户门禁先于模型拉取
            'model_kind === "image"',                 # 模型过滤与 R220 model_kind 同源（仅 image 型）
            '"Bea" + "rer "',                          # Authorization 头运行时拼接（页面不落 Bearer 字面量）
            "b64_json",                                # 产物形态兼容：url 直链 / b64 内联
            "#studio[hidden]{display:none}",            # 双状态常驻 DOM 时 hidden 属性不被 display 盖掉
        ):
            assert anchor in r.text, f"image.html 缺 R243 锚点 {anchor!r}"
        assert "Bearer" not in r.text, "image.html 不得含 Bearer 字面量（脱敏器体例）"

        # /api/demo：只列已发布且开启的页（当前仅 image 开启）
        demos = {d["name"]: d for d in client.get("/api/demo").json()["demos"]}
        assert set(demos) == {"image"}, demos
        assert demos["image"]["url"] == "/demo/image"
        assert demos["image"]["label"] == "Image 图像"
    finally:
        config.DEMO_ENABLED = _orig

    # ④ 三页齐开（RELAY_DEMO=live,chat,image 形态）：/api/demo 列 3 项、video 仍「未发布」
    _orig = set(config.DEMO_ENABLED)
    config.DEMO_ENABLED = {"live", "chat", "image"}
    try:
        assert client.get("/demo/image").status_code == 200
        assert client.get("/demo/chat").status_code == 200
        r = client.get("/demo/video")
        assert r.status_code == 404 and "未发布" in r.json()["detail"], r.text
        names = {d["name"] for d in client.get("/api/demo").json()["demos"]}
        assert names == {"live", "chat", "image"}, names
    finally:
        config.DEMO_ENABLED = _orig
# ---------------------------------------------------------------- v2.2.10 R244 /v1/images/edits 图像编辑/图生图透传端点
def test_r244_images_edits_endpoint(client, hdr, upstream_port):
    """v2.2.10 R244：POST /v1/images/edits 图像编辑/图生图（参考图）JSON 透传端点
    （商汤 SenseNova token.sensenova.cn/v1/images/edits 契约：JSON images:[{"image_url":…}]，
    非 OpenAI multipart；探测 2026-12-29 实测确认）：
    - 正常透传：model 改写上游名 + 参考图字段原样（假上游 RECEIVED 断言）+ output_info 捕获产物 url
    - 上游 4xx 透传 + error 行；未知模型 404 + model_not_found 行
    - 绑定门禁：有绑定 key 调未绑模型 → 403 model_not_bound
    - 不支持的上游类型（anthropic）→ 400 指路
    - 非 JSON 200 兜底（坑 16）：text/plain body 原样回传 + output_info 记 bytes/ct
    - kind guard：video 型标模型调 edits → 400 指 /v1/videos
    - extra.images_edits_path 覆盖（自定义路径）路由正确"""
    from tests import fake_upstream
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r244ed", "name": "R244 edits(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["edit-model", "m-editbad", "m-editplain", "vid-model"],
        "extra": {"model_kind": {"edit-model": "image", "vid-model": "video"}}})
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/providers", headers=hdr, json={
        "platform": "r244ed2", "name": "R244 edits override(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["ed2-model"],
        "extra": {"images_edits_path":
                  f"http://127.0.0.1:{upstream_port}/custom_image_edits"}})
    assert r2.status_code == 200, r2.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    store = client.app.state.store
    try:
        # ① 正常透传：images 参考图字段原样 + output_info 捕获 url
        fake_upstream.RECEIVED.clear()
        r = client.post("/v1/images/edits", headers=bh, json={
            "model": "r244ed/edit-model", "prompt": "把背景换成雪山", "n": 1,
            "watermark": False, "response_format": "url",
            "images": [{"image_url": "data:image/png;base64,iVBORw0KGgo"}]})
        assert r.status_code == 200, r.text
        assert r.json()["data"][0]["url"].startswith(
            "https://fake.example/edit-edit-model"), r.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/v1/images/edits"]
        assert got and got[0]["body"]["model"] == "edit-model", got
        assert got[0]["body"]["images"] == [{"image_url": "data:image/png;base64,iVBORw0KGgo"}], \
            "参考图字段必须原样透传"
        okrow = [x for x in store.recent(5) if x.get("model") == "edit-model"
                 and x.get("status") == "ok"]
        assert okrow and "edit-edit-model" in okrow[0].get("output_info", ""), okrow

        # ② 上游 4xx 透传 + error 行
        r = client.post("/v1/images/edits", headers=bh,
                        json={"model": "r244ed/m-editbad", "prompt": "x"})
        assert r.status_code == 400 and "fake image edits rejected" in r.text, r.text
        erow = [x for x in store.recent(5) if x.get("model") == "m-editbad"
                and x.get("status") == "error"]
        assert erow and erow[0].get("http_status") == 400, erow

        # ③ 未知模型 404 + model_not_found 行
        r = client.post("/v1/images/edits", headers=bh, json={"model": "no-such-r244"})
        assert r.status_code == 404 and "model_not_found" in r.text, r.text
        erow = [x for x in store.recent(5) if x.get("model") == "no-such-r244"
                and x.get("status") == "error"]
        assert erow and erow[0].get("http_status") == 404, erow

        # ④ 绑定门禁 403
        ck = client.post("/api/keys", headers=hdr, json={"label": "r244bound",
                                                         "models": ["r244ed/m-editbad"]})
        assert ck.status_code == 200, ck.text
        kbh = {"authorization": f"Bearer {ck.json()['key']}"}
        try:
            r = client.post("/v1/images/edits", headers=kbh,
                            json={"model": "r244ed/edit-model", "prompt": "x"})
            assert r.status_code == 403 and "model_not_bound" in r.text, r.text
        finally:
            client.delete(f"/api/keys/{ck.json()['id']}", headers=hdr)

        # ⑤ 不支持的上游类型（anthropic）→ 400 指路
        r3 = client.post("/api/providers", headers=hdr, json={
            "platform": "r244ant", "name": "R244 anthropic", "type": "anthropic",
            "base_url": "https://api.example-anthropic.local", "api_keys": ["ak"],
            "models": ["claude-x"]})
        assert r3.status_code == 200, r3.text
        try:
            r = client.post("/v1/images/edits", headers=bh,
                            json={"model": "r244ant/claude-x", "prompt": "x"})
            assert r.status_code == 400 and "OpenAI" in r.text, r.text
        finally:
            client.delete("/api/providers/r244ant", headers=hdr)

        # ⑥ 非 JSON 200 兜底（坑 16）
        r = client.post("/v1/images/edits", headers=bh,
                        json={"model": "r244ed/m-editplain", "prompt": "x"})
        assert r.status_code == 200 and r.text == "fake plain image bytes", \
            (r.status_code, r.text[:100])
        okrow = [x for x in store.recent(5) if x.get("model") == "m-editplain"
                 and x.get("status") == "ok"]
        assert okrow and "text/plain" in okrow[0].get("output_info", ""), okrow

        # ⑦ kind guard：video 型模型调 edits → 400 指 /v1/videos
        r = client.post("/v1/images/edits", headers=bh,
                        json={"model": "r244ed/vid-model", "prompt": "x"})
        assert r.status_code == 400 and "model_kind_mismatch" in r.text, r.text
        assert "/v1/videos" in r.text, r.text

        # ⑧ extra.images_edits_path 覆盖
        fake_upstream.RECEIVED.clear()
        r = client.post("/v1/images/edits", headers=bh,
                        json={"model": "r244ed2/ed2-model", "prompt": "x",
                              "images": [{"image_url": "https://a.example/a.png"}]})
        assert r.status_code == 200 and "custom-edit-ed2-model" in r.text, r.text
        got = [x for x in fake_upstream.RECEIVED if x["path"] == "/custom_image_edits"]
        assert got and got[0]["body"]["model"] == "ed2-model", got
    finally:
        client.delete("/api/providers/r244ed", headers=hdr)
        client.delete("/api/providers/r244ed2", headers=hdr)


# ---------------------------------------------------------------- v2.2.10 R245 图像能力描述符 /v1/models 合成透出 + 控制台输入框
def test_r245_image_caps_vision_input_model_index(client, hdr, upstream_port):
    """v2.2.10 R245 → R248：模型级图像能力描述符（extra.model_image_caps）经
    registry.model_index 合成进 /v1/models 条目（image_caps 字段，R214 context_length 同体例；
    未配置模型不带键）；单查 /v1/models/{id} 同透出；管理端 API extra 原样往返（控制台输入框
    组写的落库形态）；PRESET 三平台 note 含图像能力推荐值；控制台页结构锚点（输入区/保存组写函数）。
    R248 定案修订：model_vision_input 开关取消——旧数据残留该键时 /v1/models 不再透出 vision_input。"""
    import app.admin as admin
    r1 = client.post("/api/providers", headers=hdr, json={
        "platform": "r245cp", "name": "R245 caps(fake)", "type": "openai",
        "base_url": f"http://127.0.0.1:{upstream_port}/v1", "api_keys": ["pk"],
        "models": ["img-model", "vlm-model", "plain-chat"],
        "extra": {
            "model_kind": {"img-model": "image"},
            "model_image_caps": {"img-model": {
                "fns": ["t2i", "edit"],
                "input_images": {"style": "edits", "max": 3},
                "size": {"style": "tiers", "values": "1K,2K,4K",
                         "ratios": "1:1,16:9"},
                "quality": "standard,hd", "n_max": 1,
                "params": ["watermark", "seed"], "output": "url"}},
            # R248 前旧数据残留键（模拟历史平台 extra）——extra 自由键仍合法，但不再驱动 /v1/models
            "model_vision_input": {"vlm-model": True},
        }})
    assert r1.status_code == 200, r1.text
    bh = {"authorization": f"Bearer {conftest._TEST_API_KEY}"}
    try:
        ml = client.get("/v1/models", headers=bh)
        assert ml.status_code == 200, ml.text
        byid = {d["id"]: d for d in ml.json()["data"]}
        caps = byid["r245cp/img-model"].get("image_caps")
        assert caps == {"fns": ["t2i", "edit"],
                        "input_images": {"style": "edits", "max": 3},
                        "size": {"style": "tiers", "values": "1K,2K,4K",
                                 "ratios": "1:1,16:9"},
                        "quality": "standard,hd", "n_max": 1,
                        "params": ["watermark", "seed"], "output": "url"}, caps
        # R248：vision_input 不再透出（旧数据残留键惰性，chat 附图对所有 chat 模型默认支持）
        assert "vision_input" not in byid["r245cp/vlm-model"], byid["r245cp/vlm-model"]
        # 未配置模型不带键（缺省 = 今天行为）
        assert "image_caps" not in byid["r245cp/plain-chat"], byid["r245cp/plain-chat"]
        assert "vision_input" not in byid["r245cp/plain-chat"]
        # 单查同透出
        m1 = client.get("/v1/models/r245cp/img-model", headers=bh)
        assert m1.status_code == 200 and m1.json().get("image_caps") == caps, m1.text[:200]
        assert "vision_input" not in m1.json()
        m2 = client.get("/v1/models/r245cp/vlm-model", headers=bh)
        assert m2.status_code == 200 and "vision_input" not in m2.json(), m2.text[:200]
        # 管理端列表 extra 原样往返（旧键仍合法存储，仅不再驱动透出）
        pl = client.get("/api/providers", headers=hdr)
        assert pl.status_code == 200, pl.text
        prow = next(x for x in pl.json()["data"] if x["platform"] == "r245cp")
        assert (prow.get("extra") or {}).get("model_image_caps") == {"img-model": caps}, \
            (prow.get("extra") or {}).get("model_image_caps")
        assert (prow.get("extra") or {}).get("model_vision_input") == {"vlm-model": True}
    finally:
        client.delete("/api/providers/r245cp", headers=hdr)

    # PRESET 三平台 note 含「图像能力」推荐值（llmrelay-upstream-presets 三处同步之 PRESETS 侧）
    pres = {p["platform"]: p for p in admin.PRESETS}
    assert "图像能力" in pres["zhipu"]["note"] and "cogview-3-flash" in pres["zhipu"]["note"]
    assert "图像能力" in pres["agnes"]["note"] and "内联本端点" in pres["agnes"]["note"]
    assert "图像能力" in pres["sensenova"]["note"] and "edits 端点" in pres["sensenova"]["note"]

    # 控制台页结构锚点：输入区控件 + 组写函数（R248/R249 后：vision 相关锚点已撤）
    from pathlib import Path
    page = (Path(__file__).resolve().parent.parent / "app" / "static" / "index.html").read_text("utf-8")
    for tok in ("mc_style", "mc_fne", "capsChanged", "model_image_caps",
                "图像能力", "R249"):
        assert tok in page, f"index.html 缺 R245/R249 锚点: {tok}"
    for tok in ("S.editVision", "mc_vision", "支持图片输入"):
        assert tok not in page, f"index.html R248 后不应再有 vision 锚点: {tok}"


# ---------------------------------------------------------------- v2.2.10 R246 image.html 描述符驱动（参考图区 + 参数面板 + edits 端点走线）
def test_r246_image_page_caps_driven(client):
    """v2.2.10 R246：/demo/image 页按模型 image_caps 描述符渲染（R245 透出的字段驱动）：
    - 参考图区（文件 → 内存 DataURI / 贴 URL，不落服务器盘；张数/10MB 客户端预校验）
    - input_images.style 三态走线：none=隐藏+「仅支持文生图」小字 / inline=内联本端点字段
      （单张字符串、多张数组）/ edits=有参考图走 /v1/images/edits（JSON images:[{image_url}]）
    - 参数面板：尺寸值表（caps.size.values，未配置 = R243 默认 6 项）/ 比例 / 质量 /
      张数上限 n_max（=1 隐藏且不发 n）/ 附加参数（watermark/seed/negative_prompt 勾选显隐）
    - b64 产物下载按钮
    - 锚点全部落在 app/static/image.html 页面源码（前端零依赖规格，不引入外部库）"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "image.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R246",                  # 页面来源标注
            'id="refWrap"',                   # 参考图区容器（默认 hidden，caps 驱动显隐）
            'id="refFile"',                   # 文件多选（image/*）
            'id="refUrl"',                    # URL 直填
            'id="refThumbs"',                  # 缩略图（可删）
            'id="ratioSel"',                   # 比例（caps.size.ratios）
            'id="qualitySel"',                 # 质量（caps.quality）
            'id="seedIn"', 'id="wmIn"', 'id="negIn"',   # 附加参数（caps.params）
            "image_caps",                     # 描述符字段名（/v1/models 透出）
            "images/edits",                   # edits 端点走线
            "image_url",                      # 商汤 JSON 契约 images:[{image_url}]
            "该模型仅支持文生图",              # style=none 小字
            "不落盘",                          # 不落服务器盘注释
            "readAsDataURL",                  # 文件 → 内存 DataURI
            "REF_MAX_BYTES",                  # 10MB 客户端预校验
            'download="llmrelay-img',         # b64 产物下载按钮
    ):
        assert anchor in page, f"image.html 缺 R246 锚点: {anchor}"
    # R243 既有锚点未被 R246 破坏（key 门/模型过滤/结果双形态）
    for anchor in ('id="modelGateSel"', 'id="modelSel"', 'id="btnStart"',
                   'model_kind === "image"', "b64_json"):
        assert anchor in page, f"image.html R246 改坏了既有锚点: {anchor}"


# ---------------------------------------------------------------- v2.2.10 R247 chat.html 附图（图→文描述，A 方案；R248 定案修订：默认全支持）
def test_r247_chat_page_attachments(client):
    """v2.2.10 R247 → R248：/demo/chat 页附图（图→文描述）——A 方案落 chat.html（零依赖规格不变）：
    - 📎 附图按钮对所有 chat 模型默认显（R248 取消 vision_input 勾选；不再 JSON 配置）
    - 文件 → FileReader 内存 DataURI（0–3 张、10MB 预校验），不落服务器盘
    - user 消息 content 多模态块（image_url，OpenAI 格式）；无附图保持字符串形态（旧客户端不破）
    - 附图保留在 turns（多轮上下文）；切模型/新会话清待附图
    - 载荷规格不扩顶层字段（请求体仍 model/messages/stream/stream_options——image 是 content 块）
    锚点全部落在 app/static/chat.html 页面源码。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "chat.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R247",                  # 页面来源标注
            'id="attBtn"',                    # 📎 附图按钮（R248 起所有 chat 模型默认显）
            'id="attFile"',                   # 文件多选（image/*）
            'id="attRow"',                    # 待附图缩略行
            "image_url",                      # OpenAI 多模态 content 块
            "readAsDataURL",                 # 文件 → 内存 DataURI
            "ATT_MAX_BYTES",                  # 10MB 客户端预校验
            '$("attBtn").hidden = !$("modelSel").value;',   # R248：按钮显隐 = 有无选模型（不再 vision_input 驱动）
            "不落盘",                          # 不落服务器盘注释
    ):
        assert anchor in page, f"chat.html 缺 R247/R248 锚点: {anchor}"
    # R248：旧守卫已撤（非 vision 模型发送不再红字拦截，不支持图片输入由上游报错可见）
    for anchor in ("当前模型不支持图片输入", ".vision_input"):
        assert anchor not in page, f"chat.html R248 后不应再有 vision 守卫/字段: {anchor}"
    # 载荷规格不破：请求体顶层字段仍是 model/messages/stream/stream_options（R222 规格）
    assert 'JSON.stringify({ model, messages, stream: true, stream_options: { include_usage: true } })' in page, \
        "chat 请求体顶层载荷字段被 R247 扩了（image 只允许进 messages content 块）"


# ---------------------------------------------------------------- v2.2.10 R248/R249 vision_input 开关取消 + 图像能力输入区重排
def test_r248_vision_input_dropped_layout_regrid(client):
    """v2.2.10 R248/R249：用户定案两点——
    (1) R248 取消 model_vision_input 视觉输入勾选：chat demo 附图对所有 chat 模型默认支持，
        不再 JSON 配置（registry/main 不再挂 vision_input 键；控制台保存自动清旧键；
        图片仅请求体 DataURI 透传、服务器不落盘——无上传端点/写盘路径）；
    (2) R249 图像能力输入区重排：栅格两列（行标签 64px + 控件区），控件在自身区域 flex 换行、
        不跨列串排；参考图传法=内联本端点 时才显「字段名」输入框（mcStyleToggle）。
    锚点全部落在 app 源码（registry.py / main.py / index.html / chat.html）。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    reg = (root / "app" / "registry.py").read_text(encoding="utf-8")
    main = (root / "app" / "main.py").read_text(encoding="utf-8")
    for src, label in ((reg, "registry.py"), (main, "main.py")):
        assert "vision_input" not in src, f"{label} R248 后不应再有 vision_input（键已取消）"
    page = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    # R249 布局锚点：栅格两列 + 控件区 + 内联字段名条件显隐
    for anchor in (
            "grid-template-columns:64px 1fr",   # 行标签列宽
            "mcctl", "mclab", "mcunit",         # 控件区/内嵌标签/单位 span
            "mcStyleToggle",                    # 传法=内联时显字段名输入框
            "mc_fieldwrap",                     # 字段名条件显隐包裹
            "delete extra.model_vision_input",  # 保存清旧键
            "功能与参考图", "尺寸与质量", "出图与输出",   # 三行标签
    ):
        assert anchor in page, f"index.html 缺 R249 锚点: {anchor}"
    # R248 撤钩：vision 勾选/字段/说明 全部不留（文档性提及「R248 起取消」除外）
    for anchor in ("mc_vision", "S.editVision", "mcapv", "支持图片输入"):
        assert anchor not in page, f"index.html R248 后不应再有 vision 锚点: {anchor}"
    chat = (root / "app" / "static" / "chat.html").read_text(encoding="utf-8")
    assert "R248" in chat and '.vision_input' not in chat, "chat.html R248 修订未落地"
    # 服务器不落盘：无图片上传端点/写盘路径（relay 路由面无 /upload，demo 图片仅请求体 DataURI）
    assert "/upload" not in main and "upload" not in reg, "R248 后不应出现图片落盘路径"


# ---------------------------------------------------------------- v2.2.10 R250 image demo 页 curl 命令展示 + 切模型新起会话
def test_r250_image_page_curl_and_new_session(client):
    """v2.2.10 R250：image demo 页两处用户定案——
    (1) 显示可复制的 curl 调用命令（buildBody 与 generate 同源：页面实发 = 命令所见；
        端点随参考图三态 /images ↔ /images/edits；最少字段规格不变；key 用页内当前 key；
        本地参考图 DataURI 截断显示 + 提示换 URL）；
    (2) 切模型 = 新起会话（newSession 清提示词/参考图/参数/结果，不带旧模型内容进新模型）。
    锚点全部落在 app/static/image.html 页面源码。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "image.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R250",                     # 页面来源标注
            'id="curlBox"', "id=\"curlPre\"", "id=\"btnCopyCurl\"",   # curl 命令块
            "buildBody",                        # 请求体组装（generate 与 curl 展示同源）
            "renderCurl",                       # 命令实时重渲
            "newSession",                       # 切模型新起会话
            "切模型 = 新起会话",                 # 定案注释
            "curl -X POST",                    # 命令形态
            "已截断",                           # DataURI 截断提示
    ):
        assert anchor in page, f"image.html 缺 R250 锚点: {anchor}"
    # generate 不再自带内联组装（已抽 buildBody）；旧组装标志串只剩 buildBody 内一处
    assert page.count('let path = "/images"') == 1, "generate 内联组装未抽干净"
    # R246 既有锚点未被 R250 破坏（参考图区三态/参数面板/不落盘）
    for anchor in ('id="refWrap"', 'id="refFile"', "该模型仅支持文生图",
                   "images/edits", "readAsDataURL", "REF_MAX_BYTES"):
        assert anchor in page, f"image.html R250 改坏了既有锚点: {anchor}"


# ---------------------------------------------------------------- v2.2.10 R251 image demo：参考图 magic 预校验 + curl 无明文 key
def test_r251_image_page_magic_preflight_and_keyless_curl(client):
    """v2.2.10 R251：两处用户定案——
    (1) 参考图预校验②：magic bytes 嗅真实格式（PNG/JPEG/GIF/WEBP），文件声明 mime 与内容不符
        （实际 JPEG 却命名 .png 等）→ 自动纠正 DataURI 声明类型 + 黄字提示，不让错声明烧上游
        （商汤实测 400 "data URL media type does not match the image content"）；
    (2) curl 命令永不显明文 key：恒 <YOUR_API_KEY> 占位符（页面实发请求仍用页内 key，
        fetch 头运行时拼接，脱敏器体例不变）。
    锚点全部落在 app/static/image.html 页面源码。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "image.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R251",                        # 页面来源标注
            "sniffImageMagic", "MIME_BY_MAGIC",    # magic 嗅探 + 格式→mime 映射
            "readAsArrayBuffer",                   # 前 32 字节嗅探
            "已自动纠正 data URL 声明类型",          # 纠正黄字提示
            "<YOUR_API_KEY>",                      # curl 占位符
            "明文 key 不入命令",                    # 说明文案
    ):
        assert anchor in page, f"image.html 缺 R251 锚点: {anchor}"
    # 负向断言：curl 命令不再拼页内明文 key（R250 旧形 `"Bea" + "rer " + k` 撤钩）
    assert '("Bea" + "rer " + k)' not in page, "image.html R251 后 curl 不应再拼明文 key"


# ---------------------------------------------------------------- v2.2.10 R253 image demo 页：调用示例 curl / Python 双选项卡 + shell 转义修复
def test_r253_image_page_cmd_tabs_and_shell_escape(client):
    """v2.2.10 R253（用户定案：示例区补 Python 代码选项卡）——image demo 调用示例区改
    curl / Python 双选项卡：Python 示例 = requests 体例、与 curl 同源 buildBody 实时生成
    （jsonToPy 把请求体转 Python dict 字面量），key 同 <YOUR_API_KEY> 占位符体例，出图
    url/b64 双形态自动处理（同本页产物识别逻辑）；复制键跟当前可见卡走。
    顺带修复 R250 shell 转义 bug：-d 单引号转义旧形 4 个 source 反斜杠（含 ' 的 prompt
    会被替换成反斜杠），正解 2 个（'\\'' = 闭引号+转义引号+开引号）。
    锚点全部落在 app/static/image.html 页面源码。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "image.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R253",                        # 页面来源标注
            "tabCurl", "tabPy", 'id="pyPre"',      # 双选项卡 + Python pre
            "jsonToPy", "renderPy", "setCmdTab",   # 生成/切换
            "调用示例（随上方表单实时同步",          # summary 新文案
            "'\\\\''",                             # shell 单引号转义正解（2 反斜杠 source 形）
    ):
        assert anchor in page, f"image.html 缺 R253 锚点: {anchor}"
    # 负向断言：旧 4 反斜杠形撤净
    assert "'\\\\\\\\''" not in page, "image.html R253 后不应再有旧 4 反斜杠转义形"
    # R251 锚点不破坏
    for anchor in ("sniffImageMagic", "<YOUR_API_KEY>", "明文 key 不入命令"):
        assert anchor in page, f"image.html R253 改坏了 R251 锚点: {anchor}"


# ---------------------------------------------------------------- v2.2.10 R252 控制台图像能力配置弹窗化（行内整块 → 按钮 + 弹窗）
def test_r252_console_image_caps_modal(client):
    """v2.2.10 R252（用户定案：界面整洁）：编辑平台弹窗的模型行不再内联铺开「图像能力」三行栅格
    整块，改为「模型类型」选项前的「⚙ 图像能力」按钮（已配过带 ✓ 标）→ 点击弹出 #capsModal
    二级弹窗（capsFormHtml 生成同一份 R249 栅格，change 实时收集进 S.editCaps，保存随
    extra.model_image_caps 提交，机制不变；Esc/遮罩/× 关闭，关闭即刷新该行 ✓ 标）。
    锚点全落 app/static/index.html。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R252",                        # 页面来源标注
            'id="capsModal"', 'id="capsBody"', 'id="capsTitle"',   # 弹窗 DOM
            "openCapsModal", "closeCapsModal",    # 开/关
            "capsFormHtml", "collectCaps",        # 表单生成 / 收集
            "mcapsbtn", "⚙ 图像能力",             # 行内按钮（模型类型选项前）
            "refreshCapsBtn",                      # 关闭后刷新 ✓ 标
            # R249 栅格表单随弹窗化仍在（移进 capsFormHtml）
            "功能与参考图", "尺寸与质量", "出图与输出", "mcStyleToggle",
            "grid-template-columns:64px 1fr",
    ):
        assert anchor in page, f"index.html 缺 R252 锚点: {anchor}"
    # 负向断言：行内整块模板变量 capsHtml 撤净（表单只在弹窗内渲染，模型行 HTML 不含 .mcaps）
    assert "capsHtml" not in page, "index.html R252 后模型行不应再内联 capsHtml"


# ---------------------------------------------------------------- v2.2.10 R254 chat demo 页调用示例（curl / Python 双选项卡 · 按当前会话生成）
def test_r254_chat_page_cmd_sample(client):
    """v2.2.10 R254（用户定案：demo 页补 curl / Python 调用示例）——chat demo 页 ⚙ 弹窗内
    「调用示例」折叠区 = curl / Python 双选项卡（按当前会话生成：[系统提示词] + 历史 turns
    依次追加、最近一条用户消息即当前提问；无会话 → 中性默认样例；载荷与页面实发同源
    model/messages/stream/stream_options 固定字段（R219 规格不变））；key 恒 <YOUR_API_KEY>
    占位符（明文 key 不入示例，R251 体例，运行时拼接 "Bea"+"rer"）；本地附图 DataURI 截断
    + cmdNote 提示换 URL；curl -d 单引号转义用 R253 修复后的 2 反斜杠正解（-N 流式输出）；
    复制键跟当前可见卡走。锚点全部落在 app/static/chat.html 页面源码。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "chat.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R254",                        # 页面来源标注
            'id="curlPre"', 'id="pyPre"', 'id="cmdNote"',      # 双卡 + 附图截断提示
            'id="tabCurl"', 'id="tabPy"', 'id="btnCopyCmd"',  # 选项卡 + 复制键
            "renderCmdSample", "sampleSession", "jsonToPy", "setCmdTab",
            "curl -N -X POST",                    # 流式逐行输出
            "/chat/completions",
            "<YOUR_API_KEY>",
            '"Bea" + "rer <YOUR_API_KEY>"',       # 运行时拼接体例（脱敏器安全）
            "'\\\\''",                            # shell 单引号转义正解（2 反斜杠 source 形）
    ):
        assert anchor in page, f"chat.html 缺 R254 锚点: {anchor}"
    # 负向断言：旧 4 反斜杠转义形撤净（R253 正解）
    assert "'\\\\\\\\''" not in page, "chat.html R254 后不应再有旧 4 反斜杠转义形"
    # R247/R248 附图锚点不破坏
    for anchor in ('id="attBtn"', "attRow", "image_url"):
        assert anchor in page, f"chat.html R254 改坏了 R247/R248 锚点: {anchor}"


# ---------------------------------------------------------------- v2.2.10 R255 live demo 页调用示例（Python websockets 单卡）
def test_r255_live_page_ws_python_sample(client):
    """v2.2.10 R255（用户定案：live 示例形态 = Python websockets 单卡）——live demo 页主界面
    composer 下方「调用示例」折叠区 = Python 单卡（WS 实时双向语音协议，不套 REST curl 体例）：
    按当前 live 模型生成（WS 基址 autoWsBase() 真值 + ?model=；key 恒 <YOUR_API_KEY> 占位符，
    R251 体例——页内实发走握手 ?key=）；示例内容同页面实发：连接 → setup（models/ 前缀 + 双向
    转写）→ 16kHz PCM 音频帧（本地 wav 切块 base64，替代实时麦克风流）→ audioStreamEnd +
    turnComplete → 收 serverContent 转写 + 模型音频帧（24kHz PCM base64）存盘；文本轮次变体
    （clientContent.turns）注释附末尾；复制键复制 Python 卡。锚点全部落在
    app/static/live.html 页面源码。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "live.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R255",                        # 页面来源标注
            'id="livePyPre"', 'id="btnCopyLive"', 'id="liveCmdNote"',   # Python 单卡 + 复制 + 提示
            "renderLiveSample",                    # 生成（enterMain 预渲染 + 随模型刷新）
            "websockets.connect", "realtimeInput",  # 协议帧
            "audio/pcm;rate=16000", "audioStreamEnd", "turnComplete",
            "models/", "<YOUR_API_KEY>",
    ):
        assert anchor in page, f"live.html 缺 R255 锚点: {anchor}"
    # 负向断言：live 页无 REST curl 卡（WS 协议不套 curl 体例，用户定案单卡）
    assert 'id="tabCurl"' not in page and 'id="btnCopyCurl"' not in page, \
        "live.html R255 为 Python 单卡，不应有 curl 卡"
    # R251 既有占位体例不破坏（live 页 key 走握手 ?key=，页内实发拼接体例仍在）
    assert "&key=" in page, "live.html R255 改坏了握手 ?key= 体例"


# ---------------------------------------------------------------- v2.2.10 R256 chat demo 页调用示例挪主界面
def test_r256_chat_sample_moved_to_main_view(client):
    """v2.2.10 R256（用户定案：示例区挪主界面——对话列下方，与 image 页观感一致）——chat demo 页
    「调用示例」折叠区从 ⚙ 设置弹窗内整块挪到主界面 .right（composerwrap 之后），⚙ 弹窗只留
    key / 系统提示词 / 排错；生成逻辑零改动（R254 同源会话生成 / 双选项卡 / 占位符 / 转义 /
    sys 随动，enterChat 预渲染时机不变）。锚点：源码顺序 composer < cmdbox < modal（cmdbox
    已不在弹窗内）+ R254 锚点全部不破坏。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "chat.html").read_text(encoding="utf-8")
    i_composer = page.index('id="composer"')
    i_cmd = page.index('<details class="cmdbox"')
    i_modal = page.index('<div id="modal"')
    assert i_composer < i_cmd < i_modal, "R256：示例区应在主界面 composer 之后、设置弹窗之前"
    # R254 锚点不破坏（挪位后逻辑仍在）
    for anchor in (
            "renderCmdSample", "sampleSession", "jsonToPy", "setCmdTab",
            'id="curlPre"', 'id="pyPre"', 'id="tabCurl"', 'id="tabPy"', 'id="btnCopyCmd"',
            "curl -N -X POST", "/chat/completions", "<YOUR_API_KEY>",
    ):
        assert anchor in page, f"chat.html R256 改坏了 R254 锚点: {anchor}"


# ---------------------------------------------------------------- v2.2.10 R257 控制台模型参数设置弹窗化（「⚙ 参数」按钮 + #paramsModal）
def test_r257_console_model_params_modal(client):
    """v2.2.10 R257（用户定案：聊天模型前加参数设置按钮、弹窗表单设置 model_context_length /
    model_max_output_tokens，原「上下文大小」列输入框并入按钮，同图像能力 R252 体例）——控制台
    「编辑平台」模型行「⚙ 参数」按钮（所有模型行、模型类型选项前）→ #paramsModal 二级弹窗
    （paramsFormHtml 两行栅格：上下文大小[全行] + 最大输出 tokens[仅 chat 行]），change 实时收集
    进 S.editCtx / S.editMOut，保存随 extra.model_context_length / extra.model_max_output_tokens
    提交（R214/R183 语义不变：正整数 = 自定义、空 = 回落上游声明、'*' 通配高级 JSON 保留）；
    定案：原「上下文大小」列表头/列输入撤净并入弹窗（单一入口）。与 #capsModal 互斥。锚点全落 app/static/index.html。"""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    page = (root / "app" / "static" / "index.html").read_text(encoding="utf-8")
    for anchor in (
            "v2.2.10 R257",                        # 页面来源标注
            'id="paramsModal"', 'id="paramsBody"', 'id="paramsTitle"',   # 弹窗 DOM
            "openParamsModal", "closeParamsModal", "paramsFormHtml", "collectParams",
            "refreshParamsBtn", "mparamsbtn", "⚙ 参数",
            "mp_ctx",                               # 弹窗「上下文大小」行（R257 定案：列表列并入弹窗）
            "mp_mout",                              # 弹窗「最大输出 tokens」行（仅 chat 行）
            "S.editMOut", "model_max_output_tokens",
    ):
        assert anchor in page, f"index.html 缺 R257 锚点: {anchor}"
    # 上下文输入在弹窗内（.mp_ctx → S.editCtx → extra.model_context_length）
    assert 'class="mp_ctx"' in page, "index.html R257 定案：弹窗应含 mp_ctx 上下文行"
    # 负向断言：原「上下文大小」列表列撤净（表头 .hctx + 行输入 .mctx + 处理器 ctxChanged）
    for gone in ('class="mctx"', 'hcell hctx', "function ctxChanged("):
        assert gone not in page, f"index.html R257 定案后不应再有旧上下文列: {gone}"
    # R252 图像能力锚点不破坏（同槽位并存）
    for anchor in ('id="capsModal"', "openCapsModal", "capsFormHtml", "collectCaps", "mcapsbtn"):
        assert anchor in page, f"index.html R257 改坏了 R252 锚点: {anchor}"
    # R214 机制锚点不破坏
    for anchor in ("S.editCtx", "model_context_length", "availCtx"):
        assert anchor in page, f"index.html R257 改坏了 R214 锚点: {anchor}"
