"""Runtime configuration, read from environment variables and an optional .env file."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional


def _parse_dotenv(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path.is_file():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def _truthy(value: Optional[str], default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    host: str = "127.0.0.1"
    port: int = 8080
    data_dir: Path = Path("data")
    admin_token: str = ""
    token_generated: bool = False
    provider: str = "browser"  # "browser" (test line in the web app) or "twilio" (real phone calls)
    public_url: str = ""  # public https base URL; Twilio calls back to it
    twilio_sid: str = ""
    twilio_token: str = ""
    twilio_from: str = ""
    twilio_whatsapp_from: str = ""
    validate_twilio: bool = True
    org_name: str = "KuralPulse"
    accept_conf: float = 0.75
    reject_conf: float = 0.60
    default_stt_conf: float = 0.70  # used when the speech recogniser reports no confidence
    tz_offset_min: int = 330  # India Standard Time, used for calling windows
    scheduler_interval: float = 2.0
    idle_timeout_s: int = 120  # an answered call with no activity for this long is marked dropped
    voices: Dict[str, str] = field(default_factory=dict)  # per-language Twilio <Say> voice overrides
    debug: bool = False

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kuralpulse.sqlite3"

    @classmethod
    def load(
        cls,
        env: Optional[Dict[str, str]] = None,
        dotenv: Optional[str] = ".env",
        **overrides,
    ) -> "Config":
        merged: Dict[str, str] = {}
        if dotenv:
            merged.update(_parse_dotenv(Path(dotenv)))
        merged.update(env if env is not None else os.environ)

        def get(key: str, default: str = "") -> str:
            return merged.get(key, default)

        cfg = cls(
            host=get("KURAL_HOST", "127.0.0.1"),
            port=int(get("KURAL_PORT", "8080")),
            data_dir=Path(get("KURAL_DATA_DIR", "data")),
            admin_token=get("KURAL_ADMIN_TOKEN"),
            provider=get("KURAL_PROVIDER", "browser").lower(),
            public_url=get("KURAL_PUBLIC_URL").rstrip("/"),
            twilio_sid=get("TWILIO_ACCOUNT_SID"),
            twilio_token=get("TWILIO_AUTH_TOKEN"),
            twilio_from=get("TWILIO_FROM"),
            twilio_whatsapp_from=get("TWILIO_WHATSAPP_FROM"),
            validate_twilio=_truthy(get("KURAL_VALIDATE_TWILIO"), True),
            org_name=get("KURAL_ORG_NAME", "KuralPulse"),
            accept_conf=float(get("KURAL_ACCEPT_CONF", "0.75")),
            reject_conf=float(get("KURAL_REJECT_CONF", "0.60")),
            default_stt_conf=float(get("KURAL_DEFAULT_STT_CONF", "0.70")),
            tz_offset_min=int(get("KURAL_TZ_OFFSET_MIN", "330")),
            scheduler_interval=float(get("KURAL_SCHEDULER_INTERVAL", "2")),
            idle_timeout_s=int(get("KURAL_IDLE_TIMEOUT_S", "120")),
            debug=_truthy(get("KURAL_DEBUG"), False),
        )
        for key, value in merged.items():
            if key.startswith("TWILIO_VOICE_") and value:
                cfg.voices[key[len("TWILIO_VOICE_"):].lower()] = value
        for key, value in overrides.items():
            setattr(cfg, key, value)
        if cfg.provider not in ("browser", "twilio"):
            raise ValueError("KURAL_PROVIDER must be 'browser' or 'twilio'")
        if cfg.provider == "twilio":
            missing = [
                name
                for name, val in (
                    ("TWILIO_ACCOUNT_SID", cfg.twilio_sid),
                    ("TWILIO_AUTH_TOKEN", cfg.twilio_token),
                    ("TWILIO_FROM", cfg.twilio_from),
                    ("KURAL_PUBLIC_URL", cfg.public_url),
                )
                if not val
            ]
            if missing:
                raise ValueError("KURAL_PROVIDER=twilio requires: " + ", ".join(missing))
        if not 0 <= cfg.reject_conf <= cfg.accept_conf <= 1:
            raise ValueError("Need 0 <= KURAL_REJECT_CONF <= KURAL_ACCEPT_CONF <= 1")
        cfg.data_dir = Path(cfg.data_dir)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.audio_dir.mkdir(parents=True, exist_ok=True)
        if not cfg.admin_token:
            token_file = cfg.data_dir / "admin_token"
            if token_file.is_file():
                cfg.admin_token = token_file.read_text(encoding="utf-8").strip()
            if not cfg.admin_token:
                cfg.admin_token = secrets.token_urlsafe(18)
                token_file.write_text(cfg.admin_token, encoding="utf-8")
                try:
                    os.chmod(token_file, 0o600)
                except OSError:
                    pass
                cfg.token_generated = True
        return cfg
