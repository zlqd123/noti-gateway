"""Pure validation and selection for Gate's OpenAI-compatible model catalog.

This module never reads configuration files, probes endpoints, or performs I/O.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any
from urllib.parse import urlsplit

from fastapi import HTTPException

LEGACY = "legacy"
PROTOCOLS = ("chat", "response", "oc-response")
PROVIDER_ID = re.compile(r"^[a-z0-9_-]{1,32}$")
MAX_PROVIDERS = 32
MAX_MODELS = 100
MAX_CATALOG_BYTES = 1024 * 1024


def invalid(message: str = "模型服务配置格式无效") -> None:
    raise HTTPException(status_code=400, detail=message)


def provider_id(value: Any, *, legacy: bool = True) -> str:
    if not isinstance(value, str) or not PROVIDER_ID.fullmatch(value) or (not legacy and value == LEGACY):
        invalid("服务标识必须为 1 到 32 位小写字母、数字、连字符或下划线，且不能使用保留标识")
    return value


def model_id(value: Any, *, empty: bool = False) -> str:
    if (not isinstance(value, str) or len(value) > 200 or (not empty and not value)
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value)):
        invalid("模型标识必须为 1 到 200 个非空白字符")
    return value


def api_base(value: Any, *, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 1000:
        invalid("API 地址格式无效")
    value = value.strip().rstrip("/")
    if empty and not value:
        return ""
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme in ("http", "https") and parsed.hostname and parsed.netloc
                 and parsed.username is None and parsed.password is None
                 and not parsed.query and not parsed.fragment
                 and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in value))
        parsed.port  # Validate invalid/overflowing ports without echoing the URL.
    except ValueError:
        valid = False
    if not valid:
        invalid("API 地址须为不含凭据、查询参数或片段的 HTTP/HTTPS 地址")
    return value


def model_list(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_MODELS:
        invalid(f"每个服务需要 1 到 {MAX_MODELS} 个模型")
    result = []
    seen = set()
    for row in value:
        if not isinstance(row, dict) or set(row) - {"id", "name"}:
            invalid("模型字段只支持 id 和 name")
        mid = model_id(row.get("id"))
        name = row.get("name", mid)
        if not isinstance(name, str) or not name.strip() or len(name) > 80 or any(ord(c) < 32 for c in name):
            invalid("模型名称必须为 1 到 80 个字符")
        if mid in seen:
            invalid("同一服务不能重复添加模型")
        seen.add(mid)
        result.append({"id": mid, "name": name.strip()})
    return result


def search_body(value: Any) -> dict[str, Any]:
    try:
        valid = isinstance(value, dict) and len(json.dumps(value, ensure_ascii=False, allow_nan=False)) <= 32768
    except (ValueError, TypeError, RecursionError):
        valid = False
    if not valid:
        invalid("search_body 必须为不超过 32KB 的 JSON 对象")
    return copy.deepcopy(value)


def protocol(value: Any) -> str:
    if not isinstance(value, str) or value not in PROTOCOLS:
        invalid("protocol 仅支持 chat、response 或 oc-response")
    return value


def provider_patch(body: dict[str, Any], *, create: bool = False, legacy: bool = False) -> dict[str, Any]:
    allowed = {"name", "api_base", "api_key", "clear_api_key", "models", "search_body", "protocol"}
    if create:
        allowed = (allowed | {"id"}) - {"clear_api_key"}
    if set(body) - allowed or (create and not {"id", "name", "api_base", "models"} <= set(body)):
        invalid("模型服务包含不支持或缺少的字段")
    updates: dict[str, Any] = {}
    if "protocol" in body or create:
        updates["protocol"] = protocol(body.get("protocol", "chat"))
    if "id" in body:
        updates["id"] = provider_id(body["id"], legacy=False)
    if "name" in body:
        value = body["name"]
        if not isinstance(value, str) or not value.strip() or len(value) > 80 or any(ord(c) < 32 for c in value):
            invalid("服务名称必须为 1 到 80 个字符")
        updates["name"] = value.strip()
    if "api_base" in body:
        updates["api_base"] = api_base(body["api_base"], empty=legacy)
    if "models" in body:
        updates["models"] = model_list(body["models"])
    if "search_body" in body:
        updates["search_body"] = search_body(body["search_body"])
    if "clear_api_key" in body and type(body["clear_api_key"]) is not bool:
        invalid("clear_api_key 必须为布尔值")
    if "api_key" in body:
        key = body["api_key"]
        if not isinstance(key, str) or len(key) > 4096 or any(ord(ch) < 32 or ord(ch) == 127 for ch in key):
            invalid("API 密钥格式无效")
        key = key.strip()
        if key == "[已隐藏]":
            invalid("API 密钥为只写字段，请留空以保留")
        if key:
            if body.get("clear_api_key"):
                invalid("不能同时设置和清除 API 密钥")
            updates["api_key"] = key
    if body.get("clear_api_key"):
        updates["api_key"] = ""
    return updates


def managed(cfg: Any) -> dict[str, dict[str, Any]]:
    value = getattr(cfg, "providers", None)
    if not isinstance(value, dict):
        return {}
    return {pid: item for pid, item in value.items()
            if isinstance(pid, str) and pid != LEGACY and PROVIDER_ID.fullmatch(pid) and isinstance(item, dict)}


def display_models(value: Any) -> list[dict[str, str]]:
    result = []
    seen = set()
    for row in value if isinstance(value, list) else []:
        if not isinstance(row, dict):
            continue
        mid, name = row.get("id"), row.get("name")
        try:
            model_id(mid)
        except HTTPException:
            continue
        if mid not in seen:
            result.append({"id": mid, "name": str(name or mid)[:80]})
            seen.add(mid)
    return result


def spec(cfg: Any, pid: str) -> dict[str, Any] | None:
    if pid == LEGACY:
        models = display_models(getattr(cfg, "legacy_models", []))
        current = str(cfg.model or "")
        if current and current not in {row["id"] for row in models}:
            models.append({"id": current, "name": current[:80]})
        return {"name": str(getattr(cfg, "legacy_name", "") or "现有连接"), "api_base": cfg.api_base, "api_key": cfg.api_key,
                "models": models, "search_body": cfg.search_body or {}, "protocol": getattr(cfg, "protocol", "chat")}
    raw = managed(cfg).get(pid)
    return {**raw, "protocol": raw.get("protocol", "chat")} if raw is not None else None


def default_selection(cfg: Any) -> dict[str, str]:
    provider = getattr(cfg, "default_provider", "")
    model = getattr(cfg, "default_model", "")
    if provider or model:
        return {"provider": str(provider or ""), "model": str(model or "")}
    return {"provider": LEGACY, "model": str(cfg.model or "")}


def selection(cfg: Any, pid: str, mid: str, *, custom_legacy: bool = False) -> dict[str, Any]:
    raw = spec(cfg, pid)
    models = display_models(raw.get("models")) if raw else []
    chosen = next((row for row in models if row["id"] == mid), None)
    selected_protocol = raw.get("protocol", "chat") if raw else "chat"
    try:
        protocol(selected_protocol)
        valid_model = bool(model_id(mid)) and (chosen is not None or (pid == LEGACY and custom_legacy))
        endpoint = api_base(raw.get("api_base", "")) if raw else ""
    except HTTPException:
        valid_model, endpoint = False, ""
    return {"provider": pid, "provider_name": str(raw.get("name") or pid) if raw else pid,
            "model": mid, "model_name": chosen["name"] if chosen else mid, "protocol": selected_protocol,
            "configured": bool(raw is not None and valid_model and endpoint),
            "search_configured": bool(raw and isinstance(raw.get("search_body"), dict) and raw["search_body"])}


def catalog(cfg: Any, *, writable: bool) -> dict[str, Any]:
    items = []
    for pid in [LEGACY, *managed(cfg)]:
        raw = spec(cfg, pid) or {}
        try:
            endpoint = api_base(raw.get("api_base", ""), empty=True)
        except HTTPException:
            endpoint = ""  # Old hand-edited URLs must never disclose embedded credentials.
        items.append({"id": pid, "name": str(raw.get("name") or pid), "api_base": endpoint,
                      "protocol": raw.get("protocol", "chat"),
                      "configured": any(selection(cfg, pid, row["id"])["configured"]
                                        for row in display_models(raw.get("models"))),
                      "api_key_set": bool(str(raw.get("api_key") or "").strip()),
                      "models": display_models(raw.get("models")),
                      "search_body": copy.deepcopy(raw.get("search_body") or {}), "legacy": pid == LEGACY})
    return {"items": items, "default": default_selection(cfg), "writable": bool(writable)}


def configured(cfg: Any) -> bool:
    return any(selection(cfg, pid, row["id"])["configured"]
               for pid in [LEGACY, *managed(cfg)] for row in display_models((spec(cfg, pid) or {}).get("models")))


def check_catalog_bounds(providers: dict[str, Any]) -> None:
    try:
        valid = len(providers) <= MAX_PROVIDERS and len(json.dumps(providers, ensure_ascii=False, allow_nan=False)) <= MAX_CATALOG_BYTES
    except (ValueError, TypeError, RecursionError):
        valid = False
    if not valid:
        invalid("服务目录超出数量或大小限制")
