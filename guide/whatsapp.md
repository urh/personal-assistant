# WhatsApp

The bridge is [lharries/whatsapp-mcp](https://github.com/lharries/whatsapp-mcp). This repo does not vendor it.

```bash
cd /opt/whatsapp-mcp/whatsapp-bridge
go build -o whatsapp-client .
./whatsapp-client
```

The first run prints a QR code. On the phone: Settings, Linked devices, Link a device, scan. If WhatsApp says it cannot link right now, that is their rate limit. Wait and scan again. It is not a bug in the bridge.

Upstream `whatsmeow` is sometimes rejected as an outdated client. If the socket dies with a 405, update the module and rebuild:

```bash
go get -u go.mau.fi/whatsmeow@latest && go mod tidy && go build -o whatsapp-client .
```

Run it under systemd as the same user that owns `/opt`, restart always, bound to `127.0.0.1:8080`.

## What the bot listens to

Create one WhatsApp group, for example "עוזר אישי". Put only the people who should be able to change the household plan.

The listener:

- Polls the bridge database or HTTP API.
- Wakes on a trigger word you choose (a name is fine; it is config, not code).
- Also wakes on a voice note or a file with no caption.
- Replies in that group. It does not wander into other chats.
- Keeps a markdown memory file per group so a new model session still knows the household.

Voice in is a Whisper transcription. Voice out is optional (MiniMax or another TTS). Text is enough to finish setup.

## Session file

`whatsapp-mcp` stores the linked-device session in sqlite under the bridge directory. That file is a login. Permissions `700` on the directory, and never commit it.
