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

POST_FIELDS = ("kind", "station", "data")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    station     TEXT NOT NULL,
    data        TEXT NOT NULL DEFAULT '{}',
    state       TEXT NOT NULL,
    worker      TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    assigned_at REAL,
    finished_at REAL,
    started_at  REAL,
    assignment_timeouts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs (state);
CREATE TABLE IF NOT EXISTS refusals (
    job_id  INTEGER NOT NULL,
    worker  TEXT NOT NULL,
    reason  TEXT NOT NULL DEFAULT '',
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
        cursor = self.db.execute(
            "INSERT INTO jobs (kind, station, data, state, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (kind, station, _dump(merge_patch({}, data)), QUEUED, now, now),
        )
        return {"job_id": format_job_id(int(cursor.lastrowid or 0))}

    def request_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Assigns ``worker`` the next job of one of ``kinds``, skipping jobs it
        has refused, or returns the job it already holds (whatever its kind)."""
        worker = _text(request, "worker", required=True)
        kinds = self._kinds(request)
        self._expire_assignments()
        held = self.db.execute(
            "SELECT * FROM jobs WHERE state IN (?, ?) AND worker = ? ORDER BY id LIMIT 1", (*HELD_STATES, worker)
        ).fetchone()
        if held is not None:
            return {"available": True, "job": self._job(held)}
        queued = self.db.execute(
            "SELECT * FROM jobs WHERE state = ? AND kind IN (%s)"
            " AND id NOT IN (SELECT job_id FROM refusals WHERE worker = ?)" % ",".join("?" * len(kinds)),
            (QUEUED, *kinds, worker),
        ).fetchall()
        if not queued:
            return {"available": False}
        row = min(queued, key=lambda r: (self._priority(r["station"]), r["created_at"], r["id"]))
        now = self.clock()
        self.db.execute(
            "UPDATE jobs SET state = ?, worker = ?, assigned_at = ?, updated_at = ?, started_at = NULL"
            " WHERE id = ? AND state = ?",
            (ASSIGNED, worker, now, now, row["id"], QUEUED),
        )
        return {"available": True, "job": self.job(row["id"])}

    def start_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Moves an assigned job to in progress: its worker has taken it on, so
        it can no longer be refused. Starting it again changes nothing, so a
        routine that restarts mid-job can repeat the call."""
        row_id, row = self._held_by(request, "start")
        if row["state"] == ASSIGNED:
            now = self.clock()
            self.db.execute(
                "UPDATE jobs SET state = ?, started_at = ?, updated_at = ? WHERE id = ?",
                (IN_PROGRESS, now, now, row_id),
            )
        return {"ok": True}

    def refuse_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Puts an assigned job back in the queue for other workers. Only the
        worker it is assigned to can refuse it, and only before it starts the
        job: after that the item may already be on the robot. ``request_job``
        never assigns it to this worker again."""
        row_id, row = self._held_by(request, "refuse")
        if row["state"] != ASSIGNED:
            raise BoardError("%s is in progress. Finish it as failed instead" % format_job_id(row_id))
        now = self.clock()
        self.db.execute(
            "INSERT OR REPLACE INTO refusals (job_id, worker, reason, at) VALUES (?, ?, ?, ?)",
            (row_id, row["worker"], _text(request, "reason"), now),
        )
        self.db.execute(
            "UPDATE jobs SET state = ?, worker = '', assigned_at = NULL, updated_at = ? WHERE id = ?",
            (QUEUED, now, row_id),
        )
        return {"ok": True}

    def get_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        return {"job": self.job(self._job_id(request))}

    def update_data(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        """Applies ``data`` to the job's data as a JSON merge patch (RFC 7386):
        each key replaces the one there, an object merges into an object, and
        null removes the key. Allowed until the job is final."""
        row_id = self._job_id(request)
        patch = request.get("data")
        if not isinstance(patch, Mapping):
            raise BoardError("'data' is required: an object of keys to set, or null to remove")
        row = self._row(row_id)
        if row["state"] not in OPEN_STATES:
            raise BoardError("%s is %s; its data can no longer change" % (format_job_id(row_id), row["state"]))
        data = merge_patch(json.loads(row["data"]), patch)
        self.db.execute("UPDATE jobs SET data = ?, updated_at = ? WHERE id = ?", (_dump(data), self.clock(), row_id))
        return {"ok": True, "data": data}

    def finish_job(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        state = _text(request, "state", required=True)
        if state not in (DONE, FAILED):
            raise BoardError("'state' must be %r or %r, not %r" % (DONE, FAILED, state))
        row_id, _ = self._held_by(request, "finish")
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
        self._expire_assignments()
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
        self._expire_assignments()
        return self._worker(worker)

    def workers(self) -> Dict[str, Dict[str, Any]]:
        """Every worker that has sent a heartbeat or holds a job."""
        self._expire_assignments()
        names = set(self.heartbeats)
        names.update(
            r["worker"] for r in self.db.execute("SELECT DISTINCT worker FROM jobs WHERE state IN (?, ?)", HELD_STATES)
        )
        return {name: self._worker(name) for name in sorted(names)}

    def is_stale(self, worker: str) -> bool:
        beat = self.heartbeats.get(worker)
        return beat is None or self.clock() - beat.at > self.heartbeat_stale_sec

    def counts(self) -> Dict[str, int]:
        self._expire_assignments()
        counts = {state: 0 for state in STATES}
        for row in self.db.execute("SELECT state, COUNT(*) AS n FROM jobs GROUP BY state"):
            counts[row["state"]] = row["n"]
        return counts

    # -- internals ----------------------------------------------------------

    def job(self, row_id: int) -> Dict[str, Any]:
        return self._job(self._row(row_id))

    def _expire_assignments(self) -> None:
        """Requeues every job whose worker neither started nor refused it within
        ``assignment_timeout_sec``. The worker made no decision, so it is not
        recorded as refusing and can be assigned the job again. Nothing runs
        between calls, so every call that reads or changes a job does this first."""
        self.db.execute(
            "UPDATE jobs SET state = ?, worker = '', assigned_at = NULL, updated_at = assigned_at + ?,"
            " assignment_timeouts = assignment_timeouts + 1 WHERE state = ? AND ? - assigned_at > ?",
            (QUEUED, self.assignment_timeout_sec, ASSIGNED, self.clock(), self.assignment_timeout_sec),
        )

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

    def _held_by(self, request: Mapping[str, Any], verb: str) -> Tuple[int, sqlite3.Row]:
        """The job ``job_id``, if ``worker`` holds it: assigned or in progress."""
        row_id = self._job_id(request)
        worker = _text(request, "worker", required=True)
        row = self._row(row_id)
        if row["state"] not in HELD_STATES:
            raise BoardError("%s is %s, not assigned or in progress" % (format_job_id(row_id), row["state"]))
        if row["worker"] != worker:
            raise BoardError(
                "%s is assigned to %r; only that worker can %s it" % (format_job_id(row_id), row["worker"], verb)
            )
        return row_id, row

    def _job_id(self, request: Mapping[str, Any]) -> int:
        if request.get("job_id") is None:
            raise BoardError("'job_id' is required")
        return parse_job_id(request["job_id"])

    def _row(self, row_id: int) -> sqlite3.Row:
        self._expire_assignments()
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            raise BoardError("no job %s" % format_job_id(row_id))
        return row

    def _close(self, row_id: int, state: str, reason: str) -> None:
        now = self.clock()
        self.db.execute(
            "UPDATE jobs SET state = ?, reason = ?, finished_at = ?, updated_at = ? WHERE id = ?",
            (state, reason, now, now, row_id),
        )

    def _job(self, row: sqlite3.Row) -> Dict[str, Any]:
        job: Dict[str, Any] = {
            "job_id": format_job_id(row["id"]),
            "kind": row["kind"],
            "station": row["station"],
            "data": json.loads(row["data"]),
            "state": row["state"],
            "worker": row["worker"],
            "reason": row["reason"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "assignment_timeouts": row["assignment_timeouts"],
        }
        for key in ("assigned_at", "started_at", "finished_at"):
            if row[key] is not None:
                job[key] = row[key]
        job["refusals"] = [
            {"worker": r["worker"], "reason": r["reason"], "at": r["at"]}
            for r in self.db.execute("SELECT * FROM refusals WHERE job_id = ? ORDER BY at", (row["id"],))
        ]
        if row["state"] in HELD_STATES:
            job["stale"] = self.is_stale(row["worker"])
        return job

    def _worker(self, worker: str) -> Dict[str, Any]:
        beat: Optional[Heartbeat] = self.heartbeats.get(worker)
        reply: Dict[str, Any] = {"worker": worker, "known": beat is not None, "stale": self.is_stale(worker)}
        if beat is not None:
            reply.update(mode=beat.mode, state=beat.state, last_error=beat.last_error, age_s=self.clock() - beat.at)
        held = self.db.execute(
            "SELECT id FROM jobs WHERE state IN (?, ?) AND worker = ? ORDER BY id LIMIT 1", (*HELD_STATES, worker)
        ).fetchone()
        reply["job_id"] = format_job_id(held["id"]) if held is not None else ""
        return reply
