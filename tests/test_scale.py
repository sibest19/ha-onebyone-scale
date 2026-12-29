"""Tests on frames captured from a 1byone "Health Scale" by the openScale project.

Run:
    uv run --no-project --python 3.14 --with homeassistant,pytest,habluetooth \\
        --with bleak-retry-connector,aiousbwatcher,serialx,bluetooth-adapters \\
        --with bluetooth-auto-recovery,bluetooth-data-tools,dbus-fast \\
        --with home-assistant-intents,aiohasupervisor python -m pytest tests
"""

from unittest.mock import MagicMock

import pytest

from custom_components.onebyone_scale.scale import OneByoneScale, parse_cf_frame

BAREFOOT = bytes.fromhex("CFB60D3C28B4B5990100F9CFB60D3C28B4B59901")
SOCKS = bytes.fromhex("CF00003C280000000100DA")
IN_PROGRESS = bytes.fromhex("CF00003C280000000101DB")
STEPPED_OFF = bytes.fromhex("CF000000000000000001CE")


@pytest.fixture
def scale():
    return OneByoneScale(MagicMock(), MagicMock(), "AA:BB:CC:DD:EE:FF", "Health Scale")


def impedances(scale):
    return [c.args[1]["impedance"] for c in scale.hass.bus.async_fire.call_args_list]


def test_impedance_is_read_from_bytes_1_2():
    assert parse_cf_frame(BAREFOOT)["impedance_ohm"] == 351.0


def test_barefoot_fires_once(scale):
    scale._on_notify(None, BAREFOOT)
    scale._on_notify(None, BAREFOOT)
    scale._on_disconnected(None)
    assert impedances(scale) == [351.0]


def test_socks_fires_null_impedance_on_disconnect(scale):
    scale._on_notify(None, IN_PROGRESS)
    scale._on_notify(None, SOCKS)
    assert impedances(scale) == []
    scale._on_disconnected(None)
    assert impedances(scale) == [None]


def test_late_impedance_replaces_weight_only_reading(scale):
    scale._on_notify(None, SOCKS)
    scale._on_notify(None, BAREFOOT)
    scale._on_disconnected(None)
    assert impedances(scale) == [351.0]


def test_stepping_off_fires_the_weight_only_reading(scale):
    scale._on_notify(None, SOCKS)
    scale._on_notify(None, STEPPED_OFF)
    assert impedances(scale) == [None]


def test_unfinished_weigh_in_fires_nothing(scale):
    scale._on_notify(None, IN_PROGRESS)
    scale._on_disconnected(None)
    assert impedances(scale) == []
