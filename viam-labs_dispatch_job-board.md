# Model viam-labs:dispatch:job-board

A job board for office robots. Stations (Cappuccina, package-buddy, …) post
jobs; a robot's routine claims them one at a time with `next_job`; and both
sides trade a free-form `handoff` string through the job until the robot
finishes it. Every machine involved needs one remote, to the machine running
this service, instead of one to every machine it works with.

The board enforces only a job's state. It never reads `kind`, `data` or
`handoff`, makes no outbound calls and commands no motion: the steps live in
the robot's routine, and each station decides how it loads the robot.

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
| `station_priority` | list of strings | Optional | Stations in priority order, highest first. `next_job` hands out the oldest queued job from the highest-priority station. Stations not listed come after the listed ones. Default: none, so oldest first. |
| `heartbeat_stale_sec` | number | Optional | A worker whose last heartbeat is older than this is stale, and so is any job it holds. Default `60`. |
| `store` | string | Optional | Path of the SQLite file that holds the jobs. Default `jobs.sqlite` in the module's data directory (`$VIAM_MODULE_DATA`), which survives module upgrades. |

The service has no dependencies.

## Jobs

| Field | Set by | Meaning |
| --- | --- | --- |
| `job_id` | Board | `j-0001`, `j-0002`, … |
| `kind` | Station | What the job is; one of `kinds` |
| `station` | Station | Who posted it |
| `pickup`, `dropoff` | Station | Where the robot loads and delivers, as the robot's own location names |
| `for` | Station | The name the robot announces |
| `data` | Station | The station's own fields, returned as sent |
| `state` | Board | `queued`, `claimed`, `done`, `failed` or `canceled` |
| `handoff` | Station or robot | A free-form string the board stores and never reads. Empty until written. |
| `worker` | Board | The robot that claimed it |
| `reason` | Whoever finished or canceled it | Why |
| `created_at`, `claimed_at`, `handoff_at`, `finished_at` | Board | Unix times; each is present once it has happened |
| `stale` | Board | Claimed jobs only: the worker's heartbeat is missing or older than `heartbeat_stale_sec` |

**State rules.** These are the only rules the board enforces.

- A job starts `queued`. Only `next_job` moves it to `claimed`.
- Only the worker that claimed a job can finish it, as `done` or `failed`.
- A `queued` or `claimed` job can be canceled.
- `done`, `failed` and `canceled` are final. `handoff` can be written only while the job is `claimed`.

**Stale jobs are flagged, never requeued**, because the item may already be
on the robot. A person checks and cancels.

## DoCommand

A request names one call as its key, with the call's fields as its value.
Any request may also carry a `"comment"`, which is logged with the call. A
refused call returns an error.

```json
{"post_job": {"kind": "package", "station": "package-buddy", "pickup": "package-pickup", "dropoff": "cecily.munn", "for": "Cecily"}, "comment": "Demo run"}
```

| Call | Caller | Fields | Reply |
| --- | --- | --- | --- |
| `post_job` | Station | `kind`, `station` (required); `pickup`, `dropoff`, `for`, `data` | `{"job_id": "j-0001"}` |
| `next_job` | Robot | `worker` | `{"available": true, "job": {...}}`, or `{"available": false}`. A worker that already holds a claimed job gets that job again, so a routine that restarts mid-job picks up where it was. |
| `get_job` | Anyone | `job_id` | `{"job": {...}}` |
| `set_handoff` | Station or robot | `job_id`, `handoff` | `{"ok": true}` |
| `finish_job` | The claiming robot | `job_id`, `worker`, `state` (`done` or `failed`); `reason` | `{"ok": true}` |
| `cancel_job` | Station or person | `job_id`; `reason` | `{"ok": true}` |
| `list_jobs` | Anyone | `state`, `station`, `limit` (default 100), all optional | `{"jobs": [...], "workers": {...}}`, newest job first |
| `heartbeat` | The routine's heartbeat | `worker`; `mode`, `state`, `last_error` | `{"ok": true}` |
| `get_worker` | Anyone | `worker` | `{"worker", "known", "stale", "job_id", "mode", "state", "last_error", "age_s"}`. `known` is false, and the last four are absent, until the worker's first heartbeat. `job_id` is the job it holds, or empty. |
| `status` | Anyone | none | Build stamp, store path, settings, job counts by state, and every worker |

Heartbeats are kept in memory, so after a restart a worker is unknown (and
stale) until its next one.

## Using it from a routine

Point the routine's heartbeat at the board, wait on `next_job`, and branch
on the job's kind:

```json
"heartbeat": {"every_secs": 5, "resource": "dispatch", "method": "DoCommand",
  "request": {"heartbeat": {"worker": "tracer2a", "mode": "{{status.mode}}", "state": "{{status.state}}", "last_error": "{{status.last_error}}"}}},
"modes": {
  "wait_for_job": {
    "steps": [
      {"until": {"resource": "dispatch", "method": "DoCommand", "request": {"next_job": {"worker": "tracer2a"}},
                 "every": "10s", "when": "result.available"},
       "then": "{{result.job.kind}}", "pass": {"job": "{{result.job}}"}}
    ]
  }
}
```

## Trying it from the CLI

```bash
viam machines part run --part <part-id> --method viam.service.generic.v1.GenericService.DoCommand \
  --data '{"name": "dispatch", "command": {"list_jobs": {}}}'
```
