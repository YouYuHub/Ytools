const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

// 单轮保留/撤销：单文件按钮 + 整轮工具条 + 二次确认 + 已确认隐藏（持久化）。
const MH_DIFF = fs.readFileSync(path.join(__dirname, '../js/app/message_diff.js'), 'utf8');
const RD = fs.readFileSync(path.join(__dirname, '../js/app/round_diff.js'), 'utf8');
const DONE_KEY = 'ytools.rounddiff.done.v1';

function roundMarkup() {
  return `<div class="msg msg-user" data-round="1"><div class="msg-user-actions">` +
    `<button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>` +
    `</div></div><div class="msg-assistant-body" data-round="1">a1</div>` +
    `<div class="round-usage" data-round="1">u1</div>`;
}

function filesFixture() {
  return [
    { key: 'a.py', display_path: 'a.py', action: 'update', from_v: 3, to_v: 5,
      lines_added: 2, lines_removed: 1, diff: '@@ -1,2 +1,2 @@\n-x\n+y\n z' },
    { key: 'b.py', display_path: 'b.py', action: 'add', from_v: 0, to_v: 1,
      lines_added: 5, lines_removed: 0, diff: '@@ -0,0 +1,5 @@\n+a\n+b\n+c\n+d\n+e' },
  ];
}

function harness(options) {
  const o = options || {};
  const dom = new JSDOM(`<div id="chatInner">${roundMarkup()}</div>
    <div class="tool-modal hidden" id="roundDiffModal" aria-hidden="true">
      <div class="tool-modal-backdrop" id="roundDiffBackdrop"></div>
      <section class="tool-modal-dialog round-diff-dialog">
        <header class="tool-modal-head"><h2 id="roundDiffTitle"></h2>
          <button class="icon-btn" id="roundDiffClose"></button></header>
        <div class="round-diff-body" id="roundDiffBody"></div>
      </section>
    </div>`, { url: 'https://fixture.test/ui/' });
  const { document } = dom.window;
  const store = new Map();
  const calls = { keep: [], rollback: [], confirms: [], toasts: [], badge: 0 };
  // 模拟后端版本链：rollback 成功即追加一个新版本（落点本轮），触碰计数+1；
  // keep 只封版，不计入触碰。与真实后端语义一致。
  const server = { changes: 3 };
  let touchedOverride = null;
  let diffFiles = o.files || filesFixture();
  const state = { sessionId: 's1' };
  const App = {
    el: (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    state,
    toast: (m) => { calls.toasts.push(m); },
    fileHistory: o.noConfirm ? { refreshBadge() { calls.badge += 1; } } : {
      refreshBadge() { calls.badge += 1; },
      askConfirm: (msg, fn) => { calls.confirms.push(msg); if (o.autoConfirm !== false) fn(); },
    },
  };
  const fakeWindow = {
    App,
    API: {
      fileRoundsTouched: () => Promise.resolve({
        rounds: touchedOverride || [{ round: 1, files: 2, changes: server.changes }],
      }),
      fileRoundDiff: () => Promise.resolve({
        round: 1, stats: { files: diffFiles.length, added: 7, removed: 1 }, files: diffFiles,
      }),
      fileKeep: (sid, key) => {
        calls.keep.push([sid, key]);
        if (o.failKeep === key) return Promise.reject({ detail: '已封版锁定' });
        return Promise.resolve({ ok: true });
      },
      fileRollback: (sid, key, opts) => {
        calls.rollback.push([sid, key, opts]);
        server.changes += 1;
        return Promise.resolve(o.noVersionRound
          ? { ok: true, version: { v: 9 }, disk_removed: false }
          : { ok: true, version: { v: 9, round: 1 }, disk_removed: false });
      },
    },
    FileHistorySync: { subscribe() {}, markDirty() {} },
    localStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => { store.set(k, String(v)); },
      removeItem: (k) => { store.delete(k); },
    },
    addEventListener() {},
  };
  const sandbox = { window: fakeWindow, document, console, setTimeout, clearTimeout };
  sandbox.window.window = sandbox.window;
  vm.createContext(sandbox);
  vm.runInContext(MH_DIFF, sandbox);
  vm.runInContext(RD, sandbox);
  document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
  const tick = () => new Promise((r) => setImmediate(r));
  return {
    dom, document, App, calls, store, tick,
    setTouched: (rows) => { touchedOverride = rows; },
    block: () => document.querySelector('.round-diff-inline[data-round="1"]'),
    expand: async () => {
      const b = document.querySelector('.round-diff-inline[data-round="1"]');
      b.open = true;
      b.dispatchEvent(new dom.window.Event('toggle'));
      await tick(); await tick(); await tick();
      return b;
    },
    click: async (btn) => {
      btn.dispatchEvent(new dom.window.Event('click', { bubbles: true }));
      await tick(); await tick(); await tick(); await tick();
    },
    doneEntry: () => {
      const raw = store.get(DONE_KEY);
      return raw ? JSON.parse(raw)['s1:1'] : null;
    },
  };
}

function fileSection(h, key) {
  return h.document.querySelector(`.diff-file[data-key="${key}"]`);
}

test('单文件保留/撤销按钮渲染，from_v 缺失时撤销禁用', async () => {
  const h = harness({ files: [
    { key: 'a.py', display_path: 'a.py', action: 'update', from_v: 3, to_v: 5,
      lines_added: 1, lines_removed: 1, diff: '@@ -1 +1 @@\n-x\n+y' },
    { key: 'c.py', display_path: 'c.py', action: 'update', from_v: null, to_v: 2,
      lines_added: 1, lines_removed: 0, diff: '@@ -1 +1 @@\n+y' },
  ] });
  try {
    await h.tick(); await h.tick();
    const b = await h.expand();
    const btns = b.querySelectorAll('.round-diff-file-actions .round-diff-btn');
    assert.equal(btns.length, 4);
    const undoC = fileSection(h, 'c.py').querySelectorAll('.round-diff-btn')[1];
    assert.equal(undoC.disabled, true);
    assert.match(undoC.title, /无轮次起点版本/);
  } finally { h.dom.window.close(); }
});

test('保留单文件：二次确认→调接口→隐藏该文件→持久化', async () => {
  const h = harness();
  try {
    await h.tick(); await h.tick();
    const b = await h.expand();
    const keepA = fileSection(h, 'a.py').querySelectorAll('.round-diff-btn')[0];
    await h.click(keepA);
    assert.equal(h.calls.confirms.length, 1);
    assert.match(h.calls.confirms[0], /封版锁定/);
    assert.match(h.calls.confirms[0], /不可逆/);
    assert.deepEqual(h.calls.keep, [['s1', 'a.py']]);
    assert.equal(fileSection(h, 'a.py'), null);
    assert.ok(fileSection(h, 'b.py'));
    assert.deepEqual(h.doneEntry().done, ['a.py']);
    assert.match(h.calls.toasts.join('\n'), /已保留 a\.py/);
    assert.match(b.querySelector('.round-diff-inline-meta').textContent, /已处理 1\/2 个/);
  } finally { h.dom.window.close(); }
});

test('撤销单文件：按 from_v 回退，新建文件走删除分支文案', async () => {
  const h = harness();
  try {
    await h.tick(); await h.tick();
    await h.expand();
    const undoB = fileSection(h, 'b.py').querySelectorAll('.round-diff-btn')[1];
    await h.click(undoB);
    assert.match(h.calls.confirms[0], /恢复为未创建状态/);
    assert.match(h.calls.confirms[0], /磁盘文件将被删除/);
    assert.equal(h.calls.rollback.length, 1);
    assert.equal(h.calls.rollback[0][0], 's1');
    assert.equal(h.calls.rollback[0][1], 'b.py');
    assert.equal(h.calls.rollback[0][2].to_version, 0);
    assert.equal(fileSection(h, 'b.py'), null);
    assert.match(h.calls.toasts.join('\n'), /已撤销 b\.py/);
  } finally { h.dom.window.close(); }
});

test('取消确认则不调用接口、不隐藏', async () => {
  const h = harness({ autoConfirm: false });
  try {
    await h.tick(); await h.tick();
    await h.expand();
    const keepA = fileSection(h, 'a.py').querySelectorAll('.round-diff-btn')[0];
    await h.click(keepA);
    assert.equal(h.calls.confirms.length, 1);
    assert.deepEqual(h.calls.keep, []);
    assert.ok(fileSection(h, 'a.py'));
  } finally { h.dom.window.close(); }
});

test('保留整轮：逐个调用→整栏撤掉→改动按钮隐藏', async () => {
  const h = harness();
  try {
    await h.tick(); await h.tick();
    const b = await h.expand();
    const keepAll = b.querySelector('.round-diff-round-actions .round-diff-btn');
    await h.click(keepAll);
    assert.match(h.calls.confirms[0], /全部 2 个文件/);
    assert.deepEqual(h.calls.keep, [['s1', 'a.py'], ['s1', 'b.py']]);
    assert.equal(h.document.querySelector('.round-diff-inline[data-round="1"]'), null);
    const btn = h.document.querySelector('.msg-user-diff-btn');
    assert.ok(btn.classList.contains('hidden'));
    assert.match(h.calls.toasts.join('\n'), /成功 2 个/);
  } finally { h.dom.window.close(); }
});

test('部分失败：失败文件保留并提示，其余隐藏', async () => {
  const h = harness({ failKeep: 'b.py' });
  try {
    await h.tick(); await h.tick();
    const b = await h.expand();
    const keepAll = b.querySelector('.round-diff-round-actions .round-diff-btn');
    await h.click(keepAll);
    assert.equal(h.calls.keep.length, 2);
    assert.equal(fileSection(h, 'a.py'), null);
    assert.ok(fileSection(h, 'b.py'));
    assert.ok(h.document.querySelector('.round-diff-inline[data-round="1"]'));
    assert.match(h.calls.toasts.join('\n'), /成功 1 个/);
    assert.match(h.calls.toasts.join('\n'), /失败 1 个/);
    assert.match(h.calls.toasts.join('\n'), /b\.py/);
  } finally { h.dom.window.close(); }
});

test('整轮确认后重建不再建栏；轮内新增改动则重置重审', async () => {
  const h = harness();
  try {
    await h.tick(); await h.tick();
    const b = await h.expand();
    await h.click(b.querySelector('.round-diff-round-actions .round-diff-btn'));
    assert.equal(h.document.querySelector('.round-diff-inline[data-round="1"]'), null);
    // 模拟窗口重建：清空重渲染同轮节点后同步
    h.document.getElementById('chatInner').innerHTML =
      `<div class="msg msg-user" data-round="1"><div class="msg-user-actions">` +
      `<button class="msg-user-action-btn msg-user-diff-btn" type="button">改动</button>` +
      `</div></div><div class="msg-assistant-body" data-round="1">a1</div>` +
      `<div class="round-usage" data-round="1">u1</div>`;
    h.App.roundDiff.updateButtons();
    assert.equal(h.document.querySelector('.round-diff-inline[data-round="1"]'), null);
    assert.ok(h.document.querySelector('.msg-user-diff-btn').classList.contains('hidden'));
    // 轮内新增改动（changes 3→4）：重置，已确认失效重审
    h.setTouched([{ round: 1, files: 2, changes: 4 }]);
    h.App.roundDiff.refresh();
    await h.tick(); await h.tick(); await h.tick();
    const b2 = h.document.querySelector('.round-diff-inline[data-round="1"]');
    assert.ok(b2, '新增改动后应重建栏');
    b2.open = true;
    b2.dispatchEvent(new h.dom.window.Event('toggle'));
    await h.tick(); await h.tick(); await h.tick();
    assert.ok(fileSection(h, 'a.py'), '重置后 a.py 应重新出现');
    assert.ok(fileSection(h, 'b.py'), '重置后 b.py 应重新出现');
  } finally { h.dom.window.close(); }
});

test('弹窗内同样可操作；整轮完成自动关闭', async () => {
  const h = harness();
  try {
    await h.tick(); await h.tick();
    h.App.roundDiff.open(1);
    await h.tick(); await h.tick(); await h.tick();
    const modal = h.document.getElementById('roundDiffModal');
    assert.ok(!modal.classList.contains('hidden'));
    assert.equal(modal.querySelectorAll('.diff-file').length, 2);
    assert.ok(modal.querySelector('.round-diff-round-actions'));
    const undoAll = modal.querySelectorAll('.round-diff-round-actions .round-diff-btn')[1];
    await h.click(undoAll);
    assert.equal(h.calls.rollback.length, 2);
    assert.ok(modal.classList.contains('hidden'));
    assert.equal(h.document.querySelector('.round-diff-inline[data-round="1"]'), null);
  } finally { h.dom.window.close(); }
});

test('确认组件缺失时中止操作并提示', async () => {
  const h = harness({ noConfirm: true });
  try {
    await h.tick(); await h.tick();
    await h.expand();
    const keepA = fileSection(h, 'a.py').querySelectorAll('.round-diff-btn')[0];
    await h.click(keepA);
    assert.deepEqual(h.calls.keep, []);
    assert.ok(fileSection(h, 'a.py'));
    assert.match(h.calls.toasts.join('\n'), /确认组件缺失/);
  } finally { h.dom.window.close(); }
});

test('undo 响应缺版本号时盲对齐，已确认不翻出', async () => {
  const h = harness({ noVersionRound: true });
  try {
    await h.tick(); await h.tick();
    const b = await h.expand();
    const undoAll = b.querySelectorAll('.round-diff-round-actions .round-diff-btn')[1];
    await h.click(undoAll);
    assert.equal(h.calls.rollback.length, 2);
    await h.tick(); await h.tick(); await h.tick();
    assert.equal(h.document.querySelector('.round-diff-inline[data-round="1"]'), null);
  } finally { h.dom.window.close(); }
});
