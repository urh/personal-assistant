// Logged-in AliExpress actions. The password is read from a file. Never print it.
import fs from 'node:fs';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const camoufoxPath = process.env.CAMOUFOX_MODULE
  || '/opt/assistant/finance/amex-camoufox/node_modules/@hieutran094/camoufox-js/dist/index.js';
const { Camoufox } = await import(pathToFileURL(camoufoxPath).href);

process.env.MOZ_DISABLE_CONTENT_SANDBOX = '1';
try { fs.writeFileSync('/proc/self/oom_score_adj', '900'); } catch {}

const command = process.argv[2] || '';
const statePath = process.env.ALIEXPRESS_STATE || '/srv/secure/bot/aliexpress/state.json';
const email = (process.env.ALIEXPRESS_EMAIL || '').trim();

function emit(payload) {
  process.stdout.write(JSON.stringify(payload) + '\n');
}

function readPassword() {
  const path = process.env.ALIEXPRESS_PASSWORD_FILE || '';
  if (!path || !fs.existsSync(path)) {
    throw new Error('password file is missing');
  }
  return fs.readFileSync(path, 'utf8').trim();
}

function loggedIn(cookies) {
  return cookies.some((cookie) => /^(xman_us_t|xman_t|havana_lgc)$/.test(cookie.name) && cookie.value);
}

async function fillCode(page, startedMs) {
  const box = page.locator(
    'input[name="code"], input[placeholder*="code" i], input[placeholder*="קוד"]',
  ).first();
  const visible = await box.isVisible().catch(() => false);
  if (!visible) return false;
  const py = process.env.ALIEXPRESS_PYTHON || 'python3';
  const cwd = process.env.ALIEXPRESS_WORKDIR || '/opt/assistant';
  const result = spawnSync(
    py,
    ['-m', 'bot.aliexpress_otp', String(Math.floor(startedMs / 1000))],
    { cwd, encoding: 'utf8', timeout: 170000 },
  );
  const code = (result.stdout || '').trim();
  if (!/^\d{4,8}$/.test(code)) {
    throw new Error('email code did not arrive');
  }
  await box.fill(code);
  await page.keyboard.press('Enter');
  await page.waitForTimeout(4000);
  return true;
}

async function openContext(browser) {
  const options = {};
  if (fs.existsSync(statePath)) options.storageState = statePath;
  const context = await browser.newContext(options);
  await context.addCookies([{
    name: 'aep_usuc_f',
    value: 'site=glo&c_tp=ILS&region=IL&b_locale=en_US',
    domain: '.aliexpress.com',
    path: '/',
  }]);
  return context;
}

async function save(context) {
  fs.mkdirSync(statePath.replace(/\/[^/]+$/, ''), { recursive: true });
  await context.storageState({ path: statePath });
}

async function doLogin(page, context) {
  const password = readPassword();
  const started = Date.now();
  await page.goto('https://www.aliexpress.com/p/ug-login-page/login.html', {
    waitUntil: 'domcontentloaded',
    timeout: 60000,
  });
  await page.waitForTimeout(4000);
  const emailBox = page.locator(
    'input[name="loginId"], input[type="email"], input[placeholder*="mail" i], input[type="text"]',
  ).first();
  try {
    await emailBox.fill(email, { timeout: 20000 });
  } catch (err) {
    const inputs = await page.locator('input, button').evaluateAll((els) => els.slice(0, 12).map((el) => (
      el.tagName + ':' + (el.getAttribute('type') || '') + ':' + (el.getAttribute('name') || '') + ':' + (el.getAttribute('placeholder') || el.textContent || '').trim().slice(0, 40)
    ))).catch(() => []);
    emit({
      ok: false,
      error: 'login form not found',
      url: page.url().slice(0, 180),
      fields: inputs,
    });
    return;
  }
  const passwordBox = page.locator('input[type="password"]').first();
  if (!await passwordBox.isVisible().catch(() => false)) {
    await page.keyboard.press('Enter');
    await page.waitForTimeout(2500);
  }
  await passwordBox.fill(password, { timeout: 20000 });
  await page.keyboard.press('Enter');
  await page.waitForTimeout(5000);
  const body = await page.locator('body').innerText().catch(() => '');
  if (/slide to verify|baxia|captcha|nc_1_n1z/i.test(body)) {
    emit({ ok: false, error: 'AliExpress asked for a captcha' });
    return;
  }
  try {
    await fillCode(page, started);
  } catch (err) {
    emit({ ok: false, error: String(err && err.message ? err.message : err).slice(0, 200) });
    return;
  }
  await page.waitForTimeout(3000);
  const cookies = await context.cookies('https://www.aliexpress.com');
  if (!loggedIn(cookies) && /login/i.test(page.url())) {
    emit({ ok: false, error: 'login did not finish' });
    return;
  }
  await save(context);
  emit({ ok: true, email });
}

async function doAdd(page, context) {
  const url = process.env.ALIEXPRESS_ITEM_URL || '';
  if (!url.startsWith('https://www.aliexpress.com/item/')) {
    emit({ ok: false, error: 'item URL is missing' });
    return;
  }
  await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 });
  await page.waitForTimeout(4000);
  if (/login/i.test(page.url())) {
    emit({ ok: false, error: 'not logged in' });
    return;
  }
  const button = page.getByRole('button', { name: /add to cart|הוסף לעגלה/i }).first();
  await button.click({ timeout: 20000 });
  await page.waitForTimeout(3000);
  await save(context);
  emit({ ok: true, url });
}

async function doPreview(page) {
  await page.goto('https://www.aliexpress.com/p/shoppingcart/index.html', {
    waitUntil: 'domcontentloaded',
    timeout: 60000,
  });
  await page.waitForTimeout(5000);
  if (/login/i.test(page.url())) {
    emit({ ok: false, error: 'not logged in' });
    return;
  }
  const text = (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ').slice(0, 1200);
  emit({ ok: true, cart: text, paid: false });
}

async function doClear(page) {
  await page.goto('https://www.aliexpress.com/p/shoppingcart/index.html', {
    waitUntil: 'domcontentloaded',
    timeout: 60000,
  });
  await page.waitForTimeout(4000);
  await page.getByText(/select all/i).first().click({ force: true, timeout: 8000 }).catch(() => {});
  await page.waitForTimeout(800);
  const clicked = await page.evaluate(() => {
    const el = [...document.querySelectorAll('div,button,span,a')].find((node) => (
      /delete selected/i.test(node.textContent || '') && (node.textContent || '').length < 40
    ));
    if (!el) return false;
    el.click();
    return true;
  });
  if (!clicked) {
    emit({ ok: false, error: 'nothing to remove' });
    return;
  }
  const confirm = page.getByRole('button', { name: /ok|delete|yes|אישור|מחק/i }).first();
  if (await confirm.isVisible().catch(() => false)) await confirm.click();
  await page.waitForTimeout(2500);
  emit({ ok: true, cleared: true });
}

async function doPlace(page) {
  if (process.env.CONFIRM !== 'yes') {
    emit({ ok: false, error: 'need an explicit yes before paying' });
    return;
  }
  await page.goto('https://www.aliexpress.com/p/shoppingcart/index.html', {
    waitUntil: 'domcontentloaded',
    timeout: 60000,
  });
  await page.waitForTimeout(4000);
  const checkout = page.getByRole('button', { name: /check\s*out|buy now|לתשלום|המשך/i }).first();
  if (!await checkout.isVisible().catch(() => false)) {
    emit({ ok: false, error: 'checkout button was not on the cart' });
    return;
  }
  await checkout.click({ timeout: 20000 });
  await page.waitForTimeout(5000);
  const pay = page.getByRole('button', { name: /place order|pay now|שלם|בצע הזמנה/i }).first();
  if (!await pay.isVisible().catch(() => false)) {
    emit({ ok: false, error: 'pay button was not shown, order was not placed' });
    return;
  }
  await pay.click({ timeout: 20000 });
  await page.waitForTimeout(5000);
  const text = (await page.locator('body').innerText().catch(() => '')).replace(/\s+/g, ' ').slice(0, 800);
  emit({ ok: true, paid: true, page: text });
}

const browser = await Camoufox({ headless: true, block_images: true });
try {
  const context = await openContext(browser);
  const page = await context.newPage();
  if (command === 'login') await doLogin(page, context);
  else if (command === 'add') await doAdd(page, context);
  else if (command === 'preview') await doPreview(page);
  else if (command === 'place') await doPlace(page);
  else if (command === 'clear') await doClear(page);

  else emit({ ok: false, error: 'unknown command' });
} catch (err) {
  let message = String(err && err.message ? err.message : err);
  try {
    const secret = readPassword();
    if (secret) message = message.split(secret).join('[redacted]');
  } catch {}
  emit({ ok: false, error: message.slice(0, 200) });
} finally {
  try { await browser.close(); } catch {}
}
