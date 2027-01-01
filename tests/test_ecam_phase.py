"""Drink phase from the monitor's status and action."""

import base64
from datetime import datetime

import pytest
from cremalink.core.binary import crc16_ccitt
from cremalink.devices import load_device_map
from cremalink.ecam.phase import PHASES, phase_table
from cremalink.parsing.monitor.model import MonitorSnapshot
from cremalink.parsing.monitor.profile import MonitorProfile
from cremalink.parsing.monitor.view import MonitorView


def _monitor_frame(status: int, action: int, progress: int) -> bytes:
    """A made-up V2 monitor frame: 13 contents bytes, CRC, 4 timestamp bytes."""
    contents = bytes([0, 0, 0, 0, 0, status, action, progress, 0, 0, 0, 0, 0])
    head = bytes([0xD0, 0x12, 0x75, 0x0F]) + contents
    return head + crc16_ccitt(head) + bytes(4)


def _phase(status: int, action: int, model: str = "ECAM452") -> str | None:
    """What the view of this model says for a frame with this status and action."""
    raw = _monitor_frame(status, action, progress=40)
    snap = MonitorSnapshot(
        raw=raw, raw_b64=base64.b64encode(raw).decode(), received_at=datetime.now()
    )
    profile = MonitorProfile.from_dict(load_device_map(model)["monitor_profile"])
    view = MonitorView(snap, profile)
    assert (view.status_code, view.action_code) == (status, action)
    return view.drink_phase


@pytest.mark.parametrize(
    ("steps", "phases"),
    [
        pytest.param(
            [(7, 4), (7, 6), (7, 10), (7, 11), (7, 13), (7, 14), (7, 0)],
            ["grinding", "preparing", "preparing", "dispensing"]
            + ["finished", "finished", None],
            id="coffee",
        ),
        pytest.param(
            [(10, 1), (10, 4), (10, 7), (7, 4), (7, 6), (7, 8), (7, 9), (7, 11)]
            + [(7, 13), (7, 14), (7, 0)],
            ["steam", "dispensing_milk", "grinding", "grinding", "preparing"]
            + ["pre_infusion", "preparing", "dispensing", "finished", "finished", None],
            id="milk drink",
        ),
        pytest.param(
            [(11, 2), (11, 3), (11, 4), (11, 6), (7, 0)],
            ["hot_water"] * 4 + [None],
            id="hot water and tea",
        ),
    ],
)
def test_drinks_on_the_ecam452(steps, phases):
    assert [_phase(*step) for step in steps] == phases


def test_coffee_on_the_ecam610():
    actions = [0, 4, 6, 11, 6, 11, 13, 14, 0]
    assert [_phase(7, action, model="ECAM610") for action in actions] == (
        [None, "grinding", "preparing", "dispensing", "preparing", "dispensing"]
        + ["finished", "finished", None]
    )


@pytest.mark.parametrize("step", [(7, 7), (7, 8), (10, 4), (11, 3)])
def test_steps_not_seen_on_the_ecam610_give_no_phase(step):
    assert _phase(*step, model="ECAM610") is None


def test_actions_from_the_app_only():
    assert _phase(7, 7) == "heating_water"
    assert _phase(10, 2) == "grinding"


@pytest.mark.parametrize("status", [0, 1, 2, 4, 8, 12, 14, 29])
def test_statuses_that_name_themselves_give_no_phase(status):
    assert _phase(status, 5) is None


def test_unknown_actions():
    """Ready says nothing about them; with the milk status a drink is being made."""
    assert _phase(7, 99) is None
    assert _phase(7, 130) is None
    assert _phase(10, 9) == "preparing"


@pytest.mark.parametrize("step", [(7, 4), (7, 11), (10, 4), (11, 3)])
def test_a_model_without_a_table_has_no_phase(step):
    assert _phase(*step, model="ECAM612") is None


def test_no_frame_gives_no_phase():
    snap = MonitorSnapshot(raw=b"", raw_b64="", received_at=datetime.now())
    table = {"drink_phases": {"7": {"default": "preparing"}}}
    assert MonitorView(snap, table).drink_phase is None


def test_phase_table_rejects_an_unknown_phase():
    assert phase_table({"7": dict(enumerate(PHASES))}) == {7: dict(enumerate(PHASES))}
    with pytest.raises(ValueError, match="unknown phase 'brewing'"):
        phase_table({"7": {"4": "brewing"}})
