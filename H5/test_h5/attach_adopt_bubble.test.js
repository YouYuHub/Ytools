const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');
const { JSDOM } = require('jsdom');

// 附接气泡复用决策回归：轮次精确匹配 → 文本全等（仅无轮次号）→
// 重连透传旧气泡（对象身份）→ 唯一游离直播气泡。未命中才新建。
const source = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/chat.ts'), 'utf8'));
const helper = source.slice(
  source.indexOf('  function pickAttachUserNode('),
  source.indexOf('  async function attachStreamSession(')
);

function setup() {
  const dom = new JSDOM('<div id="chatInner"></div>');
  const context = { Array, String, console };
  vm.createContext(context);
  vm.runInContext(helper, context);
  const inner = dom.window.document.getElementById('chatInner');
  function bubble(attrs, text) {
    const n = dom.window.document.createElement('div');
    n.className = 'msg msg-user';
    for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
    const b = dom.window.document.createElement('div');
    b.className = 'msg-bubble';
    b.textContent = text || 'hello';
    n.appendChild(b);
    inner.appendChild(n);
    return n;
  }
  return { inner, bubble, pick: context.pickAttachUserNode, document: dom.window.document };
}

test('轮次精确匹配命中历史气泡', () => {
  const h = setup();
  const tagged = h.bubble({ 'data-round': '7', 'data-history-index': '10' }, 'q7');
  h.bubble({ 'data-round': '6', 'data-history-index': '9' }, 'q6');
  assert.equal(h.pick(h.inner, { round: 7, userText: 'other' }), tagged);
});

test('无轮次号时回退文本全等', () => {
  const h = setup();
  const a = h.bubble({ 'data-history-index': '9' }, 'same');
  h.bubble({ 'data-history-index': '10' }, 'same');
  assert.equal(h.pick(h.inner, { round: null, userText: 'same' }), a);
});

test('有轮次号未命中时不回退文本（防误收养同文本旧轮）', () => {
  const h = setup();
  h.bubble({ 'data-round': '6', 'data-history-index': '9' }, 'same');
  assert.equal(h.pick(h.inner, { round: 7, userText: 'same' }), null);
});

test('兜底1：收养重连透传的未打标旧气泡（即使有两个游离节点）', () => {
  const h = setup();
  const live = h.bubble({}, 'multimodal + image thumb text');
  h.bubble({}, 'another orphan'); // 两个游离节点时兜底2放弃，只能靠对象身份
  const found = h.pick(h.inner, { round: 7, userText: 'different text', pendingAdoptUserNode: live });
  assert.equal(found, live);
});

test('兜底1：已打标异轮的透传节点不收养', () => {
  const h = setup();
  const other = h.bubble({ 'data-round': '6' }, 'q6');
  assert.equal(h.pick(h.inner, { round: 7, userText: 'q7', pendingAdoptUserNode: other }), null);
});

test('兜底2：唯一游离直播气泡被收养，嵌套引导气泡不算', () => {
  const h = setup();
  const live = h.bubble({}, 'main question');
  // 轮内引导气泡嵌在回复容器里：不计入顶层候选
  const msg = h.document.createElement('div');
  msg.className = 'msg';
  const steer = h.document.createElement('div');
  steer.className = 'msg msg-user';
  msg.appendChild(steer);
  h.inner.appendChild(msg);
  assert.equal(h.pick(h.inner, { round: 7, userText: 'main question' }), live);
});

test('兜底2：多个游离气泡时放弃（宁可重复不认领错轮）', () => {
  const h = setup();
  h.bubble({}, 'q-a');
  h.bubble({}, 'q-b');
  assert.equal(h.pick(h.inner, { round: 7, userText: 'q-a' }), null);
});

test('历史节点（有 history-index 但无轮次标）不被当作游离气泡', () => {
  const h = setup();
  h.bubble({ 'data-history-index': '9' }, 'q');
  assert.equal(h.pick(h.inner, { round: 7, userText: 'other' }), null);
});
