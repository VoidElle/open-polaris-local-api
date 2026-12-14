"""Tests for the local-only read_stato_r diagnostic command."""
import json
import unittest
from unittest.mock import AsyncMock, patch

from open_polaris_local_api import PolarisApiError, PolarisLocalClient
from open_polaris_local_api.cloud import PolarisCloudClient
from tests.local.test_polaris_client import _make_tcp_mock, _STATUS_RIDOTTO


# Based on a captured 5.0.17 reply, with the IP anonymized.
_DIAGNOSTICS = {
    "c": "read_stato_r",
    "ip": "192.0.2.1",
    "vfw": "5.0.17",
    "w_rssi": -57,
    "time": "0;0;10;27",
    "reset": "INDEPENDENT WATCHDOG RESET",
    "maxcom": "300",
    "MQTTtx": "32",
    "MQTTrx": "14",
    "ONLINE": "206",
    "is_off": 0,
    "is_cool": 0,
    "cool_mod": 0,
    "master_nr": 1,
    "ir_present": 1,
    "t_can": 230,
    "u_set": 50,
    "f_inv": 1,
    "f_est": 1,
    "err_cu": 0,
    "zp": [1, 2, 3, 4, 5],
    "res": 1,
}


class TestGetDiagnostics(unittest.IsolatedAsyncioTestCase):
    def make_client(self):
        return PolarisLocalClient("192.0.2.1", "1234", retry_attempts=1)

    async def test_wire_command_and_raw_response(self):
        client = self.make_client()
        reply = dict(_DIAGNOSTICS, future_field=42)
        reader, writer = _make_tcp_mock(reply)
        with patch("asyncio.open_connection", new=AsyncMock(return_value=(reader, writer))):
            self.assertEqual(await client.get_diagnostics(), reply)
        writer.write.assert_called_once()
        self.assertEqual(json.loads(writer.write.call_args.args[0]),
                         {"c": "read_stato_r", "pin": "1234"})
        writer.close.assert_called_once()
        self.assertIsNone(client.device)
        self.assertEqual(client.zones, [])
        self.assertFalse(client.connected)

    async def test_shared_session_preserves_status_cache(self):
        client = self.make_client()
        reader, writer = _make_tcp_mock(_STATUS_RIDOTTO)
        reader.read.side_effect = [
            json.dumps(_STATUS_RIDOTTO).encode(),
            json.dumps(_DIAGNOSTICS).encode(),
        ]
        opener = AsyncMock(return_value=(reader, writer))
        with patch("asyncio.open_connection", new=opener):
            async with client.session():
                device, zones = await client.async_update()
                self.assertEqual(await client.get_diagnostics(), _DIAGNOSTICS)
                self.assertIs(client.device, device)
                self.assertIs(client.zones, zones)
                self.assertTrue(client.connected)
                writer.close.assert_not_called()
        opener.assert_awaited_once()
        writer.close.assert_called_once()
        self.assertEqual([json.loads(call.args[0])["c"]
                          for call in writer.write.call_args_list],
                         ["stato_r", "read_stato_r"])

    async def test_missing_echo_with_diagnostic_fields(self):
        client = self.make_client()
        reply = {"res": 1, "reset": "POWER-ON RESET"}
        client._send_command_with_retry = AsyncMock(return_value=reply)
        self.assertEqual(await client.get_diagnostics(), reply)

    async def test_rejected_commands_do_not_fall_back(self):
        for response in ({"res": 2}, {"res": 3}, {"res": 4}, {"reset": "UNKNOWN"}):
            with self.subTest(response=response):
                client = self.make_client()
                client._send_command_with_retry = AsyncMock(return_value=response)
                with self.assertRaisesRegex(PolarisApiError, "read_stato_r error: res="):
                    await client.get_diagnostics()
                client._send_command_with_retry.assert_awaited_once_with(
                    {"c": "read_stato_r", "pin": "1234"}
                )
                self.assertEqual(client._stato_cmd, "stato_r")

    async def test_unexpected_success_reply(self):
        for response in ({"res": 1}, _STATUS_RIDOTTO,
                         {"res": 1, "c": "stato_zona", "vfw": "5.0.17"}, []):
            with self.subTest(response=response):
                client = self.make_client()
                client._send_command_with_retry = AsyncMock(return_value=response)
                with self.assertRaises(PolarisApiError):
                    await client.get_diagnostics()

    async def test_no_response(self):
        client = self.make_client()
        client._send_command_with_retry = AsyncMock(return_value=None)
        with self.assertRaisesRegex(TimeoutError, "read_stato_r"):
            await client.get_diagnostics()

    async def test_cloud_is_explicitly_unsupported(self):
        client = PolarisCloudClient("a@b.c", "secret", "CU1", "1234",
                                    android_id="0123456789abcdef")
        with patch.object(client, "_device_call", new_callable=AsyncMock) as call:
            with self.assertRaisesRegex(PolarisApiError, "local-only"):
                await client.get_diagnostics()
            call.assert_not_awaited()
