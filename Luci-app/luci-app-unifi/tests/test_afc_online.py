"""No live credentials, external traffic or radio writes."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import afc_online as afc


class OnlineAfc(TestCase):
    def setUp(self):
        self.now = 1893456000
        self.cfg = dict(
            enabled=True, interface="rax0", bssid="02:00:00:00:01:02",
            endpoint="https://example.invalid/inquiry", token="example",
            location_valid_until=self.now + 1200,
            inquiry=dict(deviceDescriptor=dict(serialNumber="test",
                         certificationId=[dict(rulesetId="example", id="example")]),
                         location=dict(ellipse=dict(center=dict(latitude=1, longitude=1),
                                       majorAxis=10, minorAxis=5, orientation=0),
                                       elevation=dict(heightType="AGL", height=2, verticalUncertainty=3)),
                         inquiredFrequencyRange=[dict(lowFrequency=5945, highFrequency=5985)]))
        self.radio = dict(bssid=self.cfg["bssid"], channel=1, six_ghz=True,
                          table_state="unavailable", afc_state="not_built", expiry_raw=None)
        self.reply = dict(requestId="01" * 16, rulesetId="example", response=dict(responseCode=0),
                          availabilityExpireTime="2030-01-01T01:00:00Z",
                          availableFrequencyInfo=[dict(frequencyRange=dict(lowFrequency=5945,
                                                                           highFrequency=5985),
                                                       maxPsd=5)])
        self.body = dict(version="1.4", availableSpectrumInquiryResponses=[self.reply])

    def test_missing_prerequisites(self):
        for change in (dict(enabled=False), dict(location_valid_until=self.now),
                       dict(endpoint="http://example.invalid/request"),
                       dict(endpoint="https://user@example.invalid/request"),
                       dict(endpoint="https://example.invalid/request?token=x"),
                       dict(auto_sp=1)):
            with self.assertRaises(ValueError):
                afc.prepare(dict(self.cfg, **change), self.now)
        url, request = afc.prepare(self.cfg, self.now)
        with patch.object(afc.http.client, "HTTPSConnection") as connection:
            cfg = self.cfg.copy()
            del cfg["token"]
            with self.assertRaises(ValueError):
                afc.post(cfg, url, request)
            connection.assert_not_called()

    def test_transport_does_not_follow_redirects_or_accept_duplicate_fields(self):
        url, request = afc.prepare(self.cfg, self.now)
        with patch.object(afc.http.client, "HTTPSConnection") as connection:
            reply = connection.return_value.getresponse.return_value
            reply.getheader.return_value = "identity"
            for status, body in ((307, b"{}"), (200, b"x" * 262145),
                                 (200, b'{"a":1,"a":2}')):
                reply.status, reply.read.return_value = status, body
                with self.assertRaises(ValueError):
                    afc.post(self.cfg, url, request)
            self.assertEqual(connection.return_value.request.call_count, 3)
            self.assertTrue(connection.call_args.kwargs["context"].check_hostname)

    def test_inquiry_lifecycle(self):
        recipe = Path(afc.__file__).resolve().parents[1] / "Makefile"
        legacy = "PKG_RELEASE:=102" in recipe.read_text().splitlines()
        clock = (afc.time, "monotonic") if legacy else (afc, "elapsed")
        with patch.object(afc, "binding", return_value=self.radio) as binding, \
             patch.object(afc, "revision", return_value=[1, 2, 3]), \
             patch.object(afc, "read_config", return_value=self.cfg), \
             patch.object(afc.os.path, "exists", return_value=True), \
             patch.object(afc.time, "time", return_value=self.now), \
             patch.object(*clock, return_value=10), \
             patch.object(afc.os, "urandom", return_value=b"\x01" * 16), \
             patch.object(afc, "post", return_value=self.body):
            data = afc.inquire(self.cfg)
            self.assertTrue(data["primary_20mhz_listed"])
            self.assertEqual(afc.checked(data)["state"], "response_received")
            if legacy:
                self.assertNotIn("radio_stamp", data)
            else:
                for changed in (dict(driver_epoch=42), dict(wa_build="20261209"), dict(afc_stop="pending")):
                    binding.return_value = dict(self.radio, **changed)
                    self.assertEqual(afc.checked(data), afc.inactive("radio_changed"))
                binding.return_value = self.radio
            with patch.object(afc, "revision", return_value=[2, 3, 4]):
                self.assertEqual(afc.checked(data), afc.inactive("configuration_changed"))
            self.assertFalse(data["auto_sp_requested"])
            self.assertFalse(data["auto_sp"])
            self.assertEqual(data["remaining_seconds"], 1200)
            self.assertNotIn("serialNumber", str(data))
            self.assertEqual(afc.current(data, self.now + 900, 910)["time_state"], "expiring")
            self.assertEqual(afc.current(data, self.now + 1200, 1210), afc.inactive("expired"))
            self.assertEqual(afc.current(data, self.now - 60, 11), afc.inactive("clock_changed"))
            self.cfg["auto_sp"] = True
            self.assertFalse(afc.inquire(self.cfg)["auto_sp"])
            self.reply["requestId"] = "stale"
            with self.assertRaises(ValueError):
                afc.inquire(self.cfg)
            self.reply["requestId"] = "01" * 16
            binding.side_effect = [self.radio, dict(self.radio, channel=5)]
            with self.assertRaises(ValueError):
                afc.inquire(self.cfg)

    def test_no_cached_grant_after_exit(self):
        with TemporaryDirectory() as tmp, patch.object(afc, "LOCK", tmp + "/lock"), \
             patch.object(afc, "STATE", tmp + "/state"):
            Path(afc.LOCK).touch()
            afc._publish({"state": "response_received"})
            self.assertEqual(afc.status(), afc.inactive("stopped"))
