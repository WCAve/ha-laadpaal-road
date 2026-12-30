"""Tarieven uitlezen.  python -m unittest discover -s tests"""

import unittest
from datetime import UTC, datetime

from _load import load

tariff = load("tariff")

NOON = datetime(2026, 12, 1, 11, tzinfo=UTC)  # dinsdag 12:00 in Amsterdam
NIGHT = datetime(2026, 12, 1, 23, tzinfo=UTC)  # 00:00 in Amsterdam


def element(restrictions=None, **prices):
    """Eén tarief-element; prijzen excl. 21% btw."""
    return {
        "priceComponents": [
            {"type": kind, "price": price, "vat": 21} for kind, price in prices.items()
        ],
        "restrictions": restrictions,
    }


def location(*elements):
    return {
        "timezone": "Europe/Amsterdam",
        "evses": [{"connectors": [{"tariff": {"elements": list(elements)}}]}],
    }


class Evaluate(unittest.TestCase):
    def test_energy_and_start_fee_include_vat(self):
        now = tariff.evaluate(location(element(ENERGY=0.5, FLAT=1)), NOON)
        self.assertEqual((now.energy, now.start_fee), (0.605, 1.21))
        self.assertIsNone(now.blocking_fee)

    def test_night_price_across_midnight(self):
        data = location(
            element({"startTime": "23:00", "endTime": "07:00"}, ENERGY=0.1),
            element(ENERGY=1),
        )
        self.assertEqual(tariff.evaluate(data, NOON).energy, 1.21)
        self.assertEqual(tariff.evaluate(data, NIGHT).energy, 0.121)

    def test_start_date_and_weekday(self):
        data = location(
            element({"startDate": "2026-12-02"}, ENERGY=3),
            element({"dayOfWeek": ["MONDAY"]}, ENERGY=2),
            element(ENERGY=1),
        )
        self.assertEqual(tariff.evaluate(data, NOON).energy, 1.21)

    def test_blocking_fee_after_five_hours(self):
        data = location(
            element(ENERGY=0.5),
            element(
                {"minDuration": 18000, "startTime": "07:00", "endTime": "23:00"},
                TIME=2.479339,
                PARKING_TIME=2.479339,
            ),
        )
        now = tariff.evaluate(data, NOON)
        self.assertEqual(now.blocking_fee.text, "na 5 u €3,00/u (07:00–23:00)")
        self.assertEqual(now.time_fee_at_start, 0)

    def test_blocking_fee_dates(self):
        data = location(
            element({"endDate": "2026-01-01"}, TIME=1),
            element({"startDate": "2027-06-01"}, TIME=9),
            element({"minDuration": 18000}, TIME=2),
        )
        self.assertEqual(
            tariff.evaluate(data, NOON).blocking_fee.text, "na 5 u €2,42/u"
        )

    def test_no_tariff(self):
        for data in (None, {}, {"evses": []}, location()):
            self.assertIsNone(tariff.evaluate(data, NOON).energy)


class Describe(unittest.TestCase):
    def test_day_night_switch_is_not_a_change(self):
        data = location(
            element({"startTime": "23:00", "endTime": "07:00"}, ENERGY=0.1),
            element(ENERGY=1),
        )
        rates = tariff.location_tariff(data)
        day = tariff.describe(data, rates, NOON)
        self.assertEqual(day["prijs"], "€0,12–€1,21/kWh")
        self.assertEqual(day, tariff.describe(data, rates, NIGHT))


if __name__ == "__main__":
    unittest.main()
