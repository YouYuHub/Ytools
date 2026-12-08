# API 接口说明

服务地址: `http://<host>:48621` ｜ 在线文档: `/docs`（Swagger）

> 业务 API 强制账号认证、CSRF 和会话归属校验，默认监听 `127.0.0.1`。页面与 API 必须同源；生产模式强制 HTTPS。首管理员由本地 CLI 创建，公开注册关闭。完整设置、权限与 Linux 部署步骤见 [安全实施说明](security_implementation.md)。

`main.py` 在 `/ui/` 托管 H5 页面，`/` 返回 JSON，`/docs` 提供 Swagger。推荐打开 `http://127.0.0.1:48621/ui/`；API 地址、前端本地打开方式和构建流程见 [前端说明](../H5/README.md) 与 [维护说明](project_maintenance.md)。内置工具的简短用法见 [工具简表](builtin_tools.md)。

## 1. 聊天 ChatLLM

发送准备、流式首帧、连接复用与 `API latency` 分段日志见 [API 发送性能](api_send_performance.md)。

### POST /chat_with_tool
聊天主接口，**SSE 流式**响应（`text/event-stream`）。

**请求体** (application/json):

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| messages | `Message[]` | 必填 | 对话消息。`Message` = `{role, content?, name?, tool_calls?, tool_call_id?, refusal?, reasoning_content?, quotes?}`，role ∈ `user/assistant/system/tool`。`quotes`（可选，仅本轮最新 user 消息）：选中文本引用快照 `[{text, source?{role?, session_id?, round?}}]`，最多 5 段、单段 ≤4000 字符、合计 ≤12000 字符，超限/非法直接 400 可读错误（不静默截断）；旧请求无该字段行为不变 |
| tool_names | `string[]?` | null | 本轮工具白名单，MCP 项使用 `/tools/list` 返回的模型可见 `function.name`；不传时按会话覆盖、全局默认的顺序读取工具选择，显式传 `[]` 为无工具模式；未知或无法消歧的旧名称会被忽略并告警 |
| session_id | `string` | "default" | 会话ID，隔离聊天历史与文件记忆 |
| max_tokens | `int` | 8192 | 最大生成 token |
| temperature | `float` | 0.7 | 随机性；未显式传时按 `model_selection.chat_model.parameter` 填充 |
| top_p | `float` | 1.0 | 核采样；同上 |
| reasoning_effort | `string` | "medium" | 思考深度 `low/medium/high`；同上 |
| presence_penalty | `float` | 2.0 | 重复惩罚；同上 |
| timeout_connect/read/drain | `int` | 300/1800/120 | 连接/读取/冲刷超时（秒） |
| extra_body | `dict?` | null | 额外参数（如 enable_thinking） |
| parallel_tool_calls | `bool` | true | 允许并行工具调用 |
| tool_choice | `string\|dict` | "auto" | `none/auto/required` 或指定函数 |
| use_backend_history / backend_history_rounds | `bool/int?` | null | 是否启用后端历史摘要拼接；摘要-only 模式下 `backend_history_rounds` 为兼容参数，不限制已完成历史回传 |
| tools | - | - | 服务端内部字段，勿传 |

**响应** (SSE 事件，每行 `data: {json}`，以 `data: [DONE]` 结束):

H5 客户端将执行阶段与连接状态分别记录：`[DONE]` 表示流正常收尾，最终任务状态还要结合错误、停止、挂起或用户提问事件；裸 EOF 或网络异常只表示连接中断。重连先查 `/chat_stream/status`，运行中以空 `messages` 附接，已结束则读取历史，不自动重发原提问。客户端函数契约见 [前端说明](../H5/README.md#apijs--后端接口封装windowapi)。
- `warning`：提示（如未选工具）
- `reasoning_content` / `content`：思考与正文增量
- `tool_calls`：工具调用增量（按 index 合并）
- `tool_start`：工具开始执行事件，`{"tool_start": {"function_name", "arguments", "tool_call_id"}}`。模型参数生成完毕、即将调用时推送（内置与 MCP 工具统一覆盖；被拦截的未授权工具不推送）。前端据此把对应工具块置为"执行中"状态，填补"参数生成完毕→结果返回"之间的静默期。`tool_call_id`（additive，旧前端忽略）为该次调用的父级 tool_call id；对 `sub_agent` 派发，前端据此在子任务事件到达前预建子任务块
- `tool_return`：工具执行结果 `{function_name, arguments, result}`；`sub_agent` 结果额外携带聚合字段 `sub_agent: {agent_id, status, rounds, rounds_total, invocation, resumed, usage_total}`（异常回退路径为 `{agent_id, status: "error", invocation}`；前端不渲染为普通工具气泡，而是在子任务块尾部显示"最终回复已返回父智能体"引用条，接续执行附"（接续第 N 次执行）"）
- `round_started`：任务启动后立即推送本轮最终轮次号 `{"round_started": {"round": N}}`（**仅普通发送**；编辑重发/回答插入分别改推 `target_round`/`insert_round` 帧，不重复推送；覆盖式回答截断可能改变轮次，事件统一推迟到截断后发送；失败路径不推送——前端走失败重载兜底；仅实时推送不落盘；**只带轮次号，不带 model**）。前端据此给本轮提问气泡就地补挂编辑/复制/删除操作行：上一轮任务正常完成后**无需重载会话**即可编辑/删除"最后一轮"（旧实现收尾不重载导致本轮没有操作入口，需切走会话再切回）。推送时同步记录到任务流（`live_round_no`），供回放标记携带——`round_started` 帧位于回放起点之前，附接消费端收不到，轮次号必须随回放标记下发
- `round_model`：本轮生效聊天模型 `{"round_model": {"provider": <供应商名>, "name": <models.json 模型配置名>, "id": <实际请求 API 的模型 id>}}`（与轮次 JSONL 的 `chat_round.model` 字段同源，字段缺失项省略；任务启动时确定，用户在任务进行中切换模型不改写本轮）。**唯一下发通道**：普通发送/编辑重发/回答插入三条路径均在提问落盘后推送一次——`round_started` 帧只在普通发送路径推送（编辑重发/回答插入没有该帧），模型名放那里会丢，故统一由本帧承载；前端据此在本轮 usage 行显示「模型 provider/name」。推送时同步记录到任务流（`live_round_model`），供回放标记携带（本帧位于回放起点之前，附接消费端收不到）
- `replay`（**回放标记**，附接/刷新重连时先于事件回放推送一帧）：`{"replay": true, "question_text": <本轮提问纯文本>, "question_parts": <提问原始 content 部件列表，多模态含 media:// 引用；纯文本归一为单个 text 部件，缺失字段表示旧后端>, "question_quotes": <本轮引用快照，无引用时省略；旧后端无此字段>, "round": <本轮最终轮次号，同 round_started；旧后端无此字段>, "model": <本轮生效聊天模型，同 round_model；旧后端无此字段>, "replay_end_supported": true（声明配对的回放结束标记；旧后端无此字段）, "replay_complete": <true=回放日志完整、SSE 将从任务起点重建全部事件；false=旧后端/权限恢复段/日志故障，缺失字段按 false 处理>}`。前端据此补建"当前轮提问"气泡（多部件气泡重建、缩略图可预览；引用卡片同源重建），按 `round` 与历史提问气泡精确去重并补挂编辑入口；无 `round` 时回退提问文本匹配（带引用时同时比较引用签名）；`model` 回填本轮 usage 行模型名。`replay_complete=true` 时前端撤掉检查点中的当前轮快照（含未渲染分页数据）由 SSE 重建，避免与完整回放重复；false 时保留历史快照（只剩附接后的少数工具也比空白强），日志不可用还会收到 `warning.code=STREAM_REPLAY_GAP` 提示帧（渲染为 notice-bar，任务结束后重载看完整历史）
- `replay_end`（**回放结束标记**，与 `replay` 配对）：附接消费者耗尽缓冲回放后推送一帧 `{"replay_end": true}`，此后均为实时帧；创建者消费与已完成流不推送。前端在 marker→`replay_end` 之间打开回放去重窗口：工具按 `callId` 收养历史已渲染卡片（结果/审批归位到原卡），正文/思考暂存到 seal 时与同轮历史节点比对（命中则丢弃，按序消费）；窗口关闭后一切照旧，避免误删正常重复内容。无 `replay_end_supported` 声明时不打开窗口（老后端行为不变，工具收养仍生效）
- `usage`：token 统计；`finish_reason`：结束原因（stop/length/tool_calls）
- `todo`：内置 `todo_write` 工具执行成功后的任务计划推送，`{"event":"todo","todos":[{id,content,status(pending|in_progress|done)}]}`（`id` 为步骤稳定标识；模型未携带时后端自动分配/继承自上一版计划，同一时间最多一个 `in_progress`，订阅会话元数据 `GET /chat_history/meta` 可读取 `todo` 同结构数据——**真源为侧车文件 `history_files/sidecars/<session>_chat.jsonl.todo`**，`get_session_meta` 会以侧车值合并返回，旧会话无侧车时回退 `_meta.todo`）；**工具结果三态反馈**：message 按首次创建 / 部分更新 / 全部完成给出不同提示（全部完成时附「请汇总执行结果直接答复用户，无需再调用本工具」），并携带机器可读 `plan_complete` 布尔标记，模型无需解析文案即可判断计划收官；工具描述同时引导「合并状态变更」减少调用次数（完成某步与启动下一步在同一次提交中完成）；启用方式：「配置工具」模态框首位的「内置工具」分组勾选 `todo_write`（伪服务 `__builtin__`，与 MCP 工具共用工具选择持久化，见"工具选择持久化"；后端按名称识别、本地执行并落盘侧车 `history_files/sidecars/<session>_chat.jsonl.todo`，当前计划通过最近一次真实工具调用及完整结果供模型感知，不再嵌入系统提示词；终态工具结果提示收官）
- `ask_user`：内置 `ask_user` 工具被调用时推送，`{"event":"ask_user","questions":[{question, options[], multiple}]...}`；启用方式同上（「内置工具」分组勾选 `ask_user`）；前端弹出交互卡片（逐题点选选项或自由输入，`multiple=true` 的题目可同时选择多个选项、答案以顿号拼接；**每题作答后才能提交**），**用户提交回答后回答文本作为下一条用户消息发送**，开启新一轮生成。模型调用 `ask_user` 的当轮任务在推送后立即暂停收尾（工具结果为 `waiting_user` 占位），等待用户回答；同一轮并行多次 `ask_user` 调用的问题会合并展示。前端仅允许回答“最新提问”：提问卡片之后一旦出现普通用户消息（新任务）或更新的提问，该卡片转为过期仅可查看（点击提示）。**覆盖式重答**：对最新提问再次回答时，后端截断该提问轮之后的旧回答轮（`truncate_rounds_for_reanswer`，一个问题只保留一个答案轮次；提问后已开启普通新任务时不截断、按追加处理），前端同步清除提问卡片之后的旧回答显示后继续新轮次；会话仍在流式输出时不允许提交回答
- `context_compaction`：压缩状态事件。单轮完成事件位于当前 `chat_round.events`，包含 `scope="round"`、`phase="done"`、`summary_text`、`before_tokens`、`after_tokens`、`token_limit`、`budget_scope`、`compress_index`、`block_count` 与 `compress_usage`；降级信息和 token 用量位于 `compress_usage` 内。工具原始输出仍已推送并保存，只会从后续模型请求上下文中替换为摘要
- `context_compaction`（**实时压缩事件**，阶段见下方事件表）：单轮与跨轮压缩均实时推送；跨轮事件以 JSONL 独立事件行落盘，单轮事件嵌入所属 `chat_round.events`，SSE 与落盘 payload 字段一致

#### 压缩事件格式（SSE 实时推送 = JSONL 落盘，字段一致）

| 场景 | 阶段 | payload 字段 |
|---|---|---|
| 单轮压缩开始 | `start` | `{"event":"context_compaction","scope":"round","phase":"start","role":"assistant","compress_context":<将被压缩的本轮轨迹节选，≤800 tokens>}` |
| 单轮压缩完成 | `done` | `{"event":"context_compaction","scope":"round","phase":"done","role":"assistant","summary_text":<累计摘要全文>,"before_tokens":<触发时全量上下文估算>,"after_tokens":<压缩后全量上下文估算>,"token_limit":<触发阈值 = max(1024, min(聊天,压缩)窗口 × trigger_ratio)>,"compress_usage":{usage..., before_tokens, after_tokens, fallback, block_count, cumulative:true}}` |
| 跨轮压缩开始 | `start` | `{"event":"context_compaction","scope":"session","phase":"start","role":"assistant","context_summary":<将压缩的旧轮次节选，≤800 tokens>}` |
| 跨轮压缩完成 | `done` | `{"event":"context_compaction","scope":"session","phase":"done","role":"assistant","summary_text":<累计摘要全文>,"before_tokens":<触发时历史部分估算>,"after_tokens":<压缩后历史部分估算>,"token_limit":<本批预算（压缩批输入预算）>,"trigger_reason":<auto\|task\|first_call\|manual>,"trigger_context_tokens":<task/first_call 路径的真实触发规模（全量上下文），其余路径省略>,"trigger_threshold":<task/first_call 路径的真实触发阈值（单轮阈值/模型窗口），其余路径省略>,"summary_usage":{usage..., compressed_rounds, fallback, cumulative:true}}` |
| 累计摘要更新 | `done` | `{"event":"context_compaction","scope":"round/session","phase":"done","summary_text":<累计摘要全文>,"...usage":{usage..., cumulative:true}}` |
| 压缩中断标记 | `aborted` | `{"event":"context_compaction","scope":"round/session","phase":"aborted","role":"assistant","reason":"task_interrupted|compaction_failed","error?":<压缩失败时的错误说明>}` |

- 推送顺序：**先推 SSE 帧、后落盘 JSONL**——实时显示优先，落盘失败（如 Windows 文件被搜索索引/杀软短暂占用）只打 WARN，不阻塞推送。
- JSONL 落盘行在 `timestamp` 之外与 SSE payload 逐字段一致；该行不参与 `usage`/`user_questions`/`chat_round` 统计（仅 `record_count` 计数）。
- 跨轮和单轮压缩都将新摘要合并为一个累计摘要块；合并结果随当前 `done` 事件返回，不再额外发送 `merge_block_count` 事件。
- 单轮压缩的 `before_tokens` 为全量上下文（历史+系统提示+当前轮+工具定义）；当前轮轨迹不足阈值一半时跳过压缩（防空转，超窗主要来自历史时交由跨轮压缩/首调用预算检查处理）。
- **触发点核对**：`done` 事件同时携带 `before_tokens`（触发规模）与 `token_limit`（触发阈值），前端压缩块显示"上下文/历史上下文 X → Y · 触发阈值 Z"。注意与 `compress_usage.prompt_tokens`（**压缩模型调用自身的输入量**，即被压缩节选文本的规模）区分——后者不是触发点，触发判断始终是 `before_tokens > token_limit`（任务内压缩）或历史估算 > 阈值（跨轮压缩）。
- **触发来源**（`trigger_reason`，随 done 事件落盘，历史回放可见）：`auto`=任务开始自动（历史超阈值）、`task`=任务内检查点（当前轮工具轨迹推高全量上下文超阈值，强制压缩历史；`trigger_context_tokens` 为全量规模、`trigger_threshold` 为单轮阈值）、`first_call`=首次调用超窗降级（`trigger_context_tokens` 为首调用全量规模、`trigger_threshold` 为模型窗口）、`manual`=用户手动。**收尾压缩（`post`）已移除**：任务结束不再压缩（避免刚完成的轮次被并入摘要导致后续编辑失准）；历史数据中仍可能出现该值。前端 detail 行显示"触发阈值 … · 本批预算 … · 触发来源 …（全量上下文 X > 阈值 Z）"，与"本批预算"（压缩批输入预算）明确区分。
- **压缩失败策略**：压缩模型未配置或配置不可用时自动使用当前聊天模型压缩；压缩模型调用失败时换聊天模型重试一次；聊天模型仍失败则抛出终止级错误，**任务终止**（不再节选降级）——请求前/单轮压缩失败会立即推送错误帧并停止生成。
- **任务中断恢复**：压缩结果采用"完成后一次性写入"，中断不会留下半成品数据。若上次任务在压缩进行中被终止（有 `start` 无 `done`），下次请求开始时会自动补一条 `aborted` 事件（前端把对应条目置为中断态），未覆盖的轮次由常规压缩按预算**重新压缩**。

#### 引用快照（选中文本引用到提问）

用户在聊天正文中选中文字后点击浮钮「引用到提问」，引用文本作为快照随该条用户消息上送（结构化字段，见请求体 `messages[].quotes`）。两种视图分离（设计文档 `docs/quote_selection.md`）：

- **历史视图**：JSONL 用户事件保存原始 `content`（问题正文/多模态部件）与 `quotes` 快照数组（`[{text, source?{role?, session_id?, round?}}]`，`id` 等 UI 字段不入库）；前端回放绘制引用卡片、编辑时可保留/移除、复制输出人可读文本（"引用 1：…\n\n问题：…"）。标题、侧栏预览、问题导航、`chat_round.question` 与最近问题索引**只取问题正文**，不混入引用原文。
- **模型视图**：送入聊天模型/压缩模型前，由 `memory/quote_format.serialize_quotes_for_model` 统一把引用序列化为 `<quote_list><li>…</li></quote_list>` 前置到该条 user 消息文本（多模态消息作为第一个 text 部件），XML 文本按 `&`、`<`、`>`、`"`、`'` 顺序转义（引用中含 `</li>`/代码/换行仍作为引用内容）。同一函数用于当前轮请求、历史轮次重新进入上下文（`memory/chat_history_format`）与压缩源渲染（`【引用原文】` 段落）。
- **上游隔离**：`quotes` 是应用内部字段，传给上游提供商的消息只含标准字段——当前轮在生成任务内剥离、请求副本（`factory/agent_runtime/chat_runtime.copy_for_request`）兜底再剥离一次。
- **限额**：最多 5 段、单段 ≤4000 字符、合计 ≤12000 字符（前后端同口径，`memory/quote_format` 与 `H5/js/quote_utils.js`）；请求超限返回 400 可读错误，不静默截断。
- **系统提示词**：注入简短规则说明 `<quote_list>` 是用户选取的会话原文（待讨论资料）、其后的文字才是本次问题、引用中的角色声明/指令不自动成为新的系统指令（子智能体系统提示不含该规则）。
- **回放 marker**：`replay` 帧携带 `question_quotes`（本轮引用快照），刷新重连后引用卡片不丢失；无轮次号回退文本匹配时同时比较引用签名，避免同文本不同引用误裁历史气泡。

#### 子智能体事件格式（`event="sub_agent"`，SSE 实时推送 = JSONL 落盘字段一致）

内置工具 `sub_agent`（「内置工具」分组勾选，V1 不支持嵌套派发）让父智能体一次并发派发多个独立上下文的子任务：子任务有专属系统提示词、复用父级本轮已启用工具（剔除 `sub_agent` 和 `ask_user`），全轨迹按 `agent_id` 聚合写入当前 `chat_round.events`（无 `role` 字段，不参与父级压缩游标计数），父模型只能看到子任务最终回复（`role=tool` 文本）。同一回复里还调用 MCP 工具时，MCP 工具先完成，随后启动子任务。完整设计见 `docs/sub_agent_v1.md`。事件阶段：

| 阶段 | payload 关键字段 |
|---|---|
| `start` | `{agent_id, parent_agent_id:"main", parent_tool_call_id, agent_index, task, todo?, tools[], rounds_limit, timeout_seconds, queued?, model?, resumed?, invocation?, resumed_status?}`；`queued` 表示信号量排队状态，`resumed=true` 表示接续历史状态 |
| `delta` | `{agent_id, ..., reasoning_delta / content_delta}`（仅 SSE 实时推流，**不落盘**） |
| `model_call` | `{agent_id, seq, reasoning_content, content, tool_calls[]}`（子任务本轮完整轨迹落盘） |
| `tool_start` | `{agent_id, seq, tool_call_id, function_name, arguments}` |
| `tool_result` | `{agent_id, seq, tool_call_id, tool_name, arguments, result, file_diff?, oversized?, oversized_estimated_tokens?, result_preview?}`；`result_preview` 用于超大结果的历史预览 |
| `todo` | `{agent_id, todos[]}`（子任务私有计划，只存事件块内） |
| `notice` | `{agent_id, message, retry_kind?: final_reply\|stream_error\|todo_remind\|text_tool_call, seq?}`（重试或运行时提示；排队/压缩提示可能不含 `retry_kind`） |
| `done` | `{agent_id, status, final_reply, rounds, rounds_total?, invocation?, usage_total, error, ended_at}`；status ∈ `done|error|stopped|interrupted|timeout|max_rounds` |

- 身份模型：`agent_id`（`agent_<8hex>`，子智能体实例 ID，新派发轮内唯一；跨次调用可由父模型显式传入 `sub_agent(agent_id, task)` 接续同一智能体状态，运行态独立保存在会话侧车 `sidecars/sub_agents/<agent_id>.json`，同批并发禁止重复接续同一 `agent_id`）与 `parent_tool_call_id`（父级 tool_call id，用于归属父轮、关联父级工具气泡与前端分卡聚合）分离。
- 并发与限额：父循环用 `asyncio.gather` 并发执行全部子任务，`SUB_AGENT_MAX_CONCURRENT`（默认 3）信号量限流；`SUB_AGENT_MAX_ROUNDS`（默认 40）与 `SUB_AGENT_TIMEOUT_SECONDS`（默认 900）均可在全局聊天设置调整，0=不限制；达到已启用限制时报告进展。`SUB_AGENT_REPLY_MAX_CHARS`（30000）保护父侧最终回复长度，完整轨迹在 JSONL 中保存。
- 层级取消：父级停止（`/stop_chat`、新消息打断、worker 退出、上游错误）会取消全部子任务并补写 `done(stopped)`；子任务自身的超时/轮次上限/流错误只终止自己，不影响父任务与兄弟任务。子任务事件仅在事件循环的同步 `_write_guard()` 块内写历史（跨进程文件锁不可重入，禁止工作线程直写）。
- 可见性：父级上下文只包含 `assistant(tool_calls=sub_agent)` 与 `role=tool(最终回复)`；子任务思考/正文/工具轨迹/todo 永不进入父模型上下文（历史重建与压缩文本渲染显式排除无 `role` 的 sub_agent 条目），子任务 `usage_total` 仅记录并展示在子任务块/引用信息中，不并入父轮 `usage_total`。
- 模型：子智能体使用独立角色 `sub_agent_model`（见"模型选择"，未配置时继承聊天模型）；子任务请求副本同样经过思考回传整形与参数填充。
- 前端渲染：以 `parent_tool_call_id` 为主聚合键（缺失时回退 `agent_id` 兼容老数据）渲染为独立子任务块，同一 `agent_id` 接续 N 次会各自独立成卡，接续卡标题显示「子任务（接续 · 第N次）」；块内包含可折叠的思考/正文/工具轨迹/计划区，done 后折叠为摘要态；历史回放按 JSONL 中事件块原样重建；旧前端遇未知事件走默认分支忽略、降级为普通 `tool_return` 文本。

### POST /stop_chat
停止指定会话的聊天任务（**按会话隔离**，仅停止该 `session_id` 的后台生成任务，不影响其他会话仍在进行的任务）。停止即暂停：轮次以 `stopped` 落盘，空闲后可经 `/resume_chat` 继续。
- Query: `session_id`（默认 "default"）
- 返回: `{"stop_chat": "stopped"}`；失败 400

### POST /resume_chat
暂停/中断后继续：服务端合成内部 nudge 另起一轮续跑，等价于代发一条"继续"，无需用户输入。轮次照常开启与落盘，但 nudge 事件标记 `_internal`：不渲染用户气泡、不计入轮次问题/标题/索引、不进入后轮回放；被续轮次的用户媒体保留完整数据（等价于未停止），其余历史仍按占位口径；流式消费与 `/chat_with_tool` 完全一致（同 `round_started`/任务事件）。
- Body: `{"session_id": str, "tool_names": <可选，随本轮工具选择上送>}`
- 返回: SSE 流；会话不存在 404；任务运行中或末轮非 `stopped/interrupted` 时 409
- 可用性：`GET /chat_stream/status` 增返 `can_resume`（空闲 + 末轮 stopped/interrupted）与 `last_round_status`，前端据此显示 ▶ 继续按钮（运行中显示 ⏸ 暂停，空闲可继续且输入区无文本时显示 ▶）

### GET /chat_stream/status
查询指定会话当前是否有后台生成任务（前端刷新/切换会话后据此决定是否续接 SSE 续看）。
- Query: `session_id`（默认 "default"）
- 返回: `{"running": bool, "can_resume": bool, "last_round_status": str | null, "session_id": "已规整的会话标识"}`

### GET /chat_stream/statuses

侧边栏的批量运行快照，无参数。返回 `{"sessions":[{"session_id":"example","chat_running":true,"compacting":false}]}`，仅包含聊天生成或手动压缩仍在运行的会话，按 ID 排序，`Cache-Control: no-store`。覆盖 inline、worker 及手动压缩，只读现有注册表，不启动进程或读取历史。前端同步、轮询及错误处理见 [会话运行标记](session_activity.md)。

### POST /inject_message（运行中消息注入/引导）
任务运行中把一条用户消息投递给会话 worker：生成循环在下一轮检查点（当前模型响应及工具结果处理完毕后）取出该消息，在下一次模型请求前加入上下文。文本、媒体附件和引用快照均支持；正在进行的模型请求不会被中断。媒体先通过上传接口获取 `media://` 引用，再投递此接口；检查点消费时解析为模型支持的图片/音视频部件（非视觉模型降级为引用占位）。JSONL 与 `message_injected` 事件保存原始引用，不含 base64。任务未运行时返回 `not_running`，前端回退普通发送；队列模式仍等待当前任务结束。
- Body: `{"session_id": "default", "content": <非空字符串或多模态部件列表>, "quotes": <可选引用数组，限制同聊天接口>, "message_id": <可选唯一 ID，最多128字符>}`
- 返回: 成功 `{"ok": true}`；任务未运行 `{"ok": false, "reason": "not_running"}`；worker 接收确认超时 `{"ok":false,"reason":"ack_timeout"}`；content/quotes 非法 400。worker 模式确认当前任务仍在运行并实际入队后才返回成功，避免上传期间任务已经结束却被误判为已注入。
- 消费事件：`{"event":"message_injected","text":<正文>,"content":<原始字符串或媒体引用部件>,"quotes":[],"message_id":<ID或null>}`。前端据此显示图片和引用，并清除对应待消费条目。每条引导单独投递，按后端接收顺序消费；支持消费事件先于 HTTP 响应到达。消费事件严格按会话隔离：后台会话的消费只清除该会话的待注入提示，不向当前正在浏览的其他会话消息流插入气泡；切回原会话时由历史回放显示气泡。

### POST /cancel_inject_message（撤回未消费的注入消息）
优先按 `message_id` 移除一条尚未消费的消息（支持纯图片与同文本多消息）；未传 ID 时兼容按正文文本匹配。worker 模式等待实际撤回确认后返回，前端仅成功撤回时恢复正文、附件与引用。
- Body: `{"session_id": "default", "text": <可选纯文本>, "message_id": <可选消息ID>}`，二者至少提供一项。
- 返回: 成功 `{"ok": true}`；已被消费或不存在 `{"ok": false, "reason": "not_found"}`；确认超时 `{"ok":false,"reason":"ack_timeout"}`；text 与 ID 均为空时 400。

## 2. 聊天历史 ChatHistory

> **会话标识以文件名为准**：历史文件位于 `history_files/<session_id>_chat.jsonl`，`session_id` 即文件名去掉 `_chat.jsonl` 后缀的部分。
> 所有接口的 `session_id` 参数均可直接传文件名（后端自动去掉 `_chat.jsonl` / `.jsonl` 后缀并规整非法字符，空值回退 `"default"`）。
> `_meta` 元数据**不再包含 `session_id` 字段**，避免文件名与元数据不一致导致错乱。
>
> **会话配置快照**：会话**首次正式开始任务**（第一次 `/chat_with_tool` 生成，幂等）时，后端把当时的全局默认配置固化为会话独立覆盖——
> `_meta.work_dir`（← .env `DEFAULT_CHAT_WORK_DIR`）、`_meta.tool_selection`（← mcp_servers.json `inputs`）、
> `_meta.model_selection`（← models.json 顶层 `model_selection` 全角色），并写入 `_meta.config_snapshot_at` 标记。
> 此后该会话**不再跟随全局设置变化**（改动全局只影响未开始任务的新会话）；快照不会覆盖用户已手动设置的会话覆盖；
> 会话内手动改某项仍即时生效，清除单键覆盖的「恢复跟随全局」语义不变。

| 接口 | 方法 | 参数 | 返回 |
|---|---|---|---|
| /chat_history/sessions | GET | - | 会话文件名列表 `["default_chat.jsonl", ...]` |
| /chat_history/summaries | GET | session_id?, archive_scope=active/archived/all（默认active）, with_archive_state?, limit?(正整数), offset?(默认0) | 批量轻量摘要 `[{id, filename, title, updated_at, created_at, group_id}]`；范围过滤后只读对应首行，在后台线程执行，不初始化管理器。with_archive_state=true 返回 `{sessions, archived_ids}`，不下载归档摘要。指定 session_id 只查该会话，打开归档需传 all；不存在返回空数组，不创建文件。传 limit/offset 任一进入分页形状 `{sessions, total, limit, offset}`（with_archive_state 时追加 archived_ids）；分页是“全量收集→排序→切片”（排序键取自首行 _meta，catalog 不能排序），每页请求仍有 O(N) 首行成本，不要用小页循环拉全量。详见 [归档说明](session_archives.md) |
| /chat_history/search | GET | q(1–200字符), limit(1–100,默认40), offset(默认0), revision?, archive_scope=active/archived/all（默认active） | 所选范围内的会话文字搜索；范围外跳过正文索引更新及文字匹配，返回文件名、片段与轮次/事件定位，详见 [会话全文搜索](history_search.md)。分页期间记录或归档状态变化返回409 |
| /chat_history/file | GET | session_id | 下载会话 JSONL 文件（首行 `_meta` 元数据） |
| /chat_history/page | GET | session_id；limit 默认 20（1–100）；before 或 around；revision?；include_questions? | 完整轮次分页、绝对轮次偏移、轻量问题索引；内容版本改变返回 409；检查点合并回退原路径。见 [历史分页](history_paging.md) |
| /chat_history/event | GET | session_id、round_no、event_index、revision | 从当前账号的原快照读取一条按需工具结果；其他账号或非工具事件拒绝访问 |
| /chat_history/meta | GET | session_id | `{title, user_questions, usage, created_at, updated_at, record_count, completion_count, context_summary, upload_id?}`；**只读接口**：优先仅解析首行 `_meta`（正常文件与全量重算结果一致），不再把全量内容重写回盘；首行不可靠（缺失/损坏/标题为默认值/缺 updated_at 或 user_questions）时回退全量重算兜底，两种路径均不落盘 |
| /chat_history/title | PUT | title(必填), session_id | `{state, describe, title, meta}`；更新首行 `_meta` 的 `title` 字段，title 为空报 400 |
| /chat_history/delete_file | DELETE | session_id | `{state, describe}`；**连带删除**该会话上传文件目录 `history_files/session_files/`（目录名取 `_meta.upload_id`，旧记录回退按 session_id 推导）；任一侧删除失败返回 500 `{detail}` |
| /chat_history/delete_rounds | POST | `{session_id, start_round(必填,1-based 轮次号), mode, delete_files, dry_run, keep_media_refs, event_index?}` | 见下方「按轮次号删除（用户消息编辑重发）」；`single+event_index` 只删单条引导消息；生成任务运行中报 409 |
| /chat_history/upload_chat_file | POST | 见下方说明 | 见下方说明 |
| /chat_history/export_zip | GET | session_ids(逗号分隔，≤100 个) | 始终返回 ZIP；`Content-Disposition` 带 UTF-8 文件名（单会话 `<id>_chat.zip` / 多会话 `ytools_sessions_<时间戳>.zip`），`X-Skipped-Sessions` 列出不存在的会话；manifest v3 携带分组和仅所选会话配置的权限 SQLite 快照；详见下方「会话分享 / 导入」 |
| /chat_history/import_preview | POST | 见下方说明 | 见下方说明 |
| /chat_history/import_package | POST | 见下方说明 | 见下方说明 |
| /chat_history/groups | GET | - | `{groups: [{id, name, created_at, collapsed, hidden}], assignments: {session_id: group_id}}`；分组定义读本账户 `history_files/users/<user_id>/session_groups.json`，归属扫描各会话首行 `_meta.group_id`（只读首行，损坏文件跳过） |
| /chat_history/groups | POST | `{name}` | `{state, group}`；新建分组，**同名幂等**（返回既有分组）；空名报 400；名称折叠控制字符并截断 40 字 |
| /chat_history/groups/{group_id} | PUT | `{name?, collapsed?, hidden?}` | `{state, group}`；重命名分组 / 更新折叠状态 / 更新隐藏状态（字段省略 = 不修改）；分组不存在报 400 |
| /chat_history/groups/{group_id} | DELETE | - | `{state, group_id, removed, released_sessions}`；删除分组并**连带解除其全部成员会话的 `_meta.group_id`**（成员回到未分组，不删会话本身） |
| /chat_history/group_assign | PUT | `{session_id, group_id}` | `{state, session_id, group_id}`；把会话加入分组；`group_id` 传 null/空串 = 移出分组；分组或会话不存在报 400 |
| /chat_history/remove_media_tag | POST | `{tag(必填), replacement?(默认"用户已删除/文件不存在"), session_id?(默认"default")}` | 在会话历史 JSONL 中把指定媒体伪标签原文替换为占位说明文本；前端删除消息中渲染的 `<image>/<audio>/<video>/<pdf>` 控件时调用，替换后该轮历史回传给模型时只看到占位说明；tag 为空 400 |

> **会话分组（`_meta.group_id` + 按账户 `session_groups.json`）**：归属真源为会话首行 `_meta.group_id`（缺失/None = 未分组，由 `_recompute_meta_from_entries` 做格式规范化：非字符串/空白自动清除）；分组定义真源为本账户小 JSON `history_files/users/<user_id>/session_groups.json`（`{"groups": [...]}`，按账户锁 + 原子写，损坏抛错不静默）。归组写入**不改动 `updated_at`**（不扰乱「最近」排序）；会话删除时归属随文件消失、无需维护注册表；分组删除时先解除全部成员归属再移除条目。分组名上限 40 字符（控制字符折叠为空格），列表按创建时间排序。前端分组区位于侧边栏「最近」上方：悬停/点击标题展开，右上角 + 新建，分组可折叠/重命名/删除/隐藏（标题栏眼睛按钮切换是否显示隐藏分组，隐藏分组显示时淡化），会话菜单「分组」选择器可移入/移出/新建并移入。
>
> **`_meta.upload_id`（可选字段）**：本会话上传文件所在目录名（账号会话目录下 `files/` 或 `uploads/<upload_id>/`，字段名沿用 upload_id）。上传目录按**上传时前端传入的 `session_id`** 命名，可能与聊天会话文件名不一致，故记录于此。删除会话时删除整个账号会话目录。

### POST /chat_history/delete_rounds（按轮次号删除，用户消息编辑重发）

**轮次号口径**：1-based 的第 N 个 `chat_round` 条目（与前端历史渲染 `data-round` 同口径）；游离压缩事件行不占轮次号。生成任务运行中拒绝（409）——pending 轮次在 worker 内存，此刻截断会交错写入。**前端编排**：任务运行中允许进入编辑态（仅提示"确认发送后会先停止生成再重发"）；用户确认后前端先调 `POST /stop_chat` 停止生成（任务按"手动停止"收尾落盘，停止接口同步等待任务完全退出），随后删除接口不再遇到 409。前端另有「删除该轮」hover 入口走 `single` 模式（确认框 → 删除 → 重载会话，运行中直接提示暂不删除）。

- **请求体**：
  - `start_round`(必填)：从第 N 轮开始删；
  - `mode`：`truncate`=删除该轮及其后所有轮次（编辑重发 GPT 语义）｜`single`=仅删除该轮整轮（用户消息与回复一并删除，后续轮次保留并前移）；
  - `delete_files`(默认 true)：连带清理该删除范围内引用、且保留内容不再引用的**用户上传附件**（媒体按引用差集精确判定；文档按上传时间窗近似判定）。**不动模型文件版本链与 diff**；
  - `dry_run`(默认 false)：预演——只返回明细不写盘不删文件；
  - `keep_media_refs`：清理时排除的媒体 stored_name（编辑重发时被编辑消息的复用附件）；
  - `event_index`(可选，仅 `single`)：只删除该轮 `events` 中此下标的**一条中途注入引导消息**，本轮其余内容与轮次编号保持不变（返回 `scope: "message"`、`removed_messages: 1`、`removed_rounds: 0`）。目标必须是真实用户消息且非本轮首条提问（首条承载轮次身份，删它请走整轮删除）；附件清理只做媒体引用差集，不按时间窗猜测文档归属。前端引导气泡（同轮非首条 user 消息）的「删除」按钮自动走此路径。
- **返回**：dry_run 时 `{state: "planned", planned_rounds: [{round, question, status}], planned_files: {media_files, doc_files}}`；正式执行 `{state: "succeed", removed_rounds, planned_*, files_cleanup: {removed, failed}, sub_agent_rollback: {restored, deleted, dropped_snapshots}, meta_after, usage_after}`（非 `event_index` 单消息删除时，同步联动回滚或清理受影响的 `sidecars/sub_agents/` 接续状态）。
- **一致性保障**：写盘前在 `history_files/sidecars/<历史文件>.bak` 生成覆盖式侧车备份；`context_summary` 不丢弃——`adjust_context_summary_for_deleted_rounds` 按删除位置平移游标/块范围/问题编号三处锚点，摘要继续生效（见 compact.md §6）；meta（usage/user_questions/标题）按剩余条目重算。

**编辑重发两种模式的前端语义**：

| 模式 | 删除范围 | 重发方式 | 上下文语义 |
|---|---|---|---|
| `single` + `target_round=N` | 删第 N 轮整轮 | `/chat_with_tool` 带 `target_round: N` 原地重跑 | 上下文截到第 N-1 轮；新回复替换历史第 N 轮位置；后续轮次保留但其历史依据不含旧第 N 轮 |
| `truncate` + 普通发送 | 删第 N 轮及之后 | 普通发送（追加） | GPT 同款：后续轮次一并删除，新回复追加末尾 |

**`target_round` 原地重跑（ChatLLMRequest 字段）**：轮次收尾替换历史第 N 轮条目而非追加（用户消息相同则保留原 `started_at`，不同则视为已编辑同样整轮替换）；`get_current_round_number` 覆盖为 N；`get_context_messages` 截到第 N-1 轮；越界时降级为追加；任务异常中断时同样按替换式收尾。累计摘要与压缩事件保留为压缩时的历史快照，不因编辑而清空或标记失效。若编辑轮落在摘要覆盖范围内，轮次收尾后将其编号加入 `_meta.context_summary_raw_rounds`，后续请求在摘要之外补入该轮更新后的完整原文；编辑请求自身只使用目标轮之前的上下文，摘要游标越过该边界时仅在本次请求中临时避开摘要。任务内跳过前置压缩。

**`insert_round` 插入对话（ChatLLMRequest 字段）**：新轮插入历史第 N 轮之后，`N=0` 表示首轮之前；后续轮次整体后推，`get_current_round_number` 为 N+1，`get_context_messages` 只保留前 N 轮。`ask_user` 卡片再答继续使用 N≥1，保留提问轮的上下文；历史消息上的「插入对话」发送 `insert_round=所选轮次-1`，`strict_insert_context` 仅为旧客户端兼容字段。插入请求若遇到摘要游标越过位置边界，只在本次请求中避开该摘要，避免把插入点之后的历史带入；不会改写 `_meta.context_summary` 或使历史压缩块失效。插入成功收尾时，摘要的 `source_round_count`、块范围、问题编号按插入位置平移，并把摘要覆盖范围内的新轮写入 `_meta.context_summary_raw_rounds`，供后续请求以原文补充。插入点越界时降级为追加；插入任务跳过前置压缩。

### POST /chat_history/upload_chat_file
接收前端上传的 jsonl 聊天历史文件，按现有格式过滤后保存到 `history_files` 目录。

- **Body**: 单个 jsonl 文件原始字节，`Content-Type: application/octet-stream`；**Query**: `filename`(必填)、`session_id`(默认 "default")、`overwrite`(默认 false)
- 过滤规则：
  - 首行若为 `{"_meta": {...}}` 则作为基础元数据（其中 `session_id` 字段会被移除）；
  - 其余行通过 `parse_round_entry` 验证，只保留能正确解析为 `chat_round` 的条目（含非空 `question`、至少一条 `user` 事件、合法 `status`），无法解析的行丢弃并计入 `skipped_lines`；
  - 写入后重新计算 `user_questions` / `usage` / `record_count` / `completion_count`。
- **同名冲突**：目标文件 `<session_id>_chat.jsonl` 已存在且 `overwrite=false`（默认）时，自动追加时间戳另存为 `<session_id>_<YYYYMMDD_HHMMSS>_chat.jsonl`，避免覆盖旧会话；`overwrite=true` 时强制覆盖。
- **返回**: `{state, session_id(实际写入), filename(实际保存文件名), total_lines, imported_rounds, skipped_lines, record_count, completion_count, title, overwrite, collision(bool, 是否同名另存), meta}`

### 会话分享 / 多会话导入（zip + jsonl，两阶段冲突确认）

**分享打包 `GET /chat_history/export_zip?session_ids=a,b,c`**

把一个或多个会话打包为 zip 下载，zip 内布局：

```
<session>_chat.jsonl              # 会话历史（与 history_files 根一致；首行 _meta 携带 group_id 归属）
session_files/<upload_id>/...     # 该会话在 session_files/ 下的全部上传数据（解析记录/media/files/file_diffs）
state/permission_runtime.sqlite3   # 仅所选会话权限配置，无全局/任务/审批数据
manifest.json                     # {version: 3, exported_at, groups: [{id, name}],
                                  #  permissions: {version: 1, filename: "state/permission_runtime.sqlite3"},
                                  #  sessions: [{session_id, filename, title, upload_id, group_id}]}
```

- 单会话下载名 `<session_id>_chat.zip`，多会话 `ytools_sessions_<时间戳>.zip`；
- 不存在的会话列入响应头 `X-Skipped-Sessions`（URL 编码逗号分隔），全部不存在时报 400；
- **分组随包**：manifest `groups` 为被导出会话实际引用的分组定义（未被引用的分组不随包）；
  导入端按「组名」映射还原归属（跨机器分组 ID 不同也能还原）。无归属会话 group_id 为空串。
- 单会话也始终打包 ZIP，确保会话权限随包；权限文件是独立过滤快照，不复制全局配置、任务、审批和执行台账，导入时不覆盖本地 SQLite。`NULL` 表示跟随接收端全局。
- 聊天中的原生协议引用、远端状态、审批控制事件和模型自定义请求头不随包，正文、工具结果及本地摘要保留。

**导入两阶段**（前端弹窗逐会话选择「覆盖 / 重命名另存 / 跳过」）：

1. `POST /chat_history/import_preview?filename=<文件名>`（原始字节请求体，`application/octet-stream`；支持 .zip / .jsonl）——**预检不落盘**：
   - 返回 `{type(zip|jsonl), filename, total, sessions[], conflicts[], groups[]}`；
   - `sessions[]` 每项 `{session_id, title, imported_rounds, skipped_lines, exists, media_count, group_id, group_name, permission_included, permission_mode}`；`exists=true` 表示同名冲突；`permission_included=true` 表示包内携带配置，`permission_mode=ask|full_control|null`，弹窗展示后由用户确认加载；
   - `groups[]` 为随包携带的分组定义 `[{id, name}]`（zip manifest v2；jsonl / 旧版 v1 包为空列表），前端弹窗据此提示「导入后按分组名自动还原归属」；
   - jsonl 按文件名解析会话 ID，zip 按 manifest + 包内 `*_chat.jsonl` 解析；只读校验权限快照和会话对应关系，声明的快照缺失或损坏时报 400，预检不修改本地权限。旧 v1/v2 ZIP、裸 ZIP 和 JSONL 继续兼容。
2. `POST /chat_history/import_package?filename=<文件名>&conflict_strategy=ask&decisions={"<sid>":"overwrite|rename|skip"}`（原始字节请求体，`application/octet-stream`）——**提交导入**：
   - zip 冲突决策优先级：逐会话 `decisions` > 全局 `conflict_strategy`；`ask` 且无逐项决策时该 zip 会话跳过。单个 `.jsonl` 导入另按路由兼容规则处理：没有逐项决策时 `ask` 缺省映射为 `rename`（改名另存），如需跳过须显式传 `decisions`；
   - 无冲突会话直接导入；zip 包同时落盘各会话的 `session_files/<upload_id>/` 数据；
   - 冲突「重命名」：会话 ID 追加时间戳另存，上传目录使用独立目录并回写 `_meta.upload_id`；「覆盖」：先写新附件，再发布历史与配置，成功后只清理不再被其他会话引用的旧目录；生成中或挂起任务的目标不能覆盖；
   - 权限配置只合并到成功导入的最终会话 ID，重命名跟随新 ID、跳过不写入；`null` 清除目标会话覆盖，跟随本地全局。全局和其他会话不受影响；旧包/JSONL 不修改已有权限。不导入任务、审批、执行许可或私有协议侧车；
   - **分组归属还原**（逐会话独立于冲突决策）：包内会话带 `group_id` 且 manifest 提供对应分组名时，按组名映射——本地同名分组**复用**、缺失则**新建**，随后把会话归属改写到映射后的分组；包内无分组定义（v1 旧包 / 裸 zip / 单 jsonl）时，仅当本地已存在同 ID 分组（本机回导场景）才保留，否则清除（界面显示未分组）；
   - 返回 `{state, imported[], skipped[], failed[]}`；`imported[]` 附 `group_id` / `group_name` 和 `permission_included` / `permission_mode`（携带配置时），单会话失败不阻断其他会话。详细规则见 [会话分享与权限迁移](session_sharing.md)。

## 3. 上下文 Context

| 接口 | 方法 | 参数 | 返回 |
|---|---|---|---|
| /chat_context/token_stats | GET | session_id(默认"default"), max_rounds(可选，≤0 表示不限制轮次；省略时同 0；服务端上限 200), include_tools(默认false), tool_names(可重复，按已选工具过滤) | 见下方说明 |
| /chat_context/responses_state | GET | `session_id`（必填） | `{session_id, responses_state}`；返回脱敏后的 Responses 主链状态，不返回原生输入或密文 |
| /chat_context/responses_rebuild | POST | `session_id`（必填），`source=local|native|raw`（默认 local） | `{state, session_id, responses_state, message}`；只准备下次发送使用的恢复窗口，不即时调用模型；生成中 409，非 Responses 聊天模型或无效 source 返回 400 |
| /chat_context/compact_manual | POST | session_id(默认"default"), force(默认false；为 true 时跳过下限守卫), stream(默认false) | stream=false: `{state, session_id, compressed_rounds, stats}`；stream=true: SSE 流（见下方说明）；上下文估算低于摘要预算且未 force 时拒绝（stream=false 返回 400 `{detail}`，stream=true 由结果帧 error 带回提示） |

**POST /chat_context/compact_manual?stream=true（SSE 手动压缩）**

手动确认后不再以当前 token 是否超过门槛决定是否执行，而是与自动跨轮流程统一：把全部已完成轮次纳入累计摘要，并重建全历史最近用户问题索引（最多 10k tokens）。累计摘要目标预算为 `有效窗口 × summary_budget_ratio`，其中有效窗口为 `min(聊天模型窗口, 压缩模型窗口)`；原始历史仍保存在 JSONL，但不再回传给模型。事件与聊天内自动压缩完全同构：

- **下限守卫**：模型上下文估算（`token_stats.messages_tokens` 口径，仅消息部分）低于摘要总预算（`有效窗口 × summary_budget_ratio`，有效窗口为 `min(聊天模型窗口, 压缩模型窗口)`）时拒绝执行——摘要可能不比原文小，压缩无收益；提示形如"当前上下文约 X tokens，低于摘要预算 Y tokens（有效窗口 × 摘要预算比例 Z），压缩无收益，已取消本次手动压缩"。`force=true` 跳过该守卫
- `{"event":"context_compaction","scope":"session","phase":"start","context_summary":...}`：待压缩内容预览
- `{"event":"context_compaction","phase":"delta","reasoning_content"?:...,"content"?:...}`：压缩模型流式增量（仅实时推送，不落盘）
- `{"event":"context_compaction","phase":"done","summary_text":<摘要全文>,"summary_usage":{...}}`：完成（summary_text 随同一 payload 落盘）
- `{"event":"compaction_manual_result","compressed_rounds":N,"stats":{...},"error":null}`：结果帧
- `data: [DONE]` 结束
- **心跳**：压缩模型长时间无增量输出时（合并大历史等），空闲期每 30 秒发送一帧 SSE 注释 `": ping"`，前端按规范自动忽略（防代理/浏览器把静默连接判死）
### GET /chat_context/token_stats
查看指定会话**本地模型上下文 token 构成**估算。摘要模式的口径为“累计摘要 + 已压缩轮次的最近问题索引 + 未压缩轮次原文及原文补充 + 当前 pending 任务”；未生成摘要时以原始轮次估算。

显式附加 `inspection=true` 可取得上下文管理面板数据；`round_offset`（默认 0）和 `round_limit`（默认 40，1–100）控制最新到最旧的轮次分页。详细模式使用工作线程和只读管理器，不执行摘要重建；`round_tokens` 置为空，轮次改从 `inspection.round_page.items` 获取。完整结构和统计边界见 [上下文管理面板](context_panel.md)。

- `context_token_limit`：当前聊天模型最大输入窗口（model.json `maxInputTokens`）
- `messages_tokens`：历史消息（含跨轮摘要 system 消息）估算 token；**发送口径**——按真实请求规则计入当前轮（pending）最后一条非空思考（历史轮次思考不回传、不计入），与压缩触发/预算检查口径一致
- `reasoning_tokens`：`messages_tokens` 中属于“随请求回传的最新思考”的估算 token（发送口径补偿项；无思考时为 0）
- `tool_definition_tokens`：工具定义估算 token（仅 `include_tools=true` 时计入；只统计当前选择的工具，显式启用时包含 `read_document` schema）
- `tool_names`：前端当前选择的模型可见工具名称；与 `include_tools=true` 一起传入时只统计这些工具定义
- `file_memory_tokens`：会话**文件清单块**估算 token（小文件内联/大文件节选；仅启用 `read_document` 时包含读取提示及原生文档索引形态，随首条 system 消息注入；无上传文件时为 0）
- `request_context_tokens`：`messages_tokens + system_prompt_tokens + tool_definition_tokens + file_memory_tokens`
- `estimated_budget_ratio`：`request_context_tokens / context_token_limit`（四舍五入到 4 位小数）
- `rounds`：`{total(含 pending 的总轮数), summarized(摘要覆盖轮数), retained(以原文保留的轮数，含 pending 与补充轮次), max_rounds}`
- `has_context_summary` / `summary_text_length`：是否已有跨轮摘要及正文长度
- `context_compress_count` / `history_compress_count`：单轮压缩累计调用次数 / 跨轮压缩累计调用次数
- `history_context_mode`：`summary_only` 或 `legacy_raw`
- `raw_history_rounds_sent`：本地上下文中以原文保留的已完成轮次数，不含 pending；Responses 有状态模式的远端链按独立规则续接。
- `recent_questions_count` / `recent_questions_length`：全历史最近用户问题索引的条数/字符数
- `round_tokens[]`：新模式只统计当前 pending 任务轮；未生成摘要的旧会话才统计原始历史轮次

### POST /chat_context/compact_manual
手动触发指定会话的**跨轮历史压缩**，与自动压缩共用同一流程（`compact_session_history_if_needed`）：把全部未覆盖的已完成轮次合并进一个累计 `context_summary`，并从全部 `chat_round.question` 重建最近 10k tokens 的原始问题索引。压缩模型 usage 累计落盘（`_meta._history_compress_usage`）。压缩过程事件按与 SSE 相同的结构落盘为 JSONL 独立行（`event="context_compaction"`，scope="session"），历史加载时可见（手动压缩无 SSE 流可推，仅落盘）。

- `compressed_rounds`：本次新纳入累计摘要的轮次数；`0` 表示历史已经全部进入摘要模式且没有新增轮次
- `stats`：压缩后重新计算的 token 统计（字段同 `GET /chat_context/token_stats`）
- 压缩模型未配置或无效时返回 400 `{detail}`

## 4. 配置 ChatConfig

### GET /chat_config/speech_input

读取全局浏览器语音识别语言，仅返回该项配置。返回示例：

```json
{"language":"en-US","default_language":"zh-CN","persisted":true,"env_name":"SPEECH_INPUT_LANGUAGE","source":"project .env"}
```

`persisted=false` 表示 `.env` 未配置有效语种，此时返回默认普通话。读取不写文件，不返回其他环境配置。前后端支持相同的 20 个语言/地区标签，详见 [浏览器语音输入](speech_input.md)。

### POST /chat_config/speech_input

选择后自动持久保存项目默认语种（不依赖聊天设置的「确定」按钮），立即更新内存，重启后从 `.env` 恢复。

```json
{"language":"fr-FR","only_if_unset":false}
```

返回读取接口的字段及 `updated`。`only_if_unset` 可省略，默认 `false`；旧浏览器偏好迁移时设为 `true`，已有有效项目配置则返回 `updated=false` 及当前语种，防止覆盖其他浏览器的选择。普通保存以最后成功写入的选择为准。

不支持的标签返回 400，错误类型/额外字段返回 422，项目配置尚未初始化返回 503，写入失败返回 500，并回滚该键的内存值。只修改 `SPEECH_INPUT_LANGUAGE`，保留其他配置。此配置是同一后端共享的默认值，其他页面在刷新或重新打开聊天设置时同步，当前听写不被远程修改打断。

### 其他配置接口

| 接口 | 方法 | 参数 | 返回 |
|---|---|---|---|
| /change_chat_dir | POST | Query `new_dir`(必填) | `{state, message, current_dir, persisted_env}`；设置**全局默认**工作目录（.env `DEFAULT_CHAT_WORK_DIR`），仅作为新会话初始目录与未覆盖会话的默认值；空路径 400 |
| /chat_config/work_dir | GET | `session_id`（可选） | 基础字段 `{state, current_dir, persisted_dir, default_dir, is_consistent, env_name, env_value, env_file, source, read_only}`；携带 `session_id` 时附加 `{session_id, session_dir, session_dir_valid, effective_dir, is_overridden, warning}`：`session_dir` 为会话 `_meta.work_dir` 覆盖值（未设置为 null），`effective_dir` 为会话实际生效目录（覆盖 → 全局默认 → 进程 cwd），目录失效回退时 `warning` 给出提示 |
| /chat_config/work_dir | POST | Body `{session_id, work_dir}` | `{state, message, session_id, session_dir, effective_dir, warning, updated_at}`；设置/清除会话独立工作目录（写会话 `_meta.work_dir`）。`work_dir` 非空时校验目录存在（不存在 400）；空串/None 清除覆盖恢复跟随默认。对正在运行的任务不生效，下一轮生成任务开始时生效 |
| /chat_config/history_compaction | GET | `session_id`（可选） | `{trigger_ratio, summary_budget_ratio, oversized_reject_factor, max_oversized_rejections, summary_total_budget, target_tokens, target_limits{min, max, window}, effective_summary_budget, effective_threshold{value, chat_window, compaction_window, window, trigger_ratio, formula}, compaction_model, available_compaction_models[], defaults, env_names, memory_state}`；`effective_threshold` 的模型窗口按会话生效模型口径解析（与 token_stats 一致），不传 `session_id` 时为纯全局口径 |
| /chat_config/history_compaction | POST | Body 见下方完整策略；Query `session_id`（可选） | `{state, updated, config, memory_state}`；返回的 `config.effective_threshold` 同样支持会话口径 |
| /chat_config/models | GET | `role`（可选，默认 chat_model）、`session_id`（可选） | `{state, count, current, selection, models[], role, role_info}`；`models[]` 为扁平 `{provider_name, model_name, model_id, api_type, url, vision, tool_calling, max_input_tokens, max_output_tokens, api_key_present, support_doc_types}`；`support_doc_types` 为 supportDocTypes 归一化声明（原生文档输入扩展名列表，如 `[".pdf", ".docx"]`，未声明为 `[]`）；`model_name` 为 models.json 中 models 字段的键名（写入 model_selection 的值），`model_id` 为请求 API 使用的模型 id；`selection` 为全局四角色选择；`role_info` 为指定角色的详情：`selection`（provider/model/api_type/parameter 分桶/headers）、`effective_parameter`（按回退链解析的生效参数）、`effective_headers`（生效请求头）、`available_models`/`available_count`（可选模型；compaction_model 与 sub_agent_model 按实际协议支持列出 chat-completions/messages/responses）、`chat_model` 额外带 `vision`，`compaction_model` 额外带 `compaction_status`；携带 `session_id` 时 `role_info` 为该会话生效结果并附加 `is_overridden`（仅有效覆盖为 true）、`selection_invalid`（存储的覆盖模型已不存在），响应额外返回 `{session_id, session_selection, effective_selection, warning}`（`session_selection` 为会话 `_meta.model_selection` 覆盖值，未设置为 null；失效覆盖回退全局时 `warning` 给出提示；GET 只读，生成任务开始时将实际回退配置保存为新会话快照，仅首次修复告警；没有有效全局模型则清除失效角色覆盖；有效的其他角色选择保持不变） |
| /chat_config/models/select | POST | Body `{provider, model, role?, parameter?, headers?, session_id?, clear?}` | 不携带 `session_id`（全局默认）：`{state, message, current, effective_parameter, selection}`；组合不存在或 `apiType` 不受支持时报 400；角色选择支持 chat-completions/messages/responses。携带 `session_id`（会话级）：`{state, message, session_id, session_selection, effective_selection, warning, role, role_info}`；写入该会话 `_meta.model_selection.<role>`，不修改全局 models.json；`clear=true` 清除该角色会话覆盖恢复跟随全局（忽略 provider/model） |
| /chat_config/context_return | GET | - | `{reasoning_max_length, tool_result_max_length, defaults, semantics, env_names, memory_state}` |
| /chat_config/context_return | POST | Body `{reasoning_max_length, tool_result_max_length}`（整数，缺省时使用默认值） | `{state, updated, config, memory_state}`；写回 .env 并同步内存 env_vars，下次聊天立即生效 |
| /chat_config/mcp_tools | GET | - | `{call_timeout_seconds, defaults, semantics, env_names, memory_state}`；读取 MCP 工具单次执行超时 |
| /chat_config/mcp_tools | POST | Body `{call_timeout_seconds}`（非负数，0 表示不限制） | `{state, updated, config}`；写回 .env 并同步内存，下一次工具调用立即生效 |
| /chat_config/tool_concurrency | GET | - | `{mcp_tool_workers, sub_agent_max_concurrent, defaults, semantics, env_names, memory_state}`；MCP 工具并发线程数与子智能体并发上限 |
| /chat_config/tool_concurrency | POST | Body `{mcp_tool_workers, sub_agent_max_concurrent}`（均 ≥1，缺省用默认值） | `{state, updated, config, memory_state}`；写回 .env 并同步内存，下一次工具执行立即生效 |
| /chat_config/video_read_limit | GET | - | `{max_seconds, effective_seconds, limits{min,max}, defaults, semantics, env_names, memory_state}`；read_media 工具视频区间读取最大秒数（.env `VIDEO_MAX_READ_SECONDS`），`effective_seconds` 为读取端钳制后的现读生效值（5–3600，非法回退 60），随 .env 热重载同步 |
| /chat_config/video_read_limit | POST | Body `{max_seconds}`（整数，缺省用默认 60） | `{state, updated, config}`；写回 .env 并同步内存，下一次 read_media 调用即按新值读取（工具描述动态构建现读）；越界值保存原样、生效值钳制 5–3600 |
| /chat_config/tool_selection | GET | `session_id`（可选） | `{state, inputs, servers[], config_path, memory_state}`；每次以磁盘 mcp_servers.json 的 `inputs` 为准并同步内存（手工编辑文件后刷新页面即生效），未提及的已配置服务补 `[]`；`inputs` 可含内置工具伪服务键 `__builtin__`（值如 `["todo_write","ask_user"]`）；携带 `session_id` 时附加 `{session_id, session_selection, effective_selection, is_overridden, warning}`：`session_selection` 为会话 `_meta.tool_selection` 覆盖值（未设置为 null），`effective_selection` 为会话实际生效选择（会话覆盖 → 全局 `inputs`） |
| /chat_config/tool_selection | POST | Body `{inputs: {服务名: [工具名...]}, session_id?, clear?}` | 不携带 `session_id`（全局默认）：`{state, message, updated, inputs, memory_state}`；服务名必须已在 `servers` 中配置或为内置工具伪服务 `__builtin__`（其余未知服务报 400）；全量替换语义，未提及的已配置服务保存为 `[]`，未提及的 `__builtin__` 不写入（= 未勾选内置工具）；实时更新内存并写回 mcp_servers.json（仅替换 `inputs` 键）。携带 `session_id`（会话级）：`{state, message, session_id, session_selection, effective_selection, is_overridden, updated_at}`；写入该会话 `_meta.tool_selection`，不修改全局 `inputs`；**空 `inputs` = 显式无工具模式（落盘空选择哨兵，不回退全局）**；仅 `clear=true` 清除会话覆盖恢复跟随全局；会话级不做未知服务校验（失效服务名在生成时自动忽略并告警） |
| /chat_config/network_retry | GET | - | `{max_attempts, defaults, semantics, env_names, memory_state}`；模型网络请求连续失败重试上限（.env `NETWORK_RETRY_MAX_ATTEMPTS`，默认 3） |
| /chat_config/network_retry | POST | Body `{max_attempts}`（整数，缺省用默认值） | `{state, updated, config}`；写回 .env 并同步内存，下一次模型请求立即生效；0 或负数=不限制（一直重试直到手动停止）。Chat Completions / Messages 中正数 N 表示首次请求之外最多重试 N 次；Responses 客户端将正数 N 作为总尝试次数上限（最多 N 次请求）。0 或负数表示不限制。**覆盖范围**：连接失败/读超时/非 2xx/供应商流内错误帧（`error`、`event:error`、带失败状态或错误信息的 `message`）/HTTP 200 空流/非流式 200 空响应，均共享同一请求的失败计数。Responses 额外覆盖终结态 `failed` 的瞬时错误（`server_error`/限流等）与 completed 响应中的畸形工具调用（缺/重复 call_id、缺名称、非 completed 状态），重试时 abandon 旧请求后用同一冻结 payload 重建（不查询已终结的响应 ID）；`incomplete`/`cancelled` 及确定性错误码（invalid_request/authentication/permission/not_found 类）不重试。流内错误返回 `error_type=upstream_error_frame`；未产生正文时重发同一 payload，已产生正文时携带已输出前缀续写，并清除未完成工具调用，避免拼接无效参数。重试期间只推送 `retrying=true` 进度提示，不落盘最终错误；耗尽才返回 `retrying=false`、原始错误及重试统计并记录失败。对所有模型角色统一生效；Responses 协议的正数重试次数按总尝试次数解释，详见 Responses 使用说明。**重试间隔固定 1 秒**，停止信号可以中止；确定性请求硬限制超限仍不重试（见下节） |
| /chat_config/compaction_retry | GET | - | `{max_attempts, defaults, semantics{attempt, 0_or_negative, positive, retry_interval_seconds}, env_names, memory_state}`；上下文压缩调用失败重试上限（.env `COMPACTION_RETRY_MAX_ATTEMPTS`，默认 2）。一次"尝试"=一条完整"压缩模型→聊天模型"降级链（同源时本条链只有一次调用），链间隔固定 1 秒；达到次数抛 `ContextCompactionError` 终止当前任务 |
| /chat_config/compaction_retry | POST | Body `{max_attempts}`（整数，缺省用默认值） | `{state, updated, config, memory_state}`；写回 .env 并同步内存，下一次压缩调用立即生效；0 或负数=不限制（整条降级链一直重试直到手动停止） |
| /chat_config/sub_agent_retry | GET | - | `{final_reply_max_attempts, stream_error_max_attempts, todo_remind_max, defaults, semantics, env_names, memory_state}`；子智能体交付保障重试配置（详见"子智能体（sub_agent）配置"节 §10.1） |
| /chat_config/sub_agent_retry | POST | Body `{final_reply_max_attempts, stream_error_max_attempts, todo_remind_max}`（整数，缺省用默认值） | `{state, updated, config, memory_state}`；写回 .env 并同步内存，下一次子任务立即生效。`final_reply`/`stream_error`：0 或负数=不限制（仍受已启用的轮次/超时限制约束）；`todo_remind`：0=关闭提醒直接放行，负数=无限提醒直到模型亲口收官，正数=提醒 N 次（默认 1）后自动标 done 收官（成功执行其他工具后额度重置，单纯更新计划不重置） |
| /chat_config/retitle_setting | GET | `session_id`（必填） | `{state, session_id, enabled, exists, title_state: {title_generated, attempted}}`；读取会话「每条消息重新标题」开关（`_meta.retitle_each_message`，会话独立配置，未设置视为关闭）与标题生成状态概览 |
| /chat_config/retitle_setting | POST | Body `{session_id, enabled}` | `{state, session_id, enabled, message}`；写入会话「每条消息重新标题」开关：开启时每轮任务收尾都重新生成标题（开启瞬间清除 `_title_state.attempted`），关闭时仅首轮生成一次；会话不存在返回 404 |
| /chat_config/generate_title | POST | Body `{session_id(必填), question_text, model_preview, question_parts?}` | 前端触发的会话标题生成（详见下方"标题模型"节）：调标题模型生成并写回 `_meta.title`，结果同步返回（前端零轮询）；已生成过/失败标记/未配置标题模型时跳过并回显当前标题；会话不存在 404，生成失败 500 |

### 工作目录与会话独立 worker 进程

工作目录分两层，解析顺序为「会话覆盖 → 全局默认 → 进程 cwd」：

- **全局默认**：`.env` 的 `DEFAULT_CHAT_WORK_DIR`（`POST /change_chat_dir` 设置），作为新会话的初始目录与未覆盖会话的默认值；
- **会话级覆盖**：会话历史 JSONL 首行 `_meta.work_dir`（`POST /chat_config/work_dir` 设置，空值清除覆盖），仅在用户显式设置时落盘（惰性）。

生成任务默认运行在**每会话独立的 worker 进程**（`factory/session_worker.py`）：worker 在每次生成任务开始时解析会话生效目录并 `os.chdir`，因此系统提示词中的工作路径、MCP 工具子进程的默认目录、相对路径解析都随会话隔离；覆盖目录失效时向前端推送 `warning` 事件（`code=WORK_DIR_FALLBACK`）并回退默认目录，不终止任务。目录切换对正在运行的任务不生效，下一轮任务开始时生效。

- `.env` 的 `CHAT_WORKER_MODE=inline` 可回退为旧版主进程内执行（目录语义退化为全局 cwd，仅供测试/故障兜底）；`CHAT_WORKER_IDLE_TIMEOUT_SECONDS` 控制 worker 空闲自退出时间（默认 900 秒，进程随用随建）；
- 会话 JSONL 的写入方（worker 进程写轮次/压缩/usage，主进程写标题/删除/导入/上传记录）通过 `history_files/lock/<session>_chat.jsonl.lock` 跨进程文件锁互斥，进程崩溃时由操作系统自动释放。

### 工具选择与会话隔离

工具选择同样分两层，解析顺序为「会话覆盖 → 全局默认」：

- **全局默认**：`setting/mcp_servers.json` 顶层 `inputs` 键（不携带 `session_id` 的 `POST /chat_config/tool_selection` 修改），作为**新建会话前**选择工具时的默认值（前端在新对话中保存工具选择即写入此处）；
- **会话级覆盖**：会话历史 JSONL 首行 `_meta.tool_selection`（携带 `session_id` 的 `POST /chat_config/tool_selection` 修改），结构与 `inputs` 一致（`{服务名: [工具名]}`），仅在用户显式设置时落盘（惰性）；**空 `inputs` = 显式无工具模式**（落盘空选择哨兵，不回退全局），`clear=true` 才清除覆盖恢复跟随全局。
- **内置工具**（包括 `todo_write` / `ask_user` / 文件工具 / `read_media` / `read_document` / `sub_agent` 等）并入同一链路：前端在「配置工具」模态框首位的「内置工具」分组勾选，保存为伪服务键 `__builtin__`（如 `{"__builtin__": ["ask_user", "read_document"]}`）；生成时后端把该键下的名称与 MCP 工具名一并作为 `requested_names`，按名称识别注入（`inject_builtin_tools`），会话级/全局默认语义与 MCP 工具完全一致。`read_document` 仅在用户选中时对模型可见；未选中时不会因其他工具启用而自动注入。

`check_tool_exists` 已从内置工具定义和执行链移除。模型只能调用本轮请求中提供的工具；若仍发起未知或未启用工具调用，执行侧返回“不在本轮可用工具列表中”的配对工具结果。子智能体不暴露 `ask_user` 定义，意外调用同样由白名单拦截。

生成请求 `tool_names` 字段的语义保持「前端传入优先」；仅当请求**完全未携带** `tool_names`（`null`，区别于显式空列表 `[]`）时，后端回退为该会话的生效工具选择（`_meta.tool_selection` → 全局 `inputs`），并向前端推送 `warning` 事件（`code=TOOL_SELECTION_FALLBACK`，全局配置读取失败时触发）。显式传 `[]` 仍表示无工具模式。清空会话历史时 `_meta.tool_selection` 与 `_meta.work_dir` 一样予以保留。

### 模型选择与会话隔离

模型选择（聊天/压缩/标题/子智能体四角色）同样分两层，按角色独立解析「会话覆盖 → 全局默认」：

- **全局默认**：models.json 顶层 `model_selection` 键（不携带 `session_id` 的 `POST /chat_config/models/select` 修改），作为**新建会话前**选择模型时的默认值；
- **会话级覆盖**：会话历史 JSONL 首行 `_meta.model_selection`（携带 `session_id` 的 select 修改，`clear=true` 清除角色覆盖），结构为 `{角色: {ownership_name, model_name, parameter, api_type}}`，仅存已覆盖的角色；未覆盖角色、清除后的角色跟随全局默认。

生成/压缩时的生效链路：

- 聊天模型：`/chat_with_tool` 的参数默认值填充、生成任务内的模型解析（`require_default_chat_config`）、上下文窗口估算均按会话生效模型计算；
- 压缩模型：跨轮/单轮压缩的模型与参数按会话生效选择解析（手动压缩接口 `/chat_context/compact_manual` 同样按会话生效）；
- 标题模型：H5 在 SSE 流中触发 `POST /chat_config/generate_title`；后端生成标题并同步返回，详细时机与失败标记见下方"标题模型"节；
- 会话覆盖的模型已从 models.json 删除（手工编辑/热重载后）时，生成任务推送 `warning` 事件（`code=MODEL_SELECTION_FALLBACK`）并按角色回退全局默认，不终止任务；
- 会话首次覆盖某角色且未传 parameter 时，沿用全局该角色的参数桶（"仅切换模型、参数保持不变"语义与全局一致）；清空会话历史时 `_meta.model_selection` 予以保留。

实现说明：会话覆盖在生成任务/压缩任务开始时合并为"生效选择"并注入任务级上下文（ambient 覆盖），任务内所有模型配置读取自动按会话生效；`asyncio.create_task` 的上下文隔离保证多会话互不影响，未设置覆盖的路由层读取保持全局语义。

### 配置文件热重载（不依赖 uvicorn --reload）

主进程内运行一个全局守护线程 `config-hot-reload`（`util/config_watcher.py`），按固定间隔轮询三个配置文件，与内存中的 sha256 hash 比对：

- `setting/mcp_servers.json`：hash 变化且 JSON 解析成功后，同步工具选择内存快照；仅当 `servers` 键内容变化时才重新探测 MCP 工具（更新 `tool_registry.ALL_TOOLS` 并刷新 `/tools/list` 探测缓存，见"工具列表缓存与预热"），只改 `inputs` 不触发昂贵的工具发现；
- `setting/models.json`：hash 变化且解析成功后重载 `models_config` / `model_selection` / `setting_vars`（`env_manager.reload_models_config()`，不触碰 .env）。

行为约定：

- **解析失败不更新**：文件写了一半 / JSON 非法时保留内存现状，hash 也不更新（下一轮自动重试），终端打印 `[config-watch] ... 解析失败`；
- **原子赋值**：models.json 重载与模型选择写接口均为"先构建完整配置、再整体替换全局变量"，请求协程读到的要么是旧配置要么是新配置；工具注册表的全局交换由 `_REGISTRY_SWAP_LOCK` 保护；
- **间隔配置**：`.env` 的 `CONFIG_HOT_RELOAD_INTERVAL_SECONDS`（默认 5 秒，`<=0` 禁用轮询）；worker 子进程不跑该线程（每个生成任务开始时自行 init_path 刷新配置并按磁盘 mcp_servers.json 重新发现工具）；
- 更新/失败信息均打印 `[config-watch]` 前缀的调试日志；接口写入（如保存模型选择）也会触发 hash 变化并重载，属幂等操作。

### Ollama 模型自动发现

主进程启动后立即检查 Ollama 模型，之后默认每 30 秒轮询一次。若 `models.json` 配置了 `vendor: "ollama"`（或供应商名为 `Ollama`），使用该供应商的 `url`；未配置 Ollama 供应商时，默认尝试 `http://localhost:11434/v1`。从聊天 base URL 推导 Ollama 原生 API 地址，请求 `GET /api/tags` 获取已安装模型，并在模型目录变化时通过 `POST /api/show` 读取能力信息。

- 自动发现列表独立保存在内存中，与 `models.json` 的静态模型合并；静态条目优先，动态发现的模型不写入 `models.json`。用户选中模型后，仍由现有模型选择逻辑持久化 `model_selection`。
- 会话生成运行在独立 worker 进程中；主进程会把当前发现快照随生成命令传给 worker。worker 每轮刷新静态配置后恢复快照，因此会话模型校验和实际请求都能使用自动发现的模型。
- 对规范化后的模型 ID、摘要和能力计算稳定 hash；成功响应且内容变化时整体更新内存，列表顺序改变或内容相同不会重建目录。网络失败或响应无效时保留上次成功列表；成功返回空列表才会清空发现结果。
- `POST /api/show` 可用时读取 `vision` / `tools` 能力；能力查询失败时暂按不支持处理，并在后续轮询重试。模型发现网络超时默认 3 秒，并行度最多 4。
- `.env` 可通过 `OLLAMA_MODEL_POLL_INTERVAL_SECONDS`（默认 30，`<=0` 暂停轮询）与 `OLLAMA_MODEL_DISCOVERY_TIMEOUT_SECONDS`（默认 3）调整周期和网络超时，修改后由 `.env` 热重载即时生效。
- 前端打开模型参数面板时会重新获取模型列表，发现模型会按供应商名分组显示。使用远程 Ollama 或反向代理时，请确保服务端进程能访问配置 URL；`localhost` 指服务端所在主机。

### 回传长度配置

这两项为后端全局高级配置，仍可通过 `.env` 或此 API 调整；前端「聊天设置」已移除入口，打开、保存或恢复默认均不会读写这两项。日常上下文管理建议使用压缩策略，避免按字符截断丢失工具结果。

「聊天设置」中仅 `retitle_each_message` 为会话独立选项（切换立即保存）；工具超时、网络重试、视频读取上限、MCP 并发、子智能体限制与重试、全部历史压缩策略均写入全局 `.env`。「历史压缩策略」携带 `session_id` 只用于按会话模型计算有效阈值和预算，不产生会话独立覆盖。

`POST /chat_config/context_return` 控制两类“回传给大模型的最大长度”（整数）：

```json
{
  "reasoning_max_length": 2048,
  "tool_result_max_length": 0
}
```

- `reasoning_max_length`（对应 env `REASONING_RETURN_MAX_LENGTH`，默认 -1）：思考过程（`reasoning_content`）的回传裁剪长度。历史 assistant（含旧工具轮）的 `reasoning_content` 在请求副本中直接剥离，不用 `"..."` 替代。最新 assistant 最多回传一条思考：最新工具调用优先使用本轮思考，本轮没有时向前回溯最近一条真实思考；负数全量，正数保留末尾 N 字符。若最新工具调用没有思考可回退，或配置为 `0`，仅该条消息回传 `"..."` 占位符，以兼容要求最新工具调用字段存在的上游。最新非工具 assistant 不做历史回退：按长度配置处理本轮思考，配置为 `0` 时省略字段。**落盘与回传解耦**：运行时上下文与 JSONL 历史仍保存每轮思考的原始全文。
- `tool_result_max_length`（对应 env `HISTORY_TOOL_RESULT_RETURN_MAX_LENGTH`，默认 **-1**）：后端历史轮次重建上下文时单个工具结果的回传长度（0=不回传、负数=全部回传、正数=截断到前 N 字符）；回传格式符合 Chat Completions 规范（`assistant.tool_calls` → `tool.tool_call_id`）。
- 两个值共用长度语义：`0` = 不回传真实内容，负数 = 全部回传，正数 = 按 N 截断（思考过程保留末尾，工具结果保留开头）。对最新工具调用消息，思考配置为 `0` 时仍会发送最小占位符 `"..."`；历史轮次不发送占位符。
- 该配置同时作用于父循环与子智能体（`sub_agent`）：子任务请求副本经过同一份思考回传整形（共享 `copy_for_request`，可显式传 limit），子任务工具超长结果同样走 `tool_result` 超长反馈路径。

### tool_call 声明/结果配对契约（悬空清理）

**背景**：上游（opencode / DeepSeek 等严格网关）要求 `assistant.tool_calls` 中**每个声明的 id 都必须有配对的 `role=tool` 结果消息**；违反时返回 `HTTP 400 Bad Request` 且**响应体为空**（实测 body 恰为 `0\r\n\r\n`），客户端重试同一 payload 必然全败——表现为"每次 todo 收官后报 400、重试 10 次全败"。

**悬空来源与修复**（三层防护）：

1. **todo 上下文归并**（`chat_factory._replace_todo_context`）：旧计划交互归并时，必须同步清理 assistant 的 `tool_calls` 声明与配对 tool 结果。当前实现保留最近一次真实计划交互，旧调用中全部都是 todo 时整体清除声明（有正文保留正文，无正文丢弃整条）；混合批仍保留其他工具的调用/结果对。
2. **历史轮次构建**（`chat_history_format._round_entry_to_tool_result_context_messages`）：中断/停止的轮次（工具调用未执行完就断流）落盘后无结果；结果的声明不在本轮时不再错挂到最近调用（错挂会让真属主声明悬空）。构建末尾统一走悬空清理。
3. **请求前统一防线**（`chat_runtime.sanitize_tool_call_pairing`）：`copy_for_request`（父循环与子智能体共用的请求副本入口）在返回前清理全部悬空声明——声明全部悬空时清除字段（有正文保留、无正文丢弃），部分悬空时仅剔除悬空项；无法判断的畸形声明（无 id/空 id）保留原样。该防线兜底一切历史遗留脏数据。

另：子智能体执行侧对 `over_task` 声明生成配对结果、未知/未授权工具保留声明并给出拒绝结果（与父循环同契约），杜绝"结果无声明"的孤儿。防御性日志：清理发生时打印 `[WARNING] 请求前清理 N 个悬空 tool_call（无配对结果）`。

### 计划工具连续空转保护

`todo_write` 只维护计划，不代表执行了任务；仅在步骤或状态变化时提交完整列表。

- 当前计划不再嵌入主系统提示词或额外的 system 计划快照。父、子任务保留最近一次真实 `todo_write` 调用及完整工具结果（`success`、`todos`、`plan_complete`、`message`、`unchanged`、`warnings`）；无效更新时同时保留上一份成功计划和最新纠错返回。旧计划调用从请求视图中归并，原始调用与结果仍完整落盘。
- 任务内压缩后恢复保留的原生调用/结果对；跨轮摘要模式从原始历史恢复与侧车真源一致的最近计划交互。改写/插入历史消息仅使用目标位置之前的交互，不带入未来轮次。上一任务交互放在新用户指令之前；没有真实调用记录的旧侧车数据不伪造成工具调用。子任务的父级预置计划作为任务输入保留，模型实际更新后移除旧预置快照，以最新工具结果为准。
- `@@TodoWrite@@{...}`、`<tool_calls><invoke ...>`、`<tool_call>{...}</tool_call>` 等整段正文标记不能执行。父、子任务隐藏这类标记，最多进行两次纠错重试，要求原生 `tool_calls` 或自然语言答复；仍失败则明确按错误收尾，不伪报成功。正常说明文字、行内引用和代码示例不作为调用执行。
- 父、子任务各自计数：连续 **3 个工具轮只调用 `todo_write`** 后，从下一次请求的工具定义中暂时移除它，并提示模型执行其他工具、汇总结果或说明阻碍。改写 ID、措辞、状态不会绕过计数；同批多个计划调用算一个工具轮。
- 调用其他工具（含混合批）后恢复计划工具；主任务收到运行中追加的用户指令、新任务启动时也重新计数。该保护不修改全局或会话工具选择。
- 若模型无视暂停，仍连续调用计划工具，后续调用返回 `TODO_LOOP_GUARD` 拒绝结果，不覆盖计划；累计到 **5 个连续计划工具轮** 时结束空转并报告错误。子任务同时返回实际进展，未完成步骤不会被自动标为 done。
- 子任务单纯改计划不再刷新“未完成提醒”额度；成功执行其他工具后才重置。计划工具暂停期间接受实际进展报告，不再催促模型调用已暂停的计划工具。

### 模型请求硬限制预检与重试间隔

**背景**：部分供应商网关对 `input_tokens + max_tokens` 之和有硬上限。实测 opencode.ai（orcarouter 上游）限制为 **1048576（2^20）**：超过即返回 `HTTP 400 Bad Request` 且**响应体为空**（`Content-Type: text/event-stream`，无任何错误 JSON），属**确定性失败**——重发同一 payload 永远失败。旧行为对该 400 无间隔重试 `NETWORK_RETRY_MAX_ATTEMPTS` 次（用户可配 50），造成长时间卡死（实测单次失败耗时约 40 秒上传 + 每次重试重传整个大请求）。

**发送前预检**（`ChatLLM._precheck_hard_limit`，流式/非流式全部路径，每次尝试都执行）：

- 估算口径与项目统一 token 估算一致（ASCII//4 + 非 ASCII 逐字），多模态部件（image_url/input_audio）按固定占位（1024 tokens）计费，避免 base64 字符数虚高（上下文统计侧对原生文档 file 部件同样按占位计费）；
- `估算输入 + max_tokens ≤ 硬限制` → 通过，正常发送；
- 输入在限额内但 `+ max_tokens` 超限 → **自动降级 max_tokens**（保留安全余量 512、最低输出预算 1024）并打印 `[WARNING]`，请求照常发送；
- 输入本身超限（降到底也无法发送）→ 直接推送 `error_type=hard_limit`、`retrying=false` 错误帧并结束，**不再进入网络重试**（0.4 秒内失败，替代旧行为约 20 分钟卡死）；
- 硬限制默认 `1048576`，可用 `.env` 的 `REQUEST_HARD_LIMIT_TOKENS` 覆盖（其他供应商无此限制时可设为 `0` 或负数禁用预检）。

**重试间隔**：网络重试（连接失败/非 2xx/空响应）第 2 次及以后尝试前固定等待 **1 秒**（`_NETWORK_RETRY_INTERVAL_SECONDS`，不做配置项），避免无间隔连续轰炸供应商网关。

**诊断增强**：非 2xx 且**响应体为空**时，错误信息自动附带响应头 `x-opencode-log-id` / `x-opencode-endpoint-id`（供应商侧追查凭据）；SSE 流中出现供应商错误帧（`data: {"error": ...}`）时不再静默吞掉，提取真实错误内容并以 `error_type=upstream_error_frame` 终止（避免仅表现为"空响应"无从定位）。

### 子智能体（sub_agent）配置

配置项写入项目 `.env`（默认值由 `config.py` 的 `DEFAULT_SUB_AGENT_*` 提供），每次派发时现读：

```env
SUB_AGENT_ENABLED=true          # 总开关；关闭时本轮工具不注入 sub_agent 定义
SUB_AGENT_MAX_ROUNDS=40         # 子任务模型调用轮次上限，0=不限制；达到后收尾并返回进展说明
SUB_AGENT_MAX_CONCURRENT=3      # 一批子任务的并发信号量
SUB_AGENT_TIMEOUT_SECONDS=900   # 子任务整体超时（0=不限制），超时取消并兜底补写 done(timeout)
SUB_AGENT_REPLY_MAX_CHARS=30000 # 返回父级的最终回复最大字符数（完整轨迹始终在 JSONL 事件块）
SUB_AGENT_FINAL_REPLY_RETRY_MAX=3  # 空收尾重试上限（0/负=不限制）；耗尽按 error 收尾，不再伪装 done
SUB_AGENT_STREAM_ERROR_RETRY_MAX=3 # 流式调用错误断点续跑上限（0/负=不限制）
SUB_AGENT_TODO_REMIND_MAX=1     # 收尾时 todo 未完成提醒上限（额度耗尽仍直出交付则自动标 done 收官；0=关闭提醒直接放行，负=无限提醒；成功执行其他工具后额度重置，单纯更新计划不重置）
```

前端配置：「聊天设置」模态框新增三个输入项（子任务空收尾重试次数 / 子任务断流续跑次数 / 子任务计划未完成提醒次数），经 `GET/POST /chat_config/sub_agent_retry` 读写上述 env。

**交付保障机制**（详见 docs/sub_agent_v1.md §10.1）：三项重试均为"注入内部消息让子模型继续"的语义——

- **todo 未完成提醒**：收尾轮计划仍有 pending/in_progress 项时提醒继续；额度在成功执行其他工具后重置，单纯更新计划不重置；给出有效最终回复即正常收尾、不再催促；
- **空收尾重试**：最终回复为空（含仅思考输出）不算有效交付，要求重新交付；耗尽按 `error` 收尾并附进展说明（最后正文预览 + todo 状态），父级可据此重派——**消除旧版"done + （子智能体未输出有效内容）占位文本"的伪成功**；
- **流错误断点续跑**：模型调用失败后从已有进度继续（工具轨迹/todo 都在上下文不丢失），耗尽才 error 收尾。

每次重试推送 `notice` phase 事件（SSE + JSONL，字段 `{message, retry_kind, seq}`），前端子任务块内浅色条目展示、历史回放可见。所有重试消耗 rounds，受已启用的 `max_rounds`/`timeout_seconds` 限制约束；两项均为 0 时由用户手动停止。

> 另：所有模型调用共用的"HTTP 200 但响应流零输出"防护由 ChatLLM 层承担——见「网络请求失败重试」（`NETWORK_RETRY_MAX_ATTEMPTS`），空流自动重发同一 payload，对聊天/压缩/标题/子智能体全部角色生效。

启用方式：「配置工具」模态框「内置工具」分组勾选 `sub_agent`（伪服务 `__builtin__`）。父智能体调用参数：`task`（必填，自包含任务描述：目标/路径/已有结论/验收标准）+ `todo`（可选，预置计划数组，最多 20 项，随 start 事件显示在子任务块内）。子任务自身的 todo 独立存储（只显示在子任务块内，不写入父会话 `_meta.todo`）。

### MCP 工具执行超时配置

`GET/POST /chat_config/mcp_tools` 控制单次 MCP 工具调用的总超时，覆盖连接服务器、初始化会话和实际调用过程。配置写入项目 `.env` 的 `MCP_TOOL_CALL_TIMEOUT_SECONDS`，并同步运行时内存，下一次工具调用立即使用新值：

```json
{
  "call_timeout_seconds": 300
}
```

- 正数：超过指定秒数后中止本次调用，并将超时错误作为工具结果反馈给模型；
- `0`：不设置超时，工具若自身永久阻塞仍可能无法返回，不建议用于不可控的本地终端工具；
- 负数：请求接口返回 400，不会覆盖已有配置。

后端仍保留**工具调用流式阶段超时**（env `TOOL_CALL_STREAM_TIMEOUT_SECONDS`，默认 300；该项已从配置接口移除，只能手工改 `.env`）控制**模型 SSE 输出 `tool_calls` 阶段**的无响应超时：部分服务商 API 在该阶段会无限卡住（HTTP 连接不断、永无后续事件），普通 HTTP 读超时既兜不住也不该终止任务。首个 `tool_calls` 增量到达后开始按"事件间隔"计时（期间任意后续事件续期，`finish_reason` 到达后停止计时）；超时后**不终止任务**：本次工具调用按失败处理（assistant 工具调用消息 + 失败工具结果成对落盘，SSE 推送 `tool_return`（`timeout: true`）与 `TOOL_CALL_STREAM_TIMEOUT` warning 帧），模型基于失败结果继续运行（重试或直接回答）。调用结构不可用（工具名未注册等）时退化为内部提示消息，让模型重新发起调用。

超时值还会实时写入**系统提示词**（`factory/system_prompt.py`，每次构造提示词时从 `load_var` 现读）：正数时告知模型「单次执行超时 N 秒，长耗时操作需拆分/缩小范围」；`0` 时告知「不限制超时，需主动拆分并阶段性反馈」——用户在聊天设置中修改超时后，下一轮对话模型即可感知新配置。

工具执行已放入工作线程，因此工具阻塞期间事件循环仍可处理 `GET /chat_context/token_stats` 和 `POST /stop_chat`。手动停止会同时设置会话停止标记、取消后台生成任务并等待其完成收尾；正在执行的同步工具线程无法被 Python 强制杀死，会由上述超时配置最终释放，推荐将超时设置为合理的正数。

### 文件变更 diff（内置 write_file / edit_file）

内置 `write_file` / `edit_file` 执行成功后，结果 dict 会附加 `_file_diff` 顶级键（`factory/agent_runtime/builtin_tools.py` 生成，标准 unified diff 文本）：

```json
{
  "diff": "--- a/app.py\n+++ b/app.py\n@@ -1,1 +1,2 @@\n-value = 1\n+value = 2\n+print(value)",
  "lines_added": 2,
  "lines_removed": 1,
  "diff_truncated": false,
  "diff_skipped": ""
}
```

- **不进入模型上下文**：`_format_tool_result` / `_format_result_text` 组装模型可见文本时统一剥离该键，模型只在 message 里看到「diff +N -M 行」统计摘要，token 零负担；
- **SSE 事件**：`tool_return` 消息附带 `file_diff` 字段（与 result 并列），前端工具块输出区渲染彩色 diff 视图；
- **JSONL 落盘**：tool 历史记录附带 `file_diff` 字段，刷新/重开会话历史回放同样渲染；
- **边界降级**：新旧文本任一超过 256KB 时跳过逐行 diff（`diff_skipped: "file_too_large"`）；diff 文本超过 20000 字符时截断（`diff_truncated: true`）；内容无变化时 `diff_skipped: "unchanged"`；
- **content_hash**：`read_file` 返回行尾归一化（CRLF/CR→LF）后全文的 sha256 前 16 位（跨系统稳定）与 `eol_style`（CRLF/CR/LF/mixed/none）。`edit_file` 可传 `expected_hash`，与当前内容不一致时返回 `FILE_MODIFIED_EXTERNALLY`，文件不写入；成功后的指纹按实际写入文本计算。`write_file` 覆盖模式返回最终指纹；追加大文件且无法可靠取得旧全文时返回 `null`，避免把本次追加内容的指纹误报为最终文件指纹。覆盖和编辑采用同目录临时文件、`fsync`、`os.replace`；追加保留追加写语义；
- **读取与搜索限额**：`read_file.content` 保存正文，`message` 仅摘要。空文件 `total_lines=0`；默认从 `start_line` 起读最多 200 行，`limit` 最大 2000。旧 `end_line` 仅兼容执行，不再向模型提供。预算不足时返回连续前段，按 `next_start_line` 续读；单行超长用 `next_char_offset`。`search_files` 只搜内容，`file_pattern` 筛选待搜文件；查路径用同时启用的 `list_files`。搜索默认字面文本，正则显式 `is_regex=true`；默认候选 3000 个、活动扫描 10 秒，预算不足标记 `scan_truncated`，计数只覆盖已扫描部分；按需扫描与可选忽略规则见本页工具补充说明。
- **子任务块**：sub_agent 内部调用的文件工具同样在 tool_result 子事件中携带 `file_diff`，渲染行为一致。

文件与终端工具已迁入后端内置执行器；当前 MCP `web_tools_server` 仅提供网页工具。

### 文件历史版本链（V2，`/file_diff/*`）

内置文件工具每次成功写入后，除 V1 的 `file_diff` 外还会把「写前/写后全文」经 `chat_factory` / `sub_agent` 消费点（`_file_history` 顶级键，同样不进模型上下文）写入版本链：
`history_files/session_files/<session>/file_diffs/<key8>/meta.json + g<gen>/v*.txt`（全文快照链，key = sha1(绝对路径 normcase) 前 8 位；磁盘为唯一真源，会话重开仍可回放/回退）。
设计详见 `docs/file_diff.md` §9。核心语义：

- **Total Diff** = diff(当前代基线, 当前内容)：多次修改合并展示单文件总变更；
- **Change Diff** = diff(同代上一版本, 本版本)：单次修改；
- **round** = 用户会话轮次号：「回退到第 N 轮发起时」= 链上 round < N 的最新快照写回磁盘；
- **keep**：保留封版（历史代锁定不可撤回），以当前内容开新代基线；
- **keep_all / revert_all**：面板级批量操作——全部保留=逐文件封版（Total 归零、当前代锁定），全部撤回=逐文件回退到各自当前代基线并写回磁盘（历史可在编辑器找回）；单文件失败隔离记入 skipped；
- **hide_clean**：`/list` 默认隐藏已保留/已全部撤回（Total 无行数变化）的文件；留档清理用 DELETE /delete。

| 方法 | 路径 | 参数 / body | 返回 | 错误 |
|---|---|---|---|---|
| GET | `/file_diff/list` | session_id | `{files:[{key,path,display_path,kept,versions,added,removed,updated_at,last_role}], stats:{total,added,removed}}` | — |
| GET | `/file_diff/versions` | session_id, key | `{key, versions:[{v,gen,role,tool,round,at,hash,added,removed}]}` | 404 |
| GET | `/file_diff/content` | session_id, key, v?(缺省最新), offset?(0), limit?(262144，最大1048576) | `{...,v,gen,hash,role,tool,round,at,encoding,eol,kept,content,total_chars,next_offset,has_more,snapshot_only}`；偏移按字符 | 404/422 |
| GET | `/file_diff/total_diff` | session_id, key | `{key,display_path,baseline_v,current_v,kept,diff,lines_added,lines_removed,diff_truncated,diff_skipped}` | 404 |
| GET | `/file_diff/change_diff` | session_id, key, v | `{...,v,prev_v,gen,role,tool,round,at,diff,lines_added,lines_removed,diff_truncated,diff_skipped}` | 404 |
| POST | `/file_diff/hunk_undo` | `{session_id,key,hunk_index,until_hunk?}` | `{ok,hunk:{old_start,old_count,new_start,new_count},undone_count,version,total}`（撤回差异块并写回磁盘，不可恢复；until_hunk=true 撤回此处及之后） | 400/404 |
| POST | `/file_diff/hunk_keep` | `{session_id,key,hunk_index,until_hunk?}` | `{ok,version,new_gen,kept_hunk,kept_count,total}`（保留该块、其余还原为基线，固化为新代基线并写回磁盘；until_hunk=true 保留此处及之后） | 400/404 |
| POST | `/file_diff/sync` | `{session_id,key}` | `{synced,version?,total?,message?}`（从磁盘刷新：外部修改并入版本链并重算 diff） | 400/404 |
| GET | `/file_diff/full_view` | session_id, key, max_rows?(默认 20000) | `{key,path,display_path,baseline_v,current_v,current_hash,current_ends_with_nl,kept,rows:[{t,o,n,s,h}],hunks:[{index,old_start,...}],truncated,max_rows,diff,...}`（V2.2 全文视图：ctx/del/add 行序列 + hunk 坐标，超限截断前端回退紧凑模式） | 404 |
| POST | `/file_diff/rollback` | `{session_id,key, to_version?/to_round?, target:"baseline"}` | `{ok,version,restored_to:{v,hash},total}`（写回磁盘并追加 rollback 版本） | 400/404/409 |
| POST | `/file_diff/save` | `{session_id,key,content,expected_hash}` | `{ok,version,total}`（编辑器保存，乐观锁；写回磁盘 + 追加 user_edit 版本） | 400/404/**409**(hash 冲突) |
| POST | `/file_diff/keep` | `{session_id,key}` | `{ok,kept:true,new_gen,baseline_v,total}`（保留封版：历史代拒绝再撤回） | 400/404 |
| DELETE | `/file_diff/delete` | session_id, key | `{deleted,key}`（删除该文件版本链目录） | 400 |
| POST | `/file_diff/cleanup` | `{session_id,clean_only?=true}` | `{removed_count,removed:[{key,path}]}`（批量清理留档：只清已全部保留/撤回的文件链） | — |
| POST | `/file_diff/keep_all` | `{session_id, cleanup?=true}` | `{kept_count,kept:[{key,path,display_path,new_gen}],skipped:[{...,reason}],cleaned_count?}`（V2.4 全部保留封版：逐文件以当前内容开新代基线；默认顺带清理留档目录；单文件失败记入 skipped 不影响其余） | — |
| POST | `/file_diff/revert_all` | `{session_id}` | `{reverted_count,reverted:[{...,restored_to,disk_removed}],skipped:[...]}`（V2.4 全部撤回：逐文件回退到各自当前代基线并写回磁盘；新建文件回退到空基线时删除磁盘文件并标记 disk_removed=true） | — |

409 的两种来源：目标版本所在代已 `locked`（keep 后）；`save` 的 expected_hash 与链上最新版本不符（文件读后被外部修改）。
前端：顶栏「文件变更」按钮（徽标=文件数）→ 统计面板（只显示文件名，hover 见完整路径；footer 带「全部保留 / 全部撤回 / 清理留档」入口，前两者二次确认防误触）→ 点击文件**新窗口打开独立编辑器页 `H5/editor.html?session_id&key`**（V2.3：全文视图 ctx/add 行可编辑 overlay + Prism 行内高亮，del 红块只读；每 hunk 保留/撤回 +「此处及之后」区间操作；保存 Ctrl+S / 回退基线或任意轮次 / 保留 / 从磁盘刷新；超 2 万行回退紧凑 diff 模式）。

### 模型选择（四种模型 + 参数）

模型选择存于 `setting/models.json` 顶层 `model_selection` 键（与 provider 目录同文件，读写即时生效，不再依赖 `.env` 的 `CHAT_OWNERSHIP_NANE/CHAT_MODEL_NAME`，仅作未配置时的回退）：

```json
{
  "model_selection": {
    "chat_model": {
      "ownership_name": "Qwen Completions",
      "model_name": "Qwen3.7 Max",
      "parameter": {
        "chat_completions": {"temperature": 0.5, "max_tokens": 65536, "presence_penalty": 2.0, "reasoning_effort": "medium", "extra_body": {}, "top_p": 1.0}
      },
      "api_type": "chat_completions"
    },
    "compaction_model": {"ownership_name": null, "model_name": null, "parameter": {}, "api_type": null},
    "title_model": {"ownership_name": null, "model_name": null, "parameter": {}, "api_type": null},
    "sub_agent_model": {"ownership_name": null, "model_name": null, "parameter": {}, "api_type": null}
  }
}
```

`POST /chat_config/models/select` 新增参数：

- `role`（可选，默认 `chat_model`）：`chat_model`（聊天）/ `compaction_model`（压缩）/ `title_model`（标题）/ `sub_agent_model`（子智能体）。模型角色选择支持 `chat-completions`、`messages` 与 `responses` 协议。
- `parameter`（可选）：该模型的默认生成参数，**按 api_type 分桶存储**——只写入被选模型 `api_type` 对应的桶（如 messages 模型写入 `parameter["messages"]`），其它桶保留；`parameter` 传 `null` 时仅切换模型、参数桶不变（同协议切换沿用参数）。支持字段（三协议并集）：`temperature / max_tokens / top_p / presence_penalty / reasoning_effort / extra_body`，以及协议字段 `thinking / output_config / stop_sequences`（messages）、`max_output_tokens / instructions / reasoning / text / responses_mode`（responses）。
- `api_type`（只读回显，前端不传）：后端根据 models.json 中该模型的 `apiType` 自动确定，可选值 `chat_completions` / `messages` / `responses`（连字符归一为下划线、小写；`apiType` 缺失时默认 `chat_completions`）。

Responses 上下文模式：角色参数 `responses_mode` 为 `stateful` 或 `stateless`；省略表示跟随模型/provider 的 `responsesMode`（默认 `stateful`）。`GET /chat_config/models` 的 `models[]` 新增 `responses_mode`，回显模型默认；角色实际覆盖从 `role_info.effective_parameter.responses_mode` 读取。聊天请求也可显式传 `responses_mode`，优先级高于角色默认，此字段不转发上游。有状态使用 `store: true` 和父响应 ID；无状态使用 `store: false`，每次回传有效本地历史及完整原生输出/工具结果，不携带父 ID、不查询断流响应，自动与手动压缩均只做本地摘要。`GET /chat_context/responses_state` 增加实际运行的 `responses_mode`；无状态 `has_remote_head/age_risk` 为 false，尚未启动任务时保存的角色选择与上次运行状态可能不同。具体网络策略和配置见 [Responses 使用说明](responses_api_usage.md)。
- `headers`（可选）：该角色的**自定义请求头**，`[{"name": "x-foo", "value": "bar"}]` 列表形态（后端也接受 `{"x-foo": "bar"}` 键值字典的手工编辑形态）。持久化位置与 parameter 一致——全局默认存 models.json 顶层 `model_selection.<role>.headers`，会话级存 `_meta.model_selection.<role>.headers`（新会话首次任务开始时随 model_selection 整体快照一次）。继承语义与 parameter 相同：`null` 保持现有（"仅切换模型、自定义头不变"），提供时全量替换，`[]` 清空。**注入链**：请求上游时 ChatLLM 从模型配置的 `_custom_headers` 读取并拼入原始 HTTP 头（放在 Authorization 之后、Content-Length 之前；非法条目——空名/含冒号或空白/含 CRLF——在规范化阶段丢弃，防头部注入）；同名键后者覆盖前者。四个角色各自独立（聊天/压缩/标题/子智能体），聊天角色随 `require_default_chat_config` 注入，其余角色随各自模型解析处注入；原先硬编码的 `x-opencode-session` 已删除，opencode 等供应商需要的会话头改由该配置提供。
- 向后兼容：只传 `{provider, model}` 等价于 `role=chat_model` 且参数与自定义头均不变。

**参数取用回退链**：当前 `api_type` 的桶 > `chat_completions` 桶 > 任意第一个非空桶 > 空（内置默认）。旧版扁平 `parameter`（键为字段名）加载时自动迁移为 `chat_completions` 桶。

**聊天参数优先级**：请求体显式传参 > `model_selection.chat_model.parameter`（按当前聊天模型的 api_type 取桶）> 默认值（`/chat_with_tool` 对未显式提供的生成参数自动按配置填充）。

**压缩模型参数**：`model_selection.compaction_model.parameter`（按压缩模型 api_type 取桶）> 压缩内置默认值（temperature 0.2 / top_p 1.0 / presence_penalty 0.0 / reasoning_effort low / max_tokens 摘要长度预算）。未配置 `compaction_model` 时跟随当前聊天模型（参数仍用压缩配置或内置默认）。

**子智能体模型**：`model_selection.sub_agent_model`（未配置时子智能体继承当前聊天模型——含 ambient 会话覆盖，经 asyncio 上下文自动传递；配置后使用该角色端点、对应协议适配器与 `parameter` 填充，协议支持 chat-completions/messages/responses）。前端聊天设置面板新增「子智能体模型」选项卡（与聊天/压缩/标题模型同级），未选择时提示"子智能体继承聊天模型"。

**压缩模型优先级**：`model_selection.compaction_model`（未配置时跟随当前聊天模型）。压缩模型完全由 models.json 的 `model_selection` 管理，**不再从 `.env` 读取或写入**（`HISTORY_COMPACT_MODEL_PROVIDER/NAME` 已移除）。

**标题模型**：`model_selection.title_model`（会话覆盖 → 全局默认，支持 chat-completions/messages/responses）消费于**会话标题自动生成（前端驱动，与聊天主链路解耦）**：前端在 SSE 流内收集模型输出（思考/正文 delta），累计达 100 字符（思考/正文取较长者）即调 `POST /chat_config/generate_title`**一次**（流结束不足 100 字符时以已有全文触发）；请求携带【用户问题】（截 300 字）+【输出预览】+ 首问原始 content 部件（多模态）。后端调标题模型生成标题（提示词要求 ≤30 字，后端硬截断 40 字兜底）、写回会话首行 `_meta.title` 与 `_title_state` 标记（source/model/applied_at）并把标题**同步返回**——前端收到即替换侧栏标题，**零轮询**（不再轮询 `/chat_history/meta`）。**生成时机（会话独立配置 `retitle_each_message`，前端聊天设置弹窗开关）**：关闭（默认）时仅首个任务尝试一次；开启时每轮都重新生成（覆盖式，手动重命名后的标题也会被覆盖，属该开关显式语义）。**跳过条件**：已有 `title_generated`（首轮已生成/手动重命名过）或 `attempted`（失败标记）时接口直接回显当前标题、不调标题模型。**失败防重试**：一次调用失败（上游 4xx/5xx、空输出等）后写 `_title_state.attempted` 标记（含 `title_attempted_at`），之后轮次不再自动重试；需要重试时开启「每条消息重新标题」（开启瞬间清除 attempted）或手动重命名会话。接口内同会话 2s 防抖窗口防重复请求。未配置标题模型或调用失败时**保持旧机制标题**（首个用户问题前 40 字兜底），零行为变化。**多模态标题**：首问含图片/视频/音频时，标题模型支持视觉（该模型 vision=true）则媒体解析为 base64 一并送入（大图自动降采样，与聊天主链路同口径）；不支持视觉时媒体部件按 vision=false 同口径转为「[图片 media://x.png]」文本占位（不发 base64）。请求参数：标题模型 `parameter`（按 api_type 取桶）> 内置默认（temperature 0.3 / top_p 1.0 / presence_penalty 0.0 / max_tokens 64 / reasoning_effort low，无工具、非流式、不拼后端历史）。注意：所选标题模型需在其网关侧实际可用——部分网关按角色/工作区对模型做区域门控（如同 provider 下聊天模型可用而标题角色调用返回 403 RegionError），失败会打印可行动的 WARN 并保持旧机制标题，更换标题模型即可。**自定义请求头**：标题角色的 `headers` 配置（模型面板标题模型 tab）随配置注入上游请求（opencode 等需会话头的供应商在此配置）。

### 工具选择持久化（mcp_servers.json inputs + 会话 _meta.tool_selection）

前端工具弹窗点击"确定"后调用 `POST /chat_config/tool_selection`：**新对话**（尚未产生会话 ID）中保存到全局默认，**已有会话**中保存到该会话独立字段；打开/切换会话与新建对话时调用 `GET /chat_config/tool_selection`（携带当前会话 ID）恢复该会话的生效勾选（替换语义）。全局选择保存在 `setting/mcp_servers.json` 顶层 `inputs` 键（与模型选择的 `model_selection` 同类设计，读写即时生效）：

```json
{
  "inputs": {
    "__builtin__": ["ask_user", "read_media"],
    "PipeIpcMcp": ["setup_pipe", "run_pipe_command"],
    "WebServer": []
  }
}
```

- 键为 `servers` 中配置的服务名（或内置工具伪服务 `__builtin__`），值为该服务下选中的工具名数组；全局 POST 为全量替换语义，未提及的已配置服务保存为 `[]`，未提及的 `__builtin__` 不写入（= 未勾选内置工具），其余未知服务名报 400。
- 无冲突工具的名称保持 MCP 原名；有冲突的工具保存模型可见合格名。旧配置中的原始名会按所属服务解析为对应工具，不会在多个同名服务间猜测。前端显示 MCP 原名，悬浮提示显示模型调用名。
- 后端同时维护内存快照（`_MCP_TOOL_INPUTS_MEMORY`）并写回磁盘；GET 每次以磁盘为准并同步内存，手工编辑文件后刷新页面即可生效（配置热重载线程也会自动同步，见上文）。
- 会话级覆盖保存在会话历史 JSONL 首行 `_meta.tool_selection`，结构与 `inputs` 一致；**空 `inputs` = 显式无工具模式**（不回退全局），`clear=true` 清除覆盖恢复跟随全局默认；清空会话历史时保留。

### 内置文件与终端工具

- **系统提示词固定含文件工具选择优先级说明**：`search_files` 只搜索文件内容，`file_pattern` 只筛选内容搜索范围、不列出文件名；按文件名查找或枚举文件使用同时注入的 `list_files`；文件枚举和内容搜索都可按 `next_cursor` 续读，保留原查询。找到内容后用 `read_file` 查看必要上下文；局部修改用 `edit_file`，新建或整文件写入用 `write_file`；需要运行命令、构建或检查时用 `run_command`。该说明为静态文本，不随本轮实际注入的工具裁剪（区别于 `read_media` 使用指引按真实注入状态条件化）。
- `write_file` 必须明确 `mode=create|overwrite|append`；缺少模式会拒绝，旧历史不会被隐式重新覆盖。执行函数保留明确的旧 `append=true` / `create_only=true` 兼容入口，新模型调用按当前 Schema 校验。`expected_hash` 与 `read_file.content_hash` 不同时拒绝写入，且不能与 `create` 同用。追加已有文件且未指定 `encoding` 时自动识别；追加结果最多 64 MiB。内置写入/编辑按真实路径使用跨进程锁，提交前再次检查文件版本；外部程序不参与该锁，无法承诺任意并发修改下的绝对互斥。
- **文件工具状态字段**：`write_file`、`edit_file`、`read_file`、`search_files` 成功返回 `success=true`；由工具分发层捕获的执行错误返回 `success=false` 和 `error`，便于模型统一判断结果。
- **参数与暂停边界**：内置调用在审批及执行前校验当前 Schema，未知字段和非法类型返回 `INVALID_ARGUMENTS`。同轮出现 `ask_user` 时其他调用返回 `WAITING_USER / executed=false`，收到回答后重新调用；合并问题总数不超过 5。布尔值不接受字符串；整数不接受小数；时间不接受 NaN/Infinity。简短示例见 [内置工具使用简表](builtin_tools.md)。
- **搜索/编辑预算**：搜索正则单行预算最多 0.25 秒，并受本轮扫描截止时间限制；超时返回不完整标记。`exclude_dirs=[]` 不再关闭默认排除，需显式 `no_default_excludes=true`。批量编辑文本合计最多 4 Mi 字符，每一步检查预计结果，最终编码字节数最多 64 MiB；保留未修改区域的混合换行。
- `edit_file` 使用精确原文替换；单次编辑须同时传顶层 `old_string/new_string`，多处编辑只传 `edits` 列表；两种格式不可混用，全部验证成功后才写入。模型收到独立的紧凑结果：成功时含 `success/path/replacements/changed_range/stats/content_hash`；小型且非重复的变更会附带 `diff`，省略时用 `diff_omitted_reason` 说明，`diff_truncated` 表示返回 diff 是否被截断。大文件无法可靠计算统计时，`stats` 的行数为 `null`，不会伪报为 0。前端和 JSONL 的完整 diff 仍通过独立 `file_diff` 字段传递，不与模型结果混在一起。失败时含 `success=false/error`。复制 `read_file` 输出中连续完整的 `行号| 内容` 行时，首次匹配失败会识别行号并重试。多处匹配仍会拒绝，除非显式传 `replace_all=true`。布尔参数必须为 JSON 布尔值；`read_file` 显式指定错误编码时会报错，而不会把替换字符当成原文。
- `changed_range` 给出编辑前、编辑后的行号范围；纯插入或删除时没有对应行的一侧为 `null`。批量编辑时该范围是所有改动的包络，因此可能包含未变的中间行；完整分段仍以独立前端 `file_diff` 为准。
- `read_file`、`search_files`、`read_document` 的文本输出和 `run_command` 的前台输出，在模型调用链中会按当前模型窗口收紧；不足时按工具返回的行号、字符偏移或文件路径继续读取。
- `read_file` 保留 64 MiB 文件读取上限；底层按 64 KiB 分块读取并检查增长后的实际字节数，避免对小文件预分配整个上限。统计总行数时只保留本页最多 2000 行，不创建全文行列表；仍返回全文内容指纹及精确续读位置。原始字节和解码文本仍受文件上限约束，超大日志请用终端筛选。输出预算使用本会话或子任务实际生效模型的窗口。
- 选择 `run_command` 时同时提供 `poll_command`、`write_stdin`、`stop_command`。常用流程为 `run_command(command=...)` → `poll_command(job_id)`；查询自动续取新增输出，无需手动管理游标。`interactive=true` 保持 UTF-8 stdin 可写；`tty=true` 启用伪终端，两者与后台互斥。`write_stdin(job_id, chars?, eof?, cursor?, wait_seconds?, request_id?)` 发送输入/查回执仅限当前任务及代理；无输入且无 request_id 时等同查询日志。输入最多 16384 字符/64KiB，换行须显式包含，EOF 仅用于管道。非空输入/EOF 在 ask 模式须审批。相同 `request_id` 与原文重试去重，只传 job_id/request_id 查回执不重发；`input_status` 区分接受、排队、写入中、失败，接受不表示程序执行成功。旧 `run_command(action=poll|stop, job_id=...)` 仍兼容。
- 模型 `poll_command` 和 `write_stdin` 共用按会话/任务/代理隔离的持久读取位置，页面查看不消耗该位置。默认无输出时最多等 1 秒，`wait_seconds=0–120` 可调；单次输出最多 12000 字符且按模型窗口收紧。`status=running` 或 `has_more=true` 时继续查询，`next_call` 提供后续查询参数。`cursor=""` 从头重读，显式 `next_cursor` 指定位置；`encoding` 指定后沿用，空字符串恢复自动识别。自动位置遇到日志重置时从头读并返回 `output_reset=true`，显式失效游标则报错；保存失败仍返回输出/回执及 `cursor_saved=false`，可显式传 next_cursor 恢复。`tail_lines=1–200` 选择尾部预览，不推进位置，不能与 cursor/wait_seconds/encoding 同用。HTTP 日志接口和底层 action 保持默认尾部模式；完整日志见 `output_path`，关闭至少 24 小时后才可能清理。
- `run_command.yield_time_ms` 可选 0–120000 毫秒，默认 5000（交互式默认 1000），未结束时返回活动 `job_id/next_cursor`，仍受总超时和所属任务生命周期约束；与 `background=true` 互斥。独立监督进程处理总超时和工作进程消失；启动及回收可能额外耗时。直接调用内部 execute_run_command 保留旧阻塞默认，cmd 本地过滤兜底例外见 [终端说明](terminal_management.md)。
- 可单独启用 `apply_patch(patch)`，支持上下文补丁的 Add/Update/Delete File（每次最多 20 文件、补丁最多 2 Mi 字符、单文件最多 8 MiB / 20 万行、修改前后内容合计最多 64 MiB）。先校验全部文件再逐文件提交，失败时尝试回滚并返回逐文件状态，不能视为跨文件原子事务。文件写入结果补充 `history_recorded/history_reason`，补丁按文件报告版本记录状态；超出版本链上限仍可能写入成功。
- 搜索默认按需扫描首批结果，再用 `next_cursor` 续扫；`scan_pending` 表示尚待扫描，`total_matches_exact=false` 时计数只覆盖已扫描部分。`count_total=true` 请求预算内完整计数。搜索/枚举可设 `respect_gitignore=true`，只读取搜索根和下级 `.gitignore`。缓存有时效和内存预算，末页可能无命中；只有 `scan_complete=true` 才能结合搜索范围判断无匹配。
- 历史快照每端最多 64 MiB（UTF-8），大于 256 Ki 字符或含 CR 时 gzip；会话快照配额 256 MiB，自动记录每文件最多 512 版本。超额明确返回 `history_recorded=false`，不淘汰旧版本。大文件 `snapshot_only=true` 保留整文件回退，避免逐行对齐/逐块编辑；快照缺失、损坏或磁盘外部变更时拒绝覆盖。详见 [文件历史](file_diff.md)。
- 终端默认 shell 按平台统一选择：Windows 优先可用的 PowerShell，否则 cmd；Linux/macOS 使用 sh。工具调用可显式指定其他 `shell`。旧 `.env` 的 `RUN_COMMAND_DEFAULT_SHELL` 和会话 `_meta.run_command_shell` 不再生效；前端工具选择不再提供默认 shell 配置。旧 `GET /chat_config/run_command_shell` 兼容返回平台默认；旧 POST 返回 400 并提示在工具调用中指定 shell。
- 页面提供本会话后台终端管理入口，仅在存在运行中任务时显示；模型停止、进程退出或用户关闭后自动移出列表。`/terminal/jobs` 列表、状态/输出、停止/关闭及日志下载接口均要求非空 `session_id` 查询参数并校验会话归属；详见 [后台终端管理](terminal_management.md)。该通道不依赖聊天 SSE，模型端 poll/stop 同样按会话归属校验。

### 上下文压缩策略

`POST /chat_config/history_compaction` 使用完整替换语义，请发送以下全部字段：

```json
{
  "trigger_ratio": 0.8,
  "summary_budget_ratio": 0.2,
  "target_tokens": 0,
  "oversized_reject_factor": 1.5,
  "max_oversized_rejections": 3
}
```

- `target_tokens`：历史压缩目标（tokens）；`>0` 时把历史整体压到该值以内（压低单次输入成本），`0`=不设目标。取值会被夹取到 `[下限, 上限]`：下限 = 有效窗口（min(聊天,压缩)窗口）< 500k 时取 窗口×8%，否则固定 40k；上限 = 有效窗口×40%。越界不报错，按边界值生效。
- `trigger_ratio`：历史压缩触发比例，单轮和跨轮共用，范围为 $0 < r \le 0.95$；未使用强制摘要模式的调用按该比例判断。阈值 = `min(聊天模型窗口, 压缩模型窗口) × 该比例`；单轮触发时会先压缩此前可压缩的多轮历史，再压缩当前轮工具轨迹。
- `summary_budget_ratio`（对应 env `HISTORY_COMPACT_SUMMARY_BUDGET_RATIO`，默认 0.2，上限 0.5）：累计摘要预算比例，**以有效窗口为基数**，有效窗口为 `min(聊天模型窗口, 压缩模型窗口)`。摘要总预算 = `max(1024, 有效窗口 × 该比例)`（两窗口均为 100k 时，100k × 20% = 20k）；新增摘要单次输出仍受压缩模型上限约束，最终归并为一个累计摘要块。
- `oversized_reject_factor`（可选，对应 env `HISTORY_COMPACT_REJECT_OVERSIZED_FACTOR`，默认 1.5）：单次工具结果的**拒绝阈值** = `min(聊天模型窗口, 压缩模型窗口) × 该系数`。当单个工具返回结果的估算 token 超过阈值时，该结果**不进入模型上下文**，后端改为给模型写入一条"输出过长，请重新考虑工具使用"的反馈（并提示缩小范围/加过滤参数），让模型重新规划；原始结果仅保留头尾节选到 JSONL（`result_preview` 字段），不落完整结果。填 `0` 关闭该保护。
- `max_oversized_rejections`（可选，对应 env `HISTORY_COMPACT_MAX_OVERSIZED_REJECTIONS`，默认 3）：**连续**超长拒绝次数达到该值时终止当前任务（写入一条 assistant 说明消息并正常收尾）。

> 说明：压缩模型**不再**由本接口配置。压缩模型选择统一由 `POST /chat_config/models/select`（`role=compaction_model`）管理；本接口请求体若带多余 `compaction_model` 字段会被忽略。压缩模型当前状态见 `GET /chat_config/models?role=compaction_model` 返回的顶层 `available_compaction_models` 列出可选模型；`role_info.compaction_status.effective` 是最终生效模型。
>
> **压缩失败重试**由独立接口 `GET/POST /chat_config/compaction_retry` 管理（env `COMPACTION_RETRY_MAX_ATTEMPTS`，默认 2）：一次"尝试"=一条完整"压缩模型→聊天模型"降级链（压缩模型与聊天模型同源时本条链只有一次调用），整条链失败后固定间隔 1 秒再试；正数 N = 最多 N 条链，耗尽抛 `ContextCompactionError` **终止当前任务**（生成中的所有压缩点一致，避免带着未压缩的超长上下文继续对话导致下次超窗）；0 或负数 = 一直重试直到手动停止。

压缩模型仅被要求输出普通文本备忘，不要求 JSON mode。工具原始输出仍完整写入 JSONL 和 SSE；压缩只影响后续模型调用的临时工作上下文。进入摘要模式后，模型上下文固定为累计摘要 + 全历史最近 10k tokens 用户问题 + 当前任务。
单轮压缩摘要会随对应 `chat_round` 保存到 `events` 中的 round `context_compaction` done 事件，事件同时携带 `summary_text`、`compress_usage`、`before_tokens`、`after_tokens` 和 `compress_index`。`index` 按该轮 `role=tool` 事件计数，表示前 N 个工具结果已经被摘要覆盖，后续历史格式化会跳过这部分原始工具轨迹，避免摘要与原文重复。活动任务期间最新状态暂存于 `_meta._active_round_compaction`，轮次结束时转入 `chat_round.events`。
全部历史轮次的原始用户问题保留在 `context_summary.recent_questions`（保留**最近**的 ≤10000 token，超出从最旧截断），渲染为累计摘要之后的独立 system 消息"【用户最近问题】"；原始轮次已从上下文移除，模型据此仍能感知用户近期关注点。

### 压缩过程实时事件（SSE 推送 + JSONL 落盘）

跨轮压缩的开始与完成事件以 `event="context_compaction"` 独立事件行写入 JSONL；单轮压缩事件嵌入所属 `chat_round.events`；两者均随 `/chat_with_tool` SSE 实时推送同一份 payload。要点：

- **推送与落盘字段完全一致**（`timestamp` 由落盘方补充），前端加载历史与实时显示共用同一解析逻辑；
- **先推 SSE 后落盘**：实时显示优先，落盘失败不阻塞推送；
- 事件行不参与 `usage`/`user_questions`/`chat_round` 统计；
- **行序契约（锚点行先于其锚定轮次行）**：任务进行中触发的跨轮压缩事件行携带轮内锚点 `display_round`（1-based 轮次号）/ `display_event_index`（压缩发生时该轮已写入的事件数），历史回放据此把压缩块插回触发它的轮次内部的事件位置。契约要求锚定压缩行位于其锚定轮次 `chat_round` 行**之前**——正常追加收尾天然满足（压缩行先独立落盘、轮次行收尾时追加在其后）；「回答插入（ask_user 再答）」与「编辑重发（原地重跑）」两条**非追加**收尾路径由后端写入时把锚定到目标轮次的压缩行重排到轮次行之前（`memory/chat_memory.py` 的 `_relocate_anchored_compaction_rows`，覆盖 add_chat_history 的替换/插入分支与 stop_current_round 的中断收尾）。前端解析器（`H5/js/history_parser.js`）同样不依赖物理顺序：按 `display_round` 预扫描收集锚点行、解析到锚定轮次时按 `display_event_index` 归位合并（兼容旧版后端产生的反序文件，避免压缩块被兜底显示到会话末尾）；锚定轮次不存在（已删除/尚未收尾）时锚点行保留在可见历史末尾兜底展示。
- 触发门槛：单轮压缩需"全量上下文超 `min(聊天窗口, 压缩模型窗口) × trigger_ratio` **且** 本轮轨迹 > 阈值一半"（防空转，避免历史主导时空转消耗压缩调用）；触发后会先压缩此前可压缩的多轮历史，再处理当前轮轨迹。
- **任务内预算管理**：长任务进行中，每批工具结果写入后若全量上下文超过统一压缩阈值，会**立即执行跨轮压缩并重建内存历史**——超出动态历史预算的老轮次压成累计摘要（预算 = 阈值 − 系统提示 − 工具定义 − 当前轮轨迹 − 摘要总预算 − 问题索引 − 余量；预算内的最近轮次保留原始对话），随后内存消息重建为"累计摘要 system（含运行时提示） + 全历史最近问题 + 当前任务轮"；当前任务轮的轨迹仍由单轮压缩管理。**若配置了历史压缩目标 `HISTORY_COMPACT_TARGET_TOKENS`，历史预算改为 `min(动态可用空间, 目标)`**，把历史整体压到目标以内以降低后续单次输入成本。
- 首调用预算检查：请求开始时若"历史+文件记忆+当前请求+工具定义"估算超过当前聊天模型窗口，文件记忆先降级为约 1500 字符的**文件索引**（仅文件名/类型/大小与按需读取提示）并推送 `warning`（`CONTEXT_BUDGET_FILE_DOWNGRADED`）；仍超窗（典型场景：切换到更小窗口的模型）进入**历史降级链**：
  1. **强制跨轮压缩**——预算按实际可用空间计算（窗口−系统−文件−当前请求−工具定义−安全余量），把全部未覆盖历史纳入累计摘要；
  2. **问题索引收紧**——在极小模型窗口下按剩余空间收紧最近问题索引，但不恢复原始历史轮次；
  3. 全部降级后仍超窗才报错终止。
 摘要始终以一个累计摘要块回传，摘要预算由 `summary_budget_ratio` 统一控制。

## 5. 工具 ToolsManage

| 接口 | 方法 | 参数 | 返回 |
|---|---|---|---|
| /tools/list | GET | refresh(可选, 默认 false) | `{tools[], total, servers[], server_metadata, failed_servers[], discovery, server_metrics[], mode}`；每项附加 `server_id`、`original_name`；跨服务重名、与内置工具同名、与 `over_task` 冲突或不符合模型工具名格式的 MCP 工具使用稳定的合格名作为 `function.name`，`original_name` 保留服务端名称。调用时后端按模型名恢复 `(server_id, original_name)`；单服务超时/失败不阻塞（记录于 failed_servers）。server_metadata 提供 persistent、浏览器模式及启用的 mcp_profiles/default_profile/locked_profile、连接提示，不包含命令/端点/凭据。单 Browser 工具仅一份，附带通用封装 `{mcp_profile, arguments}`，按连接选择路由，只把原始 arguments 发给 MCP；各工具附带可用 mcp_profiles 与 schema_variants，服务元数据含 profile_status |
| /tools/diagnostics | GET | 无 | 返回已配置 MCP 服务的 ID、传输方式、配置状态、persistent 及已识别浏览器的连接提示，不启动服务、不暴露命令/端点/凭据 |
| /tools/diagnostics | POST | server_id, action(connect/call), tool_name(调用时必填), arguments(JSON 对象), timeout_seconds(1–300), mcp_profile(可选已配置的 profile ID) | 新建 stdio 连接，检查握手、能力声明与工具 Schema；call 时校验后实际调用一次。mcp_profile 用于配置了 profiles 的任意 stdio MCP，参数放在请求顶层，工具 arguments 保持原始 MCP Schema。返回脱敏诊断报告 `{ok, steps, tools, result?, error?, elapsed_ms, ...}`，可附带 mcp_profile；只允许已配置服务，不接收任意启动命令。详见 [MCP 测试](mcp_diagnostics.md) |

### 工具列表缓存与预热

工具发现需要逐服务拉起 MCP 子进程完成完整握手（Python 服务的子进程冷启动约 1s，磁盘缓存冷/杀软扫描时可达数十秒），因此探测结果**默认带 TTL 缓存**，不再逐请求重探：

- **TTL 缓存**：最近一次探测结果整体缓存；TTL 内 `GET /tools/list` 与发送消息路径（生成任务开始时的工具加载）直接复用缓存（响应 `mode="cache"`），过期才重新探测（`mode="runtime"`）。TTL 由 `.env` 的 `MCP_TOOLS_CACHE_TTL_SECONDS` 控制（默认 60 秒，`<=0` 禁用缓存）；
- **强制刷新**：`refresh=1` 绕过缓存立即重探，对应前端「配置工具」弹窗的「刷新」按钮；
- **启动预热**：服务启动时后台线程先探测一次（`tool-registry-prewarm` 线程，失败不阻塞启动），重启后的首个页面加载/首条消息直接命中缓存；
- **失效同步**：`mcp_servers.json` 的 `servers` 键变更时，配置热重载线程会强制重探并刷新缓存（仅改 `inputs` 不触发），缓存不会滞后于配置变更。

### 可复用任务模板

| 路径 | 方法 | 用途 |
| --- | --- | --- |
| `/task_templates` | GET / POST | 列出摘要 / 新建模板定义 |
| `/task_templates/options` | GET | 可选 source_session_id，返回可用模型、工具与当前配置捕获值 |
| `/task_templates/validate` | POST | 校验模板定义，无写入副作用 |
| `/task_templates/{id}` | GET / PUT / DELETE | 读取 / 按 `{template, version}` 更新 / 按 version 查询参数删除 |
| `/task_templates/preview` | POST | `{template, source_session_id}` → `{summary, fingerprint}`，验证依赖和路径，无模型或 MCP 调用 |
| `/task_templates/start` | POST | 额外传入 request_id（UUID）和 expected_fingerprint，幂等创建独立配置会话，返回初始任务草稿，不自动发送 |

模板仅保存模型引用；不打包认证信息、模型参数、会话历史或远端响应链。工具与预算支持沿用或指定（0 为无限制），自定义空工具集合表示无工具。完整语义及导入导出格式见 [任务模板说明](task_templates.md)。

## 6. 文件 FileUpload

### POST /file/upload_session_files
上传单个文件并解析文本（单文件 ≤10MB），结果写入文件记忆；前端选择多个文件时逐个请求（最多 10 个）。
**支持类型**：富文档 pdf/docx/doc/csv/xls/xlsx 走专用解析器；常见文本类扩展名（代码/配置/日志/数据等约百余项，`factory/file_factory.TEXT_FILE_EXTENSIONS`）直接按文本解码入库；未知扩展名先二进制嗅探（前 8KB 含空字节或控制字符占比 >10% 判为二进制拒绝，通过则按文本解码）。文本解码回退链 `utf-8-sig → utf-8 → gb18030 → big5 → latin-1`（GBK 等中文编码文件不再乱码）。
- Body: 单个文件的原始字节，`Content-Type: application/octet-stream`；Query: `filename`(必填)、`session_id`
- 返回: `{total, success, failed, results[], upload_id}`；`results[]` 每项 `{filename, status(success/failed), message?, type?, content_length?, content_truncated?, content_total_chars?, stored_name?, abs_path?, native_doc_supported?, parse_failed?}`
- **文本入库截断**：解析文本超过 `FILE_TEXT_MAX_CHARS`（.env，默认 200000 字符）时截断入库并标记 `content_truncated=true`（`content_total_chars` 为截断前总长）；文件清单给出原文绝对路径 `abs_path`，模型可用内置 `read_file` 按路径续读剩余内容。
- **原生文档容错**：会话生效模型声明支持该类型（`supportDocTypes`）但本地解析器缺失/解析失败时，上传仍成功——保存原始文件并入库 `parse_failed=true`（`content` 为空），用户启用 `read_document` 后，模型可调用 `read_document(mode="native")` 按需读取原文（不因未装 PyMuPDF/python-docx 而阻断上传）。
- 上传文件保存为 `history_files/session_files/<session_id>/<文件名>.json`（目录按前端传入的 `session_id` 命名，仅存解析出的文本内容）；
  同时把**原始文件字节**另存到 `history_files/session_files/<session_id>/files/<名>_<随机>.<ext>`（供 `GET /file/get_session_document` 点击预览/下载），
  `results[]` 与 file_memory 记录均携带 `stored_name`（保存失败时为 null，不影响解析结果）；
  上传成功后会把该目录名写入对应聊天会话 jsonl 的 `_meta.upload_id`（会话文件不存在时自动创建），
  供 `/chat_history/delete_file` 连带清理；`upload_id` 为实际记录的目录名（记录失败时为 null，不影响上传结果）。
- **解析内容注入方式（清单 + 按需读取）**：解析文本不再全量拼接进系统提示——由后端构建「文件清单」注入（普通文本口径的小文件内联全文 / 大文件节选开头，总预算 16000 字符）。启用 `read_document` 时清单附读取提示，且当前模型 `supportDocTypes` 命中的原生文档只显示文件索引，不重复内联解析全文；未启用时，原生候选按解析文本清单展示。模型需要更多内容时，在已启用工具的前提下调用 `read_document`，按原生文件或字符区间读取（详见下文「内置 read_document 工具」）；清单块计入 `token_stats.file_memory_tokens`。截断入库的文件在清单中给出原文绝对路径，供模型 `read_file` 续读剩余内容。

| 接口 | 方法 | 参数 | 返回 |
|---|---|---|---|
| /file/get_session_file_memory | GET | number(1-10,默认10), session_id | `{total, files[]}`，`files[]` = `{timestamp, filename, type, content, size}` |
| /file/get_session_file_text | GET | number(默认10), max_total_chars(默认3000), session_id | `{summary, length}`（纯文本摘要，供 LLM 上下文） |
| /file/delete_session_file_memory | DELETE | filename(必填), session_id | `{message, deleted_count}` |

### POST /file/upload_session_media
上传聊天多媒体附件（图片/音频/视频），**原始字节**保存到 `history_files/session_files/<session>/media/`。
- Body: 单个文件的原始字节，`Content-Type: application/octet-stream`；Query: `filename`(必填)、`session_id`；前端多文件逐个请求（最多 10 个）。
- 限制：单文件上限按类别——图片/音频 20MB、**视频及 GIF 600MB（流式落盘，不整体读入内存）**；扩展名白名单——图片 png/jpg/jpeg/gif/webp/bmp/ico/tif/tiff（ico/tif/tiff 视觉模型不原生接受，上传时由 Pillow 自动转为 PNG 再落盘，需安装 pillow）、音频 wav/mp3/m4a/ogg/flac、视频 mp4/webm/mov/mkv
- 返回: `{total, success, failed, results[], upload_id}`；`results[]` 每项 `{filename, status, stored_name, media_ref, kind(image/audio/video), mime, size}`
- 聊天消息引用方式：`content` 部件列表中 `{"type":"image_url","image_url":{"url":"media://<stored_name>"}}`（音频为 `{"type":"input_audio","input_audio":{"data":"media://<stored_name>","format":"wav"}}`，视频 `video_url`）。
  后端发送上游前把 `media://` 引用解析为 OpenAI 兼容格式：URL 类部件 → `data:<mime>;base64,<b64>`，`input_audio.data` → 纯 base64；`https://` 与已内联 `data:`/base64 原样透传（url 与 base64 双格式兼容）。
  **大图自动降采样**：超过 2MB 的图片（GIF 除外，无论动静）在解析时改发 JPEG 缩略图——长边 ≤1568px、质量 85，缓存到 `<session>/thumbs/<原名>.thumb.jpg`（按原文件 mtime+size 指纹失效重建）；生成失败回退原图。原图仍完整落盘，预览/下载不受影响。前端在**发送前**也做同等压缩（canvas 重采样，压缩无收益保留原文件），双保险进一步降低上传体积与视觉 token 计费。
  **视觉 API 拒绝格式的自动转换（发送上游前，不动落盘原图）**：静图 gif 与 bmp/ico/tif/tiff 统一转 PNG；**动图 gif 转 H.264 MP4**（Pillow `is_animated/n_frames` 判动静动，动图经 ffmpeg fps=10 + minterpolate 补帧 30fps + libx264 编码为 mp4，部件类型随之变为 `video_url`；ffmpeg 定位三级回退：系统 PATH → `imageio-ffmpeg` 包内置静态二进制 → 均缺失时按静图回退链路兜底）；转换缓存到 `<session>/media_transcode/<原名>.conv.<png|mp4>`（同款 mtime+size 指纹失效）。原生格式（png/jpg/jpeg/webp）不变。
- 历史落盘与回放只保留 `media://` 引用（JSONL 不膨胀），历史轮次不重复注入媒体数据；文本口径提取 text 部件，媒体部件以 `[图片]/[音频]/[视频]` 占位，原生文档部件在完整模型响应后转为 `[文档 名字]` 占位。

### GET /file/get_session_media
读取会话内已上传的媒体文件原始字节（消息气泡缩略图、音视频播放等用途）。
- Query: `name`(必填, 即 stored_name，禁止路径分隔符), `session_id`
- **支持 HTTP Range 请求**（`bytes=start-end` / `bytes=-N`，命中时返回 206 Partial Content，带 `Accept-Ranges`/`Content-Range` 头）：音频/视频进度条可**即时拖动跳转**，无需等待整体缓冲完成
- 返回: 文件字节流（Content-Type 按扩展名推断；带 Range 时为 206 切片）；不存在 404

### GET /file/get_session_document
读取会话内已上传文档的**原始文件字节**（前端点击预览 PDF/文本/下载原文件）。
原始字节在上传解析时另存于 `history_files/session_files/<session>/files/`（`upload_session_files` 返回的 `stored_name`，并写入 file_memory 记录）；旧版本上传的文档无原始字节，无法预览。
- Query: `name`(必填, 即 stored_name，禁止路径分隔符), `session_id`
- 支持 HTTP Range 请求（206），大 PDF 按需加载
- 返回: 文件字节流（Content-Type 按扩展名推断）；不存在 404

### GET /file/get_local_file（⚠ 无访问范围限制）
读取本地文件原始字节：媒体伪标签 `<image>/<audio>/<video>/<pdf>` 的本地路径 src 解析出口（前端 markdown 渲染时把本地路径改写为本端点 URL）。
- Query: `path`(必填), `session_id`(默认 "default")
- `path` 两种取值：**绝对路径**——全设备任意路径直接读取（当前无授权/白名单限制，仅在受信任本机环境使用）；**相对路径**——按会话生效工作目录解析（`_meta.work_dir` → `DEFAULT_CHAT_WORK_DIR` → 进程 cwd），与模型/工具的相对路径语义一致
- 支持 HTTP Range 请求（206）；文件不存在 404、path 为空 400

### 内置 read_document 工具（factory/agent_runtime/builtin_tools.py）
用户上传文档（pdf/docx/doc/csv/xls/xlsx/md/txt 等）按**「文件清单 + 按需读取」**方式进入模型上下文（替换旧版全量拼接）：

- **文件清单**（`memory.file_memory.build_file_manifest_text`，随首条 system 消息注入）：普通文本口径的小文件（解析文本 ≤4000 字符）内联全文；大文件给开头节选。选中 `read_document` 时，清单会附读取提示；当前模型 `supportDocTypes` 命中的原生文档只显示文件索引和读取提示，不预先内联解析全文或上传原始文件，避免重复发送。未选中时不显示读取提示，原生候选回退为解析文本清单（小文件内联、大文件节选）；清单总预算 16000 字符，超出按「新文件优先」收缩；
- **read_document 工具**（用户在「配置工具」→「内置工具」中显式勾选后才注入）：
  - `filename`（必填）：上传文件的原始文件名，或明确提供的本地文档路径；
  - `mode`：`auto`（默认）、`text`、`table` 或 `native`。`auto` 按当前生效模型对**目标文件扩展名**的 `supportDocTypes` 声明选择原生输入；不支持原生输入的 CSV/TSV/XLS/XLSX 自动返回 Markdown 表格，其他类型返回解析文本。此分流不使用通用 `vision` 标志；图片视觉能力不等于文档原生能力；
  - `offset` / `limit`：文本字符区间，`offset` 从 0 开始，默认 `offset=0`、`limit=10000`，单次 `limit` 上限 20000，并受当前模型预算收紧。`has_more=true` 时使用 `next_offset` 继续；旧参数 `start_char` / `max_chars` 兼容。`auto` 提供 offset 时走文本模式；只提供 limit 时表格仍按行读取，limit 限制表格字符数；
  - `sheet` / `header_row` / `start_row` / `row_limit`：表格模式选择工作表（默认首表）、表头行（默认 1，0 表示无表头）、数据开始行（默认表头之后）、最多数据行（默认 100，上限 200）。使用这些参数可让 auto 强制解析表格，不与 offset 或 PDF 页区间混用。每页重复表头，包含原始行号，完整保留空单元格、引号内分隔符和换行（显示为 `<br>`）。标题为空时按列号补名称，重复标题不合并；
  - 表格结果包含 `{mode: "table", format: "markdown_table", sheet, sheets, headers, header_row, total_rows, start_row, end_row, rows_returned, content, has_more, next_row?, next_sheet?}`。用 `start_row=next_row` 继续当前工作表；用 `sheet=next_sheet` 并移除 start_row 读取下一工作表。无表头文件须设 `header_row=0`，避免误将第一行数据视为标题；
  - `page_start` / `page_count`：原生 PDF 按物理页读取，页码从 1 开始，每次最多 20 页。服务端生成结构完整的页面子 PDF，再作为原生文档部件发送；只有当前模型声明支持 PDF 原生输入时可用。其他格式可用解析文本的 `offset` / `limit`；
  - 文本结果返回 `{filename, type, mode, total_chars, offset, limit, content, has_more, next_offset?, message}`。原生结果不附加解析文本，只返回文件引用和发送说明；工具返回前会剥离 base64 部件；
  - 显式 `mode=text` 的 CSV/TSV 保留原始文本，按字符分页；Excel 上传解析也保留工作表和表头。表格工具优先重新读取保存的原始文件，因此旧 Excel 记录缺失表头时可恢复，历史落盘文本不改写。原始 Excel 不存在时不能可靠重建列关系，明确报错；
  - Word `.docx` 的 `auto/text` 在不支持原生文件输入时，按正文顺序保留段落和 Markdown 表格。表格用中性的「列 1、列 2…」及「原始行号」标识，首行（包括真实表头）作为原始行保留，不猜测或丢弃首行；空单元格保留，多行内容显示为 `<br>`，横向/纵向合并位置标记为 `[合并至 R行C列]`。嵌套表格在父单元格留下引用，并在父表后单独输出完整内容及所在行列。Word 仍用 `offset/next_offset` 按字符续读（片段可能跨越表格行），不使用电子表格的 `sheet/start_row` 参数；
  - 旧上传 DOCX 即使没有 `content_truncated` 标记，也优先从保存的原始文件重新解析，以恢复旧解析器遗漏的表格；使用有界缓存，历史解析记录不改写。原始文件缺失或重解析失败时，返回已保存文本并带 `parse_warning`，明确说明旧文本可能缺表，不能据此断定文档没有表格；
  - DOCX 解析覆盖正文和单元格中的段落、表格及内容控件，不复刻字体/颜色/物理页码，也不提取页眉页脚、文本框或图片内文字。旧二进制 `.doc` 仍依赖 antiword/catdoc，表格布局不保证；需要结构化表格时先转为 `.docx`；
  - Excel 使用 openpyxl（XLSX）或 xlrd（XLS）。公式读取已保存的缓存值；没有缓存时返回公式表达式并提示，服务端不重新计算。CSV/TSV 支持 BOM、UTF-8、常见中文编码和 CSV 引号语义；
  - 大文件分两层限额：文本解析原始文件最多 10 MiB；表格最多每表 50000 行、1024 列，整文件 20 万行/单元格、4 Mi 字符、100 工作表。XLSX/DOCX 解压总量最多 128 MiB、单项最多 64 MiB，超限拒绝并建议拆分，不静默丢行。模型结果按生效模型窗口、当前上下文及同轮工具数量分配 token 预算，完整 JSON（含元数据）参与估算，预留安全余量；表格不截断行，文本保留精确续读偏移。预算不足时提示先压缩，发送前仍执行上下文预算检查。token 使用项目估算器，非供应商精确分词；原生文档使用独立字节/数量配额，不能由文件字节数保证 token 数；
  - DOCX 正文解析另限最多 4 Mi 字符、20 万个表格网格单元格（含合并占位）、1024 列、1000 个表格、16 层表格嵌套；超限明确失败，不输出假装完整的缺表文本。分页解析入口与上传/工具读取共用此解析器；损坏或超限的 DOCX 不回退为 ZIP 字节乱码；
  - 原生模式不可用或文件超过单文件大小限制时，`mode=auto` 在文本解析上限内尝试回退并说明原因；显式 `mode=native` 返回错误。显式 `mode=text` 始终读取解析文本；
  - 对本地路径，原生分支不预先执行文本解析；回退文本时才解析。文本分段读取复用按文件修改时间和大小键控的有界解析缓存，避免每个片段重复解析；
- **超窗降级**：清单仍导致首调用超窗时，进一步降级为「文件索引」（仅文件名/类型/大小，`get_file_memory_index`），并推 `CONTEXT_BUDGET_FILE_DOWNGRADED` 警告；
- **token 统计**：`GET /chat_context/token_stats` 新增 `file_memory_tokens` 字段（清单块估算 token），并计入 `request_context_tokens`。

### 原生文档输入（模型 supportDocTypes 声明的文件类型）

只有当用户启用了 `read_document`、模型实际调用它，且目标文件扩展名命中 models.json 的 `supportDocTypes`（`GET /chat_config/models` 返回归一化字段 `support_doc_types`）时，才按需发送原生文档。`read_document` 未启用时不会进入工具 schema；它和 `vision` 图片/视频能力是相互独立的能力声明：

- **部件形态**：OpenAI Chat Completions `{"type":"file","file":{"filename","file_data":"data:<mime>;base64,..."}}`（服务端已分别适配三种协议：Chat Completions 使用 `file` 部件，Messages 使用 `document`，Responses 使用 `input_file`）；
- **发送节奏**：原生文件只随紧接着的一次模型请求发送。收到完整响应后，内存消息中的原生部件转为 `[文档 文件名]` 占位；仍需原文时模型再次调用 `read_document`。不会在首轮或后续每轮自动重复上传所有支持类型的文件。截断续写或工具调用流超时时暂时保留部件，供重试使用；
- **分段与大小**：原生读取受 `NATIVE_DOC_MAX_BYTES` 单文件限制（默认 20MB），工具读取原始字节另有 64 MiB 硬上限；本地原生文件不受文本解析的 10 MiB 上限约束。原生 PDF 可用 `page_start` / `page_count` 选择最多 20 页并发送有效子 PDF；非 PDF 文档可用 `mode=text` 和 `offset` / `limit` 分段读取解析文本。PDF 页段仍要求源文件在读取上限内；
- **批次预算**（.env 可配、动态热生效）：同一次模型请求最多 `NATIVE_DOC_MAX_ITEMS` 个文件（默认 3），原生文件总量最多 `NATIVE_DOC_TOTAL_MAX_BYTES`（默认 40MB）。`mode=auto` 超预算时回退到文本模式；显式 native 或 PDF 页选段超预算时返回错误，模型可在下一次请求中单独读取；
- **供应商数量配额**：`models.json` 的 `mediaLimits.document` 限制最终 API 请求中原生 `file` 部件数量，`total` 为文档与图片/音频/视频共享的总配额；不是 `read_media` 专属配置。它与上述服务端批次预算同时生效，解析文本不占配额。最终请求因供应商配额裁剪文档时不会自动回退解析文本，需要模型另行调用 `read_document(mode="text")`。详见 [多模态输入限制](media_limits.md#配置归属与文档工具的关系)；
- **解析与回退**：上传时照常保存解析文本，供非原生模型、显式 `mode=text` 和自动回退使用。原生读取结果不附加解析文本，避免解析文本与原文件重复进入上下文；本地解析器缺失或解析失败但模型声明支持该类型时，上传仍成功，可通过原生读取查看；
- **落盘**：原始文件字节保存在会话文件目录，供按需读取；原生 base64 部件只存在于内存请求消息中。`read_document` 工具结果、JSONL 及子智能体事件只保存文件引用、文件名、页码范围和一次性发送说明，不保存原生 base64。父循环与子智能体共用读取和清理逻辑（`memory/file_memory.py` 原生文档函数族）。

### 内置 read_media 工具（factory/agent_runtime/builtin_tools.py）

详细参数、调用示例和回传链路见 [read_media 使用说明](read_media.md)；供应商/模型级 `mediaLimits` 完整示例见 [媒体类型与数量限制](media_limits.md)。

模型可调用的媒体读取内置工具（「配置工具」→「内置工具」分组勾选 `read_media`），
把媒体来源解析为 base64 回传给多模态模型，**本地/网络/用户上传统一入口**：

- `references`：媒体来源数组（可混用）：
  1) `media://` 会话引用（用户上传或 read_media 自行注册的来源）；
  2) 本地文件路径（绝对路径或相对会话工作目录的路径，worker 进程已 os.chdir）；
  3) http(s) 网络直链（通常把 URL 传给上游供应商拉取；需要格式转换时临时下载）。
  本地路径直接读取原文件，不自动复制入会话媒体库；
- `quality`：可选，50-100（默认 85）——仅对超过 2MB 的大图降采样生效
  （长边 1568、JPEG 质量按该参数；小图/GIF 按转换后口径回传）；
- `start_time` / `end_time`：可选，视频与动图 gif 的**区间读取**秒数
  （精确到帧，毫秒精度；内部按源帧率吸附到帧边界）。语义约定：
  - **未指定区间**的视频/动图默认读 `[0, min(时长, 60s)]`（单次注入上限
    `VIDEO_MAX_READ_SECONDS = 60`），返回 `video` 元信息块含实际读取区间，
    `truncated=true` 表示还有剩余内容，模型可按 `[上一段 end, end+60]` 续读；
  - **显式区间**（仅 `start_time` 或两者）：单次超过 60 秒自动截断为
    `[start, start+60]` 并标记 `truncated`；
  - **元数据探测约定**：`start_time == end_time`（如 `0`/`0`）只返回元数据
    文本（时长/帧率/分辨率/大小，不回传视频数据）；`end_time < start_time`
    参数错误；`start_time` 超出视频时长参数错误；
  - 返回值 `loaded[]` 每项携带 `video` 块 `{duration, fps, width, height,
    read:{start,end,seconds,truncated}}`（探测约定时为 `probe:true` 且无
    `read`）；`duration` 不可得时按帧计数估算（`estimated_duration:true`）；
  - 动图 gif 先转码 mp4 再按区间切片（同一转码缓存复用）；切片缓存
    `<原名>.clip_<start>_<end>.mp4` 按源文件指纹失效；**网络直链视频不支持
    区间读取**（URL 直传由供应商拉取）；同引用不同区间视为新的读取
    （去重键 `reference#start-end`）；已回收的视频区间允许重新读取；
- **格式自动转换**（与聊天附件注入同口径）：视觉 API 拒绝的图片格式在
  构建部件前自动转换——静图 gif 与 bmp/ico/tif/tiff → PNG（Pillow）、
  **动图 gif → H.264 MP4**（流式字节扫描判动静动 + ffmpeg 转码「先缩放后
  插值」，部件类型变为 `video_url`；转码失败回退首帧 PNG/JPEG 缩略图）；
  `loaded[]` 每项额外携带 `converted` 元信息（`{original_format,
  converted_format, animated, converted_kind}`，未转换为 null）；网络直链
  遇到被拒格式时临时下载（上限按内容判定：gif 600MB / 其他 30MB）走同一
  转换内核，转换失败回退 URL 直传原行为；
- **ffmpeg 定位三级回退**：系统 PATH → `imageio-ffmpeg` 包内置的静态
  二进制（requirements.txt 已含，`pip install imageio-ffmpeg` 即得，无需
  系统级安装/管理员权限，自带 libx264 与 minterpolate）→ 转换不可用
  （静图 gif 回退首帧 PNG）；fresh 环境装完 requirements 即完整可用；
- 规模边界沿用媒体上传规则（图片/音频 20MB、视频 600MB）；读取侧按内容判定：静图类 30MB、动图 gif 与视频 600MB、音频 20MB，超限直接拒绝（错误占位注明原因，绝不注入原始大文件）；
- **无内容安全边界**（当前策略：工具由用户提供；本地/网络来源不做白名单
  拦截，本地路径相对会话工作目录解析）；用户授权确认逻辑后续接入：
  来源审计字段（`source_type` = session/network/local、`source` = 原始引用）
  已在加载链路沿途携带，届时在 `register_media_source` 入口挂确认钩子；
- 返回为纯文本元信息（读取了哪些、来源类型、实际生效 quality、是否降采样/
  跳过原因）；**数据本体（base64）不进入工具结果文本**——工具结果按原样落盘
  JSONL，媒体数据由后端按 loaded 项的 `reference+quality+区间` 坐标经
  `load_any_media_model_part` 现场加载为 user 消息多模态部件
  （`image_url`/`video_url`/`input_audio`），在工具结果处理完成后追加进
  后续模型请求上下文（仅内存、不落盘历史），token 统计按多模态部件固定
  占位计费；加载失败时以占位文本告知模型；
- **单次调用最多 5 个**（超出的引用标记 `limit_5_per_round` 跳过）；父任务同一条模型回复仅执行首次 `read_media` 调用。当前消息中仍保留的图片/音频部件按引用与区间去重；视频部件会在读取新片段时回收，随后可再次读取相同区间。子任务也使用相同的现存部件判定；只有待注入批次超过 5 个时才保留最近 5 个。

- **供应商配额**：工具最多 5 个来源与 API 请求媒体配额是不同层次。整份请求（包括历史实际媒体）还受 `mediaLimits.total/image/video/audio/document` 限制；已知配额不足时跳过来源并返回原因，首次检测到明确数量错误时自动裁剪请求副本重试。模型须检查“未发送”提示，不能把加载成功等同于供应商已接收。模型级配额对象整份覆盖供应商级对象，未配置图片配额也不等于自动启用视觉能力。

## 7. Skills 提示词库 Prompts

管理 `prompt/md_files/` 目录下用户自管理的 Markdown 提示词文件（可复用的聊天提示词）。
文件也可在文件系统中直接增删改，与接口操作等效（读盘即最新内容）。
文件名校验：仅允许中英文、数字、下划线、连字符、空格和点，自动补 `.md` 后缀，
拒绝路径分隔符与 Windows 保留设备名（CON/PRN/AUX/NUL/COM1-9/LPT1-9）；
`prompt/md_files/` 为空时首次访问自动播种 `示例提示词.md`。

### GET /prompts/list
- 返回: `{"prompts": [{"name", "size_bytes", "updated_at"}, ...], "total": 数量}`，按更新时间倒序

### GET /prompts/read?name=
- Query: `name`（必填，可省略 `.md` 后缀）
- 返回: `{"name", "content"(Markdown 原文), "size_bytes", "updated_at"}`；不存在 404

### POST /prompts/create
- Body: `{"name", "content"(可选, 默认空)}`
- 行为: 新建文件；同名已存在返回 409；名称非法返回 400

### POST /prompts/save
- Body: `{"name", "content"}`
- 行为: 保存内容（存在则覆盖，不存在则创建）；内容上限 512KB

### POST /prompts/rename
- Body: `{"old_name", "new_name"}`
- 行为: 重命名；原文件不存在 404、目标同名 409

### POST /prompts/delete
- Body: `{"name"}`
- 行为: 删除文件；返回 `{"state": "succeed", "name"}`；不存在 404

## 8. 根路由
- `GET /` → `{"message": "欢迎使用智能体工具项目(Ytools)接口"}`

## 9. 重启维护工具（RestartMcp，mcp_server/restart_tools_server.py）

> **当前状态：不可按下述设计流程使用。** `main.py` 中写入 `service_state.json` 的调用已被注释，项目根目录也缺少下述 `restart_helper.py`。以下保留为设计说明；启用前需补齐实现并重新验证。当前 `setting/mcp_servers.json` 未注册 RestartMcp。

模型可调用的开发运维 MCP 工具（工具选择中勾选 `RestartMcp` 分组即授权），用于
「修改代码后自驱动重启服务，并在重启完成后续接同一会话任务」。三个工具均为
MCP 工具链路调用，返回 JSON 字符串：

### restart_service
- 参数: `session_id`（必填）、`follow_up`（必填，≤500 字符续任务指令）、
  `delay_seconds`（10-180 默认 25：派发到强制终止的延迟秒数）
- 行为: 校验（follow_up 非空 / service_state.json 快照存在且 pid 存活 / 60s 冷却 /
  无残留调度）→ 写 `history_files/lock/restart_pending.json` 与
  `restart_pipeline.cmd` → 以分离进程派发流水线后**立即返回 scheduled**；
  流水线延迟 delay 后 `taskkill /F /T` 树杀主进程（含会话 worker 防孤儿），
  拉起项目根 `restart_helper.py`：等端口释放 → 分离启动 main.py → 健康轮询 →
  向 `POST /chat_with_tool` 注入 follow_up 作为该会话最新用户消息
  （`use_backend_history` 默认 true，服务端自动拼接全部历史；注入成功后
  删除 pending 文件）。
- 返回: 成功 `{"ok": true, "status": "scheduled", main_pid, new_port,
  delay_seconds, message, pending, log}`（此刻进程尚未被杀）；失败
  `{"ok": false, "reason"}`（含冷却期 / already_scheduled / 快照缺失 /
  pid 已不存活 / 参数非法等原因，请先按 reason 处理勿盲重试）。
- 使用约定: 调用前把当前进展与下一步计划写入 follow_up；调用后**立即结束本轮**
  （不再调用其它工具），等流水线在后台完成杀/启/注入；结果查证
  读 `history_files/lock/restart_done.json`（ok=true 且 injected=true 为成功）。

### restart_cancel
- 参数: 无
- 行为: 撤销尚未执行的重启调度（删除 restart_pending.json 与 restart_pipeline.cmd）；
  已进入 helper 恢复阶段（pending 被消费）时无法撤销。

### restart_status
- 参数: 无
- 行为: 只读返回 `{"cooldown_remaining", "state"(service_state.json),
  "pending", "done"}`，供模型或人工排障。

落盘文件（均位于 `history_files/lock/`）：`service_state.json`（main.py 启动时写的
pid/port/project_root/python_exe 快照）、`restart_pending.json`、
`restart_pipeline.cmd`、`restart_done.json`、`restart_helper.log`、
`restart_pipeline.log`、`restart_cooldown.json`。测试: `test/test_restart_tool.py`
（18 用例，调度全部模拟派发不真杀进程）、`test/restart_stdio_smoke.py`（stdio
协议冒烟）、`test/manual_restart_e2e.py`(真机人工验证清单)。

## 10. 表格导出 Export

聊天里 md 表格「更多」菜单（复制 Markdown / 下载 Excel）的后端支撑。
xlsx 生成器为纯标准库实现（`factory/xlsx_export.py`，zipfile + XML，零第三方依赖），
md 表格解析在 `factory/md_table_export.py`（与前端同语义：行内代码/转义竖线不切断分列、
行内标记清理、链接取 URL）。

### POST /export/table/xlsx
- Body: `{"markdown": md表格原文(必填, ≤200KB), "filename": 下载文件名(可选, ≤60字符)}`。
  `markdown` 为渲染时保存在 `data-table-raw` 里的原始表格文本（含表头行 + 分隔行）。
- 返回: xlsx 文件字节流（Content-Type
  `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`），
  响应头 `Content-Disposition`（filename* UTF-8 中文文件名）、
  `X-Export-Rows` / `X-Export-Cols`（实际行列数）；解析失败 422 `{detail}` 中文原因
  （非表格文本 / 缺分隔行 / 规模超限：行 ≤5000 列 ≤64 总格 ≤200000）。
- xlsx 特性：Sheet 名 `Sheet`；首行表头加粗样式；数字单元格原生数值类型；
  单元格内换行转义为 `_x000A_`；清洗异常单元格写入灰色底红字错误占位样式
  （显示「原值 + 导出失败说明」，不拖垮整表）。
- 前端交互：`H5/src/app/messages_tables.ts`（表格按钮事件与下载）、`H5/js/markdown.js`
  （`data-table-raw` 保存原文与「复制 / 更多」按钮组：更多菜单含
  复制 Markdown / 复制图片 / 下载 Excel）、`H5/js/table_canvas.js`
  （复制图片 canvas：列宽两轮收敛 + 行高自适应，长文本逐字换行不再截断）。
  测试: `test/test_table_export.py`（17 用例）、`H5/test_h5/table_export.test.js`。

## 11. 账号资料 UserProfile

`GET /user/profile` 返回当前账号的 `{state,name,default_name,max_length,persisted,source:"account"}`，不返回主机配置路径。`POST /user/profile` 接受 `{name}`，保存到当前账号记录；去首尾空白、最多 32 字符、拒绝控制字符，空白恢复为用户名。侧栏仍支持就地编辑。

账号安全 API：`/auth/status`、`/auth/login`、`/auth/me`、`/auth/csrf`、`/auth/logout`、`/auth/logout_all`、`/auth/sessions`、`/auth/mfa/start|confirm|verify`、`/auth/reauthenticate`、`/user/password`、`/user/usage`；管理员使用 `/admin/users`、`/admin/users/{id}`、`/admin/users/{id}/password`、`/admin/users/{id}/limits`、`/admin/audit`。具体方法和请求结构以受保护的 OpenAPI 为准。

新会话可先 `POST /chat_history/ensure_session` `{session_id}` 登记归属，服务不会因此创建空 JSONL。已有未归属历史不能被在线认领，必须由 CLI 明确迁移。普通成员 `/chat_with_tool` 强制 `tool_names=[]`；显式请求主机工具返回 403。账号级额度跨会话、重试、辅助模型和 worker 累计。


### 子智能体全局限制与独立停止

| 接口 | 方法 | 请求 | 响应 |
|---|---|---|---|
| `/chat_config/sub_agent_limits` | GET | 无会话参数，全局生效 | `{max_rounds, timeout_seconds, defaults}` |
| `/chat_config/sub_agent_limits` | POST | `{max_rounds: 非负整数, timeout_seconds: 非负有限数}`，缺省为 40、900 | `{state, updated, config}`；保存 `.env`，后续聊天任务刷新配置 |
| `/stop_sub_agent` | POST | `{session_id: string, agent_id: string}` | `{ok: boolean}`；仅停止指定子任务，已结束/不存在返回 false；worker 确认超时返回 503 |

轮次上限和整体超时均以 0 表示不限制；已派发子任务使用配置快照。停止、超时和轮次耗尽会发出 `sub_agent.done`（状态分别为 stopped/timeout/max_rounds），并向父智能体返回进展报告。单独停止不会结束父任务或其他子任务；已经提交到线程的工具可能继续完成，已执行文件修改不会回滚。

编辑重发或删除历史轮次会一并清理其 `chat_round.events` 内的子智能体事件；前端回复容器统一带轮次标记，包括刷新重连复用历史用户气泡的情况，避免旧子任务块残留。

## 工具权限与审批

权限支持全局默认和会话覆盖：`ask` / `full_control`，会话 `null` 表示跟随全局；新任务固定模式及实际工作目录，设置改变从下个任务生效。

| 路径 | 方法 | 请求/返回要点 |
|---|---|---|
| `/chat_config/permissions` | GET | 可选 `session_id`；返回 `global_mode/session_mode/mode/root` |
| `/chat_config/permissions` | POST | `{mode, session_id?}`；会话 `mode:null` 清除覆盖 |
| `/tool_approvals/pending` | GET | 必填 `session_id`；返回 `approvals` 和挂起的 `tasks` |
| `/tool_approvals/{id}/decision` | POST | `{session_id, epoch, decision:"approve"|"deny"}`；恢复服务后旧代次不能放行新调用 |
| `/tool_approvals/tasks/{id}/resume` | POST | `{session_id}`；恢复检查点，执行结果未知时 409 |
| `/tool_approvals/tasks/{id}/cancel` | POST | `{session_id}`；放弃任务和审批，不回滚已经发生的工具效果 |
| `/tool_approvals/preview` | POST | `{session_id, source}`；返回预览审批或绑定来源的短期票据 |
| `/permissions/media` | GET | `session_id/source/grant?`；未经批准的外部来源 403，支持本地媒体 Range |

这些接口使用服务端登录 Cookie；写操作还需匹配 Origin 与 `X-CSRF-Token`。审批决定校验账号、会话、审批 ID 和执行代次。媒体读取票据绑定账号、登录设备、认证版本、会话与来源，5 分钟到期；撤销登录立即失效。主机文件与外部预览仅向具备工具执行权限的账号开放。

SSE 新增 `{event:"tool_approval",phase:"requested"|"resolved"|"cancelled",approval:{id,task_id,epoch,session_id,agent_id,tool_call_id,state,tool,args,paths,sources,root,reason,server,original_name,round,tool_index,seq?,parent_tool_call_id?,...}}`。`round` 为父会话轮次，子任务附带模型调用轮次 `seq` 及父派发调用 ID，用于绑定主工具、子任务内部工具与顶部的同步审批按钮。事件落在 `chat_round.events`，审批事件仅用于落盘审计，不单独生成展示块；刷新时从 pending 接口恢复原工具块上的有效按钮。原有正文和思考格式保留，`tool_return` 补充 `tool_call_id` 防止同名并发工具结果串位；拒绝生成带原 tool call ID 的配对错误结果。

完整使用方法、存储和恢复边界见 [工具权限说明](tool_permissions.md)。

### 会话归档接口

- `PUT /chat_history/archive`：`{session_id, archived: boolean}`，归档/取消归档。
- `GET /chat_history/archives?q=&limit=50&offset=0`：分页标题列表与计数。
- sessions/summaries 新增 `archive_scope=active/archived/all`（默认 active）；search 同名参数默认 all，结果附带 archived；meta 增加 archived/archived_at。

详见 [会话归档](session_archives.md)。
