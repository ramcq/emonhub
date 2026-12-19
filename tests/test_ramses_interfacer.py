"""Tests for EmonHubRamsesInterfacer.

Run from the repository root:  python3 -m unittest discover tests

Messages are stand-ins with the src, dst and payload that ramses_rf decodes from
real evohome traffic, so ramses_rf is not needed.
"""

import logging
import os
import sys
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "src", "interfacers"))

import EmonHubRamsesInterfacer as ramses  # noqa: E402

CTL = "01:060478"


def msg(src, dst, payload):
    return SimpleNamespace(src=SimpleNamespace(id=src), dst=SimpleNamespace(id=dst), payload=payload)


class ListenerTest(unittest.TestCase):

    def setUp(self):
        self.listener = ramses.RamsesListener("/dev/null", logging.getLogger("test"))
        self.listener.configure(CTL, {"01": "kitchen"}, {"04:222222": "hall"})

    def values(self):
        return self.listener.snapshot(3600, 3600)

    def test_controller_zones(self):
        self.listener._handle(msg(CTL, CTL, [
            {"zone_index": "00", "temperature": 18.49},
            {"zone_index": "01", "temperature": 20.03},
            {"zone_index": "03", "temperature": None},
        ]))
        self.listener._handle(msg(CTL, CTL, {"domain_index": "FC", "heat_demand": 0.5}))
        self.assertEqual(self.values(), {"zone00_temp": 18.49, "kitchen_temp": 20.03, "system_demand": 50.0})

    def test_unavailable_value_is_dropped(self):
        self.listener._handle(msg(CTL, CTL, [{"zone_index": "03", "temperature": 19.0}]))
        self.listener._handle(msg(CTL, CTL, [{"zone_index": "03", "temperature": None}]))
        self.assertEqual(self.values(), {})

    def test_device_learned_from_traffic_to_controller(self):
        self.listener._handle(msg("04:111111", "04:111111", {"battery_low": False, "battery_level": 0.5}))
        self.assertEqual(self.values(), {})
        self.listener._handle(msg("04:111111", CTL, {"zone_index": "03", "heat_demand": 0.25}))
        self.listener._handle(msg("04:111111", CTL, {"zone_index": "03", "window_open": True}))
        self.listener._handle(msg("04:111111", "04:111111", {"battery_low": False, "battery_level": 0.5}))
        self.assertEqual(self.values(), {
            "04_111111_demand": 25.0, "04_111111_window": 1.0,
            "04_111111_battery_low": 0.0, "04_111111_battery": 50.0,
        })

    def test_named_device_heard_without_learning(self):
        self.listener._handle(msg("04:222222", "04:222222", {"temperature": 20.0}))
        self.assertEqual(self.values(), {"hall_temp": 20.0})

    def test_other_systems_ignored(self):
        self.listener._handle(msg("01:999999", "01:999999", [{"zone_index": "00", "temperature": 15.0}]))
        self.listener._handle(msg("04:333333", "01:999999", {"zone_index": "00", "heat_demand": 1.0}))
        self.assertEqual(self.values(), {})

    def test_stale_values_expire(self):
        self.listener._handle(msg(CTL, CTL, [{"zone_index": "00", "temperature": 18.0}]))
        self.listener._handle(msg("04:222222", "04:222222", {"battery_level": 1.0}))
        for key in self.listener._values:
            ts, value = self.listener._values[key]
            self.listener._values[key] = (ts - 7200, value)
        self.assertEqual(self.listener.snapshot(3600, 86400), {"hall_battery": 100.0})


class InterfacerTest(unittest.TestCase):

    def test_zone_keys_normalised(self):
        self.assertEqual(ramses.zone_key("1"), "01")
        self.assertEqual(ramses.zone_key(" 0a"), "0A")

    def test_read_publishes_once_per_interval(self):
        i = ramses.EmonHubRamsesInterfacer("Evohome")
        i._listener = ramses.RamsesListener("/dev/null", logging.getLogger("test"))
        i._listener._thread = object()  # don't start the radio
        i.set(controller=CTL, read_interval="60", pubchannels=["ToEmonCMS"])
        i._listener._handle(msg(CTL, CTL, [{"zone_index": "00", "setpoint": 21.0}]))
        c = i.read()
        self.assertEqual(c.nodeid, "evohome")
        self.assertEqual(c.names, ["zone00_setpoint"])
        self.assertEqual(c.realdata, [21.0])
        self.assertFalse(i.read())
        self.assertGreater(i._next_read, time.time())


if __name__ == "__main__":
    unittest.main()
