"""Read process settings and construct the hosted planner client."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values, load_dotenv


def load_env() -> None:
    """Read operator settings first and use the shipped model pin when no override was supplied."""
    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env", override=False)
    if not os.getenv("OPENAI_MODEL") and (root / ".env.example").is_file():
        default = dotenv_values(root / ".env.example", interpolate=False).get("OPENAI_MODEL")
        if default:
            os.environ["OPENAI_MODEL"] = default


def model_name() -> str:
    """Return the model selected for this run."""
    return os.getenv("OPENAI_MODEL") or "gpt-5.4-mini-2026-03-17"


class ConfigurationError(ValueError):
    """Describe an invalid operator setting without echoing its value."""


def positive_setting(name: str, default: int, maximum: int) -> int:
    """Read a positive integer within the supported resource envelope."""
    raw = os.getenv(name)
    try:
        value = default if raw is None else int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= maximum:
        raise ConfigurationError(f"Set {name} to a whole number between 1 and {maximum}.")
    return value


def result_limit(default: int = 1000) -> int:
    """Use one row budget for ranking requests and result fetching."""
    return positive_setting("CLAIMS_MAX_ROWS", default, 100000)


def model_endpoint() -> str:
    """Allow configured HTTPS services and loopback HTTP for locally served models."""
    value = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    message = "Use an HTTPS model endpoint or a loopback HTTP endpoint without embedded credentials."
    try:
        parsed = urlsplit(value)
        _ = parsed.port
        local = parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or not (local or parsed.scheme == "https"):
            raise ValueError
    except ValueError:
        raise ConfigurationError(message) from None
    return value


def model_client():
    """Create an OpenAI client only when the question needs a model."""
    from openai import OpenAI

    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("Set OPENAI_API_KEY to enable question planning.")
    return OpenAI(
        api_key=key, base_url=model_endpoint(),
        timeout=positive_setting("OPENAI_TIMEOUT_SECONDS", 180, 3600), max_retries=0
    )
