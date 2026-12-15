import unittest

from helpers import Base, small_survey
from kuralpulse import i18n


class EngineFlow(Base):
    def test_happy_path_voice_and_keypad(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        t = self.svc.answer_call(call)
        self.assertIn("press 1", self.say_text(t))
        self.assertEqual(t.label, "Consent")
        t = self.svc.call_event(call, self.speech("yes"))
        self.assertEqual(t.label, "Q1 of 4")
        self.assertEqual(t.listen["mode"], "speech_dtmf")
        t = self.svc.call_event(call, self.speech("four star", 0.92))
        self.assertIn("You said 4", self.say_text(t))
        self.assertTrue(t.label.startswith("Confirming"))
        t = self.svc.call_event(call, self.key("1"))  # confirm
        self.assertEqual(t.label, "Q3 of 4")  # rating 4 skips the follow-up question q2
        t = self.svc.call_event(call, self.key("1"))  # yes via keypad
        self.assertIn("You said yes", self.say_text(t))
        t = self.svc.call_event(call, self.speech("one"))  # confirm by voice digit
        self.assertEqual(t.label, "Q4 of 4")
        t = self.svc.call_event(call, self.speech("quality"))
        t = self.svc.call_event(call, self.speech("yes"))
        self.assertEqual(t.end, "completed")
        call_row = self.svc.get_call(call)
        self.assertEqual(call_row["status"], "completed")
        rows = self.db.query("SELECT qid, value, method, confirmed, low_confidence FROM answers ORDER BY id")
        self.assertEqual([r["qid"] for r in rows], ["q1", "q3", "q4"])
        self.assertEqual([r["method"] for r in rows], ["voice", "dtmf", "voice"])
        self.assertTrue(all(r["confirmed"] for r in rows))
        r = self.db.one("SELECT * FROM respondents")
        self.assertEqual(r["status"], "completed")
        msg = self.db.one("SELECT * FROM whatsapp_messages")
        self.assertEqual(msg["direction"], "out")
        self.assertIn("Rate us", msg["body"])
        self.assertEqual(msg["status"], "not_sent")  # browser provider has no WhatsApp channel

    def test_decline_never_retries(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        t = self.svc.call_event(call, self.key("2"))
        self.assertEqual(t.end, "declined")
        self.assertEqual(self.db.one("SELECT status FROM respondents")["status"], "declined")
        self.svc.tick()
        self.assertEqual(self.svc.ringing_calls(), [])
        self.assertEqual(self.db.one("SELECT status FROM campaigns")["status"], "completed")

    def test_branch_low_rating_asks_follow_up_open_question(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("2"))
        t = self.svc.call_event(call, self.key("1"))
        self.assertEqual(t.label, "Q2 of 4")
        self.assertEqual(t.listen["mode"], "record")
        self.assertEqual(t.listen["max_seconds"], 20)
        t = self.svc.call_event(call, {"type": "speech", "text": "delivery was very late", "confidence": 0.88, "audio": "abc/1.webm"})
        self.assertIn("We heard: delivery was very late", self.say_text(t))
        t = self.svc.call_event(call, self.key("1"))
        a = self.db.one("SELECT * FROM answers WHERE qid='q2'")
        self.assertEqual(a["transcript"], "delivery was very late")
        self.assertEqual(a["audio"], "abc/1.webm")
        self.assertEqual(t.label, "Q3 of 4")

    def test_noise_reprompts_then_keypad_fallback(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        t = self.svc.call_event(call, self.speech("four", 0.3))  # too unsure
        self.assertIn("Sorry, I could not hear that clearly", self.say_text(t))
        t = self.svc.call_event(call, {"type": "silence"})
        self.assertIn("Sorry, I could not hear that clearly", self.say_text(t))
        self.assertEqual(t.listen["mode"], "speech_dtmf")
        t = self.svc.call_event(call, self.speech("four", 0.2))
        self.assertIn("phone keypad", self.say_text(t))
        self.assertEqual(t.listen["mode"], "dtmf")  # keypad only from here
        self.assertIn("keypad only", t.label)
        t = self.svc.call_event(call, self.key("3"))
        self.assertIn("You said 3", self.say_text(t))
        self.svc.call_event(call, self.key("1"))
        events = [e["kind"] for e in self.svc.call_log(call)["events"]]
        self.assertEqual(events.count("unclear"), 3)

    def test_mid_confidence_is_accepted_but_flagged(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.speech("five", 0.68))
        self.svc.call_event(call, self.speech("yes"))
        a = self.db.one("SELECT * FROM answers WHERE qid='q1'")
        self.assertEqual(a["low_confidence"], 1)
        self.assertEqual(a["value"], "5")
        self.assertLess(a["confidence"], 0.75)
        self.assertGreaterEqual(a["confidence"], 0.6)

    def test_correction_flow_logs_corrections_and_final_method(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.speech("two", 0.9))
        t = self.svc.call_event(call, self.key("2"))  # "change"
        self.assertEqual(t.label, "Q1 of 4")
        self.svc.call_event(call, self.key("5"))
        self.svc.call_event(call, self.key("1"))
        a = self.db.one("SELECT * FROM answers WHERE qid='q1'")
        self.assertEqual(a["value"], "5")
        self.assertEqual(a["corrections"], 1)
        self.assertEqual(a["method"], "dtmf")

    def test_unconfirmed_answer_is_kept_but_flagged(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("4"))
        for _ in range(3):  # never confirms
            self.svc.call_event(call, {"type": "silence"})
        a = self.db.one("SELECT * FROM answers WHERE qid='q1'")
        self.assertEqual(a["value"], "4")
        self.assertEqual((a["confirmed"], a["low_confidence"]), (0, 1))

    def test_star_repeats_without_penalty(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        for _ in range(5):
            t = self.svc.call_event(call, self.key("*"))
            self.assertIn("Rate us", self.say_text(t))
            self.assertEqual(t.listen["mode"], "speech_dtmf")

    def test_two_timeouts_in_a_row_end_call_and_retry_resumes(self):
        cid, _ = self.make_campaign(max_attempts=3, retry_gap_minutes=0)
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("5"))
        self.svc.call_event(call, self.key("1"))  # q1 = 5, now q3
        silence = {"type": "silence"}
        t = None
        for _ in range(20):
            t = self.svc.call_event(call, silence)
            if t.end:
                break
        self.assertEqual(t.end, "no_response")
        self.assertEqual(self.svc.get_call(call)["status"], "no_response")
        self.assertEqual(self.db.one("SELECT status FROM respondents")["status"], "pending")
        # next attempt: skips consent and resumes at the first unanswered question (q3, not q1)
        self.svc.tick()
        call2 = self.svc.ringing_calls()[0]["id"]
        t = self.svc.answer_call(call2)
        self.assertIn("Welcome back", self.say_text(t))
        self.assertEqual(t.label, "Q3 of 4")
        self.assertEqual(self.svc.get_call(call2)["attempt_no"], 2)

    def test_hangup_midway_is_dropped_and_resumes(self):
        cid, _ = self.make_campaign(retry_gap_minutes=0)
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("4"))
        self.svc.call_event(call, self.key("1"))
        self.svc.hangup(call)
        self.assertEqual(self.svc.get_call(call)["status"], "dropped")
        self.svc.tick()
        call2 = self.svc.ringing_calls()[0]["id"]
        t = self.svc.answer_call(call2)
        self.assertIn("Welcome back", self.say_text(t))
        self.assertEqual(t.label, "Q3 of 4")

    def test_wrong_language_offers_menu_once_then_switches(self):
        csv_text = "phone,name,language\n9876543210,Asha,en\n"
        cid, _ = self.make_campaign(csv_text=csv_text)
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        t = self.svc.call_event(call, self.speech("நான்கு", 0.9))  # Tamil word "four" -> recognised in mixed mode
        self.assertIn("You said 4", self.say_text(t))
        # a Tamil phrase nothing matches while the call is English: menu appears
        self.svc.call_event(call, self.key("2"))
        t = self.svc.call_event(call, self.speech("எனக்கு புரியவில்லை", 0.9))
        self.assertEqual(t.label, "Choosing language")
        self.assertIn("தமிழ்", self.say_text(t))
        t = self.svc.call_event(call, self.key("2"))
        self.assertEqual(t["lang"] if isinstance(t, dict) else t.lang, "ta")
        self.assertEqual(self.db.one("SELECT lang FROM respondents")["lang"], "ta")
        self.assertIn("தமிழ்", self.say_text(t))

    def test_choice_by_keyword_and_number_words(self):
        cid, _ = self.make_campaign()
        call = self.start_call(cid)
        self.svc.answer_call(call)
        self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("5")); self.svc.call_event(call, self.key("1"))
        self.svc.call_event(call, self.key("1")); self.svc.call_event(call, self.key("1"))
        t = self.svc.call_event(call, self.speech("vilai thaan"))  # romanised Tamil keyword for Price
        self.assertIn("You chose Price", self.say_text(t))

    def test_custom_consent_script_and_confirm_never(self):
        s = small_survey(consent_script={"en": "Custom consent text."}, settings={"confirm_mode": "never"})
        cid, _ = self.make_campaign(survey=s)
        call = self.start_call(cid)
        t = self.svc.answer_call(call)
        self.assertIn("Custom consent text.", self.say_text(t))
        self.svc.call_event(call, self.key("1"))
        t = self.svc.call_event(call, self.key("5"))
        self.assertEqual(t.label, "Q3 of 4")  # no readback


class I18nCoverage(unittest.TestCase):
    def test_every_language_has_every_key(self):
        base = set(i18n.STRINGS["en"])
        for lang in i18n.LANGS:
            self.assertEqual(set(i18n.STRINGS[lang]), base, lang)

    def test_placeholders_match_english(self):
        import re
        pat = re.compile(r"{(\w+)}")
        for key, en in i18n.STRINGS["en"].items():
            for lang in i18n.LANGS:
                self.assertEqual(set(pat.findall(i18n.STRINGS[lang][key])), set(pat.findall(en)), f"{lang}.{key}")


if __name__ == "__main__":
    unittest.main()
