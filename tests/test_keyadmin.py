"""密钥管理纯逻辑：行级读写、命名、口令派生、固定密码与解锁令牌。

不启动服务器，不读写真实密钥表。

用法：python -m pytest -q tests/test_keyadmin.py
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from noti_gateway import keyadmin  # noqa: E402
from noti_gateway.keyring import parse_creds  # noqa: E402

SAMPLE = """\
# 注释保留
dsh  aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa  kind=hmac source=dsh scope=push
xm17 bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb kind=hmac source=xm17 scope=receive # name=手机 created=2026-12-16T00:00:00Z
old  cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc enabled=0
"""


def _file(text: str = SAMPLE) -> str:
    tmp = Path(tempfile.mkdtemp(prefix="noti-keyadmin-")) / "keys.conf"
    tmp.write_text(text, encoding="utf-8")
    return str(tmp)


def test_parse_and_scopes() -> None:
    path = _file()
    entries = {e.id: e for e in keyadmin.read_keys(path)}
    assert entries["dsh"].scopes == ["push"]
    assert entries["xm17"].scopes == ["receive"]
    assert entries["xm17"].name == "手机"
    assert entries["old"].scopes == ["push", "receive"]  # 省略 scope = 两者皆可
    assert entries["old"].enabled is False
    assert "bbbb" in entries["xm17"].public()["secret_hint"]
    creds = {c.id: c for c in parse_creds(Path(path).read_text(encoding="utf-8"))}
    assert "old" not in creds  # parse_creds 过滤停用行
    assert creds["xm17"].allows("receive") and not creds["xm17"].allows("push")


def test_update_and_delete_keep_comments() -> None:
    path = _file()
    entry = keyadmin.update_key(path, "xm17", enabled=False, scopes=["push", "receive"])
    assert entry is not None and entry.enabled is False
    text = Path(path).read_text(encoding="utf-8")
    assert "# 注释保留" in text and "name=手机" in text
    assert keyadmin.delete_key(path, "dsh") is True
    assert "dsh" not in [e.id for e in keyadmin.read_keys(path)]
    assert keyadmin.delete_key(path, "nope") is False
    assert keyadmin.update_key(path, "nope", enabled=True) is None


def test_add_key_names_and_collisions() -> None:
    path = _file()
    first = keyadmin.add_key(path, "我的 手机", "f" * 64, ["receive"])
    second = keyadmin.add_key(path, "我的 手机", "e" * 64, ["push"])
    assert first.id != second.id
    assert first.name == "我的 手机"
    assert first.scopes == ["receive"]
    ids = [e.id for e in keyadmin.read_keys(path)]
    assert ids.count(first.id) == 1 and second.id in ids


def test_derive_secret_validation_and_shape() -> None:
    secret, ts = keyadmin.derive_secret("abc123")
    assert len(secret) == 64 and all(c in "0123456789abcdef" for c in secret)
    assert ts > 1_600_000_000_000
    other, _ = keyadmin.derive_secret("abc123", ts_ms=ts)
    assert other != secret  # 随机后缀保证同毫秒不撞
    for bad in ("12345", "abc 123", "abc-123", "中文中文中文"):
        try:
            keyadmin.derive_secret(bad)
        except ValueError:
            continue
        raise AssertionError(f"应当拒绝: {bad!r}")


def test_password_hash_and_unlock() -> None:
    stored = keyadmin.hash_password("correct horse")
    assert stored.startswith("pbkdf2_sha256$")
    assert keyadmin.verify_password(stored, "correct horse") is True
    assert keyadmin.verify_password(stored, "wrong") is False
    assert keyadmin.verify_password("garbage", "x") is False

    token, ttl = keyadmin.issue_unlock(stored, 30)
    assert ttl == 1800
    assert keyadmin.verify_unlock(stored, token, 30) is True
    assert keyadmin.verify_unlock(stored, token + "x", 30) is False
    assert keyadmin.verify_unlock(keyadmin.hash_password("another-password"), token, 30) is False
    assert keyadmin.verify_unlock(stored, "bad", 30) is False
