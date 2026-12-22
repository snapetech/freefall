"""What a task says when the provider refuses the call: a used-up limit, an account without
credit, a model outside the plan, or a key that no longer works.

A free Gemini key that had used up its day got "Wait a minute", an OpenAI account without
credit too, and an empty Anthropic or OpenRouter account or a refused Gemini key got no advice.
The error texts are the providers' own. Offline: the transport is a stand-in.
"""

import json

import pytest

from freefall.providers._http import _safe_error_text
from freefall.providers.base import next_step

from test_network_answers_instead import KEY_STEP, failed

CREDIT = "Your account with this provider does not have enough credit. Add credit on its website or pick another model."
TODAY = "Today's limit for this model is used up. Pick another model or try again tomorrow."
PLAN = "Your plan with this provider does not include this model. Pick another model or check the plan on its website."
SPENT = "The spending limit of this key is used up. Raise it on the provider's website or pick another model."
MINUTE = "Wait a minute or pick another model."

GEMINI_QUOTA = (
    "You exceeded your current quota, please check your plan and billing details. For more information on this "
    "error, head to: https://ai.google.dev/gemini-api/docs/rate-limits. To monitor your current usage, head to: "
    "https://ai.dev/rate-limit. \n* Quota exceeded for metric: generativelanguage.googleapis.com/"
    "generate_content_free_tier_requests, limit: {limit}, model: gemini-3-flash\nPlease retry in 34.074824224s."
)
OPENAI_QUOTA = (
    "You exceeded your current quota, please check your plan and billing details. For more information on this "
    "error, read the docs: https://platform.openai.com/docs/guides/error-codes/api-errors."
)


def gemini_quota(quota_id, limit=20):
    violation = {"quotaId": quota_id, "quotaDimensions": {"model": "gemini-3-flash"}, "quotaValue": str(limit)}
    details = [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violation]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "34s"},
    ]
    return dict(code=429, message=GEMINI_QUOTA.format(limit=limit), status="RESOURCE_EXHAUSTED", details=details)


def gemini_key(message):
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}]
    return dict(code=400, message=message, status="INVALID_ARGUMENT", details=details)


def openrouter_limit(code, source):
    # openrouter.ai/docs/limits.md
    return dict(code=code, message="Budget limit exceeded (weekly limit).", metadata={"limit_source": source})


GEMINI, OPENAI = "gemini:gemini-3-flash", "openai:gpt-6-luna"
ANTHROPIC, OPENROUTER = "anthropic:claude-haiku-5-5", "openrouter:made-up"
ANSWERS = {
    "Gemini, the day": (GEMINI, 429, gemini_quota("GenerateRequestsPerDayPerProjectPerModel-FreeTier"), TODAY),
    "Gemini, the minute": (GEMINI, 429, gemini_quota("GenerateRequestsPerMinutePerProjectPerModel-FreeTier"), MINUTE),
    "Gemini, not free": (GEMINI, 429, gemini_quota("GenerateRequestsPerDayPerProjectPerModel-FreeTier", 0), PLAN),
    "Gemini, wrong key": (GEMINI, 400, gemini_key("API key not valid. Please pass a valid API key."), KEY_STEP),
    "Gemini, old key": (GEMINI, 400, gemini_key("API key expired. Please renew the API key."), KEY_STEP),
    "OpenAI, no credit": (
        OPENAI,
        429,
        dict(message=OPENAI_QUOTA, type="insufficient_quota", code="insufficient_quota"),
        CREDIT,
    ),
    "OpenAI, too fast": (
        OPENAI,
        429,
        dict(message="Rate limit reached for gpt-6-luna on tokens per min (TPM).", code="rate_limit_exceeded"),
        MINUTE,
    ),
    "Anthropic, no credit": (
        ANTHROPIC,
        400,
        dict(
            type="invalid_request_error",
            message="Your credit balance is too low to access the Anthropic API. "
            "Please go to Plans & Billing to upgrade or purchase credits.",
        ),
        CREDIT,
    ),
    "OpenRouter, no credit": (OPENROUTER, 402, dict(code=402, message="Insufficient credits"), CREDIT),
    "OpenRouter, the free day": (
        OPENROUTER,
        429,
        dict(code=429, message="Rate limit exceeded: free-models-per-day. Add 10 credits to unlock 1000 requests"),
        TODAY,
    ),
    "OpenRouter, the key's limit": (OPENROUTER, 403, openrouter_limit(403, "openrouter_key_limit"), SPENT),
    "OpenRouter, the key's limit as 402": (OPENROUTER, 402, openrouter_limit(402, "openrouter_key_limit"), SPENT),
    "OpenRouter, a team budget": (OPENROUTER, 403, openrouter_limit(403, "openrouter_guardrail_budget"), SPENT),
    "OpenRouter, a refused key": (OPENROUTER, 403, dict(code=403, message="Invalid credentials"), KEY_STEP),
    "OpenRouter, too many at once": (OPENROUTER, 402, openrouter_limit(402, "openrouter_in_flight_budget"), MINUTE),
    "a bad request": (ANTHROPIC, 400, dict(type="invalid_request_error", message="max_tokens: too large"), None),
}


@pytest.mark.parametrize("spec,status,error,step", ANSWERS.values(), ids=ANSWERS)
def test_the_advice_fits_the_refusal(monkeypatch, spec, status, error, step):
    exc = failed(monkeypatch, spec, (status, "application/json", json.dumps({"error": error}).encode()))
    assert next_step(exc) == step


def test_a_long_message_keeps_its_code():
    body = json.dumps({"error": {"message": "word " * 100, "code": "insufficient_quota"}}).encode()
    text = _safe_error_text(body, limit=200)
    assert len(text) == 200 and text.endswith(" (insufficient_quota)")
    assert len(_safe_error_text(json.dumps({"error": {"message": "no", "code": "x" * 999}}).encode(), limit=80)) <= 80


def test_a_key_in_the_code_field_is_hidden_before_it_is_cut(monkeypatch):
    key = "correct horse battery staple " * 4  # no known shape: only its value hides it
    monkeypatch.setenv("OPENAI_API_KEY", key)
    text = _safe_error_text(json.dumps({"error": {"message": "refused", "code": key}}).encode())
    assert "horse" not in text and text.startswith("refused (")
