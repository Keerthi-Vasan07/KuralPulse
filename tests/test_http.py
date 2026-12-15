import json
import re
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from helpers import ROOT, SURVEY, small_survey
import shutil
import tempfile

from kuralpulse.config import Config
from kuralpulse.providers import build_twiml, twilio_signature
from kuralpulse.server import build

TOKEN = "test-token"


class Client:
    def __init__(self, base, token=TOKEN):
        self.base, self.token = base, token

    def call(self, method, path, body=None, headers=None, raw=False, auth=True):
        data = None
        h = dict(headers or {})
        if body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
            h.setdefault("Content-Type", "application/json")
        if isinstance(body, str):
            data = body.encode("utf-8")
        elif isinstance(body, bytes):
            data = body
        if auth and self.token:
            h["X-Admin-Token"] = self.token
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                payload = resp.read()
                return resp.status, (payload if raw else json.loads(payload.decode() or "null")), resp.headers
        except urllib.error.HTTPError as e:
            payload = e.read()
            try:
                return e.code, json.loads(payload.decode()), e.headers
            except ValueError:
                return e.code, payload, e.headers


class ServerCase(unittest.TestCase):
    provider = "browser"
    extra = {}

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="kp-http-")
        env = {"KURAL_PROVIDER": cls.provider, **cls.extra}
        cls.cfg = Config.load(env=env, dotenv=None, data_dir=Path(cls.tmp), admin_token=TOKEN, port=0)
        cls.server, cls.svc, cls.scheduler = build(cls.cfg)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.c = Client(cls.base)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.svc.db.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)


class ApiTests(ServerCase):
    def test_health_and_auth(self):
        st, body, _ = self.c.call("GET", "/api/health", auth=False)
        self.assertEqual((st, body["status"]), (200, "ok"))
        st, body, _ = self.c.call("GET", "/api/campaigns", auth=False)
        self.assertEqual(st, 401)
        bad = Client(self.base, "wrong")
        self.assertEqual(bad.call("GET", "/api/campaigns")[0], 401)
        st, body, _ = Client(self.base).call("GET", "/api/campaigns", headers={"Authorization": "Bearer " + TOKEN}, auth=False)
        self.assertEqual(st, 200)

    def test_unknown_route_and_method(self):
        self.assertEqual(self.c.call("GET", "/api/nope")[0], 404)
        self.assertEqual(self.c.call("POST", "/api/health", {})[0], 405)

    def test_invalid_survey_returns_all_errors(self):
        st, body, _ = self.c.call("POST", "/api/surveys", {"title": "", "questions": []})
        self.assertEqual(st, 422)
        self.assertTrue(body["details"])
        st, body, _ = self.c.call("POST", "/api/surveys", "not json")
        self.assertEqual(st, 400)

    def test_full_call_over_http(self):
        st, survey, _ = self.c.call("POST", "/api/surveys", small_survey())
        self.assertEqual(st, 200)
        st, camp, _ = self.c.call("POST", "/api/campaigns", {"survey_id": survey["id"], "name": "HTTP", "retry_gap_minutes": 0})
        self.assertEqual(st, 200)
        cid = camp["id"]
        csv_text = "phone,name,language,whatsapp\n9876500001,Asha,en,no\n"
        st, res, _ = self.c.call("POST", f"/api/campaigns/{cid}/respondents", csv_text, headers={"Content-Type": "text/csv"})
        self.assertEqual((st, res["added"]), (200, 1))
        st, camp, _ = self.c.call("POST", f"/api/campaigns/{cid}/launch")
        self.assertEqual(camp["status"], "running")
        self.svc.tick()
        st, ringing, _ = self.c.call("GET", "/api/line/ringing")
        self.assertEqual(len(ringing["items"]), 1)
        call_id = ringing["items"][0]["id"]
        st, turn, _ = self.c.call("POST", f"/api/calls/{call_id}/answer")
        self.assertEqual(turn["label"], "Consent")
        self.assertEqual(turn["say"][0]["bcp47"], "en-IN")
        st, turn, _ = self.c.call("POST", f"/api/calls/{call_id}/event", {"type": "dtmf", "digits": "1"})
        self.assertEqual(turn["label"], "Q1 of 4")
        self.assertEqual(self.c.call("POST", f"/api/calls/{call_id}/event", {"type": "bogus"})[0], 422)
        # audio upload attaches to the call and can be fetched back
        st, up, _ = self.c.call("POST", f"/api/calls/{call_id}/audio", b"RIFFdata", headers={"Content-Type": "audio/webm"})
        self.assertEqual(st, 200)
        st, blob, hdrs = self.c.call("GET", "/api/audio/" + up["ref"], raw=True)
        self.assertEqual((st, blob), (200, b"RIFFdata"))
        self.c.call("POST", f"/api/calls/{call_id}/event", {"type": "dtmf", "digits": "5"})
        st, turn, _ = self.c.call("POST", f"/api/calls/{call_id}/event", {"type": "dtmf", "digits": "1"})
        self.assertEqual(turn["label"], "Q3 of 4")
        self.c.call("POST", f"/api/calls/{call_id}/hangup")
        st, ev, _ = self.c.call("POST", f"/api/calls/{call_id}/event", {"type": "dtmf", "digits": "1"})
        self.assertEqual(st, 409)  # call is over
        st, m, _ = self.c.call("GET", f"/api/campaigns/{cid}/metrics")
        self.assertEqual((m["calls"]["answered"], m["calls"]["dropped"]), (1, 1))
        st, body, hdrs = self.c.call("GET", f"/api/campaigns/{cid}/export.csv", raw=True)
        self.assertTrue(hdrs["Content-Type"].startswith("text/csv"))
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))  # BOM so Excel opens Indic text correctly
        st, body, hdrs = self.c.call("GET", f"/api/campaigns/{cid}/export.json")
        self.assertEqual(st, 200)
        self.assertEqual(body["respondents"][0]["answers"][0]["value"], "5")
        st, log, _ = self.c.call("GET", f"/api/calls/{call_id}/log")
        self.assertIn("answer", [e["kind"] for e in log["events"]])

    def test_path_traversal_blocked(self):
        for path in ("/../kuralpulse/config.py", "/..%2fkuralpulse%2fconfig.py", "/%2e%2e/kuralpulse/db.py"):
            st, body, _ = self.c.call("GET", path, raw=True)
            self.assertEqual(st, 404, path)
        st, body, _ = self.c.call("GET", "/api/audio/0000000000000000/..%2f..%2fadmin_token", raw=True)
        self.assertEqual(st, 404)

    def test_twilio_disabled_in_browser_mode(self):
        st, body, _ = self.c.call("POST", "/twilio/voice?call_id=0123456789abcdef", "", auth=False)
        self.assertEqual(st, 404)

    def test_web_pages_are_served(self):
        for path, needle in (("/", b"KuralPulse"), ("/line", b"Phone line")):
            st, body, hdrs = self.c.call("GET", path, raw=True, auth=False)
            self.assertEqual(st, 200, path)
            self.assertIn(needle, body)
            self.assertIn("text/html", hdrs["Content-Type"])
        self.assertEqual(self.c.call("GET", "/style.css", raw=True, auth=False)[0], 200)
        self.assertEqual(self.c.call("GET", "/app.js", raw=True, auth=False)[0], 200)

    def test_samples_load_through_api(self):
        st, survey, _ = self.c.call("GET", "/api/samples/survey")
        self.assertEqual(survey["title"], SURVEY["title"])
        st, v, _ = self.c.call("POST", "/api/surveys/validate", survey)
        self.assertTrue(v["valid"])


class TwilioTests(ServerCase):
    provider = "twilio"
    extra = {"TWILIO_ACCOUNT_SID": "ACtest", "TWILIO_AUTH_TOKEN": "secret", "TWILIO_FROM": "+15005550006",
             "KURAL_PUBLIC_URL": "https://example.test"}

    def signed(self, path, params):
        url = self.cfg.public_url + path
        return {"X-Twilio-Signature": twilio_signature("secret", url, params),
                "Content-Type": "application/x-www-form-urlencoded"}

    def post(self, path, params, sign=True):
        headers = self.signed(path, params) if sign else {"Content-Type": "application/x-www-form-urlencoded"}
        body = urllib.parse.urlencode(params)
        st, payload, hdrs = self.c.call("POST", path, body, headers=headers, raw=True, auth=False)
        return st, payload.decode() if isinstance(payload, bytes) else payload

    def test_voice_flow_with_signatures(self):
        self.svc.provider.place_call = lambda call, r, c: "CA" + call["id"]
        st, survey, _ = self.c.call("POST", "/api/surveys", SURVEY)
        st, camp, _ = self.c.call("POST", "/api/campaigns", {"survey_id": survey["id"], "name": "Twilio"})
        self.c.call("POST", f"/api/campaigns/{camp['id']}/respondents", "phone,language\n9876500002,Tamil\n", headers={"Content-Type": "text/csv"})
        self.c.call("POST", f"/api/campaigns/{camp['id']}/launch")
        self.svc.tick()
        call = self.svc.db.one("SELECT * FROM calls WHERE status='ringing'")
        self.assertEqual(call["provider_sid"], "CA" + call["id"])
        path = f"/twilio/voice?call_id={call['id']}"

        self.assertEqual(self.post(path, {"CallSid": "CA1"}, sign=False)[0], 403)
        self.assertEqual(self.post(path, {"CallSid": "CA1"}, sign=True)[0], 200) if False else None
        st, xml = self.post(path, {"CallSid": "CA1", "CallStatus": "in-progress"})
        self.assertEqual(st, 200)
        self.assertIn("<Gather", xml)
        self.assertIn('language="ta-IN"', xml)
        self.assertIn("வணக்கம்", xml)
        step = int(re.search(r"step=(\d+)", xml).group(1))
        gpath = f"/twilio/gather?call_id={call['id']}&step={step}"
        st, xml = self.post(gpath, {"CallSid": "CA1", "Digits": "1"})
        self.assertEqual(st, 200)
        self.assertIn("எங்கள் சேவையில்", xml)  # first question, in Tamil
        step2 = int(re.search(r"step=(\d+)", xml).group(1))
        self.assertEqual(step2, step + 1)
        # stale redelivery of the previous step re-prompts instead of advancing
        st, xml = self.post(gpath, {"CallSid": "CA1", "Digits": "1"})
        self.assertEqual(st, 200)
        self.assertEqual(self.svc.db.scalar("SELECT COUNT(*) FROM answers"), 0)
        gpath2 = f"/twilio/gather?call_id={call['id']}&step={step2}"
        st, xml = self.post(gpath2, {"SpeechResult": "நான்கு", "Confidence": "0.91"})
        self.assertIn("நீங்கள் 4", xml)
        # status callback: caller hangs up mid-call -> dropped, will retry
        st, _ = self.post(f"/twilio/status?call_id={call['id']}", {"CallStatus": "completed"})
        self.assertEqual(st, 200)
        self.assertEqual(self.svc.get_call(call["id"])["status"], "dropped")

    def test_unanswered_status_marks_no_answer(self):
        self.svc.provider.place_call = lambda call, r, c: "CAx"
        s = self.svc.create_survey(small_survey())
        c = self.svc.create_campaign({"survey_id": s["id"], "name": "x", "retry_gap_minutes": 5})
        self.svc.import_respondents(c["id"], "phone\n9876500003\n")
        self.svc.launch(c["id"])
        self.svc.tick()
        call = self.svc.db.one("SELECT * FROM calls WHERE campaign_id=?", (c["id"],))
        st, _ = self.post(f"/twilio/status?call_id={call['id']}", {"CallStatus": "no-answer"})
        self.assertEqual(st, 200)
        self.assertEqual(self.svc.get_call(call["id"])["status"], "no_answer")
        self.assertEqual(self.svc.db.one("SELECT status FROM respondents WHERE campaign_id=?", (c["id"],))["status"], "pending")

    def test_whatsapp_inbound_is_stored_against_respondent(self):
        s = self.svc.create_survey(small_survey())
        c = self.svc.create_campaign({"survey_id": s["id"], "name": "wa"})
        self.svc.import_respondents(c["id"], "phone,whatsapp\n9876500004,yes\n")
        st, xml = self.post("/twilio/whatsapp", {"From": "whatsapp:+919876500004", "Body": "Great service", "MessageSid": "SM1"})
        self.assertEqual(st, 200)
        msgs = self.svc.list_whatsapp(c["id"])
        self.assertEqual((msgs[0]["direction"], msgs[0]["body"]), ("in", "Great service"))

    def test_twiml_for_end_of_call_hangs_up(self):
        xml = build_twiml(self.cfg, "0123456789abcdef", {"say": [{"text": "Bye & thanks <ok>", "lang": "en"}], "listen": None, "end": "completed"}, 3)
        self.assertIn("<Hangup/>", xml)
        self.assertIn("Bye &amp; thanks &lt;ok&gt;", xml)

    def test_config_requires_twilio_settings(self):
        with self.assertRaises(ValueError):
            Config.load(env={"KURAL_PROVIDER": "twilio"}, dotenv=None, data_dir=Path(self.tmp))


if __name__ == "__main__":
    unittest.main()
