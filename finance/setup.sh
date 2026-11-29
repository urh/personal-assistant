#!/usr/bin/env bash
# Privileged bootstrap for the finance scraper sandbox.
#
# Idempotent. Run on the VM:
#   sudo /opt/assistant/finance/setup.sh
#
# Architecture (May 2026 onward): the MCP server runs as a UNIX-socket
# activated systemd service (`finance-mcp.socket` + `finance-mcp@.service`),
# not via a sudo-launcher. The bot connects with `socat` to
# /run/finance-mcp.sock; each connection spawns a per-instance hardened
# MCP server running as the `finance-scraper` user. This avoids needing
# the bot to sudo, which is incompatible with the bot service's
# NoNewPrivileges=true. The sudo+launcher path is kept for manual
# debugging only — see finance-mcp-launcher.sh.
#
# Does:
#   1. Installs Node.js 22 (apt, NodeSource).
#   2. Installs Squid + writes our locked-down config.
#   3. Installs socat (used by the bot to connect to the MCP socket).
#   4. Creates the `finance-scraper` system user with /var/lib/finance-scraper.
#   5. Installs the systemd socket + per-instance service templates and
#      enables the socket. Also installs the sudoers fragment that lets
#      the uri user invoke finance-mcp-launcher.sh interactively (for
#      debugging only — the bot does NOT use this path).
#   6. Marks finance-mcp-launcher.sh executable.
#   7. Pre-creates /etc/uri-finance.env with mode 640 root:finance-scraper
#      (empty -- User fills in via `sudoedit` afterwards). If the encrypted
#      data disk is mounted at /srv/secure, the canonical file lives there
#      and /etc/uri-finance.env is a symlink (set up by
#      scripts/migrate_secrets_to_secure_disk.sh).
#   8. Runs `npm ci` for finance/ as root, with PUPPETEER_CACHE_DIR pointing
#      at the finance-scraper home so the Chromium binary is readable by
#      that user.
#   9. Runs `npm audit` and prints the result for sanity.
#
# Does NOT:
#   - Read or write secrets (User does that via `sudoedit` afterwards).
#   - Set up the encrypted /srv/secure volume -- that's
#     scripts/bootstrap_secure_disk.sh.
#   - Modify bot/.cursor/mcp.json (the user's responsibility — register the
#     'finance' MCP entry once, see "Next steps" at the bottom of this
#     script's output).

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "ERROR: must run as root (use sudo)" >&2
  exit 1
fi

REPO_ROOT="/opt/assistant"
FINANCE_DIR="${REPO_ROOT}/finance"
SYSTEMD_DIR="${REPO_ROOT}/systemd"
SCRAPER_HOME="/var/lib/finance-scraper"
SECRETS_FILE="/etc/uri-finance.env"
SQUID_PORT="13128"
SUDOERS_FILE="/etc/sudoers.d/finance-mcp"
LAUNCHER="${FINANCE_DIR}/finance-mcp-launcher.sh"
SOCKET_UNIT="finance-mcp.socket"
SERVICE_TEMPLATE="finance-mcp@.service"

if [[ ! -d "${FINANCE_DIR}" ]]; then
  echo "ERROR: ${FINANCE_DIR} not found - is the repo at ${REPO_ROOT}?" >&2
  exit 1
fi

echo "==> 1/9 Node.js 22"
if ! node --version 2>/dev/null | grep -q '^v22\.'; then
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y nodejs
else
  echo "    already on $(node --version), skipping"
fi
node --version
npm --version

echo "==> 2/9 Squid"
if ! command -v squid >/dev/null 2>&1; then
  apt-get install -y squid
fi
# Replace the stock config wholesale - we want a tiny, single-purpose
# proxy. Keep a backup of the original on the first install.
if [[ -f /etc/squid/squid.conf && ! -f /etc/squid/squid.conf.preinstall ]]; then
  cp -a /etc/squid/squid.conf /etc/squid/squid.conf.preinstall
fi
install -m 0644 -o root -g root "${FINANCE_DIR}/squid.conf" /etc/squid/squid.conf
mkdir -p /var/log/squid
chown -R proxy:proxy /var/log/squid 2>/dev/null || true
systemctl enable squid >/dev/null
systemctl restart squid
sleep 1
if ! ss -ltn | awk '{print $4}' | grep -q ":${SQUID_PORT}\$"; then
  echo "ERROR: squid is not listening on 127.0.0.1:${SQUID_PORT}" >&2
  systemctl status squid --no-pager | head -30 >&2
  exit 1
fi
echo "    squid OK on 127.0.0.1:${SQUID_PORT}"

echo "==> 3/9 socat (UNIX-socket bridge for the bot)"
if ! command -v socat >/dev/null 2>&1; then
  apt-get install -y socat
fi
socat -V 2>/dev/null | head -1 || true

echo "==> 4/9 finance-scraper user"
if ! id finance-scraper >/dev/null 2>&1; then
  useradd --system --home-dir "${SCRAPER_HOME}" --create-home \
          --shell /usr/sbin/nologin finance-scraper
fi
install -d -m 0750 -o finance-scraper -g finance-scraper "${SCRAPER_HOME}"
install -d -m 0750 -o finance-scraper -g finance-scraper "${SCRAPER_HOME}/output"
install -d -m 0755 -o finance-scraper -g finance-scraper "${SCRAPER_HOME}/.cache"
install -d -m 0755 -o finance-scraper -g finance-scraper "${SCRAPER_HOME}/.cache/puppeteer"

echo "==> 5/9 systemd socket + service template (primary bot path)"
install -m 0644 -o root -g root "${SYSTEMD_DIR}/${SOCKET_UNIT}" "/etc/systemd/system/${SOCKET_UNIT}"
install -m 0644 -o root -g root "${SYSTEMD_DIR}/${SERVICE_TEMPLATE}" "/etc/systemd/system/${SERVICE_TEMPLATE}"
systemctl daemon-reload
systemctl enable "${SOCKET_UNIT}" >/dev/null
# Restart instead of just `start` so config changes take effect on re-run.
systemctl restart "${SOCKET_UNIT}"
sleep 1
if ! systemctl is-active --quiet "${SOCKET_UNIT}"; then
  echo "ERROR: ${SOCKET_UNIT} failed to start" >&2
  systemctl status "${SOCKET_UNIT}" --no-pager | head -20 >&2
  exit 1
fi
SOCK_PATH="$(systemctl show -p Listen "${SOCKET_UNIT}" | sed -n 's/^Listen=Stream //p')"
SOCK_PATH="${SOCK_PATH:-/run/finance-mcp.sock}"
ls -la "${SOCK_PATH}" 2>&1 | sed 's/^/    /'
echo "    socket OK (bot connects via socat to ${SOCK_PATH})"

echo "==> 6/9 sudoers + launcher (manual debugging path only)"
# Keeping this around so User can drive the MCP from his interactive shell
# (e.g. `sudo /opt/assistant/finance/finance-mcp-launcher.sh`) without
# going through the bot. The bot itself uses the socket activation path
# above; NoNewPrivileges=true on uri-assistant.service blocks setuid sudo.
install -m 0440 -o root -g root "${FINANCE_DIR}/sudoers/finance-mcp" "${SUDOERS_FILE}"
visudo -cf "${SUDOERS_FILE}" >/dev/null
chmod 0755 "${LAUNCHER}"
chown root:root "${LAUNCHER}"
echo "    ${SUDOERS_FILE} validated; ${LAUNCHER} executable"

echo "==> 7/9 secrets file (empty placeholder)"
# If the encrypted /srv/secure volume is mounted and the canonical file
# already lives there as a symlink target, just re-assert perms. Otherwise
# create an empty placeholder at /etc/uri-finance.env (which can be
# migrated onto /srv/secure later by scripts/migrate_secrets_to_secure_disk.sh).
if [[ -L "${SECRETS_FILE}" ]]; then
  TARGET="$(readlink -f "${SECRETS_FILE}")"
  echo "    ${SECRETS_FILE} -> ${TARGET} (symlink)"
  if [[ -e "${TARGET}" ]]; then
    chown root:finance-scraper "${TARGET}"
    chmod 0640 "${TARGET}"
    echo "    target perms re-asserted: $(stat -c '%U:%G %a' "${TARGET}")"
  else
    echo "    WARN: symlink target missing; not creating it (likely /srv/secure not mounted)"
  fi
elif [[ -f "${SECRETS_FILE}" ]]; then
  chown root:finance-scraper "${SECRETS_FILE}"
  chmod 0640 "${SECRETS_FILE}"
  echo "    ${SECRETS_FILE} already exists, perms re-asserted"
else
  install -m 0640 -o root -g finance-scraper /dev/null "${SECRETS_FILE}"
  cat > "${SECRETS_FILE}" <<EOF
# Fill in via: sudoedit ${SECRETS_FILE}
# Template: ${FINANCE_DIR}/secrets.env.example
EOF
  chmod 0640 "${SECRETS_FILE}"
  chown root:finance-scraper "${SECRETS_FILE}"
  echo "    created empty ${SECRETS_FILE} (root:finance-scraper, 640)"
fi

echo "==> 8/9 npm install (with shared Chromium cache)"
export PUPPETEER_CACHE_DIR="${SCRAPER_HOME}/.cache/puppeteer"
cd "${FINANCE_DIR}"
# Use `npm ci` so package-lock.json is honored exactly; refuses to install
# if lockfile and package.json don't match, which is what we want for the
# supply-chain story. If you've changed package.json, run `npm install`
# manually first to refresh the lockfile, then commit it, then re-run setup.
if [[ -f package-lock.json ]]; then
  npm ci --no-fund
else
  echo "    no lockfile yet, doing initial npm install"
  npm install --no-fund
fi
chown -R root:root "${FINANCE_DIR}/node_modules"
chown -R finance-scraper:finance-scraper "${SCRAPER_HOME}/.cache"

echo "==> 9/9 npm audit"
if ! npm audit --omit=dev; then
  echo "WARN: npm audit reported vulnerabilities. Review above." >&2
fi

cat <<MSG

DONE. Next steps for User:

  1. Edit secrets:
       sudoedit ${SECRETS_FILE}
     (Use ${FINANCE_DIR}/secrets.env.example as the template.)

  2. Make sure the bot's mcp.json registers the 'finance' MCP server, e.g.
     /opt/assistant/.cursor/mcp.json (which is itself a symlink into
     /srv/secure/bot/) should contain:

       "finance": {
         "command": "/usr/bin/socat",
         "args": ["-", "UNIX-CONNECT:${SOCK_PATH}"]
       }

  3. Smoke-test the MCP via the socket as the uri user (no sudo needed):
       printf '%s\\n' \\
         '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' \\
         '{"jsonrpc":"2.0","method":"notifications/initialized"}' \\
         '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \\
       | socat -t 5 - UNIX-CONNECT:${SOCK_PATH}
     Expect the second response to list four tools (scrape, list_outputs,
     get_output, summarize_recent).

  4. Trigger a real scrape via the bot ("שמעון, כמה הוצאתי החודש?"), or via
     the manual debug launcher:
       sudo ${LAUNCHER}
     ...then send tools/call JSON on stdin.

  5. Squid access log is the audit trail:
       sudo tail -f /var/log/squid/access.log

MSG
