"""Keyboard light features on the fake sysfs tree: light again while the screen is off, a level of its own
on battery, keyboard light states (boot/awake/sleep/shutdown), gradient and zone test.
python3 -m unittest discover -s tests"""

import contextlib
import json
import os
import shutil
import unittest
from unittest.mock import patch

try:
    from . import test_boreas as tb
except ImportError:
    import test_boreas as tb

from boreas import aura, client, config, daemon, hw, i18n, keylayout  # noqa: E402

R = tb.R
put, get = tb.put, tb.get
DRM = R + "/sys/class/drm"
ADP = R + "/sys/class/power_supply/ADP0/online"
LED = R + hw.KBD_LED + "/brightness"
HW_CHANGED = R + hw.KBD_LED + "/brightness_hw_changed"
DEVICE = R + "/dev/hidraw1"


def screen(dpms="On", status="connected", name="card1-eDP-1"):
    if status is not None:
        put(f"{DRM}/{name}/status", status)
    if dpms is not None:
        put(f"{DRM}/{name}/dpms", dpms)


def reports():
    """The 64-byte reports sent to the fake keyboard since the last call."""
    with open(DEVICE, "rb") as f:
        data = f.read()
    open(DEVICE, "wb").close()
    return [data[i:i + 64] for i in range(0, len(data), 64)]


def make():
    d = daemon.Daemon(config.Config())
    d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
    d.cfg["kbd_brightness"] = 2
    return d


# ---- screen off: keep the keyboard lit (item 9) -------------------------------

class TestScreenAwake(tb.Base):
    def test_screen_awake_reads_connected_connectors(self):
        self.assertIsNone(hw.screen_awake())                      # no DRM connectors at all
        screen("On")
        self.assertIs(hw.screen_awake(), True)
        screen("Off")
        self.assertIs(hw.screen_awake(), False)
        screen("On", "disconnected", "card1-DP-1")                 # a disconnected output says On: ignored
        self.assertIs(hw.screen_awake(), False)
        screen("On", "connected", "card0-HDMI-A-1")                # any connected screen that is lit
        self.assertIs(hw.screen_awake(), True)

    def test_connected_screen_without_dpms_file_is_unknown(self):
        screen(dpms=None)
        self.assertIsNone(hw.screen_awake())
        screen(dpms=None, status=None, name="card1-DP-2")           # neither file
        self.assertIsNone(hw.screen_awake())


class TestKeepLit(tb.Base):
    def setUp(self):
        super().setUp()
        screen("On")
        self.d = make()
        self.d.cfg["kbd_keep_lit"] = True

    def tick(self, dpms=None, level=None):
        if dpms is not None:
            screen(dpms)
        if level is not None:
            put(LED, level)
        self.d.tick()
        return int(get(LED))

    def test_light_put_out_while_the_screen_is_off_comes_back(self):
        self.assertEqual(self.tick("On", 2), 2)
        self.assertEqual(self.tick("Off", 0), 2)                   # PowerDevil put it out: lit again
        self.assertEqual(self.tick(level=0), 2)                    # and again while the screen stays off

    def test_off_by_default(self):
        self.d.cfg["kbd_keep_lit"] = config.DEFAULT["kbd_keep_lit"]
        self.assertFalse(self.d.cfg["kbd_keep_lit"])
        self.tick("On", 2)
        self.assertEqual(self.tick("Off", 0), 0)

    def test_light_put_out_before_the_screen_goes_off_comes_back(self):
        # KDE dims and puts the keyboard out while the screen still says On (no key press behind it)
        self.tick("On", 2)
        self.assertEqual(self.tick("On", 0), 0)                    # a 0 read while on is left alone
        self.assertEqual(self.d.kbd_awake_level, 2)                # and not taken as the user's level
        self.assertEqual(self.tick("Off", 0), 2)
        self.assertEqual(self.tick("On", 0), 2)                    # the waking edge, too

    def test_fn_off_while_the_screen_is_on_stays_off(self):
        self.tick("On", 2)
        put(HW_CHANGED, 0)                                         # the keys report the change
        self.assertEqual(self.tick("On", 0), 0)
        self.assertEqual(self.tick("Off", 0), 0)                   # not lit when the screen goes off
        self.assertEqual(self.tick("On", 0), 0)                    # nor when it comes back

    def test_fn_off_found_at_start_stays_off(self):
        put(HW_CHANGED, 0)
        self.tick("On", 0)
        self.assertEqual(self.tick("Off", 0), 0)

    def test_light_turned_on_again_after_fn_off_is_kept_lit(self):
        self.tick("On", 2)
        put(HW_CHANGED, 0)
        self.tick("On", 0)                                         # Fn off
        self.tick("On", 3)                                         # the desktop slider lights it again
        self.assertEqual(self.tick("On", 0), 0)                    # KDE dims: the key report did not change
        self.assertEqual(self.tick("Off", 0), 3)

    def test_waking_edge_relights_with_the_level_from_before(self):
        self.tick("On", 3)
        self.assertEqual(self.tick("Off", 0), 3)
        put(LED, 0)
        self.assertEqual(self.tick("On", 0), 3)                    # Off --> On with a dark keyboard
        self.assertEqual(self.tick(level=0), 0)                    # after the edge: left alone

    def test_nothing_is_read_while_the_option_is_off(self):
        self.d.cfg["kbd_keep_lit"] = False
        with patch.object(hw, "screen_awake") as awake, patch.object(hw, "kbd_brightness") as level:
            self.d.maintain_kbd_light()
        awake.assert_not_called()
        level.assert_not_called()

    def test_saved_level_when_nothing_was_seen_and_zero_is_respected(self):
        self.assertEqual(self.tick("Off", 0), 2)                   # started with the screen off: saved level
        self.d.kbd_awake_level = None
        self.d.cfg["kbd_brightness"] = 0
        self.assertEqual(self.tick("Off", 0), 0)                   # the user wants it off

    def test_level_written_while_off_is_not_taken_as_the_users(self):
        self.tick("On", 1)
        self.tick("Off", 0)
        put(LED, 3)                                                # something else lights it while off
        self.tick()
        self.assertEqual(self.d.kbd_awake_level, 1)
        self.assertEqual(self.tick("On", 0), 1)                    # the waking tick reading is not kept either
        self.assertEqual(self.d.kbd_awake_level, 1)

    def test_unknown_screen_does_nothing(self):
        shutil.rmtree(DRM)
        put(LED, 0)
        self.d.tick()
        self.assertEqual(get(LED), "0")

    def test_command_takes_only_a_bool_and_is_saved_and_reported(self):
        d = self.d
        for bad in ("yes", 1, None, 0):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid value for kbd_keep_lit$"):
                d.handle({"cmd": "set_kbd_keep_lit", "value": bad})
        d.handle({"cmd": "set_kbd_keep_lit", "value": False})
        self.assertFalse(config.Config()["kbd_keep_lit"])
        d.handle({"cmd": "set_kbd_keep_lit", "value": True})
        self.assertTrue(config.Config()["kbd_keep_lit"])
        status = d.status()
        self.assertIs(status["kbd_keep_lit"], True)
        self.assertIs(status["screen_awake"], True)
        shutil.rmtree(DRM)
        self.assertIs(d.status()["screen_awake"], True)            # read at most every 10 s
        d.screen_awake_cache = (None, None)
        self.assertIsNone(d.status()["screen_awake"])

    def test_config_falls_back_to_off(self):
        os.makedirs(os.path.dirname(os.environ["BOREAS_CONFIG"]), exist_ok=True)
        for bad in ("yes", 1, None, [True]):
            with self.subTest(bad=bad):
                with open(tb.TMP + "/etc/config.json", "w") as f:
                    json.dump({"kbd_keep_lit": bad}, f)
                self.assertIs(config.Config()["kbd_keep_lit"], False)


# ---- a keyboard level of its own on battery (item 12) ----------------------------

class TestBatteryBrightness(tb.KeyboardDaemon):
    def make(self, battery=False, level=1):
        d = super().make(battery=battery)
        d.cfg["kbd_brightness_battery"] = level
        return d

    def test_effective_level_follows_the_power_source(self):
        d = self.make()
        d.last_ac = False
        self.assertEqual(d.effective_brightness(), 1)
        d.last_ac = True
        self.assertEqual(d.effective_brightness(), 3)
        d.cfg["kbd_brightness_battery"] = None
        d.last_ac = False
        self.assertEqual(d.effective_brightness(), 3)

    def test_unplugging_writes_the_battery_level_and_plugging_in_the_other(self):
        d = self.make()
        self.set_ac(d, False)
        self.assertEqual(hw.kbd_brightness()[0], 1)
        self.set_ac(d, True)
        self.assertEqual(hw.kbd_brightness()[0], 3)

    def test_no_saved_plugged_in_level_gives_back_the_one_from_before(self):
        d = self.make()
        d.cfg["kbd_brightness"] = None
        put(LED, 2)
        with patch.object(d, "switch_source_mode", wraps=d.switch_source_mode) as switch:
            self.set_ac(d, False)
            self.assertEqual(hw.kbd_brightness()[0], 1)
            self.set_ac(d, True)                                   # no TypeError, the tick goes on
            self.assertEqual(switch.call_count, 2)
        self.assertEqual(hw.kbd_brightness()[0], 2)

    def test_battery_profile_without_a_level_uses_the_battery_level_and_one_with_a_level_wins(self):
        d = self.make(battery=True)
        d.cfg["kbd_profiles"]["1"]["brightness"] = None
        self.set_ac(d, False)
        self.assertEqual(d.effective_brightness(), 1)
        self.assertEqual(hw.kbd_brightness()[0], 1)
        self.set_ac(d, True)
        d.cfg["kbd_profiles"]["1"]["brightness"] = 2
        self.set_ac(d, False)
        self.assertEqual(d.effective_brightness(), 2)
        self.assertEqual(hw.kbd_brightness()[0], 2)

    def test_a_running_game_profile_wins(self):
        d = self.make()
        d.cfg["game_profiles"] = [{"match": "game.exe", "profile": "2", "mode": None}]
        with patch.object(d, "apply_aura"):
            self.set_ac(d, False)
            d.follow_game("game.exe")
        self.assertEqual(d.effective_brightness(), 2)
        self.assertEqual(hw.kbd_brightness()[0], 2)

    def test_slider_on_battery_sets_the_battery_level(self):
        d = self.make()
        self.set_ac(d, False)
        d.handle({"cmd": "set_kbd", "brightness": 2})
        self.assertEqual((d.cfg["kbd_brightness_battery"], d.cfg["kbd_brightness"]), (2, 3))
        self.assertEqual(config.Config()["kbd_brightness_battery"], 2)
        self.assertEqual(hw.kbd_brightness()[0], 2)

    def test_slider_on_ac_or_without_a_battery_level_sets_the_plugged_in_level(self):
        d = self.make()
        d.handle({"cmd": "set_kbd", "brightness": 2})
        self.assertEqual((d.cfg["kbd_brightness_battery"], d.cfg["kbd_brightness"]), (1, 2))
        d = self.make(level=None)
        self.set_ac(d, False)
        d.handle({"cmd": "set_kbd", "brightness": 0})
        self.assertEqual((d.cfg["kbd_brightness_battery"], d.cfg["kbd_brightness"]), (None, 0))

    def test_profile_editor_level_goes_to_the_profile_on_battery(self):
        d = self.make()
        d.handle({"cmd": "kbd_profile_apply", "id": "2"})
        self.set_ac(d, False)
        d.handle({"cmd": "set_kbd", "brightness": 1, "profile": "2"})
        self.assertEqual(d.cfg["kbd_profiles"]["2"]["brightness"], 1)
        self.assertEqual(d.cfg["kbd_brightness_battery"], 1)

    def test_shown_battery_profile_keeps_its_override_behaviour(self):
        d = self.make(battery=True)
        with patch.object(d, "apply_aura"):
            self.set_ac(d, False)
            d.handle({"cmd": "set_kbd", "brightness": 0})
        self.assertEqual(d.cfg["kbd_brightness"], 0)
        self.assertEqual(d.cfg["kbd_brightness_battery"], 1)
        self.assertEqual(d.battery_override[1], 0)

    def test_set_kbd_battery_checks_saves_and_applies_on_battery(self):
        d = self.make(level=None)
        for bad in (True, 4, -1, "2", 1.0, [1]):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid brightness$"):
                d.handle({"cmd": "set_kbd_battery", "brightness": bad})
        self.assertIsNone(d.cfg["kbd_brightness_battery"])
        d.handle({"cmd": "set_kbd_battery", "brightness": 0})
        self.assertEqual(config.Config()["kbd_brightness_battery"], 0)
        self.assertEqual(hw.kbd_brightness()[0], 3)                # plugged in: nothing written
        self.set_ac(d, False)
        self.assertEqual(hw.kbd_brightness()[0], 0)
        d.handle({"cmd": "set_kbd_battery", "brightness": 2})
        self.assertEqual(hw.kbd_brightness()[0], 2)
        d.handle({"cmd": "set_kbd_battery", "brightness": None})   # Same as on AC
        self.assertIsNone(config.Config()["kbd_brightness_battery"])
        self.assertEqual(hw.kbd_brightness()[0], 3)
        self.assertIsNone(d.status()["kbd_brightness_battery"])

    def test_set_kbd_battery_with_no_level_anywhere_writes_nothing(self):
        d = self.make(level=2)
        d.cfg["kbd_brightness"] = None
        self.set_ac(d, False)
        d.kbd_ac_level = None
        d.handle({"cmd": "set_kbd_battery", "brightness": None})   # no TypeError
        self.assertEqual(hw.kbd_brightness()[0], 2)

    def test_same_as_on_ac_without_a_plugged_in_level_gives_back_the_level_from_before(self):
        d = self.make(level=2)
        d.cfg["kbd_brightness"] = None
        put(LED, 1)
        self.set_ac(d, False)
        self.assertEqual(hw.kbd_brightness()[0], 2)
        d.handle({"cmd": "set_kbd_battery", "brightness": None})
        self.assertEqual(hw.kbd_brightness()[0], 1)
        self.set_ac(d, True)
        self.assertEqual(hw.kbd_brightness()[0], 1)

    def test_status_reports_the_level_plugging_in_gives_back(self):
        d = self.make()
        d.cfg["kbd_brightness"] = None
        put(LED, 2)
        self.assertIsNone(d.status()["kbd_brightness_ac"])        # on AC: the GUI shows the keyboard's level
        self.set_ac(d, False)
        self.assertEqual(d.status()["kbd_brightness_ac"], 2)       # on battery: the one from before unplugging

    def test_plugged_in_cell_does_not_touch_the_battery_level(self):
        d = self.make()
        self.set_ac(d, False)
        d.handle({"cmd": "set_kbd_ac", "brightness": 0})
        self.assertEqual((d.cfg["kbd_brightness"], d.cfg["kbd_brightness_battery"]), (0, 1))
        self.assertEqual(hw.kbd_brightness()[0], 1)                # on battery: the battery level stays
        self.set_ac(d, True)
        self.assertEqual(hw.kbd_brightness()[0], 0)
        d.handle({"cmd": "set_kbd_ac", "brightness": 2})
        self.assertEqual(hw.kbd_brightness()[0], 2)
        self.assertEqual(d.status()["kbd_brightness_ac"], 2)
        for bad in (None, True, 9, "1"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "^Invalid brightness$"):
                d.handle({"cmd": "set_kbd_ac", "brightness": bad})

    def test_config_sanitizer(self):
        os.makedirs(os.path.dirname(tb.TMP + "/etc/config.json"), exist_ok=True)
        for value, expected in (("x", None), (True, None), (4, None), (-1, None), (2, 2), (None, None)):
            with self.subTest(value=value):
                with open(tb.TMP + "/etc/config.json", "w") as f:
                    json.dump({"kbd_brightness_battery": value}, f)
                self.assertEqual(config.Config()["kbd_brightness_battery"], expected)


# ---- keyboard light states (item 23) --------------------------------------------

def table(**off):
    """All on, with the given "zone_state" cells off."""
    t = aura.default_power_table()
    for cell in off:
        zone, state = cell.split("_")
        t[zone][state] = False
    return t


class TestLightStatesMessage(tb.Base):
    BITS = {("keyboard", "boot"): (3, 1 << 1), ("keyboard", "awake"): (3, 1 << 3),
            ("keyboard", "sleep"): (3, 1 << 5), ("keyboard", "shutdown"): (3, 1 << 7),
            ("lightbar", "boot"): (4, 1 << 1), ("lightbar", "awake"): (4, 1 | 1 << 2),
            ("lightbar", "sleep"): (4, 1 << 3), ("lightbar", "shutdown"): (4, 1 << 4)}

    def test_all_on(self):
        self.assertEqual(aura.power_message(aura.default_power_table(), True).hex(" "),
                         "5d bd 01 ff 1f ff ff ff")

    def test_each_state_clears_its_bits(self):
        on = aura.power_message(aura.default_power_table(), True)
        for (zone, state), (byte, bits) in self.BITS.items():
            with self.subTest(zone=zone, state=state):
                msg = aura.power_message(table(**{f"{zone}_{state}": False}), True)
                self.assertEqual(msg[byte], on[byte] & ~bits)
                self.assertEqual(msg[:byte] + msg[byte + 1:], on[:byte] + on[byte + 1:])

    def test_battery_column_replaces_awake_only_while_unplugged(self):
        for zone in aura.POWER_ZONES:
            with self.subTest(zone=zone):
                t = table(**{f"{zone}_battery": False})
                self.assertEqual(aura.power_message(t, True), aura.power_message(aura.default_power_table(), True))
                self.assertEqual(aura.power_message(t, False),
                                 aura.power_message(table(**{f"{zone}_awake": False}), True))

    def test_apply_power_sends_one_report_to_the_aura_device(self):
        open(DEVICE, "wb").close()
        aura.apply_power(table(keyboard_sleep=False), True)
        sent = reports()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][:3], bytes([0x5D, 0xBD, 0x01]))
        self.assertEqual(sent[0][:8], aura.power_message(table(keyboard_sleep=False), True))

    def test_tuf_writes_the_state_line_and_ignores_the_lightbar(self):
        shutil.rmtree(R + "/sys/class/hidraw")
        put(R + aura.TUF_RGB, "")
        put(R + aura.TUF_STATE, "")
        self.assertEqual(aura.power_zones(aura.TUF), ["keyboard"])
        aura.apply_power(table(keyboard_sleep=False, lightbar_boot=False), True)
        self.assertEqual(get(R + aura.TUF_STATE), "1 1 1 0 1")
        aura.apply_power(table(keyboard_battery=False), False)
        self.assertEqual(get(R + aura.TUF_STATE), "1 1 0 1 1")

    def test_zones(self):
        self.assertEqual(aura.power_zones("perkey"), ["keyboard", "lightbar"])   # G713: lightbar in the layout
        self.assertEqual(aura.power_zones("zones"), ["keyboard"])
        shutil.rmtree(R + "/sys/class/hidraw")
        self.assertEqual(aura.power_zones(None), [])                # no keyboard, no TUF state file

    def test_config_keeps_known_states_and_stores_all_on_as_nothing(self):
        path = tb.TMP + "/etc/config.json"
        os.makedirs(os.path.dirname(path), exist_ok=True)
        stored = {"keyboard": {"sleep": False, "boot": "no", "bogus": False}, "lid": {"boot": False},
                  "lightbar": []}
        for value, expected in ((stored, table(keyboard_sleep=False)), ("x", None), ([], None),
                                (aura.default_power_table(), None), ({}, None)):
            with self.subTest(value=value):
                with open(path, "w") as f:
                    json.dump({"kbd_power": value}, f)
                self.assertEqual(config.Config()["kbd_power"], expected)


class TestLightStatesDaemon(tb.Base):
    def setUp(self):
        super().setUp()
        open(DEVICE, "wb").close()
        self.d = make()
        self.d.aura_probed = "perkey"
        # each write starts the fake device file over: no lighting rewrite hides the light state report
        self.d.cfg["aura"] = None

    def power_reports(self):
        return [r[:8] for r in reports() if r[1] == 0xBD]

    def test_nothing_is_sent_by_default(self):
        self.assertIsNone(self.d.cfg["kbd_power"])
        self.d.apply_extras()
        self.d.handle({"cmd": "reapply"})
        self.assertEqual(self.power_reports(), [])
        self.assertEqual(self.d.status()["kbd_power"], aura.default_power_table())
        self.assertEqual(self.d.status()["kbd_power_zones"], ["keyboard", "lightbar"])

    def test_command_applies_first_then_saves(self):
        d = self.d
        t = table(keyboard_sleep=False)
        with patch.object(aura, "apply_power", side_effect=OSError("no")):
            with self.assertRaises(OSError):
                d.handle({"cmd": "set_kbd_power", "table": t})
        self.assertIsNone(d.cfg["kbd_power"])
        self.assertIsNone(config.Config()["kbd_power"])
        d.handle({"cmd": "set_kbd_power", "table": t})
        self.assertEqual(config.Config()["kbd_power"], t)
        self.assertEqual(self.power_reports(), [aura.power_message(t, True)])
        self.assertEqual(d.status()["kbd_power"], t)

    def test_one_cell_is_changed_in_the_stored_table(self):
        d = self.d
        d.handle({"cmd": "set_kbd_power", "zone": "lightbar", "state": "boot", "on": False})
        d.handle({"cmd": "set_kbd_power", "zone": "keyboard", "state": "shutdown", "on": False})
        self.assertEqual(d.cfg["kbd_power"], table(lightbar_boot=False, keyboard_shutdown=False))

    def test_strict_validation(self):
        d = self.d
        for bad in ({"cmd": "set_kbd_power", "table": "all"},
                    {"cmd": "set_kbd_power", "table": {"lid": {"boot": False}}},
                    {"cmd": "set_kbd_power", "table": {"keyboard": {"nap": False}}},
                    {"cmd": "set_kbd_power", "table": {"keyboard": {"boot": 0}}},
                    {"cmd": "set_kbd_power", "table": {"keyboard": []}},
                    {"cmd": "set_kbd_power", "zone": "keyboard", "state": "boot", "on": "off"},
                    {"cmd": "set_kbd_power", "zone": "lid", "state": "boot", "on": False}):
            with self.subTest(bad=bad), patch.object(aura, "apply_power") as apply:
                with self.assertRaisesRegex(ValueError, "^invalid keyboard light states$"):
                    d.handle(bad)
                apply.assert_not_called()
        self.assertIsNone(d.cfg["kbd_power"])

    def test_lightbar_is_refused_on_a_keyboard_without_one(self):
        self.d.aura_probed = "zones"
        with self.assertRaisesRegex(ValueError, "^invalid keyboard light states$"):
            self.d.handle({"cmd": "set_kbd_power", "table": table(lightbar_boot=False)})
        self.d.handle({"cmd": "set_kbd_power", "table": {"keyboard": table(keyboard_boot=False)["keyboard"]}})
        self.assertFalse(self.d.cfg["kbd_power"]["keyboard"]["boot"])

    def test_unsupported_keyboard(self):
        shutil.rmtree(R + "/sys/class/hidraw")
        d = daemon.Daemon(config.Config())
        with self.assertRaisesRegex(ValueError, "^keyboard light states are not supported on this keyboard$"):
            d.handle({"cmd": "set_kbd_power", "table": table(keyboard_boot=False)})
        self.assertEqual(d.status()["kbd_power_zones"], [])

    def test_reset_sends_all_on_and_stores_nothing(self):
        d = self.d
        d.handle({"cmd": "set_kbd_power", "table": table(keyboard_sleep=False)})
        reports()
        d.handle({"cmd": "set_kbd_power", "table": None})
        self.assertIsNone(config.Config()["kbd_power"])
        self.assertEqual(self.power_reports(), [aura.power_message(aura.default_power_table(), True)])
        d.handle({"cmd": "set_kbd_power", "table": aura.default_power_table()})   # all on is the same as reset
        self.assertIsNone(d.cfg["kbd_power"])

    def test_boot_sends_the_states_before_the_lighting_and_only_once(self):
        d = self.d
        d.cfg["kbd_power"] = table(keyboard_sleep=False)
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        order = []
        with patch.object(aura, "apply_power", side_effect=lambda *a: order.append("power")), \
                patch.object(d, "apply_aura", side_effect=lambda *a, **k: order.append("aura")):
            d.apply_extras()
            self.assertEqual(order, ["power", "aura"])              # the lighting once, after the flags
            d.apply_extras()                                       # resume: the keyboard kept them
            self.assertEqual(order, ["power", "aura", "aura"])

    def test_unplugging_sends_the_battery_column_as_awake(self):
        d = self.d
        d.cfg["kbd_power"] = table(keyboard_battery=False)
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        with patch.object(d, "apply_aura") as relight:
            d.apply_extras()
            reports()
            relight.reset_mock()
            put(ADP, 0)
            d.tick()
            self.assertEqual(self.power_reports(), [aura.power_message(table(keyboard_awake=False), True)])
            relight.assert_called_once()
            self.assertIs(relight.call_args.kwargs["keep"], False)
            put(ADP, 1)
            d.tick()
            self.assertEqual(self.power_reports(), [aura.power_message(aura.default_power_table(), True)])

    def test_unplugging_into_a_battery_profile_writes_the_lighting_once_after_the_states(self):
        d = self.d
        d.cfg["kbd_power"] = table(keyboard_battery=False)
        d.cfg["aura"] = {"mode": "static", "color": [1, 2, 3]}
        d.cfg["kbd_profiles"] = {"1": {"name": "Saver", "aura": {"mode": "static", "color": [10, 0, 0]},
                                       "brightness": 1}}
        d.cfg["battery_kbd_profile"] = "1"
        d.apply_extras()
        order = []
        with patch.object(aura, "apply_power", side_effect=lambda *a: order.append("power")), \
                patch.object(d, "apply_aura", side_effect=lambda a, **k: order.append(a["color"])):
            put(ADP, 0)
            d.tick()
        self.assertEqual(order, ["power", [10, 0, 0]])

    def test_same_bytes_on_both_sources_are_not_sent_again(self):
        d = self.d
        d.cfg["kbd_power"] = table(keyboard_sleep=False)
        d.apply_extras()
        reports()
        put(ADP, 0)
        d.tick()
        self.assertEqual(self.power_reports(), [])

    def test_cli(self):
        with patch.object(client, "call") as call:
            self.assertEqual(client.main(["kbd-power", "keyboard", "sleep", "off"]), 0)
            call.assert_called_with("set_kbd_power", zone="keyboard", state="sleep", on=False)
            self.assertEqual(client.main(["kbd-power", "reset"]), 0)
            call.assert_called_with("set_kbd_power", table=None)
            self.assertEqual(client.main(["kbd-keep-lit", "on"]), 0)
            call.assert_called_with("set_kbd_keep_lit", value=True)
            self.assertEqual(client.main(["kbd-battery", "same"]), 0)
            call.assert_called_with("set_kbd_battery", brightness=None)
            self.assertEqual(client.main(["kbd-battery", "1"]), 0)
            call.assert_called_with("set_kbd_battery", brightness=1)
        with patch.object(client, "call") as call, open(os.devnull, "w") as out, contextlib.redirect_stderr(out):
            for argv in (["kbd-power", "lid", "boot", "off"], ["kbd-power", "keyboard", "nap", "on"],
                         ["kbd-power", "keyboard", "boot", "yes"], ["kbd-keep-lit", "1"]):
                with self.subTest(argv=argv):
                    self.assertEqual(client.main(argv), 2)
            call.assert_not_called()


# ---- gradient and zone test (item 26) and the random flag (item 13) -----------

class TestPaintModes(tb.Base):
    def setUp(self):
        super().setUp()
        open(DEVICE, "wb").close()
        self.d = make()
        self.d.aura_probed = "perkey"

    def test_key_columns_run_left_to_right(self):
        columns = keylayout.key_columns("strix17")
        row = ["esc", "f1", "f2", "f4", "f5", "f8", "f9", "f12", "del", "home"]
        self.assertEqual(sorted(row, key=columns.get), row)
        self.assertTrue(all(0 <= x <= 1 for x in columns.values()))
        self.assertEqual(columns["lightbar"], 0.5)
        self.assertEqual(columns["up"], columns["down"])            # the arrow below Up

    def test_gradient_ends_and_middle(self):
        c1, c2 = (255, 0, 0), (0, 0, 255)
        colors, leds, fill = aura.paint_colors("gradient", "strix17", c1, c2)
        columns = keylayout.key_columns("strix17")
        self.assertEqual(colors["esc"], list(c1))
        self.assertEqual(colors["num_minus"], list(c2))
        t = columns["g"]
        lo = min(x for k, x in columns.items() if k != "lightbar")
        hi = max(x for k, x in columns.items() if k != "lightbar")
        expected = aura.lerp(c1, c2, (t - lo) / (hi - lo))
        self.assertTrue(all(abs(a - b) <= 1 for a, b in zip(colors["g"], expected)))
        self.assertEqual(fill, aura.lerp(c1, c2, 0.5))
        bar = keylayout.LAYOUTS["strix17"]["leds"]["lightbar"]
        self.assertEqual([leds[i] for i in bar], [aura.lerp(c1, c2, i / 5) for i in range(6)])

    def test_zone_test_uses_eight_bands_from_left_to_right(self):
        colors, leds, fill = aura.paint_colors("zonetest", "strix17")
        self.assertIsNone(fill)
        self.assertEqual({tuple(c) for k, c in colors.items() if k != "lightbar"},
                         set(aura.ZONETEST_COLORS))
        columns = keylayout.key_columns("strix17")
        band = {tuple(c): i for i, c in enumerate(aura.ZONETEST_COLORS)}
        keys = sorted((k for k in colors if k != "lightbar"), key=columns.get)
        self.assertEqual([band[tuple(colors[k])] for k in keys], sorted(band[tuple(colors[k])] for k in keys))
        bar = keylayout.LAYOUTS["strix17"]["leds"]["lightbar"]
        self.assertEqual([tuple(leds[i]) for i in bar], list(aura.ZONETEST_COLORS[:6]))

    def test_offered_only_where_they_can_be_drawn(self):
        self.assertIn("gradient", aura.modes_for("perkey"))       # G713 in the fake DMI: a layout
        self.assertIn("zonetest", aura.modes_for("zones"))
        for kind in (aura.TUF, "single", None):
            with self.subTest(kind=kind):
                self.assertNotIn("gradient", aura.modes_for(kind))
                self.assertNotIn("zonetest", aura.modes_for(kind))
        put(R + hw.DMI_PRODUCT, "TUF Gaming FA506QM")
        self.assertNotIn("gradient", aura.modes_for("perkey"))     # per-key without a known layout

    def test_config_keeps_gradient_only_with_two_colors(self):
        for a, kept in (({"mode": "gradient", "color": [1, 2, 3], "color2": [4, 5, 6]}, True),
                        ({"mode": "gradient", "color": [1, 2, 3]}, False),
                        ({"mode": "gradient", "color": [1, 2, 3], "color2": [1, 2]}, False),
                        ({"mode": "zonetest", "color": [1, 2, 3]}, True)):
            with self.subTest(a=a):
                data = {"aura": dict(a)}
                config.sanitize_aura(data)
                self.assertEqual(data["aura"] is not None, kept)

    def test_gradient_is_drawn_key_by_key_with_the_fan_key_color(self):
        d = self.d
        d.handle({"cmd": "set_aura", "mode": "gradient", "color": [255, 0, 0], "color2": [0, 0, 255]})
        colors, leds, fill = aura.paint_colors("gradient", "strix17", [255, 0, 0], [0, 0, 255])
        expected = aura.direct_packets({**colors, "fan": [232, 232, 232]}, "strix17", fill, leds)
        self.assertEqual(reports(), [p.ljust(64, b"\0") for p in expected])
        self.assertTrue(d.aura_direct)
        self.assertEqual(d.cfg["aura"]["mode"], "gradient")

    def test_gradient_without_the_fan_key_color_still_draws_directly(self):
        d = self.d
        d.cfg["fan_led"] = "off"
        with patch.object(aura, "apply") as firmware:
            d.handle({"cmd": "set_aura", "mode": "gradient", "color": [9, 9, 9], "color2": [1, 1, 1]})
        firmware.assert_not_called()
        self.assertTrue(d.aura_direct)
        colors, leds, fill = aura.paint_colors("gradient", "strix17", [9, 9, 9], [1, 1, 1])
        expected = aura.direct_packets(colors, "strix17", fill, leds)
        self.assertEqual(reports(), [p.ljust(64, b"\0") for p in expected])

    def test_zone_test_keeps_its_own_fan_key_color(self):
        d = self.d
        d.handle({"cmd": "set_aura", "mode": "zonetest", "color": [255, 255, 255]})
        colors, leds, _fill = aura.paint_colors("zonetest", "strix17")
        expected = aura.direct_packets(colors, "strix17", None, leds)
        self.assertEqual(reports(), [p.ljust(64, b"\0") for p in expected])

    def test_gradient_needs_two_colors(self):
        with patch.object(self.d, "apply_aura") as apply:
            with self.assertRaisesRegex(ValueError, "^gradient needs two colors$"):
                self.d.handle({"cmd": "set_aura", "mode": "gradient", "color": [1, 2, 3]})
        apply.assert_not_called()

    def test_keyboard_without_a_layout_refuses(self):
        for kind in ("single", aura.TUF):
            with self.subTest(kind=kind):
                self.d.aura_probed = kind
                with self.assertRaisesRegex(ValueError, "^this keyboard has no gradient or zone test$"):
                    self.d.apply_aura({"mode": "zonetest", "color": [1, 1, 1]})

    def test_four_zone_keyboard_gets_four_zone_colors(self):
        self.d.aura_probed = "zones"
        with patch.object(aura, "apply_zones") as zones:
            self.d.apply_aura({"mode": "gradient", "color": [0, 0, 0], "color2": [255, 0, 0]})
            zones.assert_called_once_with([[0, 0, 0], [85, 0, 0], [170, 0, 0], [255, 0, 0]], keep=True)
            self.d.apply_aura({"mode": "zonetest", "color": [0, 0, 0]}, keep=False)
            zones.assert_called_with([list(c) for c in aura.ZONETEST_ZONES], keep=False)
        self.assertFalse(self.d.aura_direct)

    def test_black_asks_for_random_colors_and_a_color_does_not(self):
        self.assertEqual(aura.message("star", (0, 0, 0))[9], 0xFF)  # what the Random button relies on
        self.assertEqual(aura.message("static", (1, 0, 0))[9], 0)

    def test_cli(self):
        with patch.object(client, "call") as call:
            self.assertEqual(client.main(["aura", "gradient", "#ff0000", "#0000FF"]), 0)
            call.assert_called_with("set_aura", mode="gradient", color=[255, 0, 0], color2=[0, 0, 255])
            self.assertEqual(client.main(["aura", "zonetest"]), 0)
            call.assert_called_with("set_aura", mode="zonetest", color=[255, 255, 255])
        with patch.object(client, "call") as call, open(os.devnull, "w") as out, contextlib.redirect_stderr(out):
            for argv in (["aura", "gradient", "#ff0000"], ["aura", "gradient", "red", "#0000ff"]):
                with self.subTest(argv=argv):
                    self.assertEqual(client.main(argv), 2)
            call.assert_not_called()


class TestKeyboardLightMessages(unittest.TestCase):
    """The service's new errors are shown translated in the window."""

    def tearDown(self):
        i18n.set_language("en")

    def test_service_errors_are_in_the_catalog(self):
        i18n.set_language("tr")
        for text, turkish in (("invalid keyboard light states", "geçersiz klavye ışığı durumları"),
                              ("keyboard light states are not supported on this keyboard",
                               "bu klavyede ışık durumları desteklenmiyor"),
                              ("gradient needs two colors", "renk geçişi için iki renk gerekir"),
                              ("this keyboard has no gradient or zone test",
                               "bu klavyede renk geçişi ve bölge testi yok"),
                              ("Invalid brightness", "Geçersiz parlaklık"),
                              ("Invalid value for kbd_keep_lit", "kbd_keep_lit için geçersiz değer")):
            with self.subTest(text=text):
                self.assertEqual(i18n.tr_msg(text), turkish)


if __name__ == "__main__":
    unittest.main()
