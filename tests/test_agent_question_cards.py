"""Question display tests use source contracts and synthetic callbacks only."""
from copy import deepcopy

import pytest

from noti_gateway.models import Notification
from noti_gateway.plugins._question_cards import format_question_card


DSH = "提问：新通知发到哪里？\n选择发送范围\n（单选）\n**1.** 当前会话\n**2.** 全部会话"
ZCODE = "❓ **Zcode 提问（选择题 1/1）**  🕐 12:00:00\n\n**【Q1·单选】**新通知发到哪里？\n① 当前会话\n② 全部会话\n👉 点选项作答"
WORKBUDDY = "❓ **WorkBuddy 提问** · 🗂 通知工程\n🕐 12:00:00\n\n新通知发到哪里？\n\n点按钮选择，或点「✍️ 自定义回答」/ 直接回复消息"


def button(ident, label, data, *, kind=1, visited=None):
    return {"id": ident, "render_data": {"label": label, "visited_label": label if visited is None else visited, "style": 0},
            "action": {"type": kind, "data": data, "permission": {"type": 2}, "click_limit": 1},
            "token": "opaque-button-token"}


def keyboard(source="dsh", count=2, *, pen=True):
    if source == "dsh":
        main = [button(f"q_{i}", str(i + 1), f"aq:aq:abcdef01:{i}:opaque-token") for i in range(count)]
        custom = button("q_custom", "✍️ 自定义回答" if pen else "自定义回答", "aq:aq:abcdef01:c:opaque-token", visited="已选择")
    elif source == "zcode":
        main = [button(str(i), f"{i + 1} 选项", f"ans:rid123:0:Ym9keQ") for i in range(count)]
        custom = button("9", "✍️ 自定义回答" if pen else "自定义回答", "回答: Q1=", kind=2, visited="请输入")
    else:
        main = [button(str(i), f"选项{i + 1}", f"answer:选项{i + 1}") for i in range(count)]
        custom = button("custom", "✍️ 自定义回答" if pen else "自定义回答", "reply:", kind=2, visited="请输入")
    # Deliberately place custom first, then give the normal options in three columns.
    return {"id": "keyboard-wrapper", "content": {"extra": "preserved", "rows": [
        {"buttons": [custom]}, *[{"buttons": main[i:i + 3]} for i in range(0, len(main), 3)]
    ]}}


def make(source="dsh", content=DSH, *, raw=True, count=2, pen=True):
    md, kb = {"content": content, "opaque": "markdown-extra"}, keyboard(source.casefold(), count, pen=pen)
    kwargs = {"source": source, "title": "source title", "body": "source fallback", "ts": 0,
              "meta": {"qq_msg_id": "incoming-id", "qq_msg_seq": 4, "token": "outer-token"}}
    if raw:
        kwargs["raw_qq"] = {"msg_type": 2, "markdown": md, "keyboard": kb, "msg_id": "passive-id",
                            "msg_seq": 27, "event_id": "passive-event", "token": "opaque-raw-token",
                            "message_reference": {"message_id": "reference-id"}}
    else:
        kwargs.update(markdown=md, keyboard=kb)
    return Notification(**kwargs)


def parts(n):
    return (n.raw_qq["markdown"], n.raw_qq["keyboard"]) if n.raw_qq is not None else (n.markdown, n.keyboard)


def flatten(kb):
    return [b for row in kb["content"]["rows"] for b in row["buttons"]]


@pytest.mark.parametrize("raw", [True, False])
@pytest.mark.parametrize("source,content,emoji,display", [
    ("dsh", DSH, "🐋", "DSH"),
    ("dsh", DSH.replace("提问：", "Question: ", 1), "🐋", "DSH"),
    ("zcode", ZCODE, "🆉", "ZCode"),
    ("workbuddy", WORKBUDDY, "🟩", "WorkBuddy"),
])
def test_real_prefixes_both_envelopes_and_opaque_contract(source, content, emoji, display, raw):
    n = make(source, content, raw=raw)
    original_md, original_kb = parts(n)
    old_md, old_kb = deepcopy(original_md), deepcopy(original_kb)
    before = deepcopy(n.to_dict())
    old_buttons = {b["id"]: b for b in flatten(old_kb)}
    assert format_question_card(n, emoji, display)
    md, kb = parts(n)
    heading = "通知工程" if source == "workbuddy" else "新通知发到哪里？"
    assert md["content"].startswith(f"# {emoji} {display} ❓ 01-01 08:00\n\n# {heading}\n\n")
    assert [len(row["buttons"]) for row in kb["content"]["rows"]] == [2, 1]
    assert "✍️" in kb["content"]["rows"][-1]["buttons"][0]["render_data"]["label"]
    for b in flatten(kb):
        old = old_buttons[b["id"]]
        assert b["action"] == old["action"]
        assert b["token"] == old["token"]
        assert b["render_data"]["style"] == old["render_data"]["style"]
    assert md["opaque"] == "markdown-extra"
    assert kb["id"] == "keyboard-wrapper" and kb["content"]["extra"] == "preserved"
    assert original_md == old_md and original_kb == old_kb
    assert md is not original_md and kb is not original_kb
    for field in ("source", "title", "body", "meta", "ts", "event_id"):
        assert getattr(n, field) == before[field]
    if raw:
        for key in before["raw_qq"].keys() - {"markdown", "keyboard"}:
            assert n.raw_qq[key] == before["raw_qq"][key]
    if source == "dsh":
        assert "**1.** 当前会话" in md["content"] and "**2.** 全部会话" in md["content"]
        assert [b["render_data"]["label"] for b in flatten(kb)[:-1]] == ["当前会话", "全部会话"]
    if source == "zcode":
        assert "**【Q1·单选】**新通知发到哪里？\n① 当前会话\n② 全部会话\n👉 点选项作答" in md["content"]
    if source == "workbuddy":
        assert "\n\n# 通知工程\n\n" in md["content"] and "新通知发到哪里？" in md["content"]
        assert "12:00:00" not in md["content"]


@pytest.mark.parametrize("pen", [True, False])
@pytest.mark.parametrize("source,content", [("dsh", DSH), ("zcode", ZCODE), ("workbuddy", WORKBUDDY)])
def test_custom_label_and_visited_pen_exactly_once(source, content, pen):
    n = make(source, content, pen=pen)
    assert format_question_card(n, "X", source)
    b = flatten(parts(n)[1])[-1]
    for key in ("label", "visited_label"):
        assert b["render_data"][key].startswith("✍️ ")
        assert b["render_data"][key].count("✍") == 1
    frozen = deepcopy(n.to_dict())
    assert not format_question_card(n, "X", source)
    assert n.to_dict() == frozen


def test_number_labels_use_full_option_but_limit_button_to_fifteen_codepoints():
    full = "这是非常长的真实选项名称用于测试不丢正文🐋"
    n = make(content=DSH.replace("当前会话", full))
    assert format_question_card(n, "🐋", "DSH")
    md, kb = parts(n)
    label = flatten(kb)[0]["render_data"]["label"]
    assert len(label) == 15 and label.endswith("…")
    assert full in md["content"]


@pytest.mark.parametrize("count", [3, 8, 9, 12, 20])
def test_main_buttons_precede_custom_without_exceeding_five_rows(count):
    content = "提问：选择一项\n" + "\n".join(f"**{i + 1}.** 选项{i + 1}" for i in range(count))
    n = make(content=content, count=count)
    before = {b["id"]: b["action"] for b in flatten(parts(n)[1])}
    assert format_question_card(n, "🐋", "DSH")
    rows = parts(n)[1]["content"]["rows"]
    assert len(rows) <= 5 and all(len(row["buttons"]) <= 5 for row in rows)
    assert len(rows[-1]["buttons"]) == 1 and rows[-1]["buttons"][0]["id"] == "q_custom"
    assert {b["id"]: b["action"] for b in flatten(parts(n)[1])} == before
    assert [b["id"] for b in flatten(parts(n)[1])[:-1]] == [f"q_{i}" for i in range(count)]
    if count <= 8:
        assert all(len(row["buttons"]) <= 2 for row in rows[:-1])


@pytest.mark.parametrize("source,content", [
    ("opencode", DSH), ("other", DSH),
    ("dsh", "需要批准：运行命令\n批准将仅对本次调用生效"),
    ("dsh", "[审批结果] ✅ 已远程批准（本次）"),
    ("zcode", "❓ **Zcode 请求权限确认**\n🔧 Bash"),
    ("workbuddy", "🔐 等你授权：Bash"),
    ("dsh", "# 自定义卡片\n提问：只是普通正文"),
    ("workbuddy", DSH), ("zcode", "❓ **Zcode 提问**\n普通自定义 Markdown"),
])
def test_unrecognized_or_non_question_is_byte_for_byte_unchanged(source, content):
    n = make(source, content)
    original_raw = n.raw_qq
    before = deepcopy(n.to_dict())
    assert not format_question_card(n, "X", "X")
    assert n.raw_qq is original_raw and n.to_dict() == before


def test_wrong_type_or_malformed_keyboard_keeps_original():
    for mutate in (lambda r: r.update(msg_type=0), lambda r: r.pop("keyboard"),
                   lambda r: r["keyboard"].update(content={"rows": [{"buttons": ["bad"]}]})):
        n = make()
        mutate(n.raw_qq)
        before = deepcopy(n.to_dict())
        assert not format_question_card(n, "🐋", "DSH")
        assert n.to_dict() == before


def test_overlong_question_and_impossible_keyboard_keep_every_original_field():
    for n in (make(content=DSH + "\n" + "正文" * 1600), make(count=21)):
        before = deepcopy(n.to_dict())
        assert not format_question_card(n, "🐋", "DSH")
        assert n.to_dict() == before


def test_no_custom_button_and_no_numeric_option_match_do_not_invent_actions():
    n = make(content="提问：继续吗？\n不包含编号选项")
    n.raw_qq["keyboard"]["content"]["rows"] = n.raw_qq["keyboard"]["content"]["rows"][1:]
    before = deepcopy(flatten(parts(n)[1]))
    assert format_question_card(n, "🐋", "DSH")
    assert flatten(parts(n)[1]) == before
