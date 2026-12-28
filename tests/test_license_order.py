"""The license checks answer license_expired first once the end date has passed."""

import unittest
from datetime import date, timedelta

from fastapi import HTTPException

from cloudon_admin_integration.dependencies import _validate_entitlement_record


class _Request:
    def __init__(self):
        self.state = type("State", (), {})()


class _Settings:
    license_extension_days = 0
    require_module_params = False
    license_expiry_warning_days = 10


def _day(offset: int) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


def _reason(record, cfg=None):
    try:
        _validate_entitlement_record(_Request(), record, cfg or _Settings())
    except HTTPException as exc:
        return exc.detail["reason"]
    return None


class LicenseOrderTests(unittest.TestCase):
    def test_an_expired_license_the_panel_marks_not_running_answers_expired(self):
        # What the panel sends once a license is past its end date.
        self.assertEqual(_reason({"is_running": False, "license_to_date": _day(-10)}), "license_expired")

    def test_an_expired_running_license_answers_expired(self):
        self.assertEqual(_reason({"is_running": True, "license_to_date": _day(-10)}), "license_expired")

    def test_a_stopped_license_within_its_dates_answers_not_running(self):
        self.assertEqual(_reason({"is_running": False, "license_to_date": _day(30)}), "license_not_running")

    def test_a_stopped_license_with_no_end_date_still_answers_not_running(self):
        self.assertEqual(_reason({"is_running": False}), "license_not_running")

    def test_a_running_license_with_no_end_date_answers_expired_as_before(self):
        self.assertEqual(_reason({"is_running": True}), "license_expired")

    def test_the_grace_days_still_apply(self):
        class Grace(_Settings):
            license_extension_days = 5

        # Within the grace days the expiry check passes, so the running flag decides.
        self.assertIsNone(_reason({"is_running": True, "license_to_date": _day(-3)}, Grace()))
        self.assertEqual(_reason({"is_running": False, "license_to_date": _day(-3)}, Grace()), "license_not_running")
        self.assertEqual(_reason({"is_running": False, "license_to_date": _day(-10)}, Grace()), "license_expired")

    def test_a_current_running_license_passes(self):
        self.assertIsNone(_reason({"is_running": True, "license_to_date": _day(30)}))


if __name__ == "__main__":
    unittest.main()
