---
name: text-to-speech
description: Synthesize a Hebrew or English (or any other) audio file from text and optionally send it back as a WhatsApp voice note. Two backends are wired in - free Microsoft Edge neural TTS and paid MiniMax T2A v2 (much better Hebrew). The default backend is auto-selected per language. Use when User asks the bot to "reply with a voice note", "send this as audio", "respond in English", "תקרא לי את זה בקול", or any time spoken output is wanted.
---

# Text-to-speech

Counterpart of the `transcribe-audio` skill. Where Whisper turns audio into text, this skill turns text into audio. Two backends are wired in:

- **`edge`** - Microsoft Edge's free neural TTS via [`edge-tts`](https://pypi.org/project/edge-tts/). No API key, ~75 languages, decent quality. Hebrew is hard-capped at 2 voices (Avri/Hila); English has Microsoft's Copilot-tuned generation (Andrew/Ava/Brian/Emma) which is genuinely good.
- **`minimax`** - [MiniMax T2A v2](https://platform.minimax.io/docs/api-reference/speech-t2a-http) on the `speech-2.8-hd` model. Paid pay-as-you-go (~$0.05-0.15 per 1k chars, so a typical 200-800 char reply costs $0.02-0.08). Noticeably better Hebrew than Edge - per the [Daniel Rosehill March 2026 comparison](https://blog.danielrosehill.com/posts/hebrew-tts-providers-comparison/), MiniMax produced the most natural Hebrew of any provider tested. Requires `MINIMAX_API_KEY` env var (already set in `bot/.env` on the VM, mirrored from `.cursor/private-context.md` locally).

## When to use

- User asks for a voice reply ("ענה לי בהודעה קולית", "send it as a voice note", "speak this", "respond in English with audio").
- Long bot reply that's easier to consume by ear than to read on a phone.
- Demos / proofs that the bot can produce audio.

## When NOT to use

- Network is offline. Both backends hit external APIs.
- The text contains secrets (account numbers, IDs, passwords). Edge ships text to Microsoft, MiniMax ships text to MiniMax in the US OSS region. Same threat model as a search engine.
- Output longer than ~10 minutes of speech. Edge throttles silently; MiniMax has a 10k char hard cap per request.

## How to run

**Always invoke via the env vars the bot exports**, not hardcoded paths: `$UA_TTS_PYTHON` (the TTS venv's python) and `$UA_TTS_SCRIPT` (this script). The bot resolves them per-box (Azure: `/opt/assistant/.venv-tts/...`; other boxes differ), so the same command works everywhere. If `$UA_TTS_PYTHON` is unset you're not running under the bot — fall back to `/opt/assistant/.venv-tts/bin/python` + `/opt/assistant/scripts/text_to_speech.py`.

Dependencies live in a dedicated venv. Tiny - `edge-tts` plus a few HTTP libs, no model files. MiniMax uses Python's stdlib `urllib`, no extra deps.

### Default invocation (auto backend)

```bash
"$UA_TTS_PYTHON" "$UA_TTS_SCRIPT" \
    --text "שלום, זו הודעה קולית" \
    --format ogg \
    --out /home/assistant/tools/whatsapp-mcp/whatsapp-bridge/outgoing/reply.ogg
```

With `--backend auto` (the default), **both** Hebrew and English route to **MiniMax** when `MINIMAX_API_KEY` is set (the standard config on the VM):

- Hebrew -> `Hebrew_female_1_v1` at 1.2x speed
- English -> `English_Trustworth_Man` (male narrator) at 1.25x speed

This female-Hebrew + male-English pairing keeps the bot's two reply modes audibly distinct so the language is obvious from voice alone. No flags needed for the common case. Edge is only used as the fallback when `MINIMAX_API_KEY` isn't set, or when the caller explicitly passes `--allow-edge` (debug / comparison only).

Inputs (mutually exclusive): `--text`, `--in-file path.txt`, or piped stdin.

### Options

- `--lang` - language shortcut. `he` (default) or `en`. Drives both default voice and backend auto-selection.
- `--backend` - `auto` (default), `edge`, or `minimax`. Override auto-routing only when you want to force a specific provider (e.g. comparison tests, or fall back to Edge if MiniMax is down).
- `--voice` - explicit voice id. Overrides `--lang`'s default. See voice picks below.
- `--rate` - speaking rate as signed percentage (e.g. `--rate=+25%`). If omitted, uses a per-(backend, lang) default: `+20%` for MiniMax Hebrew, `+25%` for MiniMax English, `+0%` everywhere else. MiniMax internally maps this to its `speed` parameter (range 0.5-2.0).
- `--volume`, `--pitch` - signed percentages / Hz. MiniMax has narrower ranges than Edge; the script clamps and converts.
- `--format` - `mp3` (default) or `ogg` (Opus-in-Ogg, ready as a WhatsApp voice note). MiniMax returns Ogg/Opus natively for `--format ogg`; Edge generates mp3 then re-encodes via ffmpeg.

### Send as a WhatsApp voice note

Two-step: synthesize, then call the WhatsApp MCP `send_audio_message` with the file path.

1. Generate `.ogg` straight away (skips the bridge's re-encode step). **Important: don't write to `/tmp`.** The whatsapp-bridge systemd unit runs with `PrivateTmp=yes`, so its `/tmp` is a separate namespace and reads will fail with "no such file or directory". Use a path under `/home/assistant/...` instead. Convention here: `/home/assistant/tools/whatsapp-mcp/whatsapp-bridge/outgoing/`.

   ```bash
   # Hebrew (auto -> MiniMax Hebrew_female_1_v1 @ 1.2x)
   "$UA_TTS_PYTHON" "$UA_TTS_SCRIPT" \
       --text "..." --lang he --format ogg \
       --out /home/assistant/tools/whatsapp-mcp/whatsapp-bridge/outgoing/reply.ogg

   # English (auto -> MiniMax English_Trustworth_Man)
   "$UA_TTS_PYTHON" "$UA_TTS_SCRIPT" \
       --text "..." --lang en --format ogg \
       --out /home/assistant/tools/whatsapp-mcp/whatsapp-bridge/outgoing/reply.ogg
   ```

2. Send to the group the message came from using the `whatsapp-send_audio_message` tool with `recipient` = that group's JID (the WhatsApp prompt tells you which group/JID you're in) and `media_path` = the absolute path under `/home/assistant/...`. The configured groups are listed in `WHATSAPP_GROUPS` (env); each box resolves names to JIDs at runtime.

If you need to forward a pre-existing audio file (mp3, m4a, wav) as a voice note instead of synthesizing, convert to Opus/Ogg with ffmpeg first, then send via the bridge:

```bash
ffmpeg -y -loglevel error -i input.mp3 -c:a libopus -b:a 32k -ar 48000 -ac 1 -application voip out.ogg
curl -sS -X POST http://localhost:8080/api/send \
  -H 'Content-Type: application/json' \
  -d '{"recipient":"<jid>","media_path":"/home/assistant/tools/whatsapp-mcp/whatsapp-bridge/outgoing/out.ogg"}'
```

WhatsApp renders Opus/Ogg with the play button (voice note); other formats render as paperclip attachments.

## Picking a language

Match the voice language to the reply language - English voices butcher Hebrew prosody and vice versa. Rules of thumb:

- **Default to `--lang he`.** Most of the user's replies are Hebrew. The skill's bare-minimum invocation should pass `--lang he` (or rely on the default).
- **Switch to `--lang en` when the reply itself is in English.** If User asked the bot to "respond in English" / "send the voice note in English" / "answer me in English", or the reply text is predominantly English (>~70%), use `--lang en`.
- **Mixed Hebrew + English** (Hebrew sentence with one or two English technical terms): stick with Hebrew. The Hebrew backends handle short English embeddings reasonably; English voices butcher Hebrew much worse than the other way around.
- **User explicitly asks for a specific voice or gender:** honor it via `--voice`.

## Voice picks per backend & language

### MiniMax + Hebrew (the default for Hebrew replies)

MiniMax T2A v2 only exposes Hebrew voices on the `speech-2.8-hd` model (the older `speech-2.6-*` requires using a non-Hebrew voice + `language_boost: Hebrew` and sounds worse). Two Hebrew system voices ship:

- **`Hebrew_female_1_v1`** - female. **Skill default**, picked after A/B testing with User. Sounds noticeably more natural than Edge's Avri/Hila. Default rate is `+20%` (= MiniMax `speed=1.2`); the slight bump removes the slightly slow/monotone feel of the 1.0x baseline.
- **`Hebrew_male_1_v1`** - male. Available, but User preferred the female timbre; only switch if explicitly requested.

These voices exist only on `speech-2.8-hd`. Don't try them on older models - the API rejects with `invalid voice_id`.

### MiniMax + English (the default for English replies, when MINIMAX_API_KEY is set)

- **`English_Trustworth_Man`** - male, narrator-style, warm and steady. **Skill default for English.** Picked over Edge's Andrew because User wanted English to also route through MiniMax for tonal consistency with the Hebrew female voice (so it's obvious from voice alone which language was used). `English_Trustworth_Man` exists on `speech-2.8-hd` and is one of the more stable English voices in MiniMax's "Trustworthy" / narrator family.

Other English voices from <https://platform.minimax.io/docs/faq/system-voice-id> can be passed with `--voice` if you want a different timbre. Common picks:

- `English_Aussie_Bloke` - male, Australian accent.
- `English_CalmWoman` - female, calm/measured.
- `English_radiant_girl` - female, bright/energetic.

### Edge + Hebrew (fallback when MiniMax is unavailable)

Only used when `MINIMAX_API_KEY` isn't set or the user passes `--backend edge`. Edge ships only **two** Hebrew voices, both decent but capped in quality:

- **`he-IL-AvriNeural`** - male, slightly formal. Edge's Hebrew default.
- **`he-IL-HilaNeural`** - female, warmer cadence.

Nikud is ignored by both; spell unusual words phonetically if pronunciation matters.

### Edge + English (fallback when MiniMax is unavailable)

Only used when `MINIMAX_API_KEY` isn't set or the user passes `--allow-edge` (otherwise English is auto-routed to MiniMax). Edge has dozens of English voices. The ones worth knowing are all in the **"Conversation, Copilot"** content category - Microsoft's newest assistant-tuned generation, distinctly more natural than the older "News, Novel" voices.

- **`en-US-AndrewNeural`** - male, warm/confident/authentic. Edge's English default.
- **`en-US-BrianNeural`** - male, approachable/casual/sincere. Slightly more relaxed than Andrew.
- **`en-US-AvaNeural`** - female, expressive/caring/pleasant. Best female pick for a friendly assistant.
- **`en-US-EmmaNeural`** - female, cheerful/clear/conversational.

Each of the four above also has a **`*MultilingualNeural`** variant - same timbre, trained across multiple European/Asian languages, marginally better prosody for code-mixed English text. Hebrew is **not** in their language set, so don't try them for Hebrew replies.

British alternatives if User wants the accent: `en-GB-RyanNeural` (male), `en-GB-SoniaNeural` (female).

## Performance & cost

| Backend  | Lang | Latency / 30s audio | Cost / 1k chars | Quality |
|----------|------|---------------------|-----------------|---------|
| edge     | he   | 1-3s                | free            | OK (capped) - fallback only |
| edge     | en   | 1-3s                | free            | excellent - fallback only |
| minimax  | he   | 3-5s                | ~$0.10          | excellent - **default** |
| minimax  | en   | 3-5s                | ~$0.10          | excellent - **default** (User prefers tonal consistency over Edge being free) |

MiniMax billing is per-character against a prepaid balance on the API tier (separate wallet from the Studio subscription). Top up at <https://platform.minimax.io/user-center/payment>.

## Failure modes

- **MiniMax `status_code: 1004 authentication failed`.** API key wrong/expired. Refresh from <https://platform.minimax.io>, update `MINIMAX_API_KEY` in `/srv/secure/bot/bot.env` on VM and `.cursor/private-context.md` locally.
- **MiniMax `status_code: 1008 insufficient balance`.** Top up the API wallet (Studio credits don't apply).
- **MiniMax `status_code: 2013 ... sample rate 32000 not supported in opus`.** Sample rate enum mismatch; the script already handles this (uses 24 kHz for opus). If you see it, the script is out of sync.
- **MiniMax `invalid voice_id`.** You're using a Hebrew voice on a non-`speech-2.8-hd` model. The script always uses `speech-2.8-hd` so this only happens if someone hand-rolls a curl.
- **Edge `NoAudioReceived` / hanging request.** Microsoft endpoint flake. Retry once. If persistent, swap the voice (some neural voices go down independently) or wait a few minutes.
- **Garbled Hebrew with English mixed in (Edge).** Try wrapping the English bit in `<lang xml:lang="en-US">...</lang>` SSML, or romanize phonetically. MiniMax handles code-mixing better.
- **`ffmpeg not found` when using `--format ogg` on Edge.** Install ffmpeg (`sudo apt install ffmpeg`) or use `--format mp3` and let the WhatsApp bridge convert. MiniMax doesn't need ffmpeg (returns Ogg/Opus natively).

## Quick sanity test

```bash
# When run by hand (not under the bot) the UA_* vars may be unset; fall back.
PY="${UA_TTS_PYTHON:-/opt/assistant/.venv-tts/bin/python}"
SCRIPT="${UA_TTS_SCRIPT:-/opt/assistant/scripts/text_to_speech.py}"
# MINIMAX_API_KEY lives in /etc/uri-assistant.env (the systemd EnvironmentFile).
export MINIMAX_API_KEY=$(sudo grep '^MINIMAX_API_KEY=' /etc/uri-assistant.env | cut -d= -f2-)
# Should write a non-zero-byte .ogg via MiniMax (Hebrew, default)
"$PY" "$SCRIPT" --text "בדיקה אחת שתיים שלוש" --format ogg --out /tmp/tts_sanity_he.ogg
# Should write a non-zero-byte .ogg via MiniMax (English, default)
"$PY" "$SCRIPT" --text "Testing one two three" --lang en --format ogg --out /tmp/tts_sanity_en.ogg
ls -la /tmp/tts_sanity_*.ogg
```

Both files should exist with ~30-200 KB each. If the MiniMax one is missing, check the API key + balance.
