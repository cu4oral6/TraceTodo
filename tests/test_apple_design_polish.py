from __future__ import annotations

from pathlib import Path
import re
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
DASHBOARD_HTML = REPO_ROOT / "src" / "trace_memory" / "api" / "dashboard.html"
LANDING_HTML = REPO_ROOT / "src" / "trace_memory" / "api" / "landing.html"
SWIFT_DIR = REPO_ROOT / "apple-app" / "Sources" / "TraceTodo"


class TestAppleDesignPolish(unittest.TestCase):
    def test_dashboard_fluid_motion_glass_and_a11y_tokens(self) -> None:
        html = DASHBOARD_HTML.read_text(encoding="utf-8")
        expected = [
            "--spring-ui:",
            "--spring-sheet:",
            "--ease-press:",
            "--glass-blur:",
            "header.is-scrolled",
            ":where(button):not(:disabled):active",
            ".tab-btn:active .tab-ico",
            "min-height: 46px",
            "appleModalIn",
            "appleSheetUp",
            "initAppleFluidInteractions()",
            "setPointerCapture",
            "0.998) / (1 - 0.998)",
            "@media (prefers-reduced-motion: reduce)",
            "@media (prefers-reduced-transparency: reduce)",
            "@media (prefers-contrast: more)",
            "font-variant-numeric: tabular-nums",
            "letter-spacing: -0.02em",
        ]
        for marker in expected:
            self.assertIn(marker, html, f"Missing Apple Design marker in dashboard.html: {marker}")

    def test_dashboard_undo_toast_concise_and_apple_note_trash_undo(self) -> None:
        html = DASHBOARD_HTML.read_text(encoding="utf-8")
        self.assertNotIn("actionLabel: '↩ 撤销恢复'", html)
        self.assertGreaterEqual(html.count("actionLabel: '↩ 撤销'"), 4)
        m = re.search(r"async function trashCurrentAppleNote\(\)[\s\S]{0,700}", html)
        self.assertIsNotNone(m)
        body = m.group(0) if m else ""
        self.assertIn("const trashedId = _appleSelectedNoteId", body)
        self.assertIn("action: 'restore'", body)

    def test_landing_apple_motion_typography_and_a11y_media_queries(self) -> None:
        html = LANDING_HTML.read_text(encoding="utf-8")
        for marker in [
            "--spring-ui:",
            "--ease-press:",
            "font-optical-sizing: auto",
            "@media (prefers-reduced-motion: reduce)",
            "@media (prefers-reduced-transparency: reduce)",
            "@media (prefers-contrast: more)",
        ]:
            self.assertIn(marker, html, f"Missing Apple Design marker in landing.html: {marker}")

    def test_swift_client_tactile_button_style_materials_and_split_layout(self) -> None:
        theme_swift = (SWIFT_DIR / "ThemeAndPreferences.swift").read_text(encoding="utf-8")
        app_swift = (SWIFT_DIR / "TraceTodoApp.swift").read_text(encoding="utf-8")
        card_swift = (SWIFT_DIR / "TaskCardView.swift").read_text(encoding="utf-8")
        memo_swift = (SWIFT_DIR / "MemoAndJournalViews.swift").read_text(encoding="utf-8")

        self.assertIn("struct AppleTactilePressButtonStyle: ButtonStyle", theme_swift)
        self.assertIn("accessibilityReduceMotion", theme_swift)

        self.assertIn("accessibilityReduceTransparency", app_swift)
        self.assertIn(".ultraThinMaterial", app_swift)
        self.assertIn("AppleTactilePressButtonStyle", app_swift)

        self.assertIn("AppleTactilePressButtonStyle", card_swift)
        self.assertIn(".monospacedDigit()", card_swift)

        self.assertIn("appleNoteCardRow", memo_swift)
        self.assertIn("AppleTactilePressButtonStyle", memo_swift)
        self.assertIn("HStack(alignment: .top, spacing: 14)", memo_swift)


if __name__ == "__main__":
    unittest.main()
