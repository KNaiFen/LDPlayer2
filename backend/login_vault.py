"""节点登号凭据的独立加密存储。"""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
from threading import RLock
from typing import Any, Protocol
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from ldplayer2_core.config_recovery import atomic_write_bytes, serialize_json
from ldplayer2_core.identity import node_key
from ldplayer2_core.login_templates import validate_template_id

from .login_credentials import mask_username


_UNSET = object()
_KDF = {"name": "PBKDF2HMAC-SHA256", "iterations": 310_000}
_BUNDLE_AAD = b"ldplayer2:login-vault-bundle:v1"
DETECT_OUTCOMES = frozenset({"logged_in", "detect_timeout"})
ATTEMPT_OUTCOMES = frozenset({"succeeded", "guard_triggered", "manual_required", "failed"})
ERROR_CODES = frozenset({
    "login_guard_triggered", "explicit_pause_step", "step_timeout_manual",
    "non_ascii_input_unsupported", "repeated_password_input", "unattended_missing_success_evidence",
    "login_step_timeout", "login_step_no_point", "input_text_failed",
    "screencap_timeout", "screencap_failed", "relogin_timeout", "relogin_failed",
})
_RESET = {"circuit_open": False, "circuit_reason": None, "consecutive_failures": 0, "pending_attempt": None}
_RECORD_DEFAULTS = {
    **_RESET, "credential_version": 0, "username_hint": "", "login_template_id": None,
    "auto_relogin_enabled": False, "last_status": None, "last_error": None, "last_guard": None,
    "last_relogin_at": None, "last_attempt_id": None,
}


class LoginVaultError(ValueError):
    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


class Protector(Protocol):
    def protect(self, value: bytes) -> bytes: ...
    def unprotect(self, value: bytes) -> bytes: ...


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


class DPAPIProtector:
    def _call(self, name: str, value: bytes) -> bytes:
        if os.name != "nt":
            raise OSError("Windows DPAPI unavailable")
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        local_free = ctypes.WinDLL("kernel32").LocalFree
        local_free.argtypes = [wintypes.HLOCAL]
        local_free.restype = wintypes.HLOCAL
        call = getattr(crypt32, name)
        call.argtypes = [
            ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
        ]
        call.restype = wintypes.BOOL
        buffer = (ctypes.c_ubyte * len(value)).from_buffer_copy(value)
        source, target = _Blob(len(value), buffer), _Blob()
        if not call(ctypes.byref(source), None, None, None, None, 0x01, ctypes.byref(target)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.string_at(target.pbData, target.cbData)
        finally:
            local_free(ctypes.cast(target.pbData, ctypes.c_void_p))

    def protect(self, value: bytes) -> bytes:
        return self._call("CryptProtectData", value)

    def unprotect(self, value: bytes) -> bytes:
        return self._call("CryptUnprotectData", value)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _b64(value: bytes) -> str:
    return base64.b64encode(value).decode("ascii")


def _decode(value: str) -> bytes:
    return base64.b64decode(value, validate=True)


def _identity(core_id: str, node_id: int) -> str:
    try:
        if type(node_id) is not int or node_id < 0:
            raise ValueError
        return node_key(core_id, node_id)
    except ValueError:
        raise LoginVaultError("invalid_login_vault_node", "节点编号或 Core ID 无效") from None


def _credential(username: str, password: str) -> dict[str, str]:
    if (not isinstance(username, str) or not 1 <= len(username.strip()) <= 128
            or not isinstance(password, str) or not 1 <= len(password) <= 256):
        raise LoginVaultError("invalid_login_vault_credential", "须同时提供有效账号和密码，长度上限分别为 128 和 256")
    return {"username": username.strip(), "password": password}


def _template_id(value: str | None) -> str | None:
    if value is not None:
        try:
            return validate_template_id(value)
        except ValueError:
            raise LoginVaultError("invalid_login_vault_template", "登号模板 ID 无效") from None
    return None


def _unavailable() -> LoginVaultError:
    return LoginVaultError("login_vault_unavailable", "节点凭据库不可用，请导入迁移包覆盖恢复或显式重置", 503)


def _bundle_key(passphrase: str, salt: bytes) -> bytes:
    if not isinstance(passphrase, str) or len(passphrase) < 8:
        raise LoginVaultError("invalid_login_vault_passphrase", "迁移口令至少 8 个字符")
    return PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=_KDF["iterations"],
    ).derive(passphrase.encode("utf-8"))


class LoginVaultStore:
    def __init__(self, path: Path, *, protector: Protector | None = None) -> None:
        self.path = Path(path).absolute()
        self._protector = protector if protector is not None else DPAPIProtector()
        self._lock = RLock()
        self._key: bytes | None = None
        self._wrapped: str | None = None
        self._nodes: dict[str, dict[str, Any]] = {}
        self._deleted_versions: dict[str, int] = {}
        self.vault_error: str | None = None
        try:
            if not self._check_path():
                return
            stored = json.loads(self.path.read_bytes())
            if stored["schema_version"] != 1:
                raise ValueError
            wrapped = stored["wrapped_master_key_b64"]
            key = self._protector.unprotect(_decode(wrapped))
            if len(key) != 32:
                raise ValueError
            nodes = stored["nodes"]
            for identity, record in nodes.items():
                if identity != _identity(record["core_id"], record["node_id"]):
                    raise ValueError
                self._summary(record)
                if "last_attempt_id" not in record or (record["auto_relogin_enabled"]
                        and ("ciphertext_b64" not in record or not record["login_template_id"])):
                    raise ValueError
                if "ciphertext_b64" in record:
                    self._decrypt(key, identity, record)
            self._key, self._wrapped, self._nodes = key, wrapped, nodes
        except (OSError, ValueError, TypeError, KeyError, AttributeError, InvalidTag):
            self.vault_error = "login_vault_unavailable"

    def _check_path(self) -> bool:
        for item in (*reversed(self.path.parents), self.path):
            try:
                info = item.lstat()
            except FileNotFoundError:
                return False
            expected = stat.S_ISREG if item == self.path else stat.S_ISDIR
            if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise _unavailable()
        return True

    def _require_healthy(self) -> None:
        if self.vault_error:
            raise _unavailable()

    def _new_key(self) -> tuple[bytes, str]:
        key = AESGCM.generate_key(bit_length=256)
        try:
            return key, _b64(self._protector.protect(key))
        except (OSError, ValueError):
            raise _unavailable() from None

    def _commit(self, nodes: dict[str, dict[str, Any]], key: bytes, wrapped: str) -> None:
        try:
            self._check_path()
            atomic_write_bytes(self.path, serialize_json({
                "schema_version": 1, "wrapped_master_key_b64": wrapped, "nodes": nodes,
            }))
        except (OSError, LoginVaultError):
            self.vault_error = "login_vault_unavailable"
            raise _unavailable() from None
        self._key, self._wrapped, self._nodes, self.vault_error = key, wrapped, nodes, None

    def _write(self, identity: str, record: dict[str, Any], *, master: tuple[bytes, str] | None = None) -> None:
        key, wrapped = master or (self._key, self._wrapped)
        self._commit({**self._nodes, identity: record}, key, wrapped)

    @staticmethod
    def _encrypt(key: bytes, identity: str, credential: dict[str, str]) -> dict[str, str]:
        nonce = os.urandom(12)
        return {
            "nonce_b64": _b64(nonce),
            "ciphertext_b64": _b64(AESGCM(key).encrypt(nonce, serialize_json(credential), identity.encode())),
            "username_hint": mask_username(credential["username"]),
        }

    @staticmethod
    def _decrypt(key: bytes, identity: str, record: dict[str, Any]) -> dict[str, str]:
        nonce = _decode(record["nonce_b64"])
        if len(nonce) != 12:
            raise ValueError
        value = json.loads(AESGCM(key).decrypt(nonce, _decode(record["ciphertext_b64"]), identity.encode()))
        return _credential(value["username"], value["password"])

    @staticmethod
    def _summary(record: dict[str, Any]) -> dict[str, Any]:
        result = {key: record[key] for key in (
            "core_id", "node_id", "username_hint", "login_template_id", "auto_relogin_enabled",
            "updated_at", "credential_version", "circuit_open", "circuit_reason", "consecutive_failures",
            "last_status", "last_error", "last_guard", "last_relogin_at",
        )}
        pending = record["pending_attempt"]
        return {**result, "has_credential": "ciphertext_b64" in record, "vault_healthy": True,
                "pending_attempt": ({key: pending[key] for key in (
                    "attempt_id", "run_epoch", "credential_version", "template_updated_at", "issued_at",
                )} if pending is not None else None)}

    def list_nodes(self, core_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            self._require_healthy()
            return [self._summary(record) for record in self._nodes.values()
                    if core_id is None or record["core_id"] == core_id]

    def get_node_summary(self, core_id: str, node_id: int) -> dict[str, Any] | None:
        with self._lock:
            self._require_healthy()
            record = self._nodes.get(_identity(core_id, node_id))
            return self._summary(record) if record is not None else None

    def is_node_relogin_blocked(self, identity: str) -> bool:
        with self._lock:
            record = self._nodes.get(identity)
            return bool(record and record["auto_relogin_enabled"] and (record["circuit_open"] or record["pending_attempt"]))

    def pending_relogin_run_epoch(self, identity: str) -> str | None:
        with self._lock:
            record = self._nodes.get(identity)
            if record and record["auto_relogin_enabled"] and (pending := record["pending_attempt"]):
                return pending["run_epoch"]
            return None

    def upsert_node(
        self, core_id: str, node_id: int, *, username: str | None = None, password: str | None = None,
        login_template_id: Any = _UNSET, auto_relogin_enabled: Any = _UNSET, reset_circuit: bool = False,
    ) -> dict[str, Any]:
        identity = _identity(core_id, node_id)
        with self._lock:
            self._require_healthy()
            record = {
                **_RECORD_DEFAULTS, "core_id": identity.partition(":")[0], "node_id": node_id,
                **self._nodes.get(identity, {}), "updated_at": _now(),
            }
            credential = _credential(username, password) if username is not None or password is not None else None
            if login_template_id is not _UNSET:
                record["login_template_id"] = _template_id(login_template_id)
            if auto_relogin_enabled is not _UNSET:
                if type(auto_relogin_enabled) is not bool:
                    raise LoginVaultError("invalid_login_vault_node", "自动重登开关必须是布尔值")
                record["auto_relogin_enabled"] = auto_relogin_enabled
            if record["auto_relogin_enabled"] and (not record["login_template_id"]
                    or (credential is None and "ciphertext_b64" not in record)):
                raise LoginVaultError("login_vault_binding_required", "开启自动重登需要已保存的账号密码和登号模板")
            master = self._new_key() if self._key is None else (self._key, self._wrapped)
            if reset_circuit or credential is not None:
                record.update(_RESET)
                if record["last_status"] == "pending_unconfirmed":
                    record["last_status"] = None
            if credential is not None:
                record.update(self._encrypt(master[0], identity, credential))
                record["credential_version"] = max(record["credential_version"], self._deleted_versions.get(identity, 0)) + 1
                record["last_attempt_id"] = None
            self._write(identity, record, master=master)
            if credential is not None:
                self._deleted_versions.pop(identity, None)
            return self._summary(record)

    def delete_node(self, core_id: str, node_id: int) -> bool:
        identity = _identity(core_id, node_id)
        with self._lock:
            self._require_healthy()
            if identity not in self._nodes:
                return False
            nodes = dict(self._nodes)
            version = nodes.pop(identity)["credential_version"]
            self._commit(nodes, self._key, self._wrapped)
            self._deleted_versions[identity] = max(version, self._deleted_versions.get(identity, 0))
            return True

    def reset(self) -> None:
        with self._lock:
            removed = {identity: row["credential_version"] for identity, row in self._nodes.items()}
            self._commit({}, *self._new_key())
            for identity, version in removed.items():
                self._deleted_versions[identity] = max(version, self._deleted_versions.get(identity, 0))

    def reset_circuit(self, core_id: str, node_id: int) -> dict[str, Any] | None:
        identity = _identity(core_id, node_id)
        with self._lock:
            self._require_healthy()
            record = self._nodes.get(identity)
            if record is None:
                return None
            record = {**record, **_RESET, "updated_at": _now()}
            if record["last_status"] == "pending_unconfirmed":
                record["last_status"] = None
            self._write(identity, record)
            return self._summary(record)

    def get_plaintext_for_internal(self, core_id: str, node_id: int) -> tuple[dict[str, str], int] | None:
        identity = _identity(core_id, node_id)
        with self._lock:
            self._require_healthy()
            record = self._nodes.get(identity)
            if record is None or "ciphertext_b64" not in record:
                return None
            return self._decrypt(self._key, identity, record), record["credential_version"]

    def begin_boot_attempt(
        self, core_id: str, node_id: int, *, run_epoch: str, template_updated_at: str,
        expected_template_id: str | None = None, expected_credential_version: int | None = None,
    ) -> tuple[dict[str, str], dict[str, Any]]:
        identity = _identity(core_id, node_id)
        with self._lock:
            self._require_healthy()
            record = self._nodes.get(identity)
            if (not record or not record["auto_relogin_enabled"] or not record["login_template_id"]
                    or record["circuit_open"] or record["pending_attempt"] or "ciphertext_b64" not in record
                    or (expected_template_id is not None and expected_template_id != record["login_template_id"])
                    or (expected_credential_version is not None and expected_credential_version != record["credential_version"])):
                raise LoginVaultError("boot_relogin_not_eligible", "节点当前不能领取自动重登凭据", 409)
            credential = self._decrypt(self._key, identity, record)
            pending = {
                "attempt_id": uuid4().hex, "run_epoch": run_epoch,
                "credential_version": record["credential_version"], "template_updated_at": template_updated_at,
                "issued_at": _now(),
            }
            self._write(identity, {**record, "pending_attempt": pending, "last_status": "pending_unconfirmed"})
            return credential, dict(pending)

    def record_boot_report(
        self, core_id: str, node_id: int, *, attempt_id: str | None, outcome: str,
        matched_guard: str | None = None, error_code: str | None = None, safe_message: str | None = None,
        current_run_epoch: Any = _UNSET,
    ) -> dict[str, Any]:
        identity = _identity(core_id, node_id)
        if outcome not in DETECT_OUTCOMES | ATTEMPT_OUTCOMES or (attempt_id is None) != (outcome in DETECT_OUTCOMES):
            raise LoginVaultError("invalid_boot_relogin_report", "自动重登上报状态或尝试编号无效")
        with self._lock:
            self._require_healthy()
            record = self._nodes.get(identity)
            if record is None:
                return {"stale": True}
            if outcome in DETECT_OUTCOMES:
                record = {**record, "last_status": outcome, "last_relogin_at": _now()}
                self._write(identity, record)
                return {"node": self._summary(record)}
            pending = record["pending_attempt"]
            if pending is None or attempt_id != pending["attempt_id"]:
                return {"duplicate": True} if attempt_id == record["last_attempt_id"] else {"stale": True}
            if current_run_epoch is not _UNSET and pending["run_epoch"] != current_run_epoch:
                return {"stale": True}
            reason = error_code if error_code in ERROR_CODES else None
            updated = {**record, "pending_attempt": None, "last_attempt_id": attempt_id,
                       "last_status": outcome, "last_error": reason, "last_guard": matched_guard,
                       "last_relogin_at": _now()}
            if outcome == "succeeded":
                updated.update(_RESET)
            else:
                updated["consecutive_failures"] += 1
                if outcome != "failed" or updated["consecutive_failures"] >= 2:
                    updated.update(circuit_open=True, circuit_reason=reason or outcome)
            self._write(identity, updated)
            return {"node": self._summary(updated), "run_epoch": pending["run_epoch"],
                    "circuit_opened": updated["circuit_open"]}

    def record_manual_login_succeeded(
        self, core_id: str, node_id: int, *, expected_credential_version: int | None = None,
    ) -> bool:
        identity = _identity(core_id, node_id)
        with self._lock:
            self._require_healthy()
            record = self._nodes.get(identity)
            if record is None or (expected_credential_version is not None
                    and expected_credential_version != record["credential_version"]):
                return False
            self._write(identity, {**record, **_RESET, "last_status": "succeeded", "last_error": None,
                                   "last_guard": None, "last_relogin_at": _now()})
            return True

    def export_encrypted_bundle(self, passphrase: str) -> dict[str, Any]:
        salt, nonce = os.urandom(16), os.urandom(12)
        key = _bundle_key(passphrase, salt)
        with self._lock:
            self._require_healthy()
            nodes = [
                {"core_id": row["core_id"], "node_id": row["node_id"], "login_template_id": row["login_template_id"],
                 **self._decrypt(self._key, identity, row)}
                for identity, row in self._nodes.items() if "ciphertext_b64" in row
            ]
        payload = AESGCM(key).encrypt(nonce, serialize_json({"nodes": nodes}), _BUNDLE_AAD)
        return {"schema_version": 1, "kdf": dict(_KDF), "salt_b64": _b64(salt), "nonce_b64": _b64(nonce),
                "ciphertext_b64": _b64(payload), "node_count": len(nodes), "exported_at": _now()}

    def import_encrypted_bundle(self, bundle: dict, passphrase: str, *, overwrite: bool = False) -> dict[str, int]:
        try:
            if bundle["schema_version"] != 1 or bundle["kdf"] != _KDF:
                raise ValueError
            salt, nonce = _decode(bundle["salt_b64"]), _decode(bundle["nonce_b64"])
            if len(salt) != 16 or len(nonce) != 12:
                raise ValueError
            key = _bundle_key(passphrase, salt)
            payload = AESGCM(key).decrypt(nonce, _decode(bundle["ciphertext_b64"]), _BUNDLE_AAD)
            raw_nodes = json.loads(payload)["nodes"]
            incoming = {}
            for row in raw_nodes:
                identity = _identity(row["core_id"], row["node_id"])
                if identity in incoming:
                    raise ValueError
                incoming[identity] = (row, _credential(row["username"], row["password"]), _template_id(row["login_template_id"]))
            if len(incoming) != bundle["node_count"]:
                raise ValueError
        except (InvalidTag, KeyError, TypeError, ValueError):
            raise LoginVaultError("invalid_login_vault_bundle", "迁移口令错误或凭据包已损坏") from None
        with self._lock:
            if not overwrite:
                self._require_healthy()
            nodes = dict(self._nodes)
            imported = 0
            if not incoming and not self.vault_error:
                return {"imported": 0, "skipped": 0, "total": 0}
            master = self._new_key() if self._key is None else (self._key, self._wrapped)
            for identity, (raw, credential, template_id) in incoming.items():
                if identity in nodes and not overwrite:
                    continue
                nodes[identity] = {
                    **_RECORD_DEFAULTS, **self._encrypt(master[0], identity, credential),
                    "core_id": identity.partition(":")[0], "node_id": raw["node_id"], "login_template_id": template_id,
                    "credential_version": max(nodes.get(identity, {}).get("credential_version", 0),
                                              self._deleted_versions.get(identity, 0)) + 1, "updated_at": _now(),
                }
                imported += 1
            if imported or self.vault_error:
                self._commit(nodes, *master)
                for identity in incoming:
                    self._deleted_versions.pop(identity, None)
            return {"imported": imported, "skipped": len(incoming) - imported, "total": len(incoming)}
