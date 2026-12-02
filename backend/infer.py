"""Turn a user query into a validated acoustic target profile."""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import math
import os
import threading
import time

import pydantic

from .config import GEMINI_GENERATION_MODELS, GEMINI_TIMEOUT_MS, is_valid_api_key

logger = logging.getLogger(__name__)

_MODELS_TO_TRY = list(GEMINI_GENERATION_MODELS)
PROFILE_CACHE_TTL_SECONDS = 3600
PROFILE_CACHE_MAX_ENTRIES = 512
_profile_cache: OrderedDict[str, tuple[float, dict[str, float]]] = OrderedDict()
_profile_cache_lock = threading.RLock()

DEFAULT_PROFILE: dict[str, float] = {
    "sub_bass": 0.0, "bass": 0.0, "low_mids": 0.0, "mids": 0.0,
    "presence": 0.0, "treble": 0.0, "air": 0.0,
    "sibilance_risk": 0.0, "tonal_tilt": 0.0, "bass_to_treble": 0.0,
}


class TargetProfile(pydantic.BaseModel):
    sub_bass: float
    bass: float
    low_mids: float
    mids: float
    presence: float
    treble: float
    air: float
    sibilance_risk: float
    tonal_tilt: float
    bass_to_treble: float

    @pydantic.field_validator("*")
    @classmethod
    def _validate_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Target profile values must be finite numbers.")
        return value


PROMPT = """You are an audio engineering assistant. Convert this IEM search query into the requested acoustic target profile, relative to a neutral Harman in-ear 2019 target: {query!r}.

Field scales:
- sub_bass (20-60 Hz), bass (60-250 Hz), low_mids (250-500 Hz), mids (500-2000 Hz), presence (2-6 kHz), treble (6-10 kHz), air (10-20 kHz): dB deviation from neutral (typically -6.0 to +6.0).
- sibilance_risk: non-negative sharpness peak in 5-9 kHz (>= 0.0 only, never negative; 0.0 = smooth/no sibilance, 2.0-8.0 = crisp to sharp/sibilant).
- tonal_tilt: log-frequency slope (negative -2.0 to -0.3 = warm/bass-tilted; positive +0.3 to +2.0 = bright/treble-tilted; 0.0 = neutral).
- bass_to_treble: bass minus treble in dB (positive = bassier than treble; negative = brighter than bass).

Return only the schema values. Use 0.0 for unmentioned traits; do not invent product facts."""


def _is_real_key(api_key: str) -> bool:
    return is_valid_api_key(api_key)


def call_gemini_api(prompt: str, api_key: str) -> str:
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=api_key, http_options={"timeout": GEMINI_TIMEOUT_MS})
    last_exc: Exception | None = None
    for model in _MODELS_TO_TRY:
        try:
            response = client.models.generate_content(
                model=model, contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", response_schema=TargetProfile,
                    temperature=0.0,
                ),
            )
            if not response.text:
                raise RuntimeError(f"Gemini model {model} returned an empty response.")
            return response.text
        except Exception as exc:
            logger.warning("Gemini model %s failed: %s", model, exc)
            last_exc = exc
    raise RuntimeError("All Gemini models failed") from last_exc


def parse_acoustic_json(json_str: str) -> dict[str, float]:
    """Parse and validate LLM output before any ranking code consumes it."""
    payload = json.loads(json_str)
    return TargetProfile.model_validate(payload).model_dump()


def _cache_key(query: str) -> str:
    return " ".join(query.casefold().split())


def _cache_get(key: str) -> dict[str, float] | None:
    now = time.monotonic()
    with _profile_cache_lock:
        cached = _profile_cache.get(key)
        if cached is None:
            return None
        expires_at, profile = cached
        if expires_at <= now:
            del _profile_cache[key]
            return None
        _profile_cache.move_to_end(key)
        return dict(profile)


def _cache_set(key: str, profile: dict[str, float]) -> None:
    with _profile_cache_lock:
        _profile_cache[key] = (time.monotonic() + PROFILE_CACHE_TTL_SECONDS, dict(profile))
        _profile_cache.move_to_end(key)
        while len(_profile_cache) > PROFILE_CACHE_MAX_ENTRIES:
            _profile_cache.popitem(last=False)


def infer_target_profile(query: str) -> dict[str, float]:
    """Use Gemini once per normalized query/hour; safely fall back to neutral."""
    key = _cache_key(query)
    if not key:
        return dict(DEFAULT_PROFILE)
    if cached := _cache_get(key):
        return cached

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not _is_real_key(api_key):
        logger.warning("Gemini inference is unavailable; using a neutral target profile.")
        return dict(DEFAULT_PROFILE)

    try:
        profile = parse_acoustic_json(call_gemini_api(PROMPT.format(query=query), api_key))
    except Exception as exc:
        logger.warning("Gemini inference failed; using a neutral target profile: %s", exc)
        return dict(DEFAULT_PROFILE)
    # sibilance_risk is non-negative by definition in features.py.
    profile["sibilance_risk"] = max(0.0, profile["sibilance_risk"])
    _cache_set(key, profile)
    return profile
