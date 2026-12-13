#!/usr/bin/env node
// In-container walkthrough: serve a built web app on 127.0.0.1, drive a fixed tour with
// Playwright, and write PNGs, WebM, and walkthrough.json. Passes only with non-blank shots
// and zero console/page/request errors (minus `allow_console`); WebGPU on a software adapter
// is SKIPPED, never passed.
// usage: node walkthrough.mjs --tour tour.json --out artifacts/output/walkthrough [--root DIR]
// exit:  0 passed, 1 failed, 2 refused (bad tour/args), 3 skipped (no usable adapter)

import { execFileSync } from 'node:child_process';
import { createReadStream, existsSync, mkdirSync, readFileSync, realpathSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { extname, join, normalize, resolve, sep } from 'node:path';
import { pathToFileURL } from 'node:url';

const EXIT = { passed: 0, failed: 1, refused: 2, skipped: 3 };
const BLANK_STDDEV = 2.0;
const BLANK_MIN_COLOURS = 4;
const STEP_KEYS = ['goto', 'wait_for', 'wait_ms', 'click', 'key', 'scroll', 'screenshot', 'eval_true'];
const TYPES = {
  '.html': 'text/html; charset=utf-8', '.js': 'text/javascript', '.mjs': 'text/javascript',
  '.css': 'text/css', '.json': 'application/json', '.svg': 'image/svg+xml', '.png': 'image/png',
  '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.ico': 'image/x-icon',
  '.wasm': 'application/wasm', '.woff2': 'font/woff2', '.woff': 'font/woff', '.txt': 'text/plain',
  '.xml': 'application/xml', '.webmanifest': 'application/manifest+json',
};
const WEBGPU_FLAGS = ['--enable-unsafe-webgpu', '--enable-features=Vulkan', '--ignore-gpu-blocklist'];

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i += 2) {
    const key = argv[i];
    if (!['--tour', '--out', '--root'].includes(key) || argv[i + 1] === undefined) {
      throw new Error(`unknown or valueless argument ${key}`);
    }
    out[key.slice(2)] = argv[i + 1];
  }
  if (!out.tour || !out.out) throw new Error('--tour and --out are required');
  return out;
}

export function validateTour(tour) {
  if (tour?.schema !== 1) throw new Error('tour.schema must be 1');
  if (!tour.serve?.dir && !tour.url) throw new Error('tour needs serve.dir or url');
  if (!Array.isArray(tour.steps) || tour.steps.length === 0) throw new Error('tour.steps must be non-empty');
  const names = new Set();
  for (const [i, step] of tour.steps.entries()) {
    const keys = Object.keys(step);
    if (keys.length !== 1 || !STEP_KEYS.includes(keys[0])) {
      throw new Error(`step ${i}: exactly one of ${STEP_KEYS.join(', ')}`);
    }
    if (keys[0] === 'screenshot') {
      if (!/^[a-z0-9][a-z0-9-]{0,62}$/.test(step.screenshot)) throw new Error(`step ${i}: bad screenshot name`);
      if (names.has(step.screenshot)) throw new Error(`step ${i}: duplicate screenshot ${step.screenshot}`);
      names.add(step.screenshot);
    }
  }
  if (names.size === 0) throw new Error('tour takes no screenshot');
  return tour;
}

function loadPlaywright() {
  const require = createRequire(import.meta.url);
  try {
    return require('playwright');
  } catch {
    const root = execFileSync('npm', ['root', '-g'], { encoding: 'utf8' }).trim();
    return createRequire(join(root, 'noop.js'))('playwright');
  }
}

export function serveStatic(dir) {
  const root = realpathSync(resolve(dir));
  const server = createServer((req, res) => {
    let reqPath;
    try { reqPath = decodeURIComponent(new URL(req.url ?? '/', 'http://127.0.0.1').pathname); }
    catch { res.writeHead(400).end(); return; }
    let path = normalize(join(root, reqPath));
    if (path !== root && !path.startsWith(root + sep)) { res.writeHead(403).end(); return; }
    if (existsSync(path) && statSync(path).isDirectory()) path = join(path, 'index.html');
    if (!existsSync(path) && existsSync(`${path}.html`)) path = `${path}.html`;
    if (!existsSync(path)) { res.writeHead(404).end(); return; }
    let real;
    try { real = realpathSync(path); } catch { res.writeHead(404).end(); return; }
    if ((real !== root && !real.startsWith(root + sep)) || !statSync(real).isFile()) { res.writeHead(403).end(); return; }
    res.writeHead(200, { 'content-type': TYPES[extname(real)] ?? 'application/octet-stream' });
    createReadStream(real).pipe(res);
  });
  return new Promise((ok) => server.listen(0, '127.0.0.1', () => ok(server)));
}

// Pixel spread of a PNG, measured in a throwaway page so the tour's video and
// console stay clean.
async function measure(analyser, png) {
  return analyser.evaluate(async (b64) => {
    const img = new Image(); img.src = `data:image/png;base64,${b64}`; await img.decode();
    const canvas = document.createElement('canvas'); canvas.width = img.width; canvas.height = img.height;
    const ctx = canvas.getContext('2d'); ctx.drawImage(img, 0, 0);
    const { data } = ctx.getImageData(0, 0, img.width, img.height);
    let sum = 0; let sumSq = 0; let n = 0; const colours = new Set();
    for (let i = 0; i < data.length; i += 16) {
      const lum = 0.2126 * data[i] + 0.7152 * data[i + 1] + 0.0722 * data[i + 2];
      sum += lum; sumSq += lum * lum; n += 1;
      colours.add(((data[i] >> 4) << 8) | ((data[i + 1] >> 4) << 4) | (data[i + 2] >> 4));
    }
    const mean = sum / n;
    return { width: img.width, height: img.height, stddev: Math.sqrt(Math.max(0, sumSq / n - mean * mean)), colours: colours.size };
  }, png.toString('base64'));
}

async function webgpuAdapter(page) {
  return page.evaluate(async () => {
    if (!navigator.gpu) return null;
    const adapter = await navigator.gpu.requestAdapter();
    if (!adapter) return null;
    const info = adapter.info ?? {};
    return { vendor: info.vendor ?? '', architecture: info.architecture ?? '', fallback: Boolean(adapter.isFallbackAdapter) };
  });
}

function isSoftware(adapter) {
  return !adapter || adapter.fallback || /swiftshader|llvmpipe|lavapipe/i.test(`${adapter.vendor} ${adapter.architecture}`);
}

async function runStep(page, step, ctx) {
  const [kind] = Object.keys(step);
  const arg = step[kind];
  if (kind === 'goto') await page.goto(new URL(arg, ctx.base).href, { waitUntil: 'load' });
  else if (kind === 'wait_for') await page.waitForSelector(arg, { state: 'visible', timeout: 30_000 });
  else if (kind === 'wait_ms') await page.waitForTimeout(Number(arg));
  else if (kind === 'click') await page.click(arg, { timeout: 15_000 });
  else if (kind === 'key') await page.keyboard.press(arg);
  else if (kind === 'scroll') await page.mouse.wheel(0, Number(arg));
  else if (kind === 'eval_true') {
    if ((await page.evaluate(arg)) !== true) ctx.failures.push(`eval_true is not true: ${arg}`);
  } else if (kind === 'screenshot') {
    const index = String(ctx.shots.length + 1).padStart(2, '0');
    const file = `${index}-${arg}.png`;
    const png = await page.screenshot({ path: join(ctx.out, file), animations: 'disabled', caret: 'hide' });
    const m = await measure(ctx.analyser, png);
    const blank = m.stddev < BLANK_STDDEV || m.colours < BLANK_MIN_COLOURS;
    if (blank) ctx.failures.push(`screenshot ${arg} is blank (stddev ${m.stddev.toFixed(2)}, ${m.colours} colours)`);
    ctx.shots.push({ name: arg, file, bytes: png.length, url: page.url(), blank, ...m });
  }
}

function allowed(tour, text) {
  return (tour.allow_console ?? []).some((pattern) => new RegExp(pattern).test(text));
}

async function walk(tour, out, root) {
  const { chromium } = loadPlaywright();
  const viewport = tour.viewport ?? { width: 1280, height: 720 };
  const server = tour.serve?.dir ? await serveStatic(resolve(root, tour.serve.dir)) : null;
  const base = server ? `http://127.0.0.1:${server.address().port}/` : tour.url;
  const args = ['--disable-dev-shm-usage', ...(tour.webgpu ? WEBGPU_FLAGS : [])];
  const browser = await chromium.launch({ args });
  const videoDir = join(out, '.video');
  const context = await browser.newContext({
    viewport, deviceScaleFactor: 1, reducedMotion: 'reduce', recordVideo: { dir: videoDir, size: viewport },
  });
  const analyser = await (await browser.newContext()).newPage();
  const page = await context.newPage();
  const ctx = { base, out, analyser, shots: [], failures: [], console: [], pageErrors: [], failedRequests: [] };
  page.on('console', (m) => { if (m.type() === 'error' && !allowed(tour, m.text())) ctx.console.push(m.text()); });
  page.on('pageerror', (e) => { if (!allowed(tour, e.message)) ctx.pageErrors.push(e.message); });
  page.on('requestfailed', (r) => ctx.failedRequests.push(`${r.method()} ${r.url()}: ${r.failure()?.errorText}`));
  page.on('response', (r) => { if (r.status() >= 400) ctx.failedRequests.push(`${r.request().method()} ${r.url()}: HTTP ${r.status()}`); });
  let adapter = null;
  let skipped = null;
  try {
    if (tour.webgpu) {
      await page.goto(base, { waitUntil: 'load' });
      adapter = await webgpuAdapter(page);
      if (isSoftware(adapter)) skipped = `no hardware WebGPU adapter (${JSON.stringify(adapter)})`;
    }
    if (!skipped) for (const step of tour.steps) await runStep(page, step, ctx);
  } catch (e) {
    ctx.failures.push(`step error: ${e.message.split('\n')[0]}`);
  }
  const video = page.video();
  await context.close();
  const videoFile = 'walkthrough.webm';
  let videoBytes = 0;
  if (video) {
    renameSync(await video.path(), join(out, videoFile));
    videoBytes = statSync(join(out, videoFile)).size;
  }
  rmSync(videoDir, { recursive: true, force: true });
  await browser.close();
  server?.close();
  if (!skipped && videoBytes === 0) ctx.failures.push('no walkthrough video was recorded');
  const errors = [...ctx.console, ...ctx.pageErrors, ...ctx.failedRequests];
  const status = skipped ? 'skipped' : ctx.failures.length || errors.length ? 'failed' : 'passed';
  return {
    schema: 1, status, skipped_reason: skipped, base, viewport, webgpu: Boolean(tour.webgpu), adapter,
    shots: ctx.shots, video: videoBytes ? { file: videoFile, bytes: videoBytes, format: 'webm' } : null,
    failures: ctx.failures, console_errors: ctx.console, page_errors: ctx.pageErrors, failed_requests: ctx.failedRequests,
  };
}

async function main() {
  let args;
  let tour;
  try {
    args = parseArgs(process.argv.slice(2));
    tour = validateTour(JSON.parse(readFileSync(args.tour, 'utf8')));
  } catch (e) {
    console.error(`walkthrough: refused: ${e.message}`);
    return EXIT.refused;
  }
  const out = resolve(args.out);
  mkdirSync(out, { recursive: true });
  const reportPath = join(out, 'walkthrough.json');
  rmSync(reportPath, { force: true });
  const started = Date.now();
  let report;
  try {
    report = await walk(tour, out, resolve(args.root ?? process.cwd()));
  } catch (e) {
    report = {
      schema: 1, status: 'failed', skipped_reason: null, shots: [], video: null,
      failures: [`walkthrough error: ${e.message.split('\n')[0]}`],
      console_errors: [], page_errors: [], failed_requests: [],
    };
  }
  report.duration_ms = Date.now() - started;
  writeFileSync(reportPath, `${JSON.stringify(report, null, 2)}\n`);
  console.error(`walkthrough: ${report.status} shots=${report.shots.length} video=${report.video?.bytes ?? 0}B errors=${report.console_errors.length + report.page_errors.length + report.failed_requests.length}`);
  for (const f of report.failures) console.error(`walkthrough: ${f}`);
  return EXIT[report.status];
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  process.exitCode = await main();
}
