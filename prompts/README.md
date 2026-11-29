# Personal WhatsApp AI Assistant — Shareable Setup Prompts

Everything in this folder is **PII-free** and designed to be shared with colleagues or friends who want to build their own private, always-on WhatsApp AI assistant (especially tailored for Israel).

## How to use

1. **Full interactive setup (recommended for most people, including non-technical users):**
   Open **Claude Code**, **Cursor**, or **Antigravity** in a new empty folder, and paste the entire prompt from:
   - [`01-interactive-setup-prompt.md`](./01-interactive-setup-prompt.md)

   The AI will interview you step-by-step: ask which features from the menu you want, help you pick the easiest AI provider & API key (Claude vs Gemini vs Cursor), guide you through WhatsApp QR pairing, and wire up **only** the features you chose.

2. **Already have a bot and want to add specific features?**
   Grab individual copy-paste prompts from:
   - [`02-feature-modules.md`](./02-feature-modules.md)

## Should you share the bot code too?

**Yes — sharing a clean (PII-free) copy of the core `bot/` engine saves hours**, because it already includes:
- WhatsApp polling bridge + voice transcription + reply chunking (`bot/whatsapp_listener.py`)
- Lazy-loading MCP gateway so 15+ integrations don't bloat prompt tokens (`bot/mcp_gateway.py`)
- Per-channel long-term memory with automatic archiving (`bot/channel_memory.py`)
- Multi-provider agent runner supporting Claude Code, Gemini/Antigravity SDK, and Cursor (`bot/agent_runner.py`)
- Per-action token/USD cost footer + daily budget watchdog (`bot/cost_tracker.py`, `scripts/daily_cost_whatsapp.py`)
- Self-scheduling cron/one-shot tasks (`bot/scheduler.py`, `bot/self_mcp.py`)
- 2-stage Vision kindergarten photo matcher with lookalike auto-learning (`bot/aviv_gan.py` — genericize the child name & group JIDs via env vars)

> **Before sharing the repo:** make sure you never include `.env`, `/srv/secure`, `bot/data/`, `.cursor/private-context.md`, `.cursor/rules/personal-assistant-context.mdc`, `.cursor/rules/team.mdc`, or `prisha/personal-state.json`.
