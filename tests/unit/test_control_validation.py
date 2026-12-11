"""Tests for TSL specs parsing and pre-write control validation (issue #125)."""

import base64
import io
import json
import logging
from unittest.mock import MagicMock, patch

import ble_transport as ble_module
from ble_transport import BLETransport
from cloud_api import get_product_tsl
from local_transport import LocalTransport
from monitor import PecronMonitor
from protocol import _parse_tsl_specs, _validate_control_write


FAKE_KEY_B64 = base64.b64encode(bytes(range(16))).decode("ascii")


class TestParseTslSpecs:
    def test_parses_quectel_enum_list_of_dicts(self):
        raw = [
            {"dataType": "ENUM", "name": "Off", "value": "0"},
            {"dataType": "ENUM", "name": "Low", "value": "1"},
            {"dataType": "ENUM", "name": "Medium", "value": "2"},
            {"dataType": "ENUM", "name": "High", "value": "3"},
        ]
        assert _parse_tsl_specs("ENUM", raw) == {"values": [0, 1, 2, 3]}

    def test_parses_enum_dict_mapping(self):
        assert _parse_tsl_specs("ENUM", {"0": "50Hz", "1": "60Hz"}) == {"values": [0, 1]}

    def test_parses_int_min_max_dict_and_single_element_list(self):
        assert _parse_tsl_specs("INT", {"min": "30", "max": "100", "step": "1", "unit": "%"}) == {
            "min": 30,
            "max": 100,
        }
        assert _parse_tsl_specs("INT", [{"min": 0, "max": 10}]) == {"min": 0, "max": 10}

    def test_ignores_inverted_or_malformed_specs(self):
        assert _parse_tsl_specs("INT", {"min": "100", "max": "30"}) == {}
        assert _parse_tsl_specs("INT", {"min": "bad", "max": ""}) == {}
        assert _parse_tsl_specs("ENUM", [{"name": "missing value"}]) == {}
        assert _parse_tsl_specs("BOOL", [{"value": "0"}, {"value": "1"}]) == {}
        assert _parse_tsl_specs("ENUM", None) == {}


class TestValidateControlWrite:
    def test_rejects_read_only_even_when_range_check_disabled(self):
        ctrl = {"id": 1, "type": "INT", "access": "R", "min": 0, "max": 100}
        err = _validate_control_write(ctrl, 50, code="battery_percentage", check_range=False)
        assert err == "Control battery_percentage is read-only (access=R)"

    def test_enforces_enum_allowed_values(self):
        ctrl = {"id": 88, "type": "ENUM", "access": "RW", "values": [0, 1, 2, 3]}
        assert _validate_control_write(ctrl, 1, code="key_light_us") is None
        assert _validate_control_write(ctrl, "3", code="key_light_us") is None
        assert "out of range" in _validate_control_write(ctrl, 9, code="key_light_us")
        assert "Invalid value" in _validate_control_write(ctrl, True, code="key_light_us")
        assert _validate_control_write(ctrl, 9, code="key_light_us", check_range=False) is None

    def test_enforces_int_min_max_bounds(self):
        ctrl = {"id": 46, "type": "INT", "access": "RW", "min": 30, "max": 100}
        assert _validate_control_write(ctrl, 30, code="ups_start_charge_value_as") is None
        assert _validate_control_write(ctrl, 100, code="ups_start_charge_value_as") is None
        assert "below minimum 30" in _validate_control_write(
            ctrl, 29, code="ups_start_charge_value_as"
        )
        assert "exceeds maximum 100" in _validate_control_write(
            ctrl, 101, code="ups_start_charge_value_as"
        )
        assert (
            _validate_control_write(ctrl, 101, code="ups_start_charge_value_as", check_range=False)
            is None
        )

    def test_enforces_float_bounds_and_rejects_nan(self):
        ctrl = {"id": 10, "type": "FLOAT", "access": "RW", "min": 0.5, "max": 5.5}
        assert _validate_control_write(ctrl, 2.5, code="gain") is None
        assert "exceeds maximum" in _validate_control_write(ctrl, 6.0, code="gain")
        assert "Invalid value" in _validate_control_write(ctrl, float("nan"), code="gain")


class TestGetProductTslSpecs:
    def test_preserves_enum_values_and_int_bounds_from_product_tsl(self):
        payload = {
            "code": 200,
            "data": {
                "properties": [
                    {
                        "id": 88,
                        "code": "key_light_us",
                        "name": "Key light",
                        "dataType": "ENUM",
                        "subType": "RW",
                        "specs": [
                            {"dataType": "ENUM", "name": "Off", "value": "0"},
                            {"dataType": "ENUM", "name": "Low", "value": "1"},
                            {"dataType": "ENUM", "name": "Med", "value": "2"},
                            {"dataType": "ENUM", "name": "High", "value": "3"},
                        ],
                    },
                    {
                        "id": 46,
                        "code": "ups_start_charge_value_as",
                        "name": "UPS threshold",
                        "dataType": {"type": "INT", "specs": {"min": "30", "max": "100"}},
                        "subType": "RW",
                    },
                    {
                        "id": 1,
                        "code": "battery_percentage",
                        "name": "Battery %",
                        "dataType": "INT",
                        "subType": "R",
                        "specs": {"min": "0", "max": "100"},
                    },
                ]
            },
        }
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = io.BytesIO(json.dumps(payload).encode("utf-8"))
        fake_resp.__exit__.return_value = False

        with patch("cloud_api.urllib.request.urlopen", return_value=fake_resp):
            controls = get_product_tsl("tok", {"base_url": "https://example.test"}, "p11uAG")

        assert controls["key_light_us"] == {
            "id": 88,
            "type": "ENUM",
            "desc": "Key light",
            "access": "RW",
            "values": [0, 1, 2, 3],
        }
        assert controls["ups_start_charge_value_as"] == {
            "id": 46,
            "type": "INT",
            "desc": "UPS threshold",
            "access": "RW",
            "min": 30,
            "max": 100,
        }
        assert controls["battery_percentage"] == {
            "id": 1,
            "type": "INT",
            "desc": "Battery %",
            "access": "R",
            "min": 0,
            "max": 100,
        }


class TestMonitorAndTransportPreWriteValidation:
    def _make_monitor(self):
        monitor = PecronMonitor({"region": "na"})
        monitor.token_data = {"token": "tok"}
        monitor.devices = [
            {
                "device_key": "F3000DEV",
                "product_key": "p11uAG",
                "device_name": "F3000LFP",
                "controls": {
                    "key_light_us": {
                        "id": 88,
                        "type": "ENUM",
                        "access": "RW",
                        "values": [0, 1, 2, 3],
                    },
                    "battery_percentage": {
                        "id": 1,
                        "type": "INT",
                        "access": "R",
                        "min": 0,
                        "max": 100,
                    },
                },
            }
        ]
        return monitor

    def test_monitor_rejects_out_of_range_enum_before_transport(self, caplog):
        monitor = self._make_monitor()
        with (
            patch("monitor_controls.set_device_property_rest") as rest,
            caplog.at_level(logging.ERROR, logger="pecron"),
        ):
            assert monitor.send_control("F3000DEV", "key_light_us", 9) is False

        rest.assert_not_called()
        assert monitor._packet_id == 0
        assert "key_light_us value 9 is out of range" in caplog.text

    def test_monitor_probe_bypasses_range_check_and_restores_flag(self):
        monitor = self._make_monitor()
        sent_values = []
        readbacks = iter([1, 2, 3, 3])  # original=1, probe 2->2, 3->3, 4->mismatch (3)

        def fake_rest(_tok, _region, _pk, _dk, props):
            sent_values.append(props["key_light_us"])
            return True

        def fake_request():
            monitor.latest_data["F3000DEV"] = {"key_light_us": next(readbacks)}

        monitor._request_status = MagicMock(side_effect=fake_request)

        with (
            patch("monitor_controls.set_device_property_rest", side_effect=fake_rest),
            patch("monitor_controls.time.sleep"),
        ):
            result = monitor.probe_control_values("F3000DEV", "key_light_us", 2, 4)

        assert sent_values == [2, 3, 4, 1]
        assert result["valid_values"] == [2, 3]
        assert result["stop_value"] == 4
        assert result["reason"] == "readback_mismatch"
        assert getattr(monitor, "_skip_control_range_check", False) is False
        # Normal send_control still enforces bounds after probe completes.
        with patch("monitor_controls.set_device_property_rest") as rest:
            assert monitor.send_control("F3000DEV", "key_light_us", 9) is False
            rest.assert_not_called()

    def test_local_transport_rejects_readonly_and_out_of_range_before_wire(self, caplog):
        controls = {
            "key_light_us": {"id": 88, "type": "ENUM", "access": "RW", "values": [0, 1, 2, 3]},
            "battery_percentage": {"id": 1, "type": "INT", "access": "R", "min": 0, "max": 100},
        }
        lt = LocalTransport("192.0.2.10", FAKE_KEY_B64, device_key="F3000DEV", controls=controls)
        lt._sock = MagicMock()
        lt._iv = bytes(range(16, 32))
        lt._encrypted = True
        lt._connected = True
        lt._send_control_packet = MagicMock(return_value=True)

        with caplog.at_level(logging.ERROR, logger="pecron"):
            assert lt.send_control(1, 50, "INT", verify=False) is False
            assert lt.send_control(88, 9, "ENUM", verify=False) is False

        lt._send_control_packet.assert_not_called()
        assert "battery_percentage is read-only" in caplog.text
        assert "key_light_us value 9 is out of range" in caplog.text

        # Valid write proceeds; validate_range=False bypasses range but not read-only.
        assert lt.send_control(88, 2, "ENUM", verify=False) is True
        assert lt.send_control(88, 9, "ENUM", verify=False, validate_range=False) is True
        assert lt.send_control(1, 50, "INT", verify=False, validate_range=False) is False
        assert lt._send_control_packet.call_count == 2

    def test_ble_transport_rejects_readonly_and_out_of_range_before_wire(self, monkeypatch, caplog):
        monkeypatch.setattr(ble_module, "HAS_BLE", True)
        controls = {
            "key_light_us": {"id": 88, "type": "ENUM", "access": "RW", "values": [0, 1, 2, 3]},
            "battery_percentage": {"id": 1, "type": "INT", "access": "R", "min": 0, "max": 100},
        }
        ble = BLETransport(
            auth_key_b64=FAKE_KEY_B64,
            device_address="AA:BB:CC:DD:EE:FF",
            device_key="F3000DEV",
            controls=controls,
        )
        ble._iv = bytes(range(16, 32))
        ble._encrypted = True
        ble._connected = True
        ble._send_control_packet = MagicMock(return_value=True)

        with caplog.at_level(logging.ERROR, logger="pecron"):
            assert ble.send_control(1, 50, "INT", verify=False) is False
            assert ble.send_control(88, 9, "ENUM", verify=False) is False

        ble._send_control_packet.assert_not_called()
        assert "battery_percentage is read-only" in caplog.text
        assert "key_light_us value 9 is out of range" in caplog.text

        assert ble.send_control(88, 3, "ENUM", verify=False) is True
        assert ble._send_control_packet.call_count == 1
