"""The job board: jobs, their state rules, and the workers' heartbeats.

Stations post jobs, a worker (a robot's routine) is assigned them one at a time
by ``request_job``, and both sides read and patch the job's free-form
``data`` until the worker finishes it. The board enforces only the job's
state; it never reads ``kind`` or ``data``. Where to load, where to deliver,
who it is for and how the handoff is going are all keys in ``data``, agreed
between a station and the routine.

Jobs live in SQLite so they survive a restart. Heartbeats are kept in
memory: they arrive every few seconds, and after a restart a worker is
simply unknown until its next one.

Every method runs to completion without awaiting, so on the module's one
event loop each call is atomic: two workers can never be assigned the same job.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

QUEUED = "queued"
ASSIGNED = "assigned"
IN_PROGRESS = "in_progress"
DONE = "done"
FAILED = "failed"
CANCELED = "canceled"

STATES = (QUEUED, ASSIGNED, IN_PROGRESS, DONE, FAILED, CANCELED)
FINAL_STATES = (DONE, FAILED, CANCELED)
# A worker holds a job from its assignment until the job is final.
HELD_STATES = (ASSIGNED, IN_PROGRESS)
OPEN_STATES = (QUEUED,) + HELD_STATES

LIST_LIMIT_DEFAULT = 100

POST_FIELDS = ("kind", "station", "data", "latest_status")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    station     TEXT NOT NULL,
    data        TEXT NOT NULL DEFAULT '{}',
    state       TEXT NOT NULL,
    worker      TEXT NOT NULL DEFAULT '',
    latest_status TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    assigned_at REAL,
    finished_at REAL,
    started_at  REAL,
    reassignments INTEGER NOT NULL DEFAULT 0,
    UNIQUE (kind, seq)
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
CREATE TABLE IF NOT EXISTS refusals (
    job_id  INTEGER NOT NULL,
    worker  TEXT NOT NULL,
    status  TEXT NOT NULL DEFAULT '',
    at      REAL NOT NULL,
    PRIMARY KEY (job_id, worker)
);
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


def format_job_id(kind: str, seq: int) -> str:
    """A job is named for its kind and its number among jobs of that kind."""
    return "%s-%d" % (kind, seq)


def parse_job_id(job_id: Any) -> Tuple[str, int]:
    kind, _, number = str(job_id or "").strip().rpartition("-")
    if not kind or not number.isascii() or not number.isdigit() or int(number) <= 0:
        raise BoardError("job_id %r is not a job id like 'package-12'" % (job_id,))
    return kind, int(number)


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 JSON merge patch: ``patch`` applied to ``target``, as a new value."""
    if not isinstance(patch, Mapping):
        return patch
    result = dict(target) if isinstance(target, Mapping) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


def _dump(data: Mapping[str, Any]) -> str:
    return json.dumps(data, sort_keys=True)


def _name(row: sqlite3.Row) -> str:
    return format_job_id(row["kind"], row["seq"])


def _status(request: Mapping[str, Any]) -> Optional[str]:
    """The ``latest_status`` a call carries, or None to leave the job's as it is."""
    return None if request.get("latest_status") is None else _text(request, "latest_status")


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
        assignment_timeout_sec: float = 60.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.path = path
        self.kinds = list(kinds)
        self.station_priority = list(station_priority)
        self.heartbeat_stale_sec = float(heartbeat_stale_sec)
        self.assignment_timeout_sec = float(assignment_timeout_sec)
        self.clock = clock
        self.heartbeats: Dict[str, Heartbeat] = {}
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    def configure(
        self,
        *,
        kinds: Sequence[str],
        station_priority: Sequence[str],
        heartbeat_stale_sec: float,
        assignment_timeout_sec: float,
    ) -> None:
        """Takes new settings without touching the jobs or heartbeats."""
        self.kinds = list(kinds)
        self.station_priority = list(station_priority)
        self.heartbeat_stale_sec = float(heartbeat_stale_sec)
        self.assignment_timeout_sec = float(assignment_timeout_sec)

    # -- jobs ---------------------------------------------------------------

    def post_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        kind = _text(request, "kind", required=True)
        if kind not in self.kinds:
            raise BoardError("kind %r is not one of the configured kinds %s" % (kind, self.kinds))
        station = _text(request, "station", required=True)
        unknown = sorted(key for key in request if key not in POST_FIELDS)
        if unknown:
            raise BoardError("post_job takes only %s; put %s in 'data'" % (list(POST_FIELDS), unknown))
        data = request.get("data")
        if data is None:
            data = {}
        if not isinstance(data, Mapping):
            raise BoardError("'data' must be an object")
        now = self.clock()
        seq = self.db.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM jobs WHERE kind = ?", (kind,)).fetchone()[0]
        self.db.execute(
            "INSERT INTO jobs (kind, seq, station, data, latest_status, state, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (kind, seq, station, _dump(merge_patch({}, data)), _text(request, "latest_status"), QUEUED, now, now),
        )
        return {"job_id": format_job_id(kind, seq)}

    def request_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Assigns ``worker`` the next job of one of ``kinds``, skipping jobs it
        has refused, or returns the job it already holds (whatever its kind).

        An assignment is soft: one its worker has neither started nor refused
        within ``assignment_timeout_sec`` is offered again alongside the queued
        jobs, and until another worker takes it, it is still the first worker's."""
        worker = _text(request, "worker", required=True)
        kinds = self._kinds(request)
        held = self.db.execute(
            "SELECT * FROM jobs WHERE state IN (?, ?) AND worker = ? ORDER BY id LIMIT 1", (*HELD_STATES, worker)
        ).fetchone()
        if held is not None:
            return {"available": True, "job": self._job(held)}
        now = self.clock()
        open_jobs = self.db.execute(
            "SELECT * FROM jobs WHERE (state = ? OR (state = ? AND ? - assigned_at > ?)) AND kind IN (%s)"
            " AND id NOT IN (SELECT job_id FROM refusals WHERE worker = ?)" % ",".join("?" * len(kinds)),
            (QUEUED, ASSIGNED, now, self.assignment_timeout_sec, *kinds, worker),
        ).fetchall()
        if not open_jobs:
            return {"available": False}
        row = min(open_jobs, key=lambda r: (self._priority(r["station"]), r["created_at"], r["id"]))
        self.db.execute(
            "UPDATE jobs SET state = ?, worker = ?, assigned_at = ?, updated_at = ?, started_at = NULL,"
            " reassignments = reassignments + ? WHERE id = ?",
            (ASSIGNED, worker, now, now, row["state"] == ASSIGNED, row["id"]),
        )
        assigned = self.db.execute("SELECT * FROM jobs WHERE id = ?", (row["id"],)).fetchone()
        return {"available": True, "job": self._job(assigned)}

    def start_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Moves an assigned job to in progress: its worker has taken it on, so
        it can no longer be refused. Starting it again changes nothing but the
        ``latest_status`` it carries, so a routine that restarts mid-job can
        repeat the call."""
        row = self._held_by(request, "start")
        status = _status(request)
        now = self.clock()
        if row["state"] == ASSIGNED:
            self.db.execute(
                "UPDATE jobs SET state = ?, started_at = ?, updated_at = ?, latest_status = COALESCE(?, latest_status)"
                " WHERE id = ?",
                (IN_PROGRESS, now, now, status, row["id"]),
            )
        elif status is not None:
            self.db.execute("UPDATE jobs SET latest_status = ?, updated_at = ? WHERE id = ?", (status, now, row["id"]))
        return {"ok": True}

    def refuse_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Puts an assigned job back in the queue for other workers. Only the
        worker it is assigned to can refuse it, and only before it starts the
        job: after that the item may already be on the robot. ``request_job``
        never assigns it to this worker again."""
        row = self._held_by(request, "refuse")
        if row["state"] != ASSIGNED:
            raise BoardError("%s is in progress. Finish it as failed instead" % _name(row))
        status = _status(request)
        now = self.clock()
        self.db.execute(
            "INSERT OR REPLACE INTO refusals (job_id, worker, status, at) VALUES (?, ?, ?, ?)",
            (row["id"], row["worker"], status or "", now),
        )
        self.db.execute(
            "UPDATE jobs SET state = ?, worker = '', assigned_at = NULL, updated_at = ?,"
            " latest_status = COALESCE(?, latest_status) WHERE id = ?",
            (QUEUED, now, status, row["id"]),
        )
        return {"ok": True}

    def get_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        return {"job": self._job(self._find(request))}

    def update_data(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Applies ``data`` to the job's data as a JSON merge patch (RFC 7386):
        each key replaces the one there, an object merges into an object, and
        null removes the key. ``latest_status`` replaces the job's status line.
        Either or both, until the job is final."""
        row = self._find(request)
        patch = request.get("data")
        status = _status(request)
        if patch is None and status is None:
            raise BoardError("'data' or 'latest_status' is required")
        if patch is not None and not isinstance(patch, Mapping):
            raise BoardError("'data' must be an object of keys to set, or null to remove")
        if row["state"] not in OPEN_STATES:
            raise BoardError("%s is %s; it can no longer change" % (_name(row), row["state"]))
        data = merge_patch(json.loads(row["data"]), patch or {})
        self.db.execute(
            "UPDATE jobs SET data = ?, updated_at = ?, latest_status = COALESCE(?, latest_status) WHERE id = ?",
            (_dump(data), self.clock(), status, row["id"]),
        )
        return {"ok": True, "data": data}

    def finish_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        state = _text(request, "state", required=True)
        if state not in (DONE, FAILED):
            raise BoardError("'state' must be %r or %r, not %r" % (DONE, FAILED, state))
        row = self._held_by(request, "finish")
        self._close(row, state, _status(request))
        return {"ok": True}

    def cancel_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        row = self._find(request)
        if row["state"] not in OPEN_STATES:
            raise BoardError("%s is already %s" % (_name(row), row["state"]))
        self._close(row, CANCELED, _status(request))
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
        """Every worker that has sent a heartbeat or holds a job."""
        names = set(self.heartbeats)
        names.update(
            r["worker"] for r in self.db.execute("SELECT DISTINCT worker FROM jobs WHERE state IN (?, ?)", HELD_STATES)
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

    def _overdue(self, row: sqlite3.Row) -> bool:
        """An assignment its worker has neither started nor refused in time."""
        return row["state"] == ASSIGNED and self.clock() - row["assigned_at"] > self.assignment_timeout_sec

    def _priority(self, station: str) -> int:
        try:
            return self.station_priority.index(station)
        except ValueError:
            return len(self.station_priority)

    def _kinds(self, request: Mapping[str, Any]) -> List[str]:
        kinds = request.get("kinds")
        if not isinstance(kinds, (list, tuple)) or not kinds or not all(isinstance(k, str) for k in kinds):
            raise BoardError("'kinds' is required: the job kinds this worker can do, as a list of strings")
        unknown = [k for k in kinds if k not in self.kinds]
        if unknown:
            raise BoardError("kinds %s are not among the configured kinds %s" % (unknown, self.kinds))
        return list(kinds)

    def _held_by(self, request: Mapping[str, Any], verb: str) -> sqlite3.Row:
        """The job ``job_id``, if ``worker`` holds it: assigned or in progress."""
        row = self._find(request)
        worker = _text(request, "worker", required=True)
        if row["state"] not in HELD_STATES:
            raise BoardError("%s is %s, not assigned or in progress" % (_name(row), row["state"]))
        if row["worker"] != worker:
            raise BoardError("%s is assigned to %r; only that worker can %s it" % (_name(row), row["worker"], verb))
        return row

    def _find(self, request: Mapping[str, Any]) -> sqlite3.Row:
        """The job the request names with ``job_id``."""
        if request.get("job_id") is None:
            raise BoardError("'job_id' is required")
        kind, seq = parse_job_id(request["job_id"])
        row = self.db.execute("SELECT * FROM jobs WHERE kind = ? AND seq = ?", (kind, seq)).fetchone()
        if row is None:
            raise BoardError("no job %s" % format_job_id(kind, seq))
        return row

    def _close(self, row: sqlite3.Row, state: str, status: Optional[str]) -> None:
        now = self.clock()
        self.db.execute(
            "UPDATE jobs SET state = ?, finished_at = ?, updated_at = ?, latest_status = COALESCE(?, latest_status)"
            " WHERE id = ?",
            (state, now, now, status, row["id"]),
        )

    def _job(self, row: sqlite3.Row) -> Dict[str, Any]:
        job: Dict[str, Any] = {
            "job_id": _name(row),
            "kind": row["kind"],
            "station": row["station"],
            "data": json.loads(row["data"]),
            "state": row["state"],
            "worker": row["worker"],
            "latest_status": row["latest_status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "reassignments": row["reassignments"],
        }
        for key in ("assigned_at", "started_at", "finished_at"):
            if row[key] is not None:
                job[key] = row[key]
        job["refusals"] = [
            {"worker": r["worker"], "status": r["status"], "at": r["at"]}
            for r in self.db.execute("SELECT * FROM refusals WHERE job_id = ? ORDER BY at", (row["id"],))
        ]
        # Either way the worker has missed an update the board expected of it:
        # its answer to the assignment, then its heartbeat while it does the job.
        if row["state"] == ASSIGNED:
            job["stale"] = self._overdue(row)
        elif row["state"] == IN_PROGRESS:
            job["stale"] = self.is_stale(row["worker"])
        return job

    def _worker(self, worker: str) -> Dict[str, Any]:
        beat: Optional[Heartbeat] = self.heartbeats.get(worker)
        reply: Dict[str, Any] = {"worker": worker, "known": beat is not None, "stale": self.is_stale(worker)}
        if beat is not None:
            reply.update(mode=beat.mode, state=beat.state, last_error=beat.last_error, age_s=self.clock() - beat.at)
        held = self.db.execute(
            "SELECT * FROM jobs WHERE state IN (?, ?) AND worker = ? ORDER BY id LIMIT 1", (*HELD_STATES, worker)
        ).fetchone()
        reply["job_id"] = _name(held) if held is not None else ""
        return reply
