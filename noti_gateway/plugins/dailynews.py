"""每日新闻插件（dailynews）：定时抓取 RSS/Atom，去重后推送 QQ。

流程（cron 固定按东八区解释，由框架 Scheduler 触发）：

1. 并发抓取 config.yaml 里 dailynews.sources 的固定 RSS/Atom 源（不搜索、不调模型）；
2. 解析标题/链接/发布时间，按链接（其次 guid、标题）去重；
3. 丢弃超过 max_age_hours 的旧条目，取最新 max_items 条，跳过已推送过的；
4. 可选 summary=true 时调用已配置的 AI 模型生成简短摘要（默认关闭，纯 RSS 模式不调模型）；
5. 经 Dispatcher.submit 投递 Notification（source=dailynews.source，默认 news），
   由 routes 决定发到哪些 QQ 目标；只有投递成功后才把条目标记为已推送。

去重状态落盘 data_dir/seen.json（原子替换），失败不标记，下一轮会重试。
本插件不持有 QQ 连接、不发 QQ API、不读运行时密钥；摘要复用网关已有的 AI 客户端。
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from ..config import DailynewsCfg
from ..dispatcher import SubmitError
from ..models import Notification
from . import PluginMeta
from ._cards import card_line, two_heading_card
from ._cron import TZ_CN, cron_next

log = logging.getLogger("noti.dailynews")

META = PluginMeta(name="dailynews", desc="每日新闻：RSS/Atom 定时抓取、去重并推送 QQ",
                  version="1.0.0")

MAX_FEED_BYTES = 2 * 1024 * 1024
MAX_TITLE = 120
MAX_SUMMARY_CHARS = 500
SEEN_KEEP_DAYS = 30
SEEN_MAX_ENTRIES = 5000
_TAG = re.compile(r"<[^>]+>")


# --------------------------------------------------------------------------
# 文本与时间
# --------------------------------------------------------------------------
def clean_text(value: Any, limit: int = 500) -> str:
    """HTML 片段 -> 单行纯文本；不保留标签与多余空白。"""
    text = html.unescape(str(value or ""))
    text = _TAG.sub(" ", text)
    text = " ".join(text.split())
    return text[:limit]


def safe_url(url: Any) -> str:
    """日志用：去掉查询串，避免把 feed token 写进日志。"""
    return str(url or "").split("?", 1)[0]


def parse_time(value: Any) -> float | None:
    """RSS 的 RFC822 或 Atom 的 ISO8601 -> 秒级时间戳；解析不了返回 None。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ_CN)
            return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ_CN)
        return dt.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


# --------------------------------------------------------------------------
# RSS / Atom 解析
# --------------------------------------------------------------------------
def _local(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1].lower()


def _children(node: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(node) if _local(child.tag) == name]


def _child_text(node: ET.Element, name: str) -> str:
    for child in _children(node, name):
        if child.text:
            return str(child.text).strip()
        href = child.get("href")
        if href:
            return href.strip()
    return ""


def _entry_link(node: ET.Element) -> str:
    """RSS 的 <link> 文本或 Atom 的 <link href>；优先 rel=alternate。"""
    links = _children(node, "link")
    for want_alternate in (True, False):
        for child in links:
            rel = (child.get("rel") or "alternate").lower()
            if want_alternate and rel != "alternate":
                continue
            value = (child.text or "").strip() or (child.get("href") or "").strip()
            if value:
                return value
    return ""


def _entry(node: ET.Element, source_url: str) -> dict[str, Any] | None:
    title = clean_text(_child_text(node, "title"), MAX_TITLE)
    link = _entry_link(node) or _child_text(node, "guid")
    guid = _child_text(node, "guid") or _child_text(node, "id")
    published = parse_time(_child_text(node, "pubdate") or _child_text(node, "published")
                           or _child_text(node, "updated") or _child_text(node, "date"))
    summary = clean_text(_child_text(node, "description") or _child_text(node, "summary")
                         or _child_text(node, "content"), 500)
    identity = link or guid or title
    if not identity:
        return None
    if not link and identity.startswith(("http://", "https://")):
        link = identity
    return {"id": identity, "title": title or identity, "link": link,
            "summary": summary, "published": published, "source": source_url}


def parse_feed(data: bytes, source_url: str) -> list[dict[str, Any]]:
    """RSS 2.0 / Atom -> 条目列表；XML 不合法时抛 ValueError。"""
    if b"<!entity" in data.lower():
        raise ValueError("拒绝包含实体声明的 XML")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as error:
        raise ValueError(f"XML 解析失败: {error}") from None
    kind = _local(root.tag)
    if kind == "rss":
        entries: list[ET.Element] = []
        for channel in _children(root, "channel") or [root]:
            entries.extend(_children(channel, "item"))
    elif kind == "feed":
        entries = _children(root, "entry")
    else:
        # 兼容没有 rss 包裹的裸 channel，以及其他带 <item> 的方言
        entries = [node for node in root.iter() if _local(node.tag) in ("item", "entry")]
    items = []
    seen: set[str] = set()
    for node in entries:
        item = _entry(node, source_url)
        if item is None or item["id"] in seen:
            continue
        seen.add(item["id"])
        items.append(item)
    return items


# --------------------------------------------------------------------------
# 去重状态
# --------------------------------------------------------------------------
class SeenStore:
    """已推送条目 id -> 时间戳；JSON 落盘，原子替换，重启不重复推送。"""

    def __init__(self, path: Path, keep_days: int = SEEN_KEEP_DAYS) -> None:
        self.path = path
        self.keep_days = keep_days
        self._seen: dict[str, float] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("seen"), dict):
            log.warning("dailynews 去重状态格式不正确，按空状态启动: %s", self.path)
            return
        now = time.time()
        for key, value in raw["seen"].items():
            try:
                stamp = float(value)
            except (TypeError, ValueError):
                continue
            if now - stamp <= self.keep_days * 86400 and isinstance(key, str) and key:
                self._seen[key] = stamp

    def has(self, identity: str) -> bool:
        return identity in self._seen

    def __len__(self) -> int:
        return len(self._seen)

    def mark(self, identities: list[str]) -> None:
        now = time.time()
        cutoff = now - self.keep_days * 86400
        self._seen = {key: stamp for key, stamp in self._seen.items() if stamp >= cutoff}
        for identity in identities:
            self._seen[identity] = now
        if len(self._seen) > SEEN_MAX_ENTRIES:
            newest = sorted(self._seen.items(), key=lambda row: row[1], reverse=True)[:SEEN_MAX_ENTRIES]
            self._seen = dict(newest)
        self._save()

    def _save(self) -> None:
        payload = json.dumps({"version": 1, "seen": self._seen}, ensure_ascii=False).encode("utf-8")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(self.path.name + ".tmp")
            with temporary.open("wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
        except OSError:
            log.exception("dailynews 去重状态写入失败: %s", self.path)
            try:
                self.path.with_name(self.path.name + ".tmp").unlink(missing_ok=True)
            except OSError:
                pass


# --------------------------------------------------------------------------
# 插件主体
# --------------------------------------------------------------------------
class DailyNews:
    """抓取 -> 去重 -> 可选摘要 -> 投递；同一时刻只允许一轮。"""

    def __init__(self, ctx: Any, cfg: DailynewsCfg) -> None:
        self.ctx = ctx
        self.cfg = cfg
        self.data_dir = Path(cfg.data_dir)
        self.seen = SeenStore(self.data_dir / "seen.json")
        self._lock = asyncio.Lock()
        self._fetch_sem = asyncio.Semaphore(5)
        self.last_run = 0.0
        self.last_error = ""
        self.last_count = 0
        self.sent = 0

    # ---------------- 生命周期 ----------------
    def start(self) -> None:
        try:
            cron_next(self.cfg.schedule, time.time())  # 启动即校验，错误配置不拖到首次触发
        except ValueError as error:
            log.error("dailynews 的 schedule 非法，插件不启动: %r (%s)", self.cfg.schedule, error)
            return
        self.ctx.schedule("dailynews", self.run, cron=self.cfg.schedule)
        self.ctx.health_providers["dailynews"] = self.health
        self.ctx.stats_providers["dailynews"] = self.info
        log.info("dailynews 已启用 schedule=%r sources=%d summary=%s",
                 self.cfg.schedule, len(self.cfg.sources), self.cfg.summary)

    def health(self) -> bool:
        return not self.last_error

    def info(self) -> dict[str, Any]:
        return {
            "sources": len(self.cfg.sources),
            "last_run": int(self.last_run),
            "last_count": self.last_count,
            "last_error": self.last_error,
            "sent": self.sent,
            "tracked": len(self.seen),
        }

    # ---------------- 抓取 ----------------
    async def _fetch_source(self, url: str) -> list[dict[str, Any]]:
        if not str(url).startswith(("http://", "https://")):
            log.warning("dailynews 源不是 http(s) 地址，已跳过: %s", safe_url(url))
            return []
        headers = {"User-Agent": "Mozilla/5.0 (NotiGateway dailynews)",
                   "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"}
        try:
            async with self._fetch_sem:
                async with self.ctx.client.stream(
                    "GET", url, timeout=self.cfg.request_timeout,
                    follow_redirects=True, headers=headers,
                ) as response:
                    if response.status_code != 200:
                        log.warning("dailynews 源返回 %s: %s", response.status_code, safe_url(url))
                        return []
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_FEED_BYTES:
                            log.warning("dailynews 源超过 %d 字节，已跳过: %s", MAX_FEED_BYTES, safe_url(url))
                            return []
                        chunks.append(chunk)
                    data = b"".join(chunks)
        except Exception as error:  # noqa: BLE001 单个源失败不影响其他源
            log.warning("dailynews 源抓取失败 %s: %r", safe_url(url), error)
            return []
        try:
            return parse_feed(data, url)
        except ValueError as error:
            log.warning("dailynews 源解析失败 %s: %s", safe_url(url), error)
            return []

    async def collect(self) -> list[dict[str, Any]]:
        """抓取全部源，按 id 去重（保留发布时间较新的一份），过滤过旧条目。"""
        results = await asyncio.gather(
            *(self._fetch_source(url) for url in self.cfg.sources), return_exceptions=True)
        merged: dict[str, dict[str, Any]] = {}
        for result in results:
            if isinstance(result, BaseException):
                log.warning("dailynews 源抓取异常: %r", result)
                continue
            for item in result:
                previous = merged.get(item["id"])
                if previous is None or (item.get("published") or 0) > (previous.get("published") or 0):
                    merged[item["id"]] = item
        cutoff = time.time() - max(0, self.cfg.max_age_hours) * 3600
        return [item for item in merged.values()
                if item.get("published") is None or item["published"] >= cutoff]

    # ---------------- 摘要与投递 ----------------
    async def _summarize(self, items: list[dict[str, Any]]) -> str | None:
        """可选摘要：复用已配置的 AI 客户端；任何失败都回退到原文列表。"""
        ai_cfg = self.ctx.cfg.ai
        model = str(getattr(ai_cfg, "model", "") or "").strip()
        if not model:
            log.info("dailynews.summary 已开启，但未配置 ai.model，跳过摘要")
            return None
        state = getattr(getattr(self.ctx, "app", None), "state", None)
        ai_plugin = getattr(state, "ai_plugin", None) if state is not None else None
        client = getattr(ai_plugin, "client", None)
        if client is None:
            if not str(getattr(ai_cfg, "api_base", "") or "").strip():
                log.info("dailynews.summary 已开启，但 AI 接口未配置，跳过摘要")
                return None
            from .ai.provider import ChatClient

            client = ChatClient(self.ctx.client, ai_cfg.api_base, ai_cfg.api_key, ai_cfg.timeout,
                                protocol=getattr(ai_cfg, "protocol", "chat"))
        listing = "\n".join(f"- {item['title']}" for item in items)
        messages = [
            {"role": "system", "content": "你是新闻编辑。只根据给出的标题写一段简短中文日报，"
                                        "不编造标题里没有的事实，不使用 Markdown 标题。"},
            {"role": "user", "content": f"今天的新闻标题：\n{listing}\n\n请用 3-5 句话概括主要看点。"},
        ]
        try:
            answer = await client.complete(messages, model=model, temperature=0.3, max_tokens=400)
        except Exception:  # noqa: BLE001 摘要失败不能影响新闻投递
            log.exception("dailynews 摘要生成失败，回退原文列表")
            return None
        text = clean_text(answer, MAX_SUMMARY_CHARS)
        return text or None

    def compose(self, items: list[dict[str, Any]], summary: str | None) -> tuple[str, str]:
        """-> (纯文本兜底, Markdown 卡片)。"""
        stamp = datetime.now(TZ_CN).strftime("%m-%d")
        lines = []
        if summary:
            lines.append(summary)
            lines.append("")
        for index, item in enumerate(items, 1):
            title = card_line(item["title"], MAX_TITLE)
            lines.append(f"{index}. {title}")
            if item.get("link"):
                lines.append(item["link"])
        body = "\n".join(lines)
        card = two_heading_card("📰", "每日新闻", "🗓", f"{stamp} · {len(items)} 条", body)
        plain = f"📰 每日新闻 {stamp}（{len(items)} 条）\n\n{body}"
        return plain, card

    async def _send(self, plain: str, card: str, count: int) -> bool:
        notification = Notification(
            source=self.cfg.source, level="info", title=self.cfg.title, body=plain,
            markdown={"content": card}, meta={"via": "dailynews", "items": count},
        )
        try:
            result = await self.ctx.disp.submit(notification, wait=False, dedup=False)
        except SubmitError as error:
            self.last_error = "submit:" + type(error).__name__
            log.warning("dailynews 投递失败（下一轮重试）: %s", error)
            return False
        if (result or {}).get("queued") is False:
            self.last_error = "filtered" if result.get("filtered") else "not-queued"
            log.warning("dailynews 未入队（下一轮重试）: %s",
                        {key: result.get(key) for key in ("filtered", "suppressed", "reason") if result.get(key)})
            return False
        return True

    async def run(self) -> None:
        async with self._lock:
            self.last_run = time.time()
            try:
                candidates = [item for item in await self.collect() if not self.seen.has(item["id"])]
                candidates.sort(key=lambda item: (item.get("published") or 0), reverse=True)
                picked = candidates[: max(1, self.cfg.max_items)]
                self.last_count = len(picked)
                if not picked:
                    self.last_error = ""
                    log.info("dailynews 本轮没有新条目")
                    return
                summary = await self._summarize(picked) if self.cfg.summary else None
                plain, card = self.compose(picked, summary)
                if await self._send(plain, card, len(picked)):
                    self.seen.mark([item["id"] for item in picked])
                    self.sent += 1
                    self.last_error = ""
                    log.info("dailynews 已推送 %d 条（摘要=%s）", len(picked), bool(summary))
            except Exception as error:  # noqa: BLE001 定时任务异常不能拖垮调度器
                self.last_error = type(error).__name__
                log.exception("dailynews 本轮失败")


def setup(ctx: Any) -> None:
    """注册每日新闻：校验配置并挂到框架定时任务服务。"""
    cfg: DailynewsCfg = ctx.cfg.dailynews
    if not cfg.enabled:
        log.info("dailynews 插件未启用（dailynews.enabled=false）")
        return
    if not cfg.sources:
        log.error("dailynews 已启用但 sources 为空，插件不启动")
        return
    DailyNews(ctx, cfg).start()
