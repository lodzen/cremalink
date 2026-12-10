"""Switch bits that mean something else on a model (device map ``switch_names``)."""

import base64
import json
from datetime import datetime
from pathlib import Path

import pytest

from cremalink.core.binary import crc16_ccitt
from cremalink.domain.device import Device
from cremalink.ecam.monitor_bits import SWITCH_BITS, switch_bits
from cremalink.parsing.monitor.model import MonitorSnapshot
from cremalink.parsing.monitor.view import MonitorView

DEVICES = Path(__file__).resolve().parents[1] / "cremalink" / "devices"


def _snapshot(*set_bits):
    """A made-up V2 monitor frame with the given switch bits set."""
    word = sum(1 << bit for bit in set_bits).to_bytes(2, "little")
    contents = bytes([0]) + word + bytes(10)
    head = bytes([0xD0, 0x12, 0x75, 0x0F]) + contents
    raw = head + crc16_ccitt(head) + bytes(4)
    return MonitorSnapshot(
        raw=raw, raw_b64=base64.b64encode(raw).decode(), received_at=datetime.now()
    )


def _view(*set_bits, bits=None):
    return MonitorView(_snapshot(*set_bits), switch_bits=bits)


class _Transport:
    """Hands out one monitor snapshot, like a transport does."""

    def __init__(self, snapshot):
        self.snapshot = snapshot

    def set_mappings(self, *_args):
        pass

    def get_monitor(self):
        return self.snapshot


def test_documented_table_without_names():
    assert switch_bits() == dict(sorted(SWITCH_BITS.items()))


def test_model_names_replace_and_add_bits():
    table = switch_bits({"9": "milk_carafe_hot_clean", "15": "milk_carafe_cold_clean"})
    assert table[9].key == "milk_carafe_hot_clean"
    assert table[15].label == "Milk Carafe Cold Clean"
    assert table[4] == SWITCH_BITS[4]
    # The documented table itself stays as it is.
    assert SWITCH_BITS[9].key == "choco_tank_present"
    assert 15 not in SWITCH_BITS


def test_view_decodes_with_the_model_table():
    bits = switch_bits({"15": "milk_carafe_cold_clean"})
    states = _view(15, bits=bits).switch_states()
    assert states["milk_carafe_cold_clean"] is True
    assert states["water_tank_absent"] is False
    assert "milk_carafe_cold_clean" not in _view(15).switch_states()


def test_eletta_map_names_the_carafes():
    device = Device.from_map(None, device_map_path=str(DEVICES / "ECAM452.json"))
    table = device.switch_bits
    assert table[9].key == "milk_carafe_hot_clean"
    assert table[11].key == "milk_carafe_cold_present"
    assert table[15].key == "milk_carafe_cold_clean"
    # Bit 8 keeps its documented key; here it is the hot carafe.
    assert table[8] == SWITCH_BITS[8]
    assert "choco_tank_present" not in {bit.key for bit in table.values()}


def test_device_monitor_uses_the_model_table():
    """``Device.get_monitor`` hands the map's names to the view."""
    eletta = Device.from_map(
        _Transport(_snapshot(8, 11, 15)), device_map_path=str(DEVICES / "ECAM452.json")
    )
    states = eletta.get_monitor().switch_states()
    assert states["milk_carafe_present"] is True
    assert states["milk_carafe_cold_present"] is True
    assert states["milk_carafe_cold_clean"] is True
    assert states["milk_carafe_hot_clean"] is False

    soul = Device.from_map(
        _Transport(_snapshot(9)), device_map_path=str(DEVICES / "ECAM610.json")
    )
    assert soul.get_monitor().switch_states()["choco_tank_present"] is True


def test_maps_without_names_keep_the_documented_bits():
    for model in ("ECAM610", "ECAM612"):
        device = Device.from_map(None, device_map_path=str(DEVICES / f"{model}.json"))
        assert device.switch_bits == dict(sorted(SWITCH_BITS.items()))


@pytest.mark.parametrize(
    "names",
    [
        {"16": "too_high"},
        {"-1": "negative"},
        {"x9": "not_a_number"},
        {"9": ""},
        {"9": None},
        {"11": "clean_knob"},  # bit 10 already has this key
    ],
)
def test_bad_names_are_rejected(names):
    with pytest.raises(ValueError):
        switch_bits(names)


def test_a_map_with_bad_names_fails_at_load(tmp_path):
    data = json.loads((DEVICES / "ECAM452.json").read_text())
    data["monitor_bits"]["switch_names"] = {"99": "nope"}
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        Device.from_map(None, device_map_path=str(path))


def test_every_packaged_map_has_valid_names():
    for path in DEVICES.glob("*.json"):
        names = (json.loads(path.read_text()).get("monitor_bits") or {}).get(
            "switch_names"
        )
        switch_bits(names)
