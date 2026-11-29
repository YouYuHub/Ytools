const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

// 历史渲染收尾必须同步轮底汇总块：逐气泡同步只覆盖到“上一个”用户节点，
// 本次渲染的最后一轮（块建在用户气泡后、正文/用量在其后追加）若无后续气泡
// 触发，会永远卡在轮中；回灌段在离屏 fragment 里构建，插入前同步看不到新
// 节点。窗口重建后静默期无其它触发器（聚焦/工具结果才会补），必须收尾补一次。
const MH = fs.readFileSync(path.join(__dirname, '../js/app/messages_history.js'), 'utf8');
const RD = fs.readFileSync(path.join(__dirname, '../js/app/round_diff.js'), 'utf8');

function setup(touchedRounds) {
  const dom = new JSDOM('<div id="scroll"><div id="chatInner"></div></div>',
    { url: 'https://fixture.test/ui/', runScripts: 'outside-only', pretendToBeVisual: true });
  const w = dom.window;
  const doc = w.document;
  w.Markdown = { render: t => '<p>' + t + '</p>' };
  w.FormatUtils = {
    fmtTime: () => '10:00',
    roundSummaryText: () => 'usage',
    prettyJson: v => JSON.stringify(v),
  };
  w.API = { fileRoundsTouched: async () => ({ rounds: touchedRounds }) };
  w.App = {
    state: { sessionId: 's' },
    chatInner: doc.querySelector('#chatInner'),
    chatScroll: doc.querySelector('#scroll'),
    scrollToBottom() {},
    el(tag, cls, text) {
      const n = doc.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    // 等同真实 appendUserMessage 对 roundDiff 的触发（建泡即同步一次）
    appendUserMessage(content, ts, sid, docs, container, round) {
      const msg = doc.createElement('div');
      msg.className = 'msg msg-user';
      const bubble = doc.createElement('div');
      bubble.className = 'msg-bubble';
      bubble.textContent = String(content);
      msg.appendChild(bubble);
      if (round != null) {
        msg.dataset.round = String(round);
        msg._editData = { content, round };
        if (w.App.roundDiff) w.App.roundDiff.updateButtons();
      }
      (container || w.App.chatInner).appendChild(msg);
      return msg;
    },
    highlightCodeBlocks() {},
    refreshAskBlockStates() {},
    rebuildQnav() {},
    updateCodeblockCopyButtons() {},
    messageDiff: { buildDiffView() { return doc.createElement('div'); } },
    processGroups: { indexRecords() {}, tagRecord() {}, sync() {}, setTimestamp() {} },
  };
  w.eval(MH);
  w.eval(RD);
  return { w, doc, dom };
}

function recs(nRounds) {
  const out = [];
  for (let r = 1; r <= nRounds; r++) {
    out.push({ kind: 'user', round: r, content: 'q' + r });
    out.push({ kind: 'assistant', round: r, content: 'a' + r });
    out.push({ kind: 'usage', round: r, usage: {}, model: 'm' });
  }
  return out;
}

function lastRoundNode(chat, round) {
  const kids = Array.from(chat.children).filter(n =>
    n.getAttribute && n.getAttribute('data-round') === String(round) &&
    !n.classList.contains('round-diff-inline'));
  return kids[kids.length - 1];
}

const tick = (ms = 30) => new Promise(r => setTimeout(r, ms));

test('窗口重建后末轮汇总块落在轮底（收尾同步补齐）', async (t) => {
  const h = setup([1, 2].map(r => ({ round: r, files: 1, changes: 1 })));
  try {
    const records = recs(2);
    h.w.App.renderRecords(records, { historyIndex: 0, noScroll: true });
    await tick(); // 首轮：触碰缓存落定
    // 模拟切走再切回的窗口重建：清空重渲染（此时缓存已命中）
    h.w.App.chatInner.replaceChildren();
    h.w.App.renderRecords(records, { historyIndex: 0, noScroll: true });
    await tick();
    const chat = h.w.App.chatInner;
    const b2 = chat.querySelector('.round-diff-inline[data-round="2"]');
    assert.ok(b2, '第2轮应有汇总块');
    assert.equal(b2.previousElementSibling, lastRoundNode(chat, 2),
      '末轮块应紧跟本轮最后节点之后（而非卡在用户气泡后）');
  } finally { h.dom.window.close(); }
});

test('回灌更早分段后新轮次补建汇总块', async (t) => {
  // 45 轮 135 条 > 120：首屏只画末尾 120 条，start>0，可回灌
  const touched = [];
  for (let r = 1; r <= 45; r++) touched.push({ round: r, files: 1, changes: 1 });
  const h = setup(touched);
  try {
    h.w.App.renderRecords(recs(45), { noScroll: true });
    await tick();
    assert.ok(h.w.App.loadOlderState.start > 0, '首屏应留出更早区间');
    await h.w.App.runOlderBatch();
    await tick();
    const chat = h.w.App.chatInner;
    const b1 = chat.querySelector('.round-diff-inline[data-round="1"]');
    assert.ok(b1, '回灌后第1轮应有汇总块');
    assert.equal(b1.previousElementSibling, lastRoundNode(chat, 1),
      '回灌轮块应紧跟本轮最后节点之后');
  } finally { h.dom.window.close(); }
});
