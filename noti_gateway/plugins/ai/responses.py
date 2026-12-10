"""OpenAI Responses transport, with an opt-in OpenCode header profile.

Header contract: anomalyco/opencode 846d548154390433f9a5b63d6ca12dac64fcc55b,
packages/opencode/src/session/llm/request.ts (ordinary provider branch), plus
51e310c9/packages/opencode/src/plugin/codex.ts (OpenAI chat.headers hook).
Zen-only x-opencode-* and OAuth account/authorization rewriting do not apply.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import math
import platform
import secrets
import time
from typing import Any, AsyncIterator

from .provider import (
    AiError, _MAX_STREAM_SECONDS, _StreamBudget, _StreamState, _milliseconds,
    _read_stream_body, _safe_citations, _sse_data, _status, _stream_http_status,
)
from .web_tools import format_citations, strip_control

OPENCODE_VERSION = "2.5.1"
_ANONYMOUS_SALT = secrets.token_bytes(32)


def headers(owner: Any, *, streaming: bool) -> dict[str, str]:
    result = {"Content-Type": "application/json",
              "Accept": "text/event-stream, application/json" if streaming else "application/json"}
    if owner.api_key:
        result["Authorization"] = f"Bearer {owner.api_key}"
    if owner.protocol == "oc-response":
        salt = owner.api_key.encode("utf-8") if owner.api_key else _ANONYMOUS_SALT
        identity = f"noti-gateway:oc-response:{owner.endpoint}:{owner.session_id}".encode("utf-8")
        sid = "ses_" + hmac.new(salt, identity, hashlib.sha256).hexdigest()[:32]
        system = {"Windows": "win32", "Darwin": "darwin", "Linux": "linux"}.get(platform.system(), "unknown")
        arch = {"AMD64": "x64", "x86_64": "x64", "aarch64": "arm64", "arm64": "arm64"}.get(platform.machine(), "unknown")
        release = "".join(ch for ch in platform.release() if ch.isascii() and (ch.isalnum() or ch in ".-_"))[:64]
        result.update({"User-Agent": f"opencode/{OPENCODE_VERSION} ({system} {release}; {arch})",
                       "originator": "opencode", "session_id": sid,
                       "x-session-affinity": sid, "X-Session-Id": sid})
    return result


def _content(value: Any, role: str) -> str | list[dict[str, Any]]:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        raise AiError("Responses 消息正文格式无效")
    result = []
    for part in value:
        if not isinstance(part, dict):
            raise AiError("Responses 消息正文格式无效")
        kind = part.get("type")
        if kind in {"text", "input_text", "output_text"} and isinstance(part.get("text"), str):
            result.append({"type": "output_text" if role == "assistant" else "input_text", "text": part["text"]})
        elif kind == "image_url" and role == "user":
            image = part.get("image_url")
            image = {"url": image} if isinstance(image, str) else image
            if not isinstance(image, dict) or not isinstance(image.get("url"), str):
                raise AiError("Responses 图片格式无效")
            result.append({"type": "input_image", "image_url": image["url"], "detail": image.get("detail", "auto")})
        else:
            raise AiError("Responses 不支持此消息正文类型")
    return result


def build_body(messages: list[dict], *, model: str, temperature: float | None = None,
               top_p: float | None = None, max_tokens: int | None = None,
               extra_body: dict | None = None) -> dict[str, Any]:
    try:
        extra, web = strip_control(extra_body)
    except (ValueError, TypeError):
        raise AiError("Responses 扩展配置无效") from None
    if web:
        raise AiError("Responses 请配置原生 tools；DeepSeek 网页工具仅支持 chat 协议")
    extra = copy.deepcopy(extra)
    if set(extra) & {"messages", "input", "model", "stream"}:
        raise AiError("Responses 扩展配置不能覆盖 model、input 或 stream")
    thinking = extra.pop("thinking", None)
    if thinking is not None:
        if not isinstance(thinking, dict) or thinking.get("type") not in {"enabled", "disabled"}:
            raise AiError("Responses thinking 配置无效")
        if "reasoning" not in extra:
            extra["reasoning"] = {"effort": "medium", "summary": "auto"} if thinking["type"] == "enabled" else {"effort": "none"}
    if "max_tokens" in extra:
        extra.setdefault("max_output_tokens", extra.pop("max_tokens"))
    inputs: list[dict[str, Any]] = []
    if not isinstance(messages, list):
        raise AiError("Responses 消息格式无效")
    for message in messages:
        if not isinstance(message, dict):
            raise AiError("Responses 消息格式无效")
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or not call_id or not isinstance(message.get("content"), str):
                raise AiError("Responses 工具结果格式无效")
            inputs.append({"type": "function_call_output", "call_id": call_id, "output": message["content"]})
            continue
        if role not in {"system", "developer", "user", "assistant"}:
            raise AiError("Responses 消息角色无效")
        if message.get("content") is not None:
            inputs.append({"role": role, "content": _content(message["content"], role)})
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list) or (calls and role != "assistant"):
            raise AiError("Responses 工具调用格式无效")
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or not all(isinstance(v, str) and v for v in (call.get("id"), function.get("name"))):
                raise AiError("Responses 工具调用格式无效")
            arguments = function.get("arguments", "{}")
            if not isinstance(arguments, str):
                raise AiError("Responses 工具参数格式无效")
            inputs.append({"type": "function_call", "call_id": call["id"], "name": function["name"], "arguments": arguments})
    body: dict[str, Any] = {"model": model, "input": inputs, "stream": False}
    for name, value in (("temperature", temperature), ("top_p", top_p), ("max_output_tokens", max_tokens)):
        if value is not None:
            body[name] = value
    body.update(extra)
    return body


def _completed(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("error") or data.get("status") != "completed":
        raise AiError("AI 回答未完整生成，请重试")
    output = data.get("output", [])
    if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
        raise AiError("AI 接口返回了无法识别的 Responses 结构")
    local_tools = {"function_call", "custom_tool_call", "computer_call", "local_shell_call",
                   "shell_call", "apply_patch_call", "mcp_approval_request"}
    if any(item.get("type") in local_tools for item in output):
        raise AiError("AI 请求了需要执行的工具；当前聊天不支持本地工具调用")
    if any(item.get("status", "completed") != "completed" for item in output):
        raise AiError("AI 回答未完整生成，请重试")
    return data


def _citations(items: Any, state: _StreamState) -> list[dict[str, str]]:
    # Responses uses flat url_citation objects; chat annotations nest them.
    if not isinstance(items, list):
        return []
    normalized = [{"url": row.get("url"), "title": row.get("title")} if isinstance(row, dict)
                  and row.get("type") == "url_citation" and "url" in row else row for row in items]
    return _safe_citations(normalized, state)


class _Output:
    def __init__(self, state: _StreamState):
        self.state = state
        self.parts: dict[tuple, str] = {}
        self.citations: list[dict[str, str]] = []
        self.final_text = ""

    def text(self, key: tuple, kind: str, value: Any, *, final: bool = False, timed: bool = True) -> list[dict]:
        if not isinstance(value, str):
            raise AiError("AI 接口返回了无法识别的 Responses 正文")
        old = self.parts.get(key, "")
        if final:
            if not value.startswith(old):
                raise AiError("AI 流式正文与最终回答不一致，请重试")
            delta = value[len(old):]
            self.parts[key] = value
        else:
            delta = value
            self.parts[key] = old + value
        return self.state.text(kind, delta, timed=timed)

    def item(self, item: dict, index: int, *, timed: bool) -> list[dict]:
        events: list[dict] = []
        kind = item.get("type")
        if kind == "message":
            if item.get("role", "assistant") != "assistant" or item.get("status", "completed") != "completed":
                raise AiError("AI 回答未完整生成，请重试")
            content = item.get("content", [])
            if not isinstance(content, list):
                raise AiError("AI Responses 正文格式无效")
            for offset, part in enumerate(content):
                if not isinstance(part, dict):
                    raise AiError("AI Responses 正文格式无效")
                if part.get("type") == "refusal":
                    raise AiError("AI 服务拒绝了此请求，请调整提问")
                if part.get("type") == "output_text":
                    events += self.text(("text", index, offset), "delta", part.get("text"), final=True, timed=timed)
                    self.citations.extend(_citations(part.get("annotations"), self.state))
        elif kind == "reasoning":
            summary = item.get("summary", [])
            if not isinstance(summary, list):
                raise AiError("AI Responses 思考摘要格式无效")
            for offset, part in enumerate(summary):
                if isinstance(part, dict) and part.get("type") == "summary_text":
                    events += self.text(("summary", index, offset), "reasoning", part.get("text"), final=True, timed=timed)
        elif kind == "web_search_call":
            action = item.get("action") or {}
            report = {"id": item.get("id"), "name": "web_search", "status": item.get("status", "completed")}
            if isinstance(action, dict):
                report["sources"] = action.get("sources", [])
            events += self.state.observe_tools({"server_tool_calls": [report]}, {}, {})
        return events

    def response(self, data: Any, *, timed: bool) -> list[dict]:
        data = _completed(data)
        final_parts = {}
        for index, item in enumerate(data.get("output", [])):
            if item.get("type") == "message" and isinstance(item.get("content"), list):
                for offset, part in enumerate(item["content"]):
                    if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        final_parts[("text", index, offset)] = part["text"]
        if not data.get("output") and isinstance(data.get("output_text"), str):
            final_parts[("text", 0, 0)] = data["output_text"]
        if any(key[0] == "text" and (key not in final_parts or not final_parts[key].startswith(value))
               for key, value in self.parts.items()):
            raise AiError("AI 流式正文与最终回答不一致，请重试")
        self.final_text = "".join(final_parts.values())
        events = []
        for index, item in enumerate(data.get("output", [])):
            events += self.item(item, index, timed=timed)
        if not data.get("output") and isinstance(data.get("output_text"), str):
            events += self.text(("text", 0, 0), "delta", data["output_text"], final=True, timed=timed)
        return events


def _slot(data: dict, name: str) -> int:
    value = data.get(name, 0)
    if type(value) is not int or value < 0 or value > 65535:
        raise AiError("AI Responses 事件序号无效")
    return value


async def stream_events(owner: Any, messages: list[dict], params: dict[str, Any], started: float,
                        *, streaming: bool = True) -> AsyncIterator[dict[str, Any]]:
    if not owner.endpoint.startswith(("http://", "https://")):
        raise AiError("AI 接口未配置")
    if not params.get("model"):
        raise AiError("未配置 AI 模型")
    body = owner.build_body(messages, **params)
    body["stream"] = streaming
    state = _StreamState(started, owner.api_key, owner.endpoint)
    output = _Output(state)
    budget = _StreamBudget()
    yield _status("connecting")
    async with owner.client.stream("POST", owner.endpoint, headers=headers(owner, streaming=streaming), json=body,
                                   timeout=owner.timeout, follow_redirects=False) as response:
        _stream_http_status(response.status_code)
        yield _status("generating")
        streamed = "text/event-stream" in response.headers.get("content-type", "").lower()
        if not streamed:
            data = json.loads(await _read_stream_body(response, budget))
            for event in output.response(data, timed=False):
                yield event
        else:
            terminal = False
            async for kind, raw in _sse_data(response, budget):
                if kind.lower() == "error":
                    raise AiError("AI 服务返回错误，未完成回答")
                if not raw.strip() or kind.lower() in {"ping", "keepalive", "heartbeat"}:
                    continue
                if raw.strip() == "[DONE]":
                    break
                data = json.loads(raw)
                if not isinstance(data, dict) or data.get("error"):
                    raise AiError("AI 服务返回错误，未完成回答")
                event_type = data.get("type", kind)
                if not isinstance(event_type, str):
                    raise AiError("AI Responses 事件格式无效")
                if event_type in {"error", "response.failed", "response.incomplete", "response.cancelled"}:
                    raise AiError("AI 回答未完整生成，请重试")
                if event_type == "response.completed":
                    for event in output.response(data.get("response"), timed=True):
                        yield event
                    terminal = True
                    break
                events = []
                if event_type in {"response.output_text.delta", "response.output_text.done"}:
                    final = event_type.endswith(".done")
                    events = output.text(("text", _slot(data, "output_index"), _slot(data, "content_index")), "delta",
                                         data.get("text" if final else "delta"), final=final)
                elif event_type in {"response.reasoning_summary_text.delta", "response.reasoning_summary_text.done"}:
                    final = event_type.endswith(".done")
                    events = output.text(("summary", _slot(data, "output_index"), _slot(data, "summary_index")), "reasoning",
                                         data.get("text" if final else "delta"), final=final)
                elif event_type == "response.output_item.done":
                    item = data.get("item")
                    if not isinstance(item, dict):
                        raise AiError("AI Responses 输出格式无效")
                    events = output.item(item, _slot(data, "output_index"), timed=True)
                elif event_type in {"response.refusal.delta", "response.refusal.done"}:
                    raise AiError("AI 服务拒绝了此请求，请调整提问")
                elif event_type == "response.output_text.annotation.added":
                    output.citations.extend(_citations([data.get("annotation")], state))
                for event in events:
                    yield event
            if not terminal:
                raise AiError("AI 流式响应提前中断，请重试")
    for event in state.flush():
        yield event
    answer = "".join(state.content).strip()
    if not answer:
        raise AiError("AI 返回了空内容，请换个问法或稍后重试")
    if answer != state.privacy.clean(output.final_text).strip():
        raise AiError("AI 流式正文顺序与最终回答不一致，请重试")
    citations = list({row["url"]: row for row in output.citations}.values())[:8]
    answer = format_citations(answer, citations)
    finished = time.monotonic()
    thinking_ms = max(0, int(((state.content_started or finished) - state.reasoning_started) * 1000)) if streamed and state.reasoning_started is not None else None
    yield {"type": "done", "answer": answer, "metadata": {
        "version": 1, "reasoning": "".join(state.reasoning), "thinking_ms": thinking_ms,
        "elapsed_ms": _milliseconds(started), "tools": list(state.tools.rows.values()), "streamed": streamed,
    }}


async def complete(owner: Any, messages: list[dict], params: dict[str, Any]) -> str:
    try:
        seconds = float(owner.timeout)
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise AiError("AI 请求超时配置无效") from None
    try:
        async with asyncio.timeout(min(seconds, _MAX_STREAM_SECONDS)):
            async for event in stream_events(owner, messages, params, time.monotonic(), streaming=False):
                if event["type"] == "done":
                    return event["answer"]
    except AiError:
        raise
    except TimeoutError:
        raise AiError("AI 响应超时，请稍后重试") from None
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise AiError("AI 接口返回了无法解析的内容") from None
    except Exception:
        raise AiError("连接 AI 接口失败，请稍后重试") from None
    raise AiError("AI 未返回完整回答")
