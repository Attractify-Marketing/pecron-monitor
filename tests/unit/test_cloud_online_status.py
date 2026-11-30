"""Regression tests for cloud online-status detection and resolve_devices (#115)."""

import json
import logging
import urllib.error
from unittest.mock import MagicMock, patch

import cloud_api


REGION = {
    "name": "North America",
    "base_url": "https://iot-api.landecia.com",
}


def _mock_urlopen_responses(responses):
    """Build a urlopen side_effect returning JSON payloads or raising exceptions."""
    iterator = iter(responses)

    def fake_urlopen(req, timeout=15):
        item = next(iterator)
        if isinstance(item, Exception):
            raise item
        cm = MagicMock()
        cm.__enter__.return_value.read.return_value = json.dumps(item).encode("utf-8")
        return cm

    return fake_urlopen


class TestOnlineStatusFromUserDeviceList:
    def test_reads_online_status_true_from_user_device_list(self):
        payload = {
            "code": 200,
            "data": {
                "list": [
                    {
                        "productKey": "pk1",
                        "deviceKey": "AA11BB22CC33",
                        "productName": "F1000LFP",
                        "onlineStatus": 1,
                        "deviceStatus": "在线",
                    }
                ],
                "hasNextPage": False,
            },
        }
        seen_urls = []

        def fake_urlopen(req, timeout=15):
            seen_urls.append(req.full_url)
            cm = MagicMock()
            cm.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
            return cm

        with patch("cloud_api.urllib.request.urlopen", side_effect=fake_urlopen):
            status = cloud_api.get_device_online_status("tok", REGION, "pk1", "aa11bb22cc33")

        assert status == {"online": True, "onlineStatus": 1, "deviceStatus": "在线"}
        assert len(seen_urls) == 1
        assert "userDeviceList" in seen_urls[0]
        assert "getDeviceOnlineStatus" not in seen_urls[0]

    def test_reads_online_status_false_from_user_device_list(self):
        payload = {
            "code": 200,
            "data": {
                "list": [
                    {
                        "productKey": "pk1",
                        "deviceKey": "AA11BB22CC33",
                        "onlineStatus": 0,
                        "deviceStatus": "离线",
                    }
                ],
                "hasNextPage": False,
            },
        }
        with patch(
            "cloud_api.urllib.request.urlopen", side_effect=_mock_urlopen_responses([payload])
        ):
            status = cloud_api.get_device_online_status("tok", REGION, "pk1", "AA11BB22CC33")

        assert status == {"online": False, "onlineStatus": 0, "deviceStatus": "离线"}

    def test_paginates_user_device_list_when_has_next_page(self):
        page1 = {
            "code": 200,
            "data": {
                "list": [
                    {"productKey": "pk1", "deviceKey": "DEV1", "onlineStatus": 1},
                ],
                "hasNextPage": True,
            },
        }
        page2 = {
            "code": 200,
            "data": {
                "list": [
                    {"productKey": "pk2", "deviceKey": "DEV2", "onlineStatus": 0},
                ],
                "hasNextPage": False,
            },
        }
        seen_urls = []

        def fake_urlopen(req, timeout=15):
            seen_urls.append(req.full_url)
            payload = page1 if len(seen_urls) == 1 else page2
            cm = MagicMock()
            cm.__enter__.return_value.read.return_value = json.dumps(payload).encode("utf-8")
            return cm

        with patch("cloud_api.urllib.request.urlopen", side_effect=fake_urlopen):
            status = cloud_api.get_device_online_status("tok", REGION, "pk2", "DEV2")

        assert status == {"online": False, "onlineStatus": 0}
        assert "pageNum=1" in seen_urls[0]
        assert "pageNum=2" in seen_urls[1]

    def test_returns_empty_dict_on_http_error_or_missing_device(self):
        err = urllib.error.HTTPError("https://example.test", 500, "Server Error", {}, None)
        with patch("cloud_api.urllib.request.urlopen", side_effect=_mock_urlopen_responses([err])):
            assert cloud_api.get_device_online_status("tok", REGION, "pk1", "DEV1") == {}

        empty_list = {"code": 200, "data": {"list": [], "hasNextPage": False}}
        with patch(
            "cloud_api.urllib.request.urlopen", side_effect=_mock_urlopen_responses([empty_list])
        ):
            assert cloud_api.get_device_online_status("tok", REGION, "pk1", "DEV1") == {}

    def test_parse_online_status_falls_back_to_device_status_string(self):
        assert cloud_api._parse_online_status({"deviceStatus": "在线"}) is True
        assert cloud_api._parse_online_status({"deviceStatus": "离线"}) is False
        assert cloud_api._parse_online_status({"deviceStatus": "unknown"}) is None
        assert cloud_api._parse_online_status({}) is None

    def test_get_user_devices_keeps_config_safe_dict_shape(self):
        payload = {
            "code": 200,
            "data": {
                "list": [
                    {
                        "productKey": "pk1",
                        "deviceKey": "DEV1",
                        "productName": "F1000LFP",
                        "onlineStatus": 1,
                        "deviceStatus": "在线",
                    }
                ],
                "hasNextPage": False,
            },
        }
        with patch(
            "cloud_api.urllib.request.urlopen", side_effect=_mock_urlopen_responses([payload])
        ):
            devices = cloud_api.get_user_devices("tok", REGION)

        assert devices == [{"product_key": "pk1", "device_key": "DEV1", "name": "F1000LFP"}]


class TestResolveDevicesTriStateLogging:
    def _config(self, count=1):
        return {
            "devices": [
                {
                    "product_key": f"pk{i}",
                    "device_key": f"DEV{i}",
                    "name": f"Unit{i}",
                }
                for i in range(1, count + 1)
            ]
        }

    def test_online_devices_log_online_and_fetch_device_list_once(self, monkeypatch, caplog):
        raw_devs = [
            {"productKey": "pk1", "deviceKey": "DEV1", "onlineStatus": 1},
            {"productKey": "pk2", "deviceKey": "DEV2", "onlineStatus": 1},
        ]
        mock_list = MagicMock(return_value=raw_devs)
        monkeypatch.setattr(
            cloud_api,
            "get_product_catalog",
            MagicMock(return_value={"pk1": "F1000LFP", "pk2": "F3000LFP"}),
        )
        monkeypatch.setattr(cloud_api, "_fetch_user_device_list", mock_list)
        monkeypatch.setattr(
            cloud_api,
            "verify_device",
            MagicMock(side_effect=[{"productName": "F1000LFP"}, {"productName": "F3000LFP"}]),
        )
        monkeypatch.setattr(cloud_api, "get_product_tsl", MagicMock(return_value={}))

        with caplog.at_level(logging.INFO, logger="pecron"):
            devices = cloud_api.resolve_devices(self._config(count=2), "tok", REGION)

        assert len(devices) == 2
        mock_list.assert_called_once_with("tok", REGION)
        warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings == []
        infos = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert sum("ONLINE" in msg for msg in infos) == 2

    def test_explicit_offline_device_logs_offline_warning(self, monkeypatch, caplog):
        raw_devs = [{"productKey": "pk1", "deviceKey": "DEV1", "onlineStatus": 0}]
        monkeypatch.setattr(
            cloud_api, "get_product_catalog", MagicMock(return_value={"pk1": "F1000LFP"})
        )
        monkeypatch.setattr(cloud_api, "_fetch_user_device_list", MagicMock(return_value=raw_devs))
        monkeypatch.setattr(
            cloud_api, "verify_device", MagicMock(return_value={"productName": "F1000LFP"})
        )
        monkeypatch.setattr(cloud_api, "get_product_tsl", MagicMock(return_value={}))

        with caplog.at_level(logging.INFO, logger="pecron"):
            devices = cloud_api.resolve_devices(self._config(count=1), "tok", REGION)

        assert len(devices) == 1
        warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 4
        assert "OFFLINE" in warnings[0]

    def test_unknown_online_status_does_not_warn_offline(self, monkeypatch, caplog):
        monkeypatch.setattr(
            cloud_api, "get_product_catalog", MagicMock(return_value={"pk1": "F1000LFP"})
        )
        monkeypatch.setattr(cloud_api, "_fetch_user_device_list", MagicMock(return_value=[]))
        monkeypatch.setattr(
            cloud_api, "verify_device", MagicMock(return_value={"productName": "F1000LFP"})
        )
        monkeypatch.setattr(cloud_api, "get_product_tsl", MagicMock(return_value={}))

        with caplog.at_level(logging.INFO, logger="pecron"):
            devices = cloud_api.resolve_devices(self._config(count=1), "tok", REGION)

        assert len(devices) == 1
        warnings = [r.message for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings == []
        infos = [r.message for r in caplog.records if r.levelno == logging.INFO]
        assert any("online status unknown" in msg for msg in infos)
