"""
ECAM usage statistics — native ``0xA2`` pages and cloud counters.

Native path (``statistics_source: "native"`` maps): the machine exposes a
sparse ``<id:2B> <u32>`` table through ``0xA2`` paged reads on
``data_request`` / ``data_response``. Paging rules (live-verified):
start at id 0 with ``count = 10``; a page shorter than ``count`` is the
end of the table; a timeout is **never** end-of-table — retry the same
``start_id`` with ``count - 1`` (floor 1).

Cloud path (``statistics_source: "cloud_counters"`` maps — striker
machines without LAN): logical counters resolve through
:data:`CLOUD_COUNTER_CANDIDATES` name lists against the Ayla datapoint
cache, parsed per the reference rules: plain ints pass through, JSON
per-recipe objects sum to a total and keep their breakdown, anything
unparseable becomes ``None`` (unknown — never invented).
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from collections.abc import Mapping
from typing import Any, Iterable

from cremalink.ecam.answers import decode_a2_page

__all__ = [
    "CLOUD_COUNTER_CANDIDATES",
    "CLOUD_COUNTER_PERCENTAGES",
    "CLOUD_COUNTER_USED_UP",
    "DATAPOINT_ONLY_COUNTERS",
    "MEASUREMENT_WATER_LITERS",
    "STAT_LABELS",
    "StatisticEntry",
    "StatisticsReport",
    "candidate_datapoint",
    "counter_breakdown",
    "datapoint_counter_backings",
    "decode_a2_page",
    "interpret",
    "parse_counter_value",
    "parse_water_volume_liters",
    "resolve_cloud_counters",
]


#: Official labels for the A2 sparse ids, verified against the machine's
#: own statistics display (``z7.w$a`` categories / display-match corpus).
#: ``a2_id -> (label, unit)``; unit ``"l"`` means ``value = raw / 2000``
#: (half-millilitres → litres per ``z7.u.a``).
STAT_LABELS: dict[int, tuple[str, str]] = {
    105: ("descales", "count"),
    106: ("water_total", "l"),
    108: ("filters", "count"),
    115: ("milk_cleans", "count"),
    3000: ("total_black", "count"),
    3001: ("total_milk_coffee", "count"),
    3002: ("total_other", "count"),
    3003: ("total_milk_only", "count"),
    3004: ("total_espressos", "count"),
    3005: ("espresso", "count"),
    3006: ("coffee", "count"),
    3007: ("long_coffee", "count"),
    3008: ("doppio", "count"),
    3009: ("americano", "count"),
    3010: ("cappuccino", "count"),
    3011: ("latte_macchiato", "count"),
    3012: ("caffe_latte", "count"),
    3013: ("flat_white", "count"),
    3014: ("espresso_macchiato", "count"),
    3015: ("hot_milk", "count"),
    3016: ("cappuccino_doppio", "count"),
    3017: ("cappuccino_mix", "count"),
    3018: ("hot_water", "count"),
    3019: ("tea", "count"),
    3020: ("coffee_pot", "count"),
    3021: ("choco", "count"),
    3025: ("tea_iced", "count"),
    43010: ("total_beverages", "count"),
}

#: A2 ids reported in litres (raw half-millilitres → ``raw / 2000``).
_WATER_IDS = frozenset(
    stat_id for stat_id, (_, unit) in STAT_LABELS.items() if unit == "l"
)

MEASUREMENT_WATER_LITERS = "water_liters"


@dataclass(frozen=True)
class StatisticEntry:
    """One interpreted A2 statistic."""

    a2_id: int
    raw: int
    label: str | None
    value: int | float
    unit: str | None


@dataclass
class StatisticsReport:
    """Result of one statistics fetch."""

    source: str  # "native" | "cloud_counters"
    entries: dict[int, StatisticEntry] = field(default_factory=dict)
    complete: bool = False
    fetched_at: float = field(default_factory=time.time)
    #: when the cloud last received a statistics datapoint from the machine
    #: (epoch); ``None`` where the transport has no per-datapoint times
    data_updated_at: float | None = None
    #: logical datapoint counters — full set when source is
    #: "cloud_counters"; on native LAN fetches only the
    #: ``DATAPOINT_ONLY_COUNTERS`` subset (no 0xA2 twin) is filled
    cloud_counters: dict[str, int | float | None] = field(default_factory=dict)
    #: per-counter JSON breakdowns (Eletta aggregated counters)
    breakdowns: dict[str, dict] = field(default_factory=dict)


_STATISTICS_DATAPOINT = re.compile(r"^d[57]\d\d_")


def newest_update(updated_at: Mapping[str, float]) -> float | None:
    """Newest cloud update among the statistics datapoints (``d5xx``/``d7xx``)."""
    stamps = [t for name, t in updated_at.items() if _STATISTICS_DATAPOINT.match(name)]
    return max(stamps) if stamps else None


def interpret(
    entries: Iterable[tuple[int, int]],
    *,
    source: str = "native",
    complete: bool = False,
    fetched_at: float | None = None,
) -> StatisticsReport:
    """Fold ``(a2_id, raw)`` pairs into a labelled :class:`StatisticsReport`.

    Unlabeled ids pass through with ``label=None`` — they are real
    machine data, just not display-named.
    """
    report = StatisticsReport(
        source=source,
        complete=complete,
        fetched_at=time.time() if fetched_at is None else fetched_at,
    )
    for a2_id, raw in entries:
        label, unit = STAT_LABELS.get(a2_id, (None, "count"))
        value: int | float = round(raw / 2000, 3) if a2_id in _WATER_IDS else raw
        report.entries[a2_id] = StatisticEntry(
            a2_id=a2_id, raw=raw, label=label, value=value, unit=unit
        )
    return report


# --- Cloud counters path -------------------------------------------------

#: Logical counter → candidate Ayla datapoint names; the first name
#: present on the device wins (Soul ``d700_*`` vs Eletta ``d701_*`` are
#: not the same counters — see the reference integration's const.py).
CLOUD_COUNTER_CANDIDATES: dict[str, list[str]] = {
    # Eletta: the machine's "total coffee" line also counts iced coffees (d733).
    # Other beverages: tea, hot water and coffee pot only; the d702 JSON also
    # carries the milk drinks (counted by ``total_milk_drinks``).
    "total_beverages": [
        "d700_tot_bev_b",
        "d701_tot_bev_b+d733_tot_bev_counters#tot_bev_b_iced",
    ],
    "total_other_beverages": [
        "d702_tot_bev_other#tot_bev_other",
        "d702_tot_bev_other",
    ],
    "total_espresso": ["d704_tot_bev_espressi"],
    # Soul: plain counter; Eletta: milk drinks + milk only from the d702
    # JSON (sum = the machine's "total with hot milk" statistics line).
    "total_milk_drinks": [
        "d701_tot_bev_bw",
        "d702_tot_bev_other#tot_bev_bw,tot_bev_w",
    ],
    "total_milk_only": ["d703_tot_bev_w"],
    "espresso": ["d705_tot_id1_espr"],
    "coffee": ["d706_tot_id2_coffee"],
    "long_coffee": ["d707_tot_id3_long"],
    "doppio": ["d708_tot_id5_doppio_p"],
    "americano": ["d709_id6_americano"],
    "cappuccino": ["d710_tot_id7_capp"],
    "latte_macchiato": ["d711_id8_lattmacc"],
    "caffe_latte": ["d712_id9_cafflatt"],
    "flat_white": ["d713_id10_flatwhite"],
    "espresso_macchiato": ["d714_id11_esprmacc"],
    "hot_milk": ["d715_id12_hotmilk"],
    "cappuccino_doppio": ["d716_id13_cappdoppio_p"],
    "cappuccino_reverse": ["d717_id15_caprev"],
    "hot_water": ["d718_id16_hotwater"],
    "tea": ["d719_id22_tea"],
    "coffee_pot": ["d720_tot_id23_coffee_pot"],
    "cortado": ["d727_id24_cortado"],
    "long_black": ["d728_id25_long_black"],
    "mug_to_go": ["d729_id26_travel_mug"],
    "brew_over_ice": ["d730_tot_id27_brew_over_ice"],
    "grounds_counter": ["d551_cnt_coffee_fondi"],
    "descales": ["d552_cnt_calc_tot"],
    "water_total_quantity": ["d553_water_tot_qty"],
    "filters": ["d554_cnt_filter_tot"],
    "water_filter_quantity": ["d555_water_filter_qty"],
    "descale_status": ["d825_descale_status"],
    "water_hardness": ["d556_water_hardness"],
    "grounds_container_percentage": ["d510_ground_cnt_percentage"],
    "descale_percentage": ["d512_percentage_to_deca"],
    "filter_percentage": ["d513_percentage_usage_fltr"],
    "aborted_beverages": ["d734_tot_bev_usage#bev_abort_cnt"],
    "iced_beverages": [
        "d733_tot_bev_counters#tot_bev_b_iced,tot_bev_bw_iced,"
        "tot_bev_other_iced,tot_bev_w_iced"
    ],
    "cold_brew_beverages": ["d738_cold_brew_bev"],
    # "total with cold milk" statistics line (Eletta, d733 JSON).
    "total_iced_milk_drinks": ["d733_tot_bev_counters#tot_bev_bw_iced,tot_bev_w_iced"],
}

#: Logical counters that are percentages as published by the machine
#: (maintenance levels), not lifetime counts.
CLOUD_COUNTER_PERCENTAGES = frozenset(
    {"grounds_container_percentage", "descale_percentage", "filter_percentage"}
)

#: Maintenance percentages that count *used* upward: 0 right after descaling
#: or a filter change, 100 when it is due. Checked on an ECAM452: the
#: machine's display counts both up with use and drops them to 0 after the
#: maintenance, and ``d513_percentage_usage_fltr`` went from 100 to 0 when the
#: "replace water filter" alarm cleared. Despite its name,
#: ``d512_percentage_to_deca`` is the used part too. How to show them
#: (used or left) is up to the caller. The grounds container percentage is a
#: fill level and not part of this set.
CLOUD_COUNTER_USED_UP = frozenset({"descale_percentage", "filter_percentage"})

#: Logical counters with no native ``0xA2`` twin. On LAN-capable native
#: machines these are the only datapoint counters worth their queue cost
#: — one property GET per machine poll, protocol.md §14.12 — because
#: every other logical counter duplicates an A2 statistic the paging
#: fetch already delivers (beverage counts, descales, water, filters).
#: Live-verified 2026-12-07 on an awake PrimaDonna Soul: the backing
#: per-name GETs answer real values matching the cloud mirror
#: (cloud-properties.md "Maintenance percentages"). In standby the same
#: GETs answer template zeros — callers must not fetch them while the
#: machine sleeps.
#: Trimmed 2026-12-07 to the display-verified maintenance levels plus
#: the descale flag. Each backing costs one machine poll cycle per
#: fetch (protocol.md §14.14 — no batching exists), and the dropped
#: four were not trustworthy enough to show: ``grounds_counter``
#: (d551) decreased week-over-week twice, so it is no lifetime counter
#: and its reset rule is unknown; ``water_filter_quantity`` (d555)
#: read a constant implausible 1 in every observation;
#: ``water_hardness`` (d556) is a static configuration value, not a
#: consumable, and never resolved over LAN. Cloud-counters maps are
#: unaffected — they resolve whatever their datapoint cache already
#: carries at zero machine cost.
DATAPOINT_ONLY_COUNTERS = frozenset(
    {
        "grounds_container_percentage",
        "descale_percentage",
        "filter_percentage",
        "descale_status",
    }
)


#: Grounds count, fetched along as a plausibility check: a used machine
#: never reports 0 here. When it does, the whole family are template zeros
#: (an awake Soul answered 0 for every one of them on 2026-12-26, after
#: 1263 on 2026-12-07) and none of the levels may be trusted.
COUNTER_SENTINEL = "d551_cnt_coffee_fondi"


def datapoint_counter_backings(
    statistics_datapoints: Iterable[str],
) -> dict[str, str]:
    """``{logical: datapoint_name}`` for the :data:`DATAPOINT_ONLY_COUNTERS`
    a machine map backs.

    First present candidate wins, same rule as
    :func:`resolve_cloud_counters`. The result drives both the LAN fetch
    (which names to GET) and entity creation (which logicals exist), so
    the two never disagree.
    """
    names = set(statistics_datapoints)
    out: dict[str, str] = {}
    for logical in sorted(DATAPOINT_ONLY_COUNTERS):
        for candidate in CLOUD_COUNTER_CANDIDATES.get(logical, []):
            name = candidate_datapoint(candidate)
            if name in names:
                out[logical] = name
                break
    return out


def candidate_datapoint(candidate: str) -> str:
    """Datapoint name of a counter candidate.

    A candidate is a datapoint name, optionally followed by ``#key,key``
    to count only those keys of a JSON object datapoint, and optionally
    joined with ``+`` to further parts that are added to the counter (the
    first part names the candidate's datapoint).
    """
    return candidate.split("+", 1)[0].split("#", 1)[0]


def _candidate_keys(candidate: str) -> list[str] | None:
    first = candidate.split("+", 1)[0]
    if "#" not in first:
        return None
    return [k for k in first.split("#", 1)[1].split(",") if k]


def _part_raw(part: str, properties: dict[str, Any]) -> Any:
    """Raw value of one candidate part (``name`` or ``name#key,key``)."""
    name = part.split("#", 1)[0]
    if name not in properties:
        return None
    raw = properties[name]
    if isinstance(raw, dict):
        raw = raw.get("value")
    keys = [k for k in part.split("#", 1)[1].split(",") if k] if "#" in part else None
    return _select_keys(raw, keys) if keys is not None else raw


def _candidate_value(candidate: str, properties: dict[str, Any]) -> int | None:
    """Counter value of a ``+``-joined candidate: the sum of its present parts."""
    total = 0
    found = False
    for part in candidate.split("+"):
        value = parse_counter_value(_part_raw(part, properties))
        if value is not None:
            total += value
            found = True
    return total if found else None


def _select_keys(val: Any, keys: list[str]) -> Any:
    """Restrict a JSON object value to ``keys``; ``None`` if none are there."""
    if val is None or isinstance(val, (int, bool)):
        return None
    val_str = str(val).strip()
    if not _looks_like_json_object(val_str):
        return None
    try:
        data = json.loads(val_str)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    picked = {k: data[k] for k in keys if k in data}
    return json.dumps(picked) if picked else None


#: Logical counters that carry half-millilitres (converted to litres).
_COUNTER_MEASUREMENTS: dict[str, str] = {
    "water_total_quantity": MEASUREMENT_WATER_LITERS,
    "water_filter_quantity": MEASUREMENT_WATER_LITERS,
}


def _looks_like_json_object(val_str: str) -> bool:
    return val_str.startswith("{") and val_str.endswith("}")


def parse_counter_value(val: Any) -> int | None:
    """Return the integer state for a counter value, or ``None``.

    Plain integers pass through; a JSON object is summed over its
    integer sub-values; anything else yields ``None`` (unknown).
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    val_str = str(val).strip()
    if _looks_like_json_object(val_str):
        try:
            data = json.loads(val_str)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        total = 0
        for sub in data.values():
            try:
                total += int(sub)
            except (ValueError, TypeError):
                pass
        return total
    try:
        return int(val_str)
    except (TypeError, ValueError):
        return None


def counter_breakdown(val: Any) -> dict | None:
    """Return the per-recipe JSON breakdown of a counter, else ``None``."""
    if not val or isinstance(val, (int, bool)):
        return None
    val_str = str(val).strip()
    if _looks_like_json_object(val_str):
        try:
            data = json.loads(val_str)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None
    return None


def parse_water_volume_liters(val: Any) -> float | None:
    """Convert a water counter (half-millilitres, ``raw / 2000``) to litres.

    Same unit as the app's LAN statistics (``STAT_LABELS`` unit ``l``);
    checked on an Eletta Explore: raw 1782545 = 891 l on its display.
    """
    raw = parse_counter_value(val)
    if raw is None:
        return None
    return round(raw / 2000, 3)


def resolve_cloud_counters(properties: dict[str, Any]) -> dict[str, int | float | None]:
    """Resolve logical counters against the property/dp cache.

    ``properties`` maps datapoint name → value (or a ``{"value": …}``
    wrapper). First present candidate wins; absent candidates produce no
    key — an unresolved counter is "absent", not ``None`` (FR-016d).
    """
    out: dict[str, int | float | None] = {}
    for logical, candidates in CLOUD_COUNTER_CANDIDATES.items():
        present = [c for c in candidates if candidate_datapoint(c) in properties]
        for position, candidate in enumerate(present):
            if "+" in candidate:
                value: int | float | None = _candidate_value(candidate, properties)
            else:
                raw = _part_raw(candidate, properties)
                if _COUNTER_MEASUREMENTS.get(logical) == MEASUREMENT_WATER_LITERS:
                    value = parse_water_volume_liters(raw)
                else:
                    value = parse_counter_value(raw)
            # A keyed candidate whose keys are missing (plain-int datapoint on
            # another model) falls through to the next present candidate.
            if value is None and position < len(present) - 1:
                continue
            out[logical] = value
            break
    return out


def resolve_cloud_breakdowns(properties: dict[str, Any]) -> dict[str, dict]:
    """Per-counter JSON breakdowns, keyed by logical counter."""
    out: dict[str, dict] = {}
    for logical, candidates in CLOUD_COUNTER_CANDIDATES.items():
        for candidate in candidates:
            name = candidate_datapoint(candidate)
            if name not in properties:
                continue
            raw = properties[name]
            if isinstance(raw, dict):
                raw = raw.get("value")
            keys = _candidate_keys(candidate)
            if keys is not None:
                raw = _select_keys(raw, keys)
            breakdown = counter_breakdown(raw)
            if breakdown is not None:
                out[logical] = breakdown
            break
    return out
