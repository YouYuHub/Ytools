const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

// 提问弹窗作答草稿：关闭未提交时保留（选项/自定义/补充/附件），重开恢复；
// 确认发送后丢弃，三选确认点取消不丢；内存级（刷新清空），按会话+题目隔离。
const src = () => fs.readFileSync(path.join(__dirname, '../js/app/builtin.js'), 'utf8');

function harness() {
  const code = src();
  const dom = new JSDOM('<div id="askModal" class="hidden"><div id="askQuestions"></div></div><div id="chatInner"></div>');
  const { document } = dom.window;
  const askQuestions = document.querySelector('#askQuestions');
  const askModal = document.querySelector('#askModal');
  const chatInner = document.querySelector('#chatInner');
  const sent = [];
  const regens = [];
  const revoked = [];
  const state = { sessionId: 's1', pendingAskQuestions: null, pendingAskBlock: null, streaming: false, streamingSession: '' };
  const context = {
    document,
    Array, Number, JSON, Object, Math, String, RegExp,
    URL: {
      createObjectURL: () => 'blob:fake',
      revokeObjectURL: (u) => revoked.push(u),
    },
    state,
    el: (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    askQuestions, askModal, chatInner,
    askSubmit: { disabled: false },
    toast: () => {},
    clearNodesAfterAskBlock: () => {},
    App: {
      send: (payload) => sent.push(payload),
      confirmEditResend: (plan) => regens.push(plan),
      rebuildQnav: () => {},
    },
  };
  vm.createContext(context);
  vm.runInContext(code.slice(code.indexOf('function renderAskModal('), code.indexOf('function updateAskSubmitState(')), context);
  vm.runInContext(code.slice(code.indexOf('function updateAskSubmitState('), code.indexOf('function clearNodesAfterAskBlock(')), context);
  vm.runInContext(code.slice(code.indexOf('function handleAskSubmit('), code.indexOf('askSubmit.addEventListener')), context);
  vm.runInContext(code.slice(code.indexOf('function submitAskAnswer('), code.indexOf('// ---------- 导出')), context);
  return { dom, document, context, state, askQuestions, askModal, chatInner, sent, regens, revoked,
    open: (qs, block) => context.openAskModal(qs, block || null),
    close: () => context.closeAskModal(),
    draftSize: () => (askQuestions._askDrafts ? askQuestions._askDrafts.size : 0),
  };
}

const QS = [{ question: '选甲还是乙？', options: ['甲', '乙'] }, { question: '颜色？', options: ['红', '绿', '蓝'], multiple: true }];
const QS_OTHER = [{ question: '完全不同的问题？', options: ['A', 'B'] }];

function answerAll(h) {
  // 第1题点选甲，第2题多选红+蓝，第1题自定义留空，第2题自定义填了又被点选清空的场景略
  const items = h.askQuestions.querySelectorAll('.ask-question');
  items[0].querySelectorAll('.ask-option')[0].dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  const chips = items[1].querySelectorAll('.ask-option');
  chips[0].dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  chips[2].dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  items[0].querySelector('.ask-custom').value = '我自定义的答案';
  items[0].querySelector('.ask-custom').dispatchEvent(new h.dom.window.Event('input', { bubbles: true }));
  h.askQuestions.querySelector('.ask-supplement-input').value = '顺便更新文档';
}

function selectedTexts(item) {
  return Array.from(item.querySelectorAll('.ask-option.selected')).map((n) => n.textContent);
}

test('关闭未提交后重开：点选/自定义/补充全部恢复', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  h.open(QS);
  answerAll(h);
  h.close();
  assert.equal(h.draftSize(), 1);
  h.open(QS);
  const items = h.askQuestions.querySelectorAll('.ask-question');
  // 第1题：自定义输入优先，点选被清空（与提交口径一致）
  assert.deepEqual(selectedTexts(items[0]), []);
  assert.equal(items[0].querySelector('.ask-custom').value, '我自定义的答案');
  // 第2题：多选红+蓝恢复
  assert.deepEqual(selectedTexts(items[1]), ['红', '蓝']);
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '顺便更新文档');
  // 提交内容与恢复一致
  h.context.handleAskSubmit();
  assert.equal(h.sent.length, 1);
  assert.ok(h.sent[0].text.includes('答：我自定义的答案'));
  assert.ok(h.sent[0].text.includes('答：红、蓝'));
  assert.ok(h.sent[0].text.includes('【补充说明】\n顺便更新文档'));
});

test('不同题目不串草稿', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  h.open(QS);
  answerAll(h);
  h.close();
  h.open(QS_OTHER);
  const items = h.askQuestions.querySelectorAll('.ask-question');
  assert.deepEqual(selectedTexts(items[0]), []);
  assert.equal(items[0].querySelector('.ask-custom').value, '');
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '');
});

test('草稿按会话隔离', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  h.open(QS);
  answerAll(h);
  h.close();
  h.state.sessionId = 's2';
  h.open(QS);
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '');
  h.close();
  h.state.sessionId = 's1';
  h.open(QS);
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '顺便更新文档');
});

test('确认发送后草稿丢弃，重开为空', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  h.open(QS);
  answerAll(h);
  h.context.handleAskSubmit(); // chatInner 为空 → 直接发送分支
  assert.equal(h.sent.length, 1);
  assert.equal(h.draftSize(), 0);
  h.open(QS);
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '');
  assert.deepEqual(selectedTexts(h.askQuestions.querySelectorAll('.ask-question')[1]), []);
});

test('三选确认点取消不丢草稿，确认发送后丢弃', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  // 提问卡片位于第1轮，之后已有第2轮 → 三选确认分支
  const round1 = h.document.createElement('div');
  round1.setAttribute('data-round', '1');
  const card = h.document.createElement('div');
  card.className = 'ask-block';
  round1.appendChild(card);
  h.chatInner.appendChild(round1);
  const round2 = h.document.createElement('div');
  round2.setAttribute('data-round', '2');
  round2.innerHTML = '<div class="msg-user"><div class="msg-bubble">【回答模型提问】旧回答</div></div>';
  h.chatInner.appendChild(round2);
  h.open(QS, card);
  answerAll(h);
  h.context.handleAskSubmit();
  assert.equal(h.sent.length, 0);
  let backdrop = h.document.querySelector('.ask-answer-backdrop');
  assert.ok(backdrop);
  backdrop.querySelector('.ask-answer-cancel').dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  assert.equal(h.document.querySelector('.ask-answer-backdrop'), null);
  // 取消后草稿仍在，重开恢复
  h.open(QS, card);
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '顺便更新文档');
  // 再次提交并确认更新 → 发送且草稿丢弃
  h.context.handleAskSubmit();
  backdrop = h.document.querySelector('.ask-answer-backdrop');
  backdrop.querySelector('.ask-answer-update').dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  assert.equal(h.regens.length, 1);
  assert.equal(h.regens[0].mode, 'regen');
  assert.equal(h.draftSize(), 0);
  h.open(QS, card);
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '');
});

test('附件随草稿保留且预览链接不被释放', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  h.open(QS);
  h.askQuestions._askMedia.push({ kind: 'image', name: 'a.png', objUrl: 'blob:aaa', file: {} });
  h.askQuestions._askDocs.push({ name: 'd.pdf' });
  h.close();
  assert.deepEqual(h.revoked, [], '关闭存草稿不应释放预览链接');
  h.open(QS);
  assert.equal(h.askQuestions._askMedia.length, 1);
  assert.equal(h.askQuestions._askDocs.length, 1);
  assert.equal(h.askQuestions.querySelectorAll('.ask-attach-chip').length, 2);
  assert.equal(h.askQuestions.querySelector('.ask-attach-thumb').src, 'blob:aaa');
});

test('打开另一提问时先存当前草稿', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  h.open(QS);
  answerAll(h);
  h.open(QS_OTHER); // 未关闭直接切换
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '');
  h.open(QS);
  assert.equal(h.askQuestions.querySelector('.ask-supplement-input').value, '顺便更新文档');
});

test('草稿超量淘汰最旧且释放无引用预览', (t) => {
  const h = harness();
  t.after(() => h.dom.window.close());
  for (let i = 0; i < 25; i++) {
    const qs = [{ question: '第' + i + '题？', options: ['X'] }];
    h.open(qs);
    h.askQuestions._askMedia.push({ kind: 'image', name: 'm' + i + '.png', objUrl: 'blob:m' + i, file: {} });
    h.close();
  }
  assert.equal(h.draftSize(), 20);
  assert.ok(h.revoked.length >= 5, '淘汰应释放旧预览链接');
  assert.ok(h.revoked.includes('blob:m0'));
  // 最新草稿可用
  h.open([{ question: '第24题？', options: ['X'] }]);
  assert.equal(h.askQuestions._askMedia.length, 1);
});
