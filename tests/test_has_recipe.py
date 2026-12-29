"""``Device.has_recipe``: which drinks the machine publishes a recipe for."""

from __future__ import annotations

from tests.test_ecam452_recipe_catalog import (
    CUSTOM_6,
    _b64,
    _device,
    _recipe,
    _snapshot,
)

MUG_AMERICANO, MUG_LATTE = 80, 82


def _seeded(properties: dict[str, str]):
    dev = _device(dict(properties))
    dev.seed_catalog_from_properties(properties)
    return dev


def test_unknown_before_a_snapshot():
    assert _device({}).has_recipe(1) is None


def test_unknown_when_the_snapshot_has_no_profile_recipes():
    dev = _seeded({"d999_unrelated": "plain text"})
    assert dev.has_recipe(1) is None


def test_true_and_false_from_the_decoded_payloads():
    dev = _seeded(
        {
            "d059_rec_1_espresso": _b64(_recipe(1, 1, b"\x01\x00\x32")),
            "d087_rec_1_m_americano": _b64(_recipe(1, MUG_AMERICANO, b"\x01\x00\x7e")),
        }
    )
    assert dev.has_recipe(1) is True
    assert dev.has_recipe(MUG_AMERICANO) is True
    assert dev.has_recipe(MUG_LATTE) is False


def test_any_profile_counts():
    dev = _seeded(
        {
            "d059_rec_1_espresso": _b64(_recipe(1, 1, b"\x01\x00\x32")),
            "d130_rec_3_m_latte": _b64(_recipe(3, MUG_LATTE, b"\x01\x00\x5a")),
        }
    )
    assert dev.has_recipe(MUG_LATTE) is True


def test_the_payload_decides_not_the_datapoint_name():
    # Names can carry slot indices that look like beverage ids.
    dev = _seeded({"d100_3_rec_mug_to_go": _b64(_recipe(3, 26, b"\x01\x00\x5a"))})
    assert dev.has_recipe(26) is True
    assert dev.has_recipe(100) is False


def test_a_broken_blob_is_not_a_recipe():
    raw = bytearray(_recipe(1, MUG_AMERICANO, b"\x01\x00\x7e"))
    raw[-1] ^= 0xFF  # CRC no longer matches
    dev = _seeded(
        {
            "d059_rec_1_espresso": _b64(_recipe(1, 1, b"\x01\x00\x32")),
            "d087_rec_1_m_americano": _b64(bytes(raw)),
        }
    )
    assert dev.has_recipe(MUG_AMERICANO) is False


def test_the_latest_snapshot_decides():
    first = {
        "d059_rec_1_espresso": _b64(_recipe(1, 1, b"\x01\x00\x32")),
        "d089_rec_1_m_latte": _b64(_recipe(1, MUG_LATTE, b"\x01\x00\x5a")),
    }
    second = {
        "d059_rec_1_espresso": _b64(_recipe(1, 1, b"\x01\x00\x32")),
        "d087_rec_1_m_americano": _b64(_recipe(1, MUG_AMERICANO, b"\x01\x00\x7e")),
    }
    dev = _seeded(first)
    dev.seed_catalog_from_properties(second)
    assert dev.has_recipe(MUG_AMERICANO) is True
    assert dev.has_recipe(MUG_LATTE) is False


def test_a_snapshot_without_profile_recipes_keeps_the_last_answer():
    dev = _seeded(
        {"d087_rec_1_m_americano": _b64(_recipe(1, MUG_AMERICANO, b"\x01\x00\x7e"))}
    )
    dev.seed_catalog_from_properties({"d999_unrelated": "plain text"})
    assert dev.has_recipe(MUG_AMERICANO) is True


def test_an_empty_custom_slot_still_has_a_recipe():
    """Empty custom slots publish a zeroed recipe; ``defined`` tells them apart."""
    dev = _seeded(_snapshot())
    assert dev.has_recipe(CUSTOM_6) is True
    assert CUSTOM_6 not in [
        b.bev_id for b in dev.beverage_catalog(fetch_priority=False)
    ]
