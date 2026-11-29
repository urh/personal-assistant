# `finance/` - Israeli credit card scraper for User (MCP)

Pulls transactions from **MAX**, **Isracard**, and **Amex Israel** using
[`israeli-bank-scrapers`](https://github.com/eshaham/israeli-bank-scrapers),
running headless Chromium **inside a kernel-enforced network sandbox** so the
scraper process can't reach anything other than the three bank domains -
even if a future version of the npm package, or one of its transitive deps,
ever turned hostile.

Exposed to the agent as an **MCP server** (`uri-finance`) with four tools:
`scrape`, `list_outputs`, `get_output`, `summarize_recent`. The MCP is
**socket-activated**: the bot connects to `/run/finance-mcp.sock` (via
`socat`) and systemd spawns a fresh per-connection instance of
`finance-mcp@.service` running as the `finance-scraper` user under the
full hardening (network sandbox, FS isolation, etc.). One Chromium per
session; the instance exits when the bot closes the socket.

## Threat model and design

The fundamental risk: this code logs into the user's credit-card accounts using
real credentials. Anything in the supply chain (the npm package, its 100+
transitive deps, the bundled Chromium binary) could in theory exfiltrate
those credentials or the transaction data to an attacker.

Defenses, layered:

1. **Audited the package source.** The three relevant scrapers
 (`max.ts`, `isracard.ts`, `amex.ts`, `base-isracard-amex.ts`)
 only contact `*.max.co.il`, `*.isracard.co.il`, and
 `*.americanexpress.co.il`. No analytics, no telemetry, no `eval`,
 no remote code loading. Provenance is enabled on the npm publish
 (`publishConfig.provenance: true`), so the registry artifact is
 cryptographically attested as built from the public GitHub repo
 by GitHub Actions.
2. **Lockfile pinning.** `package-lock.json` is committed; `setup.sh`
 uses `npm ci` (not `npm install`) so transitive versions can never
 silently drift.
3. **Dedicated unprivileged user.** The MCP runs as `finance-scraper`,
 a system user with no shell, no sudo, and no other role on the VM.
 Even compromise of the more-privileged `uri` bot user (which has
 access to Slack, GitHub, Notion, etc.) doesn't grant access to
 financial creds — the bot can only **connect to a UNIX socket
 owned by `finance-scraper`** (mode `0660`, group `uri`); it cannot
 read `/etc/uri-finance.env` directly because that file is mode
 `640 root:finance-scraper` and `uri` is not in that group. The
 socket activation pattern is what makes this possible without sudo
 (sudo would conflict with `NoNewPrivileges=true` on
 `uri-assistant.service`).
4. **Egress allowlist via Squid.** A locked-down Squid forward proxy
 listens on `127.0.0.1:13128`. It allows CONNECT/GET/POST only to
 the three bank domains. Everything else gets `403 TCP_DENIED`,
 which is logged to `/var/log/squid/access.log`.
5. **Kernel-level egress block.** Each `finance-mcp@.service` instance
 sets `IPAddressDeny=any` + `IPAddressAllow=127.0.0.0/8`. Even if
 Chromium tried to bypass its `--proxy-server` flag and open a raw
 socket, the cgroup eBPF filter drops the packet.
6. **Aggressive systemd hardening.** `ProtectSystem=strict`,
 `ProtectHome=true`, `ProtectKernelModules=true`, `RestrictAddressFamilies`
 to four families, `MemoryMax=2G`, `TasksMax=200`, etc. — see
 `systemd/finance-mcp@.service`. `SystemCallFilter` is intentionally
 absent: Chromium uses a moving syscall set per release and a tight
 filter just causes silent SIGSYS crashes; the network sandbox is the
 primary defense.
7. **Secrets at rest are LUKS-vTPM sealed.** Credentials live at
 `/srv/secure/finance/uri-finance.env` (mode `640`, owned
 `root:finance-scraper`), with `/etc/uri-finance.env` symlinked to
 it for systemd compatibility. `/srv/secure/` is a LUKS2 volume
 unlocked at boot by a key sealed to the VM's vTPM PCR 7. An Azure
 admin who pulls a disk snapshot or boots into recovery sees only
 ciphertext. (Live `run-command` from a tenant admin is **not**
 mitigated — that's logged in Azure activity log instead. See
 `docs/secure-storage.md`.)
8. **Outputs are also LUKS-sealed.** Scrape JSONs land in
 `/srv/secure/output/` (owned `finance-scraper:finance-scraper`,
 `0750`). Same encryption-at-rest properties as the credentials.

## Layout

```
finance/
├── package.json # pinned: israeli-bank-scrapers@6.7.4, puppeteer-extra-stealth, ...
├── package-lock.json # pinned transitive tree (audit: 0 vulns)
├── lib.mjs # core scraping/output library (no I/O of argv/env)
├── scrape.mjs # CLI entry (manual debugging only)
├── mcp-server.mjs # MCP server (stdio) — exposes 4 tools
├── finance-mcp-launcher.sh # bash wrapper for *manual debugging only* —
│                            # the bot does NOT use this path anymore
├── sudoers/finance-mcp # sudoers fragment for the manual launcher
├── squid.conf # forward-proxy config (installed to /etc/squid/squid.conf)
├── secrets.env.example # template for /srv/secure/finance/uri-finance.env
├── setup.sh # one-shot privileged bootstrap (run with sudo)
└── README.md # this file

systemd/
├── finance-mcp.socket # UNIX-socket listener at /run/finance-mcp.sock
└── finance-mcp@.service # per-connection MCP instance (hardened, runs
                          # as finance-scraper)
```

## How the agent invokes the MCP

The bot's `mcp.json` registers the `uri-finance` MCP like this:

```json
"finance": {
  "command": "/usr/bin/socat",
  "args": ["-", "UNIX-CONNECT:/run/finance-mcp.sock"]
}
```

When cursor-agent (running inside the bot service as user `uri`) needs
the MCP, it spawns `socat - UNIX-CONNECT:/run/finance-mcp.sock`. socat
relays its stdin/stdout to/from the UNIX socket. systemd accepts the
connection (`Accept=true` on `finance-mcp.socket`) and spawns a fresh
instance of the templated service `finance-mcp@N.service` with stdin
and stdout wired to that accepted socket. The MCP server (running as
`finance-scraper`, fully sandboxed) sees a normal stdio JSON-RPC
transport; the bot sees the same; the socket bridges them.

When the bot disconnects, the per-instance unit exits and is collected.
Nothing keeps running between sessions; one Chromium per scrape.

### Why socket activation, not sudo?

The bot service (`uri-assistant.service`) sets `NoNewPrivileges=true`,
which blocks **any** setuid execution including `sudo` — so the previous
"sudo finance-mcp-launcher.sh" path (which is what `mcp.json` used to
point at) silently failed inside the bot, even though it worked from
the user's interactive shell. Socket activation sidesteps the privilege-
escalation problem entirely: the daemon is already running as the right
user; the bot just needs read+write on a UNIX socket, which is plain
group/perms (`SocketGroup=uri SocketMode=0660`). No setuid involved.

The sudo+launcher path is still installed (sudoers fragment + executable
bit on `finance-mcp-launcher.sh`) for **manual debugging from the user's
interactive shell only** — never from the bot.

## First-time setup

1. Pull this repo's latest to the VM (`cd /opt/assistant && git pull`).
2. Make sure `/srv/secure/` is mounted and decrypted (run
 `scripts/bootstrap_secure_disk.sh` once if it isn't — see
 `docs/secure-storage.md`).
3. Run the privileged bootstrap (idempotent):
 ```
 sudo /opt/assistant/finance/setup.sh
 ```
 Installs Node 22, Squid (with the locked allowlist), `socat`, creates
 the `finance-scraper` user, runs `npm ci` + `npm audit`, installs the
 `finance-mcp.socket` + `finance-mcp@.service` units to
 `/etc/systemd/system/` and enables the socket, installs the
 `sudoers/finance-mcp` fragment (manual-debugging path only) and
 ensures the launcher is executable. Pre-creates an empty
 `/srv/secure/finance/uri-finance.env`.
4. Fill in the secrets:
 ```
 sudoedit /etc/uri-finance.env
 ```
 (`/etc/uri-finance.env` is a symlink into `/srv/secure/finance/`.
 `sudoedit` follows the symlink and writes via a temp file as root
 so the file's `root:finance-scraper 640` perms are preserved.)
 Template: `finance/secrets.env.example`. Eight values total
 (MAX: 2, Isracard: 3, Amex: 3). Save and exit.
5. Smoke-test the MCP via the socket (no sudo, runs as `uri`):
 ```
 printf '%s\n' \
   '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' \
   '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
   '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
 | socat -t 5 - UNIX-CONNECT:/run/finance-mcp.sock
 ```
 Expected: an initialize response, then a `tools/list` response listing
 four tools (scrape, list_outputs, get_output, summarize_recent).
6. Register the MCP in the bot's `mcp.json` (already done if you used
 `setup.sh` against an existing deployment):
 ```json
 "finance": {
   "command": "/usr/bin/socat",
   "args": ["-", "UNIX-CONNECT:/run/finance-mcp.sock"]
 }
 ```
 Restart the bot service: `sudo systemctl restart uri-assistant`.
7. Run a real scrape via the agent or via the local test endpoint:
 ```
 # via local_api (only reachable from VM loopback):
 TOKEN=$(sudo grep '^BOT_LOCAL_API_TOKEN=' /etc/uri-assistant.env | cut -d= -f2)
 curl -sS -X POST http://127.0.0.1:8765/test-message \
   -H "Authorization: Bearer ${TOKEN}" \
   -H 'Content-Type: application/json' \
   -d '{"message": "Run finance.summarize_recent days=30 and tell me the total."}'
 ```
 Output goes to `/srv/secure/output/`.

## Verifying the sandbox actually works

After setup, before pasting in creds, prove the egress allowlist works:

```bash
# This MUST return 403 (allowlist denies example.com).
sudo -u finance-scraper curl -sS --max-time 5 \
  -x http://127.0.0.1:13128 https://example.com -o /dev/null -w '%{http_code}\n'
# Expected output: 403

# This MUST tunnel through (Squid logs TCP_TUNNEL/200; the upstream
# server may return any code, that's fine - we're testing the proxy).
sudo -u finance-scraper curl -sS --max-time 10 \
  -x http://127.0.0.1:13128 https://www.max.co.il -o /dev/null -w '%{http_code}\n'
# Expected: TCP_TUNNEL/200 in /var/log/squid/access.log
```

Watch the audit trail:

```bash
sudo tail -f /var/log/squid/access.log
```

Every allowed and denied request shows up here. Anything labeled
`TCP_DENIED/403` going to a non-bank host is a red flag worth
investigating immediately.

## Running on a schedule

Not enabled by default — the first few runs should be agent-driven to
confirm the scrapers don't trip 2FA or break on a site change. Once
stable, schedule a `cron:` task in the bot's self-MCP scheduler that
calls the `uri-finance` `scrape` tool, e.g.:

```
schedule_task(
  when="cron:0 3 * * *",
  prompt="Run the finance MCP `scrape` tool, then summarize the diff vs. yesterday's output.",
  description="Daily Israeli credit-card scrape"
)
```

That gives the agent room to react to errors (CHANGE_PASSWORD, 2FA,
allowlist gaps) instead of silently failing in a systemd timer.

## Adding a new domain to the allowlist

Don't do it lightly — the whole point is the strict allowlist. If a
scraper genuinely needs a new domain (e.g. a CDN that serves required
JS), add it to `finance/squid.conf` under a new `acl` line, document
*why* in a comment, run `setup.sh` again to redeploy, and audit the
diff to make sure it wasn't because the package started phoning home
to an attacker domain.

## Updating `israeli-bank-scrapers`

Same process as any pinned dep, with extra caution:

1. Bump `israeli-bank-scrapers` in `package.json`.
2. Locally (on a dev box, not the VM) run `npm install` and inspect
 the `package-lock.json` diff for new or unexpected packages.
3. Re-read the changed scraper sources on GitHub for any new URLs
 (only the three bank-domain bases should appear).
4. Commit `package.json` + `package-lock.json`.
5. On the VM, `git pull && sudo finance/setup.sh` re-installs against
 the new lockfile.

## Output schema

`/srv/secure/output/scrape-<UTC>.json`:

```json
{
  "scrapedAt": "2026-05-02T03:00:00.000Z",
  "monthsBack": 2,
  "proxy": "http://127.0.0.1:13128",
  "results": [
    {
      "label": "max",
      "success": true,
      "durationMs": 12345,
      "txnTotal": 47,
      "accounts": [
        {
          "accountNumber": "1234",
          "balance": -3120.50,
          "txnCount": 47,
          "txns": [
            {
              "type": "normal",
              "identifier": "...",
              "date": "2026-04-30T00:00:00.000Z",
              "processedDate": "2026-05-15T00:00:00.000Z",
              "originalAmount": -45.50,
              "originalCurrency": "ILS",
              "chargedAmount": -45.50,
              "description": "SHUFERSAL DEAL",
              "memo": "",
              "category": "סופרמרקט",
              "status": "completed"
            }
          ]
        }
      ]
    }
  ]
}
```

The four MCP tools wrap this:

- `scrape({provider?})` — runs all three providers (or one, if specified),
  writes the JSON to `/srv/secure/output/`, returns a summary.
- `list_outputs({limit})` — lists the most recent N outputs.
- `get_output({filename})` — returns the full JSON of a named output (or
  `latest`).
- `summarize_recent({days})` — aggregates the last N days into per-account
  totals (success rate, txn count, balance trajectory).
