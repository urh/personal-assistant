#!/usr/bin/env node
// Manual CLI entry for the Israeli credit-card scraper.
//
// Production / agent-driven scrapes go through finance-mcp (see
// finance/mcp-server.mjs); this file is for direct shell invocation
// when debugging. Same hardening applies because the launcher used by
// MCP and the systemd-run invocation used here both share the same
// network sandbox via the Squid proxy + IPAddressDeny config.
//
// Usage (as the finance-scraper user, with /etc/uri-finance.env in env):
//   node scrape.mjs                # all three providers
//   node scrape.mjs max            # one provider
//   node scrape.mjs isracard
//   node scrape.mjs amex
//
// Exits 0 on full success, 1 if any provider failed (output JSON still
// emitted), 2 on argument or wiring errors.

import { runScrape } from './lib.mjs';

async function main() {
  const wantArg = (process.argv[2] || '').toLowerCase();
  const opts = { persist: true };
  if (wantArg) opts.provider = wantArg;
  const out = await runScrape(opts);
  process.stdout.write(JSON.stringify(out, null, 2) + '\n');
  const anyFail = out.results.some((r) => !r.success);
  process.exit(anyFail ? 1 : 0);
}

main().catch((e) => {
  console.error(`fatal: ${e?.stack || e}`);
  process.exit(2);
});
