"""Authenticated Gate portal APIs for WebChat, reminders, and browser-only AI."""

from __future__ import annotations

import asyncio
import copy
from contextlib import aclosing, suppress
import json
import logging
import os
import re
import stat
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import anyio
import yaml
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import empty_receive

from ... import keyadmin
from ... import qqadmin
from ...config import AiCfg
from .. import PluginCtx
from . import models as model_catalog
from .._cron import TZ_CN
from ..ai import BUILTIN_PRESETS, _check_name, _parse_value, system_prompt
from ..ai.provider import AiError, ChatClient
from ..ai.store import AiStore, NameTaken
from ..reminders import ReminderStore, fmt_ts, parse_when
from ..webchat import totp as totp_mod
from ..webchat.web import (
    SESSION_COOKIE,
    PanelCtx,
    login_response,
    logout_response,
    verify_http_session,
)

log = logging.getLogger("noti.gate")
STATIC_DIR = Path(__file__).parent / "static"
_GATE_PRINCIPAL = "noti-gateway-browser"
_SESSION_ID_RE = re.compile(r"^[1-9][0-9]{0,8}$")
_OVERRIDE_KEYS = {"provider", "model", "system", "temperature", "top_p", "max_tokens", "search", "history_turns"}
_CONFIG_KEYS = {
    "enabled", "api_base", "api_key", "model", "system", "temperature", "top_p",
    "max_tokens", "history_turns", "timeout", "search", "search_body", "presets", "protocol",
}
_SECRET_FIELDS = {
    "apikey", "apitoken", "accesskey", "accesstoken", "authtoken", "refreshtoken",
    "secret", "secretkey", "clientsecret", "clientidsecret", "password",
    "authorization", "proxyauthorization", "credential", "credentials", "bearer",
    "token", "key", "privatekey", "signingkey", "subscriptionkey", "xapikey",
    "xauthtoken", "xaccesskey", "cookie", "cookies", "setcookie", "sessiontoken",
}


def _is_secret_field(key: Any) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
    return normalized in _SECRET_FIELDS


class StreamSecrets:
    """Hold possible credential prefixes so splitting SSE deltas cannot bypass masking."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self.secrets = secrets
        self.pending = {"reasoning": "", "delta": ""}

    def feed(self, kind: str, text: str, *, final: bool = False) -> str:
        text = _redact(self.pending[kind] + text, self.secrets)
        keep = 0
        for secret in self.secrets:
            for size in range(min(len(secret) - 1, len(text)), keep, -1):
                if text.endswith(secret[:size]):
                    keep = size
                    break
        self.pending[kind] = text[-keep:] if keep and not final else ""
        if final:
            return text[:-keep] + "[已隐藏]" if keep else text
        return text[:-keep] if keep else text


class NoCacheStaticFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


class ClosingSSE(StreamingResponse):
    """Starlette does not close an iterator when ASGI send() itself fails."""

    def __init__(self, content, *, release, **kwargs):
        super().__init__(content, **kwargs)
        self.release = release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                # Also handle cancellation inside Starlette's anyio task group.
                with anyio.CancelScope(shield=True):
                    await self.body_iterator.aclose()
            finally:
                self.release()


def _safe_json(value: Any) -> Any:
    """Recursively mask credential-like fields, not numeric fields such as max_tokens."""
    if isinstance(value, dict):
        return {
            str(k): "[已隐藏]" if _is_secret_field(k) else _safe_json(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_safe_json(v) for v in value]
    return value


def _replace_secret(value: Any, secret: str) -> Any:
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[已隐藏]")
    if isinstance(value, dict):
        return {_replace_secret(k, secret): _replace_secret(v, secret) for k, v in value.items()}
    if isinstance(value, list):
        return [_replace_secret(v, secret) for v in value]
    return value


def _restore_placeholders(new: Any, old: Any, secrets: tuple[str, ...] = ()) -> Any:
    """Restore only masks matching the previous persisted value, never save a mask."""
    if isinstance(new, str) and "[已隐藏]" in new:
        if isinstance(old, str) and new == _redact(old, secrets):
            return old
        raise HTTPException(status_code=400, detail="新配置不能使用脱敏占位值")
    if isinstance(new, dict):
        old_map = old if isinstance(old, dict) else {}
        restored: dict[str, Any] = {}
        for key, value in new.items():
            if isinstance(key, str) and "[已隐藏]" in key:
                matches = [prior for prior in old_map if _redact(prior, secrets) == key]
                if len(matches) != 1:
                    raise HTTPException(status_code=400, detail="新配置不能使用脱敏占位值")
                key = matches[0]
            if value == "[已隐藏]" and _is_secret_field(key):
                if key not in old_map:
                    raise HTTPException(status_code=400, detail="新配置不能使用脱敏占位值")
                restored[key] = old_map[key]
            else:
                restored[key] = _restore_placeholders(value, old_map.get(key), secrets)
        return restored
    if isinstance(new, list):
        old_list = old if isinstance(old, list) else []
        return [_restore_placeholders(value, old_list[index] if index < len(old_list) else None, secrets)
                for index, value in enumerate(new)]
    return new


def _private_values(cfg: AiCfg, *, endpoints: bool = False) -> tuple[str, ...]:
    """All managed credentials, including nested tool credentials, are write-only."""
    values: set[str] = set()

    def collect(value: Any, secret: bool = False) -> None:
        if isinstance(value, str):
            if secret and value:
                values.add(value)
        elif isinstance(value, dict):
            for key, item in value.items():
                collect(item, secret or _is_secret_field(key))
        elif isinstance(value, list):
            for item in value:
                collect(item, secret)

    for raw in [model_catalog.spec(cfg, model_catalog.LEGACY), *model_catalog.managed(cfg).values()]:
        if not isinstance(raw, dict):
            continue
        collect(raw)
        if endpoints and isinstance(raw.get("api_base"), str) and raw["api_base"]:
            base = raw["api_base"].rstrip("/")
            values.add(base)
            if not base.endswith("/chat/completions"):
                values.add(base + "/chat/completions")
    collect(cfg.presets)
    return tuple(sorted(values, key=len, reverse=True))


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    value = _safe_json(value)
    for secret in secrets:
        value = _replace_secret(value, secret)
    return value


def _configured(cfg: AiCfg) -> bool:
    return model_catalog.configured(cfg)


def _public_config(cfg: AiCfg, presets: dict[str, dict[str, Any]]) -> dict[str, Any]:
    preset_out: dict[str, dict[str, Any]] = {}
    for name, raw in presets.items():
        if not isinstance(raw, dict):
            continue
        preset_out[name] = _safe_json({k: v for k, v in raw.items() if k != "extra_body"})
        if isinstance(raw.get("extra_body"), dict):
            preset_out[name]["extra_body"] = _safe_json(raw["extra_body"])
    try:
        legacy_base = model_catalog.api_base(cfg.api_base, empty=True)
    except HTTPException:
        legacy_base = ""
    public = {
        "enabled": bool(cfg.enabled),
        "configured": _configured(cfg),
        "api_base": legacy_base,
        "protocol": getattr(cfg, "protocol", "chat"),
        "api_key_set": bool(str(cfg.api_key or "").strip()),
        "model": str(cfg.model or ""),
        "system": str(cfg.system or ""),
        "temperature": cfg.temperature,
        "top_p": cfg.top_p,
        "max_tokens": cfg.max_tokens,
        "history_turns": cfg.history_turns,
        "timeout": cfg.timeout,
        "search": bool(cfg.search),
        "search_body": _safe_json(cfg.search_body or {}),
        "presets": preset_out,
        "search_configured": bool(cfg.search_body),
    }
    return _redact(public, _private_values(cfg))


def _validate_preset_value(key: str, value: Any) -> Any:
    if key == "desc":
        if not isinstance(value, str) or len(value) > 500:
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return value
    if key == "model":
        if not isinstance(value, str) or len(value) > 200 or any(ch.isspace() for ch in value):
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return value
    if key == "system":
        if not isinstance(value, str) or len(value) > 8000:
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return value
    if key == "temperature":
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 2):
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return None if value is None else float(value)
    if key == "top_p":
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1):
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return None if value is None else float(value)
    if key == "history_turns":
        if type(value) is not int or not 1 <= value <= 50:
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return value
    if key == "max_tokens":
        if value is not None and (type(value) is not int or value < 1):
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return value
    if key == "search":
        if not isinstance(value, bool):
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return value
    if key == "extra_body":
        if not isinstance(value, dict) or len(json.dumps(value, ensure_ascii=False)) > 32768:
            raise HTTPException(status_code=400, detail="presets 格式无效")
        return value
    raise HTTPException(status_code=400, detail="presets 格式无效")


def _session_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "preset": str(row.get("preset") or ""),
        "overrides": dict(row.get("overrides") or {}),
        "message_count": int(row.get("msg_count") or 0),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _reminder_item(row: dict[str, Any]) -> dict[str, Any]:
    next_at = row.get("next_at")
    return {
        "id": int(row["id"]),
        "title": str(row.get("title") or ""),
        "body": str(row.get("body") or ""),
        "state": str(row.get("state") or ""),
        "human": str(row.get("human") or ""),
        "next_at": next_at,
        "next_human": fmt_ts(next_at) if next_at else None,
        "rec": str(row.get("rec") or ""),
        "cron": row.get("cron"),
        "at_ts": row.get("at_ts"),
        "created_at": row.get("created_at"),
        "fired_count": int(row.get("fired_count") or 0),
    }


class GateService:
    """Gate routes and isolated browser principal; never routes AI output to QQ."""

    def __init__(self, ctx: PluginCtx) -> None:
        self.ctx = ctx
        self.app = ctx.app
        self.cfg = ctx.cfg
        self.panel: PanelCtx | None = getattr(ctx.app.state, "webchat_panel", None)
        reminders_plugin = getattr(ctx.app.state, "reminders_plugin", None)
        self.reminder_store: ReminderStore = (
            reminders_plugin.store if reminders_plugin is not None else ReminderStore(ctx.db_path)
        )
        self.owns_reminder_store = reminders_plugin is None
        self.reminder_lock = asyncio.Lock()
        self.ai_store = AiStore(ctx.db_path)
        self.ai_db_lock = asyncio.Lock()
        self.ai_write_lock = asyncio.Lock()
        self.ai_config_lock = asyncio.Lock()
        self.ai_busy: set[int] = set()
        self.ai_stream_reservations: dict[int, object] = {}
        self.ai_session_locks: dict[int, asyncio.Lock] = {}
        self.client = ChatClient(ctx.client, ctx.cfg.ai.api_base, ctx.cfg.ai.api_key, ctx.cfg.ai.timeout,
                                 protocol=ctx.cfg.ai.protocol)
        self._routing_client = self.client
        self.presets: dict[str, dict[str, Any]] = {**BUILTIN_PRESETS, **(ctx.cfg.ai.presets or {})}
        selected_config = getattr(ctx.app.state, "config_path", "") or getattr(ctx.cfg, "config_path", "")
        self.config_path = Path(selected_config).expanduser() if selected_config else None
        self.ai_counters = {"requests": 0, "answered": 0, "failed": 0}

    async def _reminder(self, fn, *args):
        async with self.reminder_lock:
            task = asyncio.create_task(asyncio.to_thread(fn, *args))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def _db(self, fn, *args):
        async with self.ai_db_lock:
            task = asyncio.create_task(asyncio.to_thread(fn, *args))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def close(self) -> None:
        await self._db(self.ai_store.close)
        if self.owns_reminder_store:
            await asyncio.to_thread(self.reminder_store.close)

    def _auth(self, request: Request) -> None:
        if self.panel is None or not self.panel.secret:
            raise HTTPException(status_code=503, detail="WebChat 登录尚未配置")
        verify_http_session(self.panel, request)

    async def _object(self, request: Request) -> dict[str, Any]:
        try:
            obj = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象") from None
        if not isinstance(obj, dict):
            raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
        return obj

    async def _owned_session(self, sid: int) -> dict[str, Any]:
        if sid <= 0:
            raise HTTPException(status_code=404, detail="会话不存在")
        row = await self._db(self.ai_store.get, sid)
        if row is None or row.get("openid") != _GATE_PRINCIPAL:
            raise HTTPException(status_code=404, detail="会话不存在")
        return row

    def _item(self, row: dict[str, Any]) -> dict[str, Any]:
        return _redact(_session_item(row), _private_values(self.cfg.ai, endpoints=True))

    def _catalog(self) -> dict[str, Any]:
        path = self.config_path
        writable = bool(path is not None and path.is_file() and stat.S_IMODE(path.stat().st_mode) & 0o222
                        and os.access(path, os.W_OK) and os.access(path.parent, os.W_OK))
        return _redact(model_catalog.catalog(self.cfg.ai, writable=writable), _private_values(self.cfg.ai))

    async def change_models(self, action: str, body: dict[str, Any], pid: str = "") -> dict[str, Any]:
        async with self.ai_config_lock:
            cfg = self.cfg.ai
            providers = copy.deepcopy(getattr(cfg, "providers", {}) or {})
            updates: dict[str, Any]
            if action == "default":
                if set(body) != {"provider", "model"}:
                    model_catalog.invalid("默认选择必须包含 provider 和 model")
                chosen_provider = model_catalog.provider_id(body.get("provider"))
                chosen_model = model_catalog.model_id(body.get("model"))
                if not model_catalog.selection(cfg, chosen_provider, chosen_model)["configured"]:
                    model_catalog.invalid("所选服务或模型不可用，请选择已有模型")
                updates = {"default_provider": chosen_provider, "default_model": chosen_model}
            elif action == "create":
                patch = model_catalog.provider_patch(body, create=True)
                pid = patch.pop("id")
                if pid in providers:
                    raise HTTPException(status_code=409, detail="服务标识已存在")
                patch.setdefault("api_key", "")
                patch.setdefault("search_body", {})
                patch["search_body"] = _restore_placeholders(patch["search_body"], {})
                providers[pid] = patch
                model_catalog.check_catalog_bounds(providers)
                updates = {"providers": providers}
            else:
                pid = model_catalog.provider_id(pid)
                current = model_catalog.spec(cfg, pid)
                if current is None:
                    raise HTTPException(status_code=404, detail="模型服务不存在")
                if action == "delete":
                    if pid == model_catalog.LEGACY:
                        model_catalog.invalid("现有连接不能删除")
                    del providers[pid]
                    updates = {"providers": providers}
                else:
                    restored_body = copy.deepcopy(body)
                    secrets = _private_values(cfg)
                    for field in ("name", "api_base"):
                        if field in restored_body:
                            restored_body[field] = _restore_placeholders(restored_body[field], current.get(field), secrets)
                    if isinstance(restored_body.get("models"), list):
                        previous_models = model_catalog.display_models(current.get("models"))
                        for index, model_row in enumerate(restored_body["models"]):
                            if not isinstance(model_row, dict):
                                continue
                            prior = next((row for row in previous_models
                                          if _redact(row["id"], secrets) == model_row.get("id")), {})
                            restored_body["models"][index] = _restore_placeholders(model_row, prior, secrets)
                    patch = model_catalog.provider_patch(restored_body, legacy=pid == model_catalog.LEGACY)
                    if "search_body" in patch:
                        patch["search_body"] = _restore_placeholders(patch["search_body"], current.get("search_body", {}), _private_values(cfg))
                    if pid == model_catalog.LEGACY:
                        updates = {key: value for key, value in patch.items() if key not in {"name", "models"}}
                        if "name" in patch:
                            updates["legacy_name"] = patch["name"]
                        if "models" in patch:
                            updates["legacy_models"] = patch["models"]
                            if cfg.model not in {row["id"] for row in patch["models"]}:
                                updates["model"] = patch["models"][0]["id"]
                    else:
                        providers[pid] = {**providers[pid], **patch}
                        model_catalog.check_catalog_bounds(providers)
                        updates = {"providers": providers}
            await self._save_updates_locked(updates)
            return self._catalog()

    async def _save_updates_locked(self, updates: dict[str, Any]) -> None:
        ai_plugin = getattr(self.app.state, "ai_plugin", None)
        runtime_lock = getattr(ai_plugin, "runtime_lock", None)
        if runtime_lock is not None:
            async with runtime_lock:
                await self._apply_config(updates, ai_plugin)
        else:
            await self._apply_config(updates, ai_plugin)

    def _request_client(self, effective: dict[str, Any], *, session_id: str | None = None):
        # Preserve FakeClient.complete/stream signatures and injected test transports.
        if effective["provider"] == model_catalog.LEGACY and self.client is not self._routing_client:
            if not isinstance(self.client, ChatClient):
                return self.client
            provider = copy.copy(self.client)
            if session_id is not None:
                provider.session_id = session_id
            return provider
        raw = model_catalog.spec(self.cfg.ai, effective["provider"]) or {}
        return ChatClient(self.ctx.client, str(raw.get("api_base") or ""),
                          str(raw.get("api_key") or ""), float(self.cfg.ai.timeout),
                          protocol=raw.get("protocol", "chat"), session_id=session_id)

    def _request_redactions(self, provider: Any) -> tuple[str, ...]:
        values = set(_private_values(self.cfg.ai, endpoints=True))
        for field in ("api_key", "endpoint"):
            value = getattr(provider, field, "")
            if isinstance(value, str) and value:
                values.add(value)
        return tuple(sorted(values, key=len, reverse=True))

    def _effective(self, sess: dict[str, Any], *, search: bool | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        cfg = self.cfg.ai
        effective: dict[str, Any] = {
            "system": cfg.system,
            "provider": model_catalog.LEGACY,
            "model": cfg.model,
            "temperature": cfg.temperature,
            "top_p": cfg.top_p,
            "max_tokens": cfg.max_tokens,
            "search": bool(cfg.search),
            "history_turns": cfg.history_turns,
        }
        extra: dict[str, Any] = {}
        overrides = sess.get("overrides") or {}
        for layer in (self.presets.get(sess.get("preset") or "") or {}, overrides):
            if not isinstance(layer, dict):
                continue
            for key, value in layer.items():
                if key in effective:
                    effective[key] = value
            if isinstance(layer.get("extra_body"), dict):
                extra.update(layer["extra_body"])
        selected = model_catalog.selection(cfg, str(effective.get("provider") or ""),
                                           str(effective.get("model") or ""),
                                           custom_legacy="provider" not in overrides)
        effective.update(selected)
        raw = model_catalog.spec(cfg, selected["provider"]) or {}
        selected_search = raw.get("search_body") or {}
        if search is not None:
            effective["search"] = search
        if effective["search"] and isinstance(selected_search, dict):
            extra.update(selected_search)
        if search is False:
            # A per-turn opt-out must also disable web fields supplied by presets.
            for key in ("_deepseek_web", "web_search_options", "tools", "tool_choice",
                        "parallel_tool_calls", "enable_search", "search", "search_enabled"):
                extra.pop(key, None)
        for field in ("model", "messages", "stream"):
            extra.pop(field, None)  # Search/preset bodies cannot override the selected route.
        return copy.deepcopy(effective), copy.deepcopy(extra)

    @staticmethod
    async def _disconnected(request: Request) -> bool:
        # Direct endpoint unit tests may omit ASGI receive. Real requests always
        # have a channel; do not rely solely on Starlette's next socket write.
        if getattr(request, "_receive", None) is empty_receive:
            return False
        return await request.is_disconnected()

    async def _stream_response(self, sid: int, request: Request, text: str,
                               thinking: bool, search: bool, provider: ChatClient,
                               messages: list[dict], params: dict[str, Any], release,
                               redactions: tuple[str, ...] = ()):
        """Bounded SSE bridge. A disconnected/expired request never keeps generating."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=16)
        request_id = uuid.uuid4().hex
        seq = 0
        success = False
        masks = StreamSecrets(redactions)

        def frame(event: dict[str, Any]) -> str:
            nonlocal seq
            payload = {**event, "request_id": request_id, "seq": seq}
            seq += 1
            return "data: " + json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n\n"

        async def produce() -> None:
            try:
                async with aclosing(provider.stream(messages, **params)) as events:
                    async for event in events:
                        await queue.put(("event", event))
                        if event.get("type") == "done":
                            return
                await queue.put(("failure", None))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await queue.put(("failure", exc))

        task = None
        try:
            self._auth(request)
            if await self._disconnected(request):
                return
            yield frame({"type": "start", "thinking": thinking, "search": search})
            task = asyncio.create_task(produce())
            while True:
                # Checking even while the provider is silent preserves the hard TTL.
                self._auth(request)
                if await self._disconnected(request):
                    return
                try:
                    kind, event = await asyncio.wait_for(queue.get(), timeout=1.0)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                self._auth(request)
                if await self._disconnected(request):
                    return
                if kind == "failure":
                    if isinstance(event, AiError):
                        # Preserve only a numeric HTTP status, never provider text.
                        match = re.search(r"(?:返回|HTTP)\s*([45][0-9]{2})", str(event))
                        message = f"AI 接口返回 {match.group(1)}，请检查模型与开关支持情况" if match else "AI 请求失败或响应中断，请稍后重试"
                    else:
                        message = "AI 请求失败或响应中断，请稍后重试"
                    yield frame({"type": "error", "code": "ai_error", "message": message})
                    return
                if not isinstance(event, dict):
                    raise ValueError("Invalid stream event")
                event_type = event.get("type")
                if event_type == "done":
                    answer = event.get("answer")
                    metadata = event.get("metadata")
                    if not isinstance(answer, str) or not answer.strip() or not isinstance(metadata, dict):
                        raise ValueError("Invalid stream completion")
                    # Snapshot-client secrets cannot reappear in stored observations.
                    answer = _redact(answer, redactions)
                    metadata = _redact(metadata, redactions)
                    async with self.ai_session_locks[sid]:
                        self._auth(request)
                        if await self._disconnected(request):
                            return
                        await self._db(self.ai_store.append_pair, sid, _redact(text, redactions), answer, metadata)
                        updated = await self._db(self.ai_store.get, sid)
                    self.ai_counters["answered"] += 1
                    success = True
                    for kind in ("reasoning", "delta"):
                        tail = masks.feed(kind, "", final=True)
                        if tail:
                            yield frame({"type": kind, "text": tail})
                    yield frame({"type": "done", "answer": answer, "metadata": metadata,
                                 "item": self._item(updated)})
                    return
                if event_type not in {"status", "reasoning", "delta", "tool"}:
                    raise ValueError("Unknown stream event")
                if event_type in {"reasoning", "delta"}:
                    event = {**event, "text": masks.feed(event_type, str(event.get("text") or ""))}
                    if not event["text"]:
                        continue
                yield frame(_redact(event, redactions))
        except HTTPException as exc:
            yield frame({"type": "error", "code": "auth_expired" if exc.status_code == 401 else "request_rejected",
                         "message": "会话已过期，请重新登录" if exc.status_code == 401 else "请求已被拒绝"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("Gate AI stream failed (%s)", type(exc).__name__)
            yield frame({"type": "error", "code": "ai_error", "message": "AI 请求失败，请稍后重试"})
        finally:
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            release()
            if not success:
                self.ai_counters["failed"] += 1

    def _preset_list(self) -> dict[str, dict[str, Any]]:
        return self.presets

    async def _persist_config(self, updates: dict[str, Any]) -> None:
        path = self.config_path
        if path is None or not path.is_file():
            raise HTTPException(status_code=503, detail="当前服务未提供可写配置文件")
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                raise ValueError("root")
            ai = raw.get("ai") or {}
            if not isinstance(ai, dict):
                raise ValueError("ai")
            ai = dict(ai)
            # PATCH 白名单不含 allow_openids，原始准入名单原样保留。
            ai.update(updates)
            raw["ai"] = ai
            data = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False)
            mode = stat.S_IMODE(path.stat().st_mode)
            fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temp_name, mode)
                os.replace(temp_name, path)
                try:
                    dir_fd = os.open(path.parent, os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError:
                    pass
            finally:
                if os.path.exists(temp_name):
                    os.unlink(temp_name)
        except HTTPException:
            raise
        except Exception as exc:
            log.error("Gate config write failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=500, detail="配置保存失败") from None

    def _validate_config_patch(self, body: dict[str, Any]) -> dict[str, Any]:
        forbidden = set(body) - _CONFIG_KEYS
        if forbidden:
            # Do not echo rejected key names or request values.
            raise HTTPException(status_code=400, detail="包含不支持的配置字段")
        updates: dict[str, Any] = {}
        for key, value in body.items():
            if key in {"enabled", "search"}:
                if not isinstance(value, bool):
                    raise HTTPException(status_code=400, detail=f"{key} 必须为布尔值")
                updates[key] = value
            elif key == "api_key":
                if not isinstance(value, str) or len(value) > 4096:
                    raise HTTPException(status_code=400, detail="api_key 格式无效")
                updates[key] = value.strip()
            elif key == "protocol":
                updates[key] = model_catalog.protocol(value)
            elif key == "api_base":
                updates[key] = model_catalog.api_base(value, empty=True)
            elif key == "model":
                if not isinstance(value, str) or len(value) > 200 or any(ch.isspace() for ch in value):
                    raise HTTPException(status_code=400, detail="model 格式无效")
                updates[key] = value.strip()
            elif key == "system":
                if not isinstance(value, str) or len(value) > 8000:
                    raise HTTPException(status_code=400, detail="system 格式无效")
                updates[key] = value
            elif key == "temperature":
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 2):
                    raise HTTPException(status_code=400, detail="temperature 范围为 0 到 2 或 null")
                updates[key] = None if value is None else float(value)
            elif key == "top_p":
                if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 1):
                    raise HTTPException(status_code=400, detail="top_p 范围为 (0, 1]")
                updates[key] = None if value is None else float(value)
            elif key == "max_tokens":
                if value is not None and (type(value) is not int or not 1 <= value <= 1_000_000):
                    raise HTTPException(status_code=400, detail="max_tokens 必须为正整数")
                updates[key] = value
            elif key == "history_turns":
                if type(value) is not int or not 1 <= value <= 50:
                    raise HTTPException(status_code=400, detail="history_turns 范围为 1 到 50")
                updates[key] = value
            elif key == "timeout":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 1 <= value <= 300:
                    raise HTTPException(status_code=400, detail="timeout 范围为 1 到 300 秒")
                updates[key] = float(value)
            elif key == "search_body":
                if not isinstance(value, dict) or len(json.dumps(value, ensure_ascii=False)) > 32768:
                    raise HTTPException(status_code=400, detail="search_body 格式无效")
                updates[key] = value
            elif key == "presets":
                if not isinstance(value, dict) or len(value) > 100:
                    raise HTTPException(status_code=400, detail="presets 格式无效")
                cleaned: dict[str, dict[str, Any]] = {}
                allowed = {"desc", "system", "model", "temperature", "top_p", "max_tokens", "search", "history_turns", "extra_body"}
                for name, spec in value.items():
                    if not isinstance(name, str) or not name.strip() or len(name) > 50 or not isinstance(spec, dict) or set(spec) - allowed:
                        raise HTTPException(status_code=400, detail="presets 格式无效")
                    cleaned[name.strip()] = {
                        field: _validate_preset_value(field, setting)
                        for field, setting in spec.items()
                    }
                updates[key] = cleaned
        future = copy.deepcopy(self.cfg.ai)
        for field, setting in updates.items():
            setattr(future, field, setting)
        if future.enabled and not _configured(future):
            raise HTTPException(status_code=400, detail="启用 AI 前必须配置至少一个可用服务和模型")
        return updates

    async def patch_config(self, body: dict[str, Any]) -> dict[str, Any]:
        async with self.ai_config_lock:
            restored_body = copy.deepcopy(body)
            for field in ("system", "model", "api_base"):
                if field in restored_body:
                    restored_body[field] = _restore_placeholders(restored_body[field], getattr(self.cfg.ai, field), _private_values(self.cfg.ai))
            updates = self._validate_config_patch(restored_body)
            if "search_body" in updates or "presets" in updates:
                old_ai: dict[str, Any] = {}
                if self.config_path is not None and self.config_path.is_file():
                    try:
                        root = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
                        if isinstance(root, dict) and isinstance(root.get("ai"), dict):
                            old_ai = root["ai"]
                    except Exception:
                        raise HTTPException(status_code=500, detail="配置读取失败") from None
                if "search_body" in updates:
                    old = old_ai.get("search_body", self.cfg.ai.search_body or {})
                    updates["search_body"] = _restore_placeholders(updates["search_body"], old, _private_values(self.cfg.ai))
                if "presets" in updates:
                    old = old_ai.get("presets", self.cfg.ai.presets or {})
                    updates["presets"] = _restore_placeholders(updates["presets"], old, _private_values(self.cfg.ai))
            ai_plugin = getattr(self.app.state, "ai_plugin", None)
            runtime_lock = getattr(ai_plugin, "runtime_lock", None)
            if runtime_lock is not None:
                async with runtime_lock:
                    await self._apply_config(updates, ai_plugin)
            else:
                await self._apply_config(updates, ai_plugin)
        result = _public_config(self.cfg.ai, self.presets)
        result["qq_integration_available"] = ai_plugin is not None
        result["qq_enabled"] = bool(ai_plugin is not None and self.cfg.ai.enabled)
        return result

    async def _apply_config(self, updates: dict[str, Any], ai_plugin: Any) -> None:
        if updates:
            await self._persist_config(updates)
            for key, value in updates.items():
                setattr(self.cfg.ai, key, value)
            if "presets" in updates:
                self.presets = {**BUILTIN_PRESETS, **(self.cfg.ai.presets or {})}
            if not set(updates) & _CONFIG_KEYS:
                return  # Catalog/default-only changes never reconfigure QQ.
            self.client = ChatClient(self.ctx.client, self.cfg.ai.api_base, self.cfg.ai.api_key, self.cfg.ai.timeout,
                                     protocol=self.cfg.ai.protocol)
            self._routing_client = self.client
            if ai_plugin is not None:
                ai_plugin.client = ChatClient(
                    self.ctx.client, self.cfg.ai.api_base, self.cfg.ai.api_key, self.cfg.ai.timeout,
                    protocol=self.cfg.ai.protocol
                )
                if "presets" in updates:
                    ai_plugin.presets = {**BUILTIN_PRESETS, **(self.cfg.ai.presets or {})}
                if self.cfg.ai.enabled:
                    ai_plugin.activate()
                else:
                    ai_plugin.deactivate()

    def register(self) -> None:
        app = self.app

        def auth(request: Request) -> None:
            self._auth(request)

        AUTH = Depends(auth)

        @app.get("/gate/keys", include_in_schema=False)
        @app.get("/gate/keys/", include_in_schema=False)
        @app.get("/gate/ai", include_in_schema=False)
        @app.get("/gate/ai/", include_in_schema=False)
        @app.get("/gate/reminders", include_in_schema=False)
        @app.get("/gate/reminders/", include_in_schema=False)
        @app.get("/gate/", include_in_schema=False)
        @app.get("/gate", include_in_schema=False)
        async def gate_index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-store"})

        @app.head("/gate/keys", include_in_schema=False)
        @app.head("/gate/keys/", include_in_schema=False)
        @app.head("/gate/ai", include_in_schema=False)
        @app.head("/gate/ai/", include_in_schema=False)
        @app.head("/gate/reminders", include_in_schema=False)
        @app.head("/gate/reminders/", include_in_schema=False)
        @app.head("/gate/", include_in_schema=False)
        @app.head("/gate", include_in_schema=False)
        async def gate_head() -> Response:
            return Response(status_code=200, headers={"Content-Type": "text/html; charset=utf-8"})

        app.mount(
            "/gate/static",
            NoCacheStaticFiles(directory=str(STATIC_DIR), check_dir=False),
            name="gate_static",
        )

        @app.get("/gate/api/session")
        async def gate_session(request: Request) -> dict[str, bool]:
            self._auth(request)
            return {"ok": True}

        @app.post("/gate/api/login")
        async def gate_login(request: Request) -> JSONResponse:
            if self.panel is None or not self.panel.secret:
                return JSONResponse({"ok": False, "error": "WebChat 登录尚未配置"}, status_code=503)
            body = await self._object(request)
            code = body.get("code")
            if not isinstance(code, str) or not 1 <= len(code) <= 16:
                return JSONResponse({"ok": False, "error": "动态码格式不正确"}, status_code=400)
            return login_response(self.panel, request, code)

        @app.post("/gate/api/logout")
        async def gate_logout(request: Request) -> JSONResponse:
            return logout_response(request)

        @app.get("/gate/api/overview", dependencies=[AUTH])
        async def overview() -> dict[str, Any]:
            try:
                queue = await self.ctx.store.stats()
            except Exception:
                queue = {}
            try:
                queue_stats = self.ctx.disp.stats()
            except Exception:
                queue_stats = {}
            qqws_info: dict[str, Any] = {}
            try:
                qqws_info = self.ctx.stats_providers.get("qqws", lambda: {})() or {}
            except Exception:
                pass
            active = await self._reminder(self.reminder_store.list_items, "active", 1000)
            ai_cfg = self.cfg.ai
            try:
                raw_agents = self.ctx.stats_providers.get("agents", lambda: {})() or {}
            except Exception:
                raw_agents = {}
            agent_stats = raw_agents.get("stats") if isinstance(raw_agents, dict) else {}
            agents = {
                "enabled": bool(self.cfg.agents.enabled),
                "sources": list(raw_agents.get("sources") or []) if isinstance(raw_agents, dict) else [],
                "quiet_hours": raw_agents.get("quiet_hours") if isinstance(raw_agents, dict) else None,
                "stats": {
                    str(source): {
                        key: int((counts or {}).get(key, 0))
                        for key in ("seen", "sent", "quiet_dropped")
                    }
                    for source, counts in (agent_stats.items() if isinstance(agent_stats, dict) else [])
                    if isinstance(counts, dict)
                },
            }
            return {
                "ok": True,
                "health": {"ok": True, "qqws": qqws_info.get("state") == "open"},
                "features": {
                    "webchat": bool(self.cfg.webchat.enabled and self.panel is not None),
                    "reminders": bool(self.cfg.reminders.enabled),
                    "ai": bool(ai_cfg.enabled),
                },
                "queue": {**queue, "dispatch": queue_stats},
                "agents": agents,
                "reminders": {"active": len(active)},
                "ai": {
                    "enabled": bool(ai_cfg.enabled),
                    "configured": _configured(ai_cfg),
                    "model": str(ai_cfg.model or ""),
                },
            }

        @app.get("/gate/api/reminders", dependencies=[AUTH])
        async def reminders_list(state: str = "active", limit: int = 100) -> dict[str, Any]:
            state = state.strip().lower()
            if state not in ("active", "done", "cancelled", "missed", "all"):
                raise HTTPException(status_code=400, detail="state 取值 active|done|cancelled|missed|all")
            limit = min(max(limit, 1), 500)
            rows = await self._reminder(self.reminder_store.list_items, None if state == "all" else state, limit)
            return {"items": [_reminder_item(row) for row in rows], "count": len(rows), "timezone": "Asia/Shanghai"}

        @app.post("/gate/api/reminders", dependencies=[AUTH])
        async def reminders_create(request: Request) -> dict[str, Any]:
            body = await self._object(request)
            if not self.cfg.reminders.enabled:
                raise HTTPException(status_code=503, detail="提醒功能当前未启用")
            when, title, text = body.get("when"), body.get("title"), body.get("body", "")
            if not isinstance(when, str) or not when.strip() or len(when) > 120:
                raise HTTPException(status_code=400, detail="when 必须为 1 到 120 个字符")
            if not isinstance(title, str) or not title.strip() or len(title) > 200:
                raise HTTPException(status_code=400, detail="title 必须为 1 到 200 个字符")
            if not isinstance(text, str) or len(text) > 8000:
                raise HTTPException(status_code=400, detail="body 格式无效")
            try:
                parsed = parse_when(when.strip())
                row = await self._reminder(self.reminder_store.create, parsed, title.strip(), text, "web:gate")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)[:300]) from None
            return {"ok": True, "item": _reminder_item(row)}

        @app.delete("/gate/api/reminders/{rid}", dependencies=[AUTH])
        async def reminders_cancel(rid: int) -> dict[str, Any]:
            if rid <= 0:
                raise HTTPException(status_code=404, detail="提醒不存在")
            row = await self._reminder(self.reminder_store.cancel, rid)
            if row is None:
                raise HTTPException(status_code=404, detail="进行中的提醒不存在")
            return {"ok": True, "id": int(row["id"])}

        # ---------------- HMAC 密钥管理（TOTP + 固定密码） ----------------

        def _keys_path() -> str:
            path = self.cfg.auth.keys_file
            if not path:
                raise HTTPException(status_code=503, detail="未配置密钥表 keys_file")
            return path

        def _require_keyadmin() -> None:
            if not self.cfg.keyadmin.enabled:
                raise HTTPException(status_code=404, detail="密钥管理未启用")
            if not self.cfg.keyadmin.password_hash:
                raise HTTPException(status_code=503, detail="固定密码未配置（keyadmin.password_hash）")

        def _unlock(request: Request) -> None:
            _require_keyadmin()
            token = request.headers.get("X-Keys-Token") or ""
            if not keyadmin.verify_unlock(
                self.cfg.keyadmin.password_hash, token, self.cfg.keyadmin.unlock_minutes
            ):
                raise HTTPException(status_code=401, detail="需要固定密码解锁")

        _FAILS: dict[str, list[float]] = {}

        def _throttle(ip: str) -> None:
            now = time.time()
            recent = [t for t in _FAILS.get(ip, []) if now - t < 300]
            _FAILS[ip] = recent
            if len(recent) >= 5:
                raise HTTPException(status_code=429, detail="尝试过多，请 5 分钟后再试")

        def _valid_kid(kid: str) -> str:
            if not (kid and len(kid) <= 64 and all(c.isalnum() or c in "-_" for c in kid)):
                raise HTTPException(status_code=400, detail="密钥 id 格式不正确")
            return kid

        @app.post("/gate/api/keys/unlock", dependencies=[AUTH])
        async def keys_unlock(request: Request) -> JSONResponse:
            _require_keyadmin()
            ip = request.client.host if request.client else ""
            _throttle(ip)
            body = await self._object(request)
            password = body.get("password")
            if not isinstance(password, str) or not password:
                raise HTTPException(status_code=400, detail="请输入固定密码")
            if not keyadmin.verify_password(self.cfg.keyadmin.password_hash, password):
                _FAILS.setdefault(ip, []).append(time.time())
                await asyncio.sleep(0.4)
                raise HTTPException(status_code=401, detail="密码不正确")
            _FAILS.pop(ip, None)
            token, ttl = keyadmin.issue_unlock(
                self.cfg.keyadmin.password_hash, self.cfg.keyadmin.unlock_minutes
            )
            return JSONResponse({"ok": True, "token": token, "expires_in": ttl})

        @app.get("/gate/api/keys", dependencies=[AUTH])
        async def keys_list(request: Request) -> dict[str, Any]:
            _unlock(request)
            entries = keyadmin.read_keys(_keys_path())
            filters = keyadmin.read_filters(_keys_path())
            keys = []
            for entry in entries:
                row = entry.public()
                row["filters"] = filters.get(entry.source or entry.id, {})
                keys.append(row)
            return {"ok": True, "keys": keys, "scopes": ["push", "receive"]}

        @app.post("/gate/api/keys", dependencies=[AUTH])
        async def keys_create(request: Request) -> JSONResponse:
            _unlock(request)
            body = await self._object(request)
            name = body.get("name")
            passphrase = body.get("passphrase")
            scopes = body.get("scopes") or ["receive"]
            if not isinstance(name, str) or not name.strip():
                raise HTTPException(status_code=400, detail="请输入名称")
            if not isinstance(scopes, list) or not scopes or not set(scopes) <= {"push", "receive"}:
                raise HTTPException(status_code=400, detail="用途只能是 push / receive")
            try:
                secret, ts = keyadmin.derive_secret(passphrase if isinstance(passphrase, str) else "")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            entry = keyadmin.add_key(
                _keys_path(), name.strip(), secret, scopes,
                source=str(body.get("source") or "").strip(),
            )
            return JSONResponse({"ok": True, "key": entry.public(), "secret": secret, "generated_at": ts})

        @app.patch("/gate/api/keys/{kid}", dependencies=[AUTH])
        async def keys_update(kid: str, request: Request) -> dict[str, Any]:
            _unlock(request)
            _valid_kid(kid)
            body = await self._object(request)
            scopes = body.get("scopes")
            if scopes is not None and (
                not isinstance(scopes, list) or not scopes or not set(scopes) <= {"push", "receive"}
            ):
                raise HTTPException(status_code=400, detail="用途只能是 push / receive")
            enabled = body.get("enabled")
            if enabled is not None and not isinstance(enabled, bool):
                raise HTTPException(status_code=400, detail="enabled 必须是布尔值")
            source = body.get("source")
            entry = keyadmin.update_key(
                _keys_path(), kid, enabled=enabled, scopes=scopes,
                source=source if isinstance(source, str) else None,
            )
            if entry is None:
                raise HTTPException(status_code=404, detail="密钥不存在")
            return {"ok": True, "key": entry.public()}

        @app.patch("/gate/api/keys/{kid}/filters", dependencies=[AUTH])
        async def keys_filters(kid: str, request: Request) -> dict[str, Any]:
            """按密钥配置「推不推送某些通知」：写入 keys.filters.json，投递前实时生效。"""
            _unlock(request)
            _valid_kid(kid)
            entry = next((e for e in keyadmin.read_keys(_keys_path()) if e.id == kid), None)
            if entry is None:
                raise HTTPException(status_code=404, detail="密钥不存在")
            body = await self._object(request)
            flt = keyadmin.normalize_filter(body)
            data = keyadmin.read_filters(_keys_path())
            source = entry.source or entry.id
            if flt:
                data[source] = flt
            else:
                data.pop(source, None)
            keyadmin.write_filters(_keys_path(), data)
            return {"ok": True, "source": source, "filters": flt}

        @app.delete("/gate/api/keys/{kid}", dependencies=[AUTH])
        async def keys_delete(kid: str, request: Request) -> dict[str, Any]:
            _unlock(request)
            _valid_kid(kid)
            if not keyadmin.delete_key(_keys_path(), kid):
                raise HTTPException(status_code=404, detail="密钥不存在")
            return {"ok": True, "id": kid}

        # ---------------- QQ 机器人：特殊的双端端点 ----------------

        @app.get("/gate/api/qq", dependencies=[AUTH])
        async def qq_list(request: Request) -> dict[str, Any]:
            _unlock(request)
            filters = keyadmin.read_filters(_keys_path())
            bots = qqadmin.public_bots(self.cfg)
            for bot in bots:
                for target in bot["targets"]:
                    target["filters"] = filters.get(f"target:{target['id']}", {})
            return {"ok": True, "bots": bots}

        @app.post("/gate/api/qq/bots", dependencies=[AUTH])
        async def qq_bot_create(request: Request) -> dict[str, Any]:
            _unlock(request)
            body = await self._object(request)
            try:
                result = qqadmin.add_bot(self.cfg.config_path, str(body.get("id") or "").strip(), body)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return {"ok": True, **result}

        @app.delete("/gate/api/qq/bots/{bid}", dependencies=[AUTH])
        async def qq_bot_delete(bid: str, request: Request) -> dict[str, Any]:
            _unlock(request)
            try:
                result = qqadmin.delete_bot(self.cfg.config_path, bid)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return {"ok": True, **result}

        @app.post("/gate/api/qq/bots/{bid}/targets", dependencies=[AUTH])
        async def qq_target_create(bid: str, request: Request) -> dict[str, Any]:
            _unlock(request)
            body = await self._object(request)
            try:
                result = qqadmin.add_target(
                    self.cfg.config_path, bid, str(body.get("id") or "").strip(), body
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return {"ok": True, **result}

        @app.delete("/gate/api/qq/targets/{tid}", dependencies=[AUTH])
        async def qq_target_delete(tid: str, request: Request) -> dict[str, Any]:
            _unlock(request)
            try:
                result = qqadmin.delete_target(self.cfg.config_path, tid)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return {"ok": True, **result}

        @app.patch("/gate/api/qq/bots/{bid}", dependencies=[AUTH])
        async def qq_bot_update(bid: str, request: Request) -> dict[str, Any]:
            _unlock(request)
            body = await self._object(request)
            try:
                result = qqadmin.update_fields(self.cfg.config_path, "bot", bid, body)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return {"ok": True, **result}

        @app.patch("/gate/api/qq/targets/{tid}", dependencies=[AUTH])
        async def qq_target_update(tid: str, request: Request) -> dict[str, Any]:
            _unlock(request)
            body = await self._object(request)
            try:
                result = qqadmin.update_fields(self.cfg.config_path, "target", tid, body)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from None
            return {"ok": True, **result}

        @app.patch("/gate/api/qq/targets/{tid}/filters", dependencies=[AUTH])
        async def qq_target_filters(tid: str, request: Request) -> dict[str, Any]:
            """QQ 目标的投递过滤：键 target:<id>，投递前实时读取。"""
            _unlock(request)
            known = {t["id"] for b in qqadmin.public_bots(self.cfg) for t in b["targets"]}
            if tid not in known:
                raise HTTPException(status_code=404, detail="QQ 目标不存在")
            body = await self._object(request)
            flt = keyadmin.normalize_filter(body)
            data = keyadmin.read_filters(_keys_path())
            key = f"target:{tid}"
            if flt:
                data[key] = flt
            else:
                data.pop(key, None)
            keyadmin.write_filters(_keys_path(), data)
            return {"ok": True, "target": tid, "filters": flt}

        @app.get("/gate/api/ai/config", dependencies=[AUTH])
        async def ai_config_get() -> dict[str, Any]:
            result = _public_config(self.cfg.ai, self._preset_list())
            ai_plugin = getattr(self.app.state, "ai_plugin", None)
            result["qq_integration_available"] = ai_plugin is not None
            result["qq_enabled"] = bool(ai_plugin is not None and self.cfg.ai.enabled)
            return result

        @app.patch("/gate/api/ai/config", dependencies=[AUTH])
        async def ai_config_patch(request: Request) -> dict[str, Any]:
            body = await self._object(request)
            return await self.patch_config(body)

        @app.get("/gate/api/ai/providers", dependencies=[AUTH])
        async def ai_providers_get() -> dict[str, Any]:
            return self._catalog()

        @app.post("/gate/api/ai/providers", dependencies=[AUTH])
        async def ai_providers_create(request: Request) -> dict[str, Any]:
            return await self.change_models("create", await self._object(request))

        @app.patch("/gate/api/ai/providers/{pid}", dependencies=[AUTH])
        async def ai_providers_patch(pid: str, request: Request) -> dict[str, Any]:
            return await self.change_models("patch", await self._object(request), pid)

        @app.delete("/gate/api/ai/providers/{pid}", dependencies=[AUTH])
        async def ai_providers_delete(pid: str) -> dict[str, Any]:
            return await self.change_models("delete", {}, pid)

        @app.patch("/gate/api/ai/model-default", dependencies=[AUTH])
        async def ai_model_default(request: Request) -> dict[str, Any]:
            return await self.change_models("default", await self._object(request))

        @app.get("/gate/api/ai/sessions", dependencies=[AUTH])
        async def ai_sessions_list() -> dict[str, Any]:
            async with self.ai_write_lock:
                rows = await self._db(self.ai_store.list_sessions, _GATE_PRINCIPAL)
                current = await self._db(self.ai_store.current, _GATE_PRINCIPAL)
            return {"items": [self._item(row) for row in rows],
                    "current_id": int(current["id"]) if current else None}

        @app.post("/gate/api/ai/sessions", dependencies=[AUTH])
        async def ai_sessions_create(request: Request) -> dict[str, Any]:
            body = await self._object(request)
            name = body.get("name")
            if name is None or name == "":
                rows = await self._db(self.ai_store.list_sessions, _GATE_PRINCIPAL)
                used = {row["name"] for row in rows}
                index = len(rows) + 1
                while f"会话{index}" in used:
                    index += 1
                name = f"会话{index}"
            if not isinstance(name, str):
                raise HTTPException(status_code=400, detail="name 格式无效")
            try:
                name = _check_name(name)
                async with self.ai_config_lock:
                    chosen = model_catalog.default_selection(self.cfg.ai)
                    async with self.ai_write_lock:
                        row = await self._db(self.ai_store.create, _GATE_PRINCIPAL, name)
                        await self._db(self.ai_store.set_overrides, row["id"], chosen)
                        await self._db(self.ai_store.set_current, _GATE_PRINCIPAL, row["id"])
                        row = await self._db(self.ai_store.get, row["id"])
            except (ValueError, NameTaken):
                raise HTTPException(status_code=409, detail="会话名称无效或已存在") from None
            return {"ok": True, "item": self._item(row)}

        @app.get("/gate/api/ai/sessions/{sid}", dependencies=[AUTH])
        async def ai_session_get(sid: int) -> dict[str, Any]:
            row = await self._owned_session(sid)
            history = await self._db(self.ai_store.history_detail, sid, 500)
            effective, _extra = self._effective(row)
            return {
                "item": self._item(row),
                "history": _redact(history, _private_values(self.cfg.ai, endpoints=True)),
                "effective": _redact(effective, _private_values(self.cfg.ai, endpoints=True)),
            }

        @app.patch("/gate/api/ai/sessions/{sid}", dependencies=[AUTH])
        async def ai_session_patch(sid: int, request: Request) -> dict[str, Any]:
            body = await self._object(request)
            if not body or set(body) - {"name", "preset", "overrides"}:
                raise HTTPException(status_code=400, detail="会话修改字段无效")
            lock = self.ai_session_locks.setdefault(sid, asyncio.Lock())
            async with lock:
                row = await self._owned_session(sid)
                if sid in self.ai_busy:
                    raise HTTPException(status_code=409, detail="会话正在生成回答")
                async with self.ai_write_lock:
                    if "name" in body:
                        if not isinstance(body["name"], str):
                            raise HTTPException(status_code=400, detail="name 格式无效")
                        try:
                            await self._db(self.ai_store.rename, sid, _check_name(body["name"]))
                        except (ValueError, NameTaken):
                            raise HTTPException(status_code=409, detail="会话名称无效或已存在") from None
                    if "preset" in body:
                        preset = body["preset"]
                        if preset is None:
                            preset = ""
                        if not isinstance(preset, str) or (preset and preset not in self.presets):
                            raise HTTPException(status_code=400, detail="preset 不存在")
                        await self._db(self.ai_store.set_preset, sid, preset)
                    if "overrides" in body:
                        patch = body["overrides"]
                        if not isinstance(patch, dict):
                            raise HTTPException(status_code=400, detail="overrides 必须是对象")
                        merged = dict(row.get("overrides") or {})
                        for key, value in patch.items():
                            if key not in _OVERRIDE_KEYS:
                                raise HTTPException(status_code=400, detail="overrides 含不支持字段")
                            if value is None:
                                merged.pop(key, None)
                            else:
                                try:
                                    if key == "provider":
                                        parsed = model_catalog.provider_id(value)
                                    elif key == "model":
                                        parsed = model_catalog.model_id(value)
                                    else:
                                        parsed = _parse_value(key, str(value))
                                except (TypeError, ValueError):
                                    raise HTTPException(status_code=400, detail="overrides 值格式无效") from None
                                merged[key] = parsed
                        if {"provider", "model"} & set(patch) and "provider" in merged:
                            chosen = model_catalog.selection(self.cfg.ai, merged["provider"], str(merged.get("model") or ""))
                            if not chosen["configured"]:
                                model_catalog.invalid("所选服务或模型不可用，请选择已有模型")
                        await self._db(self.ai_store.set_overrides, sid, merged)
                    updated = await self._db(self.ai_store.get, sid)
            return {"ok": True, "item": self._item(updated)}

        @app.delete("/gate/api/ai/sessions/{sid}", dependencies=[AUTH])
        async def ai_session_delete(sid: int) -> dict[str, Any]:
            lock = self.ai_session_locks.setdefault(sid, asyncio.Lock())
            async with lock:
                row = await self._owned_session(sid)
                if sid in self.ai_busy:
                    raise HTTPException(status_code=409, detail="会话正在生成回答")
                async with self.ai_write_lock:
                    current = await self._db(self.ai_store.current, _GATE_PRINCIPAL)
                    await self._db(self.ai_store.delete, sid)
                    if current and int(current["id"]) == sid:
                        remaining = await self._db(self.ai_store.list_sessions, _GATE_PRINCIPAL)
                        if remaining:
                            newest = max(remaining, key=lambda item: item.get("updated_at") or 0)
                            await self._db(self.ai_store.set_current, _GATE_PRINCIPAL, newest["id"])
            return {"ok": True}

        @app.post("/gate/api/ai/sessions/{sid}/clear", dependencies=[AUTH])
        async def ai_session_clear(sid: int) -> dict[str, bool]:
            lock = self.ai_session_locks.setdefault(sid, asyncio.Lock())
            async with lock:
                await self._owned_session(sid)
                if sid in self.ai_busy:
                    raise HTTPException(status_code=409, detail="会话正在生成回答")
                await self._db(self.ai_store.clear, sid)
            return {"ok": True}

        @app.post("/gate/api/ai/sessions/{sid}/stream", dependencies=[AUTH])
        async def ai_session_stream(sid: int, request: Request):
            body = await self._object(request)
            if set(body) - {"text", "thinking", "search"}:
                raise HTTPException(status_code=400, detail="流式请求字段无效")
            text = body.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 4000:
                raise HTTPException(status_code=400, detail="text 必须为 1 到 4000 个字符")
            thinking, search = body.get("thinking", False), body.get("search", False)
            if type(thinking) is not bool or type(search) is not bool:
                raise HTTPException(status_code=400, detail="thinking 和 search 必须为布尔值")
            lock = self.ai_session_locks.setdefault(sid, asyncio.Lock())
            async with lock:
                await self._owned_session(sid)
                if sid in self.ai_busy:
                    raise HTTPException(status_code=409, detail="会话正在生成回答")
                if not self.cfg.ai.enabled:
                    raise HTTPException(status_code=503, detail="AI 已停用")
                self.ai_busy.add(sid)
                reservation = object()
                self.ai_stream_reservations[sid] = reservation

            def release() -> None:
                # A late response finalizer must not release a newer request.
                if self.ai_stream_reservations.get(sid) is reservation:
                    self.ai_stream_reservations.pop(sid, None)
                    self.ai_busy.discard(sid)

            try:
                # Freeze this turn's configuration. A settings save may replace the
                # shared client without changing an already running request.
                async with self.ai_config_lock:
                    row = await self._owned_session(sid)
                    effective, extra = self._effective(row, search=search)
                    if not self.cfg.ai.enabled or not effective["configured"]:
                        raise HTTPException(status_code=503, detail="当前服务或模型不可用，请在模型设置中重新选择")
                    if search and not (effective["search_configured"] or any(
                            key in extra for key in ("_deepseek_web", "web_search_options", "tools", "enable_search", "search"))):
                        raise HTTPException(status_code=503, detail="尚未配置联网工具，请先在设置中配置")
                    extra["thinking"] = {"type": "enabled" if thinking else "disabled"}
                    history = await self._db(self.ai_store.history, sid,
                                             max(0, int(effective.get("history_turns") or 0)))
                    messages = [{"role": "system", "content": system_prompt(str(effective.get("system") or ""))},
                                *history, {"role": "user", "content": text.strip()}]
                    provider = self._request_client(effective, session_id=str(row["id"]))
                    redactions = self._request_redactions(provider)
                    params = {"model": effective["model"], "temperature": effective.get("temperature"),
                              "top_p": effective.get("top_p"), "max_tokens": effective.get("max_tokens"),
                              "extra_body": extra}
                self._auth(request)
                self.ai_counters["requests"] += 1
                return ClosingSSE(
                    self._stream_response(sid, request, text.strip(), thinking, search, provider, messages, params, release, redactions),
                    release=release,
                    media_type="text/event-stream",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no",
                             "X-Content-Type-Options": "nosniff"},
                )
            except BaseException:
                release()
                raise

        @app.post("/gate/api/ai/sessions/{sid}/messages", dependencies=[AUTH])
        async def ai_session_message(sid: int, request: Request) -> dict[str, Any]:
            body = await self._object(request)
            text = body.get("text")
            if not isinstance(text, str) or not text.strip() or len(text) > 4000:
                raise HTTPException(status_code=400, detail="text 必须为 1 到 4000 个字符")
            search = body.get("search")
            thinking = body.get("thinking")
            if (search is not None and type(search) is not bool) or (thinking is not None and type(thinking) is not bool):
                raise HTTPException(status_code=400, detail="thinking 和 search 必须为布尔值")
            lock = self.ai_session_locks.setdefault(sid, asyncio.Lock())
            async with lock:
                await self._owned_session(sid)
                if sid in self.ai_busy:
                    raise HTTPException(status_code=409, detail="会话正在生成回答")
                if not self.cfg.ai.enabled:
                    raise HTTPException(status_code=503, detail="AI 已停用")
                self.ai_busy.add(sid)
            try:
                async with self.ai_config_lock:
                    row = await self._owned_session(sid)
                    effective, extra = self._effective(row, search=search)
                    if not self.cfg.ai.enabled or not effective["configured"]:
                        raise HTTPException(status_code=503, detail="当前服务或模型不可用，请在模型设置中重新选择")
                    if search and not (effective["search_configured"] or any(
                            key in extra for key in ("_deepseek_web", "web_search_options", "tools", "enable_search", "search"))):
                        raise HTTPException(status_code=503, detail="当前服务尚未配置联网工具")
                    if thinking is not None:
                        extra["thinking"] = {"type": "enabled" if thinking else "disabled"}
                    history = await self._db(self.ai_store.history, sid, max(0, int(effective.get("history_turns") or 0)))
                    messages = [{"role": "system", "content": system_prompt(str(effective.get("system") or ""))},
                                *history, {"role": "user", "content": text.strip()}]
                    provider = self._request_client(effective, session_id=str(row["id"]))
                    redactions = self._request_redactions(provider)
                    params = {"model": effective["model"], "temperature": effective.get("temperature"),
                              "top_p": effective.get("top_p"), "max_tokens": effective.get("max_tokens"), "extra_body": extra}
                self._auth(request)
                self.ai_counters["requests"] += 1
                answer = await provider.complete(messages, **params)
                if not isinstance(answer, str) or not answer.strip():
                    raise AiError("空回答")
                answer = _redact(answer, redactions)
                async with lock:
                    self._auth(request)
                    if await self._disconnected(request):
                        raise HTTPException(status_code=499, detail="请求已断开")
                    await self._db(self.ai_store.append_pair, sid, _redact(text.strip(), redactions), answer)
                    updated = await self._db(self.ai_store.get, sid)
                self.ai_counters["answered"] += 1
                return {"ok": True, "answer": answer, "item": self._item(updated)}
            except AiError as exc:
                self.ai_counters["failed"] += 1
                match = re.search(r"(?:返回|HTTP)\s*([45][0-9]{2})", str(exc))
                detail = f"AI 接口返回 {match.group(1)}，请检查模型与开关支持情况" if match else "AI 请求失败，请稍后重试"
                raise HTTPException(status_code=502, detail=detail) from None
            except HTTPException:
                raise
            except Exception as exc:
                self.ai_counters["failed"] += 1
                log.error("Gate AI request failed (%s)", type(exc).__name__)
                raise HTTPException(status_code=502, detail="AI 请求失败，请稍后重试") from None
            finally:
                self.ai_busy.discard(sid)

        async def shutdown_gate() -> None:
            await self.close()

        self.ctx.on_shutdown.append(shutdown_gate)
        self.app.state.gate = self


def setup(ctx: PluginCtx) -> None:
    """Install the private Gate API and public login shell."""
    if getattr(ctx.app.state, "ai_plugin", None) is None:
        from ..ai import setup as setup_ai
        setup_ai(ctx)
    GateService(ctx).register()
