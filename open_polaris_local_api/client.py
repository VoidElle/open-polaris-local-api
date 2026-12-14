"""Local TCP client for Tecnosystemi Polaris 5X (CU) devices.

Communicates directly with the device over TCP port 1235 — the same
transport used by the official Tecnosystemi Android app (MySocket class).

Protocol:
- Commands are sent as a UTF-8 JSON string over a raw TCP socket.
- The device replies with a JSON string.
- Each command/response pair uses its own short-lived connection
  (matches the MySocket.sendAndReceive pattern in the APK), unless the
  caller groups commands with ``session()``: then they share one
  connection. The CU frees its TCP slot slowly after a connection closes,
  so back-to-back connections time out, while several commands on one
  connection are answered reliably (issue #27 in hass-open-tecnosystemi).
- Command key is "c" (not "cmd"). No IDP or frm envelope needed.
"""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
import logging
from math import isfinite
from typing import Any, Optional

from .models import PolarisDevice, PolarisZone

_LOGGER = logging.getLogger(__name__)

_BUFFER_SIZE = 4096


class PolarisLocalClient:
    """Async local TCP client for Polaris 5X CU devices."""

    def __init__(
        self,
        ip: str,
        pin: str,
        device_id: Optional[str] = None,
        port: int = 1235,
        timeout: float = 5.0,
        retry_attempts: int = 2,
        retry_delay: float = 1.0,
        verbose: bool = False,
    ) -> None:
        """Initialize the Polaris local client.

        Args:
            ip: IP address of the Polaris CU device.
            pin: Device PIN code.
            device_id: Friendly identifier (auto-generated if omitted).
            port: TCP port on the device (default 1235).
            timeout: Per-command socket timeout in seconds.
            retry_attempts: Total attempts per command, including the first.
            retry_delay: Delay between retries in seconds.
            verbose: Enable verbose debug logging.
        """
        self.ip = ip
        self.pin = pin
        self.port = port
        self.timeout = timeout
        self.retry_attempts = retry_attempts
        self.retry_delay = retry_delay
        self.verbose = verbose

        self.device_id = device_id or f"polaris_{ip}:{port}"

        self._connected = False
        # Open connection shared by the commands of a session(), else None.
        self._session: Optional[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = None
        self._session_active = False
        # "stato" once the CU answered res=4 to "stato_r" (old firmware): skips a wasted connection per poll.
        self._stato_cmd = "stato_r"

        # Cached state
        self._device: Optional[PolarisDevice] = None
        self._zones: list[PolarisZone] = []

    # ─── Properties ─────────────────────────────────────────────────

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def device(self) -> Optional[PolarisDevice]:
        return self._device

    @property
    def zones(self) -> list[PolarisZone]:
        return self._zones

    # ─── Connection management ──────────────────────────────────────

    async def connect(self) -> None:
        """Verify connectivity by performing an initial async_update.

        Sets _connected=True and populates _device/_zones on success.
        TCP is stateless per-command so there is nothing to keep open.
        Raises PolarisApiError when the device rejects the request (e.g. wrong PIN).
        """
        if self._connected:
            return
        await self.async_update()  # raises TimeoutError on failure (connection errors are retried)
        if self.verbose:
            _LOGGER.debug("[%s] Connected to %s:%d", self.device_id, self.ip, self.port)

    async def disconnect(self) -> None:
        """Mark client as disconnected (TCP is stateless per-command)."""
        self._connected = False
        if self.verbose:
            _LOGGER.debug("[%s] Disconnected", self.device_id)

    async def close(self) -> None:
        await self._close_session()
        await self.disconnect()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[None]:
        """Send every command issued inside this block over one TCP connection.

        The connection opens lazily on the first command and closes when the
        block exits. If it fails (timeout, reset, CU closing it), it is dropped;
        the retry, after retry_delay, opens a new one that the remaining
        commands share.
        Sessions do not nest, and callers must not issue commands concurrently.
        """
        if self._session_active:
            raise RuntimeError("PolarisLocalClient session already active")
        self._session_active = True
        try:
            yield
        finally:
            self._session_active = False
            await self._close_session()

    async def _close_session(self) -> None:
        if self._session is None:
            return
        _reader, writer = self._session
        self._session = None
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.disconnect()
        return False

    # ─── Public API: Read ───────────────────────────────────────────

    async def get_status(self) -> dict[str, Any]:
        """Fetch device status via local TCP.

        Mirrors BaseActivity.inizializeGetState(true) / offlineResCURistretto():
        1. Try CMD_STATO_R ("stato_r") — compact/ridotto format used for local polling.
        2. If the device returns res=4 (CMD_NOT_FOUND), fall back to CMD_STATO ("stato").

        "stato_sync" is a cloud/HTTP command and must NOT be sent over TCP.
        """
        cmd = {"c": self._stato_cmd, "pin": self.pin}
        response = await self._send_command_with_retry(cmd)

        # res=4 → CMD_NOT_FOUND: device doesn't support stato_r, use full stato from now on
        if response is not None and response.get("res") == 4 and self._stato_cmd == "stato_r":
            if self.verbose:
                _LOGGER.debug("[%s] stato_r not supported (res=4), falling back to stato", self.device_id)
            self._stato_cmd = "stato"
            cmd = {"c": "stato", "pin": self.pin}
            response = await self._send_command_with_retry(cmd)

        if response is None:
            raise TimeoutError(f"No response from Polaris device at {self.ip}:{self.port}")
        # Mirror the app: only res == 1 is a valid state reply (a wrong PIN lands here).
        # Without this check an error reply parses as a device with zero zones.
        res = response.get("res")
        if res != 1:
            raise PolarisApiError(f"stato error: res={res} (wrong PIN, or CU busy or rebooting)")
        return response

    async def get_diagnostics(self) -> dict[str, Any]:
        """Read CU diagnostics via the local-only read_stato_r command.

        Returns the raw reply, including reset cause, Wi-Fi RSSI, firmware
        version, MQTT counters and ONLINE (minutes since Wi-Fi connected).
        Field availability and types may vary by firmware. Does not update
        the cached device or zones and is not a substitute for get_status().
        """
        response = await self._send_command_with_retry(
            {"c": "read_stato_r", "pin": self.pin}
        )
        if response is None:
            raise TimeoutError(f"No response for read_stato_r at {self.ip}:{self.port}")
        if not isinstance(response, dict):
            raise PolarisApiError("read_stato_r error: expected a JSON object")
        res = response.get("res")
        if res != 1:
            raise PolarisApiError(f"read_stato_r error: res={res}")

        # Reject a stale status/zone reply instead of reporting it as diagnostics.
        # Older firmware may omit the command echo; accept diagnostic fields
        # as evidence of the response type in that case.
        if ("c" in response and response["c"] != "read_stato_r") or not any(
            key in response
            for key in ("reset", "vfw", "w_rssi", "maxcom", "MQTTtx", "MQTTrx", "ONLINE")
        ):
            raise PolarisApiError("read_stato_r error: unexpected response")
        return response

    async def async_update(self) -> tuple[PolarisDevice, list[PolarisZone]]:
        """Full refresh: fetch status and parse device + zones."""
        raw = await self.get_status()

        device = PolarisDevice.from_local(raw)
        self._device = device
        self._connected = True

        # local: "zone" (JSON_OFFLINE_COMMAND_ZONE), cloud: "Zones" (JSON_CU_ZONE)
        zones_data = raw.get("zone", raw.get("Zones", []))
        self._zones = [
            PolarisZone.from_local(z)
            for z in zones_data
            if isinstance(z, dict)
        ] if isinstance(zones_data, list) else []

        _LOGGER.debug(
            "[%s] Polaris update: on=%s, mode=%s, zones=%d",
            self.device_id,
            device.is_on,
            device.cooling_mode_name,
            len(self._zones),
        )

        return device, self._zones

    # ─── Public API: Write (zone) ───────────────────────────────────

    async def update_zone(
        self,
        zone: PolarisZone,
        *,
        is_off: Optional[bool] = None,
        set_temp: Optional[float] = None,
        is_crono: Optional[bool] = None,
        fancoil_set: Optional[int] = None,
        serranda_set: Optional[int] = None,
    ) -> None:
        """Update a zone's settings.

        Command format from APK DEX (Zona.update_ZONA_Command):
        {"c":"upd_zona","id_zona":...,"name":...,"is_off":...,"t_set":"<int*10>",
         "fan_set":...,"shu_set":...,"is_crono":...,"pin":...}
        """
        effective_is_off = is_off if is_off is not None else zone.is_off
        if set_temp is not None:
            effective_temp = set_temp
        elif zone.set_temp is not None:
            effective_temp = zone.set_temp
        else:
            raise ValueError(
                f"Cannot update zone {zone.zone_id}: no target temperature known. "
                "Set a temperature explicitly."
            )
        effective_crono = is_crono if is_crono is not None else zone.is_crono_mode
        set_temp_int = round(effective_temp * 10)

        cmd: dict[str, Any] = {
            "c": "upd_zona",
            "id_zona": zone.zone_id,
            "name": zone.name,
            "is_off": 1 if effective_is_off else 0,
            "t_set": str(set_temp_int),
            "is_crono": 1 if effective_crono else 0,
            "pin": self.pin,
        }

        # fan_set / shu_set — protocol always sends both with the same value.
        # Hardware presence: zone.fancoil / zone.serranda == -1 → not installed.
        # When only one type present, its set-point drives both fields.
        # When both present, fancoil takes priority (lastFancoil=True default).
        eff_fancoil = fancoil_set if fancoil_set is not None else zone.fancoil_set
        eff_serranda = serranda_set if serranda_set is not None else zone.serranda_set
        fancoil_present = zone.fancoil != -1
        serranda_present = zone.serranda != -1

        if not fancoil_present and serranda_present:
            if eff_serranda is not None and eff_serranda != -1:
                shu_val = 16 if eff_serranda == 7 else eff_serranda
                cmd["shu_set"] = shu_val
                cmd["fan_set"] = shu_val
        else:
            if eff_fancoil is not None and eff_fancoil != -1:
                fan_val = 16 if eff_fancoil == 7 else eff_fancoil
                cmd["fan_set"] = fan_val
                cmd["shu_set"] = fan_val
            elif serranda_present and eff_serranda is not None and eff_serranda != -1:
                shu_val = 16 if eff_serranda == 7 else eff_serranda
                cmd["shu_set"] = shu_val
                cmd["fan_set"] = shu_val

        result = await self._send_command_with_retry(cmd)
        if result is None:
            _LOGGER.warning("[%s] No response for upd_zona (zone %d)", self.device_id, zone.zone_id)

        _LOGGER.info(
            "[%s] Zone '%s' updated: is_off=%s, temp=%.1f°C",
            self.device_id, zone.name, effective_is_off, effective_temp,
        )

    # ─── Public API: Write (CU / device) ────────────────────────────

    async def update_cu(
        self,
        *,
        is_off: Optional[bool] = None,
        is_cooling: Optional[bool] = None,
        operating_mode: Optional[int] = None,
        t_can: Optional[float] = None,
    ) -> None:
        """Update CU (device-level) settings.

        Command format from APK DEX (ControlUnit.update_CU_command):
        {"c":"upd_cu","pin":...,"is_off":...,"is_cool":...,"cool_mod":...,
         "t_can":<°C*10>,"f_inv":...,"f_est":...}

        t_can is the ducted unit target in degrees Celsius. Omit it (or pass
        None) to retain the cached target, as with the other optional settings.
        Targets are rounded to integer tenths on the wire. This does
        not change the cached device: a later poll supplies the reported target.
        """
        if t_can is not None and not isfinite(t_can):
            raise ValueError("t_can must be a finite temperature in degrees Celsius")
        dev = self._device
        eff_is_off = is_off if is_off is not None else (dev.is_off if dev is not None else False)
        eff_is_cooling = is_cooling if is_cooling is not None else (dev.is_cooling if dev is not None else False)
        eff_op_mode = operating_mode if operating_mode is not None else (dev.operating_mode if dev is not None else 0)

        cmd: dict[str, Any] = {
            "c": "upd_cu",
            "pin": self.pin,
            "is_off": 1 if eff_is_off else 0,
            "is_cool": 1 if eff_is_cooling else 0,
            "cool_mod": eff_op_mode,
            "t_can": round(t_can * 10) if t_can is not None else (round(dev.t_can * 10) if dev else 0),
            "f_inv": dev.f_inv if dev else 0,
            "f_est": dev.f_est if dev else 0,
        }

        result = await self._send_command_with_retry(cmd)
        if result is None:
            _LOGGER.warning("[%s] No response for upd_cu", self.device_id)

        _LOGGER.info(
            "[%s] CU '%s' updated: is_off=%s, is_cooling=%s, mode=%d",
            self.device_id,
            dev.name if dev else self.ip,
            eff_is_off, eff_is_cooling, eff_op_mode,
        )

    # ─── Convenience methods ────────────────────────────────────────

    async def turn_on(self) -> None:
        await self.update_cu(is_off=False)

    async def turn_off(self) -> None:
        await self.update_cu(is_off=True)

    async def set_cooling_mode(self, mode: int) -> None:
        """Set cooling mode (1=raffrescamento, 2=deumidificazione, 3=ventilazione)."""
        await self.update_cu(is_off=False, is_cooling=True, operating_mode=mode)

    async def set_heating_mode(self) -> None:
        await self.update_cu(is_off=False, is_cooling=False, operating_mode=0)

    async def set_zone_temp(self, zone: PolarisZone, temperature: float) -> None:
        await self.update_zone(zone, set_temp=temperature)

    async def turn_zone_on(self, zone: PolarisZone) -> None:
        await self.update_zone(zone, is_off=False)

    async def turn_zone_off(self, zone: PolarisZone) -> None:
        await self.update_zone(zone, is_off=True)

    async def get_zone_detail(self, zone_id: int) -> dict[str, Any]:
        """Fetch detailed zone data via stato_zona.

        Returns per-zone fields not present in stato/stato_r:
        fan, fan_set, shu, shu_set, EV, EV_set, v (firmware), m (model).
        """
        cmd = {"c": "stato_zona", "pin": self.pin, "id_zona": zone_id}
        response = await self._send_command_with_retry(cmd)
        if response is None:
            raise TimeoutError(f"No response for stato_zona (zone {zone_id})")
        # Mirror the app: only res == 1 is a valid reply.
        # An error reply has no zone fields and would reset fan/shu to -1 in callers' caches.
        res = response.get("res")
        if res != 1:
            raise PolarisApiError(f"stato_zona error for zone {zone_id}: res={res}")
        return response

    async def fetch_all_zone_details(self) -> dict[int, dict[str, Any]]:
        """Fetch stato_zona for all known zones.

        Returns {zone_id: detail_dict}. Skips zones with errors (num_error != 0)
        and adds a 1s delay between queries to avoid overwhelming the CU's
        limited TCP stack.
        """
        details: dict[int, dict[str, Any]] = {}
        for zone in self._zones:
            if zone.num_error:
                if self.verbose:
                    _LOGGER.debug(
                        "[%s] Skipping zone detail for '%s' (zone has error)",
                        self.device_id, zone.name,
                    )
                continue
            try:
                await asyncio.sleep(1)
                detail = await self.get_zone_detail(zone.zone_id)
                details[zone.zone_id] = detail
                zone.serranda = detail.get("shu", -1)
                zone.serranda_set = detail.get("shu_set", -1)
                zone.fancoil = detail.get("fan", -1)
                zone.fancoil_set = detail.get("fan_set", -1)
                if self.verbose:
                    _LOGGER.debug(
                        "[%s] Zone '%s' detail: shu=%s, shu_set=%s, fan=%s, fan_set=%s, fw=%s, model=%s",
                        self.device_id, zone.name,
                        zone.serranda, zone.serranda_set,
                        zone.fancoil, zone.fancoil_set,
                        detail.get("v", "?"), detail.get("m", "?"),
                    )
            except (TimeoutError, Exception) as err:
                _LOGGER.warning(
                    "[%s] Failed to get detail for zone %d: %s",
                    self.device_id, zone.zone_id, err,
                )
        return details

    async def set_zone_serranda(self, zone: PolarisZone, value: int) -> None:
        """Set serranda (damper) position for a zone.

        Args:
            zone: The zone to update.
            value: 0=Auto, 1=A1, 2=A2, 3=A3.
        """
        await self.update_zone(zone, serranda_set=value)
        zone.serranda_set = value

    # ─── TCP transport ──────────────────────────────────────────────

    async def _send_command_with_retry(
        self,
        cmd: dict[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Send a command with retries, returning the parsed response or None."""
        for attempt in range(1, self.retry_attempts + 1):
            if attempt > 1:
                if self.verbose:
                    _LOGGER.debug("[%s] Retry %d/%d", self.device_id, attempt, self.retry_attempts)
                await asyncio.sleep(self.retry_delay)

            try:
                result = await asyncio.wait_for(
                    self._send_and_receive(cmd),
                    timeout=self.timeout,
                )
                if result is not None:
                    return result
            except asyncio.TimeoutError:
                # A reply cut short leaves the shared stream out of sync: drop it.
                await self._close_session()
                if self.verbose:
                    _LOGGER.debug(
                        "[%s] Timeout on attempt %d for '%s'",
                        self.device_id, attempt, cmd.get("c"),
                    )
            except (OSError, json.JSONDecodeError) as err:
                await self._close_session()
                if self.verbose:
                    _LOGGER.debug("[%s] Error on attempt %d: %s", self.device_id, attempt, err)

        return None

    async def _send_and_receive(self, cmd: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Send the command JSON and return the parsed response.

        Outside a session it mirrors MySocket.sendAndReceive: each call opens
        and closes its own socket. Inside a session it reuses one connection.
        """
        payload = json.dumps(cmd).encode("utf-8")

        if self.verbose:
            _LOGGER.debug("-> [%s] SEND '%s': %s", self.device_id, cmd.get("c"), payload.decode())

        if self._session_active:
            return await self._send_in_session(payload)

        reader, writer = await asyncio.open_connection(self.ip, self.port)
        try:
            writer.write(payload)
            await writer.drain()
            return await self._read_reply(reader)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _send_in_session(self, payload: bytes) -> Optional[dict[str, Any]]:
        """Send on the session's connection, opening it on first use."""
        if self._session is None:
            self._session = await asyncio.open_connection(self.ip, self.port)
            if self.verbose:
                _LOGGER.debug("[%s] Session connection opened", self.device_id)
        reader, writer = self._session
        try:
            writer.write(payload)
            await writer.drain()
            response = await self._read_reply(reader)
        except BaseException:
            # Timeout, cancel or bad reply: a late reply would answer the next command.
            await self._close_session()
            raise
        if response is None:
            # The CU closed the connection: later commands open a new one.
            await self._close_session()
        return response

    async def _read_reply(self, reader: asyncio.StreamReader) -> Optional[dict[str, Any]]:
        """Read until the reply parses as JSON. None if closed before any data.

        No framing on the wire: the reply is complete once it parses as JSON.
        A short read is not the end (a multi-zone stato can span TCP segments);
        the caller's timeout bounds a reply that never completes.
        """
        data = b""
        while True:
            chunk = await reader.read(_BUFFER_SIZE)
            if not chunk:
                break
            data += chunk
            try:
                response = json.loads(data)
            except ValueError:
                continue
            if self.verbose:
                _LOGGER.debug("<- [%s] RECV: %s", self.device_id, data.decode("utf-8", "replace"))
            return response

        if not data:
            return None
        # Connection closed on an incomplete reply: raises JSONDecodeError (retried).
        return json.loads(data)


class PolarisApiError(Exception):
    """Error communicating with the Polaris device."""
