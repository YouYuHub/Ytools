const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');
const { JSDOM } = require('jsdom');

// 轮底内联汇总块（VSCode 风格）：轮底位置/懒加载/缓存/直播跟进/定位/清理。
function harness(touchedRounds) {
  const dom = new JSDOM(`<div id="chatInner">
      <div class="msg msg-user" data-round="1"><div class="msg-user-actions">
        <button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>
      </div></div>
      <div class="msg-assistant-body" data-round="1">a1</div>
      <div class="round-usage" data-round="1">u1</div>
      <div class="msg msg-user" data-round="2"><div class="msg-user-actions">
        <button class="msg-user-action-btn msg-user-diff-btn hidden" type="button">改动</button>
      </div></div>
      <div class="msg-assistant-body" data-round="2">a2</div>
      <div class="round-usage" data-round="2">u2</div>
      <div class="msg" data-round="3">live</div>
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
  const timers = [];
  const state = { sessionId: 's1' };
  let touchedData = touchedRounds !== undefined ? touchedRounds
    : [{ round: 1, files: 2, changes: 3 }, { round: 3, files: 1, changes: 1 }];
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
  const window = {
    App,
    API: {
      fileRoundsTouched: (sid) => {
        calls.touched += 1;
        return Promise.resolve({ rounds: touchedData });
      },
      fileRoundDiff: (sid, round) => {
        calls.diff.push([sid, round]);
        return Promise.resolve({
          round, stats: { files: 1, added: 2, removed: 1 },
          files: [{ display_path: 'a.py', action: 'update', diff: '@@ -1 +1 @@\n-x\n+y', lines_added: 1, lines_removed: 1 }],
        });
      },
    },
    FileHistorySync: { subscribe() {} },
    listeners: {},
    addEventListener(k, fn) { this.listeners[k] = fn; },
  };
  const sandbox = {
    window, document, console,
    setTimeout: (fn) => { timers.push(fn); return timers.length; },
  };
  sandbox.window.window = sandbox.window;
  vm.createContext(sandbox);
  vm.runInContext(
    fs.readFileSync(path.join(__dirname, '../js/app/round_diff.js'), 'utf8'), sandbox);
  document.dispatchEvent(new dom.window.Event('DOMContentLoaded'));
  const tick = () => new Promise((r) => setImmediate(r));
  return { dom, document, window, App, state, calls, built, timers, tick,
    setTouched: (rows) => { touchedData = rows; },
    block: (round) => document.querySelector('.round-diff-inline[data-round="' + round + '"]'),
    expand: (round) => {
      const b = document.querySelector('.round-diff-inline[data-round="' + round + '"]');
      b.open = true;
      b.dispatchEvent(new dom.window.Event('toggle'));
      return b;
    },
    modal: () => document.getElementById('roundDiffModal'),
  };
}

test('有改动的轮次在轮底生成汇总块，默认折叠且不请求内容', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  const b1 = h.block(1);
  assert.ok(b1);
  assert.equal(b1.tagName.toLowerCase(), 'details');
  assert.equal(b1.getAttribute('data-round'), '1');
  // 位置：用量行之后、下一轮用户气泡之前
  assert.ok(b1.previousElementSibling.classList.contains('round-usage'));
  assert.equal(b1.previousElementSibling.getAttribute('data-round'), '1');
  assert.ok(b1.nextElementSibling.classList.contains('msg-user'));
  assert.match(b1.querySelector('.round-diff-inline-meta').textContent, /2 个文件/);
  assert.match(b1.querySelector('.round-diff-inline-meta').textContent, /3 次修改/);
  assert.equal(b1.querySelector('.round-diff-inline-title').textContent, '文件变更');
  assert.equal(b1.open, false);
  // 无改动轮次无块；直播轮（msg 容器）在容器之后建块
  assert.equal(h.block(2), null);
  const b3 = h.block(3);
  assert.ok(b3);
  assert.equal(b3.previousElementSibling.getAttribute('data-round'), '3');
  assert.ok(b3.previousElementSibling.classList.contains('msg'));
  // 默认折叠：未请求任何 round_diff 内容
  assert.deepEqual(h.calls.diff, []);
});

test('展开懒加载一次内容并更新头部，收起再展开命中缓存', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  const b1 = h.expand(1);
  await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1]]);
  assert.equal(h.built.length, 1);
  assert.equal(h.built[0].files.length, 1);
  assert.match(b1.querySelector('.round-diff-inline-meta').textContent, /1 个文件（\+2 \/ -1）/);
  // 收起再展开：缓存命中，不二次请求
  b1.open = false;
  b1.dispatchEvent(new h.dom.window.Event('toggle'));
  h.expand(1);
  await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1]]);
  assert.equal(h.built.length, 1); // 已渲染过：跳过视图重建（只刷头）
});

test('直播追加工具后展开中的块自动刷新内容', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  h.expand(1);
  await h.tick(); await h.tick();
  assert.equal(h.calls.diff.length, 1);
  // changes 3 → 5：刷新后展开中的块重拉
  h.setTouched([{ round: 1, files: 2, changes: 5 }, { round: 3, files: 1, changes: 1 }]);
  h.App.roundDiff.refresh();
  await h.tick(); await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1], ['s1', 1]]);
});

test('折叠中的块只更新头部计数，不拉内容', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  assert.equal(h.block(1).open, false);
  h.setTouched([{ round: 1, files: 4, changes: 9 }, { round: 3, files: 1, changes: 1 }]);
  h.App.roundDiff.refresh();
  await h.tick(); await h.tick();
  assert.match(h.block(1).querySelector('.round-diff-inline-meta').textContent, /4 个文件/);
  assert.deepEqual(h.calls.diff, []);
});

test('失锚块被清理（整轮 DOM 移除后同步）', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  assert.ok(h.block(1));
  h.document.querySelectorAll('[data-round="1"]').forEach((n) => {
    if (!n.classList.contains('round-diff-inline')) n.remove();
  });
  h.App.roundDiff.syncBlocks();
  assert.equal(h.block(1), null);
  // 第 3 轮块不受影响
  assert.ok(h.block(3));
});

test('新鲜数据下轮次消失则移除块', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  assert.ok(h.block(1));
  h.setTouched([{ round: 3, files: 1, changes: 1 }]);
  h.App.roundDiff.refresh();
  await h.tick(); await h.tick();
  assert.equal(h.block(1), null);
  assert.ok(h.block(3));
});

test('同轮重复块只留首个（游离旧块曾被补回并存）', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  const b1 = h.block(1);
  const dup = b1.cloneNode(true);
  h.document.getElementById('chatInner').appendChild(dup);
  assert.equal(h.document.querySelectorAll('.round-diff-inline[data-round="1"]').length, 2);
  h.App.roundDiff.syncBlocks();
  const kept = h.document.querySelectorAll('.round-diff-inline[data-round="1"]');
  assert.equal(kept.length, 1);
  assert.equal(kept[0], b1, '保留文档序首个');
  // 位置仍在第1轮用量行之后
  assert.ok(kept[0].previousElementSibling.classList.contains('round-usage'));
});

test('locate 展开并滚动高亮，不开弹窗；无块时回退弹窗', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  const b1 = h.block(1);
  const scrolled = [];
  b1.scrollIntoView = (arg) => scrolled.push(arg || true);
  h.App.roundDiff.locate(1);
  assert.equal(b1.open, true);
  assert.equal(scrolled.length, 1);
  assert.equal(b1.classList.contains('is-flash'), true);
  assert.equal(h.modal().classList.contains('hidden'), true);
  await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1]]);
  // 高亮 900ms 后移除（定时器可推进）
  assert.equal(h.timers.length, 1);
  h.timers[0]();
  assert.equal(b1.classList.contains('is-flash'), false);
  // 无块轮次回退弹窗
  h.App.roundDiff.locate(2);
  assert.equal(h.modal().classList.contains('hidden'), false);
  await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1], ['s1', 2]]);
});

test('会话切换清除块与内容缓存', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  h.expand(1);
  await h.tick(); await h.tick();
  assert.equal(h.calls.diff.length, 1);
  h.state.sessionId = 's2';
  h.App.roundDiff.noteSessionChanged();
  assert.equal(h.block(1), null);
  await h.tick(); await h.tick();
  assert.ok(h.block(1)); // 新会话重新同步建块
  assert.equal(h.block(1).open, false); // 展开态按会话记忆，不串会话
  h.expand(1);
  await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1], ['s2', 1]]); // 缓存已清，重新请求
});

test('加载失败显示错误态，重试重新请求', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  h.window.API.fileRoundDiff = () => Promise.reject(new Error('boom'));
  const b1 = h.expand(1);
  await h.tick(); await h.tick();
  assert.match(b1.querySelector('.round-diff-inline-body').textContent, /加载失败/);
  const retry = b1.querySelector('.round-diff-retry');
  assert.ok(retry);
  h.window.API.fileRoundDiff = (sid, round) => {
    h.calls.diff.push([sid, round]);
    return Promise.resolve({ round, stats: { files: 1, added: 1, removed: 0 }, files: [] });
  };
  retry.dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  await h.tick(); await h.tick();
  assert.match(b1.querySelector('.round-diff-inline-body').textContent, /无文件改动/);
});

// 操作栏按钮点击优先 locate（有 locate 时不用 open）。
function editHarness() {
  const source = stripTypeScriptTypes(
    fs.readFileSync(path.join(__dirname, '../src/app/messages_edit.ts'), 'utf8'));
  const start = source.indexOf('  const EDIT_COPY_ICON');
  const endAnchor = source.indexOf('\n  // 从历史 content 部件提取附件项', start);
  const functionEnd = source.lastIndexOf('\n  }', endAnchor) + 4;
  const dom = new JSDOM('<div id="chatInner"></div>');
  const { document } = dom.window;
  const located = [];
  const opened = [];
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
        locate: (r) => located.push(r),
        open: (r) => opened.push(r),
        updateButtons() {},
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(source.slice(start, functionEnd), context);
  return { dom, document, context, located, opened };
}

test('用户消息改动按钮点击优先定位轮底块', () => {
  const h = editHarness();
  const msg = h.document.createElement('div');
  msg.className = 'msg msg-user';
  msg.dataset.round = '3';
  h.context.attachUserEditAction(msg);
  const btn = msg.querySelector('.msg-user-diff-btn');
  btn.dispatchEvent(new h.dom.window.Event('click', { bubbles: true }));
  assert.deepEqual(h.located, ['3']);
  assert.deepEqual(h.opened, []);
});

test('闭包/属性分裂自愈：data-round被串改的块重建而非复用', async () => {
  const h = harness();
  await h.tick(); await h.tick();
  const b1 = h.block(1);
  assert.ok(b1);
  // 模拟历史回放打标串改：闭包仍是轮1，属性被改成轮3
  b1.setAttribute('data-round', '3');
  h.window.App.roundDiff.syncBlocks();
  await h.tick();
  // 旧块被移除，第1轮重建新块（闭包与属性一致）
  assert.equal(b1.isConnected, false);
  const fresh = h.block(1);
  assert.ok(fresh && fresh !== b1);
  assert.equal(fresh._roundDiffRound, '1');
  h.expand(1);
  await h.tick(); await h.tick();
  assert.deepEqual(h.calls.diff, [['s1', 1]], '重建块展开应请求正确轮号');
});

test('历史回放打标跳过汇总块（源码约定）', () => {
  const src = fs.readFileSync(path.join(__dirname, '../src/app/messages_history.ts'), 'utf8');
  assert.match(src, /contains\("round-diff-inline"\)\) continue/);
});
