"""What the ROG key, the fan key and the Aura key (Fn+F4) can do. Shared by the service, the CLI and the UI.

The service runs the actions that only need sysfs; the actions that need the user's session (PipeWire,
the display settings, opening the window) are sent to the tray app as key events."""

from __future__ import annotations

KEY_ACTION_IDS = ("open", "next_mode", "mic_mute", "speaker_mute", "camera", "touchpad", "overdrive",
                  "refresh_rate", "kbd_brightness", "next_effect", "none")
# run by the service itself (the camera and the touchpad through the same code as their switches)
SERVICE_ACTIONS = frozenset({"next_mode", "overdrive", "kbd_brightness", "next_effect", "camera", "touchpad"})
# run by the tray app in the user's session
GUI_ACTIONS = frozenset({"open", "mic_mute", "speaker_mute", "refresh_rate"})
# The fan key keeps its two choices: the kernel switches the firmware profile on Fn+F5 by itself, so any
# other action would change the performance mode as well on every press.
FAN_KEY_ACTIONS = ("next_mode", "none")
# boreasctl names: hyphens for underscores, and "next" for the next mode as before
CLI_NAMES = {("next" if a == "next_mode" else a.replace("_", "-")): a for a in KEY_ACTION_IDS}
