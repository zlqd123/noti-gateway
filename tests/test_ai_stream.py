"""Main-style, fully offline provider streaming tests (no config, AI or QQ I/O)."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.plugins.ai.provider import AiError, ChatClient  # noqa: E402

BASE = "https://synthetic-provider.example/v1"
KEY = "synthetic-offline-secret-key-123456"
MESSAGES = [{"role": "user", "content": "synthetic question"}]


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def frame(value, *, ending="\n\n") -> bytes:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return ("data: " + text + ending).encode("utf-8")


def delta(**fields) -> dict:
    return {"choices": [{"delta": fields, "finish_reason": None}]}


def terminal() -> bytes:
    return frame({"choices": [{"delta": {}, "finish_reason": "stop"}]})


def fragments(raw: bytes) -> list[bytes]:
    sizes, result, offset = (1, 2, 7, 3, 11), [], 0
    while offset < len(raw):
        size = sizes[len(result) % len(sizes)]
        result.append(raw[offset:offset + size])
        offset += size
    return result


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, *, block=False):
        self.chunks = chunks
        self.block = block
        self.closed = False
        self.waiting = asyncio.Event()
        self.never = asyncio.Event()

    async def __aiter__(self):
        for item in self.chunks:
            if isinstance(item, tuple):
                delay, item = item
                await asyncio.sleep(delay)
            yield item
        if self.block:
            self.waiting.set()
            await self.never.wait()

    async def aclose(self):
        self.closed = True


async def run_stream(chunks, *, content_type="text/event-stream", status=200,
                     timeout=2, base=BASE, key=KEY, params=None):
    wire = Chunks(chunks)
    seen, events = [], []

    async def handler(request):
        seen.append(request)
        return httpx.Response(status, headers={"content-type": content_type}, stream=wire)

    error = None
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ChatClient(http, base, key, timeout)
        try:
            async for event in client.stream(MESSAGES, model="synthetic-model", **(params or {})):
                events.append(event)
        except AiError as exc:
            error = str(exc)
    return events, seen, wire, error


def done(events):
    rows = [event for event in events if event["type"] == "done"]
    check(len(rows) == 1, "exactly one successful done event")
    return rows[0]


def joined(events, kind):
    return "".join(event["text"] for event in events if event["type"] == kind)


async def sse_framing_reasoning_and_timing():
    first = (b"\xef\xbb\xbf: keepalive\r\n\r\n" +
             b"event: ping\r\ndata: keepalive\r\n\r\n" +
             frame(delta(reasoning_content="\u601d\u8003 "), ending="\r\n\r\n") +
             frame(delta(reasoning_content=[{"type": "text", "text": "carefully."}]), ending="\r\n\r\n"))
    multi = ('data: {"choices": [\r\n'
             'data: {"delta": {"content": "\u6b63\u6587 "}, "finish_reason": null}]}\r\n\r\n').encode()
    tail = (frame(delta(content=[{"type": "text", "text": "answer."}])) +
            frame({"choices": [], "usage": {"total_tokens": 9}}) + terminal())
    events, requests, wire, error = await run_stream(
        fragments(first) + [(0.015, multi)] + fragments(tail),
        params={"temperature": 0.4, "extra_body": {"thinking": {"type": "enabled"}, "vendor": 7}},
    )
    check(error is None and wire.closed, "fragmented successful SSE closes response")
    result = done(events)
    check(joined(events, "reasoning") == "\u601d\u8003 carefully.", "reasoning string/list remain incremental and separate")
    check(joined(events, "delta") == "\u6b63\u6587 answer." == result["answer"], "body string/list and whitespace are preserved")
    metadata = result["metadata"]
    check(metadata["reasoning"] == joined(events, "reasoning"), "done carries complete reasoning")
    check(metadata["version"] == 1 and metadata["streamed"] is True, "versioned streamed metadata")
    check(isinstance(metadata["thinking_ms"], int) and metadata["thinking_ms"] >= 5,
          "thinking duration measures observed reasoning to body, not request wait")
    check(metadata["elapsed_ms"] >= metadata["thinking_ms"] and metadata["tools"] == [], "elapsed is total and no invented tools")
    check([event for event in events if event["type"] == "status"] == [
        {"type": "status", "phase": "connecting", "message": "\u6b63\u5728\u8fde\u63a5 AI \u670d\u52a1\u2026"},
        {"type": "status", "phase": "generating", "message": "\u6b63\u5728\u751f\u6210\u56de\u7b54\u2026"},
    ], "status messages are fixed, never provider text")
    body = json.loads(requests[0].content)
    check(body["stream"] is True and body["thinking"] == {"type": "enabled"} and body["vendor"] == 7,
          "stream and explicit thinking wire fields pass through")
    check(len(requests) == 1 and requests[0].headers["authorization"] == "Bearer " + KEY, "one authenticated request")


async def done_terminal_and_no_fake_thinking():
    events, _, wire, error = await run_stream([(0.015, frame(delta(content="plain"))), frame("[DONE]")])
    result = done(events)
    check(error is None and wire.closed and result["answer"] == "plain", "DONE is a valid terminal")
    check(result["metadata"]["thinking_ms"] is None and result["metadata"]["reasoning"] == "",
          "waiting without reasoning is never reported as thinking")
    events, _, _, error = await run_stream([frame(delta(reasoning_content="private reasoning")), frame("[DONE]")])
    check(error is not None and not any(event["type"] == "done" for event in events), "reasoning never substitutes for an absent body")
    events, _, _, error = await run_stream([frame(delta(content="without terminal"))])
    check(error and "\u63d0\u524d\u4e2d\u65ad" in error and not any(e["type"] == "done" for e in events), "EOF cannot silently succeed")


async def json_fallback():
    payload = {"choices": [{"message": {
        "reasoning_content": [{"text": "JSON reasoning"}],
        "content": [{"type": "text", "text": "JSON answer"}],
    }}]}
    events, requests, wire, error = await run_stream([json.dumps(payload).encode()], content_type="application/json")
    result = done(events)
    check(error is None and wire.closed and len(requests) == 1, "JSON fallback is the same single response, not a retry")
    check(result["answer"] == "JSON answer" and result["metadata"]["reasoning"] == "JSON reasoning", "JSON fields remain separated")
    check(result["metadata"]["streamed"] is False and result["metadata"]["thinking_ms"] is None, "JSON invents no thinking duration")
    payload["choices"][0]["message"]["content"] = None
    events, _, _, error = await run_stream([json.dumps(payload).encode()], content_type="application/json")
    check(error is not None and not any(e["type"] == "done" for e in events), "JSON reasoning-only is not an answer")
    payload["choices"][0]["message"]["content"] = "truncated JSON"
    payload["choices"][0]["finish_reason"] = "length"
    events, _, _, error = await run_stream([json.dumps(payload).encode()], content_type="application/json")
    check(error and not any(e["type"] == "done" for e in events), "JSON non-success finish reasons cannot save partial answers")


async def upstream_tools_only_when_observed():
    raw_id = "upstream-" + KEY
    frames = [
        frame(delta(tool_calls=[{"index": 0, "id": raw_id, "type": "function", "function": {"name": "search", "arguments": "private query"}}])),
        frame(delta(tool_calls=[{"index": 0, "id": "id-suffix", "function": {"name": "search", "arguments": "untrusted arguments with " + KEY}}])),
        frame(delta(server_tool_calls=[{"id": "read-id", "type": "deepseek_read_url", "status": "running"}])),
        frame(delta(server_tool_calls=[{"id": "read-id", "type": "deepseek_read_url", "status": "completed", "duration_ms": 13,
                                      "sources": ["https://example.org/source", "http://127.0.0.1/private",
                                                  "https://example.org/path?token=source-secret", "http://127.1/private",
                                                  "https://%31%32%37.0.0.1/private", "https://example.org/%0aunsafe", BASE]}])),
        frame(delta(content="tool-backed answer")), terminal(),
    ]
    events, _, _, error = await run_stream(frames)
    check(error is None, "explicit upstream tool records stream successfully")
    tools = [event for event in events if event["type"] == "tool"]
    check([event["status"] for event in tools] == ["observed", "running", "completed"], "call declarations do not invent execution transitions")
    check(tools[1]["id"] == tools[2]["id"] != tools[0]["id"], "tool IDs stay stable and unrelated to upstream ID contents")
    check(tools[0]["name"] == "search" and tools[2]["name"] == "read_url", "known tool aliases are normalized")
    check(tools[2]["sources"] == ["https://example.org/source"] and tools[2]["source_count"] == 1,
          "tool sources are restricted to safe public URLs")
    check(tools[2]["duration_ms"] == 13 and len(done(events)["metadata"]["tools"]) == 2, "done contains final tool rows")
    serialized = json.dumps(events)
    check(KEY not in serialized and "private query" not in serialized and "source-secret" not in serialized and raw_id not in serialized,
          "IDs, arguments and rejected sources never escape")
    events, requests, _, error = await run_stream([frame(delta(content="no tools executed")), terminal()],
        params={"extra_body": {"thinking": {"type": "enabled"}, "_deepseek_web": {"mode": "server"}}})
    check(error is None and done(events)["metadata"]["tools"] == [], "registration alone is not tool execution")
    body = json.loads(requests[0].content)
    check(body["thinking"] == {"type": "enabled"} and len(body["tools"]) == 2 and "_deepseek_web" not in body,
          "server tool registration preserves explicit thinking and removes control field")
    frames = [frame(delta(tool_calls=[{"index": 0, "id": "fn", "function": {"name": "get_"}}])),
              frame(delta(tool_calls=[{"index": 0, "function": {"name": "weather", "arguments": "ignored"}}])),
              frame(delta(content="function observed")), terminal()]
    events, _, _, error = await run_stream(frames)
    check(error is None and done(events)["metadata"]["tools"][0]["name"] == "get_weather", "fragmented safe function names share one stable row")


async def api_retrieval_policy():
    events, paths = [], []

    async def handler(request):
        paths.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path.endswith("/tools/search"):
            check(events[-1]["type"] == "tool" and events[-1]["status"] == "running", "running is emitted immediately before a real tool call")
            check(body == {"query": "synthetic question", "count": 3, "need_content": True}, "bounded existing search API shape")
            return httpx.Response(200, json={"results": [{"title": "Public source", "url": "https://example.org/guide", "content": "retrieved text"}]})
        check("retrieved text" in body["messages"][-1]["content"] and body["stream"] is True, "retrieval context is passed only to chat")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Chunks([frame(delta(content="grounded answer")), terminal()]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        async for event in ChatClient(http, BASE, KEY, 2).stream(MESSAGES, model="model", extra_body={"_deepseek_web": {"mode": "api", "count": 3}}):
            events.append(event)
    check(paths == ["/v1/tools/search", "/v1/chat/completions"], "one search then chat, no fallback")
    tools = [e for e in events if e["type"] == "tool"]
    check([e["status"] for e in tools] == ["running", "completed"] and tools[0]["id"] == tools[1]["id"], "real search lifecycle has one ID")
    check(tools[1]["source_count"] == 1 and "https://example.org/guide" in done(events)["answer"], "real safe search sources appear in metadata and answer")
    check("searching" in [e.get("phase") for e in events] and done(events)["metadata"]["thinking_ms"] is None,
          "search is status, never fake thinking")

    paths, fetched = [], []

    async def fetch_handler(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/tools/fetch"):
            fetched.append(json.loads(request.content)["url"])
            return httpx.Response(200, json={"title": "Fetched", "content": "page content"})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Chunks([frame(delta(content="fetched answer")), terminal()]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(fetch_handler)) as http:
        client = ChatClient(http, BASE, KEY, 2)
        events = [event async for event in client.stream(
            [{"role": "user", "content": "Read https://example.org/a https://example.com/b https://example.net/c"}],
            model="model", extra_body={"_deepseek_web": {"mode": "api"}},
        )]
    check(fetched == ["https://example.org/a", "https://example.com/b"] and len(paths) == 3 and not any("search" in p for p in paths),
          "at most two explicit fetches take priority over search")
    check(len(done(events)["metadata"]["tools"]) == 2, "fetch lifecycles persist as two final tool rows")

    paths, events = [], []

    async def fail_handler(request):
        paths.append(request.url.path)
        return httpx.Response(403, json={"error": {"message": KEY + BASE + "PRIVATE_PAYLOAD"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_handler)) as http:
        try:
            async for event in ChatClient(http, BASE, KEY, 2).stream(MESSAGES, model="model", extra_body={"_deepseek_web": {"mode": "api"}}):
                events.append(event)
        except AiError as exc:
            check("403" in str(exc) and KEY not in str(exc) and "PRIVATE_PAYLOAD" not in str(exc), "tool HTTP error is fixed and sanitized")
        else:
            raise AssertionError("expected tool failure")
    check(paths == ["/v1/tools/search"] and [e["status"] for e in events if e["type"] == "tool"] == ["running", "failed"],
          "failed real tool has failed row and never silently disables tools or retries")


async def privacy_across_chunks():
    for cut in range(1, len(KEY)):
        for field in ("content", "reasoning_content"):
            frames = [frame(delta(**{field: "before " + KEY[:cut]})), frame(delta(**{field: KEY[cut:] + " after"}))]
            if field == "reasoning_content":
                frames.append(frame(delta(content="safe answer")))
            events, _, _, error = await run_stream(frames + [terminal()])
            check(error is None and KEY not in json.dumps(events), "configured key is masked at every chunk boundary in both channels")
            text = joined(events, "delta" if field == "content" else "reasoning")
            check(text == "before [\u5df2\u9690\u85cf] after", "cross-chunk masking preserves surrounding text")
    endpoint = BASE + "/chat/completions"
    private_url = "https://example.org/private?access_token=UNRELATED_QUERY_SECRET"
    for raw in (endpoint, private_url, private_url.replace("https://", "hTtPs://")):
        for cut in (1, 5, len(raw) // 2, len(raw) - 1):
            events, _, _, error = await run_stream([frame(delta(content="link " + raw[:cut])), frame(delta(content=raw[cut:] + " end")), terminal()])
            check(error is None and raw not in json.dumps(events) and "UNRELATED_QUERY_SECRET" not in json.dumps(events)
                  and "synthetic-provider.example" not in json.dumps(events), "endpoint and secret-query URLs are held and masked across chunks")
    base = "https://private-provider.example/v1?api_key=CONFIG_QUERY_SECRET"
    events, _, _, error = await run_stream([frame(delta(content="CONFIG_QUERY_")), frame(delta(content="SECRET body")), terminal()], base=base)
    check(error is None and "CONFIG_QUERY_SECRET" not in json.dumps(events), "configured endpoint query secret is masked even outside a URL")
    frames = [frame(delta(content="safe", annotations=[
        {"url": "https://example.org/public", "title": KEY},
        {"url": "https://example.org/?api_key=SOURCE_SECRET", "title": "secret source"},
        {"url": "https://u:p@example.org/", "title": "credentials"},
        {"url": endpoint, "title": "endpoint"},
    ])), terminal()]
    events, _, _, error = await run_stream(frames)
    check(error is None and "https://example.org/public" in done(events)["answer"] and KEY not in json.dumps(events)
          and "SOURCE_SECRET" not in json.dumps(events) and endpoint not in json.dumps(events), "citations are sanitized before appending")


async def safe_errors_and_validation():
    private = KEY + " " + BASE + " PRIVATE_PAYLOAD"
    for status in (302, 401, 503):
        events, requests, wire, error = await run_stream([private.encode()], status=status)
        check(error and str(status) in error and wire.closed and len(requests) == 1, "HTTP statuses fail once and close response")
        check(KEY not in error and BASE not in error and "PRIVATE_PAYLOAD" not in error and not any(e["type"] == "done" for e in events), "HTTP body never escapes")
    payloads = [frame({"error": {"message": private}}), b"event: error\ndata: " + private.encode() + b"\n\n",
                frame({"choices": [{"delta": {"error": private}}]}), frame({"error": {}}), frame(private)]
    for raw in payloads:
        events, _, wire, error = await run_stream([raw])
        check(error and wire.closed and KEY not in error and "PRIVATE_PAYLOAD" not in error and not any(e["type"] == "done" for e in events),
              "malformed/error payloads use fixed safe errors")

    async def explode(request):
        raise httpx.ConnectError(private, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(explode)) as http:
        try:
            _ = [e async for e in ChatClient(http, BASE, KEY, 2).stream(MESSAGES, model="model")]
        except AiError as exc:
            check(str(exc) == "\u8fde\u63a5 AI \u63a5\u53e3\u5931\u8d25\uff0c\u8bf7\u7a0d\u540e\u91cd\u8bd5", "exception class/text/endpoint are not exposed")
        else:
            raise AssertionError("expected connection failure")
    events, requests, _, error = await run_stream([], params={"extra_body": {"thinking": {"type": "invalid-" + KEY}}})
    check(error and not requests and KEY not in error and events == [], "invalid thinking is rejected before request with fixed error")
    for value in (0, -1, float("nan"), float("inf")):
        _, requests, _, error = await run_stream([], timeout=value)
        check(error and not requests, "timeout must be positive and finite")


async def budget_timeout_and_cancellation():
    # Many individually bounded keepalives exceed the shared four-MiB response budget.
    comment = b": " + b"x" * 65536 + b"\n\n"
    events, _, wire, error = await run_stream([comment] * 65)
    check(error and "\u9650\u5236" in error and wire.closed and not any(e["type"] == "done" for e in events), "total response budget is at most four MiB")
    _, _, wire, error = await run_stream([b"data: " + b"x" * (256 * 1024 + 1)])
    check(error and wire.closed, "unterminated SSE lines also have a bounded budget")
    started = time.monotonic()
    events, _, wire, error = await run_stream([(0.025, b": ping\n\n"), (0.04, frame(delta(content="too late")))], timeout=0.045)
    check(error and "\u8d85\u65f6" in error and wire.closed and time.monotonic() - started < 0.5,
          "one total deadline covers the stream rather than restarting at keepalives")
    check(not any(e["type"] == "done" for e in events), "timeout cannot emit done")

    wire = Chunks([frame(delta(content="initial body"))], block=True)

    async def handler(request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=wire)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        generator = ChatClient(http, BASE, KEY, 5).stream(MESSAGES, model="model")

        async def consume():
            return [event async for event in generator]

        task = asyncio.create_task(consume())
        await asyncio.wait_for(wire.waiting.wait(), 1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        else:
            raise AssertionError("cancellation must propagate")
        check(wire.closed, "task cancellation closes the active HTTP response")
        await generator.aclose()

    wire = Chunks([frame(delta(content="initial body"))], block=True)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        generator = ChatClient(http, BASE, KEY, 5).stream(MESSAGES, model="model")
        async for event in generator:
            if event["type"] == "delta":
                break
        await generator.aclose()
        check(wire.closed, "explicit async-generator close closes the active response")


async def legacy_complete_regression():
    requests = []

    async def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "legacy answer"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        client = ChatClient(http, BASE, KEY, 2)
        answer = await client.complete(MESSAGES, model="legacy-model", max_tokens=50,
                                       extra_body={"vendor": {"preserve": True}, "thinking": {"type": "disabled"}})
    body = json.loads(requests[0].content)
    check(answer == "legacy answer" and len(requests) == 1 and body["stream"] is False and "tools" not in body,
          "complete remains the legacy single non-stream request")
    check(body["vendor"] == {"preserve": True} and body["thinking"] == {"type": "disabled"}, "legacy extra-body passthrough is unchanged")

    async def reasoning_only(request):
        return httpx.Response(200, json={"choices": [{"message": {"reasoning_content": "legacy fallback"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reasoning_only)) as http:
        check(await ChatClient(http, BASE, KEY, 2).complete(MESSAGES, model="legacy") == "legacy fallback",
              "legacy complete reasoning fallback is preserved, unlike the new stream protocol")


async def terminal_rejections_and_early_close():
    for reason in ("length", "content_filter", "filter", "tool_calls", "function_call", "unexpected", "", 1, {}):
        events, _, wire, error = await run_stream([
            frame(delta(content="partial answer")),
            frame({"choices": [{"delta": {}, "finish_reason": reason}]}), frame("[DONE]"),
        ])
        check(error and wire.closed and not any(e["type"] == "done" for e in events),
              "truncated, filtered, tool-only and unknown finish reasons cannot be rescued by DONE")
    for ending in (terminal(), frame("[DONE]")):
        wire = Chunks([frame(delta(content="complete body")), ending], block=True)

        async def handler(request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=wire)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            async def consume():
                return [e async for e in ChatClient(http, BASE, KEY, 2).stream(MESSAGES, model="model")]
            events = await asyncio.wait_for(consume(), 0.5)
        check(done(events)["answer"] == "complete body" and wire.closed and not wire.waiting.is_set(),
              "stop/DONE terminates consumption and closes without awaiting an upstream hang")


async def retrieval_shares_budget_and_deadline():
    padding = "x" * (2 * 1024 * 1024)
    search_body = json.dumps({"results": [], "padding": padding}).encode()
    search_wire = Chunks([search_body])
    comment = b": " + b"x" * 65536 + b"\n\n"
    chat_wire = Chunks([comment] * 33 + [frame(delta(content="over budget")), terminal()])
    paths, events = [], []

    async def handler(request):
        paths.append(request.url.path)
        is_search = request.url.path.endswith("/tools/search")
        return httpx.Response(200, headers={"content-type": "application/json" if is_search else "text/event-stream"},
                              stream=search_wire if is_search else chat_wire)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        try:
            async for event in ChatClient(http, BASE, KEY, 2).stream(MESSAGES, model="model", extra_body={"_deepseek_web": {"mode": "api"}}):
                events.append(event)
        except AiError as exc:
            check("限制" in str(exc), "response budget is shared by retrieval and chat")
        else:
            raise AssertionError("aggregate retrieval/chat bytes must exceed budget")
    check(len(paths) == 2 and search_wire.closed and chat_wire.closed and not any(e["type"] == "done" for e in events),
          "shared budget failure closes both responses without a successful answer")

    search_wire = Chunks([(0.03, b'{"results": []}')])
    chat_wire = Chunks([(0.04, frame(delta(content="too late"))), terminal()])
    events, started = [], time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        try:
            async for event in ChatClient(http, BASE, KEY, 0.05).stream(MESSAGES, model="model", extra_body={"_deepseek_web": {"mode": "api"}}):
                events.append(event)
        except AiError as exc:
            check("超时" in str(exc), "one deadline covers retrieval plus generation")
        else:
            raise AssertionError("aggregate retrieval/chat wait must time out")
    check(time.monotonic() - started < 0.5 and search_wire.closed and chat_wire.closed
          and not any(e["type"] == "done" for e in events), "total timeout closes the active response")


async def main():
    tests = [sse_framing_reasoning_and_timing, done_terminal_and_no_fake_thinking, json_fallback,
             upstream_tools_only_when_observed, api_retrieval_policy, privacy_across_chunks,
             safe_errors_and_validation, budget_timeout_and_cancellation, legacy_complete_regression,
             terminal_rejections_and_early_close, retrieval_shares_budget_and_deadline]
    for test in tests:
        await test()
        print("PASS", test.__name__)
    print(f"AI stream offline tests passed ({len(tests)} groups; MockTransport only)")


if __name__ == "__main__":
    asyncio.run(main())
