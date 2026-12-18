import pytest

from dispatch.settings import ConfigError, Settings


def test_only_kinds_is_required():
    settings = Settings.parse({"kinds": ["package"]}, env={"VIAM_MODULE_DATA": "/data/dispatch"})
    assert settings.kinds == ["package"]
    assert settings.station_priority == []
    assert settings.heartbeat_stale_sec == 60
    assert settings.assignment_timeout_sec == 60
    assert settings.store == "/data/dispatch/jobs.sqlite"


def test_the_store_falls_back_to_the_working_directory_outside_viam_server():
    assert Settings.parse({"kinds": ["package"]}, env={}).store == "./jobs.sqlite"


def test_every_attribute():
    settings = Settings.parse(
        {
            "kinds": ["coffee", "package"],
            "station_priority": ["cappuccina", "package-buddy"],
            "heartbeat_stale_sec": 30,
            "assignment_timeout_sec": 20,
            "store": "/var/lib/dispatch/jobs.sqlite",
        }
    )
    assert settings.kinds == ["coffee", "package"]
    assert settings.station_priority == ["cappuccina", "package-buddy"]
    assert settings.heartbeat_stale_sec == 30
    assert settings.assignment_timeout_sec == 20
    assert settings.store == "/var/lib/dispatch/jobs.sqlite"


@pytest.mark.parametrize(
    "attributes",
    [
        {},
        {"kinds": []},
        {"kinds": "package"},
        {"kinds": ["package", ""]},
        {"kinds": ["package", "package"]},
        {"kinds": ["package"], "station_priority": "cappuccina"},
        {"kinds": ["package"], "heartbeat_stale_sec": 0},
        {"kinds": ["package"], "heartbeat_stale_sec": True},
        {"kinds": ["package"], "assignment_timeout_sec": 0},
        {"kinds": ["package"], "assignment_timeout_sec": "60"},
        {"kinds": ["package"], "store": ""},
    ],
)
def test_bad_config_is_refused(attributes):
    with pytest.raises(ConfigError):
        Settings.parse(attributes)
