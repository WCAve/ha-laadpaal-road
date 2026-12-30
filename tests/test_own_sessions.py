"""Kans op plek en eigen sessies.  python -m unittest discover -s tests"""

import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from _load import load

own = load("own_sessions")

HOUR = datetime(2026, 12, 1, 12, tzinfo=UTC)


def row(state, minute=-60, **attributes):
    """Recorder-State vanaf `minute` minuten na HOUR."""
    when = HOUR + timedelta(minutes=minute)
    return SimpleNamespace(
        state=state, attributes=attributes, last_updated=when, last_changed=when
    )


def chance(*sockets, mine=()):
    """Kans op plek in HOUR; elke socket is een lijst rows."""
    return own.free_chance(dict(enumerate(sockets)), mine, [HOUR]).get(HOUR)


class FreeChance(unittest.TestCase):
    def test_only_vrij_counts_as_free(self):
        self.assertEqual(chance([row("Vrij")]), 1)
        for state in (
            "Bezet",
            "Geblokkeerd",
            "Buiten gebruik",
            "Niet beschikbaar",
            "Gereserveerd",
            "Gepland",
            "Verwijderd",
            "Onbekend",
        ):
            with self.subTest(state):
                self.assertEqual(chance([row(state)]), 0)

    def test_one_free_socket_is_enough(self):
        self.assertEqual(chance([row("Buiten gebruik")], [row("Vrij")]), 1)

    def test_part_of_the_hour(self):
        self.assertEqual(chance([row("Vrij"), row("Bezet", 45)]), 0.75)

    def test_no_value_without_enough_data(self):
        self.assertIsNone(chance())
        self.assertIsNone(chance([row("unavailable")]))
        self.assertIsNone(chance([row("Vrij", 40)]))
        # Onbekende minuten tellen niet mee, de rest wel.
        self.assertEqual(chance([row("unavailable"), row("Vrij", 20)]), 1)

    def test_own_session_counts_as_free(self):
        mine = [own.Interval(HOUR, HOUR + timedelta(minutes=30))]
        self.assertEqual(chance([row("Bezet")], mine=mine), 0.5)


class OwnSessions(unittest.TestCase):
    EVSES = [{"evseId": "NL*NUO*EALF*0075798*1"}, {"evseId": "NL*NUO*EALF*0075798*2"}]

    def test_match_socket(self):
        self.assertEqual(own.match_socket("ALF-0075798-2", self.EVSES), 1)
        self.assertIsNone(own.match_socket("ALF-0099999-1", self.EVSES))
        self.assertIsNone(own.match_socket("8-1", self.EVSES))  # te kort

    def test_whole_busy_period_is_mine(self):
        """Begin en eind komen van de socket, niet van de sessie-sensor."""
        sessions = [
            row("charging", 20, outlet_name="ALF-0075798-1"),
            row("idle", 25, outlet_name="ALF-0075798-1"),
        ]
        sockets = {
            0: [row("Vrij"), row("Bezet", 10), row("Vrij", 40)],
            1: [row("Bezet")],
        }
        mine = own.my_intervals(
            sessions, sockets, self.EVSES, HOUR + timedelta(hours=1)
        )
        self.assertEqual(
            mine,
            [own.Interval(HOUR + timedelta(minutes=10), HOUR + timedelta(minutes=40))],
        )
        self.assertEqual(own.hourly_fractions(mine, [HOUR]), {HOUR: 0.5})

    def test_corrected_mean_is_capped(self):
        self.assertEqual(own.corrected_mean(0.5, 0.25, 2), 0.75)
        self.assertEqual(own.corrected_mean(1.8, 1, 2), 2)


if __name__ == "__main__":
    unittest.main()
