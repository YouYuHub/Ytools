const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

// 尾部恢复与轮底改动汇总块：汇总块是派生视图（无 data-history-index），
// 绝不能被当成实时尾部——否则每次滚动/聚焦刷新都会被拖到底部，还会与重建
// 块重复（游离旧块被 tailNodes 复活）。rememberTail 不收、restoreTail 不比
// 不搬；真移动发生后通知 roundDiff 按轮次重摆。
const src = () => fs.readFileSync(path.join(__dirname, '../js/app/history_scroll.js'), 'utf8');

function harness() {
  const code = src();
  const dom = new JSDOM('<div id="chatInner"></div>');
  const { document } = dom.window;
  const chatInner = document.querySelector('#chatInner');
  const calls = { syncGroups: 0, syncBlocks: 0, rebuildQnav: 0 };
  const context = {
    document,
    chatInner,
    tailNodes: new Set(),
    App: {
      state: { activeStream: null, sessionId: 's' },
      processGroups: { sync: () => { calls.syncGroups += 1; } },
      rebuildQnav: () => { calls.rebuildQnav += 1; },
      roundDiff: { syncBlocks: () => { calls.syncBlocks += 1; } },
    },
  };
  vm.createContext(context);
  vm.runInContext(code.slice(code.indexOf('function rememberTail('), code.indexOf('function revealTail(')), context);
  const mk = (cls, attrs) => {
    const n = document.createElement('div');
    n.className = cls;
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
    chatInner.appendChild(n);
    return n;
  };
  return { dom, document, context, chatInner, calls, mk,
    order: () => Array.from(chatInner.children).map((n) => n.className.split(' ')[0] + (n.getAttribute('data-round') || '')),
  };
}

function twoRounds(h) {
  h.mk('msg-user', { 'data-history-index': '0', 'data-round': '1' });
  h.mk('round-usage', { 'data-history-index': '1', 'data-round': '1' });
  const b1 = h.mk('round-diff-inline', { 'data-round': '1' });
  h.mk('msg-user', { 'data-history-index': '2', 'data-round': '2' });
  h.mk('round-usage', { 'data-history-index': '3', 'data-round': '2' });
  const b2 = h.mk('round-diff-inline', { 'data-round': '2' });
  return { b1, b2 };
}

test('rememberTail 只收真正实时节点，不收汇总块与派生头', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  twoRounds(h);
  const live = h.mk('msg', {});
  const foldHead = h.mk('round-fold-summary', {});
  h.context.rememberTail();
  const kept = Array.from(h.context.tailNodes);
  assert.ok(kept.includes(live), '直播容器应暂存');
  assert.equal(kept.filter((n) => n.classList.contains('round-diff-inline')).length, 0, '汇总块不得进 tailNodes');
  assert.ok(!kept.includes(foldHead), '折叠头不得进 tailNodes');
});

test('restoreTail 不搬动汇总块：顺序正确时零操作', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  twoRounds(h);
  const live = h.mk('msg', {});
  h.context.rememberTail();
  const before = h.order();
  const changed = h.context.restoreTail({ end: 4, records: { length: 4 } });
  assert.equal(changed, false);
  assert.deepEqual(h.order(), before);
  assert.equal(h.calls.syncBlocks, 0, '无搬动时不打扰 roundDiff');
  assert.equal(h.calls.syncGroups, 0);
});

test('restoreTail 搬动实时尾部后通知 roundDiff 重摆汇总块', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  twoRounds(h);
  const live = h.mk('msg', {});
  // 模拟错位：实时节点不在末尾（后缀失配）
  const stray = h.mk('round-usage', { 'data-history-index': '4', 'data-round': '3' });
  h.context.rememberTail();
  h.context.restoreTail({ end: 5, records: { length: 5 } });
  const kids = Array.from(h.chatInner.children);
  assert.equal(kids[kids.length - 1], live, '实时尾部应回到末尾');
  // 汇总块相对各自锚点不动（B1 仍紧跟第1轮用量行）
  const usage1 = h.chatInner.querySelector('.round-usage[data-round="1"]');
  assert.ok(usage1.nextElementSibling.classList.contains('round-diff-inline'));
  assert.equal(h.calls.syncBlocks, 1, '搬动后应通知重摆');
  assert.equal(stray.isConnected, true);
});

test('游离旧块不复活：tailNodes 里没有汇总块可补回', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  const { b1 } = twoRounds(h);
  h.context.rememberTail();
  // 模拟窗口重建：旧块随整段 DOM 销毁（游离引用若在 tailNodes 会被补回）
  b1.remove();
  h.context.restoreTail({ end: 4, records: { length: 4 } });
  assert.equal(h.chatInner.querySelectorAll('.round-diff-inline').length, 1, '只剩 B2，不复活 B1');
});
