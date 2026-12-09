const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');

const source = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/chat.ts'), 'utf8'));
const helper = source.slice(
  source.indexOf('  async function reattachIfTaskRunning('),
  source.indexOf('  // 发送前的不确定态处理')
);

function setup(overrides) {
  const calls = { status: 0, attach: [], toasts: [] };
  const state = Object.assign({
    sessionId: 's', streaming: false, streamingSession: null,
  }, (overrides && overrides.state) || {});
  const statusImpl = (overrides && overrides.status) || (async () => ({ running: true }));
  const context = {
    state,
    API: {
      streamStatus: async (sid) => { calls.status++; assert.equal(sid, 's'); return statusImpl(); },
    },
    App: {
      toast: (text) => calls.toasts.push(text),
      attachStreamSession: async (sid, opts) => { calls.attach.push([sid, opts]); },
    },
  };
  vm.createContext(context);
  vm.runInContext(helper, context);
  return { context, calls, state };
}

test('正常完成/非监听流不触发重连、不查状态', async () => {
  const h = setup();
  const stream = { stopConfirmed: false };
  assert.equal(await h.context.reattachIfTaskRunning('s', stream, true, true), false);
  assert.equal(await h.context.reattachIfTaskRunning('s', stream, false, false), false);
  assert.equal(await h.context.reattachIfTaskRunning('s', null, false, true), false);
  assert.equal(h.calls.status, 0);
  assert.equal(h.calls.attach.length, 0);
});

test('用户主动停止后不重连', async () => {
  const h = setup();
  assert.equal(await h.context.reattachIfTaskRunning('s', { stopConfirmed: true }, false, true), false);
  assert.equal(h.calls.status, 0);
});

test('已切走会话不重连', async () => {
  const h = setup({ state: { sessionId: 'other' } });
  assert.equal(await h.context.reattachIfTaskRunning('s', {}, false, true), false);
  assert.equal(h.calls.status, 0);
});

test('后端空闲/不可达时不重连', async () => {
  const idle = setup({ status: async () => ({ running: false }) });
  assert.equal(await idle.context.reattachIfTaskRunning('s', {}, false, true), false);
  assert.equal(idle.calls.attach.length, 0);
  const down = setup({ status: async () => { throw new Error('down'); } });
  assert.equal(await down.context.reattachIfTaskRunning('s', {}, false, true), false);
  assert.equal(down.calls.attach.length, 0);
});

test('后端仍在跑时自动附接并提示', async () => {
  const h = setup();
  assert.equal(await h.context.reattachIfTaskRunning('s', {}, false, true), true);
  assert.deepEqual(h.calls.attach.map((c) => c[0]), ['s']);
  assert.equal(h.calls.toasts.length, 1);
  assert.match(h.calls.toasts[0], /自动重连/);
});

test('重连时透传旧提问气泡供附接收养', async () => {
  const h = setup();
  const userNode = { fake: 'bubble' };
  assert.equal(await h.context.reattachIfTaskRunning('s', { userNode }, false, true), true);
  assert.equal(h.calls.attach.length, 1);
  assert.equal(h.calls.attach[0][1].adoptUserNode, userNode);
});

test('查询期间已有新流则放弃重连（防双流）', async () => {
  const h = setup({
    status: async () => {
      // 模拟竞态：状态查询回来之前用户又发了一条（已有新流在跑）
      h.state.streaming = true;
      h.state.streamingSession = 's';
      return { running: true };
    },
  });
  assert.equal(await h.context.reattachIfTaskRunning('s', {}, false, true), false);
  assert.equal(h.calls.attach.length, 0);
});
