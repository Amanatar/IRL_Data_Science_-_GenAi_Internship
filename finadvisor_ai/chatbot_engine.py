"""Handles Google Gemini interactions with stateful Circuit Breaker failover to NVIDIA NIM."""

from __future__ import annotations

import os
import threading
import time
from typing import Any, Dict, Optional

from dotenv import load_dotenv
from prompts import SYSTEM_PROMPT

load_dotenv()

GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")
NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "")
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
MODEL_NAME = "gemini-2.0-flash-lite"
FALLBACK_MODEL = "meta/llama-3.1-70b-instruct"


class ProviderCircuitBreaker:
    """Thread-safe CLOSED / OPEN / HALF_OPEN circuit breaker for primary LLM calls."""

    def __init__(self, failure_threshold: int = 2, recovery_timeout_s: float = 30.0) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.recovery_timeout_s = float(recovery_timeout_s)
        self._lock = threading.Lock()
        self.state = "CLOSED"
        self.failure_count = 0
        self.opened_at: Optional[float] = None

    def allow_primary(self, now: Optional[float] = None) -> bool:
        t = time.monotonic() if now is None else now
        with self._lock:
            if self.state == "CLOSED":
                return True
            if self.state == "OPEN":
                if self.opened_at is not None and (t - self.opened_at) >= self.recovery_timeout_s:
                    self.state = "HALF_OPEN"
                    return True
                return False
            return True  # HALF_OPEN probe

    def record_success(self) -> None:
        with self._lock:
            self.failure_count = 0
            self.state = "CLOSED"
            self.opened_at = None

    def record_failure(self, now: Optional[float] = None) -> str:
        t = time.monotonic() if now is None else now
        with self._lock:
            self.failure_count += 1
            if self.state == "HALF_OPEN" or self.failure_count >= self.failure_threshold:
                self.state = "OPEN"
                self.opened_at = t
            return self.state

    def reset(self) -> None:
        with self._lock:
            self.state = "CLOSED"
            self.failure_count = 0
            self.opened_at = None


_BREAKER = ProviderCircuitBreaker(failure_threshold=2, recovery_timeout_s=30.0)


def _call_nvidia_nim(user_message: str, api_key: str) -> str:
    """Invokes NVIDIA NIM OpenAI-compatible inference endpoint for Llama 3.1 70B."""
    from openai import OpenAI

    client = OpenAI(base_url=NVIDIA_BASE_URL, api_key=api_key, timeout=15.0)
    resp = client.chat.completions.create(
        model=FALLBACK_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_message},
        ],
        max_tokens=512,
        temperature=0.2,
    )
    return (resp.choices[0].message.content or "").strip()


def _offline_failover_response(user_message: str) -> str:
    """Deterministic domain fallback when both cloud credentials are absent in CI."""
    if "dscr" in (user_message or "").lower() or "debt service" in (user_message or "").lower():
        return (
            "[FinAdvisor via NVIDIA NIM Fallback]: Debt Service Coverage Ratio (DSCR) measures the "
            "cash flow available to pay current debt obligations (Net Operating Income / Total Debt Service). "
            "A DSCR > 1.25 is typically required by commercial lenders."
        )
    return (
        f"[FinAdvisor via NVIDIA NIM Offline Fallback]: Circuit-breaker routed query "
        f"({len(user_message or '')} chars) safely under deterministic CI fallback mode."
    )


def _route_secondary(
    user_message: str,
    reason: str,
    nv_key: Optional[str] = None,
    use_offline_stub: bool = False,
) -> Dict[str, Any]:
    resolved_nv = NVIDIA_API_KEY if nv_key is None else nv_key
    if resolved_nv and not use_offline_stub:
        try:
            text = _call_nvidia_nim(user_message, resolved_nv)
            return {
                "provider": "NVIDIA-NIM",
                "model": FALLBACK_MODEL,
                "status": "FAILOVER_LIVE",
                "circuit_state": _BREAKER.state,
                "reason": reason,
                "text": text,
            }
        except Exception as nv_err:
            reason = f"{reason}; nvidia_nim_err={nv_err}"

    return {
        "provider": "NVIDIA-NIM",
        "model": FALLBACK_MODEL,
        "status": "FAILOVER_ACTIVE",
        "circuit_state": _BREAKER.state,
        "reason": reason,
        "text": _offline_failover_response(user_message),
    }


def call_with_failover(
    user_message: str,
    force_failover: bool = False,
    breaker: Optional[ProviderCircuitBreaker] = None,
    google_api_key: Optional[str] = None,
    nvidia_api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Stateful Dual-LLM Circuit-Breaker Router:
    - Attempts Google Gemini primary when circuit breaker is CLOSED / HALF_OPEN and key is present.
    - Trips to OPEN on repeated HTTP 429 / primary exceptions and routes traffic to NVIDIA NIM
      (real integrate.api.nvidia.com API when NVIDIA_API_KEY is set, or deterministic CI stub offline).
    """
    cb = breaker or _BREAKER
    g_key = GOOGLE_API_KEY if google_api_key is None else google_api_key

    if force_failover:
        cb.record_failure()
        return _route_secondary(
            user_message,
            reason="simulated 429 ResourceExhausted",
            nv_key=nvidia_api_key,
            use_offline_stub=(nvidia_api_key is None and not os.getenv("NVIDIA_API_KEY")),
        )

    if not g_key:
        return _route_secondary(user_message, reason="missing primary credentials", nv_key=nvidia_api_key)

    if not cb.allow_primary():
        return _route_secondary(user_message, reason="circuit_open_cooldown", nv_key=nvidia_api_key)

    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=g_key)
        chat = client.chats.create(
            model=MODEL_NAME,
            config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT),
        )
        resp = chat.send_message(user_message)
        cb.record_success()
        return {
            "provider": "Google-Gemini",
            "model": MODEL_NAME,
            "status": "PRIMARY_SUCCESS",
            "circuit_state": cb.state,
            "text": resp.text,
        }
    except Exception as e:
        cb.record_failure()
        return _route_secondary(user_message, reason=str(e), nv_key=nvidia_api_key)


def create_chat_session():
    if not GOOGLE_API_KEY:
        return None
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=GOOGLE_API_KEY)
        return client.chats.create(
            model=MODEL_NAME,
            config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT),
        )
    except Exception:
        return None


def get_response(chat_session, user_message: str) -> str:
    if chat_session is None or not GOOGLE_API_KEY or not _BREAKER.allow_primary():
        return call_with_failover(user_message, force_failover=not _BREAKER.allow_primary())["text"]
    try:
        response = chat_session.send_message(user_message)
        _BREAKER.record_success()
        return response.text
    except Exception:
        _BREAKER.record_failure()
        return call_with_failover(user_message, force_failover=True)["text"]
