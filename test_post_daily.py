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

    def test_other_pillars_before_a_repeat(self):
        near = {r["id"]: 5 for r in ROWS if r["area"] == AREAS[0] and r["pillar"] == "Respect"}
        pick = post_daily.pick_area(ROWS, DAY, AREAS[0], "Respect", near)
        self.assertEqual(pick["area"], AREAS[0])
        self.assertNotIn(pick["id"], near)

    def test_furthest_use_when_everything_is_near(self):
        near = {r["id"]: 3 for r in ROWS}
        near["P-010"] = 40
        self.assertEqual(post_daily.pick_area(ROWS, DAY, AREAS[0], "Respect", near)["id"], "P-010")


class DayAhead(unittest.TestCase):
    """Whole runs against a pretend Buffer."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sent, self.drawn, self.fail = [], [], set()
        env = {"POST_DATE": "", "REDO": "", "ONLY_SLOTS": "", "IMAGE_BASE_URL": "https://example.com"}
        for patch in (
            mock.patch.dict(os.environ, env),
            mock.patch.multiple(
                post_daily, CARDS=self.root / "cards", POSTED=self.root / "posted", DAYS_AHEAD=1,
                load_library=lambda: ROWS, load_schedule=lambda: {}, render_day=self.draw, wait_for_url=lambda url: None,
                buffer_channels=lambda: [{"id": "1", "name": "gravitas_ccr", "service": "instagram"}],
                create_post=self.send),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def draw(self, rows, schedule, day):
        self.drawn.append(str(day))
        slots = [{"key": k, "offset_hours": 0, "image": f"{day}-{k}.jpg", "captions": {"_default": f"{day} {k}"}}
                 for k in ("base", "carousel")]
        (self.root / "cards").mkdir(exist_ok=True)
        (self.root / "cards" / f"{day}.json").write_text(json.dumps({"slots": slots}))

    def send(self, channel, text, *rest):
        if text in self.fail:
            raise RuntimeError("Buffer said no")
        self.sent.append(text)
        return {"id": f"post-{len(self.sent)}"}

    def run_on(self, day, **env):
        self.sent, self.drawn = [], []
        with mock.patch.dict(os.environ, {"RUN_DATE": day, **env}):
            post_daily.cmd_render()
            post_daily.cmd_publish()
        return self.sent

    def test_first_run_then_one_day_at_a_time(self):
        self.assertEqual(self.run_on("2027-01-10"), [
            "2027-01-10 base", "2027-01-10 carousel", "2027-01-11 base", "2027-01-11 carousel"])
        self.assertEqual(self.run_on("2027-01-10"), [])
        self.assertEqual(self.run_on("2027-01-11"), ["2027-01-12 base", "2027-01-12 carousel"])
        self.assertEqual(self.drawn, ["2027-01-12"])

    def test_switching_over_after_today_was_posted_the_old_way(self):
        with mock.patch.object(post_daily, "DAYS_AHEAD", 0):
            self.run_on("2027-01-10")
        self.assertEqual(self.run_on("2027-01-10"), ["2027-01-11 base", "2027-01-11 carousel"])

    def test_a_skipped_run_costs_no_day(self):
        self.run_on("2027-01-10")
        self.assertEqual(self.run_on("2027-01-12"), [
            "2027-01-12 base", "2027-01-12 carousel", "2027-01-13 base", "2027-01-13 carousel"])

    def test_a_failed_post_is_tried_again_without_redrawing(self):
        self.fail = {"2027-01-11 carousel"}
        with self.assertRaises(SystemExit):
            self.run_on("2027-01-10")
        self.fail = set()
        self.assertEqual(self.run_on("2027-01-11")[0], "2027-01-11 carousel")
        self.assertEqual(self.drawn, ["2027-01-12"])

    def test_a_manual_date_posts_only_that_date(self):
        self.assertEqual(self.run_on("2027-01-10", POST_DATE="2027-01-20"), ["2027-01-20 base", "2027-01-20 carousel"])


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
