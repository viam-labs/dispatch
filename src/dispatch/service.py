"""The Viam model: a generic service whose DoCommands are the job board's calls.

A request names one call as its key, with the call's fields as the value:

    {"post_job": {"kind": "package", "station": "package-buddy", ...}}

Any request may also carry a ``"comment"``, which is logged with the call.
A refused call raises, so the caller sees an error rather than a reply.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, ClassVar, Dict, Mapping, Optional, Sequence, Tuple

from viam.logging import getLogger
from viam.proto.app.robot import ComponentConfig
from viam.proto.common import ResourceName
from viam.resource.base import ResourceBase
from viam.resource.easy_resource import EasyResource
from viam.resource.types import Model, ModelFamily
from viam.services.generic import Generic
from viam.utils import ValueTypes, struct_to_dict

from .board import BoardError, JobBoard
from .settings import Settings

LOGGER = getLogger(__name__)

# Calls that change something are logged; reads and heartbeats are not.
WRITES = ("post_job", "request_job", "start_job", "refuse_job", "update_data", "finish_job", "cancel_job")
READS = ("get_job", "list_jobs", "heartbeat", "get_worker", "status")
CALLS = WRITES + READS


def build_info() -> Dict[str, str]:
    """The stamp build.sh writes into the bundle; empty in a dev checkout."""
    try:
        return json.loads((Path(__file__).parent / "build_info.json").read_text())
    except (OSError, ValueError):
        return {}


class JobBoardService(Generic, EasyResource):
    MODEL: ClassVar[Model] = Model(ModelFamily("viam", "dispatch"), "job-board")

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.board: Optional[JobBoard] = None
        self.settings: Optional[Settings] = None

    @classmethod
    def new(cls, config: ComponentConfig, dependencies: Mapping[ResourceName, ResourceBase]) -> "JobBoardService":
        instance = cls(config.name)
        instance.reconfigure(config, dependencies)
        return instance

    @classmethod
    def validate_config(cls, config: ComponentConfig) -> Tuple[Sequence[str], Sequence[str]]:
        Settings.parse(struct_to_dict(config.attributes))
        return [], []

    def reconfigure(self, config: ComponentConfig, dependencies: Mapping[ResourceName, ResourceBase]) -> None:
        settings = Settings.parse(struct_to_dict(config.attributes))
        if self.board is not None and self.board.path == settings.store:
            self.board.configure(
                kinds=settings.kinds,
                station_priority=settings.station_priority,
                heartbeat_stale_sec=settings.heartbeat_stale_sec,
                assignment_timeout_sec=settings.assignment_timeout_sec,
            )
        else:
            # Heartbeats live in memory; carry them over to the new store.
            heartbeats = self.board.heartbeats if self.board is not None else {}
            if self.board is not None:
                self.board.close()
            self.board = JobBoard(
                settings.store,
                kinds=settings.kinds,
                station_priority=settings.station_priority,
                heartbeat_stale_sec=settings.heartbeat_stale_sec,
                assignment_timeout_sec=settings.assignment_timeout_sec,
            )
            self.board.heartbeats.update(heartbeats)
            LOGGER.info("job store at %s", settings.store)
        self.settings = settings

    async def do_command(
        self, command: Mapping[str, ValueTypes], *, timeout: Optional[float] = None, **kwargs
    ) -> Mapping[str, ValueTypes]:
        return self.run(command)

    def run(self, command: Mapping[str, Any]) -> Dict[str, Any]:
        if self.board is None:
            raise BoardError("the job board is not configured")
        names = [key for key in command if key in CALLS]
        unknown = [key for key in command if key not in CALLS and key != "comment"]
        if unknown:
            raise BoardError("unknown key %s; calls are %s" % (unknown, list(CALLS)))
        if len(names) != 1:
            raise BoardError("name exactly one call, one of %s" % (list(CALLS),))
        name = names[0]
        request = command[name]
        if request is None:
            request = {}
        if not isinstance(request, Mapping):
            raise BoardError("%r takes an object of fields" % name)
        handlers: Dict[str, Callable[[Mapping[str, Any]], Dict[str, Any]]] = {
            "post_job": self.board.post_job,
            "request_job": self.board.request_job,
            "start_job": self.board.start_job,
            "refuse_job": self.board.refuse_job,
            "get_job": self.board.get_job,
            "update_data": self.board.update_data,
            "finish_job": self.board.finish_job,
            "cancel_job": self.board.cancel_job,
            "list_jobs": self.board.list_jobs,
            "heartbeat": self.board.heartbeat,
            "get_worker": self.board.get_worker,
            "status": self.status,
        }
        try:
            reply = handlers[name](request)
        except BoardError as err:
            if name in WRITES:
                LOGGER.warning("%s refused: %s (request %s)", name, err, dict(request))
            raise
        if name in WRITES and not (name == "request_job" and not reply.get("available")):
            comment = command.get("comment")
            LOGGER.info("%s %s -> %s%s", name, dict(request), _summary(reply), " (%s)" % comment if comment else "")
        return reply

    async def get_status(self, *, timeout: Optional[float] = None, **kwargs) -> Mapping[str, ValueTypes]:
        """The resource's GetStatus: the same reply as the ``status`` call."""
        return self.status({})

    def status(self, request: Mapping[str, Any]) -> Dict[str, Any]:
        if self.board is None or self.settings is None:
            raise BoardError("the job board is not configured")
        return {
            "build": build_info(),
            "store": self.settings.store,
            "kinds": list(self.settings.kinds),
            "station_priority": list(self.settings.station_priority),
            "heartbeat_stale_sec": self.settings.heartbeat_stale_sec,
            "assignment_timeout_sec": self.settings.assignment_timeout_sec,
            "jobs": self.board.counts(),
            "workers": self.board.workers(),
        }

    async def close(self) -> None:
        if self.board is not None:
            self.board.close()
            self.board = None


def _summary(reply: Mapping[str, Any]) -> Any:
    job = reply.get("job")
    if isinstance(job, Mapping):
        return {"job_id": job.get("job_id"), "kind": job.get("kind"), "state": job.get("state")}
    return dict(reply)
