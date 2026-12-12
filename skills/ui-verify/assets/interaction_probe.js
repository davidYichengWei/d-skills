'use strict';

// Playwright Page + CSS 选择器。调用方只列交互中应静止的区域，负责真实操作并等待业务完成。
// 用 JSHandle 持有采样器，不改页面全局变量。每帧重新查找，允许整块 DOM 被替换。
function startProbe({ anchors = {}, scrollers = {}, popup }) {
  const frames = [], start = performance.now();
  const rect = (el) => el && el.getClientRects().length ? el.getBoundingClientRect() : null;
  let raf;
  function sample() {
    const root = document.documentElement;
    const points = { window: [scrollX, scrollY] };
    for (const [name, selector] of Object.entries(anchors)) {
      const r = rect(document.querySelector(selector));
      points[name] = r && [r.x, r.y];
    }
    for (const [name, selector] of Object.entries(scrollers)) {
      const el = document.querySelector(selector);
      points[name + '.scroll'] = rect(el) && [el.scrollLeft, el.scrollTop];
    }
    const frame = { ms: Math.round(performance.now() - start), points, viewport: [root.clientWidth, root.clientHeight] };
    if (popup) {
      const menu = document.querySelector(popup), r = rect(menu);
      if (r) {
        frame.popup = [r.left, r.top, r.right, r.bottom];
        const x = r.left + r.width / 2;
        frame.reachable = [r.top + 5, r.bottom - 5].every((y) => menu.contains(document.elementFromPoint(x, y)));
        const item = menu.querySelector('[aria-selected="true"]');
        if (item) {
          const box = item.getBoundingClientRect();
          frame.selectedVisible = item.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        }
      }
    }
    frames.push(frame);
    raf = requestAnimationFrame(sample);
  }
  sample();
  return async () => {
    // 业务应答可能晚到，从应答后再等过渡结束与连续绘制。忽略常驻的无限动画。
    const ready = performance.now();
    let timeout = false, quiet = 0;
    do {
      await new Promise(requestAnimationFrame);
      if (performance.now() - ready > 1500) { timeout = true; break; }
      const moving = document.getAnimations().some((a) =>
        a.playState === 'running' && a.effect && a.effect.getComputedTiming().endTime < Infinity);
      quiet = moving ? 0 : quiet + 1;
    } while (quiet < 3 || performance.now() - ready < 80);
    cancelAnimationFrame(raf);
    return { frames, timeout };
  };
}

// 返回每个固定点相对点前的最大位移及发生帧。哪怕最后回到原位也要报告。
function analyzeFrames(frames, { tolerance = 2, popup } = {}) {
  const issues = [];
  for (const [name, from] of Object.entries(frames[0].points)) {
    let peak = tolerance, issue;
    for (const [i, f] of frames.entries()) {
      const to = f.points[name];
      if (!from || !to) { issue = name + ' 第 ' + i + ' 帧缺失'; break; }
      const delta = Math.max(Math.abs(to[0] - from[0]), Math.abs(to[1] - from[1]));
      if (delta > peak) {
        peak = delta;
        issue = name + ' 第 ' + i + ' 帧 (' + from + ')→(' + to + ')';
      }
    }
    if (issue) issues.push(issue);
  }
  if (popup) {
    const bad = frames.findIndex((f) => f.popup && (f.popup[0] < -1 || f.popup[1] < -1 ||
      f.popup[2] > f.viewport[0] + 1 || f.popup[3] > f.viewport[1] + 1));
    if (bad >= 0) issues.push('浮层第 ' + bad + ' 帧越界 (' + frames[bad].popup + ')，视口 ' + frames[bad].viewport);
    const last = frames[frames.length - 1];
    if (!last.reachable) issues.push('浮层未显示或上下边缘被遮挡');
    if (last.selectedVisible === false) issues.push('当前选中项不可见');
  }
  return issues;
}

async function probeInteraction(page, options, action) {
  const handle = await page.evaluateHandle(startProbe, options);
  let error;
  try { await action(); } catch (e) { error = String(e && e.message || e); }
  try {
    const { frames, timeout } = await handle.evaluate((finish) => finish());
    const issues = analyzeFrames(frames, options);
    if (error) issues.push(error);
    if (timeout) issues.push('动效超时或采样不足');
    return { frames, issues, error };
  } finally { await handle.dispose(); }
}

module.exports = { probeInteraction, analyzeFrames };
