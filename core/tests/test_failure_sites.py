"""Desktop v1.1.6 K27: failures name a fixed code and the Stella function that raised."""
from __future__ import annotations

import unittest

from stella.proactive.failures import error_site, safe_error_code


def _inner():
    raise ValueError("Invalid isoformat string: '2026-11-30 private text'")


class FailureSiteTest(unittest.TestCase):
    def test_site_is_code_location_only(self):
        try:
            _inner()
        except ValueError as exc:
            site, code = error_site(exc), safe_error_code(exc)
        self.assertEqual(code, "ValueError")
        self.assertEqual(site, "external")  # this test module is not part of the stella package
        from stella.proactive.temporal import day_window
        try:
            day_window("not a datetime", "Asia/Shanghai")
        except Exception as exc:
            site = error_site(exc)
        self.assertTrue(site.startswith("proactive.temporal."), site)
        self.assertNotIn("private", site)


if __name__ == "__main__":
    unittest.main()
