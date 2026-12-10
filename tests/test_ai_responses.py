"""Responses wire contract; synthetic transports only, no live configuration."""
import asyncio
import copy
import json

import httpx
import pytest

from noti_gateway.plugins.ai.provider import AiError, ChatClient

BASE = "https://responses.example.test/v1"
KEY = "synthetic-key-for-response-tests"
MESSAGES = [{"role": "system", "content": "Be concise."}, {"role": "user", "content": "Hello"}]


def result(text="Hello world", **updates):
    data = {"id": "resp_synthetic", "status": "completed", "output": [
        {"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}
    ]}
    data.update(updates)
    return data


def sse(*events):
    return "".join("event: " + event["type"] + "\r\ndata: " + json.dumps(event, ensure_ascii=False) + "\r\n\r\n" for event in events).encode()


class Wire(httpx.AsyncByteStream):
    def __init__(self, payload, *, chunk=3, delay=0):
        self.payload, self.chunk, self.delay, self.closed = payload, chunk, delay, False

    async def __aiter__(self):
        for index in range(0, len(self.payload), self.chunk):
            if self.delay:
                await asyncio.sleep(self.delay)
            yield self.payload[index:index + self.chunk]

    async def aclose(self):
        self.closed = True


def collect(events, *, content_type="text/event-stream", protocol="response", streaming=True):
    async def run():
        requests = []
        wire = Wire(events, chunk=5)
        async def handle(request):
            requests.append(request)
            return httpx.Response(200, headers={"content-type": content_type}, stream=wire)
        async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handle)) as http:
            client = ChatClient(http, BASE, KEY, 2, protocol=protocol, session_id="synthetic-session")
            answer = [event async for event in client.stream(MESSAGES, model="synthetic")] if streaming else await client.complete(MESSAGES, model="synthetic")
        assert wire.closed
        return answer, requests
    return asyncio.run(run())


@pytest.mark.parametrize("protocol", ["response", "oc-response"])
def test_wire_body_endpoint_and_mapping(protocol):
    messages = copy.deepcopy(MESSAGES) + [{"role": "assistant", "content": "Previous"}, {"role": "user", "content": [{"type": "text", "text": "next"}]}]
    before = copy.deepcopy(messages)
    extra = {"max_tokens": 91, "tools": [{"type": "web_search"}], "thinking": {"type": "enabled"}}
    async def run():
        async with httpx.AsyncClient(trust_env=False, ) as http:
            client = ChatClient(http, BASE + "/responses", KEY, 2, protocol=protocol)
            assert client.endpoint == BASE + "/responses"
            assert ChatClient(http, BASE + "/chat/completions", KEY, 2, protocol=protocol).endpoint == BASE + "/responses"
            body = client.build_body(messages, model="synthetic", max_tokens=20, temperature=0.3, top_p=0.8, extra_body=extra)
            assert body == {"model": "synthetic", "input": before[:-1] + [{"role": "user", "content": [{"type": "input_text", "text": "next"}]}], "stream": False,
                            "temperature": 0.3, "top_p": 0.8, "max_output_tokens": 91,
                            "tools": [{"type": "web_search"}], "reasoning": {"effort": "medium", "summary": "auto"}}
            assert "messages" not in body and "thinking" not in body and "max_tokens" not in body
    asyncio.run(run())
    assert messages == before and extra["thinking"] == {"type": "enabled"}


@pytest.mark.parametrize("extra", [{"stream": True}, {"model": "other"}, {"input": []}, {"messages": []}, {"thinking": {"type": "other"}}, {"_deepseek_web": {"mode": "server"}}])
def test_reserved_controls_and_chat_only_web_rejected(extra):
    async def run():
        async with httpx.AsyncClient(trust_env=False, ) as http:
            with pytest.raises(AiError):
                ChatClient(http, BASE, KEY, 2, protocol="response").build_body(MESSAGES, model="synthetic", extra_body=extra)
    asyncio.run(run())


def test_oc_headers_are_opt_in_stable_scoped_and_opaque():
    async def run():
        requests = []
        async def handle(request):
            requests.append(request)
            return httpx.Response(200, json=result())
        async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handle)) as http:
            for protocol, sid in [("response", "openid-private"), ("oc-response", "openid-private"), ("oc-response", "openid-private"), ("oc-response", "other-session")]:
                await ChatClient(http, BASE, KEY, 2, protocol=protocol, session_id=sid).complete(MESSAGES, model="synthetic")
        normal, one, repeat, other = [row.headers for row in requests]
        assert all(name not in normal for name in ("originator", "session_id", "x-session-affinity", "x-session-id"))
        assert one["originator"] == "opencode" and one["user-agent"].startswith("opencode/2.5.1 (")
        assert one["session_id"] == one["x-session-affinity"] == one["x-session-id"] == repeat["session_id"]
        assert one["session_id"] != other["session_id"] and "openid-private" not in str(one)
        assert one["authorization"] == "Bearer " + KEY
        assert all(name not in one for name in ("chatgpt-account-id", "x-opencode-project", "x-opencode-client", "x-opencode-request"))
        assert all(row.url.path == "/v1/responses" and json.loads(row.content)["stream"] is False for row in requests)
    asyncio.run(run())


@pytest.mark.parametrize("streaming", [False, True])
def test_json_and_streaming_json_fallback(streaming):
    answer, requests = collect(json.dumps(result()).encode(), content_type="application/json", protocol="oc-response", streaming=streaming)
    assert (answer[-1]["answer"] if streaming else answer) == "Hello world"
    assert json.loads(requests[0].content)["stream"] is streaming
    if streaming:
        assert answer[-1]["metadata"]["streamed"] is False


def test_utf8_sse_reasoning_text_done_and_snapshot_are_not_duplicated():
    final = result("你好，世界")
    final["output"].insert(0, {"type": "reasoning", "summary": [{"type": "summary_text", "text": "想一想"}]})
    events = sse(
        {"type": "response.created", "response": {"status": "in_progress"}},
        {"type": "response.reasoning_summary_text.delta", "output_index": 0, "summary_index": 0, "delta": "想一想"},
        {"type": "response.reasoning_summary_text.done", "output_index": 0, "summary_index": 0, "text": "想一想"},
        {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "你好"},
        {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "，世界"},
        {"type": "response.output_text.done", "output_index": 1, "content_index": 0, "text": "你好，世界"},
        {"type": "response.output_item.done", "output_index": 1, "item": final["output"][1]},
        {"type": "response.completed", "response": final},
    )
    answer, _ = collect(events)
    assert "".join(row["text"] for row in answer if row["type"] == "delta") == "你好，世界"
    assert "".join(row["text"] for row in answer if row["type"] == "reasoning") == "想一想"
    assert answer[-1]["answer"] == "你好，世界" and answer[-1]["metadata"]["reasoning"] == "想一想"
    assert answer[-1]["metadata"]["streamed"] and answer[-1]["metadata"]["thinking_ms"] >= 0


def test_completed_snapshot_without_deltas_and_server_tools():
    final = result()
    final["output"].insert(0, {"type": "web_search_call", "id": "private-call-id", "status": "completed", "action": {"sources": [{"url": "https://example.org/doc", "title": "Documentation"}]}})
    final["output"][1]["content"][0]["annotations"] = [{"type": "url_citation", "url": "https://example.org/doc", "title": "Documentation"}]
    answer, _ = collect(sse({"type": "response.completed", "response": final}))
    assert answer[-1]["answer"].startswith("Hello world") and "https://example.org/doc" in answer[-1]["answer"]
    assert answer[-1]["metadata"]["tools"][0]["status"] == "completed"
    assert "private-call-id" not in json.dumps(answer)


@pytest.mark.parametrize("events", [
    sse({"type": "response.output_text.delta", "delta": "partial"}),
    sse({"type": "response.incomplete", "response": {"status": "incomplete"}}),
    sse({"type": "response.failed", "response": {"error": {"message": KEY}}}),
    sse({"type": "response.completed", "response": result(status="incomplete")}),
    sse({"type": "response.refusal.done", "refusal": "cannot"}),
    sse({"type": "response.completed", "response": result(output=[{"type": "function_call", "name": "shell", "arguments": KEY}])}),
    sse({"type": "response.output_text.delta", "delta": "partial"}) + b"data: [DONE]\n\n",
    sse({"type": "response.output_text.delta", "delta": "different"}, {"type": "response.completed", "response": result("final")}),
])
def test_no_success_on_truncation_error_refusal_or_local_tool_request(events):
    with pytest.raises(AiError) as error:
        collect(events)
    assert KEY not in str(error.value) and BASE not in str(error.value)


@pytest.mark.parametrize("status", ["failed", "incomplete", "cancelled", "in_progress"])
def test_nonstream_requires_completed_response(status):
    with pytest.raises(AiError):
        collect(json.dumps(result(status=status)).encode(), content_type="application/json", streaming=False)


def test_response_privacy_masks_secrets_split_between_deltas():
    text = "secret " + KEY + " endpoint " + BASE + "/responses"
    answer, _ = collect(sse(*[{"type": "response.output_text.delta", "delta": text[i:i + 4]} for i in range(0, len(text), 4)], {"type": "response.completed", "response": result(text)}))
    rendered = json.dumps(answer, ensure_ascii=False)
    assert KEY not in rendered and BASE not in rendered


@pytest.mark.parametrize("kind", ["function_call", "custom_tool_call", "computer_call", "local_shell_call", "shell_call", "apply_patch_call", "mcp_approval_request"])
def test_local_tool_requests_are_not_mistaken_for_completed_answers(kind):
    final = result("Pre-tool commentary")
    final["output"].append({"type": kind, "id": "synthetic", "status": "in_progress"})
    with pytest.raises(AiError, match="工具"):
        collect(sse({"type": "response.completed", "response": final}))


@pytest.mark.parametrize("snapshot", [result(output=[]), result("", output=[]), result(output=[{"type": "reasoning", "summary": []}])])
def test_final_snapshot_cannot_omit_streamed_text(snapshot):
    with pytest.raises(AiError, match="不一致"):
        collect(sse({"type": "response.output_text.delta", "delta": "partial"}, {"type": "response.completed", "response": snapshot}))


def test_out_of_order_output_is_rejected_and_never_saved_as_success():
    final = result("first")
    final["output"].append(result("second")["output"][0])
    with pytest.raises(AiError, match="顺序"):
        collect(sse({"type": "response.output_text.delta", "output_index": 1, "delta": "second"},
                    {"type": "response.output_text.delta", "output_index": 0, "delta": "first"},
                    {"type": "response.completed", "response": final}))


def test_timeout_and_closing_generator_close_transport():
    async def run():
        wire = Wire(sse({"type": "response.output_text.delta", "delta": "Hello"}), delay=0.05)
        async def handle(request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=wire)
        async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handle)) as http:
            client = ChatClient(http, BASE, KEY, 0.01, protocol="response")
            with pytest.raises(AiError, match="超时"):
                _ = [event async for event in client.stream(MESSAGES, model="synthetic")]
            assert wire.closed
            wire.delay = 0
            wire.closed = False
            events = ChatClient(http, BASE, KEY, 2, protocol="response").stream(MESSAGES, model="synthetic")
            async for event in events:
                if event["type"] == "delta":
                    break
            await events.aclose()
            assert wire.closed
    asyncio.run(run())


def test_legacy_chat_and_unknown_protocol():
    async def run():
        requests = []
        async def handle(request):
            requests.append(request)
            return httpx.Response(200, json={"choices": [{"message": {"content": "legacy"}}]})
        async with httpx.AsyncClient(trust_env=False, transport=httpx.MockTransport(handle)) as http:
            client = ChatClient(http, BASE, KEY, 2)
            assert await client.complete(MESSAGES, model="legacy") == "legacy"
            assert requests[0].url.path == "/v1/chat/completions"
            assert "originator" not in requests[0].headers
            invalid = ChatClient(http, BASE, KEY, 2, protocol="invalid")
            with pytest.raises(AiError, match="协议无效"):
                await invalid.complete(MESSAGES, model="synthetic")
            with pytest.raises(AiError, match="协议无效"):
                _ = [event async for event in invalid.stream(MESSAGES, model="synthetic")]
    asyncio.run(run())
