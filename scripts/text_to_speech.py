#!/usr/bin/env python3
"""Synthesize speech from text using one of two backends.

Counterpart of `transcribe_audio.py`. Where Whisper turns audio into text,
this turns text into audio - useful when User wants the bot to reply with a
voice note, or when any pipeline needs spoken output.

Two backends:
  * `edge` - Microsoft Edge's free neural TTS via the `edge-tts` package.
    Free, ~75 languages, decent. Hebrew is hard-capped at 2 voices
    (Avri/Hila), neither great. English has Microsoft's newer Copilot-tier
    voices (Andrew, Ava, Brian, Emma) which are very natural.
  * `minimax` - MiniMax T2A v2 (speech-2.8-hd model). Paid API
    (pay-as-you-go, ~$0.05-0.15 per 1k chars), noticeably better Hebrew
    output than Edge. Requires `MINIMAX_API_KEY` env var.

Default backend selection (`--backend auto`, the default):
  * Hebrew  (`--lang he`) -> minimax if `MINIMAX_API_KEY` is set, else edge.
  * English (`--lang en`) -> minimax if `MINIMAX_API_KEY` is set, else edge.

When MINIMAX_API_KEY is set, both Hebrew AND English are *forced* to MiniMax
even if the caller passed `--backend edge` (Edge gets selected only when
MINIMAX_API_KEY is missing or `--allow-edge` is set). This is on purpose:
long-running cursor-agent sessions kept reverting to Edge from old turns
where MiniMax wasn't wired in yet, so the muscle-memory keeps producing
the worse voice. Belt-and-braces enforcement here.

Override with `--backend edge|minimax` to force one explicitly. Pass
`--voice` to pick any specific voice on the chosen backend; for edge run
`edge-tts --list-voices`, for minimax see
https://platform.minimax.io/docs/faq/system-voice-id (note: Hebrew system
voices like `Hebrew_male_1_v1` only exist on `speech-2.8-hd`).

Run with the dedicated venv at /opt/assistant/.venv-tts:

    /opt/assistant/.venv-tts/bin/python \
        /opt/assistant/scripts/text_to_speech.py \
        --text "שלום, זו הודעה קולית" --out /tmp/hello.ogg

Reads --text, --in-file, or stdin. Writes MP3 by default; pass --format ogg
to get an Opus-in-Ogg file directly playable as a WhatsApp voice note (no
re-encoding by the WhatsApp bridge needed). Conversion uses ffmpeg for the
edge backend; minimax returns Ogg/Opus natively.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

# Backend choices.
BACKEND_EDGE = "edge"
BACKEND_MINIMAX = "minimax"
BACKEND_AUTO = "auto"
BACKENDS = (BACKEND_EDGE, BACKEND_MINIMAX, BACKEND_AUTO)

# Per-(backend, language) default voices. Picked once, refined as User
# tells us what sounds best. Always overridable with `--voice`.
#
# edge / he: only two Hebrew voices ship in edge-tts; Avri (male) is
# slightly more pleasant of the two, default kept here for the fallback
# path when MINIMAX_API_KEY isn't set.
# edge / en: Microsoft's newest Copilot-tuned voice. "Warm, confident,
# authentic".
# minimax / he: Hebrew_female_1_v1 on speech-2.8-hd. After A/B-ing
# Hebrew_male_1_v1 vs Hebrew_female_1_v1 in WhatsApp, User preferred the
# female timbre at 1.2x speed (less monotone than Avri, less robotic than
# the MiniMax male). Bot's "שמעון" name is just a label - the actual
# voice doesn't have to match grammatical gender.
# minimax / en: English_Trustworth_Man is a stable, narrator-style male
# voice on speech-2.8-hd. After User preferred MiniMax over Edge for Hebrew,
# he wanted English to also route through MiniMax for tonal consistency
# (the female Hebrew + male English pairing keeps the bot's two reply
# modes distinct so it's obvious from voice alone which language was used).
DEFAULT_VOICES: dict[tuple[str, str], str] = {
    (BACKEND_EDGE, "he"): "he-IL-AvriNeural",
    (BACKEND_EDGE, "en"): "en-US-AndrewNeural",
    (BACKEND_MINIMAX, "he"): "Hebrew_female_1_v1",
    (BACKEND_MINIMAX, "en"): "English_Trustworth_Man",
}

# Per-(backend, language) default speaking rate. Most voices want 0%
# (= speed 1.0). MiniMax voices sound a bit slow at the 1.0x baseline;
# User prefers a moderate speed-up:
#   - Hebrew (Hebrew_female_1_v1) at +20% (= speed 1.2).
#   - English (English_Trustworth_Man) at +25% (= speed 1.25) - the
#     "Trustworthy Man" narrator is slightly slower-paced than the
#     Hebrew female voice, so it gets a slightly bigger nudge.
# User-supplied `--rate` always wins.
DEFAULT_RATES: dict[tuple[str, str], str] = {
    (BACKEND_MINIMAX, "he"): "+20%",
    (BACKEND_MINIMAX, "en"): "+25%",
}

SUPPORTED_LANGS = sorted({lang for _, lang in DEFAULT_VOICES})
DEFAULT_LANG = "he"

# MiniMax T2A endpoint + model. The 2.8-hd model is the only one with
# dedicated Hebrew system voices (the older 2.6-hd works for Hebrew via
# language_boost on a non-Hebrew voice, but 2.8-hd's native Hebrew_male_1_v1
# sounds noticeably better).
MINIMAX_ENDPOINT = "https://api.minimax.io/v1/t2a_v2"
MINIMAX_MODEL = "speech-2.8-hd"
MINIMAX_TIMEOUT_SEC = 60

# Map our --format flag onto MiniMax's audio_setting.format. MiniMax can
# return Opus-in-Ogg directly (skipping the ffmpeg re-encode the edge
# backend needs), so 'ogg' maps cleanly without involving ffmpeg.
_MINIMAX_FORMAT_MAP = {"mp3": "mp3", "ogg": "opus"}

# Backwards-compat shims for any caller still importing the old names.
LANG_DEFAULT_VOICES = {lang: DEFAULT_VOICES[(BACKEND_EDGE, lang)] for lang in SUPPORTED_LANGS}
DEFAULT_VOICE = LANG_DEFAULT_VOICES[DEFAULT_LANG]


async def _synthesize_mp3(
    text: str,
    *,
    voice: str,
    rate: str,
    volume: str,
    pitch: str,
    out_mp3: Path,
) -> None:
    import edge_tts

    communicate = edge_tts.Communicate(
        text,
        voice=voice,
        rate=rate,
        volume=volume,
        pitch=pitch,
    )
    await communicate.save(str(out_mp3))


def _mp3_to_opus_ogg(mp3_path: Path, ogg_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found on PATH; install it or use --format mp3")
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-i",
        str(mp3_path),
        "-c:a",
        "libopus",
        "-b:a",
        "32k",
        "-ar",
        "48000",
        "-ac",
        "1",
        "-application",
        "voip",
        str(ogg_path),
    ]
    subprocess.run(cmd, check=True)


def _synthesize_minimax(
    text: str,
    *,
    voice_id: str,
    fmt: str,
    speed: float,
    vol: float,
    pitch: int,
    language_boost: str,
    out_path: Path,
) -> dict:
    api_key = os.environ.get("MINIMAX_API_KEY")
    if not api_key:
        raise RuntimeError(
            "MINIMAX_API_KEY env var not set - required for the minimax "
            "backend. Add it to bot/.env (gitignored) or your shell."
        )

    minimax_format = _MINIMAX_FORMAT_MAP.get(fmt)
    if minimax_format is None:
        raise ValueError(
            f"minimax backend doesn't support format {fmt!r} "
            f"(supported: {sorted(_MINIMAX_FORMAT_MAP)})"
        )

    payload = {
        "model": MINIMAX_MODEL,
        "text": text,
        "stream": False,
        "language_boost": language_boost,
        "output_format": "url",
        "voice_setting": {
            "voice_id": voice_id,
            "speed": speed,
            "vol": vol,
            "pitch": pitch,
        },
        "audio_setting": {
            # 32 kHz/128 kbps is the docs' default for mp3. Opus on
            # MiniMax doesn't accept 32 kHz (server returns "sample rate
            # 32000 not supported in opus"), so use 24 kHz for opus -
            # it's in MiniMax's enum and Opus handles arbitrary input
            # rates internally (encodes natively at 48 kHz regardless).
            "sample_rate": 24000 if minimax_format == "opus" else 32000,
            "bitrate": 128000,
            "format": minimax_format,
            "channel": 1,
        },
    }
    req = urllib.request.Request(
        MINIMAX_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=MINIMAX_TIMEOUT_SEC) as resp:
        body = json.loads(resp.read().decode("utf-8"))

    base = body.get("base_resp") or {}
    status_code = base.get("status_code")
    if status_code != 0:
        raise RuntimeError(
            f"minimax t2a failed: status_code={status_code} "
            f"status_msg={base.get('status_msg')!r} "
            f"trace_id={body.get('trace_id')!r}"
        )

    data = body.get("data") or {}
    audio_url = data.get("audio")
    if not audio_url or not audio_url.startswith("http"):
        raise RuntimeError(
            f"minimax t2a returned no audio url (got: {audio_url!r})"
        )

    # Download to the requested output path. The URL is a presigned OSS
    # link valid 24h, so a plain GET is fine.
    with urllib.request.urlopen(audio_url, timeout=MINIMAX_TIMEOUT_SEC) as r:
        out_path.write_bytes(r.read())

    extra = body.get("extra_info") or {}
    return {
        "trace_id": body.get("trace_id"),
        "audio_length_ms": extra.get("audio_length"),
        "usage_characters": extra.get("usage_characters"),
    }


def synthesize(
    text: str,
    out_path: Path,
    *,
    voice: str = DEFAULT_VOICE,
    rate: str = "+0%",
    volume: str = "+0%",
    pitch: str = "+0Hz",
    fmt: str = "mp3",
    backend: str = BACKEND_EDGE,
    language_boost: str = "Hebrew",
) -> dict:
    if not text.strip():
        raise ValueError("empty text")
    if backend not in (BACKEND_EDGE, BACKEND_MINIMAX):
        raise ValueError(f"unknown backend: {backend!r}")
    if fmt not in ("mp3", "ogg"):
        raise ValueError(f"unknown format: {fmt!r} (expected 'mp3' or 'ogg')")

    t0 = time.time()
    out_path = out_path.expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    extra: dict = {}

    if backend == BACKEND_EDGE:
        if fmt == "mp3":
            asyncio.run(
                _synthesize_mp3(
                    text,
                    voice=voice,
                    rate=rate,
                    volume=volume,
                    pitch=pitch,
                    out_mp3=out_path,
                )
            )
        else:  # ogg
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
                tmp_mp3 = Path(tmp.name)
            try:
                asyncio.run(
                    _synthesize_mp3(
                        text,
                        voice=voice,
                        rate=rate,
                        volume=volume,
                        pitch=pitch,
                        out_mp3=tmp_mp3,
                    )
                )
                _mp3_to_opus_ogg(tmp_mp3, out_path)
            finally:
                tmp_mp3.unlink(missing_ok=True)
    else:  # minimax
        # MiniMax accepts speed [0.5, 2.0], vol (0, 10], pitch [-12, 12].
        # The edge-style "+10%" / "+30Hz" strings don't translate cleanly,
        # so for now treat rate/volume/pitch passthrough as best-effort:
        # parse a leading signed number, default to neutral on failure.
        speed = _parse_pct_to_factor(rate, default=1.0, lo=0.5, hi=2.0)
        vol_f = _parse_pct_to_factor(volume, default=1.0, lo=0.01, hi=10.0)
        pitch_i = _parse_pitch_to_int(pitch, default=0, lo=-12, hi=12)
        extra = _synthesize_minimax(
            text,
            voice_id=voice,
            fmt=fmt,
            speed=speed,
            vol=vol_f,
            pitch=pitch_i,
            language_boost=language_boost,
            out_path=out_path,
        )

    elapsed = time.time() - t0
    return {
        "backend": backend,
        "voice": voice,
        "format": fmt,
        "out": str(out_path),
        "bytes": out_path.stat().st_size,
        "elapsed_s": round(elapsed, 2),
        **{k: v for k, v in extra.items() if v is not None},
    }


def _parse_pct_to_factor(s: str, *, default: float, lo: float, hi: float) -> float:
    """Parse '+10%' / '-25%' -> 1.10 / 0.75 (clamped to [lo, hi])."""
    try:
        n = float(str(s).strip().rstrip("%"))
        return max(lo, min(hi, 1.0 + n / 100.0))
    except (ValueError, TypeError):
        return default


def _parse_pitch_to_int(s: str, *, default: int, lo: int, hi: int) -> int:
    """Parse '+30Hz' / '-50Hz' -> a small int in [lo, hi]. Edge uses Hz,
    MiniMax uses semitone-ish steps; we map ~50Hz -> 1 step. Lossy but
    fine for the rare case User tweaks pitch."""
    try:
        n = float(str(s).strip().rstrip("Hz").rstrip("hz"))
        return max(lo, min(hi, int(round(n / 50.0))))
    except (ValueError, TypeError):
        return default


def _read_text(args: argparse.Namespace) -> str:
    if args.text is not None:
        return args.text
    if args.in_file is not None:
        return args.in_file.read_text(encoding="utf-8")
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise SystemExit("error: no text provided (use --text, --in-file, or stdin)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--text", help="Text to speak. If omitted, reads --in-file or stdin.")
    src.add_argument("--in-file", type=Path, help="Read text from this UTF-8 file.")
    parser.add_argument("--out", type=Path, required=True, help="Output audio path.")
    parser.add_argument(
        "--lang",
        default=None,
        choices=SUPPORTED_LANGS,
        help=(
            "Language shortcut. Picks a sensible default voice for that "
            "language on the chosen backend, when --voice is not given. "
            f"Defaults to '{DEFAULT_LANG}' if neither --lang nor --voice is passed. "
            "Also drives backend auto-selection (Hebrew -> minimax if "
            "MINIMAX_API_KEY is set, English -> edge)."
        ),
    )
    parser.add_argument(
        "--backend",
        default=BACKEND_AUTO,
        choices=list(BACKENDS),
        help=(
            "Which TTS backend to use. 'auto' picks per-language: Hebrew "
            "uses minimax (if MINIMAX_API_KEY is set, otherwise falls back "
            "to edge), English uses edge. 'edge' = Microsoft Edge TTS "
            "(free). 'minimax' = MiniMax T2A v2 (paid, better Hebrew). "
            f"Default: {BACKEND_AUTO}."
        ),
    )
    parser.add_argument(
        "--voice",
        default=None,
        help=(
            "Explicit voice id (overrides --lang's default). Edge Hebrew: "
            "he-IL-AvriNeural (male), he-IL-HilaNeural (female). Edge English: "
            "en-US-AndrewNeural, en-US-AvaNeural, en-US-BrianNeural, "
            "en-US-EmmaNeural (Copilot-tier). MiniMax Hebrew: Hebrew_male_1_v1 "
            "(only on speech-2.8-hd). MiniMax English: any English_* voice "
            "from https://platform.minimax.io/docs/faq/system-voice-id."
        ),
    )
    parser.add_argument(
        "--rate",
        default=None,
        help=(
            "Speaking rate as a signed percentage, e.g. '-10%%' or '+25%%'. "
            "If omitted, uses a per-(backend,lang) default: +20%% for "
            "MiniMax Hebrew, +25%% for MiniMax English, +0%% everywhere else."
        ),
    )
    parser.add_argument(
        "--volume",
        default="+0%",
        help="Volume as a signed percentage (default: +0%%).",
    )
    parser.add_argument(
        "--pitch",
        default="+0Hz",
        help="Pitch shift in Hz, e.g. '-50Hz' or '+30Hz' (default: +0Hz).",
    )
    parser.add_argument(
        "--format",
        default="mp3",
        choices=["mp3", "ogg"],
        help="Output container/codec. 'ogg' = Opus-in-Ogg (WhatsApp voice-note compatible).",
    )
    parser.add_argument(
        "--allow-edge",
        action="store_true",
        help=(
            "Permit Edge for any language even when MINIMAX_API_KEY is set. "
            "By default, Hebrew/English + MiniMax-key always routes to MiniMax "
            "regardless of --backend / --voice (long cursor-agent sessions "
            "kept defaulting to Edge from old turns). Use this only for "
            "explicit Edge-vs-MiniMax comparison runs."
        ),
    )
    # Old --allow-edge-hebrew alias kept so any in-flight cursor-agent that
    # learned the longer flag name doesn't crash on argparse. Same effect as
    # --allow-edge (which now covers both languages).
    parser.add_argument(
        "--allow-edge-hebrew",
        action="store_true",
        dest="allow_edge_hebrew_alias",
        help=argparse.SUPPRESS,
    )
    args = parser.parse_args(argv)

    text = _read_text(args)
    lang = args.lang or DEFAULT_LANG
    allow_edge = bool(args.allow_edge or args.allow_edge_hebrew_alias)
    backend = _resolve_backend(args.backend, lang, allow_edge=allow_edge)
    voice = args.voice or DEFAULT_VOICES.get((backend, lang))
    # Same forcing logic for `--voice`: an explicit Edge voice id passed
    # while we've forced the backend to MiniMax would crash the MiniMax API
    # ("voice_id not found"). Detect by the Edge voice naming convention
    # (`<lang>-<region>-…Neural`) and swap back to the MiniMax default for
    # the same language. Covers both `he-IL-AvriNeural` and `en-US-AndrewNeural`.
    if (
        backend == BACKEND_MINIMAX
        and lang in ("he", "en")
        and voice
        and (voice.startswith("he-IL-") or voice.startswith("en-US-") or voice.startswith("en-GB-"))
    ):
        new_voice = DEFAULT_VOICES[(BACKEND_MINIMAX, lang)]
        print(
            f"[text_to_speech] WARNING: voice {voice!r} is an Edge voice but"
            " backend was forced to MiniMax."
            f" Using {new_voice!r} instead.",
            file=sys.stderr,
        )
        voice = new_voice
    if voice is None:
        raise SystemExit(
            f"error: no default voice for backend={backend!r} lang={lang!r}; "
            f"pass --voice explicitly"
        )
    rate = args.rate if args.rate is not None else DEFAULT_RATES.get((backend, lang), "+0%")
    # MiniMax language_boost expects English names like 'Hebrew', 'English'.
    language_boost = {"he": "Hebrew", "en": "English"}.get(lang, "auto")
    try:
        info = synthesize(
            text,
            args.out,
            voice=voice,
            rate=rate,
            volume=args.volume,
            pitch=args.pitch,
            fmt=args.format,
            backend=backend,
            language_boost=language_boost,
        )
    except Exception as _e:
        # Resilience: if MiniMax fails (bad/placeholder key, quota, network),
        # fall back to Edge so the bot still produces *some* voice instead of
        # going mute. This is error-fallback, not the silent edge-reversion the
        # docstring warns about.
        if backend != BACKEND_MINIMAX:
            raise
        edge_voice = DEFAULT_VOICES.get((BACKEND_EDGE, lang))
        if edge_voice is None:
            raise
        edge_rate = args.rate if args.rate is not None else DEFAULT_RATES.get((BACKEND_EDGE, lang), "+0%")
        print(
            f"[text_to_speech] WARNING: minimax failed ({_e}); "
            f"falling back to edge voice {edge_voice!r}",
            file=sys.stderr,
        )
        info = synthesize(
            text,
            args.out,
            voice=edge_voice,
            rate=edge_rate,
            volume=args.volume,
            pitch=args.pitch,
            fmt=args.format,
            backend=BACKEND_EDGE,
            language_boost=language_boost,
        )
    print(
        f"wrote {info['out']} ({info['bytes']:,} bytes, "
        f"{info['format']}, backend={info['backend']}, voice={info['voice']}, "
        f"{info['elapsed_s']}s)"
    )
    return 0


def _resolve_backend(
    requested: str, lang: str, *, allow_edge: bool = False
) -> str:
    """Resolve `--backend auto` to a concrete backend.

    When MINIMAX_API_KEY is set, both Hebrew and English are *forced* to
    MiniMax even if the caller asked for Edge. Edge's voices are objectively
    worse than MiniMax for Hebrew (Avri/Hila are robotic) and User prefers
    the MiniMax male English voice for tonal consistency with the MiniMax
    female Hebrew. Long-running cursor-agent sessions kept muscle-memorying
    `--backend edge` from pre-MiniMax turns and the prompt-builder nudge
    alone wasn't reliable enough. Pass `--allow-edge` (humans / debug paths
    only) to bypass for explicit Edge-vs-MiniMax comparison runs.
    """
    if (
        lang in ("he", "en")
        and os.environ.get("MINIMAX_API_KEY")
        and not allow_edge
    ):
        if requested == BACKEND_EDGE:
            print(
                f"[text_to_speech] WARNING: --backend edge requested for {lang!r},"
                " but MINIMAX_API_KEY is set. Forcing MiniMax (better quality,"
                " consistent across languages). Pass --allow-edge to override.",
                file=sys.stderr,
            )
        return BACKEND_MINIMAX
    if requested != BACKEND_AUTO:
        return requested
    if lang in ("he", "en") and os.environ.get("MINIMAX_API_KEY"):
        return BACKEND_MINIMAX
    return BACKEND_EDGE


if __name__ == "__main__":
    sys.exit(main())
