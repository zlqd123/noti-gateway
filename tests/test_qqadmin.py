"""QQ 机器人配置读写：只改标量、保留模板与注释、写前校验、留备份。

用法：python -m pytest -q tests/test_qqadmin.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway import qqadmin  # noqa: E402
from noti_gateway.config import load_config  # noqa: E402

CONFIG = """\
server: {host: 127.0.0.1, port: 10086}
auth: {keys_file: "keys.conf"}
limits: {}
dedup: {}
dispatch: {}
qq: {}
# 机器人配置
bots:
- id: main
  remark: 主力机器人
  app_id: "111111"
  client_secret: "server-secret"
  api_base: https://api.bot.qq.com
  targets:
  - id: qq:me
    remark: 手机单聊
    user_openid: "openid-1"
    msg_type: 0
    template: '{{ title }}

      {{ body }}'
    rate_per_minute: 25
routes:
- source: ["*"]
  targets: [qq:me]
"""


def _write(text: str = CONFIG) -> str:
    path = Path(tempfile.mkdtemp(prefix="noti-qqadmin-")) / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_public_bots_masks_credentials() -> None:
    cfg = load_config(_write())
    bots = qqadmin.public_bots(cfg)
    assert [b["id"] for b in bots] == ["main"]
    assert "server-secret" not in str(bots)
    assert bots[0]["has_secret"] is True
    assert [t["id"] for t in bots[0]["targets"]] == ["qq:me"]


def test_update_target_keeps_template_and_comment() -> None:
    path = _write()
    result = qqadmin.update_fields(path, "target", "qq:me", {
        "msg_type": 2, "remark": "改过的备注", "user_openid": "openid-2",
        "bogus": "ignored",
    })
    assert result["restart_required"] is True
    text = Path(path).read_text(encoding="utf-8")
    assert "# 机器人配置" in text
    assert "template:" in text and "{{ body }}" in text
    cfg = load_config(path)
    target = cfg.target("qq:me")
    assert target.msg_type == 2
    assert target.remark == "改过的备注"
    assert target.user_openid == "openid-2"
    assert Path(result["backup"]).exists()


def test_update_bot_and_add_missing_field() -> None:
    path = _write()
    qqadmin.update_fields(path, "bot", "main", {"remark": "新名字", "enabled": True})
    text = Path(path).read_text(encoding="utf-8")
    assert "enabled:" not in text  # bot 不接受 target 字段
    cfg = load_config(path)
    assert cfg.bot("main").remark == "新名字"


def test_rejects_unknown_fields_and_entries() -> None:
    path = _write()
    for args in (("bot", "nope", {"remark": "x"}), ("target", "nope", {"msg_type": 1}),
                 ("bot", "main", {"nope": 1})):
        try:
            qqadmin.update_fields(path, *args)
        except ValueError:
            continue
        raise AssertionError(f"应当拒绝: {args}")


def test_quotes_special_values() -> None:
    path = _write()
    qqadmin.update_fields(path, "target", "qq:me", {"remark": "带 空格: 和 # 号"})
    cfg = load_config(path)
    assert cfg.target("qq:me").remark == "带 空格: 和 # 号"


def test_add_and_delete_bot_and_target() -> None:
    path = _write()
    qqadmin.add_bot(path, "second", {"remark": "第二台", "app_id": "222", "client_secret": "s2"})
    cfg = load_config(path)
    assert [b.id for b in cfg.bots] == ["main", "second"]

    qqadmin.add_target(path, "second", "qq:group", {"remark": "群", "group_openid": "g1", "msg_type": 2})
    cfg = load_config(path)
    assert [t.id for t in cfg.bot("second").targets] == ["qq:group"]
    assert cfg.target("qq:group").msg_type == 2

    # 原有机器人的模板与注释不受影响
    text = Path(path).read_text(encoding="utf-8")
    assert "template:" in text and "# 机器人配置" in text

    qqadmin.delete_target(path, "qq:group")
    assert load_config(path).target("qq:group") is None
    qqadmin.delete_bot(path, "second")
    assert [b.id for b in load_config(path).bots] == ["main"]

    for call in (
        lambda: qqadmin.add_bot(path, "main", {}),
        lambda: qqadmin.delete_bot(path, "nope"),
        lambda: qqadmin.add_target(path, "nope", "x", {}),
    ):
        try:
            call()
        except ValueError:
            continue
        raise AssertionError("应当拒绝")
