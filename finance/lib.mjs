// Pure library for the Israeli credit-card scraper. Does not parse argv,
// does not read env directly except via requireEnv() helpers, does not
// write files. Both scrape.mjs (CLI debug) and mcp-server.mjs (the MCP
// server the bot talks to) import from here.
//
// Threat model lives in finance/README.md.

import { CompanyTypes, createScraper } from 'israeli-bank-scrapers';
import puppeteerExtra from 'puppeteer-extra';
import StealthPlugin from 'puppeteer-extra-plugin-stealth';
import { spawn } from 'node:child_process';
import fs from 'node:fs/promises';
import path from 'node:path';

// Cloudflare's bot management on Amex/Isracard checks a constellation of
// JS-level signals that headless Puppeteer fails by default: navigator.webdriver,
// missing plugins/languages, WebGL vendor strings, the chrome runtime, etc.
// puppeteer-extra-plugin-stealth applies all the standard evasions via
// evaluateOnNewDocument scripts. Activate once at module load.
puppeteerExtra.use(StealthPlugin());

export const DEFAULT_OUTPUT_DIR =
  process.env.FINANCE_OUTPUT_DIR || '/var/lib/finance-scraper/output';

function requireEnv(...keys) {
  const out = {};
  const missing = [];
  for (const k of keys) {
    const v = process.env[k];
    if (!v) missing.push(k);
    else out[k] = v;
  }
  if (missing.length) {
    throw new Error(`missing required env var(s): ${missing.join(', ')}`);
  }
  return out;
}

export const PROVIDERS = [
  {
    label: 'max',
    companyId: CompanyTypes.max,
    creds() {
      const e = requireEnv('MAX_USERNAME', 'MAX_PASSWORD');
      return { username: e.MAX_USERNAME, password: e.MAX_PASSWORD };
    },
  },
  {
    label: 'isracard',
    companyId: CompanyTypes.isracard,
    creds() {
      const e = requireEnv('ISRACARD_ID', 'ISRACARD_CARD6', 'ISRACARD_PASSWORD');
      return {
        id: e.ISRACARD_ID,
        card6Digits: e.ISRACARD_CARD6,
        password: e.ISRACARD_PASSWORD,
      };
    },
  },
  {
    label: 'amex',
    companyId: CompanyTypes.amex,
    creds() {
      const e = requireEnv('AMEX_ID', 'AMEX_CARD6', 'AMEX_PASSWORD');
      return {
        id: e.AMEX_ID,
        card6Digits: e.AMEX_CARD6,
        password: e.AMEX_PASSWORD,
      };
    },
  },
];

export const PROVIDER_LABELS = PROVIDERS.map((p) => p.label);

function startDate(monthsBack) {
  const d = new Date();
  d.setMonth(d.getMonth() - monthsBack);
  d.setDate(1);
  d.setHours(0, 0, 0, 0);
  return d;
}

// A realistic, recent Chrome-on-Linux UA. Puppeteer's default UA contains
// the substring "HeadlessChrome", which Cloudflare's bot management treats
// as a giveaway. Override at the CLI level so it sticks for the whole run.
const FAKE_UA =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 ' +
  '(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36';

function chromiumArgs() {
  // Sandboxing/isolation is provided by the launcher via systemd-run -p
  // properties (User=, IPAddressDeny=, ProtectSystem=, etc.), not by
  // Chromium's own user-namespace sandbox, which often fails under our
  // restrictive systemd properties on Ubuntu 24.04.
  const args = [
    '--no-sandbox',
    '--disable-dev-shm-usage',
    '--disable-extensions',
    '--no-first-run',
    '--no-default-browser-check',
    // Cloudflare bot-management evasion. Without this, navigator.webdriver
    // is `true` (set by Puppeteer's default --enable-automation flag) and
    // the Amex/Isracard login page returns 403 from a JS challenge before
    // we ever see the form. israeli-bank-scrapers doesn't expose
    // `ignoreDefaultArgs` so we can't drop --enable-automation outright;
    // disabling the AutomationControlled blink feature is the standard
    // workaround and is what stealth plugins do anyway.
    '--disable-blink-features=AutomationControlled',
    // Override the "HeadlessChrome" user-agent string at the process level.
    // The same flag that any user could set; not a tracking trick.
    `--user-agent=${FAKE_UA}`,
  ];
  const proxy = process.env.HTTPS_PROXY || process.env.HTTP_PROXY;
  if (proxy) {
    args.push(`--proxy-server=${proxy}`);
  }
  return args;
}

const AMEX_CAMOUFOX = '/opt/assistant/finance/amex-camoufox/amex_camoufox.mjs';

// Amex IL blocks the Chromium scraper. Camoufox runs as a child of this
// process, so it inherits finance-scraper and the env file. The bot cannot
// sudo out to it: uri-assistant.service sets NoNewPrivileges.
function runAmexCamoufox() {
  const t0 = Date.now();
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [AMEX_CAMOUFOX], {
      cwd: '/opt/assistant/finance/amex-camoufox',
      env: { ...process.env, MOZ_DISABLE_CONTENT_SANDBOX: '1' },
    });
    let out = '';
    let err = '';
    const timer = setTimeout(() => {
      child.kill('SIGKILL');
    }, 210_000);
    child.stdout.on('data', (b) => {
      out += b;
    });
    child.stderr.on('data', (b) => {
      err += b;
    });
    child.on('error', (e) => {
      clearTimeout(timer);
      resolve({
        label: 'amex',
        success: false,
        errorType: 'spawn',
        errorMessage: String(e?.message || e),
        durationMs: Date.now() - t0,
      });
    });
    child.on('close', (code) => {
      clearTimeout(timer);
      const marker = '@@AMEXRESULT@@';
      const i = out.indexOf(marker);
      if (i < 0) {
        resolve({
          label: 'amex',
          success: false,
          errorType: 'no result',
          errorMessage: `exit ${code}: ${(err || out).slice(-400)}`,
          durationMs: Date.now() - t0,
        });
        return;
      }
      try {
        const data = JSON.parse(out.slice(i + marker.length));
        data.durationMs = Date.now() - t0;
        resolve(data);
      } catch (e) {
        resolve({
          label: 'amex',
          success: false,
          errorType: 'bad result',
          errorMessage: String(e?.message || e),
          durationMs: Date.now() - t0,
        });
      }
    });
  });
}

async function runOne(provider, monthsBack) {
  if (provider.label === 'amex') return runAmexCamoufox();
  const t0 = Date.now();
  // Pre-launch a stealth-patched browser and inject it via the
  // israeli-bank-scrapers `browser` option. This is the only way to get the
  // stealth evasions onto the browser instance — the scraper's internal
  // puppeteer.launch path is not stealth-aware. skipCloseBrowser=false so
  // the scraper still closes it for us when the run finishes.
  // headless:false (real/headful Chrome) is REQUIRED — Amex IL is behind
  // Cloudflare, which 403s headless Chrome on the login page even with stealth
  // (the datacenter IP is fine; it's the headless fingerprint). Headful needs a
  // display: the box runs a persistent Xvfb on :99 (systemd/xvfb.service) and
  // the finance MCP gets DISPLAY=127.0.0.1:99 via a drop-in
  // (systemd/finance-mcp@.service.d/headful.conf). Without a display, Chrome
  // won't launch — provision Xvfb on any new finance box.
  const browser = await puppeteerExtra.launch({
    headless: false,
    args: chromiumArgs(),
    timeout: 60_000,
  });

  // Amex / Isracard Cloudflare WAF evasion:
  // 1. `page.setCacheEnabled(false)` drops Cloudflare clearance tokens and causes 403.
  // 2. `maskHeadlessUserAgent()` in israeli-bank-scrapers calls `page.setUserAgent()`,
  //    overwriting our process-level Linux UA with a Windows UA while the navigator
  //    fingerprint remains Linux, which Cloudflare detects and blocks with 403.
  // 3. When Cloudflare challenges the login page, intercept and wait for Turnstile / challenge to solve.
  //    If Cloudflare initially returned 403, retry navigation up to 3 times with exponential backoff.
  const origNewPage = browser.newPage.bind(browser);
  browser.newPage = async () => {
    const page = await origNewPage();
    page.setCacheEnabled = async () => {};
    page.setUserAgent = async () => {};

    const origGoto = page.goto.bind(page);
    page.goto = async (url, options) => {
      let res;
      for (let attempt = 0; attempt < 3; attempt++) {
        res = await origGoto(url, options);
        if (res && (res.status() === 403 || page.url().includes('__cf_chl'))) {
          try {
            await page.waitForFunction(
              () => !location.href.includes('__cf_chl') && document.title !== 'Just a moment...',
              { timeout: 15_000 },
            );
          } catch {
            // challenge did not auto-resolve
          }
          if (res.status() === 403 || page.url().includes('__cf_chl')) {
            await new Promise((r) => setTimeout(r, 1000 * (attempt + 1)));
            continue;
          }
        }
        break;
      }
      return res;
    };

    return page;
  };
  const opts = {
    companyId: provider.companyId,
    startDate: startDate(monthsBack),
    combineInstallments: false,
    showBrowser: false,
    browser,
    skipCloseBrowser: false,
    timeout: 60_000,
  };
  const scraper = createScraper(opts);
  try {
    const r = await scraper.scrape(provider.creds());
    if (!r.success) {
      return {
        label: provider.label,
        success: false,
        errorType: r.errorType,
        errorMessage: r.errorMessage,
        durationMs: Date.now() - t0,
      };
    }
    const accounts = (r.accounts || []).map((a) => ({
      accountNumber: a.accountNumber,
      balance: a.balance,
      txnCount: (a.txns || []).length,
      txns: a.txns || [],
    }));
    const txnTotal = accounts.reduce((s, a) => s + a.txnCount, 0);
    return {
      label: provider.label,
      success: true,
      durationMs: Date.now() - t0,
      accounts,
      txnTotal,
    };
  } catch (e) {
    // If we crashed before/around scraper.scrape, the scraper never got a
    // chance to close the browser — close it ourselves so we don't leak
    // a Chromium process per failed attempt.
    try {
      const isConnected =
        typeof browser.isConnected === 'function' ? browser.isConnected() : true;
      if (isConnected) await browser.close();
    } catch {
      // ignore
    }
    return {
      label: provider.label,
      success: false,
      error: String(e?.message || e),
      durationMs: Date.now() - t0,
    };
  }
}

/**
 * Run the scraper for one or all providers.
 *
 * @param {object}  opts
 * @param {string=} opts.provider     Single provider label; omit for all.
 * @param {number=} opts.monthsBack   Months of history (default 2).
 * @param {boolean=} opts.persist     Write the result JSON to disk (default true).
 * @param {string=} opts.outputDir    Override DEFAULT_OUTPUT_DIR.
 * @returns {Promise<{scrapedAt: string, monthsBack: number, proxy: string|null,
 *                    results: Array<object>, outputFile?: string}>}
 */
export async function runScrape(opts = {}) {
  const monthsBack = opts.monthsBack ?? Number(process.env.SCRAPE_MONTHS_BACK ?? 2);
  const persist = opts.persist ?? true;
  const outputDir = opts.outputDir ?? DEFAULT_OUTPUT_DIR;

  let providers;
  if (opts.provider) {
    const p = PROVIDERS.find((x) => x.label.toLowerCase() === opts.provider.toLowerCase());
    if (!p) {
      throw new Error(
        `unknown provider: ${opts.provider}. valid: ${PROVIDER_LABELS.join(', ')}`,
      );
    }
    providers = [p];
  } else {
    providers = PROVIDERS;
  }

  const results = [];
  for (const p of providers) {
    results.push(await runOne(p, monthsBack));
  }

  const out = {
    scrapedAt: new Date().toISOString(),
    monthsBack,
    proxy: process.env.HTTPS_PROXY || process.env.HTTP_PROXY || null,
    results,
  };

  if (persist) {
    await fs.mkdir(outputDir, { recursive: true });
    const ts = out.scrapedAt.replace(/[:.]/g, '').replace(/-/g, '').replace('Z', 'Z');
    const fname = `scrape-${ts}.json`;
    const fpath = path.join(outputDir, fname);
    await fs.writeFile(fpath, JSON.stringify(out, null, 2) + '\n', { mode: 0o640 });
    out.outputFile = fpath;
  }

  return out;
}

export async function listOutputs(limit = 20, outputDir = DEFAULT_OUTPUT_DIR) {
  let entries;
  try {
    entries = await fs.readdir(outputDir);
  } catch (e) {
    if (e.code === 'ENOENT') return [];
    throw e;
  }
  const stats = await Promise.all(
    entries
      .filter((n) => n.startsWith('scrape-') && n.endsWith('.json'))
      .map(async (n) => {
        const p = path.join(outputDir, n);
        const s = await fs.stat(p);
        return { filename: n, sizeBytes: s.size, mtime: s.mtime.toISOString() };
      }),
  );
  stats.sort((a, b) => b.mtime.localeCompare(a.mtime));
  return stats.slice(0, limit);
}

export async function getOutput(filenameOrLatest, outputDir = DEFAULT_OUTPUT_DIR) {
  let target = filenameOrLatest;
  if (target === 'latest' || !target) {
    const all = await listOutputs(1, outputDir);
    if (all.length === 0) {
      throw new Error(`no scrape outputs in ${outputDir}`);
    }
    target = all[0].filename;
  }
  if (target.includes('/') || target.includes('..')) {
    throw new Error(`refusing to read suspicious path: ${target}`);
  }
  const fpath = path.join(outputDir, target);
  const raw = await fs.readFile(fpath, 'utf8');
  return { filename: target, path: fpath, data: JSON.parse(raw) };
}

/**
 * Aggregate transactions across all persisted runs within the last N days.
 * Useful for the agent to answer "what did I spend on this week?" without
 * triggering a fresh scrape.
 */
export async function summarizeRecent(days = 30, outputDir = DEFAULT_OUTPUT_DIR) {
  const cutoff = new Date(Date.now() - days * 86400_000);
  const files = await listOutputs(100, outputDir);

  // Pick the most recent successful scrape per provider.
  const latestByProvider = {};
  for (const f of files) {
    let payload;
    try {
      payload = JSON.parse(await fs.readFile(path.join(outputDir, f.filename), 'utf8'));
    } catch {
      continue;
    }
    for (const r of payload.results || []) {
      if (!r.success) continue;
      if (!latestByProvider[r.label]) {
        latestByProvider[r.label] = { scrapedAt: payload.scrapedAt, result: r };
      }
    }
  }

  const summary = {
    days,
    cutoff: cutoff.toISOString(),
    providers: {},
    totals: { txnCount: 0, chargedILS: 0 },
  };

  for (const [label, snap] of Object.entries(latestByProvider)) {
    const txns = (snap.result.accounts || [])
      .flatMap((a) => (a.txns || []).map((t) => ({ ...t, accountNumber: a.accountNumber })))
      .filter((t) => new Date(t.date) >= cutoff);

    const charged = txns.reduce(
      (s, t) => s + (typeof t.chargedAmount === 'number' ? t.chargedAmount : 0),
      0,
    );
    summary.providers[label] = {
      scrapedAt: snap.scrapedAt,
      accountCount: (snap.result.accounts || []).length,
      txnCount: txns.length,
      chargedILS: Number(charged.toFixed(2)),
      topVendors: topN(txns, 5),
    };
    summary.totals.txnCount += txns.length;
    summary.totals.chargedILS += charged;
  }
  summary.totals.chargedILS = Number(summary.totals.chargedILS.toFixed(2));
  return summary;
}

function topN(txns, n) {
  const byVendor = new Map();
  for (const t of txns) {
    const key = (t.description || '').trim() || '<unknown>';
    const cur = byVendor.get(key) || { description: key, count: 0, charged: 0 };
    cur.count += 1;
    cur.charged += typeof t.chargedAmount === 'number' ? t.chargedAmount : 0;
    byVendor.set(key, cur);
  }
  return [...byVendor.values()]
    .map((v) => ({ ...v, charged: Number(v.charged.toFixed(2)) }))
    .sort((a, b) => Math.abs(b.charged) - Math.abs(a.charged))
    .slice(0, n);
}
