from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    repo_root: Path
    data_dir: Path
    host: str = "127.0.0.1"
    port: int = 8787
    household_id: str = "h1"
    pair_code: Optional[str] = None
    demo_auto_session: bool = True
    token_ttl_seconds: int = 12 * 3600
    ai_provider: str = "openai_compat"
    ai_base_url: str = ""
    ai_api_key: str = ""
    ai_model: str = ""
    ai_timeout_s: float = 25.0
    ai_rate_limit_per_min: int = 30
    max_json_bytes: int = 1024 * 1024
    max_ai_bytes: int = 128 * 1024
    max_audio_bytes: int = 8 * 1024 * 1024
    cors_origins: Tuple[str, ...] = ()

    @property
    def ai_configured(self) -> bool:
        return bool(self.ai_api_key)

    @property
    def ai_client_base_url(self) -> str:
        return self.ai_base_url or (
            "https://generativelanguage.googleapis.com/v1beta"
            if self.ai_provider == "gemini"
            else "https://api.openai.com/v1"
        )

    @property
    def ai_client_model(self) -> str:
        if self.ai_model:
            return self.ai_model
        return "gemini-2.5-flash" if self.ai_provider == "gemini" else "gpt-4o-mini"

    @classmethod
    def from_env(cls, repo_root: Optional[Path] = None) -> "Config":
        root = (repo_root or Path(__file__).resolve().parents[2]).resolve()
        provider = os.environ.get("ANZAI_AI_PROVIDER", "openai_compat").strip().lower()
        if provider not in ("openai_compat", "gemini"):
            raise ValueError("ANZAI_AI_PROVIDER must be 'openai_compat' or 'gemini'")
        pair_code = os.environ.get("ANZAI_PAIR_CODE") or None
        origins = tuple(
            o.strip()
            for o in os.environ.get("ANZAI_ALLOWED_ORIGINS", "").split(",")
            if o.strip()
        )
        data_dir = Path(
            os.environ.get("ANZAI_DATA_DIR") or (root / "backend" / "data")
        ).expanduser()
        return cls(
            repo_root=root,
            data_dir=data_dir,
            host=os.environ.get("ANZAI_HOST", "127.0.0.1"),
            port=_env_int("ANZAI_PORT", 8787),
            household_id=os.environ.get("ANZAI_HOUSEHOLD_ID", "h1"),
            pair_code=pair_code,
            demo_auto_session=_env_bool("ANZAI_DEMO_AUTO_SESSION", True),
            token_ttl_seconds=_env_int("ANZAI_TOKEN_TTL_SECONDS", 12 * 3600),
            ai_provider=provider,
            ai_base_url=os.environ.get("ANZAI_AI_BASE_URL", "").strip().rstrip("/"),
            ai_api_key=os.environ.get("ANZAI_AI_API_KEY", "").strip(),
            ai_model=os.environ.get("ANZAI_AI_MODEL", "").strip(),
            ai_timeout_s=_env_float("ANZAI_AI_TIMEOUT_S", 25.0),
            ai_rate_limit_per_min=_env_int("ANZAI_AI_RATE_LIMIT_PER_MIN", 30),
            max_audio_bytes=_env_int("ANZAI_MAX_AUDIO_BYTES", 8 * 1024 * 1024),
            cors_origins=origins,
        )
