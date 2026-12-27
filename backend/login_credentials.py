"""Ephemeral in-memory credential vault for automated game login jobs.

Credentials never touch SQLite, config files, diagnostics exports, or log lines.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import threading
from time import monotonic
from typing import Any
from uuid import uuid4

from ldplayer2_core.identity import node_key


DEFAULT_CREDENTIAL_TTL_SECONDS = 1800
MIN_CREDENTIAL_TTL_SECONDS = 60
MAX_CREDENTIAL_TTL_SECONDS = 7200
MAX_ACTIVE_SESSIONS = 256
MAX_ENTRIES_PER_SESSION = 64


def mask_username(username: str) -> str:
    text = str(username or "").strip()
    if not text:
        return ""
    if len(text) <= 2:
        return text[0] + "*"
    if len(text) <= 5:
        return text[0] + "*" * (len(text) - 2) + text[-1]
    return f"{text[:2]}***{text[-2:]}"


@dataclass
class _CredentialRecord:
    username: str
    password: str


@dataclass
class _CredentialSession:
    session_id: str
    created_at_utc: str
    expires_at_utc: str
    expires_monotonic: float
    by_target: dict[str, _CredentialRecord] = field(default_factory=dict)
    by_profile_index: dict[int, _CredentialRecord] = field(default_factory=dict)
    job_ids: set[str] = field(default_factory=set)


class LoginCredentialVault:
    """Thread-safe RAM-only vault holding short-lived login credentials."""

    def __init__(self, *, now_monotonic=monotonic) -> None:
        self._lock = threading.RLock()
        self._now = now_monotonic
        self._sessions: dict[str, _CredentialSession] = {}

    def _purge_locked(self) -> None:
        now = self._now()
        expired = [sid for sid, sess in self._sessions.items() if sess.expires_monotonic <= now]
        for sid in expired:
            sess = self._sessions.pop(sid, None)
            if sess is not None:
                sess.by_target.clear()
                sess.by_profile_index.clear()

    def create_session(
        self,
        entries: list[dict[str, Any]],
        *,
        ttl_seconds: int = DEFAULT_CREDENTIAL_TTL_SECONDS,
    ) -> dict[str, Any]:
        if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_ENTRIES_PER_SESSION:
            raise ValueError(f"凭据条数必须在 1 到 {MAX_ENTRIES_PER_SESSION} 之间")
        ttl = max(MIN_CREDENTIAL_TTL_SECONDS, min(MAX_CREDENTIAL_TTL_SECONDS, int(ttl_seconds)))
        by_target: dict[str, _CredentialRecord] = {}
        by_profile: dict[int, _CredentialRecord] = {}
        masked_by_target: dict[str, str] = {}
        masked_by_profile: dict[int, str] = {}

        for idx, item in enumerate(entries):
            if not isinstance(item, dict):
                raise ValueError(f"第 {idx + 1} 条凭据格式无效")
            username = str(item.get("username") or "").strip()
            password = str(item.get("password") or "")
            if not username or not password:
                raise ValueError(f"第 {idx + 1} 条凭据缺少账号或密码")
            if len(username) > 256 or len(password) > 256:
                raise ValueError(f"第 {idx + 1} 条凭据长度超出限制")
            record = _CredentialRecord(username=username, password=password)
            core_id = item.get("core_id")
            node_id = item.get("node_id")
            profile_index = item.get("profile_index")
            has_target = core_id is not None and node_id is not None
            has_profile = profile_index is not None
            if not has_target and not has_profile:
                raise ValueError(f"第 {idx + 1} 条凭据必须指定目标节点或 profile_index")
            if has_target:
                if type(node_id) is not int or node_id < 0:
                    raise ValueError(f"第 {idx + 1} 条凭据的 node_id 无效")
                key = node_key(str(core_id), node_id)
                by_target[key] = record
                masked_by_target[key] = mask_username(username)
            if has_profile:
                if type(profile_index) is not int or profile_index < 0:
                    raise ValueError(f"第 {idx + 1} 条凭据的 profile_index 无效")
                by_profile[profile_index] = record
                masked_by_profile[profile_index] = mask_username(username)

        with self._lock:
            self._purge_locked()
            if len(self._sessions) >= MAX_ACTIVE_SESSIONS:
                # Evict oldest expired/stale session only if at hard cap.
                oldest_id = min(self._sessions, key=lambda sid: self._sessions[sid].expires_monotonic)
                self._sessions.pop(oldest_id, None)
            now_dt = datetime.now(timezone.utc)
            exp_dt = now_dt + timedelta(seconds=ttl)
            sid = uuid4().hex
            self._sessions[sid] = _CredentialSession(
                session_id=sid,
                created_at_utc=now_dt.isoformat(timespec="seconds"),
                expires_at_utc=exp_dt.isoformat(timespec="seconds"),
                expires_monotonic=self._now() + ttl,
                by_target=by_target,
                by_profile_index=by_profile,
            )
        return {
            "session_id": sid,
            "count": len(entries),
            "expires_at": exp_dt.isoformat(timespec="seconds"),
            "ttl_seconds": ttl,
            "masked_by_target": masked_by_target,
            "masked_by_profile": masked_by_profile,
        }

    def has_session(self, session_id: str) -> bool:
        with self._lock:
            self._purge_locked()
            return session_id in self._sessions

    def has_target(self, session_id: str, target_key: str) -> bool:
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            return sess is not None and target_key in sess.by_target

    def has_any_profile(self, session_id: str, profile_indices: list[int] | None = None) -> bool:
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            if sess is None:
                return False
            if profile_indices is None:
                return bool(sess.by_profile_index)
            return any(idx in sess.by_profile_index for idx in profile_indices)

    def masked_hints_for_targets(self, session_id: str, target_keys: list[str]) -> dict[str, str]:
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            if sess is None:
                return {}
            return {
                key: mask_username(sess.by_target[key].username)
                for key in target_keys
                if key in sess.by_target
            }

    def bind_job(self, session_id: str, job_id: str) -> None:
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            if sess is not None:
                sess.job_ids.add(job_id)

    def extend_ttl(self, session_id: str, extra_seconds: int) -> None:
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            if sess is None:
                return
            desired = self._now() + max(MIN_CREDENTIAL_TTL_SECONDS, min(MAX_CREDENTIAL_TTL_SECONDS, int(extra_seconds)))
            if desired > sess.expires_monotonic:
                sess.expires_monotonic = desired

    def rebind_cloned_targets(self, session_id: str, core_id: str, created_rows: list[dict[str, Any]]) -> list[str]:
        """Map cloned instances' profile_index credentials onto their real core_id:node_id target keys."""
        rebound: list[str] = []
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            if sess is None:
                return rebound
            for row in created_rows:
                idx = row.get("profile_index")
                nid = row.get("node_id")
                if type(idx) is not int or type(nid) is not int:
                    continue
                record = sess.by_profile_index.pop(idx, None)
                if record is None:
                    continue
                key = node_key(core_id, nid)
                sess.by_target[key] = record
                rebound.append(key)
        return rebound

    def get_for_dispatch(self, session_id: str, target_key: str) -> dict[str, str] | None:
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            if sess is None:
                return None
            record = sess.by_target.get(target_key)
            if record is None:
                return None
            return {"username": record.username, "password": record.password}

    def get_for_profile(self, session_id: str, profile_index: int) -> dict[str, str] | None:
        with self._lock:
            self._purge_locked()
            session = self._sessions.get(session_id)
            record = session.by_profile_index.get(profile_index) if session is not None else None
            return {"username": record.username, "password": record.password} if record else None

    def consume_target(self, session_id: str, target_key: str) -> None:
        with self._lock:
            self._purge_locked()
            sess = self._sessions.get(session_id)
            if sess is None:
                return
            sess.by_target.pop(target_key, None)
            if not sess.by_target and not sess.by_profile_index:
                self._sessions.pop(session_id, None)

    def revoke_session(self, session_id: str) -> bool:
        with self._lock:
            sess = self._sessions.pop(session_id, None)
            if sess is None:
                return False
            sess.by_target.clear()
            sess.by_profile_index.clear()
            return True

    def purge_expired(self) -> None:
        with self._lock:
            self._purge_locked()

    def clear_all(self) -> None:
        with self._lock:
            for sess in self._sessions.values():
                sess.by_target.clear()
                sess.by_profile_index.clear()
            self._sessions.clear()
