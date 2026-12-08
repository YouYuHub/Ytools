# 内置工具使用简表

只调用当前请求 `tools` 中的工具。参数须为完整 JSON 对象；可选参数通常省略即可。布尔值用 `true/false`，行号用整数，时间用有限数字。参数错误会指出字段，修正后重试。

| 任务 | 工具与用法 |
|---|---|
| 维护计划 | `todo_write(todos)` 提交完整列表，最多 20 项；步骤含 `content/status`，`id` 可省略，返回后保持稳定。`[]` 清空 |
| 缺少信息或需要确认 | `ask_user(questions)` 提出 1–5 题；可给 `options`（0–6 项，空数组=纯自由输入）、`multiple`。调用后等待用户回答，同轮其他工具不执行。选项只给实质性候选，不要加“补充说明”“自由回答”这类占位选项（每题本来就有自定义输入框）。用户可留空提交（回传“（未回答）”）、多选可 0 选；弹窗底部固定提供可选「补充说明」输入框，非空时随回答以「【补充说明】」段落发送（纯空白/零宽字符忽略，模型无需感知该机制）；弹窗底部还可粘贴图片或添加图片/音视频/文档附件，随回答一起发送（与主输入框附件同规则：媒体最多 6 个、文档最多 10 个/10MB，相同文件按内容哈希自动去重）；关闭未提交时作答按题目存草稿（内存级，刷新清空），重开恢复，确认发送后丢弃；非法参数展示前拦截且不在历史里留卡片 |
| 独立子任务 | `sub_agent(task, agent_id?, todo?)` 写全目标、绝对路径、事实、约束和所需证据；同轮子任务并发，父模型收到最终报告与尾部 `sub_agent_id` 脚注。传 `agent_id` 可接续该子智能体上次状态继续（`task` 写增量目标；`todo` 不传沿用上次计划、传入则替换；同批重复接续同一 `agent_id` 会被拒绝） |
| 列出子智能体 | `sub_agent_list()` 无参数，列出当前会话可接续的子智能体（id/状态/轮次/更新时间/任务首行/计划进度）；随 `sub_agent` 自动启用。脚注 id 被压缩丢失后用它找回 |
| 新建文本 | `write_file(path, content, mode="create")`；目标已存在时报错，自动创建父目录 |
| 覆盖或追加 | `write_file(..., mode="overwrite"/"append")`；**mode 必传**（不传报 `INVALID_ARGUMENTS` 且文件不修改），已有文件可带 `expected_hash` |
| 修改局部 | `edit_file(path, old_string, new_string)`；多处用 `edits`，不要混用。出现多处匹配时加长原文，或明确 `replace_all=true` |
| 多文件修改 | `apply_patch(patch)`，需在工具配置中启用；支持 Add/Update/Delete File，最多 20 个文件。先读原文，提供唯一上下文；结果含逐文件统计，失败检查 `files/rollback_complete`，`needs_attention` 文件须先重读核对 |
| 读取文本 | `read_file(path, start_line=1, limit=200)`；按 `next_start_line` 续读。长行续读保留原 `start_line`，传 `char_offset=next_char_offset` |
| 查文件路径 | `list_files(pattern="*", dir_path?)`；如 `*.py`、`src/**/*.py`，不读文件内容；随 `search_files` 一起启用 |
| 跨文件搜内容 | `search_files(pattern, dir_path?)`；默认普通文本，正则设 `is_regex=true`。`file_pattern` 筛选文件名或相对路径 glob |
| 读取文档 | `read_document(filename)` 默认自动选择。`text` 用 `offset/limit`；`table` 用 `next_row/next_sheet`；PDF 选页同时给 `page_start/page_count` |
| 查看媒体 | `read_media(references)`，每条回复一次、最多 5 个来源；可用 `media://`、本地路径、HTTP(S) 直链，检查 `loaded/skipped` |
| 执行命令 | `run_command(command, work_dir?)` 默认每次新 shell、短等 5000ms（交互式 1000ms）；未结束返回 `job_id`。语法须匹配 shell。传 `session_id="名"` 复用同一常驻 shell（保住 cwd/环境变量/REPL 状态），不传=每次新建。PowerShell 引号转义用双写（单引号串 `''` / 双引号串 `""`）或反引号，勿用 C 风格 `\'`/`\"`；工具会对含此类转义的命令做解析预检，能安全修复则自动改双写后执行，修不好在执行前拒绝；向原生程序传含双引号的参数会额外告警（WinPS 传参不转义内嵌引号，参数可能分裂/篡改，建议改文件传参）。`python -c`/`node -e` 内联代码的引号嵌套（`\"`/`""`/反引号/单引号含双引号）、`$` 展开等会自动改写为临时脚本并还原转义，直接写即可，无需手写临时文件 |
| 继续查看 | `poll_command(job_id)` 自动续取新增输出。`status=running` 或 `has_more=true` 时继续查询；`completion=awaiting_input` 表示在等输入；footer 带 `elapsed_ms`/`cwd` |
| 连续输入 | `run_command(..., interactive=true)`；需 TTY 的 REPL 加 `tty=true`。用 `write_stdin(job_id, chars="内容\n")` 输入并续取输出；控制键用 `key`（ctrl+c/enter/方向键等）；管道读取至 EOF 的程序再传 `eof=true` |
| 独立服务 | `run_command(..., background=true)`，不受前台总超时/任务结束回收；`poll_command(job_id)` 查看，`stop_command(job_id)` 停止（`graceful=true` 先软中断再杀树） |
| 任务总览 | `list_jobs(active_only?)` 列出当前会话后台/交互任务（job_id、状态、耗时、目录） |

## 常见续读与限制

- 文件路径相对于会话工作目录；旧编码文本显式给 `encoding`。`read_file.content_hash` 是全文指纹（行尾归一化，LF/CRLF 差异不触发），可传给编辑或覆盖工具；`eol_style` 报告文件换行风格。
- 修改结果的 `history_recorded` 表示是否已记录回退版本；`false` 时检查 `history_reason`，不代表文件写入失败。快照每端最多 64 MiB（UTF-8），超过 256 Ki 字符时压缩保存；会话快照配额 256 MiB，自动记录每文件最多 512 版本。配额满时保留旧版本并明确报告。
- 文件读取、编辑及写入结果上限为 64 MiB；单次写入/替换文本最多 2 Mi 字符，批量编辑文本合计最多 4 Mi 字符。批量替换按顺序执行，任一项失败不提交。
- 补丁单文件最多 8 MiB / 20 万行，修改前后内容合计最多 64 MiB。先校验全部文件，再逐文件提交；跨文件不是操作系统级事务。提交失败会尝试回滚，外部并发修改导致回滚不完整时会明确报告，不能直接重试旧补丁。不支持 Move 和模糊匹配。
- 补丁 `files[]` 含逐文件增删行数与版本记录结果；行数 `null` 表示大文件未统计，不是没有修改。完整差异只供页面展示；失败时先核对 `needs_attention=true` 的文件。
- 搜索默认深度 6、单文件 2 MiB、候选 3000 个、扫描 10 秒。正则单行还有执行预算。`scan_complete=false` 或 `truncated=true` 时先缩小范围或续查；不能判定目标不存在。
- 文件枚举与内容搜索用相同查询加 `cursor=next_cursor` 续读；游标保存 5 分钟，已扫描文件/目录改变或服务进程重启后重新查询。搜索默认按需扫描，`scan_pending=true` 表示尚待续扫，`total_matches` 仅为已扫描计数；末页可能无命中。需要完整计数时设 `count_total=true`，仍检查 `total_matches_exact/scan_complete`。
- 搜索和枚举可设 `respect_gitignore=true`，读取搜索根及下级 `.gitignore`，不读取祖先、全局 Git 配置；默认不读取。忽略规则不能重新包含已被默认排除的路径。相对路径 glob 从 `dir_path` 起算，`**/` 可以匹配零层或多层目录。
- 默认跳过隐藏、依赖、构建目录及 `history_files/tmp/vendor`。直接指定目标目录，或显式 `no_default_excludes=true`；`exclude_dirs=[]` 不关闭默认排除。
- 文本行号从 1 开始，文档字符偏移从 0 开始，PDF 页码从 1 开始。表格 `header_row=0` 表示无表头；PDF 选页失败会直接报错。
- 本地文档文本/表格解析最多 10 MiB；原生读取使用配置中的原生文档配额，硬上限 64 MiB，需当前模型支持该格式。
- 原生文档只发送到下一次模型请求。视频旧画面会回收，回看需重读。本地/会话视频按返回的 `video.read.end` 续读；网络 URL 不接受时间区间。
- 命令生命上限（`timeout_seconds`）默认 120 秒、允许 1–1800 秒：前台阻塞调用与短等任务（含交互式）都受它约束，超时终止进程树；预算包括预处理和启动，进程回收可能额外耗时。后台任务与常驻会话不使用此超时，停止聊天后仍保留后台任务。
- 终端默认自动续读，无新增输出时最多等 1 秒；`wait_seconds=0–120` 可调。`cursor=""` 重读，传 `next_cursor` 可指定位置，之后继续自动续读；`tail_lines=1–200` 只预览尾部、不推进位置，与 cursor 互斥但可配 `wait_seconds`（边等边看尾部）与 `encoding`。乱码可设 `encoding`，后续沿用，空字符串恢复自动识别。完整日志见 `output_path`。tty 输出默认剥离 ANSI，`raw=true` 保留原始控制码。
- 常驻会话（`session_id`）跨调用保持 cwd/环境变量/REPL import 状态；cmd/PS 自动用结束标记取退出码（for 循环/多行命令不加标记、无单一退出码）。`env={名:值}` 仅本次调用生效、不污染宿主。会话空闲 30 分钟自动回收，`stop_command(job_id)` 可手动关闭。
- cmd 百分号自动规范化（批处理执行层）：FOR 循环变量按交互式单 `%` 写（`for /d %d in (*) do @echo %d`、修饰符 `%~nd`），工具自动转批处理双写 `%%d`/`%%~nd`（含嵌套/多行块）；字面量百分号写单个 `%`（`echo 100%`、`echo 50% off`），工具自动双写防批处理吞字符。`%VAR%` 环境变量、`%1` 批参数、已双写的 `%%` 均不受影响。常驻会话是交互式控制台，FOR 变量用单 `%`（工具会把误写的 `%%d` 降为 `%d`）。
- 交互模式默认短等 1000ms，与后台互斥。输入仅限当前任务/代理，ask 权限模式下发送输入须审批；空输入只读取。`write_stdin` 原样发送（编码跟随会话终端实际代码页：powershell 会话 UTF-8，cmd 会话为系统地区传统代码页如 GBK），最多 16384 字符/64KiB，换行需显式包含；只传 job_id/request_id 查回执，重试沿用 request_id 和原文，勿换 ID 自动重发。PTY 不支持 `eof=true`，程序退出或 `stop_command` 结束终端。
- 终端编码按系统实际代码页检测、不写死：cmd 会话固定地区传统代码页（中文 GBK），powershell 会话 UTF-8；cmd 下超集字符（如 emoji）无法表示时会明确报错（改用 powershell 会话或 `tty=true`，后者走 Unicode 通道无此限制）。输出自动识别（UTF-8 优先、系统页回退），极少数恰好合法 UTF-8 的 GBK 短行可能误判，可设 `encoding` 强制重读。PowerShell 命令不要手动设置 `[System.Text.Encoding]::UTF8`（静态编码带 BOM，会污染原生管道/重定向首行，实测 `$inp | python` 首行变 `\ufeff1` 导致连拒后 EOF 退出）：工具 runner 已预置无 BOM UTF-8，如需显式指定请用 `New-Object System.Text.UTF8Encoding($false)`（命中时结果 message 会附带提示）。

## 最小示例

```json
{"path":"src/main.py","old_string":"return 1","new_string":"return 2"}
```

多处编辑改用：

```json
{"path":"src/main.py","edits":[{"old_string":"first","new_string":"updated"},{"old_string":"second","new_string":""}]}
```

上下文补丁（JSON 的 `patch` 字段中保留这些换行）：

```text
*** Begin Patch
*** Update File: src/main.py
@@
-return 1
+return 2
*** Add File: notes.md
+Done
*** End Patch
```

后台任务：

```json
{"command":"python -u worker.py","background":true}
```

随后把实际返回的 `job_id` 传给 `poll_command`，不要把示例值当作真实任务 ID。
