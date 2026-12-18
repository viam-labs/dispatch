# Model viam:dispatch:job-board

A job board for office robots. Stations (Cappuccina, package-buddy, …) post
jobs; a robot's routine claims them one at a time with `request_job`; and both
sides read and patch the job's free-form `data` until the robot finishes it. Every machine involved needs one remote, to the machine running
this service, instead of one to every machine it works with.

The board enforces only a job's state. It never reads `kind` or `data`,
makes no outbound calls and commands no motion: the steps live in the
robot's routine, and each station decides how it loads the robot.

## Configuration

```json
{
  "kinds": ["coffee", "package"],
  "station_priority": ["cappuccina", "package-buddy"],
  "heartbeat_stale_sec": 60
}
```

### Attributes

| Name | Type | Inclusion | Description |
| --- | --- | --- | --- |
| `kinds` | list of strings | Required | The job kinds the board accepts. A robot's routine runs the mode named by a job's kind, so list only kinds the routine has a mode for; `post_job` refuses any other. |
| `station_priority` | list of strings | Optional | Stations in priority order, highest first. `request_job` hands out the oldest queued job from the highest-priority station. Stations not listed come after the listed ones. Default: none, so oldest first. |
| `heartbeat_stale_sec` | number | Optional | A worker whose last heartbeat is older than this is stale, and so is any job it holds. Default `60`. |
| `store` | string | Optional | Path of the SQLite file that holds the jobs. Default `jobs.sqlite` in the module's data directory (`$VIAM_MODULE_DATA`), which survives module upgrades. `":memory:"` keeps jobs in memory only, so they are lost when the module restarts. The job format is still changing and stores are not migrated, so use `":memory:"` for now, or delete the file after an upgrade. |

The service has no dependencies.

## Jobs

| Field | Set by | Meaning |
| --- | --- | --- |
| `job_id` | Board | `j-0001`, `j-0002`, … |
| `kind` | Station | What the job is; one of `kinds` |
| `station` | Station | Who posted it, for priority and for filtering the list |
| `data` | Station, then station or robot | Everything else, as a JSON object the board stores and never reads. Set by `post_job`, patched by `update_data` while the job is open. |
| `state` | Board | `queued`, `claimed`, `done`, `failed` or `canceled` |
| `worker` | Board | The robot that claimed it |
| `reason` | Whoever finished or canceled it | Why |
| `created_at`, `updated_at` | Board | Unix times. `updated_at` moves on every change: claim, start, refusal, data patch, finish, cancel. |
| `claimed_at`, `started_at`, `finished_at` | Board | Unix times, each present once it has happened |
| `refusals` | Board | Every worker that refused the job: `[{"worker", "reason", "at"}]` |
| `stale` | Board | Claimed jobs only: the worker's heartbeat is missing or older than `heartbeat_stale_sec` |
| `started` | Board | Claimed jobs only: the worker has called `start_job`, so it can no longer refuse the job |

**State rules.** These are the only rules the board enforces.

- A job starts `queued`. Only `request_job` moves it to `claimed`.
- Only the worker that claimed a job can finish it, as `done` or `failed`.
- Only the worker that claimed a job can start it, with `start_job`. Starting says the worker has committed to the job; it is not a state, and a job can be finished without it.
- Only the worker that claimed a job can refuse it, which puts it back to `queued`, and only before it has started. A started job may already have its item on the robot, so it is finished as `failed` instead. A worker is never offered a job it refused.
- A `queued` or `claimed` job can be canceled.
- `done`, `failed` and `canceled` are final, and so is the data of a job in one of them.

**Data keys are an agreement between a station and the routine.** The
board stores them and never reads them. The office stations and the rover's
routine use these:

| Key | Written by | Meaning |
| --- | --- | --- |
| `pickup`, `dropoff` | Station, in `post_job` | Where the robot loads and delivers, as the robot's own location names |
| `for` | Station, in `post_job` | The name the robot announces |
| `handoff` | Station or robot | How the handoff is going: `at_pickup`, `ready`, `retrying`, `handed_over`, `failed`, `at_dropoff`, `taken`, `returned` |

A station adds whatever else it needs (an order id, a shelf slot). Keys that
the station and the robot both write should be different keys, or only one
side writes at a time, as with `handoff`.

**Stale jobs are flagged, never requeued**, because the item may already be
on the robot. A person checks and cancels.

## DoCommand

A request names one call as its key, with the call's fields as its value.
Any request may also carry a `"comment"`, which is logged with the call. A
refused call returns an error.

```json
{"post_job": {"kind": "package", "station": "package-buddy", "data": {"pickup": "package-pickup", "dropoff": "cecily.munn", "for": "Cecily"}}, "comment": "Demo run"}
```

| Call | Caller | Fields | Reply |
| --- | --- | --- | --- |
| `post_job` | Station | `kind`, `station` (required); `data`. Any other field is refused: put it in `data`. | `{"job_id": "j-0001"}` |
| `request_job` | Robot | `worker`, `kinds`: the job kinds this worker can do, all among the configured `kinds` | Claims the next queued job of one of `kinds` that the worker has not refused: `{"available": true, "job": {...}}`, or `{"available": false}`. A worker that already holds a claimed job gets that job again, whatever its kind, so a routine that restarts mid-job picks up where it was. |
| `start_job` | The claiming robot | `job_id`, `worker` | `{"ok": true}`. From here the job can no longer be refused. Starting a started job changes nothing, so a routine that restarts mid-job can repeat the call. |
| `refuse_job` | The claiming robot | `job_id`, `worker`; `reason` | `{"ok": true}`. The job goes back to `queued` for other workers. Refused once it has started. |
| `get_job` | Anyone | `job_id` | `{"job": {...}}` |
| `update_data` | Station or robot | `job_id`, `data`: a [JSON merge patch](https://www.rfc-editor.org/rfc/rfc7386) applied to the job's data. Each key replaces the one there, an object merges into an object, and null removes the key. Only while the job is `queued` or `claimed`. | `{"ok": true, "data": {...}}`, the job's data after the patch |
| `finish_job` | The claiming robot | `job_id`, `worker`, `state` (`done` or `failed`); `reason` | `{"ok": true}` |
| `cancel_job` | Station or person | `job_id`; `reason` | `{"ok": true}` |
| `list_jobs` | Anyone | `state`, `station`, `limit` (default 100), all optional | `{"jobs": [...], "workers": {...}}`, newest job first |
| `heartbeat` | The routine's heartbeat | `worker`; `mode`, `state`, `last_error` | `{"ok": true}` |
| `get_worker` | Anyone | `worker` | `{"worker", "known", "stale", "job_id", "mode", "state", "last_error", "age_s"}`. `known` is false, and the last four are absent, until the worker's first heartbeat. `job_id` is the job it holds, or empty. |
| `status` | Anyone | none | The same reply as `GetStatus`, for tools that only send DoCommands |

## GetStatus

The service's `GetStatus` returns the build stamp, the store path, the
settings, job counts by state, and every worker as `get_worker` describes it.

```json
{"build": {"commit": "77b1cbc", "built_at": "2026-12-17T22:56:23Z", "version": ""},
 "store": ":memory:", "kinds": ["coffee", "package"], "station_priority": ["cappuccina", "package-buddy"],
 "heartbeat_stale_sec": 60, "jobs": {"queued": 0, "claimed": 0, "done": 0, "failed": 0, "canceled": 0},
 "workers": {}}
```

Heartbeats are kept in memory, so after a restart a worker is unknown (and
stale) until its next one.

## Using it from a routine

Point the routine's heartbeat at the board, wait on `request_job`, and branch
on the job's kind:

```json
"heartbeat": {"every_secs": 5, "resource": "dispatch", "method": "DoCommand",
  "request": {"heartbeat": {"worker": "tracer2a", "mode": "{{status.mode}}", "state": "{{status.state}}", "last_error": "{{status.last_error}}"}}},
"modes": {
  "wait_for_job": {
    "steps": [
      {"until": {"resource": "dispatch", "method": "DoCommand", "request": {"request_job": {"worker": "tracer2a", "kinds": ["coffee", "package"]}},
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
`{"refuse_job": {"job_id": "{{job.job_id}}", "worker": "tracer2a", "reason": "dropoff unreachable"}}`
and go back to `wait_for_job`. Otherwise send
`{"start_job": {"job_id": "{{job.job_id}}", "worker": "tracer2a"}}` before
the robot moves: from there the job is the robot's to finish, as `done` or
`failed`.

## Trying it from the CLI

```bash
viam machines part run --part <part-id> --method viam.service.generic.v1.GenericService.DoCommand \
  --data '{"name": "dispatch", "command": {"list_jobs": {}}}'
```
