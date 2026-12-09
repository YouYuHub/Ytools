const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

// 插入重编号回归：回答轮插入后，后续轮 data-round 整体 +1，汇总块闭包轮号、
// 缓存键、确认态若不同步，新编号 expand 会请求旧轮号（末轮每次插入都被平移，
// 受影响最明显），结果渲染到错轮或无处可去 → 卡“加载中”。
function harness(options) {
  const dom = new JSDOM(`<div id="chatInner">
      <div class="msg msg-user" data-round="1"><div class="msg-user-actions">
        <button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>
      </div></div>
      <div class="msg msg-user" data-round="2"><div class="msg-user-actions">
        <button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>
      </div></div>
      <div class="round-usage" data-round="2">u2</div>
    </div>`);
  const { document } = dom.window;
  const calls = { diff: 0, touched: 0 };
  let touchedRounds = [{ round: 1, files: 1, changes: 2 }, { round: 2, files: 1, changes: 2 }];
  const diffImpl = () => Promise.resolve({
    round: 2, stats: { files: 1, added: 2, removed: 1 },
    files: [{ key: 'k1', display_path: 'a.py', action: 'update', from_v: 0,
      diff: '@@ -1 +1 @@\n-x\n+y', lines_added: 1, lines_removed: 1 }],
  });
  const App = {
    el: (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    state: { sessionId: 's1' },
    messageDiff: {
      buildDiffView: (obj) => {
        const n = document.createElement('div');
        n.className = 'diff-view-stub';
        n.textContent = 'files=' + (obj.files || []).length;
        return n;
      },
    },
    toast() {},
  };
  const store = new Map();
  if (options && options.doneSeed) store.set('ytools.rounddiff.done.v1', options.doneSeed);
  const window = {
    App,
    API: {
      fileRoundsTouched: () => { calls.touched += 1; return Promise.resolve({ rounds: touchedRounds }); },
      fileRoundDiff: (sid, round) => { calls.diff += 1; return diffImpl(sid, round); },
    },
    FileHistorySync: { subscribe() {} },
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
    },
    listeners: {},
    addEventListener(k, fn) { this.listeners[k] = fn; },
  };
  const sandbox = { window, document, console, setTimeout: (fn) => { fn(); return 1; } };
  sandbox.window.window = sandbox.window;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../js/app/round_diff.js'), 'utf8'), sandbox);
  document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
  const tick = () => new Promise((r) => setImmediate(r));
  return { dom, document, window, App, calls, tick, store,
    setTouched: (rounds) => { touchedRounds = rounds; },
    block: (r) => document.querySelector('.round-diff-inline[data-round="' + r + '"]'),
    bodyOf: (b) => b.querySelector('.round-diff-inline-body'),
    expand: (b) => { b.open = true; b.dispatchEvent(new dom.window.Event('toggle')); return b; },
  };
}

test('插入重编后旧块清除、新触碰重建新编号块', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  assert.ok(h.block(2), '先建出第 2 轮块');
  // 模拟插入手术：DOM 锚点整体 +1（chat.ts 重编号循环），随后调重置
  h.document.querySelectorAll('[data-round]').forEach((n) => {
    if (n.classList.contains('round-diff-inline')) return; // 块随后由重置移除重建
    n.setAttribute('data-round', String(Number(n.getAttribute('data-round')) + 1));
  });
  h.setTouched([{ round: 1, files: 1, changes: 2 }, { round: 3, files: 1, changes: 2 }]);
  h.App.roundDiff.resetForRenumber(1);
  await h.tick(); await h.tick(); await h.tick();
  assert.equal(h.block(2), null, '旧编号块应被清除');
  assert.ok(h.block(3), '新编号块应按新触碰重建');
});

test('重编后旧世代飞行响应直接丢弃，不污染新编号缓存', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  const resolvers = [];
  h.window.API.fileRoundDiff = () => {
    h.calls.diff += 1;
    return new Promise((res) => { resolvers.push(res); });
  };
  h.expand(h.block(2)); // 请求#1（旧世代）
  await h.tick();
  // 请求飞行中发生插入重编（先重编 DOM 锚点，模拟 chat.ts 手术顺序）
  h.document.querySelectorAll('[data-round]').forEach((n) => {
    if (n.classList.contains('round-diff-inline')) return;
    n.setAttribute('data-round', String(Number(n.getAttribute('data-round')) + 1));
  });
  h.setTouched([{ round: 1, files: 1, changes: 2 }, { round: 3, files: 1, changes: 2 }]);
  h.App.roundDiff.resetForRenumber(1);
  await h.tick(); await h.tick(); await h.tick();
  assert.equal(resolvers.length, 2, '重建后新编号应发新请求');
  // 旧请求此时才返回：必须丢弃（不落缓存、不渲染）
  resolvers[0]({ round: 2, stats: { files: 1, added: 9, removed: 9 },
    files: [{ key: 'stale', display_path: 'stale.py', action: 'update', from_v: 0, diff: 'd', lines_added: 9, lines_removed: 9 }] });
  await h.tick(); await h.tick();
  // 新请求返回：正常渲染
  resolvers[1]({ round: 3, stats: { files: 1, added: 2, removed: 1 },
    files: [{ key: 'k1', display_path: 'a.py', action: 'update', from_v: 0, diff: 'd', lines_added: 1, lines_removed: 1 }] });
  await h.tick(); await h.tick();
  const b3 = h.block(3);
  assert.ok(b3, '应重建出第 3 轮块');
  assert.ok(!/stale/.test(h.bodyOf(b3).textContent), '旧世代数据不得渲染');
  assert.match(h.bodyOf(b3).textContent, /files=1/, '应渲染新一轮内容');
});

test('确认态随轮平移，不丢失', async () => {
  const h = harness({ doneSeed: JSON.stringify({
    's1:2': { changes: 2, filesCount: 1, files: ['k1'], done: ['k1'] },
  }) });
  await h.tick(); await h.tick();
  assert.equal(h.block(2), null, '已解决轮次初始即不建栏');
  h.App.roundDiff.resetForRenumber(1);
  const saved = JSON.parse(h.store.get('ytools.rounddiff.done.v1'));
  assert.ok(saved['s1:3'], '确认态应平移到新轮号');
  assert.deepEqual(saved['s1:3'].done, ['k1']);
  assert.equal(saved['s1:2'], undefined, '旧轮号条目应消失');
});

test('展开记忆随轮平移：重建后新编号块恢复展开', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  h.expand(h.block(2));
  await h.tick(); await h.tick();
  h.document.querySelectorAll('[data-round]').forEach((n) => {
    if (n.classList.contains('round-diff-inline')) return;
    n.setAttribute('data-round', String(Number(n.getAttribute('data-round')) + 1));
  });
  h.setTouched([{ round: 1, files: 1, changes: 2 }, { round: 3, files: 1, changes: 2 }]);
  h.App.roundDiff.resetForRenumber(1);
  await h.tick(); await h.tick(); await h.tick();
  const b3 = h.block(3);
  assert.ok(b3, '应重建出第 3 轮块');
  assert.equal(b3.open, true, '新编号块应恢复展开态');
  assert.match(h.bodyOf(b3).textContent, /files=1/, '重建后应加载新一轮内容');
});
