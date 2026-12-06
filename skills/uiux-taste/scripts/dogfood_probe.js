#!/usr/bin/env node
/**
 * 通用零项目耦合 Playwright 黑盒交互探测脚本（供 uiux-taste 走查复用）。
 *
 * 用法：
 *   node dogfood_probe.js --url http://127.0.0.1:18999 --out /tmp/dogfood --widths 1440,390
 *   node dogfood_probe.js --url http://127.0.0.1:18999 --out /tmp/dogfood --script actions.json
 *
 * actions.json 是动作数组，每条支持：
 *   { "op": "goto", "url": "/#/tasks" }                       // 相对 --url 或完整地址
 *   { "op": "wait", "selector": ".user", "ms": 300 }          // 等选择器或短暂等待
 *   { "op": "fill", "selector": "#au-name", "value": "alice" }
 *   { "op": "click", "selector": "#au-go" }
 *   { "op": "hover", "selector": ".tip" }
 *   { "op": "open_details", "selector": "details" }           // 批量展开，selector 默认 details
 *   { "op": "shot", "name": "home-1440", "viewport": false }  // 截图并同步采集溢出/截断/文本摘要
 *   { "op": "shot", "name": "home", "chunks": 4 }             // 从页顶按视口截图，最多 4 张，到页底即停
 *   { "op": "eval", "js": "document.title", "label": "title" }
 *
 * 不传 --script 时，默认在 --widths 指定的每个宽度打开 --url、拍一张整页图并采集页面体检结果。
 * 分屏截图的 screenshot 为首张路径，chunk_screenshots 为全部路径。
 * scroll_edge_clipped 记录横滑容器的隐藏宽度，仅供诊断。--free-text 默认为 [data-free-text]。
 */
'use strict';

const fs = require('fs');
const path = require('path');

function loadPlaywright() {
  const candidates = [
    process.env.PLAYWRIGHT_PATH,
    'playwright',
    '/root/.nvm/versions/node/v20.19.6/lib/node_modules/playwright',
  ].filter(Boolean);
  for (const mod of candidates) {
    try {
      return require(mod);
    } catch (_) {
      // try next
    }
  }
  throw new Error(
    '找不到 playwright 模块。请设置 NODE_PATH 或 PLAYWRIGHT_PATH 指向已安装的 playwright 目录。'
  );
}

function findChrome() {
  if (process.env.CHROME && fs.existsSync(process.env.CHROME)) {
    return process.env.CHROME;
  }
  const cacheDir = path.join(process.env.HOME || '/root', '.cache', 'ms-playwright');
  if (fs.existsSync(cacheDir)) {
    const dirs = fs.readdirSync(cacheDir).filter((d) => d.startsWith('chromium-')).sort().reverse();
    for (const d of dirs) {
      const linuxBin = path.join(cacheDir, d, 'chrome-linux', 'chrome');
      if (fs.existsSync(linuxBin)) return linuxBin;
      const macBin = path.join(cacheDir, d, 'chrome-mac', 'Chromium.app', 'Contents', 'MacOS', 'Chromium');
      if (fs.existsSync(macBin)) return macBin;
    }
  }
  for (const p of ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome']) {
    if (fs.existsSync(p)) return p;
  }
  return undefined;
}

function parseArgs(argv) {
  const opts = {
    url: '',
    out: '',
    widths: [1440, 390],
    height: 900,
    script: '',
    freeText: '[data-free-text]',
    timeout: 15000,
  };
  for (let i = 2; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--help' || a === '-h') {
      console.log([
        'Usage: node dogfood_probe.js --url <BASE_URL> --out <OUT_DIR> [--widths 1440,390] [--height 900] [--script actions.json] [--free-text <css>] [--timeout 15000]',
        '--free-text <css> 替换截断豁免选择器，默认 [data-free-text]。',
        '--script 接收 JSON 动作数组，支持 goto、wait、fill、click、hover、open_details、shot、eval。',
        '  {"op":"open_details","selector":"details"}  批量展开匹配的 <details>，selector 可省略。',
        '  {"op":"shot","name":"home","viewport":false}  默认整页截图，viewport 为 true 时只截当前视口。',
        '  {"op":"shot","name":"home","chunks":4}  chunks 为正整数时从页顶逐屏截图，到页底即停。',
        '  分屏文件名为 <name>-01-<width>.png 等，screenshot 为首张路径，chunk_screenshots 为全部路径。',
        '报告中的 scroll_edge_clipped 记录横滑容器的隐藏宽度，供诊断。',
      ].join('\n'));
      process.exit(0);
    }
    const next = argv[i + 1];
    if (a === '--url' && next) { opts.url = next; i++; }
    else if (a === '--out' && next) { opts.out = next; i++; }
    else if (a === '--widths' && next) { opts.widths = next.split(',').map((s) => parseInt(s.trim(), 10)).filter((n) => n > 0); i++; }
    else if (a === '--height' && next) { opts.height = parseInt(next, 10) || 900; i++; }
    else if (a === '--script' && next) { opts.script = next; i++; }
    else if (a === '--free-text' && next) { opts.freeText = next; i++; }
    else if (a === '--timeout' && next) { opts.timeout = parseInt(next, 10) || 15000; i++; }
    else { throw new Error(`未知或缺少值的参数：${a}`); }
  }
  if (!opts.url || !opts.out) {
    throw new Error('必须提供 --url 和 --out。运行 --help 查看参数说明。');
  }
  return opts;
}

function resolveUrl(base, target) {
  if (!target) return base;
  if (/^https?:\/\//i.test(target)) return target;
  if (target.startsWith('#')) return base.replace(/#.*$/, '') + target;
  if (target.startsWith('/')) return base.replace(/\/+$/, '') + target;
  return base.replace(/\/+$/, '') + '/' + target;
}

async function inspectPage(page, freeTextSelector) {
  return page.evaluate((freeSel) => {
    const de = document.documentElement;
    const vw = window.innerWidth;
    const overflowEls = [];
    const clippedEls = [];
    const scrollEdgeClipped = [];
    const isHorizontalScroller = (style) => style.overflowX === 'auto' || style.overflowX === 'scroll';
    const visible = (el) => {
      if (el.closest('[hidden]')) return false;
      const cs = getComputedStyle(el);
      if (cs.display === 'none' || cs.visibility === 'hidden' || parseFloat(cs.opacity) === 0) return false;
      const r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0;
    };
    const insideHorizontalScroller = (el) => {
      for (let ancestor = el.parentElement; ancestor && ancestor !== document.body; ancestor = ancestor.parentElement) {
        if (isHorizontalScroller(getComputedStyle(ancestor)) && visible(ancestor) &&
            ancestor.getBoundingClientRect().right <= vw + 1) return true;
      }
      return false;
    };
    document.querySelectorAll('body *').forEach((el) => {
      if (!visible(el)) return;
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      if (overflowEls.length < 10 && r.right > vw + 1 && cs.position !== 'fixed' &&
          !el.closest('pre') && !insideHorizontalScroller(el)) {
        overflowEls.push({
          tag: el.tagName.toLowerCase(),
          cls: String(el.className || '').slice(0, 60),
          right: Math.round(r.right),
          vw,
          text: (el.textContent || '').trim().slice(0, 40),
        });
      }
      if (scrollEdgeClipped.length < 10 && isHorizontalScroller(cs) && el.scrollWidth > el.clientWidth + 1) {
        scrollEdgeClipped.push({
          tag: el.tagName.toLowerCase(),
          cls: String(el.className || '').slice(0, 60),
          scrollWidth: el.scrollWidth,
          clientWidth: el.clientWidth,
          hidden_px: el.scrollWidth - el.clientWidth,
        });
      }
      if (cs.textOverflow === 'ellipsis' && cs.overflowX === 'hidden') {
        let exempt = false;
        try { exempt = Boolean(freeSel && el.matches(freeSel)); } catch (_) { exempt = false; }
        if (!exempt && el.scrollWidth > el.clientWidth + 1 && clippedEls.length < 12) {
          clippedEls.push({
            tag: el.tagName.toLowerCase(),
            cls: String(el.className || '').slice(0, 60),
            scrollWidth: el.scrollWidth,
            clientWidth: el.clientWidth,
            text: (el.textContent || '').trim().slice(0, 60),
          });
        }
      }
    });
    const rawText = (document.body.innerText || '').replace(/\n{3,}/g, '\n\n').trim();
    const lines = rawText.split('\n').map((s) => s.trim()).filter(Boolean);
    return {
      url: location.href,
      title: document.title,
      viewport: { width: vw, height: window.innerHeight },
      horizontal_overflow: de.scrollWidth > vw,
      scrollWidth: de.scrollWidth,
      overflow_elements: overflowEls,
      clipped_elements: clippedEls,
      scroll_edge_clipped: scrollEdgeClipped,
      line_count: lines.length,
      text_preview: rawText.slice(0, 4000),
      text_truncated: rawText.length > 4000,
    };
  }, freeTextSelector);
}

async function captureChunks(page, shotsDir, baseName, width, count) {
  const paths = [];
  await page.evaluate(() => window.scrollTo({ top: 0, left: 0, behavior: 'instant' }));
  for (let chunk = 1; chunk <= count; chunk++) {
    const suffix = String(chunk).padStart(2, '0');
    const pngPath = path.join(shotsDir, `${baseName}-${suffix}-${width}.png`);
    await page.screenshot({ path: pngPath, fullPage: false });
    paths.push(pngPath);
    if (chunk === count) break;
    const moved = await page.evaluate(() => {
      const previousY = window.scrollY;
      window.scrollBy({ top: window.innerHeight, behavior: 'instant' });
      return window.scrollY > previousY;
    });
    if (!moved) break;
  }
  return paths;
}

async function runForWidth(browser, opts, width, actions) {
  const ctx = await browser.newContext({ viewport: { width, height: opts.height }, deviceScaleFactor: 1 });
  const page = await ctx.newPage();
  page.setDefaultTimeout(opts.timeout);

  const events = { console_errors: [], page_errors: [], request_failed: [] };
  page.on('console', (msg) => {
    if (msg.type() === 'error') events.console_errors.push(msg.text());
  });
  page.on('pageerror', (err) => {
    events.page_errors.push(err.message || String(err));
  });
  page.on('requestfailed', (req) => {
    const errText = (req.failure() && req.failure().errorText) || '';
    if (!/abort/i.test(errText)) {
      events.request_failed.push({ url: req.url(), error: errText });
    }
  });

  const shots = [];
  const evals = [];
  const shotsDir = path.join(opts.out, 'shots');
  fs.mkdirSync(shotsDir, { recursive: true });

  const plan = actions && actions.length
    ? actions
    : [{ op: 'goto', url: '' }, { op: 'wait', ms: 400 }, { op: 'shot', name: `page-${width}` }];

  for (const step of plan) {
    if (step.op === 'goto') {
      await page.goto(resolveUrl(opts.url, step.url || ''), { waitUntil: step.waitUntil || 'domcontentloaded' });
    } else if (step.op === 'wait') {
      if (step.selector) await page.waitForSelector(step.selector, { state: step.state || 'visible' });
      if (step.ms) await page.waitForTimeout(step.ms);
    } else if (step.op === 'fill') {
      await page.fill(step.selector, String(step.value ?? ''));
    } else if (step.op === 'click') {
      await page.click(step.selector);
    } else if (step.op === 'hover') {
      await page.hover(step.selector);
    } else if (step.op === 'open_details') {
      await page.evaluate((selector) => {
        document.querySelectorAll(selector).forEach((el) => {
          if (el instanceof HTMLDetailsElement) el.open = true;
        });
      }, step.selector ?? 'details');
    } else if (step.op === 'eval') {
      const value = await page.evaluate(step.js);
      evals.push({ label: step.label || 'eval', value });
    } else if (step.op === 'shot') {
      await page.waitForTimeout(step.ms || 250);
      const baseName = String(step.name || `shot-${shots.length + 1}`).replace(/[^A-Za-z0-9._-]/g, '_');
      const shot = { name: baseName };
      if (Number.isInteger(step.chunks) && step.chunks > 0) {
        shot.chunk_screenshots = await captureChunks(page, shotsDir, baseName, width, step.chunks);
        shot.screenshot = shot.chunk_screenshots[0];
      } else {
        const pngName = baseName.endsWith(`-${width}`) ? `${baseName}.png` : `${baseName}-${width}.png`;
        shot.screenshot = path.join(shotsDir, pngName);
        await page.screenshot({ path: shot.screenshot, fullPage: !step.viewport });
      }
      const info = await inspectPage(page, opts.freeText);
      shots.push(Object.assign(shot, info));
    } else {
      throw new Error(`不支持的动作 op: ${step.op}`);
    }
  }

  await ctx.close();
  return { width, events, shots, evals };
}

async function main() {
  const opts = parseArgs(process.argv);
  fs.mkdirSync(opts.out, { recursive: true });
  let actions = null;
  if (opts.script) {
    actions = JSON.parse(fs.readFileSync(opts.script, 'utf8'));
    if (!Array.isArray(actions)) throw new Error('--script 文件顶层必须是 JSON 数组');
  }
  const pw = loadPlaywright();
  const exe = findChrome();
  const launchOpts = { args: ['--no-sandbox'] };
  if (exe) launchOpts.executablePath = exe;
  const browser = await pw.chromium.launch(launchOpts);
  const runs = [];
  try {
    for (const w of opts.widths) {
      runs.push(await runForWidth(browser, opts, w, actions));
    }
  } finally {
    await browser.close();
  }

  const report = {
    base_url: opts.url,
    generated_at: new Date().toISOString(),
    widths: opts.widths,
    runs,
  };
  const reportPath = path.join(opts.out, 'probe-report.json');
  fs.writeFileSync(reportPath, JSON.stringify(report, null, 2), 'utf8');

  let issueCount = 0;
  for (const r of runs) {
    const errs = r.events.console_errors.length + r.events.page_errors.length + r.events.request_failed.length;
    const ov = r.shots.filter((s) => s.horizontal_overflow).length;
    const cl = r.shots.reduce((acc, s) => acc + s.clipped_elements.length, 0);
    issueCount += errs + ov + cl;
    console.log(
      `[width=${r.width}] shots=${r.shots.length} errors=${errs} overflow_pages=${ov} clipped_els=${cl}`
    );
  }
  console.log(`report=${reportPath}`);
  process.exit(issueCount > 0 ? 1 : 0);
}

main().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(2);
});
