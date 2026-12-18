"""
AI API rotating proxy - OpenRouter / any OpenAI-compatible upstream.
Fill-then-shift: use one key until its budget is full, then shift to
the next key. Preemptive per-key token budgets: switch BEFORE the
provider errors.
"""
import asyncio
import codecs
import json
import math
import os
import platform
import re
import shutil
import socket
import tarfile
import time
import zlib
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlparse

import httpx
from fastapi import FastAPI, Request, HTTPException, Depends
from fastapi.responses import JSONResponse, StreamingResponse, PlainTextResponse, Response
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv

load_dotenv()

UPSTREAM_BASE_URL = os.getenv("UPSTREAM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
API_KEYS_RAW = os.getenv("API_KEYS", "")
PROXY_API_KEY = os.getenv("PROXY_API_KEY", "").strip()
HTTP_REFERER = os.getenv("HTTP_REFERER", "")
X_TITLE = os.getenv("X_TITLE", "Key Rotating Proxy")
# Preemptive budget: switch to next key BEFORE the provider errors.
# 0 = unlimited. Counts real `usage.total_tokens` when upstream reports it,
# else estimates (chars // 4). Resets on restart, or via Telegram /resetusage.
MAX_TOKENS_PER_KEY = int(os.getenv("MAX_TOKENS_PER_KEY", "0"))
MAX_REQS_PER_KEY = int(os.getenv("MAX_REQS_PER_KEY", os.getenv("MAX_REQUESTS_PER_KEY", "0")))
MAX_RPM_PER_KEY = int(os.getenv("MAX_RPM_PER_KEY", "0"))
MAX_RETRIES_PER_REQUEST = int(os.getenv("MAX_RETRIES_PER_REQUEST", "10"))
REQUEST_TIMEOUT_SEC = int(os.getenv("REQUEST_TIMEOUT_SEC", "120"))
OPENAI_OPENAPI_SPEC_URL = os.getenv(
    "OPENAI_OPENAPI_SPEC_URL",
    "https://raw.githubusercontent.com/openai/openai-openapi/main/openapi.yaml",
).strip()
OPENAI_ENDPOINTS_SYNC_HOURS = float(os.getenv("OPENAI_ENDPOINTS_SYNC_HOURS", "24"))


def get_domain_url() -> str:
    raw = (
        os.getenv("DOMAIN_URL", "")
        or os.getenv("PROXY_DOMAIN", "")
        or os.getenv("PUBLIC_URL", "")
        or os.getenv("PROXY_URL", "")
    ).strip().rstrip("/")
    if raw and not raw.startswith(("http://", "https://")):
        raw = f"https://{raw}"
    return raw


DOMAIN_URL = get_domain_url()


def is_port_free(port: int, host: str = "0.0.0.0") -> bool:
    if not (1 <= port <= 65535):
        return False
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def find_free_port(preferred: int = 8000, host: str = "0.0.0.0") -> int:
    start = preferred if 1 <= preferred <= 65535 else 8000
    for p in range(start, min(65536, start + 100)):
        if is_port_free(p, host):
            return p
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def scan_free_ports(start: int = 8000, count: int = 8, host: str = "0.0.0.0") -> List[int]:
    out: List[int] = []
    p = max(1024, min(65000, int(start)))
    while len(out) < count and p <= 65535:
        if is_port_free(p, host):
            out.append(p)
        p += 1
    return out


def resolve_listen_port(raw_port: Optional[str] = None, host: str = "0.0.0.0") -> int:
    val = (raw_port if raw_port is not None else os.getenv("PORT", "8000")).strip().lower()
    auto_free = os.getenv("AUTO_FREE_PORT", "0").strip().lower() in ("1", "true", "yes")
    if not val or val in ("0", "auto", "free"):
        return find_free_port(8000, host)
    try:
        port = int(val)
    except ValueError:
        return find_free_port(8000, host)
    if port <= 0 or port > 65535:
        return find_free_port(8000, host)
    if auto_free and not is_port_free(port, host):
        return find_free_port(port + 1, host)
    return port


def get_active_port() -> int:
    for var in ("PROXY_ACTIVE_PORT", "PORT"):
        raw = os.getenv(var, "").strip()
        if raw.isdigit() and 1 <= int(raw) <= 65535:
            return int(raw)
    return 8000


def set_env_port(port_spec: str) -> int:
    s = (port_spec or "").strip().lower()
    if s in ("auto", "free", "0"):
        port = find_free_port(8000)
    else:
        if not s.isdigit():
            raise ValueError("Port must be a number (1-65535) or 'auto'")
        port = int(s)
        if not (1 <= port <= 65535):
            raise ValueError("Port must be between 1 and 65535")
    env_path = Path(__file__).resolve().parent / ".env"
    lines: List[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    found = False
    new_lines: List[str] = []
    for line in lines:
        if re.match(r"^\s*PORT\s*=", line):
            new_lines.append(f"PORT={port}")
            found = True
        else:
            new_lines.append(line)
    if not found:
        new_lines.append(f"PORT={port}")
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.environ["PORT"] = str(port)
    return port


_CLOUDFLARED_STATUS: Dict[str, Any] = {
    "state": "disabled",
    "pid": None,
    "binary": None,
    "restarts": 0,
    "error": "",
    "started_at": None,
}


def parse_cloudflared_token(raw: str) -> str:
    """Extract a clean Cloudflare Tunnel token from env value or pasted CLI command."""
    s = (raw or "").strip().strip("'\"")
    if not s:
        return ""
    m = re.search(r"--token(?:=|\s+)([^\s'\"]+)", s)
    if m:
        return m.group(1).strip().strip("'\"")
    if re.match(r"^(?:CLOUDFLARED_)?TUNNEL_TOKEN=", s):
        s = s.split("=", 1)[1].strip().strip("'\"")
    parts = s.split()
    if len(parts) > 1 and "cloudflared" in parts[0].lower():
        return parts[-1].strip().strip("'\"")
    return s


def get_cloudflared_token() -> str:
    raw = os.getenv("CLOUDFLARED_TUNNEL_TOKEN", "") or os.getenv("TUNNEL_TOKEN", "")
    return parse_cloudflared_token(raw)


def _local_cloudflared_path() -> Path:
    return Path(__file__).resolve().parent / ".bin" / ("cloudflared.exe" if platform.system().lower() == "windows" else "cloudflared")


def find_cloudflared_binary() -> Optional[str]:
    custom = os.getenv("CLOUDFLARED_BIN", "").strip()
    if custom and Path(custom).is_file():
        return custom
    found = shutil.which("cloudflared")
    if found:
        return found
    local_bin = _local_cloudflared_path()
    if local_bin.is_file():
        return str(local_bin)
    return None


def _cloudflared_download_spec() -> Optional[tuple]:
    sys_name = platform.system().lower()
    arch = platform.machine().lower()
    arch_map = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
        "i386": "386",
        "i686": "386",
        "armv7l": "arm",
        "armv6l": "arm",
        "arm": "arm",
    }
    cf_arch = arch_map.get(arch)
    if not cf_arch:
        return None
    base = "https://github.com/cloudflare/cloudflared/releases/latest/download"
    if sys_name == "linux":
        return (f"{base}/cloudflared-linux-{cf_arch}", False)
    if sys_name == "darwin" and cf_arch in ("amd64", "arm64"):
        return (f"{base}/cloudflared-darwin-{cf_arch}.tgz", True)
    return None


async def ensure_cloudflared_binary() -> Optional[str]:
    existing = find_cloudflared_binary()
    if existing:
        return existing
    if os.getenv("CLOUDFLARED_AUTO_INSTALL", "1").strip().lower() in ("0", "false", "no"):
        _CLOUDFLARED_STATUS["error"] = "cloudflared not found and CLOUDFLARED_AUTO_INSTALL=0"
        return None
    spec = _cloudflared_download_spec()
    if not spec:
        _CLOUDFLARED_STATUS["error"] = f"Unsupported platform for auto-install: {platform.system()} {platform.machine()}"
        return None
    url, is_tgz = spec
    dest = _local_cloudflared_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_suffix(".tmp")
    _CLOUDFLARED_STATUS["state"] = "installing"
    print(f"[cloudflared] binary not found; downloading {url}")
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=120.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            if is_tgz:
                tgz_path = dest.with_suffix(".tgz")
                tgz_path.write_bytes(resp.content)
                with tarfile.open(tgz_path, "r:gz") as tf:
                    member = next((m for m in tf.getmembers() if m.name.endswith("cloudflared") and m.isfile()), None)
                    if not member:
                        raise RuntimeError("cloudflared binary missing from archive")
                    with tf.extractfile(member) as src, open(tmp_path, "wb") as out:
                        shutil.copyfileobj(src, out)
                tgz_path.unlink(missing_ok=True)
            else:
                tmp_path.write_bytes(resp.content)
        if tmp_path.stat().st_size < 1024:
            raise RuntimeError("downloaded cloudflared binary is empty")
        os.chmod(tmp_path, 0o755)
        tmp_path.replace(dest)
        print(f"[cloudflared] installed to {dest}")
        return str(dest)
    except Exception as e:
        tmp_path.unlink(missing_ok=True)
        _CLOUDFLARED_STATUS["state"] = "error"
        _CLOUDFLARED_STATUS["error"] = f"auto-install failed: {str(e)[:180]}"
        print(f"[cloudflared] {_CLOUDFLARED_STATUS['error']}")
        return None


def get_cloudflared_status() -> Dict[str, Any]:
    token = get_cloudflared_token()
    return {
        "enabled": bool(token),
        "state": _CLOUDFLARED_STATUS["state"] if token else "disabled",
        "pid": _CLOUDFLARED_STATUS["pid"] if token else None,
        "binary": _CLOUDFLARED_STATUS["binary"] or find_cloudflared_binary(),
        "restarts": _CLOUDFLARED_STATUS["restarts"],
        "error": _CLOUDFLARED_STATUS["error"] if token else "",
        "started_at": _CLOUDFLARED_STATUS["started_at"] if token else None,
    }
KEYS_FILE = os.getenv("KEYS_FILE", "keys.txt")
USAGE_WAL = os.getenv("USAGE_WAL", "usage.wal")
FLUSH_SEC = int(os.getenv("FLUSH_SEC", "5"))
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_ADMIN_IDS = [s.strip() for s in os.getenv("TELEGRAM_ADMIN_IDS", "").split(",") if s.strip()]

EXHAUSTED_MARKERS = [
    "insufficient",
    "credit",
    "quota",
    "balance",
    "payment",
    "402",
    "free tier",
    "limit: 0",
]


def parse_keys(raw: str) -> List[str]:
    return [k.strip() for k in raw.split(",") if k.strip()]


def load_keys_list() -> List[str]:
    """keys.txt (Telegram-managed) takes precedence, else API_KEYS env."""
    p = Path(KEYS_FILE)
    if p.exists():
        keys = [l.strip() for l in p.read_text().splitlines() if l.strip() and not l.strip().startswith("#")]
        if keys:
            return keys
    return parse_keys(os.getenv("API_KEYS", ""))


def save_keys_list(keys: List[str]):
    Path(KEYS_FILE).write_text("\n".join(keys) + ("\n" if keys else ""))


def _fmt_num(n: int) -> str:
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "m"
    if n >= 1_000:
        return f"{n / 1_000:.1f}".rstrip("0").rstrip(".") + "k"
    return f"{n:,}"


@dataclass
class KeyState:
    key: str
    masked: str = field(init=False)
    success: int = 0
    fails: int = 0
    tokens_used: int = 0
    cached_tokens: int = 0
    req_used: int = 0
    req_limit: int = 0
    rpm_limit: int = 0
    token_limit: int = 0
    site: str = "V1"
    disabled: bool = False
    exhausted: bool = False
    exhausted_reason: str = ""
    cooldown_until: float = 0.0
    rpm_timestamps: deque = field(default_factory=deque, repr=False, compare=False)

    def __post_init__(self):
        k = self.key.strip()
        if len(k) > 12:
            self.masked = f"{k[:7]}...{k[-4:]}"
        elif len(k) >= 6:
            self.masked = f"{k[:3]}...{k[-3:]}"
        elif k:
            self.masked = f"{k[:2]}..."
        else:
            self.masked = "unknown_key"

    def eff_token_limit(self) -> int:
        if self.token_limit < 0:
            return 0  # explicitly set to unlimited
        if self.token_limit > 0:
            return self.token_limit
        sb = site_token_budget(self.site)
        if sb < 0:
            return 0  # site explicitly set to unlimited
        if sb > 0:
            return sb
        return MAX_TOKENS_PER_KEY

    def eff_req_limit(self) -> int:
        if self.req_limit < 0:
            return 0  # explicitly set to unlimited
        if self.req_limit > 0:
            return self.req_limit
        sb = site_req_budget(self.site)
        if sb < 0:
            return 0  # site explicitly set to unlimited
        if sb > 0:
            return sb
        return MAX_REQS_PER_KEY

    def eff_rpm_limit(self) -> int:
        if self.rpm_limit < 0:
            return 0  # explicitly set to unlimited
        if self.rpm_limit > 0:
            return self.rpm_limit
        sb = site_rpm_budget(self.site)
        if sb < 0:
            return 0  # site explicitly set to unlimited
        if sb > 0:
            return sb
        return MAX_RPM_PER_KEY

    def _prune_rpm(self, now: Optional[float] = None) -> float:
        t = time.time() if now is None else now
        cutoff = t - 60.0
        while self.rpm_timestamps and self.rpm_timestamps[0] <= cutoff:
            self.rpm_timestamps.popleft()
        return t

    def rpm_used(self, now: Optional[float] = None) -> int:
        self._prune_rpm(now)
        return len(self.rpm_timestamps)

    def rpm_exceeded(self, now: Optional[float] = None) -> bool:
        lim = self.eff_rpm_limit()
        return lim > 0 and self.rpm_used(now) >= lim

    def rpm_wait_seconds(self, now: Optional[float] = None) -> float:
        t = self._prune_rpm(now)
        lim = self.eff_rpm_limit()
        if lim <= 0 or len(self.rpm_timestamps) < lim:
            return 0.0
        return max(0.0, (self.rpm_timestamps[0] + 60.0) - t)

    def record_rpm_hit(self, now: Optional[float] = None):
        t = self._prune_rpm(now)
        self.rpm_timestamps.append(t)

    def over_budget(self) -> bool:
        tlim = self.eff_token_limit()
        if tlim > 0 and self.tokens_used >= tlim:
            return True
        rlim = self.eff_req_limit()
        if rlim > 0 and self.req_used >= rlim:
            return True
        return False

    @property
    def available(self) -> bool:
        if self.disabled or self.exhausted:
            return False
        if self.over_budget():
            return False
        if self.rpm_exceeded():
            return False
        return True

    def status_reason(self) -> str:
        if self.disabled:
            return "disabled"
        if self.exhausted:
            return self.exhausted_reason or "provider quota exhausted"
        tlim = self.eff_token_limit()
        rlim = self.eff_req_limit()
        t_over = tlim > 0 and self.tokens_used >= tlim
        r_over = rlim > 0 and self.req_used >= rlim
        if t_over and r_over:
            return f"token ({_fmt_num(self.tokens_used)}/{_fmt_num(tlim)}) & request ({self.req_used}/{rlim}) limits reached"
        if t_over:
            req_part = f", reqs {self.req_used}/{rlim}" if rlim > 0 else f", reqs {self.req_used}"
            return f"token limit reached ({_fmt_num(self.tokens_used)}/{_fmt_num(tlim)}{req_part})"
        if r_over:
            tok_part = f", tokens {_fmt_num(self.tokens_used)}/{_fmt_num(tlim)}" if tlim > 0 else f", tokens {_fmt_num(self.tokens_used)}"
            return f"request limit reached ({self.req_used}/{rlim}{tok_part})"
        rpmlim = self.eff_rpm_limit()
        if rpmlim > 0:
            used_m = self.rpm_used()
            if used_m >= rpmlim:
                wait_s = math.ceil(self.rpm_wait_seconds())
                return f"RPM limit ({used_m}/{rpmlim}/min, {wait_s}s)"
        return "in rotation"


class Outbox:
    """Usage deltas wait here (memory + local WAL) until flushed to the store."""

    def __init__(self, wal):
        self.wal = wal
        self.pending: Dict[str, Dict[str, Any]] = {}
        self.ops = 0
        self._lock = asyncio.Lock()

    def add(self, key: str, tokens: int = 0, cached: int = 0, success: int = 0,
            fails: int = 0, reqs: int = 0, disabled: Optional[bool] = None,
            log: bool = True):
        if not any((tokens, cached, success, fails, reqs)) and disabled is None:
            return
        entry = self.pending.setdefault(
            key, {"tokens": 0, "cached": 0, "success": 0, "fails": 0, "reqs": 0,
                  "disabled": None, "n": 0})
        entry["tokens"] += tokens
        entry["cached"] += cached
        entry["success"] += success
        entry["fails"] += fails
        entry["reqs"] += reqs
        if disabled is not None:
            entry["disabled"] = disabled
        entry["n"] += 1
        self.ops += 1
        if log:
            self.wal.append({"key": key, "tokens": tokens, "cached": cached,
                             "success": success, "fails": fails, "reqs": reqs})

    def drop(self, key: Optional[str] = None):
        if key is None:
            self.pending = {}
            self.ops = 0
        elif key in self.pending:
            self.ops -= self.pending.pop(key)["n"]

    def depth(self) -> int:
        return self.ops

    async def flush(self, store) -> bool:
        async with self._lock:
            if not self.pending:
                return True
            ok = True
            for key, e in list(self.pending.items()):
                try:
                    await store.update_key(key, tokens=e["tokens"], cached=e["cached"],
                                           success=e["success"], fails=e["fails"],
                                           reqs=e["reqs"], disabled=e["disabled"])
                    self.ops -= e["n"]
                    del self.pending[key]
                except Exception as ex:
                    print(f"[outbox] flush {key} failed: {ex}")
                    ok = False
            if ok:
                self.wal.clear()
            return ok

    async def reset(self, store, site_id: Optional[str], keys: List["KeyState"]):
        """Drop queued deltas and zero the store under the flush lock.

        Prevents an in-flight flush from writing pre-reset counters back
        after the reset (which would make usage reappear on restart).
        """
        async with self._lock:
            for ks in keys:
                self.drop(ks.key)
            self.wal.clear()
            if store is not None:
                try:
                    await store.reset_usage(site_id)
                except Exception as e:
                    print(f"[store] reset failed: {e}")


class KeyPool:
    def __init__(self, keys: List[str]):
        self.keys: List[KeyState] = [KeyState(k) for k in keys]
        self._lock = asyncio.Lock()
        self.store = None
        from store import UsageWal
        self.wal = UsageWal(USAGE_WAL)
        self.outbox = Outbox(self.wal)
        self.store_ok = True
        self.last_store_error = ""

    async def reload(self, keys: List[str]):
        async with self._lock:
            existing = {k.key: k for k in self.keys}
            self.keys = [existing.get(k, KeyState(k)) for k in keys]
        await self._persist_keys()

    @property
    def size(self) -> int:
        return len(self.keys)

    async def _scan_locked(self, site_id: Optional[str] = None,
                           skip: Optional[set] = None) -> Optional[KeyState]:
        """First usable key in insertion order.

        Deterministic fill-then-shift: key 1 is used until it is over its
        token/request limit, then key 2, etc. No shared cursor, so one site
        can never move another site's sequence, and a reset always starts
        again at the first key of the site.
        """
        skip = skip or set()
        for ks in self.keys:
            if site_id is not None and ks.site != site_id:
                continue
            if ks.key in skip:
                continue
            if ks.available:
                return ks
        return None

    async def next_key(self, site_id: Optional[str] = None,
                       skip: Optional[set] = None,
                       reserve_rpm: bool = False) -> Optional[KeyState]:
        async with self._lock:
            ks = await self._scan_locked(site_id, skip)
            if ks is not None and reserve_rpm:
                ks.record_rpm_hit()
            return ks

    async def min_rpm_wait(self, site_id: Optional[str] = None) -> Optional[float]:
        """If site keys exist and are blocked solely by RPM limits, return min wait seconds."""
        async with self._lock:
            now = time.time()
            waits = []
            for ks in self.keys:
                if site_id is not None and ks.site != site_id:
                    continue
                if ks.disabled or ks.exhausted or ks.over_budget():
                    continue
                if ks.rpm_exceeded(now):
                    waits.append(ks.rpm_wait_seconds(now))
            return min(waits) if waits else None

    async def advance_past(self, bad: KeyState, site_id: Optional[str] = None) -> Optional[KeyState]:
        """Skip a failed key for the current request only (next retry)."""
        async with self._lock:
            return await self._scan_locked(site_id, {bad.key})

    async def mark_success(self, ks: KeyState, tokens: int = 0, cached: int = 0, is_inference: bool = True):
        async with self._lock:
            ks.success += 1
            if is_inference:
                ks.req_used += 1
            ks.tokens_used += max(0, tokens)
            ks.cached_tokens += max(0, cached)
        self.outbox.add(ks.key, tokens=max(0, tokens), cached=max(0, cached),
                        success=1, reqs=1 if is_inference else 0)

    async def add_usage(self, ks: KeyState, tokens: int, cached: int = 0):
        async with self._lock:
            ks.tokens_used += max(0, tokens)
            ks.cached_tokens += max(0, cached)
        self.outbox.add(ks.key, tokens=max(0, tokens), cached=max(0, cached))

    async def mark_failed(self, ks: KeyState):
        async with self._lock:
            ks.fails += 1
        self.outbox.add(ks.key, fails=1)

    async def mark_exhausted(self, ks: KeyState, reason: str = "provider quota exhausted"):
        async with self._lock:
            ks.exhausted = True
            ks.exhausted_reason = reason
            ks.fails += 1
        self.outbox.add(ks.key, fails=1)

    async def mark_rate_limited(self, ks: KeyState, seconds: float = 60.0):
        # Rate-limit cooldowns disabled: simply record failure without locking key out
        await self.mark_failed(ks)

    async def set_token_limit(self, ident: str, limit: int) -> Optional[str]:
        async with self._lock:
            i = self._find_index(ident)
            if i is None:
                return None
            self.keys[i].token_limit = limit
            full, masked = self.keys[i].key, self.keys[i].masked
        if self.store is not None:
            try:
                await self.store.update_key(full, token_limit=limit)
            except Exception as e:
                print(f"[store] limit save failed: {e}")
        return masked

    async def set_req_limit(self, ident: str, limit: int) -> Optional[str]:
        async with self._lock:
            i = self._find_index(ident)
            if i is None:
                return None
            self.keys[i].req_limit = limit
            full, masked = self.keys[i].key, self.keys[i].masked
        if self.store is not None:
            try:
                await self.store.update_key(full, req_limit=limit)
            except Exception as e:
                print(f"[store] limit save failed: {e}")
        return masked

    async def set_rpm_limit(self, ident: str, limit: int) -> Optional[str]:
        async with self._lock:
            i = self._find_index(ident)
            if i is None:
                return None
            self.keys[i].rpm_limit = limit
            full, masked = self.keys[i].key, self.keys[i].masked
        if self.store is not None:
            try:
                await self.store.update_key(full, rpm_limit=limit)
            except Exception as e:
                print(f"[store] rpm limit save failed: {e}")
        return masked

    async def status(self, site_id: Optional[str] = None):
        keys = [ks for ks in self.keys if site_id is None or ks.site == site_id]
        return [
            {
                "key": ks.masked,
                "site": ks.site,
                "available": ks.available,
                "tokens_used": ks.tokens_used,
                "cached_tokens": ks.cached_tokens,
                "limit": ks.eff_token_limit(),
                "custom_limit": ks.token_limit,
                "req_used": ks.req_used,
                "req_limit": ks.req_limit,
                "eff_req_limit": ks.eff_req_limit(),
                "rpm_used": ks.rpm_used(),
                "rpm_limit": ks.rpm_limit,
                "eff_rpm_limit": ks.eff_rpm_limit(),
                "over_budget": ks.over_budget(),
                "disabled": ks.disabled,
                "exhausted": ks.exhausted,
                "status_reason": ks.status_reason(),
                "success": ks.success,
                "fails": ks.fails,
            }
            for ks in keys
        ]

    def pending_count(self) -> int:
        return self.outbox.depth()

    async def add_key(self, key: str, site: str = "V1") -> bool:
        added, _ = await self.add_keys([key], site=site)
        return len(added) > 0

    async def add_keys(self, keys: List[str], site: str = "V1") -> tuple:
        """Bulk-add keys for a site. Returns (added_masked, duplicate_masked)."""
        added: List[str] = []
        dups: List[str] = []
        async with self._lock:
            existing = {k.key for k in self.keys}
            for raw in keys:
                k = (raw or "").strip()
                if not k:
                    continue
                ks = KeyState(k, site=site)
                if k in existing:
                    dups.append(ks.masked)
                else:
                    self.keys.append(ks)
                    existing.add(k)
                    added.append(ks.masked)
        if added:
            await self._persist_keys()
        return added, dups

    def _find_index(self, ident: str) -> Optional[int]:
        ident = ident.strip()
        if ident.isdigit():
            i = int(ident) - 1
            if 0 <= i < len(self.keys):
                return i
        for i, ks in enumerate(self.keys):
            if ident == ks.key or ident == ks.masked or ident in ks.key or ident in ks.masked:
                return i
        return None

    async def remove_key(self, ident: str) -> Optional[str]:
        async with self._lock:
            i = self._find_index(ident)
            if i is None:
                return None
            masked = self.keys[i].masked
            del self.keys[i]
        await self._persist_keys()
        return masked

    async def swap_key_sites(self, sa: str, sb: str) -> tuple:
        moved_ab = moved_ba = 0
        async with self._lock:
            for ks in self.keys:
                if ks.site == sa:
                    ks.site = sb
                    moved_ab += 1
                elif ks.site == sb:
                    ks.site = sa
                    moved_ba += 1
        await self._persist_keys()
        return moved_ab, moved_ba

    async def set_enabled(self, ident: str, enabled: bool) -> Optional[str]:
        async with self._lock:
            i = self._find_index(ident)
            if i is None:
                return None
            ks = self.keys[i]
            ks.disabled = not enabled
            masked, off = ks.masked, ks.disabled
        self.outbox.add(ks.key, disabled=off)
        return masked

    async def reset_usage(self, site_id: Optional[str] = None):
        async with self._lock:
            targets = [ks for ks in self.keys
                       if site_id is None or ks.site == site_id]
            for ks in targets:
                ks.tokens_used = 0
                ks.cached_tokens = 0
                ks.req_used = 0
                ks.success = 0
                ks.fails = 0
                ks.exhausted = False
                ks.exhausted_reason = ""
                ks.cooldown_until = 0.0
                ks.rpm_timestamps.clear()
        await self.outbox.reset(self.store, site_id, targets)

    async def reset_all(self):
        await self.reset_usage()

    async def use_store(self, store):
        self.store = store
        try:
            docs = await store.load()
        except Exception as e:
            err_msg = str(e)
            print(f"[store] load from {store.label} failed: {err_msg}; keeping local keys")
            self.store_ok = False
            self.last_store_error = f"Store load failed: {err_msg[:120]}"
            docs = []
        if docs:
            async with self._lock:
                existing = {k.key: k for k in self.keys}
                merged = []
                for d in sorted(docs, key=lambda x: x.get("order", 0)):
                    k = d.get("key")
                    if not k:
                        continue
                    ks = existing.get(k, KeyState(k))
                    ks.tokens_used = int(d.get("tokens_used", ks.tokens_used or 0))
                    ks.cached_tokens = int(d.get("cached_tokens", ks.cached_tokens or 0))
                    ks.success = int(d.get("success", ks.success or 0))
                    ks.fails = int(d.get("fails", ks.fails or 0))
                    ks.req_used = int(d.get("req_used", ks.req_used or 0))
                    ks.req_limit = int(d.get("req_limit", ks.req_limit or 0))
                    ks.rpm_limit = int(d.get("rpm_limit", ks.rpm_limit or 0))
                    ks.token_limit = int(d.get("token_limit", ks.token_limit or 0))
                    ks.site = str(d.get("site", ks.site or "V1") or "V1")
                    if "disabled" in d:
                        ks.disabled = bool(d["disabled"])
                    merged.append(ks)
                self.keys = merged
        replayed = self.wal.take_all()
        if replayed:
            by_key: Dict[str, KeyState] = {k.key: k for k in self.keys}
            n = 0
            for e in replayed:
                ks = by_key.get(e.get("key", ""))
                if ks is None:
                    continue
                ks.tokens_used += max(0, int(e.get("tokens", 0)))
                ks.cached_tokens += max(0, int(e.get("cached", 0)))
                ks.success += max(0, int(e.get("success", 0)))
                ks.fails += max(0, int(e.get("fails", 0)))
                ks.req_used += max(0, int(e.get("reqs", 0)))
                self.outbox.add(ks.key, tokens=max(0, int(e.get("tokens", 0))),
                                cached=max(0, int(e.get("cached", 0))),
                                success=max(0, int(e.get("success", 0))),
                                fails=max(0, int(e.get("fails", 0))),
                                reqs=max(0, int(e.get("reqs", 0))), log=False)
                n += 1
            print(f"[store] replayed {n} WAL entries")

    async def _persist_keys(self):
        items = [{"key": k.key, "site": k.site} for k in self.keys]
        if self.store is None:
            try:
                from store import FileStore
                await FileStore(KEYS_FILE).save_keys(items)
            except Exception as e:
                print(f"[store] file save failed: {e}")
            return
        try:
            await self.store.save_keys(items)
        except Exception as e:
            print(f"[store] save to {self.store.label} failed: {e}")


pool = KeyPool(load_keys_list())
if not Path(KEYS_FILE).exists() and pool.size:
    try:
        save_keys_list([k.key for k in pool.keys])
    except Exception:
        pass

tg_app = None


class SiteManager:
    MAX_SITES = 10

    def __init__(self, default_url: str):
        self._cursor = 0
        self.store = None
        self._lock = asyncio.Lock()
        self.last_save_ok = True
        self.last_save_error = ""

        # Auto-detect V1 through V10 from environment variables
        # e.g. V1_URL, V2_URL.. V10_URL or UPSTREAM_BASE_URL_V1..V10
        initial_sites = []
        for n in range(1, self.MAX_SITES + 1):
            sid = f"V{n}"
            env_url = (
                os.getenv(f"{sid}_URL", "")
                or os.getenv(f"UPSTREAM_{sid}_URL", "")
                or os.getenv(f"UPSTREAM_BASE_URL_{sid}", "")
            ).strip()
            if not env_url and n == 1:
                env_url = default_url.strip()
            if env_url and env_url.startswith("http"):
                site_entry = self._blank(sid, env_url.rstrip("/"))
                title = os.getenv(f"{sid}_TITLE", os.getenv(f"{sid}_NAME", "")).strip()
                if title:
                    site_entry["title"] = title
                tb = int(os.getenv(f"{sid}_TOKEN_BUDGET", "0"))
                if tb > 0:
                    site_entry["token_budget"] = tb
                rb = int(os.getenv(f"{sid}_REQ_BUDGET", "0"))
                if rb > 0:
                    site_entry["req_budget"] = rb
                rpm = int(os.getenv(f"{sid}_RPM_LIMIT", os.getenv(f"{sid}_REQ_PER_MIN", "0")))
                if rpm > 0:
                    site_entry["req_per_min"] = rpm
                initial_sites.append(site_entry)

        if not initial_sites:
            initial_sites.append(self._blank("V1", default_url))
        self.sites = self._sort_sites(initial_sites)

    @staticmethod
    def _sort_sites(site_list: list) -> list:
        def _site_num(s):
            sid = s.get("id", "V1")
            digits = "".join(filter(str.isdigit, sid))
            return int(digits) if digits else 999
        return sorted(site_list, key=_site_num)

    @staticmethod
    def _blank(sid: str, url: str) -> dict:
        return {"id": sid, "url": url, "reset_mode": "", "reset_hours": 0, "last_reset": 0.0,
                "token_budget": 0, "req_budget": 0, "req_per_min": 0,
                "timeout": 0, "referer": "", "title": ""}

    @staticmethod
    def _infer_reset_mode(reset_mode: str, reset_hours: float) -> str:
        m = (reset_mode or "").strip().lower()
        if m in ("day", "week", "month", "hours"):
            return m
        if reset_hours <= 0:
            return ""
        if abs(reset_hours - 24.0) < 1e-6:
            return "day"
        if abs(reset_hours - 168.0) < 1e-6:
            return "week"
        if abs(reset_hours - 720.0) < 1e-6 or abs(reset_hours - 744.0) < 1e-6:
            return "month"
        return "hours"

    @staticmethod
    def parse_reset_spec(spec: str) -> Optional[tuple]:
        s = (spec or "").strip().lower()
        if s in ("0", "0h", "off", "none", "disable", "disabled"):
            return "", 0.0
        if s in ("day", "daily", "d", "1d", "24", "24h"):
            return "day", 24.0
        if s in ("week", "weekly", "w", "1w", "7d", "168", "168h"):
            return "week", 168.0
        if s in ("month", "monthly", "m", "mo", "1m", "1mo", "30d", "31d", "720", "720h"):
            return "month", 720.0
        if s.endswith("d") and s[:-1].isdigit():
            days = int(s[:-1])
            if days > 0:
                return "hours", float(days * 24)
        num_str = s[:-1] if s.endswith("h") else s
        try:
            hours = float(num_str)
        except ValueError:
            return None
        if hours <= 0:
            return "", 0.0
        return SiteManager._infer_reset_mode("", hours), hours

    @classmethod
    def is_site_due(cls, s: dict, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        rh = float(s.get("reset_hours") or 0)
        mode = cls._infer_reset_mode(s.get("reset_mode", ""), rh)
        if not mode:
            return False
        last = float(s.get("last_reset") or 0)
        if last <= 0:
            return False
        now_dt = datetime.fromtimestamp(now, timezone.utc)
        last_dt = datetime.fromtimestamp(last, timezone.utc)
        if mode == "day":
            return now_dt.date() > last_dt.date()
        if mode == "week":
            return now_dt.isocalendar()[:2] > last_dt.isocalendar()[:2]
        if mode == "month":
            return (now_dt.year, now_dt.month) > (last_dt.year, last_dt.month)
        return rh > 0 and (now - last) >= rh * 3600.0

    @classmethod
    def next_reset_info(cls, s: dict, now: Optional[float] = None) -> Optional[tuple]:
        """Return (mode, next_reset_ts, seconds_left) or None when auto-reset is off."""
        now = time.time() if now is None else now
        rh = float(s.get("reset_hours") or 0)
        mode = cls._infer_reset_mode(s.get("reset_mode", ""), rh)
        if not mode:
            return None
        now_dt = datetime.fromtimestamp(now, timezone.utc)
        if mode == "day":
            next_dt = (now_dt + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            next_ts = next_dt.timestamp()
        elif mode == "week":
            days_ahead = 7 - now_dt.weekday()
            next_dt = (now_dt + timedelta(days=days_ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
            next_ts = next_dt.timestamp()
        elif mode == "month":
            y, m = (now_dt.year + 1, 1) if now_dt.month == 12 else (now_dt.year, now_dt.month + 1)
            next_dt = datetime(y, m, 1, 0, 0, 0, tzinfo=timezone.utc)
            next_ts = next_dt.timestamp()
        else:
            last = float(s.get("last_reset") or now)
            next_ts = last + rh * 3600.0
        return mode, next_ts, max(0.0, next_ts - now)

    @classmethod
    def norm(cls, sid: str) -> str:
        s = (sid or "").strip().upper()
        if s.isdigit():
            s = "V" + s
        return s

    async def attach(self, store):
        self.store = store
        try:
            doc = await store.load_meta("sites")
        except Exception as e:
            print(f"[sites] load failed: {e}")
            return
        if not isinstance(doc, dict) or not doc.get("sites"):
            return
        valid = []
        for s in doc["sites"]:
            if not isinstance(s, dict) or not s.get("id"):
                continue
            url = s.get("url", "")
            if not url.startswith("http"):
                continue
            rh = float(s.get("reset_hours") or 0)
            rmode = self._infer_reset_mode(s.get("reset_mode") or "", rh)
            last_r = float(s.get("last_reset") or 0)
            if rmode and last_r <= 0:
                last_r = time.time()
            valid.append({"id": self.norm(s["id"]), "url": url.rstrip("/"),
                          "reset_mode": rmode,
                          "reset_hours": rh,
                          "last_reset": last_r,
                          "token_budget": int(s.get("token_budget") or 0),
                          "req_budget": int(s.get("req_budget") or 0),
                          "req_per_min": int(s.get("req_per_min") or 0),
                          "timeout": int(s.get("timeout") or 0),
                          "referer": s.get("referer") or "",
                          "title": s.get("title") or ""})
        if not valid:
            return
        async with self._lock:
            by_id = {s["id"]: s for s in self.sites}
            for v in valid:
                by_id[v["id"]] = v
            self.sites = self._sort_sites(list(by_id.values()))

    async def _save(self) -> bool:
        if self.store is None:
            self.last_save_ok = False
            self.last_save_error = "no store attached"
            return False
        try:
            await self.store.save_meta("sites", {"sites": self.sites})
            self.last_save_ok = True
            self.last_save_error = ""
            return True
        except Exception as e:
            self.last_save_ok = False
            self.last_save_error = str(e)[:150]
            print(f"[sites] save failed: {e}")
            return False

    def save_status_note(self) -> str:
        if self.last_save_ok:
            return ""
        return f"\n⚠️ change NOT saved ({self.last_save_error}) — will vanish on restart"

    async def list_sites(self):
        async with self._lock:
            return [dict(s) for s in self.sites]

    async def advance(self):
        async with self._lock:
            if self.sites:
                self._cursor = (self._cursor + 1) % len(self.sites)

    async def ordered_ids(self):
        async with self._lock:
            n = len(self.sites)
            if n == 0:
                return []
            return [self.sites[(self._cursor + i) % n]["id"] for i in range(n)]

    async def take_order(self):
        async with self._lock:
            n = len(self.sites)
            if n == 0:
                return []
            order = [self.sites[(self._cursor + i) % n]["id"] for i in range(n)]
            self._cursor = (self._cursor + 1) % n
            return order

    async def add_site(self, url: str, sid: Optional[str] = None) -> Optional[str]:
        url = (url or "").strip().rstrip("/")
        if not url.startswith("http"):
            return None
        async with self._lock:
            if sid:
                nid = self.norm(sid)
            else:
                nid = None
                for n in range(1, self.MAX_SITES + 1):
                    cand = f"V{n}"
                    if not any(s["id"] == cand for s in self.sites):
                        nid = cand
                        break
                if nid is None:
                    return None  # All 10 slots filled
            hit = next((s for s in self.sites if s["id"] == nid), None)
            if hit:
                hit["url"] = url
            else:
                self.sites.append(self._blank(nid, url))
            self.sites = self._sort_sites(self.sites)
        await self._save()
        return nid

    async def set_url(self, sid: str, url: str) -> bool:
        sid = self.norm(sid)
        digits = "".join(filter(str.isdigit, sid))
        if not digits or not (1 <= int(digits) <= self.MAX_SITES):
            return False
        url = (url or "").strip().rstrip("/")
        if not url.startswith("http"):
            return False
        async with self._lock:
            hit = next((s for s in self.sites if s["id"] == sid), None)
            if hit is not None:
                hit["url"] = url
            else:
                self.sites.append(self._blank(sid, url))
            self.sites = self._sort_sites(self.sites)
        await self._save()
        return True

    async def set_title(self, sid: str, title: str) -> bool:
        sid = self.norm(sid)
        digits = "".join(filter(str.isdigit, sid))
        if not digits or not (1 <= int(digits) <= self.MAX_SITES):
            return False
        async with self._lock:
            hit = next((s for s in self.sites if s["id"] == sid), None)
            if hit is None:
                hit = self._blank(sid, UPSTREAM_BASE_URL)
                self.sites.append(hit)
                self.sites = self._sort_sites(self.sites)
            hit["title"] = title.strip()
        await self._save()
        return True

    async def swap_sites(self, sa: str, sb: str) -> bool:
        sa, sb = self.norm(sa), self.norm(sb)
        if sa == sb:
            return False
        async with self._lock:
            a = next((s for s in self.sites if s["id"] == sa), None)
            b = next((s for s in self.sites if s["id"] == sb), None)
            if a is None or b is None:
                return False
            for field in ("url", "reset_mode", "reset_hours", "last_reset",
                          "token_budget", "req_budget", "req_per_min", "timeout", "referer", "title"):
                a[field], b[field] = b[field], a[field]
        await self._save()
        return True

    async def set_reset(self, sid: str, hours_or_spec, mode: Optional[str] = None) -> bool:
        sid = self.norm(sid)
        if isinstance(hours_or_spec, str):
            parsed = self.parse_reset_spec(hours_or_spec)
            if parsed is None:
                return False
            rmode, hours = parsed
        else:
            hours = max(0.0, float(hours_or_spec))
            rmode = self._infer_reset_mode(mode or "", hours)
        async with self._lock:
            hit = next((s for s in self.sites if s["id"] == sid), None)
            if hit is None:
                return False
            hit["reset_mode"] = rmode
            hit["reset_hours"] = hours
            hit["last_reset"] = time.time() if rmode else 0.0
        await self._save()
        return True

    async def stamp_reset(self, sid: str):
        import time
        async with self._lock:
            for s in self.sites:
                if s["id"] == sid:
                    s["last_reset"] = time.time()
        await self._save()

    def get_site(self, sid: str) -> Optional[dict]:
        sid = self.norm(sid)
        return next((s for s in self.sites if s["id"] == sid), None)

    async def configure_site(self, sid: str, token_budget=None, req_budget=None, req_per_min=None,
                             timeout=None, referer=None, title=None) -> bool:
        sid = self.norm(sid)
        digits = "".join(filter(str.isdigit, sid))
        if not digits or not (1 <= int(digits) <= self.MAX_SITES):
            return False
        async with self._lock:
            hit = next((s for s in self.sites if s["id"] == sid), None)
            if hit is None:
                hit = self._blank(sid, UPSTREAM_BASE_URL)
                self.sites.append(hit)
                self.sites = self._sort_sites(self.sites)
            if token_budget is not None:
                hit["token_budget"] = int(token_budget)
            if req_budget is not None:
                hit["req_budget"] = int(req_budget)
            if req_per_min is not None:
                hit["req_per_min"] = int(req_per_min)
            if timeout is not None:
                hit["timeout"] = max(0, int(timeout))
            if referer is not None:
                hit["referer"] = "" if referer == "-" else referer.strip()
            if title is not None:
                hit["title"] = "" if title == "-" else title.strip()
        await self._save()
        return True

    def due_sites(self, now: Optional[float] = None):
        now = time.time() if now is None else now
        return [s["id"] for s in self.sites if self.is_site_due(s, now)]

    async def take_due(self, now: Optional[float] = None):
        now = time.time() if now is None else now
        async with self._lock:
            due = [s for s in self.sites if self.is_site_due(s, now)]
            for s in due:
                s["last_reset"] = now
        if due:
            await self._save()
        return [s["id"] for s in due]

    async def remove_site(self, sid: str) -> bool:
        sid = self.norm(sid)
        async with self._lock:
            if len(self.sites) <= 1:
                return False
            before = len(self.sites)
            self.sites = [s for s in self.sites if s["id"] != sid]
            ok = len(self.sites) < before
            self._cursor = 0
        if ok:
            await self._save()
        return ok

    def resolve(self, override: Optional[str] = None) -> Optional[str]:
        if not override:
            return None
        return self.pick(override)[1]

    def pick(self, override: Optional[str] = None):
        if override:
            sid = self.norm(override)
            for s in self.sites:
                if s["id"] == sid:
                    return sid, s["url"]
            return sid, None
        return None, None


sites = SiteManager(UPSTREAM_BASE_URL)


def site_token_budget(site_id: str) -> int:
    s = sites.get_site(site_id)
    return int((s or {}).get("token_budget") or 0)


def site_req_budget(site_id: str) -> int:
    s = sites.get_site(site_id)
    return int((s or {}).get("req_budget") or 0)


def site_rpm_budget(site_id: str) -> int:
    s = sites.get_site(site_id)
    return int((s or {}).get("req_per_min") or 0)


def site_timeout(site_id: str) -> int:
    s = sites.get_site(site_id)
    t = int((s or {}).get("timeout") or 0)
    return t if t > 0 else REQUEST_TIMEOUT_SEC


class SiteHttpClients:
    """Isolated per-site HTTP connection pools for long-running stability across V1..V10."""

    def __init__(self):
        self._clients: Dict[str, httpx.AsyncClient] = {}
        self._lock = asyncio.Lock()
        self._factory = httpx.AsyncClient

    def _make_client(self):
        limits = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=30.0)
        return httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=float(REQUEST_TIMEOUT_SEC), write=30.0, pool=15.0),
            limits=limits,
            follow_redirects=True,
        )

    async def get(self, site_id: str) -> httpx.AsyncClient:
        async with self._lock:
            if self._factory is not httpx.AsyncClient:
                self._clients.clear()
                self._factory = httpx.AsyncClient
            c = self._clients.get(site_id)
            if c is None or getattr(c, "is_closed", False):
                c = self._make_client()
                self._clients[site_id] = c
            return c

    async def reset(self, site_id: str):
        async with self._lock:
            c = self._clients.pop(site_id, None)
        if c is not None:
            try:
                await c.aclose()
            except Exception:
                pass

    async def close_all(self):
        async with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for c in clients:
            try:
                await c.aclose()
            except Exception:
                pass


site_clients = SiteHttpClients()


def _num(v) -> int:
    try:
        return max(0, int(v or 0))
    except (TypeError, ValueError):
        return 0


def estimate_tokens(text: str) -> int:
    """Accurate token estimator for text (fallback when upstream omits usage)."""
    if not text:
        return 0
    # Count CJK characters (~1.5 - 2 tokens per character in modern BPE tokenizers)
    cjk_count = len(re.findall(r'[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]', text))
    non_cjk = re.sub(r'[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]', '', text)
    words = len(non_cjk.split())
    chars = len(non_cjk)
    latin_tokens = max(chars // 4, int(words * 1.33))
    total = latin_tokens + int(cjk_count * 1.5)
    return max(1, total)


def _extract_prompt_text(req_body: bytes) -> str:
    """Extract actual prompt / messages text from request body for estimation."""
    if not req_body:
        return ""
    try:
        data = json.loads(req_body)
    except Exception:
        try:
            return req_body.decode("utf-8", errors="replace")
        except Exception:
            return ""

    if not isinstance(data, dict):
        return ""

    parts: List[str] = []
    messages = data.get("messages")
    if isinstance(messages, list):
        for m in messages:
            if not isinstance(m, dict):
                continue
            content = m.get("content")
            if isinstance(content, str):
                parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        parts.append(str(part.get("text", "")))
                    elif isinstance(part, str):
                        parts.append(part)

    prompt = data.get("prompt")
    if isinstance(prompt, str):
        parts.append(prompt)
    elif isinstance(prompt, list):
        for p in prompt:
            if isinstance(p, str):
                parts.append(p)

    inp = data.get("input")
    if isinstance(inp, str):
        parts.append(inp)
    elif isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                ic = item.get("content")
                if isinstance(ic, str):
                    parts.append(ic)
                elif isinstance(ic, list):
                    for part in ic:
                        if isinstance(part, dict) and part.get("text"):
                            parts.append(str(part["text"]))

    instructions = data.get("instructions")
    if isinstance(instructions, str):
        parts.append(instructions)

    system = data.get("system")
    if isinstance(system, str):
        parts.append(system)

    tools = data.get("tools") or data.get("functions")
    if tools:
        try:
            parts.append(json.dumps(tools))
        except Exception:
            pass

    if parts:
        return " ".join(parts)
    try:
        raw = req_body.decode("utf-8", errors="replace")
        return raw if len(raw) < 10000 else ""
    except Exception:
        return ""


def _extract_usage_dict(u: dict) -> tuple:
    """Normalize usage dict across OpenAI, OpenRouter, Anthropic, Gemini, Ollama, DeepSeek.
    Returns (prompt_tokens, completion_tokens, total_tokens, cached_tokens).
    """
    if not isinstance(u, dict):
        return 0, 0, 0, 0

    prompt = (
        _num(u.get("prompt_tokens"))
        or _num(u.get("input_tokens"))
        or _num(u.get("promptTokenCount"))
        or _num(u.get("prompt_token_count"))
        or _num(u.get("prompt_eval_count"))
    )

    completion = (
        _num(u.get("completion_tokens"))
        or _num(u.get("output_tokens"))
        or _num(u.get("candidatesTokenCount"))
        or _num(u.get("candidates_token_count"))
        or _num(u.get("eval_count"))
    )

    det = u.get("prompt_tokens_details")
    det_cached = _num(det.get("cached_tokens")) if isinstance(det, dict) else 0
    openai_cached = max(
        _num(u.get("cached_tokens")),
        _num(u.get("prompt_cache_hit_tokens")),
        _num(u.get("cachedContentTokenCount")),
        _num(u.get("cached_content_token_count")),
        det_cached,
    )
    anthropic_cached = (
        _num(u.get("cache_read_input_tokens"))
        + _num(u.get("cache_creation_input_tokens"))
    )
    cached = max(openai_cached, anthropic_cached)

    total = (
        _num(u.get("total_tokens"))
        or _num(u.get("totalTokenCount"))
        or _num(u.get("total_token_count"))
    )

    # Anthropic native: input_tokens does NOT include cached tokens, which are billed on top
    if anthropic_cached > 0 and not total and (u.get("input_tokens") is not None or u.get("output_tokens") is not None):
        total = prompt + completion + anthropic_cached
    elif total <= 0:
        total = prompt + completion
    else:
        # total_tokens in OpenAI/Gemini includes cached tokens; make sure completion isn't dropped
        total = max(total, prompt + completion)

    return prompt, completion, total, cached


_USAGE_KEYS = (
    "total_tokens", "input_tokens", "prompt_tokens",
    "output_tokens", "completion_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
    "promptTokenCount", "candidatesTokenCount", "totalTokenCount",
    "cachedContentTokenCount", "prompt_token_count", "candidates_token_count",
    "total_token_count", "cached_content_token_count",
    "prompt_eval_count", "eval_count"
)


def _find_usage(obj):
    if isinstance(obj, dict):
        u = obj.get("usage") or obj.get("usageMetadata") or obj.get("usage_metadata")
        if isinstance(u, dict) and any(k in u for k in _USAGE_KEYS):
            return u
        if any(k in obj for k in _USAGE_KEYS):
            return obj
        for v in obj.values():
            r = _find_usage(v)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_usage(v)
            if r is not None:
                return r
    return None


def extract_usage(data) -> tuple:
    """Return (billable_tokens, cached_tokens)."""
    if not isinstance(data, dict):
        return 0, 0
    u = _find_usage(data)
    if not isinstance(u, dict):
        return 0, 0
    _, _, total, cached = _extract_usage_dict(u)
    return total, cached


def _extract_stream_text_and_usages(stream_bytes: bytes) -> tuple:
    """Parse SSE stream to extract both generated text and all usage dicts."""
    try:
        raw = stream_bytes.decode("utf-8", errors="replace")
    except Exception:
        return "", []

    usages: List[dict] = []
    text_parts: List[str] = []
    blocks = re.split(r'\r?\n\r?\n', raw)
    for block in blocks:
        if not block.strip():
            continue
        data_lines: List[str] = []
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            if block.strip().startswith("{") and block.strip().endswith("}"):
                data_lines.append(block.strip())
            else:
                continue
        payload = "\n".join(data_lines).strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except Exception:
            continue

        if isinstance(obj, dict):
            u = _find_usage(obj)
            if isinstance(u, dict):
                usages.append(u)

            # OpenAI chat chunk
            choices = obj.get("choices")
            if isinstance(choices, list) and choices:
                c0 = choices[0]
                if isinstance(c0, dict):
                    delta = c0.get("delta")
                    if isinstance(delta, dict):
                        if delta.get("content"):
                            text_parts.append(str(delta["content"]))
                        if delta.get("reasoning_content"):
                            text_parts.append(str(delta["reasoning_content"]))
                    elif c0.get("text"):
                        text_parts.append(str(c0["text"]))
            # Anthropic streaming chunk
            if obj.get("type") == "content_block_delta":
                delta = obj.get("delta")
                if isinstance(delta, dict) and delta.get("text"):
                    text_parts.append(str(delta["text"]))
            # OpenAI Responses API streaming chunk
            if obj.get("type") == "response.output_text.delta" and obj.get("delta"):
                text_parts.append(str(obj["delta"]))
            # Gemini streaming chunk
            candidates = obj.get("candidates")
            if isinstance(candidates, list) and candidates:
                cand0 = candidates[0]
                if isinstance(cand0, dict):
                    parts = cand0.get("content", {}).get("parts", [])
                    for p in parts:
                        if isinstance(p, dict) and p.get("text"):
                            text_parts.append(str(p["text"]))
            # Ollama streaming chunk
            if obj.get("response"):
                text_parts.append(str(obj["response"]))

    return "".join(text_parts), usages


def _combine_stream_usage(usages: List[dict]) -> tuple:
    """Merge stream usage chunks (OpenAI final chunk, Anthropic events, Gemini, etc.)."""
    if not usages:
        return 0, 0
    max_prompt = 0
    max_completion = 0
    max_total = 0
    max_cached = 0
    is_anthropic = False

    for u in usages:
        p, c, tot, cach = _extract_usage_dict(u)
        if p > max_prompt:
            max_prompt = p
        if c > max_completion:
            max_completion = c
        if tot > max_total:
            max_total = tot
        if cach > max_cached:
            max_cached = cach
        if "cache_read_input_tokens" in u or "cache_creation_input_tokens" in u:
            is_anthropic = True

    if is_anthropic:
        total = max_prompt + max_completion + max_cached
        return total, max_cached

    calc_total = max_prompt + max_completion
    final_total = max(max_total, calc_total)
    return final_total, max_cached


def count_tokens(req_body: bytes, resp_body: bytes, data=None) -> tuple:
    total, cached = extract_usage(data)
    if total > 0:
        return total, cached

    # Fallback estimation when upstream omits usage block
    prompt_text = _extract_prompt_text(req_body)
    comp_text = ""
    if isinstance(data, dict):
        choices = data.get("choices")
        if isinstance(choices, list) and choices:
            c0 = choices[0]
            if isinstance(c0, dict):
                msg = c0.get("message")
                if isinstance(msg, dict) and msg.get("content"):
                    comp_text = str(msg["content"])
                elif c0.get("text"):
                    comp_text = str(c0["text"])
        if not comp_text and data.get("content"):
            content = data["content"]
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("text"):
                        comp_text += str(c["text"])
            elif isinstance(content, str):
                comp_text = content
        if not comp_text and isinstance(data.get("output"), list):
            for out_item in data["output"]:
                if isinstance(out_item, dict) and isinstance(out_item.get("content"), list):
                    for part in out_item["content"]:
                        if isinstance(part, dict) and part.get("text"):
                            comp_text += str(part["text"])
    prompt_est = estimate_tokens(prompt_text)
    comp_est = estimate_tokens(comp_text)
    if prompt_est or comp_est:
        return max(1, prompt_est + comp_est), 0
    return max(1, (len(req_body) + len(resp_body)) // 4), 0


def count_stream_tokens(req_body: bytes, stream_bytes: bytes) -> tuple:
    gen_text, usages = _extract_stream_text_and_usages(stream_bytes)
    total, cached = _combine_stream_usage(usages)
    if total > 0:
        return total, cached

    # Fallback estimation: use actual prompt + generated text, not raw SSE wire overhead
    prompt_text = _extract_prompt_text(req_body)
    prompt_est = estimate_tokens(prompt_text)
    comp_est = estimate_tokens(gen_text)
    est_total = max(1, prompt_est + comp_est)
    return est_total, 0


def _parse_retry_after(headers=None) -> float:
    if headers:
        ra = headers.get("retry-after") if hasattr(headers, "get") else None
        if ra:
            try:
                return max(3.0, min(300.0, float(str(ra).strip())))
            except ValueError:
                pass
        for h in ("x-ratelimit-reset-requests", "x-ratelimit-reset", "ratelimit-reset"):
            val = headers.get(h) if hasattr(headers, "get") else None
            if val:
                try:
                    cleaned = str(val).strip().rstrip("s").rstrip("m")
                    return max(3.0, min(300.0, float(cleaned)))
                except ValueError:
                    pass
    return 15.0


@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg_app
    from store import FileStore, build_store
    store = build_store(KEYS_FILE)
    try:
        await store.connect()
        pool.store_ok = True
        pool.last_store_error = ""
        print(f"[store] using {store.label}")
    except Exception as e:
        err_msg = str(e)
        print(f"[store] Mongo connect failed: {err_msg}; falling back to local file")
        pool.store_ok = False
        pool.last_store_error = f"Mongo connect failed: {err_msg[:120]}"
        store = FileStore(KEYS_FILE)
    app.state.store = store
    await pool.use_store(store)
    await sites.attach(store)
    await _load_cached_openai_endpoints(store)
    print(f"[sites] loaded: {[(s['id'], s['url']) for s in sites.sites]} (/v1→V1, /v2→V2…)")

    async def _flusher():
        while True:
            await asyncio.sleep(max(1, FLUSH_SEC))
            try:
                ok = await pool.outbox.flush(store)
            except Exception as e:
                ok = False
                pool.last_store_error = str(e)[:200]
                print(f"[outbox] flush crashed: {e}")
            pool.store_ok = ok
            if not ok:
                pool.last_store_error = pool.last_store_error or "flush failed"

    async def _auto_resetter():
        """Reset scheduled sites even when Telegram is down.

        Ordering is deterministic (first available key), so after any reset
        the site starts again from key 1 automatically.
        """
        while True:
            await asyncio.sleep(30)
            try:
                due = await sites.take_due()
            except Exception as e:
                print(f"[sites] reset check failed: {e}")
                continue
            for sid in due:
                try:
                    await pool.reset_usage(sid)
                except Exception as e:
                    print(f"[sites] auto-reset {sid} failed: {e}")
                    continue
                print(f"[sites] auto-reset {sid}: budgets zeroed, sequence back to key 1")
                if tg_app is not None:
                    for aid in TELEGRAM_ADMIN_IDS:
                        try:
                            await tg_app.bot.send_message(
                                int(aid),
                                f"🔁 <code>{sid}</code> usage auto-reset — sequence starts at key 1.",
                                parse_mode="HTML")
                        except Exception:
                            pass

    async def _endpoint_syncer():
        """Periodically sync latest OpenAI API endpoints from official OpenAPI spec."""
        if OPENAI_ENDPOINTS_SYNC_HOURS <= 0:
            return
        await asyncio.sleep(5)
        while True:
            try:
                await sync_openai_endpoints(store)
            except Exception as e:
                print(f"[endpoints] auto-sync failed: {e}")
            await asyncio.sleep(max(300.0, OPENAI_ENDPOINTS_SYNC_HOURS * 3600.0))

    async def _start_ipv6_loopback_bridge(port: int):
        """Bridge [::1]:port -> 127.0.0.1:port so `localhost` tunnel origins work when uvicorn binds 0.0.0.0."""
        async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
            up_writer = None
            try:
                up_reader, up_writer = await asyncio.open_connection("127.0.0.1", port)
                async def _pump(src: asyncio.StreamReader, dst: asyncio.StreamWriter):
                    try:
                        while True:
                            chunk = await src.read(65536)
                            if not chunk:
                                break
                            dst.write(chunk)
                            await dst.drain()
                    except Exception:
                        pass
                    finally:
                        try:
                            if dst.can_write_eof():
                                dst.write_eof()
                        except Exception:
                            pass
                await asyncio.gather(_pump(reader, up_writer), _pump(up_reader, writer))
            except Exception:
                pass
            finally:
                for w in (writer, up_writer):
                    if w is not None:
                        try:
                            w.close()
                        except Exception:
                            pass

        try:
            srv = await asyncio.start_server(_pipe, host="::1", port=port)
            print(f"[network] IPv6 loopback bridge listening on [::1]:{port} -> 127.0.0.1:{port}")
            return srv
        except OSError:
            return None

    async def _notify_tunnel_502(detail: str, active_port: int):
        if tg_app is None or not TELEGRAM_ADMIN_IDS:
            return
        now = time.time()
        if now - _CLOUDFLARED_STATUS.get("_last_alert_at", 0) < 120:
            return
        _CLOUDFLARED_STATUS["_last_alert_at"] = now
        from html import escape as _he
        msg = (
            "⚠️ <b>Cloudflare Tunnel 502 (Origin Unreachable)</b>\n"
            f"<code>{_he(detail[:180])}</code>\n\n"
            f"In Cloudflare Zero Trust → Tunnels → Public Hostname, set:\n"
            f"• <b>Type:</b> <code>HTTP</code> (not HTTPS)\n"
            f"• <b>URL:</b> <code>127.0.0.1:{active_port}</code>"
        )
        for aid in TELEGRAM_ADMIN_IDS:
            try:
                await tg_app.bot.send_message(int(aid), msg, parse_mode="HTML")
            except Exception:
                pass

    async def _cloudflared_supervisor():
        """Auto-start and supervise `cloudflared tunnel run` when CLOUDFLARED_TUNNEL_TOKEN is set."""
        token = get_cloudflared_token()
        if not token:
            _CLOUDFLARED_STATUS.update({"state": "disabled", "pid": None, "error": ""})
            return
        bin_path = await ensure_cloudflared_binary()
        if not bin_path:
            if not _CLOUDFLARED_STATUS.get("error"):
                _CLOUDFLARED_STATUS["error"] = "cloudflared binary unavailable"
            _CLOUDFLARED_STATUS["state"] = "error"
            return
        _CLOUDFLARED_STATUS["binary"] = bin_path
        active_port = get_active_port()
        backoff = 2.0
        proc = None
        try:
            while True:
                child_env = os.environ.copy()
                child_env["TUNNEL_TOKEN"] = token
                _CLOUDFLARED_STATUS["state"] = "starting"
                _CLOUDFLARED_STATUS["error"] = ""
                try:
                    proc = await asyncio.create_subprocess_exec(
                        bin_path,
                        "tunnel",
                        "--no-autoupdate",
                        "run",
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        env=child_env,
                    )
                except Exception as e:
                    _CLOUDFLARED_STATUS["state"] = "error"
                    _CLOUDFLARED_STATUS["pid"] = None
                    _CLOUDFLARED_STATUS["error"] = str(e)[:180]
                    print(f"[cloudflared] failed to launch: {e}")
                    await asyncio.sleep(backoff)
                    backoff = min(30.0, backoff * 2)
                    continue

                _CLOUDFLARED_STATUS["pid"] = proc.pid
                _CLOUDFLARED_STATUS["state"] = "running"
                _CLOUDFLARED_STATUS["started_at"] = time.time()
                print(
                    f"[cloudflared] tunnel process started (pid={proc.pid}); "
                    f"ensure Cloudflare Public Hostname points to HTTP -> 127.0.0.1:{active_port}"
                )
                last_line = ""
                if proc.stdout is not None:
                    async for raw_line in proc.stdout:
                        line = raw_line.decode("utf-8", errors="replace").strip()
                        if not line:
                            continue
                        if token in line:
                            line = line.replace(token, "***")
                        low = line.lower()
                        if "registered tunnel connection" in low:
                            _CLOUDFLARED_STATUS["state"] = "connected"
                            _CLOUDFLARED_STATUS["error"] = ""
                            backoff = 2.0
                        if any(w in low for w in ("unable to reach the origin", "err ", "error=", "failed", "unauthorized", "invalid")):
                            last_line = line[:200]
                            _CLOUDFLARED_STATUS["error"] = last_line
                            if "unable to reach the origin" in low or "connection refused" in low or "tls:" in low:
                                asyncio.create_task(_notify_tunnel_502(last_line, active_port))
                        print(f"[cloudflared] {line}")
                rc = await proc.wait()
                _CLOUDFLARED_STATUS["pid"] = None
                _CLOUDFLARED_STATUS["restarts"] += 1
                _CLOUDFLARED_STATUS["state"] = "error"
                _CLOUDFLARED_STATUS["error"] = last_line or f"exited with code {rc}"
                print(f"[cloudflared] exited (code={rc}); restarting in {backoff:.0f}s")
                await asyncio.sleep(backoff)
                backoff = min(30.0, backoff * 2)
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            _CLOUDFLARED_STATUS.update({"state": "stopped", "pid": None})
            raise

    ipv6_bridge = await _start_ipv6_loopback_bridge(get_active_port())
    flush_task = asyncio.create_task(_flusher())
    reset_task = asyncio.create_task(_auto_resetter())
    endpoint_task = asyncio.create_task(_endpoint_syncer())
    tunnel_task = asyncio.create_task(_cloudflared_supervisor())

    if TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_IDS:
        try:
            from bot import build_bot_app
            tg_app = build_bot_app(pool)
            await tg_app.initialize()
            await tg_app.start()
            await tg_app.updater.start_polling(
                drop_pending_updates=True,
                poll_interval=0.5,
                timeout=30,
                bootstrap_retries=-1,
            )
        except Exception as e:
            print(f"[telegram] failed to start: {e}")
            tg_app = None
    else:
        print("[telegram] disabled (set TELEGRAM_BOT_TOKEN + TELEGRAM_ADMIN_IDS to enable)")
    yield
    flush_task.cancel()
    reset_task.cancel()
    endpoint_task.cancel()
    tunnel_task.cancel()
    if ipv6_bridge is not None:
        ipv6_bridge.close()
        try:
            await ipv6_bridge.wait_closed()
        except Exception:
            pass
    try:
        await tunnel_task
    except asyncio.CancelledError:
        pass
    except Exception:
        pass
    try:
        await pool.outbox.flush(store)
        pool.store_ok = True
    except Exception as e:
        pool.store_ok = False
        print(f"[outbox] shutdown flush failed: {e}")
    await site_clients.close_all()
    if tg_app is not None:
        try:
            await tg_app.updater.stop()
            await tg_app.stop()
            await tg_app.shutdown()
        except Exception:
            pass
    try:
        await app.state.store.close()
    except Exception:
        pass


app = FastAPI(title="AI Key Rotating Proxy", version="1.9.1", lifespan=lifespan)

from fastapi.middleware.cors import CORSMiddleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

bearer_scheme = HTTPBearer(auto_error=False)


async def check_proxy_auth(request: Request,
                           cred: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)):
    if not PROXY_API_KEY:
        return
    if cred is not None and cred.credentials == PROXY_API_KEY:
        return
    if request.headers.get("x-api-key") == PROXY_API_KEY:
        return
    if request.headers.get("x-goog-api-key") == PROXY_API_KEY:
        return
    if request.query_params.get("key") == PROXY_API_KEY:
        return
    raise HTTPException(status_code=401, detail="Invalid proxy API key")


def check_exhausted(status_code: int, body_text: str) -> Optional[str]:
    if status_code == 429:
        return None  # 429 is a temporary rate-limit, NEVER permanent quota exhaustion!
    low = body_text.lower()
    # Client errors regarding invalid or unavailable models should NEVER exhaust the key
    if "model" in low and any(
        kw in low for kw in ("not available", "invalid", "not found", "access_denied", "does not exist", "unknown model")
    ):
        return None
    if any(kw in low for kw in ("content_filter", "moderation", "safety")):
        return None
    if status_code == 402:
        return "provider quota exhausted (402)"
    if status_code == 401:
        return "invalid/unauthorized key (401)"
    if status_code == 403:
        # Only mark 403 exhausted if it explicitly refers to account suspension or balance
        if any(m in low for m in EXHAUSTED_MARKERS) or "deactivated" in low or "suspended" in low:
            return "access forbidden (403)"
        return None
    for m in EXHAUSTED_MARKERS:
        if m in low:
            return f"provider quota exhausted ({m})"
    return None


def is_exhausted(status_code: int, body_text: str) -> bool:
    return check_exhausted(status_code, body_text) is not None


def _retryable(status_code: int, body_text: str) -> bool:
    return status_code in (429, 500, 502, 503, 504) or is_exhausted(status_code, body_text)


def _wants_stream(request: Request, body: bytes) -> bool:
    if body:
        try:
            data = json.loads(body)
            if isinstance(data, dict) and data.get("stream") is True:
                return True
        except Exception:
            pass
    return "text/event-stream" in request.headers.get("accept", "").lower()


_DROP_HEADERS = {
    "host",
    "authorization",
    "x-api-key",
    "x-goog-api-key",
    "x-site",
    "content-length",
    "connection",
    "accept-encoding",
    "content-encoding",
    "transfer-encoding",
    "keep-alive",
    "te",
    "trailers",
    "upgrade",
    "proxy-connection",
    "proxy-authorization",
    "forwarded",
}

_BUILTIN_API_ENDPOINTS = (
    "/chat/completions",
    "/completions",
    "/responses/input_tokens",
    "/responses/compact",
    "/responses",
    "/conversations",
    "/embeddings",
    "/images/generations",
    "/images/edits",
    "/images/variations",
    "/videos/generations",
    "/videos",
    "/audio/transcriptions",
    "/audio/translations",
    "/audio/speech",
    "/realtime/sessions",
    "/realtime/transcription_sessions",
    "/realtime/calls",
    "/realtime",
    "/moderations",
    "/models",
    "/files",
    "/batches",
    "/uploads",
    "/vector_stores",
    "/assistants",
    "/threads",
    "/fine_tuning",
    "/containers",
    "/evals",
    "/messages/count_tokens",
    "/messages",
)

_KNOWN_API_ENDPOINTS: List[str] = list(_BUILTIN_API_ENDPOINTS)
_OPENAI_ENDPOINTS_SYNCED_AT: float = 0.0
_OPENAI_ENDPOINTS_SYNC_ERROR: str = ""


def parse_openapi_paths(spec_text: str) -> List[str]:
    """Extract normalized OpenAI endpoint prefixes from OpenAPI YAML/JSON spec text."""
    discovered: List[str] = []
    seen = set()

    def _add_path(p: str):
        p = p.strip().strip('"').strip("'")
        if not p.startswith("/"):
            return
        if p.startswith("/v1/"):
            p = p[3:]
        # Keep static prefix up to first path parameter (e.g. /responses/{id}/compact -> /responses)
        static = p.split("/{", 1)[0].rstrip("/")
        if not static or static == "/":
            return
        if static not in seen:
            seen.add(static)
            discovered.append(static)

    stripped = spec_text.lstrip()
    if stripped.startswith("{"):
        try:
            doc = json.loads(spec_text)
            for p in (doc.get("paths") or {}).keys():
                _add_path(str(p))
            return discovered
        except Exception:
            pass

    in_paths = False
    for line in spec_text.splitlines():
        if re.match(r"^paths:\s*$", line):
            in_paths = True
            continue
        if in_paths:
            if line and not line[0].isspace():
                break
            m = re.match(r"^\s{2}(/[^\s:]+):\s*$", line)
            if m:
                _add_path(m.group(1))
    return discovered


def _merge_known_endpoints(extra: List[str]) -> int:
    added = 0
    existing = set(_KNOWN_API_ENDPOINTS)
    for ep in extra:
        if ep and ep.startswith("/") and ep not in existing:
            _KNOWN_API_ENDPOINTS.append(ep)
            existing.add(ep)
            added += 1
    return added


async def _load_cached_openai_endpoints(store) -> None:
    global _OPENAI_ENDPOINTS_SYNCED_AT
    if store is None:
        return
    try:
        doc = await store.load_meta("openai_endpoints")
    except Exception:
        return
    if isinstance(doc, dict):
        eps = doc.get("endpoints")
        if isinstance(eps, list):
            _merge_known_endpoints([str(x) for x in eps])
        _OPENAI_ENDPOINTS_SYNCED_AT = float(doc.get("synced_at") or 0.0)


async def sync_openai_endpoints(store=None) -> Dict[str, Any]:
    """Fetch latest OpenAI OpenAPI spec and merge any newly published endpoint prefixes."""
    global _OPENAI_ENDPOINTS_SYNCED_AT, _OPENAI_ENDPOINTS_SYNC_ERROR
    if not OPENAI_OPENAPI_SPEC_URL:
        return {"ok": False, "error": "OPENAI_OPENAPI_SPEC_URL is empty", "count": len(_KNOWN_API_ENDPOINTS)}
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(OPENAI_OPENAPI_SPEC_URL)
        if resp.status_code >= 400:
            _OPENAI_ENDPOINTS_SYNC_ERROR = f"HTTP {resp.status_code}"
            return {"ok": False, "error": _OPENAI_ENDPOINTS_SYNC_ERROR, "count": len(_KNOWN_API_ENDPOINTS)}
        parsed = parse_openapi_paths(resp.text)
        if not parsed:
            _OPENAI_ENDPOINTS_SYNC_ERROR = "no endpoints parsed from spec"
            return {"ok": False, "error": _OPENAI_ENDPOINTS_SYNC_ERROR, "count": len(_KNOWN_API_ENDPOINTS)}
        added = _merge_known_endpoints(parsed)
        _OPENAI_ENDPOINTS_SYNCED_AT = time.time()
        _OPENAI_ENDPOINTS_SYNC_ERROR = ""
        target_store = store or getattr(app.state, "store", None)
        if target_store is not None:
            try:
                await target_store.save_meta("openai_endpoints", {
                    "endpoints": _KNOWN_API_ENDPOINTS,
                    "synced_at": _OPENAI_ENDPOINTS_SYNCED_AT,
                })
            except Exception as e:
                print(f"[endpoints] cache save failed: {e}")
        print(f"[endpoints] OpenAI spec synced: {len(_KNOWN_API_ENDPOINTS)} total (+{added} new)")
        return {"ok": True, "added": added, "count": len(_KNOWN_API_ENDPOINTS), "synced_at": _OPENAI_ENDPOINTS_SYNCED_AT}
    except Exception as e:
        _OPENAI_ENDPOINTS_SYNC_ERROR = str(e)[:150]
        return {"ok": False, "error": _OPENAI_ENDPOINTS_SYNC_ERROR, "count": len(_KNOWN_API_ENDPOINTS)}


def build_upstream_candidates(base_url: str, raw_path: str, query: str = "") -> List[str]:
    """Build ordered upstream URL candidates handling missing/duplicated /v1 and full endpoint URLs."""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return []
    parsed = urlparse(base)
    base_path = parsed.path.rstrip("/")

    path = raw_path if raw_path.startswith("/") else f"/{raw_path}"

    # Strip proxy auth query key if present
    q_suffix = ""
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        if PROXY_API_KEY:
            pairs = [(k, v) for k, v in pairs if not (k == "key" and v == PROXY_API_KEY)]
        if pairs:
            q_suffix = f"?{urlencode(pairs)}"

    # If user pasted a full endpoint URL (e.g. .../v1/chat/completions) into site config, strip the endpoint suffix
    for ep in _KNOWN_API_ENDPOINTS:
        if base_path.endswith(ep) and (any(path == k or path.startswith(k + "/") or path == f"/v1{k}" for k in _KNOWN_API_ENDPOINTS)):
            base = base[:-len(ep)].rstrip("/")
            base_path = base_path[:-len(ep)].rstrip("/")
            break

    has_version_prefix = bool(
        re.search(r"/(?:v\d+(?:alpha|beta)?|openai|compatible-mode/v\d+)$", base_path, re.I)
    )

    # Deduplicate overlapping base path (e.g. base=/api/v1 and path=/api/v1/chat/completions)
    if base_path and (path == base_path or path.startswith(base_path + "/")):
        path = path[len(base_path):] or ""
    # Strip leading /v1 segment ONLY when exact segment (not /v1beta) and base already has a version/api segment
    elif has_version_prefix and (path == "/v1" or path.startswith("/v1/")):
        path = path[3:] or ""

    direct_url = f"{base}{path}{q_suffix}"
    is_known_ep = any(path == ep or path.startswith(ep + "/") for ep in _KNOWN_API_ENDPOINTS)
    has_req_prefix = bool(re.match(r"^/(?:v\d+|api/|openai/)", path, re.I))

    if not has_version_prefix and is_known_ep and not has_req_prefix:
        v1_url = f"{base}/v1{path}{q_suffix}"
        if not base_path:
            # Bare domain (https://newsite.com): try /v1/... first, fall back to direct /... on 404/405
            return [v1_url, direct_url]
        # Non-versioned sub-path (e.g. https://site.com/api): try direct first, fall back to .../v1/...
        return [direct_url, v1_url]

    return [direct_url]


def build_upstream_headers(
    incoming: Request,
    api_key: str,
    site_id: Optional[str] = None,
    upstream_url: str = "",
    clean_path: str = "",
) -> dict:
    h = {}
    for k, v in incoming.headers.items():
        kl = k.lower()
        if kl in _DROP_HEADERS or kl.startswith("cf-") or kl.startswith("x-forwarded-"):
            continue
        h[k] = v
    # Request uncompressed identity stream so upstream never sends zstd/br/gzip binary chunks into SSE
    h["Accept-Encoding"] = "identity"

    up_low = upstream_url.lower()
    path_low = clean_path.lower()
    is_anthropic = (
        "anthropic.com" in up_low
        or path_low.endswith("/messages")
        or path_low.endswith("/messages/count_tokens")
    )
    is_gemini_native = (
        "generativelanguage.googleapis.com" in up_low
        and "/openai" not in up_low
    )
    client_used_x_api_key = any(k.lower() == "x-api-key" for k in incoming.headers.keys())
    is_openai_path = any(
        path_low == ep or path_low.startswith(ep + "/")
        for ep in _KNOWN_API_ENDPOINTS
        if ep not in ("/messages", "/messages/count_tokens")
    )

    if is_gemini_native:
        h["x-goog-api-key"] = api_key
    elif is_anthropic:
        h["X-Api-Key"] = api_key
        if "anthropic.com" in up_low and not any(k.lower() == "anthropic-version" for k in h):
            h["anthropic-version"] = "2023-06-01"
    elif client_used_x_api_key and not is_openai_path:
        h["X-Api-Key"] = api_key
    else:
        h["Authorization"] = f"Bearer {api_key}"

    referer, title = HTTP_REFERER, X_TITLE
    if site_id is not None:
        s = sites.get_site(site_id)
        if s:
            referer = s.get("referer") or HTTP_REFERER
            title = s.get("title") or X_TITLE
    if referer:
        h["HTTP-Referer"] = referer
    if title:
        h["X-Title"] = title
    return h


@app.get("/health")
async def health():
    st = await pool.status()
    avail = sum(1 for s in st if s["available"])
    used = sum(s["tokens_used"] for s in st)
    caps = [s["limit"] for s in st]
    cap = sum(caps) if caps and all(c > 0 for c in caps) else None
    return {
        "ok": True,
        "mode": "path-pinned",
        "port": get_active_port(),
        "sites": [s["id"] for s in sites.sites],
        "keys_total": len(st),
        "keys_available": avail,
        "tokens_used_total": used,
        "tokens_capacity_total": cap,
        "openai_endpoints_count": len(_KNOWN_API_ENDPOINTS),
        "openai_endpoints_synced_at": _OPENAI_ENDPOINTS_SYNCED_AT,
        "store": pool.store.label if pool.store else "none",
        "store_ok": pool.store_ok,
        "store_error": pool.last_store_error,
        "pending_updates": pool.pending_count(),
        "cloudflared": get_cloudflared_status(),
    }


@app.post("/endpoints/sync")
async def endpoints_sync(_=Depends(check_proxy_auth)):
    return await sync_openai_endpoints(getattr(app.state, "store", None))


@app.get("/keys/status")
async def keys_status(_=Depends(check_proxy_auth)):
    st = await pool.status()
    used = sum(s["tokens_used"] for s in st)
    caps = [s["limit"] for s in st]
    cap = sum(caps) if caps and all(c > 0 for c in caps) else None
    return {"overall": {"tokens_used": used, "capacity": cap}, "keys": st}


@app.post("/keys/reload")
async def keys_reload(_=Depends(check_proxy_auth)):
    load_dotenv(override=True)
    if pool.store is not None and getattr(pool.store, "name", "") == "mongo":
        await pool.use_store(pool.store)
    else:
        await pool.reload(parse_keys(os.getenv("API_KEYS", "")))
    return {"reloaded": pool.size}


@app.get("/", response_class=PlainTextResponse)
async def root():
    return "AI rotating proxy running. Use /v1/chat/completions with your PROXY_API_KEY."


from webapp import register_webapp_routes
register_webapp_routes(
    app,
    pool=pool,
    sites=sites,
    get_domain_url=get_domain_url,
    sync_openai_endpoints=sync_openai_endpoints,
    health_fn=health,
    check_proxy_auth=check_proxy_auth,
    scan_free_ports_fn=scan_free_ports,
    set_env_port_fn=set_env_port,
    build_upstream_candidates_fn=build_upstream_candidates,
)


def _resolve_site_and_path(request: Request):
    """Determine target site_id and normalized upstream path from X-Site header or /vN prefix."""
    raw_path = request.url.path
    site_ov = (request.headers.get("x-site") or "").strip()
    site_id = None

    # Only match /v1, /v2, ..., /v10 (not /v1beta, /v1alpha, etc.)
    m = re.match(r"^/[vV](\d+)(/.*)?$", raw_path)
    if m:
        sid = "V" + m.group(1)
        rest = m.group(2)
        if rest is None and request.method == "GET" and not site_ov:
            if sites.get_site(sid) is None:
                return None, raw_path, JSONResponse(
                    status_code=400,
                    content={"error": f"unknown site '{sid}'. Use /sites in Telegram to list V1, V2, ..."},
                )
            return None, raw_path, JSONResponse({
                "site": sid,
                "upstream": sites.resolve(sid),
                "hint": f"append an endpoint path, e.g. /v{sid[1:]}/chat/completions",
            })
        if not site_ov:
            if sites.get_site(sid) is None:
                return None, raw_path, JSONResponse(
                    status_code=400,
                    content={"error": f"unknown site '{sid}'. Use /sites in Telegram to list V1, V2, ..."},
                )
            site_id = sid
        raw_path = rest or "/"

    if site_ov:
        site_id, base_url = sites.pick(site_ov)
        if base_url is None:
            return None, raw_path, JSONResponse(
                status_code=400,
                content={"error": f"unknown site '{site_ov}'. Use /sites in Telegram to list V1, V2, ..."},
            )

    if site_id is None:
        site_id = sites.sites[0]["id"] if sites.sites else "V1"

    if sites.resolve(site_id) is None:
        return None, raw_path, JSONResponse(
            status_code=400,
            content={"error": f"unknown site '{site_id}'. Use /sites in Telegram to list V1, V2, ..."},
        )

    return site_id, raw_path, None


def _choice_has_payload(c: dict, ignore_role: bool = False) -> bool:
    """Return True if a chat/completion choice carries finish_reason, text, or non-empty delta."""
    if not isinstance(c, dict):
        return False
    if c.get("finish_reason"):
        return True
    if c.get("text"):
        return True
    delta = c.get("delta")
    if isinstance(delta, dict):
        for k, v in delta.items():
            if ignore_role and k == "role":
                continue
            if v is not None and v != "" and v != []:
                return True
    return False


def _make_finish_chunk(last_id: str, last_model: str, finish_reason: str = "stop") -> bytes:
    finish_chunk = {
        "id": last_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": last_model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
    }
    return f"data: {json.dumps(finish_chunk)}\n\n".encode("utf-8")


async def proxy_request(request: Request):
    if pool.size == 0:
        raise HTTPException(status_code=500, detail="No API_KEYS configured on proxy")

    body = await request.body()
    site_id, raw_path, early_resp = _resolve_site_and_path(request)
    if early_resp is not None:
        return early_resp

    upstream_path = raw_path
    if request.url.query:
        upstream_path += f"?{request.url.query}"

    params_note = f"{request.method} {upstream_path}"
    last_error: Optional[str] = None
    last_text: str = ""
    last_status: int = 502
    tried = 0
    # Retry only across keys that belong to this site. A one-key site must
    # not hammer the same key 30 times when the provider says 402/429.
    site_key_count = sum(1 for k in pool.keys if k.site == site_id)
    max_tries = max(1, min(MAX_RETRIES_PER_REQUEST, site_key_count))
    want_stream = _wants_stream(request, body)
    tried_keys: set = set()

    clean_path = raw_path.rstrip("/")
    is_inference = any(
        clean_path.endswith(ep)
        for ep in (
            "/chat/completions",
            "/completions",
            "/embeddings",
            "/images/generations",
            "/images/edits",
            "/images/variations",
            "/videos",
            "/videos/generations",
            "/audio/transcriptions",
            "/audio/translations",
            "/audio/speech",
            "/messages",
            "/responses",
            "/responses/compact",
            "/moderations",
            ":generateContent",
            ":streamGenerateContent",
        )
    )
    is_chat_stream = clean_path.endswith("/chat/completions") or clean_path.endswith("/completions")

    while tried < max_tries:
        sid = site_id
        ks = await pool.next_key(sid, skip=tried_keys, reserve_rpm=is_inference)
        if ks is None:
            if tried and last_error:
                return JSONResponse(
                    status_code=last_status,
                    content={"error": last_text or last_error, "proxy_note": params_note})
            rpm_wait = await pool.min_rpm_wait(sid)
            if rpm_wait is not None:
                wait_s = max(1, math.ceil(rpm_wait))
                return JSONResponse(
                    status_code=429,
                    headers={"Retry-After": str(wait_s)},
                    content={
                        "error": f"All usable keys for site {sid} hit their req/min limit. Retry after {wait_s}s.",
                        "proxy_note": params_note,
                    },
                )
            raise HTTPException(
                status_code=503,
                detail=f"No usable keys for site {sid}. Budgets full, disabled, or none assigned.",
            )
        tried += 1
        tried_keys.add(ks.key)
        base_url = sites.resolve(sid) or ""
        url_candidates = build_upstream_candidates(base_url, raw_path, request.url.query)
        timeout = site_timeout(sid)

        if want_stream:
            body_out = body
            client_wanted_usage = False
            req_model = ""
            if is_chat_stream:
                try:
                    payload = json.loads(body) if body else {}
                    if isinstance(payload, dict):
                        req_model = str(payload.get("model") or "")
                        so = payload.get("stream_options")
                        if isinstance(so, dict) and so.get("include_usage"):
                            client_wanted_usage = True
                        if not isinstance(so, dict):
                            payload["stream_options"] = {"include_usage": True}
                            body_out = json.dumps(payload).encode()
                        elif "include_usage" not in so:
                            so["include_usage"] = True
                            payload["stream_options"] = so
                            body_out = json.dumps(payload).encode()
                except Exception:
                    body_out = body

            sresp = None
            body_sent = body_out
            net_err: Optional[str] = None
            stream_timeout = httpx.Timeout(connect=15.0, read=max(float(timeout), 300.0), write=30.0, pool=15.0)
            for idx, upstream_url in enumerate(url_candidates):
                headers = build_upstream_headers(request, ks.key, sid, upstream_url=upstream_url, clean_path=clean_path)
                # Try with stream_options; if upstream rejects it (400/422), retry once with original body
                payload_attempts = [body_out] if body_out == body else [body_out, body]
                for pidx, attempt_body in enumerate(payload_attempts):
                    for sock_try in range(2):
                        sclient = await site_clients.get(sid)
                        try:
                            try:
                                sreq = sclient.build_request(
                                    request.method, upstream_url, content=attempt_body,
                                    headers=headers, timeout=stream_timeout,
                                )
                            except TypeError:
                                sreq = sclient.build_request(
                                    request.method, upstream_url, content=attempt_body, headers=headers,
                                )
                            sresp = await sclient.send(sreq, stream=True)
                            body_sent = attempt_body
                            break
                        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError) as e:
                            net_err = f"network error with {ks.masked}: {e}"
                            sresp = None
                            await site_clients.reset(sid)
                            if sock_try == 0:
                                continue
                            break
                        except httpx.RequestError as e:
                            net_err = f"network error with {ks.masked}: {e}"
                            sresp = None
                            break
                    if sresp is None:
                        break
                    if sresp.status_code in (400, 422) and pidx + 1 < len(payload_attempts):
                        await sresp.aread()
                        await sresp.aclose()
                        sresp = None
                        continue
                    break
                if sresp is None:
                    break
                if sresp.status_code in (404, 405) and idx + 1 < len(url_candidates):
                    await sresp.aread()
                    await sresp.aclose()
                    sresp = None
                    continue
                break

            if sresp is None:
                last_error = net_err or f"network error with {ks.masked}"
                await pool.mark_failed(ks)
                continue

            if sresp.status_code >= 400:
                raw = await sresp.aread()
                await sresp.aclose()
                try:
                    text = raw[:2000].decode("utf-8", errors="replace")
                except Exception:
                    text = ""
                last_error = f"{ks.masked} -> {sresp.status_code}: {text[:300]}"
                last_text = text
                last_status = sresp.status_code
                ex_reason = check_exhausted(sresp.status_code, text)
                if ex_reason:
                    await pool.mark_exhausted(ks, reason=ex_reason)
                elif sresp.status_code == 429:
                    retry_sec = _parse_retry_after(sresp.headers)
                    await pool.mark_rate_limited(ks, retry_sec)
                else:
                    await pool.mark_failed(ks)
                if _retryable(sresp.status_code, text):
                    continue
                return JSONResponse(status_code=sresp.status_code,
                                    content={"error": text, "proxy_note": params_note})
            await pool.mark_success(ks, is_inference=is_inference)

            async def gen(
                _r=sresp,
                _k=ks,
                _b=body_sent,
                _want_usage=client_wanted_usage,
                _chat_stream=is_chat_stream,
                _req_model=req_model,
            ):
                buf = bytearray()
                line_buf = ""
                saw_finish = False
                saw_tool_calls = False
                last_id = "chatcmpl"
                last_model = _req_model
                done_seen = False

                # Stream decompression fallback if upstream ignores identity and forces gzip/deflate
                ce = (_r.headers.get("content-encoding") or "").lower()
                decompressor = None
                if "gzip" in ce:
                    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                elif "deflate" in ce:
                    decompressor = zlib.decompressobj()
                utf8_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

                def _process_chat_line(line: str) -> List[bytes]:
                    nonlocal saw_finish, saw_tool_calls, last_id, last_model, done_seen
                    stripped = line.strip()
                    if not stripped:
                        return [b"\n"]

                    if stripped.startswith("data:"):
                        payload_str = stripped[5:].strip()
                        if payload_str == "[DONE]":
                            if done_seen:
                                return []
                            out: List[bytes] = []
                            if not saw_finish:
                                out.append(_make_finish_chunk(
                                    last_id,
                                    last_model,
                                    "tool_calls" if saw_tool_calls else "stop",
                                ))
                                saw_finish = True
                            done_seen = True
                            out.append(b"data: [DONE]\n\n")
                            return out

                        try:
                            d = json.loads(payload_str)
                        except Exception:
                            return [(line + "\n").encode("utf-8")]

                        if isinstance(d, dict):
                            if d.get("id"):
                                last_id = d["id"]
                            if d.get("model"):
                                last_model = d["model"]

                            choices = d.get("choices")
                            usage_val = d.get("usage")
                            has_real_usage = isinstance(usage_val, dict) and bool(usage_val)

                            if isinstance(choices, list):
                                chunk_has_finish = False
                                chunk_has_payload = False
                                for ch in choices:
                                    if not isinstance(ch, dict):
                                        continue
                                    if ch.get("finish_reason"):
                                        chunk_has_finish = True
                                    delta = ch.get("delta")
                                    if isinstance(delta, dict) and (
                                        delta.get("tool_calls") or delta.get("function_call")
                                    ):
                                        saw_tool_calls = True
                                    if _choice_has_payload(ch, ignore_role=saw_finish):
                                        chunk_has_payload = True

                                if has_real_usage:
                                    if chunk_has_payload:
                                        # Upstream sent finish_reason/content AND usage in the same chunk:
                                        # preserve choices intact, then optionally emit a clean usage chunk.
                                        if chunk_has_finish:
                                            saw_finish = True
                                        d_choices = {k: v for k, v in d.items() if k != "usage"}
                                        out_chunks = [f"data: {json.dumps(d_choices)}\n\n".encode("utf-8")]
                                        if _want_usage:
                                            d_usage = dict(d)
                                            d_usage["choices"] = []
                                            out_chunks.append(f"data: {json.dumps(d_usage)}\n\n".encode("utf-8"))
                                        return out_chunks
                                    if not _want_usage:
                                        return []
                                    d["choices"] = []
                                    return [f"data: {json.dumps(d)}\n\n".encode("utf-8")]

                                if "usage" in d and usage_val is None:
                                    d.pop("usage", None)

                                if saw_finish and choices and not chunk_has_payload:
                                    return []

                                if chunk_has_finish:
                                    saw_finish = True
                                return [f"data: {json.dumps(d)}\n\n".encode("utf-8")]

                            if has_real_usage and not _want_usage:
                                return []
                            if "usage" in d and usage_val is None:
                                d.pop("usage", None)
                            return [f"data: {json.dumps(d)}\n\n".encode("utf-8")]

                    return [(line + "\n").encode("utf-8")]

                try:
                    async for chunk in _r.aiter_bytes():
                        if decompressor is not None:
                            try:
                                chunk = decompressor.decompress(chunk)
                            except Exception as e:
                                print(f"[stream] decompression error: {e}")
                        if chunk:
                            buf.extend(chunk)
                        if not _chat_stream:
                            if chunk:
                                yield chunk
                            continue

                        line_buf += utf8_decoder.decode(chunk, final=False)
                        while "\n" in line_buf:
                            line, line_buf = line_buf.split("\n", 1)
                            for out_b in _process_chat_line(line):
                                yield out_b

                    if decompressor is not None:
                        try:
                            tail = decompressor.flush()
                        except Exception:
                            tail = b""
                        if tail:
                            buf.extend(tail)
                            if not _chat_stream:
                                yield tail
                            else:
                                line_buf += utf8_decoder.decode(tail, final=False)

                    if _chat_stream:
                        line_buf += utf8_decoder.decode(b"", final=True)
                        while "\n" in line_buf:
                            line, line_buf = line_buf.split("\n", 1)
                            for out_b in _process_chat_line(line):
                                yield out_b

                        if line_buf.strip():
                            for out_b in _process_chat_line(line_buf):
                                yield out_b

                        if not saw_finish:
                            yield _make_finish_chunk(
                                last_id,
                                last_model,
                                "tool_calls" if saw_tool_calls else "stop",
                            )
                            saw_finish = True

                        if not done_seen:
                            yield b"data: [DONE]\n\n"
                finally:
                    await _r.aclose()
                    try:
                        await pool.add_usage(_k, *count_stream_tokens(_b, bytes(buf)))
                    except Exception as e:
                        print(f"[usage] stream count error for {_k.masked}: {e}")

            return StreamingResponse(
                gen(),
                status_code=sresp.status_code,
                media_type="text/event-stream" if is_chat_stream else (sresp.headers.get("content-type") or "text/event-stream"),
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        resp = None
        net_err = None
        req_timeout = httpx.Timeout(connect=15.0, read=float(timeout), write=30.0, pool=15.0)
        for idx, upstream_url in enumerate(url_candidates):
            headers = build_upstream_headers(request, ks.key, sid, upstream_url=upstream_url, clean_path=clean_path)
            for sock_try in range(2):
                client = await site_clients.get(sid)
                try:
                    resp = await client.request(
                        request.method,
                        upstream_url,
                        content=body,
                        headers=headers,
                        timeout=req_timeout,
                    )
                    break
                except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError) as e:
                    net_err = f"network error with {ks.masked}: {e}"
                    resp = None
                    await site_clients.reset(sid)
                    if sock_try == 0:
                        continue
                    break
                except httpx.RequestError as e:
                    net_err = f"network error with {ks.masked}: {e}"
                    resp = None
                    break
            if resp is None:
                break
            if resp.status_code in (404, 405) and idx + 1 < len(url_candidates):
                continue
            break

        if resp is None:
            last_error = net_err or f"network error with {ks.masked}"
            await pool.mark_failed(ks)
            continue

        if resp.status_code < 400:
            ct = (resp.headers.get("content-type") or "").lower()
            if resp.content and "json" not in ct and not resp.content.lstrip().startswith((b"{", b"[")):
                await pool.mark_success(ks, *count_tokens(body, resp.content, None), is_inference=is_inference)
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type"),
                )
            try:
                data = resp.json() if resp.content else {}
            except Exception:
                await pool.mark_success(ks, *count_tokens(body, resp.content, None), is_inference=is_inference)
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type"),
                )
            if isinstance(data, dict):
                choices = data.get("choices")
                if isinstance(choices, list):
                    for c in choices:
                        if isinstance(c, dict):
                            msg = c.get("message")
                            if isinstance(msg, dict):
                                if not msg.get("content") and msg.get("reasoning_content"):
                                    msg["content"] = msg["reasoning_content"]
            await pool.mark_success(ks, *count_tokens(body, resp.content, data), is_inference=is_inference)
            return JSONResponse(status_code=resp.status_code, content=data)

        try:
            text = resp.text[:2000]
        except Exception:
            text = ""
        last_error = f"{ks.masked} -> {resp.status_code}: {text[:300]}"
        last_text = text
        last_status = resp.status_code
        ex_reason = check_exhausted(resp.status_code, text)
        if ex_reason:
            await pool.mark_exhausted(ks, reason=ex_reason)
        elif resp.status_code == 429:
            retry_sec = _parse_retry_after(resp.headers)
            await pool.mark_rate_limited(ks, retry_sec)
        else:
            await pool.mark_failed(ks)

        if _retryable(resp.status_code, text):
            continue

        return JSONResponse(status_code=resp.status_code, content={"error": text, "proxy_note": params_note})

    return JSONResponse(status_code=last_status,
                        content={"error": last_text or last_error or "All keys failed",
                                 "proxy_note": params_note})


# Dedicated routes for all 10 sites (V1 through V10)
for n in range(1, SiteManager.MAX_SITES + 1):
    for ep in [
        "/chat/completions",
        "/completions",
        "/responses",
        "/responses/compact",
        "/responses/input_tokens",
        "/conversations",
        "/embeddings",
        "/images/generations",
        "/images/edits",
        "/images/variations",
        "/videos",
        "/videos/generations",
        "/audio/transcriptions",
        "/audio/translations",
        "/audio/speech",
        "/moderations",
        "/messages",
    ]:
        app.add_api_route(f"/v{n}{ep}", proxy_request, methods=["POST"], dependencies=[Depends(check_proxy_auth)])
        app.add_api_route(f"/V{n}{ep}", proxy_request, methods=["POST"], dependencies=[Depends(check_proxy_auth)])
    app.add_api_route(f"/v{n}/models", proxy_request, methods=["GET"], dependencies=[Depends(check_proxy_auth)])
    app.add_api_route(f"/V{n}/models", proxy_request, methods=["GET"], dependencies=[Depends(check_proxy_auth)])
    app.add_api_route(f"/v{n}", proxy_request, methods=["GET"], dependencies=[Depends(check_proxy_auth)])
    app.add_api_route(f"/V{n}", proxy_request, methods=["GET"], dependencies=[Depends(check_proxy_auth)])

# Generic catch-all path mapping for all sites V1..V10 and unprefixed paths (e.g. /chat/completions, /v1beta/...)
app.add_api_route("/v{site}/{full_path:path}", proxy_request, methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                  dependencies=[Depends(check_proxy_auth)])
app.add_api_route("/v{site}", proxy_request, methods=["GET", "POST"],
                  dependencies=[Depends(check_proxy_auth)])
app.add_api_route("/V{site}/{full_path:path}", proxy_request, methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                  dependencies=[Depends(check_proxy_auth)])
app.add_api_route("/V{site}", proxy_request, methods=["GET", "POST"],
                  dependencies=[Depends(check_proxy_auth)])
app.add_api_route("/{full_path:path}", proxy_request, methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
                  dependencies=[Depends(check_proxy_auth)])


if __name__ == "__main__":
    import argparse
    import uvicorn
    parser = argparse.ArgumentParser(description="AI Key Rotating Proxy")
    parser.add_argument("--host", default=os.getenv("HOST", "0.0.0.0"))
    parser.add_argument("--port", default=None, help="Port number or 'auto' to pick a free port")
    args = parser.parse_args()
    listen_port = resolve_listen_port(args.port, args.host)
    os.environ["PROXY_ACTIVE_PORT"] = str(listen_port)
    print(f"[ai-proxy] Listening on http://{args.host}:{listen_port}")
    uvicorn.run(app, host=args.host, port=listen_port)
