"""Durable maintenance jobs. Dispatched, unresolved items are the slot ledger."""

from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4


STATES = ("queued", "running", "succeeded", "failed", "cancelled", "recovery_required")
TERMINAL = frozenset(("succeeded", "failed", "cancelled"))
_DONE = "('succeeded','failed','cancelled')"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_jobs (
    id TEXT PRIMARY KEY,
    batch_group_id TEXT,
    kind TEXT NOT NULL,
    mode TEXT NOT NULL CHECK(mode IN ('host_exclusive','node_online','slotless')),
    core_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('manual','schedule')),
    schedule_cycle_key TEXT,
    params_json TEXT NOT NULL,
    status TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ops_schedule_cycle ON ops_jobs(core_id, schedule_cycle_key)
    WHERE schedule_cycle_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS ops_jobs_status ON ops_jobs(status);
CREATE INDEX IF NOT EXISTS ops_jobs_kind ON ops_jobs(kind);
CREATE INDEX IF NOT EXISTS ops_jobs_core ON ops_jobs(core_id);
CREATE INDEX IF NOT EXISTS ops_jobs_deployment_artifact
    ON ops_jobs(json_extract(params_json, '$.artifact_id'), kind);
CREATE TABLE IF NOT EXISTS ops_items (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES ops_jobs(id) ON DELETE CASCADE,
    target_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('queued','running','succeeded','failed','cancelled','recovery_required')),
    phase TEXT NOT NULL DEFAULT 'queued',
    wait_reason TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    attempt INTEGER NOT NULL DEFAULT 0,
    last_seq INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    started_at TEXT,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS ops_items_job_state ON ops_items(job_id, state);
CREATE INDEX IF NOT EXISTS ops_items_state_updated ON ops_items(state, updated_at);
CREATE TABLE IF NOT EXISTS disk_backups (
    id TEXT PRIMARY KEY,
    source_item_id TEXT NOT NULL REFERENCES ops_items(id) ON DELETE RESTRICT,
    core_id TEXT NOT NULL,
    node_id INTEGER NOT NULL,
    vm_uuid TEXT NOT NULL,
    disk_type TEXT NOT NULL CHECK(disk_type IN ('data.vmdk','sdcard.vmdk')),
    source_disk_path TEXT NOT NULL,
    source_identity_json TEXT NOT NULL,
    replaced_identity_json TEXT NOT NULL DEFAULT '',
    post_replace_boot_verified INTEGER NOT NULL DEFAULT 0,
    post_replace_boot_verified_at TEXT,
    backup_kind TEXT NOT NULL CHECK(backup_kind IN ('compact_bak','pre_fsck')),
    host_rel_key TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    allocated_bytes INTEGER NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK(status IN ('retained','cleaned','missing')),
    created_at TEXT NOT NULL,
    cleaned_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS disk_backup_retained ON disk_backups(core_id,host_rel_key) WHERE status='retained';
CREATE TABLE IF NOT EXISTS disk_results (
    item_id TEXT PRIMARY KEY,
    core_id TEXT NOT NULL,
    node_id INTEGER NOT NULL,
    vm_uuid TEXT NOT NULL,
    disk_type TEXT NOT NULL,
    audited_at TEXT NOT NULL,
    audit_json TEXT,
    logical_saved_bytes INTEGER NOT NULL,
    net_freed_bytes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS disk_result_address ON disk_results(core_id,node_id,vm_uuid,disk_type);
CREATE TABLE IF NOT EXISTS artifacts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('apk','xsp','lua')),
    display_name TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    metadata_json TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    uploaded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS artifacts_sha256 ON artifacts(sha256);
CREATE TABLE IF NOT EXISTS artifact_prefetch_grants (
    core_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL REFERENCES artifacts(id) ON DELETE RESTRICT,
    sha256 TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES ops_jobs(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY(core_id,artifact_id,job_id)
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _decode(row: sqlite3.Row, params_by_job: dict[str, dict] | None = None) -> dict:
    value = dict(row)
    value["cancel_requested"] = bool(value["cancel_requested"])
    for key in ("params", "result"):
        if key + "_json" in value:
            raw = value.pop(key + "_json")
            if key == "params" and params_by_job is not None:
                job_id = value["job_id"]
                if job_id not in params_by_job:
                    params_by_job[job_id] = json.loads(raw)
                value[key] = params_by_job[job_id]
            else:
                value[key] = json.loads(raw) if raw is not None else None
    return value


def _artifact(row):
    artifact = dict(row)
    artifact["metadata"] = json.loads(artifact.pop("metadata_json"))
    return artifact


def _backup(row):
    backup = dict(row)
    for key in ("source_identity", "replaced_identity"):
        backup[key] = json.loads(backup.pop(key + "_json"))
    for key in ("verified", "post_replace_boot_verified"):
        backup[key] = bool(backup[key])
    return backup


class OpsStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(_SCHEMA)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = FULL")
        return db

    @contextmanager
    def _write(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def create(self, kind: str, mode: str, targets: dict[str, list[str]], params: dict, *,
               source: str = "manual", schedule_cycle_key: str | None = None) -> dict:
        group, now = uuid4().hex, utc_now()
        jobs = []
        with self._write() as db:
            def insert(core_id, kind, mode, params, keys, reason=None):
                job_id = uuid4().hex
                db.execute("""INSERT INTO ops_jobs
                    (id,batch_group_id,kind,mode,core_id,source,schedule_cycle_key,params_json,status,created_at)
                    VALUES (?,?,?,?,?,?,?,?,'queued',?)""",
                    (job_id, group, kind, mode, core_id, source, schedule_cycle_key, json.dumps(params), now))
                db.executemany("""INSERT INTO ops_items (id,job_id,target_key,state,updated_at,wait_reason)
                    VALUES (?,?,?,'queued',?,?)""", [(uuid4().hex, job_id, key, now, reason) for key in keys])
                return job_id

            for core_id, keys in targets.items():
                reason = None
                job_params = params
                if kind in ("apk_install", "executor_script_push"):
                    prefetch = {key: params[key] for key in ("artifact_id", "sha256", "size_bytes")}
                    prefetch_id = insert(core_id, "artifact_prefetch", "slotless", prefetch, [core_id])
                    job_params = {**params, "_prefetch_job_id": prefetch_id}
                    reason = "caching_artifact"
                job_id = insert(core_id, kind, mode, job_params, keys, reason)
                jobs.append(self._job(db, job_id))
        return {"batch_group_id": group, "jobs": jobs}

    def last_disk_cycle(self, core_id):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT * FROM ops_jobs WHERE core_id=? AND schedule_cycle_key IS NOT NULL
                                ORDER BY rowid DESC LIMIT 1""", (core_id,)).fetchone()
            return _decode(row) if row else None

    def disks(self, core_id):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            backups = [_backup(row) for row in db.execute(
                "SELECT * FROM disk_backups WHERE core_id=? ORDER BY rowid DESC", (core_id,))]
            kpi = dict(db.execute("""SELECT COALESCE(SUM(logical_saved_bytes),0) AS logical_saved_bytes,
                COALESCE(SUM(net_freed_bytes),0) AS cumulative_net_freed_bytes
                FROM disk_results WHERE core_id=?""", (core_id,)).fetchone())
            kpi["retained_backup_bytes"] = sum(row["allocated_bytes"] for row in backups if row["status"] == "retained")
            audits = {}
            for row in db.execute("""SELECT * FROM disk_results WHERE core_id=? AND audit_json IS NOT NULL
                                     ORDER BY audited_at,rowid""", (core_id,)):
                audits[row["node_id"], row["vm_uuid"], row["disk_type"]] = {
                    **json.loads(row["audit_json"]), "audited_at": row["audited_at"]}
            return {"backups": backups, "kpi": kpi, "audits": audits}

    def verify_disk_boots(self, core_id, reports):
        with self._write() as db:
            for report in reports:
                try:
                    at = datetime.fromisoformat(report["boot_verified_at"])
                    if at.utcoffset() is None or at > datetime.now(timezone.utc):
                        continue
                    identity = json.dumps(report["replaced_identity"], sort_keys=True)
                    params = (at.astimezone(timezone.utc).isoformat(timespec="microseconds"), core_id, report["node_id"],
                              report["vm_uuid"], report["host_rel_key"], identity)
                except (KeyError, TypeError, ValueError):
                    continue
                if type(report["node_id"]) is int and all(isinstance(report[key], str) for key in ("vm_uuid", "host_rel_key")):
                    db.execute("""UPDATE disk_backups SET post_replace_boot_verified=1,post_replace_boot_verified_at=?
                        WHERE core_id=? AND node_id=? AND vm_uuid=? AND host_rel_key=? AND replaced_identity_json=?
                        AND status='retained' AND verified=1 AND NOT post_replace_boot_verified
                        AND created_at < ?""", (*params, params[0]))

    def add_artifact(self, artifact):
        fields = {**artifact, "metadata_json": json.dumps(artifact["metadata"])}
        with self._write() as db:
            db.execute("""INSERT INTO artifacts
                (id,kind,display_name,filename,sha256,size_bytes,metadata_json,note,uploaded_at)
                VALUES (:id,:kind,:display_name,:filename,:sha256,:size_bytes,:metadata_json,:note,:uploaded_at)""", fields)

    def artifact(self, artifact_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
            return _artifact(row) if row else None

    def list_artifacts(self):
        with closing(self.connect()) as db:
            # +a.id removes TEXT affinity so SQLite can seek the JSON expression index.
            latest = {row["artifact_id"]: dict(row) for row in db.execute("""
                WITH deployments AS (
                  SELECT a.id AS artifact_id,
                         j.core_id,j.kind,j.id AS job_id,i.target_key,i.finished_at,
                         COUNT(*) OVER (PARTITION BY a.id) AS success_count,
                         ROW_NUMBER() OVER (PARTITION BY a.id
                                            ORDER BY i.finished_at DESC,i.rowid DESC) AS newest
                  FROM artifacts a
                  CROSS JOIN ops_jobs j
                    ON json_extract(j.params_json, '$.artifact_id')=+a.id
                   AND j.kind IN ('apk_install','executor_script_push')
                  CROSS JOIN ops_items i
                    ON i.job_id=j.id AND i.state='succeeded'
                ) SELECT artifact_id,core_id,kind,job_id,target_key,finished_at,success_count
                  FROM deployments WHERE newest=1""")}
            return [{**_artifact(row), "latest_deployment": latest.get(row["id"])}
                    for row in db.execute("SELECT * FROM artifacts ORDER BY uploaded_at DESC, rowid DESC")]

    def delete_artifact(self, artifact_id):
        with self._write() as db:
            row = db.execute("SELECT sha256 FROM artifacts WHERE id=?", (artifact_id,)).fetchone()
            if row is None:
                return "missing", None
            if db.execute(f"""SELECT 1 FROM ops_jobs
                WHERE status NOT IN {_DONE} AND json_extract(params_json, '$.artifact_id')=? LIMIT 1""",
                          (artifact_id,)).fetchone():
                return "in_use", None
            db.execute("DELETE FROM artifacts WHERE id=?", (artifact_id,))
            return "deleted", row["sha256"]

    def blob_referenced(self, digest):
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM artifacts WHERE sha256=? LIMIT 1", (digest,)).fetchone() is not None

    def granted_artifact(self, core_id, artifact_id, since):
        with closing(self.connect()) as db:
            row = db.execute("""SELECT a.* FROM artifacts a WHERE a.id=? AND EXISTS (
                SELECT 1 FROM artifact_prefetch_grants g JOIN ops_jobs j ON j.id=g.job_id
                WHERE g.core_id=? AND g.artifact_id=a.id AND g.sha256=a.sha256
                    AND g.created_at>=? AND j.status='running' AND NOT j.cancel_requested
            )""", (artifact_id, core_id, since)).fetchone()
            return _artifact(row) if row else None

    def fail_prefetch_dependents(self, job_id, prefetch):
        now = utc_now()
        with self._write() as db:
            db.execute("""UPDATE ops_items SET state='failed',phase='failed',wait_reason=NULL,updated_at=?,
                finished_at=?,error_code=?,error_message=? WHERE job_id=? AND state='queued'""",
                (now, now, prefetch["error_code"] or "artifact_prefetch_failed",
                 prefetch["error_message"] or "Core 未完成物料预拉取", job_id))
            return self._refresh(db, job_id, now)

    @staticmethod
    def _job(db: sqlite3.Connection, job_id: str) -> dict | None:
        row = db.execute("SELECT * FROM ops_jobs WHERE id=?", (job_id,)).fetchone()
        return _decode(row) if row else None

    def get(self, job_id: str) -> dict | None:
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            job = self._job(db, job_id)
            if job:
                job["items"] = [_decode(row) for row in db.execute(
                    "SELECT * FROM ops_items WHERE job_id=? ORDER BY rowid", (job_id,))]
            return job

    def list(self, *, core_id=None, kind=None, status=None, limit=50, cursor=None) -> dict:
        clauses = [(field + "=?", value) for field, value in
                   (("core_id", core_id), ("kind", kind), ("status", status)) if value is not None]
        if cursor is not None:
            clauses.append(("rowid < ?", cursor))
        where = "WHERE " + " AND ".join(clause for clause, _ in clauses) if clauses else ""
        with closing(self.connect()) as db:
            jobs = [_decode(row) for row in db.execute(
                f"SELECT rowid AS cursor, * FROM ops_jobs {where} ORDER BY rowid DESC LIMIT ?",
                (*[value for _, value in clauses], limit + 1))]
        next_cursor = jobs[limit - 1]["cursor"] if len(jobs) > limit else None
        for job in jobs:
            del job["cursor"]
        return {"items": jobs[:limit], "next_cursor": next_cursor}

    def recent(self, since: str, core_ids: list[str] | None) -> list[dict]:
        with closing(self.connect()) as db:
            # Diagnostics exports carry summaries only; job parameters can contain operational data.
            return [dict(row) for row in db.execute("""
                SELECT id,batch_group_id,kind,mode,core_id,source,status,created_at,started_at,finished_at
                FROM ops_jobs WHERE created_at >= ? OR finished_at >= ? ORDER BY rowid DESC
                """, (since, since)) if core_ids is None or row["core_id"] in core_ids]

    def latest_binding_result(self, target_key: str) -> str | None:
        with closing(self.connect()) as db:
            row = db.execute("""SELECT i.id FROM ops_items i JOIN ops_jobs j ON j.id=i.job_id
                WHERE i.target_key=? AND j.kind='proxy_bind' AND i.result_json IS NOT NULL
                ORDER BY i.rowid DESC LIMIT 1""", (target_key,)).fetchone()
            return row[0] if row else None

    def counts(self) -> dict:
        with closing(self.connect()) as db:
            return dict(db.execute(f"""SELECT
                COUNT(CASE WHEN status NOT IN {_DONE} THEN 1 END) AS active_jobs,
                COUNT(CASE WHEN status='recovery_required' THEN 1 END) AS recovery_required_jobs
                FROM ops_jobs""").fetchone())

    def pending(self) -> list[dict]:
        params_by_job: dict[str, dict] = {}
        with closing(self.connect()) as db:
            return [_decode(row, params_by_job) for row in db.execute(f"""
                SELECT i.*, j.core_id, j.kind, j.mode, j.params_json, p.status AS prefetch_status FROM ops_items i
                JOIN ops_jobs j ON j.id=i.job_id
                LEFT JOIN ops_jobs p ON p.id=json_extract(j.params_json, '$._prefetch_job_id')
                WHERE i.state NOT IN {_DONE} ORDER BY i.rowid
                """)]

    def dispatch(self, item_ids: list[str]) -> dict[str, int]:
        now = utc_now()
        attempts = {}
        with self._write() as db:
            jobs = set()
            for item_id in item_ids:
                row = db.execute("""UPDATE ops_items SET state='running',phase='dispatching',
                    attempt=attempt+1,last_seq=0,started_at=?,updated_at=?,wait_reason=NULL
                    WHERE id=? AND state='queued' AND NOT cancel_requested RETURNING job_id,attempt""",
                    (now, now, item_id)).fetchone()
                if row is None:
                    raise ValueError("item is no longer dispatchable")
                jobs.add(row["job_id"])
                attempts[item_id] = row["attempt"]
            for job_id in jobs:
                job = self._refresh(db, job_id, now)
                if job["kind"] == "artifact_prefetch":
                    params = job["params"]
                    db.execute("""INSERT INTO artifact_prefetch_grants(core_id,artifact_id,sha256,job_id,created_at)
                        VALUES (?,?,?,?,?)""", (job["core_id"], params["artifact_id"], params["sha256"], job_id, now))
        return attempts

    def waiting(self, item_id: str, reason: str | None, *, dispatch_unknown: bool = False) -> None:
        self.waiting_many([item_id], reason, dispatch_unknown=dispatch_unknown)

    def waiting_many(self, item_ids: list[str], reason: str | None, *, dispatch_unknown: bool = False) -> None:
        if not item_ids:
            return
        condition = "state='running' AND last_seq=0" if dispatch_unknown else f"state NOT IN {_DONE}"
        now = utc_now()
        with self._write() as db:
            db.executemany(f"""UPDATE ops_items SET wait_reason=?,updated_at=?
                WHERE id=? AND {condition} AND wait_reason IS NOT ?""",
                ((reason, now, item_id, reason) for item_id in item_ids))

    def request_cancel(self, job_id: str, *, queued_only: bool = False) -> bool:
        with self._write() as db:
            if queued_only:
                return bool(db.execute("""UPDATE ops_items SET cancel_requested=1
                    WHERE job_id=? AND state='queued'""", (job_id,)).rowcount)
            updated = db.execute(f"UPDATE ops_jobs SET cancel_requested=1 WHERE id=? AND status NOT IN {_DONE}",
                                 (job_id,)).rowcount
            if updated:
                db.execute(f"UPDATE ops_items SET cancel_requested=1 WHERE job_id=? AND state NOT IN {_DONE}",
                           (job_id,))
                prefetch_id = self._job(db, job_id)["params"].get("_prefetch_job_id")
                if prefetch_id:
                    db.execute(f"UPDATE ops_jobs SET cancel_requested=1 WHERE id=? AND status NOT IN {_DONE}", (prefetch_id,))
                    db.execute(f"UPDATE ops_items SET cancel_requested=1 WHERE job_id=? AND state NOT IN {_DONE}", (prefetch_id,))
        return bool(updated)

    def cancel_queued(self, item_id: str, *, error_code=None) -> dict | None:
        now = utc_now()
        with self._write() as db:
            row = db.execute("""UPDATE ops_items SET state='cancelled',phase='cancelled',wait_reason=NULL,
                updated_at=?,finished_at=?,error_code=? WHERE id=? AND state='queued' AND cancel_requested RETURNING job_id""",
                (now, now, error_code, item_id)).fetchone()
            return self._refresh(db, row["job_id"], now) if row else None

    def confirm_missing_idle(self, item_id: str) -> dict | None:
        now = utc_now()
        with self._write() as db:
            row = db.execute("""UPDATE ops_items SET state=CASE WHEN cancel_requested THEN 'cancelled' ELSE 'failed' END,
                phase='recovered',wait_reason=NULL,updated_at=?,finished_at=?,error_code='outcome_unconfirmed',
                error_message='Core confirmed the target idle; operation outcome is unknown'
                WHERE id=? AND state='running' AND wait_reason='awaiting_reconciliation' RETURNING *""",
                (now, now, item_id)).fetchone()
            if row:
                self._refresh(db, row["job_id"], now)
                return _decode(row)
            return None

    @staticmethod
    def _refresh(db: sqlite3.Connection, job_id: str, now: str) -> dict:
        states = {row[0] for row in db.execute("SELECT state FROM ops_items WHERE job_id=?", (job_id,))}
        job = OpsStore._job(db, job_id)
        started = job["started_at"]
        if started is None and states & {"running", "recovery_required"}:
            started = now
        status = next(state for state in ("recovery_required", "running", "queued", "failed", "cancelled", "succeeded")
                      if state in states)
        if status == "queued" and started:
            status = "running"
        finished = (job["finished_at"] or now) if status in TERMINAL else None
        db.execute("UPDATE ops_jobs SET status=?,started_at=?,finished_at=? WHERE id=?",
                   (status, started, finished, job_id))
        if finished:
            db.execute("DELETE FROM artifact_prefetch_grants WHERE job_id=?", (job_id,))
        return dict(job, status=status, started_at=started, finished_at=finished)

    @staticmethod
    def valid_event(event) -> bool:
        return (isinstance(event, dict)
                and all(isinstance(event.get(key), str) for key in ("job_id", "item_id", "phase"))
                and all(type(event.get(key)) is int and 0 < event[key] < 2**63 for key in ("attempt", "seq"))
                and event.get("state") in STATES[1:]
                and all(event.get(key) is None or isinstance(event[key], str)
                        for key in ("error_code", "error_message", "wait_reason")))

    def mark_runtime_config_unconfirmed(self, core_id: str, event: dict) -> None:
        # The verified Core event remains unacknowledged. Its original sequence
        # can be replayed after a transient write failure or Backend restart.
        now = utc_now()
        with self._write() as db:
            updated = db.execute("""UPDATE ops_items SET state='recovery_required',phase='recovery',
                error_code='runtime_config_unconfirmed',error_message='无法确认并保存已切换的性能模式',
                result_json=?,updated_at=?
                WHERE id=? AND job_id=? AND attempt=? AND last_seq<?
                AND state IN ('running','recovery_required')
                AND job_id IN (SELECT id FROM ops_jobs WHERE core_id=?)""",
                (json.dumps(event["result"]), now, event["item_id"], event["job_id"],
                 event["attempt"], event["seq"], core_id))
            if updated.rowcount:
                self._refresh(db, event["job_id"], now)

    def merge(self, core_id: str, event: dict) -> tuple[bool, bool]:
        if not self.valid_event(event):
            return False, False
        now = utc_now()
        with self._write() as db:
            item = db.execute("""SELECT i.* FROM ops_items i JOIN ops_jobs j ON j.id=i.job_id
                WHERE i.id=? AND j.id=? AND j.core_id=?""", (event["item_id"], event["job_id"], core_id)).fetchone()
            if not item or item["attempt"] != event["attempt"]:
                return False, False
            if event["seq"] <= item["last_seq"]:
                return True, False
            state = event["state"]
            if item["state"] in TERMINAL or item["state"] == "queued" or (
                    item["state"] == "recovery_required" and state == "running"):
                return False, False
            result = event.get("result")
            job = self._job(db, item["job_id"])
            if result and job["kind"] in ("disk_audit", "disk_compact", "disk_backup_cleanup"):
                self._merge_disk(db, job, item, result, now)
            db.execute("""UPDATE ops_items SET state=?,phase=?,wait_reason=?,last_seq=?,result_json=?,
                error_code=?,error_message=?,updated_at=?,finished_at=? WHERE id=?""",
                (state, event["phase"], event.get("wait_reason"), event["seq"],
                 json.dumps(result) if result is not None else None, event.get("error_code"),
                 event.get("error_message"), now, now if state in TERMINAL else None, item["id"]))
            self._refresh(db, item["job_id"], now)
        return True, True

    @staticmethod
    def _merge_disk(db, job, item, result, now):
        core_id, item_id = job["core_id"], item["id"]
        if job["kind"] == "disk_backup_cleanup":
            if not result["ok"]:
                return
            row = db.execute("""UPDATE disk_backups SET status=?,cleaned_at=?
                WHERE core_id=? AND id=? AND status='retained' RETURNING node_id,vm_uuid,disk_type""",
                (result["status"], now, core_id, item["target_key"])).fetchone()
            if row is not None:
                db.execute("INSERT INTO disk_results VALUES (?,?,?,?,?,?,NULL,0,?)",
                           (item_id, core_id, *row, now, result["freed_bytes"]))
            return
        if not result.get("disks"):
            return
        disk = result["disks"][0]
        ledger = result["ledger"]
        for backup in result["backups_created"]:
            identity = json.dumps(backup["source_identity"], sort_keys=True)
            existing = db.execute("""SELECT status,source_identity_json FROM disk_backups
                WHERE core_id=? AND host_rel_key=? AND (status='retained' OR source_identity_json=?)""",
                (core_id, backup["host_rel_key"], identity)).fetchall()
            if any(row["status"] == "retained" and row["source_identity_json"] != identity for row in existing):
                raise ValueError("保留备份占用了同一相对路径，但来源磁盘身份不同")
            if not existing:
                published = datetime.fromisoformat(result.get("disk_publication_at", now))
                created = published.astimezone(timezone.utc).isoformat(timespec="microseconds")
                db.execute("""INSERT INTO disk_backups
                    (id,source_item_id,core_id,node_id,vm_uuid,disk_type,source_disk_path,source_identity_json,
                     replaced_identity_json,backup_kind,host_rel_key,size_bytes,allocated_bytes,verified,status,created_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'retained',?)""",
                    (uuid4().hex, item_id, core_id, backup["node_id"], backup["vm_uuid"], backup["disk_type"],
                     backup["source_disk_path"], identity, json.dumps(backup["replaced_identity"], sort_keys=True),
                     backup["backup_kind"], backup["host_rel_key"], backup["size_bytes"],
                     ledger["retained_backup_bytes"], int(backup["verified"]), created))
        audit = None
        if result["action"] != "Recover":
            audit = json.dumps({**disk, "projected_savings_bytes": result.get("summary", {}).get("EstimatedSavingsBytes")})
        db.execute("""INSERT INTO disk_results VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(item_id) DO UPDATE SET audit_json=COALESCE(excluded.audit_json,audit_json),
                logical_saved_bytes=CASE WHEN ? THEN excluded.logical_saved_bytes ELSE logical_saved_bytes END,
                net_freed_bytes=CASE WHEN ? THEN excluded.net_freed_bytes ELSE net_freed_bytes END""",
            (item_id, core_id, disk["node_id"], disk["vm_uuid"], disk["disk_type"], now, audit,
             ledger["logical_saved_bytes"], ledger["net_volume_freed_bytes"], result["ok"], result["ok"]))

    def prune(self, limit: int = 200) -> int:
        with self._write() as db:
            db.execute(f"""DELETE FROM disk_backups WHERE status != 'retained' AND source_item_id IN (
                SELECT i.id FROM ops_items i JOIN ops_jobs j ON j.id=i.job_id
                WHERE COALESCE(j.batch_group_id,j.id) IN ({self._prunable_batches}) )""", (limit,))
            return len(db.execute(f"""
                DELETE FROM ops_jobs WHERE COALESCE(batch_group_id,id) IN (
                    {self._prunable_batches})
                RETURNING id
                """, (limit,)).fetchall())

    _prunable_batches = f"""
        WITH grouped AS (
            SELECT COALESCE(batch_group_id,id) AS batch, MAX(rowid) AS latest FROM ops_jobs GROUP BY batch
            ORDER BY latest DESC LIMIT -1 OFFSET ?
        ), protected AS (
            SELECT COALESCE(j.batch_group_id,j.id) AS batch FROM ops_jobs j
            WHERE j.status NOT IN {_DONE}
            OR EXISTS (SELECT 1 FROM ops_items i WHERE i.job_id=j.id
                       AND (i.state NOT IN {_DONE} OR i.wait_reason='awaiting_reconciliation'))
            OR (j.schedule_cycle_key IS NOT NULL AND j.rowid = (
                SELECT MAX(a.rowid) FROM ops_jobs a WHERE a.core_id=j.core_id AND a.schedule_cycle_key IS NOT NULL))
            OR EXISTS (SELECT 1 FROM disk_backups b JOIN ops_items i
                       ON i.id=b.source_item_id WHERE i.job_id=j.id AND b.status='retained')
        )
        SELECT batch FROM grouped EXCEPT SELECT batch FROM protected
    """
