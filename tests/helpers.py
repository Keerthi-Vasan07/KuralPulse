import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from kuralpulse.config import Config  # noqa: E402
from kuralpulse.db import Database  # noqa: E402
from kuralpulse.service import Service  # noqa: E402

SURVEY = json.loads((ROOT / "samples" / "survey_tamil_csat.json").read_text(encoding="utf-8"))


def small_survey(**over):
    base = {
        "title": "Test survey",
        "languages": ["en", "ta"],
        "default_language": "en",
        "language_mode": "mixed",
        "settings": {"max_retries": 2, "listen_timeout": 6, "confirm_mode": "always"},
        "questions": [
            {"id": "q1", "type": "rating", "scale_max": 5, "text": {"en": "Rate us", "ta": "மதிப்பிடுங்கள்"},
             "branch": [{"if": {"op": "<=", "value": 2}, "goto": "q2"}, {"goto": "q3"}]},
            {"id": "q2", "type": "open", "max_seconds": 20, "text": {"en": "What went wrong?", "ta": "என்ன பிரச்சினை?"}},
            {"id": "q3", "type": "yesno", "text": {"en": "Recommend us?", "ta": "பரிந்துரைப்பீர்களா?"}},
            {"id": "q4", "type": "choice", "text": {"en": "Best part?", "ta": "சிறந்தது?"},
             "options": [{"label": {"en": "Price", "ta": "விலை"}, "keywords": ["vilai"]},
                         {"label": {"en": "Quality", "ta": "தரம்"}}]},
        ],
    }
    base.update(over)
    return base


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kp-test-")
        self.cfg = Config.load(env={}, dotenv=None, data_dir=Path(self.tmp), admin_token="test-token")
        self.db = Database(self.cfg.db_path)
        self.svc = Service(self.cfg, self.db)

    def tearDown(self):
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_campaign(self, survey=None, csv_text=None, **kw):
        s = self.svc.create_survey(survey or small_survey())
        c = self.svc.create_campaign({"survey_id": s["id"], "name": "T", **kw})
        csv_text = csv_text or "phone,name,language,whatsapp\n9876543210,Asha,en,yes\n"
        res = self.svc.import_respondents(c["id"], csv_text)
        return c["id"], res

    def start_call(self, campaign_id):
        """Launch and tick until a call rings; return call_id."""
        self.svc.launch(campaign_id)
        self.svc.tick()
        ringing = self.svc.ringing_calls()
        self.assertTrue(ringing, "expected a ringing call")
        return ringing[0]["id"]

    def say_text(self, turn):
        return " | ".join(s["text"] for s in turn.say)

    @staticmethod
    def speech(text, conf=0.9):
        return {"type": "speech", "text": text, "confidence": conf}

    @staticmethod
    def key(d):
        return {"type": "dtmf", "digits": d}
