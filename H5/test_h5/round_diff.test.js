const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');
const { JSDOM } = require('jsdom');

// 轮次汇总 diff：按钮显隐（无改动隐藏）+ 只读弹窗渲染。
function harness() {
  const dom = new JSDOM(`<div id="chatInner">
      <div class="msg msg-user" data-round="1"><div class="msg-user-actions">
        <button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>
      </div></div>
      <div class="msg msg-user" data-round="2"><div class="msg-user-actions">
        <button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>
      </div></div>
    </div>
    <div class="tool-modal hidden" id="roundDiffModal" aria-hidden="true">
      <div class="tool-modal-backdrop" id="roundDiffBackdrop"></div>
      <section class="tool-modal-dialog round-diff-dialog">
        <header class="tool-modal-head"><h2 id="roundDiffTitle"></h2>
          <button class="icon-btn" id="roundDiffClose"></button></header>
        <div class="round-diff-body" id="roundDiffBody"></div>
      </section>
    </div>`);
  const { document } = dom.window;
  const calls = { touched: 0, diff: [] };
  const built = [];
  const state = { sessionId: 's1' };
  const App = {
    el: (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    state,
    messageDiff: {
      buildDiffView: (obj) => {
        built.push(obj);
        const n = document.createElement('div');
        n.className = 'diff-view-stub';
        n.textContent = 'files=' + (obj.files || []).length;
        return n;
      },
    },
  };
  let dirtyCb = null;
  const window = {
    App,
    API: {
      fileRoundsTouched: (sid) => {
        calls.touched += 1;
        return Promise.resolve({ rounds: [{ round: 1, files: 2, changes: 3 }] });
      },
      fileRoundDiff: (sid, round) => {
        calls.diff.push([sid, round]);
        return Promise.resolve({
          round, stats: { files: 1, added: 2, removed: 1 },
          files: [{ display_path: 'a.py', action: 'update', diff: '@@ -1 +1 @@\n-x\n+y', lines_added: 1, lines_removed: 1 }],
        });
      },
    },
    FileHistorySync: { subscribe: (fn) => { dirtyCb = fn; } },
    listeners: {},
    addEventListener(k, fn) { this.listeners[k] = fn; },
  };
  const sandbox = { window, document, console };
  sandbox.window.window = sandbox.window;
  vm.createContext(sandbox);
  vm.runInContext(
    fs.readFileSync(path.join(__dirname, '../js/app/round_diff.js'), 'utf8'), sandbox);
  document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
  const tick = () => new Promise((r) => setImmediate(r));
  return { dom, document, window, App, state, calls, built,
    get dirtyCb() { return dirtyCb; }, tick,
    modal: () => document.getElementById('roundDiffModal'),
    btn: (round) => document.querySelector('.msg-user[data-round="' + round + '"] .msg-user-diff-btn'),
  };
}

test('会话打开拉取触碰摘要：仅有改动的轮次显示按钮', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  assert.equal(h.calls.touched, 1);
  assert.equal(h.btn(1).classList.contains('hidden'), false);
  assert.match(h.btn(1).title, /查看本轮文件改动/);
  assert.match(h.btn(1).title, /2 个文件/);
  assert.equal(h.btn(2).classList.contains('hidden'), true);
});

test('脏标记订阅已接线，强制刷新重新拉取', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  assert.equal(typeof h.dirtyCb, 'function');
  const before = h.calls.touched;
  h.App.roundDiff.refresh();
  await h.tick(); await h.tick();
  assert.equal(h.calls.touched, before + 1);
});

test('会话切换清空缓存隐藏按钮并重新拉取', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  assert.equal(h.btn(1).classList.contains('hidden'), false);
  h.state.sessionId = 's2';
  h.App.roundDiff.noteSessionChanged();
  assert.equal(h.btn(1).classList.contains('hidden'), true);
  await h.tick(); await h.tick();
  assert.ok(h.calls.touched >= 2);
});

test('打开弹窗渲染文件 diff 并显示统计', async () => {
  const h = harness();
  h.App.roundDiff.open(1);
  assert.equal(h.modal().classList.contains('hidden'), false);
  assert.equal(h.document.getElementById('roundDiffTitle').textContent, '本轮文件改动');
  await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1]]);
  assert.equal(h.built.length, 1);
  assert.equal(h.built[0].files.length, 1);
  assert.match(h.document.getElementById('roundDiffBody').textContent, /1 个文件/);
});

test('空轮显示空态，失败显示错误态', async () => {
  const h = harness();
  h.window.API.fileRoundDiff = () => Promise.resolve({ round: 2, files: [], stats: {} });
  h.App.roundDiff.open(2);
  await h.tick(); await h.tick();
  assert.match(h.document.getElementById('roundDiffBody').textContent, /无文件改动/);
  h.window.API.fileRoundDiff = () => Promise.reject(new Error('boom'));
  h.App.roundDiff.open(2);
  await h.tick(); await h.tick();
  assert.match(h.document.getElementById('roundDiffBody').textContent, /加载失败/);
});

test('非法轮次不打开弹窗', () => {
  const h = harness();
  h.App.roundDiff.open(0);
  h.App.roundDiff.open('x');
  assert.equal(h.modal().classList.contains('hidden'), true);
  assert.deepEqual(h.calls.diff, []);
});

test('关闭/背景点击/ESC 关闭弹窗并清空内容', async () => {
  const h = harness();
  h.App.roundDiff.open(1);
  await h.tick(); await h.tick();
  assert.ok(h.document.getElementById('roundDiffBody').textContent.length > 0);
  h.document.getElementById('roundDiffBackdrop').dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  assert.equal(h.modal().classList.contains('hidden'), true);
  assert.equal(h.document.getElementById('roundDiffBody').textContent, '');
  h.App.roundDiff.open(1);
  h.document.dispatchEvent(new h.dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  assert.equal(h.modal().classList.contains('hidden'), true);
});

// 操作栏按钮挂载：messages_edit.ts 源码切片（attachUserEditAction + 图标常量）。
function editHarness() {
  const source = stripTypeScriptTypes(
    fs.readFileSync(path.join(__dirname, '../src/app/messages_edit.ts'), 'utf8'));
  const start = source.indexOf('  const EDIT_COPY_ICON');
  const endAnchor = source.indexOf('\n  // 从历史 content 部件提取附件项', start);
  const functionEnd = source.lastIndexOf('\n  }', endAnchor) + 4;
  const dom = new JSDOM('<div id="chatInner"></div>');
  const { document } = dom.window;
  const opened = [];
  const updated = [];
  const context = {
    document,
    window: {},
    el: (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    App: {
      toast() {},
      roundDiff: {
        open: (r) => opened.push(r),
        updateButtons: () => updated.push(1),
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(source.slice(start, functionEnd), context);
  return { dom, document, context, opened, updated };
}

test('用户消息操作栏挂载改动按钮：默认隐藏，点击按轮次打开', () => {
  const h = editHarness();
  const msg = h.document.createElement('div');
  msg.className = 'msg msg-user';
  msg.dataset.round = '3';
  h.context.attachUserEditAction(msg);
  const btn = msg.querySelector('.msg-user-diff-btn');
  assert.ok(btn);
  assert.equal(btn.classList.contains('hidden'), true);
  assert.equal(h.updated.length, 1);
  btn.dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  assert.deepEqual(h.opened, ['3']);
});
