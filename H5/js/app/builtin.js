"use strict";
/**
 * 内置工具交互（服务端本地执行）
 * - todo_write：任务计划徽标与面板渲染（SSE todo 事件驱动）
 * - ask_user：提问卡片（聊天流内）+ 提问模态框，回答作为下一条消息发送
 * 依赖：app/core.js；App.*：messages（问题导航）、chat（发送）模块
 */
(function (App) {
    "use strict";
    const { state, el, toast, $, input, askModal, askQuestions, askSubmit, contextTokenTodoSlot, todoPanelHost, chatInner } = App;
    // ---------- 内置工具（服务端本地执行：todo_write / ask_user / sub_agent 等） ----------
    // 内置工具并入“配置工具”模态框：作为伪服务 __builtin__ 下的第一组参与勾选，
    // 保存/加载与 MCP 工具走同一链路（会话独立 _meta.tool_selection / 全局默认 inputs），
    // 后端按名称识别并注入（与 factory/agent_runtime/builtin_tools.py 对应）
    const TODO_TOOL_NAME = "todo_write";
    const ASK_USER_TOOL_NAME = "ask_user";
    const WRITE_FILE_TOOL_NAME = "write_file";
    const EDIT_FILE_TOOL_NAME = "edit_file";
    const READ_FILE_TOOL_NAME = "read_file";
    const SEARCH_FILES_TOOL_NAME = "search_files";
    const RUN_COMMAND_TOOL_NAME = "run_command";
    const READ_MEDIA_TOOL_NAME = "read_media";
    const READ_DOCUMENT_TOOL_NAME = "read_document";
    const SUB_AGENT_TOOL_NAME = "sub_agent";
    const BUILTIN_SERVER_KEY = "__builtin__";
    const BUILTIN_TOOLS = [
        {
            name: TODO_TOOL_NAME,
            description: "任务计划：模型自我规划多步骤任务并实时更新计划清单，状态栏可查看进度",
        },
        {
            name: ASK_USER_TOOL_NAME,
            description: "向用户提问：模型遇到关键分歧时弹出提问卡片，你点选选项或输入回答后任务继续",
        },
        {
            name: SUB_AGENT_TOOL_NAME,
            description: "子智能体：父任务并发派发独立上下文的子任务（各自思考/工具轨迹完整展示在子任务块内，父模型只看最终回复）；受 .env 的 SUB_AGENT_* 限额控制；同时启用 sub_agent_list（列出可接续的子智能体）",
        },
        {
            name: WRITE_FILE_TOOL_NAME,
            description: "写入文件（内置）：整文件覆盖或追加，自动创建目录；相对路径基于会话工作目录",
        },
        {
            name: EDIT_FILE_TOOL_NAME,
            description: "编辑文件：精确替换，支持单文件批量修改、内容指纹和版本记录",
        },
        { name: "apply_patch", description: "上下文补丁：一次新增、修改或删除多个文件；先校验全部修改，再逐文件提交" },
        {
            name: READ_FILE_TOOL_NAME,
            description: "读取文件：带行号、编码和内容指纹；支持分段读取及大文件索引复用",
        },
        {
            name: SEARCH_FILES_TOOL_NAME,
            description: "文件检索：内容搜索与文件路径枚举，支持相对路径筛选和结果续读；同时启用 list_files",
        },
        {
            name: RUN_COMMAND_TOOL_NAME,
            description: "终端命令：短等待、增量输出、交互输入与可选 PTY；同时启用查询、输入和停止工具",
        },
        {
            name: READ_MEDIA_TOOL_NAME,
            description: "读取媒体（内置）：模型读取当前任务消息中的图片/视频（≤5 个）并以视觉形式观察",
        },
        {
            name: READ_DOCUMENT_TOOL_NAME,
            description: "读取文档（内置）：按字符区间读取解析文本，或按当前模型的 supportDocTypes 发送原生文档；需在此处启用后模型才可调用",
        },
    ];
    // 每个内置工具用一枚易辨认的线性图标；同一映射也供工具调用卡片使用。
    // 另含第一方 sys MCP 工具（fetch_url/web_search）；其余 MCP 工具共用扳手默认图标。
    const TOOL_ICON_PATHS = {
        todo_write: '<path d="M9 6h11M9 12h11M9 18h11"/><path d="m3 6 1.4 1.4L7 4.8M3 12h3M3 18h3"/>',
        ask_user: '<path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H6l-3 2v-5a7.5 7.5 0 1 1 17-4.5Z"/><path d="M10 9a2 2 0 1 1 3.4 1.4c-.9.8-1.4 1.1-1.4 2.1M12 15.5h.01"/>',
        sub_agent: '<circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="18" r="2.5"/><circle cx="19" cy="18" r="2.5"/><path d="M12 7.5v4M12 11.5 5 15.5M12 11.5l7 4"/>',
        sub_agent_list: '<circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="18" r="2.5"/><circle cx="19" cy="18" r="2.5"/><path d="M12 7.5v4M12 11.5 5 15.5M12 11.5l7 4"/>',
        write_file: '<path d="M13 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h9a2 2 0 0 0 2-2v-7"/><path d="M13 3v5h5M8 12h5M8 16h3M19 3v6M16 6h6"/>',
        edit_file: '<path d="M13 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h7"/><path d="M13 3v5h5M8 12h3M8 16h2"/><path d="m15 17 5.8-5.8a1.6 1.6 0 0 1 2.2 2.2L17.2 21H14v-3.2Z"/>',
        apply_patch: '<path d="M13 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-5-5Z"/><path d="M13 3v5h5"/><path d="M9 11v4M7 13h4M7 18h4"/>',
        read_file: '<path d="M12 7c-1.5-2.1-3.5-3-6-3H5a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h1c2.5 0 4.5.7 6 2M12 7c1.5-2.1 3.5-3 6-3h1a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-1c-2.5 0-4.5.7-6 2M12 7v15"/><path d="M6 9h2M16 9h2"/>',
        search_files: '<path d="M4 4h11l4 4v3M15 4v4h4M4 4a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h7"/><path d="M6 11h7M6 15h4"/><circle cx="17" cy="17" r="3.5"/><path d="m19.6 19.6 2 2"/>',
        list_files: '<path d="M3 7h6l2 2h10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7Z"/><path d="M7 13.5h10M7 16.5h7"/>',
        run_command: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/>',
        poll_command: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/>',
        stop_command: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/>',
        write_stdin: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3M13 15h4"/>',
        read_media: '<rect x="7" y="3" width="14" height="15" rx="2" transform="rotate(8 14 10.5)"/><rect x="3" y="6" width="14" height="15" rx="2"/><circle cx="7.5" cy="10.5" r="1.3"/><path d="m4 18 4-4 3 3 2-2 3 3"/>',
        read_document: '<path d="M6 3.5h8l4 4v12A1.5 1.5 0 0 1 16.5 21h-11A1.5 1.5 0 0 1 4 19.5v-14A2 2 0 0 1 6 3.5Z"/><path d="M14 3.5V8h4M8 11h8M8 14.5h8M8 18h5"/>',
        fetch_url: '<circle cx="12" cy="12" r="8.5"/><path d="M3.5 12h17M12 3.5c-5.2 5-5.2 12 0 17M12 3.5c5.2 5 5.2 12 0 17"/>',
        web_search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m15.5 15.5 5 5"/>',
    };
    const TOOL_DISPLAY_NAMES = {
        todo_write: "改写计划",
        ask_user: "询问用户",
        sub_agent: "委派子智能体",
        sub_agent_list: "子智能体列表",
        write_file: "写入文件",
        edit_file: "编辑文件",
        apply_patch: "应用补丁",
        read_file: "读取文件",
        search_files: "搜索内容",
        list_files: "列出文件",
        run_command: "运行命令",
        poll_command: "查询命令",
        stop_command: "停止命令",
        write_stdin: "发送终端输入",
        read_media: "读取媒体",
        read_document: "读取文档",
    };
    const DEFAULT_TOOL_ICON_PATH = '<path d="M14.7 6.3a4.5 4.5 0 0 0-6 6L3 18l3 3 5.7-5.7a4.5 4.5 0 0 0 6-6L14 13l-3-3 3.7-3.7Z"/>';
    // 提问小鱿鱼（举手托问号）：与项目 favicon 同一配色（粉身 #ee80b1 / 蓝 #3e77c2），
    // 用于提问弹窗标题与流内提问卡片标题；配置工具列表的 ask_user 行图标另见 TOOL_ICON_PATHS（线性版）。
    const ASK_SQUID_SVG = '<img class="ask-title-icon" src="ask-squid.svg?v=1" alt="">';
    function toolIconSvg(name, className) {
        const paths = Object.prototype.hasOwnProperty.call(TOOL_ICON_PATHS, name)
            ? TOOL_ICON_PATHS[name]
            : DEFAULT_TOOL_ICON_PATH;
        const classAttribute = className || "icon tool-icon";
        return '<svg class="' + classAttribute + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + paths + "</svg>";
    }
    function toolDisplayName(name) {
        return Object.prototype.hasOwnProperty.call(TOOL_DISPLAY_NAMES, name)
            ? TOOL_DISPLAY_NAMES[name]
            : "";
    }
    function isBuiltinToolName(name) {
        return name === READ_DOCUMENT_TOOL_NAME || name === "list_files" || name === "sub_agent_list" ||
            BUILTIN_TOOLS.some(function (tool) { return tool.name === name; });
    }
    function renderTodoWidget() {
        if (!contextTokenTodoSlot || !todoPanelHost)
            return;
        const todos = Array.isArray(state.todoTodos) ? state.todoTodos : [];
        // 按钮：放在状态栏左侧预留槽
        contextTokenTodoSlot.innerHTML = "";
        // 面板：独立容器参与 composer-wrap 垂直布局（占位、不遮挡输入框），
        // 位于状态栏与输入框之间；最多完整显示 6 条，超出部分面板内滚动
        if (!todos.length) {
            todoPanelHost.innerHTML = "";
            todoPanelHost.classList.add("hidden");
            return;
        }
        const done = todos.filter(function (item) { return item.status === "done"; }).length;
        const toggle = el("button", "todo-toggle" + (state.todoPanelOpen ? " open" : ""));
        toggle.appendChild(el("span", "todo-icon", "📋"));
        toggle.appendChild(el("span", "todo-label", "计划"));
        toggle.appendChild(el("span", "todo-progress", done + "/" + todos.length));
        toggle.setAttribute("aria-label", "任务计划 " + done + "/" + todos.length + "，点击展开或收起");
        // el() 走 textContent（安全文本），SVG 需按 HTML 插入才会渲染
        toggle.insertAdjacentHTML("beforeend", '<svg class="icon todo-chevron" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>');
        toggle.title = "任务计划（模型自我规划），点击展开/收起";
        toggle.addEventListener("click", function () {
            state.todoPanelOpen = !state.todoPanelOpen;
            renderTodoWidget();
        });
        contextTokenTodoSlot.appendChild(toggle);
        todoPanelHost.innerHTML = "";
        if (state.todoPanelOpen) {
            todos.forEach(function (item) {
                const row = el("div", "todo-row todo-" + (item.status || "pending"));
                const icon = item.status === "done" ? "✓" : (item.status === "in_progress" ? "▶" : "○");
                row.appendChild(el("span", "todo-row-icon", icon));
                row.appendChild(el("span", "todo-row-text", item.content || ""));
                todoPanelHost.appendChild(row);
            });
            todoPanelHost.classList.remove("hidden");
        }
        else {
            todoPanelHost.classList.add("hidden");
        }
    }
    function applySessionTodo(todos) {
        state.todoTodos = Array.isArray(todos) ? todos : [];
        renderTodoWidget();
    }
    // ---------- 模型提问交互（ask_user：问题卡片 + 回答作为下一条消息） ----------
    // 提问卡片一律可点击回答：即使提问之后已有回答轮次甚至后续普通对话，
    // 也可以重新回答——提交时按卡片所处位置弹出处理方式确认（更新该回答轮 /
    // 插入回答 / 删除之后所有 / 取消），由用户决定如何安置新回答
    function refreshAskBlockStates() {
        document.querySelectorAll("#chatInner .ask-block").forEach(function (block) {
            const hint = block.querySelector(".ask-block-hint");
            if (hint) {
                hint.textContent = "点击本卡片可（重新）回答；已有后续对话时会先确认处理方式";
            }
        });
    }
    // 聊天流内静态卡片：仅展示问题与选项，交互在弹窗中完成；
    // 点击卡片可重新打开回答窗口（流式进行中在提交时拦截）
    function buildAskBlock(questions) {
        const wrap = el("div", "ask-block ask-block-clickable");
        const title = el("div", "ask-block-title");
        title.innerHTML = ASK_SQUID_SVG + "<span>模型向你提问（回答后任务继续）</span>";
        wrap.appendChild(title);
        (Array.isArray(questions) ? questions : []).forEach(function (q, index) {
            let text = (index + 1) + ". " + (q.question || "");
            if (Array.isArray(q.options) && q.options.length) {
                text += "（选项：" + q.options.join(" / ") + "）";
            }
            wrap.appendChild(el("div", "ask-block-question", text));
        });
        wrap.appendChild(el("div", "ask-block-hint", "点击本卡片可（重新）回答；已有后续对话时会先确认处理方式"));
        if (Array.isArray(questions) && questions.length) {
            wrap.addEventListener("click", function () {
                openAskModal(questions, wrap);
            });
        }
        return wrap;
    }
    // 按 Unicode 码点计数（与后端 Python len 一致，emoji 按 1 计）
    function askCodePoints(value) {
        return typeof value === "string" ? Array.from(value).length : 0;
    }
    // 从 ask_user 工具入参中解析问题列表（历史回放用）；非法返回 null。
    // 镜像后端两层校验，被拒绝的调用不建卡——否则刷新后会被拦截的非法提问
    // 也会冒出可点击的卡片（无对应回答、无等待任务），用户点了回答也无处可去，
    // 还会误以为“回答了但消息块丢失”：
    // - JSON Schema（factory/agent_runtime/tool_validation.py + builtin_tool_catalog.py
    //   ASK_USER_TOOL_DEFINITION）：questions 数组 1-5 项；question 字符串 1-200 字符；
    //   options 缺省或数组（空数组=纯自由输入），0-6 项，每项字符串 1-100 字符；
    //   multiple 缺省或布尔；id 缺省或字符串且 ≤64 字符；
    // - normalize（factory/agent_runtime/tool_inputs.py normalize_ask_questions）：
    //   question 去空白后仍非空（纯空格题干 schema 能过、normalize 会拒）。
    // 说明：后端 additionalProperties=False（未知键也拒绝），前端为向前兼容不校验
    // 未知键——宁可多显示一张卡，不可藏起有效提问的重新回答入口。
    function parseAskQuestionsFromArgs(args) {
        try {
            const data = typeof args === "string" ? JSON.parse(args) : args;
            const questions = data && Array.isArray(data.questions) ? data.questions : null;
            if (!questions || questions.length < 1 || questions.length > 5)
                return null;
            const valid = questions.every(function (q) {
                if (!q || typeof q !== "object" || Array.isArray(q))
                    return false;
                if (typeof q.question !== "string")
                    return false;
                if (askCodePoints(q.question) < 1 || askCodePoints(q.question) > 200)
                    return false;
                if (!q.question.trim())
                    return false;
                if (q.options !== undefined) {
                    if (!Array.isArray(q.options) || q.options.length > 6)
                        return false;
                    for (let i = 0; i < q.options.length; i++) {
                        const option = q.options[i];
                        if (typeof option !== "string")
                            return false;
                        if (askCodePoints(option) < 1 || askCodePoints(option) > 100)
                            return false;
                    }
                }
                if (q.multiple !== undefined && typeof q.multiple !== "boolean")
                    return false;
                if (q.id !== undefined) {
                    if (typeof q.id !== "string" || askCodePoints(q.id) > 64)
                        return false;
                }
                return true;
            });
            return valid ? questions : null;
        }
        catch (_) {
            return null;
        }
    }
    function renderAskModal(questions) {
        askQuestions.innerHTML = "";
        const draft = readAskDraft(questions);
        (Array.isArray(questions) ? questions : []).forEach(function (q, index) {
            const item = el("div", "ask-question");
            const multi = !!q.multiple;
            item.appendChild((function () {
                const row = el("div", "ask-question-text", (index + 1) + ". " + (q.question || ""));
                if (multi)
                    row.appendChild(el("span", "ask-multi-tag", "可多选"));
                return row;
            })());
            const optionsWrap = el("div", "ask-options");
            const custom = document.createElement("textarea");
            custom.rows = 3;
            custom.className = "ask-custom";
            custom.placeholder = "或输入自定义回答…";
            custom.setAttribute("aria-label", "第 " + (index + 1) + " 题自定义回答");
            const clearSelected = function () {
                optionsWrap.querySelectorAll(".ask-option.selected").forEach(function (other) {
                    other.classList.remove("selected");
                });
            };
            (Array.isArray(q.options) ? q.options : []).forEach(function (option) {
                const chip = el("button", "ask-option", option);
                chip.type = "button";
                chip.addEventListener("click", function () {
                    if (multi) {
                        chip.classList.toggle("selected");
                    }
                    else {
                        const wasSelected = chip.classList.contains("selected");
                        clearSelected();
                        if (!wasSelected)
                            chip.classList.add("selected");
                    }
                    // 有点选时清空自定义输入，保证每题答案来源唯一
                    if (optionsWrap.querySelector(".ask-option.selected"))
                        custom.value = "";
                    updateAskSubmitState();
                });
                optionsWrap.appendChild(chip);
            });
            // 自定义输入优先：输入内容时取消点选，保证每题答案来源唯一
            custom.addEventListener("input", function () {
                if (custom.value.trim())
                    clearSelected();
                updateAskSubmitState();
            });
            // 草稿恢复（关闭未提交后重开）：点选按选项文本回填，自定义输入原样回填
            const saved = draft && Array.isArray(draft.answers) ? draft.answers[index] : null;
            if (saved) {
                if (typeof saved.custom === "string")
                    custom.value = saved.custom;
                if (Array.isArray(saved.selected) && saved.selected.length) {
                    optionsWrap.querySelectorAll(".ask-option").forEach(function (chip) {
                        if (saved.selected.indexOf(chip.textContent) >= 0)
                            chip.classList.add("selected");
                    });
                }
            }
            if (optionsWrap.childElementCount)
                item.appendChild(optionsWrap);
            item.appendChild(custom);
            askQuestions.appendChild(item);
        });
        // 统一输入框（对齐主输入框布局）：附件预览在上、补充文本在下、按钮行在底。
        // 补充说明（可选，与题目数量无关）：用户可输入问答之外的说明；非空时随
        // 回答消息以「【补充说明】」段落发送，模型无需知道该机制。
        // 回答附件（可选）：粘贴图片/音视频或按钮选择文件（含文档），缩略图预览，
        // 提交时随回答文本一起发送。暂存挂在 askQuestions 元素上（弹窗级隔离，
        // 不污染主输入框的 pendingMedia）；有关闭前的草稿则直接认领其数组。
        askQuestions._askMedia = draft && Array.isArray(draft.media) ? draft.media.slice() : [];
        askQuestions._askDocs = draft && Array.isArray(draft.docs) ? draft.docs.slice() : [];
        askQuestions._askPending = 0;
        askQuestions._askQueue = null; // 懒初始化：旧切片桩无 Promise，render 时不碰
        askQuestions._askDisposed = false;
        askQuestions._askSessionId = state.sessionId;
        const composer = el("div", "ask-composer");
        composer.appendChild(el("div", "ask-attach-grid"));
        const supplementInput = document.createElement("textarea");
        supplementInput.rows = 2;
        supplementInput.className = "ask-custom ask-supplement-input";
        supplementInput.placeholder = "问答之外想补充的内容…（填写后随回答一起发送；留空忽略）";
        supplementInput.setAttribute("aria-label", "补充说明");
        if (draft && typeof draft.supplement === "string")
            supplementInput.value = draft.supplement;
        composer.appendChild(supplementInput);
        const attachRow = el("div", "ask-attach-row");
        const attachButton = el("button", "ask-attach-button", "添加附件");
        attachButton.type = "button";
        const attachInput = document.createElement("input");
        attachInput.type = "file";
        attachInput.multiple = true;
        attachInput.className = "ask-attach-input";
        attachInput.setAttribute("aria-label", "选择要随回答发送的附件");
        attachButton.addEventListener("click", function () { attachInput.click(); });
        attachInput.addEventListener("change", function () {
            const files = Array.from(attachInput.files || []);
            attachInput.value = "";
            enqueueAskFiles(files);
        });
        attachRow.appendChild(attachButton);
        attachRow.appendChild(attachInput);
        attachRow.appendChild(el("div", "ask-attach-hint", "可粘贴图片，或添加图片、音视频、文档，随回答一起发送"));
        composer.appendChild(attachRow);
        askQuestions.appendChild(composer);
        // 粘贴监听挂在容器上（冒泡覆盖所有作答框），只绑定一次
        if (!askQuestions._askPasteBound) {
            askQuestions._askPasteBound = true;
            askQuestions.addEventListener("paste", onAskPaste);
        }
        // 草稿认领的附件重建缩略图；无附件时跳过（网格刚建本就为空，且手写桩 DOM 无 replaceChildren）
        if (askMediaList().length || askDocsList().length)
            renderAskAttachments();
        updateAskSubmitState();
    }
    // ---------- 提问弹窗附件暂存（必须位于 renderAskModal 与 updateAskSubmitState
    // 之间：切片单测按源码位置载入，此区间两份 harness 都包含） ----------
    function askMediaList() {
        if (!Array.isArray(askQuestions._askMedia))
            askQuestions._askMedia = [];
        return askQuestions._askMedia;
    }
    function askDocsList() {
        if (!Array.isArray(askQuestions._askDocs))
            askQuestions._askDocs = [];
        return askQuestions._askDocs;
    }
    function revokeAskObjectUrl(item) {
        if (item && item.objUrl) {
            try {
                URL.revokeObjectURL(item.objUrl);
            }
            catch (_) { /* ignore */ }
            item.objUrl = "";
        }
    }
    // ---------- 提问弹窗作答草稿（关闭未提交时保留，重开恢复；内存级，刷新清空） ----------
    // key = 打开时的会话 + 题目原文（同一会话同一提问共享草稿；附件数组随草稿转移，
    // 确认发送后丢弃引用（发送流程接管附件，不 revoke）；超 20 条淘汰最旧并释放
    // 无其他引用的预览链接。必须位于本区间内：切片单测按源码位置载入。
    const ASK_DRAFT_LIMIT = 20;
    function askDraftStore() {
        if (!(askQuestions._askDrafts instanceof Map))
            askQuestions._askDrafts = new Map();
        return askQuestions._askDrafts;
    }
    function askDraftKey(questions, sid) {
        return String(sid == null ? "" : sid) + "\n" + JSON.stringify(questions || []);
    }
    function askDraftSid() {
        // 打开时的会话（render 时记录）：中途切会话后关闭仍归属原会话，不串台
        return askQuestions._askSessionId != null ? askQuestions._askSessionId : state.sessionId;
    }
    function snapshotAskDraft() {
        const qs = state.pendingAskQuestions;
        if (!Array.isArray(qs) || !qs.length)
            return;
        const answers = [];
        askQuestions.querySelectorAll(".ask-question").forEach(function (item) {
            const selected = [];
            item.querySelectorAll(".ask-option.selected").forEach(function (chip) {
                selected.push(chip.textContent);
            });
            const custom = item.querySelector(".ask-custom");
            answers.push({ selected: selected, custom: custom ? custom.value : "" });
        });
        const supp = askQuestions.querySelector(".ask-supplement-input");
        const store = askDraftStore();
        store.set(askDraftKey(qs, askDraftSid()), {
            answers: answers,
            supplement: supp ? supp.value : "",
            media: askMediaList().slice(),
            docs: askDocsList().slice(),
        });
        while (store.size > ASK_DRAFT_LIMIT) {
            const oldest = store.keys().next().value;
            releaseAskDraft(store.get(oldest), oldest);
            store.delete(oldest);
        }
    }
    function releaseAskDraft(draft, selfKey) {
        if (!draft)
            return;
        const keep = new Set();
        askDraftStore().forEach(function (other, key) {
            if (key === selfKey)
                return;
            (other.media || []).forEach(function (item) { keep.add(item); });
        });
        askMediaList().forEach(function (item) { keep.add(item); });
        (draft.media || []).forEach(function (item) {
            if (!keep.has(item))
                revokeAskObjectUrl(item);
        });
    }
    function readAskDraft(questions) {
        return askDraftStore().get(askDraftKey(questions, state.sessionId)) || null;
    }
    function discardAskDraft(questions) {
        askDraftStore().delete(askDraftKey(questions, askDraftSid()));
    }
    function renderAskAttachments() {
        const grid = askQuestions.querySelector(".ask-attach-grid");
        if (!grid)
            return;
        grid.replaceChildren();
        askMediaList().forEach(function (item) {
            const chip = el("div", "ask-attach-chip");
            chip.title = item.name || "媒体文件";
            if (item.kind === "image" && item.objUrl) {
                const thumb = document.createElement("img");
                thumb.className = "ask-attach-thumb";
                thumb.src = item.objUrl;
                thumb.alt = item.name || "";
                thumb.addEventListener("click", function () {
                    if (App.openMediaPreview)
                        App.openMediaPreview({ type: "image", src: item.objUrl, title: item.name });
                });
                chip.appendChild(thumb);
            }
            else {
                const badge = el("div", "ask-attach-badge", item.kind === "audio" ? "音频" : item.kind === "video" ? "视频" : "图片");
                badge.addEventListener("click", function () {
                    if (!App.openMediaPreview || !item.file)
                        return;
                    if (!item.objUrl && typeof URL.createObjectURL === "function")
                        item.objUrl = URL.createObjectURL(item.file);
                    if (item.objUrl)
                        App.openMediaPreview({ type: item.kind === "audio" ? "audio" : "video", src: item.objUrl, title: item.name });
                });
                chip.appendChild(badge);
            }
            const remove = el("button", "ask-attach-remove", "✕");
            remove.type = "button";
            remove.setAttribute("aria-label", "移除附件 " + (item.name || ""));
            remove.addEventListener("click", function () {
                const list = askMediaList();
                const at = list.indexOf(item);
                if (at >= 0)
                    list.splice(at, 1);
                revokeAskObjectUrl(item);
                renderAskAttachments();
            });
            chip.appendChild(remove);
            grid.appendChild(chip);
        });
        askDocsList().forEach(function (item) {
            const chip = el("div", "ask-attach-chip ask-attach-doc");
            const name = item.name || "文件";
            chip.title = name;
            const dot = name.lastIndexOf(".");
            chip.appendChild(el("div", "ask-attach-badge", dot >= 0 && dot < name.length - 1 ? name.slice(dot + 1, dot + 5).toUpperCase() : "FILE"));
            const remove = el("button", "ask-attach-remove", "✕");
            remove.type = "button";
            remove.setAttribute("aria-label", "移除附件 " + name);
            remove.addEventListener("click", function () {
                const list = askDocsList();
                const at = list.indexOf(item);
                if (at >= 0)
                    list.splice(at, 1);
                renderAskAttachments();
            });
            chip.appendChild(remove);
            grid.appendChild(chip);
        });
    }
    async function stageAskFiles(files) {
        if (askQuestions._askDisposed || state.sessionId !== askQuestions._askSessionId)
            return;
        const mediaFiles = files.filter(function (file) { return App.mediaKindOf(file.name); });
        const docFiles = files.filter(function (file) { return !App.mediaKindOf(file.name); });
        const media = askMediaList();
        let mediaAdded = 0;
        for (const file of mediaFiles) {
            if (media.length >= App.MAX_PENDING_MEDIA) {
                toast("最多附加 " + App.MAX_PENDING_MEDIA + " 个媒体文件");
                break;
            }
            const item = await App.prepareMediaFile(file);
            if (askQuestions._askDisposed || state.sessionId !== askQuestions._askSessionId)
                return;
            if (!item)
                continue;
            if (item.hash && media.some(function (existing) { return existing && existing.hash === item.hash; })) {
                toast("已添加过相同的文件，已跳过");
                continue;
            }
            if (typeof URL.createObjectURL === "function")
                item.objUrl = URL.createObjectURL(item.file);
            media.push(item);
            mediaAdded += 1;
        }
        if (mediaAdded && App.getChatModelVision && !App.getChatModelVision()) {
            toast("当前模型不支持视觉：新增媒体会存档，但模型可能无法读取图片内容");
        }
        const docs = askDocsList();
        for (const file of docFiles) {
            if (docs.length >= 10) {
                toast("最多新增 10 个文档");
                break;
            }
            if (file.size > App.MAX_DOC_FILE_SIZE) {
                toast("文件超过 10MB 限制：" + file.name);
                continue;
            }
            docs.push({
                id: Date.now().toString(36) + Math.random().toString(36).slice(2, 8),
                file: file,
                name: file.name,
            });
        }
        renderAskAttachments();
    }
    function enqueueAskFiles(files) {
        if (!files.length || askQuestions._askDisposed)
            return;
        askQuestions._askPending = (askQuestions._askPending || 0) + 1;
        updateAskSubmitState();
        const prev = askQuestions._askQueue || Promise.resolve();
        askQuestions._askQueue = prev.then(function () { return stageAskFiles(files); })
            .catch(function () {
            if (!askQuestions._askDisposed) {
                renderAskAttachments();
                toast("附件处理失败，请重新粘贴或选择文件");
            }
        })
            .finally(function () {
            askQuestions._askPending = Math.max(0, (askQuestions._askPending || 1) - 1);
            if (!askQuestions._askDisposed)
                updateAskSubmitState();
        });
    }
    function onAskPaste(event) {
        const files = ClipboardMediaUtils.mediaFiles(event.clipboardData, App.mediaKindOf);
        if (!files.length)
            return; // 纯文字沿用浏览器原生粘贴。
        event.preventDefault();
        enqueueAskFiles(files);
    }
    // 提交门禁：允许跳过——单题可留空（回传“（未回答）”）、多选可 0 选择提交。
    // 此前要求每题必答，用户对某题无意见时被迫填无意义答案，反而污染模型判断
    // （ask_user 实测反馈）；关闭弹窗则不提交，任务保持暂停，可另发普通消息继续。
    function updateAskSubmitState() {
        if (!askSubmit)
            return;
        const items = askQuestions.querySelectorAll(".ask-question");
        // 附件处理中禁用提交：暂存未落定就发送会丢附件
        askSubmit.disabled = items.length === 0 || (askQuestions._askPending || 0) > 0;
    }
    function openAskModal(questions, sourceBlock) {
        // 切题保护：弹窗正为另一提问打开时，先把当前作答存为草稿再切换
        if (state.pendingAskQuestions && askModal && !askModal.classList.contains("hidden"))
            snapshotAskDraft();
        state.pendingAskQuestions = Array.isArray(questions) ? questions : [];
        state.pendingAskBlock = sourceBlock || null;
        renderAskModal(state.pendingAskQuestions);
        askModal.classList.remove("hidden");
        askModal.setAttribute("aria-hidden", "false");
    }
    function closeAskModal(skipFlush) {
        // 先存草稿（作答/补充/附件随草稿转移，重开恢复；确认发送后由发送路径丢弃）
        snapshotAskDraft();
        askQuestions._askDisposed = true;
        // 与草稿数组解绑（不 revoke：草稿预览与已切片的发送附件还要用；淘汰时释放）
        askQuestions._askMedia = [];
        askQuestions._askDocs = [];
        askQuestions._askPending = 0;
        askModal.classList.add("hidden");
        askModal.setAttribute("aria-hidden", "true");
        state.pendingAskQuestions = null;
        state.pendingAskBlock = null;
        // 放弃回答即解除队列抑制：补一次派发（提交路径传 true 跳过——回答优先发出，其收尾会链式派发）。
        if (!skipFlush && App.flushPendingMessages) {
            setTimeout(function () { App.flushPendingMessages(); }, 0);
        }
    }
    // 覆盖式重答：移除提问卡片之后的所有轮次节点（旧回答气泡与模型回复），
    // 与后端 truncate_rounds_for_reanswer 的 JSONL 截断保持一一对应
    function clearNodesAfterAskBlock(block) {
        if (!block || !block.isConnected)
            return;
        const chat = block.closest("#chatInner");
        if (!chat)
            return;
        let anchor = block;
        while (anchor.parentElement && anchor.parentElement !== chat) {
            anchor = anchor.parentElement;
        }
        if (anchor.parentElement !== chat)
            return;
        let node = anchor.nextElementSibling;
        while (node) {
            const next = node.nextElementSibling;
            node.remove();
            node = next;
        }
        App.rebuildQnav();
    }
    function handleAskSubmit() {
        const questions = state.pendingAskQuestions;
        if (!Array.isArray(questions) || !questions.length) {
            closeAskModal();
            return;
        }
        // 提交按钮仅在无题目时禁用（上已拦截）；此处为兜底。注意未作答题目
        // 允许提交，回传“（未回答）”而不是拦住用户（跳过/0 选择是合法语义）。
        if (askSubmit && askSubmit.disabled)
            return;
        // 附件处理中不允许提交（门禁已禁用按钮，此处防竞态兜底）
        if ((askQuestions._askPending || 0) > 0) {
            toast("附件处理中，请稍候再提交");
            return;
        }
        // 会话仍在输出时不允许提交：覆盖式回答需要确定的历史边界，
        // 等当前流结束后重新点击提问卡片提交即可
        if (state.streaming && state.streamingSession === state.sessionId) {
            toast("当前会话仍在输出，请稍后再提交回答");
            return;
        }
        const items = askQuestions.querySelectorAll(".ask-question");
        const lines = ["【回答模型提问】"];
        questions.forEach(function (q, index) {
            let answer = "";
            const item = items[index];
            if (item) {
                const custom = item.querySelector(".ask-custom");
                if (custom && custom.value.trim()) {
                    answer = custom.value.trim();
                }
                else {
                    // 多选题用顿号拼接所有选中项
                    answer = Array.from(item.querySelectorAll(".ask-option.selected"))
                        .map(function (chip) { return chip.textContent; })
                        .join("、");
                }
            }
            lines.push((index + 1) + ". " + (q.question || ""));
            lines.push("   答：" + (answer || "（未回答）"));
        });
        // 补充说明：去除首尾空白与零宽字符后仍非空才附加（纯空白/零宽串视为无效）
        const supplementField = askQuestions.querySelector(".ask-supplement-input");
        const supplementRaw = supplementField && typeof supplementField.value === "string" ? supplementField.value : "";
        const supplementText = supplementRaw.replace(/[\u200b\u200c\u200d\ufeff]/g, "").trim();
        if (supplementText) {
            lines.push("");
            lines.push("【补充说明】");
            lines.push(supplementText);
        }
        const text = lines.join("\n");
        const sourceBlock = state.pendingAskBlock;
        const media = askMediaList().slice();
        const docs = askDocsList().slice();
        closeAskModal(true);
        submitAskAnswer(text, sourceBlock, media, docs, questions);
    }
    askSubmit.addEventListener("click", handleAskSubmit);
    // 包一层再调：直接传 closeAskModal 会把点击事件对象误作 skipFlush 参数。
    $("#askModalClose").addEventListener("click", function () { closeAskModal(); });
    $("#askModalBackdrop").addEventListener("click", function () { closeAskModal(); });
    // 回答提交编排（ask_user 卡片）：按提问卡片所处对话位置自动分流——
    // - 提问是最新轮次（其后无任何轮次）：回答按普通新轮追加，无需历史插入；
    // - 提问之后已有回答轮：三选确认——「更新该回答轮」（替换旧回答轮，即
    //   编辑重发 regen 语义）/「删除提问之后所有」/「取消（不发起任务）」；
    // - 提问之后只有普通对话轮（用户曾跳过该提问开启新任务）：三选确认——
    //   「插入回答（后续轮次整体后推）」/「删除提问之后所有」/「取消」。
    //   模式信息从卡片所在轮次的 data-round 推导（历史/实时流均有标注）；
    // 找不到轮号（旧数据/异常结构）降级为普通发送
    function submitAskAnswer(text, sourceBlock, media, docs, questions) {
        // 定位提问卡片所在轮次号：卡片 → 所在轮次 DOM 锚点 → data-round
        function findAskRound() {
            if (!sourceBlock || !sourceBlock.isConnected)
                return null;
            let node = sourceBlock;
            while (node && node !== chatInner) {
                if (node.getAttribute && node.getAttribute("data-round")) {
                    return parseInt(node.getAttribute("data-round"), 10) || null;
                }
                node = node.parentElement;
            }
            return null;
        }
        const askRound = findAskRound();
        const askMedia = Array.isArray(media) ? media : [];
        const askDocs = Array.isArray(docs) ? docs : [];
        if (!askRound) {
            // 降级：拿不到轮号走直接发送（不碰主输入框：旧 input.value 写法会覆盖
            // 用户正在输入的草稿，还会把主输入框附件误带进回答）
            clearNodesAfterAskBlock(sourceBlock);
            discardAskDraft(questions);
            App.send({ text: text, media: askMedia, docs: askDocs });
            return;
        }
        // 提问轮之后是否已有回答轮 / 是否存在任何后续轮次
        let hasExistingAnswer = false;
        let hasLaterRounds = false;
        for (const node of chatInner.children) {
            const r = node.getAttribute ? parseInt(node.getAttribute("data-round"), 10) : NaN;
            if (Number.isFinite(r) && r > askRound) {
                hasLaterRounds = true;
                // node 本身就可能是用户气泡（.msg-user）：querySelector 不含自身，
                // 直接查后代 ".msg-user .msg-bubble" 在气泡节点上永远命中不了，
                // 会把“已有回答轮”误判成“只有普通对话”，弹错确认分支。
                const userNode = node.matches && node.matches(".msg-user")
                    ? node : node.querySelector(".msg-user");
                const bubble = userNode && userNode.querySelector(".msg-bubble");
                if (bubble && bubble.textContent.indexOf("【回答模型提问】") === 0) {
                    hasExistingAnswer = true;
                }
                break;
            }
        }
        // 搜索只挂载命中附近的消息；后续提问可能尚未进入 DOM。
        const later = App.historyQuestionAfterRound && App.historyQuestionAfterRound(askRound);
        if (later) {
            hasLaterRounds = true;
            hasExistingAnswer = later.text.indexOf("【回答模型提问】") === 0;
        }
        if (!hasLaterRounds) {
            // 自动弹窗的正常续答走普通发送，统一接收 round_started 并跟随实时输出。
            // 只有中间插入才需要 insert_round，末尾续答不应进入历史编辑分支。
            discardAskDraft(questions);
            App.send({ text: text, media: askMedia, docs: askDocs });
            return;
        }
        // 后面已有对话（回答轮或普通对话）：三选确认后再发送
        showAskAnswerConfirm(text, askRound, hasExistingAnswer, askMedia, askDocs, questions);
    }
    // 三选确认弹层（独立轻量模态，复用 tool-modal 遮罩风格）
    function showAskAnswerConfirm(text, askRound, hasExistingAnswer, media, docs, questions) {
        const backdrop = el("div", "tool-modal-backdrop ask-answer-backdrop");
        const dialog = el("div", "ask-answer-confirm");
        // hasExistingAnswer=true → 主操作「更新该回答轮」（regen 替换旧回答轮）；
        // false（提问后只有普通对话）→ 主操作「插入回答」（insert_round，后续轮次后推）
        dialog.appendChild(el("div", "ask-answer-title", hasExistingAnswer ? "该提问已有一个回答，请选择处理方式" : "该提问之后已有其他对话，请选择回答方式"));
        const desc = el("div", "ask-answer-desc", hasExistingAnswer
            ? "「更新该回答轮」会重新生成该轮回答（后续对话保留，编号顺延）；" +
                "「删除提问之后所有」会移除该回答及之后的所有轮次（含上传附件，不可恢复）；" +
                "「取消」放弃本次回答，不发起任务。"
            : "「插入回答」会把回答作为新轮插到该提问之后（后续对话整体后推，保留）；" +
                "「删除提问之后所有」会移除该提问之后的所有轮次（含上传附件，不可恢复）；" +
                "「取消」放弃本次回答，不发起任务。");
        dialog.appendChild(desc);
        const actions = el("div", "ask-answer-actions");
        const cancelBtn = el("button", "ask-answer-cancel", "取消");
        const updateBtn = el("button", "ask-answer-update", hasExistingAnswer ? "更新该回答轮" : "插入回答");
        const truncateBtn = el("button", "ask-answer-truncate", "删除之后所有");
        cancelBtn.type = "button";
        updateBtn.type = "button";
        truncateBtn.type = "button";
        cancelBtn.addEventListener("click", function () {
            backdrop.remove();
            // 取消不丢草稿：用户可重新打开提问卡片继续作答后再次提交
        });
        updateBtn.addEventListener("click", function () {
            backdrop.remove();
            discardAskDraft(questions);
            if (hasExistingAnswer) {
                // 更新该回答轮 = 编辑重发语义：替换旧回答轮（原位重跑）
                App.confirmEditResend({
                    msg: null,
                    round: askRound + 1,
                    text: text,
                    media: Array.isArray(media) ? media : [],
                    docs: Array.isArray(docs) ? docs : [],
                    mode: "regen",
                });
            }
            else {
                // 插入回答 = 插入语义：新回答轮插入提问轮之后，后续轮次整体后推
                App.send({ text: text, insertAfterRound: askRound, media: Array.isArray(media) ? media : [], docs: Array.isArray(docs) ? docs : [] });
            }
        });
        truncateBtn.addEventListener("click", function () {
            backdrop.remove();
            discardAskDraft(questions);
            // 删除之后所有 = truncate 预演确认后发送（破坏面大，走既有 dry_run 明细）
            App.confirmEditResend({
                msg: null,
                round: askRound + 1,
                text: text,
                media: Array.isArray(media) ? media : [],
                docs: Array.isArray(docs) ? docs : [],
                mode: "truncate",
            });
        });
        actions.appendChild(cancelBtn);
        actions.appendChild(updateBtn);
        actions.appendChild(truncateBtn);
        dialog.appendChild(actions);
        backdrop.appendChild(dialog);
        document.body.appendChild(backdrop);
    }
    // ---------- 导出（供其它模块经 App.* 调用） ----------
    App.TODO_TOOL_NAME = TODO_TOOL_NAME;
    App.ASK_USER_TOOL_NAME = ASK_USER_TOOL_NAME;
    App.SUB_AGENT_TOOL_NAME = SUB_AGENT_TOOL_NAME;
    App.RUN_COMMAND_TOOL_NAME = RUN_COMMAND_TOOL_NAME;
    App.BUILTIN_SERVER_KEY = BUILTIN_SERVER_KEY;
    App.BUILTIN_TOOLS = BUILTIN_TOOLS;
    App.isBuiltinToolName = isBuiltinToolName;
    App.toolIconSvg = toolIconSvg;
    App.toolDisplayName = toolDisplayName;
    App.renderTodoWidget = renderTodoWidget;
    App.applySessionTodo = applySessionTodo;
    App.buildAskBlock = buildAskBlock;
    App.parseAskQuestionsFromArgs = parseAskQuestionsFromArgs;
    App.refreshAskBlockStates = refreshAskBlockStates;
    App.openAskModal = openAskModal;
    App.closeAskModal = closeAskModal;
})(window.App);
