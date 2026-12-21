"""Token shapes a provider or a tool echoes back are scrubbed from logs.

Each pattern here is pinned at the length its issuer uses, and every one has a
near miss that must survive: a prefix on its own, a word that starts with the
prefix, and the identifier that sits next to the secret (a Twilio account SID
is not a key). `error_text` is the path a provider's message takes into a log,
so the last test checks the scrubbing there too.

The values are built from parts so that a test fixture never holds a string a
secret scanner reads as a live key: what matters is the shape `redact` sees at
run time, and every one of these is assembled to the issuer's exact length.
"""

import pytest

from freefall.redact import MARK, error_text, redact, redact_provider_text

GITHUB_CLASSIC_BODY = "16C7e42F292c6912E7710c838347Ae178B4a"  # 36 characters
GITHUB_FINE_BODY = "11ABCDEFG0123456789ab" + "_" + "a1B2c3D4e5" * 5 + "a1B2c3D4e"
GITLAB_BODY = "abcdefghij" + "1234567890"
AWS_BODY = "IOSFODNN7EXAMPLE"  # 16 characters after the four-letter prefix
HF_BODY = "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0hL2n"  # 34
NPM_BODY = "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0hL2nP5"  # 36
STRIPE_BODY = "aB3dE6gH9jK2mN5pQ8sT1vW4"  # 24
SENDGRID_FIRST = "aB3dE6gH9jK2mN5pQ8sT1v"  # 22
SENDGRID_SECOND = "wX4yZ7cF0hL2nP5rS8uV1bD6eG9jK3mQ7tY0aC4fH8k"  # 43
TWILIO_HEX = "0123456789abcdef" + "0123456789abcdef"  # 32
TWILIO_UPPER_HEX = "0123456789ABCDEF" + "0123456789ABCDEF"  # 32

SECRETS = [
    # GitHub: classic personal token, and the OAuth, user-to-server,
    # server-to-server and refresh prefixes, each with 36 base62 characters.
    *[prefix + GITHUB_CLASSIC_BODY for prefix in ("ghp_", "gho_", "ghu_", "ghs_", "ghr_")],
    # GitHub: fine-grained token.
    "github_pat_" + GITHUB_FINE_BODY,
    # GitLab personal and project access tokens.
    "glpat-" + GITLAB_BODY,
    # AWS access key ids, all four prefixes.
    *[prefix + AWS_BODY for prefix in ("AKIA", "ASIA", "ABIA", "ACCA")],
    # Hugging Face user token.
    "hf_" + HF_BODY,
    # npm automation token.
    "npm_" + NPM_BODY,
    # Stripe secret and restricted keys, live and test.
    *[prefix + STRIPE_BODY for prefix in ("sk_live_", "sk_test_", "rk_live_")],
    # SendGrid API key.
    "SG." + SENDGRID_FIRST + "." + SENDGRID_SECOND,
    # Twilio API key.
    "SK" + TWILIO_HEX,
    "SK" + TWILIO_UPPER_HEX,
]


@pytest.mark.parametrize("secret", SECRETS)
def test_a_token_shape_is_scrubbed(secret):
    text = f"the gateway answered 401 for key {secret} (retry in 2 s)"
    out = redact(text)
    assert secret not in out
    assert MARK in out
    # The rest of the message stays useful.
    assert "the gateway answered 401" in out


NEAR_MISSES = [
    # A prefix on its own is a word about the prefix, not a key.
    "the ghp_ prefix and the github_pat_ prefix",
    "we store the AKIA prefix and the hf_ prefix",
    # A word that starts with a prefix.
    "hf_model and npm_install and glpat- are not keys",
    # Too short: one character short of the issuer's length.
    "ghp_" + GITHUB_CLASSIC_BODY[:-1],
    "AKIA" + AWS_BODY[:-1],
    "SK" + TWILIO_HEX[:-1],
    # An identifier that sits next to the secret and is not one: a Twilio
    # account SID (AC and 32 hex) names the account and is safe to show.
    "AC" + TWILIO_HEX,
    # A host that starts with the SendGrid prefix.
    "SG.example.com answered 502",
    # A path and a model id.
    "https://api.example.com/v1beta/models/gemini-2.5-flash:generateContent",
]


@pytest.mark.parametrize("text", NEAR_MISSES)
def test_a_near_miss_is_kept(text):
    assert redact(text) == text


def test_a_key_shape_reaches_a_log_line_scrubbed():
    exc = RuntimeError(f"401 Unauthorized: bad token ghp_{GITHUB_CLASSIC_BODY} for https://api.example.com/v1/x")
    line = error_text(exc)
    assert "ghp_" not in line
    assert "api.example.com" in line


def test_a_provider_message_is_scrubbed_before_it_is_shown():
    text = "Incorrect API key provided: AKIA" + AWS_BODY
    assert "AKIA" + AWS_BODY not in redact_provider_text(text)
