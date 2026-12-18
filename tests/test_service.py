"""The Viam model: config, the request shape, and a job's whole life through DoCommand."""

from pathlib import Path

import pytest

pytest.importorskip("viam")

from viam.proto.app.robot import ComponentConfig  # noqa: E402
from viam.utils import dict_to_struct, struct_to_dict  # noqa: E402

from dispatch.board import BoardError  # noqa: E402
from dispatch.service import CALLS, JobBoardService  # noqa: E402
from dispatch.settings import ConfigError  # noqa: E402

DOC = Path(__file__).resolve().parent.parent / "viam_dispatch_job-board.md"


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
                    "data": {"pickup": "package-pickup", "dropoff": "cecily.munn", "for": "Cecily", "slot": 3},
                },
                "comment": "demo package",
            },
        )
    )["job_id"]
    await call(service, {"heartbeat": {"worker": "tracer2a", "mode": "wait_for_job", "state": "running"}})

    assigned = await call(service, {"request_job": {"worker": "tracer2a", "kinds": ["package"]}})
    assert assigned["available"] is True
    assert assigned["job"]["job_id"] == job_id
    assert assigned["job"]["data"]["slot"] == 3

    for handoff in ("at_pickup", "handed_over", "at_dropoff", "taken"):
        reply = await call(service, {"update_data": {"job_id": job_id, "data": {"handoff": handoff}}})
        assert reply["data"]["handoff"] == handoff
    assert (await call(service, {"get_job": {"job_id": job_id}}))["job"]["data"]["handoff"] == "taken"

    await call(service, {"finish_job": {"job_id": job_id, "state": "done", "worker": "tracer2a"}})
    assert (await call(service, {"get_job": {"job_id": job_id}}))["job"]["state"] == "done"
    assert (await call(service, {"request_job": {"worker": "tracer2a", "kinds": ["package"]}})) == {"available": False}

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
        {"get_job": {"job_id": "package-1"}, "list_jobs": {}},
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


async def test_get_status_is_the_status_call(service):
    await call(service, {"post_job": {"kind": "package", "station": "package-buddy"}})
    await call(service, {"heartbeat": {"worker": "tracer2a", "mode": "ready"}})
    status = await service.get_status()
    via_command = await call(service, {"status": {}})
    for reply in (status, via_command):
        reply["workers"]["tracer2a"].pop("age_s")  # the clock moves between the two calls
    assert status == via_command
    assert status["jobs"]["queued"] == 1
    assert status["workers"]["tracer2a"]["mode"] == "ready"
    # It must survive the trip into a protobuf Struct, as GetStatusResponse carries it.
    assert struct_to_dict(dict_to_struct(dict(status)))["kinds"] == ["coffee", "package"]


async def test_get_status_over_grpc(service):
    from viam.proto.common import GetStatusRequest
    from viam.resource.manager import ResourceManager
    from viam.services.generic.service import GenericRPCService

    class Stream:
        def __init__(self, request):
            self.request, self.metadata, self.deadline, self.sent = request, {}, None, None

        async def recv_message(self):
            return self.request

        async def send_message(self, message):
            self.sent = message

    stream = Stream(GetStatusRequest(name="dispatch"))
    await GenericRPCService(ResourceManager([service])).GetStatus(stream)
    assert struct_to_dict(stream.sent.result)["store"].endswith("jobs.sqlite")


def test_every_call_is_documented():
    doc = DOC.read_text()
    missing = [name for name in CALLS + ("GetStatus",) if "`%s`" % name not in doc]
    assert not missing, "add a row for %s to %s" % (missing, DOC.name)
