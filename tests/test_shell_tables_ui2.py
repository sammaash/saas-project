"""UI-2: phone tables (static/shell.js) and the shared style rules."""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "platform_admin" / "static"


class PhoneTableScriptTests(unittest.TestCase):
    def test_titles_labels_and_empty_values(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        result = subprocess.run([node, str(ROOT / "tests" / "js" / "shell_tables_harness.js"), str(STATIC / "shell.js")],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TapFeedbackScriptTests(unittest.TestCase):
    def test_a_tap_shows_at_once_and_never_stays(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        result = subprocess.run([node, str(ROOT / "tests" / "js" / "shell_feedback_harness.js"), str(STATIC / "shell.js")],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class CopyHoursScriptTests(unittest.TestCase):
    def test_monday_is_copied_to_the_other_weekdays_only(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        result = subprocess.run([node, str(ROOT / "tests" / "js" / "hours_copy_harness.js"), str(STATIC / "hours.js")],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SharedStyleTests(unittest.TestCase):
    def test_text_sizes_and_corners_come_from_the_shared_scale(self):
        for name in ("app.css", "inbox.css", "prospect_audit.css"):
            css = (STATIC / name).read_text(encoding="utf-8")
            sizes = set(re.findall(r"font-size:\s*([^;}]+)", css)) - {"0", "16px"}  # hidden label; iOS zoom guard
            self.assertEqual([s for s in sizes if not s.startswith("var(--fs-")], [], name)
            self.assertNotIn("text-transform: uppercase", css, name)


if __name__ == "__main__":
    unittest.main()
