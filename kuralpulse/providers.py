"""Telephony providers.

BrowserProvider  - calls ring on the "Phone line" page of the web app, so the whole system can be
                   exercised end to end with a real microphone and keypad and no telecom account.
TwilioProvider   - real calls to real phones (PSTN) and WhatsApp messages through Twilio's REST API.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape, quoteattr

from . import i18n
from .config import Config


class ProviderError(RuntimeError):
    pass


class NotConfigured(ProviderError):
    pass


class BrowserProvider:
    name = "browser"

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def place_call(self, call: Dict[str, Any], respondent: Dict[str, Any], campaign: Dict[str, Any]) -> Optional[str]:
        return None  # the call simply rings until someone answers it on the Phone line page

    def hangup(self, provider_sid: Optional[str]) -> None:
        return None

    def send_whatsapp(self, phone: str, body: str, media_url: Optional[str] = None) -> str:
        raise NotConfigured("WhatsApp needs KURAL_PROVIDER=twilio with TWILIO_WHATSAPP_FROM set")


class TwilioProvider:
    name = "twilio"
    API = "https://api.twilio.com/2010-04-01"

    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _post(self, path: str, data: Dict[str, Any]) -> Dict[str, Any]:
        url = f"{self.API}/Accounts/{self.cfg.twilio_sid}/{path}"
        body = urllib.parse.urlencode(data, doseq=True).encode()
        req = urllib.request.Request(url, data=body, method="POST")
        token = base64.b64encode(f"{self.cfg.twilio_sid}:{self.cfg.twilio_token}".encode()).decode()
        req.add_header("Authorization", "Basic " + token)
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            try:
                detail = json.loads(detail).get("message", detail)
            except ValueError:
                pass
            raise ProviderError(f"Twilio {e.code}: {detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ProviderError(f"Twilio unreachable: {e}") from None

    def place_call(self, call: Dict[str, Any], respondent: Dict[str, Any], campaign: Dict[str, Any]) -> Optional[str]:
        base = self.cfg.public_url
        cid = urllib.parse.quote(call["id"])
        data = {
            "To": respondent["phone"],
            "From": self.cfg.twilio_from,
            "Url": f"{base}/twilio/voice?call_id={cid}",
            "Method": "POST",
            "StatusCallback": f"{base}/twilio/status?call_id={cid}",
            "StatusCallbackMethod": "POST",
            "StatusCallbackEvent": ["ringing", "answered", "completed"],
            "Timeout": int(campaign.get("ring_timeout_s") or 45),
        }
        return self._post("Calls.json", data).get("sid")

    def hangup(self, provider_sid: Optional[str]) -> None:
        if provider_sid:
            try:
                self._post(f"Calls/{provider_sid}.json", {"Status": "completed"})
            except ProviderError:
                pass

    def send_whatsapp(self, phone: str, body: str, media_url: Optional[str] = None) -> str:
        if not self.cfg.twilio_whatsapp_from:
            raise NotConfigured("TWILIO_WHATSAPP_FROM is not set")
        data: Dict[str, Any] = {"To": f"whatsapp:{phone}", "From": f"whatsapp:{self.cfg.twilio_whatsapp_from.replace('whatsapp:', '')}", "Body": body}
        if media_url:
            data["MediaUrl"] = media_url
        return self._post("Messages.json", data).get("sid", "")


def make_provider(cfg: Config):
    return TwilioProvider(cfg) if cfg.provider == "twilio" else BrowserProvider(cfg)


# --------------------------------------------------------------------------- Twilio webhooks
def twilio_signature(auth_token: str, url: str, params: Dict[str, str]) -> str:
    payload = url + "".join(k + params[k] for k in sorted(params))
    digest = hmac.new(auth_token.encode(), payload.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def twilio_signature_valid(auth_token: str, url: str, params: Dict[str, str], signature: str) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(twilio_signature(auth_token, url, params), signature)


_TWILIO_VOICES = {
    "en": "Google.en-IN-Standard-A", "hi": "Google.hi-IN-Standard-A", "ta": "Google.ta-IN-Standard-A",
    "te": "Google.te-IN-Standard-A", "kn": "Google.kn-IN-Standard-A", "ml": "Google.ml-IN-Standard-A",
    "bn": "Google.bn-IN-Standard-A", "mr": "Google.mr-IN-Standard-A",
}


def _say(cfg: Config, item: Dict[str, str]) -> str:
    voice = cfg.voices.get(item["lang"]) or _TWILIO_VOICES.get(item["lang"], "")
    text = escape(item["text"])
    return f'<Say voice={quoteattr(voice)} language={quoteattr(i18n.bcp47(item["lang"]))}>{text}</Say><Pause length="0.3"/>'


def build_twiml(cfg: Config, call_id: str, turn: Dict[str, Any], step: int) -> str:
    """Render an engine Turn as TwiML. `step` guards against stale/duplicate webhook deliveries."""
    base = cfg.public_url
    cid = urllib.parse.quote(call_id)
    parts: List[str] = ['<?xml version="1.0" encoding="UTF-8"?><Response>']
    listen = turn.get("listen")
    says = "".join(_say(cfg, s) for s in turn["say"])
    if turn.get("end") or not listen:
        parts.append(says)
        parts.append("<Hangup/>")
    else:
        action = f"{base}/twilio/gather?call_id={cid}&amp;step={step}"
        silence = f"{base}/twilio/gather?call_id={cid}&amp;step={step}&amp;silence=1"
        mode = listen["mode"]
        timeout = int(max(3, min(30, round(listen.get("timeout", 6)))))
        if mode == "dtmf":
            attrs = f'input="dtmf" numDigits="1" timeout="{timeout}"'
        elif mode == "record":
            attrs = f'input="speech dtmf" numDigits="1" timeout="{timeout}" speechTimeout="auto"'
        else:
            attrs = f'input="speech dtmf" numDigits="1" timeout="{timeout}" speechTimeout="auto"'
        if mode != "dtmf":
            attrs += f' language={quoteattr(listen.get("bcp47", "en-IN"))}'
            if listen.get("hints"):
                attrs += f' hints={quoteattr(",".join(listen["hints"]))}'
        attrs += f' action="{action}" method="POST" actionOnEmptyResult="true"'
        parts.append(f"<Gather {attrs}>{says}</Gather>")
        parts.append(f'<Redirect method="POST">{silence}</Redirect>')
    parts.append("</Response>")
    return "".join(parts)
