"""On-device Whisper hears 30 s of a recording. A longer one is given to it in pieces, cut in pauses."""

import array
import asyncio
import itertools

import pytest

from freefall.audio import local_speech
from freefall.audio.stt import make_stt
from freefall.config import Config

RATE = 1000  # samples per second: enough for these sounds, and quick to go through
WHISPER = ["whisper:small", "whisper:turbo"]
OTHERS = ["parakeet:v3", "canary:180m-flash"]


def sound(seconds: float, level: int) -> bytes:
    """A square wave: its level says which word it is."""
    return array.array("h", itertools.islice(itertools.cycle((level, -level)), round(seconds * RATE))).tobytes()


def speech(words: int, first: int = 1, spoken: float = 0.7, pause: float = 0.3) -> bytes:
    """Numbered words, each followed by a pause with a little room noise."""
    return b"".join(sound(spoken, 1000 + 100 * n) + sound(pause, 20) for n in range(first, first + words))


def numbers(first: int, last: int) -> str:
    return " ".join(str(n) for n in range(first, last + 1))


class Recognizer:
    """Reads the numbers back. Like onnx-asr it drops what Whisper has no room for, without a word about it."""

    def __init__(self, spec: str):
        self.spec = spec
        self.heard: list[bytes] = []
        self.hints: list[str] = []

    def transcribe(self, pcm: bytes, rate: int, language_hint: str = "") -> str:
        self.heard.append(pcm)
        self.hints.append(language_hint)
        samples = array.array("h", pcm)
        if self.spec in WHISPER:
            samples = samples[: 30 * rate]
        levels = (abs(s) for s in samples)
        return " ".join(str((level - 1000) // 100) for level, _ in itertools.groupby(levels) if level >= 1000)


@pytest.fixture
def listen(monkeypatch):
    def run(spec: str, pcm: bytes, rate: int = RATE, language: str = ""):
        model = Recognizer(spec)
        monkeypatch.setattr(local_speech, "_model", model)
        text = asyncio.run(make_stt(spec, Config(stt_language=language)).transcribe(pcm, rate))
        return text, model

    return run


@pytest.mark.parametrize("spec", WHISPER)
@pytest.mark.parametrize("seconds", [31, 34, 45, 55, 56, 60, 61, 75, 90, 119, 120])
def test_every_word_of_a_long_recording_is_heard(listen, spec, seconds):
    text, model = listen(spec, speech(seconds))
    assert text == numbers(1, seconds)  # nothing lost, cut in two or heard twice
    lengths = [len(pcm) / 2 / RATE for pcm in model.heard]
    assert max(lengths) <= 30
    assert min(lengths) >= 12  # no scrap of a second or two at the end
    assert b"".join(model.heard) == speech(seconds)


@pytest.mark.parametrize("spec", WHISPER)
@pytest.mark.parametrize("seconds", [0, 1, 12, 29, 30])
def test_a_recording_whisper_has_room_for_stays_whole(listen, spec, seconds):
    pcm = speech(seconds)
    text, model = listen(spec, pcm)
    assert text == numbers(1, seconds)
    assert model.heard == [pcm]


@pytest.mark.parametrize("spec", OTHERS)
def test_the_other_models_get_the_whole_recording(listen, spec):
    pcm = speech(120)
    text, model = listen(spec, pcm)
    assert text == numbers(1, 120)
    assert model.heard == [pcm]


def test_the_cut_goes_in_the_only_pause_nearby(listen):
    pcm = sound(18.2, 1100) + sound(0.2, 20) + sound(19.6, 1200)
    text, model = listen("whisper:small", pcm)
    assert text == "1 2"
    assert 18.2 < len(model.heard[0]) / 2 / RATE < 18.4


def test_speech_without_a_pause_is_still_heard_to_the_end(listen):
    text, model = listen("whisper:small", sound(100, 1100))
    assert set(text.split()) == {"1"}
    assert sum(map(len, model.heard)) == 100 * RATE * 2
    assert max(map(len, model.heard)) <= 30 * RATE * 2


@pytest.mark.parametrize("where", ["start", "middle", "end"])
def test_whisper_is_not_given_a_silent_piece(listen, where):
    # Whisper writes words for silence, and they would become part of the request.
    quiet = sound(60, 2)
    pcm = {
        "start": quiet + speech(12),
        "middle": speech(12) + quiet + speech(12, first=13),
        "end": speech(12) + quiet,
    }[where]
    text, model = listen("whisper:small", pcm)
    assert text == numbers(1, 24 if where == "middle" else 12)
    assert all(max(array.array("h", heard)) >= 1000 for heard in model.heard)


def test_a_piece_without_words_leaves_no_gap(listen):
    text, model = listen("whisper:small", speech(12) + sound(40, 200) + speech(12, first=13))
    assert len(model.heard) == 3
    assert text == numbers(1, 24)


def test_each_piece_gets_the_language(listen):
    _, model = listen("whisper:small", speech(70), language="fr")
    assert model.hints == ["fr"] * 3


@pytest.mark.parametrize("rate", [16_000, 24_000, 44_100])
def test_pieces_keep_samples_whole_at_the_rates_in_use(rate):
    pcm = b"".join(array.array("h", [3000, -3000] * (rate * 7 // 20) + [0] * (rate * 3 // 10)) for _ in range(35))
    pieces = local_speech.whisper_pieces(pcm + b"\x01", rate)  # and a stray half sample
    assert b"".join(pieces) == pcm
    assert len(pieces) == 2
    assert all(len(piece) % 2 == 0 and len(piece) <= 30 * rate * 2 for piece in pieces)
