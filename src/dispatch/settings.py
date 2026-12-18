"""The job board's config attributes, read, defaulted and checked."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, List, Mapping

STORE_FILE = "jobs.sqlite"
HEARTBEAT_STALE_SEC_DEFAULT = 60.0
ASSIGNMENT_TIMEOUT_SEC_DEFAULT = 60.0


class ConfigError(ValueError):
    pass


def default_store(env: Mapping[str, str] = os.environ) -> str:
    """viam-server gives each module a data directory that survives module
    upgrades (``VIAM_MODULE_DATA``); outside viam-server, the working directory."""
    return os.path.join(env.get("VIAM_MODULE_DATA") or ".", STORE_FILE)


def _seconds(attributes: Mapping[str, Any], key: str, default: float) -> float:
    value = attributes.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        raise ConfigError("%r must be a positive number" % key)
    return float(value)


def _names(attributes: Mapping[str, Any], key: str, *, required: bool) -> List[str]:
    value = attributes.get(key)
    if value is None:
        if required:
            raise ConfigError("%r is required: a list of names" % key)
        return []
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError("%r must be a list of non-empty strings" % key)
    names = [v.strip() for v in value]
    if len(set(names)) != len(names):
        raise ConfigError("%r lists a name twice" % key)
    if required and not names:
        raise ConfigError("%r must name at least one" % key)
    return names


@dataclass(frozen=True)
class Settings:
    kinds: List[str]
    station_priority: List[str]
    heartbeat_stale_sec: float
    assignment_timeout_sec: float
    store: str

    @classmethod
    def parse(cls, attributes: Mapping[str, Any], env: Mapping[str, str] = os.environ) -> "Settings":
        store = attributes.get("store")
        if store is not None and (not isinstance(store, str) or not store.strip()):
            raise ConfigError("'store' must be a file path")
        return cls(
            kinds=_names(attributes, "kinds", required=True),
            station_priority=_names(attributes, "station_priority", required=False),
            heartbeat_stale_sec=_seconds(attributes, "heartbeat_stale_sec", HEARTBEAT_STALE_SEC_DEFAULT),
            assignment_timeout_sec=_seconds(attributes, "assignment_timeout_sec", ASSIGNMENT_TIMEOUT_SEC_DEFAULT),
            store=store.strip() if store else default_store(env),
        )
