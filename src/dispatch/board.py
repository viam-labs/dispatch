"""The job board: jobs, their state rules, and the workers' heartbeats.

Stations post jobs, a worker (a robot's routine) claims them one at a time
with ``next_job``, and both sides trade a free-form ``handoff`` string
through the job until the worker finishes it. The board enforces only the
job's state; it never reads ``kind``, ``data`` or ``handoff``.

Jobs live in SQLite so they survive a restart. Heartbeats are kept in
memory: they arrive every few seconds, and after a restart a worker is
simply unknown until its next one.

Every method runs to completion without awaiting, so on the module's one
event loop each call is atomic: two workers can never claim the same job.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

QUEUED = "queued"
CLAIMED = "claimed"
DONE = "done"
FAILED = "failed"
CANCELED = "canceled"

STATES = (QUEUED, CLAIMED, DONE, FAILED, CANCELED)
FINAL_STATES = (DONE, FAILED, CANCELED)
OPEN_STATES = (QUEUED, CLAIMED)

LIST_LIMIT_DEFAULT = 100

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    station     TEXT NOT NULL,
    pickup      TEXT NOT NULL DEFAULT '',
    dropoff     TEXT NOT NULL DEFAULT '',
    for_name    TEXT NOT NULL DEFAULT '',
    data        TEXT NOT NULL DEFAULT '{}',
    state       TEXT NOT NULL,
    handoff     TEXT NOT NULL DEFAULT '',
    worker      TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    claimed_at  REAL,
    handoff_at  REAL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
"""


class BoardError(Exception):
    """A request the board refuses: bad input or a move the state rules forbid."""


@dataclass
class Heartbeat:
    worker: str
    mode: str
    state: str
    last_error: str
    at: float


def format_job_id(row_id: int) -> str:
    return "j-%04d" % row_id


def parse_job_id(job_id: Any) -> int:
    if isinstance(job_id, float) and job_id.is_integer():
        job_id = int(job_id)  # a bare number arrives through a protobuf Struct as a float
    text = str(job_id or "").strip()
    if text.startswith("j-"):
        text = text[2:]
    try:
        value = int(text)
    except ValueError:
        raise BoardError("job_id %r is not a job id like 'j-0012'" % (job_id,)) from None
    if value <= 0:
        raise BoardError("job_id %r is not a job id like 'j-0012'" % (job_id,))
    return value


def _text(request: Mapping[str, Any], key: str, *, required: bool = False) -> str:
    value = request.get(key)
    if value is None:
        if required:
            raise BoardError("%r is required" % key)
        return ""
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        raise BoardError("%r must be a string" % key)
    text = str(value).strip()
    if required and not text:
        raise BoardError("%r is required" % key)
    return text


class JobBoard:
    """Jobs and heartbeats. ``path`` is a SQLite file, or ":memory:"."""

    def __init__(
        self,
        path: str,
        *,
        kinds: Sequence[str],
        station_priority: Sequence[str] = (),
        heartbeat_stale_sec: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.kinds = list(kinds)
        self.station_priority = list(station_priority)
        self.heartbeat_stale_sec = float(heartbeat_stale_sec)
        self.clock = clock
        self.heartbeats: Dict[str, Heartbeat] = {}
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def configure(self, *, kinds: Sequence[str], station_priority: Sequence[str], heartbeat_stale_sec: float) -> None:
        """Takes new settings without touching the jobs or heartbeats."""
        self.kinds = list(kinds)
        self.station_priority = list(station_priority)
        self.heartbeat_stale_sec = float(heartbeat_stale_sec)

    # -- jobs ---------------------------------------------------------------

    def post_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        kind = _text(request, "kind", required=True)
        if kind not in self.kinds:
            raise BoardError("kind %r is not one of the configured kinds %s" % (kind, self.kinds))
        station = _text(request, "station", required=True)
        data = request.get("data")
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise BoardError("'data' must be an object")
        cursor = self.db.execute(
            "INSERT INTO jobs (kind, station, pickup, dropoff, for_name, data, state, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                station,
                _text(request, "pickup"),
                _text(request, "dropoff"),
                _text(request, "for"),
                json.dumps(dict(data), sort_keys=True),
                QUEUED,
                self.clock(),
            ),
        )
        return {"job_id": format_job_id(int(cursor.lastrowid or 0))}

    def next_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Claims the next job for ``worker``, or returns the one it already holds."""
        worker = _text(request, "worker", required=True)
        held = self.db.execute(
            "SELECT * FROM jobs WHERE state = ? AND worker = ? ORDER BY id LIMIT 1", (CLAIMED, worker)
        ).fetchone()
        if held is not None:
            return {"available": True, "job": self._job(held)}
        queued = self.db.execute("SELECT * FROM jobs WHERE state = ?", (QUEUED,)).fetchall()
        if not queued:
            return {"available": False}
        row = min(queued, key=lambda r: (self._priority(r["station"]), r["created_at"], r["id"]))
        self.db.execute(
            "UPDATE jobs SET state = ?, worker = ?, claimed_at = ? WHERE id = ? AND state = ?",
            (CLAIMED, worker, self.clock(), row["id"], QUEUED),
        )
        return {"available": True, "job": self.job(row["id"])}

    def get_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        return {"job": self.job(self._job_id(request))}

    def set_handoff(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        row_id = self._job_id(request)
        handoff = _text(request, "handoff", required=True)
        row = self._row(row_id)
        if row["state"] != CLAIMED:
            raise BoardError(
                "%s is %s; a handoff can be written only while a job is claimed" % (format_job_id(row_id), row["state"])
            )
        self.db.execute("UPDATE jobs SET handoff = ?, handoff_at = ? WHERE id = ?", (handoff, self.clock(), row_id))
        return {"ok": True}

    def finish_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        row_id = self._job_id(request)
        state = _text(request, "state", required=True)
        if state not in (DONE, FAILED):
            raise BoardError("'state' must be %r or %r, not %r" % (DONE, FAILED, state))
        worker = _text(request, "worker", required=True)
        row = self._row(row_id)
        if row["state"] != CLAIMED:
            raise BoardError("%s is %s, not claimed" % (format_job_id(row_id), row["state"]))
        if row["worker"] != worker:
            raise BoardError(
                "%s is claimed by %r; only that worker can finish it" % (format_job_id(row_id), row["worker"])
            )
        self._close(row_id, state, _text(request, "reason"))
        return {"ok": True}

    def cancel_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        row_id = self._job_id(request)
        row = self._row(row_id)
        if row["state"] not in OPEN_STATES:
            raise BoardError("%s is already %s" % (format_job_id(row_id), row["state"]))
        self._close(row_id, CANCELED, _text(request, "reason"))
        return {"ok": True}

    def list_jobs(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Newest first. ``state`` and ``station`` filter; ``limit`` caps the count."""
        clauses: List[str] = []
        args: List[Any] = []
        state = _text(request, "state")
        if state:
            if state not in STATES:
                raise BoardError("'state' must be one of %s" % (list(STATES),))
            clauses.append("state = ?")
            args.append(state)
        station = _text(request, "station")
        if station:
            clauses.append("station = ?")
            args.append(station)
        limit = request.get("limit", LIST_LIMIT_DEFAULT)
        if not isinstance(limit, (int, float)) or isinstance(limit, bool) or limit < 1:
            raise BoardError("'limit' must be a positive number")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self.db.execute("SELECT * FROM jobs%s ORDER BY id DESC LIMIT ?" % where, (*args, int(limit))).fetchall()
        return {"jobs": [self._job(r) for r in rows], "workers": self.workers()}

    # -- workers ------------------------------------------------------------

    def heartbeat(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        worker = _text(request, "worker", required=True)

        # Lenient: these come from a routine's templates, and a heartbeat that
        # is refused for a field's shape would make a live worker look stale.
        def field(key: str) -> str:
            value = request.get(key)
            return "" if value is None else str(value)

        self.heartbeats[worker] = Heartbeat(
            worker=worker, mode=field("mode"), state=field("state"), last_error=field("last_error"), at=self.clock()
        )
        return {"ok": True}

    def get_worker(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        worker = _text(request, "worker", required=True)
        return self._worker(worker)

    def workers(self) -> Dict[str, Dict[str, Any]]:
        """Every worker that has sent a heartbeat or holds a claimed job."""
        names = set(self.heartbeats)
        names.update(
            r["worker"] for r in self.db.execute("SELECT DISTINCT worker FROM jobs WHERE state = ?", (CLAIMED,))
        )
        return {name: self._worker(name) for name in sorted(names)}

    def is_stale(self, worker: str) -> bool:
        beat = self.heartbeats.get(worker)
        return beat is None or self.clock() - beat.at > self.heartbeat_stale_sec

    def counts(self) -> Dict[str, int]:
        counts = {state: 0 for state in STATES}
        for row in self.db.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state"):
            counts[row["state"]] = row["n"]
        return counts

    # -- internals ----------------------------------------------------------

    def job(self, row_id: int) -> Dict[str, Any]:
        return self._job(self._row(row_id))

    def _priority(self, station: str) -> int:
        try:
            return self.station_priority.index(station)
        except ValueError:
            return len(self.station_priority)

    def _job_id(self, request: Mapping[str, Any]) -> int:
        if request.get("job_id") is None:
            raise BoardError("'job_id' is required")
        return parse_job_id(request["job_id"])

    def _row(self, row_id: int) -> sqlite3.Row:
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            raise BoardError("no job %s" % format_job_id(row_id))
        return row

    def _close(self, row_id: int, state: str, reason: str) -> None:
        self.db.execute(
            "UPDATE jobs SET state = ?, reason = ?, finished_at = ? WHERE id = ?",
            (state, reason, self.clock(), row_id),
        )

    def _job(self, row: sqlite3.Row) -> Dict[str, Any]:
        job: Dict[str, Any] = {
            "job_id": format_job_id(row["id"]),
            "kind": row["kind"],
            "station": row["station"],
            "pickup": row["pickup"],
            "dropoff": row["dropoff"],
            "for": row["for_name"],
            "data": json.loads(row["data"]),
            "state": row["state"],
            "handoff": row["handoff"],
            "worker": row["worker"],
            "reason": row["reason"],
            "created_at": row["created_at"],
        }
        for key in ("claimed_at", "handoff_at", "finished_at"):
            if row[key] is not None:
                job[key] = row[key]
        if row["state"] == CLAIMED:
            job["stale"] = self.is_stale(row["worker"])
        return job

    def _worker(self, worker: str) -> Dict[str, Any]:
        beat: Optional[Heartbeat] = self.heartbeats.get(worker)
        reply: Dict[str, Any] = {"worker": worker, "known": beat is not None, "stale": self.is_stale(worker)}
        if beat is not None:
            reply.update(mode=beat.mode, state=beat.state, last_error=beat.last_error, age_s=self.clock() - beat.at)
        held = self.db.execute(
            "SELECT id FROM jobs WHERE state = ? AND worker = ? ORDER BY id LIMIT 1", (CLAIMED, worker)
        ).fetchone()
        reply["job_id"] = format_job_id(held["id"]) if held is not None else ""
        return reply
