"""Auto-apply rules, selection, preparation and the guarded send mode.

All vacancies are synthetic; the writer, form discovery and delivery are
replaced, so no model, employer or browser is contacted.
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from norway_job_agent import auto_apply, service
from norway_job_agent.storage import JobStore
from support import offline_collection


def setUpModule():
    offline_collection()


NATIVE_FORM = {"provider": "html", "source_url": "https://jobs.example.test/apply", "coverage": "complete",
               "delivery": {"form_index": 0}, "warnings": [],
               "fields": [{"id": "field:motivation", "label": "Why do you want this job?", "type": "textarea",
                           "required": True, "options": []}]}


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        service.initialize(self.data)
        self.ids = {}
        rows = (("ds", "Data Scientist", "Amsterdam, Netherlands", 92), ("ml", "Machine Learning Engineer", "Oslo, Norway", 81),
                ("sales", "Sales Manager", "Berlin, Germany", 95), ("low", "Data Scientist II", "Austin, TX", 40),
                ("senior", "Senior Data Scientist", "London, UK", 88))
        for key, title, location, _ in rows:
            self.ids[key] = service.import_vacancy(self.data, {
                "title": title, "company": f"Fixture {key}", "location": location, "description": "Python statistics",
                "source": "manual", "source_url": f"https://jobs.example.test/{key}"})[0]
        service.list_page(self.data)  # stores matches
        with JobStore(self.data / "vacancies.db") as store:
            for key, _, _, score in rows:
                store._connection.execute("UPDATE job_matches SET score = ?, track = 'target', track_rank = 3, mismatch = 0, "
                                          "excluded = 0 WHERE job_id = ?", (score, self.ids[key]))
            store._connection.commit()

    def rules(self, **changes):
        base = {"enabled": True, "min_score": 75, "posted_days": 0, "recommended_only": False, "experience": ["fits", "stretch", "above"]}
        return auto_apply.save_rules(self.data, {**base, **changes})


class RuleTests(Fixture):
    def test_defaults_are_safe(self):
        rules = auto_apply.read_rules(self.data)
        self.assertFalse(rules["enabled"])
        self.assertEqual(rules["mode"], "prepare")
        self.assertEqual(rules["stages"], ["new"])

    def test_invalid_rules_are_refused(self):
        for bad in ({"mode": "spam"}, {"min_score": 120}, {"countries": ["XX"]}, {"stages": []},
                    {"experience": ["junior"]}, {"unknown": 1}, {"max_sends_per_day": -1}):
            with self.subTest(rules=bad), self.assertRaises(ValueError):
                auto_apply.validate_rules(bad)

    def titles(self, **changes):
        return sorted(job["title"] for job in auto_apply.candidates(self.data, self.rules(**changes)))

    def test_score_title_and_company_filters(self):
        self.assertEqual(self.titles(), ["Data Scientist", "Machine Learning Engineer", "Sales Manager", "Senior Data Scientist"])
        self.assertEqual(self.titles(title_include=["Data Scientist"]), ["Data Scientist", "Senior Data Scientist"])
        self.assertEqual(self.titles(title_include=["Data Scientist"], title_exclude=["Senior"]), ["Data Scientist"])
        self.assertNotIn("Sales Manager", self.titles(companies_exclude=["fixture sales"]))
        self.assertEqual(self.titles(min_score=90), ["Data Scientist", "Sales Manager"])

    def test_region_filter_uses_europe_view(self):
        self.assertEqual(self.titles(countries=["EU"], title_exclude=["Sales"]),
                         ["Data Scientist", "Machine Learning Engineer", "Senior Data Scientist"])
        self.assertEqual(self.titles(countries=["NO"]), ["Machine Learning Engineer"])


class RunTests(Fixture):
    def run_auto(self, *, form=NATIVE_FORM, answer_status="draft", send_result=None):
        def letter(data_dir, job_id, persist=True, progress=None):
            return {"cover_letter": "Dear team", "id": 1}

        def discover(data_dir, job_id, manual=""):
            return {"form": form, "answers": [], "job_id": job_id}

        def prepare(data_dir, job_id, form, persist=True, progress=None):
            return {"form": form, "job_id": job_id, "answers": [
                {"field_id": field["id"], "label": field["label"], "answer": "Because" if answer_status == "draft" else "",
                 "selected_options": [], "status": answer_status} for field in form["fields"]]}
        sends = []

        def send(data_dir, job_id, application):
            sends.append(job_id)
            return send_result or {"status": "submitted_unconfirmed", "message": "sent"}
        with patch.object(service, "write_letter", side_effect=letter), \
                patch.object(service, "discover_application", side_effect=discover), \
                patch.object(service, "prepare_application", side_effect=prepare), \
                patch.object(auto_apply, "_send", side_effect=send):
            report = auto_apply.run(self.data)
        return report, sends

    def test_prepare_mode_never_sends_and_respects_the_run_limit(self):
        self.rules(max_per_run=2)
        report, sends = self.run_auto()
        self.assertEqual((report["selected"], report["prepared"], report["sent"]), (2, 2, 0))
        self.assertEqual(sends, [])
        queue = auto_apply.queue(self.data)
        self.assertEqual(queue["counts"], {"ready": 2})
        # Queued vacancies are not picked again.
        report, _ = self.run_auto()
        self.assertEqual(report["selected"], 2)
        self.assertEqual(auto_apply.queue(self.data)["counts"], {"ready": 4})

    def test_send_mode_sends_only_complete_native_forms_within_the_daily_limit(self):
        self.rules(mode="send", max_per_run=4, max_sends_per_day=1)
        report, sends = self.run_auto()
        self.assertEqual(len(sends), 1)
        counts = auto_apply.queue(self.data)["counts"]
        self.assertEqual(counts, {"sent": 1, "ready": 3})
        notes = [note for item in auto_apply.queue(self.data)["items"] for note in item["notes"]]
        self.assertIn("Not sent automatically: Today's sending limit is reached.", notes)

    def test_send_mode_leaves_applicant_systems_and_open_questions_to_you(self):
        self.rules(mode="send", max_per_run=1)
        _, sends = self.run_auto(form={**NATIVE_FORM, "provider": "greenhouse", "delivery": None})
        self.assertEqual(sends, [])
        self.rules(mode="send", max_per_run=1)
        _, sends = self.run_auto(answer_status="needs_input")
        self.assertEqual(sends, [])
        statuses = sorted(item["status"] for item in auto_apply.queue(self.data)["items"])
        self.assertEqual(statuses, ["needs_input", "ready"])

    def test_refresh_trigger_runs_only_when_switched_on(self):
        self.rules(enabled=False)
        self.assertTrue(auto_apply.run(self.data, trigger="refresh")["skipped"])

    def test_a_failed_preparation_is_recorded_and_retried_once(self):
        self.rules(max_per_run=5, title_include=["Machine Learning"])
        with patch.object(service, "write_letter", side_effect=RuntimeError("Ollama is not running")):
            auto_apply.run(self.data)
            auto_apply.run(self.data)
            third = auto_apply.run(self.data)
        item = auto_apply.queue(self.data)["items"][0]
        self.assertEqual((item["status"], item["attempts"]), ("failed", 2))
        self.assertIn("Ollama", item["error"])
        self.assertEqual(third["selected"], 0)

    def test_you_can_mark_sent_or_dismiss(self):
        self.rules(max_per_run=1)
        self.run_auto()
        job_id = auto_apply.queue(self.data)["items"][0]["job_id"]
        self.assertEqual(auto_apply.update_item(self.data, job_id, "dismissed")["status"], "dismissed")
        record = auto_apply.update_item(self.data, job_id, "sent")
        self.assertEqual(record["sent_by"], "you")
        # Your own sends do not use up the automatic daily limit.
        self.assertEqual(auto_apply.queue(self.data)["sent_today"], 0)
        with self.assertRaises(ValueError):
            auto_apply.update_item(self.data, job_id, "applied")

    def test_stage_is_never_changed(self):
        self.rules(max_per_run=5, mode="send")
        self.run_auto()
        stages = {service.get_vacancy(self.data, identifier)["status"] for identifier in self.ids.values()}
        self.assertEqual(stages, {"new"})


class SendableTests(unittest.TestCase):
    def test_reasons(self):
        complete = {"form": NATIVE_FORM, "answers": [{"field_id": "field:motivation", "status": "draft"}]}
        self.assertEqual(auto_apply._sendable(complete), "")
        self.assertIn("applicant system", auto_apply._sendable({**complete, "form": {**NATIVE_FORM, "provider": "greenhouse"}}))
        self.assertIn("your own answer", auto_apply._sendable({**complete, "answers": []}))
        upload = {**NATIVE_FORM, "fields": [{"id": "file:cv", "label": "CV", "type": "file", "required": True, "options": []}]}
        self.assertIn("file upload", auto_apply._sendable({"form": upload, "answers": []}))
        self.assertTrue(auto_apply._sendable(None))


if __name__ == "__main__":
    unittest.main()
