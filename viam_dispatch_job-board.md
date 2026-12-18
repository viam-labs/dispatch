# Model viam:dispatch:job-board

A job board for office robots. Anything that calls the board is an actor,
known by the name it gives: a station such as Cappuccina or package-buddy, a
rover's routine, a person at a terminal. One actor posts a job, another is
assigned it by `request_job`, and both read and patch the job's free-form
`data` until the assigned actor finishes it. Every machine involved needs
one remote, to the machine running this service, instead of one to every
machine it works with.

A role belongs to a job, not to an actor: every job has a source actor, which
posted it, and an assigned actor, which does it. The same actor can be the
source of one job and assigned another. The board keeps no list of who may
do what.

The board enforces only a job's state. It never reads `kind` or `data`,
makes no outbound calls and commands no motion: the steps live in the
assigned actor's routine, and each source decides how it loads the robot.

## Configuration

```json
{
  "kinds": ["coffee", "package"],
  "source_priority": ["cappuccina", "package-buddy"],
  "heartbeat_stale_sec": 60,
  "assignment_timeout_sec": 60
}
```

### Attributes

| Name | Type | Inclusion | Description |
| --- | --- | --- | --- |
| `kinds` | list of strings | Required | The job kinds the board accepts. A robot's routine runs the mode named by a job's kind, so list only kinds the routine has a mode for; `post_job` refuses any other. |
| `source_priority` | list of strings | Optional | Source actors in priority order, highest first. `request_job` hands out the oldest available job from the highest-priority source. Sources not listed come after the listed ones. Default: none, so oldest first. |
| `heartbeat_stale_sec` | number | Optional | An actor whose last heartbeat is older than this is stale, and so is any job it has in progress. Default `60`. |
| `assignment_timeout_sec` | number | Optional | How long an actor has to start or refuse a job it was assigned. After that the job is stale, and `request_job` can give it to another actor. Default `60`. |
| `store` | string | Optional | Path of the SQLite file that holds the jobs. Default `jobs.sqlite` in the module's data directory (`$VIAM_MODULE_DATA`), which survives module upgrades. `":memory:"` keeps jobs in memory only, so they are lost when the module restarts. The job format is still changing and stores are not migrated, so use `":memory:"` for now, or delete the file after an upgrade. |

The service has no dependencies.

## Jobs

| Field | Set by | Meaning |
| --- | --- | --- |
| `job_id` | Board | The job's kind and its number among jobs of that kind: `package-1`, `package-2`, `coffee-1`, … |
| `kind` | Source | What the job is; one of `kinds` |
| `source_actor` | Board | The actor that posted it: the `actor` of its `post_job`. Used for priority and for filtering the list. It is not a place; where to load is a key in `data`. |
| `data` | Source, then either actor | Everything else, as a JSON object the board stores and never reads. Set by `post_job`, patched by `update_data` while the job is open. |
| `state` | Board | `queued`, `assigned`, `in_progress`, `done`, `failed` or `canceled` |
| `assigned_actor` | Board | The actor that holds it: the one it is assigned to, and that then does it. Empty while the job is `queued`. |
| `latest_status` | Either actor | One free-form line on where the job stands, such as `driving to pickup` or `waiting to be loaded`. `post_job`, `start_job`, `update_data`, `finish_job` and `cancel_job` can each replace it, until the job is final. The board never reads it. |
| `created_at`, `updated_at` | Board | Unix times. `updated_at` moves on every change: assignment, reassignment, start, refusal, data patch, finish, cancel. |
| `assigned_at`, `started_at`, `finished_at` | Board | Unix times, each present once it has happened. A refusal clears `assigned_at`; a reassignment resets it. |
| `refusals` | Board | Every actor that refused the job: `[{"actor", "reason", "at"}]`. The reason is kept only here; a refusal leaves `latest_status` alone. |
| `reassignments` | Board | How many times the job was taken from an actor that did not answer its assignment in time and assigned to another |
| `stale` | Board | `assigned` and `in_progress` jobs only: the assigned actor has missed an update the board expected. For an `assigned` job, it has neither started nor refused the job within `assignment_timeout_sec`; heartbeats do not count. For a job `in_progress`, its heartbeat is missing or older than `heartbeat_stale_sec`. |
| `source_stale` | Board | `queued`, `assigned` and `in_progress` jobs only: the source actor was sending heartbeats and its last one is older than `heartbeat_stale_sec`. False for a source that has never sent one. A flag only: the board still hands the job out, and the routine decides what to do about it. |

**State rules.** These are the only rules the board enforces.

```
queued → assigned → in_progress → done | failed
```

- A job starts `queued`. Only `request_job` moves it to `assigned`: the board has given it to an actor, which has not yet said it will do it.
- The assigned actor either starts the job with `start_job`, which moves it to `in_progress`, or refuses it with `refuse_job`, which moves it back to `queued`. The board never assigns an actor a job it refused.
- An assignment is soft. If the actor neither starts nor refuses the job within `assignment_timeout_sec`, the job stays `assigned` to it, marked `stale`, and `request_job` offers it to other actors in the same order as the queued jobs. Until another actor is assigned it, the first can still start, refuse or finish it; after that those calls are refused. An actor that lost a job this way made no decision, so it is not recorded as refusing and can be assigned the job again.
- A job `in_progress` is its assigned actor's until it is final. The board never requeues it, however long it takes and even if the actor goes stale.
- A job `in_progress` cannot be refused: its item may already be on the robot, so it is finished as `failed` instead.
- Only the actor that holds a job can finish it, as `done` or `failed`, from `assigned` or `in_progress`.
- An actor can be assigned a job it posted.
- A `queued`, `assigned` or `in_progress` job can be canceled.
- `done`, `failed` and `canceled` are final, and so is the data of a job in one of them.

**Data keys are an agreement between a job's two actors.** The
board stores them and never reads them. The office stations and the rover's
routine use these:

| Key | Written by | Meaning |
| --- | --- | --- |
| `pickup`, `dropoff` | Source, in `post_job` | Where the robot loads and delivers, as the robot's own location names |
| `for` | Source, in `post_job` | The name the robot announces |
| `handoff` | Either actor | How the handoff is going: `at_pickup`, `ready`, `retrying`, `handed_over`, `failed`, `at_dropoff`, `taken`, `returned` |

A source adds whatever else it needs (an order id, a shelf slot). Keys that
both actors write should be different keys, or only one
side writes at a time, as with `handoff`.

**Stale jobs are flagged, never requeued.** A job in progress may already
have its item on the robot, so a person checks and cancels. An assigned job
whose actor did not answer in time stays with that actor until another
actor asks for a job.

## DoCommand

A request names one call as its key, with the call's fields as its value.
Any request may also carry a `"comment"`, which is logged with the call. A
refused call returns an error.

```json
{"post_job": {"kind": "package", "actor": "package-buddy", "data": {"pickup": "package-pickup", "dropoff": "cecily.munn", "for": "Cecily"}}, "comment": "Demo run"}
```

Every call that says who is calling takes `actor`, the caller's name.

| Call | Caller | Fields | Reply |
| --- | --- | --- | --- |
| `post_job` | Any actor | `kind`, `actor` (required); `data`, `latest_status`. Any other field is refused: put it in `data`. | `{"job_id": "package-1"}`. The caller becomes the job's `source_actor`. |
| `request_job` | Any actor | `actor`, `kinds`: the job kinds this actor can do, all among the configured `kinds` | Assigns the actor the next job of one of `kinds` that it has not refused, from the queued jobs and the assignments other actors did not answer in time: `{"available": true, "job": {...}}`, or `{"available": false}`. An actor that already holds a job, `assigned` or `in_progress`, gets that job again, whatever its kind, so a routine that restarts mid-job picks up where it was. |
| `start_job` | The assigned actor | `job_id`, `actor`; `latest_status` | `{"ok": true}`. The job moves to `in_progress` and can no longer be refused. Starting a job already in progress changes nothing but the `latest_status` it carries, so a routine that restarts mid-job can repeat the call. |
| `refuse_job` | The assigned actor | `job_id`, `actor`; `reason`, kept in the job's `refusals` | `{"ok": true}`. The job goes back to `queued` for other actors, and this actor is never assigned it again. Only while the job is `assigned`. |
| `get_job` | Anyone | `job_id` | `{"job": {...}}` |
| `update_data` | Either actor | `job_id`, and `data`, `latest_status` or both. `data` is a [JSON merge patch](https://www.rfc-editor.org/rfc/rfc7386) applied to the job's data. Each key replaces the one there, an object merges into an object, and null removes the key. Only until the job is final. | `{"ok": true, "data": {...}}`, the job's data after the patch |
| `finish_job` | The actor holding the job | `job_id`, `actor`, `state` (`done` or `failed`); `latest_status` | `{"ok": true}` |
| `cancel_job` | Source or person | `job_id`; `latest_status` | `{"ok": true}` |
| `list_jobs` | Anyone | `state`, `source_actor`, `limit` (default 100), all optional | `{"jobs": [...], "actors": {...}}`, newest job first |
| `heartbeat` | Any actor | `actor`; `mode`, `state`, `last_error` | `{"ok": true}` |
| `get_actor` | Anyone | `actor` | `{"actor", "known", "stale", "job_id", "mode", "state", "last_error", "age_s"}`. `known` is false, and the last four are absent, until the actor's first heartbeat. `job_id` is the job it holds, or empty. |
| `status` | Anyone | none | The same reply as `GetStatus`, for tools that only send DoCommands |

## GetStatus

The service's `GetStatus` returns the build stamp, the store path, the
settings, job counts by state, and every actor as `get_actor` describes it: each one
that has sent a heartbeat, holds a job, or is the source of a job that is not
final.

```json
{"build": {"commit": "77b1cbc", "built_at": "2026-12-17T22:56:23Z", "version": ""},
 "store": ":memory:", "kinds": ["coffee", "package"], "source_priority": ["cappuccina", "package-buddy"],
 "heartbeat_stale_sec": 60, "assignment_timeout_sec": 60,
 "jobs": {"queued": 0, "assigned": 0, "in_progress": 0, "done": 0, "failed": 0, "canceled": 0},
 "actors": {}}
```

Heartbeats are kept in memory, so after a restart an actor is unknown (and
stale) until its next one.

## Using it from a routine

Point the routine's heartbeat at the board, wait on `request_job`, and branch
on the job's kind:

```json
"heartbeat": {"every_secs": 5, "resource": "dispatch", "method": "DoCommand",
  "request": {"heartbeat": {"actor": "tracer2a", "mode": "{{status.mode}}", "state": "{{status.state}}", "last_error": "{{status.last_error}}"}}},
"modes": {
  "wait_for_job": {
    "steps": [
      {"until": {"resource": "dispatch", "method": "DoCommand", "request": {"request_job": {"actor": "tracer2a", "kinds": ["coffee", "package"]}},
                 "every": "10s", "when": "result.available"},
       "then": "{{result.job.kind}}", "pass": {"job": "{{result.job}}"}}
    ]
  },
  "package": {
    "steps": [
      {"resource": "navigation", "method": "DoCommand", "request": {"command": "navigate_to_location", "name": "{{job.data.pickup}}"}},
      "...",
      {"resource": "dispatch", "method": "DoCommand", "request": {"update_data": {"job_id": "{{job.job_id}}", "data": {"handoff": "at_pickup"}}}}
    ]
  }
}
```

Later steps wait on the handoff with `get_job` and
`"when": "result.job.data.handoff == handed_over"`.

A mode can check a job before starting it, and refuse it if the robot can't
do it. For example, ask navigation whether `job.data.dropoff` is reachable,
and on `result.feasible == false` send
`{"refuse_job": {"job_id": "{{job.job_id}}", "actor": "tracer2a", "reason": "dropoff unreachable"}}`
and go back to `wait_for_job`. Otherwise send
`{"start_job": {"job_id": "{{job.job_id}}", "actor": "tracer2a"}}` before
the robot moves: from there the job is the robot's to finish, as `done` or
`failed`. A source can send heartbeats the same way, under its own name; a
job then shows `source_stale` if its source goes quiet, which a mode can
check before driving to it. The reachability check should fit inside `assignment_timeout_sec`: past it,
another robot can be assigned the job. If `start_job` is refused, that has
happened: go back to `wait_for_job` without moving.

## Trying it from the CLI

```bash
viam machines part run --part <part-id> --method viam.service.generic.v1.GenericService.DoCommand \
  --data '{"name": "dispatch", "command": {"list_jobs": {}}}'
```
