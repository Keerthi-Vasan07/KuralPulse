"""Survey definitions: validation, normalisation and branching."""
from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Tuple

from . import i18n

QTYPES = ("rating", "yesno", "choice", "open")
OPS = ("<=", "<", ">=", ">", "==", "!=", "in")
CONFIRM_MODES = ("always", "speech", "never")
ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,30}$")


class ValidationError(ValueError):
    def __init__(self, errors: List[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


def pick_text(loc: Any, lang: str, default_lang: str) -> Tuple[str, str]:
    """Pick the best localized text -> (text, language the text is actually in)."""
    if isinstance(loc, str):
        return loc, default_lang
    if not isinstance(loc, dict) or not loc:
        return "", default_lang
    for code in (lang, default_lang, "en"):
        if loc.get(code):
            return loc[code], code
    code = next(iter(loc))
    return loc[code], code


def _loc(value: Any, default_lang: str, languages: List[str], where: str, errors: List[str],
         warnings: List[str], required: bool = True) -> Dict[str, str]:
    if value is None or value == "":
        if required:
            errors.append(f"{where}: text is required")
        return {}
    if isinstance(value, str):
        return {default_lang: value.strip()} if value.strip() else {}
    if not isinstance(value, dict):
        errors.append(f"{where}: must be a string or an object mapping language code to text")
        return {}
    out: Dict[str, str] = {}
    for code, text in value.items():
        if code not in i18n.LANGS:
            errors.append(f"{where}: unknown language code '{code}'")
            continue
        if not isinstance(text, str) or not text.strip():
            errors.append(f"{where}.{code}: must be non-empty text")
            continue
        out[code] = text.strip()
    if required and not out and not errors:
        errors.append(f"{where}: text is required")
    missing = [c for c in languages if c not in out]
    if out and missing:
        warnings.append(f"{where}: no text for {', '.join(missing)}; the {default_lang} text will be used")
    return out


def validate_survey(defn: Any, defaults: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], List[str]]:
    """Validate and normalise a survey definition -> (normalised, warnings). Raises ValidationError."""
    defaults = defaults or {}
    errors: List[str] = []
    warnings: List[str] = []
    if not isinstance(defn, dict):
        raise ValidationError(["survey must be a JSON object"])

    title = defn.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append("title is required")
        title = ""
    title = title.strip()
    if len(title) > 200:
        errors.append("title is too long (max 200 characters)")

    languages = defn.get("languages") or ["en"]
    if not isinstance(languages, list) or not languages or any(l not in i18n.LANGS for l in languages):
        errors.append("languages must be a non-empty list of codes from: " + ", ".join(i18n.LANGS))
        languages = ["en"]
    languages = list(dict.fromkeys(languages))
    default_lang = defn.get("default_language") or languages[0]
    if default_lang not in languages:
        errors.append("default_language must be one of languages")
        default_lang = languages[0]
    mode = defn.get("language_mode", "single")
    if mode not in ("single", "mixed"):
        errors.append("language_mode must be 'single' or 'mixed'")
        mode = "single"

    org = defn.get("org_name") or defaults.get("org_name") or "KuralPulse"
    if not isinstance(org, str):
        errors.append("org_name must be text")
        org = "KuralPulse"

    consent = _loc(defn.get("consent_script"), default_lang, languages, "consent_script", errors, warnings, required=False)
    whatsapp = _loc(defn.get("whatsapp_followup"), default_lang, languages, "whatsapp_followup", errors, warnings, required=False)

    raw_settings = defn.get("settings") or {}
    if not isinstance(raw_settings, dict):
        errors.append("settings must be an object")
        raw_settings = {}
    settings = {
        "max_retries": raw_settings.get("max_retries", 2),
        "listen_timeout": raw_settings.get("listen_timeout", 6),
        "confirm_mode": raw_settings.get("confirm_mode", "always"),
        "accept_conf": raw_settings.get("accept_conf", defaults.get("accept_conf", 0.75)),
        "reject_conf": raw_settings.get("reject_conf", defaults.get("reject_conf", 0.60)),
    }
    if not isinstance(settings["max_retries"], int) or not 0 <= settings["max_retries"] <= 5:
        errors.append("settings.max_retries must be an integer 0-5")
        settings["max_retries"] = 2
    if not isinstance(settings["listen_timeout"], (int, float)) or not 3 <= settings["listen_timeout"] <= 20:
        errors.append("settings.listen_timeout must be 3-20 seconds")
        settings["listen_timeout"] = 6
    if settings["confirm_mode"] not in CONFIRM_MODES:
        errors.append("settings.confirm_mode must be one of: " + ", ".join(CONFIRM_MODES))
        settings["confirm_mode"] = "always"
    for key in ("accept_conf", "reject_conf"):
        if not isinstance(settings[key], (int, float)) or not 0 <= settings[key] <= 1:
            errors.append(f"settings.{key} must be between 0 and 1")
            settings[key] = defaults.get(key, 0.75 if key == "accept_conf" else 0.6)
    if settings["reject_conf"] > settings["accept_conf"]:
        errors.append("settings.reject_conf must not exceed settings.accept_conf")

    raw_questions = defn.get("questions")
    if not isinstance(raw_questions, list) or not raw_questions:
        errors.append("questions must be a non-empty list")
        raw_questions = []
    if len(raw_questions) > 40:
        errors.append("a survey can have at most 40 questions")

    questions: List[Dict[str, Any]] = []
    used_ids: List[str] = []
    for i, rq in enumerate(raw_questions, start=1):
        where = f"questions[{i}]"
        if not isinstance(rq, dict):
            errors.append(f"{where}: must be an object")
            continue
        qid = rq.get("id") or f"q{i}"
        if not isinstance(qid, str) or not ID_RE.match(qid):
            errors.append(f"{where}: id must start with a letter and use letters, digits or underscore")
            qid = f"q{i}"
        if qid in used_ids:
            errors.append(f"{where}: duplicate id '{qid}'")
        used_ids.append(qid)
        qtype = rq.get("type")
        if qtype not in QTYPES:
            errors.append(f"{where}: type must be one of {', '.join(QTYPES)}")
            continue
        q: Dict[str, Any] = {
            "id": qid,
            "type": qtype,
            "text": _loc(rq.get("text"), default_lang, languages, f"{where}.text", errors, warnings),
            "optional": bool(rq.get("optional", False)),
            "_raw_branch": rq.get("branch"),
        }
        if qtype == "rating":
            sm = rq.get("scale_max", 5)
            if not isinstance(sm, int) or not 2 <= sm <= 9:
                errors.append(f"{where}: scale_max must be an integer 2-9 (one keypad digit)")
                sm = 5
            q["scale_max"] = sm
        elif qtype == "choice":
            opts = rq.get("options")
            if not isinstance(opts, list) or not 2 <= len(opts) <= 9:
                errors.append(f"{where}: choice needs 2-9 options")
                opts = []
            norm_opts = []
            for j, opt in enumerate(opts, start=1):
                label_src = opt.get("label") if isinstance(opt, dict) else opt
                label = _loc(label_src, default_lang, languages, f"{where}.options[{j}].label", errors, warnings)
                kws = opt.get("keywords", []) if isinstance(opt, dict) else []
                if not isinstance(kws, list) or any(not isinstance(k, str) for k in kws):
                    errors.append(f"{where}.options[{j}].keywords must be a list of text")
                    kws = []
                norm_opts.append({"label": label, "keywords": [k.strip() for k in kws if k.strip()]})
            q["options"] = norm_opts
        elif qtype == "open":
            ms = rq.get("max_seconds", 30)
            if not isinstance(ms, int) or not 5 <= ms <= 120:
                errors.append(f"{where}: max_seconds must be an integer 5-120")
                ms = 30
            q["max_seconds"] = ms
        questions.append(q)

    index = {q["id"]: n for n, q in enumerate(questions)}
    for n, q in enumerate(questions):
        raw = q.pop("_raw_branch")
        rules: List[Dict[str, Any]] = []
        if raw is not None:
            if not isinstance(raw, list):
                errors.append(f"question {q['id']}: branch must be a list of rules")
                raw = []
            seen_default = False
            for r, rule in enumerate(raw, start=1):
                rw = f"question {q['id']} branch[{r}]"
                if not isinstance(rule, dict) or "goto" not in rule:
                    errors.append(f"{rw}: needs a 'goto'")
                    continue
                goto = rule["goto"]
                if goto != "end" and goto not in index:
                    errors.append(f"{rw}: unknown question '{goto}'")
                    continue
                if goto != "end" and index[goto] <= n:
                    errors.append(f"{rw}: can only jump forward (to a later question or 'end')")
                    continue
                cond = rule.get("if")
                if cond is None:
                    if seen_default:
                        warnings.append(f"{rw}: unreachable, an earlier rule already always matches")
                    seen_default = True
                    rules.append({"goto": goto})
                    continue
                if seen_default:
                    warnings.append(f"{rw}: unreachable, an earlier rule already always matches")
                if not isinstance(cond, dict) or cond.get("op") not in OPS or "value" not in cond:
                    errors.append(f"{rw}: 'if' needs op (one of {', '.join(OPS)}) and value")
                    continue
                op, val = cond["op"], cond["value"]
                if q["type"] == "open":
                    errors.append(f"{rw}: open questions cannot be branched on their answer, use an unconditional rule")
                    continue
                if q["type"] == "yesno" and (op not in ("==", "!=") or val not in ("yes", "no")):
                    errors.append(f"{rw}: yes/no rules use op == or != with value 'yes' or 'no'")
                    continue
                if q["type"] == "rating" and (op == "in" and not isinstance(val, list) or op != "in" and not isinstance(val, (int, float))):
                    errors.append(f"{rw}: rating rules compare to a number (or a list for 'in')")
                    continue
                if q["type"] == "choice":
                    nopts = len(q.get("options", []))
                    vals = val if isinstance(val, list) else [val]
                    if op not in ("==", "!=", "in") or any(not isinstance(v, int) or not 1 <= v <= max(nopts, 1) for v in vals):
                        errors.append(f"{rw}: choice rules use ==, != or in with option numbers 1-{nopts}")
                        continue
                rules.append({"if": {"op": op, "value": val}, "goto": goto})
        q["branch"] = rules

    if errors:
        raise ValidationError(errors)
    norm = {
        "title": title,
        "org_name": org,
        "languages": languages,
        "default_language": default_lang,
        "language_mode": mode,
        "consent_script": consent,
        "whatsapp_followup": whatsapp,
        "settings": settings,
        "questions": questions,
    }
    return norm, warnings


def estimated_minutes(survey: Dict[str, Any]) -> int:
    secs = 0
    for q in survey["questions"]:
        secs += {"rating": 25, "yesno": 20, "choice": 30, "open": 20 + q.get("max_seconds", 30)}[q["type"]]
    return max(1, math.ceil((secs + 30) / 60))


def find_question(survey: Dict[str, Any], qid: str) -> Optional[Dict[str, Any]]:
    for q in survey["questions"]:
        if q["id"] == qid:
            return q
    return None


def question_position(survey: Dict[str, Any], qid: str) -> int:
    for n, q in enumerate(survey["questions"]):
        if q["id"] == qid:
            return n
    return -1


def _rule_matches(cond: Dict[str, Any], value: Any) -> bool:
    op, ref = cond["op"], cond["value"]
    try:
        if op == "<=":
            return value <= ref
        if op == "<":
            return value < ref
        if op == ">=":
            return value >= ref
        if op == ">":
            return value > ref
        if op == "==":
            return value == ref
        if op == "!=":
            return value != ref
        if op == "in":
            return value in ref
    except TypeError:
        return False
    return False


def next_question(survey: Dict[str, Any], q: Dict[str, Any], value: Any) -> Optional[Dict[str, Any]]:
    """The question after q given its answer (value is None when skipped). None means the survey is over."""
    for rule in q.get("branch", []):
        cond = rule.get("if")
        if cond is None or (value is not None and _rule_matches(cond, value)):
            if rule["goto"] == "end":
                return None
            return find_question(survey, rule["goto"])
    pos = question_position(survey, q["id"])
    if pos + 1 < len(survey["questions"]):
        return survey["questions"][pos + 1]
    return None
