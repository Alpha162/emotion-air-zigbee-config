"""ZHA quirk for the LinknLink eMotion Air running the custom config-write firmware.

Stock firmware exposes no way to change the radar/sensor settings over Zigbee: they
are BLE-only. The patched firmware adds a shim to the global ZCL callback that turns
writes to the Occupancy cluster (0x0406) into the device's own native config commands,
which apply the setting to the 24GHz radar over its internal UART *and* persist it to
flash. Requires firmware reporting version 0x101A3001 or higher.

WHAT EACH CONTROL DOES
----------------------
Every control below has been driven end to end. Most were watched arriving on the
radar's UART; the sample intervals and lux thresholds, which send no radar command,
were checked by round-tripping them through the vendor app.

  "Detection threshold" (1-10)      -> AT+TRITH=n              [verified]
      ** LOWER = MORE SENSITIVE. ** This is a trigger threshold, so it runs the
      opposite way to the vendor app's "Sensitivity" label. Confirmed against the
      app on 2026-08-29: selecting "Low" sets 7, and the firmware default of 3
      shows as "High".   3 = High, ~5 = Medium, 7 = Low.

  "Presence timeout" (seconds)      -> AT+HOLD=<seconds/2>     [verified]
      How long presence stays "detected" after motion stops. The firmware halves
      it for the radar, so odd values truncate; the step is 2.

  "Light interval"   (seconds)      -> lux sampling period
  "Climate interval" (seconds)      -> temperature/humidity sampling period
      Lower = fresher readings, more battery. The firmware clamps these below
      2 s and 10 s respectively back to defaults, hence the entity minimums.

  "Normal threshold" / "Bright threshold" -> the lux boundaries it reports
      against ("Dim" below normal, "Normal" between, "Bright" above). Both are
      set by ONE device command, so the quirk composes the pair on write.

  "Presence monitoring" (switch)    -> ON: AT+RESET / OFF: AT+SLEEP
      Powers the radar down entirely. There is no single on/off command, so this
      maps to two different opcodes. Off = the device stops detecting presence.

  "Radar frequency"                 -> AT+FREQ=<0..4>   [disabled by default]
      Meaning UNKNOWN. Most plausibly an RF frequency point to stop neighbouring
      24GHz radars interfering, but that is inference. Left disabled.

  "Learn room (room empty)"         -> AT+CALI=<passes>  [disabled by default]
      The real environment-calibration scan (the app's "Start detection"): it
      rewrites the radar's per-range-gate thresholds based on what it can see, so
      run it with the room EMPTY and still. Measured: 19 thresholds changed.
      Needs firmware v1.10 or later, which is where the pass-count argument was
      fixed. A pass takes about 22 s, so a scan runs for roughly passes x 22 s.
  "Calibration passes" (1-20)       -> the argument to the scan above
      Held locally and sent with the next "Learn room", never on its own. Shows 9,
      the value used when none has been set, until you change it.
  "Restore calibration"             -> AT+INITTH  [disabled by default]
      The vendor app's "Restore", confirmed by pressing it in the app and seeing
      an identical UART signature. MEASURED: it changes nothing. The per-gate
      thresholds survive it unaltered, so the vendor's own restore does not appear
      to work. Do NOT rely on it to undo a calibration scan.
  "Restart radar"                   -> AT+RESET            [disabled by default]
      One-shot actions. None is destructive, but the first two characterise
      whatever the radar can see AT THAT MOMENT, so run them with the room empty
      and still. Enable in HA when you want them.

Genuinely destructive commands (factory reset, key regeneration, encryption) are
refused by the firmware itself and cannot be reached through this quirk at all.

RAW AT PASSTHROUGH: firmware v1.10 and later forward attribute 0xF0FF to the radar
verbatim, which reaches the rest of its 58-command vocabulary. It has no entity on
purpose; drive it with zha.set_zigbee_cluster_attribute when you need it.

READING CURRENT VALUES: firmware v1.9+ publishes read-only mirrors of the live
config block (0xF1nn), so the entities show the device's REAL settings rather than
the last value written. Reads use those; writes go via the 0xF0nn command path so
the radar is actually updated and the change persisted to flash.

ZHA does not ask the sensor when it starts or reloads; it reads its own cache. So the
quirk moves its cached copy of each mirror with every write the device accepts, and
derives what the entities show from that copy. Without that, a restart would put each
entity back to the value it had before its last write. A real read of a mirror
refreshes every entity that depends on it.

Some attributes cannot be read from the sensor at all. Calibration passes exists only in
this quirk, and the commands (restart, sleep, calibrate, relearn, the lux pair, raw AT)
take a value and keep nothing to read back. The quirk answers a read of any of those
itself. Passed on, the sensor would reply "unsupported attribute", ZHA would remember
that, and it hides the cached value of an attribute it holds as unsupported: Calibration
passes then reads "unknown" and Learn room falls back to 9 whatever was set.

Install: put this file in the directory referenced by `custom_quirks_path` in your
configuration.yaml, e.g.

    zha:
      custom_quirks_path: /config/zha_quirks/

then restart Home Assistant. It attaches only to devices running the patched
firmware. A stock unit is left alone, since the controls would do nothing there.

UPGRADING FROM AN EARLIER VERSION OF THIS QUIRK: Home Assistant stores each entity's
enabled state in its registry keyed by unique_id, and deleting the ZHA device does NOT
purge those rows, so entities you already had come back with their old enabled state.
The "disabled by default" behaviour therefore only applies to a genuinely new install.
On an existing one, disable the action buttons by hand in the HA UI once.

Entity names are kept SHORT on purpose: Home Assistant truncates them in the device
panel (number entities lose width to their value box, so ~18 characters is the
practical limit). Rename any of them in the HA UI if you prefer something else.
"""

import zigpy.types as t
from zigpy.zcl import ClusterType
from zigpy.zcl.clusters.general import OnOff
from zigpy.zcl.clusters.measurement import OccupancySensing
from zigpy.zcl.foundation import (Status, WriteAttributesStatusRecord,
                                  ZCLAttributeDef)

# zha is always importable where this file can load: zha-quirks depends on it and
# zhaquirks.builder imports it. These are the current homes of all four names; the
# older zigpy.quirks paths still resolve on zha 2.5 but warn that they are going away.
from zha.application import EntityType
from zha.units import UnitOfTime
from zhaquirks.builder import QuirkBuilder
from zhaquirks.clusters import CustomCluster

MANUFACTURER = "LinknLink"
MODEL = "eMotion Air"

# Firmware defaults (FUN_00005c74), matching the native app's Configuration screen:
#   no-motion 3 min, light interval 30 s, temp/humidity 60 s, lux 10 / 100
CALIBRATION_PASSES_DEFAULT = 9   # top of the firmware's single-digit path
LUX_LOW_DEFAULT = 10
LUX_HIGH_DEFAULT = 100

# Display attribute -> (readable source attribute, decoder). Firmware v1.9+ publishes
# read-only mirrors of the config block; 0xF115 packs three settings into one byte.
READ_MAP = {
    0x0012: (0xF115, lambda v: (v >> 3) & 0x0F),   # radar sensitivity
    0xF002: (0xF115, lambda v: v & 0x07),          # radar frequency
    0xFF03: (0xF115, lambda v: bool(v >> 7)),      # presence monitoring (awake bit)
    0xFF04: (0xF115, lambda v: SensitivityLevel(_snap_level((v >> 3) & 0x0F))),
    0x0010: (0xF116, lambda v: v),                 # presence timeout, seconds
    0xF013: (0xF118, lambda v: v),                 # light sample interval
    0xF014: (0xF11A, lambda v: v),                 # temp/humidity sample interval
    0xFF01: (0xF11C, lambda v: v),                 # lux threshold low  (normal)
    0xFF02: (0xF11E, lambda v: v),                 # lux threshold high (bright)
}

# The same map turned round: mirror -> every display attribute decoded from it. One read
# of a mirror, or one write that changes it, has to move all of its views together.
VIEWS = {
    mirror: [(attr, decode) for attr, (source, decode) in READ_MAP.items()
             if source == mirror]
    for mirror in sorted({source for source, _ in READ_MAP.values()})
}


def _field(mask, shift, fixed=None):
    """Updater for one field of the packed config byte mirrored at 0xF115.

    Gives None while that byte has never been read: its other fields are unknown then,
    and an invented byte would be worse than having no mirror at all.
    """
    def update(old, value):
        if old is None:
            return None
        new = int(value) if fixed is None else fixed
        return (int(old) & ~mask & 0xFF) | ((new << shift) & mask)
    return update


# Written attribute -> [(mirror, updater(old mirror value, written value))]: what the
# firmware does to its config block when it accepts each write. The cached mirrors are
# moved the same way, so they follow the device instead of going stale until the next
# real read. ZHA re-reads from cache on every start and reload, so a stale mirror would
# put the entities back to their values from BEFORE the write, and the lux pair, which
# is composed from cache, would send a stale threshold to the device.
WRITE_EFFECTS = {
    0x0012: [(0xF115, _field(0x78, 3))],                # sensitivity, bits 3-6
    0xF002: [(0xF115, _field(0x07, 0))],                # frequency, bits 0-2
    0xF001: [(0xF115, _field(0x80, 7, fixed=1))],       # radar restart sets awake
    0xF006: [(0xF115, _field(0x80, 7, fixed=0))],       # radar sleep clears it
    0x0010: [(0xF116, lambda _old, v: int(v))],         # presence timeout
    0xF013: [(0xF118, lambda _old, v: int(v))],         # light sample interval
    0xF014: [(0xF11A, lambda _old, v: int(v))],         # temp/humidity sample interval
    0xF015: [(0xF11C, lambda _old, v: int(v) & 0xFFFF),             # lux pair, low half
             (0xF11E, lambda _old, v: (int(v) >> 16) & 0xFFFF)],    # and high half
}

# What a write to the packed byte says on its own, for the case where its mirror cannot
# be moved because it has never been read.
DIRECT_VIEWS = {
    0x0012: lambda v: {0x0012: int(v), 0xFF04: SensitivityLevel(_snap_level(int(v)))},
    0xF002: lambda v: {0xF002: int(v)},
    0xF001: lambda v: {0xFF03: True},
    0xF006: lambda v: {0xFF03: False},
}


class SensitivityLevel(t.enum8):
    """The three levels the vendor app offers, with their measured raw values.

    AT+TRITH is a trigger THRESHOLD, so the raw scale runs the opposite way to
    "sensitivity": High is the LOWEST number. Confirmed against the app 2026-08-29
    (app "Low" writes 7; the firmware default of 3 displays as "High").
    """

    High = 3
    Medium = 5
    Low = 7


def _snap_level(raw: int) -> int:
    """Map any raw 1-10 threshold onto the nearest of the three app levels.

    The raw attribute accepts 1-10, so a device may legitimately hold a value the
    app cannot express (ours sat at 6). The select shows the closest band; the
    "Detection threshold" number entity exposes the exact value.
    """
    return min((3, 5, 7), key=lambda level: (abs(level - raw), level))


# Attributes the patched firmware acts on via its shim rather than through the normal
# ZCL attribute machinery. The device performs the write (radar command + flash persist)
# and THEN answers UNSUPPORTED_ATTRIBUTE, because they are not in its registered
# attribute table. See "Known issue" in the README.
SHIM_HANDLED = {0x0010, 0x0012, 0xF001, 0xF002, 0xF005,
                0xF006, 0xF007, 0xF013, 0xF014, 0xF015, 0xF0FF}

# Attributes the unit cannot be asked for, so a read of one must never go on air. The
# unit would answer UNSUPPORTED_ATTRIBUTE and zigpy would mark the attribute as
# unsupported, which hides its cached value from the entity bound to it and from this
# quirk alike.
#
# LOCAL ones exist only in this quirk. They are answered from the cache, which starts
# from the default given here. WRITE_ONLY ones are commands: the shim acts on the value
# written (0xFF06 is turned into 0xF005 before it is sent) and keeps nothing to read.
LOCAL = {0xFF05: CALIBRATION_PASSES_DEFAULT}
WRITE_ONLY = frozenset({0xF001, 0xF005, 0xF006, 0xF007, 0xF015, 0xF0FF, 0xFF06})


class EmotionAirOccupancyCluster(CustomCluster, OccupancySensing):
    """Occupancy cluster carrying the eMotion Air's extra configuration attributes.

    The ids live in the 0xF0nn manufacturer range but are declared as ordinary
    attributes on purpose: the firmware shim matches on the attribute id alone and
    does not expect a manufacturer code in the frame.
    """

    class AttributeDefs(OccupancySensing.AttributeDefs):
        """Standard occupancy attributes plus our configuration ones."""

        radar_frequency = ZCLAttributeDef(
            id=0xF002, type=t.uint8_t, access="rw", mandatory=False
        )
        radar_restart = ZCLAttributeDef(
            id=0xF001, type=t.uint8_t, access="w", mandatory=False
        )
        radar_calibrate = ZCLAttributeDef(
            id=0xF005, type=t.uint8_t, access="w", mandatory=False
        )
        radar_sleep = ZCLAttributeDef(
            id=0xF006, type=t.uint8_t, access="w", mandatory=False
        )
        lux_sample_interval = ZCLAttributeDef(
            id=0xF013, type=t.uint16_t, access="rw", mandatory=False
        )
        climate_sample_interval = ZCLAttributeDef(
            id=0xF014, type=t.uint16_t, access="rw", mandatory=False
        )
        # The device sets BOTH lux thresholds in a single 4-byte command
        # (cmd_15: [low uint16][high uint16] -> config +0x1c / +0x1e).
        lux_thresholds = ZCLAttributeDef(
            id=0xF015, type=t.uint32_t, access="rw", mandatory=False
        )
        # Virtual halves so the GUI can offer them separately. These ids are outside
        # the 0xF0nn range the firmware decodes, so they are never acted on even if
        # one were to reach the device; write_attributes() below intercepts them.
        lux_threshold_low = ZCLAttributeDef(
            id=0xFF01, type=t.uint16_t, access="rw", mandatory=False
        )
        lux_threshold_high = ZCLAttributeDef(
            id=0xFF02, type=t.uint16_t, access="rw", mandatory=False
        )
        # "Environment self-learning" in the native app: cmd_07 -> AT+INITTH, a one-shot
        # re-learn of the radar's baseline thresholds.
        relearn_environment = ZCLAttributeDef(
            id=0xF007, type=t.uint8_t, access="w", mandatory=False
        )
        # "Presence monitoring" in the native app. There is no single on/off command:
        # ON  = cmd_01 (sets awake bit 7 of config +0x15, AT+RESET)
        # OFF = cmd_06 (clears awake bit 7, AT+SLEEP)
        # so this virtual attribute is translated to the right opcode on write.
        presence_monitoring = ZCLAttributeDef(
            id=0xFF03, type=t.Bool, access="rw", mandatory=False
        )
        # Friendly three-level view of the raw threshold. Virtual: writes are
        # translated to pir_u_to_o_threshold below, reads snap to the nearest band.
        sensitivity_level = ZCLAttributeDef(
            id=0xFF04, type=SensitivityLevel, access="rw", mandatory=False
        )
        # How many passes a calibration scan runs (1-20). Virtual: held here and
        # supplied as the argument when a calibration is started.
        calibration_passes = ZCLAttributeDef(
            id=0xFF05, type=t.uint8_t, access="rw", mandatory=False
        )
        # Virtual trigger: the button writes this, and we turn it into a write of
        # radar_calibrate carrying the pass count above.
        start_calibration = ZCLAttributeDef(
            id=0xFF06, type=t.uint8_t, access="w", mandatory=False
        )
        # Raw AT passthrough (firmware v1.10+). Declared so zigpy will send it, but
        # given no entity on purpose: a free-text command channel to the radar is
        # not something to leave lying around in the UI. Drive it deliberately:
        #
        #   action: zha.set_zigbee_cluster_attribute
        #   data:
        #     ieee: <device ieee>
        #     endpoint_id: 1
        #     cluster_id: 0x0406
        #     attribute: 0xF0FF
        #     value: "AT+R8TH=20"
        #
        # The firmware appends CRLF and refuses anything containing "BAUD" (that one
        # would permanently cut the link to the radar). Everything else in the
        # radar's 58-command vocabulary is reachable, notably the per-range-gate
        # thresholds R1TH..R10TH / MR1TH..MR10TH, i.e. per-distance sensitivity.
        raw_at_command = ZCLAttributeDef(
            id=0xF0FF, type=t.CharacterString, access="w", mandatory=False
        )

        # --- read-only views onto the live config block (firmware v1.9+) --------
        # These are registered in the device's attribute table and point straight at
        # SRAM, so they return the REAL current settings. Reads use these; writes
        # still go via the 0xF0nn shim path so the radar is updated and flashed.
        cfg_packed = ZCLAttributeDef(          # freq b0-2, sensitivity b3-6, awake b7
            id=0xF115, type=t.uint8_t, access="r", mandatory=False
        )
        cfg_presence_timeout = ZCLAttributeDef(
            id=0xF116, type=t.uint16_t, access="r", mandatory=False
        )
        cfg_lux_interval = ZCLAttributeDef(
            id=0xF118, type=t.uint16_t, access="r", mandatory=False
        )
        cfg_climate_interval = ZCLAttributeDef(
            id=0xF11A, type=t.uint16_t, access="r", mandatory=False
        )
        cfg_lux_low = ZCLAttributeDef(
            id=0xF11C, type=t.uint16_t, access="r", mandatory=False
        )
        cfg_lux_high = ZCLAttributeDef(
            id=0xF11E, type=t.uint16_t, access="r", mandatory=False
        )

    @staticmethod
    def _local_ok(attr_id):
        """A synthetic SUCCESS for an attribute handled entirely inside the quirk.

        Some attributes (the calibration pass count, for one) never travel to the
        device: they are held here and used as an argument later. Home Assistant
        still expects write_attributes() to return status records it can subscript,
        so returning None makes ZHA raise "'NoneType' object is not subscriptable".
        """
        return [[WriteAttributesStatusRecord(status=Status.SUCCESS, attrid=attr_id)]]

    async def _write(self, attributes, manufacturer=None, **kwargs):
        """Write, then forgive the device's spurious UNSUPPORTED_ATTRIBUTE replies.

        The patched firmware genuinely performs these writes (the value reaches the
        radar and is persisted to flash) but answers UNSUPPORTED_ATTRIBUTE because the
        attribute is not in its registered table. Left alone, zigpy treats that as a
        failure and Home Assistant reverts the entity to its old value, so the setting
        appears not to stick even though it did.

        We only rewrite the status for attributes we know the shim handles, and only
        for that one specific status. Any other failure is passed through untouched,
        and a write the device refused leaves the cache alone. Every write it did act
        on goes through _accepted(), so the entity reflects reality immediately and
        goes on doing so after a reload.
        """
        result = await super().write_attributes(
            attributes, manufacturer=manufacturer, **kwargs)
        wanted = {self._aid(a): v for a, v in attributes.items()}
        refused = set()
        for group in result or []:
            for record in group:
                if (record.status == Status.UNSUPPORTED_ATTRIBUTE
                        and record.attrid in SHIM_HANDLED):
                    record.status = Status.SUCCESS
                elif record.status != Status.SUCCESS:
                    refused.add(record.attrid)
        for attr_id, value in wanted.items():
            if attr_id not in refused:
                self._accepted(attr_id, value)
        return result

    def _accepted(self, attr_id, value):
        """Bring the cache in line with a write the device has acted on.

        The cached mirror moves first and the display attributes are then derived from
        it, exactly as a real read would do. The two therefore cannot disagree, and a
        cache-only read (which is all ZHA does when it starts or reloads) gives back
        what was written rather than what the mirror held before.
        """
        effects = WRITE_EFFECTS.get(attr_id)
        if effects is None:                 # nothing is derived from this attribute
            self._update_attribute(attr_id, value)
            return
        for mirror, update in effects:
            moved = update(self.get(mirror), value)
            if moved is None:               # packed byte never read, see _field()
                for view, shown in DIRECT_VIEWS[attr_id](value).items():
                    self._update_attribute(view, shown)
            else:
                self._update_attribute(mirror, moved)
                self._rederive(mirror, moved)
        # zigpy marked the written attribute as unsupported when it saw the unit's
        # reply, before that reply was forgiven. A setting is cleared of the mark by
        # being re-derived just above; a command (the lux pair, restart, sleep) is not.
        self._unmark(attr_id)

    def _rederive(self, mirror, value):
        """Refresh every display attribute that is decoded from one mirror."""
        for attr_id, decode in VIEWS.get(mirror, ()):
            self._update_attribute(attr_id, decode(value))

    def _unmark(self, attr_id):
        """Withdraw an "unsupported" mark from one of our own attributes.

        Only ever called for attributes the unit does act on, where the mark is wrong.
        Clearing the attribute is how zigpy is told: it drops the mark, from its
        database as well, along with a cached value that nothing uses.
        """
        if self.is_attribute_unsupported(attr_id):
            self._update_attribute(attr_id, None)

    def _settle(self):
        """Make the attributes the unit cannot be asked for tell the truth.

        Runs before every read. ZHA reads from its cache whenever it starts, so this is
        also what repairs a sensor that ran an earlier version of this quirk, which let
        those reads through and left the attributes marked as unsupported.
        """
        for attr_id, default in LOCAL.items():
            if self.get(attr_id) is None:        # never set, or hidden behind a mark
                self._update_attribute(attr_id, default)
        for attr_id in WRITE_ONLY:
            self._unmark(attr_id)

    def _aid(self, attr):
        """Resolve an attribute name or id to a numeric id."""
        if isinstance(attr, str):
            return self.attributes_by_name[attr].id
        return int(attr)

    async def read_attributes(
        self, attributes, allow_cache=False, only_cache=False, manufacturer=None, **kwargs
    ):
        """Serve the display attributes from the device's read-only config views.

        The attributes the entities are bound to (0x0010, 0x0012, 0xF0nn and the
        virtual 0xFFnn) are not readable on the device. The firmware instead publishes
        read-only mirrors of the config block, so translate, read once, and decode.
        A single read of 0xF115 yields sensitivity, frequency and presence monitoring.

        Whatever comes back for a mirror refreshes every display attribute decoded
        from it, not only the ones asked for, so two views of one setting (the
        Sensitivity select and the raw threshold, say) cannot drift apart.

        Attributes the unit cannot be asked for (LOCAL and WRITE_ONLY) are answered
        here and never reach the radio.
        """
        self._settle()

        wanted, passthrough = [], []
        success, failure = {}, {}
        for a in attributes:
            aid = self._aid(a)
            if aid in READ_MAP:
                wanted.append(a)
            elif aid in LOCAL:
                success[a] = self.get(aid)       # _settle() has seen to it there is one
            elif aid in WRITE_ONLY:
                failure[a] = Status.WRITE_ONLY
            else:
                passthrough.append(a)

        if wanted:
            sources = sorted({READ_MAP[self._aid(a)][0] for a in wanted})
            try:
                s, f = await super().read_attributes(
                    sources, allow_cache=allow_cache, only_cache=only_cache,
                    manufacturer=manufacturer, **kwargs
                )
            except Exception:            # pre-v1.9 firmware has no such attributes
                s, f = {}, {src: 0x86 for src in sources}
            for src, value in s.items():
                self._rederive(src, value)
            for a in wanted:
                aid = self._aid(a)
                src, decode = READ_MAP[aid]
                if src in s:
                    success[aid] = decode(s[src])
                else:
                    failure[aid] = f.get(src, 0x86)

        if passthrough:
            s, f = await super().read_attributes(
                passthrough, allow_cache=allow_cache, only_cache=only_cache,
                manufacturer=manufacturer, **kwargs
            )
            for attr, value in s.items():    # a mirror read directly moves its views too
                self._rederive(self._aid(attr), value)
            success.update(s)
            failure.update(f)

        return success, failure

    async def write_attributes(self, attributes, manufacturer=None, **kwargs):
        """Compose the two virtual lux thresholds into the single device command."""
        attrs = dict(attributes)

        def take(name, attr_id):
            v = attrs.pop(name, None)
            v2 = attrs.pop(attr_id, None)
            return v if v is not None else v2

        low = take("lux_threshold_low", 0xFF01)
        high = take("lux_threshold_high", 0xFF02)
        presence = take("presence_monitoring", 0xFF03)
        passes_set = take("calibration_passes", 0xFF05)
        level = take("sensitivity_level", 0xFF04)
        start_cal = take("start_calibration", 0xFF06)

        result = None

        if passes_set is not None:
            # purely local: held for the next calibration, never transmitted
            self._update_attribute(0xFF05, int(passes_set))
            result = self._local_ok(0xFF05)

        if start_cal is not None:
            # cmd_05 takes the pass count as its argument; use whatever the
            # "Calibration passes" number is set to, defaulting to 9 (the top of
            # the single-digit range the firmware formats inline).
            passes = int(self._attr_cache.get(0xFF05, CALIBRATION_PASSES_DEFAULT))
            if passes < 1 or passes > 20:
                passes = CALIBRATION_PASSES_DEFAULT
            result = await self._write(
                {"radar_calibrate": passes}, manufacturer=manufacturer, **kwargs)

        # None of the branches below sets a display attribute by hand. _write() does it
        # through _accepted(), and only for a write the device actually acted on.
        if level is not None:
            # the select is just a friendly face on the raw threshold
            result = await self._write(
                {OccupancySensing.AttributeDefs.pir_u_to_o_threshold.name: int(level)},
                manufacturer=manufacturer, **kwargs)

        if presence is not None:
            # ON -> radar restart (sets awake bit); OFF -> radar sleep (clears it)
            opcode_attr = "radar_restart" if presence else "radar_sleep"
            result = await self._write(
                {opcode_attr: 1}, manufacturer=manufacturer, **kwargs
            )
        if low is not None or high is not None:
            # One device command carries both thresholds, so the half the user did not
            # touch is filled in from the cache. That is only safe because _accepted()
            # keeps the cache in step with the device across reloads.
            if low is None:
                low = self._attr_cache.get(0xFF01, LUX_LOW_DEFAULT)
            if high is None:
                high = self._attr_cache.get(0xFF02, LUX_HIGH_DEFAULT)
            combined = (int(low) & 0xFFFF) | ((int(high) & 0xFFFF) << 16)
            result = await self._write(
                {"lux_thresholds": combined}, manufacturer=manufacturer, **kwargs
            )

        if attrs:
            result = await self._write(
                attrs, manufacturer=manufacturer, **kwargs
            )
        # never return None, since ZHA subscripts this to read a status
        return result if result is not None else self._local_ok(0x0000)


# Only apply to units running the patched firmware. A stock device would show all of
# these controls and silently ignore every write, which is worse than not offering them.
# Stock 1.1.9 reports 0x10193001; our builds report 0x101A3001 and up.
#
# The maximum is there for the same reason. From 1.2.4 (0x10243001) LinknLink's own
# firmware takes its settings over Zigbee on a cluster of its own, 0xFC00, and does not
# know the attributes written here. It needs LinknLink's quirk, not this one. The limit
# is where their 1.2.0 would be, and is itself excluded.
MIN_PATCHED_FW = 0x101A3001
MAX_PATCHED_FW = 0x10203001

(
    QuirkBuilder(MANUFACTURER, MODEL)
    .firmware_version_filter(
        min_version=MIN_PATCHED_FW, max_version=MAX_PATCHED_FW, allow_missing=False
    )
    .replaces(EmotionAirOccupancyCluster)
    # ZHA auto-creates its own number for pir_o_to_u_delay ("Occupied to unoccupied
    # delay"), duplicating our "Presence timeout". Suppress just that one. This is
    # scoped by unique_id suffix, which is why our own entity above is given an
    # explicit unique_id_suffix: without it both would end in "pir_o_to_u_delay" and
    # this filter would remove ours too. The occupancy binary_sensor on the same
    # cluster has a different suffix and is unaffected.
    .prevent_default_entity_creation(
        cluster_id=EmotionAirOccupancyCluster.cluster_id,
        unique_id_suffix="pir_o_to_u_delay",
    )
    # The button sends a ZCL On/Off Toggle, and 0x0006 is an OUTPUT (client) cluster here,
    # so the device is a controller rather than something being controlled. ZHA matches its
    # generic `Opening` binary sensor on exactly that, so the button press surfaces as an
    # entity called "Opening" that has nothing to do with a door, a window, or the case.
    #
    # Rename it in place rather than suppressing it and publishing a replacement. Keeping
    # ZHA's own entity keeps its unique_id, so upgrading does not strand the old row in the
    # registry as an unavailable orphan. (Suppress-and-replace was tried first: the
    # suppression worked, the replacement never appeared, and the result was no entity at
    # all.) The device class stays `opening`, so the state still reads Open/Closed; there
    # is no binary-sensor device class that fits a button, and a wrong name is worse than
    # odd-looking states.
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=OnOff.cluster_id,
        cluster_type=ClusterType.Client,
        new_translation_key="emotion_air_button",
        new_fallback_name="Button",
        new_entity_category=EntityType.DIAGNOSTIC,
    )
    # ---- detection settings ---------------------------------------------------
    # AT+TRITH is a trigger THRESHOLD, so it runs OPPOSITE to the vendor app's
    # "Sensitivity" label. CONFIRMED against the app 2026-08-29: setting "Low" in the
    # app yields 7, and a unit at the firmware default of 3 shows as "High".
    #   3 = High, ~5 = Medium, 7 = Low   (3 and 7 measured; 5 interpolated)
    # LOWER value = MORE sensitive. Named as a threshold so the direction is not a
    # surprise; calling it "sensitivity" would invert the user's expectation.
    .enum(
        EmotionAirOccupancyCluster.AttributeDefs.sensitivity_level.name,
        SensitivityLevel,
        EmotionAirOccupancyCluster.cluster_id,
        translation_key="emotion_air_sensitivity_level",
        fallback_name="Sensitivity",
    )
    # The raw 1-10 threshold behind the select. Disabled by default: the three levels
    # cover what the vendor app offers, and this one runs "backwards" (lower = more
    # sensitive), which is a good way to confuse yourself. Enable it for fine control.
    .number(
        OccupancySensing.AttributeDefs.pir_u_to_o_threshold.name,   # 0x0012
        EmotionAirOccupancyCluster.cluster_id,
        min_value=1,
        max_value=10,
        step=1,
        initially_disabled=True,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="emotion_air_radar_sensitivity",
        fallback_name="Detection threshold (raw)",
    )
    .number(
        OccupancySensing.AttributeDefs.pir_o_to_u_delay.name,       # 0x0010
        EmotionAirOccupancyCluster.cluster_id,
        min_value=2,
        max_value=3600,
        step=2,          # the firmware halves this for the radar, so odd values truncate
        unit=UnitOfTime.SECONDS,
        # MUST differ from the attribute name. ZHA's own auto-created entity for this
        # attribute is <ieee>-1-1030-pir_o_to_u_delay and ours would default to
        # <ieee>-1-pir_o_to_u_delay. The suppression filter below matches on the
        # suffix, so identical suffixes mean it removes BOTH and the control vanishes.
        unique_id_suffix="presence_timeout",
        translation_key="emotion_air_presence_timeout",
        fallback_name="Presence timeout",
    )
    # ---- environment sampling, frequency and radar power ----------------------
    # Disabled by default: we know this sends AT+FREQ=<0..4> to the radar, but not
    # what the values mean. Most likely an RF frequency point, used to stop nearby
    # 24GHz radars interfering with each other, but that is INFERENCE, not
    # confirmed, so it is not something to nudge by accident. Enable it in HA if
    # you want to experiment.
    .number(
        EmotionAirOccupancyCluster.AttributeDefs.radar_frequency.name,
        EmotionAirOccupancyCluster.cluster_id,
        min_value=0,
        max_value=4,
        step=1,
        initially_disabled=True,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="emotion_air_radar_frequency",
        fallback_name="Radar frequency",
    )
    .number(
        EmotionAirOccupancyCluster.AttributeDefs.lux_sample_interval.name,
        EmotionAirOccupancyCluster.cluster_id,
        min_value=2,             # firmware clamps below 2
        max_value=3600,
        step=1,
        unit=UnitOfTime.SECONDS,
        translation_key="emotion_air_lux_sample_interval",
        fallback_name="Light interval",
    )
    .number(
        EmotionAirOccupancyCluster.AttributeDefs.climate_sample_interval.name,
        EmotionAirOccupancyCluster.cluster_id,
        min_value=10,            # firmware clamps below 10
        max_value=3600,
        step=1,
        unit=UnitOfTime.SECONDS,
        translation_key="emotion_air_climate_sample_interval",
        fallback_name="Climate interval",
    )
    .number(
        EmotionAirOccupancyCluster.AttributeDefs.lux_threshold_low.name,
        EmotionAirOccupancyCluster.cluster_id,
        min_value=0,
        max_value=60000,   # vendor app allows 0..(bright-1); we cannot cap dynamically
        step=1,
        unit="lx",
        translation_key="emotion_air_lux_threshold_low",
        fallback_name="Light normal",
    )
    .number(
        EmotionAirOccupancyCluster.AttributeDefs.lux_threshold_high.name,
        EmotionAirOccupancyCluster.cluster_id,
        min_value=11,
        max_value=60000,   # matches the vendor app's range
        step=1,
        unit="lx",
        translation_key="emotion_air_lux_threshold_high",
        fallback_name="Light bright",
    )
    .switch(
        EmotionAirOccupancyCluster.AttributeDefs.presence_monitoring.name,
        EmotionAirOccupancyCluster.cluster_id,
        translation_key="emotion_air_presence_monitoring",
        fallback_name="Presence monitoring",
    )
    # ---- one-shot actions -----------------------------------------------------
    # All three are DISABLED BY DEFAULT. None is destructive and none can brick
    # anything, but they change how the radar sees the room and a stray click is
    # annoying to undo: the results depend on what the room looked like at the
    # moment you pressed. Enable the one you want in HA, use it, and disable it
    # again if you like. (Genuinely destructive commands such as factory reset,
    # key regeneration and encryption are refused by the firmware and are unreachable
    # from here at all.)
    .write_attr_button(
        EmotionAirOccupancyCluster.AttributeDefs.relearn_environment.name,
        1,
        EmotionAirOccupancyCluster.cluster_id,
        initially_disabled=True,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="emotion_air_relearn_environment",
        # AT+INITTH = the vendor app's "Restore". Identified by pressing Restore in
        # the app and observing an identical signature on the radar UART
        # (STOP / AT+OK / restart) with identical results.
        # MEASURED 2026-08-29: it changes NOTHING. The per-gate thresholds survive it
        # unaltered across restarts, so the vendor's own "clears the environment
        # calibration and restores defaults" does not appear to work on this radar
        # firmware. Exposed for completeness; do not rely on it to undo a scan.
        fallback_name="Restore calibration",
    )
    .number(
        EmotionAirOccupancyCluster.AttributeDefs.calibration_passes.name,
        EmotionAirOccupancyCluster.cluster_id,
        min_value=1,
        max_value=20,
        step=1,
        initially_disabled=True,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="emotion_air_calibration_passes",
        # How many passes "Learn room" runs. Never sent on its own: it becomes the
        # argument to AT+CALI. 1-9 use the firmware's inline single-digit formatter;
        # 10-20 take a separate path we have not exercised.
        fallback_name="Calibration passes",
    )
    .write_attr_button(
        EmotionAirOccupancyCluster.AttributeDefs.start_calibration.name,
        1,
        EmotionAirOccupancyCluster.cluster_id,
        initially_disabled=True,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="emotion_air_calibrate_radar",
        # Needs firmware v1.10 or later. cmd_05 takes a 1-byte argument (calibration
        # passes, 1-20); earlier builds sent none, so the handler's arg_len guard
        # failed and the button did nothing. Verified on v1.10: 3 passes emits
        # AT+CALI=3. AT+CALI is the vendor app's "Start detection": it rewrote 19
        # per-gate thresholds from the factory ramp to an environment-shaped
        # profile. Characterises whatever it can see AT THAT MOMENT, so the room
        # must be empty and still. A pass takes about 22 s.
        fallback_name="Learn room (room empty)",
    )
    .write_attr_button(
        EmotionAirOccupancyCluster.AttributeDefs.radar_restart.name,
        1,
        EmotionAirOccupancyCluster.cluster_id,
        initially_disabled=True,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="emotion_air_restart_radar",
        # AT+RESET is harmless; the radar re-initialises in a second or so. It also
        # sets the awake bit, so it doubles as "turn presence monitoring back on".
        fallback_name="Restart radar",
    )
    .add_to_registry()
)
