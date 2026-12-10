"""OpenAI-compatible chat client with opt-in DeepSeek web tools.

Without the reserved ``extra_body._deepseek_web`` opt-in the request shape and
single-call behavior remain the generic OpenAI-compatible implementation.
"""

from __future__ import annotations

import asyncio
import codecs
from contextlib import aclosing
import hashlib
import ipaddress
import json
import math
import re
import time
import uuid
from typing import Any, AsyncIterator
from urllib.parse import parse_qsl, quote, unquote, urlsplit

import httpx

from .web_tools import (
    fetch_context,
    extract_public_urls,
    format_citations,
    inject_context,
    is_public_http_url,
    message_text,
    search_context,
    server_tools,
    strip_control,
    tools_endpoint,
)


class AiError(Exception):
    """调用失败（配置、网络、平台报错、空回答）。消息可直接回给用户，不含密钥。"""


class ChatClient:
    def __init__(self, client: httpx.AsyncClient, api_base: str, api_key: str, timeout: float,
                 *, protocol: str = "chat", session_id: str | None = None) -> None:
        self.client = client
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self.protocol = protocol
        self.session_id = session_id or uuid.uuid4().hex
        base = (api_base or "").strip().rstrip("/")
        route = "/responses" if protocol in ("response", "oc-response") else "/chat/completions"
        if protocol in ("response", "oc-response"):
            base = base.removesuffix("/chat/completions")
        self.endpoint = base if base.endswith(route) else base + route

    def _check_protocol(self) -> None:
        if not isinstance(self.protocol, str) or self.protocol not in ("chat", "response", "oc-response"):
            raise AiError("AI 协议无效，请选择 chat、response 或 oc-response")

    def build_body(self, messages: list[dict], *, model: str, temperature: float | None = None,
                   top_p: float | None = None, max_tokens: int | None = None,
                   extra_body: dict | None = None) -> dict:
        """Assemble the selected wire protocol; old configurations stay on chat."""
        self._check_protocol()
        if self.protocol != "chat":
            from .responses import build_body
            return build_body(messages, model=model, temperature=temperature, top_p=top_p,
                              max_tokens=max_tokens, extra_body=extra_body)
        body: dict[str, Any] = {"model": model, "messages": messages, "stream": False}
        for k, v in (("temperature", temperature), ("top_p", top_p), ("max_tokens", max_tokens)):
            if v is not None:
                body[k] = v
        extra, web = strip_control(extra_body)
        if web and web["mode"] == "server":
            try:
                extra = server_tools(web, extra)
            except ValueError as exc:
                raise AiError(str(exc)) from None
        body.update(extra)
        return body

    async def complete(self, messages: list[dict], **params: Any) -> str:
        """Complete once using the selected protocol."""
        self._check_protocol()
        if self.protocol != "chat":
            from .responses import complete
            return await complete(self, messages, params)
        if not self.endpoint.startswith(("http://", "https://")):
            raise AiError("AI 接口未配置（ai.api_base）")
        model = params.get("model")
        if not model:
            raise AiError("未配置模型（ai.model，或用 AI 模型 <名称> 指定）")
        try:
            extra, web = strip_control(params.get("extra_body"))
        except ValueError as exc:
            raise AiError(f"DeepSeek 网页工具配置无效：{exc}") from None
        if web and web["mode"] == "api":
            try:
                context, citations = await self._api_web_context(messages, web)
            except AiError:
                raise
            except Exception as exc:  # do not expose provider data, endpoint, or credentials
                raise AiError(f"DeepSeek 网页工具失败：{exc.__class__.__name__}") from None
            messages = inject_context(messages, context)
            params["extra_body"] = extra
        elif web and web["mode"] == "server":
            try:
                params["extra_body"] = server_tools(web, extra)
            except ValueError as exc:
                raise AiError(str(exc)) from None
            citations = []
        else:
            # No explicit opt-in: exactly the old generic provider path.
            citations = []
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = self.build_body(messages, **params)
        try:
            r = await self.client.post(self.endpoint, headers=headers, json=body, timeout=self.timeout)
        except httpx.TimeoutException:
            raise AiError(f"AI 响应超时（{int(self.timeout)} 秒），请稍后重试") from None
        except Exception as e:  # noqa: BLE001  # 网络、DNS 等不暴露请求细节
            raise AiError(f"连接 AI 接口失败：{e.__class__.__name__}") from None
        if r.status_code >= 400:
            raise AiError(f"AI 接口返回 {r.status_code}：{_error_text(r, self.api_key)}")
        try:
            data = r.json()
        except ValueError:
            raise AiError("AI 接口返回了无法解析的内容") from None
        answer = extract_text(data, self.api_key, include_citations=not (web and web["mode"] == "api"))
        return format_citations(answer, citations) if citations else answer

    async def stream(self, messages: list[dict], **params: Any) -> AsyncIterator[dict[str, Any]]:
        """Stream normalized events; completion is emitted only after a terminal response.

        ``complete`` intentionally keeps its legacy one-shot behavior.  This path
        has its own total deadline, bounded response budget and fixed safe errors.
        Closing/cancelling the generator closes the active HTTP response as well.
        """
        started = time.monotonic()
        try:
            seconds = float(self.timeout)
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise AiError("AI 请求超时配置无效") from None
        seconds = min(seconds, _MAX_STREAM_SECONDS)
        deadline = started + seconds
        events = self._stream_events(messages, dict(params), started)
        try:
            async with aclosing(events):
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AiError("AI 响应超时，请稍后重试")
                    try:
                        event = await asyncio.wait_for(anext(events), remaining)
                    except StopAsyncIteration:
                        return
                    yield event
                    if event.get("type") == "done":
                        return
        except (TimeoutError, httpx.TimeoutException):
            raise AiError("AI 响应超时，请稍后重试") from None
        except AiError:
            raise
        except (ValueError, TypeError, KeyError, UnicodeError):
            raise AiError("AI 接口返回了无法解析的内容") from None
        except Exception:  # no response body, exception text, URL or headers escape
            raise AiError("连接 AI 接口失败，请稍后重试") from None

    async def _stream_events(self, messages: list[dict], params: dict[str, Any],
                             started: float) -> AsyncIterator[dict[str, Any]]:
        self._check_protocol()
        if self.protocol != "chat":
            from .responses import stream_events
            async with aclosing(stream_events(self, messages, params, started)) as events:
                async for event in events:
                    yield event
            return
        if not self.endpoint.startswith(("http://", "https://")):
            raise AiError("AI 接口未配置")
        if not params.get("model"):
            raise AiError("未配置 AI 模型")
        try:
            extra, web = strip_control(params.get("extra_body"))
            thinking = extra.get("thinking")
            if thinking is not None and (not isinstance(thinking, dict) or thinking.get("type") not in {"enabled", "disabled"}):
                raise ValueError
            params["extra_body"] = server_tools(web, extra) if web and web["mode"] == "server" else extra
            # Use exactly the existing parameter assembly, then force streaming.
            body = self.build_body(messages, **params)
            body["stream"] = True
        except (ValueError, TypeError, AiError):
            raise AiError("AI 流式请求配置无效，请检查 thinking 和网页工具配置") from None
        headers = {"Content-Type": "application/json", "Accept": "text/event-stream, application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        state = _StreamState(started, self.api_key, self.endpoint)
        budget = _StreamBudget()
        yield _status("connecting")
        citations: list[dict[str, str]] = []
        if web and web["mode"] == "api":
            last_user = next((message for message in reversed(messages) if message.get("role") == "user"), {})
            question = message_text(last_user)
            urls = extract_public_urls(question)[:2] if web["read_url"] else []
            operations = [("fetch", {"url": url}, url) for url in urls]
            if not operations and web["search"] and question.strip():
                operations = [("search", {"query": question.strip()[:128], "count": web["count"], "need_content": True}, "")]
            blocks: list[str] = []
            for index, (name, payload, url) in enumerate(operations):
                public_name = "read_url" if name == "fetch" else "search"
                phase = "reading" if name == "fetch" else "searching"
                try:
                    endpoint = tools_endpoint(self.endpoint, name)
                except ValueError:
                    raise AiError("网页工具接口配置无效") from None
                row = state.tools.update(("api", index), public_name, "running")
                yield _status(phase)
                yield {"type": "tool", **row}
                tool_started = time.monotonic()
                try:
                    async with self.client.stream("POST", endpoint, headers=headers, json=payload,
                                                  timeout=self.timeout, follow_redirects=False) as response:
                        _stream_http_status(response.status_code, tool=True)
                        raw = await _read_stream_body(response, budget)
                    result = json.loads(raw)
                    if not isinstance(result, dict) or _has_stream_error(result):
                        raise AiError("网页工具返回了错误结果")
                    if name == "fetch":
                        block, citation = fetch_context(result, url)
                        found = [citation]
                    else:
                        block, found = search_context(result)
                    blocks.append(block)
                    citations[:] = (citations + _safe_citations(found, state))[:8]
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    row = state.tools.update(("api", index), public_name, "failed",
                                             duration_ms=_milliseconds(tool_started))
                    yield {"type": "tool", **row}
                    if isinstance(error, AiError):
                        raise error
                    if isinstance(error, (httpx.TimeoutException, TimeoutError)):
                        raise AiError("网页工具请求超时，请稍后重试") from None
                    raise AiError("网页工具请求失败，请稍后重试") from None
                sources = [citation["url"] for citation in _safe_citations(found, state)]
                row = state.tools.update(("api", index), public_name, "completed",
                                         duration_ms=_milliseconds(tool_started),
                                         source_count=len(sources), sources=sources)
                yield {"type": "tool", **row}
            body["messages"] = inject_context(messages, "\n\n".join(blocks))
        yield _status("generating")
        async with self.client.stream("POST", self.endpoint, headers=headers, json=body,
                                      timeout=self.timeout, follow_redirects=False) as response:
            _stream_http_status(response.status_code)
            if "text/event-stream" not in response.headers.get("content-type", "").lower():
                data = json.loads(await _read_stream_body(response, budget))
                message, first = _stream_message(data)
                if first.get("finish_reason") is not None and first["finish_reason"] != "stop":
                    raise AiError("AI 回答未完整生成，请重试")
                for event in state.observe_tools(data, first, message):
                    yield event
                citations[:] = (citations + _safe_citations(message.get("annotations"), state))[:8]
                reasoning = _stream_text(message.get("reasoning_content"))
                content = _stream_text(message.get("content")) or _stream_text(first.get("text"))
                if reasoning:
                    for event in state.text("reasoning", reasoning, timed=False):
                        yield event
                if content:
                    for event in state.text("delta", content, timed=False):
                        yield event
                streamed = False
            else:
                terminal = False
                async for kind, raw in _sse_data(response, budget):
                    if kind.lower() == "error":
                        raise AiError("AI 服务返回错误，未完成回答")
                    if raw.strip() == "[DONE]":
                        terminal = True
                        break
                    if kind.lower() in {"ping", "keepalive", "heartbeat"}:
                        continue
                    if not raw.strip():
                        continue
                    data = json.loads(raw)
                    if not isinstance(data, dict) or _has_stream_error(data):
                        raise AiError("AI 服务返回错误，未完成回答")
                    choices = data.get("choices") or []
                    if not isinstance(choices, list):
                        raise AiError("AI 接口返回了无法识别的结构")
                    first = choices[0] if choices and isinstance(choices[0], dict) else {}
                    message = first.get("delta") or first.get("message") or {}
                    if not isinstance(message, dict) or _has_stream_error(message) or _has_stream_error(first):
                        raise AiError("AI 服务返回错误，未完成回答")
                    observed = time.monotonic()
                    for event in state.observe_tools(data, first, message):
                        yield event
                    citations[:] = (citations + _safe_citations(message.get("annotations"), state))[:8]
                    for field, event_type in (("reasoning_content", "reasoning"), ("content", "delta")):
                        for event in state.text(event_type, _stream_text(message.get(field)), timed=True, observed=observed):
                            yield event
                    finish = first.get("finish_reason")
                    if finish is not None:
                        if finish != "stop":
                            raise AiError("AI 回答未完整生成，请重试")
                        terminal = True
                        break
                if not terminal:
                    raise AiError("AI 流式响应提前中断，请重试")
                streamed = True
        for event in state.flush():
            yield event
        answer = "".join(state.content).strip()
        if not answer:
            raise AiError("AI 返回了空内容，请换个问法或稍后重试")
        # Only sanitized, public annotation URLs are appended; no tool payloads.
        answer = format_citations(answer, citations[:8])
        finished = time.monotonic()
        thinking_ms = None
        if streamed and state.reasoning_started is not None:
            thinking_ms = max(0, int(((state.content_started or finished) - state.reasoning_started) * 1000))
        yield {"type": "done", "answer": answer, "metadata": {
            "version": 1, "reasoning": "".join(state.reasoning), "thinking_ms": thinking_ms,
            "elapsed_ms": max(0, int((finished - started) * 1000)),
            "tools": list(state.tools.rows.values()), "streamed": streamed,
        }}

    async def _api_web_context(self, messages: list[dict], settings: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
        """Use DeepSeek's explicit Search/Fetch JSON APIs; never auto-fallback."""
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        async def post_tool(name: str, payload: dict) -> dict:
            try:
                endpoint = tools_endpoint(self.endpoint, name)
                response = await self.client.post(endpoint, headers=headers, json=payload,
                                                  timeout=self.timeout, follow_redirects=False)
            except httpx.TimeoutException:
                raise AiError("DeepSeek 网页工具请求超时") from None
            except Exception as exc:  # noqa: BLE001
                raise AiError(f"DeepSeek 网页工具连接失败：{exc.__class__.__name__}") from None
            if response.status_code < 200 or response.status_code >= 300:
                # Deliberately do not surface raw web-tool error bodies.
                raise AiError(f"DeepSeek 网页工具返回 HTTP {response.status_code}")
            try:
                result = response.json()
            except ValueError:
                raise AiError("DeepSeek 网页工具返回了无法解析的内容") from None
            if not isinstance(result, dict) or result.get("error"):
                raise AiError("DeepSeek 网页工具返回了错误结果")
            return result

        last_user = next((message for message in reversed(messages) if message.get("role") == "user"), {})
        question = message_text(last_user)
        urls = extract_public_urls(question) if settings["read_url"] else []
        if urls:
            # Explicit links take precedence; at most two fetches, then one chat request.
            pages = await asyncio.gather(*(post_tool("fetch", {"url": url}) for url in urls))
            blocks: list[str] = []
            citations: list[dict[str, str]] = []
            try:
                for page, url in zip(pages, urls):
                    block, citation = fetch_context(page, url)
                    blocks.append(block)
                    citations.append(citation)
            except ValueError:
                raise AiError("DeepSeek 网页读取结果格式无效") from None
            return "\n\n".join(blocks), citations

        if not settings["search"] or not question.strip():
            return "", []
        query = question.strip()[:128]
        result = await post_tool("search", {"query": query, "count": settings["count"], "need_content": True})
        try:
            return search_context(result)
        except ValueError:
            raise AiError("DeepSeek 网页搜索结果格式无效") from None


_MAX_STREAM_BYTES = 4 * 1024 * 1024
_MAX_STREAM_SECONDS = 300.0
_MAX_SSE_EVENT = 256 * 1024
_MAX_TOOLS = 64
_STATUS_MESSAGES = {
    "connecting": "正在连接 AI 服务…",
    "searching": "正在搜索网页…",
    "reading": "正在读取网页…",
    "generating": "正在生成回答…",
}
_URL_TOKEN = re.compile(r"https?://[^\s<>\"'`)\]}]+", re.IGNORECASE)
_SECRET_QUERY = re.compile(
    r"(?:key|token|secret|password|passwd|credential|authorization|signature|session|bearer|jwt|auth|^sig$|^pwd$)",
    re.IGNORECASE,
)


def _status(phase: str) -> dict[str, str]:
    return {"type": "status", "phase": phase, "message": _STATUS_MESSAGES[phase]}


def _milliseconds(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


def _stream_http_status(status: int, *, tool: bool = False) -> None:
    if not 200 <= status < 300:
        prefix = "网页工具" if tool else "AI 接口"
        raise AiError(f"{prefix}返回 HTTP {status}，请稍后重试")


def _has_stream_error(data: dict) -> bool:
    return ("error" in data and data["error"] is not None) or data.get("type") == "error"


class _StreamBudget:
    def __init__(self) -> None:
        self.size = 0

    def add(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > _MAX_STREAM_BYTES:
            raise AiError("AI 响应内容超出限制，请缩小问题后重试")


async def _read_stream_body(response: httpx.Response, budget: _StreamBudget) -> bytes:
    chunks: list[bytes] = []
    async for chunk in response.aiter_bytes(chunk_size=8192):
        budget.add(chunk)
        chunks.append(chunk)
    return b"".join(chunks)


class _SSEParser:
    """Incremental SSE framing, including CRLF split across transport chunks."""

    def __init__(self) -> None:
        self.pending = ""
        self.data: list[str] = []
        self.kind = "message"
        self.size = 0

    def feed(self, text: str, *, final: bool = False):
        self.pending += text
        if final:
            self.pending += "\n\n"
        cursor = 0
        for match in re.finditer(r"\r\n|[\r\n]", self.pending):
            if match.start() < cursor:
                continue
            if match.group() == "\r" and match.end() == len(self.pending) and not final:
                break
            line = self.pending[cursor:match.start()]
            cursor = match.end()
            self.size += len(line)
            if self.size > _MAX_SSE_EVENT:
                raise AiError("AI 流式响应片段超出限制")
            if not line:
                if self.data or self.kind.lower() == "error":
                    yield self.kind, "\n".join(self.data)
                self.data, self.kind, self.size = [], "message", 0
            elif not line.startswith(":"):
                field, _, value = line.partition(":")
                value = value[1:] if value.startswith(" ") else value
                if field == "data":
                    self.data.append(value)
                elif field == "event":
                    self.kind = value
        self.pending = self.pending[cursor:]
        if len(self.pending) + self.size > _MAX_SSE_EVENT:
            raise AiError("AI 流式响应片段超出限制")


async def _sse_data(response: httpx.Response, budget: _StreamBudget) -> AsyncIterator[tuple[str, str]]:
    decoder = codecs.getincrementaldecoder("utf-8-sig")()
    parser = _SSEParser()
    async for chunk in response.aiter_bytes():
        budget.add(chunk)
        for event in parser.feed(decoder.decode(chunk)):
            yield event
    for event in parser.feed(decoder.decode(b"", final=True), final=True):
        yield event


def _stream_text(value: Any) -> str:
    """Never stringify arbitrary provider objects or trim incremental whitespace."""
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    parts: list[str] = []
    for part in value:
        text = part if isinstance(part, str) else part.get("text") if isinstance(part, dict) else None
        if isinstance(text, dict):
            text = text.get("value")
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)


def _stream_message(data: Any) -> tuple[dict, dict]:
    if not isinstance(data, dict) or _has_stream_error(data):
        raise AiError("AI 服务返回错误，未完成回答")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise AiError("AI 接口返回了无法识别的结构")
    first = choices[0]
    message = first.get("message") or {}
    if not isinstance(message, dict) or _has_stream_error(first) or _has_stream_error(message):
        raise AiError("AI 服务返回错误，未完成回答")
    return message, first


def _prefix_table(token: str) -> list[int]:
    table = [0] * len(token)
    matched = 0
    for index in range(1, len(token)):
        while matched and token[index] != token[matched]:
            matched = table[matched - 1]
        if token[index] == token[matched]:
            matched += 1
        table[index] = matched
    return table


class _StreamPrivacy:
    """Configured secrets and credential-bearing URLs never leave the provider."""

    def __init__(self, key: str, endpoint: str) -> None:
        tokens = {key, endpoint, endpoint.removesuffix("/chat/completions").removesuffix("/responses")}
        self.host = ""
        try:
            parsed = urlsplit(endpoint)
            self.host = (parsed.hostname or "").lower()
            tokens.update((parsed.netloc, self.host, parsed.username or "", parsed.password or ""))
            values = [value for _, value in parse_qsl(parsed.query, keep_blank_values=False)]
            tokens.update(values)
            # __init__ keeps its legacy base concatenation; protect query secrets
            # even if that concatenation appended the route to a query value.
            tokens.update(value.removesuffix("/chat/completions") for value in values)
            raw_values = [part.partition("=")[2] for part in parsed.query.split("&") if "=" in part]
            tokens.update(raw_values)
            tokens.update(value.removesuffix("/chat/completions") for value in raw_values)
        except (ValueError, UnicodeError):
            pass
        tokens.discard("")
        tokens.update(quote(token, safe="") for token in tuple(tokens))
        self.tokens = sorted(tokens, key=len, reverse=True)
        self.prefixes = [(token, _prefix_table(token)) for token in self.tokens + ["http://", "https://", "HTTP://", "HTTPS://"]]

    def sensitive_url(self, url: str) -> bool:
        decoded = unquote(url)
        if any(token in url or token in decoded for token in self.tokens):
            return True
        try:
            parsed = urlsplit(url)
            if parsed.username is not None or parsed.password is not None:
                return True
            if self.host and (parsed.hostname or "").lower() == self.host:
                return True
            return any(_SECRET_QUERY.search(key) for key, _ in parse_qsl(parsed.query)) or bool(
                parsed.fragment and "=" in parsed.fragment and _SECRET_QUERY.search(parsed.fragment)
            )
        except (ValueError, UnicodeError):
            return True

    def clean(self, text: str) -> str:
        text = _URL_TOKEN.sub(lambda match: "[已隐藏地址]" if self.sensitive_url(match.group()) else match.group(), text)
        for token in self.tokens:
            text = text.replace(token, "[已隐藏]")
        return text

    def overlap(self, text: str) -> int:
        hold = 0
        for token, table in self.prefixes:
            matched = 0
            for char in text[-len(token):]:
                while matched and (matched == len(token) or char != token[matched]):
                    matched = table[matched - 1]
                if char == token[matched]:
                    matched += 1
            if matched == len(token):
                matched = table[matched - 1]
            hold = max(hold, matched)
        folded = text[-8:].lower()
        for token in ("http://", "https://"):
            hold = max(hold, max((size for size in range(1, len(token)) if folded.endswith(token[:size])), default=0))
        return hold


class _StreamMask:
    def __init__(self, privacy: _StreamPrivacy) -> None:
        self.privacy = privacy
        self.pending = ""

    def feed(self, text: str, *, final: bool = False) -> str:
        self.pending += text
        cut = len(self.pending)
        if not final:
            for match in _URL_TOKEN.finditer(self.pending):
                if match.end() == len(self.pending):
                    cut = match.start()
            prefix = self.pending[:cut]
            cut -= self.privacy.overlap(prefix)
            # Never bisect a complete secret with an overlapping partial suffix.
            previous = -1
            while cut != previous:
                previous = cut
                for token in self.privacy.tokens:
                    start = prefix.rfind(token)
                    if start >= 0 and start < cut < start + len(token):
                        cut = start
        ready, self.pending = self.pending[:cut], self.pending[cut:]
        if len(self.pending) > max(8192, max(map(len, self.privacy.tokens), default=0)):
            raise AiError("AI 响应片段超出限制")
        return self.privacy.clean(ready)


def _stream_public_url(url: Any) -> bool:
    if not is_public_http_url(url):
        return False
    decoded = unquote(url)
    if "\\" in decoded or any(char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in decoded):
        return False
    try:
        host = urlsplit(url).hostname or ""
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            labels = host.rstrip(".").encode("idna").decode("ascii").split(".")
            if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", labels[-1], re.IGNORECASE):
                return False
            return all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) for label in labels)
    except (ValueError, UnicodeError):
        return False


def _safe_citations(items: Any, state: _StreamState) -> list[dict[str, str]]:
    if not isinstance(items, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if isinstance(item, str):
            item = {"url": item}
        if not isinstance(item, dict):
            continue
        citation = item.get("url_citation") if item.get("type") == "url_citation" else item
        if not isinstance(citation, dict):
            continue
        url = citation.get("url")
        if (not _stream_public_url(url) or state.privacy.sensitive_url(url) or url in seen):
            continue
        seen.add(url)
        title = citation.get("title")
        title = state.privacy.clean(title)[:400] if isinstance(title, str) else "来源"
        result.append({"url": url, "title": " ".join(title.split())[:120]})
        if len(result) == 8:
            break
    return result


class _StreamTools:
    def __init__(self) -> None:
        self.rows: dict[tuple, dict[str, Any]] = {}
        self.aliases: dict[tuple, tuple] = {}
        self.identities: dict[tuple, tuple] = {}
        self.names: dict[tuple, str] = {}

    def resolve(self, key: tuple, raw_id: Any, *, indexed: bool = False) -> tuple:
        if isinstance(raw_id, str) and raw_id:
            identity = ("id", hashlib.sha256(raw_id.encode()).hexdigest())
            if identity in self.aliases:
                self.aliases[key] = self.aliases[identity]
                return self.aliases[identity]
            if len(self.aliases) >= _MAX_TOOLS * 4:
                raise AiError("AI 工具报告超出限制")
            target = self.aliases.get(key, key)
            if not indexed and target in self.identities and self.identities[target] != identity:
                target = identity
            if target not in self.identities and len(self.identities) >= _MAX_TOOLS:
                raise AiError("AI 工具报告超出限制")
            self.aliases[identity] = target
            self.identities.setdefault(target, identity)
        else:
            target = self.aliases.get(key, key)
        if len(self.aliases) >= _MAX_TOOLS * 4 and key not in self.aliases:
            raise AiError("AI 工具报告超出限制")
        self.aliases[key] = target
        return target

    def update(self, key: tuple, name: str, status: str, **fields: Any) -> dict[str, Any]:
        if key not in self.rows and len(self.rows) >= _MAX_TOOLS:
            raise AiError("AI 工具报告超出限制")
        old = self.rows.get(key)
        row = dict(old or {"id": f"tool-{len(self.rows) + 1}"})
        row["name"] = name
        if status != "observed" or not old:
            row["status"] = status
        row.update(fields)
        self.rows[key] = row
        return dict(row)


class _StreamState:
    def __init__(self, started: float, key: str, endpoint: str) -> None:
        self.privacy = _StreamPrivacy(key, endpoint)
        self.masks = {kind: _StreamMask(self.privacy) for kind in ("reasoning", "delta")}
        self.reasoning: list[str] = []
        self.content: list[str] = []
        self.reasoning_started: float | None = None
        self.content_started: float | None = None
        self.tools = _StreamTools()
        self.output_size = 0

    def text(self, kind: str, text: str, *, timed: bool, observed: float | None = None) -> list[dict[str, str]]:
        if not text:
            return []
        if timed:
            observed = time.monotonic() if observed is None else observed
            if kind == "reasoning" and self.reasoning_started is None:
                self.reasoning_started = observed
            elif kind == "delta" and self.content_started is None:
                self.content_started = observed
        return self._emit(kind, self.masks[kind].feed(text))

    def _emit(self, kind: str, text: str) -> list[dict[str, str]]:
        if not text:
            return []
        self.output_size += len(text.encode("utf-8"))
        if self.output_size > _MAX_STREAM_BYTES:
            raise AiError("AI 响应内容超出限制，请缩小问题后重试")
        (self.reasoning if kind == "reasoning" else self.content).append(text)
        return [{"type": kind, "text": text}]

    def flush(self) -> list[dict[str, str]]:
        return [event for kind in self.masks for event in self._emit(kind, self.masks[kind].feed("", final=True))]

    def observe_tools(self, data: dict, first: dict, message: dict) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        seen: set[int] = set()
        for owner in (data, first, message):
            for field in ("tool_calls", "server_tool_calls", "function_call"):
                reports = owner.get(field)
                if field == "function_call" and isinstance(reports, dict):
                    reports = [{"function": reports}]
                if not isinstance(reports, list):
                    continue
                if len(reports) > _MAX_TOOLS:
                    raise AiError("AI 工具报告超出限制")
                for index, report in enumerate(reports):
                    if not isinstance(report, dict) or id(report) in seen:
                        continue
                    seen.add(id(report))
                    slot = report.get("index", index)
                    if type(slot) is not int or not 0 <= slot < _MAX_TOOLS:
                        continue
                    key = self.tools.resolve(("upstream", "server" if field == "server_tool_calls" else "function", slot),
                                             report.get("id"), indexed="index" in report)
                    function = report.get("function")
                    raw_name = function.get("name") if isinstance(function, dict) else report.get("name") or report.get("type")
                    previous = self.tools.names.get(key, "")
                    if isinstance(raw_name, str) and raw_name:
                        if isinstance(function, dict) and previous and raw_name != previous and not raw_name.startswith(previous):
                            raw_name = previous + raw_name
                        self.tools.names[key] = raw_name[:128]
                    else:
                        raw_name = previous
                    name = {"deepseek_web_search": "search", "web_search": "search", "fetch": "read_url",
                            "deepseek_read_url": "read_url"}.get(raw_name, raw_name)
                    if (not isinstance(name, str) or name == "function" or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name)
                            or self.privacy.clean(name) != name or any(token.startswith(name) for token in self.privacy.tokens)):
                        continue
                    reported_status = report.get("status")
                    status = {"started": "running", "in_progress": "running", "success": "completed",
                              "succeeded": "completed", "error": "failed"}.get(reported_status, reported_status)
                    if status not in {"running", "completed", "failed"}:
                        status = "observed"
                    fields: dict[str, Any] = {}
                    duration = report.get("duration_ms")
                    if type(duration) in (int, float) and 0 <= duration <= 86_400_000 and math.isfinite(duration):
                        fields["duration_ms"] = int(duration)
                    sources = report.get("sources", report.get("results", report.get("annotations")))
                    if isinstance(sources, list):
                        safe = _safe_citations(sources, self)
                        fields.update(sources=[item["url"] for item in safe], source_count=len(safe))
                    elif type(report.get("source_count")) is int and 0 <= report["source_count"] <= 1000:
                        fields["source_count"] = report["source_count"]
                    before = self.tools.rows.get(key)
                    row = self.tools.update(key, name, status, **fields)
                    if row != before:
                        events.append({"type": "tool", **row})
        return events


def _safe_excerpt(text: str, api_key: str, limit: int) -> str:
    """先移除已配置密钥再截断，避免截断破坏匹配而泄漏密钥前缀。"""
    if api_key:
        text = text.replace(api_key, "[已隐藏密钥]")
    return text[:limit]


def _error_text(r: httpx.Response, api_key: str = "") -> str:
    """从响应摘取说明；供应商可能回显密钥，所有分支均在截断前脱敏。"""
    try:
        d = r.json()
    except ValueError:
        return _safe_excerpt((r.text or "").strip(), api_key, 200) or "无说明"
    text = json.dumps(d, ensure_ascii=False)
    if isinstance(d, dict):
        err = d.get("error")
        if isinstance(err, dict) and err.get("message"):
            text = str(err["message"])
        elif isinstance(err, str) and err:
            text = err
        elif d.get("message"):
            text = str(d["message"])
    return _safe_excerpt(text, api_key, 200) or "无说明"


def extract_text(data: Any, api_key: str = "", *, include_citations: bool = True) -> str:
    """Standard response -> assistant text, plus safe URL citations when present."""
    if not isinstance(data, dict):
        raise AiError("AI 接口返回了无法识别的结构")
    choices = data.get("choices") or []
    if not isinstance(choices, list) or not choices:
        raise AiError("AI 没有返回内容")
    first = choices[0] if isinstance(choices[0], dict) else {}
    msg = first.get("message") if isinstance(first.get("message"), dict) else {}
    if msg.get("error") or data.get("error"):
        # Do not echo tool traces, raw provider payloads, or credentials.
        raise AiError("AI 接口返回错误")
    text = _content_text(msg.get("content"))
    if not text:  # reasoning model fallback or legacy text field
        text = _content_text(msg.get("reasoning_content")) or str(first.get("text") or "").strip()
    if not text:
        raise AiError("AI 返回了空内容，请换个问法或稍后重试")
    if include_citations:
        text = format_citations(text, msg.get("annotations"))
    return text


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):  # 分段正文：[{type: "text", text: …}, …]
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict)).strip()
    return ""
