"""Regression tests for the quirk's attribute cache.

Run from the repository root, in any environment that has zha and zha-quirks installed:

    python -m unittest discover -s tests -v

Nothing here needs a sensor or Home Assistant. Everything above the radio is real: the
quirk's own read and write code, zigpy's handling of each reply (what it caches and what
it marks as unsupported) and, in RealRestart, zigpy's database and zha's quirk resolver.
Only the sensor is replaced, by a small model of what firmware v1.10 does with each write
and what it answers.

Why these exist. Two faults, both found on live sensors in December 2026.

A write updated the value an entity showed but not the cached copy of the device's
read-only mirror (0xF115 and friends). ZHA re-reads from cache whenever it starts or
reloads, the quirk rebuilt the shown values from that stale mirror, and every setting
changed through Home Assistant snapped back to its old value on screen. Worse, the two lux
thresholds travel as one command, so changing one after a restart sent the stale other one
to the device.

The quirk also let ZHA ask the unit for attributes it has no answer for: Calibration
passes, which exists only in the quirk, and the write-only command attributes. The unit
replied UNSUPPORTED_ATTRIBUTE, zigpy marked the attribute as unsupported and hid its cached
value, so Calibration passes read "unknown" and Learn room quietly used the default pass
count. A fake radio placed above zigpy's reply handling cannot see any of that, which is
why the fake unit here answers below it.
"""

import asyncio
import importlib.util
import pathlib
import tempfile
import unittest
import warnings
from unittest.mock import MagicMock

import zigpy.application
import zigpy.config
import zigpy.device
import zigpy.endpoint
import zigpy.types as t
import zigpy.zdo.types as zdo_t
from zha.quirks import DEVICE_REGISTRY
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Basic, OnOff, Ota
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

IEEE = t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:01")
OCCUPANCY = 0x0406

# Display attributes (what the entities are bound to) and the mirrors they are read from.
RAW, FREQ, TIMEOUT, LUX_INT, CLIMATE_INT = 0x0012, 0xF002, 0x0010, 0xF013, 0xF014
LUX_LOW, LUX_HIGH, PRESENCE, LEVEL, PASSES = 0xFF01, 0xFF02, 0xFF03, 0xFF04, 0xFF05
M_PACKED, M_TIMEOUT, M_LUX_INT, M_CLIMATE_INT, M_LUX_LOW, M_LUX_HIGH = (
    0xF115, 0xF116, 0xF118, 0xF11A, 0xF11C, 0xF11E)

# What ZHA reads from its cache when it starts: the attribute behind every entity.
SHOWN = [RAW, FREQ, TIMEOUT, LUX_INT, CLIMATE_INT, LUX_LOW, LUX_HIGH, PRESENCE, LEVEL]

# Commands the shim acts on. There is nothing behind any of them to read back.
COMMANDS = ("radar_restart", "radar_calibrate", "radar_sleep", "relearn_environment",
            "lux_thresholds", "raw_at_command", "start_calibration")


class FakeUnit:
    """Just enough of firmware v1.10 to exercise the quirk.

    Holds the config block, applies each shim-handled write the way the firmware does,
    serves the read-only mirrors, and answers the way the real device answers: it acts on
    a write and then replies UNSUPPORTED_ATTRIBUTE, and it has no idea what any attribute
    outside its small table is.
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


def wire(cluster_class, unit):
    """Put the fake unit where the radio would be, for every cluster of this class.

    It answers at the lowest level zigpy offers, the raw read and write requests, so
    zigpy's own handling of each reply runs for real. Returns a function that undoes it.
    """

    async def read_attributes_raw(self, attributes, manufacturer=None, **kwargs):
        if not unit.reachable:
            raise asyncio.TimeoutError("no answer from the device")
        unit.reads += 1
        records = []
        for attr_id in (int(a) for a in attributes):
            value = unit.mirror(attr_id)
            if value is None:                       # not in the firmware's attribute table
                records.append(foundation.ReadAttributeRecord(
                    attrid=attr_id, status=Status.UNSUPPORTED_ATTRIBUTE))
                continue
            definition = self.find_attribute(attr_id)
            typed = foundation.TypeValue()
            typed.type = definition.zcl_type
            typed.value = definition.type(value)
            records.append(foundation.ReadAttributeRecord(
                attrid=attr_id, status=Status.SUCCESS, value=typed))
        return [records]

    async def write_attributes_raw(self, attributes, manufacturer_code=None, **kwargs):
        if not unit.reachable:
            raise asyncio.TimeoutError("no answer from the device")
        replies = [
            WriteAttributesStatusRecord(
                status=unit.receive(int(a.attrid), a.value.value), attrid=a.attrid)
            for a in attributes
        ]
        failed = [r for r in replies if r.status != Status.SUCCESS]
        # a Write Attributes Response lists only what failed; all well is one bare SUCCESS
        return [failed or [WriteAttributesStatusRecord(status=Status.SUCCESS)]]

    fakes = {"read_attributes_raw": read_attributes_raw,
             "write_attributes_raw": write_attributes_raw}
    absent = object()
    originals = {name: cluster_class.__dict__.get(name, absent) for name in fakes}
    for name, fake in fakes.items():
        setattr(cluster_class, name, fake)

    def unwire():
        for name, original in originals.items():
            if original is absent:
                delattr(cluster_class, name)
            else:
                setattr(cluster_class, name, original)

    return unwire


class Case(unittest.IsolatedAsyncioTestCase):
    """What every test looks at: the cache ZHA's entities read their state from."""

    def shown(self, attr_id):
        return self.cluster.get(attr_id)

    def marked(self):
        """Names of the attributes zigpy holds as unsupported, hiding whatever is cached."""
        return sorted(definition.name for definition in self.cluster.attributes.values()
                      if self.cluster.is_attribute_unsupported(definition))


class QuirkCase(Case):
    """A unit that Home Assistant has read once, as on any install that has been running."""

    read_first = True

    async def asyncSetUp(self):
        self.unit = FakeUnit()
        device = zigpy.device.Device(MagicMock(), IEEE, 0x1234)
        self.cluster = quirk.EmotionAirOccupancyCluster(device.add_endpoint(1))
        self.addCleanup(wire(type(self.cluster), self.unit))
        if self.read_first:
            await self.cluster.read_attributes(SHOWN)

    async def reload(self):
        """What zha's initialize_cluster_configs does on start-up and on every reload."""
        await self.cluster.read_attributes(SHOWN, allow_cache=True, only_cache=True)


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


class SettingsTheUnitCannotBeAskedFor(QuirkCase):
    """Calibration passes lives only in the quirk, and a command has nothing to read back."""

    async def test_calibration_passes_reads_as_its_default_without_asking_the_unit(self):
        asked = self.unit.reads
        found, failed = await self.cluster.read_attributes(["calibration_passes"])
        self.assertEqual((found, failed), ({"calibration_passes": 9}, {}))
        self.assertEqual(self.unit.reads, asked)
        self.assertEqual(self.shown(PASSES), 9)

    async def test_the_default_shows_as_soon_as_zha_starts(self):
        await self.reload()
        self.assertEqual(self.shown(PASSES), 9)

    async def test_refreshing_the_entity_does_not_lose_the_pass_count(self):
        await self.cluster.write_attributes({"calibration_passes": 5})
        await self.cluster.read_attributes(["calibration_passes"])     # what a refresh does
        self.assertEqual(self.shown(PASSES), 5)
        await self.cluster.write_attributes({"start_calibration": 1})
        self.assertEqual(self.unit.received, [(0xF005, 5)])

    async def test_a_command_is_never_read_from_the_unit(self):
        asked = self.unit.reads
        for name in COMMANDS:
            with self.subTest(command=name):
                found, failed = await self.cluster.read_attributes([name])
                self.assertEqual((found, failed), ({}, {name: Status.WRITE_ONLY}))
                self.assertEqual(self.unit.reads, asked)
        self.assertEqual(self.marked(), [])

    async def test_writes_leave_nothing_of_ours_marked_unsupported(self):
        for write in ({"lux_threshold_low": 20}, {"presence_monitoring": False},
                      {"presence_monitoring": True}, {"pir_o_to_u_delay": 240},
                      {"sensitivity_level": quirk.SensitivityLevel.Medium},
                      {"lux_sample_interval": 31}, {"climate_sample_interval": 61},
                      {"radar_frequency": 2}, {"calibration_passes": 3},
                      {"start_calibration": 1}, {"relearn_environment": 1},
                      {"radar_restart": 1}, {"raw_at_command": "AT+HW"}):
            await self.cluster.write_attributes(write)
        self.assertEqual(self.marked(), [])

    async def test_marks_left_by_an_earlier_version_are_withdrawn_when_zha_starts(self):
        # what ZHA holds for a unit that ran this quirk before the fix
        for name in ("calibration_passes", "start_calibration", "radar_restart",
                     "relearn_environment", "lux_thresholds"):
            self.cluster.add_unsupported_attribute(name)
        await self.reload()
        self.assertEqual(self.marked(), [])
        self.assertEqual(self.shown(PASSES), 9)

    async def test_a_mark_the_unit_earned_is_left_alone(self):
        # a standard attribute this unit really lacks; ZHA uses the mark to hide its entity
        await self.cluster.read_attributes(["pir_u_to_o_delay"])
        await self.reload()
        self.assertEqual(self.marked(), ["pir_u_to_o_delay"])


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


class NoRadio(zigpy.application.ControllerApplication):
    """A zigpy application with nothing behind it. Its database is the real one."""

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    async def start_network(self):
        pass

    async def force_remove(self, dev):
        pass

    async def add_endpoint(self, descriptor):
        pass

    async def send_packet(self, packet):
        pass

    async def permit_ncp(self, time_s=60):
        pass

    async def permit_with_link_key(self, node, link_key, time_s=60):
        pass

    async def write_network_info(self, *, network_info, node_info):
        pass

    async def load_network_info(self, *, load_devices=False):
        pass

    async def reset_network_info(self):
        pass


class RealZigpy(Case):
    """zigpy on a real database, with zha's own quirk resolver and nothing on the radio."""

    def use_database(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.database = str(pathlib.Path(folder.name) / "zigbee.db")
        self.app = self.unwire = None
        self.addAsyncCleanup(self.stop)

    async def start(self):
        """Start zigpy on the database the way zha's gateway does."""
        self.app = await NoRadio.new(
            {zigpy.config.CONF_DATABASE: self.database,
             zigpy.config.CONF_DEVICE: {zigpy.config.CONF_DEVICE_PATH: "/dev/null"}},
            auto_form=False, start_radio=False, device_resolver=DEVICE_REGISTRY.resolve)

    async def stop(self):
        if self.unwire is not None:
            self.unwire()
            self.unwire = None
        if self.app is not None:
            await self.app.shutdown()
            self.app = None

    def pair(self, firmware=quirk.MIN_PATCHED_FW):
        """Put a freshly interviewed eMotion Air on the network."""
        device = self.app.add_device(IEEE, 0x1234)
        device.node_desc = zdo_t.NodeDescriptor(
            logical_type=zdo_t.LogicalType.EndDevice, complex_descriptor_available=0,
            user_descriptor_available=0, reserved=0, aps_flags=0,
            frequency_band=zdo_t.NodeDescriptor.FrequencyBand.Freq2400MHz,
            mac_capability_flags=zdo_t.NodeDescriptor.MACCapabilityFlags.AllocateAddress,
            manufacturer_code=4174, maximum_buffer_size=82, maximum_incoming_transfer_size=82,
            server_mask=0, maximum_outgoing_transfer_size=82,
            descriptor_capability_field=zdo_t.NodeDescriptor.DescriptorCapability.NONE)
        endpoint = device.add_endpoint(1)
        endpoint.status = zigpy.endpoint.Status.ZDO_INIT
        endpoint.profile_id, endpoint.device_type = 260, 0x0107
        basic = endpoint.add_input_cluster(Basic.cluster_id)
        endpoint.add_input_cluster(OCCUPANCY)
        ota = endpoint.add_output_cluster(Ota.cluster_id)
        endpoint.add_output_cluster(OnOff.cluster_id)
        basic.update_attribute(Basic.AttributeDefs.manufacturer.id, quirk.MANUFACTURER)
        basic.update_attribute(Basic.AttributeDefs.model.id, quirk.MODEL)
        ota.update_attribute(Ota.AttributeDefs.current_file_version.id, firmware)
        device.manufacturer, device.model = quirk.MANUFACTURER, quirk.MODEL
        device.status = zigpy.device.Status.ENDPOINTS_INIT
        self.app.device_initialized(device)


class RealRestart(RealZigpy):
    """The same promises, through zigpy's database and zha's own quirk resolver.

    QuirkCase.reload() repeats the cache-only read ZHA makes when it starts. A real restart
    also throws the cache away and rebuilds it from zigbee.db. Each test here starts zigpy on
    a real database, writes through the quirk, shuts zigpy down straight away, starts it
    again from the same file and only then makes that read.
    """

    async def asyncSetUp(self):
        self.unit = FakeUnit()
        self.use_database()
        await self.start()
        self.pair()
        self.find_cluster()
        await self.cluster.read_attributes(SHOWN)       # Home Assistant has read the unit once

    def find_cluster(self):
        """Take the cluster zha's resolver built, and answer its radio traffic."""
        self.cluster = self.app.get_device(IEEE).endpoints[1].in_clusters[OCCUPANCY]
        self.assertEqual(type(self.cluster).__name__, "EmotionAirOccupancyCluster",
                         "zha did not apply the quirk")
        self.unwire = wire(type(self.cluster), self.unit)

    async def restart(self, zha_reads=True):
        """Shut zigpy down and bring it back from its database."""
        before = self.cluster
        await self.stop()
        await self.start()
        self.find_cluster()
        self.assertIsNot(self.cluster, before)
        if zha_reads:
            await self.cluster.read_attributes(SHOWN, allow_cache=True, only_cache=True)

    async def test_every_setting_is_still_shown_after_a_restart(self):
        for write in ({"lux_threshold_low": 20}, {"pir_o_to_u_delay": 240},
                      {"sensitivity_level": quirk.SensitivityLevel.Medium},
                      {"lux_sample_interval": 31}, {"climate_sample_interval": 61},
                      {"radar_frequency": 2}, {"presence_monitoring": False}):
            await self.cluster.write_attributes(write)
        await self.restart()
        self.assertEqual(
            {name: self.shown(attr_id) for name, attr_id in (
                ("lux low", LUX_LOW), ("lux high", LUX_HIGH), ("timeout", TIMEOUT),
                ("raw threshold", RAW), ("sensitivity", LEVEL), ("lux interval", LUX_INT),
                ("climate interval", CLIMATE_INT), ("frequency", FREQ),
                ("presence monitoring", PRESENCE))},
            {"lux low": 20, "lux high": 100, "timeout": 240, "raw threshold": 5,
             "sensitivity": quirk.SensitivityLevel.Medium, "lux interval": 31,
             "climate interval": 61, "frequency": 2, "presence monitoring": False})
        self.assertEqual(
            (self.unit.lux_low, self.unit.lux_high, self.unit.timeout, self.unit.sens,
             self.unit.lux_int, self.unit.climate_int, self.unit.freq, self.unit.awake),
            (20, 100, 240, 5, 31, 61, 2, 0))

    async def test_one_lux_threshold_after_a_restart_keeps_the_other_on_the_device(self):
        await self.cluster.write_attributes({"lux_threshold_low": 20})
        await self.restart()
        await self.cluster.write_attributes({"lux_threshold_high": 150})
        self.assertEqual((self.unit.lux_low, self.unit.lux_high), (20, 150))

    async def test_the_pass_count_survives_a_restart_and_a_refresh(self):
        await self.cluster.write_attributes({"calibration_passes": 5})
        await self.restart()
        self.assertEqual(self.shown(PASSES), 5)
        await self.cluster.read_attributes(["calibration_passes"])     # what a refresh does
        await self.cluster.write_attributes({"start_calibration": 1})
        self.assertEqual(self.unit.received[-1], (0xF005, 5))

    async def test_nothing_of_ours_is_marked_unsupported_after_a_restart(self):
        for write in ({"lux_threshold_low": 20}, {"presence_monitoring": False},
                      {"presence_monitoring": True}, {"pir_o_to_u_delay": 240},
                      {"start_calibration": 1}, {"relearn_environment": 1}):
            await self.cluster.write_attributes(write)
        await self.restart(zha_reads=False)
        self.assertEqual(self.marked(), [])

    async def test_marks_left_by_an_earlier_version_are_gone_from_the_database_too(self):
        for name in ("calibration_passes", "start_calibration", "radar_restart",
                     "relearn_environment", "lux_thresholds"):
            self.cluster.add_unsupported_attribute(name)
        await self.restart(zha_reads=False)
        self.assertEqual(len(self.marked()), 5, "the marks should have come back from the database")
        await self.cluster.read_attributes(SHOWN, allow_cache=True, only_cache=True)
        self.assertEqual(self.marked(), [])
        await self.restart(zha_reads=False)
        self.assertEqual(self.marked(), [])
        self.assertEqual(self.shown(PASSES), 9)


class FirmwareTheQuirkAppliesTo(RealZigpy):
    """Which sensors get these controls, asked of zha's own resolver.

    On any other firmware the controls would appear and do nothing. A write would even look
    successful, because the quirk forgives the UNSUPPORTED_ATTRIBUTE reply it would get.
    """

    async def applies_to(self, firmware):
        self.use_database()
        await self.start()
        self.pair(firmware)
        cluster = self.app.get_device(IEEE).endpoints[1].in_clusters[OCCUPANCY]
        await self.stop()
        return type(cluster).__name__ == "EmotionAirOccupancyCluster"

    async def test_our_own_builds_get_the_controls(self):
        for firmware in (0x101A3001, 0x101C3001, 0x101E3001):       # v1.8, v1.9, v1.10
            with self.subTest(firmware=hex(firmware)):
                self.assertTrue(await self.applies_to(firmware))

    async def test_stock_firmware_does_not(self):
        self.assertFalse(await self.applies_to(0x10193001))         # 1.1.9

    async def test_linknlink_firmware_with_its_own_zigbee_settings_does_not(self):
        for firmware in (0x10243001, 0x10273001, 0x10303001):       # 1.2.4, 1.2.7, 1.3.0
            with self.subTest(firmware=hex(firmware)):
                self.assertFalse(await self.applies_to(firmware))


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
