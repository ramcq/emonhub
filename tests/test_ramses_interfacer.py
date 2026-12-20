"""Tests for EmonHubRamsesInterfacer.

Run from the repository root:  python3 -m unittest discover tests

Messages are stand-ins with the src, dst and payload that ramses_rf decodes from
real evohome traffic, so ramses_rf is not needed.
"""

import json
import logging
import os
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "src", "interfacers"))

import EmonHubRamsesInterfacer as ramses  # noqa: E402

CTL = "01:060478"


def msg(src, dst, payload, code="30C9"):
    return SimpleNamespace(src=SimpleNamespace(id=src), dst=SimpleNamespace(id=dst),
                           payload=payload, code=code)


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

    def test_trv_named_after_its_zone(self):
        battery = {"battery_low": False, "battery_level": 0.5}
        self.listener._handle(msg("04:111111", "04:111111", battery, "1060"))
        self.assertEqual(self.values(), {})
        # 30C9's zone_index from a TRV is not its zone
        self.listener._handle(msg("04:111111", CTL, {"zone_index": "00", "temperature": 19.5}, "30C9"))
        self.assertEqual(self.values(), {})
        self.listener._handle(msg("04:111111", CTL, {"zone_index": "01", "heat_demand": 0.25}, "3150"))
        self.listener._handle(msg("04:111111", CTL, {"zone_index": "01", "window_open": True}, "12B0"))
        self.listener._handle(msg("04:111111", "04:111111", battery, "1060"))
        self.listener._handle(msg("04:111111", CTL, {"zone_index": "00", "temperature": 19.5}, "30C9"))
        self.assertEqual(self.values(), {
            "kitchen_trv_demand": 25.0, "kitchen_trv_window": 1.0, "kitchen_trv_temp": 19.5,
            "kitchen_trv_battery_low": 0.0, "kitchen_trv_battery": 50.0,
        })

    def test_second_trv_in_zone_gets_id_suffix(self):
        for dev in ("04:111111", "04:444444"):
            self.listener._handle(msg(dev, CTL, {"zone_index": "05", "heat_demand": 0.5}, "3150"))
        self.assertEqual(self.values(), {"zone05_trv_demand": 50.0, "zone05_trv_444444_demand": 50.0})

    def test_other_device_types_named_by_id(self):
        self.listener._handle(msg("13:555555", CTL, {"relay_demand": 1.0}, "3EF0"))
        self.assertEqual(self.values(), {"13_555555_relay": 100.0})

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


class StateFileTest(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "evohome.json")

    def tearDown(self):
        self.dir.cleanup()

    def listener(self, controller=CTL, devices=None):
        listener = ramses.RamsesListener("/dev/null", logging.getLogger("test"), self.path)
        listener.configure(controller, {"01": "kitchen"}, devices or {})
        return listener

    def test_names_survive_restart(self):
        first = self.listener()
        for dev in ("04:111111", "04:222222"):
            first._handle(msg(dev, CTL, {"zone_index": "01", "heat_demand": 0.5}, "3150"))
        with open(self.path) as f:
            state = json.load(f)
        self.assertEqual(state["controller"], CTL)
        self.assertEqual(state["devices"]["04:222222"], {"zone": "01", "name": "kitchen_trv_222222"})

        # After a restart the second TRV is heard first, and keeps its name
        second = self.listener()
        second._handle(msg("04:222222", "04:222222", {"battery_level": 1.0}, "1060"))
        second._handle(msg("04:111111", "04:111111", {"battery_level": 0.5}, "1060"))
        self.assertEqual(second.snapshot(3600, 3600),
                         {"kitchen_trv_222222_battery": 100.0, "kitchen_trv_battery": 50.0})

    def test_configured_name_wins(self):
        self.listener()._handle(msg("04:111111", CTL, {"zone_index": "01", "heat_demand": 0.5}, "3150"))
        listener = self.listener(devices={"04:111111": "kitchen_left"})
        listener._handle(msg("04:111111", CTL, {"zone_index": "01", "heat_demand": 0.5}, "3150"))
        self.assertEqual(listener.snapshot(3600, 3600), {"kitchen_left_demand": 50.0})

    def test_other_controllers_state_ignored(self):
        self.listener()._handle(msg("04:111111", CTL, {"zone_index": "01", "heat_demand": 0.5}, "3150"))
        listener = self.listener(controller="01:999999")
        listener._handle(msg("04:111111", "04:111111", {"battery_level": 1.0}, "1060"))
        self.assertEqual(listener.snapshot(3600, 3600), {})

    def test_corrupt_state_ignored(self):
        with open(self.path, "w") as f:
            f.write("{not json")
        listener = self.listener()
        listener._handle(msg("04:111111", CTL, {"zone_index": "01", "heat_demand": 0.5}, "3150"))
        self.assertEqual(listener.snapshot(3600, 3600), {"kitchen_trv_demand": 50.0})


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
