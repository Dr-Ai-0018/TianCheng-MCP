"""Bridge credentials: secret URL path, Bearer token, and temporary client IP grants.

Only a SHA-256 of the token is stored. Grants persist in a private JSON file so
they survive restarts; denied attempts are kept in memory only.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import hmac
import ipaddress
import json
from pathlib import Path
import secrets
import threading
import time
from typing import Callable

from ..execution_paths import atomic_json, private_directory, validate_private

STATE_FILE = "bridge.json"
TOKEN_PREFIX = "tcb_"
MAX_PENDING = 32
PENDING_SECONDS = 3600
MAX_GRANTS = 64
MAX_NOTE = 80

TOKEN_OK = "ok"
TOKEN_MISSING = "missing"
TOKEN_INVALID = "invalid"
TOKEN_EXPIRED = "expired"
TOKEN_UNSET = "unset"


@dataclass(frozen=True)
class Grant:
    network: str
    created_at: float
    expires_at: float | None
    note: str = ""


@dataclass
class Pending:
    ip: str
    first_seen: float
    last_seen: float
    count: int
    token: str


def parse_client_ip(value: str | None) -> str | None:
    """Normalize one IP address; IPv4-mapped IPv6 becomes plain IPv4."""
    if not value:
        return None
    try:
        address = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    mapped = getattr(address, "ipv4_mapped", None)
    return str(mapped or address)


def parse_network(value: str) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError("IP or CIDR is required")
    try:
        network = ipaddress.ip_network(text, strict=False)
    except ValueError:
        raise ValueError(f"Not an IP address or CIDR: {text[:64]}") from None
    if network.prefixlen < (16 if network.version == 4 else 48):
        raise ValueError("Network is too broad; use at least /16 for IPv4 or /48 for IPv6")
    return str(network)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class BridgeState:
    def __init__(self, directory: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.directory = Path(directory)
        self.path = self.directory / STATE_FILE
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: dict[str, Pending] = {}
        private_directory(self.directory)
        if self.path.exists():
            self._load()
        else:
            self._secret_path = secrets.token_urlsafe(18)
            self._token: dict | None = None
            self._grants: list[Grant] = []
            self._save()

    # -- persistence -------------------------------------------------------
    def _load(self) -> None:
        validate_private(self.path)
        doc = json.loads(self.path.read_bytes().decode("utf-8"))
        if not isinstance(doc, dict) or doc.get("version") != 1:
            raise ValueError("Unsupported bridge state file")
        secret_path = doc.get("path")
        if not isinstance(secret_path, str) or len(secret_path) < 16:
            raise ValueError("Bridge state path secret is invalid")
        self._secret_path = secret_path
        token = doc.get("token")
        self._token = token if isinstance(token, dict) and isinstance(token.get("sha256"), str) else None
        self._grants = [Grant(**item) for item in doc.get("grants", [])]

    def _save(self) -> None:
        doc = {
            "version": 1,
            "path": self._secret_path,
            "token": self._token,
            "grants": [asdict(grant) for grant in self._grants],
        }
        atomic_json(self.path, json.dumps(doc, ensure_ascii=True, indent=1).encode("utf-8"))

    # -- secret path -------------------------------------------------------
    @property
    def secret_path(self) -> str:
        with self._lock:
            return self._secret_path

    def rotate_path(self) -> str:
        with self._lock:
            self._secret_path = secrets.token_urlsafe(18)
            self._save()
            return self._secret_path

    # -- token -------------------------------------------------------------
    def issue_token(self, ttl_seconds: int) -> str:
        if ttl_seconds <= 0:
            raise ValueError("Token lifetime must be positive")
        token = TOKEN_PREFIX + secrets.token_urlsafe(48)
        with self._lock:
            now = self._clock()
            self._token = {"sha256": _token_hash(token), "created_at": now, "expires_at": now + ttl_seconds}
            self._save()
        return token

    def revoke_token(self) -> None:
        with self._lock:
            self._token = None
            self._save()

    def token_status(self) -> dict:
        with self._lock:
            if self._token is None:
                return {"configured": False}
            expires_at = float(self._token["expires_at"])
            return {"configured": True, "expires_at": expires_at, "expired": self._clock() >= expires_at}

    def check_token(self, authorization: str | None) -> str:
        scheme, _, value = (authorization or "").strip().partition(" ")
        if scheme.lower() != "bearer" or not value.strip():
            return TOKEN_MISSING
        with self._lock:
            token = self._token
            now = self._clock()
        if token is None:
            return TOKEN_UNSET
        if not hmac.compare_digest(_token_hash(value.strip()), token["sha256"]):
            return TOKEN_INVALID
        if now >= float(token["expires_at"]):
            return TOKEN_EXPIRED
        return TOKEN_OK

    # -- IP grants ---------------------------------------------------------
    def _purge_locked(self, now: float) -> None:
        live = [g for g in self._grants if g.expires_at is None or g.expires_at > now]
        if len(live) != len(self._grants):
            self._grants = live
            self._save()
        for ip in [ip for ip, item in self._pending.items() if now - item.last_seen > PENDING_SECONDS]:
            del self._pending[ip]

    def grant(self, network: str, ttl_seconds: int | None, note: str = "") -> Grant:
        normalized = parse_network(network)
        if ttl_seconds is not None and ttl_seconds <= 0:
            raise ValueError("Grant lifetime must be positive")
        with self._lock:
            now = self._clock()
            self._purge_locked(now)
            others = [g for g in self._grants if g.network != normalized]
            if len(others) >= MAX_GRANTS:
                raise ValueError("Too many grants; revoke some first")
            grant = Grant(normalized, now, None if ttl_seconds is None else now + ttl_seconds, note.strip()[:MAX_NOTE])
            self._grants = [*others, grant]
            self._save()
            self._pending = {
                ip: item for ip, item in self._pending.items()
                if ipaddress.ip_address(ip) not in ipaddress.ip_network(normalized)
            }
            return grant

    def revoke_grant(self, network: str) -> bool:
        with self._lock:
            kept = [g for g in self._grants if g.network != network]
            changed = len(kept) != len(self._grants)
            if changed:
                self._grants = kept
                self._save()
            return changed

    def revoke_all_grants(self) -> None:
        with self._lock:
            self._grants = []
            self._save()

    def ip_allowed(self, ip: str) -> bool:
        address = ipaddress.ip_address(ip)
        with self._lock:
            self._purge_locked(self._clock())
            return any(address in ipaddress.ip_network(g.network) for g in self._grants)

    def note_denied(self, ip: str, token_result: str) -> None:
        with self._lock:
            now = self._clock()
            self._purge_locked(now)
            item = self._pending.get(ip)
            if item is None:
                if len(self._pending) >= MAX_PENDING:
                    oldest = min(self._pending.values(), key=lambda p: p.last_seen)
                    del self._pending[oldest.ip]
                self._pending[ip] = Pending(ip, now, now, 1, token_result)
            else:
                item.last_seen, item.count, item.token = now, item.count + 1, token_result

    def clear_pending(self) -> None:
        with self._lock:
            self._pending.clear()

    def snapshot(self) -> dict:
        with self._lock:
            now = self._clock()
            self._purge_locked(now)
            return {
                "now": now,
                "grants": [asdict(g) for g in self._grants],
                "pending": sorted((asdict(p) for p in self._pending.values()), key=lambda p: -p["last_seen"]),
            }
