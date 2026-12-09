const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function node() {
  const classes = new Set();
  return { value: '0', handlers: {}, checked: false, dataset: {}, textContent: '', disabled: false, title: '',
    classList: { add: c => classes.add(c), remove: c => classes.delete(c), contains: c => classes.has(c),
      toggle(c, on) { if (on) classes.add(c); else classes.delete(c); } },
    addEventListener(t, fn) { this.handlers[t] = fn; }, querySelectorAll() { return []; }, querySelector() { return null; }, appendChild() {} };
}

// protocol 固定 chat-completions；caps 为模型 parameter_capabilities；effort 为桶内 reasoning_effort（undefined=无键）。
function setup({ caps = {}, effort = 'absent' } = {}) {
  const roles = ['chat_model', 'compaction_model', 'title_model', 'sub_agent_model'];
  const effective = { temperature: 0.7, max_tokens: 8192 };
  if (effort !== 'absent') effective.reasoning_effort = effort;
  const config = () => ({ models: [{ provider_name: 'P', model_name: 'M', max_output_tokens: 8192, api_type: 'chat-completions',
      parameter_capabilities: caps, responses_mode: 'stateful' }],
    role_info: { selection: { provider: 'P', model: 'M', api_type: 'chat-completions', parameter: {} },
      effective_parameter: Object.assign({}, effective), effective_headers: [] } });
  const state = { sessionId: 's', activeModelRole: 'chat_model', modelConfigs: {}, modelOverridden: {}, modelPanelDrafts: {} };
  const app = { state, MODEL_ROLES: roles.map(role => ({ role, label: role })),
    ROLE_DEFAULT_PARAMS: { chat_model: { temperature: 0.7, top_p: 1, presence_penalty: 0, reasoning_effort: 'medium', enable_thinking: true } },
    API_TYPE_DEFAULT_PARAMS: {}, toast() {}, renderChatModelLabel() {}, refreshContextTokenStats() {},
    el: () => node(), setChatModelConfig(data) { state.modelConfigs.chat_model = data; } };
  for (const name of ['enhancePanel', 'enhanceBody', 'enhanceScope', 'enhanceClose', 'modelTabs', 'modelPicker', 'modelPickerLabel', 'modelList', 'reasoningEffort',
    'enableThinking', 'chatParametersGroup', 'messagesParametersGroup', 'temperature', 'temperatureValue', 'maxTokens', 'maxTokensValue', 'topP', 'topPValue',
    'presencePenalty', 'presencePenaltyValue', 'messagesTemperatureRow', 'messagesTemperature', 'messagesTemperatureValue',
    'messagesTopPRow', 'messagesTopP', 'messagesTopPValue', 'messagesThinkingMode', 'messagesThinkingBudgetRow',
    'messagesThinkingBudget', 'messagesThinkingBudgetValue', 'messagesThinkingHint', 'messagesEffort', 'messagesStopSequences', 'messagesExtraBody',
    'responsesParametersGroup', 'responsesMode', 'responsesModeHint', 'responsesStatefulControls', 'responsesEffort', 'responsesSummary', 'responsesVerbosity', 'responsesSampling', 'responsesTemperatureRow', 'responsesTemperature', 'responsesTemperatureValue', 'responsesTopPRow', 'responsesTopP', 'responsesTopPValue', 'responsesInstructions', 'responsesExtraBody', 'responsesStateHint', 'responsesRebuildSource', 'responsesRebuild',
    'enhanceCancel', 'enhanceConfirm', 'enhanceReset', 'enhanceClearOverride',
    'enhanceHint', 'customHeadersRows', 'addHeaderRow']) app[name] = node();
  app.messagesThinkingMode.value = '';
  app.messagesThinkingBudget.value = '8192';
  app.maxTokens.value = '8192';
  roles.forEach(role => { state.modelConfigs[role] = config(); });
  app.showModelPanelModal = () => { app.enhancePanel.classList.remove('hidden'); };
  app.hideModelPanelModal = () => {};
  const saved = [];
  const context = { window: { App: app }, API: {
    async getModels() { return config(); },
    async getResponsesState() { return { responses_state: {} }; },
    async selectModel(provider, model, role, parameter) { saved.push({ provider, model, role, parameter }); return {}; },
  } };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../js/app/model_panel.js'), 'utf8'), context);
  return { app, saved };
}

async function flush() { for (let i = 0; i < 10; i++) await Promise.resolve(); }

async function confirm(app) {
  app.reasoningEffort.handlers.change();
  await app.enhanceConfirm.handlers.click();
}

test('桶无 reasoning_effort 键时下拉显示“不发送”', async () => {
  const { app } = setup({});
  app.openModelPanel();
  await flush();
  assert.equal(app.reasoningEffort.value, '');
  assert.equal(app.reasoningEffort.disabled, false);
});

test('旧桶显式值正常回显（零迁移）', async () => {
  const { app } = setup({ effort: 'low' });
  app.openModelPanel();
  await flush();
  assert.equal(app.reasoningEffort.value, 'low');
});

test('留空保存时不写入 reasoning_effort', async () => {
  const { app, saved } = setup({ effort: 'high' });
  app.openModelPanel();
  await flush();
  assert.equal(app.reasoningEffort.value, 'high');
  app.reasoningEffort.value = '';
  await confirm(app);
  assert.equal(saved.length, 1);
  assert.ok(!('reasoning_effort' in saved[0].parameter), '留空不应写入桶');
  assert.equal(saved[0].parameter.temperature, 0.7);
});

test('显式档位保存时写入', async () => {
  const { app, saved } = setup({});
  app.openModelPanel();
  await flush();
  app.reasoningEffort.value = 'high';
  await confirm(app);
  assert.equal(saved.length, 1);
  assert.equal(saved[0].parameter.reasoning_effort, 'high');
});

test('模型声明 reasoning_effort:false 时禁用下拉并置空', async () => {
  const { app, saved } = setup({ caps: { reasoning_effort: false }, effort: 'high' });
  app.openModelPanel();
  await flush();
  assert.equal(app.reasoningEffort.disabled, true);
  assert.equal(app.reasoningEffort.value, '');
  assert.match(app.reasoningEffort.title, /不支持/);
  await confirm(app);
  assert.equal(saved.length, 1);
  assert.ok(!('reasoning_effort' in saved[0].parameter), '声明不支持时不应写入桶');
});

test('恢复默认在声明不支持时仍置空', async () => {
  const { app } = setup({ caps: { reasoning_effort: false } });
  app.openModelPanel();
  await flush();
  await app.enhanceReset.handlers.click();
  assert.equal(app.reasoningEffort.value, '');
  assert.equal(app.reasoningEffort.disabled, true);
});
