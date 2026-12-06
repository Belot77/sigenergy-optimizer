from __future__ import annotations

import re
import unittest
from pathlib import Path

from app.config import Settings


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_PATH = ROOT / "templates" / "index.html"
ENV_EXAMPLE_PATH = ROOT / ".env.example"


def _config_section_source() -> str:
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    return template.split("const _CONFIG_SECTIONS = [", 1)[1].split(
        "function cfgFieldId", 1
    )[0]


class SettingsUiCleanupTests(unittest.TestCase):
    def test_forecast_safety_observation_age_and_provider_mapping_are_visible(self):
        sections = _config_section_source()
        safety = sections.split("key:'forecast_safety'", 1)[1].split("  ]}", 1)[0]
        self.assertIn("['hvac_solar_forecast_max_age_seconds', 'Forecast observation maximum age (seconds)'", safety)
        self.assertIn("['solcast_api_last_polled_sensor'", sections)
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        for text in ("Solcast Remaining Today", "Solcast Power Now", "Forecast Today trust used by Standby Holdoff", "age-based Forecast Tomorrow trust", "selected import-price forecast freshness", "schedule/provider-aware", "is not extended by this setting"):
            with self.subTest(text=text):
                self.assertIn(text, template)

    def test_recent_trace_download_replaces_the_clipboard_button(self) -> None:
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn('onclick="loadDecisionTrace()">Decision Trace</button>', template)
        self.assertRegex(
            template,
            r'<button\b[^>]*\s+onclick="downloadRecentTrace\(this\)"[^>]*>\s*Download Recent Trace\s*</button>',
        )
        self.assertNotIn('onclick="copyDecisionTrace(this)"', template)

    def test_24_hour_trace_download_uses_auth_ticket_and_native_download(self) -> None:
        template = TEMPLATE_PATH.read_text(encoding="utf-8")
        self.assertIn('onclick="download24HourTrace(this)"', template)
        self.assertIn('>24 Hour Trace</button>', template)
        action = template.split('async function download24HourTrace(btn)', 1)[1].split('function downloadLogs()', 1)[0]
        self.assertIn("addonApiUrl('api/decision_trace/24h/download-ticket')", action)
        self.assertIn("method: 'POST', headers: buildAuthHeaders()", action)
        self.assertIn('link.href = addonApiUrl(data.url)', action)
        self.assertIn('link.click()', action)
        self.assertNotIn('.blob(', action)
        self.assertNotIn('getUiApiKey()', action)

    def test_rendered_settings_are_real_unique_non_secret_config_keys(self) -> None:
        section_source = _config_section_source()
        keys = re.findall(r"\['([a-z0-9_]+)'\s*,", section_source)

        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(set(keys).issubset(Settings.model_fields))
        self.assertNotIn("ha_token", keys)
        self.assertNotIn("ui_api_key", keys)

    def test_dead_legacy_settings_are_not_advertised_in_the_ui(self) -> None:
        section_source = _config_section_source()
        dead_keys = {
            "automated_export_flag",
            "slow_charge_holdoff",
            "slow_charge_limit_kw",
            "export_hysteresis_percent",
            "sun_elevation_evening_threshold",
            "export_limit_value",
            "import_limit_value",
        }

        for key in dead_keys:
            with self.subTest(key=key):
                self.assertNotIn(f"['{key}'", section_source)
                self.assertIn(key, Settings.model_fields)

    def test_env_example_does_not_advertise_dead_legacy_settings(self) -> None:
        env_example = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")

        for env_key in (
            "AUTOMATED_EXPORT_FLAG",
            "SLOW_CHARGE_HOLDOFF",
            "SLOW_CHARGE_LIMIT_KW",
            "EXPORT_HYSTERESIS_PERCENT",
            "SUN_ELEVATION_EVENING_THRESHOLD",
        ):
            with self.subTest(env_key=env_key):
                self.assertNotRegex(env_example, rf"(?m)^{env_key}=")

    def test_price_spike_soc_copy_describes_actual_import_effect(self) -> None:
        section_source = _config_section_source()
        template = TEMPLATE_PATH.read_text(encoding="utf-8")

        self.assertIn("Price Spike Import Block SoC", section_source)
        self.assertIn("cheap-import eligibility while a price spike is active", template)
        self.assertIn("does not set an export floor", template)


if __name__ == "__main__":
    unittest.main()
