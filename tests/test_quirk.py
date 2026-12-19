"""Regression tests for the quirk's attribute cache.

Run from the repository root, in any environment that has zha and zha-quirks installed:

    python -m unittest discover -s tests -v

Nothing here needs a sensor or Home Assistant. The quirk's own read and write code runs
against zigpy's real attribute cache; only the radio is replaced, by a small model of
what firmware v1.10 does with each write and what it answers.

Why these exist: until December 2026 a write updated the value an entity showed but not
the cached copy of the device's read-only mirror (0xF115 and friends). ZHA re-reads from
cache whenever it starts or reloads, the quirk rebuilt the shown values from that stale
mirror, and every setting changed through Home Assistant snapped back to its old value on
screen. Worse, the two lux thresholds travel as one command, so changing one after a
restart sent the stale other one to the device.
"""
import asyncio
import importlib.util
import pathlib
import unittest
import warnings
from unittest.mock import MagicMock

import zigpy.device
import zigpy.types as t
from zigpy.zcl.foundation import Status, WriteAttributesStatusRecord

QUIRK_PATH = pathlib.Path(__file__).resolve().parent.parent / "zha-quirk" / "emotion_air.py"


def load_quirk(record_warnings=None):
    """Import the quirk file by path (its directory name is not a valid package name)."""
    spec = importlib.util.spec_from_file_location("emotion_air", QUIRK_PATH)
    module = importlib.util.module_from_spec(spec)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        spec.loader.exec_module(module)
    if record_warnings is not None:
        record_warnings.extend(caught)
    return module


quirk = load_quirk()

# Display attributes (what the entities are bound to) and the mirrors they are read from.
RAW, FREQ, TIMEOUT, LUX_INT, CLIMATE_INT = 0x0012, 0xF002, 0x0010, 0xF013, 0xF014
LUX_LOW, LUX_HIGH, PRESENCE, LEVEL, PASSES = 0xFF01, 0xFF02, 0xFF03, 0xFF04, 0xFF05
M_PACKED, M_TIMEOUT, M_LUX_INT, M_CLIMATE_INT, M_LUX_LOW, M_LUX_HIGH = (
    0xF115, 0xF116, 0xF118, 0xF11A, 0xF11C, 0xF11E)


class FakeUnit:
    """Just enough of firmware v1.10 to exercise the quirk.

    Holds the config block, applies each shim-handled write the way the firmware does,
    serves the read-only mirrors, and answers the way the real device answers: it acts on
    a write and then replies UNSUPPORTED_ATTRIBUTE.
    """

    def __init__(self):
        self.freq, self.sens, self.awake = 0, 3, 1
        self.timeout, self.lux_int, self.climate_int = 180, 30, 60
        self.lux_low, self.lux_high = 10, 100
        self.reply = Status.UNSUPPORTED_ATTRIBUTE
        self.reachable = True
        self.received = []          # every (attribute id, value) that reached the device
        self.reads = 0              # over-the-air read requests

    def mirror(self, attr_id):
        return {
            M_PACKED: (self.freq & 7) | ((self.sens & 0xF) << 3) | ((self.awake & 1) << 7),
            M_TIMEOUT: self.timeout,
            M_LUX_INT: self.lux_int,
            M_CLIMATE_INT: self.climate_int,
            M_LUX_LOW: self.lux_low,
            M_LUX_HIGH: self.lux_high,
        }.get(attr_id)

    def receive(self, attr_id, value):
        """Act on a write, then give the device's reply."""
        self.received.append((attr_id, value))
        if self.reply not in (Status.SUCCESS, Status.UNSUPPORTED_ATTRIBUTE):
            return self.reply                       # refused outright: nothing changes
        if attr_id not in quirk.SHIM_HANDLED:
            return Status.UNSUPPORTED_ATTRIBUTE     # the shim ignores it
        if attr_id == RAW:
            self.sens = int(value)
        elif attr_id == FREQ:
            self.freq = int(value)
        elif attr_id == 0xF001:                     # radar restart sets the awake bit
            self.awake = 1
        elif attr_id == 0xF006:                     # radar sleep clears it
            self.awake = 0
        elif attr_id == TIMEOUT:
            self.timeout = int(value)
        elif attr_id == LUX_INT:
            self.lux_int = int(value)
        elif attr_id == CLIMATE_INT:
            self.climate_int = int(value)
        elif attr_id == 0xF015:                     # both lux thresholds in one command
            self.lux_low, self.lux_high = int(value) & 0xFFFF, (int(value) >> 16) & 0xFFFF
        return self.reply


def attach(unit):
    """Build the quirk's cluster and put the fake unit where the radio would be."""
    device = zigpy.device.Device(
        MagicMock(), t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:01"), 0x1234)
    cluster = quirk.EmotionAirOccupancyCluster(device.add_endpoint(1))

    def owner(name):
        return next(base for base in type(cluster).__mro__[1:] if name in base.__dict__)

    real_read = owner("read_attributes").__dict__["read_attributes"]

    def ident(self, attr):
        return self.attributes_by_name[attr].id if isinstance(attr, str) else int(attr)

    async def write_attributes(self, attributes, manufacturer=None, **kwargs):
        if not unit.reachable:
            raise asyncio.TimeoutError("no answer from the device")
        records = [
            WriteAttributesStatusRecord(status=unit.receive(ident(self, a), v),
                                        attrid=ident(self, a))
            for a, v in attributes.items()
        ]
        if all(r.status == Status.SUCCESS for r in records):
            for a, v in attributes.items():         # zigpy caches an accepted write itself
                self._update_attribute(ident(self, a), v)
            return [[WriteAttributesStatusRecord(status=Status.SUCCESS)]]
        return [records]

    async def read_attributes(self, attributes, allow_cache=False, only_cache=False,
                              manufacturer=None, **kwargs):
        ids = [ident(self, a) for a in attributes]
        if only_cache or (allow_cache and all(self.get(i) is not None for i in ids)):
            return await real_read(self, attributes, allow_cache=allow_cache,
                                   only_cache=only_cache, manufacturer=manufacturer, **kwargs)
        if not unit.reachable:
            raise asyncio.TimeoutError("no answer from the device")
        unit.reads += 1
        success, failure = {}, {}
        for attr, attr_id in zip(attributes, ids):
            value = unit.mirror(attr_id)
            if value is None:
                failure[attr] = Status.UNSUPPORTED_ATTRIBUTE
            else:
                success[attr] = value
                self._update_attribute(attr_id, value)
        return success, failure

    patched = {"write_attributes": (owner("write_attributes"), write_attributes),
               "read_attributes": (owner("read_attributes"), read_attributes)}
    originals = {name: cls.__dict__[name] for name, (cls, _) in patched.items()}
    for name, (cls, fake) in patched.items():
        setattr(cls, name, fake)

    def detach():
        for name, (cls, _) in patched.items():
            setattr(cls, name, originals[name])

    return cluster, detach


class QuirkCase(unittest.IsolatedAsyncioTestCase):
    """A unit that Home Assistant has read once, as on any install that has been running."""

    read_first = True

    async def asyncSetUp(self):
        self.unit = FakeUnit()
        self.cluster, detach = attach(self.unit)
        self.addCleanup(detach)
        if self.read_first:
            await self.cluster.read_attributes(
                [RAW, FREQ, TIMEOUT, LUX_INT, CLIMATE_INT, LUX_LOW, LUX_HIGH, PRESENCE, LEVEL])

    async def reload(self):
        """What zha's initialize_cluster_configs does on start-up and on every reload."""
        await self.cluster.read_attributes(
            [RAW, FREQ, TIMEOUT, LUX_INT, CLIMATE_INT, LUX_LOW, LUX_HIGH, PRESENCE, LEVEL],
            allow_cache=True, only_cache=True)

    def shown(self, attr_id):
        return self.cluster.get(attr_id)


class ReloadKeepsWhatWasWritten(QuirkCase):

    async def test_sensitivity_set_from_the_select(self):
        await self.cluster.write_attributes({"sensitivity_level": quirk.SensitivityLevel.Medium})
        await self.reload()
        self.assertEqual(self.unit.sens, 5)
        self.assertEqual(self.shown(RAW), 5)
        self.assertEqual(self.shown(LEVEL), quirk.SensitivityLevel.Medium)

    async def test_plain_settings(self):
        cases = (("pir_o_to_u_delay", TIMEOUT, 240), ("lux_sample_interval", LUX_INT, 90),
                 ("climate_sample_interval", CLIMATE_INT, 300), ("radar_frequency", FREQ, 2))
        for name, attr_id, value in cases:
            with self.subTest(setting=name):
                await self.cluster.write_attributes({name: value})
                await self.reload()
                self.assertEqual(self.shown(attr_id), value)

    async def test_presence_monitoring_switch(self):
        await self.cluster.write_attributes({"presence_monitoring": False})
        await self.reload()
        self.assertIs(self.shown(PRESENCE), False)
        await self.cluster.write_attributes({"presence_monitoring": True})
        await self.reload()
        self.assertIs(self.shown(PRESENCE), True)

    async def test_one_lux_threshold_does_not_revert_the_other_on_the_device(self):
        await self.cluster.write_attributes({"lux_threshold_low": 20})
        await self.reload()
        self.assertEqual(self.shown(LUX_LOW), 20)
        await self.cluster.write_attributes({"lux_threshold_high": 150})
        self.assertEqual((self.unit.lux_low, self.unit.lux_high), (20, 150))
        self.assertEqual((self.shown(LUX_LOW), self.shown(LUX_HIGH)), (20, 150))

    async def test_no_radio_traffic_is_needed_to_survive_a_reload(self):
        reads_before = self.unit.reads
        await self.cluster.write_attributes({"pir_o_to_u_delay": 240})
        await self.reload()
        self.assertEqual(self.unit.reads, reads_before)


class ViewsOfOneSettingAgree(QuirkCase):

    async def test_writing_the_raw_threshold_moves_the_select(self):
        await self.cluster.write_attributes({"pir_u_to_o_threshold": 7})
        self.assertEqual(self.shown(LEVEL), quirk.SensitivityLevel.Low)

    async def test_writing_the_select_moves_the_raw_threshold(self):
        await self.cluster.write_attributes({"sensitivity_level": quirk.SensitivityLevel.Low})
        self.assertEqual(self.shown(RAW), 7)

    async def test_one_real_read_refreshes_every_view_of_that_mirror(self):
        # changed behind Home Assistant's back, for instance from the vendor app
        self.unit.sens, self.unit.freq, self.unit.awake = 7, 2, 0
        await self.cluster.read_attributes([LEVEL])
        self.assertEqual(self.shown(LEVEL), quirk.SensitivityLevel.Low)
        self.assertEqual(self.shown(RAW), 7)
        self.assertEqual(self.shown(FREQ), 2)
        self.assertIs(self.shown(PRESENCE), False)

    async def test_reading_the_mirror_itself_resyncs_the_entities(self):
        self.unit.sens = 5
        for request in (M_PACKED, "cfg_packed"):
            with self.subTest(request=request):
                self.unit.sens = 5 if request == M_PACKED else 7
                await self.cluster.read_attributes([request])
                self.assertEqual(self.shown(RAW), self.unit.sens)

    async def test_restart_radar_button_also_shows_monitoring_as_on(self):
        await self.cluster.write_attributes({"presence_monitoring": False})
        await self.cluster.write_attributes({"radar_restart": 1})
        self.assertEqual(self.unit.awake, 1)
        self.assertIs(self.shown(PRESENCE), True)


class BeforeTheMirrorHasEverBeenRead(QuirkCase):
    """A freshly paired sleepy unit that has not yet answered a read."""

    read_first = False

    async def test_a_write_still_shows_and_survives_a_reload(self):
        await self.cluster.write_attributes({"sensitivity_level": quirk.SensitivityLevel.Medium})
        await self.reload()
        self.assertEqual(self.shown(RAW), 5)
        self.assertEqual(self.shown(LEVEL), quirk.SensitivityLevel.Medium)

    async def test_the_packed_byte_is_not_invented(self):
        # frequency and the awake bit are unknown, so no mirror value may be made up
        await self.cluster.write_attributes({"pir_u_to_o_threshold": 5})
        self.assertIsNone(self.shown(M_PACKED))
        self.assertIsNone(self.shown(FREQ))

    async def test_whole_value_mirrors_are_filled_in(self):
        await self.cluster.write_attributes({"pir_o_to_u_delay": 240})
        self.assertEqual(self.shown(M_TIMEOUT), 240)


class WritesTheDeviceDidNotAccept(QuirkCase):

    async def test_a_refused_write_changes_nothing(self):
        self.unit.reply = Status.FAILURE
        result = await self.cluster.write_attributes(
            {"sensitivity_level": quirk.SensitivityLevel.Medium})
        self.assertEqual(result[0][0].status, Status.FAILURE)
        self.assertEqual(self.shown(RAW), 3)
        self.assertEqual(self.shown(LEVEL), quirk.SensitivityLevel.High)
        self.assertEqual(self.shown(M_PACKED), self.unit.mirror(M_PACKED))

    async def test_an_unreachable_device_changes_nothing(self):
        self.unit.reachable = False
        with self.assertRaises(asyncio.TimeoutError):
            await self.cluster.write_attributes({"presence_monitoring": False})
        self.assertIs(self.shown(PRESENCE), True)

    async def test_unsupported_is_only_forgiven_for_attributes_the_shim_handles(self):
        result = await self.cluster.write_attributes({"pir_u_to_o_delay": 9})
        self.assertEqual(result[0][0].status, Status.UNSUPPORTED_ATTRIBUTE)
        self.assertIsNone(self.shown(0x0011))


class OtherThingsTheFixMustNotBreak(QuirkCase):

    async def test_a_plain_success_reply_keeps_the_mirror_in_step_too(self):
        self.unit.reply = Status.SUCCESS
        await self.cluster.write_attributes({"pir_o_to_u_delay": 240})
        await self.cluster.write_attributes({"sensitivity_level": quirk.SensitivityLevel.Low})
        await self.reload()
        self.assertEqual(self.shown(TIMEOUT), 240)
        self.assertEqual(self.shown(RAW), 7)
        self.assertEqual(self.shown(LEVEL), quirk.SensitivityLevel.Low)

    async def test_the_forgiven_reply_is_reported_as_success(self):
        result = await self.cluster.write_attributes({"pir_o_to_u_delay": 240})
        self.assertEqual([r.status for r in result[0]], [Status.SUCCESS])

    async def test_calibration_passes_stay_local_and_feed_learn_room(self):
        await self.cluster.write_attributes({"calibration_passes": 3})
        self.assertEqual(self.unit.received, [])
        await self.cluster.write_attributes({"start_calibration": 1})
        self.assertEqual(self.unit.received, [(0xF005, 3)])
        self.assertEqual(self.shown(PASSES), 3)


class Imports(unittest.TestCase):

    def test_the_quirk_uses_no_deprecated_import_paths(self):
        caught = []
        load_quirk(record_warnings=caught)
        ours = [str(w.message) for w in caught
                if issubclass(w.category, DeprecationWarning)
                and pathlib.Path(w.filename).name == QUIRK_PATH.name]
        self.assertEqual(ours, [])


if __name__ == "__main__":
    unittest.main()
