"""HTTP server (standard library only): JSON API, Twilio webhooks, static web client, scheduler thread."""
from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import i18n
from .config import Config
from .db import Database
from .providers import build_twiml, twilio_signature_valid
from .service import Service, ServiceError

log = logging.getLogger("kuralpulse")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
MAX_JSON = 5 * 1024 * 1024
MAX_AUDIO = 20 * 1024 * 1024


class HttpError(Exception):
    def __init__(self, status: int, message: str, details: Optional[List[str]] = None):
        super().__init__(message)
        self.status, self.message, self.details = status, message, details or []


class Scheduler(threading.Thread):
    def __init__(self, svc: Service, interval: float):
        super().__init__(daemon=True, name="scheduler")
        self.svc, self.interval = svc, interval
        self._stop_evt = threading.Event()

    def run(self) -> None:
        while not self._stop_evt.wait(self.interval):
            try:
                self.svc.tick()
            except Exception:  # keep the loop alive whatever happens
                log.exception("scheduler tick failed")

    def stop(self) -> None:
        self._stop_evt.set()


class App:
    """Routing table + request handling, independent of the socket layer so it is easy to test."""

    def __init__(self, cfg: Config, db: Database, svc: Service):
        self.cfg, self.db, self.svc = cfg, db, svc
        self.routes: List[Tuple[str, "re.Pattern[str]", Callable[..., Any], bool]] = []
        self._register()

    def route(self, method: str, pattern: str, fn: Callable[..., Any], auth: bool = True) -> None:
        self.routes.append((method, re.compile("^" + pattern + "$"), fn, auth))

    # ------------------------------------------------------------------ registration
    def _register(self) -> None:
        r = self.route
        r("GET", "/api/health", self.health, auth=False)
        r("GET", "/api/config", self.get_config)
        r("GET", "/api/surveys", lambda q, b, m: self.svc.list_surveys())
        r("POST", "/api/surveys", lambda q, b, m: self.svc.create_survey(self.json(b)))
        r("POST", "/api/surveys/validate", self.validate_survey)
        r("GET", r"/api/surveys/(\d+)", lambda q, b, m: self.svc.get_survey(int(m[0])))
        r("GET", "/api/campaigns", lambda q, b, m: self.svc.list_campaigns())
        r("POST", "/api/campaigns", lambda q, b, m: self.svc.create_campaign(self.json(b)))
        r("GET", r"/api/campaigns/(\d+)", lambda q, b, m: self.svc.get_campaign(int(m[0])))
        r("POST", r"/api/campaigns/(\d+)/respondents", self.import_respondents)
        r("POST", r"/api/campaigns/(\d+)/launch", lambda q, b, m: self.svc.launch(int(m[0])))
        r("POST", r"/api/campaigns/(\d+)/pause", lambda q, b, m: self.svc.pause(int(m[0])))
        r("POST", r"/api/campaigns/(\d+)/cancel", lambda q, b, m: self.svc.cancel(int(m[0])))
        r("GET", r"/api/campaigns/(\d+)/metrics", lambda q, b, m: self.svc.metrics(int(m[0])))
        r("GET", r"/api/campaigns/(\d+)/respondents", self.list_respondents)
        r("GET", r"/api/campaigns/(\d+)/export\.csv", self.export_csv)
        r("GET", r"/api/campaigns/(\d+)/export\.json", self.export_json)
        r("GET", r"/api/campaigns/(\d+)/whatsapp", lambda q, b, m: {"items": self.svc.list_whatsapp(int(m[0]))})
        r("POST", r"/api/campaigns/(\d+)/whatsapp/retry", lambda q, b, m: self.svc.retry_whatsapp(int(m[0])))
        r("GET", r"/api/respondents/(\d+)/calls", lambda q, b, m: {"items": self.svc.respondent_calls(int(m[0]))})
        r("GET", "/api/samples/survey", lambda q, b, m: self.sample("survey_tamil_csat.json", "application/json"))
        r("GET", "/api/samples/respondents", lambda q, b, m: self.sample("respondents.csv", "text/csv"))
        r("GET", "/api/line/ringing", lambda q, b, m: {"items": self.svc.ringing_calls()})
        r("POST", r"/api/calls/([0-9a-f]{16})/answer", lambda q, b, m: self.svc.answer_call(m[0]).to_dict())
        r("POST", r"/api/calls/([0-9a-f]{16})/event", self.call_event)
        r("POST", r"/api/calls/([0-9a-f]{16})/hangup", self.call_hangup)
        r("POST", r"/api/calls/([0-9a-f]{16})/audio", self.upload_audio)
        r("GET", r"/api/calls/([0-9a-f]{16})/log", lambda q, b, m: self.svc.call_log(m[0]))
        r("GET", r"/api/audio/([0-9a-f]{16})/(\d+\.(?:webm|ogg|m4a|wav))", self.get_audio)
        r("POST", "/twilio/voice", lambda q, b, m: self.twilio_voice(q, b, "voice"), auth=False)
        r("POST", "/twilio/gather", lambda q, b, m: self.twilio_voice(q, b, "gather"), auth=False)
        r("POST", "/twilio/status", self.twilio_status, auth=False)
        r("POST", "/twilio/whatsapp", self.twilio_whatsapp, auth=False)

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def json(body: bytes) -> Any:
        try:
            return json.loads(body.decode("utf-8") or "null")
        except (UnicodeDecodeError, ValueError):
            raise HttpError(400, "Body must be valid JSON")

    def check_auth(self, headers: Any) -> bool:
        token = headers.get("X-Admin-Token") or ""
        auth = headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        return bool(token) and hmac.compare_digest(token.encode(), self.cfg.admin_token.encode())

    # ------------------------------------------------------------------ api handlers
    def health(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        self.db.scalar("SELECT 1")
        return {"status": "ok", "provider": self.cfg.provider, "time": time.time()}

    def get_config(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        return {
            "provider": self.cfg.provider, "org_name": self.cfg.org_name,
            "languages": [{"code": c, **v} for c, v in i18n.LANGS.items()],
            "accept_conf": self.cfg.accept_conf, "reject_conf": self.cfg.reject_conf,
            "whatsapp_configured": bool(self.cfg.provider == "twilio" and self.cfg.twilio_whatsapp_from),
            "tz_offset_min": self.cfg.tz_offset_min, "idle_timeout_s": self.cfg.idle_timeout_s,
        }

    def validate_survey(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        from . import survey as sv
        try:
            norm, warnings = sv.validate_survey(self.json(body), {"org_name": self.cfg.org_name,
                                                                  "accept_conf": self.cfg.accept_conf, "reject_conf": self.cfg.reject_conf})
        except sv.ValidationError as e:
            raise ServiceError("Survey is not valid", 422, e.errors)
        return {"valid": True, "warnings": warnings, "questions": len(norm["questions"]),
                "estimated_minutes": sv.estimated_minutes(norm)}

    def import_respondents(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        text = body.decode("utf-8", errors="replace")
        if text.lstrip().startswith("{"):
            data = self.json(body)
            text = str(data.get("csv") or "") if isinstance(data, dict) else ""
        return self.svc.import_respondents(int(m[0]), text)

    def list_respondents(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        def num(key: str, default: int, hi: int) -> int:
            try:
                return max(0, min(hi, int(q.get(key, default))))
            except ValueError:
                return default
        return self.svc.respondent_list(int(m[0]), q.get("status", ""), q.get("low") in ("1", "true"),
                                        num("limit", 500, 2000), num("offset", 0, 10**9))

    def export_csv(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> "Raw":
        layout = "long" if q.get("layout") == "long" else "wide"
        data = self.svc.export_csv(int(m[0]), layout).encode("utf-8-sig")
        return Raw(data, "text/csv; charset=utf-8", {"Content-Disposition": f'attachment; filename="campaign-{m[0]}-{layout}.csv"'})

    def export_json(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> "Raw":
        data = json.dumps(self.svc.export_json(int(m[0])), ensure_ascii=False, indent=2).encode("utf-8")
        return Raw(data, "application/json; charset=utf-8", {"Content-Disposition": f'attachment; filename="campaign-{m[0]}.json"'})

    def call_event(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        data = self.json(body)
        if not isinstance(data, dict) or data.get("type") not in ("speech", "dtmf", "silence"):
            raise HttpError(422, "event.type must be speech, dtmf or silence")
        return self.svc.call_event(m[0], data).to_dict()

    def call_hangup(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        self.svc.hangup(m[0])
        return {"ok": True}

    def upload_audio(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> Dict[str, Any]:
        if not body:
            raise HttpError(400, "Empty audio")
        return {"ref": self.svc.save_audio(m[0], body, q.get("_content_type", ""))}

    @staticmethod
    def sample(name: str, ctype: str) -> "Raw":
        path = WEB_DIR.parent / "samples" / name
        if not path.is_file():
            raise HttpError(404, "Sample not found")
        return Raw(path.read_bytes(), ctype + "; charset=utf-8")

    def get_audio(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> "Raw":
        path = (self.cfg.audio_dir / m[0] / m[1]).resolve()
        if self.cfg.audio_dir.resolve() not in path.parents or not path.is_file():
            raise HttpError(404, "Audio not found")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        return Raw(path.read_bytes(), ctype)

    # ------------------------------------------------------------------ Twilio webhooks
    def _verify_twilio(self, path_with_query: str, params: Dict[str, str], headers: Any) -> None:
        if self.cfg.provider != "twilio":
            raise HttpError(404, "Twilio is not enabled")
        if not self.cfg.validate_twilio:
            return
        url = self.cfg.public_url + path_with_query
        if not twilio_signature_valid(self.cfg.twilio_token, url, params, headers.get("X-Twilio-Signature", "")):
            raise HttpError(403, "Invalid Twilio signature")

    @staticmethod
    def _form(body: bytes) -> Dict[str, str]:
        return {k: v[0] for k, v in urllib.parse.parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True).items()}

    def twilio_voice(self, q: Dict[str, str], body: bytes, kind: str) -> "Raw":
        params = self._form(body)
        self._verify_twilio(q["_path"], params, q["_headers"])
        call_id = q.get("call_id", "")
        if not re.fullmatch(r"[0-9a-f]{16}", call_id):
            raise HttpError(400, "call_id missing")
        step = int(q["step"]) if q.get("step", "").isdigit() else None
        turn, new_step = self.svc.twilio_turn(call_id, step, params, silence=q.get("silence") == "1")
        xml = build_twiml(self.cfg, call_id, turn.to_dict(), new_step)
        return Raw(xml.encode("utf-8"), "text/xml; charset=utf-8")

    def twilio_status(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> "Raw":
        params = self._form(body)
        self._verify_twilio(q["_path"], params, q["_headers"])
        call_id = q.get("call_id", "")
        if re.fullmatch(r"[0-9a-f]{16}", call_id) and params.get("CallStatus"):
            self.svc.twilio_status(call_id, params["CallStatus"])
        return Raw(b"", "text/plain")

    def twilio_whatsapp(self, q: Dict[str, str], body: bytes, m: Tuple[str, ...]) -> "Raw":
        params = self._form(body)
        self._verify_twilio(q["_path"], params, q["_headers"])
        media = params.get("MediaUrl0", "")
        text = params.get("Body", "")
        if media and not text:
            text = "(voice note)" if params.get("MediaContentType0", "").startswith("audio") else "(attachment)"
        self.svc.whatsapp_inbound(params.get("From", ""), text, media, params.get("MessageSid", ""))
        return Raw(b'<?xml version="1.0" encoding="UTF-8"?><Response/>', "text/xml; charset=utf-8")

    # ------------------------------------------------------------------ dispatch
    def dispatch(self, method: str, raw_path: str, headers: Any, body: bytes) -> Tuple[int, Dict[str, str], bytes]:
        parsed = urllib.parse.urlsplit(raw_path)
        path = urllib.parse.unquote(parsed.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        query["_path"] = raw_path
        query["_headers"] = headers  # type: ignore[assignment]
        query["_content_type"] = headers.get("Content-Type", "")
        try:
            if method == "GET" and not path.startswith(("/api/", "/twilio/")):
                return self.static(path)
            path_matched = False
            for rmethod, pattern, fn, needs_auth in self.routes:
                match = pattern.match(path)
                if not match:
                    continue
                path_matched = True
                if rmethod != method:
                    continue
                if needs_auth and not self.check_auth(headers):
                    time.sleep(0.25)
                    raise HttpError(401, "Missing or wrong admin token")
                result = fn(query, body, match.groups())
                if isinstance(result, Raw):
                    return 200, {"Content-Type": result.content_type, **result.headers}, result.data
                return 200, {"Content-Type": "application/json; charset=utf-8"}, json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
            if path_matched:
                raise HttpError(405, "Method not allowed")
            raise HttpError(404, "Not found")
        except HttpError as e:
            return self._error(e.status, e.message, e.details)
        except ServiceError as e:
            return self._error(e.status, str(e), e.details)
        except Exception:
            log.exception("unhandled error on %s %s", method, path)
            return self._error(500, "Internal server error")

    @staticmethod
    def _error(status: int, message: str, details: Optional[List[str]] = None) -> Tuple[int, Dict[str, str], bytes]:
        payload = {"error": message}
        if details:
            payload["details"] = details  # type: ignore[assignment]
        return status, {"Content-Type": "application/json; charset=utf-8"}, json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def static(self, path: str) -> Tuple[int, Dict[str, str], bytes]:
        page = {"/": "index.html", "/line": "line.html", "/index.html": "index.html", "/line.html": "line.html"}.get(path)
        rel = page or path.lstrip("/")
        target = (WEB_DIR / rel).resolve()
        if WEB_DIR.resolve() not in target.parents or not target.is_file():
            return self._error(404, "Not found")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        return 200, {"Content-Type": ctype, "Cache-Control": "no-cache"}, target.read_bytes()


class Raw:
    def __init__(self, data: bytes, content_type: str, headers: Optional[Dict[str, str]] = None):
        self.data, self.content_type, self.headers = data, content_type, headers or {}


def make_handler(app: App) -> type:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "KuralPulse/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:
            if app.cfg.debug:
                log.info("%s - %s", self.address_string(), fmt % args)

        def _handle(self, method: str) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            limit = MAX_AUDIO if "/audio" in self.path else MAX_JSON
            if length > limit:
                self.send_error(413, "Payload too large")
                self.close_connection = True
                return
            body = self.rfile.read(length) if length else b""
            status, headers, data = app.dispatch(method, self.path, self.headers, body)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(data)

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

    return Handler


class QuietServer(ThreadingHTTPServer):
    """Browsers routinely drop keep-alive connections; that is not an error worth a traceback."""

    def handle_error(self, request: Any, client_address: Any) -> None:
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError, ConnectionAbortedError, TimeoutError)):
            return
        log.exception("error handling request from %s", client_address)


def build(cfg: Config) -> Tuple[QuietServer, Service, Scheduler]:
    db = Database(cfg.db_path)
    svc = Service(cfg, db)
    # A restart must not leave calls hanging: anything mid-call becomes 'dropped' and is retried.
    for call in db.query("SELECT id FROM calls WHERE status IN ('queued','ringing','in_progress')"):
        svc.end_call(call["id"], "dropped", "server restarted")
    app = App(cfg, db, svc)
    server = QuietServer((cfg.host, cfg.port), make_handler(app))
    server.daemon_threads = True
    return server, svc, Scheduler(svc, cfg.scheduler_interval)
