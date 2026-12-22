"""What a push-to-talk recording asks for, before anything is planned.

  heard_speech(pcm, rate)   False for silence: nothing is transcribed (or sent
                            to a cloud speech service) for a recording without
                            a single loud enough moment
  clean_transcript(text)    drops the non-speech tags speech-to-text writes for
                            noise ("[BLANK_AUDIO]", "(coughing)", "[gunshot]", "♪")
  is_stop(text)             True when the whole utterance is a stop word
                            ("stop", "arrête", "توقف" ...): the session stops
                            the running task instead of starting a new one

Stop words are whole utterances only, so "stop the timer" stays a task. They
can repeat any number of times ("stop! stop! stop it!").
"""

from __future__ import annotations

import re
import unicodedata

from .vad import rms_dbfs

# Quieter than this in every 30 ms window: digital or near silence. Far below
# speech from any microphone (about -40 to -15 dBFS), so a quiet speaker
# still gets through; a noisy room does too and is left to the transcript check.
SILENCE_DBFS = -55.0
_WINDOW_S = 0.03


def heard_speech(pcm: bytes, rate: int) -> bool:
    step = max(2, int(rate * _WINDOW_S) * 2)
    silence = bytes(min(step, len(pcm)))
    for i in range(0, len(pcm), step):
        # Skip digital silence without copying each window. A short tail still gets measured.
        if pcm.startswith(silence, i):
            continue
        if rms_dbfs(pcm[i : i + step]) > SILENCE_DBFS:
            return True
    return False


# [BLANK_AUDIO], [ Silence ], (coughs), (music), *laughs*, ♪ ... ♪
_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)|（[^）]*）|［[^］]*］|【[^】]*】|\*[^*]*\*|[♪♫]+")


def clean_transcript(text: str) -> str:
    """The spoken words only; "" when the transcript holds nothing but noise tags."""
    words = _TAGS.sub(" ", text or "")
    if not any(unicodedata.category(ch)[0] in "LN" for ch in words):
        return ""
    return " ".join(words.split())


def _norm(text: str) -> str:
    """Lower case, no punctuation except ' and -, no combining marks (Arabic
    short vowels, decomposed accents), single spaces."""
    s = unicodedata.normalize("NFD", text.replace("’", "'").lower())
    s = "".join(
        " " if unicodedata.category(ch)[0] == "P" and ch not in "'-" else ch
        for ch in s
        if unicodedata.category(ch) != "Mn"
    )
    return " ".join(s.split()).strip(" '-")


_STOP_WORDS = {
    # English
    "stop",
    "stop it",
    "stop now",
    "stop that",
    "stop stop",
    "cancel",
    "cancel that",
    "cancel it",
    "abort",
    "halt",
    "never mind",
    "nevermind",
    "that's enough",
    "freeze",
    # French
    "arrête",
    "arrete",
    "arrêtez",
    "arretez",
    "arrête-toi",
    "arrête toi",
    "arrête ça",
    "stoppe",
    "annule",
    "annuler",
    "arrêter",
    "arrête maintenant",
    "ça suffit",
    # Spanish, Portuguese
    "para",
    "pare",
    "detente",
    "alto",
    "cancela",
    "basta",
    "parar",
    "para ya",
    "detener",
    "cancelar",
    "ya basta",
    "pare agora",
    "chega",
    # German
    "stopp",
    "abbrechen",
    "aufhören",
    "hör auf",
    "stoppen",
    "anhalten",
    "es reicht",
    # Italian, Polish
    "ferma",
    "fermati",
    "annulla",
    "zatrzymaj",
    "przestań",
    "anuluj",
    # Arabic (with and without the article and hamza forms)
    "توقف",
    "وقف",
    "قف",
    "أوقف",
    "اوقف",
    "كفى",
    "إلغاء",
    "الغاء",
    "ألغ",
    "الغ",
    # Hebrew
    "עצור",
    "עצרי",
    "תעצור",
    "תעצרי",
    "עצור עכשיו",
    "הפסק",
    "הפסיקי",
    "תפסיק",
    "תפסיקי",
    "מספיק",
    "די",
    "ביטול",
    "בטל",
    "תבטל",
    "עזוב",
    "לא משנה",
    "סטופ",
    # Hindi, Chinese, Japanese, Korean, Russian
    "रुको",
    "बंद करो",
    "रुक जाओ",
    "रुकिए",
    "रोको",
    "बस करो",
    "रद्द करो",
    "ruko",
    # Gujarati
    "રોકો",
    "રોકાઈ જાઓ",
    "અટકો",
    "બંધ કરો",
    "roko",
    "停",
    "停止",
    "停下",
    "别动",
    "取消",
    "止めて",
    "やめて",
    "ストップ",
    "止まれ",
    "止まって",
    "やめてください",
    "止めてください",
    "停止してください",
    "キャンセル",
    "中止",
    "멈춰",
    "그만",
    "정지",
    "그만해",
    "그만하세요",
    "멈춰줘",
    "멈추세요",
    "취소",
    "중지",
    "стоп",
    "остановись",
    "хватит",
    "отмена",
    "остановитесь",
    "стой",
    "прекрати",
    "перестань",
    "отмени",
}
_STOP_WORDS = {_norm(w) for w in _STOP_WORDS}
_STOP_MAX_WORDS = max(len(w.split()) for w in _STOP_WORDS)
_POLITE = "|".join(
    _norm(w)
    for w in "hey|ok|okay|please|freefall|s'il te plait|por favor|bitte|من فضلك|"
    "בבקשה|пожалуйста|주세요|per favore|proszę".split("|")
)
_LEAD = re.compile(rf"^(?:(?:{_POLITE})\s+)+")
_TRAIL = re.compile(rf"(?:\s+(?:{_POLITE}))+$")

# A Chinese or Japanese transcript can omit either pause in a repeated
# stop. Keep these whole utterances out of the list of repeatable words.
_JOINED_STOPS = {
    form
    for word in _STOP_WORDS
    if re.fullmatch(r"[\u3040-\u30ff\u4e00-\u9fff]+", word)
    for form in (word * 2, word * 3, f"{word} {word * 2}", f"{word * 2} {word}")
}


def is_stop(text: str) -> bool:
    s = _norm(clean_transcript(text))
    if s in _JOINED_STOPS:
        return True
    s = _TRAIL.sub("", _LEAD.sub("", s)).strip()
    # One stop phrase, or several in a row: people repeat themselves when the
    # agent does the wrong thing ("stop stop stop stop", "stop it! stop it!").
    # Every word must belong to a stop phrase, so "stop stop the music" is a task.
    words = s.split()
    ends = {0}  # word counts from the start that are stop phrases only
    for end in range(1, len(words) + 1):
        if any(
            end - n in ends and " ".join(words[end - n : end]) in _STOP_WORDS
            for n in range(1, min(end, _STOP_MAX_WORDS) + 1)
        ):
            ends.add(end)
    return bool(words) and len(words) in ends
