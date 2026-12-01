const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), path = require('node:path'), { JSDOM } = require('jsdom');
const { stripTypeScriptTypes } = require('node:module');
// 子任务块内布局与主区统一：思考/正文/工具平铺，连续思考/工具收进
// 「处理过程」组（默认折叠），正文打断分组、始终可见；轮次只做统计。
const editSrc = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/messages_edit.ts'), 'utf8'));
const toolsSrc = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/messages_tools.ts'), 'utf8'));
function setup(t) {
  const dom = new JSDOM('<div id="chat"></div>', { runScripts: 'outside-only', url: 'http://test' });
  t.after(() => dom.window.close());
  const w = dom.window, root = w.document.querySelector('#chat');
  const el = (tag, cls, text) => { const n = w.document.createElement(tag); n.className = cls || ''; n.textContent = text || ''; return n; };
  const App = w.App = {
    state: { sessionId: 's' }, chatInner: root, el, toast() {},
    toolIconSvg: () => '<svg class="icon"></svg>',
    isBuiltinToolName: () => true, toolDisplayName: () => '读文件',
    highlightCodeBlocks() {}, updateCodeblockCopyButtons() {},
    renderPreservingWidgets(target, html) { target.innerHTML = html; },
  };
  Object.assign(w, {
    el, state: App.state, toast() {},
    FormatUtils: { prettyJson: JSON.stringify, fmtNum: String, fmtTime: String, usageText: () => '1k tokens' },
    Markdown: { render: value => value },
    renderPreservingWidgets(target, html) { target.innerHTML = html; },
    buildThinkBlock() {
      let text = '';
      return {
        wrap: el('div', 'think-block'), textContent: () => text, done() {}, streaming() {},
        setText(value) { text = value; }, add(value) { text += value; },
      };
    },
  });
  w.eval(fs.readFileSync(path.join(__dirname, '../js/app/message_diff.js'), 'utf8'));
  const toolEnd = toolsSrc.indexOf('  // 代码块复制（事件委托）', toolsSrc.indexOf('  function buildSubAgentBlock('));
  w.eval(editSrc.slice(editSrc.indexOf('  function buildToolBlock('), editSrc.indexOf('  // ---------- 导出', editSrc.indexOf('  function buildToolBlock('))));
  w.eval(toolsSrc.slice(toolsSrc.indexOf('  function buildDiffView('), toolEnd) + '\nObject.assign(App,{buildToolBlock,applyToolResult,buildDiffView,buildSubAgentBlock,buildThinkBlock});');
  w.eval(fs.readFileSync(path.join(__dirname, '../js/app/process_groups.js'), 'utf8'));
  return { w, App, root };
}
function liveFlow(h) {
  const ui = h.App.buildSubAgentBlock('s');
  h.root.append(ui.wrap);
  ui.applyEvent({ phase: 'start', agent_id: 'child', task: '任务', model: 'p1/m1' });
  return ui;
}
function flowChildren(ui) {
  return Array.from(ui.wrap.querySelector('.agent-rounds-body').children);
}

test('正文多段平铺可见，无轮次容器', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: '第一段正文' });
  ui.applyEvent({ phase: 'model_call', seq: 2, content: '第二段正文' });
  assert.equal(ui.wrap.querySelector('.agent-round'), null);
  const contents = ui.wrap.querySelectorAll('.agent-rounds-body > .agent-content');
  assert.equal(contents.length, 2);
  assert.match(contents[0].textContent, /第一段正文/);
  assert.match(contents[1].textContent, /第二段正文/);
});

test('连续工具收进处理过程组（默认折叠），正文打断分组', t => {
  const h = setup(t), ui = liveFlow(h);
  assert.equal(h.App.roundFold, undefined);
  ui.applyEvent({ phase: 'model_call', seq: 1, reasoning_content: '想一想', content: '正文一' });
  ui.applyEvent({ phase: 'tool_start', seq: 1, tool_call_id: 'c1', function_name: 'read_file', arguments: '{}' });
  ui.applyEvent({ phase: 'tool_start', seq: 1, tool_call_id: 'c2', function_name: 'read_file', arguments: '{}' });
  const groups = ui.wrap.querySelectorAll('.agent-rounds-body > .process-group-summary');
  assert.equal(groups.length, 1);
  assert.match(groups[0].querySelector('.process-group-counts').textContent, /2 次工具调用/);
  assert.equal(groups[0].querySelector('.process-group-toggle').getAttribute('aria-expanded'), 'false');
  const hidden = ui.wrap.querySelectorAll('.agent-rounds-body .tool-block.is-process-hidden');
  assert.equal(hidden.length, 2);
  // 单独思考不成组、直接展示；正文始终可见
  assert.equal(ui.wrap.querySelector('.think-block.is-process-hidden'), null);
  assert.match(ui.wrap.querySelector('.agent-content').textContent, /正文一/);
});

test('思考与工具连续时同组（空正文剪枝不断组）', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, reasoning_content: '想一想' });
  ui.applyEvent({ phase: 'tool_start', seq: 1, tool_call_id: 'c1', function_name: 'read_file', arguments: '{}' });
  ui.applyEvent({ phase: 'tool_start', seq: 1, tool_call_id: 'c2', function_name: 'read_file', arguments: '{}' });
  assert.equal(ui.wrap.querySelectorAll('.agent-rounds-body > .agent-content').length, 0);
  const groups = ui.wrap.querySelectorAll('.agent-rounds-body > .process-group-summary');
  assert.equal(groups.length, 1);
  assert.match(groups[0].querySelector('.process-group-counts').textContent, /1 段思考/);
  assert.match(groups[0].querySelector('.process-group-counts').textContent, /2 次工具调用/);
});

test('空思考节点剪枝，无思考轮不建思考块', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: '只有正文' });
  assert.equal(ui.wrap.querySelectorAll('.agent-rounds-body .think-block').length, 0);
  assert.equal(ui.wrap.querySelectorAll('.agent-rounds-body > .agent-content').length, 1);
});

test('组头点击展开/收起成员', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: '正文' });
  ui.applyEvent({ phase: 'tool_start', seq: 1, tool_call_id: 'c1', function_name: 'read_file', arguments: '{}' });
  ui.applyEvent({ phase: 'tool_start', seq: 1, tool_call_id: 'c2', function_name: 'read_file', arguments: '{}' });
  const toggle = ui.wrap.querySelector('.process-group-toggle');
  toggle.click();
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(ui.wrap.querySelectorAll('.tool-block.is-process-hidden').length, 0);
  toggle.click();
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(ui.wrap.querySelectorAll('.tool-block.is-process-hidden').length, 2);
});

test('执行过程计数汇总轮次与工具（含空轮）', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: 'r1' });
  ui.applyEvent({ phase: 'tool_start', seq: 1, tool_call_id: 'c1', function_name: 'read_file', arguments: '{}' });
  ui.applyEvent({ phase: 'model_call', seq: 2 });
  assert.equal(ui.wrap.querySelector('.agent-rounds-counts').textContent, '2 轮 · 1次工具调用');
});

test('历史 hydrate 后平铺 + 分组，与实时一致', t => {
  const h = setup(t);
  const ui = h.App.buildSubAgentBlock('s');
  h.root.append(ui.wrap);
  ui.applyEvent({ phase: 'start', agent_id: 'child', task: '任务', model: null });
  ui.hydrate({
    agent_id: 'child', round: 1, model: 'p1/m2',
    entries: [
      { phase: 'model_call', seq: 1, content: '旧正文', model: 'p1/m1' },
      { phase: 'tool_start', seq: 1, tool_call_id: 'c1', function_name: 'read_file', arguments: '{}' },
      { phase: 'tool_result', seq: 1, tool_call_id: 'c1', tool_name: 'read_file', result: 'ok' },
      { phase: 'tool_start', seq: 1, tool_call_id: 'c2', function_name: 'read_file', arguments: '{}' },
      { phase: 'tool_result', seq: 1, tool_call_id: 'c2', tool_name: 'read_file', result: 'ok' },
      { phase: 'model_call', seq: 2, content: '最新正文', model: 'p1/m2' },
    ],
    status: 'done', final_reply: '完成', rounds: 2,
  });
  assert.equal(ui.wrap.querySelectorAll('.agent-rounds-body > .agent-content').length, 2);
  assert.equal(ui.wrap.querySelectorAll('.agent-rounds-body > .process-group-summary').length, 1);
  assert.match(ui.wrap.querySelector('.agent-head').title, /子任务模型：p1\/m2/);
});

test('头部 hover 显示执行模型三态', t => {
  const h = setup(t);
  const head = ui => ui.wrap.querySelector('.agent-head');
  const a = liveFlow(h);
  assert.match(head(a).title, /子任务模型：p1\/m1/);
  const b = h.App.buildSubAgentBlock('s'); h.root.append(b.wrap);
  b.applyEvent({ phase: 'start', agent_id: 'c2', task: '任务', model: null });
  assert.match(head(b).title, /子任务模型：与父级相同/);
  const c = h.App.buildSubAgentBlock('s'); h.root.append(c.wrap);
  c.applyEvent({ phase: 'start', agent_id: 'c3', task: '任务' });
  assert.doesNotMatch(head(c).title, /子任务模型/);
});

test('子任务时间戳与工具块同口径：仅 title、无右侧标签，模型行保留', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: '正文' });
  h.App.processGroups.setTimestamp(ui.wrap, '10-24 00:42:12');
  const head = ui.wrap.querySelector('.agent-head');
  assert.equal(head.querySelector('.stage-hover-time'), null);
  assert.match(head.title, /子任务模型：p1\/m1/);
  assert.match(head.title, /00:42:12/);
  h.App.processGroups.setTimestamp(ui.wrap, '10-24 00:43:00');
  assert.match(head.title, /子任务模型：p1\/m1/);
  assert.match(head.title, /00:43:00/);
  assert.doesNotMatch(head.title, /00:42:12/);
});

test('model_call 中途切换模型后头部更新', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: 'r1', model: 'p1/m2' });
  assert.match(ui.wrap.querySelector('.agent-head').title, /子任务模型：p1\/m2/);
});

test('执行过程总折叠默认展开；最终回复在其之外', t => {
  const h = setup(t), ui = liveFlow(h);
  assert.equal(ui.wrap.querySelector('.agent-rounds'), null);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: 'r1' });
  ui.applyEvent({ phase: 'done', status: 'done', final_reply: '最终结论' });
  const wrap = ui.wrap.querySelector('.agent-rounds');
  assert.equal(wrap.classList.contains('open'), true);
  const head = wrap.querySelector('.agent-rounds-head');
  head.click();
  assert.equal(wrap.classList.contains('open'), false);
  assert.equal(head.getAttribute('aria-expanded'), 'false');
  head.click();
  assert.equal(wrap.classList.contains('open'), true);
  assert.equal(ui.wrap.querySelector('.agent-final-reply').closest('.agent-rounds'), null);
});

test('总折叠收起后记忆：同会话同子任务重建默认收起', t => {
  const h = setup(t), ui = liveFlow(h);
  ui.applyEvent({ phase: 'model_call', seq: 1, content: 'r1' });
  ui.wrap.querySelector('.agent-rounds-head').click();
  const ui2 = h.App.buildSubAgentBlock('s');
  h.root.append(ui2.wrap);
  ui2.applyEvent({ phase: 'start', agent_id: 'child', task: '任务' });
  ui2.applyEvent({ phase: 'model_call', seq: 1, content: 'r1' });
  assert.equal(ui2.wrap.querySelector('.agent-rounds').classList.contains('open'), false);
});
