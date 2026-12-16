"""The offline risk check in languages speech-to-text hears beyond the ten the docs list."""

import pytest

from freefall.decide.local import risk_level


@pytest.mark.parametrize(
    "text",
    [
        "invia la mail",
        "cancella il file",
        "acquista ora",
        "svuota il cestino",  # it
        "verwijder het bestand",
        "stuur de mail",
        "betaal de rekening",  # nl
        "wyślij maila",
        "usuń plik",
        "zapłać teraz",  # pl
        "dosyayı sil",
        "e-postayı gönder",
        "faturayı öde",
        "SİL",  # tr
        "надішли лист",
        "видали файл",
        "оплати рахунок",  # uk
        "kirim email",
        "hapus file",
        "bayar sekarang",  # id
        "gửi email",
        "xóa tệp",
        "mua ngay",
        "thanh toán hóa đơn",  # vi
    ],
)
def test_sends_deletes_and_payments_in_more_languages_get_the_top_level(text):
    # Speech-to-text hears more languages than the lists named; the offline
    # check is the gate's fallback, so these must ask there too.
    assert risk_level(text) == 4.0, text


@pytest.mark.parametrize(
    "text",
    [
        "mùa hè năm nay",  # season, not "mua" (buy)
        "trời mưa to",  # rain
        "múa rất đẹp",  # dance
        "Il pagò ieri",  # paid, not "pago"
        "ordina per data",  # sort by date
        "dosyayı açtım",
        "ödev yaptım",
        "kiriman sudah tiba",
        "pesan saya",
        "wiskunde is leuk",
        "plaats het hier",
        "las balas",
        "відповідь була",
    ],
)
def test_talk_that_shares_letters_with_risk_words_is_not_risky(text):
    assert risk_level(text) == 0.0, text
