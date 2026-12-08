"use strict";
/**
 * 会话列表与会话切换
 * - 侧边栏会话列表：加载/排序/重命名/删除确认/置顶/本地 recency 兜底
 * - 会话切换：新对话惰性分配 ID、打开会话（拉历史/恢复流式/刷新统计）
 * 依赖：app/core.js、API、SessionUtils、SessionListUtils、HistoryParser
 */
(function (App) {
    "use strict";
    const { state, $, el, toast, isMobile, setEmpty, setSidebarCollapsed, scrollToBottom, readTitleOverrides, SESSION_TITLE_KEY, sessionList, deleteModal, deleteCancel, deleteConfirm, enhancePanel, chatInner, input } = App;
    // ---------- 会话列表 ----------
    // 会话标识规整请见 SessionUtils.sanitizeSessionId（js/session_utils.js）
    let lastSortedRows = []; // 最近一次排序后的会话行
    const archivedSessionIds = new Set();
    let archiveVersion = 0;
    let sessionListLoadSeq = 0, sessionRenderVersion = 0;
    // ---------- 扁平列表虚拟滚动 ----------
    // DOM 常驻窗口行（可见区 + 上下 overscan），N 万行也不建 N 个节点；
    // 溢出检测只扫窗口节点——原“每批全量扫”是 O(N²) 的主凶，多选分组视图
    // （变高组块）保持全量渲染（见 renderBulkGroupedView 注释）。
    const FLAT_OVERSCAN = 15; // 窗口上下各多渲染的行数
    const FLAT_STRIDE_FALLBACK = 40; // 行步长兜底（38px 行 + 2px gap，实测自校准）
    const FLAT_ROWH_FALLBACK = 38;
    let flatRowsCache = null; // 当前可见行缓存（时间过滤后；标题回填走同引用，无需失效）
    let flatStrideCache = 0; // 实测行步长（含 gap；>0 有效）
    let flatRowHCache = 0; // 实测行高（>0 有效）
    let flatWinStart = -1, flatWinEnd = -1, flatWinTotal = -1; // 已渲染窗口 [start, end)
    let flatScrollRaf = 0; // 滚动 rAF 节流句柄
    // ---------- 最近列表时间段筛选（纯前端过滤，后端仍返回全部） ----------
    const SESSION_TIME_FILTER_KEY = "ytools-session-time-filter";
    const sessionTimeFilter = { preset: "all", start: "", end: "" };
    try {
        const saved = JSON.parse(localStorage.getItem(SESSION_TIME_FILTER_KEY) || "null");
        if (saved && typeof saved === "object") {
            if (typeof saved.preset === "string")
                sessionTimeFilter.preset = saved.preset;
            if (typeof saved.start === "string")
                sessionTimeFilter.start = saved.start;
            if (typeof saved.end === "string")
                sessionTimeFilter.end = saved.end;
        }
    }
    catch (_) { /* 私有模式/损坏数据：回退全部时间 */ }
    function saveSessionTimeFilter() {
        try {
            localStorage.setItem(SESSION_TIME_FILTER_KEY, JSON.stringify(sessionTimeFilter));
        }
        catch (_) { }
    }
    function sessionTimeRange() {
        return SessionListUtils.resolveTimeRange(sessionTimeFilter);
    }
    function isTimeFilterActive() {
        return sessionTimeRange() !== null;
    }
    function visibleSessionRows() {
        const recencyMap = {};
        Object.keys(state.sessionRecency).forEach(function (id) { recencyMap[id] = state.sessionRecency[id].ts; });
        return SessionListUtils.filterRowsByTime(lastSortedRows, sessionTimeRange(), recencyMap);
    }
    /** 当前可见行（缓存）：数据增删/过滤变化后由 invalidateFlatRows 失效。 */
    function flatRows() {
        if (!flatRowsCache)
            flatRowsCache = visibleSessionRows();
        return flatRowsCache;
    }
    function invalidateFlatRows() { flatRowsCache = null; }
    function msToDateInput(ms) {
        const d = new Date(ms);
        if (!Number.isFinite(ms) || isNaN(d.getTime()))
            return "";
        const p = function (n) { return (n < 10 ? "0" : "") + n; };
        return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate());
    }
    // 「当前标题」注册表：记录每个会话侧边栏正在显示的标题，来源依次为
    //   后端 _meta.title（loadSessions / openSession 拉取）
    //   → 标题模型生成结果（chat.js applySessionTitle 回填）
    //   → 用户手动重命名
    //   → 全新会话首条消息的"提问前 40 字"临时占位
    // 发送消息时优先沿用本表中的值：已有标题不被本轮提问顶掉；本轮标题模型
    // 尚未生成时也保持"之前的"标题（用户要求），仅从未见过的会话才新建占位。
    const currentTitles = new Map();
    function rememberSessionTitle(sessionId, title) {
        if (!sessionId)
            return;
        const text = (title == null ? "" : String(title)).trim();
        if (!text)
            return;
        // 后端兜底标题（session_<id> / 与会话 ID 相同）不算有效标题，不登记
        if (text === sessionId || text === "session_" + sessionId)
            return;
        currentTitles.set(sessionId, text);
    }
    function knownSessionTitle(sessionId) {
        return currentTitles.get(sessionId) || "";
    }
    function clearSessionItems() {
        sessionRenderVersion++;
        if (flatScrollRaf) {
            if (typeof cancelAnimationFrame === "function")
                cancelAnimationFrame(flatScrollRaf);
            flatScrollRaf = 0;
        }
        commitOpenRename(); // 重建前先提交重命名编辑态（与点击别处 blur 存盘一致）
        flatWinStart = flatWinEnd = flatWinTotal = -1;
        sessionList.querySelectorAll(".session-item, .empty-tip, .bulk-group, .session-virtual-spacer").forEach(function (n) { n.remove(); });
    }
    /**
     * 提交行内重命名编辑态：窗口重建会回收行节点，直接重建将丢失编辑框
     * （旧全量重建同样有此 hazard）。合成 blur 事件走 rename 既有保存链路
     * （finish 有 finished 守卫 + 异步 API 边界，无同步重入风险）。
     */
    function commitOpenRename() {
        const input = sessionList.querySelector(".session-edit input");
        if (!input || !input.isConnected)
            return;
        input.dispatchEvent(new Event("blur"));
    }
    async function fetchSessionSummaries(sessionId) {
        if (typeof API.listSessionSummaries === "function") {
            try {
                return await API.listSessionSummaries(sessionId, { archiveScope: sessionId == null ? "active" : "all", withArchiveState: sessionId == null });
            }
            catch (error) {
                if (error.status !== 404)
                    throw error;
            }
        }
        // Legacy servers use filename/local-title labels, never N meta requests.
        const files = await API.listSessions();
        return (Array.isArray(files) ? files : []).map(function (filename) {
            const id = SessionUtils.sanitizeSessionId(filename);
            return { id: id, filename: filename, title: knownSessionTitle(id) || (state.sessionRecency[id] || {}).title || id };
        }).filter(function (row) { return sessionId == null || row.id === sessionId; });
    }
    async function loadSessions() {
        const mine = ++sessionListLoadSeq;
        const titlesBefore = new Map(currentTitles);
        if (!sessionList.querySelector(".session-item") && !lastSortedRows.length) {
            clearSessionItems();
            sessionList.appendChild(el("div", "empty-tip", "正在加载会话…"));
        }
        let summaries, archiveIds = [];
        try {
            const data = await fetchSessionSummaries();
            summaries = Array.isArray(data) ? data : data && data.sessions;
            if (!Array.isArray(summaries))
                throw new Error("会话列表格式无效");
            if (!Array.isArray(data)) {
                if (!Array.isArray(data.archived_ids) || data.archived_ids.some(function (id) { return typeof id !== "string"; }))
                    throw new Error("归档状态格式无效");
                archiveIds = data.archived_ids;
            }
        }
        catch (err) {
            if (mine !== sessionListLoadSeq)
                return null;
            if (!lastSortedRows.length) {
                clearSessionItems();
                sessionList.appendChild(el("div", "empty-tip", "无法加载会话，请检查后端连接后重试"));
            }
            else
                toast("会话列表刷新失败，已保留当前列表");
            return null;
        }
        if (mine !== sessionListLoadSeq)
            return null;
        const items = [], fetchedIds = new Set();
        archivedSessionIds.clear();
        archiveVersion++;
        archiveIds.forEach(function (id) { const sid = SessionUtils.sanitizeSessionId(id); archivedSessionIds.add(sid); delete state.sessionRecency[sid]; });
        summaries.forEach(function (row) { if (row.archived)
            archivedSessionIds.add(SessionUtils.sanitizeSessionId(row.id || row.filename)); });
        summaries.forEach(function (row) {
            const id = SessionUtils.sanitizeSessionId(row.id || row.filename);
            const changedTitle = currentTitles.get(id) !== titlesBefore.get(id) ? knownSessionTitle(id) : "";
            const title = changedTitle || row.title || knownSessionTitle(id) || id;
            rememberSessionTitle(id, title);
            fetchedIds.add(id);
            if (archivedSessionIds.has(id)) {
                delete state.sessionRecency[id];
                return;
            }
            items.push({ id: id, title: title, updated: row.updated_at || "", created: row.created_at || "", group_id: row.group_id });
        });
        Object.keys(state.sessionRecency).forEach(function (id) {
            if (fetchedIds.has(id) || archivedSessionIds.has(id))
                return;
            const rec = state.sessionRecency[id] || { title: id };
            items.push({ id: id, title: rec.title || id, updated: "", created: "" });
        });
        const recencyMap = {};
        Object.keys(state.sessionRecency).forEach(function (id) { recencyMap[id] = state.sessionRecency[id].ts; });
        const sorted = SessionListUtils.sortRows(items, recencyMap);
        lastSortedRows = sorted;
        renderSessionItems();
        if (App.sessionGroups)
            App.sessionGroups.render(sorted);
        if (App.archives)
            App.archives.syncCurrent();
        return sorted;
    }
    // 溢出淡出标记：给真正被截断的标题加 .truncated（右缘渐隐遮罩，替代「…」占位）。
    // 短标题不加遮罩，避免文字尾部被无谓淡出
    function refreshSessionFades() {
        sessionList.querySelectorAll(".session-name").forEach(function (node) {
            node.classList.toggle("truncated", node.scrollWidth > node.clientWidth + 1);
        });
    }
    // ---------- 溢出标题 hover 跑马灯 ----------
    // 溢出标题 hover 250ms 后开始滚动：在裁剪窗口内让内层文本整体左移（尾部
    // 文字从右缘滚入），终点为"末尾文字 + 右边距"对齐，留出边距避免尾字贴边
    // 被右缘渐隐/操作按钮压住。
    // 动画载体为 transform: translateX（合成层属性，每帧只走 GPU 合成、不触
    // 发整行 reflow），配合 ease-out 缓动（先快后慢）——旧实现逐帧写
    // text-indent（布局属性）每帧 reflow，掉帧/重渲染时表现为跳变不平滑。
    // 移出后 80ms 才复位（防抖），期间回到同一标题则继续滚动（保留已滚动位
    // 移），吸收真实鼠标在行内掠动产生的边界事件抖动；复位也走 rAF 动画回滑，
    // 不再瞬间归零。
    // .is-marquee 类负责移除右缘渐隐遮罩 + will-change 提升合成层。
    let marqueeTimer = null; // 启动延迟 timer
    let marqueeResetTimer = null; // 移出复位防抖 timer
    let marqueeName = null; // 当前滚动的标题元素
    let marqueeSession = null; // 当前滚动的会话 id（行被重渲染替换后凭此接管新元素）
    let marqueeRaf = 0; // rAF 句柄（滚动/复位共用）
    let marqueeShift = 0; // 本次滚动的总位移（溢出 + 右边距）
    let marqueeMoved = 0; // 已滚动位移（px）
    let marqueeLast = 0; // 上一帧时间戳
    let marqueeAnimatingReset = false; // 复位动画进行中标记
    let marqueeContainer = null; // 当前滚动标题所属容器（同一会话可能同时出现在
    // 「最近」与分组区，重渲染后按容器找回接任元素，
    // 避免串到另一个容器里的同名行）
    const MARQUEE_DELAY = 250; // hover 触发延迟（ms），快速划过不触发
    const MARQUEE_SPEED_MAX = 160; // 起步最高速度（px/s）
    const MARQUEE_SPEED_MIN = 36; // 收尾最低速度（px/s），避免无限逼近终点
    const MARQUEE_DECEL = 1.6; // 减速系数：speed = MIN + 剩余距离×该值
    const MARQUEE_RIGHT_INSET = 10; // 终点时末尾文字与右缘的间距（px）
    const MARQUEE_RESET_DEBOUNCE = 80; // 移出复位防抖（ms）
    const MARQUEE_MAX_DT = 64; // 单帧最大时间步长（ms），防切页回来跳变
    const MARQUEE_RESET_SPEED = 320; // 复位回滚速度（px/s），快速但可见
    function clearMarqueeRaf() {
        if (marqueeRaf) {
            cancelAnimationFrame(marqueeRaf);
            marqueeRaf = 0;
        }
    }
    function marqueeSessionId(name) {
        const item = name.closest(".session-item");
        return item ? item.dataset.session || "" : "";
    }
    // 统一的标题文本写入点：兼容双层结构（内层 .session-name-text 承载文本，
    // 跑马灯 transform 作用在内层；外层 .session-name 保持裁剪窗口），旧
    // node.textContent = title 会把内层结构连根替换导致 transform 失效——
    // 所有运行期改标题的路径都必须走本函数。返回是否发生了变更（false=同值）
    function setSessionNameText(nameNode, title) {
        if (!nameNode)
            return false;
        const inner = nameNode.querySelector(".session-name-text");
        const target = inner || nameNode; // 兜底：旧结构（无双层）直接写
        if (target.textContent === title)
            return false;
        target.textContent = title;
        return true;
    }
    // 行被列表重渲染替换后，凭会话 id 在「当前滚动标题所属容器」内找回接任元素
    // （限定容器：同一会话在「最近」与分组区可能各有一行，不能跨容器乱找；
    // 容器必须是稳定节点——会话列表 / 分组区 body，分组块整体重建不影响）
    function marqueeSuccessor() {
        if (!marqueeSession)
            return null;
        const selector = '.session-item[data-session="' +
            (window.CSS && CSS.escape ? CSS.escape(marqueeSession) : marqueeSession) +
            '"] .session-name';
        const scope = marqueeContainer || sessionList;
        if (scope.isConnected)
            return scope.querySelector(selector);
        // 防御分支：容器本身被替换时退化为全局查找首个仍在文档中的同名行
        const all = document.querySelectorAll(selector);
        for (let i = 0; i < all.length; i++) {
            if (all[i].isConnected)
                return all[i];
        }
        return null;
    }
    // 把元素摆到"已滚动 moved px"的位置（transform 载体：合成层属性，
    // 每帧只走 GPU 合成，不再触发整行 reflow——跳变感的旧根因）
    function applyMarqueeTransform(node, moved) {
        node.style.transform = "translateX(" + (-moved) + "px)";
    }
    // transform 动画载体解析：双层结构时取内层 .session-name-text（外层
    // .session-name 是 overflow:hidden 的裁剪窗口，整体平移会把窗口移出可视
    // 区；平移内层文本 = 旧 text-indent 语义的合成层等价实现），旧单层结构
    // 直接用外层自身兜底
    function marqueeAnimTarget(nameNode) {
        return nameNode.querySelector(".session-name-text") || nameNode;
    }
    function resetMarqueeDom() {
        if (marqueeName) {
            marqueeName.classList.remove("is-marquee");
            applyMarqueeTransform(marqueeAnimTarget(marqueeName), 0);
            marqueeAnimTarget(marqueeName).style.removeProperty("transform");
        }
        marqueeName = null;
        marqueeSession = null;
        marqueeContainer = null;
        marqueeMoved = 0;
        marqueeAnimatingReset = false;
    }
    function stopTitleMarquee() {
        if (marqueeTimer) {
            clearTimeout(marqueeTimer);
            marqueeTimer = null;
        }
        if (marqueeResetTimer) {
            clearTimeout(marqueeResetTimer);
            marqueeResetTimer = null;
        }
        clearMarqueeRaf();
        resetMarqueeDom();
    }
    // 行容器整体重建前调用：若正在滚动的标题属于该容器（或其子孙容器），先停止
    // 复位——动画载体随旧 DOM 脱离文档后，接任查找可能串到别的容器里的同名行
    // （如「最近」列表），出现悬停在分组区却滚动顶部的错觉
    function stopTitleMarqueeIn(container) {
        if (container && marqueeContainer && container.contains(marqueeContainer)) {
            stopTitleMarquee();
        }
    }
    // 复位回滚动画：从当前位移平滑归零（移出 hover 时不再瞬间跳回句首）
    function runMarqueeReset() {
        marqueeAnimatingReset = true;
        clearMarqueeRaf();
        marqueeLast = 0;
        const step = function (now) {
            if (!marqueeName || !marqueeName.isConnected || !marqueeAnimatingReset) {
                clearMarqueeRaf();
                return;
            }
            const dt = Math.min(now - (marqueeLast || now), MARQUEE_MAX_DT);
            marqueeLast = now;
            const next = marqueeMoved - (dt / 1000) * MARQUEE_RESET_SPEED;
            if (next <= 0) {
                resetMarqueeDom();
                marqueeRaf = 0;
                return;
            }
            marqueeMoved = next;
            applyMarqueeTransform(marqueeAnimTarget(marqueeName), marqueeMoved);
            marqueeRaf = requestAnimationFrame(step);
        };
        marqueeRaf = requestAnimationFrame(step);
    }
    function runMarqueeFrame() {
        clearMarqueeRaf();
        const step = function (now) {
            // 行被列表重渲染替换（元素脱离文档）：接管同会话的新元素，滚动无缝继续
            if (!marqueeName || !marqueeName.isConnected) {
                const next = marqueeSuccessor();
                if (!next) {
                    clearMarqueeRaf();
                    return;
                }
                if (next !== marqueeName) {
                    next.classList.add("is-marquee");
                    applyMarqueeTransform(marqueeAnimTarget(next), marqueeMoved);
                    marqueeName = next;
                }
            }
            const name = marqueeName;
            const dt = Math.min(now - (marqueeLast || now), MARQUEE_MAX_DT);
            marqueeLast = now;
            const remaining = marqueeShift - marqueeMoved;
            // 按剩余距离减速：起步顶速快速滚入，接近终点线性减速到收尾速度
            // （速度连续，无突兀停止；中断续滚天然兼容——每帧按当前状态重算）
            const speed = Math.min(MARQUEE_SPEED_MAX, MARQUEE_SPEED_MIN + remaining * MARQUEE_DECEL);
            marqueeMoved = Math.min(marqueeShift, marqueeMoved + (dt / 1000) * speed);
            applyMarqueeTransform(marqueeAnimTarget(name), marqueeMoved);
            if (marqueeMoved >= marqueeShift) {
                marqueeRaf = 0; // 到头：hover 期间保持终点（类在，遮罩仍移除）
                return;
            }
            marqueeRaf = requestAnimationFrame(step);
        };
        marqueeRaf = requestAnimationFrame(step);
    }
    // 跑马灯监听绑定到「行容器」：任何承载 .session-item 行的滚动容器都可复用
    // （会话列表 #sessionList、分组区 .session-group-sessions；同一容器只绑一次）。
    // 交互细节与最初实现完全一致，仅把容器从写死的 sessionList 参数化。
    function bindTitleMarquee(container) {
        if (!container || container.dataset.marqueeBound === "1")
            return;
        container.dataset.marqueeBound = "1";
        container.addEventListener("mouseover", function (e) {
            const name = e.target.closest(".session-name");
            if (!name)
                return;
            // 防抖窗口内回到同一标题，或复位回滚动画进行中重新进入：
            // 停止回滚、继续正向滚动（保留已滚动位移，不从头重放）
            if ((marqueeResetTimer || marqueeAnimatingReset) && name === marqueeName) {
                clearTimeout(marqueeResetTimer);
                marqueeResetTimer = null;
                marqueeAnimatingReset = false;
                marqueeLast = 0;
                runMarqueeFrame();
                return;
            }
            if (name === marqueeName)
                return;
            stopTitleMarquee();
            marqueeTimer = setTimeout(function () {
                marqueeTimer = null;
                if (!name.isConnected || marqueeName)
                    return;
                const overflow = name.scrollWidth - name.clientWidth;
                if (overflow <= 2)
                    return;
                marqueeName = name;
                marqueeSession = marqueeSessionId(name);
                marqueeContainer = container;
                marqueeShift = overflow + MARQUEE_RIGHT_INSET;
                marqueeMoved = 0;
                marqueeLast = 0;
                name.classList.add("is-marquee");
                runMarqueeFrame();
            }, MARQUEE_DELAY);
        });
        container.addEventListener("mouseout", function (e) {
            const name = e.target.closest(".session-name");
            if (!name)
                return;
            // 启动延迟期内移出：直接取消
            if (marqueeTimer) {
                clearTimeout(marqueeTimer);
                marqueeTimer = null;
                return;
            }
            if (name !== marqueeName)
                return;
            // 复位回滚已在进行：无需再防抖，等它自然归零
            if (marqueeAnimatingReset)
                return;
            // 滚动中移出：防抖后平滑回滚；80ms 内回到同一标题则继续正向滚动
            if (marqueeResetTimer)
                clearTimeout(marqueeResetTimer);
            clearMarqueeRaf();
            marqueeResetTimer = setTimeout(function () {
                marqueeResetTimer = null;
                if (name !== marqueeName || marqueeAnimatingReset)
                    return;
                runMarqueeReset();
            }, MARQUEE_RESET_DEBOUNCE);
        });
    }
    bindTitleMarquee(sessionList);
    // 扁平列表滚动 → rAF 节流重建窗口（同窗口短路，见 renderFlatWindow）；
    // 滚动即关菜单：菜单按点击坐标定位，锚点行随滚动漂移后必然错位。
    sessionList.addEventListener("scroll", function () {
        if (bulkMode)
            return;
        closeSessionMenus();
        if (flatScrollRaf)
            return;
        if (typeof requestAnimationFrame !== "function") {
            renderFlatWindow(false);
            return;
        }
        flatScrollRaf = requestAnimationFrame(function () {
            flatScrollRaf = 0;
            renderFlatWindow(false);
        });
    });
    function buildSessionItem(id, title) {
        const item = el("div", "session-item" + (id === state.sessionId ? " active" : ""));
        item.dataset.session = id; // 多选模式的选中气泡：bulk-mode 下显示，点击切换选中（自身是死区元素，必须绑事件）
        const check = el("span", "session-check");
        check.innerHTML = '<svg class="icon" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>';
        check.addEventListener("click", function (event) {
            event.stopPropagation();
            if (bulkMode)
                toggleBulkSelect(id, item);
        });
        item.appendChild(check);
        if (bulkMode && bulkSelected.has(id))
            item.classList.add("bulk-selected");
        const select = el("button", "session-select");
        select.type = "button";
        // 标题双层结构：外层 .session-name 固定裁剪窗口（overflow:hidden），
        // 内层 .session-name-text 承载文本并作为跑马灯 transform 载体——
        // transform 平移的是内层文本，外层窗口不动（旧 text-indent 语义的
        // transform 等价实现）；写文本统一走 setSessionNameText 保结构
        const nameNode = el("span", "session-name");
        nameNode.appendChild(el("span", "session-name-text", title));
        select.appendChild(nameNode);
        const activity = el("span", "session-activity");
        activity.hidden = true;
        activity.setAttribute("role", "img");
        select.appendChild(activity);
        select.addEventListener("click", function () {
            if (bulkMode) {
                toggleBulkSelect(id, item);
                return;
            }
            closeSessionMenus();
            // 重复点击已打开的当前会话（或正在加载中的会话）：跳过重载，避免无谓的
            // 历史请求与聊天区整体重建；点击其他会话照常切换
            if (!SessionListUtils.shouldOpenSessionOnClick(id, readySessionId, loadingSessionId))
                return;
            openSession(id);
        });
        item.appendChild(select);
        const actions = el("button", "session-actions");
        actions.type = "button";
        actions.title = "会话操作";
        actions.innerHTML = '<svg class="icon" viewBox="0 0 24 24"><circle cx="5" cy="12" r="2" fill="currentColor"/><circle cx="12" cy="12" r="2" fill="currentColor"/><circle cx="19" cy="12" r="2" fill="currentColor"/></svg>';
        actions.addEventListener("click", function (event) {
            event.stopPropagation();
            if (bulkMode) {
                toggleBulkSelect(id, item);
                return;
            }
            toggleSessionMenu(id, item, actions);
        });
        item.appendChild(actions);
        if (App.sessionActivity)
            App.sessionActivity.decorate(item);
        return item;
    }
    // ---------- 会话多选（批量分享 / 批量删除） ----------
    let bulkMode = false;
    const bulkSelected = new Set();
    const bulkExpanded = new Set(); // 多选分组视图中「已展开」的组 key（默认全部折叠）
    /** 渲染会话行：普通模式扁平列表（虚拟滚动）；多选模式按分组展开（未分组殿后）。 */
    function renderSessionItems() {
        clearSessionItems();
        if (!lastSortedRows.length) {
            sessionList.appendChild(el("div", "empty-tip", "暂无历史会话"));
            syncBulkSelectionUi();
            return;
        }
        const visibleRows = visibleSessionRows();
        if (!visibleRows.length) {
            sessionList.appendChild(el("div", "empty-tip", "该时间段内无会话"));
            syncBulkSelectionUi();
            return;
        }
        if (bulkMode) {
            renderBulkGroupedView(visibleRows);
        }
        else {
            invalidateFlatRows();
            sessionList.scrollTop = 0;
            renderFlatWindow(true);
        }
        syncBulkSelectionUi();
    }
    /**
     * 扁平列表窗口渲染：只建 [start, end) 行 DOM，上下占位条撑起总高度。
     * - 行高按实测步长自校准（缩放/主题变更后自动收敛），overscan 吸收步长误差；
     * - 占位条高度扣掉一个 flex gap，与全量渲染总高度精确一致（滚动条不跳）；
     * - 同窗口重复调用直接返回（滚动 rAF 高频触发时的主要短路路径）。
     */
    function renderFlatWindow(force) {
        if (bulkMode)
            return;
        commitOpenRename();
        const rows = flatRows();
        const total = rows.length;
        if (!total) {
            clearSessionItems();
            sessionList.appendChild(el("div", "empty-tip", isTimeFilterActive() ? "该时间段内无会话" : "暂无历史会话"));
            syncBulkSelectionUi();
            return;
        }
        const stride = flatStrideCache > 0 ? flatStrideCache : FLAT_STRIDE_FALLBACK;
        const viewportH = sessionList.clientHeight || 600;
        // 数据缩水后钳制滚动量（+16px 容差覆盖列表上下 padding，超出的赋值会被浏览器自动钳制）
        const maxTop = Math.max(0, total * stride - viewportH + 16);
        if (sessionList.scrollTop > maxTop)
            sessionList.scrollTop = maxTop;
        const start = Math.max(0, Math.floor(sessionList.scrollTop / stride) - FLAT_OVERSCAN);
        const end = Math.min(total, Math.ceil((sessionList.scrollTop + viewportH) / stride) + FLAT_OVERSCAN);
        if (!force && start === flatWinStart && end === flatWinEnd && total === flatWinTotal)
            return;
        closeSessionMenus(); // 窗口重建会回收行节点：菜单锚点失效，提前关闭
        sessionList.querySelectorAll(".session-item, .empty-tip, .session-virtual-spacer").forEach(function (n) { n.remove(); });
        const rowH = flatRowHCache > 0 ? flatRowHCache : FLAT_ROWH_FALLBACK;
        const gap = Math.max(0, stride - rowH);
        if (start > 0) {
            const top = el("div", "session-virtual-spacer");
            top.style.height = Math.max(0, start * stride - gap) + "px";
            sessionList.appendChild(top);
        }
        for (let i = start; i < end; i++) {
            sessionList.appendChild(buildSessionItem(rows[i].id, knownSessionTitle(rows[i].id) || rows[i].title));
        }
        if (end < total) {
            const bottom = el("div", "session-virtual-spacer");
            bottom.style.height = Math.max(0, (total - end) * stride - gap) + "px";
            sessionList.appendChild(bottom);
        }
        flatWinStart = start;
        flatWinEnd = end;
        flatWinTotal = total;
        measureFlatStride();
        refreshSessionFades(); // 仅窗口节点（约 50~60 个）：O(窗口) 而非 O(N)
    }
    /** 实测行步长/行高（offsetTop 差天然含 flex gap；jsdom 等不可测环境保持兜底）。 */
    function measureFlatStride() {
        const items = sessionList.querySelectorAll(".session-item");
        if (!items.length)
            return;
        const h = items[0].offsetHeight;
        if (h > 0)
            flatRowHCache = h;
        if (items.length > 1) {
            const stride = items[1].offsetTop - items[0].offsetTop;
            if (stride > 0)
                flatStrideCache = stride;
        }
        else if (h > 0 && !flatStrideCache) {
            flatStrideCache = h + 2; // 仅一行时按 CSS gap 2px 估算
        }
    }
    /**
     * 标题回填（标题模型/后端 meta）：更新数据源 + 窗口内行（窗口外行滚入时按数据建行）。
     * 返回行是否存在于数据中（false = 极端时序，调用方按需重载列表）。
     */
    function updateSessionListTitle(sessionId, title) {
        const text = (title == null ? "" : String(title)).trim();
        if (!text)
            return false;
        // 可信标题表同步：建行时 knownSessionTitle 优先于 row.title，不同步则滚入后仍显示旧标题
        rememberSessionTitle(sessionId, text);
        let found = false;
        for (let i = 0; i < lastSortedRows.length; i++) {
            if (lastSortedRows[i].id === sessionId) {
                lastSortedRows[i].title = text;
                found = true;
                break;
            }
        }
        if (!found)
            return false;
        const node = sessionList.querySelector('[data-session="' + sessionId + '"] .session-name');
        if (node && setSessionNameText(node, text))
            refreshSessionFades();
        return true;
    }
    /** 多选分组视图：组块（组头 + 成员行）；数据来自分组模块，未接线时退化为单一「未分组」桶。
     * 保持全量渲染：组块变高（组头 + 可折叠成员），窗口化需跨组行号映射；
     * 多选是显式进入的管理态（非常驻浏览），维持现状不做虚拟化。 */
    function renderBulkGroupedView(visibleRows) {
        const rows = Array.isArray(visibleRows) ? visibleRows : lastSortedRows;
        let buckets = null;
        const hasUtils = typeof SessionGroupUtils !== "undefined" && Boolean(SessionGroupUtils.bucketForBulk);
        if (App.sessionGroups && App.sessionGroups.getGroups && hasUtils) {
            buckets = SessionGroupUtils.bucketForBulk(rows, App.sessionGroups.getGroups(), App.sessionGroups.getAssignments ? App.sessionGroups.getAssignments() : {});
        }
        if (!buckets || !buckets.length) {
            buckets = [{
                    key: (hasUtils && SessionGroupUtils.UNGROUPED_KEY) || "__ungrouped__",
                    name: "未分组",
                    sessions: rows.slice(),
                }];
        }
        buckets.forEach(function (bucket) {
            sessionList.appendChild(buildBulkGroupBlock(bucket));
        });
    }
    /** 多选分组视图的组块：组头（折叠箭头 + 勾选气泡 + 组名 + 计数）可全选/取消全选该分组。 */
    function buildBulkGroupBlock(bucket) {
        const expanded = bulkExpanded.has(bucket.key);
        const block = el("div", "bulk-group" + (expanded ? " expanded" : ""));
        block.dataset.bulkGroup = bucket.key;
        const headRow = el("div", "bulk-group-head");
        headRow.setAttribute("role", "button");
        headRow.tabIndex = 0;
        headRow.title = "全选/取消全选该分组";
        // 折叠按钮（组头最左）：独立命中区，点击/回车只折叠不触发全选
        const caret = el("button", "bulk-group-caret");
        caret.type = "button";
        caret.title = expanded ? "折叠该分组" : "展开该分组";
        caret.setAttribute("aria-label", caret.title);
        caret.setAttribute("aria-expanded", expanded ? "true" : "false");
        caret.innerHTML = '<svg class="icon" viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></svg>';
        caret.addEventListener("click", function (event) {
            event.stopPropagation();
            toggleBulkGroupCollapsed(bucket, block);
        });
        headRow.appendChild(caret);
        const check = el("span", "bulk-group-check");
        check.innerHTML =
            '<svg class="icon check-mark" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>' +
                '<svg class="icon check-dash" viewBox="0 0 24 24"><path d="M5 12h14"/></svg>';
        headRow.appendChild(check);
        headRow.appendChild(el("span", "bulk-group-name", bucket.name));
        headRow.appendChild(el("span", "bulk-group-count", bucket.sessions.length ? String(bucket.sessions.length) : "0"));
        const onToggle = function () { toggleBulkGroupSelect(bucket); };
        headRow.addEventListener("click", onToggle);
        headRow.addEventListener("keydown", function (event) {
            // 焦点在折叠按钮上时由其自身处理 Enter/Space（避免冒泡误触全选）
            if (event.target.closest && event.target.closest(".bulk-group-caret"))
                return;
            if (event.key === "Enter" || event.key === " ") {
                event.preventDefault();
                onToggle();
            }
        });
        block.appendChild(headRow);
        const listBox = el("div", "bulk-group-list");
        if (!bucket.sessions.length) {
            listBox.appendChild(el("div", "bulk-group-empty", "分组内暂无会话"));
        }
        else {
            bucket.sessions.forEach(function (row) {
                const item = buildSessionItem(row.id, row.title);
                // 行仍在 #sessionList 内：hover 跑马灯（事件委托）照常生效；原生 tooltip
                // 作为无 JS 场景兜底提示完整标题；.truncated 渐隐遮罩由 refreshSessionFades 挂上
                const select = item.querySelector(".session-select");
                if (select)
                    select.title = row.title;
                listBox.appendChild(item);
            });
        }
        block.appendChild(listBox);
        return block;
    }
    /** 分组折叠/展开切换：仅更新视觉与展开集合，不影响选中集。 */
    function toggleBulkGroupCollapsed(bucket, block) {
        const expanded = !bulkExpanded.has(bucket.key);
        if (expanded)
            bulkExpanded.add(bucket.key);
        else
            bulkExpanded.delete(bucket.key);
        block.classList.toggle("expanded", expanded);
        const caret = block.querySelector(".bulk-group-caret");
        if (caret) {
            caret.title = expanded ? "折叠该分组" : "展开该分组";
            caret.setAttribute("aria-label", caret.title);
            caret.setAttribute("aria-expanded", expanded ? "true" : "false");
        }
        refreshSessionFades(); // 新展开的标题按实际宽度重挂渐隐遮罩
    }
    /** 分组全选/取消全选：组成员全部已选 → 全部取消；否则全部选中。 */
    function toggleBulkGroupSelect(bucket) {
        const ids = bucket.sessions.map(function (row) { return row.id; });
        if (!ids.length)
            return;
        const allSelected = ids.every(function (id) { return bulkSelected.has(id); });
        ids.forEach(function (id) {
            if (allSelected)
                bulkSelected.delete(id);
            else
                bulkSelected.add(id);
        });
        syncBulkSelectionUi();
    }
    /** 当前可见（未被搜索过滤；filterSessions 用 style.display 隐藏）的会话 id。 */
    function bulkVisibleIds() {
        return Array.from(sessionList.querySelectorAll(".session-item"))
            .filter(function (node) { return node.style.display !== "none"; })
            .map(function (node) { return node.dataset.session; });
    }
    function selectedVisibleIds() {
        return bulkVisibleIds().filter(function (id) { return bulkSelected.has(id); });
    }
    function toggleBulkSelect(id, item) {
        if (bulkSelected.has(id))
            bulkSelected.delete(id);
        else
            bulkSelected.add(id);
        syncBulkSelectionUi();
    }
    /** 同步多选 UI：行选中态、组头三态、总控全选按钮、操作条计数。 */
    function syncBulkSelectionUi() {
        sessionList.querySelectorAll(".session-item").forEach(function (node) {
            node.classList.toggle("bulk-selected", bulkSelected.has(node.dataset.session));
        });
        sessionList.querySelectorAll(".bulk-group").forEach(function (block) {
            const head = block.querySelector(".bulk-group-head");
            if (!head)
                return;
            const members = Array.from(block.querySelectorAll(".session-item"))
                .map(function (node) { return node.dataset.session; });
            const chosen = members.filter(function (id) { return bulkSelected.has(id); }).length;
            head.classList.toggle("selected", members.length > 0 && chosen === members.length);
            head.classList.toggle("partial", chosen > 0 && chosen < members.length);
        });
        updateBulkSelectAllBtn();
        updateBulkBarState();
    }
    /** 总控「全选」按钮：全部可见会话已选时显示「取消全选」。 */
    function updateBulkSelectAllBtn() {
        const btn = $("#bulkSelectAllBtn");
        if (!btn)
            return;
        const ids = bulkVisibleIds();
        const allSelected = ids.length > 0 && ids.every(function (id) { return bulkSelected.has(id); });
        btn.textContent = allSelected ? "取消全选" : "全选";
        btn.disabled = ids.length === 0;
        btn.classList.toggle("is-all", allSelected);
    }
    /** 总控全选：所有可见会话一键选中 / 一键取消。 */
    function toggleBulkSelectAll() {
        const ids = bulkVisibleIds();
        if (!ids.length)
            return;
        const allSelected = ids.every(function (id) { return bulkSelected.has(id); });
        ids.forEach(function (id) {
            if (allSelected)
                bulkSelected.delete(id);
            else
                bulkSelected.add(id);
        });
        syncBulkSelectionUi();
    }
    /**
     * 重建列表后重新应用当前搜索过滤（style.display 会被新节点重置）。
     * 空关键词也调用（幂等）：同步清理多选视图的搜索强制展开类等状态。
     */
    function reapplySessionFilter() {
        // Full-history search owns a separate modal; keep the sidebar unfiltered.
        if (App.filterSessions)
            App.filterSessions("");
    }
    function updateBulkBarState() {
        const count = bulkSelected.size;
        const shareBtn = $("#bulkShareBtn");
        const delBtn = $("#bulkDeleteBtn");
        if (shareBtn)
            shareBtn.disabled = count === 0;
        if (delBtn)
            delBtn.disabled = count === 0;
        const label = $("#bulkCount");
        if (label)
            label.textContent = count ? "已选 " + count : "";
    }
    /** 多选模式切换按钮：进入后自身变为「取消多选」，并展开下方分享/删除操作条。 */
    function setBulkToggle(active) {
        const btn = $("#bulkModeBtn");
        if (!btn)
            return;
        const label = btn.querySelector("span");
        if (active) {
            btn.classList.add("bulk-mode-active");
            if (label)
                label.textContent = "取消多选";
            btn.title = "退出多选";
        }
        else {
            btn.classList.remove("bulk-mode-active");
            if (label)
                label.textContent = "多选";
            btn.title = "多选会话，批量分享/删除；再次点击退出多选";
        }
    }
    function enterBulkMode() {
        bulkMode = true;
        bulkSelected.clear();
        bulkExpanded.clear(); // 多选默认全部折叠（每次进入重置）
        document.body.classList.add("bulk-mode");
        // 多选按钮变为「取消多选」，并展开操作条（分享/删除/已选计数）
        setBulkToggle(true);
        $("#sessionBulkBar").classList.remove("hidden");
        // 列表切换为分组视图（已定义分组 + 未分组殿后；每组组头可全选）
        renderSessionItems();
        refreshSessionFades();
        reapplySessionFilter();
    }
    function exitBulkMode() {
        bulkMode = false;
        bulkSelected.clear();
        document.body.classList.remove("bulk-mode");
        setBulkToggle(false);
        $("#sessionBulkBar").classList.add("hidden");
        // 恢复扁平列表
        renderSessionItems();
        refreshSessionFades();
        reapplySessionFilter();
    }
    /** 批量分享：所选会话打包 zip 下载（复用后端 export_zip 接口）。 */
    async function bulkShareSessions() {
        const ids = selectedVisibleIds();
        if (!ids.length) {
            toast("请先选择要分享的会话");
            return;
        }
        toast("正在打包 " + ids.length + " 个会话…");
        try {
            const result = await API.exportSessionsZip(ids);
            const skippedNote = result.skipped && result.skipped.length
                ? "，" + result.skipped.length + " 个不存在已跳过"
                : "";
            toast("已下载 " + result.name + skippedNote);
        }
        catch (err) {
            toast("分享失败：" + err.message);
        }
        finally {
            // 分享动作结束（成功/失败一致）后自动退出多选，回到普通浏览状态
            exitBulkMode();
        }
    }
    /** 批量删除：复用删除确认弹窗（标题动态显示数量）。 */
    function openBulkDeleteModal() {
        const ids = selectedVisibleIds();
        if (!ids.length) {
            toast("请先选择要删除的会话");
            return;
        }
        const streaming = ids.filter(function (id) {
            return state.activeStream && state.activeStream.sessionId === id;
        });
        if (streaming.length === ids.length) {
            toast("生成中的会话请先停止后再删除");
            return;
        }
        state.pendingBulkDelete = ids.filter(function (id) {
            return !state.activeStream || state.activeStream.sessionId !== id;
        });
        if (!state.pendingBulkDelete.length)
            return;
        if (streaming.length)
            toast("生成中的会话已跳过");
        $("#deleteModalTitle").textContent = "删除 " + state.pendingBulkDelete.length + " 个会话？";
        deleteModal.querySelector("p").textContent =
            "删除后将无法恢复这些会话及其历史记录（含上传数据目录），确定继续吗？";
        deleteModal.classList.remove("hidden");
        deleteModal.setAttribute("aria-hidden", "false");
        augmentDeleteModalWithFileInfo(state.pendingBulkDelete.slice());
    }
    async function confirmBulkDelete() {
        const ids = state.pendingBulkDelete;
        deleteConfirm.disabled = true;
        try {
            const errors = [];
            let removed = 0;
            for (const id of ids) {
                try {
                    await API.deleteSession(id);
                    delete state.sessionRecency[id];
                    const overrides = readTitleOverrides();
                    delete overrides[id];
                    localStorage.setItem(SESSION_TITLE_KEY, JSON.stringify(overrides));
                    const node = sessionList.querySelector('[data-session="' + CSS.escape(id) + '"]');
                    if (node)
                        node.remove();
                    removed++;
                }
                catch (err) {
                    errors.push(id + "：" + err.message);
                }
            }
            // 恢复删除弹窗的默认文案（单会话删除共用该弹窗）
            $("#deleteModalTitle").textContent = "删除会话？";
            deleteModal.querySelector("p").textContent =
                "删除后将无法恢复该会话及其历史记录，确定继续吗？";
            state.pendingBulkDelete = null;
            closeDeleteModal();
            if (removed)
                toast("已删除 " + removed + " 个会话");
            if (errors.length)
                toast(errors.length + " 个删除失败：" + errors[0]);
            if (ids.includes(state.sessionId))
                startNewChat();
            await loadSessions();
        }
        finally {
            // 无论删除完成还是中途异常，都退出多选并恢复确认按钮
            exitBulkMode();
            deleteConfirm.disabled = false;
        }
    }
    function closeSessionMenus() {
        document.querySelectorAll(".session-menu").forEach(function (menu) { menu.remove(); });
        sessionList.querySelectorAll(".session-item.menu-open").forEach(function (item) {
            item.classList.remove("menu-open");
        });
    }
    function sessionMenuButton(label, icon, handler, className) {
        const button = el("button", "menu-item" + (className ? " " + className : ""));
        button.innerHTML = icon + '<span class="menu-item-label"></span>';
        button.querySelector(".menu-item-label").textContent = label;
        button.addEventListener("click", function (event) {
            event.stopPropagation();
            closeSessionMenus();
            handler();
        });
        return button;
    }
    function toggleSessionMenu(id, item, anchor) {
        const existing = document.querySelector(".session-menu");
        if (existing && item.classList.contains("menu-open")) {
            closeSessionMenus();
            return;
        }
        closeSessionMenus();
        item.classList.add("menu-open");
        const menu = el("div", "menu session-menu");
        const shareIcon = '<svg class="icon" viewBox="0 0 24 24"><path d="M12 15V3m0 0 4 4m-4-4L8 7"/><path d="M4 15v3a3 3 0 0 0 3 3h10a3 3 0 0 0 3-3v-3"/></svg>';
        const editIcon = '<svg class="icon" viewBox="0 0 24 24"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg>';
        const groupIcon = '<svg class="icon" viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/></svg>';
        const deleteIcon = '<svg class="icon" viewBox="0 0 24 24"><path d="M3 6h18M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2m2 0v14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V6"/></svg>';
        menu.appendChild(sessionMenuButton("分享", shareIcon, function () { App.downloadSession(id); }));
        menu.appendChild(sessionMenuButton("重命名", editIcon, function () { renameSession(id, item); }));
        // 「分组」不关菜单：点击后由分组模块把菜单内容改写为分组选择器
        const groupBtn = el("button", "menu-item");
        groupBtn.type = "button";
        groupBtn.innerHTML = groupIcon + '<span class="menu-item-label"></span>';
        groupBtn.querySelector(".menu-item-label").textContent = "分组";
        groupBtn.addEventListener("click", function (event) {
            event.stopPropagation();
            if (App.sessionGroups)
                App.sessionGroups.openPicker(id, menu, anchor);
        });
        menu.appendChild(groupBtn);
        menu.appendChild(sessionMenuButton("归档", '<svg class="icon" viewBox="0 0 24 24"><path d="M3 3h18v5H3zM5 8v13h14V8M9 12h6"/></svg>', function () { if (App.archives)
            App.archives.setArchived(id, true); }));
        menu.appendChild(sessionMenuButton("删除", deleteIcon, function () { openDeleteModal(id, item); }, "danger"));
        document.body.appendChild(menu);
        const rect = anchor.getBoundingClientRect();
        menu.style.top = Math.min(rect.bottom + 4, window.innerHeight - menu.offsetHeight - 8) + "px";
        menu.style.left = Math.max(8, rect.right - menu.offsetWidth) + "px";
    }
    function renameSession(id, item) {
        stopTitleMarquee(); // 进入编辑态会替换 .session-select：先停掉该行跑马灯，避免回滚状态残留
        const current = item.querySelector(".session-name").textContent;
        const select = item.querySelector(".session-select");
        const wrapper = el("div", "session-edit");
        const editor = document.createElement("input");
        editor.className = "session-name-editor";
        editor.type = "text";
        editor.value = current;
        editor.maxLength = 120;
        editor.setAttribute("aria-label", "编辑会话名称");
        wrapper.appendChild(editor);
        select.replaceWith(wrapper);
        let finished = false;
        async function finish(save) {
            if (finished)
                return;
            finished = true;
            const title = editor.value.trim();
            if (!save || !title || title === current) {
                wrapper.replaceWith(select);
                if (save && !title)
                    toast("名称不能为空");
                return;
            }
            editor.disabled = true;
            try {
                await API.updateSessionTitle(id, title);
                const overrides = readTitleOverrides();
                delete overrides[id];
                localStorage.setItem(SESSION_TITLE_KEY, JSON.stringify(overrides));
                wrapper.replaceWith(select);
                // 重命名成功：更新标题并把该会话置顶（重命名视为一次“最近更新”）
                upsertLocalSession(id, { title: title });
                toast("会话已重命名");
            }
            catch (err) {
                wrapper.replaceWith(select);
                toast("重命名失败：" + err.message);
            }
        }
        editor.addEventListener("keydown", function (event) {
            if (event.key === "Enter") {
                event.preventDefault();
                finish(true);
            }
            if (event.key === "Escape") {
                event.preventDefault();
                finish(false);
            }
        });
        editor.addEventListener("blur", function () { finish(true); });
        editor.focus();
        editor.select();
    }
    function openDeleteModal(id, node) {
        if (state.activeStream && state.activeStream.sessionId === id) {
            toast("生成中的会话请先停止后再删除");
            return;
        }
        state.pendingDelete = { id: id, node: node };
        deleteModal.classList.remove("hidden");
        deleteModal.setAttribute("aria-hidden", "false");
        augmentDeleteModalWithFileInfo([id]);
    }
    function closeDeleteModal() {
        // 恢复弹窗默认文案（批量删除共用弹窗后，取消/确认都要还原标题与说明）
        const titleNode = $("#deleteModalTitle");
        if (titleNode)
            titleNode.textContent = "删除会话？";
        const descNode = deleteModal.querySelector("p");
        if (descNode)
            descNode.textContent = "删除后将无法恢复该会话及其历史记录，确定继续吗？";
        state.pendingBulkDelete = null;
        state.pendingDelete = null;
        deleteModalFileSeq++; // 作废在途的文件数查询
        deleteModal.classList.add("hidden");
        deleteModal.setAttribute("aria-hidden", "true");
    }
    let deleteModalFileSeq = 0;
    // 删除确认弹窗的文件版本提示：被删会话确有文件改动时，说明版本将同步
    // 全局库、可在文件编辑页面查看（查询失败/无改动则保持默认文案）。
    function augmentDeleteModalWithFileInfo(ids) {
        const targets = (ids || []).filter(Boolean);
        if (!targets.length)
            return;
        const token = ++deleteModalFileSeq;
        Promise.all(targets.map(function (id) {
            return API.listFileChanges(id).then(function (data) {
                return { id: id, total: ((data && data.files) || []).length };
            }).catch(function () { return { id: id, total: 0 }; });
        })).then(function (results) {
            if (token !== deleteModalFileSeq)
                return;
            if (deleteModal.classList.contains("hidden"))
                return;
            const touched = results.filter(function (r) { return r.total > 0; });
            if (!touched.length)
                return;
            // 仍是同一批待删目标才更新文案（用户可能已取消重开）
            const pendingIds = state.pendingBulkDelete && state.pendingBulkDelete.length
                ? state.pendingBulkDelete.slice().sort().join(",")
                : (state.pendingDelete ? state.pendingDelete.id : "");
            if (!pendingIds || pendingIds !== targets.slice().sort().join(","))
                return;
            const descNode = deleteModal.querySelector("p");
            if (!descNode)
                return;
            if (targets.length === 1) {
                descNode.textContent = "删除后将无法恢复该会话及其历史记录；该会话 " + touched[0].total +
                    " 个文件的版本将同步到全局库，可在文件编辑页面查看 diff，确定继续吗？";
            }
            else {
                const files = touched.reduce(function (n, r) { return n + r.total; }, 0);
                descNode.textContent = "删除后将无法恢复这些会话及其历史记录（含上传数据目录）；所选 " +
                    touched.length + " 个会话（共 " + files + " 个文件）的版本将同步到全局库，可在文件编辑页面查看 diff，确定继续吗？";
            }
        });
    }
    // 删除成功（含幂等 404）后的本地清理：行、缓存、标题覆盖、当前会话择路。
    function applyDeletedSession(pending) {
        if (pending.node)
            pending.node.remove();
        forgetSession(pending.id);
        if (App.sessionGroups)
            App.sessionGroups.removeSession(pending.id);
        delete state.sessionRecency[pending.id];
        const overrides = readTitleOverrides();
        delete overrides[pending.id];
        localStorage.setItem(SESSION_TITLE_KEY, JSON.stringify(overrides));
        if (pending.id === state.sessionId)
            startNewChat();
    }
    async function confirmDeleteSession() {
        // 批量删除：pendingBulkDelete 非空时走批量流程（与单会话共用同一弹窗）
        if (state.pendingBulkDelete) {
            await confirmBulkDelete();
            return;
        }
        if (!state.pendingDelete)
            return;
        const pending = state.pendingDelete;
        deleteConfirm.disabled = true;
        // 先关弹窗再删：删除是幂等操作，会话可能已被删掉（上次成功但响应丢失 /
        // 别的标签页已删 / 后端清理中），继续把弹窗留在前台会让用户以为失败、
        // 反复点确认。关掉后无论成败都有 toast 反馈，失败时行仍在可直接重试。
        closeDeleteModal();
        try {
            await API.deleteSession(pending.id);
            applyDeletedSession(pending);
            toast("会话已删除");
        }
        catch (err) {
            // 404 = 后端已无此会话（已删除/正在清理）：目标状态已达成，按成功处理，
            // 否则会留下“已删但界面仍报错”的不一致。
            if (err && err.status === 404) {
                applyDeletedSession(pending);
                toast("会话已删除");
                return;
            }
            toast("删除失败：" + err.message);
        }
        finally {
            deleteConfirm.disabled = false;
        }
    }
    function markActiveSession() {
        sessionList.querySelectorAll(".session-item").forEach(function (node) {
            node.classList.toggle("active", node.dataset.session === state.sessionId);
        });
        // 分组区内的会话行同步高亮（组内展开时存在同名副本）
        if (App.sessionGroups && App.sessionGroups.markActive)
            App.sessionGroups.markActive(state.sessionId);
    }
    /**
     * 发送消息 / 重命名后立即把该会话插入侧边栏列表并置顶。
     * 纯本地操作：不请求后端 _meta，后端落盘慢也不影响立即显示。
     * 标题策略（SessionListUtils.pickSendTitle）：
     * - { userText }：优先沿用「当前标题」（后端 _meta.title / 标题模型生成 /
     *   手动重命名 / 上次占位）；仅从未见过的会话才用提问前 40 字临时占位，
     *   等标题模型返回后由 applySessionTitle 替换——已有标题不再被本轮提问
     *   文本顶掉（旧行为是每次发送都覆盖为 40 字占位）；
     * - { title }：直接使用指定标题（重命名场景，不截断）并登记到当前标题表。
     * 同时记录本地 recency，后续 loadSessions 重建列表时仍按此排在最前。
     */
    function upsertLocalSession(sessionId, opts) {
        opts = opts || {};
        let title;
        if (opts.userText != null) {
            title = SessionListUtils.pickSendTitle(knownSessionTitle(sessionId), opts.userText, sessionId);
        }
        else {
            title = opts.title || sessionId;
        }
        // 登记本次落定的标题：新会话占位也要记住——下一轮发送继续沿用，
        // 直到标题模型生成（applySessionTitle）或后端 meta 拉取带来更新
        rememberSessionTitle(sessionId, title);
        if (archivedSessionIds.has(sessionId))
            return null;
        state.sessionRecency[sessionId] = { title: title, ts: Date.now() };
        // 数据置顶（扁平/多选统一）：窗口按 lastSortedRows 渲染，必须先同步数据；
        // 后续 loadSessions 按 recency 重建时顺序一致（本会话排最前）。
        lastSortedRows = [{ id: sessionId, title: title, updated: "", created: "" }]
            .concat(lastSortedRows.filter(function (row) { return row.id !== sessionId; }));
        if (bulkMode) {
            // 多选模式：列表为分组视图，退出多选时按最新数据重建；
            // 此处仅同步数据源与分组区
            if (App.sessionGroups)
                App.sessionGroups.upsertRow(sessionId, title);
            return null;
        }
        invalidateFlatRows();
        sessionList.scrollTop = 0;
        renderFlatWindow(true);
        // 分组区同步（标题变化 / 新会话行入库；仅当该会话在分组内才重渲染）
        if (App.sessionGroups)
            App.sessionGroups.upsertRow(sessionId, title);
        markActiveSession();
        return sessionList.querySelector('[data-session="' + sessionId + '"]');
    }
    // ---------- 会话切换 ----------
    // 会话打开请求序号：切会话瞬间旧请求仍可能在途，过期响应直接丢弃
    let sessionOpenSeq = 0;
    async function openInitialSession(rawId) {
        // 启动目标优先级：显式深链 > 上次打开的会话 > 新对话。
        // 深链/记忆 id 都先验成员资格，避免打开幽灵会话建出空历史文件。
        const deep = rawId == null ? "" : String(rawId).trim();
        if (deep && await openValidatedInitialSession(deep))
            return true;
        if (!deep) {
            const remembered = recallOpenSession();
            if (remembered) {
                if (await openValidatedInitialSession(remembered))
                    return true;
                forgetOpenSession(remembered);
            }
        }
        startNewChat();
        return false;
    }
    async function openValidatedInitialSession(id) {
        id = SessionUtils.sanitizeSessionId(id);
        const seq = sessionOpenSeq, previous = state.sessionId;
        const initialInput = input.value;
        try {
            const rows = await fetchSessionSummaries(id);
            // User interaction wins over a late startup lookup. Membership comes
            // from data, never the partly rendered sidebar DOM.
            if (seq !== sessionOpenSeq || state.sessionId !== previous || input.value !== initialInput)
                return false;
            if (Array.isArray(rows) && rows.some((row) => row.id === id)) {
                const row = rows.find((row) => row.id === id);
                if (App.noteSessionArchive)
                    App.noteSessionArchive(id, Boolean(row.archived));
                return openSession(id);
            }
        }
        catch (_) {
            // Never open an unchecked id and create a phantom default history file.
            if (seq === sessionOpenSeq && state.sessionId === previous)
                toast("初始会话暂时无法加载，可稍后从历史列表打开");
        }
        return false;
    }
    // 视图就绪跟踪（重复点击同一会话时跳过重载）：
    //   readySessionId   = 当前聊天区已完整显示的会话（历史渲染完成 / 本地导入预览）
    //   loadingSessionId = 正在加载中的会话（加载期间重复点击同样跳过，防并发重载）
    // 点击判定见 SessionListUtils.shouldOpenSessionOnClick；显式调用 openSession
    // 的路径（删除轮次后重载、流失败对齐、深链启动等）不受影响，始终真实重载。
    let readySessionId = "";
    let loadingSessionId = "";
    // 上次打开的会话（刷新恢复用，ChatGPT 同款）：openSession 成功进入即记，
    // startNewChat（显式新对话/会话删除）清掉；启动无深链时恢复它。
    // 跨用户/已删除等脏数据由成员资格校验 + 加载失败兜底消化，不建幽灵会话。
    const LAST_OPEN_KEY = "ytools-last-open-session";
    function rememberOpenSession(id) {
        try {
            if (id)
                localStorage.setItem(LAST_OPEN_KEY, String(id));
        }
        catch (_) { /* 忽略 */ }
    }
    function recallOpenSession() {
        try {
            const raw = localStorage.getItem(LAST_OPEN_KEY);
            return raw ? SessionUtils.sanitizeSessionId(raw) : "";
        }
        catch (_) {
            return "";
        }
    }
    function forgetOpenSession(onlyId) {
        try {
            if (onlyId == null || localStorage.getItem(LAST_OPEN_KEY) === onlyId) {
                localStorage.removeItem(LAST_OPEN_KEY);
            }
        }
        catch (_) { /* 忽略 */ }
    }
    /**
     * 惰性生成会话 ID：仅在真正产生会话内容时分配（发送消息 / 上传文件）。
     * "新对话"只把 sessionId 置空，不预生成 ID——否则选工具、改参数等操作
     * 携带该 ID 请求后端（如 token_stats），会导致后端创建只有 _meta 的空会话文件。
     */
    function ensureSessionId() {
        if (!state.sessionId) {
            state.sessionId = SessionUtils.sanitizeSessionId(SessionUtils.generateSessionId());
            if (App.terminalJobs)
                App.terminalJobs.noteSessionChanged();
            if (App.taskCosts)
                App.taskCosts.noteSessionChanged();
            if (App.contextPanel)
                App.contextPanel.noteSessionChanged();
            if (App.archives)
                App.archives.syncCurrent();
            // 文件变更徽标事件驱动同步（替代旧 2s 轮询看门狗；未变化时零请求）
            if (App.fileHistory && App.fileHistory.noteSessionChanged)
                App.fileHistory.noteSessionChanged();
        }
        // 首次分配 ID（发送/上传）后聊天区即进入"本会话"视图：标记就绪，
        // 点击侧边栏该行不再整段重载（生成中也不打断当前流式渲染）
        readySessionId = state.sessionId;
        loadingSessionId = "";
        return state.sessionId;
    }
    function startNewChat() {
        sessionOpenSeq++;
        if (App.resetHistoryView)
            App.resetHistoryView();
        // 保存当前会话的输入草稿（文本+附件），再进入"待开始"状态
        App.saveSessionDraft();
        // 新对话时结束进行中的语音输入（识别文本不能串写到新对话的输入框）
        if (App.stopVoiceInput)
            App.stopVoiceInput();
        // 只进入"待开始"状态，不生成本地 ID；首次发送消息时才由 ensureSessionId() 分配
        state.sessionId = null;
        // 显式离开当前会话：清掉“上次打开”记忆，刷新后停留在新对话页
        forgetOpenSession();
        if (App.terminalJobs)
            App.terminalJobs.noteSessionChanged();
        if (App.taskCosts)
            App.taskCosts.noteSessionChanged();
        if (App.contextPanel)
            App.contextPanel.noteSessionChanged();
        if (App.archives)
            App.archives.syncCurrent();
        // 清空视图就绪跟踪：新对话不属于任何已打开会话
        readySessionId = "";
        loadingSessionId = "";
        App.loadWorkDir(); // 新对话未覆盖目录：显示全局默认
        App.loadToolSelection(); // 新对话未覆盖工具：应用全局默认选择
        // 模型面板打开中时按"新对话=全局默认"刷新（否则缓存仍是上一会话的生效选择）
        if (!enhancePanel.classList.contains("hidden"))
            App.openModelPanel();
        state.sessionDocs = [];
        state.todoTodos = [];
        state.todoPanelOpen = false;
        App.renderTodoWidget();
        // 恢复"新对话"的草稿（通常为空；未发送就切走的内容不会丢）
        App.restoreSessionDraft(null);
        App.resetContextTokenStats();
        App.refreshChatModelLabel(); // 新对话回到全局默认（服务端返回全局选择）
        if (App.fileHistory && App.fileHistory.noteSessionChanged)
            App.fileHistory.noteSessionChanged();
        state.hasConversation = false;
        state.importedHistoryText = null;
        if (App.closeModelPanel)
            App.closeModelPanel();
        chatInner.innerHTML = "";
        setEmpty(true);
        App.setSessionTotalTokens(0);
        App.updateExportButton();
        markActiveSession();
        App.loadSessionFiles();
        if (isMobile())
            setSidebarCollapsed(true);
        input.focus();
        App.refreshComposerButtons();
        // 新对话不属于任何会话：清空旧会话残留的引导/队列暂存指示器
        App.renderPendingOutbox();
    }
    $("#newChatBtn").addEventListener("click", startNewChat);
    $("#railNewChat").addEventListener("click", startNewChat);
    // ---------- 多选工具条事件 ----------
    const bulkModeBtn = $("#bulkModeBtn");
    const bulkShareBtn = $("#bulkShareBtn");
    const bulkDeleteBtn = $("#bulkDeleteBtn");
    if (bulkModeBtn) {
        // 同一按钮：未进入时→进入多选；进入后按钮文案为「取消多选」→退出
        bulkModeBtn.addEventListener("click", function () {
            if (bulkMode)
                exitBulkMode();
            else
                enterBulkMode();
        });
    }
    if (bulkShareBtn)
        bulkShareBtn.addEventListener("click", bulkShareSessions);
    if (bulkDeleteBtn)
        bulkDeleteBtn.addEventListener("click", openBulkDeleteModal);
    const bulkSelectAllBtn = $("#bulkSelectAllBtn");
    if (bulkSelectAllBtn)
        bulkSelectAllBtn.addEventListener("click", toggleBulkSelectAll);
    initSessionTimeFilter();
    // ---------- 最近列表时间段筛选 UI ----------
    // 「最近」标题行右侧筛选按钮 + 下拉面板：预设（近一周/近一月/近三月/
    // 全部时间）+ 自定义起止日期。选择后即时过滤并持久化，下次打开沿用。
    function initSessionTimeFilter() {
        try {
            initSessionTimeFilterUi();
        }
        catch (_) { /* 单测 mock 环境缺 DOM API：筛选 UI 不可用，后端列表不受影响 */ }
    }
    function initSessionTimeFilterUi() {
        const head = $("#sessionHead");
        if (!head || typeof head.appendChild !== "function")
            return;
        const btn = el("button", "session-time-filter-btn");
        btn.type = "button";
        btn.id = "sessionTimeFilterBtn";
        const allBtn = $("#bulkSelectAllBtn");
        if (allBtn && typeof head.insertBefore === "function")
            head.insertBefore(btn, allBtn);
        else
            head.appendChild(btn);
        const panel = el("div", "session-time-panel");
        panel.id = "sessionTimePanel";
        panel.setAttribute("hidden", "");
        head.appendChild(panel);
        const presets = [["week", "近一周"], ["month", "近一月"], ["quarter", "近三月"], ["all", "全部时间"]];
        const presetRow = el("div", "session-time-presets");
        presets.forEach(function (pair) {
            const b = el("button", "session-time-preset");
            b.type = "button";
            b.textContent = pair[1];
            b.dataset.preset = pair[0];
            b.addEventListener("click", function () {
                sessionTimeFilter.preset = pair[0];
                saveSessionTimeFilter();
                syncSessionTimeFilterUi();
                renderSessionItems();
                closeSessionTimePanel();
            });
            presetRow.appendChild(b);
        });
        panel.appendChild(presetRow);
        const customRow = el("div", "session-time-custom");
        const startInput = document.createElement("input");
        startInput.type = "date";
        startInput.className = "session-time-date";
        startInput.setAttribute("aria-label", "开始日期");
        const endInput = document.createElement("input");
        endInput.type = "date";
        endInput.className = "session-time-date";
        endInput.setAttribute("aria-label", "结束日期");
        const applyBtn = el("button", "session-time-apply");
        applyBtn.type = "button";
        applyBtn.textContent = "应用";
        applyBtn.addEventListener("click", function () {
            const start = startInput.value || "";
            const end = endInput.value || "";
            if (start && end && start > end) {
                toast("开始日期不能晚于结束日期");
                return;
            }
            sessionTimeFilter.preset = (start || end) ? "custom" : "all";
            sessionTimeFilter.start = start;
            sessionTimeFilter.end = end;
            saveSessionTimeFilter();
            syncSessionTimeFilterUi();
            renderSessionItems();
            closeSessionTimePanel();
        });
        customRow.appendChild(startInput);
        customRow.appendChild(el("span", "session-time-sep", "–"));
        customRow.appendChild(endInput);
        customRow.appendChild(applyBtn);
        panel.appendChild(customRow);
        function openSessionTimePanel() {
            // 打开时回填当前值：自定义显示起止，预设显示其对应日期（可改，改后即转自定义）
            const range = sessionTimeRange();
            if (sessionTimeFilter.preset === "custom") {
                startInput.value = sessionTimeFilter.start || "";
                endInput.value = sessionTimeFilter.end || "";
            }
            else if (range) {
                startInput.value = msToDateInput(range.fromMs);
                endInput.value = msToDateInput(range.toMs);
            }
            else {
                startInput.value = "";
                endInput.value = "";
            }
            panel.querySelectorAll(".session-time-preset").forEach(function (b) {
                b.classList.toggle("is-active", b.dataset.preset === sessionTimeFilter.preset);
            });
            panel.removeAttribute("hidden");
        }
        function closeSessionTimePanel() {
            panel.setAttribute("hidden", "");
        }
        function syncSessionTimeFilterUi() {
            const label = SessionListUtils.describeTimeFilter(sessionTimeFilter);
            btn.textContent = label + " ▾";
            btn.classList.toggle("is-active", isTimeFilterActive());
            // title 带上完整范围：按钮在窄侧边栏内会被省略号截断，悬浮可看全
            btn.title = isTimeFilterActive()
                ? label + "（点击更改筛选范围）"
                : "全部时间（点击按时间段筛选）";
        }
        btn.addEventListener("click", function (event) {
            event.stopPropagation();
            if (panel.hasAttribute("hidden"))
                openSessionTimePanel();
            else
                closeSessionTimePanel();
        });
        panel.addEventListener("mousedown", function (event) { event.stopPropagation(); });
        document.addEventListener("mousedown", function (event) {
            if (!panel.hasAttribute("hidden") && !panel.contains(event.target) && event.target !== btn)
                closeSessionTimePanel();
        });
        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && !panel.hasAttribute("hidden"))
                closeSessionTimePanel();
        });
        App.closeSessionTimePanel = closeSessionTimePanel;
        syncSessionTimeFilterUi();
    }
    async function openSession(id, options) {
        const seq = ++sessionOpenSeq;
        if (App.resetHistoryView)
            App.resetHistoryView();
        // 防御性复位：旧会话回放窗口若尚未关闭（切走时其收尾还在路上），
        // 不能让追赶期抑制标志影响新会话的历史渲染（复制按钮定位）。
        if (App.setReplayFastForward)
            App.setReplayFastForward(false);
        // 保存当前会话的输入草稿（文本+附件），再切换到目标会话
        App.saveSessionDraft();
        // 切换会话时结束进行中的语音输入（识别文本不能串写到另一个会话的输入框）
        if (App.stopVoiceInput)
            App.stopVoiceInput();
        id = SessionUtils.sanitizeSessionId(id);
        state.sessionId = id;
        // 进入真实会话即记为“上次打开”（刷新恢复用；失败分支按 id 清掉，避免脏记忆）。
        rememberOpenSession(id);
        if (App.terminalJobs)
            App.terminalJobs.noteSessionChanged();
        if (App.taskCosts)
            App.taskCosts.noteSessionChanged();
        if (App.contextPanel)
            App.contextPanel.noteSessionChanged();
        if (App.archives)
            App.archives.syncCurrent();
        // 视图就绪跟踪：加载期间同会话的重复点击被跳过；本次加载完成前旧的
        // 就绪标记失效（成功/空/异常分支各自落定最终状态）
        loadingSessionId = id;
        readySessionId = "";
        // 文件变更徽标事件驱动同步（会话切换即刷新一次；未变化时零请求）
        if (App.fileHistory && App.fileHistory.noteSessionChanged)
            App.fileHistory.noteSessionChanged();
        App.loadWorkDir();
        App.loadToolSelection(); // 按会话加载独立工具选择（未覆盖则应用全局默认）
        // 模型面板打开中时按新会话的生效选择刷新
        if (!enhancePanel.classList.contains("hidden"))
            App.openModelPanel();
        // 恢复目标会话的输入草稿（文本+附件；无草稿则清空）
        App.restoreSessionDraft(id);
        App.resetContextTokenStats();
        // 会话切换时同步状态条模型名：显式传 id 强制按目标会话拉取生效选择
        //（会话独立选择 → 全局默认），避免沿用上一会话的模型缓存显示
        App.refreshChatModelLabel(id);
        state.hasConversation = false;
        state.importedHistoryText = null;
        App.updateExportButton();
        markActiveSession();
        if (isMobile())
            setSidebarCollapsed(true);
        chatInner.innerHTML = "";
        App.setSessionTotalTokens(0);
        // 恢复任务计划（会话级，_meta.todo）
        state.todoTodos = [];
        state.todoPanelOpen = false;
        App.renderTodoWidget();
        const archiveReadVersion = archiveVersion;
        if (App.archives)
            App.archives.syncCurrent();
        API.getSessionMeta(id).then(function (meta) {
            if (meta && typeof meta.archived === "boolean" && archiveReadVersion === archiveVersion)
                noteSessionArchive(id, meta.archived);
            // 打开会话即登记后端权威标题：发送消息时优先沿用（不被 40 字占位顶掉）
            if (meta && meta.title) {
                rememberSessionTitle(id, meta.title);
                const row = lastSortedRows.find((item) => item.id === id);
                if (row)
                    row.title = meta.title;
                const item = sessionList.querySelector('[data-session="' + id + '"]');
                if (item)
                    setSessionNameText(item.querySelector(".session-name"), meta.title);
                if (App.sessionGroups && App.sessionGroups.updateRowTitle)
                    App.sessionGroups.updateRowTitle(id, meta.title);
            }
            if (state.sessionId !== id)
                return;
            App.applySessionTodo(meta && meta.todo);
            if (App.taskTemplates)
                App.taskTemplates.restoreDraft(meta, id);
        }).catch(function () { });
        App.loadSessionFiles();
        // 切换会话后按“当前会话”重新计算发送/停止按钮（其他会话后台流式不影响本会话）
        App.refreshComposerButtons();
        // 刷新引导/队列暂存指示器：只显示属于当前会话的条目
        App.renderPendingOutbox();
        try {
            let parsed = App.historyPages ? await App.historyPages.open(id, options) : null;
            // 等待期间用户已切到其他会话，丢弃过期响应，避免误覆盖
            if (seq !== sessionOpenSeq)
                return false;
            if (!parsed) {
                const text = await API.fetchSessionFile(id);
                parsed = await (typeof HistoryParseAsync !== "undefined"
                    ? HistoryParseAsync.parse(text)
                    : HistoryParser.parseHistory(text));
            }
            if (seq !== sessionOpenSeq)
                return false;
            const active = state.activeStream && state.activeStream.sessionId === id ? state.activeStream : null;
            // 当前轮裁剪：原地重发进行中按 replacesRound 区间式撤掉旧轮（不校验文本，
            // 否则编辑改了文本就漏裁，切回后旧轮与新轮重复显示）；其余沿用旧口径
            // （replayComplete 才裁；旧后端/权限恢复段保留历史，避免只剩附接后的少数工具）。
            const visibleRecords = HistoryParser.visibleRecordsForActive(parsed.records, active);
            App.setSessionUsage(parsed.metaUsage);
            App.refreshContextTokenStats(id);
            state.hasConversation = visibleRecords.length > 0 || Boolean(active);
            App.updateExportButton();
            if (visibleRecords.length === 0) {
                setEmpty(!restoreActiveStream(id));
            }
            else {
                setEmpty(false);
                chatInner.innerHTML = "";
                // 不传 replayState：初始打开走分段渲染（末尾 120 条先行，向上滚动
                // 加载更早），flushRenderedTail 内部负责贴底
                App.renderRecords(visibleRecords, options && options.historyMatch ? { historyMatch: options.historyMatch } : undefined);
                restoreActiveStream(id);
                App.rebuildQnav();
                // 恢复持久化暂存（刷新/切回后重建引导/队列/待消费行；已消费残留按 id 核销）
                if (App.loadSessionOutbox)
                    App.loadSessionOutbox(id);
                if (!(options && options.historyMatch))
                    scrollToBottom(true);
            }
            // 历史已完整显示：本会话进入就绪态（重复点击侧边栏行不再重载）
            loadingSessionId = "";
            readySessionId = id;
        }
        catch (err) {
            if (seq !== sessionOpenSeq)
                return false;
            state.hasConversation = false;
            state.importedHistoryText = null;
            App.refreshContextTokenStats(id);
            App.updateExportButton();
            setEmpty(!restoreActiveStream(id));
            toast("历史加载失败：" + err.message);
            // 仅当本请求仍是最新一次打开时才落定就绪跟踪：加载失败不置就绪，
            // 允许再次点击重试（恢复旧行为）；过期响应不得清掉新加载的状态
            if (seq === sessionOpenSeq) {
                loadingSessionId = "";
                readySessionId = "";
                // 加载失败的会话不值得记住（已删除/无权限等），清掉避免刷新后反复撞错；
                // 只清仍指向本 id 的记忆，不动更新切换产生的记忆。
                forgetOpenSession(id);
            }
            return false;
        }
        // 刷新后若同一会话仍有后台生成/压缩任务，自动附接续看
        if (seq === sessionOpenSeq) {
            if (App.permissions && App.permissions.syncPending)
                App.permissions.syncPending(id);
            App.maybeAttachRunningStream(id);
            if (App.maybeAttachRunningCompaction)
                App.maybeAttachRunningCompaction(id);
        }
        return seq === sessionOpenSeq;
    }
    /**
     * 标记某会话的聊天区视图已就绪（重复点击其侧边栏行跳过重载）。
     * 供不经 openSession 却直接铺开内容的路径调用（如 history.js 本地导入预览）。
     */
    function markSessionViewReady(sessionId) {
        if (!sessionId)
            return;
        readySessionId = sessionId;
        loadingSessionId = "";
    }
    function restoreActiveStream(sessionId) {
        const active = state.activeStream;
        if (!active || active.sessionId !== sessionId || active.completed || active.detached)
            return false;
        // 当前轮提问气泡是否已在聊天区：优先按轮次号精确匹配（同文本历史提问
        // 不再误判成本轮；附接回放已按同一规则去重，两处口径一致）。轮次号有效
        // 但未命中 = 本轮尚未落盘（生成中），按未渲染处理（不回退文本比较，
        // 否则会误复用历史中同文本的旧提问节点）；无轮次号时回退文本比较
        // （两侧 trim，与历史回放同口径）
        // 实时创建的气泡有稳定对象身份，即使窗口重建也优先挂回原节点。
        // 轮次确认前按文字查找会误收养历史中的另一条“继续”，导致最新提问丢标。
        let userNode = active.userNode && active.userNode.dataset.historyIndex == null ? active.userNode : active.round != null
            ? chatInner.querySelector('.msg-user[data-round="' + active.round + '"]')
            : null;
        if (!userNode && active.round == null) {
            const wanted = String(active.userText || "").trim();
            if (wanted) {
                userNode = Array.from(chatInner.querySelectorAll(".msg-user"))
                    .find(function (node) {
                    const bubble = node.querySelector(".msg-bubble");
                    return Boolean(bubble) && bubble.textContent.trim() === wanted;
                }) || null;
            }
        }
        if (userNode) {
            // 复用历史渲染的节点：同步回活动流引用（后续补挂入口/重载都以它为准）
            active.userNode = userNode;
        }
        // 中部直播轮（插入/原地重发，_liveMidway）：按轮次插回原位，不 append
        // 到末尾（否则跑到视口外“消失”）。返回 true 表示已处理。
        function reinsertMidway(node) {
            if (!node || !node._liveMidway || node.parentNode === chatInner)
                return false;
            const r = parseInt(node.dataset && node.dataset.round, 10);
            const anchor = !isNaN(r) ? chatInner.querySelector('[data-round="' + (r + 1) + '"]') : null;
            if (anchor && anchor.parentNode === chatInner)
                chatInner.insertBefore(node, anchor);
            else
                chatInner.appendChild(node);
            return true;
        }
        if (active.userNode && active.userNode.parentNode !== chatInner) {
            // 历史渲染清空了聊天区（chatInner.innerHTML=""），把流式节点挂回：
            // 提问气泡必须排在回答容器之前（回答容器可能已在历史渲染中补建）
            if (!reinsertMidway(active.userNode)) {
                if (active.messageNode && active.messageNode.parentNode === chatInner) {
                    chatInner.insertBefore(active.userNode, active.messageNode);
                }
                else {
                    chatInner.appendChild(active.userNode);
                }
            }
        }
        if (active.messageNode && active.messageNode.parentNode !== chatInner) {
            if (!reinsertMidway(active.messageNode)) {
                chatInner.appendChild(active.messageNode);
            }
        }
        const view = App.getHistoryWindow && App.getHistoryWindow();
        const hidden = Boolean(view && view.records && view.end < view.records.length);
        [active.userNode, active.messageNode].forEach(function (node) {
            if (!node)
                return;
            if (node._liveMidway) {
                node.classList.remove("history-live-hidden");
                return;
            }
            node.classList.toggle("history-live-hidden", hidden);
        });
        setEmpty(false);
        App.rebuildQnav();
        // 挂回后立即重建折叠：历史渲染时的同步发生在直播游离期（即使有豁免，
        // 合并位置仍是旧的），不等下一个流事件就把头放回直播容器顶部；
        // 正在看旧历史时跳过（直播隐藏中，返回尾部时由 restoreTail 同步）。
        if (!hidden && App.processGroups)
            App.processGroups.sync(chatInner);
        // 直播容器挂回后轮底汇总块可能错位（挂回前后锚点变化）：立即重同步位置
        if (!hidden && App.roundDiff && typeof App.roundDiff.syncBlocks === "function")
            App.roundDiff.syncBlocks();
        // 模型名刷新已提升到 openSession 主流程（此处不再调用，避免同一次打开重复请求）
        return true;
    }
    function noteSessionArchive(id, archived) {
        const changed = archivedSessionIds.has(id) !== archived;
        if (archived)
            archivedSessionIds.add(id);
        else
            archivedSessionIds.delete(id);
        if (changed) {
            archiveVersion++;
            sessionListLoadSeq++;
            if (archived) {
                delete state.sessionRecency[id];
                bulkSelected.delete(id);
                lastSortedRows = lastSortedRows.filter(function (row) { return row.id !== id; });
                renderSessionItems();
                if (App.sessionGroups)
                    App.sessionGroups.render(lastSortedRows);
            }
        }
        if (App.archives)
            App.archives.syncCurrent();
    }
    function forgetSession(id) {
        noteSessionArchive(id, false);
        delete state.sessionRecency[id];
        currentTitles.delete(id);
        if (bulkMode) {
            lastSortedRows = lastSortedRows.filter(function (row) { return row.id !== id; });
            sessionList.querySelectorAll('.session-item').forEach(function (node) { if (node.dataset.session === id)
                node.remove(); });
        }
        else {
            // 扁平虚拟列表：删数据后重建窗口；被删行在视口上方时回补滚动量，保持视口内容不动
            const before = flatRows();
            let removedIdx = -1;
            for (let i = 0; i < before.length; i++) {
                if (before[i].id === id) {
                    removedIdx = i;
                    break;
                }
            }
            lastSortedRows = lastSortedRows.filter(function (row) { return row.id !== id; });
            invalidateFlatRows();
            if (removedIdx >= 0 && removedIdx < flatWinStart) {
                const stride = flatStrideCache > 0 ? flatStrideCache : FLAT_STRIDE_FALLBACK;
                sessionList.scrollTop = Math.max(0, sessionList.scrollTop - stride);
            }
            renderFlatWindow(true);
        }
        if (App.sessionGroups)
            App.sessionGroups.removeSession(id);
        if (App.archives)
            App.archives.noteDeleted(id);
    }
    App.noteSessionArchive = noteSessionArchive;
    App.forgetSession = forgetSession;
    App.isSessionArchived = function (id) { return archivedSessionIds.has(id); };
    // ---------- 导出（供其它模块经 App.* 调用） ----------
    App.loadSessions = loadSessions;
    App.buildSessionItem = buildSessionItem;
    App.closeSessionMenus = closeSessionMenus;
    App.renameSession = renameSession;
    App.openDeleteModal = openDeleteModal;
    App.closeDeleteModal = closeDeleteModal;
    App.confirmDeleteSession = confirmDeleteSession;
    App.markActiveSession = markActiveSession;
    App.refreshSessionFades = refreshSessionFades;
    App.upsertLocalSession = upsertLocalSession;
    // 标题回填（标题模型/后端 meta）：数据 + 窗口内行，返回行是否存在（chat.js 用）
    App.updateSessionListTitle = updateSessionListTitle;
    // 当前标题登记（后端 _meta.title / 标题模型生成 / 手动重命名）：发送消息时
    // 优先沿用，避免被"提问前 40 字"临时占位覆盖（chat.js 标题回填处调用）
    App.rememberSessionTitle = rememberSessionTitle;
    App.setSessionNameText = setSessionNameText;
    // 标题 hover 跑马灯监听绑定（分组区等其它行容器复用；同一容器只绑一次）
    App.bindTitleMarquee = bindTitleMarquee;
    // 容器整体重建前的跑马灯收尾（容器内含正在滚动的标题时停止复位）
    App.stopTitleMarqueeIn = stopTitleMarqueeIn;
    App.ensureSessionId = ensureSessionId;
    App.startNewChat = startNewChat;
    App.openSession = openSession;
    App.openInitialSession = openInitialSession;
    // 发送确认后登记“上次打开”（新会话首发即记，刷新不丢；后台发送不调用）
    App.rememberOpenSession = rememberOpenSession;
    // 视图就绪标记（本地导入预览等直接铺开内容的路径调用；重复点击守卫依据）
    App.markSessionViewReady = markSessionViewReady;
    App.restoreActiveStream = restoreActiveStream;
    // 多选批量操作（分享 zip / 删除）
    App.enterBulkMode = enterBulkMode;
    App.exitBulkMode = exitBulkMode;
    App.bulkShareSessions = bulkShareSessions;
    App.openBulkDeleteModal = openBulkDeleteModal;
    // 分组数据变化时的多选视图刷新（session_groups.js 调用；非多选时无操作）
    App.refreshBulkGroupedView = function () {
        if (!bulkMode)
            return;
        renderSessionItems();
        refreshSessionFades();
        reapplySessionFilter();
    };
    // 搜索过滤联动（core.js filterSessions 调用；可见集变化后刷新总控按钮状态）
    App.updateBulkSelectAllBtn = updateBulkSelectAllBtn;
})(window.App);
