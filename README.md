# Module dispatch

A Viam module that coordinates office robots through a job board. Stations
post jobs, robots are assigned them one at a time, and both sides read and patch
the job's free-form data. The board knows no workflow: the steps live in each
robot's routine (for example a
[`viam-labs:service:routine`](https://app.viam.com/module/viam-labs/routine)),
and each station decides how it loads the robot.

## Models

- [`viam:dispatch:job-board`](viam_dispatch_job-board.md) — a
  generic service whose DoCommands are the board's calls (`post_job`,
  `request_job`, `start_job`, `refuse_job`, `update_data`, `finish_job`, …). The
  [model documentation](viam_dispatch_job-board.md) is the reference
  for every config attribute and call.

## Code layout

`src/main.py` is the pyinstaller entrypoint; everything else is in
`src/dispatch/`:

| Module | Owns |
| --- | --- |
| `board.py` | `JobBoard`: the jobs (in SQLite), their state rules, the assignment order, and the workers' heartbeats (in memory). No Viam imports. |
| `settings.py` | The config attributes, read, defaulted and checked. |
| `service.py` | The Viam model: config and reconfigure, and the DoCommand request shape. |

## Developing

```bash
uv venv --python 3.11 venv
uv pip install --python venv/bin/python -r requirements.txt -r requirements-dev.txt ruff==0.17.0
venv/bin/ruff check . && venv/bin/ruff format .
venv/bin/python -m pytest -q
```

CI runs `ruff check`, `ruff format --check` (ruff 0.17.0) and the tests on
Python 3.11.

## Releases

Every commit on `main` that passes CI is published as a release candidate
(`vX.Y.Z-rcNNN`). A release is cut with the Release workflow:

```bash
gh workflow run release.yml -f bump=patch
```

Publishing uses the GitHub organization secrets `VIAM_DEV_API_KEY_ID` and
`VIAM_DEV_API_KEY`, an API key for the Viam organization that owns the
module.
