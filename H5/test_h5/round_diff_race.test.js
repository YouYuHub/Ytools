const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { JSDOM } = require('jsdom');

// 轮底汇总“有概率卡加载中”三竞态回归：
// 1. 请求飞行中块被重建（历史重绘/分页/去重）：结果不能丢，新块要渲染；
// 2. 缓存已就绪但 body 仍是占位态（加载中/失败）：命中缓存必须重建，不能跳过；
// 3. fileRoundDiff 同步抛错：守卫必须释放并显错，重试可恢复。
function harness() {
  const dom = new JSDOM(`<div id="chatInner">
      <div class="msg msg-user" data-round="1"><div class="msg-user-actions">
        <button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>
      </div></div>
      <div class="msg-assistant-body" data-round="1">a1</div>
      <div class="round-usage" data-round="1">u1</div>
    </div>`);
  const { document } = dom.window;
  const calls = { diff: 0 };
  let diffImpl = () => Promise.resolve({
    round: 1, stats: { files: 1, added: 2, removed: 1 },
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
  const window = {
    App,
    API: {
      fileRoundsTouched: () => Promise.resolve({ rounds: [{ round: 1, files: 1, changes: 2 }] }),
      fileRoundDiff: (sid, round) => { calls.diff += 1; return diffImpl(sid, round); },
    },
    FileHistorySync: { subscribe() {} },
    listeners: {},
    addEventListener(k, fn) { this.listeners[k] = fn; },
  };
  const sandbox = { window, document, console, setTimeout: (fn) => { fn(); return 1; } };
  sandbox.window.window = sandbox.window;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../js/app/round_diff.js'), 'utf8'), sandbox);
  document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
  const tick = () => new Promise((r) => setImmediate(r));
  return { dom, document, window, App, calls, tick,
    setDiffImpl: (fn) => { diffImpl = fn; },
    block: () => document.querySelector('.round-diff-inline[data-round="1"]'),
    bodyOf: (b) => b.querySelector('.round-diff-inline-body'),
    expand: (b) => { b.open = true; b.dispatchEvent(new dom.window.Event('toggle')); return b; },
  };
}

test('请求飞行中块被重建：结果落缓存并渲染到新块，不卡加载中', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  let resolveFetch;
  h.setDiffImpl(() => new Promise((res) => { resolveFetch = res; }));
  const oldBlock = h.expand(h.block());
  await h.tick();
  assert.match(h.bodyOf(oldBlock).textContent, /加载中/, '先显示加载中');
  // 模拟历史重绘移除旧块并重建（新块继承展开态）
  oldBlock.remove();
  h.App.roundDiff.syncBlocks();
  await h.tick();
  const newBlock = h.block();
  assert.ok(newBlock && newBlock !== oldBlock, '应重建出新块');
  assert.equal(newBlock.open, true, '新块继承展开态');
  // 旧请求此时才返回：必须落缓存并渲染到新块
  resolveFetch({ round: 1, stats: { files: 1, added: 2, removed: 1 },
    files: [{ key: 'k1', display_path: 'a.py', action: 'update', from_v: 0, diff: 'd', lines_added: 1, lines_removed: 1 }] });
  await h.tick(); await h.tick();
  assert.ok(!h.bodyOf(newBlock).querySelector('.round-diff-state'), '新块不应再是占位态');
  assert.match(h.bodyOf(newBlock).textContent, /files=1/, '新块应渲染出 diff 内容');
});

test('缓存就绪但 body 是占位态：命中缓存必须重建', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  const b = h.expand(h.block());
  await h.tick(); await h.tick();
  assert.match(h.bodyOf(b).textContent, /files=1/, '先正常渲染出内容');
  // 模拟卡住态：缓存还在，body 被重置为加载占位（旧代码命中缓存会跳过重建）
  h.bodyOf(b).innerHTML = '';
  const stub = h.document.createElement('div');
  stub.className = 'round-diff-state';
  stub.textContent = '加载中…';
  h.bodyOf(b).appendChild(stub);
  h.App.roundDiff.syncBlocks(); // 触发 ensureLoaded（缓存命中路径）
  await h.tick();
  assert.ok(!h.bodyOf(b).querySelector('.round-diff-state'), '占位应被真实内容替换');
  assert.match(h.bodyOf(b).textContent, /files=1/, '应渲染出缓存的 diff 内容');
});

test('fileRoundDiff 同步抛错：显错且守卫释放，重试可恢复', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  // jsdom 设置 open 会自动派发一次 toggle，手动 dispatch 又是一次；用开关保证
  // “重试之前一律同步抛错”，与派发次数无关，断言稳定。
  let allowSuccess = false;
  h.setDiffImpl(() => {
    if (!allowSuccess) throw new Error('sync boom');
    return Promise.resolve({ round: 1, stats: { files: 1, added: 1, removed: 0 },
      files: [{ key: 'k1', display_path: 'a.py', action: 'update', from_v: 0, diff: 'd', lines_added: 1, lines_removed: 0 }] });
  });
  const b = h.expand(h.block());
  await h.tick();
  const retry = h.bodyOf(b).querySelector('.round-diff-retry');
  assert.ok(retry, '同步抛错应显错并给出重试按钮');
  assert.match(h.bodyOf(b).textContent, /sync boom/, '应显示错误原因');
  allowSuccess = true;
  retry.click(); // 重试：守卫若未释放会 early-return，内容出不来
  await h.tick(); await h.tick();
  assert.ok(!h.bodyOf(b).querySelector('.round-diff-state'), '重试后不应再是占位态');
  assert.match(h.bodyOf(b).textContent, /files=1/, '重试后应渲染出内容');
});

test('同轮重复块：响应渲染到展开的块，不卡在用户眼前的块上', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  let resolveFetch;
  h.setDiffImpl(() => new Promise((res) => { resolveFetch = res; }));
  const live = h.block();
  h.expand(live);
  await h.tick();
  assert.match(h.bodyOf(live).textContent, /加载中/, '先显示加载中');
  // 模拟窗口恢复造成的同轮重复块：折叠的替身排在文档序首位（clone 无需监听器，只做 findBlock 诱饵）
  const decoy = live.cloneNode(true);
  live.parentNode.insertBefore(decoy, live);
  decoy.open = false;
  resolveFetch({ round: 1, stats: { files: 1, added: 2, removed: 1 },
    files: [{ key: 'k1', display_path: 'a.py', action: 'update', from_v: 0, diff: 'd', lines_added: 1, lines_removed: 1 }] });
  await h.tick(); await h.tick();
  assert.ok(!h.bodyOf(live).querySelector('.round-diff-state'), '展开的块不应卡加载中');
  assert.match(h.bodyOf(live).textContent, /files=1/, '展开的块应渲染出内容');
});

test('同轮重复块：请求失败时展开的块显错而不是静默卡住', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  h.setDiffImpl(() => Promise.reject(new Error('net down')));
  const live = h.block();
  h.expand(live);
  await h.tick();
  const decoy = live.cloneNode(true);
  live.parentNode.insertBefore(decoy, live);
  decoy.open = false;
  await h.tick(); await h.tick(); await h.tick();
  const retry = h.bodyOf(live).querySelector('.round-diff-retry');
  assert.ok(retry, '展开的块应显错并给出重试按钮');
  assert.match(h.bodyOf(live).textContent, /net down/, '应显示错误原因');
});

test('刷新恢复期会话未就绪：不发空会话请求，不污染缓存', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  h.App.state.sessionId = '';
  const live = h.block();
  h.expand(live);
  await h.tick(); await h.tick();
  assert.equal(h.calls.diff, 0, '空会话不应发请求');
  assert.match(h.bodyOf(live).textContent, /会话加载中/, '应显示会话加载中占位');
  // 会话就绪后重展正常加载
  h.App.state.sessionId = 's1';
  live.open = false;
  h.expand(live);
  await h.tick(); await h.tick();
  assert.equal(h.calls.diff, 1);
  assert.match(h.bodyOf(live).textContent, /files=1/);
});
