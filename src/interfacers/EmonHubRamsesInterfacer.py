"""

  This code is released under the GNU Affero General Public License.

  OpenEnergyMonitor project:
  http://openenergymonitor.org

  Decoding by ramses_rf (https://github.com/ramses-rf/ramses_rf, MIT License).

"""

import asyncio
import json
import os
import threading
import time

import Cargo
from emonhub_interfacer import EmonHubInterfacer

"""
[[Evohome]]
    Type = EmonHubRamsesInterfacer
    [[[init_settings]]]
        port = /dev/serial/by-id/usb-Texas_Instruments_TUSB3410_Boot_Device_TUSB3410-if00-port0
        state_file = /var/lib/emonhub/evohome.json
    [[[runtimesettings]]]
        pubchannels = ToEmonCMS,
        controller = 01:123456
        nodename = evohome
        read_interval = 60
        [[[[zones]]]]
            00 = sitting_room
            01 = kitchen
        [[[[devices]]]]
            04:123456 = hall_trv
"""

"""class EmonHubRamsesInterfacer

Listens to a Honeywell evohome (RAMSES-II) system through an HGI80 or an
evofw3-based USB radio, using the ramses_rf library (Python 3.13 or later).
The interfacer never transmits.

Only the configured controller and the devices that send to it are heard,
so a neighbour's system is ignored. Inputs, all on one node:
  <zone>_temp, <zone>_setpoint   from the controller, for each zone
  system_demand                  the controller's overall heat demand, %
  <device>_temp, _setpoint, _demand (valve %), _window (0/1),
  <device>_battery (%), _battery_low (0/1)   from each TRV or sensor

Zones are named zoneNN unless named in the zones subsection; the zone order
matches the order of zones in the evohome app. A TRV, thermostat or sensor is
named after the zone it reports for, e.g. kitchen_trv, and is not published
until that zone is known. A second device of the same kind in one zone is
named kitchen_trv_123456. Other devices are named 13_123456. Names in the
devices subsection take precedence.

Without a state_file, automatic names are relearned after each restart, so
which of two TRVs in a zone gets the plain name depends on which is heard
first. With one, each device's zone and name are saved when first learned and
kept from then on, and a device is published as soon as it is heard after a
restart. Delete a device's entry (with emonhub stopped) to relearn it.

Battery-powered devices report only every few minutes, so the latest value
of each input is published every read_interval, until it is older than
max_age (battery values: slow_max_age), when it is dropped.
"""

# ramses_rf payload field -> (input suffix, scale)
FIELDS = {
    "temperature": ("temp", 1),
    "setpoint": ("setpoint", 1),
    "heat_demand": ("demand", 100),
    "relay_demand": ("relay", 100),
    "window_open": ("window", 1),
    "battery_low": ("battery_low", 1),
    "battery_level": ("battery", 100),
}
DOMAINS = {"FC": "system", "F9": "heating", "FA": "dhw", "HW": "dhw"}
# Codes whose zone_index, sent by a zone device, is the zone it is bound to
ZONE_CODES = ("2309", "3150", "12B0")
# Device types that belong to a zone, and their input names
ZONE_DEVICE_TYPES = {"00": "trv", "04": "trv", "12": "thermostat", "22": "thermostat", "34": "sensor"}
SLOW_SUFFIXES = ("_battery", "_battery_low")


def zone_key(idx):
    return str(idx).strip().upper().zfill(2)


class RamsesListener:
    """Runs a ramses_rf gateway in its own thread and keeps the latest value of
    each input."""

    RETRY_MIN = 10
    RETRY_MAX = 300

    def __init__(self, port, log, state_file=None):
        self.port = port
        self._log = log
        self._state_file = state_file
        self._state_controller = None
        self._saved = {}  # device id -> {"zone": "04", "name": "sage_trv"}
        self._load_state()
        self._lock = threading.Lock()
        self._values = {}
        self.controller = None
        self.zones = {}
        self.devices = {}
        self._learned = set()
        self._device_zones = {}
        self._auto_names = {}
        self._loop = None
        self._stop = None
        self._thread = None

    def configure(self, controller, zones, devices):
        with self._lock:
            if controller != self.controller:
                self._learned = set()
                self._device_zones = {}
                if self._saved and controller != self._state_controller:
                    self._log.warning("Ramses: %s is for controller %s, not %s; not using it",
                                      self._state_file, self._state_controller, controller)
                    self._saved = {}
                self._state_controller = controller
            if (controller, zones, devices) != (self.controller, self.zones, self.devices):
                self._values = {}
                self._auto_names = {dev: d["name"] for dev, d in self._saved.items()}
                for dev, d in self._saved.items():
                    self._device_zones.setdefault(dev, d["zone"])
                    self._learned.add(dev)
            self.controller = controller
            self.zones = zones
            self.devices = devices

    def _load_state(self):
        if not self._state_file:
            return
        try:
            with open(self._state_file) as f:
                state = json.load(f)
            self._state_controller = state["controller"]
            self._saved = {str(dev): {"zone": zone_key(d["zone"]), "name": str(d["name"])}
                           for dev, d in state["devices"].items()}
            self._log.info("Ramses: %d devices from %s", len(self._saved), self._state_file)
        except FileNotFoundError:
            pass
        except Exception as e:
            self._log.warning("Ramses: ignoring %s: %s", self._state_file, e)

    def _save_state(self):
        if not self._state_file:
            return
        state = {"controller": self.controller, "devices": self._saved}
        tmp = self._state_file + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(state, f, indent=2, sort_keys=True)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self._state_file)
        except OSError as e:
            self._log.warning("Ramses: could not save %s: %s", self._state_file, e)

    def start(self):
        self._thread = threading.Thread(target=self._run, name="Ramses", daemon=True)
        self._thread.start()

    def stop(self):
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)

    def snapshot(self, max_age, slow_max_age):
        now, out = time.time(), {}
        with self._lock:
            for key, (ts, value) in list(self._values.items()):
                limit = slow_max_age if key.endswith(SLOW_SUFFIXES) else max_age
                if now - ts > limit:
                    del self._values[key]
                else:
                    out[key] = value
        return out

    def _run(self):
        self._loop = asyncio.new_event_loop()
        try:
            self._loop.run_until_complete(self._main())
        finally:
            self._loop.close()

    async def _main(self):
        self._stop = asyncio.Event()
        retry = self.RETRY_MIN
        while not self._stop.is_set():
            try:
                await self._listen()
                retry = self.RETRY_MIN
            except Exception as e:
                self._log.warning("Ramses %s: %s, retrying in %ds", self.port, e, retry)
            try:
                await asyncio.wait_for(self._stop.wait(), retry)
            except asyncio.TimeoutError:
                retry = min(retry * 2, self.RETRY_MAX)

    async def _listen(self):
        from ramses_rf import Gateway
        from ramses_rf.config import GatewayConfig
        from ramses_rf.messages import Message
        from ramses_tx.config import EngineConfig

        async def handle(dto):
            try:
                self._handle(Message(dto))
            except Exception as e:
                self._log.debug("Ramses: skipped message: %s", e)

        engine = EngineConfig(port_name=self.port, disable_sending=True)
        gwy = Gateway(None, config=GatewayConfig(engine=engine, database_path=None))
        gwy.add_msg_handler(handle)
        await gwy.start()
        self._log.info("Ramses: listening on %s", self.port)
        try:
            await self._stop.wait()
        finally:
            await gwy.stop()

    def _zone_name(self, idx):
        return self.zones.get(idx, "zone" + idx.lower())

    def _device_name(self, src):
        """The input prefix for a device, or None until its zone is known."""
        if src in self.devices:
            return self.devices[src]
        kind = ZONE_DEVICE_TYPES.get(src[:2])
        if kind is None:
            return src.replace(":", "_")
        if src in self._auto_names:
            return self._auto_names[src]
        zone = self._device_zones.get(src)
        if zone is None:
            return None
        name = self._zone_name(zone) + "_" + kind
        taken = set(self._auto_names.values()) | set(self.devices.values())
        taken |= {d["name"] for d in self._saved.values()}
        if name in taken:
            self._log.warning("Ramses: a second %s in zone %s, %s; name them under devices",
                              kind, self._zone_name(zone), src)
            name += "_" + src[3:]
        self._log.info("Ramses: device %s is %s", src, name)
        self._auto_names[src] = name
        self._saved[src] = {"zone": zone, "name": name}
        self._save_state()
        return name

    def _prefix(self, src, item):
        if src == self.controller:
            if item.get("zone_index") is not None:
                return self._zone_name(zone_key(item["zone_index"]))
            if item.get("domain_index") is not None:
                d = str(item["domain_index"]).upper()
                return DOMAINS.get(d, "domain" + d.lower())
            return "controller"
        return self._device_name(src)

    def _handle(self, msg):
        src, dst = str(msg.src.id), str(msg.dst.id)
        items = msg.payload if isinstance(msg.payload, list) else [msg.payload]
        now = time.time()
        with self._lock:
            if self.controller is None:
                return
            if dst == self.controller and src not in self._learned and src != self.controller:
                self._log.info("Ramses: heard device %s", src)
                self._learned.add(src)
            if src != self.controller and src not in self._learned and src not in self.devices:
                return
            if src != self.controller and str(msg.code) in ZONE_CODES and src not in self._device_zones:
                for item in items:
                    if isinstance(item, dict) and item.get("zone_index") is not None:
                        self._device_zones[src] = zone_key(item["zone_index"])
                        break
            for item in items:
                if not isinstance(item, dict):
                    continue
                prefix = self._prefix(src, item)
                if prefix is None:
                    continue
                for field, (suffix, scale) in FIELDS.items():
                    if field not in item:
                        continue
                    key, value = prefix + "_" + suffix, item[field]
                    if value is None:
                        self._values.pop(key, None)
                    else:
                        self._values[key] = (now, round(float(value) * scale, 2))


class EmonHubRamsesInterfacer(EmonHubInterfacer):
    # Descriptions of settings, shown in the emoncms config editor.
    # Plain strings only, read without importing this module.
    settings_info = {
        "init": {
            "port": "Serial port of the HGI80 or evofw3 radio. Prefer a /dev/serial/by-id/ path.",
            "state_file": "Optional JSON file that keeps learned device names across restarts, e.g. /var/lib/emonhub/evohome.json."
        },
        "runtime": {
            "controller": "Device ID of the evohome controller, e.g. 01:123456. Required.",
            "nodename": "Emoncms node for all inputs. Default evohome.",
            "read_interval": "Seconds between published readings, aligned to the clock. Minimum 10, default 60.",
            "max_age": "Seconds after which an input that has not been heard again is dropped. Default 10800.",
            "slow_max_age": "As max_age, for battery inputs. Default 108000.",
            "zones": "Subsection mapping zone index (00, 01, ...) to an input prefix.",
            "devices": "Subsection mapping device ID (04:123456) to an input prefix. TRVs and sensors are otherwise named after their zone."
        }
    }

    def __init__(self, name, port=None, state_file=None):
        super().__init__(name)
        self._ramses_settings = {
            'controller': None,
            'nodename': 'evohome',
            'read_interval': 60.0,
            'max_age': 10800.0,
            'slow_max_age': 108000.0,
            'zones': {},
            'devices': {},
        }
        self._settings.update(self._ramses_settings)
        self._next_read = 0
        self._listener = None
        try:
            import ramses_rf  # noqa: F401
        except ImportError:
            self._log.error("Ramses %s: ramses_rf is not installed (needs Python 3.13 or later)", name)
            return
        if not port:
            self._log.error("Ramses %s: no port set", name)
            return
        self._listener = RamsesListener(str(port), self._log, str(state_file) if state_file else None)

    def run(self):
        try:
            super().run()
        finally:
            if self._listener is not None:
                self._listener.stop()

    def read(self):
        if self._listener is None:
            return False
        now = time.time()
        if now < self._next_read:
            return False
        interval = self._settings['read_interval']
        self._next_read = (now // interval + 1) * interval
        values = self._listener.snapshot(self._settings['max_age'], self._settings['slow_max_age'])
        if not values:
            return False
        names = sorted(values)
        c = Cargo.new_cargo(timestamp=now)
        c.nodeid = self._settings['nodename']
        c.names = names
        c.realdata = [values[n] for n in names]
        return c

    def set(self, **kwargs):
        for key, default in self._ramses_settings.items():
            setting = kwargs.get(key, default)
            if key in ('read_interval', 'max_age', 'slow_max_age'):
                setting = float(setting)
                if key == 'read_interval' and setting < 10:
                    self._log.warning("Ramses %s: read_interval must be at least 10, using 10", self.name)
                    setting = 10.0
            elif key == 'zones':
                setting = {zone_key(k): str(v) for k, v in dict(setting).items()}
            elif key == 'devices':
                setting = {str(k).strip(): str(v) for k, v in dict(setting).items()}
            elif setting is not None:
                setting = str(setting).strip()
            if self._settings.get(key) != setting:
                self._log.info("Setting %s %s: %s", self.name, key, setting)
                self._settings[key] = setting

        if self._listener is not None:
            if not self._settings['controller']:
                self._log.error("Ramses %s: no controller set", self.name)
            self._listener.configure(self._settings['controller'] or None,
                                     self._settings['zones'], self._settings['devices'])
            if self._listener._thread is None and self._settings['controller']:
                self._listener.start()

        super().set(**kwargs)
