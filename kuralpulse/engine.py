"""The call engine: a telephony-agnostic state machine that runs one survey call.

A telephony adapter (the browser line or Twilio) answers a call and then feeds the engine
events: speech (text + recogniser confidence), dtmf (a keypad digit) or silence. The engine
replies with a Turn: what to say, how to listen next, and whether the call is over.

Everything the engine needs to continue a call lives in the database (calls.state), so a call
survives a server restart and a dropped respondent resumes at the first unanswered question.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from . import i18n, nlu, survey as sv
from .config import Config
from .db import Database

FLAG_LOW = 1


@dataclass
class Turn:
    say: List[Dict[str, str]] = field(default_factory=list)  # [{"text":..., "lang":"ta"}]
    listen: Optional[Dict[str, Any]] = None
    end: Optional[str] = None  # None | completed | declined | no_response
    label: str = ""
    progress: Optional[Dict[str, int]] = None
    lang: str = "en"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "say": [{"text": s["text"], "lang": s["lang"], "bcp47": i18n.bcp47(s["lang"])} for s in self.say],
            "listen": self.listen,
            "end": self.end,
            "label": self.label,
            "progress": self.progress,
            "lang": self.lang,
        }


@dataclass
class Ctx:
    call: Dict[str, Any]
    respondent: Dict[str, Any]
    campaign: Dict[str, Any]
    survey: Dict[str, Any]
    state: Dict[str, Any]

    @property
    def lang(self) -> str:
        return self.state["lang"]

    @property
    def settings(self) -> Dict[str, Any]:
        return self.survey["settings"]


class Engine:
    def __init__(self, db: Database, cfg: Config):
        self.db = db
        self.cfg = cfg
        self._locks: Dict[str, threading.RLock] = {}
        self._guard = threading.Lock()

    # ------------------------------------------------------------------ plumbing
    def lock(self, call_id: str) -> threading.RLock:
        with self._guard:
            lk = self._locks.get(call_id)
            if lk is None:
                lk = self._locks[call_id] = threading.RLock()
            return lk

    def forget(self, call_id: str) -> None:
        with self._guard:
            self._locks.pop(call_id, None)

    def _load(self, call_id: str) -> Ctx:
        call = self.db.one("SELECT * FROM calls WHERE id=?", (call_id,))
        if not call:
            raise KeyError(f"unknown call {call_id}")
        respondent = self.db.one("SELECT * FROM respondents WHERE id=?", (call["respondent_id"],))
        campaign = self.db.one("SELECT * FROM campaigns WHERE id=?", (call["campaign_id"],))
        row = self.db.one("SELECT definition FROM surveys WHERE id=?", (campaign["survey_id"],))
        survey = json.loads(row["definition"])
        state = json.loads(call["state"] or "{}")
        return Ctx(call, respondent, campaign, survey, state)

    def _log(self, call_id: str, kind: str, data: Dict[str, Any]) -> None:
        self.db.insert(
            "INSERT INTO events (call_id, ts, kind, data) VALUES (?,?,?,?)",
            (call_id, time.time(), kind, json.dumps(data, ensure_ascii=False)),
        )

    def _save_state(self, ctx: Ctx) -> None:
        self.db.execute(
            "UPDATE calls SET state=?, last_activity=? WHERE id=?",
            (json.dumps(ctx.state, ensure_ascii=False), time.time(), ctx.call["id"]),
        )

    def _finish(self, ctx: Ctx, turn: Turn) -> Turn:
        turn.lang = ctx.lang
        q = sv.find_question(ctx.survey, ctx.state.get("qid") or "") if ctx.state.get("qid") else None
        total = len(ctx.survey["questions"])
        if q is not None and ctx.state.get("phase") in ("question", "confirm"):
            turn.progress = {"index": sv.question_position(ctx.survey, q["id"]) + 1, "total": total}
        turn.label = self._label(ctx, turn)
        for item in turn.say:
            self._log(ctx.call["id"], "say", {"text": item["text"], "lang": item["lang"], "phase": ctx.state.get("phase")})
        self._save_state(ctx)
        return turn

    def _label(self, ctx: Ctx, turn: Turn) -> str:
        if turn.end:
            return {"completed": "Completed", "declined": "Declined", "no_response": "No response"}[turn.end]
        phase = ctx.state.get("phase")
        if phase == "consent":
            return "Consent"
        if phase == "langmenu":
            return "Choosing language"
        if phase == "confirm":
            return f"Confirming Q{turn.progress['index']} of {turn.progress['total']}" if turn.progress else "Confirming"
        if phase == "question" and turn.progress:
            suffix = " (keypad only)" if ctx.state.get("keypad_only") else ""
            return f"Q{turn.progress['index']} of {turn.progress['total']}{suffix}"
        return ""

    # ------------------------------------------------------------------ speech building
    def _s(self, lang: str, key: str, **kw: Any) -> Dict[str, str]:
        return {"text": i18n.t(lang, key, **kw), "lang": lang}

    def _langs_allowed(self, ctx: Ctx) -> Set[str]:
        if ctx.survey["language_mode"] == "mixed":
            return set(ctx.survey["languages"]) | {"en"}
        return {ctx.lang, "en"}

    def _question_say(self, ctx: Ctx, q: Dict[str, Any]) -> List[Dict[str, str]]:
        lang = ctx.lang
        default = ctx.survey["default_language"]
        text, text_lang = sv.pick_text(q["text"], lang, default)
        out: List[Dict[str, str]] = [{"text": text, "lang": text_lang}]
        if q["type"] == "rating":
            out.append(self._s(lang, "rating_prompt", max=q["scale_max"]))
        elif q["type"] == "yesno":
            out.append(self._s(lang, "yesno_prompt"))
        elif q["type"] == "choice":
            out.append(self._s(lang, "choice_prompt"))
            for n, opt in enumerate(q["options"], start=1):
                label, label_lang = sv.pick_text(opt["label"], lang, default)
                out.append(self._s(label_lang, "choice_option", label=label, n=n))
        else:
            out.append(self._s(lang, "open_prompt", sec=q["max_seconds"]))
        return out

    def _listen_for(self, ctx: Ctx, q: Dict[str, Any]) -> Dict[str, Any]:
        timeout = ctx.settings["listen_timeout"]
        spec: Dict[str, Any] = {"timeout": timeout, "bcp47": i18n.bcp47(ctx.lang), "qtype": q["type"], "digits": 1}
        if ctx.state.get("keypad_only"):
            spec["mode"] = "dtmf"
        elif q["type"] == "open":
            spec["mode"] = "record"
            spec["max_seconds"] = q["max_seconds"]
            spec["timeout"] = max(timeout, 8)
        else:
            spec["mode"] = "speech_dtmf"
            smax = q.get("scale_max", 0)
            nopt = len(q.get("options", []))
            spec["hints"] = nlu.hints(ctx.lang, q["type"], smax, nopt)
        return spec

    def _ask(self, ctx: Ctx, q: Dict[str, Any], prefix: Optional[List[Dict[str, str]]] = None) -> Turn:
        ctx.state.update(phase="question", qid=q["id"], pending=None)
        say = list(prefix or [])
        if not ctx.state.get("hint_given"):
            ctx.state["hint_given"] = True
            say.append(self._s(ctx.lang, "first_hint"))
        say.extend(self._question_say(ctx, q))
        return self._finish(ctx, Turn(say=say, listen=self._listen_for(ctx, q)))

    # ------------------------------------------------------------------ resume
    def _answered_map(self, ctx: Ctx) -> Dict[str, Any]:
        rows = self.db.query(
            "SELECT qid, value, skipped, method FROM answers WHERE respondent_id=? ORDER BY id",
            (ctx.respondent["id"],),
        )
        done: Dict[str, Any] = {}
        for r in rows:
            q = sv.find_question(ctx.survey, r["qid"])
            if q is None:
                continue
            if r["skipped"] and r["method"] == "timeout":
                done.pop(r["qid"], None)  # timed-out skips are asked again on the next attempt
                continue
            done[r["qid"]] = None if r["skipped"] else self._typed(q, r["value"])
        return done

    @staticmethod
    def _typed(q: Dict[str, Any], value: Optional[str]) -> Any:
        if value is None:
            return None
        if q["type"] in ("rating", "choice"):
            try:
                return int(value)
            except ValueError:
                return None
        return value

    def _resume_point(self, ctx: Ctx) -> Optional[Dict[str, Any]]:
        done = self._answered_map(ctx)
        q: Optional[Dict[str, Any]] = ctx.survey["questions"][0]
        guard = 0
        while q is not None and q["id"] in done and guard < 200:
            q = sv.next_question(ctx.survey, q, done[q["id"]])
            guard += 1
        return q

    # ------------------------------------------------------------------ lifecycle
    def begin(self, call_id: str) -> Turn:
        """Called once, when the respondent picks up."""
        with self.lock(call_id):
            ctx = self._load(call_id)
            if ctx.state.get("phase"):
                return self._repeat(ctx)
            lang = ctx.respondent["lang"]
            if lang not in ctx.survey["languages"]:
                lang = ctx.survey["default_language"]
            ctx.state = {"lang": lang, "phase": "consent", "retries": 0, "consent_tries": 0, "lang_tries": 0,
                         "lang_offered": False, "consecutive_skips": 0, "corrections": 0, "keypad_only": False,
                         "hint_given": False}
            self._log(call_id, "begin", {"lang": lang, "attempt": ctx.call["attempt_no"]})
            if ctx.respondent["consented"]:
                q = self._resume_point(ctx)
                had_answers = bool(self._answered_map(ctx))
                if q is None:
                    return self._end(ctx, "completed")
                prefix = [self._s(lang, "resume")] if had_answers else []
                return self._ask(ctx, q, prefix)
            return self._consent_turn(ctx, retry=False)

    def _consent_turn(self, ctx: Ctx, retry: bool) -> Turn:
        lang = ctx.lang
        ctx.state["phase"] = "consent"
        if retry:
            say = [self._s(lang, "consent_retry")]
        else:
            script, script_lang = sv.pick_text(ctx.survey["consent_script"], lang, ctx.survey["default_language"]) \
                if ctx.survey["consent_script"] else ("", lang)
            if script:
                say = [{"text": script, "lang": script_lang}, self._s(lang, "consent_tail")]
            else:
                say = [self._s(lang, "greeting", org=ctx.survey["org_name"], title=ctx.survey["title"],
                               minutes=sv.estimated_minutes(ctx.survey)), self._s(lang, "consent_tail")]
        listen = {"mode": "speech_dtmf", "timeout": ctx.settings["listen_timeout"], "bcp47": i18n.bcp47(lang),
                  "qtype": "yesno", "digits": 1, "hints": nlu.hints(lang, "yesno")}
        return self._finish(ctx, Turn(say=say, listen=listen))

    def _end(self, ctx: Ctx, outcome: str, say: Optional[List[Dict[str, str]]] = None) -> Turn:
        lang = ctx.lang
        if say is None:
            say = {
                "completed": [self._s(lang, "thanks")],
                "declined": [self._s(lang, "declined_bye")],
                "no_response": [self._s(lang, "silent_bye")],
            }[outcome]
        ctx.state.update(phase="end", pending=None, outcome=outcome)
        self._log(ctx.call["id"], "end", {"outcome": outcome})
        return self._finish(ctx, Turn(say=say, listen=None, end=outcome))

    def _repeat(self, ctx: Ctx) -> Turn:
        """Say the current prompt again (the respondent pressed star, or the line asked us to re-prompt)."""
        phase = ctx.state.get("phase")
        if phase == "consent":
            return self._consent_turn(ctx, retry=False)
        if phase == "langmenu":
            return self._lang_menu(ctx)
        if phase == "confirm" and ctx.state.get("pending"):
            q = sv.find_question(ctx.survey, ctx.state["qid"])
            return self._confirm_turn(ctx, q, ctx.state["pending"])
        if phase == "question":
            q = sv.find_question(ctx.survey, ctx.state["qid"])
            return self._ask(ctx, q)
        return self._finish(ctx, Turn(end=ctx.state.get("outcome")))

    # ------------------------------------------------------------------ events
    def event(self, call_id: str, ev: Dict[str, Any]) -> Turn:
        with self.lock(call_id):
            ctx = self._load(call_id)
            if ctx.call["ended_at"] is not None or ctx.state.get("phase") == "end":
                return Turn(end=ctx.state.get("outcome") or "no_response", lang=ctx.state.get("lang", "en"))
            if not ctx.state.get("phase"):
                return self.begin(call_id)
            ev = self._clean_event(ev)
            self._log(call_id, "input", ev)
            phase = ctx.state["phase"]
            if ev["type"] == "dtmf" and ev["digits"] == "*" and phase in ("consent", "question", "confirm", "langmenu"):
                return self._repeat(ctx)
            if phase == "consent":
                return self._on_consent(ctx, ev)
            if phase == "langmenu":
                return self._on_langmenu(ctx, ev)
            if phase == "question":
                return self._on_question(ctx, ev)
            if phase == "confirm":
                return self._on_confirm(ctx, ev)
            return self._end(ctx, "no_response")

    @staticmethod
    def _clean_event(ev: Dict[str, Any]) -> Dict[str, Any]:
        kind = ev.get("type")
        if kind == "dtmf":
            digits = "".join(c for c in str(ev.get("digits", "")) if c in "0123456789*#")
            return {"type": "dtmf", "digits": digits[:1]} if digits else {"type": "silence"}
        if kind == "speech":
            text = str(ev.get("text") or "").strip()[:2000]
            conf = ev.get("confidence")
            try:
                conf = None if conf is None else max(0.0, min(1.0, float(conf)))
            except (TypeError, ValueError):
                conf = None
            if conf == 0.0:
                conf = None  # some recognisers report 0 when they do not know
            audio = ev.get("audio") if isinstance(ev.get("audio"), str) else None
            return {"type": "speech", "text": text, "confidence": conf, "audio": audio}
        return {"type": "silence"}

    def _conf(self, ev: Dict[str, Any]) -> float:
        if ev["type"] == "dtmf":
            return 1.0
        return ev["confidence"] if ev.get("confidence") is not None else self.cfg.default_stt_conf

    # ------------------------------------------------------------------ consent
    def _yesno_input(self, ctx: Ctx, ev: Dict[str, Any]) -> Optional[str]:
        """'yes' / 'no' from a keypad press or speech, else None (unclear)."""
        if ev["type"] == "dtmf":
            return {"1": "yes", "2": "no"}.get(ev["digits"])
        if ev["type"] != "speech" or not ev["text"]:
            return None
        if self._conf(ev) < ctx.settings["reject_conf"]:
            return None
        langs = self._langs_allowed(ctx) | {ctx.lang}
        p = nlu.parse_yesno(ev["text"], langs, ctx.lang)
        if p.detail == "ok":
            return p.value
        d = nlu.parse_choice(ev["text"], [[], []], langs, ctx.lang)
        if d.detail == "ok":
            return "yes" if d.value == 1 else "no"
        return None

    def _on_consent(self, ctx: Ctx, ev: Dict[str, Any]) -> Turn:
        answer = self._yesno_input(ctx, ev)
        if answer == "yes":
            self.db.execute("UPDATE respondents SET consented=1 WHERE id=?", (ctx.respondent["id"],))
            ctx.respondent["consented"] = 1
            self._log(ctx.call["id"], "consent", {"given": True, "method": ev["type"]})
            q = self._resume_point(ctx) or ctx.survey["questions"][0]
            return self._ask(ctx, q)
        if answer == "no":
            self._log(ctx.call["id"], "consent", {"given": False, "method": ev["type"]})
            return self._end(ctx, "declined")
        ctx.state["consent_tries"] += 1
        if ctx.state["consent_tries"] > max(ctx.settings["max_retries"], 1):
            return self._end(ctx, "no_response")
        return self._consent_turn(ctx, retry=True)

    # ------------------------------------------------------------------ language menu
    def _lang_menu(self, ctx: Ctx) -> Turn:
        ctx.state["phase"] = "langmenu"
        langs = ctx.survey["languages"]
        say = [self._s(ctx.lang, "lang_menu_intro")]
        for n, code in enumerate(langs, start=1):
            say.append(self._s(code, "lang_press", endonym=i18n.endonym(code), n=n))
        listen = {"mode": "speech_dtmf", "timeout": ctx.settings["listen_timeout"], "bcp47": i18n.bcp47(ctx.lang),
                  "qtype": "language", "digits": 1}
        return self._finish(ctx, Turn(say=say, listen=listen))

    def _on_langmenu(self, ctx: Ctx, ev: Dict[str, Any]) -> Turn:
        langs = ctx.survey["languages"]
        text = ev["digits"] if ev["type"] == "dtmf" else ev.get("text", "")
        chosen = nlu.parse_language_choice(text, langs) if ev["type"] != "silence" else None
        q = sv.find_question(ctx.survey, ctx.state["qid"])
        if chosen:
            ctx.state.update(lang=chosen, retries=0, keypad_only=False, lang_tries=0)
            self.db.execute("UPDATE respondents SET lang=? WHERE id=?", (chosen, ctx.respondent["id"]))
            self._log(ctx.call["id"], "language_switch", {"to": chosen})
            return self._ask(ctx, q, [self._s(chosen, "lang_switched", endonym=i18n.endonym(chosen))])
        ctx.state["lang_tries"] += 1
        if ctx.state["lang_tries"] >= 2:
            ctx.state["lang_tries"] = 0
            return self._ask(ctx, q)
        return self._lang_menu(ctx)

    # ------------------------------------------------------------------ questions
    def _capture(self, ctx: Ctx, q: Dict[str, Any], ev: Dict[str, Any]) -> Dict[str, Any]:
        """Turn an input event into {'ok':bool, ...}. ok=False carries a reason."""
        qtype = q["type"]
        if ev["type"] == "silence":
            return {"ok": False, "reason": "silence"}

        if ev["type"] == "dtmf":
            d = ev["digits"]
            if d == "#" and q.get("optional"):
                return {"ok": True, "skip": True, "method": "dtmf"}
            if qtype == "open" or not d.isdigit():
                return {"ok": False, "reason": "invalid_key"}
            n = int(d)
            if qtype == "rating" and 1 <= n <= q["scale_max"]:
                value, display = n, str(n)
            elif qtype == "yesno" and n in (1, 2):
                value = "yes" if n == 1 else "no"
                display = value
            elif qtype == "choice" and 1 <= n <= len(q["options"]):
                value = n
                display = sv.pick_text(q["options"][n - 1]["label"], ctx.survey["default_language"], ctx.survey["default_language"])[0]
            else:
                return {"ok": False, "reason": "invalid_key"}
            return {"ok": True, "value": value, "display": display, "transcript": "", "confidence": 1.0,
                    "method": "dtmf", "detected_lang": None, "audio": None, "low": False}

        # speech
        text = ev["text"]
        conf = self._conf(ev)
        reject, accept = ctx.settings["reject_conf"], ctx.settings["accept_conf"]
        langs = self._langs_allowed(ctx)
        detected, _mixed = nlu.detect_language(text, ctx.lang) if text else (None, False)

        if qtype == "open":
            if not text and not ev.get("audio"):
                return {"ok": False, "reason": "silence"}
            if not text:  # audio only: nothing to read back, keep the recording and flag it
                return {"ok": True, "value": None, "display": "", "transcript": "", "confidence": 0.0,
                        "method": "voice", "detected_lang": None, "audio": ev.get("audio"), "low": True}
            cand = {"ok": True, "value": None, "display": "", "transcript": text, "confidence": round(conf, 3),
                    "method": "voice", "detected_lang": detected, "audio": ev.get("audio"), "low": conf < accept}
            if conf < reject:
                return {"ok": False, "reason": "low_confidence", "candidate": cand}
            return cand

        if not text:
            return {"ok": False, "reason": "silence"}
        if qtype == "rating":
            p = nlu.parse_rating(text, q["scale_max"], langs, ctx.lang)
        elif qtype == "yesno":
            p = nlu.parse_yesno(text, langs, ctx.lang)
        else:
            options = []
            for opt in q["options"]:
                variants: List[str] = []
                for code, label in opt["label"].items():
                    if code in langs or ctx.survey["language_mode"] == "mixed":
                        variants.append(label)
                variants.extend(opt["keywords"])
                options.append(variants)
            p = nlu.parse_choice(text, options, langs, ctx.lang)
        if p.detail != "ok":
            return {"ok": False, "reason": "no_match" if p.detail in ("no_match", "out_of_range", "ambiguous") else p.detail,
                    "text": text, "detected_lang": p.lang or detected}
        eff = round(conf * p.certainty, 3)
        if eff < reject:
            return {"ok": False, "reason": "low_confidence", "text": text, "detected_lang": p.lang or detected}
        if qtype == "choice":
            value = int(p.value)
            display = sv.pick_text(q["options"][value - 1]["label"], ctx.survey["default_language"], ctx.survey["default_language"])[0]
        elif qtype == "yesno":
            value, display = p.value, p.value
        else:
            value, display = int(p.value), str(int(p.value))
        return {"ok": True, "value": value, "display": display, "transcript": text, "confidence": eff,
                "method": "voice", "detected_lang": p.lang or detected, "audio": ev.get("audio"), "low": eff < accept}

    def _on_question(self, ctx: Ctx, ev: Dict[str, Any]) -> Turn:
        q = sv.find_question(ctx.survey, ctx.state["qid"])
        res = self._capture(ctx, q, ev)
        if not res["ok"]:
            return self._fail(ctx, q, res)
        if res.get("skip"):
            return self._record_skip(ctx, q, "skip")
        ctx.state["consecutive_skips"] = 0
        mode = ctx.settings["confirm_mode"]
        needs_confirm = mode == "always" or (mode == "speech" and res["method"] == "voice")
        if q["type"] == "open" and not res["transcript"]:
            needs_confirm = False  # nothing to read back
        if ctx.state["corrections"] >= 3 and needs_confirm:
            needs_confirm = False  # stop the loop; keep the last capture but flag it
            res["low"] = True
        pending = {k: res.get(k) for k in ("value", "display", "transcript", "confidence", "method", "detected_lang", "audio", "low")}
        if needs_confirm:
            ctx.state.update(phase="confirm", pending=pending, confirm_tries=0)
            return self._confirm_turn(ctx, q, pending)
        return self._commit(ctx, q, pending, confirmed=False)

    def _confirm_turn(self, ctx: Ctx, q: Dict[str, Any], pending: Dict[str, Any]) -> Turn:
        lang = ctx.lang
        default = ctx.survey["default_language"]
        if q["type"] == "rating":
            say = [self._s(lang, "you_said", value=str(pending["value"]))]
        elif q["type"] == "yesno":
            say = [self._s(lang, "you_said", value=i18n.t(lang, "yes_word" if pending["value"] == "yes" else "no_word"))]
        elif q["type"] == "choice":
            label, label_lang = sv.pick_text(q["options"][pending["value"] - 1]["label"], lang, default)
            say = [self._s(label_lang, "you_chose", label=label)]
        else:
            text = pending["transcript"]
            if len(text) > 220:
                text = text[:220].rsplit(" ", 1)[0] + "..."
            say = [self._s(lang, "we_heard", text=text)]
        say.append(self._s(lang, "keep_tail" if q["type"] == "open" else "confirm_tail"))
        listen = {"mode": "speech_dtmf", "timeout": ctx.settings["listen_timeout"], "bcp47": i18n.bcp47(lang),
                  "qtype": "yesno", "digits": 1, "hints": nlu.hints(lang, "yesno")}
        return self._finish(ctx, Turn(say=say, listen=listen))

    def _on_confirm(self, ctx: Ctx, ev: Dict[str, Any]) -> Turn:
        q = sv.find_question(ctx.survey, ctx.state["qid"])
        pending = ctx.state["pending"]
        answer = self._yesno_input(ctx, ev)
        if answer == "yes":
            return self._commit(ctx, q, pending, confirmed=True)
        if answer == "no":
            ctx.state["corrections"] += 1
            ctx.state["retries"] = 0
            self._log(ctx.call["id"], "correction", {"qid": q["id"], "rejected": pending.get("display") or pending.get("transcript")})
            return self._ask(ctx, q)
        ctx.state["confirm_tries"] += 1
        if ctx.state["confirm_tries"] > max(ctx.settings["max_retries"], 1):
            pending["low"] = True  # never guess silently: keep it, but flag it as unconfirmed
            return self._commit(ctx, q, pending, confirmed=False)
        lang = ctx.lang
        turn = Turn(say=[self._s(lang, "confirm_retry")],
                    listen={"mode": "speech_dtmf", "timeout": ctx.settings["listen_timeout"], "bcp47": i18n.bcp47(lang),
                            "qtype": "yesno", "digits": 1, "hints": nlu.hints(lang, "yesno")})
        return self._finish(ctx, turn)

    def _fail(self, ctx: Ctx, q: Dict[str, Any], res: Dict[str, Any]) -> Turn:
        reason = res["reason"]
        self._log(ctx.call["id"], "unclear", {"qid": q["id"], "reason": reason, "text": res.get("text") or (res.get("candidate") or {}).get("transcript", "")})
        if res.get("candidate"):
            ctx.state["best"] = res["candidate"]
        # Wrong language? Offer the language menu once instead of failing again and again.
        survey_langs = ctx.survey["languages"]
        if (reason == "no_match" and len(survey_langs) > 1 and not ctx.state.get("lang_offered") and not ctx.state.get("keypad_only")
                and res.get("text")):
            other = res.get("detected_lang")
            if (other and other != ctx.lang and other in survey_langs and other != "en") or (other is None and ctx.state["retries"] >= 1):
                ctx.state["lang_offered"] = True
                return self._lang_menu(ctx)
        ctx.state["retries"] += 1
        lang = ctx.lang
        if ctx.state["retries"] <= ctx.settings["max_retries"]:
            if reason == "invalid_key":
                prefix = [self._s(lang, "invalid_key")]
            elif ctx.state.get("keypad_only"):
                prefix = [self._s(lang, "keypad_only")]
            else:
                prefix = [self._s(lang, "reprompt_open" if q["type"] == "open" else "reprompt")]
            return self._ask(ctx, q, prefix)
        if q["type"] != "open" and not ctx.state.get("keypad_only"):
            ctx.state.update(keypad_only=True, retries=0)
            return self._ask(ctx, q, [self._s(lang, "keypad_only")])
        best = ctx.state.get("best")
        if q["type"] == "open" and best and best.get("transcript"):
            best = dict(best, low=True)
            pending = {k: best.get(k) for k in ("value", "display", "transcript", "confidence", "method", "detected_lang", "audio", "low")}
            return self._commit(ctx, q, pending, confirmed=False)
        return self._record_skip(ctx, q, "timeout")

    # ------------------------------------------------------------------ persisting answers
    def _next_seq(self, ctx: Ctx) -> int:
        return int(self.db.scalar("SELECT COUNT(*) FROM answers WHERE call_id=?", (ctx.call["id"],), 0)) + 1

    def _write_answer(self, ctx: Ctx, q: Dict[str, Any], row: Dict[str, Any]) -> None:
        self.db.insert(
            """INSERT INTO answers (call_id, campaign_id, respondent_id, seq, qid, qtype, value, display, transcript,
                   lang, detected_lang, confidence, method, low_confidence, confirmed, corrections, skipped, audio, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ctx.call["id"], ctx.campaign["id"], ctx.respondent["id"], self._next_seq(ctx), q["id"], q["type"],
             row.get("value"), row.get("display"), row.get("transcript"), ctx.lang, row.get("detected_lang"),
             row.get("confidence"), row["method"], 1 if row.get("low") else 0, 1 if row.get("confirmed") else 0,
             ctx.state.get("corrections", 0), 1 if row.get("skipped") else 0, row.get("audio"), time.time()),
        )

    def _commit(self, ctx: Ctx, q: Dict[str, Any], pending: Dict[str, Any], confirmed: bool) -> Turn:
        value = pending.get("value")
        self._write_answer(ctx, q, {
            "value": None if value is None else str(value), "display": pending.get("display"),
            "transcript": pending.get("transcript"), "detected_lang": pending.get("detected_lang"),
            "confidence": pending.get("confidence"), "method": pending.get("method") or "voice",
            "low": pending.get("low"), "confirmed": confirmed, "audio": pending.get("audio"),
        })
        self._log(ctx.call["id"], "answer", {"qid": q["id"], "value": value, "confirmed": confirmed, "low": bool(pending.get("low"))})
        return self._advance(ctx, q, value)

    def _record_skip(self, ctx: Ctx, q: Dict[str, Any], method: str) -> Turn:
        self._write_answer(ctx, q, {"value": None, "display": "", "transcript": "", "confidence": None,
                                    "method": method, "skipped": True, "low": False, "confirmed": False})
        if method == "timeout":
            ctx.state["consecutive_skips"] = ctx.state.get("consecutive_skips", 0) + 1
            if ctx.state["consecutive_skips"] >= 2:
                return self._end(ctx, "no_response")
        else:
            ctx.state["consecutive_skips"] = 0
        return self._advance(ctx, q, None, prefix_skipped=True)

    def _advance(self, ctx: Ctx, q: Dict[str, Any], value: Any, prefix_skipped: bool = False) -> Turn:
        ctx.state.update(retries=0, corrections=0, keypad_only=False, best=None, confirm_tries=0)
        nxt = sv.next_question(ctx.survey, q, value)
        if nxt is None:
            return self._end(ctx, "completed")
        prefix = [self._s(ctx.lang, "skipped")] if prefix_skipped else []
        return self._ask(ctx, nxt, prefix)
