const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');
const { JSDOM } = require('jsdom');

const source = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/chat.ts'), 'utf8'));
const sendSource = source.slice(
  source.indexOf('  async function send(direct'),
  source.indexOf('  // ---------- 暂停后继续')
);
const reattachSource = source.slice(
  source.indexOf('  async function reattachIfTaskRunning('),
  source.indexOf('  // 发送前的不确定态处理')
);
const stopSource = source.slice(
  source.indexOf('  async function requestStopRunningGeneration('),
  source.indexOf('  async function confirmEditResend(')
);
const detachSource = source.slice(
  source.indexOf('  function detachAttachedStream('),
  source.indexOf('  async function attachStreamSession(')
);
const composerSource = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/composer.ts'), 'utf8'));
const composerButtonsSource = composerSource.slice(
  composerSource.indexOf('  function refreshComposerButtons('),
  composerSource.indexOf('  // 单行视口高度')
);

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

async function until(predicate, message) {
  for (let i = 0; i < 100; i++) {
    if (predicate()) return;
    await new Promise(resolve => setTimeout(resolve, 0));
  }
  assert.fail(message || 'condition was not reached');
}

function setup(t) {
  const dom = new JSDOM('<div id="chat"></div><textarea></textarea>', { url: 'http://localhost/' });
  t.after(() => dom.window.close());
  const w = dom.window;
  const state = {
    sessionId: 's', streaming: false, streamingSession: null, activeStream: null,
    abort: null, pendingMedia: [], pendingDocs: [], pendingQuotes: [], selectedTools: new Set(),
    sessionDocs: [], sessionDrafts: {}, pendingQueue: [], manualCompactRunning: false,
    resumeAvailable: false, resumeSessionId: null,
  };
  const calls = { requests: [], opens: [], flushes: [], reattaches: [], ends: [], stops: 0, stopGate: deferred(), oldEndGate: deferred() };
  let taskSerial = 0, currentTask = null;
  const nodes = {};
  for (const name of ['scrollBottomBtn', 'sendBtn', 'voiceBtn', 'stopGroup', 'stopMenuBtn', 'queueMenu', 'resumeBtn']) {
    nodes[name] = w.document.createElement('div');
  }
  const context = {
    window: w, document: w.document, Event: w.Event, URL, AbortController, setTimeout, clearTimeout,
    state, chatInner: w.document.querySelector('#chat'), chatScroll: w.document.createElement('div'),
    input: w.document.querySelector('textarea'), composer: w.document.createElement('div'), ...nodes,
    requestAnimationFrame: () => 0, updateScrollBottomOffset() {},
    ensureSendable: async () => true,
    reconcileStreamInterruption: async () => {},
    scrollToBottom() {}, setEmpty() {}, toast() {},
    el(tag, cls, text) { const n = w.document.createElement(tag); n.className = cls || ''; n.textContent = text || ''; return n; },
    buildUserContent: text => text,
    QuoteUtils: { quotesForRequest: () => [] },
    SessionUtils: { sanitizeSessionId: sid => sid },
    createStreamPipeline(msg) {
      return {
        handle(evt) {
          const text = evt && (evt.content || (evt.data && evt.data.content));
          if (text) msg.textContent += text;
        },
        finish: () => ({ empty: false }),
      };
    },
    API: {
      async stopChat() { calls.stops++; await calls.stopGate.promise; },
      async streamStatus() { calls.reattaches.push('status'); return { running: true }; },
      chatStream(payload, handle, signal, options) {
        const request = { payload, handle, signal, options };
        calls.requests.push(request);
        if (options && options.onOpen) options.onOpen();
        return new Promise((resolve, reject) => {
          request.resolve = resolve;
          request.reject = reject;
          signal.addEventListener('abort', () => {
            const error = new Error('aborted'); error.name = 'AbortError'; reject(error);
          }, { once: true });
        });
      },
    },
    App: {
      state,
      ensureSessionId: () => 's',
      openConfirmDialog(options) { options.onConfirm(); },
      toast() {},
      taskStatus: {
        begin() { const h = { id: ++taskSerial, phase: 'connecting' }; currentTask = h; return h; },
        connected(h) { if (currentTask === h) h.phase = 'live'; },
        stopping() { if (currentTask) currentTask.phase = 'stopping'; return currentTask; },
        stopped(sid, h) { if (currentTask === h) h.phase = 'stopped'; },
        stopFailed(sid, h) { if (currentTask === h) h.phase = 'failed'; },
        async end(h, completed, error, detached) {
          calls.ends.push({ h, completed, error, detached });
          if (h.id === 1) await calls.oldEndGate.promise;
          if (currentTask === h && !detached) h.phase = completed ? 'done' : 'disconnected';
          return false;
        },
        isStopping: () => currentTask && currentTask.phase === 'stopping',
        isUncertain: () => false,
        refresh() {},
      },
      appendUserMessage(content) {
        const n = w.document.createElement('div'); n.className = 'msg msg-user'; n.textContent = content; return n;
      },
      upsertLocalSession() {}, updateExportButton() {}, refreshContextTokenStats() {},
      refreshSessionUsage: async () => true,
      clearContextStatsTimer() {}, scheduleContextTokenStatsRefresh() {},
      refreshAskBlockStates() {}, flushPendingMessages: sid => calls.flushes.push(sid),
      openSession: async sid => { calls.opens.push(sid); },
      rebuildQnav() {}, pauseAutoScroll() {}, autosize() {},
      processGroups: { sync() {} }, attachUserEditAction() {}, dropRoundRecords() {},
      getChatModelVision: () => true, setResumeAvailable() {},
    },
  };
  vm.createContext(context);
  vm.runInContext(reattachSource + '\n' + sendSource + '\n' + stopSource + '\n' + detachSource, context);
  vm.runInContext('(function(App) { "use strict";\n' + composerButtonsSource +
    '\nApp.refreshComposerButtons = refreshComposerButtons;\n})(App);', context);
  // Function declarations inside a vm script are globals; alias App.send just as the real module does.
  context.App.send = context.send;
  return { context, state, calls, nodes, w };
}

test('旧流延迟收尾不得清掉新编辑流、恢复旧气泡或退回听写按钮', async t => {
  const h = setup(t);
  const { context: c, state, calls } = h;
  const oldSend = c.send({ text: '编辑前原文' });
  await until(() => state.activeStream && calls.requests.length === 1, '旧流未开始');
  const oldStream = state.activeStream;
  // 模拟已经收到 round_started：旧轮有明确 data-round，供重发手术定位。
  oldStream.round = 1;
  oldStream.userNode.dataset.round = '1';
  oldStream.messageNode.dataset.round = '1';

  const stopping = c.requestStopRunningGeneration('s', false);
  await until(() => calls.stops === 1 && calls.ends.length === 1 && oldStream.stopConfirmed === true,
    '旧流未进入停止收尾');
  assert.equal(oldStream.detached, true);
  assert.equal(oldStream.completed, true);
  assert.equal(calls.requests[0].signal.aborted, true);

  calls.stopGate.resolve();
  assert.equal(await stopping, true, '后端确认停止后应放行编辑重发');
  const newSend = c.send({ text: '编辑后的新问题', targetRound: 1, _regenDropNode: oldStream.userNode });
  await until(() => calls.requests.length === 2 && state.activeStream && state.activeStream !== oldStream,
    '新编辑流未建立');
  const newStream = state.activeStream;
  const newTask = newStream.taskHandle;
  assert.equal(newStream.userNode.textContent, '编辑后的新问题');
  assert.equal(state.streaming, true);
  assert.equal(state.streamingSession, 's');

  // 关键竞态：新流已经开始，旧流才从 taskStatus.end / usage 等 await 中返回。
  calls.oldEndGate.resolve();
  await oldSend;
  assert.equal(state.activeStream, newStream, '旧 finally 不得摘掉新 activeStream');
  assert.equal(state.streaming, true, '旧 finally 不得清除新 streaming');
  assert.equal(state.streamingSession, 's');
  assert.ok(state.abort instanceof AbortController, '新 AbortController 仍应保留');
  assert.equal(calls.requests[1].signal.aborted, false);
  assert.equal(newStream.taskHandle, newTask);
  assert.notEqual(newTask.phase, 'stopped', '旧停止确认不得终止新任务行');
  assert.deepEqual(calls.reattaches, [], '主动停止的旧流不得自动重连');
  assert.deepEqual(calls.opens, [], '脱管旧流不得重载覆盖新流 DOM');
  assert.deepEqual(calls.flushes, [], '脱管旧流不得触发队列');

  const users = Array.from(h.w.document.querySelectorAll('#chat .msg-user')).map(n => n.textContent);
  assert.deepEqual(users, ['编辑后的新问题']);
  assert.equal(h.nodes.stopGroup.classList.contains('hidden'), false, '新任务运行时应显示暂停按钮组');
  assert.equal(h.nodes.voiceBtn.classList.contains('hidden'), true, '新任务运行时不得显示听写按钮');

  calls.requests[1].handle({ content: '新回复正在实时到达' });
  assert.match(newStream.messageNode.textContent, /新回复正在实时到达/);
  assert.equal(newStream.messageNode.parentNode, c.chatInner);

  // 正常收尾，避免测试遗留挂起 Promise。
  calls.requests[1].resolve({ completed: true });
  await newSend;
});
