// 离线自检。只把 interaction_probe.js 和项目自己的动作带入项目验证目录。
'use strict';
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { probeInteraction } = require('./interaction_probe.js');

const fixture = `<!doctype html>
<style>
  body { margin: 800px auto; width: 600px }
  #pane { height: 320px; overflow: auto }
  #list { height: 200px; overflow: auto; margin: 120px 0 }
  #rows { height: 800px; overflow-anchor: none }
  #toggle:not([hidden]) { display: block; height: 32px }
  #detail { height: 0; overflow: hidden; transition: height 180ms }
  [aria-expanded=true] + #detail { height: 48px }
</style>
<div id="pane"><div id="list"><div id="rows">
  <div id="before"></div><button id="toggle" aria-expanded="false">Details</button>
  <div id="detail">More information</div>
</div></div></div>`;

async function exercise(page, scenario, edge) {
  const start = Date.now();
  const initial = await page.evaluate(({ scenario, edge }) => {
    const list = document.querySelector('#list');
    const pane = document.querySelector('#pane');
    const limit = list.scrollHeight - list.clientHeight;
    const top = edge ? limit : limit / 2;
    document.querySelector('#before').style.height = top + 60 + 'px';
    window.scrollTo(0, 680);
    pane.scrollTop = 60;
    list.scrollTop = top;
    list.dataset.done = '0';
    let clicks = 0;
    list.onclick = async event => {
      if (!event.isTrusted || event.target.id !== 'toggle') return;
      const button = event.target.cloneNode(true); // 同一行重建，旧节点失效
      const seq = ++clicks;
      button.setAttribute('aria-expanded', String(seq === 1));
      event.target.replaceWith(button);
      if (scenario === 'fold' && seq === 1) return;
      // 模拟数据晚到，故障持续两个绘制帧，然后恢复原位。
      const frame = () => new Promise(requestAnimationFrame);
      for (let i = 0; i < 7; ++i) await frame();
      if (scenario === 'scroll') list.scrollTop = 0;
      if (scenario === 'shift') button.style.transform = 'translateX(15px)';
      if (scenario === 'missing') button.hidden = true;
      await frame();
      await frame();
      list.scrollTop = top;
      button.style.transform = '';
      button.hidden = false;
      list.dataset.done = String(seq);
    };
    return { limit, top: list.scrollTop, gutter: list.offsetWidth - list.clientWidth };
  }, { scenario, edge });
  assert.ok(initial.limit > 0 && initial.top === initial.limit / (edge ? 1 : 2));

  const toggle = page.locator('#toggle');
  const { frames, issues } = await probeInteraction(page, {
    anchors: { row: '#toggle' }, scrollers: { pane: '#pane', list: '#list' },
  }, async () => {
    await toggle.click();
    assert.equal(await toggle.getAttribute('aria-expanded'), 'true');
    if (scenario === 'fold') {
      await page.waitForFunction(() => document.querySelector('#detail').offsetHeight > 0);
      await toggle.click();
      assert.equal(await toggle.getAttribute('aria-expanded'), 'false');
    }
    const count = scenario === 'fold' ? '2' : '1';
    await page.locator('#list[data-done="' + count + '"]').waitFor();
  });

  // 生产检查应报告所有 issues。这里故意制造故障，核对报错对象和实际峰值。
  const expected = { fold: [], shift: ['row'], scroll: ['list.scroll', 'row'], missing: ['row'] };
  assert.deepEqual(issues.map(s => s.split(' ')[0]).sort(), expected[scenario], issues.join('\n'));
  assert.deepEqual(frames.at(-1).points, frames[0].points);
  const peak = [0, 1].map(axis => Math.max(...frames.map(({ points }) =>
    points.row ? Math.abs(points.row[axis] - frames[0].points.row[axis]) : 0)));
  assert.deepEqual(peak, [scenario === 'shift' ? 15 : 0, scenario === 'scroll' ? initial.top : 0]);
  if (scenario === 'missing') assert.ok(frames.some(f => !f.points.row));
  assert.equal(await page.locator('#detail').evaluate(el => el.offsetHeight), scenario === 'fold' ? 0 : 48);
  return { scenario, ...initial, frames: frames.length, peak, issues, elapsedMs: Date.now() - start };
}

async function run(mode) {
  const start = Date.now();
  const browser = await chromium.launch({
    executablePath: process.env.CHROME,
    ignoreDefaultArgs: ['--hide-scrollbars'],
    args: [mode === 'classic' ? '--disable-features=OverlayScrollbar' : '--enable-features=OverlayScrollbar'],
  });
  try {
    const page = await browser.newPage({ viewport: { width: 1280, height: 720 } });
    page.setDefaultTimeout(3000);
    await page.setContent(fixture);
    const startupMs = Date.now() - start;
    const samples = [];
    for (const scenario of ['fold', 'scroll', 'shift', 'missing']) {
      const sample = await exercise(page, scenario, scenario === 'scroll');
      assert.ok(mode === 'classic' ? sample.gutter > 0 : sample.gutter === 0,
        mode + ' 未覆盖，实测占位 ' + sample.gutter + 'px，请换支持该模式的环境');
      samples.push(sample);
    }
    console.log(JSON.stringify({ mode, chromium: browser.version(), startupMs, samples }));
  } finally {
    await browser.close();
  }
}

run('classic').then(() => run('overlay')).catch(error => {
  console.error(error);
  process.exitCode = 1;
});
