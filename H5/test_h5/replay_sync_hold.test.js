const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');

// 回放窗口开关必须平衡 processGroups 的 hold/release：release 守卫曾误写
// App.releaseSync（恒为假），hold 自首次回放起永久泄漏，观察者驱动的同步
// 全部失效——工具结果到达不再触发折叠，只能等下次显式同步（新工具调用）。
function makeNode(tag, cls, text) {
  const node = {
    tagName: tag, className: cls || '', children: [], parentNode: null,
    dataset: {}, textContent: text || '', hidden: false,
    classList: null,
    appendChild(c) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = node; node.children.push(c); return c;
    },
    insertBefore(c, ref) {
      if (c.parentNode) c.parentNode.removeChild(c);
      c.parentNode = node;
      const at = ref ? node.children.indexOf(ref) : -1;
      if (at < 0) node.children.push(c); else node.children.splice(at, 0, c);
      return c;
    },
    removeChild(c) {
      const at = node.children.indexOf(c);
      if (at >= 0) node.children.splice(at, 1);
      c.parentNode = null; return c;
    },
    remove() { if (node.parentNode) node.parentNode.removeChild(node); },
    querySelector() { return null; },
    querySelectorAll() { return []; },
  };
  node.classList = {
    add: (...cs) => { node.className = Array.from(new Set((node.className + ' ' + cs.join(' ')).split(/\s+/).filter(Boolean))).join(' '); },
    remove: (...cs) => { node.className = node.className.split(/\s+/).filter(c => c && !cs.includes(c)).join(' '); },
    toggle: c => { node.classList.contains(c) ? node.classList.remove(c) : node.classList.add(c); },
    contains: c => node.className.split(/\s+/).includes(c),
  };
  return node;
}

function harness(services) {
  const source = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/stream_pipeline.ts'), 'utf8'));
  const start = source.indexOf('  function createStreamPipeline(');
  const end = source.indexOf('\n  App.createStreamPipeline =', start);
  const functionEnd = source.lastIndexOf('\n  }', end) + 4;
  const chatInner = makeNode('div', 'chat-inner');
  const msg = makeNode('div', 'msg');
  chatInner.appendChild(msg);
  const calls = { hold: 0, release: 0, sync: 0, fastForward: [] };
  const context = {
    state: { sessionId: 's' },
    chatInner,
    stickToBottom() {},
    setTimeout() { return 1; }, clearTimeout() {},
    Markdown: { render: text => '<p>' + text + '</p>' },
    el(tag, cls, text) { return makeNode(tag, cls, text); },
    FormatUtils: { prettyJson: v => JSON.stringify(v) },
    App: {
      rebuildQnav() {},
      setReplayFastForward(on) { calls.fastForward.push(on); },
      processGroups: {
        holdSync() { calls.hold += 1; },
        releaseSync() { calls.release += 1; },
        sync() { calls.sync += 1; },
        setTimestamp() {},
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(source.slice(start, functionEnd), context);
  const pipe = context.createStreamPipeline(msg, 's', { round: 2 }, services || {});
  return { pipe, calls, context };
}

test('回放开窗/关窗平衡 hold/release（release 守卫路径正确）', () => {
  const h = harness();
  h.pipe.setReplayWindow(true);
  assert.equal(h.calls.hold, 1);
  assert.equal(h.calls.release, 0);
  h.pipe.setReplayWindow(false);
  assert.equal(h.calls.hold, 1);
  assert.equal(h.calls.release, 1);
  assert.deepEqual(h.calls.fastForward, [true, false]);
});

test('关窗触发显式同步（回放内容一次落定，不等下次工具调用）', () => {
  const h = harness();
  h.pipe.setReplayWindow(true);
  h.pipe.setReplayWindow(false);
  assert.ok(h.calls.sync >= 1, '关窗后至少同步一次，应有 ' + h.calls.sync);
});

test('重复开窗不叠加 hold（守卫幂等）', () => {
  const h = harness();
  h.pipe.setReplayWindow(true);
  h.pipe.setReplayWindow(true);
  h.pipe.setReplayWindow(false);
  assert.equal(h.calls.hold, 1);
  assert.equal(h.calls.release, 1);
});

test('finalize 中途抛错仍释放 hold（finally 语义，不泄漏）', () => {
  const h = harness();
  h.context.App.rebuildQnav = () => { throw new Error('boom'); };
  h.pipe.setReplayWindow(true);
  assert.throws(() => h.pipe.setReplayWindow(false), /boom/);
  assert.equal(h.calls.release, 1);
  // 抛错点在显式同步之后：同步已跑过一次
  assert.equal(h.calls.sync, 1);
});
