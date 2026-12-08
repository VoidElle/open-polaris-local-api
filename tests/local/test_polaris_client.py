"""Tests for polaris_client.py — PolarisLocalClient protocol behaviour."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from open_polaris_local_api import PolarisApiError, PolarisLocalClient
from open_polaris_local_api import PolarisDevice, PolarisZone


# ─── Helpers ──────────────────────────────────────────────────────────────────

_STATUS_RIDOTTO = {
    "res": 1,
    "off": 0,
    "cl": 1,
    "cl_m": 1,
    "tc": 220,
    "fi": 2,
    "fe": 1,
    "ir": 0,
    "err_cu": 0,
    "serial": "SN001",
    "name": "TestCU",
    "fw_ver": "1.0",
    "ip": "192.168.1.100",
    "zone": [
        {
            "id_zona": 1,
            "n": "Zone A",
            "co": 210,
            "ts": 220,
            "off": 0,
            "cl": 1,
            "fan": 2,
            "fan_set": 2,
            "shu": -1,
            "shu_set": -1,
            "EV": 0,
            "err": 0,
        }
    ],
}


def _make_tcp_mock(response: dict):
    """Return (reader, writer) mocks that return a single JSON response."""
    reader = AsyncMock()
    encoded = json.dumps(response).encode("utf-8")
    reader.read.side_effect = [encoded, b""]
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    return reader, writer


def _patch_tcp(response: dict):
    reader, writer = _make_tcp_mock(response)
    return patch(
        "asyncio.open_connection",
        new=AsyncMock(return_value=(reader, writer)),
    )


# ─── Init / properties ────────────────────────────────────────────────────────

class TestPolarisLocalClientInit(unittest.TestCase):

    def test_defaults(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        self.assertEqual(client.ip, "192.168.1.1")
        self.assertEqual(client.pin, "1234")
        self.assertEqual(client.port, 1235)
        self.assertEqual(client.timeout, 5.0)
        self.assertEqual(client.retry_attempts, 2)
        self.assertFalse(client.connected)
        self.assertIsNone(client.device)
        self.assertEqual(client.zones, [])

    def test_auto_device_id(self):
        client = PolarisLocalClient("10.0.0.1", "0000")
        self.assertIn("10.0.0.1", client.device_id)

    def test_custom_device_id(self):
        client = PolarisLocalClient("10.0.0.1", "0000", device_id="my_unit")
        self.assertEqual(client.device_id, "my_unit")

    def test_custom_port(self):
        client = PolarisLocalClient("10.0.0.1", "0000", port=9999)
        self.assertEqual(client.port, 9999)


# ─── Connect / disconnect ─────────────────────────────────────────────────────

class TestPolarisLocalClientConnection(unittest.IsolatedAsyncioTestCase):

    async def test_connect_sets_connected(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            await client.connect()
        self.assertTrue(client.connected)

    async def test_connect_idempotent(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            await client.connect()
            await client.connect()  # second call is a no-op
        self.assertTrue(client.connected)

    async def test_disconnect_clears_connected(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            await client.connect()
        await client.disconnect()
        self.assertFalse(client.connected)

    async def test_close_alias(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            await client.connect()
        await client.close()
        self.assertFalse(client.connected)

    async def test_context_manager(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            async with client as c:
                self.assertTrue(c.connected)
        self.assertFalse(client.connected)


# ─── get_status (stato_r / fallback) ─────────────────────────────────────────

class TestGetStatus(unittest.IsolatedAsyncioTestCase):

    async def test_stato_r_success(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            result = await client.get_status()
        self.assertEqual(result["res"], 1)

    async def test_stato_r_fallback_on_res4(self):
        """If stato_r returns res=4, client must retry with stato."""
        res4 = {"res": 4}
        full_status = dict(_STATUS_RIDOTTO)

        call_count = 0
        reader1, writer1 = _make_tcp_mock(res4)
        reader2, writer2 = _make_tcp_mock(full_status)

        async def fake_open_connection(_host, _port, **_kw):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return reader1, writer1
            return reader2, writer2

        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=1)
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            result = await client.get_status()

        self.assertEqual(result["serial"], "SN001")
        self.assertEqual(call_count, 2)

    async def test_error_reply_raises_api_error(self):
        """A res != 1 reply (e.g. wrong PIN) must not parse as a zone-less device."""
        for reply in ({"res": 0}, {"res": 2}, {"serial": "SN001"}):
            client = PolarisLocalClient("192.168.1.1", "0000", retry_attempts=1)
            with self.subTest(reply=reply), _patch_tcp(reply):
                with self.assertRaises(PolarisApiError):
                    await client.connect()
                self.assertFalse(client.connected)
                self.assertIsNone(client.device)

    async def test_fallback_error_reply_raises_api_error(self):
        """res=4 on stato_r, then an error on stato: still an error."""
        replies = iter([{"res": 4}, {"res": 0}])

        async def fake_open_connection(_host, _port, **_kw):
            return _make_tcp_mock(next(replies))

        client = PolarisLocalClient("192.168.1.1", "0000", retry_attempts=1)
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            with self.assertRaises(PolarisApiError):
                await client.get_status()

    async def test_error_res_is_not_retried(self):
        """Like the app, a res != 1 reply is final: no extra connection to a busy CU (issue #27)."""
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=3, retry_delay=0)
        opener = AsyncMock(side_effect=lambda *_a, **_kw: _make_tcp_mock({"res": 3}))
        with patch("asyncio.open_connection", new=opener):
            with self.assertRaisesRegex(PolarisApiError, "res=3"):
                await client.get_status()
        self.assertEqual(opener.await_count, 1)

    async def test_stato_fallback_is_remembered(self):
        """After res=4 on stato_r, later polls send stato directly."""
        replies = iter([{"res": 4}, _STATUS_RIDOTTO, _STATUS_RIDOTTO])
        sent = []

        async def fake_open_connection(_host, _port, **_kw):
            reader, writer = _make_tcp_mock(next(replies))
            writer.write.side_effect = lambda b: sent.append(json.loads(b)["c"])
            return reader, writer

        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=1)
        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            await client.get_status()
            await client.get_status()
        self.assertEqual(sent, ["stato_r", "stato", "stato"])

    async def test_reply_split_across_short_reads(self):
        """A reply in two short TCP segments is reassembled, not parsed half-way."""
        encoded = json.dumps(_STATUS_RIDOTTO).encode("utf-8")
        reader, writer = _make_tcp_mock(_STATUS_RIDOTTO)
        reader.read.side_effect = [encoded[:20], encoded[20:]]
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=1)
        with patch("asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
            result = await client.get_status()
        self.assertEqual(result["serial"], "SN001")

    async def test_no_response_raises_timeout(self):
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=1)
        reader = AsyncMock()
        reader.read.return_value = b""
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()
        with patch("asyncio.open_connection", return_value=(reader, writer)):
            with self.assertRaises(TimeoutError):
                await client.get_status()


# ─── async_update ─────────────────────────────────────────────────────────────

class TestAsyncUpdate(unittest.IsolatedAsyncioTestCase):

    async def test_update_populates_device_and_zones(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            device, zones = await client.async_update()

        self.assertIsInstance(device, PolarisDevice)
        self.assertEqual(device.name, "TestCU")
        self.assertTrue(client.connected)
        self.assertEqual(len(zones), 1)
        self.assertEqual(zones[0].name, "Zone A")

    async def test_zones_empty_when_missing(self):
        status = dict(_STATUS_RIDOTTO)
        status.pop("zone")
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(status):
            _, zones = await client.async_update()
        self.assertEqual(zones, [])

    async def test_zones_skips_non_dict(self):
        status = dict(_STATUS_RIDOTTO)
        status["zone"] = [{"id_zona": 1, "n": "Z1"}, "bad", None]
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(status):
            _, zones = await client.async_update()
        self.assertEqual(len(zones), 1)


# ─── update_zone ──────────────────────────────────────────────────────────────

class TestUpdateZone(unittest.IsolatedAsyncioTestCase):

    @staticmethod
    def _make_client():
        client = PolarisLocalClient("192.168.1.1", "1234")
        zone = PolarisZone(
            zone_id=1, name="Zone A",
            set_temp=21.0, is_off=False, is_cooling=True,
            fancoil=2, fancoil_set=2, serranda=-1, serranda_set=-1,
        )
        return client, zone

    async def test_sends_upd_zona(self):
        client, zone = self._make_client()
        sent_cmd = {}

        async def fake_send(cmd):
            sent_cmd.update(cmd)
            return {"res": 1}

        client._send_command_with_retry = fake_send
        await client.update_zone(zone, set_temp=22.0, is_off=False)

        self.assertEqual(sent_cmd["c"], "upd_zona")
        self.assertEqual(sent_cmd["id_zona"], 1)
        self.assertEqual(sent_cmd["t_set"], "220")  # stored as str(int*10)
        self.assertEqual(sent_cmd["is_off"], 0)
        self.assertEqual(sent_cmd["pin"], "1234")

    async def test_fan_sentinel_7_maps_to_16(self):
        client, zone = self._make_client()
        zone.fancoil_set = 7
        sent_cmd = {}

        async def fake_send(cmd):
            sent_cmd.update(cmd)
            return {"res": 1}

        client._send_command_with_retry = fake_send
        await client.update_zone(zone)

        self.assertEqual(sent_cmd["fan_set"], 16)
        self.assertEqual(sent_cmd["shu_set"], 16)

    async def test_raises_when_no_temp(self):
        client, zone = self._make_client()
        zone.set_temp = None
        with self.assertRaises(ValueError):
            await client.update_zone(zone)

    async def test_serranda_only_zone(self):
        client, zone = self._make_client()
        zone.fancoil = -1
        zone.serranda = 2
        zone.serranda_set = 3
        sent_cmd = {}

        async def fake_send(cmd):
            sent_cmd.update(cmd)
            return {"res": 1}

        client._send_command_with_retry = fake_send
        await client.update_zone(zone)

        self.assertEqual(sent_cmd["shu_set"], 3)
        self.assertEqual(sent_cmd["fan_set"], 3)


# ─── update_cu ────────────────────────────────────────────────────────────────

class TestUpdateCu(unittest.IsolatedAsyncioTestCase):

    @staticmethod
    async def _setup_with_device():
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            await client.async_update()
        return client

    async def test_sends_upd_cu(self):
        client = await self._setup_with_device()
        sent_cmd = {}

        async def fake_send(cmd):
            sent_cmd.update(cmd)
            return {"res": 1}

        client._send_command_with_retry = fake_send
        await client.update_cu(is_off=True, is_cooling=False)

        self.assertEqual(sent_cmd["c"], "upd_cu")
        self.assertEqual(sent_cmd["is_off"], 1)
        self.assertEqual(sent_cmd["is_cool"], 0)
        self.assertEqual(sent_cmd["pin"], "1234")

    async def test_uses_cached_device_values(self):
        client = await self._setup_with_device()
        sent_cmd = {}

        async def fake_send(cmd):
            sent_cmd.update(cmd)
            return {"res": 1}

        client._send_command_with_retry = fake_send
        await client.update_cu()

        # is_off and is_cool from cached device
        self.assertEqual(sent_cmd["is_off"], 0)
        self.assertEqual(sent_cmd["is_cool"], 1)

    async def test_no_device_uses_defaults(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        sent_cmd = {}

        async def fake_send(cmd):
            sent_cmd.update(cmd)
            return {"res": 1}

        client._send_command_with_retry = fake_send
        await client.update_cu()

        self.assertEqual(sent_cmd["is_off"], 0)
        self.assertEqual(sent_cmd["t_can"], 0)

    async def test_target_temperature_uses_integer_tenths_and_preserves_settings(self):
        for target, expected in ((23.0, 230), (21.5, 215), (22.26, 223), (0.0, 0)):
            with self.subTest(target=target):
                client = await self._setup_with_device()
                original_target = client.device.t_can
                reader, writer = _make_tcp_mock({"res": 1})
                with patch("asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
                    await client.update_cu(t_can=target)
                command = json.loads(writer.write.call_args.args[0])
                self.assertEqual(command, {
                    "c": "upd_cu", "pin": "1234", "is_off": 0, "is_cool": 1,
                    "cool_mod": 1, "t_can": expected, "f_inv": 2, "f_est": 1,
                })
                self.assertIs(type(command["t_can"]), int)
                self.assertEqual(client.device.t_can, original_target)

    async def test_target_temperature_combines_with_mode_change(self):
        client = await self._setup_with_device()
        client._send_command_with_retry = AsyncMock(return_value={"res": 1})
        await client.update_cu(t_can=24, is_off=True, is_cooling=False, operating_mode=0)
        client._send_command_with_retry.assert_awaited_once_with({
            "c": "upd_cu", "pin": "1234", "is_off": 1, "is_cool": 0,
            "cool_mod": 0, "t_can": 240, "f_inv": 2, "f_est": 1,
        })

    async def test_omitted_and_none_target_keep_cached_value(self):
        client = await self._setup_with_device()
        client._send_command_with_retry = AsyncMock(return_value={"res": 1})
        await client.update_cu()
        await client.update_cu(t_can=None)
        self.assertEqual(client._send_command_with_retry.await_count, 2)
        for call in client._send_command_with_retry.await_args_list:
            self.assertEqual(call.args[0]["t_can"], 220)

    async def test_non_finite_target_does_not_send(self):
        client = await self._setup_with_device()
        client._send_command_with_retry = AsyncMock()
        for target in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(target=target), self.assertRaises(ValueError):
                await client.update_cu(t_can=target)
        client._send_command_with_retry.assert_not_called()

    async def test_later_writes_preserve_polled_target(self):
        # Fractional reports, external changes, and device truncation all
        # supersede the requested target once a fresh state is polled.
        for reported in (235, 231, 245, 230):
            with self.subTest(reported=reported):
                client = await self._setup_with_device()
                reader, writer = _make_tcp_mock({"res": 1})
                with patch("asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
                    await client.update_cu(t_can=23.5)
                command = json.loads(writer.write.call_args.args[0])
                self.assertEqual(command["t_can"], 235)
                self.assertEqual(client.device.t_can, 22.0)

                with _patch_tcp({**_STATUS_RIDOTTO, "tc": reported}):
                    await client.async_update()
                self.assertEqual(client.device.t_can, reported / 10)

                for method, kwargs in (("turn_on", {}), ("set_cooling_mode", {"mode": 2}),
                                       ("update_cu", {"t_can": None})):
                    with self.subTest(method=method):
                        reader, writer = _make_tcp_mock({"res": 1})
                        with patch("asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
                            await getattr(client, method)(**kwargs)
                        command = json.loads(writer.write.call_args.args[0])
                        self.assertEqual(command["t_can"], reported)
                        self.assertIs(type(command["t_can"]), int)
                        self.assertEqual((command["f_inv"], command["f_est"]), (2, 1))


# ─── Convenience methods ──────────────────────────────────────────────────────

class TestConvenienceMethods(unittest.IsolatedAsyncioTestCase):

    @staticmethod
    async def _client_with_zone():
        client = PolarisLocalClient("192.168.1.1", "1234")
        with _patch_tcp(_STATUS_RIDOTTO):
            await client.async_update()
        return client, client.zones[0]

    async def test_turn_on(self):
        client, _ = await self._client_with_zone()
        cmds = []
        async def fake_send(cmd):
            cmds.append(cmd)
            return {"res": 1}
        client._send_command_with_retry = fake_send
        await client.turn_on()
        self.assertEqual(cmds[-1]["is_off"], 0)

    async def test_turn_off(self):
        client, _ = await self._client_with_zone()
        cmds = []
        async def fake_send(cmd):
            cmds.append(cmd)
            return {"res": 1}
        client._send_command_with_retry = fake_send
        await client.turn_off()
        self.assertEqual(cmds[-1]["is_off"], 1)

    async def test_set_heating_mode(self):
        client, _ = await self._client_with_zone()
        cmds = []
        async def fake_send(cmd):
            cmds.append(cmd)
            return {"res": 1}
        client._send_command_with_retry = fake_send
        await client.set_heating_mode()
        self.assertEqual(cmds[-1]["is_cool"], 0)
        self.assertEqual(cmds[-1]["cool_mod"], 0)

    async def test_set_cooling_mode(self):
        client, _ = await self._client_with_zone()
        cmds = []
        async def fake_send(cmd):
            cmds.append(cmd)
            return {"res": 1}
        client._send_command_with_retry = fake_send
        await client.set_cooling_mode(2)
        self.assertEqual(cmds[-1]["is_cool"], 1)
        self.assertEqual(cmds[-1]["cool_mod"], 2)

    async def test_set_zone_temp(self):
        client, zone = await self._client_with_zone()
        cmds = []
        async def fake_send(cmd):
            cmds.append(cmd)
            return {"res": 1}
        client._send_command_with_retry = fake_send
        await client.set_zone_temp(zone, 24.0)
        self.assertEqual(cmds[-1]["t_set"], "240")  # stored as str(int*10)

    async def test_turn_zone_on(self):
        client, zone = await self._client_with_zone()
        cmds = []
        async def fake_send(cmd):
            cmds.append(cmd)
            return {"res": 1}
        client._send_command_with_retry = fake_send
        await client.turn_zone_on(zone)
        self.assertEqual(cmds[-1]["is_off"], 0)

    async def test_turn_zone_off(self):
        client, zone = await self._client_with_zone()
        cmds = []
        async def fake_send(cmd):
            cmds.append(cmd)
            return {"res": 1}
        client._send_command_with_retry = fake_send
        await client.turn_zone_off(zone)
        self.assertEqual(cmds[-1]["is_off"], 1)


# ─── Retry / transport ────────────────────────────────────────────────────────

class TestRetryLogic(unittest.IsolatedAsyncioTestCase):

    async def test_retries_on_timeout(self):
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=3, retry_delay=0)
        attempt = 0

        async def fake_open(_host, _port, **_kw):
            nonlocal attempt
            attempt += 1
            if attempt < 3:
                raise asyncio.TimeoutError()
            return _make_tcp_mock(_STATUS_RIDOTTO)

        with patch("asyncio.open_connection", side_effect=fake_open):
            result = await client._send_command_with_retry({"c": "stato_r", "pin": "1234"})

        self.assertIsNotNone(result)
        self.assertEqual(attempt, 3)

    async def test_returns_none_after_all_retries_fail(self):
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=2, retry_delay=0)

        reader = AsyncMock()
        reader.read.return_value = b""
        writer = MagicMock()
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock()

        with patch("asyncio.open_connection", return_value=(reader, writer)):
            result = await client._send_command_with_retry({"c": "stato_r", "pin": "1234"})

        self.assertIsNone(result)

    async def test_oserror_caught_and_retried(self):
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=2, retry_delay=0)
        call = 0

        async def fake_open(_host, _port, **_kw):
            nonlocal call
            call += 1
            if call == 1:
                raise OSError("connection refused")
            return _make_tcp_mock(_STATUS_RIDOTTO)

        with patch("asyncio.open_connection", side_effect=fake_open):
            result = await client._send_command_with_retry({"c": "stato_r", "pin": "1234"})

        self.assertIsNotNone(result)


# ─── PolarisApiError ──────────────────────────────────────────────────────────

class TestGetZoneDetail(unittest.IsolatedAsyncioTestCase):

    @staticmethod
    def _client_returning(response):
        client = PolarisLocalClient("192.168.1.1", "1234")

        async def fake_send(cmd):
            return response

        client._send_command_with_retry = fake_send
        return client

    async def test_returns_detail_on_res_1(self):
        detail = {"res": 1, "shu": 1, "shu_set": 1, "fan": -1, "fan_set": -1}
        client = self._client_returning(detail)
        self.assertEqual(await client.get_zone_detail(1), detail)

    async def test_raises_on_reply_without_res(self):
        client = self._client_returning({"shu": 1, "shu_set": 1})
        with self.assertRaises(PolarisApiError):
            await client.get_zone_detail(1)

    async def test_raises_on_error_res(self):
        client = self._client_returning({"res": 0})
        with self.assertRaises(PolarisApiError):
            await client.get_zone_detail(1)

    async def test_raises_timeout_on_no_reply(self):
        client = self._client_returning(None)
        with self.assertRaises(TimeoutError):
            await client.get_zone_detail(1)

    async def test_fetch_all_skips_zone_with_error_res(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        client._zones = [
            PolarisZone(zone_id=1, name="A", serranda=2, serranda_set=2),
            PolarisZone(zone_id=2, name="B"),
        ]
        replies = {1: {"res": 0}, 2: {"res": 1, "shu": 1, "shu_set": 1, "fan": -1, "fan_set": -1}}

        async def fake_send(cmd):
            return replies[cmd["id_zona"]]

        client._send_command_with_retry = fake_send
        with patch("open_polaris_local_api.client.asyncio.sleep", AsyncMock()):
            details = await client.fetch_all_zone_details()
        self.assertEqual(set(details), {2})
        # Error reply must not reset the cached damper state on the zone.
        self.assertEqual(client._zones[0].serranda, 2)


class TestPolarisApiError(unittest.TestCase):

    def test_is_exception(self):
        err = PolarisApiError("something went wrong")
        self.assertIsInstance(err, Exception)
        self.assertIn("something went wrong", str(err))


# ─── session(): several commands on one connection (hass-open-tecnosystemi #27) ──

def _make_session_mock(responses: list):
    """(reader, writer) for one connection that answers several commands in turn."""
    reader = AsyncMock()
    reader.read.side_effect = [json.dumps(r).encode("utf-8") for r in responses]
    writer = MagicMock()
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock()
    return reader, writer


class TestPolarisSession(unittest.IsolatedAsyncioTestCase):

    async def test_session_reuses_one_connection(self):
        zone = {"res": 1, "shu": 1, "shu_set": 0, "fan": -1, "fan_set": -1}
        reader, writer = _make_session_mock([_STATUS_RIDOTTO, zone])
        opener = AsyncMock(return_value=(reader, writer))
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=1)
        with patch("asyncio.open_connection", new=opener):
            async with client.session():
                await client.get_status()
                detail = await client.get_zone_detail(1)
                writer.close.assert_not_called()
        self.assertEqual(opener.await_count, 1)
        self.assertEqual(detail["shu"], 1)
        self.assertEqual(writer.write.call_count, 2)
        writer.close.assert_called_once()

    async def test_without_session_each_command_opens_a_connection(self):
        replies = iter([_STATUS_RIDOTTO, {"res": 1, "shu": 1}])

        async def fake_open_connection(_host, _port, **_kw):
            return _make_tcp_mock(next(replies))

        opener = AsyncMock(side_effect=fake_open_connection)
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=1)
        with patch("asyncio.open_connection", new=opener):
            await client.get_status()
            await client.get_zone_detail(1)
        self.assertEqual(opener.await_count, 2)

    async def test_session_closed_by_cu_falls_back_to_new_connection(self):
        """The CU closing the shared connection only costs a retry on a new one."""
        first_reader, first_writer = _make_session_mock([_STATUS_RIDOTTO])
        first_reader.read.side_effect = [json.dumps(_STATUS_RIDOTTO).encode(), b""]
        second_reader, second_writer = _make_session_mock([{"res": 1, "shu": 2}])
        opener = AsyncMock(side_effect=[(first_reader, first_writer), (second_reader, second_writer)])
        client = PolarisLocalClient("192.168.1.1", "1234", retry_attempts=2, retry_delay=0)
        with patch("asyncio.open_connection", new=opener):
            async with client.session():
                await client.get_status()
                detail = await client.get_zone_detail(1)
        self.assertEqual(detail["shu"], 2)
        self.assertEqual(opener.await_count, 2)
        first_writer.close.assert_called_once()
        second_writer.close.assert_called_once()

    async def test_session_timeout_drops_connection(self):
        """A timed-out reply must not leave a half-read stream for the next command."""
        stuck_reader, stuck_writer = _make_session_mock([])

        async def never(_n):
            await asyncio.sleep(10)

        stuck_reader.read.side_effect = never
        good_reader, good_writer = _make_session_mock([_STATUS_RIDOTTO])
        opener = AsyncMock(side_effect=[(stuck_reader, stuck_writer), (good_reader, good_writer)])
        client = PolarisLocalClient("192.168.1.1", "1234", timeout=0.05, retry_attempts=2, retry_delay=0)
        with patch("asyncio.open_connection", new=opener):
            async with client.session():
                result = await client.get_status()
        self.assertEqual(result["serial"], "SN001")
        stuck_writer.close.assert_called_once()
        self.assertEqual(opener.await_count, 2)

    async def test_session_cancel_drops_connection(self):
        """A caller's own timeout (cancel) must not leave a half-read stream either."""
        reader, writer = _make_session_mock([])

        async def never(_n):
            await asyncio.sleep(10)

        reader.read.side_effect = never
        client = PolarisLocalClient("192.168.1.1", "1234", timeout=5)
        with patch("asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
            async with client.session():
                with self.assertRaises(TimeoutError):
                    async with asyncio.timeout(0.05):
                        await client.get_status()
                self.assertIsNone(client._session)
        writer.close.assert_called_once()

    async def test_nested_session_rejected(self):
        client = PolarisLocalClient("192.168.1.1", "1234")
        async with client.session():
            with self.assertRaises(RuntimeError):
                async with client.session():
                    pass

    async def test_session_without_commands_opens_nothing(self):
        opener = AsyncMock()
        client = PolarisLocalClient("192.168.1.1", "1234")
        with patch("asyncio.open_connection", new=opener):
            async with client.session():
                pass
        opener.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
