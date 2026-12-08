"""The Europe region: location reading, its combined view and its job sites.

All data is synthetic and every network call is replaced.
"""

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from norway_job_agent import employer_pack, market, service
from norway_job_agent.countries import COUNTRIES, REGION_MEMBERS, country_code, job_countries
from support import offline_collection


def setUpModule():
    offline_collection()


class EuropeLocationTests(unittest.TestCase):
    def test_european_places_belong_to_the_europe_region(self):
        for location in ("Amsterdam, Netherlands", "London", "London, United Kingdom", "Kraków, Poland",
                         "Zürich", "Remote - EU", "Dublin, County Dublin, Ireland", "Paris, Île-de-France, France"):
            with self.subTest(location=location):
                self.assertEqual(job_countries({"location": location}), ["EU"])

    def test_norway_germany_and_american_namesakes_keep_their_country(self):
        cases = {"Oslo": ["NO"], "Berlin, Germany": ["DE"], "Paris, TX": ["US"], "Dublin, OH": ["US"],
                 "Poland, OH": ["US"], "Berlin, Germany; London, UK": ["DE", "EU"],
                 "London, Ontario, Canada": [], "Sydney, Australia": []}
        for location, expected in cases.items():
            with self.subTest(location=location):
                self.assertEqual(job_countries({"location": location}), expected)

    def test_structured_iso_codes_but_not_free_text_words(self):
        self.assertEqual(country_code("NL"), "EU")
        self.assertEqual(country_code("GB"), "EU")
        self.assertEqual(country_code("DE"), "DE")
        # "IT" in an advert's location text is a word, not Italy.
        self.assertEqual(job_countries({"location": "IT Support, Seattle, WA"}), ["US"])

    def test_europe_is_a_selectable_region_including_norway_and_germany(self):
        self.assertEqual(COUNTRIES["EU"], "Europe")
        self.assertEqual(set(REGION_MEMBERS["EU"]), {"EU", "NO", "DE"})


class EuropeViewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        service.initialize(self.data)
        for key, location in (("nl", "Amsterdam, Netherlands"), ("no", "Oslo, Norway"), ("de", "Berlin, Germany"),
                              ("us", "Austin, TX"), ("ua", "Kyiv, Ukraine")):
            service.import_vacancy(self.data, {
                "title": f"Python Developer {key}", "company": f"Fixture {key}", "location": location,
                "description": "Python", "source": "manual", "source_url": f"https://jobs.example.test/{key}"})

    def locations(self, country):
        return sorted(job["location"] for job in service.list_page(self.data, country=country)["jobs"])

    def test_europe_lists_european_norwegian_and_german_jobs(self):
        self.assertEqual(self.locations("EU"), ["Amsterdam, Netherlands", "Berlin, Germany", "Oslo, Norway"])

    def test_single_countries_stay_separate(self):
        self.assertEqual(self.locations("NO"), ["Oslo, Norway"])
        self.assertEqual(self.locations("US"), ["Austin, TX"])


class JobicyTests(unittest.TestCase):
    def test_regions_become_countries_and_jobs_link_to_jobicy(self):
        items = [
            {"id": 1, "url": "https://jobicy.com/jobs/1-data-scientist", "jobTitle": "Data Scientist", "companyName": "Acme",
             "jobGeo": "UK", "jobType": ["Full-Time"], "jobDescription": "<p>Python</p>", "pubDate": "2026-12-01T10:00:00+00:00",
             "jobLevel": "Senior"},
            {"id": 2, "url": "https://jobicy.com/jobs/2-ml-engineer", "jobTitle": "ML Engineer", "companyName": "Beta",
             "jobGeo": "USA", "jobDescription": "PyTorch"},
            {"id": 3, "url": "https://jobicy.com/jobs/3-analyst", "jobTitle": "Analyst", "companyName": "Gamma",
             "jobGeo": "Anywhere", "jobExcerpt": "SQL"},
        ]
        with patch("norway_job_agent.market._json", return_value={"jobs": items}), patch("norway_job_agent.market.time.sleep"):
            jobs = market._jobicy(["Data Scientist"], "", 100)
        by_title = {job["title"]: job for job in jobs}
        self.assertEqual(len(jobs), 3)  # Each job once, though every request returned it.
        self.assertEqual(by_title["Data Scientist"]["countries"], ["EU"])
        self.assertEqual(by_title["ML Engineer"]["countries"], ["US"])
        self.assertEqual(set(by_title["Analyst"]["countries"]), set(COUNTRIES))
        self.assertEqual(by_title["Data Scientist"]["apply_url"], "https://jobicy.com/jobs/1-data-scientist")
        self.assertEqual(by_title["Data Scientist"]["raw_json"]["seniority"], "Senior")

    def test_new_job_sites_are_on_by_default_and_serve_europe(self):
        catalog = {site["id"]: site for site in market.provider_catalog()}
        for site in ("jobicy", "eu_employers", "arbeitnow", "linkedin"):
            with self.subTest(site=site):
                self.assertIn("EU", catalog[site]["countries"])
        self.assertFalse(market.PROVIDERS["jobicy"].opt_in or market.PROVIDERS["eu_employers"].opt_in)
        self.assertIn("eu_employers", market.REFRESH_ONLY)


class EuropeanEmployerPackTests(unittest.TestCase):
    def test_every_built_in_european_board_is_valid_and_unique(self):
        entries = employer_pack.boards("eu_employers")
        self.assertGreaterEqual(len(entries), 50)
        keys = [employer_pack.source_key(entry) for entry in entries]
        self.assertEqual(len(keys), len(set(keys)))
        us = {employer_pack.source_key(entry) for entry in employer_pack.boards()}
        self.assertFalse(us & set(keys), "A board belongs to one pack only.")
        for entry in entries:
            self.assertIn(entry["type"], {"greenhouse", "lever", "ashby"})


GREENHOUSE = {"type": "greenhouse", "board": "acme", "name": "Acme"}
WORKDAY_A = {"type": "workday", "url": "https://a.wd5.myworkdayjobs.com/en-US/External", "name": "A"}
WORKDAY_B = {"type": "workday", "url": "https://b.wd5.myworkdayjobs.com/en-US/External", "name": "B"}


class WorkdayBackoffTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("norway_job_agent.employer_pack.boards", return_value=[GREENHOUSE, WORKDAY_A, WORKDAY_B])
        patcher.start()
        self.addCleanup(patcher.stop)
        self.calls = []

    def fetch(self, source):
        self.calls.append(source)
        if source["type"] == "workday":
            return {"result": {"source": source, "ok": False, "error": "The source is rate limiting requests; try again later."},
                    "jobs": None, "snapshot": None, "kind": None}
        job = {"title": "Data Scientist", "company": "Acme", "location": "London, UK", "description": "Python",
               "source": "greenhouse", "source_id": "acme:1", "source_url": "https://jobs.example/1",
               "apply_url": "https://jobs.example/1", "employment_type": "", "published_at": "", "deadline": ""}
        return {"result": {"source": source, "fetched": 1}, "jobs": [job], "snapshot": ("acme:", ["acme:1"]),
                "kind": "greenhouse"}

    def run_pack(self, state):
        with patch("norway_job_agent.collection.fetch_source", side_effect=self.fetch), \
                patch.object(employer_pack, "WORKERS", 1):
            return market.search_provider("us_employers", ["Data Scientist"], "", state=state)

    def test_a_refusal_pauses_workday_instead_of_failing_every_board(self):
        state = {}
        run = self.run_pack(state)
        self.assertEqual(run.errors, [])
        self.assertIn("Workday asked the app to slow down", run.summary)
        self.assertIn(employer_pack.WORKDAY_COOLDOWN_KEY, state)
        # The first refusal stops further Workday requests in this run.
        self.assertEqual(sum(call["type"] == "workday" for call in self.calls), 1)
        self.assertEqual([job["countries"] for job in run.jobs], [["EU"]])

    def test_during_the_pause_workday_is_not_asked(self):
        state = {employer_pack.WORKDAY_COOLDOWN_KEY: (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()}
        run = self.run_pack(state)
        self.assertFalse([call for call in self.calls if call["type"] == "workday"])
        self.assertIn("2 Workday boards wait", run.summary)


if __name__ == "__main__":
    unittest.main()
