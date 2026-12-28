from unittest import TestCase

import afc_review


class OfflineAfc(TestCase):
    def setUp(self):
        self.req = dict(requestId="A", deviceDescriptor=dict(certificationId=[dict(rulesetId="test")]),
                        inquiredFrequencyRange=[dict(lowFrequency=5945, highFrequency=5985)],
                        inquiredChannels=[dict(globalOperatingClass=131, channelCfi=[1, 5])])
        self.res = dict(requestId="A", rulesetId="test", response=dict(responseCode=0),
                        availabilityExpireTime="2030-01-01T00:00:00Z",
                        availableFrequencyInfo=[
                            dict(frequencyRange=dict(lowFrequency=5945, highFrequency=5955), maxPsd=7),
                            dict(frequencyRange=dict(lowFrequency=5955, highFrequency=5985), maxPSD=4.8)],
                        availableChannelInfo=[dict(globalOperatingClass=131, channelCfi=[1, 5],
                                                   maxEirp=[21, 15])])

    def review(self, remaining=600):
        return afc_review.review(
            dict(version="1.4", availableSpectrumInquiryRequests=[self.req]),
            dict(version="1.4", availableSpectrumInquiryResponses=[self.res]),
            dict(table_state="observed", limits_20mhz=[dict(center_mhz=5955, limit_dbm=18)]),
            now=1893456000 - remaining)

    def test_intersection_and_expiry(self):
        self.assertEqual(self.review()["limits_20mhz"], [
            dict(center_mhz=5955, limit_dbm=17.5), dict(center_mhz=5975, limit_dbm=15)])
        self.assertEqual(self.review()["outside_mhz"], [5955])
        self.assertFalse(self.review()["grant_verified"])
        self.assertEqual(self.review(300)["time_state"], "expiring")
        self.assertEqual(self.review(0)["limits_20mhz"], [])
        self.assertEqual(self.review(-1)["time_state"], "expired")
        self.res["availableFrequencyInfo"][0]["frequencyRange"]["highFrequency"] -= 1
        self.assertEqual(self.review()["limits_20mhz"], [dict(center_mhz=5975, limit_dbm=15)])

    def test_wide_limits_require_explicit_centers_and_full_coverage(self):
        self.assertEqual(self.review()["explicit_wide_limits"], [])
        self.req["inquiredChannels"].append(dict(globalOperatingClass=132, channelCfi=[3]))
        self.res["availableChannelInfo"].append(dict(globalOperatingClass=132, channelCfi=[3], maxEirp=[24]))
        self.assertEqual(self.review()["explicit_wide_limits"],
                         [dict(center_mhz=5965, width_mhz=40, limit_dbm=20.5)])
        self.res["availableFrequencyInfo"][1]["frequencyRange"]["lowFrequency"] += 1
        self.assertEqual(self.review()["explicit_wide_limits"], [])

    def test_reject_bad_exchange(self):
        for key, value in (("requestId", "B"), ("rulesetId", "other"),
                           ("availabilityExpireTime", "2030-01-01"), ("response", dict(responseCode=False))):
            original = self.res[key]
            self.res[key] = value
            with self.assertRaises(ValueError):
                self.review()
            self.res[key] = original
        self.res["availableChannelInfo"][0]["maxEirp"].pop()
        with self.assertRaises(ValueError):
            self.review()
