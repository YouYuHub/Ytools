# 文件变更 Diff 设计文档（内置 write_file / edit_file / apply_patch）

当前多文件补丁契约与 2026-10-23 修复见 [§10](#10-多文件补丁展示与失败回执2026-10-23)。单文件沿用原结构；早期设计与各版本实施记录保留在下文。

> 版本：V2（2026-09 实现并验证；V1 2026-09，V1.1 前端行内高亮追加）
> 定位：作为文件 diff 功能实现与后续修改的**唯一依据文档**；实现偏差必须回写本文档。
> 参考方案：ChatGPT「设计文件Diff方案」会话（https://chatgpt.com/share/6aa66b49-812c-83e8-ac4d-da81b181ca92），按本项目链路做了取舍；
> V2 参考：ChatGPT「VSCode文件Diff原理」（https://chatgpt.com/share/6aa8a579-a970-83e8-9c15-8e0a06127c41）的 Baseline + ChangeSet + Version + Diff + Undo 模型，§9 为落地实现。

---

## 0. 决策摘要（相对 GPT 初版方案的取舍）

| # | 议题 | GPT 初版建议 | 本项目决策 | 依据 |
|---|---|---|---|---|
| 1 | 模型编辑协议 | 保持 `old_string/new_string`，**不要让模型直接提交 Unified Diff** | ✅ 完全采纳（现状本就如此） | 行号漂移、context 不匹配、CRLF、hunk 错位等坑多；「模型表达改什么 → 工具定位改哪里 → 工具生成 diff」职责划分更稳 |
| 2 | diff 生成时机 | 写入**之前**生成（read → validate → new_content → diff → write） | ✅ 采纳：edit_file 在内存中用归一化文本算 diff 后写回；write_file 先读旧内容 | 为将来「确认后再写」的审批流留好接入点 |
| 3 | 结果结构 | 新建 `EditResult` dataclass | 🔧 变通：不建 dataclass，直接在现有结构化 result dict 上加字段 | 全链路是 dict 直传（有 `_sub_agent` 先例），加字段零序列化成本 |
| 4 | 前端数据形态 | 后端发结构化 diff 行数组 `{type, old_line, new_line, content}` | ❌ 改用 **unified diff 文本 + 前端轻解析** | 本项目一份工具结果文本同时走「模型上下文 / SSE / JSONL」三条链路，结构化数组体积 3~5 倍会明显吃 token 与历史文件体积；unified diff 是标准格式，前端逐行看首字符即可解析 |
| 5 | diff 进模型上下文 | diff 原样进 result 给模型核对 | ✅ **紧凑摘要 + 按需 diff**：模型收到 success、path、替换数量、修改行范围、统计与 hash；仅小型且不重复请求参数的 diff 会进入模型结果。完整 diff 仍单独走前端与落盘 | 让模型能确认是否成功和改动范围，同时限制重复文本与 token 消耗 |
| 6 | 原子写入 | tmp + fsync + os.replace | ✅ 覆盖写和 edit_file 已实现；追加保留追加写语义 | 同目录临时文件写完后替换目标 |
| 7 | 文件版本校验 | read 返回 content_hash + edit 传 expected_hash | ✅ 已实现 | 指纹不一致返回 `FILE_MODIFIED_EXTERNALLY`，原文件不写入 |
| 8 | history 版本快照 / Batch Edit / preview 审阅 | 均建议实现 | ⏭️ 全部放阶段 2 | GPT 自己也建议第一版收敛 |

---

## 1. 目标与范围

### 1.1 V1 已实现
- 内置 `edit_file`：写回前生成 unified diff（归一化旧文本 vs 更新后文本），结果携带 `_file_diff` 顶级键；message 追加「diff +N -M 行」与「内容指纹 xxxx」；
- 内置 `write_file`：写回前读旧内容（跳过二进制），覆盖 / 追加 / 新建三路径生成 diff；新建文件 diff 呈纯 `+` hunk；追加模式 diff 的 new_text = 旧内容 + 新内容；
- `read_file` 返回 `content_hash`（全文指纹，可传给 `edit_file.expected_hash`）与 `eol_style`（CRLF/CR/LF/mixed/none）；
- 完整 `_file_diff` 不进模型上下文，仅随 SSE 事件与 JSONL 落盘分发；edit_file 另生成精简的模型结果，小型且非重复的 diff 可按需附带；
- 前端工具块输出区渲染彩色 diff 视图（实时 + 历史回放 + 子任务块三挂点）；
- `web_tools_server.py` 中同名文件工具已迁移到后端内置工具；外部 MCP 同名工具若仍由用户自行注册，则返回纯文本，前端回退普通渲染。

### 1.2 V1 明确不做（阶段 2 预留）——后续版本已陆续落地
> 原「阶段 2 预留」的前三项（原子写入 / 版本校验 / history 版本快照）已分别在 V1.x 与 V2 实现；本表仅作历史记录。

| 项 | 说明 | 落地状态 |
|---|---|---|
| 原子写入 | tmp + fsync + os.replace | ✅ 已实现（`_atomic_write_text`，覆盖写与 edit_file 写回均走它；追加保留追加写语义） |
| 版本校验 | edit 增加 `expected_hash` 参数，与当前 `content_hash` 不匹配时报 `FILE_MODIFIED_EXTERNALLY` | ✅ 已实现 |
| history 版本快照 | `001_main.py → 002_main.py` 链式版本 | ✅ 已实现（本文 §9，基于 `content_hash` 去重） |
| 用户审批流 | 展示 diff → 用户确认 → 应用 | ⏭️ 未实现（阶段 3 预留） |
| 同文件 Batch Edit | 一次读入、批量替换、单一总 diff、原子写 | ⏭️ 未实现 |
| delete_file / move_file | 统一 FileChange 结果结构 | ⏭️ 未实现（delete_file 列于 §9.8 阶段 3 预留） |

---

## 2. 数据流全景

```mermaid
graph TD
    A[模型调用 edit_file / write_file] --> B[builtin_tools.execute_edit_file / execute_write_file]
    B --> C[读旧内容<br/>write_file: 已存在时读, 二进制跳过]
    C --> D[归一化匹配校验<br/>0次报错 / 多处歧义报错<br/>报错路径无 _file_diff]
    D -->|成功| E[计算 updated 全文]
    E --> F[_build_file_diff<br/>difflib.unified_diff, 上下文2行]
    F --> G[行数统计 + 截断保护]
    G --> H[写回文件 原编码/原换行风格]
    H --> I[result dict: message含统计摘要<br/>+ content_hash + _file_diff 顶级键]
    I --> J[chat_factory / sub_agent:<br/>_format_*_text 剥离 _file_diff → 模型上下文]
    I --> K[JSONL 落盘 record.file_diff]
    I --> L[SSE tool_return.file_diff / sub_agent tool_result 子事件]
    K --> M[history_parser 透传 → 历史回放渲染]
    L --> N[前端 applyToolResult → diff 视图]
```

---

## 3. 后端契约

### 3.1 `_build_file_diff(old_text, new_text, path)` → dict

位置：`factory/agent_runtime/builtin_tools.py`（`_display_path` 之后）。

返回字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `diff` | str | 标准 unified diff 文本；`--- a/路径` `+++ b/路径` 头 + `@@` hunk；比较前统一换行为 `\n`，展示行不含行尾符 |
| `lines_added` | int | `+` 行数（不含文件头） |
| `lines_removed` | int | `-` 行数（不含文件头） |
| `diff_truncated` | bool | diff 文本超过上限被提前截断时为 true |
| `diff_skipped` | str | `""`（正常）/ `"file_too_large"`（超限跳过）/ `"unchanged"`（内容无变化） |
| `path` | str | 文件绝对路径（V2.2 新增；`file_too_large` 跳过分支等可能缺省，前端按调用参数 / diff 文件头兜底） |
| `display_path` | str | 展示用路径（V2.2 新增；缺省兜底同上） |

常量（文件顶部 diff 段注释处）：

| 常量 | 值 | 说明 |
|---|---|---|
| `_FILE_DIFF_MAX_TEXT_CHARS` | 256 * 1024 | 新旧文本任一超过 → 整体跳过（`file_too_large`） |
| `_FILE_DIFF_MAX_DIFF_CHARS` | 20000 | diff 文本累计超限 → 提前截断（`diff_truncated=true`） |
| `_FILE_DIFF_CONTEXT_LINES` | 2 | hunk 上下文行数，作为 `difflib.unified_diff(n=...)` 实际生效 |

边界：
- 新建文件（old 为空）→ 全部 `+` 行；追加模式 new_text = 旧内容 + 新内容（diff 反映最终文件变化）；
- 写入后内容与旧内容完全一致 → `unchanged`；
- 二进制文件：read/edit 现有逻辑已拒绝，天然不产出 diff；
- 报错路径（0 匹配 / 歧义 / 文件不存在）返回 `{"error": ...}`，**不含** `_file_diff`。

### 3.2 `_file_diff` 顶级键与「不进模型上下文」机制

**放置**：`execute_write_file` / `execute_edit_file` 的返回 dict 中带 `_file_diff` 顶级键（与 sub_agent 的 `_sub_agent` 键同构）。

**三条消费链路**（同一次结果，三种去向）：

| 去向 | 处理点 | 行为 |
|---|---|---|
| 模型上下文 | `factory/chat_factory.py::_format_tool_result` 与 `factory/agent_runtime/sub_agent.py::_format_result_text` | 选用 `_model_result` 精简视图；完整 `_file_diff` 不进模型。edit_file 返回成功标志、路径、替换数、修改范围、统计和 hash；紧凑且不重复的 diff 可选进入 |
| JSONL 落盘 | `chat_factory.py` 主循环 history_record（正常结果路径） | record 增加 `file_diff` 字段（与 `result` 并列） |
| SSE 事件 | `chat_factory.py` tool_return 事件与 `sub_agent.py` 正常 tool_result 子事件 | 事件对象增加 `file_diff` 字段（与 `result` 并列） |

> 超大结果（oversized）拒绝路径**不带** diff（feedback 替换文本时 diff 已剥离，历史记录走 oversized 分支本身不带）。

### 3.3 `content_hash`

- 生成：`_content_hash(text)` = 行尾归一化（CRLF/CR→LF）后全文 UTF-8 sha256 前 16 位 hex（`errors="replace"`）；只比较内容不比较行尾，跨系统（LF/CRLF）稳定；
- 三个工具均返回：
  - `read_file`：**全文**（非本次读取区间）的指纹；三个 return 点（空文件早退 / lines 模式 / char_chunk 模式）都有；
  - `edit_file`：替换后全文的指纹；
  - `write_file`：最终写入内容的指纹（追加模式且无法可靠读取旧全文时为 null；覆盖空文件仍返回空文本指纹）；
- message 同步附带「内容指纹 xxxx」便于用户/模型肉眼比对；
- 当前用法：模型把 `read_file.content_hash` 作为 `edit_file.expected_hash` 传入；执行时与当前文件的全文指纹比对（行尾归一化后比较，LF/CRLF 差异不触发），不一致报 `FILE_MODIFIED_EXTERNALLY`，原文件保持不变。

---

## 4. 前端契约

### 4.1 识别逻辑（不依赖工具名白名单）

`H5/src/app/messages_tools.ts::applyToolResult(block, name, resultText, fileDiff)`（模块级函数，已导出 `App.applyToolResult`）：

- 入参 `fileDiff` 为对象且 `resultText` 能 `JSON.parse` 出含 `path` 字段的对象 → **diff 视图 + 摘要文本**；
- 否则一律回退 `setOutput(原文纯文本)`。

这样设计的原因：
1. 旧 JSONL 历史无 `file_diff` 字段 → 自动回退，无需迁移；
2. MCP web_tools_server 版同名工具返回纯文本 → 自动回退；
3. 识别条件只看结构特征（file_diff 存在 + parse 成功 + 有 path），将来 MCP 版若对齐结构可直接复用。

### 4.2 摘要文本

diff 视图渲染在输出区上方，输出区文本替换为「后端 message + （补充统计）」：
- 有行数变化 → message 原文（后端已含「diff +N -M 行」）；
- `diff_skipped="unchanged"` → 追加「内容无变化」；`file_too_large` → 追加「文件过大，跳过 diff」；
- 无行数变化且无 skipped 的 write_file → 追加「新建文件」/「全文覆盖」。

### 4.3 diff 视图渲染规则（`buildDiffView`）

解析与后端 `difflib.unified_diff` 输出强约定：

| 行首 | 类名 | 渲染 |
|---|---|---|
| `@@` | `is-hunk` | 淡化分隔行；正则 `@@ -(old)(?:,n)? +(new)(?:,n)?` 提取双侧行号起点 |
| `--- ` / `+++ ` | `is-file` | 文件头淡化 |
| `+` | `is-add` | 绿底；双行号列只显示新行号 |
| `-` | `is-del` | 红底；双行号列只显示旧行号 |
| 其他 | `is-ctx` | 上下文行；双侧行号递增 |

结构：`.diff-view` → `.diff-bar`（「文件变更」标题 + `+N` 绿 / `-N` 红 徽标 + 截断/跳过提示）+ `.diff-code`（逐行 `.diff-line`，含 `.diff-no` 双行号列、`.diff-sign` 符号列、`.diff-text` 内容列）。

### 4.4 diff 行内语法高亮（V1.1 追加）

`buildDiffView` 在解析之外按文件类型对 `.diff-text` 内容做 Prism 行内高亮：

- **语言推断**：从 diff 头部 `--- a/路径` / `+++ b/路径` 取文件名后缀查 `DIFF_FILE_EXTS`（与 markdown.js 的 DIFF_EXTS 同口径：py/js/ts/cpp/java/cs/css/less/scss/html/go/rust/bash/json/yaml/ini/cmake/makefile/docker…），另有 Dockerfile/Makefile/CMakeLists/.env 特殊文件名判定；头两行均无命中（如纯文本/md 文件）则**整卡回退纯文本**；
- **高亮链路**：逐行 `Prism.tokenize → Prism.util.encode → Prism.Token.stringify`（与官方 `highlight()` 同链路，输出已 HTML 转义，无 XSS）；`.diff-text` 先 textContent 原文、高亮成功才 `innerHTML` 替换，异常逐行回退纯文本不影响其他行；
- **缓存**：推断结果按 `diffObj` 引用存 `WeakMap`（历史回放重复渲染同对象零成本）；
- **配色继承**：`pre.diff-code` 带 `language-<lang>` 类，`_prism.scss` 的 `language-palette` mixin 同时挂 `.diff-code.language-x` 选择器，行内 token 无独立语言类、按容器继承变量（token CSS 分组已拆分 `.token.constant`/`.token.variable` 独立变量）；
- markdown 代码栅栏 ```diff 的行内高亮走既有 diff-highlight 插件（`language-diff-<lang>`），与本节 diff 卡片是**两条独立链路**（插件要求行 token 包裹结构，diff 卡片自定义 DOM 不适用）。

### 4.5 挂点与状态机

| 挂点 | 位置 | 接入 |
|---|---|---|
| 实时 tool_result | `H5/js/app/chat.js` 两处（sub_agent 降级块 + 普通工具块） | `App.applyToolResult(ui, name, resultText, tr.file_diff)` |
| 历史回放 | `H5/js/history_parser.js` 透传 `evt.file_diff` → `messages.js::renderRecords` 的 toolResult 分支 | `applyToolResult(ui, rec.name, rec.result, rec.file_diff)` |
| 子任务块 | `messages.js::fillToolEntry`（tool_result 子事件） | `applyToolResult(entry, evt.tool_name, resultText, evt.file_diff)` |

tool-block 状态机配套：
- `setDiff(diff)`：渲染 diff 视图并插入到「输出」标签之前；同时在块标题栏挂载 `.tool-block-diff` 徽标（`+N -M` 着色 / `无变化` / `文件过大`），并给块加 `has-diff` 类——**块默认折叠时标题栏也能一眼看到文件变更**；
- `clearDiff()`：移除 diff 视图 + 徽标（`beginStream()` 时调用，新一轮流式开始防残留）；
- `finish()` **不再清空 diff**（v1 修复：三个消费点均为「applyToolResult → finish」顺序，原先 finish 里 clearDiff 会把刚挂上的 diff 清掉，导致实时与回放都看不到卡片）；
- outPre 加类名 `tool-io-out` 便于样式区分输出区。

---

## 5. 样式

`H5/src/scss/_chat.scss`（tool-block 样式块之后）新增 `.diff-view` 系列：

- 明色：add 行 `rgba(46,160,67,.16)` 绿底、del 行 `rgba(248,81,73,.16)` 红底、徽标 `#1a7f37` / `#cf222e`；
- 暗色（`html[data-theme="dark"]`）：徽标换 `#7ee787` / `#ff9492`；
- `.diff-code` `max-height: 260px` 滚动；`.diff-no` 拆为 `.diff-no-old` / `.diff-no-new` 两个子列，各 `min-width: 34px` 右对齐；等宽字体与 tool-io 一致。

**改 SCSS 后必须重编译**：`sass H5\style\scss\main.scss H5\style\css\main.css --style=expanded --no-source-map`（sass 在 D:\npm_global）。

---

## 6. 兼容性矩阵

| 场景 | 行为 |
|---|---|
| 旧会话 JSONL（无 file_diff 字段） | history_parser 不透传 → applyToolResult 回退纯文本，回放正常 |
| MCP 版 write_file/edit_file（外部协议） | result 为纯文本字符串 → 回退纯文本 |
| 后端旧版本 + 新前端 | 事件无 file_diff → applyToolResult 直接走纯文本分支，不报错 |
| 新后端 + 旧前端缓存 | 多出的 file_diff 字段被忽略，输出仍为 result 纯文本 |
| 超大文件（>256KB） | diff 置空 + `diff_skipped="file_too_large"`，前端显示「文件过大，跳过 diff」 |
| write_file 覆盖二进制文件 | 读旧内容时检测到二进制 → old_text 置 None → 返回空 diff 占位 `diff_skipped="file_too_large"`，前端徽标显示「文件过大」（不渲染纯 `+` hunk） |

---

## 7. 测试与验证

`test/test_file_diff.py`（当前 17 项）：
- `_build_file_diff`：基础替换统计 / 文件头格式 / CRLF 归一化 / 新建全 `+` / 超限跳过 / unchanged；
- `write_file`：新建 / 覆盖 / 追加三路径的 `_file_diff` 与 `content_hash`；
- `edit_file`：成功携带 diff 与 hash（message 含「diff +1 -1 行」）；报错路径无 `_file_diff`；
- `_format_result_text` / `_format_tool_result` 剥离 `_file_diff`（模型上下文无 diff）；
- `read_file` 全文 `content_hash`。

验证命令：`python -m pytest test/test_file_diff.py -q --no-header`。全量测试数量会随测试文件、可选依赖和本地环境变化；不在本说明中固定记录通过数，请运行 `python -m pytest -q --no-header` 获取当前结果。

---

## 8. 相关文件清单

| 文件 | 内容 |
|---|---|
| `factory/agent_runtime/builtin_tools.py` | `_build_file_diff` / `_content_hash` / 两个执行器接入 / `_file_diff` 顶级键 / content_hash |
| `factory/chat_factory.py` | `_format_tool_result` 剥离；主循环 JSONL 落盘 record.file_diff；SSE tool_return.file_diff |
| `factory/agent_runtime/sub_agent.py` | `_format_result_text` 剥离；正常 tool_result 子事件带 file_diff |
| `H5/js/history_parser.js` | toolResult 记录透传 `file_diff` |
| `H5/src/app/messages_tools.ts` + `messages_edit.ts` | `buildDiffView`（含行内高亮）/ `applyToolResult`（tools）/ buildToolBlock 的 setDiff/clearDiff/finish/beginStream/挂点（edit） |
| `H5/js/vendor/prism/prism-python-imports.js` | python 语法增强（内建类型/None/全大写常量/docstring/类名，VS Code 口径） |
| `H5/src/scss/_prism.scss` | Prism 主题调色板（python=VS Code Light+/Dark Modern；constant/variable/docstring 独立变量；`.diff-code.language-x` 继承挂点） |
| `H5/js/app/chat.js` | 两处 tool_return 挂点改走 applyToolResult；fileChanges 徽标防抖刷新 |
| `H5/src/scss/_chat.scss` | diff 视图样式（明/暗主题） |
| `docs/api_docs.md` | 「文件变更 diff」一节（字段速查）+ §9 REST 接口契约 |

---

## 9. V2 文件历史版本链（Baseline + Version + Diff + Undo）

> 依据：ChatGPT「VSCode文件Diff原理」——diff 是**两个版本之间计算出来的结果**，不是修改本身；
> 不累积增量 diff，而是 `diff(基线, 当前)`，因此模型连续改 10 次文件也能直接展示单文件总变更。
> 用户确认：`upload` 目录**改名为 `session_files`**（仍位于 `history_files/` 下）。

### 9.1 核心模型

| 概念 | 语义 |
|---|---|
| **Baseline** | 当前代（generation）的起点快照：首次触碰该文件时的磁盘内容 / keep 保留时的内容 |
| **Version** | 每次变更追加一份全文快照（content_hash 去重）；任意版本间 diff 现算 |
| **Total Diff** | `diff(当前代基线, 当前内容)` —— 回答"这轮任务总共改了什么" |
| **Change Diff** | `diff(同代上一版本, 本版本)` —— 回答"这一刀改了什么" |
| **Undo 三级** | hunk_undo（单个差异块）/ rollback（单文件到任意未锁定版本或某轮发起时）/ keep（封版，历史不可再撤回） |
| **round** | 会话轮次号（见 9.5）："回退到第 N 轮发起时" = 链上 `round < N` 的最新快照 |

选**全文快照链**而非"每文件一个 diff 列表"的原因：纯增量 diff 无法支撑"回退到任意轮次发起时状态"（中间任一 hunk 撤销后，其后所有增量 diff 全部失效）；快照链任意版本间 diff 现算（复用 V1 `_build_file_diff` 同款 difflib 逻辑），回退=写回某个快照，天然免疫该问题（VS Code Timeline / Codex checkpoints 同思路）。content_hash 去重保证无变化不追加，磁盘占用远低于直觉。

### 9.2 存储布局（真源是磁盘，不依赖 JSONL，刷新/重开天然可用）

```
history_files/session_files/<session>/file_diffs/
├── index.json                        # key → {path, display_path, kept, versions, added, removed, updated_at, last_role}
└── <key8>/                           # key = sha1(os.path.normcase(normpath(绝对路径))) 前 8 位（Windows 大小写不敏感）
    ├── meta.json                     # 版本链元数据（tmp + os.replace 原子写）
    └── g0/ g1/ ...                   # generation：keep 一次开新代
        ├── v000_base.txt[.gz]        # 代基线
        └── v001.txt[.gz] ...         # 全文快照；重复内容可复用已有文件
```

meta.json 结构：`{version:1, key, path(绝对), display_path, kept, gens:[{gen,at,round,reason,locked}], versions:[...], total:{...缓存}, encoding, eol}`；
每版本条目：`{v, gen, file, hash(sha256:16), bytes, stored_bytes, compression, newline_exact, exists, at, round, role, tool, eol, encoding, added, removed, diff, diff_truncated, diff_skipped, prev_v, undone_hunks[], rollback_from?, rollback_to?}`。旧纯文本链继续兼容。

快照与聊天中的 diff 展示分别限额：每端快照最多 64 MiB（UTF-8），大于 256 Ki 字符或含 CR 换行时用 gzip；每会话快照磁盘配额 256 MiB（不含元数据），自动记录每文件最多 512 个版本。配额不足不淘汰旧版本，工具写入结果明确返回 `history_recorded=false/history_reason`；回退可复用已有快照。跨线程/进程使用会话锁，快照和元数据各自原子替换，并非跨磁盘写入事务。

超过 256 Ki 字符时，历史视图返回 `snapshot_only=true`，不执行全文行对齐或生成行编辑 DOM；支持整文件/按轮回退，拒绝逐块操作。此时增删行数是连续变更区间估计。`/file_diff/content` 按字符 `offset/limit` 分页，默认 262144、最大 1048576，返回 `total_chars/next_offset/has_more`。回退前校验快照、内容哈希和磁盘状态，快照损坏或有外部修改时拒绝覆盖；外部文本修改可先从磁盘刷新。

**role 白名单**（`_VALID_ROLES`，共 7 个）：`baseline`（代起点）/ `tool`（write_file、edit_file、sub_agent.*）/ `user_edit`（编辑器保存）/ `hunk_undo` / `hunk_keep` / `rollback` / `external`（外部改动探测，见下）。版本条目另可携带 `source`（如 `disk_sync`）与 `kept_hunks`（hunk_keep 记录保留块）字段。

### 9.3 入链数据流（对 V1 链路最小侵入）

```mermaid
graph TD
    A[write_file / edit_file / apply_patch] --> B[builtin_tools 结果附 _file_history 键<br/>原文/结果及编码、换行、文件存在状态]
    B --> C[chat_factory 主循环 / sub_agent tool_result 消费点<br/>与 file_diff 摘取同构]
    C --> D[file_history.record_change]
    D --> E{首次触碰?}
    E -->|是| F[建 gen0 基线=写前磁盘内容<br/>新建文件=空串基线]
    E -->|否| G{old_text ≠ 最新版本 hash?}
    G -->|是| H[补记 external 版本<br/>diff=用户改了什么]
    F & G --> I[追加 tool 版本<br/>diff=prev→new]
    I --> J[重算 Total 缓存<br/>index.json 刷新]
    I --> K[幂等跳过 unchanged / 超限 skipped]
```

关键细节：
- `_file_history` 键与 `_file_diff` 同批剥离（`_format_tool_result` / `_format_result_text` 双双排除两键），同样不进模型上下文；报错路径/oversized 路径工具不产出该键（与 V1 一致）；
- write_file **追加模式** new_text = old_text + content（最终全文，保证版本链内容真实）；
- **外部改动探测**：工具读到的 old_text hash ≠ 链上最新版本 hash → 先补记 `role=external` 版本（diff = 最新版本→外部状态，即"用户改了什么"），再入 tool 版本；时间线形如 `[base, tool, external, tool]`；
- record_change 不写工作文件（工具已写完磁盘），rollback / user_save 会写回磁盘并按版本 eol/encoding 还原；
- 会话目录命名复用 `memory.storage_layout.safe_session_id`（会话 ID 清洗唯一真源）；进程内每会话一把 `threading.RLock`（生成任务在 worker 进程内由 asyncio 单线程调度；FastAPI 路由直接调用 store 函数、无额外路由级锁，跨进程互斥依赖单 worker 部署形态）。

### 9.4 REST 接口（`routers/file_history_router.py`，前缀 `/file_diff`）

| 方法 | 路径 | 参数 | 返回 |
|---|---|---|---|
| GET | `/file_diff/list` | session_id, hide_clean?(默认 true，只列未决内容/存在状态变更) | `{files:[{key,path,display_path,kept,versions,changed,added,removed,updated_at,last_role}], stats:{total,added,removed}}` |
| GET | `/file_diff/versions` | session_id, key | `{key, versions:[{v,gen,role,tool,round,at,hash,added,removed,kept}]}` |
| GET | `/file_diff/content` | session_id, key, v?(缺省最新), offset?(0), limit?(262144，最大1048576) | `{...,v,hash,role,tool,round,encoding,eol,kept,content,total_chars,next_offset,has_more,snapshot_only}`；按字符分页 |
| GET | `/file_diff/total_diff` | session_id, key | `{key,display_path,baseline_v,current_v,kept,diff,lines_added,lines_removed,diff_truncated,diff_skipped}` |
| GET | `/file_diff/full_view` | session_id, key, max_rows?(默认 20000) | `{key,path,display_path,baseline_v,current_v,current_hash,current_ends_with_nl,kept,rows:[{t,o,n,s,h?(仅 del/add 行有 h，ctx 行无)}],rows_total（未截断时为 `max(基线行数, 当前行数)`）,hunks:[{index,old_start,old_count,new_start,new_count}],truncated,max_rows,diff,...统计}`（V2.2 全文视图，见 9.8） |
| GET | `/file_diff/change_diff` | session_id, key, v | `{...,v,prev_v,gen,role,tool,round,at,diff,lines_added,lines_removed}` |
| GET | `/file_diff/rounds_touched` | session_id | `{rounds:[{round,files,changes}]}`（各轮触碰摘要，只读 meta；轮次改动按钮显隐用） |
| GET | `/file_diff/round_diff` | session_id, round(>=1) | `{round,files:[{key,display_path,action,from_v,to_v,versions,diff,...}],stats}`（第 N 轮汇总：每文件一段净 diff，轮初→轮末） |
| POST | `/file_diff/hunk_undo` | body {session_id,key,hunk_index,until_hunk?} | `{ok,hunk,undone_count,total,version}`（追加 hunk_undo 版本并写回磁盘，不可恢复；until_hunk=True 撤回此处及之后） |
| POST | `/file_diff/hunk_keep` | body {session_id,key,hunk_index,until_hunk?} | `{ok,version,new_gen,kept_hunk,kept_count,total}`（保留该块：其余还原为基线；开新代基线并写回磁盘；until_hunk=True 保留此处及之后） |
| POST | `/file_diff/sync` | body {session_id,key} | `{synced,version?,total?,message?}`（从磁盘刷新：外部修改并入版本链并重算 Total Diff） |
| POST | `/file_diff/rollback` | body {session_id,key, to_version?/to_round?/target="baseline"} | `{ok,version,restored_to:{v,hash},total}`（写回磁盘 + 追加 rollback 版本） |
| POST | `/file_diff/save` | body {session_id,key,content,expected_hash} | `{ok,version,total}`（乐观锁：hash 不匹配 409） |
| POST | `/file_diff/keep` | body {session_id,key} | `{ok,kept,new_gen,baseline_v,total}` |
| DELETE | `/file_diff/delete` | session_id, key | `{deleted,key}` |
| POST | `/file_diff/cleanup` | body {session_id,clean_only?=true} | `{removed_count,removed:[{key,path}]}`（V2.2 批量清理留档：clean_only=True 只清无行数变化文件链） |
| POST | `/file_diff/keep_all` | body {session_id} | `{kept_count,kept:[{key,path,display_path,new_gen}],skipped:[{key,path,display_path,reason}]}`（V2.4 批量保留封版：逐文件以当前内容开新代基线；单文件失败记入 skipped 不影响其余） |
| POST | `/file_diff/revert_all` | body {session_id} | `{reverted_count,reverted:[{key,path,display_path,restored_to}],skipped:[...]}`（V2.4 批量撤回：逐文件回退到各自当前代基线并写回磁盘；错误隔离同上） |

错误映射：KeyError→404、PermissionError→409（含"已保留封版"）、ValueError→400。
hunk 序号语义：使用 `SequenceMatcher` 得出的差异块顺序（0 起），是 `full_view`、`hunk_undo`、`hunk_keep` 共用的坐标系；不以 unified diff 的 `@@` 头编号为准。

### 9.5 轮次号（round）语义

`ChatMemoryManager.get_current_round_number()`（新增，memory/chat_memory.py）：
"已完成 chat_round 条目数 + 1"（跨进程读 JSONL 统计，worker 进程同口径）。任务开始时取一次
（此刻新轮尚未落盘，正好等于本轮序号），经 `_build_sub_agent_contexts(parent_round_number=)`
传入 SubAgentContext（新增字段），子任务内文件工具入链标注同一轮次号。round=0 表示未知（取号失败的兜底）。

### 9.6 前端契约（H5）

| 文件 | 内容 |
|---|---|
| `js/api.js` | listFileChanges / fileVersions / fileContent / fileTotalDiff / fileFullView / fileChangeDiff / fileRoundsTouched / fileRoundDiff / fileHunkUndo / fileHunkKeep / fileSyncFromDisk / fileRollback / fileSave / fileKeep / fileHistoryDelete / fileCleanup / fileKeepAll / fileRevertAll |
| `js/file_history_sync.js` | 跨页徽标脏标记同步：BroadcastChannel + storage + localStorage 三通道，主页面 / 编辑器页共享（配套测试 `H5/test_h5/file_history_sync.test.js`） |
| `js/app/filehistory.js` | 顶栏徽标（文件数，纯事件驱动刷新：`noteSessionChanged` 会话切换事件 + `FileHistorySync` 脏标记，`BADGE_REFRESH_MIN_INTERVAL_MS=1500` 节流；不再保留定时轮询）+ 统计面板（后缀筛选框 + 全部保留 / 全部撤回 / 清理留档按钮，批量操作均二次确认）；点击文件新窗口打开 `editor.html` |
| `editor.html` + `js/app/editor.js` | **V2.3 独立 diff 编辑器页**：URL 参数 `?session_id&key`；全文视图 ctx/add 行均可编辑（overlay：Prism 高亮层 + 透明 textarea）；del 红块只读；保存（Ctrl+S）/ 回退基线 / 回退某轮 / 从磁盘刷新 / 保留封版 / hunk 区间撤留；顶栏固定「↑上一块 / ↓下一块」差异块跳转（V2.5，滚动位置锚定）；顶栏主题下拉（跟随系统/浅色/深色，与主应用共用 ThemeManager / ytools-theme-preference），API 指向同源 localStorage `ytools-api-base` |
| `js/app/chat.js` | tool_return 处挂 `scheduleFileChangesBadgeRefresh` |
| `src/scss/_filehistory.scss` | 面板/编辑器样式（add/del 色值与 V1 diff-view 同口径；dark 主题变量） |

编辑器交互规则（对齐 VS Code inline diff 效果）：
- 行级 Total Diff 单栏：`ctx` 行（未变）正常渲染**不可编辑**（保持定位稳定）；`add` 行绿底 textarea **可编辑**；`del` 行红底**无行号**只读（删除线，模拟 VS Code 删除行内联展示）；
- 每个 hunk 头部独立「撤回此块」按钮：后端把该 hunk 的 +/- 区段还原为基线旧行（`_undo_one_hunk`），追加 `hunk_undo` 版本；**无 redo**（撤回即消失，历史快照仍在链上可看）；
- 「保存」：前端把 ctx 行原文 + add 行当前值按行序重组全文提交（`composeContent`；undo 快照走 `serializeRows`），走 expected_hash 乐观锁（磁盘被外部修改 → 409 提示刷新），成功后追加 `user_edit` 版本并写回磁盘；
- 「回退到基线」（Revert file）/「回退到第 N 轮发起时」（下拉框，可选轮次 = 链上出现过的 round 降序）：追加 `rollback` 版本并写回磁盘；
- 「保留」：当前代锁定（历史代版本拒绝作为回退/撤回目标，409），以当前内容开新代基线；保留后继续变更在新代跟踪；
- 面板行徽标：`+N` 绿 `-M` 红 / `已保留` 锁标；大文件快照入链后也展示，编辑器提示整文件回退模式；未入链时工具卡片说明原因。空文件的创建/删除也视为未决变更。

### 9.7 测试与验证

`test/test_file_history.py`（32 用例）：record 入链结构（baseline+tool 全文落盘）/ Total Diff=基线→当前（GPT 建议核心场景）/ 单次 diff / 幂等 unchanged / external 探测 / rollback to_round 与 baseline（磁盘写回验证）/ hunk undo 单块还原（含磁盘写回）/ until_hunk 区间撤/留 / 越界与空变更报错 / user_save 乐观锁冲突与成功 / keep 锁定+新代 / 超大文件不入链 / file_key 大小写稳定 / hunk 头解析 / full_view rows+hunks+截断 / cleanup 批量清理 / full_view.hunks 与接口坐标一致 / keep_all·revert_all 批量封版与批量回退（含错误隔离）。

验证命令：`python -m pytest test/test_file_history.py -q --no-header`。本节历史版本记录中的全量通过数不代表当前工作区结果；请运行当前测试命令获取实际结果。

### 9.8 V2.0 收敛范围与阶段 3 预留

V2.0 已实现：版本链存储 / 10 个 REST 接口 / 编辑器（diff 视图 + hunk undo + save + rollback + keep）/ 徽标统计。

**V2.1 追加（2026-09，按用户实测反馈）**：
- 统计面板只显示**文件名**（完整路径入 `title` hover 可见；同目录前缀不再截断行宽）；`/file_diff/list` 默认 `hide_clean=true`——已保留 / 已全部撤回（Total 无行数变化）的文件不再展示，版本链留档可经 `DELETE /file_diff/delete` 清理（`/list?hide_clean=false` 可显式列出全部）；
- **保存算法修正**：编辑器保存改为"以当前版本全文为底、仅替换被编辑过的绿行"（`composeContent`）。旧实现按 diff 行重组会丢失 hunk 之间的大段正文（compact diff 只有 ±2 行上下文），属严重缺陷，已修复并补测试；
- 新增 **hunk_keep（保留此处）**：`/file_diff/hunk_keep` 把单个差异块固化为新代基线（其余块还原为基线、Total 归零、写回磁盘、旧代不锁定），del-only 块同样适用；
- 回退到基线 / 回退到某轮 / 保留 / 保留此处 / 撤回此块全部走**二次确认**模态框（`#fhConfirmModal`）；
- 编辑器标题完整显示文件路径（换行 + 缩小字号 + 点击复制完整路径）；
- 新增 **sync（从磁盘刷新）**：外部（VS Code 等）修改后并入版本链（role=external, source=disk_sync），Total Diff 即包含外部修改，hunk_undo/rollback 对其继续有效；外部修改后的匹配问题（行号偏移 / old_string 不再唯一）由模型下一轮 read_file 自行解决——版本链不受影响（快照是全文，无需行号）。

**V2.2 追加（2026-09，按用户实测反馈；属「阶段 3 预留」部分项落地）**：
- **编辑器升级全文视图**（`GET /file_diff/full_view`）：后端以 `difflib.SequenceMatcher` 对齐基线/当前全文，一次返回 `rows`（全文行序列：`t=ctx/del/add`，`o/n` 双行号，`h` 所属 hunk）与 `hunks`（含 `index`，与 hunk_undo/keep 同一坐标体系）；不再只渲染 diff 片段，效果与 VS Code inline diff 一致。超过 `_FILE_HISTORY_MAX_FULL_ROWS`（默认 20000 行）`truncated=true`，前端回退紧凑 diff 模式；数据不足的旧版本链自动回退（`diff_skipped` 兜底）；
- **hunk 区间语义**：`hunk_undo` / `hunk_keep` 新增 `until_hunk` 参数——「撤回此处及之后」（该块及其后全部还原为基线，直到内容 = 基线）与「保留此处及之后」（接受该块及其后所有块，之前的还原）。`hunk_undo` 现在同步**写回磁盘**（此前只改链不落盘，已修复）；hunk_keep 前端同一头部提供 4 个按钮：保留此处 / 保留此处及之后 / 撤回此块 / 撤回此处及之后；
- **批量清理留档**：`POST /file_diff/cleanup`（clean_only=True 只清已全部保留/撤回文件链）+ 面板 footer「清理留档」按钮（二次确认）；响应 `{removed_count, removed:[{key,path}]}`；
- **V1 工具块头部增强**：`_file_diff` 载荷新增 `path/display_path` 字段；头部在 `调用工具 edit_file` 右侧显示**完整文件路径**（`tool-block-file`，一行放不下自动换行、flex 垂直居中、点击复制），徽标改为 `+N`（恒绿）`-M`（恒红）两个独立 span（不再 add-only/del-only 整体变色）；
- **保存保真**：编辑器记录 `current_ends_with_nl`，非换行结尾文件保存时不再强加末尾 `\n`；
- 测试：`test_file_history.py` 25 用例（V2.2 新增 full_view rows/hunks/截断、until_hunk 撤/留、单块撤回磁盘写回、cleanup 只清 clean、full_view.hunks 与接口坐标一致性）；全量回归 525 passed。

**V2.3 追加（2026-09，按用户实测反馈；阶段 3「编辑器行内 Prism 高亮」落地）**：
- **工具块头部完整文件路径**：`_file_diff` 载荷新增 `path/display_path`（builtin_tools._build_file_diff）；工具块头部在「调用工具 edit_file +4 -2」右侧渲染完整路径（`tool-block-file`，flex:1 自动换行、垂直居中、点击复制）。旧历史数据无 path 字段时前端三级兜底：参数 JSON 的 `path`（兼容旧名 `full_file_name`）→ diff 文件头 `--- a/xxx` → path 字段；
- **独立编辑器页**：新增 `H5/editor.html` + `js/app/editor.js` + `src/scss/_editor.scss`（注册进 main.scss）。面板点击文件改为 `window.open("editor.html?session_id=...&key=...")` 新窗口打开，替代原主页面内嵌全屏 modal（index.html 的 fileDiffModal 已移除，fhConfirmModal 保留给「清理留档」）。编辑器页具备全部操作：保存（乐观锁，Ctrl+S）/ 回退基线 / 回退某轮 / 从磁盘刷新 / 保留封版 / hunk 保留与撤回（含"此处及之后"区间语义，按钮挂在差异块头部）；主题经 theme.js 与主应用同步，API base 复用同一 localStorage（同 file:// origin）；头部完整文件路径独占顶行（过长自动换行，次行为基线→当前版本号），操作按钮调矮（12px 紧凑布局）。
- **全文可编辑**：编辑器 ctx 行（未变行）与 add 行（绿行）均改为可编辑 overlay（Prism 高亮层 pre.eh-hl + 透明 textarea 叠加，caret 可见）；del 红块保持只读无行号。全文其余部分编辑不改变 diff 语义，保存时以当前版本全文为底替换被编辑行整体入链（user_edit 版本），EOL 尾随换行按 `current_ends_with_nl` 保真；
- **行内语法高亮**：编辑器页按文件后缀推断语言（与主应用 DIFF_FILE_EXTS 同口径的 LANG_EXTS 表），行文本经 Prism tokenize → encode → Token.stringify 输出已转义 HTML 注入高亮层；未就绪/不支持的语言自动回退纯文本。主应用 messages.js 的 diff-view 高亮此前已存在（V1.1），本轮补齐编辑器侧。
- **结构化行编辑 + 多行选择**（行级 textarea 架构）：回车=光标处拆行（后续行号即时顺延、高亮重绘、光标落新行首）；行首退格=并入上一可编辑行（空行即删除、行号回收）；行尾 Delete=并入下一行；上下方向键在行边界跨行跳转；多行粘贴自动按行拆分；多行选择=点击定锚点 → Shift+点击扩展（可跨多行、可含红块行，整行蓝色高亮），Ctrl+C 复制 / Ctrl+X 剪切 / Ctrl+A（二次按下扩为全文件）/ 直接输入替换 / Backspace·Delete 删除选区（跨行删除连红块行一并移除=接受该删除）/ Esc 取消；full 视图保存算法改为**按行序拼接所有 ctx/add 行当前值**（结构编辑后保存天然正确）。
- **结构化行编辑 + 多行选择**（行级 textarea 架构）：回车=光标处拆行（后续行号即时顺延、高亮重绘、光标落新行首）；行首退格=并入上一可编辑行（空行即删除、行号回收）；行尾 Delete=并入下一行；上下方向键在行边界跨行跳转；多行粘贴自动按行拆分；
- **撤销/重做结构编辑**：拆行/并行/删选区前自动快照行序列（栈深 50），Ctrl+Z 逐级恢复、Ctrl+Y / Ctrl+Shift+Z 重做；新编辑（markDirty）使重做历史失效（与常规编辑器一致）；无结构历史时 Ctrl+Z 放行浏览器默认（撤本行输入）；
- **多行选择三种方式**：① 点击定锚点 → Shift+点击扩展；② **按住左键拖动跨行**（mousedown **preventDefault 接管原生手势**——原生拖选被锚定在单个 textarea 内无法跨行，改为引擎驱动：手动聚焦放光标，同行为手动区间模拟、跨行转入结构化选区，上下方向均可、拖回锚点行自动收起；等宽字体按列宽近似偏移）；③ Ctrl+A 二次按下全文件。单行原生 `::selection` 配成主题深蓝（替代默认反白，明暗统一），多行期间输入内原生反白透明、全部入选行统一深蓝整行。选区操作：Ctrl+C 复制 / Ctrl+X 剪切 / 直接输入替换 / Backspace·Delete 删除（跨行删除连红块行一并移除=接受该删除）/ Esc 取消；
- **工具块文件名单行化**：头部完整路径改单行省略号溢出隐藏（`max-width: min(42vw, 620px)` 视口比例封顶，手机窄屏同样不换行），hover title 查看完整路径、点击复制；
- **拖动手势接管（V2.3 补丁）**：mousedown `preventDefault()` 阻断原生文本选择手势——原生拖选被锚定在起始 textarea 内，跨行永远无法原生产生（往上拖只会持续扩展该行内反白）；改为引擎全托管：手动聚焦+放光标，单行内拖动=手动区间模拟（`::selection` 已配为主题深蓝），跨行转入结构化多行选区（上下方向均可）。
- **选区安全策略**：普通点击任何位置（其他行 / 行号列 / 红块行 / 空白处）都会**立即取消旧的多行选区**（mousedown 即清空，防止"选区残留误按退格删整段"）；进入多行选区时统一收起各行的浏览器原生反白，选区高亮观感一致；
- full 视图保存算法为**按行序拼接所有 ctx/add 行当前值**（结构编辑后保存天然正确）；compact 回退模式仍按"替换 add 行"算法。

**V2.4 追加（2026-09，按用户实测反馈；阶段 3「任务级整体回滚」落地）**：
- **面板批量操作**：新增 `POST /file_diff/keep_all`（全部保留：会话内全部未决变更一次性封版，逐文件复用单文件 keep——锁当前代、以当前内容开新代基线、Total Diff 归零）与 `POST /file_diff/revert_all`（全部撤回：逐文件回退到各自当前代基线并写回磁盘，追加 rollback 版本，历史仍可在编辑器找回）；二者只处理仍有行数变化的文件（hide_clean 快照），单文件失败记入 `skipped` 不影响其余（错误隔离，会话锁 RLock 可重入外层持锁）；面板 footer 二者均带二次确认（防误触）；
- **面板文件名单行化**：列表改用 `baseNameOf()` 只显示文件名末段（完整路径 hover title 可见，点击编辑器头部仍显完整路径），长路径不再截断行宽；
- **顶栏层级修复**：`.topbar` z-index 25→26（原与输入区 `.bottom` 同为 25 且 DOM 靠前，输入框多行时文件变更面板被输入区遮挡）；
- 面板 footer 改两行布局：提示语一行、三个操作按钮（全部保留绿 / 全部撤回橙 / 清理留档红）右对齐一行；
- **修复 422**：批量接口请求模型改用独立的 `SessionOnlyRequest`（仅 session_id，初版误复用含必填 `key` 的 KeepRequest 导致 422）；`api.js` 的 `request()` 对 FastAPI 422 数组型 detail 逐条转可读文本（原直接塞对象显示 `[object Object]`）；新增路由级回归 `test/test_file_history_router.py`（TestClient 锁定只发 `{session_id}` 必须 200，4 用例）；
- **徽标实时同步**：面板数据刷新（refreshPanelData）与顶栏徽标统一走 `refreshBadge(prefetched?)`（复用同一次 /list 响应免二次请求）；编辑器窗口（独立页）内操作后回到主页：window focus / visibilitychange 时同步；keep_all（含 cleanup）/ revert_all 完成回调也即时刷新——红点数字不再滞后；
- **回退空基线删除磁盘文件**：`rollback` 与 `hunk_undo` 写回内容为空文本（= 新建文件的"从未创建"基线）时 `unlink` 删除磁盘文件（返回新增 `disk_removed` 标记），不再留 0 字节空文件；revert_all 结果逐条带 `disk_removed`，前端 toast 提示"含 N 个新建文件已删除"；
- **keep_all 自动清理留档**：封版后历史代已锁定（回退被 409 拒绝），版本链仅剩"编辑器回看"价值——`POST /file_diff/keep_all` 请求模型改为 `KeepAllRequest{session_id, cleanup?=true}`，默认封版完成后顺带 `cleanup_file_histories(clean_only=True)` 清理留档目录（响应新增 `cleaned_count`），历史不再自动累积占磁盘；
- 测试：`test_file_history.py` 新增 keep_all 批量封版 / revert_all 批量回退 / 错误隔离 / 空基线删文件 / 混合场景 / cleanup 留档 6 用例（累计 32 个）；路由套件 4 用例。

**V2.5 追加（2026-09，按用户实测反馈）**：
- **差异块导航**：顶栏操作栏新增固定「↑ 上一块 / ↓ 下一块」按钮（`eh-hunk-nav`，关闭按钮左侧）——初版把按钮放进 hunk 头并给块头加 sticky 钉顶，实测同一滚动容器内多个 sticky 块头互相叠压显示错乱、钉住态 rect 不反映真实文档位置导致跳转只挪一行；V2.5 重构为固定顶栏 + `jumpHunk(dir)` **滚动位置锚定**：以滚动容器顶 32px 锚定带内命中的块头为"当前块"（带内没有取容器上方最近块头，上方没有返回 -1 落到头/尾块），跳到相邻块头并把其滚到容器顶下 8px（正好落回锚定带，可连续点击逐块推进）；纵向只调 `scrollTop` 不经 `scrollIntoView`（避免横向滚动位置被拉回最左）；跳转后目标块头 `is-flash` 900ms 高亮辅助定位，到达头/尾时 toast 提示。紧凑视图（truncated）同样适用，无差异块时 toast「没有可跳转的差异块」；
- **hunk 头恢复普通文档流**：撤销 sticky 钉顶（多块叠压问题根源），块头上的保留/撤回按钮维持原有对应位置不变；
- **面板避让问题导航条**：顶栏展开面板 `right: 12px → 40px`——右侧问题导航条 qnav（`right:14px`、轨道虚线最宽 20px，最左缘约距右 38px）z-index 30 高于顶栏 26，空间重叠时导航条会画在面板上；面板右缘外移至距主区右缘约 56px、与轨道留 ~18px 间隙（移动端 qnav 隐藏，媒体查询内 `right:8px` 覆盖不变）；
- **现行移动端布局**：问题导航在窄屏改为顶栏按钮点开列表；文件变更面板在窄主区内左右各留 12px，不再沿用桌面端的右侧偏移。
- **编辑器页主题切换**：顶栏新增下拉（跟随系统/浅色/深色），复用 `js/theme.js` ThemeManager（同一 `ytools-theme-preference` 偏好、`themechange` 事件、system 跟随 prefers-color-scheme）；页面 `<html data-theme="light">` 初值由 theme.js 首绘前按偏好覆盖，消除"编辑器页只有深色"的不可切换问题。

**V2.6 追加（2026-10，按用户实测反馈）**：
- **高亮与聊天代码块统一**：此前编辑器高亮层 `pre.eh-hl.language-x` 未被 `_prism.scss` 的 `language-palette` mixin 覆盖，回退到 GitHub 基线配色（红关键字/绿变量/紫函数），与聊天代码块的 VS Code Dark+/Light+ 不一致；现 mixin 新增 `.eh-table.language-x` 选择器，编辑器表格根挂整文件语言类、全表继承同一套变量，一次覆盖 ctx/add/del 全部行；
- **删除行行内高亮**：del 红块此前纯文本（仅红字+删除线），现同样走 Prism tokenize→encode→stringify 渲染（已转义无 XSS），失败逐行回退纯文本；删除线继承到 token span，选中/复制逻辑不变（del 行只读，文本以 row.text 为准）；
- **布局微调**：增删行底色减淡（alpha .16→.07）+ 左侧 3px 色条（VS Code 式）；行号列加右分隔线；ctx 行悬停微亮；代码字号 12.5px→13px；顶栏按钮按 [保存][回退/刷新/保留][主题][块导航][关闭] 分组留白，回退按钮悬停红色警示；块头左内边距 0→12px。注意块头仍保持普通文档流（V2.5 教训：sticky 多块叠压错乱）。

**V2.7 追加（2026-10-27，按用户实测反馈）**：
- **面板后缀筛选（V2.7 初版单选，2026-10-27 当日按反馈改为多选）**：footer 操作行左侧新增筛选按钮（`#fileChangesFilterBtn`，`margin-right:auto` 把三个批量按钮顶到右侧）——点击上弹下拉菜单（`#fileChangesFilterMenu`，面板底部空间不足故向上弹出），选项从当前列表现算（`collectFileExts`：各后缀个数，字母序 + “(无后缀)”沉底，另有“全部后缀”），点选即切换该后缀的选中态（打 ✓，`menuitemcheckbox` + `aria-checked`），菜单保持打开可连续多选，“全部后缀”清空并关闭；按钮文案分级（0 项“全部后缀”/ 1~2 项列出如 `py, md` / 3 项以上“已选 N 项”），筛选中加 `is-active` 高亮。纯前端过滤（`matchExtFilter`，直接重渲染 `panelFiles` 缓存，不发请求）；保留/撤回/清理后数据变化：消失的已选项剔除、剩余项保持（全消失才回到全部）；点菜单外部收起；Esc 三级处理（关菜单 → 回到全部 → 放行关面板）。菜单视口钳制（选项多时实测自然高度：上方放不下且下方更大则翻转向下开，空间不足限高内部滚动，选中项滚入可见；resize / visualViewport / 侧栏拖动后 rAF 节流重算，CSS 另以 `min(240px, 100vh-16px)` 兜底菜单永不超视口高；渲染顺序必须是先挂列表行后钳制——先钳制会量到清空列表时的按钮高位，多次点选必现底部溢出，另复验跳过时必须恢复测量解除的限高，回归见同文件后两个用例）。窄屏/触屏（安卓）：菜单限高 `40vh`、宽不顶出面板（`min(230px, 100vw-60px)`），`pointer:coarse` 下选项触摸目标放大；另给 DOM 初始化加 `domInitDone` 防重入（脚本重复执行不再导致事件翻倍）。前端回归 `H5/test_h5/file_history_filter.test.js` 10 用例。

**V2.8 追加（2026-11-28，按用户要求）**：
- **轮次汇总 diff（只读）**：新增 `GET /file_diff/rounds_touched`（各轮触碰摘要，只读 meta）与 `GET /file_diff/round_diff?round=N`（第 N 轮每文件一段净 diff：起点=round<N 最新版/v0 基线，终点=round==N 最新非基线版；与 rollback to_round 同口径）。每轮底部（用量行/直播容器之后）内联常驻可折叠汇总块（VSCode 风格 `details.round-diff-inline`，永不折叠，默认收起只显示“N 个文件 · M 次修改”，展开懒加载内容并复用 `App.messageDiff.buildDiffView` 多文件形态，无任何写操作；展开态跨窗口重建记忆，直播追加工具时展开中的块自动刷新；块头统一只写“文件变更”不带轮号：后端轮号与导航问序号是两套体系（自动恢复等内部轮计入轮号但不进导航，引导轮一轮占多个导航号），显示任一数字都会与另一边对不上；块紧贴本轮用量行、远离下轮提问）。用户消息操作栏「改动」按钮（`msg-user-diff-btn`，无改动的轮次隐藏）点击滚动定位到轮底块并展开；块不存在时回退只读 modal。缓存事件驱动（会话切换 + FileHistorySync 脏标记 + 工具结果防抖），与徽标同节流。汇总块是派生视图：历史滚动尾部恢复（`rememberTail`/`restoreTail`）与分页重绘的实时节点暂存一律排除它（由 roundDiff 按轮次重建/重摆，尾部搬动后显式 `syncBlocks`），否则会被当成实时尾部拖到底部并与重建块重复；同轮重复块在同步时只留首个；历史渲染收尾（renderRecords/renderOlderBatch 末尾）各补一次同步——逐气泡同步只覆盖到上一个用户节点，末轮块会卡在轮中，回灌段在离屏 fragment 里构建时同步看不到新节点，不补则滚动后缺块直到下次触发器。
- **轮次汇总保留/撤销（写操作）**：展开内容顶部整轮工具条（保留整轮/撤销整轮）+ 每个文件头保留/撤销按钮（VSCode 式）。保留调 `/file_diff/keep` 封版锁定当前代；撤销调 `/file_diff/rollback` 回到本轮起点版本（`to_version=from_v`，本轮新建的文件恢复为未创建、磁盘文件删除；无起点版本时禁用）。所有操作先过 `fhConfirmModal` 二次确认（说明不可逆），取消则不发请求；整轮按顺序逐个调用，部分失败逐个提示、成功者照常隐藏。已确认文件本地隐藏不再显示（localStorage 按会话+轮次持久化，轮内新增改动则重置重审；undo 自身追加的版本通过精确计数豁免，不会把刚确认的文件翻出来）；整轮处理完撤掉汇总栏并隐藏「改动」按钮。操作后联动刷新徽标/触碰缓存并广播跨窗口；弹窗与内联块共用同一套渲染与状态。
- **终端外部写入自动补记**：`run_command/poll/stop` 观察到完成态即调 `resync_external_changes` 扫描已跟踪文件（stat 快筛 + 字节解码内容比对，换行翻转也视为改动），变化者补记 `role=external, source=terminal_resync` 版本；轮次归因按文件 mtime 落在已落盘轮次 `[开始,结束]` 区间归位（历史分叉归位），live 期间新改动归执行器注入的当前轮（原地重发注入目标轮），删除/未知归 live；补记成功随 `tool_return.file_history_touched` 通知前端刷新徽标与「改动」按钮。新建文件仍在首次工具触碰时入链（终端新建文件不自动入链）。

**V2.9 追加（2026-11-30，轮次汇总性能优化）**：
- **轮次索引 `rounds.json`**：每会话 `{complete, by_key:{key:{round:changes}}}`，随 `_save_meta` 经 `_refresh_index` 增量维护（删链同步清理）；老会话首次读写时全量重建一次。`rounds_touched`/`round_diff` 只读索引定位文件，不再每请求扫描全部 meta（364 文件会话：rounds_touched 0.26s→8ms）。
- **`round_diff` 内存结果缓存**（上限 30 条，单 worker 有效）：key=(会话根目录, 轮次)，命中条件=触碰数一致 + 触碰 meta 最大 mtime 一致；任何写入/导入覆盖/删链/手动改盘都会失配重算（mtime 是跨进程真相；key 含根目录，不同数据目录永不串扰）。重复展开/多窗口秒开（实测 3.4s→10ms）。
- **`_diff_stats` 去 O(L²)**：截断预算改增量累计（原每行全量 `sum(parts)`，长 diff 分钟级）；计数走完全部行，截断不再少计 +N/-M（与工具路径 `build_file_diff` 同语义）。
- **前端**：diff 行超 2000 字符跳过 Prism 高亮（防压缩单行正则灾难回溯卡死主线程，回退纯文本）；`updateInlineBlocks` 改单遍实现（一次子节点扫描 + 一次块查询分组，原每轮一次子树扫描，活跃轮 1.5s 节奏下拖慢主线程）；`round_diff` 请求超 2s 打 console.warn（区分请求慢/渲染慢，便于定位）。

**V2.9.1 追加（2026-12-03，轮次汇总净变化口径 + 缓存指纹修正）**：
- **问题**：一轮内模型新建中间/测试文件后又删除，展开汇总时加载慢、且"加载前显示 N 个文件·M 次修改、加载后只剩 K 个"数字跳变。根因：①加载前头部数字来自触碰索引（含"新建又删除"的净零临时文件），加载后来自实际 diff 条目，两套口径不一致；②缓存指纹用"触碰 meta 最大 mtime"，而终端命令后的外部补记扫描（`disk_stat` 触碰）只刷 mtime 不改版本内容，导致缓存频繁误失效、整轮重算。
- **净效果判定**（`_round_net_effect`，仅看轮初/轮末版本，不读快照）：`transient`（本轮新建又删除，轮初轮末都不存在）→ 从 `rounds_touched` 与 `round_diff` 双双剔除；`unchanged`（本轮前已存在、改完又改回）→ 保留条目标 unchanged（沿用 V2.9 契约）；`changed` → 读快照算 diff。索引与 diff 共用同一判定，保证"加载前头部文件数 == 加载后文件数"。
- **`rounds.json` 口径版本号**（`_ROUNDS_INDEX_VERSION=2`）：旧口径索引（含临时文件）首次读取判失效，全量重建一次，老会话零手动迁移。
- **`round_diff` unchanged 快速通道**：改回型文件仅凭版本哈希+存在状态判定，不读快照、不跑 difflib。
- **缓存指纹改内容基**（`_round_versions_fingerprint`）：只取每文件 轮初版本+本轮末版本 的 `(key, hash, exists)` 三元组计算指纹——disk_stat 触碰不再误失效（实测 after_disk_touch 从整轮秒级重算降到毫秒级命中）；真实版本追加/导入覆盖/删链改变版本集合仍必失配重算（安全方向）。`round_diff` 内 meta 加载与指纹计算合并为单趟，不再二次读盘。

阶段 3 预留：词级 diff（VS Code 行内字符级高亮）/ 双栏对比视图 / 快照文本文件的原子写入（当前 JSON 元数据原子替换，但文本快照仍直接写目标文件）/ 删除文件（delete_file）入链。任务级整体回滚（会话全部文件一次性 Revert）已于 V2.4 以 `revert_all` 落地；编辑器行内 Prism 语法高亮已于 V2.3 落地（见上）；external 快照自动探测已于 V2.8 以终端 resync 落地（已跟踪文件自动补记；手动“从磁盘刷新”保留）。

**V2.9.2 追加（2026-12-04，轮底汇总“有概率卡加载中”三竞态）**：

现象：展开轮底「文件变更」后长期停在「加载中…」，刷新或其它操作偶发恢复。根因均在前端 `round_diff.ts` 的 `ensureLoaded`，与后端无关（接口仅 `asyncio.to_thread` 转调，无锁）：

1. **结果被丢弃且无重试**：请求在途时块被历史重绘/分页去重重建（`updateInlineBlocks` 会新建块），旧回调发现 `!block.isConnected || data-round 不匹配` 直接 `return`——数据既没落缓存、新块也没触发加载，于是永久占位。修复：**先落缓存再判归属**，并用 `findBlock(round)` 找当前块渲染（替身块也能收到结果）；块已折叠则只刷头，展开时命中缓存。
2. **缓存就绪仍卡占位**：缓存命中分支只判 `body.children.length`，而占位态本身就是一个子节点，于是跳过重建，缓存永远渲染不出来。修复：新增 `bodyHasContent`（存在且不含 `.round-diff-state`），占位/空态一律重建。
3. **同步抛错卡死守卫**：`client.fileRoundDiff()` 若同步抛错（非 Promise reject），`loadInflight[key]` 永不复位，后续全部 `early-return`。修复：`try/catch` + 非 Promise 兜底，均释放守卫并显错；另加 `loadStartedAt` 35s 安全阀（api 层已 30s 熔断，正常必 settle），超时强制释放并 `console.warn` 便于定位。渲染侧统一走 `safeRenderBody`，渲染异常降级为错误态+重试，不留半截 DOM。
4. **失败分支优先用缓存**：若并发请求已成功写入缓存，错误回调不再覆盖为「加载失败」，直接渲染缓存。

回归：`H5/test_h5/round_diff_race.test.js` 3 项（块重建丢结果 / 缓存就绪占位 / 同步抛错重试恢复）。注意测试写法：jsdom 中给 `<details>` 设 `open` 会自动派发一次 `toggle`，手动再 dispatch 会造成同块两次请求，故用“重试前一律抛错”的开关保证断言稳定。

**V2.9.3 追加（2026-12-08，插入重编号致末轮汇总卡加载中 + 同轮重复块渲染错位）**：

现象：最后一轮展开后概率性永久「加载中…」，多次操作后恢复；末轮最明显。根因（前端，与后端无关）：回答轮插入时 `chat.ts` 对全部 `[data-round]` 节点整体 +1（含汇总块），但块的 toggle 闭包轮号还是旧的——展开重编后的块会请求旧轮号，结果渲染到错轮或无处可去；末轮每次插入都被平移故最明显。另有一路：窗口恢复偶发同轮重复块时旧代码只渲染 `findBlock` 首个，落在折叠替身块上则用户眼前的块永不渲染。

修复（`H5/src/app/round_diff.ts` + `chat.ts` 插入钩子）：①插入手术后调新增 `App.roundDiff.resetForRenumber(N)`：缓存世代 +1（旧世代飞行响应直接丢弃，不落缓存不渲染）、清 diff 缓存/守卫/触碰/渲染记忆、确认态与展开记忆随轮平移（`doneMem`/`openChoices` 按新轮号保留，不丢失）、移除全部旧块并拉新触碰重建；②成功/失败回调改走 `collectRoundBlocks`（发起块优先，同轮展开块一并渲染/显错）。删除走整段重载、原地重发不平移轮号，均不受影响；插入发送失败同样走重载兜底。

回归：`H5/test_h5/round_diff_race.test.js` +2 项（重复块渲染/显错落到展开块），新增 `H5/test_h5/round_diff_renumber.test.js` 4 项（旧块清除与新编号重建 / 旧世代响应丢弃 / 确认态平移 / 展开记忆平移与恢复）。

**V2.9.4 追加（2026-12-11，单轮汇总间歇性加载慢：锁外计算 + 单遍定位 + 大 diff 渲染降级）**：

现象：少量改动的轮次有时展开也很慢。实测无竞争小轮仅 26-90ms（difflib/快照/锁竞争单项均非主因），慢只发生在任务运行时——旧 `round_diff` 全程持有跨进程会话锁做 IO+difflib，与模型写链双向互堵。

修复（`memory/file_history.py`）：①锁内只做轻量读（索引+meta+指纹+查缓存），快照读取与 difflib 移出锁（快照不可变，锁外读与锁内定位一致）；②存入缓存前二次验证指纹，计算期间有新写入则放弃存储（防旧结果覆盖新缓存，安全方向）；③新增 `_round_span` 单遍定位起止版本（原指纹+diff 各扫 2 遍 versions，现每文件 1 遍），`_round_file_diff` 拆为定位+`_round_file_entry` 计算；④清理历史重复定义的 `_round_net_effect`/`_version_exists`（逻辑等价，留一份）。

前端（`H5/src/app/message_diff.ts`）：单文件 diff 超 1000 行整块跳过 Prism（逐行高亮在千行级卡主线程；行号/增删着色不变，与既有 2000 字符单行守卫互补）。

回归：`test/test_file_history.py` +3 项（span 单遍等价 / 拆分等价 / 写后不污染缓存），`H5/test_h5/message_diff.test.js` +1 项（超千行零 Prism 调用、行数着色正确）。

**V2.9.5 追加（2026-12-11，展开前后统计不一致 + 刷新后首次展开空白）**：

现象（录屏复现）：①展开前头部“N 个文件·M 次修改”与展开后文件数对不上；②刷新后第一次点击展开空白/无内容，多次点击才显示。

根因 1（后端，与口径无关）：`_round_file_diff` 在快照缺失/损坏/校验失败时 `return None` 静默丢条目，而 `rounds_touched` 计数含该文件 → 展开后文件数 < 展开前。同理索引脏（索引记了触碰但 meta 无本轮版本）也被静默跳过。修复：缺失改返回 `diff_skipped="missing"` 占位条目（+0/-0，不影响行数求和），前端显“快照缺失，无法显示 diff”；transient 仍剔除（索引端已剔除，口径一致）。

根因 2（前端，刷新恢复竞态）：`ensureLoaded` 无会话守卫，刷新恢复期 `state.sessionId` 为空时请求打到空会话 → 后端返回空结果 → 前端缓存并渲染“本轮无文件改动”；用户收起重展时缓存失配才重新请求，看起来像“多次点击才显示”。修复：`ensureLoaded` 在空会话时不发请求、显“会话加载中…”，会话就绪后块重建/重展时正常加载；且空会话不占单飞守卫、不污染缓存。

回归：`test/test_file_history.py` +2 项（快照缺失占位 / 索引脏占位），`H5/test_h5/round_diff_race.test.js` +1 项（空会话零请求、就绪后正常），`H5/test_h5/message_diff.test.js` +1 项（missing 文案）。

**V2.9.6 追加（2026-12-11，历史回放打标串改汇总块轮号致闭包/属性分裂）**：

现象（录屏四步复现）：刷新后某轮块折叠时显示别轮计数（如 data-round=3 的块显示“1个文件·3次修改”是对的，但点开后变“9个文件·15次修改”+ 永久转圈；切窗口回来显示别轮内容；折叠重展才正常）。

根因（前端）：`messages_history.ts` 的 `renderRecords/doRenderBatch` 在渲染一条记录后，把期间新增的**全部**子节点打上该记录轮号；而 `renderOneRecord` 期间用户气泡挂载会触发 `roundDiff.syncBlocks()` 建汇总块 → 刚建的块（data-round=2、闭包=2）被改成 data-round=3，闭包还是 2。后果连锁：①点击时 toggle 闭包 paintHead 显示第 2 轮 touched；②请求 round=2 成功后 `collectRoundBlocks` 按 data-round=2 找不到块（块属性是 3）→ 不渲染 → 永久转圈；③切窗口触发 `updateInlineBlocks` 按 data-round=3 重刷 → 显示第 3 轮内容。

修复：①打标循环跳过 `.round-diff-inline`（派生视图自带轮号，与 repaint 派生头排除同口径）；②双保险：`buildBlock` 记录 `_roundDiffRound` 闭包镜像，`updateInlineBlocks` 复用块时比对，不一致直接重建（新闭包与属性一致）。

回归：`H5/test_h5/round_diff_inline.test.js` +2 项（分裂块自愈重建且请求正确轮号 / 打标跳过源码约定）。

## 10. 多文件补丁展示与失败回执（2026-10-23）

复核了更新时间为 17:02:34 的项目会话及当下实现，确认 `apply_patch` 缺少可视 diff、标题文件标签、逐文件增删行数和醒目的回滚失败提示；另修复 unified diff 中以 `++` / `--` 开头的源码行被误认为文件头，导致统计和显示错误。

### 10.1 传输与预算

补丁在全部提交前生成逐文件 diff。沿用 `_file_diff → SSE/JSONL file_diff` 的既有通道，批量形态为对象，不新增平行的 `file_diffs` 字段：

```json
{
  "file_count": 2,
  "lines_added": 3,
  "lines_removed": 1,
  "stats_complete": true,
  "diff_truncated": false,
  "files": [
    {"path": "/project/a.py", "display_path": "/project/a.py", "action": "update", "old_exists": true, "new_exists": true,
     "diff": "...", "lines_added": 1, "lines_removed": 1, "diff_truncated": false, "diff_skipped": "", "history_recorded": true},
    {"path": "/project/b.py", "action": "add", "diff": "...", "lines_added": 2, "lines_removed": 0}
  ]
}
```

- 仍受单文件 256 Ki 字符的比较上限与 20000 字符的展示上限约束；补丁全批 diff 文本最多 60000 字符，按完整行截断。
- 文本截断时完整统计仍保留；大文件跳过比较时逐文件行数为 `null`，批量 `stats_complete=false`，汇总只包含可统计文件。界面明确显示“部分统计/统计不可用”，不能把它读作 0 行修改。
- 模型结果保留精简的 `files[]`：路径、操作、提交状态、增删行数、hash 和版本记录结果；不含原文、最终全文或完整 diff。两种模型结果格式化入口都剥离 `_file_diff/_file_history`。
- `record_result` 将逐文件的 `history_recorded/history_reason` 同时回填模型结果和批量展示数据。正常主流、附接回放、子任务和历史解析沿用原字段透传。

### 10.2 页面

工具标题：单文件显示完整路径，多文件显示“N 个文件”和汇总 `+N/-M`；悬停/复制可取各文件路径。结果区按文件显示新建、修改、删除和行数，默认折叠；展开该文件才生成 diff DOM 和 Prism 高亮。路径与源码按文本或转义后的 Prism 结果插入，兼容深色、浅色与窄屏。

旧 JSONL 的单文件 `file_diff` 和无 diff 结果仍可显示；不会从不完整的历史补丁参数猜测出完整已应用差异。

### 10.3 提交失败

`files[]` 覆盖已提交、失败和未执行的文件，状态分别为 `applied / rolled_back / rollback_failed / commit_failed / not_applied`。失败返回不附成功 diff 或 `_file_history`，避免把未确认内容写入回退版本链。

回滚失败、写后版本不可确认，或失败操作已改变磁盘时，逐文件和顶层设置 `needs_attention=true`，`rollback_complete=false`。模型与界面都提示先重新读取并核对这些文件；不盲重试旧补丁，不覆盖无法确认的外部修改。成功回滚的条目不保留误导性的写后 hash。

这仍是逐文件提交和尽力回滚，不承诺跨文件或进程崩溃原子事务。

### 10.4 验证入口

```powershell
python -B -m pytest test/test_context_patch.py test/test_file_diff.py test/test_file_history_result.py -q
npm.cmd test --prefix H5
node H5/test_browser/patch_diff_fixture.cjs
```

验证页使用模拟结果驱动实际 SSE 管线、历史解析、子任务卡片与样式，不修改真实会话或文件。补丁执行、编码、版本与回滚故障由临时目录单测覆盖。

实施验证记录：前端全量 733 项通过；Windows 后端全量 2030 项通过、11 项跳过，最终相关专项另行复核；Linux/WSL 的补丁、diff、版本结果专项 40 项通过。浏览器已核对实时、历史与子任务三条入口、逐文件展开与 Prism 高亮、回滚提示和深浅主题，无控制台错误。

`read_file` 现已在读取前检查 64 MiB 上限，并在读取时再次限制字节数；模型调用链中的返回字符预算还会随当前模型窗口收紧。

## 11. 全局文件历史库（2026-12-08）：删除会话不影响编辑页

背景：版本链原来只存会话目录（`files/file_diffs/`），删会话即删链；编辑页
`editor.html?session_id=...` 强依赖会话存活。本节把"整文件 diff 编辑"能力解耦为
跨会话全局库：删单个会话后，仍可在文件编辑页面（全部文件）查看/回退 diff。

### 11.1 存储与寻址

- 保留字 `session_id=file_global`（`memory/file_history.GLOBAL_HISTORY_ID`）寻址全局库，
  复用全部读写链路（`_root_dir` 分支），会话链零改动。
- 全局根：账号模式 `history_files/users/<uid>/file_history/`（用户级隔离），
  离线模式 `history_files/file_history/`。账号注销整目录删除，全局库同去。
- 防冲突两道：已登记的真实会话优先（`_session_registered` 守卫）；导入保留字 ID
  强制改名（`_resolve_import_target`）。新建会话 ID 永不取保留字。

### 11.2 双写与删除迁移

- `record_change` 双写：会话链（不变）+ 全局链（`round=0`，真实来源记
  `source_session`/`source_round`）。镜像失败只告警，不影响主写与模型调用。
- 删除会话前 `migrate_session_to_global` 把缺失版本并入全局库（按内容 hash 去重，
  已双写的跳过；代边界展平，保留原时间戳/来源/角色；配额仍 enforce）。
  迁移失败不阻塞删除，结果进 `file_migration` 摘要。
- 上线前老链不回填：只从新版本开始积累 + 删除时迁移。全局链不设 512 版本上限
  （快照按内容去重、列表读索引），配额与单文件上限不变。
- 会话内编辑器操作（保存/回退/撤回/保留）只写会话链；全局链下次写入时经
  external 探测自愈（反之亦然）。`round_diff`/`rounds_touched` 仍只走会话链。

### 11.3 前端

- 文件变更面板加"本会话/全部文件"页签（偏好落盘 `ytools-fh-scope`），全部文件页签
  隐藏批量保留/撤回/清理（会话工作流概念；清理会删归档，与"保留"相悖）。
- 编辑页 `?session_id=file_global` 即全局模式：标题挂"全部文件"徽标；版本 round
  全 0 → 轮次回退下拉自动隐藏；回退到基线/保存/撤回/保留照常可用。
- 删除确认弹窗：被删会话确有文件改动时追加"文件版本将同步到全局库，可在文件
  编辑页面查看 diff（含 N 个文件数）"；无改动/查询失败保持原文案。

### 11.4 验证入口

```powershell
python -B -m pytest test/test_file_history_global.py test/test_file_history.py test/test_chat_share.py -q
npm.cmd test --prefix H5
```
