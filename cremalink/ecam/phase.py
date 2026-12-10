"""What the machine is doing while a drink is made, from its monitor status and action.

Strictly speaking the status byte names the function that is going on and the action byte the
step inside it: the machine keeps the status ``ready`` (7) while it makes coffee, and only the
action says what it does. What an action means is only known per model, so the table comes from
the device map (``monitor_profile.drink_phases``). A model without one has no phases.

ECAM452: coffee runs through the actions 4 → 6 → [8] → [9] → [10] → 11 → 13 → 14, then the action
is 0 again. Hot water and tea keep status 11 with the actions 2 → 3 → 4 → 6. A milk drink starts
with status 10 and the actions 1 → 4 → 7 or 9, its coffee follows as above. Status 7 with action 7
and status 10 with action 2 come from the app and were not seen yet, nor were cold drinks.

ECAM610: hot coffee runs through the actions 4 → 6 → 11 → 6 → 11 → 13 → 14, then 0. Its table
only has these; other actions and milk, hot water, steam, chocolate and cold drinks are not known.

The names follow the texts the app shows (grinding, heating water, pre-infusion, dispensing ...).
The app has no text for 6, 9 and 10, so they are ``preparing``. ``dispensing`` is the app's
delivery state: it can start before the percent does, so it does not prove that something is
flowing already. Where the app decides by the drink (the water part of an Americano) there is no
phase.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: Every phase key a device map can use.
PHASES = (
    "grinding",
    "heating_water",
    "pre_infusion",
    "preparing",
    "dispensing",
    "dispensing_milk",
    "hot_water",
    "steam",
    "finished",
)

#: ``{status: {action: phase}}``; the action ``None`` stands for every other action.
PhaseTable = dict[int, dict[int | None, str]]


def phase_table(data: Mapping[str, Mapping[str, Any]] | None) -> PhaseTable:
    """A device map's ``drink_phases`` as a lookup table.

    ``{"7": {"4": "grinding"}, "11": {"default": "hot_water"}}``: status, then
    action, ``default`` for every other action. Raises ``ValueError`` for a
    phase that is not in ``PHASES``.
    """
    table: PhaseTable = {}
    for status, actions in (data or {}).items():
        table[int(status)] = row = {}
        for action, phase in actions.items():
            if phase not in PHASES:
                raise ValueError(f"drink_phases: unknown phase {phase!r}")
            row[None if action == "default" else int(action)] = phase
    return table


def drink_phase(
    table: PhaseTable, status: int | None, action: int | None
) -> str | None:
    """The phase of the drink being made, or ``None`` when no drink is being made.

    Also ``None`` for statuses that name themselves (standby, waking up, rinsing,
    descaling ...) and for an action the table does not know.
    """
    if status is None or action is None:
        return None
    actions = table.get(status, {})
    return actions.get(action, actions.get(None))
