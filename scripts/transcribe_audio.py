#!/usr/bin/env python3
"""Transcribe an audio file using ivrit-ai's Hebrew-tuned Whisper.

Designed for the uri-assistant Linux service. Optimized for the Hebrew (he)
content User receives over WhatsApp, but works for English / mixed audio too —
ivrit-ai/whisper-large-v3-turbo-ct2 inherits multilingual coverage from
whisper-large-v3-turbo and just adds Hebrew-domain fine-tuning.

Run with the dedicated venv at /opt/assistant/.venv-whisper:

    /opt/assistant/.venv-whisper/bin/python \
        /opt/assistant/scripts/transcribe_audio.py /path/to/audio.ogg

Outputs plain text on stdout, one segment per line. Use --json for structured
output (segments with timestamps).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

DEFAULT_MODEL = "ivrit-ai/whisper-large-v3-turbo-ct2"


def _compat_av_open() -> None:
    """PyAV 19 dropped the metadata_errors argument faster-whisper still passes."""
    import av

    original = av.open

    def open_compat(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        except TypeError:
            kwargs.pop("metadata_errors", None)
            return original(*args, **kwargs)

    av.open = open_compat


def transcribe(
    audio_path: Path,
    *,
    model_name: str = DEFAULT_MODEL,
    language: str | None = "he",
    compute_type: str = "int8",
    json_out: bool = False,
) -> str:
    _compat_av_open()
    from faster_whisper import WhisperModel

    if not audio_path.exists():
        raise FileNotFoundError(f"audio not found: {audio_path}")

    t0 = time.time()
    model = WhisperModel(model_name, device="cpu", compute_type=compute_type)
    load_s = time.time() - t0

    segments_iter, info = model.transcribe(
        str(audio_path),
        language=language,
        vad_filter=True,
        beam_size=5,
        condition_on_previous_text=False,
    )
    segments = list(segments_iter)
    transcribe_s = time.time() - t0 - load_s

    if json_out:
        return json.dumps(
            {
                "language": info.language,
                "language_probability": info.language_probability,
                "duration_s": info.duration,
                "load_s": round(load_s, 2),
                "transcribe_s": round(transcribe_s, 2),
                "segments": [
                    {
                        "start": seg.start,
                        "end": seg.end,
                        "text": seg.text.strip(),
                    }
                    for seg in segments
                ],
                "text": " ".join(seg.text.strip() for seg in segments).strip(),
            },
            ensure_ascii=False,
            indent=2,
        )

    text = " ".join(seg.text.strip() for seg in segments).strip()
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio", type=Path, help="Path to audio file (any ffmpeg-supported format)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"HF model id (default: {DEFAULT_MODEL})")
    parser.add_argument(
        "--language",
        default="he",
        help="ISO 639-1 code; pass empty string for auto-detect (default: he)",
    )
    parser.add_argument(
        "--compute-type",
        default="int8",
        choices=["int8", "int8_float16", "float16", "float32"],
        help="Quantization for ctranslate2 inference (default: int8)",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON instead of plain text")
    args = parser.parse_args(argv)

    language = args.language if args.language else None

    out = transcribe(
        args.audio,
        model_name=args.model,
        language=language,
        compute_type=args.compute_type,
        json_out=args.json,
    )
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
