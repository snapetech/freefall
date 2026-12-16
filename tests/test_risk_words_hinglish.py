"""The offline risk check on Hinglish: Hindi written in Latin letters, as speech-to-text often writes it."""

import pytest

from freefall.decide.local import risk_level


@pytest.mark.parametrize(
    "text",
    [
        "mail bhejo",
        "paise bhej do",
        "ye file mita do",
        "sab photos hata do",
        "ye phone kharid lo",
        "bijli ka bill chuka do",
        "order kar do",
        "form jama karo",
        "MAIL BHEJO",
        "ऑर्डर कर दो",
        "बिल चुका दो",
    ],
)
def test_hinglish_sends_deletes_and_payments_get_the_top_level(text):
    # Speech-to-text often writes Hindi in Latin letters. The offline check is
    # the gate's fallback when the remote decider is slow, so these must ask.
    assert risk_level(text) == 4.0, text


@pytest.mark.parametrize(
    "text",
    ["maine kal mail padha", "Mitali ko call karo", "hataash mat ho", "bhaiya kaise ho", "agla tab kholo"],
)
def test_hinglish_talk_that_shares_letters_is_not_risky(text):
    assert risk_level(text) == 0.0, text
