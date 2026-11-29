const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');
const StreamReplayDedup = require('../js/stream_replay_dedup.js');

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
  const context = {
    state: { sessionId: 's' },
    chatInner,
    StreamReplayDedup,
    stickToBottom() {}, pickTitlePreview() { return ''; },
    setTimeout() { return 1; }, clearTimeout() {},
    Markdown: { render: text => '<p>' + text + '</p>' },
    el(tag, cls, text) { return makeNode(tag, cls, text); },
    FormatUtils: {
      roundSummaryText: () => '',
      prettyJson: v => JSON.stringify(v),
    },
    App: {
      buildToolBlock(name) {
        const wrap = makeNode('div', 'tool-block');
        return { wrap,
          setName() {}, setInput() {}, setOutput() {}, finish() {},
          executing() {}, beginStream() {}, addInputDelta() {}, setInputText() {}, bindPermission() {} };
      },
      renderPreservingWidgets(node, html) { node.textContent = html; },
      highlightCodeBlocks() {}, updateCodeblockCopyButtons() {},
      refreshContextTokenStats() {},
      applyToolResult(block, name, resultText) { block.setOutput(resultText); },
      scheduleContextTokenStatsRefresh() {}, clearInjectedPending() {}, rebuildQnav() {},
    },
  };
  vm.createContext(context);
  vm.runInContext(source.slice(start, functionEnd), context);
  const activeStream = { round: 2 };
  const pipe = context.createStreamPipeline(msg, 's', activeStream, services || {});
  return { pipe, send: data => pipe.handle({ data }) };
}

const FILE_TOOLS = ['write_file', 'edit_file', 'apply_patch', 'sub_agent'];

function spyHarness() {
  const calls = [];
  const h = harness({
    fileBadgeTools: FILE_TOOLS,
    scheduleFileChangesBadgeRefresh(sid) { calls.push(sid); },
  });
  return { h, calls };
}

test('终端结果无补记标记时不触发文件徽标刷新', () => {
  const { h, calls } = spyHarness();
  h.send({ tool_return: { function_name: 'run_command', result: '{"success":true}' } });
  h.send({ tool_return: { function_name: 'poll_command', result: '{"status":"done"}' } });
  assert.equal(calls.length, 0);
});

test('终端结果携带 file_history_touched 时触发刷新', () => {
  const { h, calls } = spyHarness();
  h.send({ tool_return: { function_name: 'run_command', result: '{"success":true}', file_history_touched: true } });
  assert.deepEqual(calls, ['s']);
});

test('文件写型工具结果保持原有触发行为', () => {
  const { h, calls } = spyHarness();
  h.send({ tool_return: { function_name: 'write_file', result: '{"success":true}' } });
  assert.deepEqual(calls, ['s']);
});

test('非文件工具（搜索/问答）不触发刷新', () => {
  const { h, calls } = spyHarness();
  h.send({ tool_return: { function_name: 'web_search', result: '[]' } });
  h.send({ tool_return: { function_name: 'ask_user', result: '{}' } });
  assert.equal(calls.length, 0);
});

test('file_history_touched 非 true 值不触发（严格判定）', () => {
  const { h, calls } = spyHarness();
  h.send({ tool_return: { function_name: 'run_command', result: '{}', file_history_touched: 1 } });
  h.send({ tool_return: { function_name: 'run_command', result: '{}', file_history_touched: 'yes' } });
  h.send({ tool_return: { function_name: 'run_command', result: '{}', file_history_touched: false } });
  assert.equal(calls.length, 0);
});
