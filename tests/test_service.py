"""The Viam model: config, the request shape, and a job's whole life through DoCommand."""

from pathlib import Path

import pytest

pytest.importorskip("viam")

from viam.proto.app.robot import ComponentConfig  # noqa: E402
from viam.utils import dict_to_struct, struct_to_dict  # noqa: E402

from dispatch.board import BoardError  # noqa: E402
from dispatch.service import CALLS, JobBoardService  # noqa: E402
from dispatch.settings import ConfigError  # noqa: E402

DOC = Path(__file__).resolve().parent.parent / "viam-labs_dispatch_job-board.md"


def config(**attributes):
    return ComponentConfig(name="dispatch", attributes=dict_to_struct(attributes))


@pytest.fixture
def service(tmp_path):
    svc = JobBoardService.new(
        config(
            kinds=["coffee", "package"],
            station_priority=["cappuccina", "package-buddy"],
            store=str(tmp_path / "jobs.sqlite"),
        ),
        {},
    )
    yield svc
    svc.board.close()


async def call(service, request):
    # Through a protobuf Struct and back, as viam-server delivers it.
    return await service.do_command(struct_to_dict(dict_to_struct(request)))


def test_validate_config_has_no_dependencies():
    assert JobBoardService.validate_config(config(kinds=["package"])) == ([], [])


def test_validate_config_refuses_bad_config():
    with pytest.raises(ConfigError):
        JobBoardService.validate_config(config(kinds=[]))


async def test_a_package_job_from_post_to_done(service):
    job_id = (
        await call(
            service,
            {
                "post_job": {
                    "kind": "package",
                    "station": "package-buddy",
                    "pickup": "package-pickup",
                    "dropoff": "cecily.munn",
                    "for": "Cecily",
                    "data": {"slot": 3},
                },
                "comment": "demo package",
            },
        )
    )["job_id"]
    await call(service, {"heartbeat": {"worker": "tracer2a", "mode": "wait_for_job", "state": "running"}})

    claimed = await call(service, {"next_job": {"worker": "tracer2a"}})
    assert claimed["available"] is True
    assert claimed["job"]["job_id"] == job_id
    assert claimed["job"]["data"] == {"slot": 3}

    for handoff in ("at_pickup", "handed_over", "at_dropoff", "taken"):
        assert await call(service, {"set_handoff": {"job_id": job_id, "handoff": handoff}}) == {"ok": True}
    assert (await call(service, {"get_job": {"job_id": job_id}}))["job"]["handoff"] == "taken"

    await call(service, {"finish_job": {"job_id": job_id, "state": "done", "worker": "tracer2a"}})
    assert (await call(service, {"get_job": {"job_id": job_id}}))["job"]["state"] == "done"
    assert (await call(service, {"next_job": {"worker": "tracer2a"}})) == {"available": False}

    status = await call(service, {"status": {}})
    assert status["jobs"]["done"] == 1
    assert status["workers"]["tracer2a"]["mode"] == "wait_for_job"


async def test_a_refused_call_raises(service):
    with pytest.raises(BoardError, match="configured kinds"):
        await call(service, {"post_job": {"kind": "laundry", "station": "x"}})


@pytest.mark.parametrize(
    "request_",
    [
        {},
        {"comment": "only a comment"},
        {"get_job": {"job_id": "j-0001"}, "list_jobs": {}},
        {"launch": {}},
        {"command": "list_jobs"},
        {"list_jobs": "not an object"},
    ],
)
async def test_a_request_must_name_exactly_one_call(service, request_):
    with pytest.raises(BoardError):
        await call(service, request_)


async def test_a_call_with_no_fields_is_allowed(service):
    assert (await call(service, {"list_jobs": {}}))["jobs"] == []
    assert service.run({"list_jobs": None})["jobs"] == []


async def test_reconfigure_keeps_jobs_and_heartbeats(service, tmp_path):
    await call(service, {"post_job": {"kind": "package", "station": "package-buddy"}})
    await call(service, {"heartbeat": {"worker": "tracer2a", "mode": "ready"}})
    service.reconfigure(config(kinds=["package"], store=str(tmp_path / "jobs.sqlite")), {})
    assert len((await call(service, {"list_jobs": {}}))["jobs"]) == 1
    assert (await call(service, {"get_worker": {"worker": "tracer2a"}}))["known"] is True
    with pytest.raises(BoardError, match="configured kinds"):
        await call(service, {"post_job": {"kind": "coffee", "station": "cappuccina"}})


async def test_a_new_store_path_keeps_heartbeats(service, tmp_path):
    await call(service, {"heartbeat": {"worker": "tracer2a", "mode": "ready"}})
    service.reconfigure(config(kinds=["package"], store=str(tmp_path / "other.sqlite")), {})
    assert (await call(service, {"list_jobs": {}}))["jobs"] == []
    assert (await call(service, {"get_worker": {"worker": "tracer2a"}}))["known"] is True


def test_every_call_is_documented():
    doc = DOC.read_text()
    missing = [name for name in CALLS if "`%s`" % name not in doc]
    assert not missing, "add a row for %s to %s" % (missing, DOC.name)
