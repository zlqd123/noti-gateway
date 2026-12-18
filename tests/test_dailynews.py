"""dailynews：RSS/Atom 解析、去重、时间过滤、可选摘要与投递失败重试。

全部离线：httpx.MockTransport 提供固定 feed，FakeDisp 只记录 Notification。
"""

from __future__ import annotations

import asyncio
import sys
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.config import AiCfg, DailynewsCfg  # noqa: E402
from noti_gateway.dispatcher import SubmitError  # noqa: E402
from noti_gateway.plugins import PluginCtx  # noqa: E402
from noti_gateway.plugins.dailynews import DailyNews, parse_feed  # noqa: E402


class FakeDisp:
    def __init__(self) -> None:
        self.items = []
        self.fail = False

    async def submit(self, n, wait=False, dedup=True):
        if self.fail:
            raise SubmitError(503, "offline")
        self.items.append(n)
        return {"queued": True, "event_id": n.event_id, "targets": ["qq:test"]}


class FakeAI:
    def __init__(self) -> None:
        self.calls = 0
        self.requests = []

    async def complete(self, messages, **params):
        self.calls += 1
        self.requests.append((messages, params))
        return "今天的新闻主要集中在示例主题，整体平稳。"


def rfc822(ts: float) -> str:
    return format_datetime(datetime.fromtimestamp(ts, timezone.utc))


def iso8601(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def feeds(now: float, tag: str = "") -> dict[str, bytes]:
    recent = now - 3600
    old = now - 10 * 86400
    base = f"https://news.example/{tag}".rstrip("/")
    rss = f"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Demo RSS</title>
  <item><title>Recent A</title><link>{base}/a</link><guid>a{tag}</guid>
    <pubDate>{rfc822(recent)}</pubDate><description>&lt;p&gt;Hello &amp;amp; A&lt;/p&gt;</description></item>
  <item><title>Old B</title><link>{base}/b</link><guid>b{tag}</guid>
    <pubDate>{rfc822(old)}</pubDate></item>
</channel></rss>""".encode()
    atom = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Demo Atom</title>
  <entry><title>Recent C</title><link href="{base}/c" rel="alternate"/>
    <id>tag:c{tag}</id><updated>{iso8601(recent + 60)}</updated><summary>Summary C</summary></entry>
  <entry><title>Duplicate A newer</title><link href="{base}/a"/>
    <id>tag:a2{tag}</id><updated>{iso8601(recent + 120)}</updated></entry>
</feed>""".encode()
    return {"https://feed.example/rss": rss, "https://feed.example/atom": atom}


def make_ctx(tmp_path: Path, client: httpx.AsyncClient, disp: FakeDisp) -> PluginCtx:
    return PluginCtx(
        app=SimpleNamespace(state=SimpleNamespace()),
        cfg=SimpleNamespace(
            dailynews=DailynewsCfg(),
            ai=AiCfg(model="demo-model", api_base="https://offline.invalid/v1", api_key="offline"),
        ),
        db_path=str(tmp_path / "test.db"), hub=None, client=client, disp=disp,
    )


async def scenario(tmp_path: Path) -> None:
    now = time.time()
    payloads = feeds(now)

    def upstream(request: httpx.Request) -> httpx.Response:
        data = payloads.get(str(request.url))
        return httpx.Response(200, content=data) if data else httpx.Response(404)

    client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    disp = FakeDisp()
    ctx = make_ctx(tmp_path, client, disp)
    cfg = DailynewsCfg(
        enabled=True, sources=list(payloads), data_dir=str(tmp_path / "data"),
        max_items=5, max_age_hours=48,
    )
    plugin = DailyNews(ctx, cfg)
    try:
        plugin.start()
        job = ctx.scheduler._jobs[0]
        assert job.name == "dailynews" and job.cron == cfg.schedule

        await plugin.run()
        assert len(disp.items) == 1, disp.items
        sent = disp.items[0]
        assert sent.source == "news" and sent.title == "每日新闻"
        assert "Duplicate A newer" in sent.body and "Recent C" in sent.body
        assert "Recent A" not in sent.body, "同一链接只保留较新的一份"
        assert "Old B" not in sent.body, "超过 max_age_hours 的条目不应推送"
        assert sent.body.count("https://news.example/a") == 1
        assert sent.markdown["content"].startswith("# 📰 每日新闻 🗓 ")

        # 已推送条目在下一轮去重
        await plugin.run()
        assert len(disp.items) == 1, "同一批条目不应重复推送"

        # 投递失败不标记已读，恢复后重试
        payloads = feeds(now + 7200, "2")
        disp.fail = True
        await plugin.run()
        assert len(disp.items) == 1 and plugin.last_error.startswith("submit:")
        disp.fail = False
        await plugin.run()
        assert len(disp.items) == 2, "投递成功后应补发失败的那批"

        # 可选摘要：默认不调模型，开启后用注入的 AI 客户端
        fake = FakeAI()
        ctx.app.state.ai_plugin = SimpleNamespace(client=fake)
        cfg.summary = True
        payloads = feeds(now + 14400, "3")
        await plugin.run()
        assert fake.calls == 1 and "今天的新闻主要集中在示例主题" in disp.items[-1].body
        assert fake.requests[0][1]["model"] == "demo-model"
    finally:
        await client.aclose()


def test_dailynews_offline_flow(tmp_path: Path) -> None:
    asyncio.run(scenario(tmp_path))


def test_parse_rss_and_atom_shapes(tmp_path: Path) -> None:
    now = time.time()
    for url, data in feeds(now).items():
        items = parse_feed(data, url)
        assert items and all(item["id"] and item["title"] for item in items)
    rss = parse_feed(feeds(now)["https://feed.example/rss"], "rss")
    assert rss[0]["summary"] == "Hello & A"
    atom = parse_feed(feeds(now)["https://feed.example/atom"], "atom")
    assert atom[0]["link"] == "https://news.example/c"
