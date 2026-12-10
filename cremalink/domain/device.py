"""
This module defines the core `Device` class, which represents a physical coffee
machine. It serves as the primary high-level interface for interacting with a
device, abstracting away the underlying transport and command details.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from base64 import b64decode, b64encode
from datetime import datetime
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from cremalink.core.binary import hex_to_signed_decimal, signed_decimal_to_hex
from cremalink.devices import device_map
from cremalink.ecam import answers as ecam_answers
from cremalink.ecam import builder as ecam_builder
from cremalink.ecam import catalog as ecam_catalog
from cremalink.ecam import machine_profiles as ecam_profiles_mod
from cremalink.ecam import params as ecam_params
from cremalink.ecam import profiles as ecam_profile_parser
from cremalink.ecam import settings as ecam_settings
from cremalink.ecam import statistics as ecam_statistics
from cremalink.ecam.monitor_bits import BitDef, switch_bits
from cremalink.ecam.session import SessionGate
from cremalink.local_server_app.logging import log_event
from cremalink.parsing.monitor.frame import MonitorFrame
from cremalink.parsing.monitor.model import MonitorSnapshot
from cremalink.parsing.monitor.profile import MonitorProfile
from cremalink.parsing.monitor.view import MonitorView
from cremalink.transports.base import DeviceTransport

logger = logging.getLogger(__name__)


def _note_updated_at(
    target: dict[str, float] | None, name: str, prop: Mapping[str, Any]
) -> None:
    """Record a datapoint's cloud ``data_updated_at`` (ISO-8601) as epoch."""
    stamp = prop.get("data_updated_at")
    if target is None or not isinstance(stamp, str):
        return
    try:
        target[name] = datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        pass


#: Custom recipe slot N (1-6) is beverage id 229 + N (0xE6-0xEB).
_CUSTOM_SLOT_BASE = 229

#: Monitor ``status`` enum names of the standby family (device-map enums).
_STANDBY_STATUS_NAMES = frozenset(
    {"in_standby", "going_to_sleep", "sleeping", "deep_sleep"}
)


class MachineStandbyError(RuntimeError):
    """The requested operation needs a machine that is switched on."""


APP_ID_HEX = "C0FFEEEE"


def _checked_monitor_bits(policy: Any) -> dict[str, Any]:
    """A device map's ``monitor_bits``; a bad ``switch_names`` fails here, at load."""
    policy = dict(policy or {})
    switch_bits(policy.get("switch_names"))
    return policy


@dataclass(frozen=True)
class RecipeParams:
    """Effective brew parameters for one ``(profile_slot, beverage_id)``.

    ``values`` are raw machine units per param id — parsed from the live
    ``0xA6`` recipe blob (``source="profile"``) or the ``0xB0`` descriptor
    defaults when the read fails (``source="default"``; a stored
    command-map ``recipe`` hex also counts as a non-live default).
    ``bounds`` are the ``0xB0`` ``(min, def, max)`` triples. ``bean_slot``
    names the detected BeanAdapt slot whose ``bs_recipe`` datapoint fed
    the values for bean-system beverages (research.md R10).
    """

    profile_slot: int
    beverage_id: int
    values: dict[int, int]
    source: Literal["profile", "default"]
    bounds: dict[int, tuple[int, int, int]]
    bean_slot: int | None = None

    @property
    def index_length(self) -> int | None:
        """Stored ``INDEX_LENGTH(27)``, when the recipe carries it.

        The WiFi-side Coffee Link classification treats value ``4`` on a
        standard profile recipe as modified/"My Recipe"; values below 4
        are the normal preset indices. This is only the machine
        fact — callers decide how to present it (protocol.md §14.13).
        """
        return self.values.get(ecam_params.TAG_INDEX_LENGTH)


@dataclass(frozen=True)
class BeanSystem:
    """One configured BeanAdapt slot (``d25X_beansystem_N`` ``ba f0`` blob).

    ``slot`` is the bean-system index (1–6; slot 0 is the BeanAdapt
    ON/OFF feature flag, not a bean). ``name`` is the user-assigned bean
    name (UTF-16BE at ``[5..44]``, zero-stripped — DECODED ``G0``/
    ``loadBeanSystems``); ``selected`` marks the machine's currently
    selected bean (flag byte, research.md R10 / protocol.md §11).
    """

    slot: int
    name: str
    selected: bool


def _load_device_map(device_map_path: str | None) -> dict[str, Any]:
    """Loads a JSON device map from the given file path."""
    if not device_map_path:
        return {}
    with open(device_map_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def _encode_command(hex_command: str, app_id: str | None = None) -> str:
    """
    Encodes a hexadecimal command string into the base64 format expected by the device.
    It prepends the command bytes with a current timestamp.
    """
    head = bytearray.fromhex(hex_command)
    timestamp = bytearray.fromhex(hex(int(time.time()))[2:])
    app_id_bytes = bytearray.fromhex(app_id) if app_id else b""
    return b64encode(head + timestamp + app_id_bytes).decode("utf-8")


@dataclass
class Device:
    """
    Represents a coffee machine, providing methods to control and monitor it.

    This class holds the device's state (e.g., IP, model) and uses a `DeviceTransport`
    object to handle the actual communication. Device-specific capabilities are
    loaded from a "device map" file.

    Attributes:
        transport: The transport object responsible for communication.
        dsn: Device Serial Number.
        model: The model identifier of the device.
        nickname: A user-defined name for the device.
        ip: The local IP address of the device.
        lan_key: The key used for LAN-based authentication.
        scheme: The communication scheme (e.g., 'http', 'mqtt').
        is_online: Boolean indicating if the device is currently reachable.
        last_seen: Timestamp of the last communication.
        firmware: The device's firmware version.
        serial: The device's serial number.
        coffee_count: The total number of coffees made.
        command_map: A mapping of command aliases to their hex codes.
        property_map: A mapping of property aliases to their technical names.
        monitor_profile: Configuration for parsing monitor data.
        extra: A dictionary for any other miscellaneous data.
    """

    transport: DeviceTransport
    dsn: str | None = None
    model: str | None = None
    nickname: str | None = None
    ip: str | None = None
    lan_key: str | None = None
    scheme: str | None = None
    is_online: bool | None = None
    last_seen: str | None = None
    firmware: str | None = None
    serial: str | None = None
    coffee_count: int | None = None
    command_map: dict[str, Any] = field(default_factory=dict)
    property_map: dict[str, Any] = field(default_factory=dict)
    monitor_profile: MonitorProfile = field(default_factory=MonitorProfile)
    extra: dict[str, Any] = field(default_factory=dict)
    # --- ECAM protocol metadata (populated from the device map) ---
    machine_profile: ecam_profiles_mod.MachineProfile | None = None
    n_profiles: int = 1
    capabilities: dict[str, Any] = field(default_factory=dict)
    #: How many levels of a writable setting the model offers (map key
    #: ``setting_levels``, e.g. ``{"temperature": 3}``); unlisted settings
    #: offer their ``default_levels`` (or every option).
    setting_levels: dict[str, int] = field(default_factory=dict)
    statistics_source: str = "native"
    statistics_datapoints: list[str] = field(default_factory=list)
    settings_datapoints: list[str] = field(default_factory=list)
    catalog_datapoints: list[str] = field(default_factory=list)
    #: Per-model monitor-bit policy from the device map: ``exclude`` (bits the
    #: model does not have), ``disabled_by_default`` (bits that may exist
    #: but are unverified) and ``switch_names`` (switch bits that mean
    #: something else on this model, ``{bit: key}``; ``exclude`` and
    #: ``disabled_by_default`` may still list the documented key of such a
    #: bit). Empty = every documented bit applies as documented.
    monitor_bits: dict[str, Any] = field(default_factory=dict)
    model_ref: dict[str, Any] = field(default_factory=dict)
    #: Display name from the device map (``model_name`` key) — e.g.
    #: "PrimaDonna Soul". ``None`` for maps that do not name the model.
    model_name: str | None = None
    # Recipe index -> beverage id, in machine order (verified Soul table).
    recipe_beverage_order: list[int] = field(default_factory=list)
    # Tunables for the data_response mailbox polling loop.
    response_timeout: float = 8.0
    response_poll: float = 0.25
    #: Post-write confirmation window — longer than ``response_timeout``
    #: because the machine can commit ``0x90`` writes sluggishly under
    #: load (the app's own re-read waits ~2 s; we budget generously and
    #: poll the republished property meanwhile). Over the cloud the
    #: republished value of a committed write took up to ~21 s to show
    #: (ECAM452), so a shorter window reported accepted writes as failed
    #: and resent them. A confirmed write still returns as soon as seen.
    write_confirm_seconds: float = 45.0
    #: Recipe-save confirmation window. Live Soul saves republished the
    #: backing recipe in ~2 s; §14.11 treats no write republish within
    #: ~10 s as a degraded session rather than eventual commit.
    recipe_save_confirm_seconds: float = 10.0
    # Internal per-device session/response state (never shared).
    _session_gate: SessionGate | None = field(default=None, init=False, repr=False)
    # Last 0xA9-acknowledged profile index (0 = none acked yet).
    current_profile: int = field(default=0, init=False)
    #: Min seconds between param-0x03EE current-profile reads — callers
    #: may hook this to a ~1 s monitor cycle, far too chatty for a
    #: register that only changes on a profile switch.
    profile_poll_seconds: float = 30.0
    _profile_polled_at: float = field(default=0.0, init=False, repr=False)
    #: Last datapoint generation seen on the LAN server — lets
    #: ``_wait_datapoint`` block server-side instead of polling
    #: ``get_property`` into 404s while a republish is in flight.
    _wait_seq: int = field(default=-1, init=False, repr=False)
    #: Lazy recipe-catalogue state (protocol.md §13 + §14.12, research.md
    #: R11). The app never reads recipes from the machine one by one — its
    #: property store is filled by a single cloud ``properties.json``
    #: fetch. Over LAN the machine answers no bulk GET, and every named
    #: GET costs one ~1.3 s slot on the one-payload-per-poll lane, so a
    #: full ``read_catalog`` sweep (~211 GETs ≈ 5 min of lane time) is
    #: never done automatically. Instead: the recipe list is static (the
    #: app's model table, zero requests); a recipe's factory ``0xB0``
    #: bounds are fetched with ONE GET on first use and cached for the
    #: process lifetime (factory constants); the per-profile priority
    #: list costs one GET per profile. Failed/empty reads are not cached.
    _declared_cache: ecam_catalog.RecipeCatalogue | None = field(
        default=None, init=False, repr=False
    )
    _descriptor_cache: dict[int, dict[int, tuple[int, int, int]]] = field(
        default_factory=dict, init=False, repr=False
    )
    _priority_cache: dict[int, list[int]] = field(
        default_factory=dict, init=False, repr=False
    )
    #: ``(profile, beverage) -> datapoint`` of the profile recipes, indexed
    #: from a cloud snapshot by blob content (striker names such as
    #: ``d102_rec_2_espresso`` follow no formula). Names only, never values.
    _recipe_datapoints: dict[tuple[int, int], str] = field(
        default_factory=dict, init=False, repr=False
    )
    #: Beverage ids of the profile recipes (any profile) in the latest
    #: snapshot that had any; replaced as a whole so ``has_recipe`` reads it
    #: without the fetch lock. ``None`` until such a snapshot was seeded.
    _recipe_beverage_ids: frozenset[int] | None = field(
        default=None, init=False, repr=False
    )
    #: Beverages a cloud snapshot showed beyond the model table (cold brew)
    #: plus the custom slots with their ``defined`` state, merged into
    #: ``beverage_catalog``.
    _seeded_beverages: dict[int, ecam_catalog.Beverage] = field(
        default_factory=dict, init=False, repr=False
    )
    #: Custom recipe names by beverage id (``0xE6``–``0xEB``) from a cloud
    #: snapshot's ``aa f0`` blobs.
    _custom_names: dict[int, str] = field(default_factory=dict, init=False, repr=False)
    #: Profile -> favourite beverage ids (``0xAC``), from a cloud snapshot.
    _favorite_cache: dict[int, list[int]] = field(
        default_factory=dict, init=False, repr=False
    )
    _fetch_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False
    )
    #: Offline-breaker state — see ``_mark_unreachable``. A dead or
    #: standby machine fails every upstream POST; while marked
    #: unreachable those POSTs (and the wait loops behind them) are
    #: skipped so callers don't burn executor threads in timeouts.
    _unreachable_until: float = field(default=0.0, init=False, repr=False)
    _unreachable_backoff: float = field(default=0.0, init=False, repr=False)
    #: App-id registration (``app_device_connected``, striker machines):
    #: the machine drops a registration ~300 s after the last refresh, so
    #: a registration older than this is renewed instead of refreshed.
    app_id_refresh_seconds: float = 240.0
    #: How long to wait for the machine to confirm a registration, and the
    #: spacing of the checks while waiting (the app checks once after a few
    #: seconds; a few spaced reads keep the request count low).
    app_id_confirm_seconds: float = 10.0
    app_id_confirm_poll: float = 3.0
    #: Longer wait while the cloud shows nobody registered (``0``): the
    #: confirmation can miss a 10 s window there. The registration is sent
    #: once more after half the time in case the first one got lost. After
    #: such a wait failed, the next ones are short again for a minute, so
    #: several callers in a row don't add up long waits on a dead machine.
    app_id_confirm_unregistered_seconds: float = 25.0
    _app_id_long_wait_failed_at: float = field(default=0.0, init=False, repr=False)
    #: Shorter wait when the cloud already shows our id: a machine that
    #: still holds it republishes nothing, so the wait only costs time
    #: (seen live: no answer within 10 s). Real confirmations took 3–5 s.
    app_id_confirm_own_seconds: float = 5.0
    # Unix time of the last registration/refresh this instance sent for a
    # registration it saw confirmed (0 = none).
    _app_id_refreshed_at: float = field(default=0.0, init=False, repr=False)
    #: Inside the refresh window an explicit refresh frame is sent at most
    #: this often; every frame carrying our id extends the registration too
    #: (a command sent with an app's id kept that registration alive).
    app_id_refresh_min_seconds: float = 60.0
    _app_id_last_refresh_frame: float = field(default=0.0, init=False, repr=False)
    #: ``keep_registration_alive`` acts once the last registration/refresh is
    #: older than this. Nothing confirms a renewal, so one may get lost: with
    #: a call every 30 s the next one still goes out before the ~300 s are up
    #: (at the app's 140 s it would be due right at the limit).
    app_id_keepalive_seconds: float = 120.0
    # Unix time ``keep_registration_alive`` last looked at the registration.
    _app_id_keepalive_checked_at: float = field(default=0.0, init=False, repr=False)
    # Serialises registration and session announces: Home Assistant runs
    # several executor jobs at once on setup, and each one used to register.
    _app_id_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False, compare=False
    )

    @classmethod
    def from_map(
        cls,
        transport: DeviceTransport,
        device_map_path: str | None = None,
        *,
        event_logger: logging.Logger | None = None,
        **kwargs,
    ) -> Device:
        """
        Factory method to create a Device instance with a loaded device map.

        If `device_map_path` is not provided, it attempts to find one using the
        device's model.

        Args:
            transport: The communication transport to use.
            device_map_path: Optional path to the device map JSON file.
            **kwargs: Additional attributes to set on the Device instance.

        Returns:
            A configured Device instance.
        """
        if not device_map_path:
            device_map_path = device_map(cls.model) if cls.model else None

        map_data = _load_device_map(device_map_path)

        support = map_data.get("support", {})
        transport_name = transport.__class__.__name__
        warning_logger = event_logger or logger

        if (
            transport_name == "CloudTransport"
            and support.get("cloud") is False
            or transport_name == "LocalTransport"
            and support.get("local") is False
        ):
            log_event(
                warning_logger,
                "device_map_transport_unsupported",
                {"transport": transport_name},
                level=logging.WARNING,
            )

        command_map = (
            map_data.get("command_map", {}) if isinstance(map_data, dict) else {}
        )
        property_map = (
            map_data.get("property_map", {}) if isinstance(map_data, dict) else {}
        )
        monitor_profile_data = (
            map_data.get("monitor_profile", {}) if isinstance(map_data, dict) else {}
        )
        monitor_profile = MonitorProfile.from_dict(monitor_profile_data)
        machine_profile = ecam_profiles_mod.profile_from_map(
            map_data, logger_=warning_logger
        )

        # If the transport supports it, pass the mappings to it.
        if hasattr(transport, "set_mappings"):
            try:
                transport.set_mappings(command_map, property_map)
            except (OSError, ValueError, RuntimeError) as err:
                log_event(
                    warning_logger,
                    "transport_set_mappings_failed",
                    {"error_type": type(err).__name__},
                    level=logging.DEBUG,
                )

        return cls(
            transport=transport,
            command_map=command_map,
            property_map=property_map,
            monitor_profile=monitor_profile,
            machine_profile=machine_profile,
            n_profiles=int(map_data.get("n_profiles") or 1),
            capabilities=map_data.get("capabilities") or {},
            setting_levels={
                key: int(count)
                for key, count in (map_data.get("setting_levels") or {}).items()
            },
            statistics_source=map_data.get("statistics_source") or "native",
            statistics_datapoints=list(map_data.get("statistics_datapoints") or []),
            settings_datapoints=list(map_data.get("settings_datapoints") or []),
            catalog_datapoints=list(map_data.get("catalog_datapoints") or []),
            monitor_bits=_checked_monitor_bits(map_data.get("monitor_bits")),
            model_ref=map_data.get("model_ref") or {},
            model_name=map_data.get("model_name"),
            recipe_beverage_order=list(map_data.get("recipe_beverage_order") or []),
            **kwargs,
        )

    # --- Transport delegations ---
    def configure(self) -> None:
        """Configures the underlying transport."""
        self.transport.configure()

    def send_command(self, command: str) -> Any:
        """
        Encodes and sends a raw hex command to the device via the transport.

        Args:
            command: The hex command string to send.

        Returns:
            The response from the transport.
        """
        if self.property_map.get("app_id", None):
            app_id_hex = self._ensure_app_id()
            if not app_id_hex:
                raise ConnectionError("Could not set app_id, so cannot send command.")
            encoded = _encode_command(command, app_id_hex)
        else:
            encoded = _encode_command(command)

        return self._upstream_call(self.transport.send_command, encoded)

    def refresh_monitor(self) -> Any:
        """Requests a refresh of the device's monitoring data."""
        return self._upstream_call(self.transport.refresh_monitor)

    def keep_registration_alive(self) -> None:
        """Keep our app-id registration alive between commands.

        The machine drops a registration ~300 s after the last frame with its
        id, and reading the monitor does not extend it. The next command then
        has to register first and wait for the machine. Call this every 30 s
        or so (e.g. on every poll) while the machine is awake and in use: it
        renews the registration before it lapses, or registers when there is
        none.

        While another app's id is shown, or the id cannot be read, nothing is
        sent. The other way round the De'Longhi app cannot connect while ours
        is kept alive, so stop calling it when nobody uses the machine.

        Does nothing on machines without an app-id registration. When it has
        to register it blocks like a command does, and commands sent meanwhile
        wait for it. Errors are only logged; the next command registers as
        usual.
        """
        if not self.property_map.get("app_id"):
            return
        if not self._app_id_lock.acquire(blocking=False):
            return  # a command is taking care of the registration right now
        try:
            self._keep_registration_alive_locked()
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("registration keep-alive failed: %s", err)
        finally:
            self._app_id_lock.release()

    def _keep_registration_alive_locked(self) -> None:
        now = time.time()
        age = now - self._app_id_refreshed_at
        if age < self.app_id_keepalive_seconds:
            return
        # Without a registration of ours, look at most once a minute.
        if now - self._app_id_keepalive_checked_at < self.app_id_refresh_min_seconds:
            return
        self._app_id_keepalive_checked_at = now
        own = hex_to_signed_decimal(APP_ID_HEX)
        value, _ = self._app_id_property()
        if value not in ("0", own):
            logger.debug("app_id is %s; keep-alive skipped", value)
            return
        if value == own and age < self.app_id_refresh_seconds:
            # The cloud can keep showing our id after the machine dropped it,
            # and the machine ignores a refresh then. Registering as well
            # brings such a registration back.
            self._register_app_id(APP_ID_HEX)
            self._refresh_app_id()
            self._app_id_refreshed_at = self._app_id_last_refresh_frame = time.time()
            return
        self._ensure_app_id_locked()

    def get_properties(self) -> Any:
        """Fetches all available properties from the device."""
        return self.transport.get_properties()

    def get_property_aliases(self) -> list[str]:
        """Returns a list of all available property aliases from the device map."""
        return list(self.property_map.keys())

    def get_property(self, name: str) -> Any:
        """
        Fetches a single property by its alias or technical name.

        Args:
            name: The alias or name of the property to fetch.

        Returns:
            The value of the requested property.
        """
        actual_name = self.resolve_property(name, default=name)
        return self.transport.get_property(actual_name)

    def firmware_info(self) -> dict[str, str]:
        """Firmware versions — machine datapoint plus cloud module data.

        ``machine``: the machine's own firmware (``software_version``
        datapoint, e.g. ``Striker_cb_demo 1.1.0 Oct 18 2022``);
        ``wifi_module`` and ``wifi_module_updated_at``: the Wi-Fi module's
        firmware and when the cloud last updated it (cloud transport only).
        Keys whose value is unknown are left out.

        On LAN the datapoint lands in the server's property store only
        after the machine republishes it, so a miss triggers one
        ``request_property`` round-trip — verified: the Soul answers a
        ``software_version`` GET with the same string the cloud mirrors
        (protocol.md §14.7, captures/lan_software_version.json). Cloud
        transports cannot request properties and read the store only.
        """
        info: dict[str, str] = {}
        firmware_name = self.property_map.get("software_version", "software_version")
        try:
            value = self._entry_value(self.transport.get_property(firmware_name))
        except (OSError, ValueError, RuntimeError, NotImplementedError) as err:
            logger.debug("software_version not readable: %s", err)
            value = None
        if value is None:
            value = self._collect_named_properties([firmware_name], settle=3.0).get(
                firmware_name
            )
        if isinstance(value, str) and value.strip():
            info["machine"] = " ".join(value.split())
        for key, attr in (
            ("wifi_module", "sw_version"),
            ("wifi_module_updated_at", "module_updated_at"),
        ):
            extra = getattr(self.transport, attr, None)
            if isinstance(extra, str) and extra.strip():
                info[key] = extra.strip()
        return info

    def health(self) -> Any:
        """Checks the health of the device connection."""
        return self.transport.health()

    # --- Command map helpers ---
    def do(self, drink_name: str) -> Any:
        """
        Executes a command by its friendly name (e.g., 'espresso').

        Map entries are decoded fields, not captured frames:

        * ``power`` (``standby``/``wake``/``session_refresh``) builds via
          ``build_power``.
        * ``beverage_id`` entries build via ``build_brew``. With a
          ``recipe_datapoint`` the recipe is fetched live from the
          machine's republished profile-scoped property (``0xA6``) and the
          brew fails closed if it is unavailable; entries without one use
          their stored ``recipe`` hex (models with no recipe catalogue),
          and a recipe-less stop frame uses the default recipe.
        * Entries holding only a raw ``command`` hex are sent verbatim.

        Built frames go through the session gate.

        Args:
            drink_name: The name of the command to execute, as defined in the command_map.

        Returns:
            The response from the transport.

        Raises:
            ValueError: If the command name is not found in the device map.
            ConnectionError: If no recipe is available for a brew entry.
        """
        key = drink_name.lower().strip()
        entry = self.command_map.get(key)
        if not entry:
            raise ValueError(f"Command '{key}' not implemented; check device_map.")
        if "power" in entry:
            kind = ecam_builder.PowerCommand[str(entry["power"]).upper()]
            return self._send_gated(ecam_builder.build_power(kind, self._profile()))
        if "beverage_id" not in entry:
            hex_command = entry.get("command")
            if not hex_command:
                raise ValueError(f"Command '{key}' not implemented; check device_map.")
            return self.send_command(hex_command)
        beverage_id = int(entry["beverage_id"])
        action = int(entry.get("action", ecam_builder.BrewAction.START))
        entry_slot = int(entry.get("profile_slot", 1))
        slot = self.current_profile or entry_slot
        recipe = None
        datapoint = entry.get("recipe_datapoint")
        if datapoint:
            recipe = self._fetch_profile_recipe(
                slot, beverage_id, datapoint=datapoint if slot == entry_slot else None
            )
        elif entry.get("recipe") is not None:
            recipe = bytes.fromhex(entry["recipe"])
        elif action == ecam_builder.BrewAction.STOP:
            recipe = ecam_builder.DEFAULT_RECIPE
        if recipe is None:
            raise ConnectionError(
                f"no recipe available for '{key}' "
                f"(profile={slot}, beverage={beverage_id})"
            )
        frame = ecam_builder.build_brew(
            beverage_id,
            action,
            recipe,
            self._profile(),
            profile_slot=slot,
            accessory=int(entry.get("accessory", 0)),
        )
        return self._send_gated(frame)

    def get_commands(self) -> list[str]:
        """Returns a list of all available command names from the device map."""
        return list(self.command_map.keys())

    # --- Property map helpers ---
    def resolve_property(self, alias: str, default: str | None = None) -> str:
        """
        Translates a property alias to its technical name using the property_map.

        Args:
            alias: The property alias to resolve.
            default: A default value to return if the alias is not found.

        Returns:
            The resolved technical name, or the alias/default if not found.
        """
        return self.property_map.get(alias, default or alias)

    # --- Monitor helpers ---
    def get_monitor_snapshot(self) -> MonitorSnapshot:
        """
        Retrieves the latest raw monitoring data from the transport.
        """
        return self.transport.get_monitor()

    @property
    def switch_bits(self) -> dict[int, BitDef]:
        """This model's switch bits: the documented ones with its own names applied."""
        return switch_bits(self.monitor_bits.get("switch_names"))

    def get_monitor(self) -> MonitorView:
        """
        Retrieves and parses monitoring data into a structured, human-readable view.

        Returns:
            A `MonitorView` instance containing parsed status information.
        """
        snapshot = self.get_monitor_snapshot()
        return MonitorView(
            snapshot=snapshot,
            profile=self.monitor_profile,
            switch_bits=self.switch_bits,
        )

    def get_monitor_frame(self) -> MonitorFrame | None:
        """
        Decodes the raw monitor data into a `MonitorFrame` for low-level analysis.

        Returns:
            A `MonitorFrame` if decoding is successful, otherwise None.
        """
        snapshot = self.get_monitor_snapshot()
        if not snapshot.raw_b64:
            return None
        try:
            return MonitorFrame.from_b64(snapshot.raw_b64)
        except (ValueError, TypeError):
            return None

    def _ensure_app_id(self) -> str | None:
        with self._app_id_lock:
            return self._ensure_app_id_locked()

    def _ensure_app_id_locked(self) -> str | None:
        """Return the app id to send with, registering our own when needed.

        The cloud copy of ``app_id`` cannot prove a live registration. When
        the machine drops a registration but its reset to ``0`` never
        reaches the cloud (seen during a cloud outage), the property keeps
        showing our id for hours. Trusting it and only refreshing leaves
        every later command ignored until another app registers.

        So only a registration this instance saw confirmed, and refreshed
        within ``app_id_refresh_seconds``, is refreshed. Anything else
        registers again and waits for the machine to confirm. Without a
        confirmation, an id held by another app is used as before;
        otherwise ``None`` is returned and callers raise.
        """
        own = hex_to_signed_decimal(APP_ID_HEX)
        value, _ = self._app_id_property()
        now = time.time()
        if (
            value == own
            and self._app_id_refreshed_at
            and now - self._app_id_refreshed_at < self.app_id_refresh_seconds
        ):
            if now - self._app_id_last_refresh_frame >= self.app_id_refresh_min_seconds:
                self._refresh_app_id()
                self._app_id_last_refresh_frame = now
            # The frame that follows carries our id and extends the
            # registration as well.
            self._app_id_refreshed_at = now
            return APP_ID_HEX

        self._app_id_refreshed_at = 0.0
        long_wait = (
            value == "0"
            and now - self._app_id_long_wait_failed_at
            >= self.app_id_refresh_min_seconds
        )
        if value == own:
            timeout = self.app_id_confirm_own_seconds
        elif long_wait:
            timeout = self.app_id_confirm_unregistered_seconds
        else:
            timeout = self.app_id_confirm_seconds
        if self._register_and_confirm(timeout, resend=long_wait):
            self._app_id_refreshed_at = self._app_id_last_refresh_frame = time.time()
            return APP_ID_HEX

        value, _ = self._app_id_property()
        if value == own:
            # The machine still holds our id and republishes nothing for an
            # unchanged value (e.g. after a restart of this process). The
            # registration was renewed anyway; use our id.
            logger.info("app id registration renewed without machine echo")
            self._app_id_refreshed_at = self._app_id_last_refresh_frame = time.time()
            return APP_ID_HEX
        if long_wait:
            self._app_id_long_wait_failed_at = time.time()
        if isinstance(value, str) and value != "0":
            try:
                foreign = signed_decimal_to_hex(value)
            except ValueError:
                return None
            logger.warning(
                "app id registration not confirmed; another app holds the "
                "machine, sending with its id"
            )
            return foreign
        logger.warning("app id registration not confirmed by the machine")
        return None

    def _register_and_confirm(self, timeout: float, *, resend: bool = False) -> bool:
        """Register our app id and wait up to ``timeout`` s for the machine.

        Confirmed once ``app_id`` shows our id and either it changed to our
        id, or it or the monitor property was republished after the
        registration (the machine answers a registration with a fresh
        monitor frame within seconds). Transports without timestamps (LAN
        returns bare values) can only confirm through the value change.
        ``resend`` sends the registration once more at the first check after
        half the time.
        """
        own = hex_to_signed_decimal(APP_ID_HEX)
        monitor = self.resolve_property("monitor", "monitor")
        value_seen, app_id_seen = self._app_id_property()
        monitor_seen = self._property_updated_at(monitor)
        self._register_app_id(APP_ID_HEX)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._machine_reachable():
                return False
            if resend and remaining <= timeout / 2:
                resend = False
                try:
                    self._register_app_id(APP_ID_HEX)
                except (OSError, ValueError, RuntimeError) as err:
                    # The first one may still be confirmed: keep waiting,
                    # unless the failure marked the machine unreachable.
                    logger.debug("re-sending the registration failed: %s", err)
            time.sleep(min(self.app_id_confirm_poll, remaining))
            value, app_id_updated = self._app_id_property()
            if value != own:
                continue
            if value_seen != own or (
                app_id_updated is not None and app_id_updated != app_id_seen
            ):
                return True
            monitor_updated = self._property_updated_at(monitor)
            if monitor_updated is not None and monitor_updated != monitor_seen:
                return True

    def _property_entry(self, name: str) -> dict[str, Any] | None:
        """The property as a dict (``value``, ``data_updated_at``) or None.

        The cloud returns the property dict; the LAN transport returns the
        bare value, which is wrapped without a timestamp.
        """
        try:
            entry = self.get_property(name)
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("get_property(%s) failed: %s", name, err)
            return None
        while isinstance(entry, dict) and isinstance(entry.get("property"), dict):
            entry = entry["property"]
        if entry is None:
            return None
        return entry if isinstance(entry, dict) else {"value": entry}

    def _app_id_property(self) -> tuple[Any, Any]:
        """``(value, data_updated_at)`` of the ``app_id`` property."""
        entry = self._property_entry(self.property_map.get("app_id", "app_id"))
        if entry is None:
            return None, None
        return entry.get("value"), entry.get("data_updated_at")

    def _property_updated_at(self, name: str) -> Any:
        entry = self._property_entry(name)
        return entry.get("data_updated_at") if entry else None

    def _register_app_id(self, app_id_hex: str) -> Any:
        """
        Sends a command to register the app id with the cloud.
        The register command is just the timestamp + app_id.
        """
        command = _encode_command("", app_id_hex)
        return self._upstream_call(
            self.transport.send_command,
            command,
            self.property_map.get("device_connected", "app_device_connected"),
        )

    def _refresh_app_id(self) -> Any:
        """Sends a command to refresh the registered app id with the cloud."""
        hex_command = self.command_map.get("refresh", {}).get("command")
        command = _encode_command(hex_command, APP_ID_HEX)
        return self._upstream_call(self.transport.send_command, command)

    # ===== ECAM protocol layer ===========================================
    # All protocol-aware paths below build frames through `cremalink.ecam`
    # and send them via the existing transport pipeline. Session gating
    # stays internal — callers never announce the session themselves.

    def _profile(self) -> ecam_profiles_mod.MachineProfile:
        """The bound dialect; devices without a map get the Soul dialect."""
        if self.machine_profile is not None:
            return self.machine_profile
        return ecam_profiles_mod.NON_STRIKER

    # --- session gate ---
    def _session(self) -> SessionGate:
        if self._session_gate is None:
            self._session_gate = SessionGate(self._profile(), self._announce_session)
        return self._session_gate

    def _announce_session(self) -> None:
        """One session announce/refresh, shaped by the machine profile."""
        profile = self._profile()
        if profile.session == ecam_profiles_mod.SESSION_DEVICE_CONNECTED_TS:
            write = getattr(self.transport, "write_property", None)
            if write is None:
                raise ConnectionError(
                    "transport cannot write properties; session announce impossible"
                )
            self._upstream_call(
                write,
                self.resolve_property("device_connected", "device_connected"),
                int(time.time()),
            )
            # §14.8/DECODED.md: the app's connect sequence is
            # ``device_connected`` → ``s0`` handshake blob → traffic.
            # The announce alone left session commands unprocessed
            # (0x95 silent, 0x90 acked-but-not-committed, 0xA9 unacked
            # — 2026-10-14 and 2026-10-25 live runs); the handshake is
            # the missing session opener, re-sent on every refresh.
            self._send_blob(ecam_builder.build_handshake_blob())
            return
        # striker: 0xE8 handshake, then the app-id registration path.
        self.send_frame(ecam_builder.build_striker_handshake(profile))
        self._ensure_app_id()

    def send_frame(self, frame: bytes) -> Any:
        """Encode a protocol frame (timestamp + optional app-id trailer)
        and send it via the transport's command channel."""
        profile = self._profile()
        app_id = None
        if profile.trailer == ecam_profiles_mod.TRAILER_APP_ID:
            hex_id = self._ensure_app_id()
            if not hex_id:
                raise ConnectionError("Could not set app_id, so cannot send command.")
            app_id = int(str(hex_id), 16).to_bytes(4, "big")
        encoded = ecam_builder.encode_for_transport(frame, profile, app_id=app_id)
        try:
            return self._upstream_call(
                self.transport.send_command,
                encoded,
                alternative_property=self.resolve_property(
                    profile.command_property, profile.command_property
                ),
            )
        except TypeError:
            return self._upstream_call(self.transport.send_command, encoded)

    def _send_blob(self, blob: bytes) -> Any:
        """Send a non-frame payload (the ``s0`` handshake) — timestamp
        trailer like a frame but no ``0x0D`` structure (§14.8)."""
        encoded = ecam_builder.encode_for_transport(blob, self._profile(), raw=True)
        try:
            return self._upstream_call(
                self.transport.send_command,
                encoded,
                alternative_property=self.resolve_property(
                    self._profile().command_property,
                    self._profile().command_property,
                ),
            )
        except TypeError:
            return self._upstream_call(self.transport.send_command, encoded)

    def _send_gated(self, frame: bytes) -> Any:
        """Session-gated write path (0x83/0x84/0x90/0xA9 frames)."""
        with self._app_id_lock:
            self._session().ensure_fresh()
        return self.send_frame(frame)

    # --- upstream reachability breaker ---
    # A dead or standby machine makes every upstream POST fail: the
    # embedded server answers 502 (its session registration just
    # failed — every POST endpoint registers first, api.py) or the
    # transport gives up without a response (closed port 80 on a
    # standby machine, observed 2026-11-12). While the breaker is open
    # the POSTs and the wait loops behind them are skipped — a dead
    # machine cannot answer, and each attempt otherwise burns a worker
    # thread in a ~10 s timeout (observed: ~6 HA SyncWorkers stalled,
    # slowing the whole HA bootstrap). Harvest reads of the local
    # property store still run; any successful upstream POST closes
    # the breaker again, and it re-probes on its own after backoff.
    _UNREACHABLE_BACKOFF_MIN = 10.0
    _UNREACHABLE_BACKOFF_MAX = 60.0

    def _machine_reachable(self) -> bool:
        """False while the breaker is open (machine recently dead)."""
        return time.monotonic() >= self._unreachable_until

    def _mark_unreachable(self, err: Exception) -> bool:
        """Record an upstream failure; True when it opens the breaker.

        A 502 means the embedded server could not reach the machine; no
        response object at all means the TCP layer never answered. Any
        other HTTP status proves the datapoint engine replied — the
        machine is alive — so it does not count.
        """
        resp = getattr(err, "response", None)
        if resp is not None:
            if getattr(resp, "status_code", None) != 502:
                return False
        elif not isinstance(err, OSError):
            return False
        backoff = self._unreachable_backoff or self._UNREACHABLE_BACKOFF_MIN
        self._unreachable_backoff = min(backoff * 2, self._UNREACHABLE_BACKOFF_MAX)
        self._unreachable_until = time.monotonic() + backoff
        logger.debug(
            "machine unreachable (%s) — suppressing upstream posts for %.0fs",
            err,
            backoff,
        )
        return True

    def _upstream_ok(self) -> None:
        """A successful upstream POST closes the breaker."""
        self._unreachable_until = 0.0
        self._unreachable_backoff = 0.0

    def _upstream_call(
        self, call: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """Run one upstream POST through the breaker.

        Suppressed while the breaker is open (raises ``ConnectionError``
        cheaply — the machine could not have answered anyway). Marks on
        failure, closes on success.
        """
        if not self._machine_reachable():
            raise ConnectionError("machine unreachable — upstream post suppressed")
        try:
            result = call(*args, **kwargs)
        except (OSError, ValueError, RuntimeError) as err:
            self._mark_unreachable(err)
            raise
        self._upstream_ok()
        return result

    # --- response mailbox ---
    def _pop_response_frame(self) -> bytes | None:
        pop = self._mailbox()
        if pop is None:
            return None
        try:
            return pop()
        except NotImplementedError:
            return None

    def _transport_capability(
        self, method: str, flag: str
    ) -> Callable[..., Any] | None:
        """The transport's optional ``method``, or ``None`` when unsupported.

        ``DeviceTransport`` declares every optional member, so presence alone
        proves nothing; a transport opts out with a ``supports_*`` flag
        (``CloudTransport``: no response mailbox, no property requests).
        """
        if getattr(self.transport, flag, True) is False:
            return None
        return getattr(self.transport, method, None)

    def _mailbox(self) -> Callable[[], bytes | None] | None:
        """``pop_response`` when the transport has a response mailbox."""
        return self._transport_capability("pop_response", "supports_mailbox")

    def _property_requester(self) -> Callable[[str], Any] | None:
        """``request_property`` when the transport can trigger republishes."""
        return self._transport_capability(
            "request_property", "supports_property_requests"
        )

    def _wait_answer(
        self, request_id: int, *, timeout: float | None = None
    ) -> bytes | None:
        """Poll the response mailbox for a ``0xD0`` frame echoing ``request_id``.

        Frames echoing a different request id are stale and dropped; a
        ``0xE1`` frame raises ``TimeoutError`` (machine-side abort).
        Transports without a mailbox (cloud) return ``None`` at once.
        """
        if self._mailbox() is None:
            return None
        deadline = time.monotonic() + (
            self.response_timeout if timeout is None else timeout
        )
        while True:
            frame = self._pop_response_frame()
            if frame is not None:
                if ecam_answers.is_sync_timeout(frame):
                    raise TimeoutError(
                        f"machine aborted request 0x{request_id:02x} (0xE1)"
                    )
                try:
                    if ecam_answers.answer_id(frame) == request_id:
                        return frame
                except ValueError:
                    logger.debug("dropping unparseable mailbox frame")
            if time.monotonic() >= deadline:
                return None
            self._wait_datapoint(deadline - time.monotonic())

    # --- named-property helpers ---
    @staticmethod
    def _entry_value(entry: Any) -> Any:
        """Normalize a `get_property` result to the raw stored value."""
        seen = 0
        while isinstance(entry, dict) and seen < 4:
            if "value" in entry:
                entry = entry["value"]
            elif isinstance(entry.get("raw"), dict) and "value" in entry["raw"]:
                entry = entry["raw"]["value"]
            elif isinstance(entry.get("property"), dict):
                entry = entry["property"]
            else:
                return entry
            seen += 1
        return entry

    @staticmethod
    def _entry_received_at(entry: Any) -> float | None:
        """Best-effort freshness timestamp of a ``get_property`` result.

        The LAN server stamps per-name republishes with ``received_at``;
        cloud properties carry ISO ``data_updated_at``. Both shapes may be
        nested inside ``value``/``raw``/``property`` wrappers depending on
        the transport, so unwrap like ``_entry_value`` does. ``None`` means
        the transport cannot prove freshness.
        """
        seen = 0
        while isinstance(entry, dict) and seen < 5:
            received = entry.get("received_at")
            if isinstance(received, (int, float)):
                return float(received)
            stamp = entry.get("data_updated_at")
            if isinstance(stamp, str):
                try:
                    return datetime.fromisoformat(stamp).timestamp()
                except ValueError:
                    pass
            if isinstance(entry.get("value"), dict):
                entry = entry["value"]
            elif isinstance(entry.get("raw"), dict):
                entry = entry["raw"]
            elif isinstance(entry.get("property"), dict):
                entry = entry["property"]
            else:
                break
            seen += 1
        return None

    @staticmethod
    def _is_profile_names_datapoint(name: str) -> bool:
        """``a4f0`` profile-name blobs: ``dNNN_profiles_*`` (Soul) or
        ``dNNN_profile_name*`` (striker/ECAM452)."""
        return "_profiles_" in name or "_profile_name" in name

    def _republished_param(self, param_id: int, names: Collection[str]) -> int | None:
        """``param_id`` from ``95``-answer blobs republished under ``names``."""
        for name in names:
            raw = self._as_blob_bytes(self._named_value(name))
            if raw is None:
                continue
            value = ecam_settings.parse_settings(raw).get(param_id)
            if value is not None:
                return value
        return None

    def _named_value(self, name: str) -> Any | None:
        """Latest stored value for a datapoint name, or ``None``."""
        try:
            entry = self.transport.get_property(name)
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("get_property(%s) failed: %s", name, err)
            return None
        if entry is None:
            return None
        return self._entry_value(entry)

    def _wait_datapoint(self, seconds: float) -> None:
        """Sleep until a datapoint lands server-side, or ``seconds``.

        The LAN transport exposes a blocking ``/wait_datapoint``
        generation counter — a republish wakes the caller the moment it
        lands instead of harvesting ``get_property`` 404s every 250 ms
        (observed ~20 GETs per recipe read). Transports without it fall
        back to the plain ``response_poll`` slice.
        """
        seconds = max(seconds, 0.0)
        if seconds <= 0:
            return
        wait = getattr(self.transport, "wait_datapoint", None)
        if wait is None:
            time.sleep(min(seconds, self.response_poll))
            return
        try:
            self._wait_seq = self._upstream_call(wait, self._wait_seq, seconds)
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("wait_datapoint failed: %s", err)
            time.sleep(min(seconds, self.response_poll))

    def _collect_named_properties(
        self, names: list[str], *, settle: float = 0.5, retries: int = 1
    ) -> dict[str, Any]:
        """Request each named datapoint, then read back what arrived.

        Returns ``{name: raw_value}`` — only names the machine actually
        republished appear in the result.
        """
        request = self._property_requester()
        props: dict[str, Any] = {}
        missing = list(names)
        if request is None:
            for name in missing:
                value = self._named_value(name)
                if value is not None:
                    props[name] = value
            return props
        for _ in range(1 + retries):
            for name in missing:
                if not self._machine_reachable():
                    break
                try:
                    self._upstream_call(request, name)
                except (OSError, ValueError, RuntimeError) as err:
                    logger.debug("request_property(%s) failed: %s", name, err)
            # Harvest whatever already landed, then wait on the head of
            # the queue — the machine serves ~one GET per poll cycle, so
            # republished answers arrive in ~request order. The budget
            # scales with the remaining queue depth; settle=0 stays a
            # single read pass. With the breaker open the machine cannot
            # republish — harvest once and return instead of waiting.
            still_missing = []
            for name in missing:
                value = self._named_value(name)
                if value is None:
                    still_missing.append(name)
                else:
                    props[name] = value
            missing = still_missing
            if not missing or not self._machine_reachable():
                break
            deadline = time.monotonic() + settle * len(missing)
            while missing and time.monotonic() < deadline:
                name = missing[0]
                value = self._named_value(name)
                if value is None:
                    self._wait_datapoint(deadline - time.monotonic())
                    continue
                props[name] = value
                missing.pop(0)
            if not missing:
                break
        return props

    def _properties_by_name(
        self, updated_at: dict[str, float] | None = None
    ) -> dict[str, Any]:
        """Flatten the transport's property snapshot to ``{name: value}``.

        With ``updated_at`` the cloud's ``data_updated_at`` of each
        datapoint is collected as ``{name: epoch}`` where the snapshot
        carries it.
        """
        props = self._upstream_call(self.transport.get_properties)
        raw = getattr(props, "raw", props)
        out: dict[str, Any] = {}
        if isinstance(raw, dict):
            for key, entry in raw.items():
                prop = entry.get("property") if isinstance(entry, dict) else None
                if isinstance(prop, dict):
                    out[prop.get("name") or key] = prop.get("value")
                    _note_updated_at(updated_at, prop.get("name") or key, prop)
                elif isinstance(entry, dict) and "name" in entry:
                    out[entry["name"]] = entry.get("value")
                elif isinstance(entry, dict) and "value" in entry:
                    out[key] = entry["value"]
                else:
                    out[key] = entry
        elif isinstance(raw, list):
            for entry in raw:
                prop = entry.get("property") if isinstance(entry, dict) else None
                if isinstance(prop, dict) and prop.get("name"):
                    out[prop["name"]] = prop.get("value")
                    _note_updated_at(updated_at, prop["name"], prop)
        return out

    def _recipe_property_name(self, profile_slot: int, beverage_id: int) -> str | None:
        """The datapoint holding the profile-scoped recipe, or ``None``.

        Live-verified on Soul LAN: ``0xA6`` requests do not answer on
        ``data_response`` — the recipe arrives on the republished
        ``dNNN_<prof>_rec_<label>`` property with
        ``NN = 38 + (prof-1)*21 + recipe_index``.
        """
        indexed = self._recipe_datapoints.get((profile_slot, beverage_id))
        if indexed is None and beverage_id in ecam_catalog.CUSTOM_SLOT_IDS:
            # Custom recipes exist once for all profiles (tagged profile 1).
            indexed = self._recipe_datapoints.get((1, beverage_id))
        if indexed is not None:
            return indexed
        if not self.recipe_beverage_order or not self.catalog_datapoints:
            return None
        try:
            index = self.recipe_beverage_order.index(beverage_id) + 1
        except ValueError:
            return None
        number = 38 + (profile_slot - 1) * 21 + index
        prefix = f"d{number:03d}_{profile_slot}_rec_"
        for name in self.catalog_datapoints:
            if name.startswith(prefix):
                return name
        return None

    @staticmethod
    def _brew_recipe_bytes(blob: bytes) -> bytes | None:
        """Extract the brewable recipe TLVs from an ``a6f0`` blob,
        applying the app's drop filter (``brew_param_included``)."""
        if len(blob) < 8 or blob[0] != 0xD0 or blob[2:4] != b"\xa6\xf0":
            return None
        body = ecam_builder.trim_frame(blob)[6:-2]
        out = bytearray()
        i = 0
        while i < len(body):
            tag = body[i]
            width = 2 if tag in ecam_catalog.WIDE_TAGS else 1
            if i + 1 + width > len(body):
                break
            if ecam_builder.brew_param_included(tag):
                out += body[i : i + 1 + width]
            i += 1 + width
        return bytes(out) or None

    @staticmethod
    def _recipe_blob_values(blob: bytes) -> dict[int, int] | None:
        """Filtered recipe TLV values of an ``a6f0`` blob, or ``None``."""
        recipe = Device._brew_recipe_bytes(blob)
        if recipe is None:
            return None
        return ecam_catalog.parse_tlv(recipe)

    @staticmethod
    def _nonmanagement_recipe_values(
        values: Mapping[int, int],
    ) -> dict[int, int]:
        """Adjustable/protocol values save confirmation may exact-match.

        Tags 27/28 ride the wire but are machine-managed/normalized; the
        live Soul save rewrote tag 27 while persisting coffee correctly
        (protocol.md §14.13), so they never participate in equality.
        """
        return {
            pid: value
            for pid, value in values.items()
            if pid not in ecam_params.MANAGEMENT_PARAMS
        }

    def _fetch_profile_recipe(
        self, profile_slot: int, beverage_id: int, datapoint: str | None = None
    ) -> bytes | None:
        """Fetch the profile-scoped recipe for ``(profile, beverage)``.

        Sends the ``0xA6`` trigger (republish hint) then reads the
        republished ``dNNN`` property back. ``datapoint`` names the
        property explicitly (command-map entries); otherwise it is
        derived from the catalogue. Returns the brew-ready recipe bytes
        or ``None`` when the machine didn't provide them.
        """
        name = datapoint or self._recipe_property_name(profile_slot, beverage_id)
        if name is None:
            logger.debug(
                "profile recipe: no datapoint for beverage=%s profile=%s",
                beverage_id,
                profile_slot,
            )
            return None
        logger.debug(
            "profile recipe: fetching %s (beverage=%s profile=%s)",
            name,
            beverage_id,
            profile_slot,
        )
        # Trigger republish (0xA6 frame) — ignored if unsupported.
        try:
            self.send_frame(
                ecam_builder.build_recipe_values(
                    profile_slot, beverage_id, self._profile()
                )
            )
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("recipe republish trigger failed: %s", err)
        request = self._property_requester()
        if request is not None and self._machine_reachable():
            try:
                self._upstream_call(request, name)
            except (OSError, ValueError, RuntimeError) as err:
                logger.debug("request_property(%s) failed: %s", name, err)
        # The republish lands one machine poll cycle (~1.3 s) after the
        # queued GET drains — and the trigger+GET may sit behind several
        # other commands first. Observed 2026-10-30: 'coffee' failed with
        # "no recipe" while d040_1_rec_* republished ~5 s later, still
        # behind the settings-lane backlog on an empty post-restart
        # store. Budget the full response_timeout like _confirm_param_write
        # and re-request every ~3 s to cover a dropped GET.
        deadline = time.monotonic() + self.response_timeout
        last_request = time.monotonic()
        while True:
            value = self._named_value(name)
            raw = self._as_blob_bytes(value) if value is not None else None
            if raw is not None:
                recipe = self._brew_recipe_bytes(raw)
                if recipe is not None:
                    logger.debug("profile recipe: %s answered", name)
                    return recipe
            now = time.monotonic()
            if now >= deadline or not self._machine_reachable():
                logger.debug("profile recipe: %s unanswered", name)
                return None
            if request is not None and now - last_request >= 3.0:
                last_request = now
                try:
                    self._upstream_call(request, name)
                except (OSError, ValueError, RuntimeError) as err:
                    logger.debug("request_property(%s) failed: %s", name, err)
            # Wait capped at the 3 s re-request cadence so a dropped
            # GET still gets retried inside the deadline.
            self._wait_datapoint(min(3.0, deadline - time.monotonic()))

    def savable_recipe_params(self, beverage_id: int) -> tuple[int, ...]:
        """Adjustable param ids :meth:`save_recipe` can persist for a drink.

        A machine fact, empty when saving is unsupported. Save and reset
        are only verified on the non-striker dialect over LAN (PrimaDonna
        Soul, protocol.md §14.13). Striker machines (Eletta Explore) are
        excluded: the app sends their cold drinks through a different
        builder that leaves out the amounts (``Q``, DECODED.md), and
        neither path was ever checked there. Whether a stored recipe is
        an inversion recipe is only known from its values.
        """
        if (
            self._property_requester() is None
            or self._profile().key != ecam_profiles_mod.NON_STRIKER.key
            or ecam_params.is_bean_beverage(beverage_id)
            or beverage_id in ecam_catalog.CUSTOM_SLOT_IDS
        ):
            return ()
        return tuple(ecam_params.PARAMS)

    def _require_recipe_write_support(self) -> None:
        """Refuse recipe writes on a machine family they are unverified on."""
        profile = self._profile()
        if profile.key != ecam_profiles_mod.NON_STRIKER.key:
            raise ValueError(
                f"saving and resetting recipes is not supported on "
                f"{profile.key} machines"
            )

    def save_recipe(
        self,
        beverage_id: int,
        profile_slot: int | None = None,
        *,
        overrides: Mapping[int, int] | None = None,
        params: RecipeParams | None = None,
    ) -> bool:
        """Persist effective recipe parameters into the selected profile.

        This uses the app's normal ``0x83`` ``SAVE_BEVERAGE`` mode — action
        byte ``DONTCARE=0``, tail ``(profile << 2) | SAVE_BEVERAGE(1)`` —
        with the same filtered TLV payload a transient brew would use
        (protocol.md §14.13, research.md R1/R2/R18). ``overrides`` goes
        through the same bounds/management-param validation as
        :meth:`brew`; passing ``params`` reuses a prior
        :meth:`recipe_params` result exactly as the brew path does.

        Returns ``True`` only after the backing ``dNNN`` recipe blob has
        republished and its non-management values match the sent effective
        values. Tags 27/28 are excluded from that equality check because
        the live Soul rewrote tag 27 machine-side while correctly
        persisting coffee. A ``0x83`` ack is recorded when present but is
        not sufficient confirmation; no matching fresh republish within
        ``recipe_save_confirm_seconds`` returns ``False`` and invalidates
        the session as degraded (§14.11). Inversion and BeanAdapt recipes
        are rejected for v1: inversion command encoding overlaps the
        profile low bit (§14.13), and BeanAdapt recipes live in
        ``bs_recipe`` datapoints rather than this profile blob. The cloud
        path is rejected as unresearched: v1 requires the LAN property
        republish channel for confirmation. Unlike a transient brew, a
        persistent save also fails closed when only descriptor defaults or
        a static command-map recipe are available — writing those blind
        could clobber the profile's machine-managed recipe fields.
        """
        if self._property_requester() is None:
            raise ConnectionError(
                "recipe saving requires the LAN property-republish channel; "
                "the cloud save path is unresearched"
            )
        self._require_recipe_write_support()
        if ecam_params.is_bean_beverage(beverage_id):
            raise ValueError("bean-system recipe saving is not supported yet")
        slot = self.current_profile or 1 if profile_slot is None else profile_slot
        entry = self.brew_entry(beverage_id)
        if params is not None and params.source != "profile":
            raise ValueError(
                "refusing to save descriptor-default parameters; read the "
                "profile's stored recipe first"
            )
        values: dict[int, int] | None = dict(params.values) if params else None
        recipe = None
        if values is None:
            # A persistent write must start from the machine's live recipe,
            # never from the brew path's static command-map fallback.
            recipe = self._fetch_brew_recipe(slot, beverage_id, False)
            if recipe is None:
                raise ConnectionError(
                    f"no live profile-scoped recipe available for "
                    f"(profile={slot}, beverage={beverage_id}); refusing a "
                    "blind save"
                )
        frame = self._brew_params_frame(
            beverage_id,
            int(ecam_builder.BrewAction.DONTCARE),
            slot,
            int(ecam_builder.BrewCommand.SAVE_BEVERAGE),
            recipe=recipe,
            values=values,
            params=params,
            overrides=overrides,
        )
        # The frame is the exact wire payload; parsing it back keeps the
        # confirmation tied to what was sent rather than to pre-filter
        # session state (frame layout: header 6 bytes, tail+CRC 3 bytes).
        wire_values = ecam_catalog.parse_tlv(frame[6:-3]) or {}
        if wire_values.get(ecam_params.TAG_INVERSION) == 1:
            raise ValueError(
                "inversion recipe saving is not supported until the "
                "tail-bit encoding is resolved"
            )
        datapoint = (
            entry.get("recipe_datapoint")
            if slot == int(entry.get("profile_slot", 1))
            else None
        ) or self._recipe_property_name(slot, beverage_id)
        if datapoint is None:
            raise ConnectionError(
                f"no profile-scoped recipe datapoint available for "
                f"(profile={slot}, beverage={beverage_id}); refusing an "
                "unconfirmable save"
            )

        baseline_entry = None
        baseline_values = None
        baseline_received_at = None
        try:
            baseline_entry = self.transport.get_property(datapoint)
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug(
                "get_property(%s) before recipe save failed: %s", datapoint, err
            )
        if baseline_entry is not None:
            baseline_raw = self._as_blob_bytes(self._entry_value(baseline_entry))
            if baseline_raw is not None:
                baseline_values = self._recipe_blob_values(baseline_raw)
            baseline_received_at = self._entry_received_at(baseline_entry)

        sent_at_wall = time.time()
        self._send_gated(frame)
        return self._confirm_recipe_write(
            slot,
            beverage_id,
            datapoint,
            wire_values,
            self._nonmanagement_recipe_values(wire_values),
            baseline_entry is not None,
            baseline_values,
            baseline_received_at,
            sent_at_wall,
            "save",
        )

    def _confirm_recipe_write(
        self,
        profile_slot: int,
        beverage_id: int,
        datapoint: str,
        wire_values: Mapping[int, int],
        expected_values: Mapping[int, int],
        baseline_present: bool,
        baseline_values: Mapping[int, int] | None,
        baseline_received_at: float | None,
        sent_at_wall: float,
        operation: str,
        *,
        exact: bool = True,
    ) -> bool:
        """Confirm a recipe write from a freshly republished backing blob.

        The ``0x83`` ack is optional on the Soul, so the property republish
        is the primary evidence. A mismatched early republish is not final —
        the pre-write ``0xA6`` trigger can still be draining behind the
        frame — but only a fresh republish matching ``expected_values``
        inside the bounded window confirms the write. ``exact=False``
        checks the expected keys as a subset, which a delete/reset needs
        because the machine may republish machine-managed extras too.
        """
        request = self._property_requester()
        deadline = time.monotonic() + self.recipe_save_confirm_seconds
        acked = False
        saw_fresh = False
        management_logged = False
        try:
            self.send_frame(
                ecam_builder.build_recipe_values(
                    profile_slot, beverage_id, self._profile()
                )
            )
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("post-%s recipe republish trigger failed: %s", operation, err)
        last_request = time.monotonic()
        if request is not None and self._machine_reachable():
            try:
                self._upstream_call(request, datapoint)
            except (OSError, ValueError, RuntimeError) as err:
                logger.debug("request_property(%s) failed: %s", datapoint, err)

        while True:
            frame = self._pop_response_frame()
            if frame is not None:
                if ecam_answers.is_sync_timeout(frame):
                    logger.warning("machine aborted the recipe %s (0xE1)", operation)
                    self._session().invalidate()
                    return False
                try:
                    answer = ecam_answers.answer_id(frame)
                except ValueError:
                    answer = None
                if answer == ecam_builder.REQ_BREW:
                    try:
                        save_ok, _prepare_ok = ecam_answers.parse_brew_ack(frame)
                    except ValueError:
                        save_ok = None
                    if save_ok is False:
                        logger.warning("machine rejected the recipe %s", operation)
                        return False
                    if save_ok:
                        acked = True

            entry = None
            try:
                entry = self.transport.get_property(datapoint)
            except (OSError, ValueError, RuntimeError) as err:
                logger.debug(
                    "get_property(%s) during save confirmation failed: %s",
                    datapoint,
                    err,
                )
            if entry is not None:
                raw = self._as_blob_bytes(self._entry_value(entry))
                values = self._recipe_blob_values(raw) if raw is not None else None
                if values is not None:
                    received_at = self._entry_received_at(entry)
                    if received_at is not None:
                        fresh = (
                            received_at > baseline_received_at
                            if baseline_received_at is not None
                            else received_at >= sent_at_wall
                        )
                    elif not baseline_present:
                        # Absent before the write and present after the
                        # re-read request is itself fresh evidence.
                        fresh = True
                    else:
                        # Transports without per-property timestamps can
                        # still prove freshness through a content change.
                        fresh = values != baseline_values
                    if fresh:
                        saw_fresh = True
                        if not management_logged:
                            management_logged = True
                            deltas = {
                                pid: (wire_values.get(pid), values.get(pid))
                                for pid in sorted(ecam_params.MANAGEMENT_PARAMS)
                                if wire_values.get(pid) != values.get(pid)
                            }
                            if deltas:
                                logger.info(
                                    "recipe %s management tags normalized by machine: %s",
                                    operation,
                                    deltas,
                                )
                        if (
                            self._nonmanagement_recipe_values(values) == expected_values
                            if exact
                            else all(
                                values.get(pid) == wanted
                                for pid, wanted in expected_values.items()
                            )
                        ):
                            return True

            now = time.monotonic()
            if now >= deadline or not self._machine_reachable():
                break
            if request is not None and now - last_request >= 3.0:
                last_request = now
                try:
                    self._upstream_call(request, datapoint)
                except (OSError, ValueError, RuntimeError) as err:
                    logger.debug("request_property(%s) failed: %s", datapoint, err)
            self._wait_datapoint(min(3.0, deadline - now))

        logger.warning(
            "recipe %s unconfirmed for beverage=%s profile=%s: "
            "ack_seen=%s fresh_republish=%s",
            operation,
            beverage_id,
            profile_slot,
            acked,
            saw_fresh,
        )
        if not saw_fresh:
            # §14.11: no backing-property republish inside ~10 s means a
            # degraded session, not a write that will eventually commit.
            self._session().invalidate()
        return False

    def reset_recipe(
        self,
        beverage_id: int,
        profile_slot: int | None = None,
        *,
        params: RecipeParams | None = None,
    ) -> bool:
        """Reset a modified standard profile recipe to its machine default.

        This sends the app's ``0x83`` ``DELETE_BEVERAGE`` mode — action
        byte ``DONTCARE=0``, tail ``(profile << 2) | DELETE_BEVERAGE(0)`` —
        with the same filtered recipe TLV payload ``RecipeData`` carries
        (protocol.md §14.13; DECODED ``DeLonghiWifiConnectService.x`` /
        ``EcamServiceV2.c``). For standard profile recipes the app uses this
        as the profile-recipe reset path; for custom slots it is a delete,
        so custom beverage ids are rejected here.

        Confirmation follows the republished ``dNNN`` recipe, not the
        optional ack: every brew-included descriptor bound must republish
        its descriptor default, including ``INDEX_LENGTH(27)`` below the
        modified marker 4. Returns ``False`` without claiming success when
        no fresh matching republish arrives. Live-verified on the Soul
        (hot coffee, profile 1, 2026-12-26): it restores the factory
        defaults, not the values stored before the modification. LAN-only
        like :meth:`save_recipe`.
        """
        if self._property_requester() is None:
            raise ConnectionError(
                "recipe reset requires the LAN property-republish channel; "
                "the cloud reset path is unresearched"
            )
        self._require_recipe_write_support()
        if ecam_params.is_bean_beverage(beverage_id):
            raise ValueError("bean-system recipe reset is not supported yet")
        if beverage_id in ecam_catalog.CUSTOM_SLOT_IDS:
            raise ValueError(
                "custom recipes are deleted, not reset; use a dedicated "
                "delete API instead"
            )
        slot = self.current_profile or 1 if profile_slot is None else profile_slot
        rp = params or self.recipe_params(beverage_id, profile_slot=slot)
        if rp.source != "profile":
            raise ValueError(
                "refusing to reset from descriptor-default parameters; read "
                "the profile's stored recipe first"
            )
        if rp.beverage_id != beverage_id or rp.profile_slot != slot:
            raise ValueError("params do not match the selected profile recipe")
        if rp.values.get(ecam_params.TAG_INVERSION) == 1:
            raise ValueError(
                "inversion recipe reset is not supported until the "
                "tail-bit encoding is resolved"
            )
        if rp.index_length is None:
            raise ValueError("cannot classify the profile recipe without INDEX_LENGTH")
        if rp.index_length != 4:
            raise ValueError(
                "only a modified standard recipe (INDEX_LENGTH == 4) can be reset"
            )

        entry = self.brew_entry(beverage_id)
        frame = self._brew_params_frame(
            beverage_id,
            int(ecam_builder.BrewAction.DONTCARE),
            slot,
            int(ecam_builder.BrewCommand.DELETE_BEVERAGE),
            recipe=None,
            values=dict(rp.values),
            params=rp,
            overrides=None,
        )
        wire_values = ecam_catalog.parse_tlv(frame[6:-3]) or {}
        datapoint = (
            entry.get("recipe_datapoint")
            if slot == int(entry.get("profile_slot", 1))
            else None
        ) or self._recipe_property_name(slot, beverage_id)
        if datapoint is None:
            raise ConnectionError(
                f"no profile-scoped recipe datapoint available for "
                f"(profile={slot}, beverage={beverage_id}); refusing an "
                "unconfirmable reset"
            )

        expected_values = {
            pid: default
            for pid, (_low, default, _high) in rp.bounds.items()
            if pid in wire_values and ecam_builder.brew_param_included(pid)
        }
        if not expected_values:
            raise ValueError("no descriptor defaults available for recipe reset")

        baseline_entry = None
        baseline_values = None
        baseline_received_at = None
        try:
            baseline_entry = self.transport.get_property(datapoint)
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug(
                "get_property(%s) before recipe reset failed: %s", datapoint, err
            )
        if baseline_entry is not None:
            baseline_raw = self._as_blob_bytes(self._entry_value(baseline_entry))
            if baseline_raw is not None:
                baseline_values = self._recipe_blob_values(baseline_raw)
            baseline_received_at = self._entry_received_at(baseline_entry)

        sent_at_wall = time.time()
        self._send_gated(frame)
        return self._confirm_recipe_write(
            slot,
            beverage_id,
            datapoint,
            wire_values,
            expected_values,
            baseline_entry is not None,
            baseline_values,
            baseline_received_at,
            sent_at_wall,
            "reset",
            exact=False,
        )

    # --- brew / power ---
    def brew(
        self,
        beverage_id: int,
        recipe: bytes | None = None,
        profile_slot: int | None = None,
        accessory: int = 0,
        *,
        overrides: Mapping[int, int] | None = None,
        action: int | None = None,
        params: RecipeParams | None = None,
    ) -> Any:
        """Start brewing ``beverage_id`` — optionally with param overrides.

        ``profile_slot=None`` resolves to the last 0xA9-acked profile
        (``current_profile``); ``recipe=None`` fetches the profile-scoped
        recipe bytes from the republished ``a6f0`` property — both per
        the FR-001 coherence rule (frame names its profile, recipe must
        be that profile's). :meth:`do` uses the same live-recipe path,
        taking beverage id, action and trailer from the stored frame and
        falling back to the captured recipe when the machine does not
        republish one.

        ``overrides`` (``{param_id: raw_value}``) is a one-off brew: the
        values are merged into the recipe TLVs and the machine's stored
        recipe is untouched (the ``0x83`` ``PREPARE_BEVERAGE`` path — no
        ``SAVE_BEVERAGE`` write; research.md R1–R2). Overrides are
        validated against :meth:`recipe_params` bounds; management tags
        and params absent from the recipe are rejected (``ValueError``).
        Passing ``params`` (a prior :meth:`recipe_params` result) skips
        the second machine read and builds the frame straight from its
        ``values`` map. Bean-system beverages (``0xC8``–``0xCD``) send
        ``action | 0x80`` and read the selected bean's ``bs_recipe``
        datapoint (research.md R10).
        """
        slot = self.current_profile or 1 if profile_slot is None else profile_slot
        entry = self.brew_entry(beverage_id)
        action_i = (
            int(entry.get("action", ecam_builder.BrewAction.START))
            if action is None
            else int(action)
        )
        if not accessory:
            accessory = int(entry.get("accessory", 0))
        bean = ecam_params.is_bean_beverage(beverage_id)
        if bean:
            action_i |= 0x80  # APK ``l0`` fromBeanSystem flag (research R10)
        values: dict[int, int] | None = dict(params.values) if params else None
        if recipe is None and values is None:
            recipe = self._resolve_brew_recipe(slot, beverage_id, bean, entry)
        if overrides is None and params is None:
            # Plain brew — ``action_i`` already carries the bean ``0x80``
            # bit, so ``build_brew`` produces the APK-identical frame.
            # recipe is guaranteed non-None here (the resolver raises
            # when both recipe and values are absent).
            assert recipe is not None
            frame = ecam_builder.build_brew(
                beverage_id,
                action_i,
                recipe,
                self._profile(),
                profile_slot=slot,
                accessory=accessory,
            )
            return self._send_gated(frame)
        return self._send_gated(
            self._brew_params_frame(
                beverage_id,
                action_i,
                slot,
                accessory,
                recipe=recipe,
                values=values,
                params=params,
                overrides=overrides,
            )
        )

    def _resolve_brew_recipe(
        self,
        slot: int,
        beverage_id: int,
        bean: bool,
        entry: Mapping[str, Any],
    ) -> bytes:
        """Live profile-scoped recipe bytes, else the map's static fallback."""
        recipe = self._fetch_brew_recipe(slot, beverage_id, bean)
        if recipe is None and entry.get("recipe"):
            recipe = bytes.fromhex(entry["recipe"])
        if recipe is None:
            raise ConnectionError(
                f"no profile-scoped recipe available for "
                f"(profile={slot}, beverage={beverage_id})"
            )
        return recipe

    def _brew_params_frame(
        self,
        beverage_id: int,
        action: int,
        slot: int,
        accessory: int,
        *,
        recipe: bytes | None,
        values: dict[int, int] | None,
        params: RecipeParams | None,
        overrides: Mapping[int, int] | None,
    ) -> bytes:
        """Effective-values ``0x83`` frame: stored values + validated overrides."""
        rp = params or self.recipe_params(beverage_id, profile_slot=slot)
        if values is None:
            values = ecam_catalog.parse_tlv(recipe or b"") or {}
        self._validate_brew_overrides(values, rp.bounds, overrides or {})
        values.update(overrides or {})
        return ecam_builder.build_brew_params(
            beverage_id,
            action,
            values,
            self._profile(),
            profile_slot=slot,
            accessory=accessory,
        )

    @staticmethod
    def _validate_brew_overrides(
        values: Mapping[int, int],
        bounds: Mapping[int, tuple[int, int, int]],
        overrides: Mapping[int, int],
    ) -> None:
        """Reject overrides outside the machine-defined set (spec FR-005)."""
        for pid, value in overrides.items():
            if pid in ecam_params.MANAGEMENT_PARAMS:
                raise ValueError(f"param {pid} is machine-managed, not adjustable")
            if pid in bounds:
                low, _, high = bounds[pid]
                if not low <= value <= high:
                    raise ValueError(
                        f"param {pid} value {value} outside bounds {low}..{high}"
                    )
            elif pid not in values:
                raise ValueError(f"param {pid} is not part of this recipe")

    def _fetch_brew_recipe(
        self,
        profile_slot: int,
        beverage_id: int,
        bean: bool,
        bean_slot: int | None = None,
    ) -> bytes | None:
        """Recipe TLV bytes for a brew — bean ``bs_recipe`` or ``0xA6``."""
        if bean:
            if bean_slot is None:
                bean_slot = self.selected_bean_slot()
            if bean_slot is None:
                return None
            blob = self._fetch_bean_recipe(profile_slot, bean_slot)
            return self._brew_recipe_bytes(blob) if blob else None
        entry = self.brew_entry(beverage_id)
        datapoint = (
            entry.get("recipe_datapoint")
            if profile_slot == int(entry.get("profile_slot", 1))
            else None
        )
        return self._fetch_profile_recipe(
            profile_slot, beverage_id, datapoint=datapoint
        )

    def _fetch_bean_recipe(self, profile_slot: int, bean_slot: int) -> bytes | None:
        """Republished ``bs_recipe`` blob for ``(profile, bean_slot)``.

        ``dNNN_<prof>_bs_recipe_<slot>`` with ``NNN = 160 + (prof-1)*6 +
        slot-1`` (research.md R10, LAN-captured naming). The ``0xA6``
        trigger addresses the bean beverage id ``0xC8``.
        """
        suffix = f"_{profile_slot}_bs_recipe_{bean_slot:02d}"
        name = next((n for n in self.catalog_datapoints if n.endswith(suffix)), None)
        if name is None:
            return None
        try:
            self.send_frame(
                ecam_builder.build_recipe_values(profile_slot, 0xC8, self._profile())
            )
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("bean recipe republish trigger failed: %s", err)
        request = self._property_requester()
        if request is not None:
            try:
                request(name)
            except (OSError, ValueError, RuntimeError) as err:
                logger.debug("request_property(%s) failed: %s", name, err)
        deadline = time.monotonic() + self.response_timeout
        last_request = time.monotonic()
        while True:
            value = self._named_value(name)
            if value is not None:
                raw = self._as_blob_bytes(value)
                if raw is not None:
                    return raw
            now = time.monotonic()
            if now >= deadline:
                return None
            if request is not None and now - last_request >= 3.0:
                last_request = now
                try:
                    request(name)
                except (OSError, ValueError, RuntimeError) as err:
                    logger.debug("request_property(%s) failed: %s", name, err)
            self._wait_datapoint(min(3.0, deadline - time.monotonic()))

    def recipe_params(
        self,
        beverage_id: int,
        *,
        profile_slot: int | None = None,
        catalog: ecam_catalog.RecipeCatalogue | None = None,
    ) -> RecipeParams:
        """Effective parameters + bounds for ``(profile, beverage)``.

        Costs at most two machine reads and no catalogue sweep
        (protocol.md §13/§14.12, research.md R11): the recipe's ``0xB0``
        bounds (one GET, cached for the process) and the profile's live
        ``0xA6``/``bs_recipe`` values. A full ``catalog`` (from
        :meth:`read_catalog`) may be supplied; its ``a6f0`` profile
        records then serve as the values source. BeanAdapt beverages
        always live-read ``bs_recipe`` — the 6 bean slots share bev id
        ``0xC8``. Falls back to ``0xB0`` defaults (or the command-map
        stored recipe) with ``source="default"`` — never raises on a
        failed machine read. ``ValueError`` only for a beverage neither
        the model table nor the command map knows.
        """
        slot = self.current_profile or 1 if profile_slot is None else profile_slot
        beverage = catalog.beverages.get(beverage_id) if catalog else None
        entry = self.brew_entry(beverage_id)
        known = beverage is not None or bool(entry)
        if not known and catalog is None:
            known = (
                beverage_id in self._declared().beverages
                or beverage_id in self._seeded_beverages
            )
        if not known:
            raise ValueError(f"unknown beverage_id: {beverage_id!r}")
        if beverage is not None:
            bounds = dict(beverage.ranges)
        elif catalog is None:
            bounds = dict(self._descriptor_bounds(beverage_id))
        else:
            bounds = {}
        bean = ecam_params.is_bean_beverage(beverage_id)
        bean_slot = self.selected_bean_slot() if bean else None
        values: dict[int, int] | None = None
        source: Literal["profile", "default"] = "profile"
        if not bean and beverage is not None:
            stored = beverage.profiles.get(slot)
            if stored:
                values = dict(stored)
        if values is None:
            recipe = (
                self._fetch_brew_recipe(slot, beverage_id, bean, bean_slot)
                if not bean or bean_slot is not None
                else None
            )
            if recipe is not None:
                values = ecam_catalog.parse_tlv(recipe)
        if values is None and entry.get("recipe"):
            values = ecam_catalog.parse_tlv(bytes.fromhex(entry["recipe"]))
            source = "default"  # static capture, not machine-confirmed state
            logger.debug(
                "recipe_params: beverage=%s values from command-map fallback",
                beverage_id,
            )
        if values is not None:
            logger.debug(
                "recipe_params: beverage=%s profile=%s values=%s source=%s "
                "bounds=%d tags",
                beverage_id,
                slot,
                values,
                source,
                len(bounds),
            )
            return RecipeParams(slot, beverage_id, values, source, bounds, bean_slot)
        logger.debug(
            "recipe_params: beverage=%s profile=%s no stored values — "
            "using descriptor defaults (bounds=%d tags)",
            beverage_id,
            slot,
            len(bounds),
        )
        return RecipeParams(
            slot,
            beverage_id,
            {tag: triple[1] for tag, triple in bounds.items()},
            "default",
            bounds,
            bean_slot,
        )

    def bean_systems(self) -> list[BeanSystem]:
        """Configured BeanAdapt slots with their user-assigned names.

        Reads the republished ``d25X_beansystem_N`` blobs — the same
        ``ba f0`` frames the app's ``U(index)``/``0xBA`` slot reads
        produce (protocol.md §11 — on LAN the answers republish the
        ``d25x`` properties rather than answering ``data_response``).
        Frame layout per DECODED ``G0``/``loadBeanSystems``: id @[4],
        name UTF-16BE @[5..44] zero-stripped, flag bytes before the CRC
        (``01 01`` = configured+selected, ``00 00`` = empty slot —
        research.md R10). Unconfigured/undecodable slots are skipped.
        """
        names = [
            name
            for name in self.catalog_datapoints
            if re.fullmatch(r"d25\d_beansystem_[1-6]", name)
        ]
        if not names:
            return []
        with self._fetch_lock:
            props = self._collect_named_properties(names, settle=0.5)
        systems: list[BeanSystem] = []
        for name in sorted(names):
            try:
                slot = int(name.rsplit("_beansystem_", 1)[1])
            except (ValueError, IndexError):
                continue
            value = props.get(name)
            raw = self._as_blob_bytes(value) if value is not None else None
            if raw is None:
                continue
            frame = ecam_builder.trim_frame(raw)
            if len(frame) < 46 or frame[2:4] != b"\xba\xf0":
                continue
            configured_flag, selected_flag = frame[-4], frame[-3]
            if not configured_flag:
                continue
            # Verified layout (cloud capture d250–d256, 53-byte frames):
            # ``0D len BA F0 <slot@4> <name[40] UTF-16BE @5..44> <tail 6B>
            # <crc 2B>`` — no reserved byte after the slot. The field
            # keeps stale tail bytes past its first NUL (d252 shows
            # ``'Bohnen 2\x00\x00Bohnen 3'``) → cut at the FIRST NUL,
            # don't rstrip.
            label = (
                frame[5:45]
                .decode("utf-16-be", errors="replace")
                .split("\x00")[0]
                .strip()
            )
            systems.append(
                BeanSystem(slot, label or f"Bean {slot}", bool(selected_flag))
            )
        return systems

    def selected_bean_slot(self) -> int | None:
        """The machine's currently selected BeanAdapt slot (1–6).

        Bean-name blobs (``d25X_beansystem_N``, ``ba f0`` family) end with
        two flag bytes: captured values mark the configured+selected bean
        ``01 01`` (byte 49 = configured, byte 50 = selected) vs ``00 00``
        empty slots (research.md R10). Returns the flagged slot, else the
        first configured one, else None.
        """
        systems = self.bean_systems()
        selected = next((s.slot for s in systems if s.selected), None)
        if selected is not None:
            return selected
        return systems[0].slot if systems else None

    def select_bean_system(self, slot: int) -> bool:
        """Switch the BeanAdapt bean system (session-gated ``0xB9``).

        ``0xB9`` is on protocol.md §13's *untested* write list — it goes
        through the same gated path as the verified ``0xA9`` profile
        select: ``device_connected`` announce (``_send_gated``) →
        ``0D 06 B9 F0 <slot>`` → optional ``<ok>`` ack
        (``h.m(ok=(b5==0))``, DECODED dispatcher). Like ``0xA9`` on
        non-striker the app has no read-back for the select — a
        nack-free send counts as applied; an explicit nack returns
        ``False``.
        """
        if not 1 <= slot <= 6:
            raise ValueError(f"bean-system slot {slot} out of range 1..6")
        self._send_gated(ecam_builder.build_bean_select(slot, self._profile()))
        try:
            frame = self._wait_answer(
                ecam_builder.REQ_BEAN_SELECT,
                timeout=min(self.response_timeout, 4.0),
            )
        except TimeoutError:
            return False
        if frame is None:
            return True  # no ack — fire-and-forget, same as 0xA9
        try:
            _, ok = ecam_answers.parse_simple_ack(frame)
        except ValueError:
            return True
        return ok

    def brew_entry(self, beverage_id: int) -> dict:
        """The command-map entry carrying ``beverage_id`` (``{}`` if none)."""
        for entry in self.command_map.values():
            if int(entry.get("beverage_id", -1)) == beverage_id:
                return entry
        return {}

    def is_mug_variant(self, beverage_id: int) -> bool:
        """Whether ``beverage_id`` is the mug (to-go) size of another drink.

        A catalog fact from the device map (``"mug_variant": true`` on the
        command-map entry): the machine has a beverage id of its own for the
        same drink brewed into a mug, e.g. 80-86, 100-107 and 140-142 on the
        ECAM452. It says nothing about whether to show it; that choice is
        left to the integration.
        """
        return self.brew_entry(beverage_id).get("mug_variant") is True

    def has_recipe(self, beverage_id: int) -> bool | None:
        """Whether the machine publishes a profile recipe for ``beverage_id``.

        A machine fact from the latest properties snapshot with profile
        recipes (``seed_catalog_from_properties``), not a display rule:

        - ``True``: that snapshot has a profile recipe datapoint for this
          beverage id (any profile counts);
        - ``False``: that snapshot has profile recipes, none for this id;
        - ``None``: unknown, no snapshot with profile recipes yet.

        The beverage id comes from the decoded ``0xA6`` payload, not from the
        datapoint name (names carry slot indices on some models). The
        drink-menu order is not used: it does not list every drink the
        machine has a recipe for. Custom slots (230-235) can publish a zeroed
        recipe while empty, so ``True`` does not mean a slot is programmed;
        that is ``Beverage.defined`` in ``beverage_catalog``.
        """
        ids = self._recipe_beverage_ids
        return None if ids is None else beverage_id in ids

    def beverage_catalog(
        self, *, fetch_priority: bool = True
    ) -> list[ecam_catalog.Beverage]:
        """Brewable beverages for the selector, priority-ordered.

        Built from the app's model table (static — **zero** machine
        requests) filtered to the union of the profile's drink-menu
        order and the command-map brew entries. The menu order costs one
        cached GET per profile; pass ``fetch_priority=False`` (standby /
        startup) to use only what is already cached, falling back to
        command-map order. Labels are resolved by callers
        (command-map ``name`` → ``Beverage.name`` → ``Beverage <id>``).
        """
        declared = self._declared().beverages
        seeded = self._seeded_beverages
        beverages = {**seeded, **declared}
        priority = self._priority_list(self.current_profile or 1, fetch=fetch_priority)
        rank = {bev: i for i, bev in enumerate(priority)}
        map_order = {
            int(e["beverage_id"]): i
            for i, e in enumerate(self.command_map.values())
            if "beverage_id" in e
        }

        def defined(bev_id: int, bev: ecam_catalog.Beverage) -> bool | None:
            # The snapshot knows whether a custom slot is programmed.
            return seeded.get(bev_id, bev).defined

        brewable = {
            bev_id: bev
            for bev_id, bev in beverages.items()
            if (
                bev_id in rank
                or bev_id in map_order
                or (bev.kind == "custom" and defined(bev_id, bev) is True)
            )
            and defined(bev_id, bev) is not False
        }
        return sorted(
            brewable.values(),
            key=lambda b: (rank.get(b.bev_id, len(rank)), map_order.get(b.bev_id, 0)),
        )

    def stop_brew(self) -> Any:
        """Stop the running brew (the verified ``83 f0 .. 02`` frame)."""
        frame = ecam_builder.build_brew(
            0x10,
            ecam_builder.BrewAction.STOP,
            ecam_builder.DEFAULT_RECIPE,
            self._profile(),
            profile_slot=1,
            accessory=2,
        )
        return self._send_gated(frame)

    def wake(self) -> Any:
        """Wake the machine (``84 0f 02 01``)."""
        return self._send_gated(
            ecam_builder.build_power(ecam_builder.PowerCommand.WAKE, self._profile())
        )

    def standby(self) -> Any:
        """Send the machine to standby (``84 0f 01 01``)."""
        return self._send_gated(
            ecam_builder.build_power(ecam_builder.PowerCommand.STANDBY, self._profile())
        )

    def session_refresh(self) -> Any:
        """Refresh the write-gate session.

        Non-striker machines re-announce ``device_connected``; striker
        machines send the ``84 0f 03 02`` refresh frame.
        """
        if self._profile().session == ecam_profiles_mod.SESSION_DEVICE_CONNECTED_TS:
            self._announce_session()
            self._session().announced_at = time.time()
            return None
        return self._send_gated(
            ecam_builder.build_power(
                ecam_builder.PowerCommand.SESSION_REFRESH, self._profile()
            )
        )

    # --- statistics ---
    def get_statistics(self) -> ecam_statistics.StatisticsReport:
        """Fetch the machine's usage statistics.

        ``statistics_source == "native"`` maps page the ``0xA2`` table via
        the response mailbox and — on transports with property requests
        — merge the datapoint-only counters (maintenance percentages and
        levels, no ``0xA2`` twin) into ``report.cloud_counters``;
        ``"cloud_counters"`` maps resolve logical counters against the
        transport's property snapshot.
        """
        if self.statistics_source == "cloud_counters":
            updated_at: dict[str, float] = {}
            props = self._properties_by_name(updated_at)
            report = ecam_statistics.interpret(
                [], source="cloud_counters", complete=True
            )
            report.data_updated_at = ecam_statistics.newest_update(updated_at)
            report.cloud_counters = ecam_statistics.resolve_cloud_counters(props)
            report.breakdowns = ecam_statistics.resolve_cloud_breakdowns(props)
            return report

        if self._mailbox() is None:
            if getattr(self.transport, "get_properties", None) is None:
                raise NotImplementedError(
                    "native 0xA2 statistics require a transport with "
                    "pop_response (LAN) or get_properties (cloud); this "
                    "transport provides neither"
                )
            # No LAN mailbox (cloud transport): the 0xA2 table is
            # unreachable, but the cloud mirror carries the same
            # datapoint counters — and since the machine publishes them
            # only on its own cadence regardless of read path (weekly,
            # verified 2026-12-07/09, cloud-properties.md), cloud values
            # are exactly as fresh as LAN reads for this family.
            updated_at = {}
            props = self._properties_by_name(updated_at)
            report = ecam_statistics.interpret(
                [], source="cloud_counters", complete=True
            )
            report.data_updated_at = ecam_statistics.newest_update(updated_at)
            report.cloud_counters = ecam_statistics.resolve_cloud_counters(props)
            report.breakdowns = ecam_statistics.resolve_cloud_breakdowns(props)
            return report
        entries: dict[int, int] = {}
        start, count = 0, 10
        while True:
            self.send_frame(
                ecam_builder.build_statistics_page(start, count, self._profile())
            )
            frame = self._wait_answer(ecam_builder.REQ_STATISTICS)
            if frame is None:
                # A timeout is never end-of-table — retry with count-1.
                if count <= 1:
                    raise TimeoutError(f"statistics paging stalled at start_id={start}")
                count -= 1
                continue
            page = ecam_answers.decode_a2_page(frame)
            if not page:
                break
            for stat_id, value in page:
                entries[stat_id] = value
            if len(page) < count:
                break
            start = page[-1][0] + 1
        report = ecam_statistics.interpret(
            sorted(entries.items()), source="native", complete=True
        )
        report.cloud_counters = self._fetch_datapoint_counters()
        return report

    def _fetch_datapoint_counters(self) -> dict[str, int | float | None]:
        """LAN GETs for the logical counters without a native 0xA2 twin.

        The maintenance percentages/levels exist only as datapoints —
        they are not part of the ``0xA2`` table. Live-verified on an
        awake PrimaDonna Soul 2026-12-07 (cloud-properties.md
        "Maintenance percentages"): the per-name GETs answer real values;
        in standby the MCU answers template zeros, so callers must skip
        this fetch while the machine sleeps. An awake machine can answer
        them too, which ``COUNTER_SENTINEL`` catches: the result is then
        empty (unknown). Restricted to
        ``DATAPOINT_ONLY_COUNTERS`` because every GET costs one
        command-queue slot at one slot per machine poll (protocol.md
        §14.12) — counters with an A2 twin come free with the paging.
        """
        if self._property_requester() is None:
            return {}
        backings = ecam_statistics.datapoint_counter_backings(
            self.statistics_datapoints
        )
        if not backings:
            return {}
        sentinel = ecam_statistics.COUNTER_SENTINEL
        names = sorted(set(backings.values()))
        if sentinel in self.statistics_datapoints:
            names.append(sentinel)
        # settle≈3.5 s/name covers the one-GET-per-poll drain (~1.3 s)
        # plus monitor traffic interleaving the same queue. The wait is
        # free — only the GET count costs the machine. Note: the lost
        # counters of the 2026-12-07 live runs were NOT a budget problem
        # but the server's zero-value drop (fixed in state.py
        # handle_datapoint, see cloud-properties.md "Zero-valued
        # republishes"); the generous budget stays because drain plus
        # monitor interleaving is genuinely tight at ~1.3 s/GET.
        props = self._collect_named_properties(names, settle=3.5)
        if ecam_statistics.parse_counter_value(props.get(sentinel)) == 0:
            logger.debug("maintenance datapoints answered template zeros; ignored")
            return {}
        resolved = ecam_statistics.resolve_cloud_counters(props)
        return {k: v for k, v in resolved.items() if k in backings}

    # --- profiles ---
    def get_profiles(self) -> list[ecam_profile_parser.ProfileSlot]:
        """Read the occupied profile slots (``a4f0`` blobs, profile-scoped).

        The blobs are republished as ``dNNN_profiles_*`` (Soul) or
        ``dNNN_profile_name*`` (striker/ECAM452 over the cloud, which has no
        response mailbox for the ``0xA4`` fallback).
        """
        names = [
            name
            for name in self.catalog_datapoints
            if self._is_profile_names_datapoint(name)
        ]
        slots: dict[int, ecam_profile_parser.ProfileSlot] = {}
        if names:
            props = self._collect_named_properties(names)
            for value in props.values():
                raw = self._as_blob_bytes(value)
                if raw is None:
                    continue
                for slot in ecam_profile_parser.parse_profile_names(
                    raw, self._profile()
                ):
                    slots[slot.index] = slot
        if not slots:
            # Fallback: 0xA4 frame read on the response mailbox.
            self.send_frame(
                ecam_builder.build_profile_names(1, self.n_profiles, self._profile())
            )
            frame = self._wait_answer(ecam_builder.REQ_PROFILE_NAMES)
            if frame is not None:
                for slot in ecam_profile_parser.parse_profile_names(
                    frame, self._profile()
                ):
                    slots[slot.index] = slot
        return [slots[i] for i in sorted(slots)]

    def select_profile(self, index: int) -> bool:
        """Switch the active profile (session-gated ``0xA9``).

        Wakes a standby machine first. On striker a matching positive
        ack is required (the ``a9`` ack path updates ``EcamMachine.B``).
        On non-striker the app treats ``0xA9`` as fire-and-retry — its
        connect storm sends it ~11× and the 2026-10-14 cloud capture
        shows zero acks, while the machine still applies the selection
        (DECODED.md "Current profile — never fetched on non-striker").
        There is no machine-side read-back on Soul: after a nack-free
        send the asserted index becomes the truth, matching the app's
        ``UserData.USER_PROFILE_SELECTED`` model.
        """
        if not 1 <= index <= max(self.n_profiles, 1):
            raise ValueError(f"profile index {index} out of range 1..{self.n_profiles}")
        status = None
        if hasattr(self.transport, "get_monitor"):
            try:
                status = getattr(self.get_monitor(), "status_name", None)
            except (OSError, ValueError, RuntimeError) as err:
                logger.debug("monitor status probe failed: %s", err)
        if status in _STANDBY_STATUS_NAMES:
            self.wake()
        striker = (
            self._profile().session != ecam_profiles_mod.SESSION_DEVICE_CONNECTED_TS
        )
        republished = [n for n in self.settings_datapoints if "sett_profile" in n]
        if striker and self._mailbox() is None and republished:
            return self._select_profile_via_republish(index, republished)
        attempts = 1 if striker else 3
        for attempt in range(attempts):
            self._send_gated(ecam_builder.build_profile_select(index, self._profile()))
            try:
                frame = self._wait_answer(
                    ecam_builder.REQ_PROFILE_SELECT,
                    timeout=None if striker else min(self.response_timeout, 4.0),
                )
            except TimeoutError:
                return False
            if frame is None:
                continue  # expected on non-striker — see docstring
            try:
                profile, ok = ecam_answers.parse_a9_ack(frame)
            except ValueError:
                continue
            if ok and profile == index:
                self.current_profile = index
                return True
            if not ok:
                return False  # explicit nack — resending is pointless
        if striker:
            return False
        self.current_profile = index
        return True

    def _select_profile_via_republish(self, index: int, names: list[str]) -> bool:
        """Striker over the cloud: no ``0xA9`` ack arrives, so confirm the
        switch through the republished ``0x03EE`` register (0-based)."""
        self._send_gated(ecam_builder.build_profile_select(index, self._profile()))
        deadline = time.monotonic() + self.write_confirm_seconds
        poll = max(self.response_poll, 1.0)
        last_read: float | None = None
        while True:
            now = time.monotonic()
            if last_read is None or now - last_read >= 3.0:
                last_read = now
                try:
                    self.send_frame(
                        ecam_builder.build_read_param(
                            self.PARAM_CURRENT_PROFILE, self._profile()
                        )
                    )
                except (ConnectionError, OSError, RuntimeError) as err:
                    logger.debug("profile read-back request failed: %s", err)
            raw = self._republished_param(self.PARAM_CURRENT_PROFILE, names)
            if raw is not None and raw + 1 == index:
                self.current_profile = index
                return True
            if now >= deadline:
                return False
            time.sleep(poll)

    @property
    def selected_profile(self) -> int | None:
        """The last acknowledged ``0xA9`` profile index, if any."""
        return self.current_profile or None

    #: Param behind striker ``d286_mach_sett_profile`` — on striker it is
    #: the live selected-profile register (``f2()`` asserts the envelope
    #: param id). On the Soul it answers ``0x95`` but does NOT track
    #: ``0xA9`` selections — verified 2026-10-25: display on profile 2
    #: while the register still read 0. On non-striker it is only a
    #: boot-state hint, never truth (DECODED.md §335).
    PARAM_CURRENT_PROFILE: ClassVar[int] = 0x03EE

    def refresh_current_profile(self, *, force: bool = False) -> int | None:
        """Refresh :attr:`current_profile` — striker reads ``0x03EE``,
        non-striker keeps the last-asserted profile.

        On striker the register is read back whenever it is stale.
        On non-striker the app never asks the machine for the profile —
        ``0xA9`` is told-never-asked and ``0x03EE`` does not follow
        panel/app selects, so the read only seeds the initial state
        (when ``current_profile`` is still 0/unknown) and can never
        overwrite a selection this process asserted or confirmed.
        Throttled to :attr:`profile_poll_seconds`; the read runs under
        the session gate (§14.8).
        """
        striker = (
            self._profile().session != ecam_profiles_mod.SESSION_DEVICE_CONNECTED_TS
        )
        if not striker and self.current_profile:
            return self.current_profile  # last-asserted is the truth on Soul
        now = time.monotonic()
        if (
            not force
            and self._profile_polled_at
            and now - self._profile_polled_at < self.profile_poll_seconds
        ):
            return None
        republished = [n for n in self.settings_datapoints if "sett_profile" in n]
        if republished:
            # Over the cloud the machine answers the 0x95 read into a named
            # property (striker: ``d286_mach_sett_profile``), not a mailbox.
            # Routine polls only read the last republished value: an active
            # read needs a live session, so polling it every cycle kept a
            # handshake and registration going every few minutes, even in
            # standby. Only a forced refresh asks the machine again.
            self._profile_polled_at = now
            if force:
                try:
                    self._session().ensure_fresh()
                    self.send_frame(
                        ecam_builder.build_read_param(
                            self.PARAM_CURRENT_PROFILE, self._profile()
                        )
                    )
                except (ConnectionError, OSError, RuntimeError) as err:
                    logger.debug("profile read request failed: %s", err)
            raw = self._republished_param(self.PARAM_CURRENT_PROFILE, republished)
            if raw is not None:
                if not striker and self.current_profile:
                    return self.current_profile
                self.current_profile = raw + 1
                return self.current_profile
        if self._mailbox() is None:
            return None  # transports without a mailbox cannot answer 0x95
        self._profile_polled_at = now
        try:
            self._session().ensure_fresh()
        except (ConnectionError, OSError, RuntimeError) as err:
            logger.debug("session announce before profile read failed: %s", err)
        frame = self._read_param_frame(self.PARAM_CURRENT_PROFILE)
        if frame is None:
            return None
        raw = ecam_settings.parse_settings(frame).get(self.PARAM_CURRENT_PROFILE)
        if raw is None:
            return None
        if not striker and self.current_profile:
            return self.current_profile  # register can lag panel selects
        self.current_profile = raw + 1
        return self.current_profile

    # --- settings ---
    def get_settings(
        self,
        *,
        hints: Collection[str] | None = None,
        keys: Collection[str] | None = None,
    ) -> dict[str, int | None]:
        """Read writable settings as ``{key: raw_option_index}``.

        Republished ``dNNN`` ``95``-blobs are read first; settings without
        a stored blob fall back to a ``0x95`` mailbox read. Capability-
        gated settings the map marks unsupported are omitted.

        ``hints`` narrows the re-requested datapoints to names containing
        one of the hint substrings (``datapoint_hint`` semantics) — the
        HA coordinator passes the entity-backed hints so the periodic
        refresh queues ~3 GETs instead of the full six (observed
        2026-10-30: the full lane burst-starved interactive commands on
        the one-command-per-poll drain). ``keys`` narrows the evaluated
        settings to the given map keys — entities refreshing a single
        setting pass their own key so sibling keys don't each sink into
        a seconds-long ``0x95`` fallback.
        """
        names = self.settings_datapoints
        if hints is not None:
            names = [n for n in names if any(h in n for h in hints)]
        merged: dict[int, int] = {}
        if names:
            props = self._collect_named_properties(names)
            for value in props.values():
                raw = self._as_blob_bytes(value)
                if raw is not None:
                    merged.update(ecam_settings.parse_settings(raw))
        out: dict[str, int | None] = {}
        for key, setting in ecam_settings.SETTING_OPTION_MAPS.items():
            if keys is not None and key not in keys:
                continue
            if self.capabilities and not self.capabilities.get(
                setting.capability, True
            ):
                continue
            raw = merged.get(setting.param_id)
            if raw is None:
                frame = self._read_param_frame(setting.param_id)
                if frame is not None:
                    raw = ecam_settings.parse_settings(frame).get(setting.param_id)
            out[key] = raw
        return out

    def _machine_in_standby(self) -> bool:
        """True when the monitor reports a standby-like status."""
        if not hasattr(self.transport, "get_monitor"):
            return False
        try:
            status = getattr(self.get_monitor(), "status_name", None)
        except (OSError, ValueError, RuntimeError) as err:
            logger.debug("monitor status probe failed: %s", err)
            return False
        return status in _STANDBY_STATUS_NAMES

    def setting_options(self, key: str) -> dict[int, str]:
        """The options of a writable setting this model offers (index -> label).

        The map's ``setting_levels`` caps how many levels count, like the app,
        which offers as many coffee temperatures as the machine reports in
        param 194 (three on the Eletta Explore, four on the Soul).
        """
        setting = ecam_settings.SETTING_OPTION_MAPS.get(key)
        if setting is None:
            raise ValueError(f"unknown setting {key!r}")
        levels = self.setting_levels.get(key, setting.default_levels)
        if levels is None:
            return dict(setting.options)
        return {i: label for i, label in setting.options.items() if i < levels}

    def set_setting(self, key: str, option_index: int) -> bool:
        """Write a writable setting (session-gated ``0x90`` + ack/read-back).

        Follows protocol.md §14.5: ``device_connected`` announce (via
        :meth:`_send_gated`) → ``0x90``. §14.5 woke the machine for its test;
        by product decision this library never wakes it — configuration
        writes are attempted in standby as well: the machine processes
        ``data_request`` while ``in_standby`` (§14.8 — ``0xA2`` reads were
        answered there) and the official app exposes config changes in
        standby (only profile selection is gated). §14.5 confirmed the
        commits on the machine's display and recorded no ack for them, so
        the ack is treated as optional: the write counts as committed when
        a read-back — mailbox answer or the republished ``dNNN`` backing
        property — shows the new value. An unconfirmed write is retried
        once with a fresh session announce — the machine rate-limits and
        drops frames under load (observed 2026-10-14).

        Returns ``True`` when the write is confirmed and ``False`` when the
        machine nacked it or reports a different value. Raises
        ``ValueError`` for unknown keys/options and ``TimeoutError`` when
        neither an ack nor a read-back arrives.
        """
        setting = ecam_settings.SETTING_OPTION_MAPS.get(key)
        if setting is None:
            raise ValueError(f"unknown setting {key!r}")
        options = self.setting_options(key)
        if option_index not in options:
            raise ValueError(
                f"option {option_index} out of range for {key!r} "
                f"(allowed: {sorted(options)})"
            )
        return self._write_setting_confirmed(
            key,
            ecam_builder.build_write_param(
                setting.param_id, option_index, self._profile()
            ),
            setting.param_id,
            option_index,
            setting.datapoint_hint,
        )

    def _confirm_param_write(
        self, key: str, param_id: int, expected: int, datapoint_hint: str
    ) -> str:
        """Post-write confirmation shared by option and bit writes.

        Polls the mailbox (``0x90`` ack + the ``0x95`` read-back already on
        the wire) and re-requests the republished ``dNNN`` backing property
        until the new value shows or the timeout expires. Returns
        ``"confirmed"``, ``"rejected"`` (explicit nack) or ``"stale"``
        (a different value seen — worth a retry)."""

        datapoint = next(
            (
                name
                for name in self.settings_datapoints or []
                if datapoint_hint and datapoint_hint in name
            ),
            None,
        )
        request = self._property_requester()
        deadline = time.monotonic() + self.write_confirm_seconds
        # Over the cloud each poll is an HTTP GET; don't hammer it.
        poll = self.response_poll if self._mailbox() else max(self.response_poll, 1.0)
        last_request: float | None = None
        acked = False
        seen: int | None = None
        while True:
            frame = self._pop_response_frame()
            if frame is not None:
                if ecam_answers.is_sync_timeout(frame):
                    raise TimeoutError(f"machine aborted the write of {key!r} (0xE1)")
                try:
                    answer = ecam_answers.answer_id(frame)
                except ValueError:
                    answer = None
                if answer == ecam_builder.REQ_WRITE_PARAM:
                    param, ok = ecam_answers.parse_write_ack(frame)
                    if param == param_id:
                        if not ok:
                            self._session().invalidate()
                            return "rejected"
                        acked = True
                elif answer == ecam_builder.REQ_READ_PARAM:
                    value = ecam_settings.parse_settings(frame).get(param_id)
                    seen = value if value is not None else seen
                if seen == expected:
                    return "confirmed"
                continue
            now = time.monotonic()
            if datapoint:
                # Cloud: no request_property; the 0x95 read sent after the
                # write makes the machine republish the backing property.
                if request is not None and (
                    last_request is None or now - last_request >= 3.0
                ):
                    last_request = now
                    try:
                        request(datapoint)
                    except (OSError, ValueError, RuntimeError) as err:
                        logger.debug("request_property(%s) failed: %s", datapoint, err)
                raw = self._as_blob_bytes(self._named_value(datapoint))
                value = (
                    ecam_settings.parse_settings(raw).get(param_id)
                    if raw is not None
                    else None
                )
                seen = value if value is not None else seen
                if seen == expected:
                    return "confirmed"
            if now >= deadline:
                break
            if getattr(self.transport, "wait_datapoint", None) is not None:
                self._wait_datapoint(deadline - time.monotonic())
            else:
                time.sleep(poll)
        logger.debug(
            "param write (%s=%s) unconfirmed: acked=%s last_seen=%s",
            key,
            expected,
            acked,
            seen,
        )
        if seen is None:
            if acked:
                return "confirmed"
            raise TimeoutError(
                f"machine neither acknowledged nor republished setting {key!r}"
            )
        return "stale"

    def _read_param_value(self, param_id: int, datapoint_hint: str = "") -> int | None:
        """Current u32 of a parameter — republished ``dNNN`` first, then a
        ``0x95`` mailbox read.

        The named property is re-requested before reading so a stale
        last-published value is less likely to be used as a merge base.
        """
        datapoint = next(
            (
                name
                for name in self.settings_datapoints or []
                if datapoint_hint and datapoint_hint in name
            ),
            None,
        )
        if datapoint:
            request = self._property_requester()
            if request is not None and self._machine_reachable():
                try:
                    self._upstream_call(request, datapoint)
                except (OSError, ValueError, RuntimeError) as err:
                    logger.debug("request_property(%s) failed: %s", datapoint, err)
            # The machine serves ~one queued GET per poll cycle and the
            # answer arrives as a republish of the property itself
            # (protocol.md §13 — `0x95` replies for settings don't use the
            # data_response mailbox), so poll the store for a few seconds.
            deadline = time.monotonic() + min(self.response_timeout, 4.0)
            while True:
                raw = self._as_blob_bytes(self._named_value(datapoint))
                if raw is not None:
                    value = ecam_settings.parse_settings(raw).get(param_id)
                    if value is not None:
                        return value
                if time.monotonic() >= deadline or not self._machine_reachable():
                    break
                self._wait_datapoint(deadline - time.monotonic())
        frame = self._read_param_frame(param_id)
        if frame is None:
            return None
        return ecam_settings.parse_settings(frame).get(param_id)

    def _read_param_frame(self, param_id: int, *, retries: int = 1) -> bytes | None:
        """Send a ``0x95`` param read and wait for its mailbox answer.

        The machine drops ``data_request`` frames when busy or
        rate-limited (observed 2026-10-14 — whole read batches went
        unanswered), so an unanswered read is retried ``retries`` times
        before giving up. Session commands appear to be processed only
        while a session is live (§14.8 — reads went silent on dead
        sessions while ``0xA2`` answered), so the gate is refreshed
        first; an announce failure is tolerated.
        """
        try:
            self._session().ensure_fresh()
        except (ConnectionError, OSError, RuntimeError) as err:
            logger.debug("session announce before param read failed: %s", err)
        if not self._machine_reachable():
            return None  # dead machine cannot answer the mailbox
        frame: bytes | None = None
        for _ in range(retries + 1):
            self.send_frame(ecam_builder.build_read_param(param_id, self._profile()))
            frame = self._wait_answer(ecam_builder.REQ_READ_PARAM)
            if frame is not None:
                break
        return frame

    def get_setting_bits(self, *, refresh: bool = True) -> dict[str, bool | None]:
        """Read boolean bit settings as ``{key: on/off}`` (param ``0x003F``).

        Same read strategy as :meth:`get_settings`: republished ``dNNN``
        ``95``-blobs first, ``0x95`` mailbox read for params without one.
        Capability-gated settings the map marks unsupported are omitted;
        unreadable params yield ``None`` — never a fabricated ``False``.

        ``refresh=False`` harvests only what is already in the property
        store — no ``request_property`` GETs and no ``0x95`` fallback.
        Used by the HA coordinator's tracking poll: ``get_settings``
        refreshes the store first, then this reads param ``0x003F`` off
        it without queuing a second GET round (protocol.md §14.11 —
        republished ``dNNN`` is the WiFi read channel).
        """
        merged: dict[int, int] = {}
        if self.settings_datapoints:
            if refresh:
                props = self._collect_named_properties(self.settings_datapoints)
            else:
                props = {
                    name: value
                    for name in self.settings_datapoints
                    if (value := self._named_value(name)) is not None
                }
            for value in props.values():
                raw = self._as_blob_bytes(value)
                if raw is not None:
                    merged.update(ecam_settings.parse_settings(raw))
        needed: dict[int, list[str]] = {}
        for key, setting in ecam_settings.SETTING_BIT_MAPS.items():
            if self.capabilities and not self.capabilities.get(
                setting.capability, True
            ):
                continue
            needed.setdefault(setting.param_id, []).append(key)
        out: dict[str, bool | None] = {}
        for param_id, keys in needed.items():
            raw = merged.get(param_id)
            if raw is None and refresh:
                frame = self._read_param_frame(param_id)
                if frame is not None:
                    raw = ecam_settings.parse_settings(frame).get(param_id)
            bits = ecam_settings.settings_bits(param_id, raw) if raw is not None else {}
            for key in keys:
                out[key] = bits.get(key)
        return out

    def set_setting_bit(self, key: str, on: bool) -> bool:
        """Flip a boolean flag inside a shared param word (``0x90`` write).

        Reads the param's current u32 first — the flag is merged so
        unrelated bits survive (the app's ``f0`` write does exactly this;
        protocol.md §14.8). Standby does not block configuration writes:
        the machine processes ``data_request`` while ``in_standby`` and
        the app exposes these toggles there. An unreadable base value
        aborts with ``TimeoutError`` — a blind write could clobber other
        settings. Returns ``True`` on confirmed state, ``False`` when the
        machine reports a different value.
        """
        setting = ecam_settings.SETTING_BIT_MAPS.get(key)
        if setting is None:
            raise ValueError(f"unknown bit setting {key!r}")
        raw = self._read_param_value(setting.param_id, setting.datapoint_hint)
        if raw is None:
            raise TimeoutError(
                f"could not read the current value of param "
                f"0x{setting.param_id:04x}; refusing a blind write of {key!r}"
            )
        new = ecam_settings.merge_setting_bit(raw, setting, on)
        if new == raw:
            return True  # already in the desired state — no wire traffic
        return self._write_setting_confirmed(
            key,
            ecam_builder.build_write_param(setting.param_id, new, self._profile()),
            setting.param_id,
            new,
            setting.datapoint_hint,
        )

    def _write_setting_confirmed(
        self,
        key: str,
        frame: bytes,
        param_id: int,
        expected: int,
        datapoint_hint: str,
    ) -> bool:
        """Send a ``0x90`` param write and confirm, retrying once.

        The machine drops frames when busy/rate-limited (observed
        2026-10-14 — a write was acked ``ok`` yet the param republished
        the old value). An unconfirmed first attempt re-announces the
        session and resends the same write — idempotent, the merged
        value is unchanged. The read-back follows each write.
        """
        for attempt in range(2):
            self._send_gated(frame)
            self.send_frame(ecam_builder.build_read_param(param_id, self._profile()))
            try:
                result = self._confirm_param_write(
                    key, param_id, expected, datapoint_hint
                )
            except TimeoutError:
                if attempt:
                    raise
                result = "stale"
            if result == "confirmed":
                return True
            if result == "rejected":
                return False  # an explicit nack — resending is pointless
            # "stale": the write was likely ignored — re-announce and
            # resend (idempotent, the merged value is unchanged).
            if attempt == 0:
                self._session().invalidate()
            else:
                return False
        return False

    # --- catalogue ---
    def declared_catalog(self) -> ecam_catalog.RecipeCatalogue:
        """The advisory catalogue declared by the app's model table.

        Uses ``model_ref.recipe_declaration`` (an ``appModelId`` whose
        table entry stands in for this model) or else
        ``model_ref.appModelId``. Empty when the table declares no recipes.
        """
        model = self.model_ref.get("recipe_declaration") or self.model_ref.get(
            "appModelId"
        )
        return ecam_catalog.build_declared_catalog(model)

    def read_catalog(self, *, settle: float = 0.5) -> ecam_catalog.RecipeCatalogue:
        """Build the recipe catalogue.

        Machines that publish recipe datapoints are read per-name and
        parsed; maps without ``catalog_datapoints`` (striker models) get
        the model-table declaration instead.
        """
        if not any(
            not self._is_profile_names_datapoint(n) for n in self.catalog_datapoints
        ):
            # No recipe datapoints (striker models may list only their
            # profile-name blobs here).
            return self.declared_catalog()
        logger.debug(
            "read_catalog: collecting %d catalogue datapoints "
            "(one-payload-per-poll lane — protocol.md §14.12)",
            len(self.catalog_datapoints),
        )
        props = self._collect_named_properties(self.catalog_datapoints, settle=settle)
        catalog = ecam_catalog.build_catalog(
            {name: {"value": value} for name, value in props.items()}
        )
        logger.debug(
            "read_catalog: %d/%d datapoints answered → %d beverages, "
            "%d descriptors, priority lists %s, stats=%s",
            len(props),
            len(self.catalog_datapoints),
            len(catalog.beverages),
            sum(1 for b in catalog.beverages.values() if b.ranges),
            {p: len(o) for p, o in catalog.priority_lists.items()},
            catalog.stats,
        )
        return catalog

    def _declared(self) -> ecam_catalog.RecipeCatalogue:
        """Model-table catalogue, loaded once — no machine traffic."""
        if self._declared_cache is None:
            self._declared_cache = self.declared_catalog()
        return self._declared_cache

    def _descriptor_property_name(self, beverage_id: int) -> str | None:
        """Datapoint holding the recipe's factory ``0xB0`` descriptor.

        Builtin drinks: ``d{index:03d}_rec_<label>`` with ``index`` the
        1-based position in ``recipe_beverage_order`` (LAN captures
        ``lan_d001…d021``); the bean drink ``0xC8`` is ``d022_beansystem_1``
        (protocol.md §11). ``None`` when the map doesn't list it.
        """
        if ecam_params.is_bean_beverage(beverage_id):
            prefix = "d022_beansystem_"
        else:
            try:
                index = self.recipe_beverage_order.index(beverage_id) + 1
            except ValueError:
                return None
            prefix = f"d{index:03d}_rec_"
        return next((n for n in self.catalog_datapoints if n.startswith(prefix)), None)

    def _read_single(self, name: str) -> Any | None:
        """One named GET (+ settle); ``None`` if the machine didn't answer."""
        props = self._collect_named_properties([name], settle=self.response_timeout)
        return props.get(name)

    def _descriptor_bounds(self, beverage_id: int) -> dict[int, tuple[int, int, int]]:
        """``(min, default, max)`` per tag — ONE GET, cached for the process.

        Factory descriptors never change, so a successful read is final;
        a failed read returns ``{}`` and is retried by the next caller.
        """
        name = self._descriptor_property_name(beverage_id)
        with self._fetch_lock:  # concurrent callers share one read
            cached = self._descriptor_cache.get(beverage_id)
            if cached is not None:
                logger.debug(
                    "descriptor bounds: cache hit beverage=%s (%d tags)",
                    beverage_id,
                    len(cached),
                )
                return cached
            if name is None:
                logger.debug(
                    "descriptor bounds: no datapoint mapped for beverage=%s",
                    beverage_id,
                )
                return {}
            logger.debug(
                "descriptor bounds: fetching %s for beverage=%s", name, beverage_id
            )
            value = self._read_single(name)
            if value is None:
                logger.debug(
                    "descriptor bounds: %s unanswered for beverage=%s",
                    name,
                    beverage_id,
                )
                return {}
            catalog = ecam_catalog.build_catalog({name: {"value": value}})
            beverage = catalog.beverages.get(beverage_id)
            ranges = dict(beverage.ranges) if beverage else {}
            if ranges:
                self._descriptor_cache[beverage_id] = ranges
            logger.debug(
                "descriptor bounds: %s → %d tags for beverage=%s",
                name,
                len(ranges),
                beverage_id,
            )
            return ranges

    def seed_catalog_from_properties(self, properties: Mapping[str, Any]) -> int:
        """Fill the descriptor + menu-order caches from a bulk snapshot.

        ``properties`` is ``{datapoint name: base64 value}`` — the cloud
        ``properties.json`` fetch (the app's one-shot store sync,
        research.md R11). Only this map's ``catalog_datapoints`` are
        considered and only the slow-changing families are taken:
        ``0xB0`` factory descriptors and ``0xA8`` menu orders. Per-profile
        ``0xA6`` recipe *values* are deliberately NOT seeded — the cloud
        copy can be stale (protocol.md §13) and a stale value would brew
        the wrong amount; those stay a live read. Returns the number of
        descriptors seeded (0 → the caller keeps the lazy LAN path).
        """
        self._index_recipe_datapoints(properties)
        wanted = set(self.catalog_datapoints)
        snapshot = {
            name: {"value": value}
            for name, value in properties.items()
            if name in wanted and value
        }
        logger.debug(
            "cloud catalogue seed: %d properties in, %d catalogue "
            "datapoints matched of %d declared",
            len(properties),
            len(snapshot),
            len(wanted),
        )
        if not snapshot:
            return 0
        catalog = ecam_catalog.build_catalog(snapshot)
        with self._fetch_lock:
            seeded = 0
            for bev_id, beverage in catalog.beverages.items():
                if beverage.ranges:
                    self._descriptor_cache[bev_id] = dict(beverage.ranges)
                    seeded += 1
            priorities = {
                profile: list(order)
                for profile, order in catalog.priority_lists.items()
                if order
            }
            self._priority_cache.update(priorities)
            self._favorite_cache.update(catalog.favorite_lists)
        logger.debug(
            "cloud catalogue seed: %d descriptors cached, %d priority "
            "lists %s, beverages parsed=%d, stats=%s",
            seeded,
            len(priorities),
            {p: len(o) for p, o in priorities.items()},
            len(catalog.beverages),
            catalog.stats,
        )
        return seeded

    def _index_recipe_datapoints(self, properties: Mapping[str, Any]) -> None:
        """Index profile-recipe datapoint names and extra beverages.

        Striker machines publish every profile recipe to the cloud under
        names without a usable formula, so the ``(profile, beverage)`` →
        name index is taken from the blobs themselves. The values are not
        kept: brews still read them live (``_fetch_profile_recipe``).
        Beverages missing from the model table (cold brew, custom slots)
        are remembered for ``beverage_catalog``.
        """
        index: dict[tuple[int, int], str] = {}
        recipes: dict[str, dict[str, Any]] = {}
        custom_names: dict[int, str] = {}
        for name, blob in ecam_catalog.iter_blobs(dict(properties)):
            payload = blob.get("payload")
            if (
                blob.get("crc_valid")
                and blob["family"] == ecam_catalog.FAMILY_CUSTOM_NAMES
                and payload is not None
            ):
                for slot, text in ecam_catalog.decode_custom_names(payload).items():
                    custom_names[_CUSTOM_SLOT_BASE + slot] = text
                continue
            if (
                blob.get("crc_valid")
                and blob["family"] == ecam_catalog.FAMILY_PROFILE_RECIPE
                and payload is not None
                and len(payload) >= 2
            ):
                index.setdefault((payload[0], payload[1]), name)
                # Re-encode the blob itself rather than properties[name]:
                # inside a JSON bundle the iterated name is the composite
                # "<datapoint>/<key>", which is not a key of the snapshot
                # (a lookup there raised KeyError and killed the whole
                # seed — cremalink-ha#19).
                recipes[name] = {"value": b64encode(blob["frame"]).decode()}
        if custom_names:
            with self._fetch_lock:
                self._custom_names.update(custom_names)
        if not index:
            return
        declared = self._declared().beverages
        extra = {
            bev_id: bev
            for bev_id, bev in ecam_catalog.build_catalog(recipes).beverages.items()
            if bev_id not in declared or bev.kind == "custom"
        }
        with self._fetch_lock:
            self._recipe_datapoints.update(index)
            self._recipe_beverage_ids = frozenset(bev for _, bev in index)
            self._seeded_beverages.update(extra)
        logger.debug(
            "cloud catalogue seed: %d recipe datapoints indexed, extra beverages %s",
            len(index),
            sorted(extra),
        )

    def custom_recipe_names(self) -> dict[int, str]:
        """Custom recipe names by beverage id, as the last cloud seed saw them."""
        return dict(self._custom_names)

    def _priority_property_name(self, profile_slot: int) -> str | None:
        # Soul: ``dNNN_<p>_rec_priority``; striker: ``dNNN_recipe_priority_<p>``.
        suffixes = (f"_{profile_slot}_rec_priority", f"_recipe_priority_{profile_slot}")
        return next((n for n in self.catalog_datapoints if n.endswith(suffixes)), None)

    def favorite_beverages(self, profile_slot: int | None = None) -> list[int] | None:
        """The profile's favourite drinks in favourite order, or ``None``.

        Read from the cloud snapshot (``dNNN_favorite_priority_<p>``, family
        ``0xAC``) together with the catalogue seed — no machine request.
        ``None`` means unknown (no such datapoint, or no snapshot yet); an
        empty list means the profile has no favourites.
        """
        favorites = self._favorite_cache.get(profile_slot or self.current_profile or 1)
        return None if favorites is None else list(favorites)

    def publishes_favorites(self) -> bool:
        """Whether this machine keeps a favourites list of its own.

        From the device map: the Eletta Explore has one datapoint per
        profile (``dNNN_favorite_priority_<p>``), the PrimaDonna Soul none.
        """
        return any("favorite_priority" in name for name in self.catalog_datapoints)

    def recipe_priority_loaded(self, profile_slot: int | None = None) -> bool:
        """Whether the profile's drink-menu order has been read already."""
        return (profile_slot or self.current_profile or 1) in self._priority_cache

    def _priority_list(self, profile_slot: int, *, fetch: bool) -> list[int]:
        """Profile drink-menu order (``a8f0``) — one GET per profile, cached."""
        cached = self._priority_cache.get(profile_slot)
        if cached is not None:
            logger.debug(
                "priority list: cache hit profile=%s (%d entries)",
                profile_slot,
                len(cached),
            )
            return cached
        if not fetch:
            return []
        name = self._priority_property_name(profile_slot)
        if name is None:
            logger.debug("priority list: no datapoint for profile=%s", profile_slot)
            return []
        with self._fetch_lock:  # concurrent callers share one read
            cached = self._priority_cache.get(profile_slot)
            if cached is not None:
                return cached
            logger.debug(
                "priority list: fetching %s for profile=%s", name, profile_slot
            )
            value = self._read_single(name)
            if value is None:
                logger.debug(
                    "priority list: %s unanswered for profile=%s", name, profile_slot
                )
                return []
            catalog = ecam_catalog.build_catalog({name: {"value": value}})
            order = list(catalog.priority_lists.get(profile_slot) or [])
            if order:
                self._priority_cache[profile_slot] = order
            logger.debug(
                "priority list: %s → %s for profile=%s", name, order, profile_slot
            )
            return order

    @staticmethod
    def _as_blob_bytes(value: Any) -> bytes | None:
        """Decode a property value (b64 str or bytes) to raw blob bytes."""
        if isinstance(value, (bytes, bytearray)):
            return bytes(value)
        if isinstance(value, str):
            try:
                return b64decode("".join(value.split()))
            except (ValueError, TypeError):
                return None
        return None
