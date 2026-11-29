---
name: transcribe-audio
description: Transcribe a Hebrew (or mixed Hebrew/English) audio file using ivrit-ai's Whisper. Use when User sends a WhatsApp voice message and asks to transcribe it, or when any other audio file (.ogg, .mp3, .m4a, .wav) needs to be turned into text.
---

# Transcribe audio (ivrit-ai Whisper)

Local Hebrew speech-to-text running on the `uris-dev-machine` itself — no external API calls, no upload of audio elsewhere. Backed by [`ivrit-ai/whisper-large-v3-turbo-ct2`](https://huggingface.co/ivrit-ai/whisper-large-v3-turbo-ct2), a Hebrew-fine-tuned variant of `whisper-large-v3-turbo` running on CPU via faster-whisper / ctranslate2 with `int8` quantization.

## When to use

- User sends a voice note in WhatsApp and asks to transcribe / "what did this say".
- Any local audio file needs to be turned into text (call recording, dictation, etc.).
- The audio is in Hebrew, English, or a mix — the model handles both, with Hebrew being its strength.

## When NOT to use

- The user wants a translation, not a transcription. (Whisper has a separate translate task; this skill is configured for transcription only.)
- The audio is longer than ~10 minutes. Inference time on this CPU-only VM is ~2-3× realtime; consider splitting or warning the user about wall time.
- The user explicitly asks for a different model.

## How to run

**Invoke via the env vars the bot exports**: `$UA_TRANSCRIBE_PYTHON` (the whisper venv's python) and `$UA_TRANSCRIBE_SCRIPT` (this script), resolved per-box by the bot. If unset (running by hand), fall back to `/opt/assistant/.venv-whisper/bin/python` + `/opt/assistant/scripts/transcribe_audio.py`.

The dependencies live in a dedicated venv (separate from the bot venv to keep things isolated). The model is cached under `~/.cache/huggingface/hub` after first run. (For WhatsApp voice notes the bot transcribes automatically before the agent ever sees the message — this skill is for transcribing arbitrary files on request.)

### 1. Get the audio file path

For a WhatsApp voice note, first download with the WhatsApp MCP `download_media` tool, then use the `file_path` it returns. Files typically land in:

```
/home/assistant/tools/whatsapp-mcp/whatsapp-bridge/store/<chat_jid>/audio_<timestamp>.ogg
```

### 2. Run the transcribe script

```bash
"$UA_TRANSCRIBE_PYTHON" "$UA_TRANSCRIBE_SCRIPT" /path/to/audio.ogg
```

Plain text output: each VAD-filtered segment concatenated with spaces. For diarization-friendly output with timestamps, add `--json`.

### 3. Reply to the user

Quote the transcription back. If the audio is Hebrew, keep the reply in Hebrew. Don't paraphrase unless the user asked for a summary — give them the actual words first.

## Options

- `--language he` (default). Pass an empty string `--language ''` for autodetect, or another ISO 639-1 code (e.g. `en`).
- `--model <hf_id>` to swap models. Defaults to `ivrit-ai/whisper-large-v3-turbo-ct2`. Other ivrit-ai CT2 models (e.g. `ivrit-ai/whisper-large-v3-ct2`) are drop-in compatible if better accuracy at the cost of latency is needed.
- `--compute-type` defaults to `int8` (~1.5GB RAM). Use `int8_float16` if a GPU appears later. `float32` is too heavy for this 4GB VM.

## Performance notes

- Cold start (model load from disk cache): ~10-15 s.
- Inference: ~2-3× realtime on 2-vCPU. A 30 s clip transcribes in ~60-90 s.
- First-ever run downloads the model (~1.5 GB). Subsequent runs are offline.
- Memory: peak ~1.6 GB. The VM has ~3.8 GB total, so don't run alongside other heavy Python processes.

## Failure modes

- **`huggingface_hub.errors.LocalEntryNotFoundError` / network error on first run.** Likely transient HF Hub issue. Retry. If persistent, check VPN / DNS.
- **OOM (process killed).** Drop to `--compute-type int8` (already default) and/or switch to a smaller model like `ivrit-ai/whisper-tiny-ct2` if it exists, or vanilla `Systran/faster-whisper-small`.
- **Empty / hallucinated output on silence.** VAD filtering is on by default; if the file is mostly silence, the model may still emit one hallucination. Listen to the file before reporting "no speech".

## Quick sanity test

```bash
PY="${UA_TRANSCRIBE_PYTHON:-/opt/assistant/.venv-whisper/bin/python}"
SCRIPT="${UA_TRANSCRIBE_SCRIPT:-/opt/assistant/scripts/transcribe_audio.py}"
"$PY" "$SCRIPT" --json \
    /home/assistant/tools/whatsapp-mcp/whatsapp-bridge/store/<some_chat>/<some_audio>.ogg
```

If you get JSON with non-empty `text`, the skill is healthy.
