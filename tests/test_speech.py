import wave

import pytest

import speech


def write(path, samples):
    with wave.open(path, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"".join(int(s).to_bytes(2, "little", signed=True) for s in samples))


def test_split_languages():
    assert speech.split_languages("Hello there!") == [("en", "Hello there!")]
    assert speech.split_languages("前面有3把椅子。") == [("zh", "前面有3把椅子。")]
    assert speech.split_languages("你好，welcome to the lab，请坐") == [
        ("zh", "你好，"), ("en", "welcome to the lab，"), ("zh", "请坐")]
    assert speech.split_languages("3把") == [("zh", "3把")]
    assert speech.split_languages("123") == [("en", "123")]


def test_empty_or_silent_audio_is_an_error(tmp_path):
    p = str(tmp_path / "a.wav")
    for samples in ([], [0] * 100):
        write(p, samples)
        with pytest.raises(RuntimeError):
            speech.check_audible(p)
    write(p, [0, 3000, -3000])
    speech.check_audible(p)


def test_silent_engine_falls_back_then_fails(tmp_path, monkeypatch):
    p = str(tmp_path / "a.wav")
    silent = lambda t, wav: write(wav, [])
    loud = lambda t, wav: write(wav, [5000] * 10)
    monkeypatch.setattr(speech, "_engines", lambda lang: [silent, loud])
    speech.synthesize("zh", "你好", p)
    monkeypatch.setattr(speech, "_engines", lambda lang: [silent])
    with pytest.raises(RuntimeError, match="Chinese"):
        speech.synthesize("zh", "你好", p)


def test_boost_failure_keeps_the_original(tmp_path, monkeypatch):
    def broken(*args):
        raise FileNotFoundError("sox")
    monkeypatch.setattr(speech, "_run", broken)
    assert speech.louder("a.wav") == "a.wav"
