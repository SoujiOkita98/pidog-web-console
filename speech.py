"""Speech in English and Chinese through the HAT speaker.

The text is split by script, each piece goes to an engine that knows the
language, and the audio is checked before "said" is reported: pico2wave
(English only) returns success and an empty file when given Chinese.
Text is always passed as an argument, never through a shell.
"""
import array
import logging
import os
import re
import subprocess
import tempfile
import threading
import wave

log = logging.getLogger("console")

ZH_MODEL = os.path.expanduser(os.environ.get(
    "PIDOG_ZH_VOICE", "~/.local/share/pidog-voices/zh_CN-huayan-medium.onnx"))
BOOST_DB = float(os.environ.get("PIDOG_VOICE_BOOST_DB", "12"))
MIN_PEAK = 200  # of 32767; quieter than this is silence

_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")
_LATIN = re.compile(r"[A-Za-z\u00c0-\u024f]")
_zh_voice = None
_hushed = threading.Event()
_player = None


def split_languages(text):
    """[("zh"|"en", piece), ...]. Digits, spaces and punctuation stay with the
    language before them (or, at the start, the one after)."""
    parts, lang, buf = [], None, ""
    for ch in text:
        new = "zh" if _HAN.match(ch) else "en" if _LATIN.match(ch) else None
        if new and lang and new != lang:
            parts.append((lang, buf.strip()))
            buf = ""
        lang = new or lang
        buf += ch
    if buf.strip():
        parts.append((lang or "en", buf.strip()))
    return parts


def check_audible(path):
    with wave.open(path) as w:
        frames = w.readframes(w.getnframes())
        width = w.getsampwidth()
    if width != 2:
        return
    samples = array.array("h", frames)
    if not samples or max(max(samples), -min(samples)) < MIN_PEAK:
        raise RuntimeError("the voice engine produced no sound for this text")


def _run(*args):
    subprocess.run(args, check=True, timeout=30, capture_output=True)


def louder(wav):
    """The volume control is already at 100%, so raise the voice itself: drop
    the bass a small speaker can't play, bring the peak to full scale, then add
    BOOST_DB with a limiter (which squeezes peaks instead of clipping them)."""
    out = wav + ".loud.wav"
    try:
        _run("sox", wav, out, "highpass", "250", "gain", "-n",
             "gain", "-l", str(BOOST_DB), "gain", "-n", "-0.5")
        return out
    except Exception as e:
        log.warning("voice boost failed, using normal volume: %s", e)
        return wav


def _piper_zh(text, wav):
    global _zh_voice
    if _zh_voice is None:
        from piper import PiperVoice
        _zh_voice = PiperVoice.load(ZH_MODEL)
    with wave.open(wav, "wb") as w:
        _zh_voice.synthesize_wav(text, w)


def _engines(lang):
    if lang == "zh":
        if os.path.exists(ZH_MODEL):
            yield _piper_zh
        yield lambda t, wav: _run("espeak", "-v", "zh", "-w", wav, "--", t)
    else:
        yield lambda t, wav: _run("pico2wave", "-l", "en-US", "-w", wav, "--", t)
        yield lambda t, wav: _run("espeak", "-v", "en-us", "-w", wav, "--", t)


def synthesize(lang, text, wav):
    error = None
    for engine in _engines(lang):
        try:
            engine(text, wav)
            check_audible(wav)
            return
        except Exception as e:
            error = e
            log.warning("%s voice engine failed: %s", lang, e)
    raise RuntimeError(f"no sound for the {'Chinese' if lang == 'zh' else 'English'} text: {error}")


def hush():
    """Stop talking now."""
    _hushed.set()
    p = _player
    if p is not None and p.poll() is None:
        p.terminate()


def _play(wav):
    global _player
    _player = subprocess.Popen(["aplay", "-q", wav], stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE)
    try:
        if _hushed.is_set():             # hushed between the check and the start
            _player.terminate()
        _, err = _player.communicate(timeout=90)
    except subprocess.TimeoutExpired:
        _player.kill()
        raise
    if _player.returncode and not _hushed.is_set():
        raise RuntimeError(f"aplay failed: {err.decode(errors='ignore')[:200]}")


def speak(text):
    """Says the text. Returns False if hush() cut it short."""
    _hushed.clear()
    try:
        from robot_hat.utils import enable_speaker
        enable_speaker()
    except Exception:
        log.debug("enable_speaker unavailable", exc_info=True)
    with tempfile.TemporaryDirectory() as tmp:
        wavs = []
        for i, (lang, piece) in enumerate(split_languages(text)):
            if not re.search(r"\w", piece):
                continue
            wavs.append(os.path.join(tmp, f"{i}.wav"))
            synthesize(lang, piece, wavs[-1])
            wavs[-1] = louder(wavs[-1])
        if not wavs:
            raise RuntimeError("nothing to pronounce")
        for wav in wavs:
            if _hushed.is_set():
                break
            _play(wav)
    return not _hushed.is_set()
