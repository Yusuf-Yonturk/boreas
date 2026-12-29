"""Typing an exact value next to a slider (boreas/gui/widgets.py TypedValue)."""
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("BOREAS_SOCKET", os.path.join(tempfile.mkdtemp(prefix="boreas-nosock-"), "sock"))
os.environ["BOREAS_NO_UPDATE_CHECK"] = "1"
os.environ.setdefault("XDG_CONFIG_HOME", tempfile.mkdtemp(prefix="boreas-config-"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PySide6.QtCore import QEvent, QPoint, Qt  # noqa: E402
from PySide6.QtGui import QFocusEvent  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialog, QPushButton, QVBoxLayout  # noqa: E402

from boreas import prefs  # noqa: E402
from boreas.gui.fans import LevelSlider  # noqa: E402
from boreas.gui.widgets import ValueSlider  # noqa: E402

app = QApplication.instance() or QApplication([])


class TestTypedValue(unittest.TestCase):
    def show(self, *sliders):
        """The sliders in a dialog with a default button, as in the microphone window."""
        self.dialog = QDialog()
        lay = QVBoxLayout(self.dialog)
        for s in sliders:
            lay.addWidget(s)
        self.ok = QPushButton("ok")
        self.ok.setDefault(True)
        self.pressed = []
        self.ok.clicked.connect(lambda: self.pressed.append(1))
        lay.addWidget(self.ok)
        self.dialog.show()
        self.dialog.activateWindow()
        app.processEvents()
        self.addCleanup(self.dialog.deleteLater)
        return sliders[0]

    def type(self, s, text, key=Qt.Key_Return):
        QTest.mouseClick(s.value, Qt.LeftButton)
        self.assertFalse(s.value.edit.isHidden())
        QTest.keyClicks(s.value.edit, text)
        QTest.keyClick(s.value.edit, key)

    def test_enter_takes_the_number_and_escape_does_not(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"))
        seen = []
        s.slider.valueChanged.connect(seen.append)
        self.type(s, "45")
        self.assertEqual((s.slider.value(), s.value.text(), seen), (45, "45 W", [45]))
        self.assertTrue(s.value.edit.isHidden())
        self.type(s, "72 w")
        self.assertEqual(s.slider.value(), 72)
        self.type(s, "99", Qt.Key_Escape)
        self.assertEqual((s.slider.value(), s.value.edit.isHidden()), (72, True))
        self.assertTrue(self.dialog.isVisible())
        self.assertEqual(self.pressed, [])  # neither key reached the dialog

    def test_out_of_range_goes_to_the_nearest_end(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"))
        for text, v in (("5", 30), ("99999999999999", 130), ("-4", 30)):
            self.type(s, text)
            self.assertEqual(s.slider.value(), v)

    def test_what_is_not_a_number_stays_open_and_leaving_drops_it(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"))
        for text in ("abc", "7.5", "w"):
            self.type(s, text)
            self.assertFalse(s.value.edit.isHidden())
            self.assertEqual(s.value.edit.selectedText(), text)
            self.ok.setFocus()
            self.assertTrue(s.value.edit.isHidden())
            self.assertEqual(s.slider.value(), 60)

    def test_leaving_the_field_takes_the_number(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"), ValueSlider("Next", 0, 10, 5, ""))
        self.type(s, "80", Qt.Key_Tab)
        self.assertEqual(s.slider.value(), 80)
        self.assertTrue(s.value.edit.isHidden())

    def test_too_low_a_limit_is_not_no_limit(self):
        # as the CPU tuning card: 29 stands for "Default", 30 is the lowest limit
        s = self.show(ValueSlider("STAPM", 29, 130, 29, "W", min_text="Default"))
        QTest.mouseClick(s.value, Qt.LeftButton)
        self.assertEqual(s.value.edit.text(), "Default")
        QTest.keyClick(s.value.edit, Qt.Key_Return)
        self.assertEqual(s.slider.value(), 29)
        for text, v in (("25", 30), ("29", 30), ("70", 70), ("-3", 30), ("0", 29), ("500", 130), ("default", 29)):
            self.type(s, text)
            self.assertEqual(s.slider.value(), v, text)

    def test_a_click_next_to_the_open_field_keeps_the_text(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"))
        QTest.mouseClick(s.value, Qt.LeftButton)
        QTest.keyClicks(s.value.edit, "99")
        QTest.mouseClick(s.value, Qt.LeftButton, pos=QPoint(3, 1))
        self.assertEqual(s.value.edit.text(), "99")

    def test_another_window_leaves_the_focus_on_the_slider(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"), ValueSlider("Next", 0, 10, 5, ""))
        QTest.mouseClick(s.value, Qt.LeftButton)
        QTest.keyClicks(s.value.edit, "99")
        QApplication.sendEvent(s.value.edit, QFocusEvent(QEvent.FocusOut, Qt.ActiveWindowFocusReason))
        self.assertIs(self.dialog.focusWidget(), s.slider)
        self.assertEqual(s.slider.value(), 99)

    def test_words_at_the_ends(self):
        s = self.show(ValueSlider("Offset", -30, 0, -5, "", max_text="Default", min_text="Lowest"))
        self.type(s, "default")
        self.assertEqual((s.slider.value(), s.value.text()), (0, "Default"))
        self.type(s, "-12")
        self.assertEqual(s.slider.value(), -12)
        self.type(s, "LOWEST")
        self.assertEqual(s.slider.value(), -30)

    def test_temperature_in_the_shown_unit(self):
        s = self.show(ValueSlider("Target", 75, 96, 80, "", temperature=True))
        self.type(s, "85°C")
        self.assertEqual(s.slider.value(), 85)
        with patch.object(prefs, "TEMP_UNIT", "f"):
            for c in range(75, 97):  # nothing typed: no rounding, whatever the value
                s.slider.setValue(c)
                self.type(s, "")
                self.assertEqual(s.slider.value(), c)
                self.type(s, str(prefs.c_to_f(c)))
                self.assertEqual(s.slider.value(), c)

    def test_level_names_and_numbers(self):
        s = self.show(LevelSlider("Ramp up"))
        self.type(s, "5")
        self.assertEqual(s.slider.value(), 5)
        self.type(s, s.words()[0][1])
        self.assertEqual(s.slider.value(), 1)

    def test_from_the_keyboard(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"))
        s.slider.setFocus()
        QTest.keyClick(s.slider, Qt.Key_Right)
        self.assertEqual(s.slider.value(), 61)  # the slider's own keys stay
        QTest.keyClick(s.slider, "7")
        QTest.keyClicks(s.value.edit, "5")
        QTest.keyClick(s.value.edit, Qt.Key_Enter)
        self.assertEqual(s.slider.value(), 75)
        self.assertIs(self.dialog.focusWidget(), s.slider)
        QTest.keyClick(s.slider, Qt.Key_Return)
        self.assertEqual(s.value.edit.selectedText(), "75")

    def test_a_page_being_deleted_raises_nothing(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"))
        value = s.value
        keep = dict(value.__dict__)
        value.__dict__.clear()  # as Python leaves it while Qt still deletes the widgets
        try:
            self.assertFalse(value.eventFilter(keep["edit"], QEvent(QEvent.Paint)))
        finally:
            value.__dict__.update(keep)

    def test_a_new_value_or_a_disabled_slider_closes_the_field(self):
        s = self.show(ValueSlider("Power", 30, 130, 60, " W"))
        QTest.mouseClick(s.value, Qt.LeftButton)
        QTest.keyClicks(s.value.edit, "99")
        s.slider.setValue(50)  # another mode was loaded
        self.assertEqual((s.value.edit.isHidden(), s.slider.value()), (True, 50))
        s.setEnabled(False)
        s.value.open()
        self.assertTrue(s.value.edit.isHidden())


if __name__ == "__main__":
    unittest.main()
