const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { stripTypeScriptTypes } = require('node:module');
const historyParser = require('../js/history_parser.js');

// 子智能体接续（同 agent_id 多次调用）：实时路由与历史聚合都必须按
// parent_tool_call_id 独立成块，不能混在同一张卡片上。

class Node {
  constructor(kind) { this.kind = kind; this.children = []; this.classList = { remove() {} }; }
  appendChild(n) { if (n.parentNode) n.parentNode.removeChild(n); this.children.push(n); n.parentNode = this; }
  removeChild(n) { this.children.splice(this.children.indexOf(n), 1); n.parentNode = null; }
  replaceChild(n, old) { const i = this.children.indexOf(old); this.children[i] = n; n.parentNode = this; old.parentNode = null; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
}

function pipeline() {
  const source = stripTypeScriptTypes(fs.readFileSync(path.join(__dirname, '../src/app/stream_pipeline.ts'), 'utf8'));
  const start = source.indexOf('  function createStreamPipeline(');
  const end = source.indexOf('\n  App.createStreamPipeline =', start);
  const functionEnd = source.lastIndexOf('\n  }', end) + 4;
  const cards = [];
  const context = {
    state: { sessionId: 'session' }, stickToBottom() {}, pickTitlePreview() { return ''; },
    el(kind) { return new Node(kind); },
    FormatUtils: { prettyJson: JSON.stringify },
    FILE_BADGE_TOOLS: [],
    App: {
      clearInjectedPending() {},
      appendUserMessage(text, ts, sid, docs, container) { container.appendChild(new Node('user')); },
      rebuildQnav() {},
      buildToolBlock() {
        return { wrap: new Node('tool'), setName() {}, beginStream() {}, addInputDelta() {}, setInputText() {}, setInput() {}, finish() {}, executing() {}, bindPermission() {} };
      },
      applyToolResult(ui, name, result) { ui.result = result; },
      permissions: { receive() {} },
      terminalJobs: { noteToolResult() {} },
      buildSubAgentBlock(sid) {
        const card = { wrap: new Node('agent'), sid, input: '', events: [], done: false,
          setDispatchInput(value) { this.input = value; },
          applyEvent(evt) { this.events.push(evt); if (evt.phase === 'done') this.done = true; },
          markReturned(info) { this.returned = info || true; }, isDone() { return this.done; },
          finalizeInterrupted() { this.done = true; },
          applyApproval(approval) { this.approval = approval; },
        };
        cards.push(card); return card;
      },
      scheduleContextTokenStatsRefresh() {},
    },
  };
  vm.createContext(context);
  vm.runInContext(source.slice(start, functionEnd), context);
  const root = new Node('root');
  const pipe = context.createStreamPipeline(root, 'session', {});
  return { root, cards, send: data => pipe.handle({ data }) };
}

test('实时：同 agent 接续两次各自独立成卡，事件按调用 ID 路由', () => {
  const { cards, send } = pipeline();
  send({ event: 'sub_agent', phase: 'start', agent_id: 'agent_abc', parent_tool_call_id: 'call_1', task: '任务一' });
  send({ event: 'sub_agent', phase: 'model_call', agent_id: 'agent_abc', parent_tool_call_id: 'call_1', seq: 1 });
  send({ event: 'sub_agent', phase: 'done', agent_id: 'agent_abc', parent_tool_call_id: 'call_1', status: 'max_rounds', rounds: 5 });
  // 接续：同一 agent，新的父调用
  send({ event: 'sub_agent', phase: 'start', agent_id: 'agent_abc', parent_tool_call_id: 'call_2', task: '继续任务', resumed: true, invocation: 2, resumed_status: 'max_rounds' });
  send({ event: 'sub_agent', phase: 'model_call', agent_id: 'agent_abc', parent_tool_call_id: 'call_2', seq: 1 });
  send({ event: 'sub_agent', phase: 'done', agent_id: 'agent_abc', parent_tool_call_id: 'call_2', status: 'done', rounds: 2 });
  assert.equal(cards.length, 2);
  assert.equal(cards[0].events.length, 3);
  assert.equal(cards[1].events.length, 3);
  assert.equal(cards[1].events[0].task, '继续任务');
  assert.equal(cards[1].events[0].resumed, true);
  assert.equal(cards[1].events[0].invocation, 2);
});

test('实时：两次 tool_return 各自挂回自己的块', () => {
  const { cards, send } = pipeline();
  for (const call of ['call_1', 'call_2']) {
    send({ event: 'sub_agent', phase: 'start', agent_id: 'agent_abc', parent_tool_call_id: call, task: 't' });
  }
  send({ tool_return: { function_name: 'sub_agent', tool_call_id: 'call_2', sub_agent: { agent_id: 'agent_abc', status: 'done', invocation: 2 } } });
  send({ tool_return: { function_name: 'sub_agent', tool_call_id: 'call_1', sub_agent: { agent_id: 'agent_abc', status: 'max_rounds', invocation: 1 } } });
  assert.equal(cards.length, 2);
  assert.equal(cards[1].returned.invocation, 2);
  assert.equal(cards[0].returned.invocation, 1);
});

function fakeRound(events) {
  return JSON.stringify({ event: 'chat_round', question: '问题', started_at: '2026-08-08 18:00:00', events, status: 'done', ended_at: '2026-08-08 18:01:00' });
}

function subEvent(phase, callId, extra) {
  return Object.assign({ event: 'sub_agent', agent_id: 'agent_abc', parent_tool_call_id: callId, phase }, extra || {});
}

test('历史：同 agent 接续两次解析为两个独立块记录', () => {
  const text = fakeRound([
    subEvent('start', 'call_1', { task: '任务一' }),
    subEvent('model_call', 'call_1', { seq: 1 }),
    subEvent('done', 'call_1', { status: 'max_rounds', rounds: 5, final_reply: '进展' }),
    subEvent('start', 'call_2', { task: '继续任务', resumed: true, invocation: 2, resumed_status: 'max_rounds' }),
    subEvent('model_call', 'call_2', { seq: 1 }),
    subEvent('done', 'call_2', { status: 'done', rounds: 2, rounds_total: 7, invocation: 2, final_reply: '完成' }),
  ]);
  const parsed = historyParser.parseHistory(text);
  const blocks = parsed.records.filter(r => r.kind === 'agentBlock');
  assert.equal(blocks.length, 2);
  assert.equal(blocks[0].parent_tool_call_id, 'call_1');
  assert.equal(blocks[0].entries.length, 1);
  assert.equal(blocks[0].status, 'max_rounds');
  assert.equal(blocks[1].parent_tool_call_id, 'call_2');
  assert.equal(blocks[1].entries.length, 1);
  assert.equal(blocks[1].resumed, true);
  assert.equal(blocks[1].invocation, 2);
  assert.equal(blocks[1].resumed_status, 'max_rounds');
  assert.equal(blocks[1].rounds, 2);
  assert.equal(blocks[1].rounds_total, 7);
  assert.equal(blocks[1].status, 'done');
});

test('历史：缺父调用 ID 的老事件仍按 agent_id 聚合（向后兼容）', () => {
  const text = fakeRound([
    { event: 'sub_agent', agent_id: 'agent_old', phase: 'start', task: '老任务' },
    { event: 'sub_agent', agent_id: 'agent_old', phase: 'model_call', seq: 1 },
    { event: 'sub_agent', agent_id: 'agent_old', phase: 'done', status: 'done', rounds: 1 },
  ]);
  const parsed = historyParser.parseHistory(text);
  const blocks = parsed.records.filter(r => r.kind === 'agentBlock');
  assert.equal(blocks.length, 1);
  assert.equal(blocks[0].entries.length, 1);
  assert.equal(blocks[0].resumed, false);
});
