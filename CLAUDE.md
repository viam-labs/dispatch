# Working on dispatch

The [README](README.md) covers the code layout and the
[model documentation](viam_dispatch_job-board.md) covers every config
attribute and call; read those rather than guessing.

## What this is, and what it is not

A job board. It enforces a job's state (`queued → assigned → in_progress → done | failed`,
or `canceled`) and nothing else. Keep it that way:

- It never interprets a job's `kind` or `data`. Workflow belongs
  in the robot's routine; how a station loads a robot belongs to the station.
- It makes no outbound calls, has no dependencies and commands no motion.
- It does not requeue a job `in_progress` on its own, stale or not: the item
  may already be on the robot. It does not requeue an assignment the
  actor never answered either: the job stays with its actor until another
  actor asks for one (`assignment_timeout_sec`).
- It keeps no roles. Anything that calls it is an actor; being a job's
  source or its assigned actor is a fact about that job.

A new behaviour that needs the board to understand a job is a sign it
belongs somewhere else. Say so before building it.

## Developing

- `board.py` has no Viam imports and is tested directly; `service.py` only
  wires it to the DoCommand shape. New behaviour goes in `board.py` with
  tests.
- Every board method runs without awaiting, so each call is atomic on the
  module's event loop. Do not add an `await` inside one: two actors could
  then be assigned the same job.
- A new call or attribute gets a row in the model documentation in the same
  change; a test checks every call has one.
- Run `ruff check`, `ruff format --check` (0.17.0 exactly) and the tests
  before every push.

## Changes and releases

- Work on a branch named for the change (`feature/`, `fix/`, `chore/`) and
  open a pull request.
- Merging and releasing belong to a person. Ask each time.
- The machines that use the board belong to several teams. Never add a
  remote, API key or config to another team's machine yourself; ask a person.
