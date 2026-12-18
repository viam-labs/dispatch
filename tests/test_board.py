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
    b = JobBoard(":memory:", kinds=["coffee", "package"], source_priority=["cappuccina", "package-buddy"], clock=clock)
    yield b
    b.close()


DATA = {"pickup": "package-pickup", "dropoff": "cecily.munn", "for": "Cecily"}


def post(board, clock, kind="package", source="package-buddy", data=None):
    clock.advance(1)
    request = {"kind": kind, "actor": source, "data": DATA if data is None else data}
    return board.post_job(request)["job_id"]


def request(board, actor="tracer2a", kinds=("coffee", "package")):
    return board.request_job({"actor": actor, "kinds": list(kinds)})


# -- posting ---------------------------------------------------------------


def test_a_posted_job_is_queued_with_what_the_source_sent(board, clock):
    job_id = post(board, clock, data={**DATA, "order_id": "c-881"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job_id == "package-1"
    assert job["state"] == "queued"
    assert job["kind"] == "package"
    assert job["source_actor"] == "package-buddy"
    assert job["data"] == {**DATA, "order_id": "c-881"}
    assert job["assigned_actor"] == ""
    assert set(job) == {
        "job_id",
        "kind",
        "source_actor",
        "data",
        "state",
        "assigned_actor",
        "latest_status",
        "created_at",
        "updated_at",
        "refusals",
        "reassignments",
        "source_stale",
    }


def test_post_refuses_fields_outside_data(board):
    with pytest.raises(BoardError, match="put \\['dropoff'\\] in 'data'"):
        board.post_job({"kind": "package", "actor": "package-buddy", "dropoff": "cecily.munn"})


def test_a_kind_not_in_config_is_refused(board, clock):
    with pytest.raises(BoardError, match="configured kinds"):
        post(board, clock, kind="laundry")


@pytest.mark.parametrize("missing", ["kind", "actor"])
def test_kind_and_actor_are_required(board, missing):
    request = {"kind": "package", "actor": "package-buddy"}
    del request[missing]
    with pytest.raises(BoardError, match=missing):
        board.post_job(request)


def test_data_must_be_an_object(board, clock):
    with pytest.raises(BoardError, match="data"):
        post(board, clock, data=["not", "an", "object"])


@pytest.mark.parametrize("bad", ["", "x", "package", "package-", "package-0", "package-abc", "-3", "12", 12.0, None])
def test_a_malformed_job_id_is_refused(board, bad):
    with pytest.raises(BoardError, match="job_id"):
        board.get_job({"job_id": bad})


def test_job_ids_are_the_kind_and_a_number():
    assert parse_job_id("package-12") == ("package", 12)
    assert parse_job_id(" hot-water-3 ") == ("hot-water", 3)


def test_each_kind_numbers_its_own_jobs(board, clock):
    ids = [post(board, clock, kind=kind) for kind in ("package", "coffee", "package", "coffee", "coffee")]
    assert ids == ["package-1", "coffee-1", "package-2", "coffee-2", "coffee-3"]
    assert board.get_job({"job_id": "coffee-2"})["job"]["kind"] == "coffee"


def test_a_kind_with_a_hyphen_keeps_its_own_numbers(clock):
    board = JobBoard(":memory:", kinds=["hot-water", "hot"], clock=clock)
    assert post(board, clock, kind="hot-water") == "hot-water-1"
    assert post(board, clock, kind="hot") == "hot-1"
    assert board.get_job({"job_id": "hot-water-1"})["job"]["kind"] == "hot-water"
    board.close()


def test_an_unknown_job_is_an_error(board):
    with pytest.raises(BoardError, match="no job package-99"):
        board.get_job({"job_id": "package-99"})


# -- assigning ------------------------------------------------------------


def test_nothing_queued_means_nothing_available(board):
    assert request(board) == {"available": False}


def test_request_job_assigns_it_to_the_actor(board, clock):
    job_id = post(board, clock)
    reply = request(board)
    assert reply["available"] is True
    assert reply["job"]["job_id"] == job_id
    assert reply["job"]["state"] == "assigned"
    assert reply["job"]["assigned_actor"] == "tracer2a"


def test_an_actor_that_holds_a_job_gets_the_same_job_again(board, clock):
    first = post(board, clock)
    post(board, clock)
    assert request(board)["job"]["job_id"] == first
    assert request(board)["job"]["job_id"] == first


def test_two_actors_never_get_the_same_job(board, clock):
    a = post(board, clock)
    b = post(board, clock)
    assert request(board, "tracer2a")["job"]["job_id"] == a
    assert request(board, "tracer2b")["job"]["job_id"] == b
    assert request(board, "tracer2c") == {"available": False}


def test_the_higher_priority_source_goes_first_even_when_newer(board, clock):
    post(board, clock, source="package-buddy")
    coffee = post(board, clock, kind="coffee", source="cappuccina")
    assert request(board)["job"]["job_id"] == coffee


def test_within_a_source_the_oldest_goes_first(board, clock):
    first = post(board, clock)
    post(board, clock)
    assert request(board)["job"]["job_id"] == first


def test_a_source_not_in_the_priority_list_goes_last(board, clock):
    unlisted = post(board, clock, source="front-desk")
    listed = post(board, clock, source="package-buddy")
    assert request(board)["job"]["job_id"] == listed
    board.finish_job({"job_id": listed, "state": "done", "actor": "tracer2a"})
    assert request(board)["job"]["job_id"] == unlisted


def test_a_finished_actor_moves_on_to_the_next_job(board, clock):
    first = post(board, clock)
    second = post(board, clock)
    request(board)
    board.finish_job({"job_id": first, "state": "done", "actor": "tracer2a"})
    assert request(board)["job"]["job_id"] == second


def test_a_job_canceled_while_assigned_frees_the_actor(board, clock):
    first = post(board, clock)
    second = post(board, clock)
    request(board)
    board.cancel_job({"job_id": first, "latest_status": "changed my mind"})
    assert request(board)["job"]["job_id"] == second


# -- kinds -----------------------------------------------------------------


def test_request_job_offers_only_the_kinds_asked_for(board, clock):
    package = post(board, clock, kind="package", source="package-buddy")
    coffee = post(board, clock, kind="coffee", source="cappuccina")
    assert board.request_job({"actor": "tracer2a", "kinds": ["package"]})["job"]["job_id"] == package
    assert board.request_job({"actor": "g2-1", "kinds": ["coffee"]})["job"]["job_id"] == coffee
    assert board.request_job({"actor": "g2-2", "kinds": ["package", "coffee"]}) == {"available": False}


@pytest.mark.parametrize("kinds", [None, [], "package", ["package", 3]])
def test_request_job_needs_a_list_of_kinds(board, kinds):
    with pytest.raises(BoardError, match="kinds"):
        board.request_job({"actor": "tracer2a", "kinds": kinds})


def test_request_job_refuses_kinds_not_in_config(board):
    with pytest.raises(BoardError, match="laundry"):
        board.request_job({"actor": "tracer2a", "kinds": ["package", "laundry"]})


def test_a_held_job_comes_back_whatever_kinds_are_asked_for(board, clock):
    coffee = post(board, clock, kind="coffee", source="cappuccina")
    request(board)
    assert board.request_job({"actor": "tracer2a", "kinds": ["package"]})["job"]["job_id"] == coffee


# -- refusing --------------------------------------------------------------


def test_a_refused_job_goes_back_to_the_queue_for_other_actors(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    clock.advance(1)
    assert board.refuse_job({"job_id": job_id, "actor": "tracer2a", "reason": "dropoff unreachable"}) == {"ok": True}
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "queued"
    assert job["assigned_actor"] == "" and "assigned_at" not in job
    assert job["refusals"] == [{"actor": "tracer2a", "reason": "dropoff unreachable", "at": clock()}]
    assert job["latest_status"] == "", "a refusal's reason stays with the refusal"
    assert request(board, "tracer2b")["job"]["job_id"] == job_id


def test_an_actor_is_never_offered_a_job_it_refused(board, clock):
    refused = post(board, clock)
    other = post(board, clock)
    request(board)
    board.refuse_job({"job_id": refused, "actor": "tracer2a"})
    assert request(board)["job"]["job_id"] == other
    board.finish_job({"job_id": other, "state": "done", "actor": "tracer2a"})
    assert request(board) == {"available": False}


def test_a_job_refused_by_everyone_stays_queued_and_shows_who_refused(board, clock):
    job_id = post(board, clock)
    for actor in ("tracer2a", "tracer2b"):
        request(board, actor)
        board.refuse_job({"job_id": job_id, "actor": actor})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "queued"
    assert [r["actor"] for r in job["refusals"]] == ["tracer2a", "tracer2b"]
    board.cancel_job({"job_id": job_id, "latest_status": "no robot can do it"})
    assert board.get_job({"job_id": job_id})["job"]["state"] == "canceled"


def test_only_the_assigned_actor_can_refuse(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    with pytest.raises(BoardError, match="only that actor"):
        board.refuse_job({"job_id": job_id, "actor": "tracer2b"})


def test_a_queued_job_cannot_be_refused(board, clock):
    job_id = post(board, clock)
    with pytest.raises(BoardError, match="not assigned"):
        board.refuse_job({"job_id": job_id, "actor": "tracer2a"})


def test_starting_a_job_moves_it_to_in_progress(board, clock):
    job_id = post(board, clock)
    request(board)
    assert "started_at" not in board.get_job({"job_id": job_id})["job"]
    clock.advance(5)
    assert board.start_job({"job_id": job_id, "actor": "tracer2a"}) == {"ok": True}
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "in_progress" and job["assigned_actor"] == "tracer2a"
    assert job["stale"] is True, "no heartbeat yet, and a job in progress is held too"
    assert job["started_at"] == job["updated_at"] == clock()


def test_a_job_in_progress_cannot_be_refused(board, clock):
    job_id = post(board, clock)
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    with pytest.raises(BoardError, match="in progress"):
        board.refuse_job({"job_id": job_id, "actor": "tracer2a"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "in_progress" and job["refusals"] == []


def test_patching_data_does_not_start_a_job(board, clock):
    job_id = post(board, clock)
    request(board)
    board.update_data({"job_id": job_id, "data": {"handoff": "ready"}})
    assert board.get_job({"job_id": job_id})["job"]["state"] == "assigned"
    board.refuse_job({"job_id": job_id, "actor": "tracer2a"})
    assert board.get_job({"job_id": job_id})["job"]["state"] == "queued"


def test_starting_again_changes_nothing(board, clock):
    job_id = post(board, clock)
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    before = board.get_job({"job_id": job_id})["job"]
    clock.advance(30)
    assert board.start_job({"job_id": job_id, "actor": "tracer2a"}) == {"ok": True}
    assert board.get_job({"job_id": job_id})["job"] == before


def test_only_the_assigned_actor_can_start(board, clock):
    job_id = post(board, clock)
    with pytest.raises(BoardError, match="not assigned"):
        board.start_job({"job_id": job_id, "actor": "tracer2a"})
    request(board, "tracer2a")
    with pytest.raises(BoardError, match="only that actor can start"):
        board.start_job({"job_id": job_id, "actor": "tracer2b"})
    assert board.get_job({"job_id": job_id})["job"]["state"] == "assigned"


def test_an_actor_gets_its_job_in_progress_again(board, clock):
    job_id = post(board, clock)
    post(board, clock)
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    again = request(board)["job"]
    assert again["job_id"] == job_id and again["state"] == "in_progress"
    assert board.get_actor({"actor": "tracer2a"})["job_id"] == job_id
    assert "tracer2a" in board.actors()


def test_a_job_in_progress_takes_data_and_can_be_canceled(board, clock):
    job_id = post(board, clock)
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    board.update_data({"job_id": job_id, "data": {"handoff": "at_pickup"}})
    board.cancel_job({"job_id": job_id})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "canceled" and job["data"]["handoff"] == "at_pickup"
    assert request(board) == {"available": False}


def test_a_job_can_finish_without_being_started(board, clock):
    job_id = post(board, clock)
    request(board)
    board.finish_job({"job_id": job_id, "state": "failed", "actor": "tracer2a", "latest_status": "arm fault"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "failed" and "started_at" not in job


def test_a_finished_job_keeps_when_it_started(board, clock):
    job_id = post(board, clock)
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    started_at = clock()
    clock.advance(60)
    board.finish_job({"job_id": job_id, "state": "done", "actor": "tracer2a"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "done" and job["started_at"] == started_at


def test_a_reassigned_job_starts_fresh(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    board.refuse_job({"job_id": job_id, "actor": "tracer2a"})
    job = request(board, "tracer2b")["job"]
    assert job["state"] == "assigned" and "started_at" not in job


# -- assignments that time out ------------------------------------------------


def test_an_assignment_nobody_answers_stays_assigned_and_goes_stale(board, clock):
    job_id = post(board, clock)
    request(board)
    assigned_at = clock()
    clock.advance(60)
    assert board.get_job({"job_id": job_id})["job"]["stale"] is False
    clock.advance(30)
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "assigned" and job["assigned_actor"] == "tracer2a"
    assert job["stale"] is True
    assert job["assigned_at"] == job["updated_at"] == assigned_at
    assert board.get_actor({"actor": "tracer2a"})["job_id"] == job_id


def test_heartbeats_do_not_count_for_an_assigned_job(board, clock):
    job_id = post(board, clock)
    request(board)
    assert board.get_actor({"actor": "tracer2a"})["known"] is False
    clock.advance(59)
    assert board.get_job({"job_id": job_id})["job"]["stale"] is False, "no heartbeat, but still in time"
    for _ in range(3):
        clock.advance(10)
        board.heartbeat({"actor": "tracer2a"})
    assert board.get_job({"job_id": job_id})["job"]["stale"] is True, "heartbeats arrive, but no answer"
    assert board.get_actor({"actor": "tracer2a"})["stale"] is False


def test_once_in_progress_only_the_heartbeat_counts(board, clock):
    job_id = post(board, clock)
    request(board)
    clock.advance(600)
    board.heartbeat({"actor": "tracer2a"})
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    assert board.get_job({"job_id": job_id})["job"]["stale"] is False, "the late answer no longer matters"
    clock.advance(61)
    assert board.get_job({"job_id": job_id})["job"]["stale"] is True


def test_an_overdue_assignment_goes_to_the_next_actor_that_asks(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    clock.advance(30)
    assert request(board, "tracer2b") == {"available": False}
    clock.advance(31)
    job = request(board, "tracer2b")["job"]
    assert job["job_id"] == job_id and job["state"] == "assigned" and job["assigned_actor"] == "tracer2b"
    assert job["assigned_at"] == job["updated_at"] == clock()
    assert job["stale"] is False and job["reassignments"] == 1
    assert job["refusals"] == [], "the first actor made no decision, so it did not refuse"
    assert board.get_actor({"actor": "tracer2a"})["job_id"] == ""


@pytest.mark.parametrize("call", ["start_job", "refuse_job", "finish_job"])
def test_a_late_answer_is_accepted_until_the_job_is_reassigned(board, clock, call):
    job_id = post(board, clock)
    request(board, "tracer2a")
    clock.advance(600)
    answer = {"job_id": job_id, "actor": "tracer2a", "state": "done"}
    assert getattr(board, call)(answer) == {"ok": True}
    expected = {"start_job": "in_progress", "refuse_job": "queued", "finish_job": "done"}[call]
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == expected and job["reassignments"] == 0


@pytest.mark.parametrize("call", ["start_job", "refuse_job", "finish_job"])
def test_a_late_answer_is_refused_once_the_job_is_reassigned(board, clock, call):
    job_id = post(board, clock)
    request(board, "tracer2a")
    clock.advance(61)
    request(board, "tracer2b")
    with pytest.raises(BoardError, match="assigned to 'tracer2b'"):
        getattr(board, call)({"job_id": job_id, "actor": "tracer2a", "state": "done"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "assigned" and job["assigned_actor"] == "tracer2b" and job["refusals"] == []


def test_a_late_start_keeps_the_job_from_being_reassigned(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    clock.advance(61)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    clock.advance(3600)
    assert request(board, "tracer2b") == {"available": False}


def test_an_actor_keeps_its_overdue_job_when_it_asks_again(board, clock):
    job_id = post(board, clock)
    post(board, clock)
    request(board)
    assigned_at = clock()
    clock.advance(61)
    job = request(board)["job"]
    assert job["job_id"] == job_id and job["stale"] is True
    assert job["assigned_at"] == assigned_at and job["reassignments"] == 0


def test_an_actor_that_lost_a_job_can_be_assigned_it_again(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    clock.advance(61)
    request(board, "tracer2b")
    clock.advance(61)
    job = request(board, "tracer2a")["job"]
    assert job["job_id"] == job_id and job["assigned_actor"] == "tracer2a" and job["reassignments"] == 2


def test_an_overdue_assignment_is_not_offered_to_an_actor_that_refused_it(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    board.refuse_job({"job_id": job_id, "actor": "tracer2a"})
    request(board, "tracer2b")
    clock.advance(61)
    assert request(board, "tracer2a") == {"available": False}


def test_an_overdue_assignment_is_offered_in_the_same_order_as_queued_jobs(board, clock):
    package = post(board, clock, source="package-buddy")
    request(board, "tracer2a")
    clock.advance(61)
    coffee = post(board, clock, kind="coffee", source="cappuccina")
    assert request(board, "tracer2b")["job"]["job_id"] == coffee
    assert request(board, "tracer2c")["job"]["job_id"] == package
    assert request(board, "tracer2c", kinds=["coffee"])["job"]["job_id"] == package, "it holds the package job"


def test_an_overdue_assignment_of_another_kind_is_not_offered(board, clock):
    post(board, clock, kind="package")
    request(board, "tracer2a")
    clock.advance(61)
    assert request(board, "tracer2b", kinds=["coffee"]) == {"available": False}


def test_the_assignment_timeout_is_a_setting(clock):
    board = JobBoard(":memory:", kinds=["package"], assignment_timeout_sec=5, clock=clock)
    job_id = post(board, clock)
    board.request_job({"actor": "tracer2a", "kinds": ["package"]})
    clock.advance(6)
    assert board.get_job({"job_id": job_id})["job"]["stale"] is True
    board.configure(kinds=["package"], source_priority=[], heartbeat_stale_sec=60, assignment_timeout_sec=600)
    assert board.get_job({"job_id": job_id})["job"]["stale"] is False
    board.close()


# -- data ----------------------------------------------------------------


def test_update_data_patches_the_data(board, clock):
    job_id = post(board, clock)
    request(board)
    reply = board.update_data({"job_id": job_id, "data": {"handoff": "at_pickup"}})
    assert reply == {"ok": True, "data": {**DATA, "handoff": "at_pickup"}}
    board.update_data({"job_id": job_id, "data": {"handoff": "anything a source likes"}})
    assert board.get_job({"job_id": job_id})["job"]["data"]["handoff"] == "anything a source likes"


def test_update_data_is_a_json_merge_patch(board, clock):
    job_id = post(board, clock, data={"keep": 1, "drop": 2, "nested": {"a": 1, "b": 2}})
    data = board.update_data({"job_id": job_id, "data": {"drop": None, "nested": {"b": None, "c": 3}, "new": [1, 2]}})[
        "data"
    ]
    assert data == {"keep": 1, "nested": {"a": 1, "c": 3}, "new": [1, 2]}


def test_post_drops_null_keys(board, clock):
    job_id = post(board, clock, data={"a": 1, "b": None})
    assert board.get_job({"job_id": job_id})["job"]["data"] == {"a": 1}


def test_data_can_change_while_queued(board, clock):
    job_id = post(board, clock)
    board.update_data({"job_id": job_id, "data": {"dropoff": "front-desk"}})
    assert request(board)["job"]["data"]["dropoff"] == "front-desk"


@pytest.mark.parametrize("final", ["done", "failed", "canceled"])
def test_data_cannot_change_after_the_job_ends(board, clock, final):
    job_id = post(board, clock)
    request(board)
    if final == "canceled":
        board.cancel_job({"job_id": job_id})
    else:
        board.finish_job({"job_id": job_id, "state": final, "actor": "tracer2a"})
    with pytest.raises(BoardError, match="can no longer change"):
        board.update_data({"job_id": job_id, "data": {"handoff": "taken"}})


@pytest.mark.parametrize("patch", [None, "taken", ["taken"]])
def test_update_data_needs_an_object(board, clock, patch):
    job_id = post(board, clock)
    with pytest.raises(BoardError, match="data"):
        board.update_data({"job_id": job_id, "data": patch})


def test_every_change_moves_updated_at(board, clock):
    job_id = post(board, clock)
    times = [board.get_job({"job_id": job_id})["job"]["updated_at"]]
    for change in (
        lambda: request(board),
        lambda: board.update_data({"job_id": job_id, "data": {"handoff": "at_pickup"}}),
        lambda: board.finish_job({"job_id": job_id, "state": "done", "actor": "tracer2a"}),
    ):
        clock.advance(1)
        change()
        times.append(board.get_job({"job_id": job_id})["job"]["updated_at"])
    assert times == sorted(set(times))


# -- the status line --------------------------------------------------------


def status_of(board, job_id):
    return board.get_job({"job_id": job_id})["job"]["latest_status"]


def test_latest_status_follows_the_job_until_it_is_final(board, clock):
    clock.advance(1)
    job_id = board.post_job({"kind": "package", "actor": "package-buddy", "latest_status": "on the intake shelf"})[
        "job_id"
    ]
    assert status_of(board, job_id) == "on the intake shelf"
    request(board)
    assert status_of(board, job_id) == "on the intake shelf", "an assignment says nothing"
    board.start_job({"job_id": job_id, "actor": "tracer2a", "latest_status": "driving to pickup"})
    assert status_of(board, job_id) == "driving to pickup"
    board.update_data({"job_id": job_id, "data": {"handoff": "at_pickup"}, "latest_status": "waiting to be loaded"})
    assert status_of(board, job_id) == "waiting to be loaded"
    clock.advance(5)
    assert board.update_data({"job_id": job_id, "latest_status": "driving to dropoff"})["data"] == {
        "handoff": "at_pickup"
    }
    job = board.get_job({"job_id": job_id})["job"]
    assert job["latest_status"] == "driving to dropoff" and job["updated_at"] == clock()
    board.finish_job({"job_id": job_id, "actor": "tracer2a", "state": "done", "latest_status": "delivered"})
    assert status_of(board, job_id) == "delivered"
    with pytest.raises(BoardError, match="can no longer change"):
        board.update_data({"job_id": job_id, "latest_status": "one more thing"})
    assert status_of(board, job_id) == "delivered"


def test_a_call_without_latest_status_leaves_it_alone(board, clock):
    job_id = post(board, clock)
    board.update_data({"job_id": job_id, "latest_status": "label read"})
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    board.update_data({"job_id": job_id, "data": {"handoff": "at_pickup"}})
    board.finish_job({"job_id": job_id, "actor": "tracer2a", "state": "done"})
    assert status_of(board, job_id) == "label read"


def test_an_empty_latest_status_clears_it(board, clock):
    job_id = post(board, clock)
    board.update_data({"job_id": job_id, "latest_status": "label read"})
    board.update_data({"job_id": job_id, "latest_status": ""})
    assert status_of(board, job_id) == ""


def test_starting_again_can_carry_a_new_status(board, clock):
    job_id = post(board, clock)
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a", "latest_status": "driving to pickup"})
    started_at = clock()
    clock.advance(20)
    board.start_job({"job_id": job_id, "actor": "tracer2a", "latest_status": "resumed after a restart"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["latest_status"] == "resumed after a restart" and job["started_at"] == started_at


def test_update_data_needs_data_or_a_status(board, clock):
    job_id = post(board, clock)
    with pytest.raises(BoardError, match="'data' or 'latest_status' is required"):
        board.update_data({"job_id": job_id})


# -- finishing and canceling -----------------------------------------------


@pytest.mark.parametrize("state", ["done", "failed"])
def test_the_assigned_actor_finishes_a_job(board, clock, state):
    job_id = post(board, clock)
    request(board)
    board.finish_job({"job_id": job_id, "state": state, "actor": "tracer2a", "latest_status": "why"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == state
    assert job["latest_status"] == "why"
    assert "finished_at" in job


def test_another_actor_cannot_finish_a_job(board, clock):
    job_id = post(board, clock)
    request(board, "tracer2a")
    with pytest.raises(BoardError, match="only that actor"):
        board.finish_job({"job_id": job_id, "state": "done", "actor": "tracer2b"})


def test_finishing_needs_the_actor(board, clock):
    job_id = post(board, clock)
    request(board)
    with pytest.raises(BoardError, match="actor"):
        board.finish_job({"job_id": job_id, "state": "done"})


def test_a_queued_job_cannot_be_finished(board, clock):
    job_id = post(board, clock)
    with pytest.raises(BoardError, match="not assigned"):
        board.finish_job({"job_id": job_id, "state": "done", "actor": "tracer2a"})


@pytest.mark.parametrize("state", ["canceled", "queued", "assigned", ""])
def test_finish_takes_only_done_or_failed(board, clock, state):
    job_id = post(board, clock)
    request(board)
    with pytest.raises(BoardError, match="state"):
        board.finish_job({"job_id": job_id, "state": state, "actor": "tracer2a"})


def test_a_queued_job_can_be_canceled(board, clock):
    job_id = post(board, clock)
    board.cancel_job({"job_id": job_id, "latest_status": "wrong desk"})
    job = board.get_job({"job_id": job_id})["job"]
    assert job["state"] == "canceled" and job["latest_status"] == "wrong desk"
    assert request(board) == {"available": False}


@pytest.mark.parametrize("final", ["done", "failed", "canceled"])
def test_final_states_stay_final(board, clock, final):
    job_id = post(board, clock)
    request(board)
    if final == "canceled":
        board.cancel_job({"job_id": job_id})
    else:
        board.finish_job({"job_id": job_id, "state": final, "actor": "tracer2a"})
    with pytest.raises(BoardError, match="already"):
        board.cancel_job({"job_id": job_id})
    with pytest.raises(BoardError, match="not assigned"):
        board.finish_job({"job_id": job_id, "state": "done", "actor": "tracer2a"})
    assert board.get_job({"job_id": job_id})["job"]["state"] == final


# -- listing ---------------------------------------------------------------


def test_list_jobs_is_newest_first_and_filters(board, clock):
    a = post(board, clock, source="package-buddy")
    b = post(board, clock, kind="coffee", source="cappuccina")
    c = post(board, clock, source="package-buddy")
    request(board)  # takes b, the coffee
    assert [j["job_id"] for j in board.list_jobs({})["jobs"]] == [c, b, a]
    assert [j["job_id"] for j in board.list_jobs({"state": "assigned"})["jobs"]] == [b]
    assert [j["job_id"] for j in board.list_jobs({"source_actor": "package-buddy"})["jobs"]] == [c, a]
    assert [j["job_id"] for j in board.list_jobs({"limit": 1})["jobs"]] == [c]


def test_list_jobs_refuses_an_unknown_state(board):
    with pytest.raises(BoardError, match="state"):
        board.list_jobs({"state": "lost"})


# -- heartbeats ------------------------------------------------------------


def test_an_actor_is_unknown_until_its_first_heartbeat(board):
    assert board.get_actor({"actor": "tracer2a"}) == {
        "actor": "tracer2a",
        "known": False,
        "stale": True,
        "job_id": "",
    }


def test_get_actor_reports_the_last_heartbeat_and_its_age(board, clock):
    board.heartbeat({"actor": "tracer2a", "mode": "package_load", "state": "running", "last_error": None})
    clock.advance(3)
    reply = board.get_actor({"actor": "tracer2a"})
    assert reply["known"] is True
    assert reply["mode"] == "package_load"
    assert reply["state"] == "running"
    assert reply["last_error"] == ""
    assert reply["age_s"] == 3
    assert reply["stale"] is False


def test_heartbeat_fields_of_any_shape_are_kept_as_text(board):
    board.heartbeat({"actor": "tracer2a", "mode": 3, "state": {"odd": True}})
    assert board.get_actor({"actor": "tracer2a"})["mode"] == "3"


def test_a_held_job_goes_stale_when_its_actor_goes_quiet(board, clock):
    job_id = post(board, clock)
    board.heartbeat({"actor": "tracer2a", "mode": "package"})
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    assert board.get_job({"job_id": job_id})["job"]["stale"] is False
    clock.advance(3600)
    job = board.get_job({"job_id": job_id})["job"]
    assert job["stale"] is True
    assert job["state"] == "in_progress", "a stale job in progress is flagged, never requeued"
    actors = board.list_jobs({})["actors"]
    assert actors["tracer2a"]["stale"] is True
    assert actors["tracer2a"]["job_id"] == job_id


def test_an_actor_holding_a_job_is_listed_even_without_a_heartbeat(board, clock):
    post(board, clock)
    request(board)
    assert board.list_jobs({})["actors"]["tracer2a"]["known"] is False


def test_only_held_jobs_carry_a_stale_flag(board, clock):
    job_id = post(board, clock)
    assert "stale" not in board.get_job({"job_id": job_id})["job"]


@pytest.mark.parametrize("end", ["done", "failed", "canceled"])
def test_a_final_job_is_never_stale(board, clock, end):
    job_id = post(board, clock)
    request(board)
    board.start_job({"job_id": job_id, "actor": "tracer2a"})
    clock.advance(3600)
    assert board.get_job({"job_id": job_id})["job"]["stale"] is True
    if end == "canceled":
        board.cancel_job({"job_id": job_id})
    else:
        board.finish_job({"job_id": job_id, "actor": "tracer2a", "state": end})
    clock.advance(3600)
    assert "stale" not in board.get_job({"job_id": job_id})["job"]


# -- one pool of actors --------------------------------------------------------


def test_any_actor_can_send_heartbeats(board, clock):
    board.heartbeat({"actor": "package-buddy", "mode": "run", "state": "running"})
    actor = board.get_actor({"actor": "package-buddy"})
    assert actor["known"] is True and actor["stale"] is False and actor["mode"] == "run"
    assert actor["job_id"] == ""


def test_an_actor_can_be_the_source_of_one_job_and_assigned_another(board, clock):
    help_job = post(board, clock, kind="package", source="tracer2a")
    request(board, "tracer2b")
    delivery = post(board, clock, kind="package", source="package-buddy")
    assert request(board, "tracer2a")["job"]["job_id"] == delivery
    jobs = {j["job_id"]: j for j in board.list_jobs({})["jobs"]}
    assert (jobs[help_job]["source_actor"], jobs[help_job]["assigned_actor"]) == ("tracer2a", "tracer2b")
    assert (jobs[delivery]["source_actor"], jobs[delivery]["assigned_actor"]) == ("package-buddy", "tracer2a")
    assert [j["job_id"] for j in board.list_jobs({"source_actor": "tracer2a"})["jobs"]] == [help_job]


def test_an_actor_can_be_assigned_a_job_it_posted(board, clock):
    job_id = post(board, clock, source="tracer2a")
    job = request(board, "tracer2a")["job"]
    assert job["job_id"] == job_id and job["source_actor"] == job["assigned_actor"] == "tracer2a"


def test_the_source_of_an_open_job_is_listed_even_without_a_heartbeat(board, clock):
    job_id = post(board, clock, source="front-desk")
    actors = board.list_jobs({})["actors"]
    assert actors["front-desk"]["known"] is False and actors["front-desk"]["job_id"] == ""
    board.cancel_job({"job_id": job_id})
    assert "front-desk" not in board.actors()


def test_a_job_is_flagged_when_its_source_goes_quiet(board, clock):
    board.heartbeat({"actor": "package-buddy"})
    job_id = post(board, clock)
    assert board.get_job({"job_id": job_id})["job"]["source_stale"] is False
    clock.advance(61)
    job = board.get_job({"job_id": job_id})["job"]
    assert job["source_stale"] is True and job["state"] == "queued"
    assert "stale" not in job, "stale is about the assigned actor"
    assert request(board)["job"]["job_id"] == job_id, "the board still hands the job out"
    board.heartbeat({"actor": "package-buddy"})
    assert board.get_job({"job_id": job_id})["job"]["source_stale"] is False


def test_a_source_that_never_sent_a_heartbeat_is_not_flagged(board, clock):
    job_id = post(board, clock, source="front-desk")
    clock.advance(3600)
    assert board.get_job({"job_id": job_id})["job"]["source_stale"] is False


def test_a_final_job_carries_no_source_flag(board, clock):
    board.heartbeat({"actor": "package-buddy"})
    job_id = post(board, clock)
    board.cancel_job({"job_id": job_id})
    clock.advance(3600)
    assert "source_stale" not in board.get_job({"job_id": job_id})["job"]


# -- persistence -----------------------------------------------------------


def test_jobs_survive_a_restart_and_heartbeats_do_not(tmp_path, clock):
    path = str(tmp_path / "data" / "jobs.sqlite")
    first = JobBoard(path, kinds=["package"], clock=clock)
    job_id = first.post_job({"kind": "package", "actor": "package-buddy"})["job_id"]
    first.request_job({"actor": "tracer2a", "kinds": ["package"]})
    first.update_data({"job_id": job_id, "data": {"handoff": "at_pickup"}})
    first.heartbeat({"actor": "tracer2a", "mode": "package_load"})
    first.close()

    second = JobBoard(path, kinds=["package"], clock=clock)
    job = second.request_job({"actor": "tracer2a", "kinds": ["package"]})["job"]
    assert job["job_id"] == job_id, "a routine that restarts mid-job picks up where it was"
    assert job["data"] == {"handoff": "at_pickup"}
    assert second.get_actor({"actor": "tracer2a"})["known"] is False
    assert second.post_job({"kind": "package", "actor": "package-buddy"})["job_id"] == "package-2"
    second.close()


def test_counts_cover_every_state(board, clock):
    post(board, clock)
    post(board, clock)
    request(board)
    assert board.counts() == {"queued": 1, "assigned": 1, "in_progress": 0, "done": 0, "failed": 0, "canceled": 0}
