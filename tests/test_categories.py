"""层级分类：agent 按工具细化，``agent/*`` 前缀过滤。

用法：python -m pytest -q tests/test_categories.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway.cards import category_matches, derive_category  # noqa: E402


def test_agent_is_refined_by_tool() -> None:
    assert derive_category("dsh") == "agent/dsh"
    assert derive_category("zcode") == "agent/zcode"
    assert derive_category("dsh:web") == "agent/dsh"
    assert derive_category("opencode") == "agent/opencode"


def test_non_agent_unchanged() -> None:
    assert derive_category("qq") == "qq"
    assert derive_category("remind") == "reminder"
    assert derive_category("watchdog") == "alarm"
    assert derive_category("mystery") == "other"
    assert derive_category("x", explicit="agent") == "agent/x"
    assert derive_category("x", explicit="CI") == "ci"


def test_prefix_matching() -> None:
    assert category_matches("agent/dsh", [])  # 空 = 全放行
    assert category_matches("agent/dsh", ["agent/*"])
    assert category_matches("agent/zcode", ["agent/*"])
    assert category_matches("agent/dsh", ["agent/dsh", "qq"])
    assert not category_matches("agent/dsh", ["qq"])
    assert not category_matches("qq", ["agent/*"])


def test_catalog_is_owned_by_gateway() -> None:
    from noti_gateway.cards import category_catalog

    catalog = category_catalog({"custom": "agent"})
    ids = [item["id"] for item in catalog]
    # 基类齐全，且 agent 子类按来源展开
    for base in ("agent", "qq", "ci", "alarm", "reminder", "system", "other"):
        assert base in ids
    assert "agent/dsh" in ids
    assert "agent/custom" in ids
    # 顺序稳定且每个条目都有展示名
    assert ids == [item["id"] for item in category_catalog({"custom": "agent"})]
    assert all(item["label"] for item in catalog)
    # 子类排在基类之后、按 order 有序
    orders = [item["order"] for item in catalog]
    assert orders == sorted(orders)
    assert catalog[0]["id"] == "agent"
