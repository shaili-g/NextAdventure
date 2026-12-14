"""Workday scanning: paging, search terms, pacing and what happens when it refuses.

Run from the project folder: python3 -m unittest discover tests
No network: scan.get is replaced by a fake Workday. No user files: main() runs in a temp folder.
"""
import contextlib
import csv
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".claude/skills/job-search/scripts"))
import scan  # noqa: E402

REFUSED = RuntimeError("curl: (22) The requested URL returned error: 429")
CFG = {"title_include": ["product manager"], "title_exclude": [], "location_home": ["boston"],
       "location_remote_ok": ["remote", "united states"], "location_block": ["london"]}


class FakeWorkday:
    """Answers like Workday: 20 jobs a page, and the total only on the first page."""

    def __init__(self, jobs=45, title="Product Manager", location="Boston, MA", posted="Posted Today",
                 refuse_after=None, refuse_tenants=()):
        self.jobs, self.title, self.location, self.posted = jobs, title, location, posted
        self.refuse_after, self.refuse_tenants = refuse_after, refuse_tenants
        self.searches, self.details = [], []

    def __call__(self, url, data=None, raw=False):
        if "myworkdayjobs.com" not in url:
            raise RuntimeError("offline")
        tenant = url.split("//")[1].split(".")[0]
        calls = len(self.searches) + len(self.details)
        if tenant in self.refuse_tenants or (self.refuse_after is not None and calls >= self.refuse_after):
            self.searches.append((tenant, "refused"))
            raise REFUSED
        if data is None:
            self.details.append(url)
            return {"jobPostingInfo": {"location": "London", "additionalLocations": ["Boston, MA"]}}
        self.searches.append((tenant, data["searchText"], data["offset"]))
        start = data["offset"]
        return {"total": self.jobs if start == 0 else 0,
                "jobPostings": [{"title": f"{self.title} {i}", "locationsText": self.location,
                                 "externalPath": f"/job/{tenant}-{i}", "postedOn": self.posted}
                                for i in range(start, min(start + 20, self.jobs))]}


class WorkdayCase(unittest.TestCase):
    def setUp(self):
        scan.workday_state.update(last=0.0, start=None, blocked=set())
        scan.notes.clear()
        self.sleeps = []
        self.patch(scan.time, "sleep", self.sleeps.append)

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self.addCleanup(p.stop)

    def workday(self, **kw):
        fake = FakeWorkday(**kw)
        self.patch(scan, "get", fake)
        return fake


class Paging(WorkdayCase):
    def test_reads_every_page_when_only_the_first_gives_the_total(self):
        self.workday(jobs=139)
        self.assertEqual(len(scan.workday("Acme", "acme|wd1|jobs", CFG)), 139)

    def test_reports_a_board_too_big_to_read_in_full(self):
        self.workday(jobs=1000)
        self.assertEqual(len(scan.workday("Acme", "acme|wd1|jobs", CFG)), 400)
        self.assertIn("first 400 of 1000", scan.notes[0])


class SearchTerms(WorkdayCase):
    def terms(self, **cfg):
        fake = self.workday(jobs=5)
        scan.workday("Acme", "acme|wd1|jobs", {**CFG, **cfg})
        return [s[1] for s in fake.searches]

    def test_uses_the_users_own_terms(self):
        self.assertEqual(self.terms(workday_terms=["_a note", "registered nurse", "nurse manager"]),
                         ["registered nurse", "nurse manager"])

    def test_falls_back_to_the_users_titles(self):
        self.assertEqual(self.terms(title_include=["a", "b", "c", "d"]), ["a", "b", "c"])

    def test_a_job_found_by_two_terms_counts_once(self):
        self.workday(jobs=5)
        self.assertEqual(len(scan.workday("Acme", "acme|wd1|jobs", {**CFG, "workday_terms": ["x", "y"]})), 5)


class PacingAndRefusals(WorkdayCase):
    def test_pauses_between_requests(self):
        self.workday(jobs=45)  # 3 pages
        scan.workday("Acme", "acme|wd1|jobs", CFG)
        self.assertEqual(len([s for s in self.sleeps if s > scan.WORKDAY_PAUSE - 1]), 2)

    def test_stops_asking_a_server_group_that_refused(self):
        fake = self.workday(refuse_tenants=("acme",))
        for board in ("acme|wd5|jobs", "beta|wd5|jobs"):
            with self.assertRaises(scan.WorkdayStop):
                scan.workday("X", board, CFG)
        self.assertEqual(fake.searches, [("acme", "refused")])  # one request, no retry, beta never asked
        self.assertEqual(len(scan.workday("Other", "other|wd1|jobs", CFG)), 45)

    def test_keeps_what_it_read_before_a_refusal_and_says_so(self):
        self.workday(jobs=100, refuse_after=2)
        self.assertEqual(len(scan.workday("Acme", "acme|wd1|jobs", CFG)), 40)
        self.assertIn("only 40 postings read", scan.notes[0])

    def test_stops_when_time_runs_out(self):
        fake = self.workday()
        scan.workday_state["start"] = scan.time.monotonic() - scan.WORKDAY_MAX_SECONDS - 1
        with self.assertRaises(scan.WorkdayStop):
            scan.workday("Acme", "acme|wd1|jobs", CFG)
        self.assertEqual(fake.searches, [])


class WholeScan(WorkdayCase):
    def run_scan(self, boards):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        with (root / "targets.csv").open("w", newline="") as f:
            csv.writer(f).writerows([["Company", "ATS", "Board"]] + [[b.split("|")[0], "workday", b] for b in boards])
        (root / "config.json").write_text(json.dumps(CFG))
        for name, file in (("TARGETS", "targets.csv"), ("CONFIG", "config.json"),
                           ("HISTORY", "history.tsv"), ("TRACKER", "tracker.csv")):
            self.patch(scan, name, root / file)
        self.patch(scan, "SOURCES", {})
        self.patch(sys, "argv", ["scan.py"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            scan.main()
        return json.loads(out.getvalue())

    def test_looks_up_cities_only_for_matching_titles(self):
        fake = self.workday(jobs=3, location="2 Locations")
        result = self.run_scan(["acme|wd1|jobs"])
        self.assertEqual(len(fake.details), 3)
        self.assertEqual({j["location"] for j in result["new"]}, {"London; Boston, MA"})

    def test_no_lookups_for_other_titles(self):
        fake = self.workday(jobs=3, location="2 Locations", title="Accountant")
        self.assertEqual(self.run_scan(["acme|wd1|jobs"])["new"], [])
        self.assertEqual(fake.details, [])

    def test_month_old_postings_are_not_new(self):
        self.workday(jobs=3, posted="Posted 30+ Days Ago")
        result = self.run_scan(["acme|wd1|jobs"])
        self.assertEqual((result["new"], result["counts"]["skipped_old"]), ([], 3))

    def test_refused_companies_are_reported(self):
        self.workday(refuse_tenants=("acme", "beta"))
        errors = " ".join(self.run_scan(["acme|wd5|jobs", "beta|wd5|jobs"])["errors"])
        self.assertIn("acme", errors)
        self.assertIn("beta", errors)


if __name__ == "__main__":
    unittest.main()
