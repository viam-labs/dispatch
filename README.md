# Module dispatch

A Viam module that coordinates office robots through a job board. Stations
post jobs, robots claim them one at a time, and both sides trade a handoff
status through the job. The board knows no workflow: the steps live in each
robot's routine (for example a
[`viam-labs:service:routine`](https://app.viam.com/module/viam-labs/routine)),
and each station decides how it loads the robot.

## Models

- [`viam-labs:dispatch:job-board`](viam-labs_dispatch_job-board.md) — a
  generic service whose DoCommands are the board's calls (`post_job`,
  `next_job`, `set_handoff`, `finish_job`, …). The
  [model documentation](viam-labs_dispatch_job-board.md) is the reference
  for every config attribute and call.

## Code layout

`src/main.py` is the pyinstaller entrypoint; everything else is in
`src/dispatch/`:

| Module | Owns |
| --- | --- |
| `board.py` | `JobBoard`: the jobs (in SQLite), their state rules, the claim order, and the workers' heartbeats (in memory). No Viam imports. |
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

Publishing needs the repository secrets `viam_key_id` and `viam_key_value`:
an organization API key for the `viam-labs` namespace.
