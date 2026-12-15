"""Tests for PolarisAutoDiscovery helpers (no network required)."""
import asyncio
import json
import unittest
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from open_polaris_local_api.polaris_auto_discovery import (
    PolarisAutoDiscovery,
    _build_probe,
    _is_valid_polaris_response,
)


# ─── _build_probe ─────────────────────────────────────────────────────────────

class TestBuildProbe(unittest.TestCase):

    def test_returns_bytes(self):
        self.assertIsInstance(_build_probe("1234"), bytes)

    def test_valid_json(self):
        parsed = json.loads(_build_probe("9999").decode("utf-8"))
        self.assertIsInstance(parsed, dict)

    def test_contains_pin(self):
        parsed = json.loads(_build_probe("5678").decode("utf-8"))
        self.assertEqual(parsed["pin"], "5678")

    def test_contains_cmd(self):
        parsed = json.loads(_build_probe("0").decode("utf-8"))
        self.assertEqual(parsed["c"], "stato_r")


# Representative compact stato_r response without serial or fw_ver metadata.
_COMPACT_RESPONSE = {
    "c": "stato_r",
    "res": 1,
    "off": 0,
    "cl": 0,
    "cl_m": 0,
    "m_nr": 1,
    "ir": 1,
    "tc": 230,
    "us": 50,
    "fi": 1,
    "fe": 1,
    "err_cu": 0,
    "zone": [{"nr": 1, "n": "Zone A", "t": 210, "ts": 220, "off": 0, "err": 0}],
}


# ─── _is_valid_polaris_response ───────────────────────────────────────────────

class TestIsValidPolarisResponse(unittest.TestCase):

    @staticmethod
    def _valid() -> dict[str, Any]:
        return {"res": 1, "fw_ver": "1.0", "serial": "SN001", "name": "TestCU"}

    def test_valid_response_res1_accepted(self):
        self.assertTrue(_is_valid_polaris_response(self._valid()))

    def test_valid_response_res4_accepted(self):
        r = self._valid()
        r["res"] = 4  # old firmware: stato_r not found, still a Polaris device
        self.assertTrue(_is_valid_polaris_response(r))

    def test_compact_response_accepted(self):
        self.assertTrue(_is_valid_polaris_response(_COMPACT_RESPONSE))

    def test_compact_response_without_command_echo_accepted(self):
        r = dict(_COMPACT_RESPONSE)
        del r["c"]
        self.assertTrue(_is_valid_polaris_response(r))

    def test_compact_response_without_zones_accepted(self):
        self.assertTrue(_is_valid_polaris_response({**_COMPACT_RESPONSE, "zone": []}))

    def test_compact_response_missing_status_fields_rejected(self):
        for key in ("off", "cl", "cl_m", "err_cu", "zone", "res"):
            with self.subTest(key=key):
                r = dict(_COMPACT_RESPONSE)
                del r[key]
                self.assertFalse(_is_valid_polaris_response(r))

    def test_compact_response_invalid_zone_list_rejected(self):
        for zones in (None, {}, "zone"):
            with self.subTest(zones=zones):
                self.assertFalse(_is_valid_polaris_response({**_COMPACT_RESPONSE, "zone": zones}))

    def test_compact_response_wrong_command_rejected(self):
        self.assertFalse(_is_valid_polaris_response({**_COMPACT_RESPONSE, "c": "stato_zona"}))

    def test_compact_error_responses_rejected(self):
        for res in (0, 2, 3, 4):
            with self.subTest(res=res):
                self.assertFalse(_is_valid_polaris_response({**_COMPACT_RESPONSE, "res": res}))

    def test_generic_reply_rejected(self):
        for r in ({"res": 1}, {"c": "stato_r", "res": 1}, {"res": 4}):
            self.assertFalse(_is_valid_polaris_response(r))

    def test_non_dict_rejected(self):
        for inp in ["not a dict", None, [], 42]:
            self.assertFalse(_is_valid_polaris_response(inp))

    def test_missing_fw_ver_rejected(self):
        r = self._valid()
        del r["fw_ver"]
        self.assertFalse(_is_valid_polaris_response(r))

    def test_missing_serial_rejected(self):
        r = self._valid()
        del r["serial"]
        self.assertFalse(_is_valid_polaris_response(r))

    def test_wrong_res_rejected(self):
        r = self._valid()
        r["res"] = 2
        self.assertFalse(_is_valid_polaris_response(r))

    def test_missing_res_rejected(self):
        r = self._valid()
        del r["res"]
        self.assertFalse(_is_valid_polaris_response(r))


# ─── _subnet_scan validation ──────────────────────────────────────────────────

class TestSubnetScanValidation(unittest.IsolatedAsyncioTestCase):

    async def test_ipv6_subnet_raises_value_error(self):
        with self.assertRaises(ValueError):
            await PolarisAutoDiscovery._subnet_scan(
                probe=b"",
                subnet="fd00::/64",
                port=1235,
                probe_timeout=0.01,
                max_concurrent=1,
                verbose=False,
            )

    async def test_invalid_subnet_raises_value_error(self):
        with self.assertRaises(ValueError):
            await PolarisAutoDiscovery._subnet_scan(
                probe=b"",
                subnet="not_a_subnet",
                port=1235,
                probe_timeout=0.01,
                max_concurrent=1,
                verbose=False,
            )


# ─── _probe_host ──────────────────────────────────────────────────────────────

_VALID_RESPONSE = {"res": 1, "fw_ver": "1.0", "serial": "SN001", "name": "TestCU"}


def _make_tcp_mock(response: dict):
    """Return (reader, writer) mocks that simulate a single Polaris TCP response."""
    reader = AsyncMock()
    encoded = json.dumps(response).encode("utf-8")
    reader.read.side_effect = [encoded, b""]

    writer = MagicMock()  # StreamWriter.write/close are sync; only drain/wait_closed are async
    writer.drain = AsyncMock()
    writer.wait_closed = AsyncMock(return_value=None)
    return reader, writer


class TestProbeHost(unittest.IsolatedAsyncioTestCase):

    async def test_valid_response_returns_ip(self):
        reader, writer = _make_tcp_mock(_VALID_RESPONSE)
        with patch("asyncio.open_connection", return_value=(reader, writer)):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.1", 1235, b"probe", 1.5, False)
        self.assertEqual(result, "192.168.1.1")

    async def test_compact_response_returns_ip(self):
        reader, writer = _make_tcp_mock(_COMPACT_RESPONSE)
        probe = _build_probe("1234")
        with patch("asyncio.open_connection", return_value=(reader, writer)):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.33", 1235, probe, 1.5, False)
        self.assertEqual(result, "192.168.1.33")
        writer.write.assert_called_once_with(probe)
        writer.close.assert_called_once()
        writer.wait_closed.assert_awaited_once()

    async def test_valid_response_res4_returns_ip(self):
        reader, writer = _make_tcp_mock({**_VALID_RESPONSE, "res": 4})
        with patch("asyncio.open_connection", return_value=(reader, writer)):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.2", 1235, b"probe", 1.5, False)
        self.assertEqual(result, "192.168.1.2")

    async def test_invalid_response_returns_none(self):
        reader, writer = _make_tcp_mock({"res": 0, "something": "else"})
        with patch("asyncio.open_connection", return_value=(reader, writer)):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.3", 1235, b"probe", 1.5, False)
        self.assertIsNone(result)

    async def test_connection_refused_returns_none(self):
        with patch("asyncio.open_connection", side_effect=OSError("refused")):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.4", 1235, b"probe", 1.5, False)
        self.assertIsNone(result)

    async def test_timeout_returns_none(self):
        with patch("asyncio.open_connection", side_effect=asyncio.TimeoutError):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.5", 1235, b"probe", 1.5, False)
        self.assertIsNone(result)

    async def test_empty_response_returns_none(self):
        reader = AsyncMock()
        reader.read.side_effect = [b""]
        writer = MagicMock()  # StreamWriter.write/close are sync; only drain/wait_closed are async
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock(return_value=None)
        with patch("asyncio.open_connection", return_value=(reader, writer)):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.6", 1235, b"probe", 1.5, False)
        self.assertIsNone(result)

    async def test_invalid_json_returns_none(self):
        reader = AsyncMock()
        reader.read.side_effect = [b"not json", b""]
        writer = MagicMock()  # StreamWriter.write/close are sync; only drain/wait_closed are async
        writer.drain = AsyncMock()
        writer.wait_closed = AsyncMock(return_value=None)
        with patch("asyncio.open_connection", return_value=(reader, writer)):
            result = await PolarisAutoDiscovery._probe_host("192.168.1.7", 1235, b"probe", 1.5, False)
        self.assertIsNone(result)


# ─── discover (integration-style, mocked) ────────────────────────────────────

class TestDiscover(unittest.IsolatedAsyncioTestCase):

    async def test_returns_sorted_discovered_ips(self):
        """Only hosts with valid Polaris responses appear in the result."""
        responses = {
            "192.168.1.10": json.dumps(_VALID_RESPONSE).encode(),
            "192.168.1.20": json.dumps(_COMPACT_RESPONSE).encode(),
        }

        async def fake_open_connection(ip, port):
            reader = AsyncMock()
            writer = MagicMock()  # StreamWriter.write/close are sync; only drain/wait_closed are async
            writer.drain = AsyncMock()
            writer.wait_closed = AsyncMock(return_value=None)
            if ip in responses:
                reader.read.side_effect = [responses[ip], b""]
            else:
                raise OSError("no device")
            return reader, writer

        with patch("asyncio.open_connection", side_effect=fake_open_connection):
            result = await PolarisAutoDiscovery.discover(
                pin="1234",
                subnet="192.168.1.0/24",
                probe_timeout=0.1,
            )

        self.assertEqual(result, ["192.168.1.10", "192.168.1.20"])

    async def test_no_devices_returns_empty_list(self):
        with patch("asyncio.open_connection", side_effect=OSError("no device")):
            result = await PolarisAutoDiscovery.discover(
                pin="1234",
                subnet="192.168.1.0/24",
                probe_timeout=0.1,
            )
        self.assertEqual(result, [])


if __name__ == "__main__":
    unittest.main()
