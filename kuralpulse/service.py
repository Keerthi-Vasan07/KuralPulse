"""Campaign, call-lifecycle, scheduling and WhatsApp logic. Everything the HTTP layer calls lives here."""
from __future__ import annotations

import csv
import io
import json
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from . import i18n, survey as sv
from .config import Config
from .db import Database
from .engine import Engine, Turn
from .providers import NotConfigured, ProviderError, make_provider

ACTIVE_CALL = ("queued", "ringing", "in_progress")
RETRYABLE = ("no_answer", "busy", "failed", "dropped", "no_response", "canceled")


class ServiceError(Exception):
    def __init__(self, message: str, status: int = 400, details: Optional[List[str]] = None):
        super().__init__(message)
        self.status = status
        self.details = details or []


# --------------------------------------------------------------------------- helpers
def normalize_phone(raw: str, default_cc: str = "91") -> str:
    """-> E.164. Indian numbers may be written as 98765 43210, 09876543210, 919876543210 or +91-98765-43210."""
    s = (raw or "").strip()
    plus = s.startswith("+")
    digits = re.sub(r"\D", "", s)
    if not digits:
        raise ValueError("empty phone number")
    if plus:
        pass
    elif digits.startswith("00") and len(digits) > 4:
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = default_cc + digits[1:]
    elif len(digits) == 10:
        digits = default_cc + digits
    elif len(digits) == 12 and digits.startswith(default_cc):
        pass
    else:
        raise ValueError(f"cannot read '{raw}' as a phone number (use 10 digits or +country code)")
    if digits.startswith("91") and len(digits) == 12 and digits[2] not in "6789":
        raise ValueError(f"'{raw}' is not a valid Indian mobile number")
    if not 8 <= len(digits) <= 15:
        raise ValueError(f"'{raw}' has the wrong length for a phone number")
    return "+" + digits


_LANG_ALIASES = {
    "english": "en", "en": "en", "hindi": "hi", "hi": "hi", "tamil": "ta", "ta": "ta", "telugu": "te", "te": "te",
    "kannada": "kn", "kn": "kn", "malayalam": "ml", "ml": "ml", "bengali": "bn", "bangla": "bn", "bn": "bn",
    "marathi": "mr", "mr": "mr",
}


def normalize_lang(raw: str) -> Optional[str]:
    key = (raw or "").strip().lower().replace("_", "-")
    key = key.split("-")[0] if key not in _LANG_ALIASES else key
    return _LANG_ALIASES.get(key)


def parse_bool(raw: Any) -> bool:
    return str(raw).strip().lower() in ("1", "true", "yes", "y", "t", "haan", "ha")


def _hhmm(raw: Optional[str], where: str) -> Optional[str]:
    if raw in (None, ""):
        return None
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(raw)):
        raise ServiceError(f"{where} must be HH:MM (24-hour), e.g. 09:30")
    return str(raw)


class Service:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.engine = Engine(db, cfg)
        self.provider = make_provider(cfg)
        self._tick_lock = threading.Lock()

    # ------------------------------------------------------------------ surveys
    def create_survey(self, definition: Any) -> Dict[str, Any]:
        try:
            norm, warnings = sv.validate_survey(definition, {"org_name": self.cfg.org_name,
                                                             "accept_conf": self.cfg.accept_conf,
                                                             "reject_conf": self.cfg.reject_conf})
        except sv.ValidationError as e:
            raise ServiceError("Survey is not valid", 422, e.errors)
        sid = self.db.insert("INSERT INTO surveys (title, definition, created_at) VALUES (?,?,?)",
                             (norm["title"], json.dumps(norm, ensure_ascii=False), time.time()))
        return {"id": sid, "title": norm["title"], "warnings": warnings, "questions": len(norm["questions"]),
                "languages": norm["languages"], "estimated_minutes": sv.estimated_minutes(norm)}

    def get_survey(self, survey_id: int) -> Dict[str, Any]:
        row = self.db.one("SELECT * FROM surveys WHERE id=?", (survey_id,))
        if not row:
            raise ServiceError("Survey not found", 404)
        return {"id": row["id"], "created_at": row["created_at"], "definition": json.loads(row["definition"])}

    def list_surveys(self) -> List[Dict[str, Any]]:
        out = []
        for r in self.db.query("SELECT id, title, definition, created_at FROM surveys ORDER BY id DESC"):
            d = json.loads(r["definition"])
            out.append({"id": r["id"], "title": r["title"], "created_at": r["created_at"],
                        "languages": d["languages"], "questions": len(d["questions"])})
        return out

    # ------------------------------------------------------------------ campaigns
    def create_campaign(self, body: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(body, dict):
            raise ServiceError("Body must be a JSON object")
        survey_id = body.get("survey_id")
        if survey_id is None and body.get("survey"):
            survey_id = self.create_survey(body["survey"])["id"]
        if not isinstance(survey_id, int) or not self.db.one("SELECT id FROM surveys WHERE id=?", (survey_id,)):
            raise ServiceError("survey_id must reference an existing survey (or pass a 'survey' definition)", 422)
        name = str(body.get("name") or "").strip()
        if not name:
            raise ServiceError("name is required", 422)
        max_attempts = body.get("max_attempts", 3)
        retry_gap_min = body.get("retry_gap_minutes", 120)
        concurrency = body.get("concurrency", 5)
        ring_timeout = body.get("ring_timeout_s", 45)
        for label, val, lo, hi in (("max_attempts", max_attempts, 1, 10), ("retry_gap_minutes", retry_gap_min, 0, 10080),
                                   ("concurrency", concurrency, 1, 100), ("ring_timeout_s", ring_timeout, 10, 120)):
            if not isinstance(val, int) or isinstance(val, bool) or not lo <= val <= hi:
                raise ServiceError(f"{label} must be an integer between {lo} and {hi}", 422)
        ws = _hhmm(body.get("window_start"), "window_start")
        we = _hhmm(body.get("window_end"), "window_end")
        if bool(ws) != bool(we):
            raise ServiceError("Set both window_start and window_end, or neither", 422)
        cid = self.db.insert(
            """INSERT INTO campaigns (survey_id, name, status, max_attempts, retry_gap_s, window_start, window_end,
                                      concurrency, ring_timeout_s, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (survey_id, name, "draft", max_attempts, retry_gap_min * 60, ws, we, concurrency, ring_timeout, time.time()))
        return self.get_campaign(cid)

    def _campaign_row(self, campaign_id: int) -> Dict[str, Any]:
        row = self.db.one("SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        if not row:
            raise ServiceError("Campaign not found", 404)
        return row

    def get_campaign(self, campaign_id: int) -> Dict[str, Any]:
        c = self._campaign_row(campaign_id)
        s = self.db.one("SELECT title FROM surveys WHERE id=?", (c["survey_id"],))
        counts = {r["status"]: r["n"] for r in self.db.query(
            "SELECT status, COUNT(*) n FROM respondents WHERE campaign_id=? GROUP BY status", (campaign_id,))}
        c = dict(c, survey_title=s["title"] if s else "", respondent_counts=counts,
                 respondents_total=sum(counts.values()), retry_gap_minutes=c["retry_gap_s"] // 60)
        return c

    def list_campaigns(self) -> List[Dict[str, Any]]:
        return [self.get_campaign(r["id"]) for r in self.db.query("SELECT id FROM campaigns ORDER BY id DESC")]

    def import_respondents(self, campaign_id: int, csv_text: str) -> Dict[str, Any]:
        c = self._campaign_row(campaign_id)
        if c["status"] in ("completed", "cancelled"):
            raise ServiceError("This campaign is finished; create a new one", 409)
        survey = json.loads(self.db.one("SELECT definition FROM surveys WHERE id=?", (c["survey_id"],))["definition"])
        text = csv_text.lstrip("﻿")
        if not text.strip():
            raise ServiceError("The CSV is empty", 422)
        try:
            dialect = csv.Sniffer().sniff(text.split("\n", 1)[0], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        fields = {(f or "").strip().lower(): f for f in (reader.fieldnames or [])}
        phone_key = next((fields[k] for k in ("phone", "mobile", "number", "phone_number", "msisdn") if k in fields), None)
        if phone_key is None:
            raise ServiceError("CSV needs a 'phone' column (optional: name, language, whatsapp)", 422)
        name_key = fields.get("name")
        lang_key = next((fields[k] for k in ("language", "lang", "preferred_language") if k in fields), None)
        wa_key = next((fields[k] for k in ("whatsapp", "whatsapp_flag", "has_whatsapp") if k in fields), None)
        added, duplicates, errors = 0, 0, []
        for line_no, row in enumerate(reader, start=2):
            raw_phone = (row.get(phone_key) or "").strip()
            if not raw_phone and not any((v or "").strip() for v in row.values()):
                continue
            try:
                phone = normalize_phone(raw_phone)
            except ValueError as e:
                errors.append({"line": line_no, "error": str(e)})
                continue
            lang = survey["default_language"]
            if lang_key and (row.get(lang_key) or "").strip():
                code = normalize_lang(row[lang_key])
                if code is None:
                    errors.append({"line": line_no, "error": f"unknown language '{row[lang_key]}'"})
                    continue
                if code not in survey["languages"]:
                    errors.append({"line": line_no, "error": f"{i18n.LANGS[code]['name']} is not enabled for this survey ({', '.join(survey['languages'])})"})
                    continue
                lang = code
            wa = 1 if wa_key and parse_bool(row.get(wa_key, "")) else 0
            try:
                self.db.insert(
                    "INSERT INTO respondents (campaign_id, phone, name, lang, whatsapp, status, created_at) VALUES (?,?,?,?,?,?,?)",
                    (campaign_id, phone, (row.get(name_key) or "").strip()[:120] if name_key else "", lang, wa, "pending", time.time()))
                added += 1
            except Exception as e:  # sqlite3.IntegrityError: UNIQUE(campaign_id, phone)
                if "UNIQUE" in str(e):
                    duplicates += 1
                else:
                    raise
        return {"added": added, "duplicates": duplicates, "errors": errors[:50], "error_count": len(errors)}

    def launch(self, campaign_id: int) -> Dict[str, Any]:
        c = self._campaign_row(campaign_id)
        if c["status"] not in ("draft", "paused"):
            raise ServiceError(f"A {c['status']} campaign cannot be launched", 409)
        n = self.db.scalar("SELECT COUNT(*) FROM respondents WHERE campaign_id=? AND status='pending'", (campaign_id,), 0)
        if not n:
            raise ServiceError("Add respondents before launching", 409)
        self.db.execute("UPDATE campaigns SET status='running', launched_at=COALESCE(launched_at, ?) WHERE id=?", (time.time(), campaign_id))
        return self.get_campaign(campaign_id)

    def pause(self, campaign_id: int) -> Dict[str, Any]:
        c = self._campaign_row(campaign_id)
        if c["status"] != "running":
            raise ServiceError("Only a running campaign can be paused", 409)
        self.db.execute("UPDATE campaigns SET status='paused' WHERE id=?", (campaign_id,))
        return self.get_campaign(campaign_id)

    def cancel(self, campaign_id: int) -> Dict[str, Any]:
        c = self._campaign_row(campaign_id)
        if c["status"] in ("completed", "cancelled"):
            raise ServiceError("Campaign is already finished", 409)
        self.db.execute("UPDATE campaigns SET status='cancelled', completed_at=? WHERE id=?", (time.time(), campaign_id))
        for call in self.db.query("SELECT id FROM calls WHERE campaign_id=? AND status IN ('queued','ringing')", (campaign_id,)):
            self.end_call(call["id"], "canceled", "campaign cancelled")
        return self.get_campaign(campaign_id)

    # ------------------------------------------------------------------ scheduling
    def _local_now(self) -> datetime:
        return datetime.now(timezone.utc) + timedelta(minutes=self.cfg.tz_offset_min)

    def _in_window(self, c: Dict[str, Any]) -> bool:
        if not c["window_start"] or not c["window_end"]:
            return True
        now = self._local_now().strftime("%H:%M")
        a, b = c["window_start"], c["window_end"]
        return a <= now < b if a <= b else (now >= a or now < b)

    def tick(self) -> int:
        """One scheduler pass: expire stuck calls, place due calls, close finished campaigns. Returns calls placed."""
        if not self._tick_lock.acquire(blocking=False):
            return 0
        try:
            self._sweep_calls()
            placed = 0
            for c in self.db.query("SELECT * FROM campaigns WHERE status='running' ORDER BY id"):
                if self._in_window(c):
                    placed += self._place_due(c)
                self._maybe_complete(c["id"])
            return placed
        finally:
            self._tick_lock.release()

    def _sweep_calls(self) -> None:
        now = time.time()
        for call in self.db.query("SELECT c.id, c.status, c.created_at, c.last_activity, k.ring_timeout_s FROM calls c "
                                  "JOIN campaigns k ON k.id=c.campaign_id WHERE c.status IN ('queued','ringing','in_progress')"):
            if call["status"] in ("queued", "ringing") and now - call["created_at"] > call["ring_timeout_s"] + (30 if self.cfg.provider == "twilio" else 0):
                self.end_call(call["id"], "no_answer", "ring timeout")
            elif call["status"] == "in_progress" and now - call["last_activity"] > self.cfg.idle_timeout_s:
                self.end_call(call["id"], "dropped", "no activity")

    def _place_due(self, c: Dict[str, Any]) -> int:
        active = self.db.scalar("SELECT COUNT(*) FROM calls WHERE campaign_id=? AND status IN ('queued','ringing','in_progress')", (c["id"],), 0)
        room = c["concurrency"] - active
        if room <= 0:
            return 0
        due = self.db.query(
            "SELECT * FROM respondents WHERE campaign_id=? AND status='pending' AND (next_attempt_at IS NULL OR next_attempt_at<=?) "
            "ORDER BY COALESCE(next_attempt_at, 0), id LIMIT ?", (c["id"], time.time(), room))
        placed = 0
        for r in due:
            if self._place_call(c, r):
                placed += 1
        return placed

    def _place_call(self, c: Dict[str, Any], r: Dict[str, Any]) -> bool:
        call_id = uuid.uuid4().hex[:16]
        now = time.time()
        attempt = r["attempts"] + 1
        with self.db.tx():
            claimed = self.db.execute("UPDATE respondents SET status='calling', attempts=? WHERE id=? AND status='pending'", (attempt, r["id"]))
            if claimed.rowcount != 1:
                return False
            self.db.execute(
                "INSERT INTO calls (id, campaign_id, respondent_id, status, provider, attempt_no, created_at, last_activity) VALUES (?,?,?,?,?,?,?,?)",
                (call_id, c["id"], r["id"], "queued", self.provider.name, attempt, now, now))
        call = self.db.one("SELECT * FROM calls WHERE id=?", (call_id,))
        try:
            sid = self.provider.place_call(call, r, c)
        except ProviderError as e:
            self.end_call(call_id, "failed", str(e))
            return False
        self.db.execute("UPDATE calls SET status='ringing', provider_sid=? WHERE id=?", (sid, call_id))
        return True

    def _maybe_complete(self, campaign_id: int) -> None:
        open_n = self.db.scalar("SELECT COUNT(*) FROM respondents WHERE campaign_id=? AND status IN ('pending','calling')", (campaign_id,), 0)
        if open_n == 0:
            self.db.execute("UPDATE campaigns SET status='completed', completed_at=? WHERE id=? AND status='running'", (time.time(), campaign_id))

    # ------------------------------------------------------------------ call lifecycle
    def get_call(self, call_id: str) -> Dict[str, Any]:
        call = self.db.one("SELECT * FROM calls WHERE id=?", (call_id,))
        if not call:
            raise ServiceError("Call not found", 404)
        return call

    def ringing_calls(self) -> List[Dict[str, Any]]:
        rows = self.db.query(
            "SELECT c.id, c.attempt_no, c.created_at, r.phone, r.name, r.lang, k.name AS campaign, k.ring_timeout_s "
            "FROM calls c JOIN respondents r ON r.id=c.respondent_id JOIN campaigns k ON k.id=c.campaign_id "
            "WHERE c.status='ringing' AND c.provider='browser' ORDER BY c.created_at")
        now = time.time()
        for r in rows:
            r["seconds_left"] = max(0, int(r["ring_timeout_s"] - (now - r["created_at"])))
            r["language"] = i18n.LANGS.get(r["lang"], {}).get("name", r["lang"])
        return rows

    def answer_call(self, call_id: str) -> Turn:
        with self.engine.lock(call_id):
            call = self.get_call(call_id)
            if call["status"] == "in_progress":
                return self.engine.begin(call_id)
            if call["status"] not in ("ringing", "queued"):
                raise ServiceError(f"This call is {call['status']} and cannot be answered", 409)
            now = time.time()
            self.db.execute("UPDATE calls SET status='in_progress', answered_at=?, last_activity=? WHERE id=?", (now, now, call_id))
            return self._after_turn(call_id, self.engine.begin(call_id))

    def call_event(self, call_id: str, ev: Dict[str, Any]) -> Turn:
        with self.engine.lock(call_id):
            call = self.get_call(call_id)
            if call["status"] != "in_progress":
                raise ServiceError(f"This call is {call['status']}", 409)
            return self._after_turn(call_id, self.engine.event(call_id, ev))

    def _after_turn(self, call_id: str, turn: Turn) -> Turn:
        if turn.end:
            status = {"completed": "completed", "declined": "declined", "no_response": "no_response"}[turn.end]
            self.end_call(call_id, status, turn.end)
        return turn

    def end_call(self, call_id: str, status: str, reason: str = "") -> None:
        """Close a call and update the respondent: complete, decline, or schedule the next attempt."""
        with self.engine.lock(call_id):
            call = self.db.one("SELECT * FROM calls WHERE id=?", (call_id,))
            if not call or call["ended_at"] is not None:
                return
            now = time.time()
            if status in ACTIVE_CALL:
                raise ValueError("end_call needs a final status")
            answered = call["answered_at"] is not None
            if status == "completed" and not answered:
                status = "no_answer"
            self.db.execute("UPDATE calls SET status=?, ended_at=?, end_reason=? WHERE id=?", (status, now, reason, call_id))
            r = self.db.one("SELECT * FROM respondents WHERE id=?", (call["respondent_id"],))
            c = self.db.one("SELECT * FROM campaigns WHERE id=?", (call["campaign_id"],))
            if status == "completed":
                self.db.execute("UPDATE respondents SET status='completed', last_outcome='completed', next_attempt_at=NULL WHERE id=?", (r["id"],))
            elif status == "declined":
                self.db.execute("UPDATE respondents SET status='declined', last_outcome='declined', next_attempt_at=NULL WHERE id=?", (r["id"],))
            else:
                if r["attempts"] >= c["max_attempts"] or c["status"] == "cancelled":
                    self.db.execute("UPDATE respondents SET status='failed', last_outcome=?, next_attempt_at=NULL WHERE id=?", (status, r["id"]))
                else:
                    self.db.execute("UPDATE respondents SET status='pending', last_outcome=?, next_attempt_at=? WHERE id=?",
                                    (status, now + c["retry_gap_s"], r["id"]))
            if self.provider.name == "twilio" and call["provider_sid"] and status in ("dropped", "canceled", "no_answer") and not answered:
                self.provider.hangup(call["provider_sid"])
            self.engine._log(call_id, "call_end", {"status": status, "reason": reason})
        if status == "completed":
            self._queue_whatsapp(call["respondent_id"], call["campaign_id"])
        self._maybe_complete(call["campaign_id"])
        self.engine.forget(call_id)

    def hangup(self, call_id: str) -> None:
        """The respondent put the phone down. Unfinished answered calls become 'dropped' and will be retried."""
        call = self.get_call(call_id)
        if call["ended_at"] is not None:
            return
        self.end_call(call_id, "dropped" if call["answered_at"] else "canceled", "hung up")

    # ------------------------------------------------------------------ Twilio webhooks
    def twilio_turn(self, call_id: str, step: Optional[int], params: Dict[str, str], silence: bool = False) -> Tuple[Turn, int]:
        """Handle a Twilio webhook for a call: first hit answers it, later hits carry Digits or SpeechResult."""
        with self.engine.lock(call_id):
            call = self.get_call(call_id)
            if call["status"] in ("queued", "ringing"):
                now = time.time()
                self.db.execute("UPDATE calls SET status='in_progress', answered_at=?, last_activity=? WHERE id=?", (now, now, call_id))
                turn = self._after_turn(call_id, self.engine.begin(call_id))
                return turn, self._bump_step(call_id)
            if call["status"] != "in_progress":
                return Turn(end="no_response"), 0
            current = self._get_step(call_id)
            if step is not None and step != current:
                return self.engine.event(call_id, {"type": "dtmf", "digits": "*"}), current  # stale delivery: repeat prompt
            digits = (params.get("Digits") or "").strip()
            speech = (params.get("SpeechResult") or "").strip()
            if digits:
                ev: Dict[str, Any] = {"type": "dtmf", "digits": digits}
            elif speech and not silence:
                try:
                    conf = float(params.get("Confidence", ""))
                except ValueError:
                    conf = None
                ev = {"type": "speech", "text": speech, "confidence": conf}
            else:
                ev = {"type": "silence"}
            turn = self._after_turn(call_id, self.engine.event(call_id, ev))
            return turn, self._bump_step(call_id)

    def _get_step(self, call_id: str) -> int:
        row = self.db.one("SELECT state FROM calls WHERE id=?", (call_id,))
        return int(json.loads(row["state"] or "{}").get("step", 0))

    def _bump_step(self, call_id: str) -> int:
        row = self.db.one("SELECT state FROM calls WHERE id=?", (call_id,))
        st = json.loads(row["state"] or "{}")
        st["step"] = int(st.get("step", 0)) + 1
        self.db.execute("UPDATE calls SET state=? WHERE id=?", (json.dumps(st, ensure_ascii=False), call_id))
        return st["step"]

    def twilio_status(self, call_id: str, call_status: str) -> None:
        call = self.db.one("SELECT * FROM calls WHERE id=?", (call_id,))
        if not call or call["ended_at"] is not None:
            return
        if call_status in ("no-answer", "busy", "failed", "canceled"):
            self.end_call(call_id, call_status.replace("-", "_"), f"twilio {call_status}")
        elif call_status == "completed":
            self.end_call(call_id, "dropped" if call["answered_at"] else "no_answer", "twilio completed")

    # ------------------------------------------------------------------ WhatsApp
    def _queue_whatsapp(self, respondent_id: int, campaign_id: int) -> None:
        r = self.db.one("SELECT * FROM respondents WHERE id=?", (respondent_id,))
        if not r or not r["whatsapp"]:
            return
        if self.db.one("SELECT id FROM whatsapp_messages WHERE respondent_id=? AND direction='out'", (respondent_id,)):
            return
        c = self.db.one("SELECT * FROM campaigns WHERE id=?", (campaign_id,))
        survey = json.loads(self.db.one("SELECT definition FROM surveys WHERE id=?", (c["survey_id"],))["definition"])
        body = self.whatsapp_summary(survey, r)
        msg_id = self.db.insert(
            "INSERT INTO whatsapp_messages (campaign_id, respondent_id, phone, direction, body, status, created_at) VALUES (?,?,?,?,?,?,?)",
            (campaign_id, respondent_id, r["phone"], "out", body, "queued", time.time()))
        self._send_whatsapp(msg_id)

    def whatsapp_summary(self, survey: Dict[str, Any], r: Dict[str, Any]) -> str:
        lang = r["lang"] if r["lang"] in survey["languages"] else survey["default_language"]
        default = survey["default_language"]
        latest = self._latest_answers(r["id"])
        lines = [i18n.t(lang, "wa_header", title=survey["title"])]
        for q in survey["questions"]:
            a = latest.get(q["id"])
            if not a or a["skipped"]:
                continue
            qtext = sv.pick_text(q["text"], lang, default)[0]
            if q["type"] == "open":
                shown = a["transcript"] or "(voice answer recorded)"
            elif q["type"] == "yesno":
                shown = i18n.t(lang, "yes_word" if a["value"] == "yes" else "no_word")
            elif q["type"] == "choice":
                shown = sv.pick_text(q["options"][int(a["value"]) - 1]["label"], lang, default)[0]
            else:
                shown = f"{a['value']}/{q['scale_max']}"
            lines.append(f"- {qtext} {shown}")
        extra = survey["whatsapp_followup"]
        if extra:
            lines.append(sv.pick_text(extra, lang, default)[0])
        lines.append(i18n.t(lang, "wa_footer"))
        return "\n".join(lines)

    def _send_whatsapp(self, msg_id: int) -> None:
        m = self.db.one("SELECT * FROM whatsapp_messages WHERE id=?", (msg_id,))
        try:
            sid = self.provider.send_whatsapp(m["phone"], m["body"], m["media_url"])
            self.db.execute("UPDATE whatsapp_messages SET status='sent', provider_sid=?, sent_at=?, error=NULL WHERE id=?", (sid, time.time(), msg_id))
        except NotConfigured as e:
            self.db.execute("UPDATE whatsapp_messages SET status='not_sent', error=? WHERE id=?", (str(e), msg_id))
        except ProviderError as e:
            self.db.execute("UPDATE whatsapp_messages SET status='failed', error=? WHERE id=?", (str(e), msg_id))

    def retry_whatsapp(self, campaign_id: int) -> Dict[str, int]:
        sent = 0
        for m in self.db.query("SELECT id FROM whatsapp_messages WHERE campaign_id=? AND direction='out' AND status IN ('not_sent','failed','queued')", (campaign_id,)):
            self._send_whatsapp(m["id"])
            if self.db.one("SELECT status FROM whatsapp_messages WHERE id=?", (m["id"],))["status"] == "sent":
                sent += 1
        return {"sent": sent}

    def whatsapp_inbound(self, phone_raw: str, body: str, media_url: str = "", provider_sid: str = "") -> bool:
        phone = phone_raw.replace("whatsapp:", "").strip()
        r = self.db.one("SELECT * FROM respondents WHERE phone=? ORDER BY id DESC LIMIT 1", (phone,))
        self.db.insert(
            "INSERT INTO whatsapp_messages (campaign_id, respondent_id, phone, direction, body, media_url, status, provider_sid, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (r["campaign_id"] if r else None, r["id"] if r else None, phone, "in", body, media_url or None, "received", provider_sid or None, time.time()))
        return r is not None

    def list_whatsapp(self, campaign_id: int, limit: int = 200) -> List[Dict[str, Any]]:
        return self.db.query("SELECT * FROM whatsapp_messages WHERE campaign_id=? ORDER BY id DESC LIMIT ?", (campaign_id, limit))

    # ------------------------------------------------------------------ answers & reports
    def _latest_answers(self, respondent_id: int) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for a in self.db.query("SELECT * FROM answers WHERE respondent_id=? ORDER BY id", (respondent_id,)):
            if a["skipped"] and a["method"] == "timeout" and a["qid"] in out and not out[a["qid"]]["skipped"]:
                continue
            out[a["qid"]] = a
        return out

    def _latest_for_campaign(self, campaign_id: int) -> Dict[int, Dict[str, Dict[str, Any]]]:
        out: Dict[int, Dict[str, Dict[str, Any]]] = {}
        for a in self.db.query("SELECT * FROM answers WHERE campaign_id=? ORDER BY id", (campaign_id,)):
            per = out.setdefault(a["respondent_id"], {})
            prev = per.get(a["qid"])
            if a["skipped"] and a["method"] == "timeout" and prev is not None and not prev["skipped"]:
                continue
            per[a["qid"]] = a
        return out

    def _campaign_survey(self, campaign_id: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        c = self._campaign_row(campaign_id)
        survey = json.loads(self.db.one("SELECT definition FROM surveys WHERE id=?", (c["survey_id"],))["definition"])
        return c, survey

    def metrics(self, campaign_id: int) -> Dict[str, Any]:
        c, survey = self._campaign_survey(campaign_id)
        calls = {r["status"]: r["n"] for r in self.db.query("SELECT status, COUNT(*) n FROM calls WHERE campaign_id=? GROUP BY status", (campaign_id,))}
        placed = sum(v for k, v in calls.items() if k != "queued")
        answered = int(self.db.scalar("SELECT COUNT(*) FROM calls WHERE campaign_id=? AND answered_at IS NOT NULL", (campaign_id,), 0))
        completed = calls.get("completed", 0)
        resp = {r["status"]: r["n"] for r in self.db.query("SELECT status, COUNT(*) n FROM respondents WHERE campaign_id=? GROUP BY status", (campaign_id,))}
        total_resp = sum(resp.values())
        methods = {r["method"]: r["n"] for r in self.db.query(
            "SELECT method, COUNT(*) n FROM answers WHERE campaign_id=? AND skipped=0 GROUP BY method", (campaign_id,))}
        voice, dtmf = methods.get("voice", 0), methods.get("dtmf", 0)
        agg = self.db.query(
            "SELECT COUNT(*) n, SUM(low_confidence) low, SUM(corrections>0) corrected, SUM(skipped) skipped, AVG(CASE WHEN method='voice' AND skipped=0 THEN confidence END) conf "
            "FROM answers WHERE campaign_id=?", (campaign_id,))[0]
        # answered only through the keypad: respondents whose every captured answer was a keypad press
        keypad_only_resp = int(self.db.scalar(
            "SELECT COUNT(*) FROM (SELECT respondent_id FROM answers WHERE campaign_id=? AND skipped=0 GROUP BY respondent_id "
            "HAVING SUM(method='voice')=0)", (campaign_id,), 0))
        latest_all = self._latest_for_campaign(campaign_id)
        questions = []
        for q in survey["questions"]:
            rows = [per[q["id"]] for per in latest_all.values() if q["id"] in per]
            real = [a for a in rows if not a["skipped"]]
            entry: Dict[str, Any] = {"id": q["id"], "type": q["type"], "text": sv.pick_text(q["text"], survey["default_language"], survey["default_language"])[0],
                                     "answered": len(real), "skipped": len(rows) - len(real),
                                     "low_confidence": sum(1 for a in real if a["low_confidence"]),
                                     "voice": sum(1 for a in real if a["method"] == "voice"), "keypad": sum(1 for a in real if a["method"] == "dtmf")}
            if q["type"] == "rating":
                dist = {str(i): 0 for i in range(1, q["scale_max"] + 1)}
                for a in real:
                    dist[a["value"]] = dist.get(a["value"], 0) + 1
                entry["distribution"] = dist
                vals = [int(a["value"]) for a in real]
                entry["mean"] = round(sum(vals) / len(vals), 2) if vals else None
            elif q["type"] == "yesno":
                entry["distribution"] = {"yes": sum(1 for a in real if a["value"] == "yes"), "no": sum(1 for a in real if a["value"] == "no")}
            elif q["type"] == "choice":
                dist = {sv.pick_text(o["label"], survey["default_language"], survey["default_language"])[0]: 0 for o in q["options"]}
                for a in real:
                    dist[a["display"]] = dist.get(a["display"], 0) + 1
                entry["distribution"] = dist
            questions.append(entry)
        return {
            "campaign": self.get_campaign(campaign_id),
            "calls": {"placed": placed, "answered": answered, "completed": completed, "declined": calls.get("declined", 0),
                      "no_answer": calls.get("no_answer", 0), "busy": calls.get("busy", 0), "dropped": calls.get("dropped", 0),
                      "failed": calls.get("failed", 0), "no_response": calls.get("no_response", 0),
                      "active": sum(calls.get(s, 0) for s in ACTIVE_CALL)},
            "respondents": {"total": total_resp, **{k: resp.get(k, 0) for k in ("pending", "calling", "completed", "declined", "failed")}},
            "rates": {"answer_rate": round(answered / placed, 3) if placed else None,
                      "completion_rate": round(completed / answered, 3) if answered else None,
                      "respondent_completion": round(resp.get("completed", 0) / total_resp, 3) if total_resp else None},
            "input": {"voice": voice, "keypad": dtmf, "voice_share": round(voice / (voice + dtmf), 3) if voice + dtmf else None,
                      "keypad_only_respondents": keypad_only_resp},
            "quality": {"answers": int(agg["n"] or 0), "low_confidence": int(agg["low"] or 0), "corrected": int(agg["corrected"] or 0),
                        "skipped": int(agg["skipped"] or 0), "avg_voice_confidence": round(agg["conf"], 3) if agg["conf"] is not None else None},
            "questions": questions,
            "generated_at": time.time(),
        }

    def respondent_list(self, campaign_id: int, status: str = "", low_only: bool = False, limit: int = 500, offset: int = 0) -> Dict[str, Any]:
        c, survey = self._campaign_survey(campaign_id)
        sql, params = "SELECT * FROM respondents WHERE campaign_id=?", [campaign_id]
        if status:
            sql += " AND status=?"
            params.append(status)
        rows = self.db.query(sql + " ORDER BY id", params)
        latest_all = self._latest_for_campaign(campaign_id)
        out = []
        for r in rows:
            answers = latest_all.get(r["id"], {})
            if low_only and not any(a["low_confidence"] for a in answers.values()):
                continue
            out.append(self._respondent_view(r, survey, answers))
        total = len(out)
        return {"total": total, "items": out[offset:offset + limit]}

    def _respondent_view(self, r: Dict[str, Any], survey: Dict[str, Any], answers: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        items = []
        for q in survey["questions"]:
            a = answers.get(q["id"])
            if not a:
                continue
            items.append({"qid": q["id"], "type": q["type"], "question": sv.pick_text(q["text"], survey["default_language"], survey["default_language"])[0],
                          "value": a["value"], "display": a["display"], "transcript": a["transcript"], "lang": a["lang"],
                          "detected_lang": a["detected_lang"], "confidence": a["confidence"], "method": a["method"],
                          "low_confidence": bool(a["low_confidence"]), "confirmed": bool(a["confirmed"]),
                          "corrections": a["corrections"], "skipped": bool(a["skipped"]), "audio": a["audio"]})
        return {"id": r["id"], "phone": r["phone"], "name": r["name"], "lang": r["lang"], "language": i18n.LANGS.get(r["lang"], {}).get("name", r["lang"]),
                "whatsapp": bool(r["whatsapp"]), "status": r["status"], "attempts": r["attempts"], "last_outcome": r["last_outcome"],
                "next_attempt_at": r["next_attempt_at"], "answers": items,
                "low_confidence": any(i["low_confidence"] for i in items)}

    def call_log(self, call_id: str) -> Dict[str, Any]:
        call = self.get_call(call_id)
        events = self.db.query("SELECT ts, kind, data FROM events WHERE call_id=? ORDER BY id", (call_id,))
        for e in events:
            e["data"] = json.loads(e["data"])
        return {"call": {k: v for k, v in call.items() if k != "state"}, "events": events}

    def respondent_calls(self, respondent_id: int) -> List[Dict[str, Any]]:
        return self.db.query("SELECT id, status, attempt_no, created_at, answered_at, ended_at, end_reason FROM calls WHERE respondent_id=? ORDER BY created_at", (respondent_id,))

    # ------------------------------------------------------------------ exports
    def export_json(self, campaign_id: int) -> Dict[str, Any]:
        c, survey = self._campaign_survey(campaign_id)
        latest_all = self._latest_for_campaign(campaign_id)
        respondents = [self._respondent_view(r, survey, latest_all.get(r["id"], {}))
                       for r in self.db.query("SELECT * FROM respondents WHERE campaign_id=? ORDER BY id", (campaign_id,))]
        return {"exported_at": datetime.now(timezone.utc).isoformat(), "campaign": self.get_campaign(campaign_id),
                "survey": survey, "metrics": self.metrics(campaign_id), "respondents": respondents}

    def export_csv(self, campaign_id: int, layout: str = "wide") -> str:
        c, survey = self._campaign_survey(campaign_id)
        buf = io.StringIO()
        w = csv.writer(buf)
        resp_rows = self.db.query("SELECT * FROM respondents WHERE campaign_id=? ORDER BY id", (campaign_id,))
        latest_all = self._latest_for_campaign(campaign_id)
        if layout == "long":
            w.writerow(["respondent_id", "phone", "name", "language", "status", "question_id", "question", "type", "value", "display",
                        "transcript", "detected_language", "confidence", "input_method", "low_confidence", "confirmed", "corrections", "skipped", "audio_ref", "answered_at"])
            for r in resp_rows:
                latest = latest_all.get(r["id"], {})
                for q in survey["questions"]:
                    a = latest.get(q["id"])
                    if not a:
                        continue
                    w.writerow([r["id"], r["phone"], r["name"], r["lang"], r["status"], q["id"], sv.pick_text(q["text"], survey["default_language"], survey["default_language"])[0],
                                q["type"], a["value"] if a["value"] is not None else "", a["display"] or "", a["transcript"] or "", a["detected_lang"] or "",
                                a["confidence"] if a["confidence"] is not None else "", a["method"], a["low_confidence"], a["confirmed"], a["corrections"],
                                a["skipped"], a["audio"] or "", datetime.fromtimestamp(a["created_at"], timezone.utc).isoformat()])
        else:
            head = ["respondent_id", "phone", "name", "language", "whatsapp", "status", "attempts", "last_outcome"]
            for q in survey["questions"]:
                head += [f"{q['id']}_value", f"{q['id']}_transcript", f"{q['id']}_confidence", f"{q['id']}_method", f"{q['id']}_low_confidence"]
            w.writerow(head)
            for r in resp_rows:
                latest = latest_all.get(r["id"], {})
                row = [r["id"], r["phone"], r["name"], r["lang"], r["whatsapp"], r["status"], r["attempts"], r["last_outcome"] or ""]
                for q in survey["questions"]:
                    a = latest.get(q["id"])
                    if not a or a["skipped"]:
                        row += ["", "", "", "", ""]
                    else:
                        shown = a["display"] if q["type"] == "choice" else (a["value"] if a["value"] is not None else "")
                        row += [shown, a["transcript"] or "", a["confidence"] if a["confidence"] is not None else "", a["method"], a["low_confidence"]]
                w.writerow(row)
        return buf.getvalue()

    # ------------------------------------------------------------------ audio
    def save_audio(self, call_id: str, data: bytes, content_type: str) -> str:
        self.get_call(call_id)
        ext = ".webm"
        if "ogg" in content_type:
            ext = ".ogg"
        elif "mp4" in content_type or "aac" in content_type:
            ext = ".m4a"
        elif "wav" in content_type:
            ext = ".wav"
        folder = self.cfg.audio_dir / call_id
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{int(time.time() * 1000)}{ext}"
        (folder / name).write_bytes(data)
        return f"{call_id}/{name}"
