"""
This module defines the state management for the local server application.
It centralizes all runtime data, including device configuration, cryptographic
keys, command queues, and the latest received device data.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from cremalink.local_server_app import protocol
from cremalink.local_server_app.logging import (
    log_event,
)

if TYPE_CHECKING:
    from cremalink.local_server_app.config import ServerSettings


class LocalServerState:
    """
    Manages the runtime state of the local server in a thread-safe manner.

    This class acts as a state machine, holding all information related to the
    device connection, including credentials, cryptographic session keys,
    pending commands, and the most recent data snapshots (monitor and properties).
    An asyncio.Lock is used to prevent race conditions when accessing state
    from different asynchronous tasks.
    """

    def __init__(self, settings: ServerSettings, logger):
        """
        Initializes the state with default values.

        Args:
            settings: The application's configuration settings.
            logger: The application's logger instance.
        """
        self.settings = settings
        self.logger = logger
        # --- Device Configuration ---
        self.dsn: str | None = None
        self.device_ip: str | None = None
        self.device_scheme: str = "https"
        self.lan_key: str | None = None
        # --- Session & Command State ---
        self.seq: int = 0
        self.command_queue: deque[str] = deque()
        self.command_payload: str = protocol.build_empty_payload(self.seq)
        self.last_command: str | None = None
        self.registered: bool = False

        # --- Cryptographic Keys & IVs ---
        self.app_sign_key: bytes | None = None
        self.app_crypto_key: bytes | None = None
        self.app_iv_seed: bytes | None = None
        self.dev_crypto_key: bytes | None = None
        self.dev_iv_seed: bytes | None = None

        # --- Key Exchange Parameters ---
        self.random_2: str = self._generate_random_2()
        self.time_2: str = self._generate_time_2()

        # --- Data Snapshots ---
        self.last_monitor: dict[str, Any] | dict = {}
        self.last_monitor_raw: dict[str, Any] = {}
        self.last_monitor_b64: str | None = None
        self.last_monitor_received_at: float | None = None
        self.last_monitor_command_sent_at: float | None = None
        self._monitor_command_payloads: set[str] = set()
        #: Set by the consumer (HA coordinator) from the monitor status —
        #: jobs drop to their standby cadence so a sleeping machine is not
        #: flooded with monitor/keepalive traffic it cannot use.
        self.machine_asleep: bool = False
        #: Set by every queue_* append so the nudger's sleep loop wakes at
        #: once — queued work (e.g. a wake frame during standby) is edge-
        #: detected within a tick instead of waiting out a 30 s interval.
        self.work_enqueued = asyncio.Event()
        #: Incremented alongside work_enqueued on every queue_* append —
        #: the nudger's edge check compares against the value seen at its
        #: previous tick, so enqueues landing between standby ticks count
        #: as fresh work even when the queue never read empty in between.
        self.enqueue_seq = 0
        # Names of property GETs still sitting in the queue — identical
        # GETs are idempotent (the republish answers every waiter), so a
        # second request for a name already queued is a no-op. Keeps
        # re-request loops and the periodic settings lane from stacking
        # duplicates on the one-command-per-poll drain (observed
        # 2026-10-30: a recipe GET waited ~19 s behind stacked bursts).
        self._property_get_pending: set[str] = set()
        self.last_properties: dict[str, Any] = {}
        self.last_properties_received_at: float | None = None
        self._monitor_request_pending = False
        self._properties_request_pending = False
        self.monitor_property_name: str | None = None
        self.data_request_property_name: str | None = None
        # Per-property store keyed by datapoint name (any `value` datapoint
        # and every entry of a `properties` block lands here) plus the
        # `data_response` response mailbox (1-deep, last-write-wins).
        self.properties_by_name: dict[str, dict[str, Any]] = {}
        self.data_response_property_name: str = "data_response"
        self._response_mailbox: deque[dict[str, Any]] = deque(maxlen=16)

        # --- LAN session liveness markers (issue lodzen/cremalink#4) ---
        # `last_commands_poll_at` advances every time the machine polls
        # `commands.json`; `last_key_exchange_at` marks the last completed
        # key exchange. The session job uses both to tell a live session
        # from a hollow one.
        self.last_commands_poll_at: float | None = None
        self.last_key_exchange_at: float | None = None
        # Throttles re-registration attempts while the session is down so a
        # dead machine isn't POSTed at nudger cadence (every ~1 s).
        self.last_register_attempt_at: float | None = None

        # Datapoint generation counter — bumped on every datapoint that
        # lands (property, mailbox, monitor). `/wait_datapoint` waiters
        # pass the seq they last saw and block until it differs — a
        # datapoint arriving between the caller's last harvest and the
        # wait call can never be missed.
        self._datapoint_seq = 0

        # --- Concurrency Control ---
        self.lock = asyncio.Lock()

        self._load_server_settings()

    # --- helpers ---
    def _generate_random_2(self) -> str:
        """Generates the server-side random value for key exchange."""
        if self.settings.fixed_random_2:
            return self.settings.fixed_random_2
        return base64.b64encode(os.urandom(12)).decode("utf-8")

    def _generate_time_2(self) -> str:
        """Generates the server-side timestamp for key exchange."""
        if self.settings.fixed_time_2:
            return self.settings.fixed_time_2
        return str(int(time.time() * 1000))

    # --- lifecycle ---
    async def configure(
        self,
        dsn: str,
        device_ip: str,
        lan_key: str,
        device_scheme: str = "https",
        monitor_property_name: str | None = None,
        data_request_property_name: str | None = None,
    ) -> None:
        """
        Configures the state with new device details and resets the session.
        If the device details are unchanged, this is a no-op.
        """
        async with self.lock:
            # Check if configuration is for the same device and keys are already set up.
            same_device = (
                self.dsn == dsn
                and self.device_ip == device_ip
                and self.lan_key == lan_key
                and self.monitor_property_name == monitor_property_name
                and self.data_request_property_name == data_request_property_name
                and self.app_crypto_key
                and self.dev_crypto_key
            )
            if same_device:
                self.log("configure_noop", {"dsn": dsn, "device_ip": device_ip})
                return

            # Reset the entire state for the new device configuration.
            self.dsn = dsn
            self.device_ip = device_ip
            self.device_scheme = device_scheme or "https"
            self.lan_key = lan_key
            self.monitor_property_name = monitor_property_name
            self.data_request_property_name = data_request_property_name
            self.seq = 0
            self.command_queue = deque()
            self.command_payload = protocol.build_empty_payload(self.seq)
            self.app_sign_key = None
            self.app_crypto_key = None
            self.app_iv_seed = None
            self.dev_crypto_key = None
            self.dev_iv_seed = None
            self.random_2 = self._generate_random_2()
            self.time_2 = self._generate_time_2()
            self.registered = False
            self.last_monitor = {}
            self.last_monitor_raw = {}
            self.last_monitor_b64 = None
            self.last_monitor_received_at = None
            self.last_monitor_command_sent_at = None
            self._monitor_command_payloads.clear()
            self._property_get_pending.clear()
            self._monitor_request_pending = False
            self.last_properties = {}
            self.last_properties_received_at = None
            self._properties_request_pending = False
            self.properties_by_name = {}
            self._response_mailbox.clear()
            self.last_commands_poll_at = None
            self.last_key_exchange_at = None
            self.last_register_attempt_at = None
        self.log(
            "configured", {"dsn": dsn, "device_ip": device_ip, "scheme": device_scheme}
        )
        await self._save_server_settings(
            dsn=self.dsn,
            device_ip=self.device_ip,
            lan_key=self.lan_key,
            device_scheme=self.device_scheme,
            monitor_property_name=self.monitor_property_name,
            data_request_property_name=self.data_request_property_name,
        )

    async def _save_server_settings(
        self,
        dsn: str,
        device_ip: str,
        lan_key: str,
        device_scheme: str,
        monitor_property_name: str | None,
        data_request_property_name: str | None,
    ):
        if self.settings.server_settings_path == "":
            return
        data = {
            "dsn": dsn,
            "device_ip": device_ip,
            "lan_key": lan_key,
            "device_scheme": device_scheme,
            "monitor_property_name": monitor_property_name,
            "data_request_property_name": data_request_property_name,
        }
        try:
            await asyncio.to_thread(self._write_settings_file, data)
            self.logger.info(f"State saved to {self.settings.server_settings_path}")
        except (OSError, TypeError, ValueError) as e:
            self.logger.error(f"Error saving state: {e}")

    def _write_settings_file(self, data: dict) -> None:
        with open(self.settings.server_settings_path, "w") as f:
            json.dump(data, f, indent=4)

    def _load_server_settings(self):
        if self.settings.server_settings_path == "":
            return
        try:
            with open(self.settings.server_settings_path, "r") as f:
                data = json.load(f)
            self.dsn = data.get("dsn")
            self.device_ip = data.get("device_ip")
            self.lan_key = data.get("lan_key")
            self.device_scheme = data.get("device_scheme")
            self.monitor_property_name = data.get("monitor_property_name")
            self.data_request_property_name = data.get("data_request_property_name")

            self.logger.info(f"State loaded from {self.settings.server_settings_path}")
        except (OSError, ValueError, TypeError, AttributeError) as e:
            self.logger.error(f"Error loading state: {e}")

    async def rekey(self) -> None:
        """Prepares a fresh LAN session (lodzen/cremalink#4).

        The machine only performs a key exchange on ``POST local_reg``
        (or on its own initiative) — a ``PUT`` on a live session is a
        pure keep-alive. Discarding our keys before registering therefore
        produces a hollow session: the machine keeps encrypting with the
        old keys while we can no longer decrypt anything. So this method
        now only resets the *registration* state — fresh ``random_2`` /
        ``time_2`` nonces and ``registered = False`` — while the derived
        keys, datapoint store, mailbox, and command queue are kept. The
        keys are replaced atomically by :meth:`init_crypto` when the
        machine answers the subsequent ``POST`` with a key exchange, so
        in-flight old-key datapoints keep decrypting until then.
        """
        async with self.lock:
            self.random_2 = self._generate_random_2()
            self.time_2 = self._generate_time_2()
            self.registered = False
            self.last_commands_poll_at = None
        self.logger.info("session_reset")

    async def init_crypto(self, random_1: str, time_1: str | int) -> None:
        """
        Derives and initializes all session keys using values from the key exchange.
        """
        if not self.lan_key:
            raise ValueError("LAN key not set; configure server first")

        async with self.lock:
            # Fresh server nonces per exchange (the app's
            # processLanModeKeyExchange does the same) — also correct for
            # exchanges the machine initiates without a prior POST.
            self.random_2 = self._generate_random_2()
            self.time_2 = self._generate_time_2()
            random_2, time_2 = self.random_2, self.time_2

        (
            app_sign_key,
            app_crypto_key,
            app_iv_seed,
            dev_crypto_key,
            dev_iv_seed,
        ) = protocol.derive_keys(
            self.lan_key, random_1, random_2, str(time_1), str(time_2)
        )

        async with self.lock:
            self.app_sign_key = app_sign_key
            self.app_crypto_key = app_crypto_key
            self.app_iv_seed = app_iv_seed
            self.dev_crypto_key = dev_crypto_key
            self.dev_iv_seed = dev_iv_seed
            self.seq = 0
            self.command_payload = protocol.build_empty_payload(self.seq)
            # A completed exchange — ours (after POST local_reg) or the
            # machine's own — proves the session is live again.
            self.registered = True
            self.last_key_exchange_at = time.monotonic()
        self.log("crypto_init", {"app_crypto_key": True, "dev_crypto_key": True})

    # --- state queries ---
    def is_configured(self) -> bool:
        """Returns True if the server has been configured with device details."""
        return bool(self.dsn and self.device_ip and self.lan_key)

    def keys_ready(self) -> bool:
        """Returns True if the cryptographic session keys have been derived."""
        return bool(self.app_crypto_key and self.app_iv_seed and self.app_sign_key)

    def session_live(self) -> bool:
        """True while a registered LAN session with valid keys is held.

        Drives the ``local_reg`` method choice (lodzen/cremalink#4):
        ``PUT`` keeps a live session alive / notifies it; ``POST`` starts
        a new session and always triggers a key exchange.
        """
        return bool(self.registered and self.keys_ready())

    def mark_commands_poll(self) -> None:
        """Record a ``commands.json`` poll from the machine."""
        self.last_commands_poll_at = time.monotonic()

    def set_machine_asleep(self, asleep: bool) -> None:
        """Switch the jobs between normal and standby polling cadence."""
        if asleep == self.machine_asleep:
            return
        self.machine_asleep = asleep
        self.log("machine_sleep_state", {"asleep": asleep})

    async def wait_for_commands_poll(
        self, timeout: float, *, since: float | None = None
    ) -> bool:
        """Wait until the machine polls ``commands.json`` after ``since``.

        ``PUT local_reg`` with ``notify: 1`` makes the machine poll within
        ~0.05–1.3 s; no poll inside ``timeout`` means the session is dead
        on the machine side.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.last_commands_poll_at is not None and (
                since is None or self.last_commands_poll_at > since
            ):
                return True
            await asyncio.sleep(0.1)
        return self.last_commands_poll_at is not None and (
            since is None or self.last_commands_poll_at > since
        )

    async def wait_for_key_exchange(
        self, timeout: float, *, since: float | None = None
    ) -> bool:
        """Wait until a key exchange completes after ``since``."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.last_key_exchange_at is not None and (
                since is None or self.last_key_exchange_at > since
            ):
                return True
            await asyncio.sleep(0.1)
        return self.last_key_exchange_at is not None and (
            since is None or self.last_key_exchange_at > since
        )

    # --- command queue ---
    async def queue_command(self, command: str) -> None:
        """Adds a high-level device command to the outgoing queue."""
        if not self.is_configured():
            raise ValueError("Server not configured")
        payload = {
            "seq_no": protocol.pad_seq(self.seq),
            "data": {
                "properties": [
                    {
                        "property": {
                            "base_type": "string",
                            "dsn": self.dsn,
                            "name": self.data_request_property_name,
                            "value": f"{command}\n",
                        }
                    }
                ]
            },
        }
        async with self.lock:
            if len(self.command_queue) >= self.settings.queue_max_size:
                raise OverflowError("Command queue is full")
            payload_str = json.dumps(payload, separators=(",", ":"))
            self.command_queue.append(payload_str)
            self.last_command = command
            self.enqueue_seq += 1
            self.work_enqueued.set()
        self.log("queue_command", {"command": command}, level=logging.DEBUG)

    async def queue_property_set(self, name: str, value: Any) -> None:
        """Adds a write for a single named datapoint to the outgoing queue.

        Same `properties` envelope as `queue_command`, but the property name
        is caller-provided (e.g. `device_connected` for session announcements).
        """
        if not self.is_configured():
            raise ValueError("Server not configured")
        payload = {
            "seq_no": protocol.pad_seq(self.seq),
            "data": {
                "properties": [
                    {
                        "property": {
                            "base_type": "string",
                            "dsn": self.dsn,
                            "name": name,
                            "value": str(value),
                        }
                    }
                ]
            },
        }
        async with self.lock:
            if len(self.command_queue) >= self.settings.queue_max_size:
                raise OverflowError("Command queue is full")
            self.command_queue.append(json.dumps(payload, separators=(",", ":")))
            self.enqueue_seq += 1
            self.work_enqueued.set()
        self.log("queue_property_set", {"name": name})

    async def queue_property_get(self, name: str) -> None:
        """Adds a request for a single named datapoint to the queue."""
        if not self.is_configured():
            return
        get_cmd = {
            "cmds": [
                {
                    "cmd": {
                        "cmd_id": 1,
                        "data": "",
                        "method": "GET",
                        "resource": f"property.json?name={name}",
                        "uri": "/local_lan/property/datapoint.json",
                    }
                }
            ]
        }
        async with self.lock:
            if name in self._property_get_pending:
                self.log(
                    "queue_property_get_dedup", {"name": name}, level=logging.DEBUG
                )
                return
            if len(self.command_queue) >= self.settings.queue_max_size:
                raise OverflowError("Command queue is full")
            self.command_queue.append(
                json.dumps(
                    {"seq_no": protocol.pad_seq(self.seq), "data": get_cmd},
                    separators=(",", ":"),
                )
            )
            self._property_get_pending.add(name)
            self.enqueue_seq += 1
            self.work_enqueued.set()
        self.log("queue_property_get", {"name": name}, level=logging.DEBUG)

    async def queue_monitor(self) -> None:
        """Adds a request for the device's monitoring status to the queue."""
        if not self.is_configured():
            return
        monitor_cmd = {
            "cmds": [
                {
                    "cmd": {
                        "cmd_id": 1,
                        "data": "",
                        "method": "GET",
                        "resource": f"property.json?name={self.monitor_property_name}",
                        "uri": "/local_lan/property/datapoint.json",
                    }
                }
            ]
        }
        async with self.lock:
            if self._monitor_request_pending:
                return
            payload = json.dumps(
                {"seq_no": protocol.pad_seq(self.seq), "data": monitor_cmd},
                separators=(",", ":"),
            )
            self.command_queue.append(payload)
            self._monitor_command_payloads.add(payload)
            self._monitor_request_pending = True
            self.enqueue_seq += 1
            self.work_enqueued.set()
        self.log("queue_monitor", level=logging.DEBUG)

    async def queue_properties(self) -> None:
        """Adds a request for all device properties to the queue."""
        if not self.is_configured():
            return
        properties_cmd = {
            "cmds": [
                {
                    "cmd": {
                        "cmd_id": 1,
                        "data": "",
                        "method": "GET",
                        "resource": "property.json?name=''",
                        "uri": "/local_lan/property/datapoint.json",
                    }
                }
            ]
        }
        async with self.lock:
            if self._properties_request_pending:
                return
            self.command_queue.append(
                json.dumps(
                    {"seq_no": protocol.pad_seq(self.seq), "data": properties_cmd},
                    separators=(",", ":"),
                )
            )
            self._properties_request_pending = True
            self.enqueue_seq += 1
            self.work_enqueued.set()
        self.log("queue_properties")

    async def next_command_payload(self) -> dict[str, Any]:
        """
        Retrieves the next command from the queue for sending to the device.
        If the queue is empty, it returns an empty "heartbeat" payload.
        """
        async with self.lock:
            if self.command_queue:
                payload = self.command_queue.popleft()
                if payload in self._monitor_command_payloads:
                    self._monitor_command_payloads.remove(payload)
                    self.last_monitor_command_sent_at = time.monotonic()
                # Release the dedup slot for a served property GET so the
                # next request for that name queues again.
                name = re.search(r"property\.json\?name=([^\"\\&]+)", payload)
                if name:
                    self._property_get_pending.discard(name.group(1))
            else:
                payload = protocol.build_empty_payload(self.seq)
            current_seq = self.seq
            self.seq += 1
        return {"payload": payload, "seq": current_seq}

    async def set_registered(self, value: bool) -> None:
        async with self.lock:
            self.registered = value

    # --- datapoints ---
    async def handle_datapoint(self, decrypted_json: dict) -> None:
        """
        Processes a decrypted data payload from the device, updating the
        appropriate data snapshot (properties or monitor).
        """
        data_block = decrypted_json.get("data", {})
        async with self.lock:
            if "properties" in data_block:
                self.last_properties = data_block["properties"]
                self.last_properties_received_at = time.time()
                self._properties_request_pending = False
                self.log(
                    "properties_datapoint", {"count": len(data_block["properties"])}
                )
                entries = data_block["properties"]
                for entry in entries.values() if isinstance(entries, dict) else entries:
                    if not isinstance(entry, dict):
                        continue
                    prop = entry.get("property")
                    if not isinstance(prop, dict):
                        continue
                    self._store_named_value(prop.get("name"), prop)
                return

            name = data_block.get("name")
            value = data_block.get("value")
            if (
                value is not None
                and name
                and name
                not in (
                    self.monitor_property_name,
                    self.data_response_property_name,
                    "app_data_response",
                )
            ):
                self._store_named_value(name, data_block)
                self.log("property_datapoint", {"name": name}, level=logging.DEBUG)
                return
            if value is not None and name in (
                self.data_response_property_name,
                "app_data_response",
            ):
                self._store_named_value(name, data_block)
                self._response_mailbox.append(
                    {"name": name, "value": value, "received_at": time.time()}
                )
                self.log("data_response_datapoint", {"name": name}, level=logging.DEBUG)
                return

            monitor_value = value
            if monitor_value:
                self.last_monitor = {"raw_value_len": len(monitor_value)}
                self.last_monitor_b64 = monitor_value
                self.last_monitor_raw = decrypted_json
                self.last_monitor_received_at = time.time()
                self._monitor_request_pending = False
            else:
                self.last_monitor = decrypted_json
                self.last_monitor_raw = decrypted_json
                self.last_monitor_b64 = None
                self.last_monitor_received_at = time.time()
                self._monitor_request_pending = False
                self.log(
                    "monitor_datapoint",
                    {"monitor_keys": list(data_block.keys())},
                    level=logging.DEBUG,
                )
            self._datapoint_seq += 1

    def _store_named_value(self, name: str | None, entry: dict) -> None:
        """Stores a datapoint/property entry under its datapoint name."""
        if not name:
            return
        self.properties_by_name[name] = {
            "name": name,
            "value": entry.get("value"),
            "received_at": time.time(),
            "raw": entry,
        }
        self._datapoint_seq += 1

    # --- snapshots ---
    async def snapshot_monitor(self) -> dict[str, Any]:
        """Returns the latest monitoring data snapshot."""
        async with self.lock:
            monitor_payload = self.last_monitor_raw or self.last_monitor or {}
            return {
                "monitor": monitor_payload,
                "monitor_b64": self.last_monitor_b64,
                "received_at": self.last_monitor_received_at,
            }

    async def snapshot_properties(self) -> dict[str, Any]:
        """Returns the latest properties data snapshot."""
        async with self.lock:
            return {
                "properties": self.last_properties,
                "received_at": self.last_properties_received_at,
            }

    async def get_property_value(self, property_name: str) -> Any | None:
        """Retrieves a single property value from the last known snapshot."""
        async with self.lock:
            if property_name in self.last_properties:
                return self.last_properties[property_name]
            for entry in self.last_properties.values():
                if (
                    isinstance(entry, dict)
                    and entry.get("property", {}).get("name") == property_name
                ):
                    return entry
            named = self.properties_by_name.get(property_name)
            if named is not None:
                return named
        return None

    async def wait_for_datapoint(self, since: int, timeout: float) -> int:
        """Blocks until the datapoint seq differs from ``since``.

        Returns the current seq — callers compare it to what they
        passed to detect arrivals. A datapoint landing between the
        caller's last harvest and this call can never be missed: the
        seq already differs when the wait starts. Internally a cheap
        seq poll at 50 ms granularity; nothing per-call is allocated
        or registered.
        """
        deadline = time.monotonic() + max(timeout, 0.0)
        while self._datapoint_seq == since and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return self._datapoint_seq

    async def get_named_property(self, name: str) -> dict[str, Any] | None:
        """Returns the stored entry for a datapoint name, if seen."""
        async with self.lock:
            return self.properties_by_name.get(name)

    async def pop_response(self) -> dict[str, Any] | None:
        """Returns the most recent `data_response` mailbox entry (LIFO)."""
        async with self.lock:
            if self._response_mailbox:
                return self._response_mailbox.pop()
            return None

    async def drain_responses(self) -> list[dict[str, Any]]:
        """Returns all queued `data_response` entries (oldest→newest) and clears them."""
        async with self.lock:
            entries = list(self._response_mailbox)
            self._response_mailbox.clear()
            return entries

    # --- logging helper ---
    def log(
        self, event: str, details: dict | None = None, *, level: int = logging.INFO
    ) -> None:
        """Log operational detail separately from the sanitized event buffer."""
        log_event(
            self.logger,
            event,
            details,
            diagnostic_sensitive_values=(self.dsn, self.device_ip, self.lan_key),
            operational_sensitive_values=(self.lan_key,),
            level=level,
        )

    def log_telemetry(
        self, event: str, details: dict, *, level: int = logging.INFO
    ) -> None:
        """Forward redacted telemetry without retaining it in diagnostics."""
        log_event(
            self.logger,
            event,
            details,
            diagnostic_sensitive_values=(self.dsn, self.device_ip, self.lan_key),
            operational_sensitive_values=(self.lan_key,),
            level=level,
            telemetry=True,
        )
