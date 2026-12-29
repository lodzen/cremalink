"""Brew-with-overrides: TLV merge, 0x83 builder, recipe_params, Device.brew.

Grounded in research.md R1–R10: the app's ``O()`` builder semantics
(E0 filter, u16 widths, bean ``action|0x80``) and LAN-captured datapoints.
"""

import base64
import time
from pathlib import Path

import pytest
from cremalink.core.binary import crc16_ccitt
from cremalink.domain.device import BeanSystem, Device, RecipeParams
from cremalink.ecam import answers as ecam_answers
from cremalink.ecam import catalog as ecam_catalog
from cremalink.ecam import params as ecam_params
from cremalink.ecam.builder import (
    BrewAction,
    BrewCommand,
    build_brew,
    build_brew_params,
    brew_param_included,
    merge_recipe_params,
    trim_frame,
)
from cremalink.ecam.machine_profiles import NON_STRIKER

DEVICES = Path(__file__).resolve().parents[1] / "cremalink" / "devices"
PROFILE = NON_STRIKER


def _answer(content: bytes) -> bytes:
    frame = bytes([0xD0, len(content) + 3]) + content
    return frame + crc16_ccitt(frame)


def _a6_blob(profile: int, bev: int, tlv: bytes) -> bytes:
    return _answer(b"\xa6\xf0" + bytes([profile, bev]) + tlv)


def _bean_blob(slot: int, name: str, configured: int, selected: int) -> bytes:
    # Verified layout (cloud captures d250–d256): ``BA F0 <slot>
    # <name[40] UTF-16BE> <tail 6B>`` — no reserved byte after the slot.
    name_b = name.encode("utf-16-be").ljust(40, b"\x00")
    tail = bytes([4, 1, 3, 0, configured, selected])
    return _answer(b"\xba\xf0" + bytes([slot]) + name_b + tail)


def _b64(blob: bytes) -> str:
    return base64.b64encode(blob).decode()


class FakeTransport:
    """Minimal LAN transport: records sends, scripts properties."""

    def __init__(self, *, properties=None, responses=None, on_send=None):
        self.sent = []
        self.properties = dict(properties or {})
        self.responses = list(responses or [])
        self.written_properties = []
        self.requested_properties = []
        self.on_send = on_send  # optional hook: frame -> responses to queue

    def send_command(self, command, alternative_property=None):
        frame = base64.b64decode(command)
        self.sent.append((frame, alternative_property))
        if self.on_send is not None:
            for answer in self.on_send(frame) or []:
                self.responses.append(answer)
        return {}

    def write_property(self, name, value):
        self.written_properties.append((name, value))

    def request_property(self, name):
        self.requested_properties.append(name)

    def get_property(self, name):
        return self.properties.get(name)

    def pop_response(self):
        return self.responses.pop(0) if self.responses else None

    def configure(self):
        pass

    def get_properties(self):
        return self.properties

    def refresh_monitor(self):
        pass

    def health(self):
        return {"ok": True}


def _device(**kwargs):
    transport = kwargs.pop("transport", FakeTransport())
    return Device.from_map(
        transport=transport,
        device_map_path=str(DEVICES / "ECAM610.json"),
        response_poll=0,
        response_timeout=0.01,
        recipe_save_confirm_seconds=0.01,
        **kwargs,
    )


def _catalog(beverages: dict) -> ecam_catalog.RecipeCatalogue:
    return ecam_catalog.RecipeCatalogue(
        fingerprint=(),
        source="test",
        beverages=beverages,
        priority_lists={},
        names={},
        stats={},
    )


def _frame_payload(device) -> bytes:
    # sent payloads carry the 4-byte transport timestamp — trim to frame.
    from cremalink.ecam.builder import trim_frame

    return trim_frame(device.transport.sent[-1][0])


# --- merge_recipe_params / build_brew_params -------------------------------


def test_merge_splices_u8_and_u16_in_order():
    recipe = bytes([0x01, 0x00, 0x50, 0x02, 0x04, 0x1B, 0x01])
    merged = merge_recipe_params(recipe, {2: 3, 1: 0x0060})
    assert merged == bytes([0x01, 0x00, 0x60, 0x02, 0x03, 0x1B, 0x01])


def test_merge_appends_absent_tags():
    recipe = bytes([0x02, 0x04])
    merged = merge_recipe_params(recipe, {0x0F: 0x00FA})
    assert merged == bytes([0x02, 0x04, 0x0F, 0x00, 0xFA])


def test_merge_rejects_u16_overflow_on_u8_tag():
    with pytest.raises(ValueError):
        merge_recipe_params(b"", {2: 0x0100})


def test_build_brew_params_parity_with_build_brew():
    params = {1: 80, 2: 4, 27: 2}
    frame = build_brew_params(7, 1, params, PROFILE, profile_slot=1, accessory=2)
    expected = build_brew(
        7, 1, bytes([1, 0, 80, 2, 4, 27, 2]), PROFILE, profile_slot=1, accessory=2
    )
    assert frame == expected
    # 0D LEN 83 F0 07 01 <TLVs> <06> <crc>
    assert frame[4] == 7 and frame[5] == 1
    assert frame[-3] == (1 << 2) | 2


def test_build_brew_params_e0_filter():
    # {8, 24, 25, 30} never reach the wire; {27, 28} do (research.md R2/R4).
    frame = build_brew_params(
        7, 1, {8: 1, 24: 1, 25: 1, 30: 5, 1: 40, 27: 3, 28: 0}, PROFILE
    )
    tlvs = frame[6:-3]
    tags = [tlvs[i] for i in range(0, len(tlvs), 1)]
    assert 8 not in tags and 24 not in tags and 25 not in tags and 30 not in tags
    assert 1 in tags and 27 in tags and 28 in tags
    for dropped in (8, 24, 25, 30):
        assert not brew_param_included(dropped)


def test_build_brew_params_bean_flag_and_taste_retained():
    # bev 200 → action|0x80; param 2 (intensity) retained (research.md R10).
    frame = build_brew_params(
        0xC8, 1, {1: 48, 2: 3, 27: 2}, PROFILE, profile_slot=1, accessory=2
    )
    assert frame[4] == 0xC8
    assert frame[5] == 0x81
    tlvs = frame[6:-3]
    assert tlvs == bytes([1, 0, 48, 2, 3, 27, 2])


# --- recipe_params ---------------------------------------------------------

ESPRESSO_TLV = bytes([1, 0, 80, 2, 4, 4, 1, 27, 1])


def test_recipe_params_profile_source():
    props = {"d039_1_rec_espresso": _b64(_a6_blob(1, 1, ESPRESSO_TLV))}
    device = _device(transport=FakeTransport(properties=props))
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1, kind="builtin", ranges={1: (30, 60, 120), 2: (1, 4, 5)}
            )
        }
    )
    rp = device.recipe_params(1, catalog=catalog)
    assert rp.source == "profile"
    assert rp.values == {1: 80, 2: 4, 4: 1, 27: 1}
    assert rp.bounds == {1: (30, 60, 120), 2: (1, 4, 5)}
    assert rp.index_length == 1


def test_recipe_params_default_fallback():
    device = _device(transport=FakeTransport())
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1, kind="builtin", ranges={1: (30, 60, 120), 2: (1, 4, 5)}
            )
        }
    )
    rp = device.recipe_params(1, catalog=catalog)
    assert rp.source == "default"
    assert rp.values == {1: 60, 2: 4}


def test_recipe_params_unknown_beverage():
    device = _device(transport=FakeTransport())
    with pytest.raises(ValueError):
        device.recipe_params(99, catalog=_catalog({}))


def test_recipe_params_command_map_fallback_is_default_not_profile():
    device = _device(transport=FakeTransport())
    device.command_map["static_test"] = {
        "beverage_id": 99,
        "action": 1,
        "profile_slot": 1,
        "recipe": "010028",
    }
    rp = device.recipe_params(99)
    assert rp.values == {1: 40}
    assert rp.source == "default"


def test_selected_bean_slot_flag_decode():
    props = {
        "d250_beansystem_0": _b64(_bean_blob(0, "BeanAdapt (ON/OFF)", 1, 0)),
        "d251_beansystem_1": _b64(_bean_blob(1, "Crema", 1, 1)),
        "d252_beansystem_2": _b64(_bean_blob(2, "", 0, 0)),
    }
    device = _device(transport=FakeTransport(properties=props))
    assert device.selected_bean_slot() == 1


def test_selected_bean_slot_single_configured_fallback():
    props = {"d251_beansystem_1": _b64(_bean_blob(1, "Crema", 1, 0))}
    device = _device(transport=FakeTransport(properties=props))
    assert device.selected_bean_slot() == 1


def test_bean_systems_decode_names_and_flags():
    props = {
        "d250_beansystem_0": _b64(_bean_blob(0, "BeanAdapt (ON/OFF)", 1, 0)),
        "d251_beansystem_1": _b64(_bean_blob(1, "Crema", 1, 1)),
        "d252_beansystem_2": _b64(_bean_blob(2, "Bohnen 2", 1, 0)),
        "d253_beansystem_3": _b64(_bean_blob(3, "", 0, 0)),
        "d254_beansystem_4": _b64(b"\x01\x02\x03"),  # undecodable — skipped
    }
    device = _device(transport=FakeTransport(properties=props))
    systems = device.bean_systems()
    assert [(s.slot, s.name, s.selected) for s in systems] == [
        (1, "Crema", True),
        (2, "Bohnen 2", False),
    ]


def test_bean_systems_empty_name_falls_back_to_slot_label():
    props = {"d254_beansystem_4": _b64(_bean_blob(4, "", 1, 0))}
    device = _device(transport=FakeTransport(properties=props))
    systems = device.bean_systems()
    assert [(s.slot, s.name) for s in systems] == [(4, "Bean 4")]


def test_bean_systems_none_configured():
    device = _device(transport=FakeTransport())
    assert device.bean_systems() == []


# Verbatim ba f0 frames from the cloud capture
# (captures/cloud_properties_normalized.json, 2026-10-12) — the layout
# evidence: no reserved byte after the slot; 40-byte name field keeps
# stale tail bytes past its first NUL (d252: "Bohnen 2\0\0Bohnen 3").
_D250 = "0DS68AAAQgBlAGEAbgAgAEEAZABhAHAAdAAgACgATwBOAC8ATwBGAEYAKQAAAwEAAAEAcZA="
_D251 = "0DS68AEAQwByAGUAbQBhAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABAEDAAEBqho="
_D252 = "0DS68AIAQgBvAGgAbgBlAG4AIAAyAAAAAABCAG8AaABuAGUAbgAgADMAAAAAAAAAAAAAhC8="


def test_bean_systems_decode_verbatim_captures():
    props = {
        "d250_beansystem_0": _D250,  # BeanAdapt flag slot — filtered by [1-6]
        "d251_beansystem_1": _D251,  # configured + selected → "Crema"
        "d252_beansystem_2": _D252,  # unconfigured (00 00 flags) → skipped
    }
    device = _device(transport=FakeTransport(properties=props))
    assert device.bean_systems() == [BeanSystem(1, "Crema", True)]
    assert device.selected_bean_slot() == 1


def test_bean_systems_name_cut_at_first_nul():
    # Stale bytes survive in the 40-byte field past its first NUL —
    # the decode must stop there (real d252 shows a previous name).
    name_field = (
        "Crema".encode("utf-16-be") + b"\x00\x00" + "Bohnen".encode("utf-16-be")
    ).ljust(40, b"\x00")
    blob = _answer(b"\xba\xf0" + bytes([1]) + name_field + bytes([4, 1, 3, 0, 1, 0]))
    device = _device(
        transport=FakeTransport(properties={"d251_beansystem_1": _b64(blob)})
    )
    assert [s.name for s in device.bean_systems()] == ["Crema"]


def test_recipe_params_bean_uses_bs_recipe():
    bean_tlv = bytes([1, 0, 48, 27, 2, 2, 3, 25, 1])
    props = {
        "d251_beansystem_1": _b64(_bean_blob(1, "Crema", 1, 1)),
        "d160_1_bs_recipe_01": _b64(_a6_blob(1, 0xC8, bean_tlv)),
    }
    device = _device(transport=FakeTransport(properties=props))
    catalog = _catalog(
        {
            200: ecam_catalog.Beverage(
                bev_id=200,
                kind="bean_system",
                ranges={1: (30, 40, 60), 2: (1, 4, 5), 27: (0, 1, 4)},
            )
        }
    )
    rp = device.recipe_params(200, catalog=catalog)
    assert rp.source == "profile"
    assert rp.bean_slot == 1
    # values carry the brewable TLV only — E0 drops management tag 25.
    assert rp.values == {1: 48, 27: 2, 2: 3}


# --- Device.brew with overrides --------------------------------------------


def _device_with_espresso():
    props = {"d039_1_rec_espresso": _b64(_a6_blob(1, 1, ESPRESSO_TLV))}
    device = _device(transport=FakeTransport(properties=props))
    device._session().announced_at = time.time()  # session already announced
    return device


def test_brew_sends_single_gated_frame():
    device = _device_with_espresso()
    device.brew(1)
    brews = [f for f, _ in device.transport.sent if f[2] == 0x83]
    assert len(brews) == 1
    assert brews[0][4] == 1  # espresso


def test_brew_overrides_merged_in_frame():
    device = _device_with_espresso()
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1, kind="builtin", ranges={1: (30, 60, 120), 2: (1, 4, 5)}
            )
        }
    )
    rp = device.recipe_params(1, catalog=catalog)
    device.brew(1, overrides={2: 3, 1: 0x0060}, params=rp)
    frame = _frame_payload(device)
    tlvs = frame[6:-3]
    assert tlvs == bytes([1, 0, 0x60, 2, 3, 4, 1, 27, 1])


def test_brew_override_out_of_bounds_rejected():
    device = _device_with_espresso()
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1, kind="builtin", ranges={1: (30, 60, 120), 2: (1, 4, 5)}
            )
        }
    )
    rp = device.recipe_params(1, catalog=catalog)
    with pytest.raises(ValueError, match="outside bounds"):
        device.brew(1, overrides={2: 99}, params=rp)


def test_brew_override_management_param_rejected():
    device = _device_with_espresso()
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1, kind="builtin", ranges={1: (30, 60, 120), 2: (1, 4, 5)}
            )
        }
    )
    rp = device.recipe_params(1, catalog=catalog)
    with pytest.raises(ValueError, match="machine-managed"):
        device.brew(1, overrides={27: 4}, params=rp)  # INDEX_LENGTH (R11)


def test_brew_override_unknown_param_rejected():
    device = _device_with_espresso()
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1, kind="builtin", ranges={1: (30, 60, 120), 2: (1, 4, 5)}
            )
        }
    )
    rp = device.recipe_params(1, catalog=catalog)
    with pytest.raises(ValueError, match="not part of this recipe"):
        device.brew(1, overrides={13: 2}, params=rp)


def test_brew_unknown_recipe_fails_closed():
    device = _device(transport=FakeTransport())
    with pytest.raises(ConnectionError):
        device.brew(3)  # long coffee: no recipe datapoint available


def test_brew_bean_sends_multi_flag():
    bean_tlv = bytes([1, 0, 48, 27, 2, 2, 3])
    props = {
        "d251_beansystem_1": _b64(_bean_blob(1, "Crema", 1, 1)),
        "d160_1_bs_recipe_01": _b64(_a6_blob(1, 0xC8, bean_tlv)),
    }
    device = _device(transport=FakeTransport(properties=props))
    device._session().announced_at = time.time()
    device.brew(200)
    frame = _frame_payload(device)
    assert frame[4] == 0xC8
    assert frame[5] == 0x81  # START | 0x80


# --- Device.save_recipe -----------------------------------------------------


def test_brew_ack_split_save_and_prepare_statuses():
    # Restore capture 2026-12-10: save ok (00), prepare not requested (01).
    frame = bytes.fromhex("d0 07 83 f0 00 01 47 c9")
    assert ecam_answers.parse_brew_ack(frame) == (True, False)


# Live Soul profile-1 espresso TLV order (40 ml baseline): coffee, tag 27,
# taste, blend. The 2026-12-10 probe proved this exact shape persists when
# wrapped in DONTCARE+SAVE_BEVERAGE (protocol.md §14.13).
ESPRESSO_PROFILE_TLV = bytes.fromhex("01 00 28 1b 01 02 04 04 00")
ESPRESSO_SAVE_FRAME = bytes.fromhex(
    "0d 11 83 f0 01 00 01 00 2d 1b 01 02 04 04 00 05 e8 00"
)
RECIPE_DP = "d039_1_rec_espresso"


def _save_params(tlv=ESPRESSO_PROFILE_TLV, beverage_id=1) -> RecipeParams:
    return RecipeParams(
        profile_slot=1,
        beverage_id=beverage_id,
        values=ecam_catalog.parse_tlv(tlv) or {},
        source="profile",
        bounds={
            1: (20, 40, 180),
            2: (0, 4, 5),
            4: (0, 0, 0),
            12: (0, 0, 1),
            27: (0, 1, 4),
        },
    )


def _save_frame(device) -> bytes:
    for payload, _ in device.transport.sent:
        frame = trim_frame(payload)
        if len(frame) > 6 and frame[2] == 0x83 and frame[5] == 0:
            return frame
    raise AssertionError("no save frame sent")


def _save_device(
    *,
    updated_tlv: bytes | None,
    baseline_tlv: bytes = ESPRESSO_PROFILE_TLV,
    ack: bytes | None = None,
    timestamped: bool = False,
):
    baseline = _b64(_a6_blob(1, 1, baseline_tlv))
    stored = (
        {"value": baseline, "received_at": time.time() - 5} if timestamped else baseline
    )
    transport = FakeTransport(properties={RECIPE_DP: stored})

    def on_send(payload):
        frame = trim_frame(payload)
        if len(frame) > 6 and frame[2] == 0x83 and frame[5] == 0:
            if updated_tlv is not None:
                value = _b64(_a6_blob(1, 1, updated_tlv))
                transport.properties[RECIPE_DP] = (
                    {"value": value, "received_at": time.time()}
                    if timestamped
                    else value
                )
            return [ack] if ack is not None else []
        return []

    transport.on_send = on_send
    device = _device(transport=transport)
    device._session().announced_at = time.time()
    return device


def test_build_brew_params_save_frame_matches_live_probe():
    # coffee 45 ml, tag27/taste/blend at the live baseline values; dict
    # insertion order is the wire order here (research.md R2).
    values = {1: 45, 27: 1, 2: 4, 4: 0}
    frame = build_brew_params(
        1,
        BrewAction.DONTCARE,
        values,
        PROFILE,
        profile_slot=1,
        brew_command=BrewCommand.SAVE_BEVERAGE,
    )
    assert frame == ESPRESSO_SAVE_FRAME


def test_brew_command_alias_compatibility_and_validation():
    values = {1: 45, 27: 1, 2: 4, 4: 0}
    aliased = build_brew_params(
        1,
        BrewAction.DONTCARE,
        values,
        PROFILE,
        profile_slot=1,
        brew_command=BrewCommand.SAVE_BEVERAGE,
    )
    legacy = build_brew_params(
        1,
        BrewAction.DONTCARE,
        values,
        PROFILE,
        profile_slot=1,
        accessory=1,
    )
    assert aliased == legacy
    with pytest.raises(ValueError, match="conflicting brew command"):
        build_brew_params(
            1,
            BrewAction.DONTCARE,
            values,
            PROFILE,
            accessory=2,
            brew_command=BrewCommand.SAVE_BEVERAGE,
        )
    with pytest.raises(ValueError, match="brew command out of range"):
        build_brew_params(
            1,
            BrewAction.DONTCARE,
            values,
            PROFILE,
            brew_command=5,  # inversion encoding is unresolved (§14.13)
        )


def test_save_recipe_frame_and_republish_confirm_without_ack():
    # The machine persists coffee 45 while normalizing tag 27 1→4 — the
    # adjustable values match, so the management delta must not fail it.
    updated = bytes.fromhex("01 00 2d 1b 04 02 04 04 00")
    device = _save_device(updated_tlv=updated)
    rp = _save_params()
    assert device.save_recipe(1, overrides={1: 45}, params=rp) is True
    assert _save_frame(device) == ESPRESSO_SAVE_FRAME
    assert device.transport.requested_properties == [RECIPE_DP]


def test_save_recipe_optional_ack_accepted():
    updated = bytes.fromhex("01 00 2d 1b 04 02 04 04 00")
    ack = _answer(b"\x83\xf0\x00\x01")  # save ok; prepare not requested
    device = _save_device(updated_tlv=updated, ack=ack)
    assert device.save_recipe(1, overrides={1: 45}, params=_save_params()) is True


def test_save_recipe_noop_can_confirm_by_fresh_republish_timestamp():
    # Same values as the baseline: content cannot prove freshness, but the
    # backing property's received_at advances when the 0xA6 re-read lands.
    device = _save_device(updated_tlv=ESPRESSO_PROFILE_TLV, timestamped=True)
    assert device.save_recipe(1, params=_save_params()) is True


def test_save_recipe_override_validation_reused():
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="outside bounds"):
        device.save_recipe(1, overrides={2: 99}, params=_save_params())
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_save_recipe_default_params_rejected_before_write():
    device = _save_device(updated_tlv=None)
    params = _save_params()
    params = RecipeParams(
        profile_slot=params.profile_slot,
        beverage_id=params.beverage_id,
        values=params.values,
        source="default",
        bounds=params.bounds,
    )
    with pytest.raises(ValueError, match="descriptor-default"):
        device.save_recipe(1, params=params)
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_save_recipe_without_live_recipe_fails_closed():
    device = _device(transport=FakeTransport())
    device._session().announced_at = time.time()
    with pytest.raises(ConnectionError, match="refusing a blind save"):
        device.save_recipe(1)
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_save_recipe_inversion_rejected_before_write():
    inversion_tlv = bytes([1, 0, 40, 12, 1, 27, 1])
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="inversion recipe saving"):
        device.save_recipe(1, params=_save_params(inversion_tlv))
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_save_recipe_bean_system_rejected():
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="bean-system recipe saving"):
        device.save_recipe(0xC8, params=_save_params(beverage_id=0xC8))


def test_save_recipe_mismatched_republish_returns_false():
    # Asked for 45 ml, but the fresh backing blob carries 50 ml instead.
    updated = bytes.fromhex("01 00 32 1b 04 02 04 04 00")
    device = _save_device(updated_tlv=updated)
    assert device.save_recipe(1, overrides={1: 45}, params=_save_params()) is False


def test_save_recipe_timeout_returns_false_and_invalidates_session():
    device = _save_device(updated_tlv=None)
    assert device.save_recipe(1, overrides={1: 45}, params=_save_params()) is False
    assert device._session().announced_at == 0.0


def test_save_recipe_explicit_save_nack_returns_false():
    nack = _answer(b"\x83\xf0\x01\x01")  # save not ok
    device = _save_device(updated_tlv=None, ack=nack)
    assert device.save_recipe(1, overrides={1: 45}, params=_save_params()) is False


# Live-shaped modified profile-1 espresso: coffee 45 and the machine's
# INDEX_LENGTH=4 classification (protocol.md §14.13). Reset is the app's
# DELETE_BEVERAGE=0 path (live-verified 2026-12-26, §14.13), with strict
# descriptor-default republish confirmation.
ESPRESSO_MODIFIED_TLV = bytes.fromhex("01 00 2d 1b 04 02 04 04 00")
ESPRESSO_RESET_FRAME = bytes.fromhex(
    "0d 11 83 f0 01 00 01 00 2d 1b 04 02 04 04 00 04 bb 20"
)


def test_reset_recipe_frame_and_default_republish_confirm():
    device = _save_device(
        baseline_tlv=ESPRESSO_MODIFIED_TLV,
        updated_tlv=ESPRESSO_PROFILE_TLV,
    )
    assert device.reset_recipe(1, params=_save_params(ESPRESSO_MODIFIED_TLV)) is True
    assert _save_frame(device) == ESPRESSO_RESET_FRAME
    assert device.transport.requested_properties == [RECIPE_DP]


def test_reset_recipe_modified_republish_returns_false():
    # The decisive evidence is INDEX_LENGTH dropping below 4 plus the
    # descriptor defaults, not merely an ack.
    device = _save_device(
        baseline_tlv=ESPRESSO_MODIFIED_TLV,
        updated_tlv=ESPRESSO_MODIFIED_TLV,
    )
    assert device.reset_recipe(1, params=_save_params(ESPRESSO_MODIFIED_TLV)) is False


def test_reset_recipe_default_params_rejected_before_write():
    device = _save_device(updated_tlv=None)
    params = _save_params(ESPRESSO_MODIFIED_TLV)
    params = RecipeParams(
        profile_slot=params.profile_slot,
        beverage_id=params.beverage_id,
        values=params.values,
        source="default",
        bounds=params.bounds,
    )
    with pytest.raises(ValueError, match="descriptor-default"):
        device.reset_recipe(1, params=params)
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_reset_recipe_custom_slot_rejected_before_write():
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="custom recipes"):
        device.reset_recipe(230, params=_save_params(beverage_id=230))
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_reset_recipe_standard_recipe_rejected_before_write():
    # Reset is not a save mode: an already-normal INDEX_LENGTH stays a
    # no-op instead of sending an unverified DELETE frame.
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="modified standard recipe"):
        device.reset_recipe(1, params=_save_params(ESPRESSO_PROFILE_TLV))
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_reset_recipe_no_size_recipe_rejected_before_write():
    # To-go recipes can carry INDEX_LENGTH=255 ("no size"). The app's
    # modified-standard predicate is exactly 4, not any value above it
    # (protocol.md §14.13), so 255 must not arm the DELETE write either.
    no_size_tlv = bytes([1, 0, 40, 27, 255, 2, 4, 4, 0])
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="modified standard recipe"):
        device.reset_recipe(1, params=_save_params(no_size_tlv))
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_reset_recipe_unclassified_recipe_rejected_before_write():
    tlv_without_index = bytes([1, 0, 45, 2, 4, 4, 0])
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="without INDEX_LENGTH"):
        device.reset_recipe(1, params=_save_params(tlv_without_index))
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_reset_recipe_inversion_rejected_before_write():
    inversion_tlv = bytes([1, 0, 40, 12, 1, 27, 4])
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="inversion recipe reset"):
        device.reset_recipe(1, params=_save_params(inversion_tlv))
    assert not [f for f, _ in device.transport.sent if trim_frame(f)[2] == 0x83]


def test_reset_recipe_bean_system_rejected():
    device = _save_device(updated_tlv=None)
    with pytest.raises(ValueError, match="bean-system recipe reset"):
        device.reset_recipe(0xC8, params=_save_params(beverage_id=0xC8))


def test_reset_recipe_timeout_returns_false_and_invalidates_session():
    device = _save_device(updated_tlv=None)
    assert device.reset_recipe(1, params=_save_params(ESPRESSO_MODIFIED_TLV)) is False
    assert device._session().announced_at == 0.0


def test_reset_recipe_explicit_reset_nack_returns_false():
    nack = _answer(b"\x83\xf0\x01\x01")  # command not ok
    device = _save_device(updated_tlv=None, ack=nack)
    assert device.reset_recipe(1, params=_save_params(ESPRESSO_MODIFIED_TLV)) is False


def _eletta(**kwargs):
    return Device.from_map(
        transport=FakeTransport(),
        device_map_path=str(DEVICES / "ECAM452.json"),
        **kwargs,
    )


def test_recipe_writes_are_refused_on_striker_machines():
    device = _eletta()
    with pytest.raises(ValueError, match="striker"):
        device.save_recipe(1, overrides={1: 45}, params=_save_params())
    with pytest.raises(ValueError, match="striker"):
        device.reset_recipe(1, params=_save_params(ESPRESSO_MODIFIED_TLV))
    assert device.transport.sent == []


def test_savable_recipe_params_by_machine_and_drink():
    soul = _device()
    assert soul.savable_recipe_params(1) == tuple(ecam_params.PARAMS)
    # On the Soul brew over ice (27) is an ordinary drink, amounts included.
    assert 1 in soul.savable_recipe_params(27)
    assert soul.savable_recipe_params(0xC8) == ()
    assert soul.savable_recipe_params(230) == ()
    assert _eletta().savable_recipe_params(1) == ()


def test_only_the_eletta_publishes_favorites():
    assert _eletta().publishes_favorites() is True
    assert _device().publishes_favorites() is False


def test_params_metadata_scaling():
    # coffee/water raw = ml directly (R11 — LAN descriptors + the app's
    # getCoffeeQty_ml/getHotWaterQty_ml returning 0xB0 values unscaled);
    # only milk scales (deciseconds → seconds).
    assert ecam_params.to_display(1, 216) == 216.0
    assert ecam_params.to_display(15, 250) == 250.0
    assert ecam_params.to_display(9, 120) == 12.0
    assert ecam_params.to_raw(1, 216) == 216
    assert ecam_params.to_raw(9, 12) == 120
    # tag 27 = INDEX_LENGTH — management, not a control (R11).
    assert 27 not in ecam_params.PARAMS
    assert ecam_params.MANAGEMENT_PARAMS == frozenset({27, 28})


def test_adjustable_params_app_enable_rules():
    """Soul espresso bounds → exactly coffee + intensity (R12)."""
    bounds = {
        24: (0, 1, 1),  # PROGRAMABLE
        25: (0, 1, 1),  # VISIBLE
        8: (0, 0, 1),
        1: (20, 40, 180),
        2: (0, 4, 5),
        4: (0, 0, 0),  # blend — degenerate on every Soul descriptor
        27: (0, 1, 4),  # INDEX_LENGTH — never a control
        28: (2, 2, 2),
    }
    enabled = ecam_params.adjustable_params(bounds)
    assert set(enabled) == {1, 2}


def test_adjustable_params_taste_binary_bounds_shown():
    # The app has no bounds-based aroma gate (``U0`` needs only the TASTE
    # ingredient + coffee > 0) — a binary 0/1 range still gets the picker.
    bounds = {24: (0, 1, 1), 1: (20, 40, 180), 2: (0, 0, 1)}
    assert set(ecam_params.adjustable_params(bounds)) == {1, 2}


def test_adjustable_params_not_programable_still_adjustable():
    # No PROGRAMABLE check in the brew sheet (``E1``; R12): 2x espresso
    # has def=0 there yet brews with coffee + intensity overrides.
    bounds = {24: (0, 0, 1), 1: (20, 40, 180), 2: (0, 4, 5)}
    assert set(ecam_params.adjustable_params(bounds)) == {1, 2}


def test_adjustable_params_amount_zero_hides_quantities():
    # Mug To-Go: every quantity default is 0 → the app shows no sliders
    # (``k()/u()/C() > 0`` guards in ``V0``/``Y0``/``c1``; R12).
    bounds = {
        1: (40, 0, 240),
        2: (1, 3, 5),
        9: (60, 0, 460),
        15: (50, 0, 260),
        12: (0, 0, 1),
        24: (0, 1, 1),
        25: (0, 2, 2),
        27: (0, 255, 4),
    }
    assert ecam_params.adjustable_params(bounds) == {}


def test_adjustable_params_profile_values_revive_zero_default():
    # Descriptor default 0 but the profile stored a real amount → shown.
    bounds = {1: (40, 0, 240), 2: (1, 3, 5)}
    assert set(ecam_params.adjustable_params(bounds, {1: 120})) == {1, 2}


def test_adjustable_params_bean_beverage_coffee_only():
    # id == 200 special case in ``E1``: BeanAdapt gets coffee amount
    # alone — the rest is configured in the BeanAdapt flow (R12).
    bounds = {1: (30, 40, 60), 2: (1, 4, 5), 24: (0, 1, 1), 25: (0, 2, 2)}
    assert set(ecam_params.adjustable_params(bounds, beverage_id=200)) == {1}


def test_adjustable_params_tea_temperature_picker():
    # Tea (id 22) carries THE_TEMP(13) — the app's tea-temp picker (R12).
    bounds = {13: (0, 1, 3), 15: (20, 150, 420), 24: (0, 1, 1), 27: (0, 1, 4)}
    assert set(ecam_params.adjustable_params(bounds, beverage_id=22)) == {13, 15}


def test_adjustable_params_milk_drink():
    bounds = {
        1: (20, 65, 180),
        2: (0, 3, 5),
        9: (50, 170, 1080),
        4: (0, 0, 0),
        24: (0, 1, 1),
        25: (0, 1, 1),
        27: (0, 1, 4),
        28: (2, 2, 2),
    }
    assert set(ecam_params.adjustable_params(bounds)) == {1, 2, 9}


def test_recipe_params_catalogue_profile_values_no_fetch():
    """a6f0 values from the build-once catalogue — zero reads (R11)."""
    device = _device(transport=FakeTransport())  # no recipe props at all
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1,
                kind="builtin",
                ranges={1: (30, 60, 120), 2: (1, 4, 5)},
                profiles={1: {1: 216, 2: 5}},
            )
        }
    )
    rp = device.recipe_params(1, catalog=catalog)
    assert rp.source == "profile"
    assert rp.values == {1: 216, 2: 5}
    assert device.transport.requested_properties == []  # store-read only


# --- lazy catalogue: no sweep (protocol.md §13/§14.12, research.md R11) -----

# LAN-captured d001_rec_espresso descriptor (captures/lan_d001_rec_espresso.json):
# coffee (20,40,180), intensity (0,4,5), PROGRAMABLE (0,1,1).
D001_ESPRESSO = bytes.fromhex(
    "d025b0f0010800000118000101010014002800b41b000104020004050400000019000101b996"
)


def _lazy_device(**props):
    return _device(transport=FakeTransport(properties=props))


def test_beverage_catalog_static_zero_requests():
    device = _lazy_device()
    bevs = device.beverage_catalog(fetch_priority=False)
    assert {b.bev_id for b in bevs} >= {1, 2, 200}  # command-map brew entries
    assert device.transport.requested_properties == []
    assert device.transport.sent == []


def test_beverage_catalog_priority_one_get_cached():
    prio = _answer(b"\xa8\xf0" + bytes([1, 7, 1, 2]))
    device = _lazy_device(d261_1_rec_priority=_b64(prio))
    first = device.beverage_catalog()
    assert [b.bev_id for b in first][:3] == [7, 1, 2]  # machine menu order
    assert device.transport.requested_properties == ["d261_1_rec_priority"]
    assert device.recipe_priority_loaded()
    device.beverage_catalog()
    assert device.transport.requested_properties == ["d261_1_rec_priority"]


def test_recipe_params_reads_only_its_descriptor_once():
    props = {
        "d001_rec_espresso": _b64(D001_ESPRESSO),
        "d039_1_rec_espresso": _b64(_a6_blob(1, 1, ESPRESSO_TLV)),
    }
    device = _lazy_device(**props)
    rp = device.recipe_params(1)
    assert rp.bounds[1] == (20, 40, 180)
    assert rp.source == "profile"
    first = list(device.transport.requested_properties)
    assert "d001_rec_espresso" in first
    assert len(set(first)) <= 2  # descriptor + the recipe values — no sweep
    device.recipe_params(1)  # descriptor now cached → no second GET for it
    assert device.transport.requested_properties.count("d001_rec_espresso") == 1


def test_failed_descriptor_read_not_cached():
    device = _lazy_device()  # machine answers nothing
    assert device.recipe_params(1).bounds == {}
    assert 1 not in device._descriptor_cache
    device.transport.properties["d001_rec_espresso"] = _b64(D001_ESPRESSO)
    assert device.recipe_params(1).bounds[1] == (20, 40, 180)


def test_seed_catalog_from_cloud_snapshot_zero_machine_reads():
    """Cloud bulk snapshot → descriptors + menu order cached, 0 GETs (R11)."""
    prio = _answer(b"\xa8\xf0" + bytes([1, 7, 1, 2]))
    device = _lazy_device(d039_1_rec_espresso=_b64(_a6_blob(1, 1, ESPRESSO_TLV)))
    seeded = device.seed_catalog_from_properties(
        {
            "d001_rec_espresso": _b64(D001_ESPRESSO),
            "d261_1_rec_priority": _b64(prio),
            "d302_monitor": "ignored-not-a-catalog-datapoint",
            "d002_rec_regular": None,  # never published → skipped
        }
    )
    assert seeded == 1
    assert device.recipe_priority_loaded()
    assert [b.bev_id for b in device.beverage_catalog()][:3] == [7, 1, 2]
    rp = device.recipe_params(1)
    assert rp.bounds[1] == (20, 40, 180)
    # Only the live recipe VALUES were read — descriptor + menu order came
    # from the seed; cloud a6f0 values are never trusted for a brew.
    assert device.transport.requested_properties == ["d039_1_rec_espresso"]


def test_seed_catalog_empty_snapshot_keeps_lan_fallback():
    device = _lazy_device(d001_rec_espresso=_b64(D001_ESPRESSO))
    assert device.seed_catalog_from_properties({}) == 0
    assert device.seed_catalog_from_properties({"unrelated": "x"}) == 0
    # LAN fallback still works: lazy single-GET descriptor read.
    assert device.recipe_params(1).bounds[1] == (20, 40, 180)
    assert "d001_rec_espresso" in device.transport.requested_properties


def test_recipe_params_unknown_beverage_without_catalog():
    with pytest.raises(ValueError):
        _lazy_device().recipe_params(99)


def test_recipe_params_catalogue_gap_falls_back_to_live():
    """A (profile, beverage) the catalogue missed still reads live."""
    props = {"d060_2_rec_espresso": _b64(_a6_blob(2, 1, ESPRESSO_TLV))}
    device = _device(transport=FakeTransport(properties=props))
    catalog = _catalog(
        {
            1: ecam_catalog.Beverage(
                bev_id=1,
                kind="builtin",
                ranges={1: (30, 60, 120), 2: (1, 4, 5)},
                profiles={1: {1: 216, 2: 5}},  # profile 1 only
            )
        }
    )
    rp = device.recipe_params(1, profile_slot=2, catalog=catalog)
    assert rp.source == "profile"
    assert rp.values == {1: 80, 2: 4, 4: 1, 27: 1}
