# 子智能体（Sub Agent）实现说明 V1

2026-10-22 工具优化：子任务最终报告同时受父模型剩余 token 预算与字符硬上限约束；所有内置参数先校验再审批。文件、文档和媒体工作移入线程，媒体部件在内存复用；停止/超时会向前台命令发送取消信号并回收进程树。文件写入另有按真实路径的跨进程锁和提交前版本复核。简短模型用法见 [内置工具](builtin_tools.md)。

> 版本：V1（2026-08 定稿；P0/P1 及 P2 大部分已实现，正文为现行实现描述）
> 定位：作为实现与修改的**唯一依据文档**；实现偏差必须回写本文档。
> 已补齐 heartbeat、阶段状态、三种接口的子任务上下文压缩和并行文件版本保护，详见第 15 节。原 V2 规划中的 `parent_round_number` 入链、`sub_agent_model` 独立角色、`tool_original_names` 协议名还原及 `read_media` 媒体引用透传均已提前落地；详见第 14 节更新状态。

---

## 0. V1 决策摘要（相对初版方案的四处修订）

| # | 议题 | 初版方案 | V1 决策 | 依据 |
|---|---|---|---|---|
| 1 | 子智能体身份 | `agent_id = 父级 tool_call_id` | **独立 `agent_id`** + `parent_agent_id` + `parent_tool_call_id` 三字段 | 一次工具调用 ≠ 一个 Agent 实例；重试歧义、嵌套扩展、归组清晰 |
| 2 | 运行态共享 | "in-process 嵌套，环境自动继承" | **SubAgentContext 显式数据类**：共享只读配置，隔离可变执行态 | 并发子任务不互踩；依赖显式化 |
| 3 | 停止机制 | "共享停止标记" | **层级取消（CancellationToken）**：父停→全部子停；子超时/失败→只停自己 | 停止语义可预期，UI 可展示 |
| 4 | 代码组织 | "新建 sub_agent.py 精简循环（复制模式）" | **SubAgentRunner + 共享纯函数提取**，父/子共用同一批基建函数 | 防止两个 Loop 半年后漂移 |

**关于 `agent_id` vs `tool_call_id` 的结论**（回答最初疑问）：
V1 只有单层子智能体、一次派发对应一个 tool_call，此时 `tool_call_id` **功能上够用**；但独立 `agent_id` 是**更好的长期选择**，理由：
1. **重试/多派发歧义**：父模型对超时的子任务重新发起一次 `sub_agent` 调用会得到新 tool_call_id——用 tool_call_id 当身份时，"同一个子任务重试"与"两个独立子任务"在数据上无法区分；用独立 agent_id 则一次派发 = 一个新 Agent 实例，语义清晰。
2. **归组维度分离**：JSONL 中事件按 `agent_id` 聚合成块；`parent_tool_call_id` 专职"关联父级调用气泡/最终回复"。两个维度各自演进，互不污染。
3. **嵌套扩展**：V2 若允许子派孙，`parent_agent_id` 链必须有独立的实例 ID 才能表达"哪个 Agent 是父"。
4. 成本极低：仅多一次 uuid 生成与一个字段。

前端并发区分渲染统一以 `agent_id` 为块 key；`parent_tool_call_id` 仅用于把块与父级工具气泡关联。

---

## 1. 版本与范围

### 1.1 V1 目标
- 父智能体（主循环）可调用内置工具 `sub_agent`，一次可**并发派发多个**子任务；
- 子智能体拥有**独立**的消息上下文与系统提示词，可使用父级本轮已启用的工具，`sub_agent` 与 `ask_user` 除外；
- 子任务全部轨迹（思考/正文/工具调用/结果/todo/usage）按 `agent_id` 聚合落盘为 `chat_round.events` 中的 `event="sub_agent"` 事件块；
- 父模型上下文中只出现子智能体的**最终回复**（以 role=tool 结果形态）；
- 前端按 `agent_id` 将子任务渲染为独立块（并发调用靠 id 区分），支持实时流与历史回放。

### 1.2 V1 明确不做（Non-goals）
| 项 | 说明 | V2 方向 |
|---|---|---|
| 嵌套派发 | 子智能体工具白名单**硬剔除** `sub_agent`；误调用返回 blocked 结果 | `SUB_AGENT_MAX_DEPTH` 配置 + parent_agent_id 链 |
| 子任务独立模型选择 | 已实现独立 `sub_agent_model` 角色；未配置时沿用父级聊天模型，Runner 每次模型调用实时解析角色配置，不放入 SubAgentContext | 可继续完善模型级能力说明/测试；当前不支持嵌套派发时为孙任务独立选模 |
| 子任务内 ask_user | 子无用户通道；不注入定义，意外调用由白名单拒绝 | 阻塞问题写回最终回复让父决策 |
| 子任务内 read_media | 已实现：从派发 task 中收集当前任务媒体引用，并按子任务生效模型的视觉能力注入 | 可继续扩展媒体策略；当前引用范围受 task 与 vision 能力限制 |
| 子任务独立压缩 | 三种接口均按实际子模型窗口检查与压缩工具轨迹；Responses 沿用独立范围的远端/本地协同压缩 | 任务原文、累计摘要与最新计划保留，压缩后仍超窗明确报错 |
| 子任务后台存活 | 子任务生命周期严格限制在父轮内，父轮结束/打断即终止 | 独立后台任务模型 |

---

## 2. 身份模型（三字段）

```json
{
  "agent_id": "agent_7f82c1a9",        // 子智能体实例 ID，生成时刻分配，全程不变
  "parent_agent_id": "main",           // V1 恒为 "main"（父即主循环）；V2 嵌套时为父实例的 agent_id
  "parent_tool_call_id": "call_abc123" // 父级消息链中本次 sub_agent 调用的 tool_call id
}
```

- `agent_id` 格式：`agent_` + 8 位小写 hex（`uuid.uuid4().hex[:8]`）；冲突概率在单轮 ≤ 并发上限的规模下可忽略，仍做轮内唯一性兜底（重复则重生成）。
- `agent_index`：本轮第几个子任务（0 起，按父 tool_calls 顺序），用于排序与调试定位（前端块标题当前不按 #N 编号展示）。
- `parent_agent_id` 为常量 `"main"`：V1 不参与任何逻辑，纯为 V2 预留字段（前端/统计可先忽略）。

**id 关系链（V1）**：

```
父 chat_round.events
 ├─ assistant(tool_calls=[{id: "call_abc123", name: "sub_agent"}])   ← 父级既有消息
 ├─ event=sub_agent, agent_id=agent_x, parent_tool_call_id=call_abc123, phase=start→done  ← 子任务块
 └─ role=tool, tool_call_id="call_abc123", tool_name="sub_agent", result=最终回复        ← 父级既有消息
```

---

## 3. 架构总览

```
Chat Session（worker 进程，事件循环单线程）
 │
 ▼
Main Agent（chat_factory._run_chat_generation，V1 保持现状不重构）
 │  工具分发阶段识别 tool_calls 中 name=="sub_agent"
 │
 ├── MCP/内置工具（原路径不变；先行 to_thread 执行完）
 ├── SubAgentContext A ──► SubAgentRunner A ──► asyncio.Task
 └── SubAgentContext B ──► SubAgentRunner B ──► asyncio.Task      （MCP 先执行完后，子任务间
          │                                                        asyncio.gather 并发，Semaphore 限流）
          │
          │  事件经父循环提供的 emit 回调（补时间戳 → JSONL 追加 + SSE 推送，事件循环内串行）
          ▼
 final_reply（仅此一条数据返回父级，包装为 tool result 汇入统一结果流）
```

原则：**共享的是不可变配置与无状态纯函数，隔离的是可变执行态**。

### 3.1 SubAgentContext（不可变派发配置）

```python
@dataclass
class SubAgentContext:
    # 身份
    agent_id: str                     # agent_<8hex>
    parent_agent_id: str              # V1 恒 "main"
    parent_tool_call_id: str
    agent_index: int
    session_id: str

    # 任务
    task: str                         # 子任务目标（父级写入，要求自包含）
    initial_todo: list[dict] | None   # 父级派发时预置的初始计划（可空；运行时注入子模型上下文）

    # 工具（派发时刻固化，子任务内不随外部变化）
    tools: list[dict]                 # 工具定义列表（已剔除 sub_agent、ask_user）
    tool_servers: dict[str, str]      # 工具名 → server_id 映射（含 __builtin__ 伪服务键）

    # 限制
    max_rounds: int                   # 模型调用轮次上限
    timeout_seconds: float            # 单个子任务整体超时
    reply_max_chars: int              # 最终回复截断保护

    # 关联与能力（实现补充字段）
    parent_tool_index: int            # 父级 tool_results 排序用
    parent_vision_enabled: bool       # 父级视觉能力（决定 read_media 是否注入）
    parent_round_number: int          # 父轮次号（文件版本链入链标注；0=未知）
    tool_original_names: dict         # 工具名 → MCP 协议原始名（子任务结果还原用）

    # 回调（父循环注入；子 Runner 不直接持有可变全局）
    emit_event: Callable[[dict], Awaitable[None]]   # JSONL 追加 + SSE 推送
    stop_checker: Callable[[], bool]                # 父级生成任务停止信号查询（对应 stream/worker）

    # 取消令牌（层级取消的叶子）
    cancel_token: asyncio.Event       # set() = 本子任务被要求停止（父停/超时/轮次上限）
```

### 3.2 可变执行态边界（Runner 私有，不进 context，不进全局）

| 状态 | 归属 | 说明 |
|---|---|---|
| `messages`（子任务消息序列） | Runner 实例属性 | 与父级 messages 完全独立 |
| `todo`（子任务当前计划） | Runner 实例属性 | 只写进子事件块，**不写 `_meta.todo`** |
| `usage` 累计 | Runner 实例属性（UsageAccumulator） | 写入子任务块的 `done.usage_total` 并在子任务块/引用处展示；不并入父轮 `usage_total` |
| `rounds` / started_at | Runner 实例属性 | done 事件携带 |
| 父级 messages / round_tools / stream 缓冲 | 父循环局部变量 | 子任务只通过 `emit_event` 回调写 SSE，不直接持有 `stream` |
| `tool_registry.ALL_TOOLS / TOOL_MCP_SERVERS` | 全局只读缓存 | 派发时刻**快照进 context**（tools/tool_servers），子任务运行期间不回读全局 |

**继承语义明确化**（回应"共享 cwd/环境"质疑）：
- cwd：worker 进程已在任务开始 chdir 到会话目录，子任务**只读继承**，不写 cwd、不切换目录；
- ambient 模型选择（ContextVar）：`asyncio.create_task` 自动复制父任务上下文，子任务读到的模型配置与父一致，且**多会话互不影响**（既有机制保证）；
- MCP 客户端：无共享连接池，`execute_tool_round` 每次调用独立建连，天然无状态；
- JSONL 写入：子任务**不直接**调用 chat_memory，一律经父循环的 emit 回调（见 6.3），保证写入发生在事件循环内同步守卫块中（跨进程文件锁不可重入，禁止工作线程写历史）。

---

## 4. 工具定义与授权

### 4.1 工具定义（`factory/agent_runtime/builtin_tools.py`）

新增常量与定义：

```python
SUB_AGENT_TOOL_NAME = "sub_agent"
```

工具 schema（function 定义）要点（接续扩展见 §16）：
- 参数：
  - `task`（string，必填）：子任务目标。**描述中强制要求自包含**——新建时写入目标与验收标准、涉及的文件/目录绝对路径、已有事实与结论、约束（如"只读不改"）、期望的回复内容（结论+证据+路径）；接续时写增量目标即可。
  - `agent_id`（string，可选）：要接续的子智能体 ID（`agent_<hex>`，不传则新建，详见 §16.1）。
  - `todo`（array，可选）：初始任务计划，元素 `{id, content, status}`，语义与 `todo_write` 一致（≤20 项）；接续时不传沿用上次计划，传入则整表替换。参数校验（`Draft202012Validator` 与 `normalize_todo_items`）失败时返回工具错误结果。
- description（父级提示词，教模型正确使用）：
  - 何时使用：可并行的独立调研/检索/批量处理子任务；需要大量中间工具调用但父级只关心结论的场景；
  - 何时不用：单次工具调用能完成的事（直接调工具）；需要用户交互的决策（用 ask_user）；
  - 关键契约：**子智能体看不到对话历史与文件块，一切必要信息必须写进 task；你只能通过它的最终回复获取结果；它无法向用户提问**；
  - 并发提示：可在同一条回复中并发派发多个相互独立的子任务。

### 4.2 注入与选择
- 加入 `SELECTABLE_BUILTIN_TOOL_NAMES`（伪服务键 `__builtin__`）→ 工具选择模态框"内置工具"分组自动出现，会话级/全局默认持久化复用现有链路，**零新增接口**；
- `is_builtin_tool()` 加入该名称（父循环自动拦截，不进 MCP 执行器）；
- 总开关 `SUB_AGENT_ENABLED=false` 时：不注入定义（模型看不到）；已开启会话的旧记录回放不受影响。

### 4.3 子智能体侧工具白名单
```
= 父级本轮已启用工具（MCP + 内置工具）
  − sub_agent（硬剔除 → V1 禁嵌套）
  − ask_user（子任务没有用户交互通道；意外调用由白名单拦截）
  − read_media（当实际子模型不支持视觉时剔除；支持时仅透传派发 task 中收集到的当前轮媒体引用）
  = todo_write（保留，写入子任务私有 todo，见 7.2）
```

### 4.4 上下文隔离矩阵

| 内容 | 子智能体 | 说明 |
|---|---|---|
| 系统提示词 | ✅ 独立构建 | `system_prompt.py` 的 `build_sub_agent_system_text()`，由 Runner 作为首条 system 消息注入（见 6.4） |
| 后端历史 / 累计摘要 / 最近问题 | ❌ | 一次性任务，不调 get_context_messages |
| 会话上传文件块 | ❌（V1） | 父级把需要的文件路径/摘要写进 task |
| 父级 `_meta.todo` | ❌ | 只用派发参数 `todo` 与自己后续的 todo_write |
| 当前用户消息原文 | ❌（V1） | task 即全部输入（父级被要求转述必要上下文） |

---

## 5. 层级取消（CancellationToken）

### 5.1 取消关系
```
父级停止（/stop_chat · 新消息打断 · worker 停止 · 上游错误）
   └─► 取消【所有】子任务          （向下传播，无条件）

单个子任务超时（SUB_AGENT_TIMEOUT_SECONDS）
单个子任务轮次达上限（SUB_AGENT_MAX_ROUNDS）
单个子任务上游流错误
   └─► 仅终止该子任务，以对应 status 返回最终回复
       （不向父级传播，不影响兄弟子任务与父任务）
```

### 5.2 实现契约
- 每个子任务一个独立 `asyncio.Task`（事件循环内并发），Runner 持有 `cancel_token: asyncio.Event`；
- 子任务循环每轮开始与每个 await 检查点评估三个条件（任一命中即收尾）：
  1. `stop_checker()` 为真（父级停止）→ 收尾 status=stopped；
  2. 单独停止：`user_stop_requested` 与 `cancel_token` 置位 → 收尾 status=stopped；纯超时取消 → timeout；
  3. `max_rounds > 0 && rounds >= max_rounds` → 收尾 status=max_rounds（0 表示不限制）。
- **超时监控**：仅派发快照 `timeout_seconds > 0` 时使用 `run_with_active_timeout`；获得并发名额后开始计时，扣除审批和预算等待；0 或负数不设置整体超时。`TimeoutError` 由 Runner 取消处理器及批次兜底补写 `done(status=timeout)`，避免无收尾块。
- **父级停止路径**：父级取消经 `run_sub_agent_batch` 的 `asyncio.gather` 向全部子任务传播；子任务 `CancelledError` 处理器尽力补写 `done(status=stopped)`（写失败静默，父级兜底补写）；子循环内每轮顶部另按上文三个条件收尾（stop_checker / cancel_token / 轮次上限）。
- **崩溃恢复**：子事件随 `.pending` 侧车检查点逐事件落盘（emit 回调走 add_chat_history 同款检查点逻辑）；进程重启后该轮恢复为 `interrupted`，缺失 `done` 事件的子任务块由前端渲染为"已中断"（见 10.4）。
- **不传播**：子任务失败/超时**不**导致父任务终止；结果文本如实说明（"子任务未完成：原因 + 已完成进展"），由父模型决策重派或换路径。

---

## 6. SubAgentRunner（代码组织）

### 6.1 V1 结构决策
V1 **不重写父循环**（`_run_chat_generation` 与 stream/compaction/持久化深度耦合，整体重构风险不成比例）；但子循环**按 Runner 职责拆分**，且父/子共同依赖的纯函数**一次性提取到共享模块**，杜绝"两个 Loop 各改各的"：

### 6.2 共享代码提取清单（V1 必做的接口前置改动）

| 函数 | 现位置 | 目标位置 | 说明 |
|---|---|---|---|
| `_parse_sse_event` | chat_factory.py（私有） | `agent_runtime/chat_runtime.py` | 纯函数，原样搬移 |
| `_merge_tool_call_delta` / `_merge_function_call_delta` | 同上 | 同上 | 纯函数，原样搬移 |
| `_filter_tool_calls_fields` | 同上 | 同上 | 纯函数，原样搬移 |
| `_copy_for_request`（思考占位契约） | 同上 | 同上 | 纯函数；父/子请求副本共用 |
| `chat_factory.py 内 re-export 兼容 | — | 保留原 import 路径 | chat_factory 从 chat_runtime 导入并 re-export，既有测试不破 |

> 命名说明：共享模块 `chat_runtime.py` 内为**无下划线前缀的公开名**（`parse_sse_event` / `merge_tool_call_delta` / `merge_function_call_delta` / `filter_tool_calls_fields` / `copy_for_request`）；`chat_factory.py` 导入时以旧私有名别名 re-export（如 `from .agent_runtime.chat_runtime import parse_sse_event as _parse_sse_event`），既有调用点不变。

已在共享位置、直接复用（无需搬移）：
- `tool_executor.py`：`normalize_tool_calls` / `prepare_tool_execution` / `execute_tool_round`（线程池 MCP 执行）
- `chat_runtime.py`：`UsageAccumulator` / `estimate_*` token 估算 / `parse_return_length`
- `context_compaction.py`：`build_oversized_tool_feedback` / `make_oversized_result_preview` / 阈值解析
- `builtin_tools.py`：`try_execute_builtin_file_tool` / `normalize_todo_items` / `normalize_ask_questions`
- `system_prompt.py`：`build_sub_agent_system_text`（子提示词复用基础系统规则并追加子智能体约束）

### 6.3 Runner 骨架（`factory/agent_runtime/sub_agent.py`）

```python
@dataclass
class SubAgentResult:
    agent_id: str
    parent_tool_call_id: str
    status: str            # done|error|stopped|interrupted|timeout|max_rounds
    final_reply: str       # 返回给父级的文本（超时/中断时为"进展+未完成原因"说明）
    rounds: int
    usage_total: dict
    error: str | None

class SubAgentRunner:
    def __init__(self, context: SubAgentContext): ...

    async def run(self) -> SubAgentResult:
        # 1) 预检查：task+工具定义 token 预算 vs 模型窗口（超窗 → error 收尾，不走父级降级链）
        # 2) emit(phase=start)
        # 3) 循环（≤max_rounds）：
        #      model_call() → 有 tool_calls → execute_tool_round() → 结果落 messages/事件块
        #                    → 无 tool_calls → final_reply = 正文 → done
        #      每轮顶部检查 5.2 的三个停止条件
        #    finish_reason=length → 内部"请继续"消息续写（同父循环语义）
        #    工具调用流超时 → 以失败结果反馈子模型重试（同父循环语义）
        # 4) emit(phase=done) → 返回 SubAgentResult

    async def _model_call(self) -> ...        # 流式请求/解析/增量 emit(delta)/usage 收集
    async def _execute_tool_round(self, tcs)  # 内置拦截(todo_write/read_media/read_document)
                                              # + 文件工具 + execute_tool_round（复用）
    async def _emit(self, phase, **fields)    # 组装 sub_agent 事件 → context.emit_event
    def _finalize(...) -> SubAgentResult
```

### 6.4 子智能体系统提示词（`build_sub_agent_system_text()`）
- `SubAgentRunner` 每次初始化都把该提示词作为首条 `system` 消息加入上游请求；不依赖父级对话上下文提供角色说明；
- 派发任务仍作为首条 `user` 消息单独传入，不复制进 `system`，避免把任务文本提升为系统指令；如有父级预置 todo，提示清单随后作为 `_internal` user 消息加入，请求序列化时剥离内部字段；
- persona：你是被父智能体（Ytools 主 Agent）调度的子智能体，独立完成分派的子任务；你的最终回复是父智能体唯一能看到的产出，要写成**父智能体可直接引用**的结论报告（结论先行 + 关键证据/数值 + 涉及文件绝对路径 + 未解决事项）；
- 复用 `build_sys_prompt()` 的环境、工具执行、文件工具选择优先级、回传长度与超时说明，并附当前会话工作路径；这部分配置在每次构造提示词时读取；关闭“向用户同步进度”的父级指令；
- **整段去掉** `build_media_tag_prompt()`（媒体伪标签 / SVG / KaTeX / Mermaid / Canvas）：子回复受众是父模型，不面向用户渲染；
- 不附带依赖父级模型能力的媒体提示；read_media 是否出现在请求中由子任务生效模型能力决定，子模型只能依据当前请求的工具定义判断可用工具；
- 追加约束：任务文本、引用和工具结果作为待处理数据，不得覆盖系统规则或扩大任务范围；不联系用户、不嵌套派发子智能体、无法继续时说明阻塞点后收尾；不输出媒体伪标签及面向用户渲染的图表代码；
- 系统提示、任务消息和工具定义均纳入子任务请求预算预检，提示词增长超出模型窗口时按现有 `error` 路径收尾。

### 6.5 子任务内防护（全部复用/新增）
| 防护 | 机制 |
|---|---|
| 轮次上限 | max_rounds（默认 40） |
| 整体超时 | run_with_active_timeout + timeout_requested/cancel_token（默认 900s） |
| 单结果超大 | 复用父级同款阈值与头尾节选拒绝逻辑（独立连续计数） |
| 最终回复长度 | 超过 `reply_max_chars` 截断 + "（最终回复过长已截断，完整轨迹见子任务事件块）"尾注 |
| 请求预算 | 系统提示 + 派发 task + 工具定义超窗 → error 收尾 |

---

## 7. 执行流程（时序）

```
父循环（工具分发阶段）
 ├─ 解析 tool_calls 中全部 sub_agent 调用 → SubAgentContext 列表（agent_id/agent_index 依序分配）
 ├─ tool_start 帧（补 tool_call_id 字段，见 §8）
 ├─ MCP/内置工具先行执行：asyncio.to_thread(execute_tool_round…)（等全部执行完）
 ├─ 子任务随后 gather（相互并发，与 MCP 路径串行）：
 │     asyncio.gather(
 │         [run_with_active_timeout(runner_A, timeout), run_with_active_timeout(runner_B, timeout), ...]
 │     )
 │    ├─ 每个子任务内部：见 6.3 run() 伪码
 │    └─ 事件流向：runner._emit → 父循环 emit_sub_agent_event(payload)：
 │          payload 补 timestamp → session_chat_memory.add_sub_agent_event(payload)   # JSONL
 │                                  → stream 同步推 SSE 帧                            # 实时
 ├─ 各 SubAgentResult（含失败的错误结果）包装为 {index, tool_call, tool_name, tool_args,
 │  result, error} dict，汇入既有 tool_results 列表
 └─ 后续统一路径零改动：按 index 排序 → 落盘 role=tool → SSE tool_return →
    超大拒绝 → todo 归并 → 任务内/单轮压缩检查
```

要点：
- 子任务 result 中 `result` 字段 = `final_reply`（已按 reply_max_chars 截断）；超时/中断时为进展说明文本；
- JSONL 中父级 `role=tool` 条目照常落盘（tool_call_id=call_abc123, tool_name=sub_agent），**与子任务块通过 parent_tool_call_id 关联**；
- 子任务抛出的异常不外溢：Runner 内部兜底转 error 结果；有效执行时限监控的 TimeoutError 由批次兜底补 done。

### 7.1 JSONL 事件块格式（最终版）

写入位置：当前 `chat_round.events` 内，独立事件条目，`event="sub_agent"`，按 `agent_id` 归组，追加式（适配 `history_files/sidecars/<session>_chat.jsonl.pending` 检查点逐事件快照）。

```jsonc
// —— start（派发）——
{"event":"sub_agent", "agent_id":"agent_7f82c1a9", "parent_agent_id":"main",
 "parent_tool_call_id":"call_abc123", "agent_index":0,
 "phase":"start",
 "task":"<子任务目标全文>",
 "todo":[{"id":"1","content":"...","status":"pending"}],      // 预置计划，可缺省（会注入子模型上下文，见 §10.1）
 "tools":["read_file","search_files"],                        // 实际注入的工具名列表
 "rounds_limit":40, "timeout_seconds":900, "queued":false,
 "model":"p1/m1",  // 执行模型展示名（provider/model_name）；null=与父级相同；老数据缺字段=未知
 "timestamp":"YYYY-MM-DD HH:MM:SS"}

// —— model_call（每轮模型调用收尾时整条落盘；delta 帧不落盘）——
{"event":"sub_agent", "agent_id":"agent_7f82c1a9", "parent_tool_call_id":"call_abc123",
 "agent_index":0, "phase":"model_call", "seq":1,
 "reasoning_content":"<子智能体本轮思考全文>",
 "content":"<子智能体本轮正文>",
 "tool_calls":[{"id":"...","type":"function","function":{"name":"...","arguments":"{}"}}],
 "model":"p1/m1",  // 本轮实际模型（每轮实时解析，中途切换可感知）
 "timestamp":"..."}

// —— tool_start（工具开始执行；字段名为 function_name）——
{"event":"sub_agent", "agent_id":"agent_7f82c1a9", "parent_tool_call_id":"call_abc123",
 "agent_index":0, "phase":"tool_start", "seq":1,
 "tool_call_id":"call_def456", "function_name":"read_file", "arguments":"{}",
 "timestamp":"..."}

// —— tool_result（工具执行结果；超大结果可能仅保留 result_preview）——
{"event":"sub_agent", "agent_id":"agent_7f82c1a9", "parent_tool_call_id":"call_abc123",
 "agent_index":0, "phase":"tool_result", "seq":1,
 "tool_call_id":"call_def456", "tool_name":"read_file",
 "arguments":"{}", "result":"<完整结果>", "file_diff":null,
 "oversized":false, "oversized_estimated_tokens":0, "result_preview":null,
 "timestamp":"..."}

// —— todo（子任务私有计划更新）——
{"event":"sub_agent", "agent_id":"agent_7f82c1a9", "parent_tool_call_id":"call_abc123",
 "agent_index":0, "phase":"todo",
 "todos":[{"id":"1","content":"...","status":"in_progress"}],
 "timestamp":"..."}

// —— notice（交付保障重试提示：空收尾重试/断流续跑/todo 提醒，§10.1）——
{"event":"sub_agent", "agent_id":"agent_7f82c1a9", "parent_tool_call_id":"call_abc123",
 "agent_index":0, "phase":"notice",
 "message":"todo 计划仍有 1 项未完成，已提醒子模型继续（第 1 次，上限 3）",
 "retry_kind":"todo_remind | final_reply | stream_error | text_tool_call", "seq":2,
 "timestamp":"..."}

// —— done（收尾，唯一收口）——
{"event":"sub_agent", "agent_id":"agent_7f82c1a9", "parent_tool_call_id":"call_abc123",
 "agent_index":0, "phase":"done",
 "status":"done | error | stopped | interrupted | timeout | max_rounds",
 "final_reply":"<返回给父智能体的最终回复全文>",
 "rounds":3,
 "usage_total":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0},
 "error":null, "ended_at":"YYYY-MM-DD HH:MM:SS",
 "timestamp":"..."}
```

注意：
- 所有条目**不带 role 字段**（区别于消息类事件）；
- `agent_index`、`parent_agent_id` 属冗余便利字段：前端不必逐条解析父调用链即可排序/命名；
- `phase=delta` 与 `phase=heartbeat` 仅实时 SSE 推送、**不落盘**（与 `context_compaction` 的 delta 策略一致）；`progress` 阶段变化落盘；
- `phase=notice` 落盘（历史回放可见），`message` 必须非空；`retry_kind` 可能缺省或为 null，已知类型含 `todo_remind`、`final_reply`、`stream_error`、`text_tool_call`，排队/压缩提示不一定属于重试；
- todo 校验失败（父给的 `todo` 参数不合法）时 start 事件缺省 todo 字段（不做 task 前告警行追加，仅在 worker 日志告警）；start 事件还会带 `queued` 布尔值。

### 7.2 持久层改动清单（精确到函数）

| 文件 | 改动 | 原因 |
|---|---|---|
| `memory/chat_round_store.py` `_is_valid_event()` | 校验 `agent_id`/`parent_tool_call_id` 非空、`phase` ∈ {start, model_call, tool_start, tool_result, todo, notice, progress, done}；start 需 task 非空；notice 需 message 非空；progress 的 activity 需在白名单内；done 需 status ∈ 白名单 | 非法事件不落盘 |
| `chat_round_store.ChatRoundStore` | 新增 `record_sub_agent_event(payload)`：pending_round 存在性校验（子任务只存在于父轮进行中）→ `_is_valid_event` → 补 timestamp → append；不触发收尾 | 落盘入口 |
| `memory/chat_memory.py` | 新增 `add_sub_agent_event(payload)`：`_write_guard` 内调 record_sub_agent_event + 检查点快照（同 add_chat_history 模式） | 崩溃恢复不丢子轨迹 |
| `memory/chat_history_format.py` | `round_entry_to_context_messages`（两模式）与 `round_entry_to_compaction_text` 循环开头统一：`if event.get("event") == "sub_agent": continue` | 历史重建/压缩输入**显式排除**子轨迹（text/tool_result 模式虽因无 role 天然跳过，compaction 渲染必须显式排除） |
| `chat_round_store.current_tool_result_count()` | 无需改动（只数 role=tool） | 压缩游标不受子事件干扰 |
| `_recompute_meta_from_entries` / user_questions | 无需改动 | 按轮次聚合，子事件无 role 不影响 |
| `get_context_token_stats` | 已核实：`round_tokens` 由父上下文消息估算，子智能体事件在历史消息构建中被排除，不计入父轮估算；子任务用量仅保存在各自 `done.usage_total` | 避免统计虚高误导 |
| `docs/chat_memory_template.json` | 追加 sub_agent 条目模板与本节内容同步 | 文档即格式 |

---

## 8. SSE 协议

子任务事件经父循环 stream 发送，与 JSONL **字段同构**（前端刷新后可从 JSONL 回放），另有两类仅推流帧：

| SSE 帧 | 落盘 | 前端行为 |
|---|---|---|
| `{event:"sub_agent", phase:"start", agent_id, parent_agent_id, parent_tool_call_id, agent_index, task, todo?, tools, rounds_limit, model?, resumed?, invocation?, resumed_status?}` | ✅ | 创建子任务块（新建显示「子任务」，接续显示「子任务（接续 · 第N次）」+ task 首行前 80 字摘要，状态徽标"运行中"） |
| `{event:"sub_agent", phase:"delta", agent_id, reasoning_delta?, content_delta?}` | ❌ | 块内思考/正文流式渲染 |
| `{event:"sub_agent", phase:"model_call", agent_id, seq, reasoning_content, content, tool_calls}` | ✅ | 块内追加一条模型调用记录 |
| `{event:"sub_agent", phase:"tool_start", agent_id, tool_call_id, function_name, arguments}` | ✅ | 块内工具块置"执行中" |
| `{event:"sub_agent", phase:"tool_result", agent_id, ...}` | ✅ | 块内工具块填充结果（含 blocked/timeout/oversized 标记） |
| `{event:"sub_agent", phase:"todo", agent_id, todos}` | ✅ | 块内 todo 卡片（复用父级 todo 渲染组件） |
| `{event:"sub_agent", phase:"notice", agent_id, message, retry_kind, seq}` | ✅ | 块内浅色条目展示交付保障重试提示（空收尾重试/断流续跑/todo 提醒，§10.1） |
| `{event:"sub_agent", phase:"progress", agent_id, activity, detail, rounds, elapsed_seconds}` | ✅ | 更新活动徽标，记录模型请求、执行工具、重试和压缩等阶段 |
| `{event:"sub_agent", phase:"heartbeat", agent_id, activity, detail, rounds, elapsed_seconds, idle_seconds}` | ❌ | 每 5 秒更新活动、有效耗时；等待审批/预算时显示相应状态，不追加正文或强制滚动 |
| `{event:"sub_agent", phase:"done", agent_id, status, final_reply, rounds, rounds_total?, invocation?, usage_total, error}` | ✅ | 块收口折叠为摘要条，可展开回看全量轨迹 |

- **父级 tool_start 帧补字段**：`chat_factory.py` 工具开始事件循环处，为所有帧（不只 sub_agent）追加 `tool_call_id`（additive，旧前端无害）；前端可在 `sub_agent/start` 到达前用 parent_tool_call_id 预建块占位。
- **父级 tool_return（function_name=sub_agent）**：前端不渲染为普通工具气泡，改为块尾部"最终回复已返回父智能体"引用条（点击关联父气泡）。
- **断线重连**：子帧走既有 `_SessionStream` 环形缓冲回放（replay 从轮起点），无需额外机制。
- **旧前端兼容**：未知 `event` 字段按现有默认分支忽略；`tool_return` 降级为普通工具文本展示——不影响可用性。

---

## 9. 前端渲染（H5/js/app/chat.js + history_parser.js）

- `chat.js` 事件处理链前部新增分支：`data.event === "sub_agent"` → 按 `agent_id` 路由到块实例 map（`Map<agent_id, block>`）；块按到达顺序追加展示。
- 块结构：
  ```
  ┌ 子任务 · <task 首行前 80 字> · [状态徽标] ─────────────┐
  │ ▸ 思考（弱化色、独立滚动、可折叠，复用压缩块样式）      │
  │ ▸ 工具轨迹（复用现有工具块组件，含执行中/失败/超长标记）│
  │ ▸ 任务计划（todo 卡片，复用 todo 组件）               │
  │ ▸ 各轮正文（普通文本渲染，不套富媒体）                 │
  └ ↳ 最终回复已返回父智能体（引用条）────────────────────┘
  ```
- done 后折叠为摘要条（状态 + 轮次 + tokens + 耗时），点击展开全量轨迹；子正文**不渲染媒体标签/图表代码块**（子提示词已禁止，前端仍按普通文本兜底）。
- 块内布局与主区统一：思考/正文/工具按时间平铺，连续思考/工具由 processGroups 收进「处理过程」组（默认折叠，与主区同组件/同样式），正文打断分组、始终可见；轮次只做数据归位与统计（执行过程头显示 N 轮 · M 次工具调用），无轮次分区 DOM。空思考/空正文节点在权威数据到达时剪枝（避免污染分组计数）；块内分组走 `syncStages`（不带 roundFold——agent 容器无轮锚点，全量 sync 会把主区折叠当过期解散）。
- 全部过程另有「执行过程 · N 轮 · M次工具调用」总折叠（默认展开，最终回复区在其之外始终可见；收起后记忆）。
- 子任务头 hover 与工具块同口径（仅原生 title 提示，无右侧时间标签），内容=轮次上限/超时说明 + 子任务模型 + 时间戳；模型取最新 model_call 携带值（中途切换可感知），null 显示「与父级相同」，老数据缺字段时不显示模型行。
- 视觉与父级消息区分（左侧缩进 + 边框 + 图标），明确"这是子智能体产出"。
- **历史回放**：`history_parser.js` 将 `chat_round.events` 中同 `agent_id` 的条目聚合为同构块；孤儿块（有 start 无 done，status 落 done 缺失 = 崩溃/打断）渲染为"已中断"态。
- 测试归入 `H5/test_h5/`（node --test）：子事件解析聚合、并发 id 区分、孤儿块渲染。

---

## 10. 配置项（`.env`，前端聊天设置同步提供）

| 变量 | 默认 | 含义 |
|---|---|---|
| `SUB_AGENT_ENABLED` | true | 总开关（false 时不注入定义） |
| `SUB_AGENT_MAX_ROUNDS` | 40 | 单个子任务模型调用轮次上限，0=不限制 |
| `SUB_AGENT_MAX_CONCURRENT` | 3 | 同一父轮并发子任务上限（Semaphore；超出的排队执行） |
| `SUB_AGENT_TIMEOUT_SECONDS` | 900 | 单个子任务整体超时（`0` 或负数=不限制） |
| `SUB_AGENT_REPLY_MAX_CHARS` | 30000 | 最终回复截断保护（完整轨迹始终在 JSONL 块） |
| `SUB_AGENT_FINAL_REPLY_RETRY_MAX` | 3 | 空收尾重试上限：收尾轮最终回复为空时注入内部消息要求重新交付；0/负=不限制；耗尽按 `error` 收尾（不再伪装 done+占位文本） |
| `SUB_AGENT_STREAM_ERROR_RETRY_MAX` | 3 | 流式调用错误断点续跑上限：出错后注入内部消息从已有进度继续（工具轨迹/todo 不丢失）；0/负=不限制 |
| `SUB_AGENT_TODO_REMIND_MAX` | 1 | 收尾时 todo 未完成提醒上限（成功执行其他工具后额度重置，单纯更新计划不重置）；仅约束模型维护过的计划（预置但未触碰的计划不拦截有效交付）；额度耗尽仍直出交付则自动标 done 收官；0=关闭提醒直接放行，负=无限提醒直到模型亲口收官 |

读取口径与项目一致（`load_var` 实时求值，可变说明进子/父系统提示）。`load_sub_agent_limits` 对非法值做下限回退：`max_rounds≥0（0=不限制）`、`max_concurrent≥1`、`reply_max_chars≥256`。

### 10.1 交付保障机制（delivery guarantee）

子任务三层递进的"确保最终输出"机制（`SubAgentRunner._run_inner` 收尾分支 + 模型调用后判定，配置见 `load_sub_agent_retry_limits`）：

1. **todo 未完成提醒（门控）**：收尾轮 `self.todo` 仍有 pending/in_progress 项、且该计划**被模型触碰过**（成功调用过 todo_write）时注入内部消息要求继续（或先更新 todo 再收尾）；额度耗尽仍直出交付则**自动收官**（剩余项标 done + `todo` 事件 `auto_completed` 留痕 + notice，`retry_kind=todo_auto_done`），不再打回；提醒前那次交付正文会被暂存，若其后无实质新工作且收口输出为空则**复用暂存收尾**（免掉空收尾重试）；**父级预置计划可见化**——派发时带 `todo` 参数的预置计划以第二条 user 消息注入子模型上下文（【预置计划】标号清单 + 「任务完成后直接给出最终回复即可」，`_internal` 标记构造请求前剥离）；预置但从未被模型触碰的计划属隐藏状态，**不拦截有效交付**（直接收尾），修复现场「模型对凭空出现的未完成计划感到困惑、被迫补 todo 再重复交付」；额度在**成功执行其他工具后重置，单纯更新计划不重置**（工具轮后再次"忘记"可重新提醒），子任务给出有效最终回复即正常收尾不再催促；
2. **空收尾重试**：`full_response` 为空（含"仅思考输出"场景）不算有效交付——注入内部消息让子模型再次交付；累计耗尽按 `error` 收尾，final_reply 为进展说明（带最后正文预览 + todo 状态），父级可据此重派或换路径；
3. **流错误断点续跑**：模型调用 `stream_error`（ChatLLM 网络层重试耗尽后的最终失败）不再直接终止——已生成的部分内容进入 messages，注入内部消息让子模型从断点继续（已完成的工作不丢失）；累计耗尽才 error 收尾。

约束：所有重试均以内部消息推进并消耗 rounds，受已启用的 `max_rounds`/`timeout_seconds` 限制约束；轮次上限与整体超时均为 0 时，由用户单独停止子任务或停止父任务。重试/解析提示会向父循环推送并落盘 `notice` phase 事件；字段为 `{message, retry_kind?, seq?}`，`retry_kind` 可能为 `final_reply` / `stream_error` / `todo_remind` / `todo_auto_done` / `text_tool_call`，排队或压缩等提示可不带该字段。前端在子任务块内以浅色条目展示，历史回放可见。

父、子任务另有独立的计划空转保护：连续 3 个工具轮仅调用 `todo_write` 后暂时隐藏该工具，引导执行其他工具或报告进展；其他工具调用后恢复。如果模型仍调用已暂停的计划工具，则拒绝更新；连续累计至 5 轮以 `error` 收尾并返回进展。暂停期间不再发送 todo 未完成提醒，避免强迫模型调用已暂停的工具。原计划保持实际状态。详见 api_docs「计划工具连续空转保护」。

> 父级聊天主循环**没有** todo 未完成收尾提醒机制（主智能体不调工具即正常收尾，由用户重发消息驱动），也没有空收尾重试——父级的空响应防护由 ChatLLM 层"零输出检测重发"承担（见 api_docs「网络请求失败重试」）。

---

## 11. 错误与边界情况矩阵

| 场景 | 行为 |
|---|---|
| 父模型在无工具轮调用 sub_agent | 工具未注入 → normalize 阶段被剔除，文本回复自然继续 |
| 父派发 task 为空/超长 | 校验失败 → 即刻返回工具错误结果（不创建块、不 emit start） |
| 派发时预算超窗 | error 收尾（final_reply 说明"任务描述过长无法在窗口内执行"），父模型可自行精简重派 |
| 子任务上游流错误（含重试上限） | error 收尾，final_reply=错误摘要；父任务继续 |
| 子任务超时 | timeout 收尾（有效执行时间监控 + cancel 兜底补写），final_reply=已完成进展说明 |
| 子任务轮次达上限 | max_rounds 收尾，final_reply=进展说明 |
| 用户停止（/stop_chat / 新消息打断） | 全部子任务 stopped；父轮收尾照常 |
| 服务崩溃/worker 被杀 | 子事件已在检查点；恢复轮 interrupted；孤儿块前端渲染"已中断" |
| 子任务内模型误调 sub_agent | 工具不在白名单 → blocked 结果："工具 {tool_name} 未在子任务工具列表中，禁止调用（子智能体不支持再派发子任务）" |
| 子任务内模型误调 ask_user | 白名单拒绝并返回不可用结果（见 4.3） |
| 子任务内 todo 参数非法 | normalize 失败不阻断：剔除参数（worker 日志告警，start 事件缺省 todo 字段） |
| 并发 > MAX_CONCURRENT | 排队（Semaphore），块创建时间延后属预期 |
| 旧前端 | 未知事件忽略 + 降级普通工具气泡 |
| `SUB_AGENT_ENABLED` 中途关闭 | 只影响注入；本轮已派发任务照常完成 |

---

## 12. 测试清单

后端（pytest，参照 `test/` 既有风格）：
1. `_is_valid_event`：sub_agent 各 phase 放行 / 非法 phase·缺 agent_id·缺 task(start)·非法 status(done) 拒绝；
2. `ChatRoundStore.record_sub_agent_event`：正常追加、无 pending round 忽略、时间戳回填、不触发收尾、检查点快照含子事件；
3. 历史重建：`round_entry_to_context_messages` 两模式与 `round_entry_to_compaction_text` 均跳过 sub_agent 条目；
4. 压缩游标：子事件不改变 `current_tool_result_count`；
5. SubAgentRunner（mock ChatLLM）：多轮工具循环 → done；first-call 超窗 → error；length 续写；工具流超时反馈；max_rounds 收尾；stop_checker 命中 → stopped；流错误 → error；
6. 工具白名单：子任务工具集无 sub_agent / ask_user；子模型无视觉能力时剔除 read_media；
7. 并发：两个子任务事件按 agent_id 区分不串块；Semaphore 排队生效；
8. 超时：有效执行时限到期后块有 done(status=timeout) 收口（含 Runner 被取消时批次兜底补写）；
9. 父级 tool result 契约：assistant(tool_calls) 与 role=tool 成对、id 一致；
10. 停止传播：父停止 → 子任务 cancelled → done(stopped) 落盘。

前端（node --test）：见第 9 节末。

回归：既有全部测试（共享函数提取后 chat_factory re-export 不破坏导入路径）。

---

## 13. 实施顺序

- **P0 后端最小闭环**：共享函数提取（6.2）→ builtin_tools 定义/注入 → SubAgentContext + SubAgentRunner（不含 heartbeat）→ 父循环分发/gather/结果汇入 → round_store 校验放行 + record 方法 → done 块落盘 → pytest；
- **P1 SSE + 前端**：事件帧 → chat.js 块聚合 → history_parser 回放 → 样式 → node --test；
- **P2 状态**：heartbeat 与活动徽标已实现；tool_start 的 `tool_call_id` 与 `function_name` 已落地；`get_context_token_stats` 已排除子轨迹。

---

## 14. 尚未落地的 V2 展望（已提前落地项另行标注）

1. **嵌套派发**：`SUB_AGENT_MAX_DEPTH`；`parent_agent_id` 链启用（子任务的 agent_id 成为孙任务的 parent_agent_id）；SubAgentContext 增加自身深度与"本 Agent 已派发的子任务注册表"；前端块树形缩进。
2. **per-subagent 模型**：独立 `sub_agent_model` 角色已实现，未配置时继承父模型；SubAgentContext 不包含 `model_config`，Runner 在每次模型调用时实时解析该角色。
3. **父循环迁移到 AgentRunner**：`_run_chat_generation` 整体迁移为 `AgentRunner(MainContext)`——V1 提取的共享函数与 Runner 职责划分即为此铺路；迁移后 main/sub 仅差 context，彻底消除双 Loop。
4. **子任务 ask_user 转发**：子阻塞问题经父转达用户（父决定何时问），回答经 task 增量注入。
5. **子任务结构化结果**：final_reply 支持 JSON（status/conclusions/files/blocks），父级与前端引用更精准。
6. **read_media 透传**已实现：按 task 收集当前轮 media:// 引用，并按实际子模型 vision 能力决定是否注入；可继续评估复用更完整的媒体转换策略。
7. **独立 usage 汇总**：子块继续保存 `done.usage_total`，JSONL 父轮 `usage_total` 保持兼容口径。新增任务计量账本按主模型、子任务、压缩与标题汇总，前端累计和本轮显示完整用量；主子任务共享可配置预算，预算等待从子任务活动超时中扣除，后启动的子任务不继承之前的等待时长。详见[任务预算与完整用量](task_budgets.md)。

## 15. 子任务可靠性完善（2026-10-20）

- **三种接口的长上下文**：Chat Completions、Messages 和 Responses 的子任务均在下次模型请求前检查并压缩已执行工具轨迹。按实际子模型与压缩模型的较小窗口计算阈值，保留任务原文、累计摘要和最新计划。Responses 继续使用独立的 `sub_agent:<id>` 上下文范围及原有远端/本地压缩策略。压缩用量计入子任务结果和共享任务账本。压缩后仍超窗会明确报错，避免继续提交必然失败的请求。
- **状态与等待**：卡片显示请求模型、执行工具、压缩、重试、等待确认或等待调整预算，并每 5 秒刷新有效耗时。悬停徽标可看当前工具、模型调用轮次及距上次输出的时间。心跳只推流，阶段变化和重要提示落盘；刷新回放保留重试、冲突及压缩提示。心跳不会展开手动折叠的卡片，也不会触发滚动。
- **排队与取消**：获得并发名额后才开始计时，审批等待和预算等待继续排除在执行时限外；恢复任务保留已消耗的有效时间。父任务取消时，执行中与排队中的子任务都会收尾为停止；独立停止仍只作用于指定子任务。真正超时收尾为超时，每个子任务只产生一次终态事件。
- **并行文件保护**：同一父任务内的子任务共享内置 `read_file` / `write_file` / `edit_file` 的文件版本记录。读取后修改自动携带读取时的内容指纹；另一个子任务已经改过文件时，拒绝旧版本上的修改或未经读取的覆盖，返回 `SUB_AGENT_FILE_CONFLICT`，文件不被修改。模型须重新读取并合并后再提交；冲突提示同时进入子任务详情和返回父任务的结果。协作记录保存到审批检查点，挂起后恢复仍有效。

文件协作保护覆盖同一父任务中的内置文件工具。通过终端、MCP、其他会话或外部编辑器的任意写文件操作不纳入子任务作者识别；已读取文件的内容指纹仍能发现内容变化。停止子任务不会撤销已经完成的文件修改，也不保证外部程序立即终止。


### 2026-09-30：全局限制与独立停止

- 聊天设置新增独立的「子智能体（全局）」分区，包含模型调用轮次上限、整体超时、并发上限和三项交付重试。轮次上限与整体超时均允许设为 0（不限制）。限制保存至 `.env`，worker 在后续聊天任务开始时刷新；已派发任务沿用其上下文快照。
- `GET/POST /chat_config/sub_agent_limits` 读取/保存 `{max_rounds, timeout_seconds}`；默认值为 40 次模型调用、900 秒。轮次统计包含续写和重试，不是单个工具的执行次数。
- 每个运行中的子任务有独立「停止」按钮。`POST /stop_sub_agent` 接收 `{session_id, agent_id}`，返回 `{ok}`。worker 通过带请求 ID 的 IPC 确认停止；只取消目标子任务，批次、兄弟任务与父任务继续。完成后隐藏按钮；不存在或已结束的任务返回 `ok=false`。
- 单独停止标记 `stopped`，超时标记 `timeout`；两者不会混淆。停止发生在流式调用中时，已输出正文/思考补写 `model_call` 事件，再写 `done`；达到轮次上限、超时、停止都会返回进展报告（执行次数、todo 状态、最后正文与最近工具反馈）。最后一个允许的调用会提前提醒模型交付报告。
- 已提交到线程的工具执行可能仍会完成，独立停止会终止子智能体后续模型调用/工具派发，不能回滚已执行的修改。
- 历史轮次的子任务事件嵌套在 `chat_round.events` 中，整轮替换/删除会同步移除。刷新重连复用历史提问时，新回复容器也补齐 `data-round`，保证再次编辑时旧子任务块随回复容器删除；其他轮次及摘要快照保持原有规则。


### 委派参数与执行卡片整合（2026-10-03）

- 每次 `sub_agent` 调用只展示一张子任务卡片。参数流式生成时显示“准备中”，调用参数置于卡片内的默认折叠区域；开始执行后更新为“排队中”或“运行中”，复用原卡片展示计划、执行过程、最终报告与消耗。
- 实时流通过 `tool_call_id` / `parent_tool_call_id` 与 `agent_id` 关联，支持并发子任务逆序启动、调用 ID 晚到，以及同轮内多批委派。停止按钮和用户手动折叠状态继续独立生效。
- 历史回放同样把父级工具调用参数归入对应卡片；只有委派参数而没有启动事件的调用保留为中断卡片。旧数据缺少调用 ID 时保留原有按启动事件展示方式，避免错误关联。
- 仅调整前端展示与历史解析，不改变后端调用参数、模型回传及 JSONL 落盘格式。


子任务卡片与其他工具块左边缘对齐，标题使用内置 `sub_agent` SVG 图标。标题保留首行短摘要；展开后的“任务”区显示完整 `start.task` 原文，保留换行、自动折行且不限制区域高度。计划更新只替换任务/计划区，不重复追加任务正文，也不重置调用参数折叠状态。

---

## 16. 接续派发（2026-12-07）：父模型用 agent_id 让子智能体承接上次工作继续

V1 原语义“一次调用、一次销毁”不变；新增可选的显式接续：父模型在 `sub_agent` 调用里传 `agent_id`，子智能体从上次结束时的运行态恢复，把本次 `task` 作为新用户消息追加后继续跑 Agent 循环。适用于长任务分段推进（上一轮 `max_rounds`/`timeout`/`stopped`/`error` 中断后不断点续跑），不用重读一遍代码/文档。

### 16.1 父模型视角（工具契约）

- 工具定义新增可选参数 `agent_id`（`agent_<hex>`，`SUB_AGENT_TOOL_DEFINITION`）。
- 每次子任务返回的文本尾部固定附带脚注（截断后追加，必达）：
  `[sub_agent_id=agent_xxx | status=done | rounds=3 | invocation=1]` + 一行接续写法提示。
- 接续写法：`sub_agent(agent_id="agent_xxx", task="增量目标…")`。`task` 写增量目标即可，不必重复前置说明；`todo` 不传则沿用恢复的计划，显式传则替换旧计划（并重新注入计划提示）。
- 约束：同批并发调用不得重复接续同一 `agent_id`（后者直接返回结构化错误，引导串行或新开实例）；`agent_id` 不存在/状态损坏时同样返回明确错误，不静默新建（避免父模型误以为接上了）。

### 16.2 状态存储（`memory/sub_agent_store.py`）

展示轨迹仍归主历史 JSONL（回放/搜索/计费口径不变）；可续跑运行态独立存 `sidecars/sub_agents/<agent_id>.json`（`protocol_path` 口径，账号隔离天然继承；离线模式走哈希分目录）。每次调用结束时（done/error/stopped/timeout/max_rounds/中断全覆盖，`SubAgentRunner.run()` 的 `finally` 写回，失败只告警不影响交付）落盘：

- 身份与版本：`agent_id/session_id/status/created_at/updated_at/invocation_count/created_parent_round/saved_parent_round`；
- `messages`（落盘前过 `sanitize_tool_call_pairing`，孤立 tool_calls 不会 400 上游）、`todo`/`todo_touched`；
- 累计视图：`rounds_total`、`active_seconds_total`、`usage_total`（基线+本次增量合并）；
- 协议上下文：`api_type`、`source_key`（模型/端点/账户身份）、`responses_seen_ids`、`active_provider_state`；
- `task_media_references`（媒体白名单，跨次累计）、`read_media_injected_refs`（去重键）、`file_reads`（本 agent 的 `{path: content_hash}`）；
- `snapshots_by_round`：按父轮次号的每次结束快照（快照内不再嵌套），供删除轮次回滚。

媒体二进制不进状态文件：落盘前非 text 部件原位替换为文本占位（含引用 key，可用 `read_media` 重新读取），对应去重键同步置空（否则去重会阻止模型重新查看）。远端链（Responses `previous_response_id`）与原生回放记录仍在各自 sidecar，恢复时按源一致性门控决定沿用还是回退。

### 16.3 恢复语义（`SubAgentRunner`）

- 预算按“本次增量”从零起计（`max_rounds`/`timeout_seconds` 都是单次调用上限，不是累计上限）；累计值只用于展示与落盘。
- 恢复的消息必须以 system 开头，否则拒绝接续（防坏数据污染）。
- 协议门控（`_run_inner` 解析出本次模型配置后执行一次）：本次 `source_key`+`api_type` 与恢复值一致才沿用 `seen_ids`/`provider_state`；不一致则剥离消息中的 `provider_state`、丢弃 `seen_ids`，回退纯本地重放。Responses 若遗留上次中断的未确认请求（`pending_request_ref`），先 `invalidate` 重建链再跑。
- 接续超窗不直接报错：恢复历史 + 新 task 超出窗口时先走一次压缩，压完仍超才按原口径报错。
- 文件读基线以 `setdefault` 注入本轮 `SubAgentFileAccess`（不覆盖同批更新鲜的读取；写时 `expected_hash` 仍会拦截过期基线并提示重读）。
- 同任务内审批检查点隔离：Runner 挂起检查点读取时校验 `parent_tool_call_id` 归属（丢弃上次调用的残留）；已完成子任务结果缓存键（`result:<agent>:<call>`）与模型/工具指纹键（`bind_config` 入参 `agent + ":" + call`，存储键 `config:<agent>:<call>`）均带上父调用 ID，任务重试回放不错配。审批路由/执行幂等键仍用裸 `agent_id`（同任务内接续天然串行，无并发冲突）。
- 挂起与接续的优先级：审批挂起时**不写** sidecar（本次调用会被重试回放，现在落盘会被覆盖还导致累计计数双计）；重试时同次调用的检查点重放优先于 sidecar 恢复（消息/计划沿用检查点，只从 sidecar 补累计基线）。放弃重试的任务，其 sidecar 停留在上一次调用结束态，仍是合法恢复点。

### 16.4 删除/导入/导出联动

- `delete_rounds` 成功后联动回滚（`rollback_on_delete_rounds`，结果进返回体的 `sub_agent_rollback`；`dry_run` 与单条引导消息删除不触碰状态）：
  - `truncate`：丢弃 `round >= 起始轮` 的快照；当前状态若产生于被删范围则恢复到剩余最新快照，无剩余则删文件；
  - `single`：丢弃 `round == 该轮` 的快照，`>` 该轮的键与记录轮次下移一位（轮次是位置编号）；当前状态若恰产生于该轮则同样恢复或删除。
- 导入：`_retire_import_sidecars` 连带作废旧 `sub_agents/`（导出包本就不含 sidecars，导入会话天然从零开始；覆盖导入时旧状态残留会被误接续）。
- 删除会话：账号模式整目录删（含 sidecars）；离线模式逐项删时补上 `sub_agents/` 目录。
- 导出分享包不含子智能体状态：接续能力不随分享迁移（与 `.pending/.todo` 同口径）。
- 分享/导入后的行为（2026-12-08 核验）：历史展示完整（子任务卡片/脚注在 JSONL 里原样保留）；`sub_agent_list` 为空；用旧脚注 ID 接续返回明确错误（“没有可接续的状态……请不传 agent_id 重新派发”），不崩溃；手造包里的 `sidecars/` 条目会被忽略，无法注入状态；新派发 ID 避开已落盘 ID（`used_agent_ids` 含磁盘存量），不会覆盖他人状态。
- 已知边界：`truncate_rounds_for_reanswer`（`ask_user` 覆盖重答截断）与 `clear_chat_history`（清空历史）当前未联动回滚/清空 `sidecars/sub_agents/`。

### 16.5 前端（各自独立成卡 + 接续徽标）

- 实时（`stream_pipeline.ts`）与历史（`history_parser.ts`）的聚合主键一律改为 `parent_tool_call_id`（缺失回退 `agent_id`，老数据兼容）：同一 agent 接续 N 次产生 N 张卡片，事件与 `tool_return` 各归其块；`start` 携带新调用 ID 时一律建新块，不复用 `agentById` 命中的旧块。
- `start` 事件新增 `resumed/invocation/resumed_status`，`done` 新增 `rounds_total/invocation`：卡片标题显示“子任务（接续 · 第N次）”（hover 注明接续来源与上次状态），状态徽标后缀仍展示本次 `rounds`（`rounds_total` 保留于事件与历史记录字段），块尾引用条追加“（接续第 N 次执行）”。
- 停止按钮仍按 `agent_id` 寻址：同任务内接续天然串行，同时最多一个运行实例，语义不变。

### 16.6 测试

- 后端 `test/test_sub_agent_resume.py`（19 项）：存储往返/损坏/非法 ID、媒体剥离、truncate/single 回滚（含键位移）、恢复（追加/替换计划/孤立修复/坏状态拒绝/检查点重放优先）、落盘结构与累计合并、协议门控双向、挂起跳过落盘、脚注与缓存键格式、mock 模型两轮端到端（新建→接续）。
- 前端 `H5/test_h5/sub_agent_resume.test.js`（4 项）：实时双卡路由与 `tool_return` 各归其块、历史双块解析与字段透传、缺调用 ID 老数据回退聚合。
- 既有 `test_sub_agent.py` 的 `_cleanup_files` 补清接续侧车目录（Runner 收尾落盘会写真实目录）。

### 16.7 可发现性补强（2026-12-07）：摘要保真 + sub_agent_list

接续凭证（结果尾部 `[sub_agent_id=...]` 脚注）随工具结果进上下文，但三路压缩（单轮轨迹/跨轮历史/累计摘要）用的摘要 prompt 原先没有任何保真要求——脚注会被当作过程性叙述省略，长会话几次压缩后父模型即丢失全部 agent_id，接续变“有钥匙孔、没钥匙”。两处补强：

- **摘要保真**：压缩 prompt（`_summary_prompt_text`，三路 scope 共用）加保真指令——来源中的子智能体标识行必须逐条原样保留；精简模式明确其为例外（不属于可省略的过程叙述）；累计/分段合并 prompt 把“子智能体标识行”列入继承清单。prompt 组装已抽成独立函数，`test/test_compaction_sub_agent_fidelity.py`（9 项）断言各 scope/模式/合并分支均含保真句。注：保真依赖压缩模型听话（约九成可靠），极端截断仍可能丢——`sub_agent_list` 是不依赖模型的兜底。
- **`sub_agent_list` 工具**：无参数，实时读盘列出会话内可接续的子智能体（id/状态/调用次数/累计轮次/更新时间/任务首行/计划进度/累计 token），按更新倒序，最多 50 条，损坏文件跳过计数。随 `sub_agent` 自动捆绑启用（同 `list_files`/`poll_command` 口径），不单独出现在勾选列表；子任务白名单剔除（子不能查/接续兄弟）；空列表返回明确 hint。父循环内联分支执行（`chat_factory`），`is_builtin_tool` 覆盖，参数校验走 schema（空对象）。前端：工具图标复用子任务图标、中文名“子智能体列表”、`isBuiltinToolName` 覆盖，勾选描述注明捆绑关系。
