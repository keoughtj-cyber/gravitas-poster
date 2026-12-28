"""Checks for the daily pick and the carousel. Sends nothing.  python -m unittest"""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ig_design
import post_daily

DAY = dt.date(2027, 1, 10)
AREAS = post_daily.AREA_ORDER
ROWS = [{"id": f"P-{n:03}", "practice": f"Practice {n}.", "why": "It works.",
         "pillar": post_daily.PILLARS[n % 3], "area": AREAS[n % 5]} for n in range(150)]


class Schedule(unittest.TestCase):
    def test_link_comes_from_the_library_link(self):
        env = {"LIBRARY_CSV_URL": "https://example.com/pub?gid=5&single=true&output=csv", "SCHEDULE_CSV_URL": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(post_daily.schedule_url(),
                             "https://example.com/pub?gid=900010&single=true&output=csv")

    def test_parse(self):
        text = "date,practice_id\r\n2027-01-10,P-004\r\nnot a date,P-005\r\n2027-01-11,\r\n"
        self.assertEqual(post_daily.parse_schedule(text), {DAY: "P-004"})

    def test_a_web_page_is_not_a_schedule(self):
        with self.assertRaises(ValueError):
            post_daily.parse_schedule("<!DOCTYPE html><title>Sign in</title>")

    def test_unreadable_schedule_is_empty(self):
        env = {"LIBRARY_CSV_URL": "", "SCHEDULE_CSV_URL": "", "SCHEDULE_CSV_PATH": "/does/not/exist"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(post_daily.load_schedule(wait=0), {})


class BasePick(unittest.TestCase):
    def test_scheduled_practice(self):
        practice, _, picked_by = post_daily.pick_base(ROWS, DAY, {DAY: "P-004"})
        self.assertEqual((practice["id"], picked_by), ("P-004", "schedule"))

    def test_old_rule_when_the_date_or_practice_is_missing(self):
        rule = post_daily.pick_base_by_rule(ROWS, DAY)[0]
        for schedule in ({}, {DAY + dt.timedelta(1): "P-004"}, {DAY: "GONE"}):
            practice, _, picked_by = post_daily.pick_base(ROWS, DAY, schedule)
            self.assertEqual((practice, picked_by), (rule, "rule"))


class Repeats(unittest.TestCase):
    def test_skips_recent_and_upcoming(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(post_daily, "CARDS", Path(tmp)):
            first = {s["key"]: s["practice"]["id"] for s in post_daily.day_slots(ROWS, DAY, {})[0]}
            card = {"slots": [{"practice": {"id": first["reel"]}}]}
            (Path(tmp) / f"{DAY - dt.timedelta(days=3)}.json").write_text(json.dumps(card))
            schedule = {DAY + dt.timedelta(days=5): first["carousel"]}
            again = {s["key"]: s["practice"]["id"] for s in post_daily.day_slots(ROWS, DAY, schedule)[0]}
        self.assertNotEqual(again["reel"], first["reel"])
        self.assertNotEqual(again["carousel"], first["carousel"])

    def test_still_picks_when_everything_is_recent(self):
        everything = {r["id"] for r in ROWS}
        self.assertIsNotNone(post_daily.pick_area(ROWS, DAY, AREAS[0], "Respect", everything))


class Carousel(unittest.TestCase):
    def slides(self, **extra):
        return len(ig_design.carousel({**ROWS[0], **extra}, DAY))

    def test_slide_counts(self):
        self.assertEqual(self.slides(concept="Start tiny", source="Fogg 2019"), 3)
        self.assertEqual(self.slides(concept="Start tiny", source=""), 3)
        self.assertEqual(self.slides(concept="", source=""), 2)
        self.assertEqual(self.slides(), 2)  # not in ig_extra.csv either


if __name__ == "__main__":
    unittest.main()
