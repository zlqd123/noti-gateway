"""HMAC 密钥表的管理层：读取、生成、启停、删除，以及固定密码与解锁令牌。

密钥文件仍是唯一真值（``keyring.load_creds`` 每次鉴权实时读取），这里只做受控的
行级写入：保留注释与其它字段，写临时文件再原子替换，避免读者读到半行。

命名与元数据放在行尾注释里（``# name=... created=...``），因为 ``keyring`` 的解析器
遇到 ``#`` 开头的 token 即停止，注释对鉴权完全透明。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

PASSPHRASE_MIN = 6
PBKDF2_ITERATIONS = 120_000
PASSWORD_ITERATIONS = 200_000
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PASSPHRASE_RE = re.compile(r"^[A-Za-z0-9]+$")
_META_RE = re.compile(r"(name|created)=([^\s]+)")
FILTERS_NAME = "keys.filters.json"
_LEVEL_RANK = {"debug": 0, "info": 1, "warn": 2, "error": 3}

_LOCK = threading.Lock()


def _category_matches(category: str, allowed: list) -> bool:
    """与 cards.category_matches 同义，避免 keyadmin 依赖 cards。"""
    for item in allowed:
        text = str(item)
        if text == category or (text.endswith("/*") and category.startswith(text[:-1])):
            return True
    return False


@dataclass
class KeyEntry:
    id: str
    secret: str
    scopes: list[str]
    source: str
    enabled: bool
    name: str = ""
    created: str = ""

    def public(self) -> dict:
        return {
            "id": self.id,
            "source": self.source or self.id,
            "enabled": self.enabled,
            "scopes": self.scopes,
            "name": self.name,
            "created": self.created,
            "secret_hint": mask(self.secret),
        }


def mask(secret: str) -> str:
    if not secret:
        return "…"
    return secret[:4] + "…" + secret[-4:] if len(secret) > 8 else "…"


# ---------------------------------------------------------------- 行解析

def _split(line: str) -> tuple[list[str], list[str]]:
    """拆成（字段 token，注释 token）；行尾注释原样保留。"""
    toks = line.split()
    cut = next((i for i, t in enumerate(toks) if t.startswith("#")), len(toks))
    return toks[:cut], toks[cut:]


def parse_line(line: str) -> KeyEntry | None:
    toks, comment = _split(line)
    if len(toks) < 2 or toks[0].startswith("#") or not _ID_RE.match(toks[0]):
        return None
    kid, secret = toks[0], toks[1]
    fields: dict[str, str] = {}
    for tok in toks[2:]:
        if "=" not in tok:
            return None
        k, v = tok.split("=", 1)
        fields[k.lower()] = v
    scopes_raw = fields.get("scope", "")
    scopes = [s for s in scopes_raw.split(",") if s] or ["push", "receive"]
    meta = dict(_META_RE.findall(" ".join(comment)))
    enabled = fields.get("enabled", "1").lower() not in ("0", "false", "no", "off")
    return KeyEntry(
        id=kid,
        secret=secret,
        scopes=scopes,
        source=fields.get("source", ""),
        enabled=enabled,
        name=meta.get("name", ""),
        created=meta.get("created", ""),
    )


def read_keys(path: str) -> list[KeyEntry]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        entry = parse_line(line)
        if entry is not None:
            out.append(entry)
    return out


def _atomic_write(path: str, lines: list[str]) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(lines)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def _rewrite(path: str, mutate):
    """在锁内读-改-写；mutate(lines) -> (new_lines, result)。"""
    with _LOCK:
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            lines = []
        new_lines, result = mutate(lines)
        _atomic_write(path, new_lines)
        return result


def _set_field(toks: list[str], key: str, value: str | None) -> list[str]:
    """改/删一个 k=v 字段，保持其余字段顺序。"""
    out, done = [], False
    for tok in toks:
        if "=" in tok and tok.split("=", 1)[0].lower() == key:
            if value is not None and not done:
                out.append(f"{key}={value}")
            done = True
        else:
            out.append(tok)
    if value is not None and not done:
        out.append(f"{key}={value}")
    return out


def update_key(path: str, kid: str, *, enabled: bool | None = None,
               scopes: list[str] | None = None, source: str | None = None) -> KeyEntry | None:
    def mutate(lines: list[str]):
        found = None
        for i, line in enumerate(lines):
            entry = parse_line(line)
            if entry is None or entry.id != kid:
                continue
            toks, comment = _split(line)
            if enabled is not None:
                toks = _set_field(toks, "enabled", "1" if enabled else "0")
            if scopes is not None:
                toks = _set_field(toks, "scope", ",".join(scopes))
            if source is not None:
                toks = _set_field(toks, "source", source or None)
            lines[i] = " ".join(toks + comment) + "\n"
            found = parse_line(lines[i])
            break
        return lines, found

    return _rewrite(path, mutate)


def delete_key(path: str, kid: str) -> bool:
    def mutate(lines: list[str]):
        kept, removed = [], False
        for line in lines:
            entry = parse_line(line)
            if entry is not None and entry.id == kid:
                removed = True
                continue
            kept.append(line)
        return kept, removed

    return _rewrite(path, mutate)


def slugify(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]+", "-", name.strip()).strip("-").lower()
    if s:
        return s[:64]
    # 纯中文等无法转写的名称：给一个可读前缀 + 随机后缀，而不是所有键都叫 key
    return "key-" + secrets.token_hex(3)


def add_key(path: str, name: str, secret: str, scopes: list[str],
            source: str = "") -> KeyEntry:
    """追加一条密钥；id 由名称生成并保证唯一，名称写入行尾注释。"""
    display = name.strip()[:64] or "key"
    base = slugify(display) or "key"
    existing = {e.id for e in read_keys(path)}
    kid, n = base, 2
    while kid in existing:
        kid, n = f"{base}-{n}", n + 1
    scopes = [s for s in scopes if s in ("push", "receive")] or ["push", "receive"]
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    fields = ["kind=hmac", f"source={source or kid}", f"scope={','.join(scopes)}"]
    comment = f"# name={display.replace(' ', '_')} created={created}"
    line = " ".join([kid, secret] + fields + [comment]) + "\n"

    def mutate(lines: list[str]):
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        return lines + [line], None

    _rewrite(path, mutate)
    return KeyEntry(kid, secret, scopes, source or kid, True, display, created)


# ---------------------------------------------------------------- 通知过滤

def filters_path(keys_file: str) -> str:
    """过滤配置与密钥表同目录：keys.filters.json，按 source 分组。"""
    return str(Path(keys_file).with_name(FILTERS_NAME))


def read_filters(keys_file: str) -> dict[str, dict]:
    try:
        data = json.loads(Path(filters_path(keys_file)).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_filters(keys_file: str, data: dict[str, dict]) -> None:
    path = filters_path(keys_file)
    tmp = f"{path}.tmp.{os.getpid()}"
    with _LOCK:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)


def normalize_filter(raw: dict) -> dict:
    """只接受已知字段；非法值静默丢弃，空值 = 不过滤。"""
    out: dict = {}
    level = str(raw.get("min_level") or "").lower()
    if level in _LEVEL_RANK:
        out["min_level"] = level
    cats = raw.get("categories")
    if isinstance(cats, list):
        out["categories"] = [str(c)[:32] for c in cats if str(c).strip()][:32]
    muted = raw.get("muted_sources")
    if isinstance(muted, list):
        out["muted_sources"] = [str(s)[:64] for s in muted if str(s).strip()][:32]
    if raw.get("enabled") is False:
        out["enabled"] = False
    return out


class KeyFilters:
    """投递前按通知来源应用 HMAC 密钥的过滤配置；文件改动实时生效（mtime 缓存）。"""

    def __init__(self, keys_file: str) -> None:
        self.path = filters_path(keys_file)
        self._mtime = -1.0
        self._data: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict]:
        try:
            mtime = os.stat(self.path).st_mtime
        except OSError:
            return {}
        with self._lock:
            if mtime != self._mtime:
                self._mtime = mtime
                try:
                    data = json.loads(Path(self.path).read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = {}
                self._data = data if isinstance(data, dict) else {}
            return self._data

    def allowed(self, n) -> bool:
        """按通知来源过滤（keys.filters.json 的顶层键 = source）。"""
        return self.allowed_key(getattr(n, "source", ""), n)

    def allowed_target(self, target_id: str, n) -> bool:
        """按投递目标过滤（键 = ``target:<target id>``，例如 QQ 机器人目标）。"""
        return self.allowed_key(f"target:{target_id}", n)

    def allowed_key(self, key: str, n) -> bool:
        flt = self._load().get(key) or {}
        if not flt:
            return True
        if flt.get("enabled") is False:
            return False
        if _LEVEL_RANK.get(getattr(n, "level", "info"), 1) < _LEVEL_RANK.get(flt.get("min_level", "debug"), 0):
            return False
        cats = flt.get("categories") or []
        if cats and not _category_matches(getattr(n, "category", ""), cats):
            return False
        if getattr(n, "source", "") in (flt.get("muted_sources") or []):
            return False
        return True


# ---------------------------------------------------------------- 口令与密钥

def derive_secret(passphrase: str, ts_ms: int | None = None) -> tuple[str, int]:
    """用口令 + 当前毫秒时间戳（加随机后缀保证同毫秒不撞）派生密钥。

    单次 HMAC 对 6 位口令太薄，这里用 PBKDF2-HMAC-SHA256 拉伸。
    """
    if len(passphrase) < PASSPHRASE_MIN:
        raise ValueError(f"口令至少 {PASSPHRASE_MIN} 位")
    if not _PASSPHRASE_RE.match(passphrase):
        raise ValueError("口令只允许字母和数字")
    ts = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
    salt = f"noti-hmac-v1:{ts}:{secrets.token_hex(8)}".encode("ascii")
    dk = hashlib.pbkdf2_hmac("sha256", passphrase.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return dk.hex(), ts


def hash_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("固定密码至少 8 位")
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), PASSWORD_ITERATIONS
    )
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt}${dk.hex()}"


def verify_password(stored: str, password: str) -> bool:
    try:
        algo, iters, salt, digest = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iters)
        )
        return hmac.compare_digest(dk.hex(), digest)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------- 解锁令牌

def issue_unlock(signer: str, minutes: int) -> tuple[str, int]:
    issued = int(time.time())
    payload = f"{issued}.{secrets.token_hex(8)}"
    sig = hmac.new(signer.encode(), payload.encode(), hashlib.sha256).hexdigest()
    ttl = max(60, int(minutes) * 60)
    return f"{payload}.{sig}", ttl


def verify_unlock(signer: str, token: str, minutes: int) -> bool:
    try:
        issued_s, nonce, sig = (token or "").split(".")
        issued = int(issued_s)
        expect = hmac.new(
            signer.encode(), f"{issued_s}.{nonce}".encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expect):
            return False
        return 0 <= time.time() - issued < max(60, int(minutes) * 60)
    except (ValueError, TypeError):
        return False


def main(argv: list[str] | None = None) -> int:
    import getpass
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["hash-password"]:
        pw = getpass.getpass("固定密码: ")
        if pw != getpass.getpass("再输一次: "):
            print("两次输入不一致")
            return 1
        print(hash_password(pw))
        return 0
    print("用法: python -m noti_gateway.keyadmin hash-password")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
