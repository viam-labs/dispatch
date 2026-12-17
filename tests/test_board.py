"""The job board's state rules, order, heartbeats and persistence."""

import pytest

from dispatch.board import BoardError, JobBoard, parse_job_id


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def board(clock):
    b = JobBoard(":memory:", kinds=["coffee", "package"], station_priority=["cappuccina", "package-buddy"], clock=clock)
    yield b
    b.close()


def post(board, clock, kind="package", station="package-buddy", **fields):
    clock.advance(1)
    request = {"kind": kind, "station": station, "pickup": "package-pickup", "dropoff": "cecily.munn", "for": "Cecily"}
    request.update(fields)
    return board.post_job(request)["job_id"]


def claim(board, worker="tracer2a"):
    return board.next_job({"worker": worker})


# -- posting ---------------------------------------------------------------


def test_a_posted_job_is_queued_with_what_the_station_sent(board, clock):
    job_id = post(board, clock, data={"order_id": "c-881"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job_id == "j-0001"
    assert job["state"] == "queued"
    assert job["kind"] == "package"
    assert job["pickup"] == "package-pickup"
    assert job["dropoff"] == "cecily.munn"
    assert job["for"] == "Cecily"
    assert job["data"] == {"order_id": "c-881"}
    assert job["handoff"] == "" and job["worker"] == ""


def test_a_kind_not_in_config_is_refused(board, clock):
    with pytest.raises(BoardError, match="configured kinds"):
        post(board, clock, kind="laundry")


@pytest.mark.parametrize("missing", ["kind", "station"])
def test_kind_and_station_are_required(board, missing):
    request = {"kind": "package", "station": "package-buddy"}
    del request[missing]
    with pytest.raises(BoardError, match=missing):
        board.post_job(request)


def test_data_must_be_an_object(board, clock):
    with pytest.raises(BoardError, match="data"):
        post(board, clock, data=["not", "an", "object"])


@pytest.mark.parametrize("bad", ["", "x", "j-", "j-0", "j-abc", None])
def test_a_malformed_job_id_is_refused(board, bad):
    with pytest.raises(BoardError):
        board.get_job({"job_id": bad})


def test_job_ids_parse_with_or_without_the_prefix():
    assert parse_job_id("j-0012") == 12
    assert parse_job_id("12") == 12
    assert parse_job_id(12.0) == 12


def test_an_unknown_job_is_an_error(board):
    with pytest.raises(BoardError, match="no job j-0099"):
        board.get_job({"job_id": "j-0099"})


# -- claiming --------------------------------------------------------------


def test_nothing_queued_means_nothing_available(board):
    assert claim(board) == {"available": False}


def test_next_job_claims_it_for_the_worker(board, clock):
    job_id = post(board, clock)
    reply = claim(board)
    assert reply["available"] is True
    assert reply["job"]["job_id"] == job_id
    assert reply["job"]["state"] == "claimed"
    assert reply["job"]["worker"] == "tracer2a"


def test_a_worker_that_holds_a_job_gets_the_same_job_again(board, clock):
    first = post(board, clock)
    post(board, clock)
    assert claim(board)["job"]["job_id"] == first
    assert claim(board)["job"]["job_id"] == first


def test_two_workers_never_get_the_same_job(board, clock):
    a = post(board, clock)
    b = post(board, clock)
    assert claim(board, "tracer2a")["job"]["job_id"] == a
    assert claim(board, "tracer2b")["job"]["job_id"] == b
    assert claim(board, "tracer2c") == {"available": False}


def test_the_higher_priority_station_goes_first_even_when_newer(board, clock):
    post(board, clock, station="package-buddy")
    coffee = post(board, clock, kind="coffee", station="cappuccina")
    assert claim(board)["job"]["job_id"] == coffee


def test_within_a_station_the_oldest_goes_first(board, clock):
    first = post(board, clock)
    post(board, clock)
    assert claim(board)["job"]["job_id"] == first


def test_a_station_not_in_the_priority_list_goes_last(board, clock):
    unlisted = post(board, clock, station="front-desk")
    listed = post(board, clock, station="package-buddy")
    assert claim(board)["job"]["job_id"] == listed
    board.finish_job({"job_id": listed, "state": "done", "worker": "tracer2a"})
    assert claim(board)["job"]["job_id"] == unlisted


def test_a_finished_worker_moves_on_to_the_next_job(board, clock):
    first = post(board, clock)
    second = post(board, clock)
    claim(board)
    board.finish_job({"job_id": first, "state": "done", "worker": "tracer2a"})
    assert claim(board)["job"]["job_id"] == second


def test_a_job_canceled_while_claimed_frees_the_worker(board, clock):
    first = post(board, clock)
    second = post(board, clock)
    claim(board)
    board.cancel_job({"job_id": first, "reason": "changed my mind"})
    assert claim(board)["job"]["job_id"] == second


# -- handoff ---------------------------------------------------------------


def test_the_handoff_is_stored_as_is(board, clock):
    job_id = post(board, clock)
    claim(board)
    board.set_handoff({"job_id": job_id, "handoff": "at_pickup"})
    assert board.get_job({"job_id": job_id})["job"]["handoff"] == "at_pickup"
    board.set_handoff({"job_id": job_id, "handoff": "anything a station likes"})
    assert board.get_job({"job_id": job_id})["job"]["handoff"] == "anything a station likes"


def test_a_handoff_cannot_be_written_before_the_job_is_claimed(board, clock):
    job_id = post(board, clock)
    with pytest.raises(BoardError, match="only while a job is claimed"):
        board.set_handoff({"job_id": job_id, "handoff": "at_pickup"})


@pytest.mark.parametrize("final", ["done", "failed", "canceled"])
def test_a_handoff_cannot_be_written_after_the_job_ends(board, clock, final):
    job_id = post(board, clock)
    claim(board)
    if final == "canceled":
        board.cancel_job({"job_id": job_id})
    else:
        board.finish_job({"job_id": job_id, "state": final, "worker": "tracer2a"})
    with pytest.raises(BoardError, match="only while a job is claimed"):
        board.set_handoff({"job_id": job_id, "handoff": "taken"})


def test_an_empty_handoff_is_refused(board, clock):
    job_id = post(board, clock)
    claim(board)
    with pytest.raises(BoardError, match="handoff"):
        board.set_handoff({"job_id": job_id, "handoff": "  "})


# -- finishing and canceling -----------------------------------------------


@pytest.mark.parametrize("state", ["done", "failed"])
def test_the_claiming_worker_finishes_a_job(board, clock, state):
    job_id = post(board, clock)
    claim(board)
    board.finish_job({"job_id": job_id, "state": state, "worker": "tracer2a", "reason": "why"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == state
    assert job["reason"] == "why"
    assert "finished_at" in job


def test_another_worker_cannot_finish_a_job(board, clock):
    job_id = post(board, clock)
    claim(board, "tracer2a")
    with pytest.raises(BoardError, match="only that worker"):
        board.finish_job({"job_id": job_id, "state": "done", "worker": "tracer2b"})


def test_finishing_needs_the_worker(board, clock):
    job_id = post(board, clock)
    claim(board)
    with pytest.raises(BoardError, match="worker"):
        board.finish_job({"job_id": job_id, "state": "done"})


def test_a_queued_job_cannot_be_finished(board, clock):
    job_id = post(board, clock)
    with pytest.raises(BoardError, match="not claimed"):
        board.finish_job({"job_id": job_id, "state": "done", "worker": "tracer2a"})


@pytest.mark.parametrize("state", ["canceled", "queued", "claimed", ""])
def test_finish_takes_only_done_or_failed(board, clock, state):
    job_id = post(board, clock)
    claim(board)
    with pytest.raises(BoardError, match="state"):
        board.finish_job({"job_id": job_id, "state": state, "worker": "tracer2a"})


def test_a_queued_job_can_be_canceled(board, clock):
    job_id = post(board, clock)
    board.cancel_job({"job_id": job_id, "reason": "wrong desk"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "canceled" and job["reason"] == "wrong desk"
    assert claim(board) == {"available": False}


@pytest.mark.parametrize("final", ["done", "failed", "canceled"])
def test_final_states_stay_final(board, clock, final):
    job_id = post(board, clock)
    claim(board)
    if final == "canceled":
        board.cancel_job({"job_id": job_id})
    else:
        board.finish_job({"job_id": job_id, "state": final, "worker": "tracer2a"})
    with pytest.raises(BoardError, match="already"):
        board.cancel_job({"job_id": job_id})
    with pytest.raises(BoardError, match="not claimed"):
        board.finish_job({"job_id": job_id, "state": "done", "worker": "tracer2a"})
    assert board.get_job({"job_id": job_id})["job"]["state"] == final


# -- listing ---------------------------------------------------------------


def test_list_jobs_is_newest_first_and_filters(board, clock):
    a = post(board, clock, station="package-buddy")
    b = post(board, clock, kind="coffee", station="cappuccina")
    c = post(board, clock, station="package-buddy")
    claim(board)  # takes b, the coffee
    assert [j["job_id"] for j in board.list_jobs({})["jobs"]] == [c, b, a]
    assert [j["job_id"] for j in board.list_jobs({"state": "claimed"})["jobs"]] == [b]
    assert [j["job_id"] for j in board.list_jobs({"station": "package-buddy"})["jobs"]] == [c, a]
    assert [j["job_id"] for j in board.list_jobs({"limit": 1})["jobs"]] == [c]


def test_list_jobs_refuses_an_unknown_state(board):
    with pytest.raises(BoardError, match="state"):
        board.list_jobs({"state": "lost"})


# -- heartbeats ------------------------------------------------------------


def test_a_worker_is_unknown_until_its_first_heartbeat(board):
    assert board.get_worker({"worker": "tracer2a"}) == {
        "worker": "tracer2a",
        "known": False,
        "stale": True,
        "job_id": "",
    }


def test_get_worker_reports_the_last_heartbeat_and_its_age(board, clock):
    board.heartbeat({"worker": "tracer2a", "mode": "package_load", "state": "running", "last_error": None})
    clock.advance(3)
    reply = board.get_worker({"worker": "tracer2a"})
    assert reply["known"] is True
    assert reply["mode"] == "package_load"
    assert reply["state"] == "running"
    assert reply["last_error"] == ""
    assert reply["age_s"] == 3
    assert reply["stale"] is False


def test_heartbeat_fields_of_any_shape_are_kept_as_text(board):
    board.heartbeat({"worker": "tracer2a", "mode": 3, "state": {"odd": True}})
    assert board.get_worker({"worker": "tracer2a"})["mode"] == "3"


def test_a_claimed_job_goes_stale_when_its_worker_goes_quiet(board, clock):
    job_id = post(board, clock)
    board.heartbeat({"worker": "tracer2a", "mode": "package"})
    claim(board)
    assert board.get_job({"job_id": job_id})["job"]["stale"] is False
    clock.advance(61)
    job = board.get_job({"job_id": job_id})["job"]
    assert job["stale"] is True
    assert job["state"] == "claimed", "a stale job is flagged, never requeued"
    workers = board.list_jobs({})["workers"]
    assert workers["tracer2a"]["stale"] is True
    assert workers["tracer2a"]["job_id"] == job_id


def test_a_worker_holding_a_job_is_listed_even_without_a_heartbeat(board, clock):
    post(board, clock)
    claim(board)
    assert board.list_jobs({})["workers"]["tracer2a"]["known"] is False


def test_only_claimed_jobs_carry_a_stale_flag(board, clock):
    job_id = post(board, clock)
    assert "stale" not in board.get_job({"job_id": job_id})["job"]


# -- persistence -----------------------------------------------------------


def test_jobs_survive_a_restart_and_heartbeats_do_not(tmp_path, clock):
    path = str(tmp_path / "data" / "jobs.sqlite")
    first = JobBoard(path, kinds=["package"], clock=clock)
    job_id = first.post_job({"kind": "package", "station": "package-buddy"})["job_id"]
    first.next_job({"worker": "tracer2a"})
    first.set_handoff({"job_id": job_id, "handoff": "at_pickup"})
    first.heartbeat({"worker": "tracer2a", "mode": "package_load"})
    first.close()

    second = JobBoard(path, kinds=["package"], clock=clock)
    job = second.next_job({"worker": "tracer2a"})["job"]
    assert job["job_id"] == job_id, "a routine that restarts mid-job picks up where it was"
    assert job["handoff"] == "at_pickup"
    assert second.get_worker({"worker": "tracer2a"})["known"] is False
    assert second.post_job({"kind": "package", "station": "package-buddy"})["job_id"] == "j-0002"
    second.close()


def test_counts_cover_every_state(board, clock):
    post(board, clock)
    post(board, clock)
    claim(board)
    assert board.counts() == {"queued": 1, "claimed": 1, "done": 0, "failed": 0, "canceled": 0}
