import csv
import io
import json
import time
import unittest

from helpers import Base, small_survey
from kuralpulse.service import ServiceError, normalize_lang, normalize_phone
from kuralpulse import survey as sv


class Phones(unittest.TestCase):
    def test_indian_formats(self):
        for raw in ("9876543210", "98765 43210", "09876543210", "919876543210", "+91-98765-43210", "0091 9876543210"):
            self.assertEqual(normalize_phone(raw), "+919876543210", raw)

    def test_rejects_bad(self):
        for raw in ("", "12345", "abc", "5876543210", "+91 12"):
            with self.assertRaises(ValueError, msg=raw):
                normalize_phone(raw)

    def test_international_kept(self):
        self.assertEqual(normalize_phone("+14155550123"), "+14155550123")

    def test_languages(self):
        self.assertEqual(normalize_lang("Tamil"), "ta")
        self.assertEqual(normalize_lang("ta-IN"), "ta")
        self.assertEqual(normalize_lang("HINDI"), "hi")
        self.assertIsNone(normalize_lang("klingon"))


class SurveyValidation(unittest.TestCase):
    def test_errors_are_collected(self):
        bad = {"title": "", "languages": ["xx"], "questions": [{"type": "rating", "scale_max": 12, "text": "x"},
                                                              {"id": "a", "type": "choice", "text": "y", "options": ["only one"]}]}
        with self.assertRaises(sv.ValidationError) as cm:
            sv.validate_survey(bad)
        self.assertGreaterEqual(len(cm.exception.errors), 4)

    def test_branch_must_go_forward_to_known_question(self):
        s = small_survey()
        s["questions"][2]["branch"] = [{"goto": "q1"}]
        with self.assertRaises(sv.ValidationError):
            sv.validate_survey(s)
        s["questions"][2]["branch"] = [{"goto": "nope"}]
        with self.assertRaises(sv.ValidationError):
            sv.validate_survey(s)

    def test_missing_translation_warns(self):
        s = small_survey()
        s["questions"][0]["text"] = {"en": "Rate us"}
        _, warnings = sv.validate_survey(s)
        self.assertTrue(any("no text for ta" in w for w in warnings))

    def test_string_text_accepted(self):
        s = small_survey(languages=["en"])
        s["questions"] = [{"type": "yesno", "text": "Fine?"}]
        norm, _ = sv.validate_survey(s)
        self.assertEqual(norm["questions"][0]["text"], {"en": "Fine?"})


class Campaigns(Base):
    def test_csv_import_reports_row_errors_and_duplicates(self):
        csv_text = ("phone,name,language,whatsapp\n"
                    "9876543210,Asha,Tamil,yes\n"
                    "98765 43210,Dup,Tamil,no\n"
                    "12345,Bad,en,no\n"
                    "9123456780,Raj,Klingon,no\n"
                    "9123456781,Mina,Hindi,no\n"
                    "9123456782,Ok,English,\n")
        cid, res = self.make_campaign(csv_text=csv_text)
        self.assertEqual(res["added"], 2)
        self.assertEqual(res["duplicates"], 1)
        self.assertEqual(res["error_count"], 3)  # bad number, unknown language, Hindi not enabled
        errs = " ".join(e["error"] for e in res["errors"])
        self.assertIn("Klingon", errs)
        self.assertIn("not enabled", errs)

    def test_csv_needs_phone_column(self):
        s = self.svc.create_survey(small_survey())
        c = self.svc.create_campaign({"survey_id": s["id"], "name": "x"})
        with self.assertRaises(ServiceError):
            self.svc.import_respondents(c["id"], "name,language\nAsha,en\n")

    def test_cannot_launch_empty_or_twice(self):
        s = self.svc.create_survey(small_survey())
        c = self.svc.create_campaign({"survey_id": s["id"], "name": "x"})
        with self.assertRaises(ServiceError):
            self.svc.launch(c["id"])
        self.svc.import_respondents(c["id"], "phone\n9876543210\n")
        self.svc.launch(c["id"])
        with self.assertRaises(ServiceError):
            self.svc.launch(c["id"])

    def test_no_answer_retries_then_fails_after_limit(self):
        cid, _ = self.make_campaign(max_attempts=2, retry_gap_minutes=60, ring_timeout_s=10)
        self.svc.launch(cid)
        for attempt in (1, 2):
            self.db.execute("UPDATE respondents SET next_attempt_at=0 WHERE status='pending'")
            self.assertEqual(self.svc.tick(), 1)
            call = self.svc.ringing_calls()[0]
            self.assertEqual(call["attempt_no"], attempt)
            self.db.execute("UPDATE calls SET created_at=created_at-100 WHERE id=?", (call["id"],))
            self.svc.tick()  # sweeps the unanswered call
            self.assertEqual(self.svc.get_call(call["id"])["status"], "no_answer")
        r = self.db.one("SELECT * FROM respondents")
        self.assertEqual((r["status"], r["attempts"], r["last_outcome"]), ("failed", 2, "no_answer"))
        self.assertEqual(self.db.one("SELECT status FROM campaigns")["status"], "completed")

    def test_retry_gap_is_respected(self):
        cid, _ = self.make_campaign(max_attempts=3, retry_gap_minutes=60, ring_timeout_s=10)
        self.svc.launch(cid)
        self.svc.tick()
        call = self.svc.ringing_calls()[0]
        self.db.execute("UPDATE calls SET created_at=created_at-100 WHERE id=?", (call["id"],))
        self.svc.tick()
        r = self.db.one("SELECT * FROM respondents")
        self.assertEqual(r["status"], "pending")
        self.assertGreater(r["next_attempt_at"], time.time() + 3000)
        self.assertEqual(self.svc.tick(), 0)  # not due yet

    def test_concurrency_limit(self):
        rows = "phone\n" + "\n".join(f"98765432{n:02d}" for n in range(10)) + "\n"
        cid, res = self.make_campaign(csv_text=rows, concurrency=3)
        self.assertEqual(res["added"], 10)
        self.svc.launch(cid)
        self.assertEqual(self.svc.tick(), 3)
        self.assertEqual(self.svc.tick(), 0)
        self.assertEqual(len(self.svc.ringing_calls()), 3)

    def test_pause_stops_placing_calls_and_cancel_ends_ringing(self):
        rows = "phone\n" + "\n".join(f"98765432{n:02d}" for n in range(4)) + "\n"
        cid, _ = self.make_campaign(csv_text=rows, concurrency=2)
        self.svc.launch(cid)
        self.svc.tick()
        self.svc.pause(cid)
        for c in self.svc.ringing_calls():
            self.svc.answer_call(c["id"]); self.svc.hangup(c["id"])
        self.assertEqual(self.svc.tick(), 0)
        self.svc.launch(cid)  # resume
        self.assertGreater(self.svc.tick(), 0)
        self.svc.cancel(cid)
        self.assertEqual(self.svc.ringing_calls(), [])
        self.assertEqual(self.svc.get_campaign(cid)["status"], "cancelled")

    def test_idle_in_progress_call_is_dropped(self):
        cid, _ = self.make_campaign(retry_gap_minutes=0)
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.db.execute("UPDATE calls SET last_activity=last_activity-1000 WHERE id=?", (call,))
        self.svc.tick()
        self.assertEqual(self.svc.get_call(call)["status"], "dropped")

    def test_calling_window(self):
        cid, _ = self.make_campaign(window_start="00:00", window_end="00:01")
        self.svc.launch(cid)
        self.svc._local_now = lambda: __import__("datetime").datetime(2026, 1, 1, 15, 0)
        self.assertEqual(self.svc.tick(), 0)
        self.svc._local_now = lambda: __import__("datetime").datetime(2026, 1, 1, 0, 0, 30)
        self.assertEqual(self.svc.tick(), 1)


class ReportsAndExports(Base):
    def complete(self, call, rating_key="4"):
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.speech({"4": "four", "1": "one"}[rating_key], 0.9 if rating_key == "4" else 0.7))
        self.svc.call_event(call, self.key("1"))
        if rating_key == "1":
            self.svc.call_event(call, {"type": "speech", "text": "too slow", "confidence": 0.8})
            self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("1")); self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("2")); t = self.svc.call_event(call, self.key("1"))
        self.assertEqual(t.end, "completed")

    def test_metrics_and_exports(self):
        rows = "phone,name,language,whatsapp\n9876543210,A,en,yes\n9876543211,B,en,no\n9876543212,C,en,no\n"
        cid, _ = self.make_campaign(csv_text=rows, concurrency=3)
        self.svc.launch(cid)
        self.svc.tick()
        calls = [c["id"] for c in self.svc.ringing_calls()]
        self.assertEqual(len(calls), 3)
        self.complete(calls[0], "4")
        self.complete(calls[1], "1")
        self.svc.answer_call(calls[2]); self.svc.call_event(calls[2], self.key("2"))  # declined
        m = self.svc.metrics(cid)
        self.assertEqual((m["calls"]["placed"], m["calls"]["answered"], m["calls"]["completed"], m["calls"]["declined"]), (3, 3, 2, 1))
        self.assertAlmostEqual(m["rates"]["completion_rate"], 0.667, places=2)
        self.assertEqual(m["input"]["voice"] + m["input"]["keypad"], m["quality"]["answers"])
        q1 = next(q for q in m["questions"] if q["id"] == "q1")
        self.assertEqual(q1["distribution"]["4"], 1)
        self.assertEqual(q1["distribution"]["1"], 1)
        self.assertEqual(q1["mean"], 2.5)
        self.assertEqual(q1["low_confidence"], 1)  # the 0.7-confidence "one" was accepted but flagged
        q4 = next(q for q in m["questions"] if q["id"] == "q4")
        self.assertEqual(q4["distribution"], {"Price": 0, "Quality": 2})
        listing = self.svc.respondent_list(cid, low_only=True)
        self.assertEqual(listing["total"], 1)

        wide = list(csv.DictReader(io.StringIO(self.svc.export_csv(cid, "wide"))))
        self.assertEqual(len(wide), 3)
        self.assertEqual(wide[0]["q1_value"], "4")
        self.assertEqual(wide[1]["q2_transcript"], "too slow")
        long_rows = list(csv.DictReader(io.StringIO(self.svc.export_csv(cid, "long"))))
        self.assertTrue(all(r["input_method"] in ("voice", "dtmf") for r in long_rows))
        data = self.svc.export_json(cid)
        self.assertEqual(len(data["respondents"]), 3)
        json.dumps(data, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
