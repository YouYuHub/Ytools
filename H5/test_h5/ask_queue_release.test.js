const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');

// 切片 builtin.ts 的 closeAskModal（放弃回答补派发）
function setupClose() {
  const calls = [];
  const classes = new Set();
  const context = {
    state: { pendingAskQuestions: [{ question: 'q' }], pendingAskBlock: {} },
    askQuestions: { _askDisposed: false, _askMedia: [1], _askDocs: [2], _askPending: 1 },
    askModal: { setAttribute() {}, classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c) } },
    snapshotAskDraft() {},
    setTimeout: fn => { fn(); }, // 同步执行：断言派发被触发
    App: { flushPendingMessages: () => { calls.push('flush'); } },
  };
  vm.createContext(context);
  const src = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/builtin.ts'), 'utf8'));
  const start = src.indexOf('  function closeAskModal');
  const end = src.indexOf('  // 覆盖式重答');
  vm.runInContext(src.slice(start, end), context);
  return { context, calls, classes };
}

test('放弃关闭提问弹窗后补一次队列派发', () => {
  const { context, calls } = setupClose();
  context.closeAskModal();
  assert.equal(context.state.pendingAskQuestions, null);
  assert.deepEqual(calls, ['flush']);
});

test('提交回答路径跳过补派发（回答优先，其收尾链式派发）', () => {
  const { context, calls } = setupClose();
  context.closeAskModal(true);
  assert.deepEqual(calls, []);
});

test('源码：提交传true、X/背景点击包一层（防事件对象误作参数）', () => {
  const src = fs.readFileSync(path.join(__dirname, '../src/app/builtin.ts'), 'utf8');
  assert.match(src, /closeAskModal\(true\);\n    submitAskAnswer/);
  assert.match(src, /askModalClose"\)\.addEventListener\("click", function \(\) \{ closeAskModal\(\); \}\)/);
  assert.match(src, /askModalBackdrop"\)\.addEventListener\("click", function \(\) \{ closeAskModal\(\); \}\)/);
});

// 切片 composer.ts 的 renderPendingOutbox（抑制原因提示行）
function setupRender() {
  function node(tag, cls, text) {
    const n = { tag, cls, text: text || '', children: [], handlers: {},
      classList: { add() {}, remove() {}, toggle() {} },
      appendChild(c) { this.children.push(c); return c; },
      addEventListener(t, fn) { this.handlers[t] = fn; } };
    return n;
  }
  const pendingOutbox = { children: [], innerHTML: '',
    classList: { add() {}, remove() {}, toggle() {} },
    appendChild(c) { this.children.push(c); return c; } };
  const state = { sessionId: 's', pendingAskQuestions: null, steerMessage: null, pendingQueue: [], injectedPending: [] };
  const context = {
    state, pendingOutbox,
    composer: { classList: { add() {}, remove() {}, toggle() {} } },
    el: (t, c, x) => node(t, c, x),
    appendOutboxThumbs() {},
    toast() {},
    App: {},
  };
  vm.createContext(context);
  const src = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/composer.ts'), 'utf8'));
  const start = src.indexOf('  function renderPendingOutbox()');
  const end = src.indexOf('  function cancelPendingMessage(');
  vm.runInContext(src.slice(start, end), context);
  return { context, state, pendingOutbox };
}

function hintTexts(box) {
  return box.children.filter(c => c.cls === 'pending-outbox-hint').map(c => c.text);
}

test('有待回答提问且有暂存时显示抑制原因', () => {
  const { context, state, pendingOutbox } = setupRender();
  state.pendingAskQuestions = [{ question: 'q' }];
  state.pendingQueue.push({ id: 'm1', sessionId: 's', text: 'hello' });
  context.renderPendingOutbox();
  const hints = hintTexts(pendingOutbox);
  assert.equal(hints.length, 1);
  assert.match(hints[0], /暂停自动发送/);
});

test('无待回答提问时不显示抑制原因', () => {
  const { context, state, pendingOutbox } = setupRender();
  state.pendingQueue.push({ id: 'm1', sessionId: 's', text: 'hello' });
  context.renderPendingOutbox();
  assert.deepEqual(hintTexts(pendingOutbox), []);
});

test('有提问但无暂存条目时不显示（整个暂存区隐藏）', () => {
  const { context, state, pendingOutbox } = setupRender();
  state.pendingAskQuestions = [{ question: 'q' }];
  context.renderPendingOutbox();
  assert.deepEqual(hintTexts(pendingOutbox), []);
  assert.equal(pendingOutbox.children.length, 0);
});

test('编译后 CSS 包含提示行样式', () => {
  const css = fs.readFileSync(path.join(__dirname, '../css/main.css'), 'utf8');
  assert.match(css, /\.pending-outbox-hint/);
});
