"use strict";
/**
 * 轮次汇总 diff（只读）：每轮底部内联汇总块（VSCode 风格）+ 用户消息操作栏「改动」按钮。
 * 数据：rounds_touched（显隐/头部计数缓存）+ round_diff（展开时懒加载内容）；
 * 渲染复用 App.messageDiff.buildDiffView（多文件形态，diff 样式与工具块一致），
 * 不新增渲染代码、不提供任何写操作（保存/回退/保留一律没有）。
 * 块默认折叠（只显示"N 个文件 · M 次修改"头，避免打开会话即 N 次请求）；
 * 展开才请求 round_diff，内容按会话+轮次缓存；展开态跨窗口重建记忆。
 * 事件驱动：会话切换 noteSessionChanged + FileHistorySync 脏标记刷新缓存，
 * 与文件徽标同节流（1500ms），静默期零请求；块位置同步挂在 updateButtons
 * 末尾（用户节点创建/缓存刷新全覆盖）+ 直播恢复/回放裁剪显式 syncBlocks。
 */
window.App = window.App || {};
(function (App) {
    "use strict";
    const el = App.el;
    const state = App.state;
    const REFRESH_MIN_INTERVAL_MS = 1500;
    let touchedByRound = {};
    let cacheSid = null;
    let lastRequestedAt = 0;
    let inflight = null;
    // 展开内容缓存：key=会话:轮次（changes 命中即复用，不再请求）
    let diffCache = {};
    let loadInflight = {};
    // 展开态记忆（窗口重建恢复，上限 500 条，与压缩块选择同口径）
    const openChoices = new Map();
    function api() {
        return window.API;
    }
    function chatInner() {
        return document.getElementById("chatInner");
    }
    function choiceKey(round) {
        return (state.sessionId || "") + ":rounddiff:" + String(round);
    }
    function rememberOpen(round, open) {
        openChoices.set(choiceKey(round), !!open);
        if (openChoices.size > 500)
            openChoices.delete(openChoices.keys().next().value);
    }
    function readOpenChoice(round) {
        const key = choiceKey(round);
        return openChoices.has(key) ? openChoices.get(key) : null;
    }
    /** 按钮显隐：只给缓存命中的轮次显示按钮（无改动轮次隐藏）。 */
    function updateButtons() {
        const inner = chatInner();
        if (!inner)
            return;
        const btns = inner.querySelectorAll(".msg-user-action-btn.msg-user-diff-btn");
        btns.forEach(function (btn) {
            const msg = btn.closest ? btn.closest(".msg-user") : null;
            const round = msg && (msg.dataset.round || (msg._editData && msg._editData.round));
            const hit = round != null && touchedByRound[String(round)];
            btn.classList.toggle("hidden", !hit);
            if (hit) {
                // 不显示轮号：后端轮号≠导航问序号（自动恢复等内部轮无导航号，引导轮一轮多号），
                // 显示任一体系都会与另一边对不上；按钮长在本轮气泡上，“本轮”足矣。
                btn.title = "查看本轮文件改动（" + hit.files + " 个文件）";
            }
        });
        // 轮底汇总块同触发器同步（用户节点创建/缓存刷新/会话切换全覆盖）
        updateInlineBlocks();
    }
    function applyTouched(sid, rounds) {
        const map = {};
        (rounds || []).forEach(function (item) {
            if (!item || item.round == null)
                return;
            map[String(item.round)] = {
                files: Number(item.files) || 0,
                changes: Number(item.changes) || 0,
            };
        });
        touchedByRound = map;
        cacheSid = sid;
        updateButtons();
    }
    function refreshTouched(force) {
        const sid = state.sessionId;
        if (!sid)
            return;
        if (!force && sid === cacheSid && Date.now() - lastRequestedAt < REFRESH_MIN_INTERVAL_MS)
            return;
        if (inflight)
            return;
        const client = api();
        if (!client || !client.fileRoundsTouched)
            return;
        lastRequestedAt = Date.now();
        inflight = client.fileRoundsTouched(sid).then(function (data) {
            inflight = null;
            // 会话已切换：丢弃过期响应
            if (state.sessionId !== sid)
                return;
            applyTouched(sid, data && data.rounds);
        }, function () {
            inflight = null;
        });
    }
    function noteSessionChanged() {
        if (state.sessionId === cacheSid) {
            updateButtons();
            return;
        }
        touchedByRound = {};
        cacheSid = null;
        diffCache = {};
        loadInflight = {};
        // 旧会话块立即清除（不等 DOM 重建，避免旧头残留）
        try {
            const inner = chatInner();
            if (inner)
                inner.querySelectorAll(".round-diff-inline").forEach(function (n) { n.remove(); });
        }
        catch (_) { /* 忽略 */ }
        updateButtons();
        refreshTouched(true);
    }
    // ---------- 轮底内联汇总块 ----------
    /** 本轮在 chatInner 的最后一个直接子节点（历史轮=用量行，直播轮=msg 容器）。 */
    function roundAnchor(round) {
        const inner = chatInner();
        if (!inner)
            return null;
        const kids = inner.children;
        let last = null;
        for (let i = 0; i < kids.length; i++) {
            const n = kids[i];
            if (n.nodeType === 1 && n.getAttribute && n.getAttribute("data-round") === String(round) &&
                !(n.classList && n.classList.contains("round-diff-inline")))
                last = n;
        }
        return last;
    }
    function findBlock(round) {
        const inner = chatInner();
        if (!inner)
            return null;
        return inner.querySelector('.round-diff-inline[data-round="' + round + '"]');
    }
    function headerMetaText(round) {
        const cached = diffCache[choiceKey(round)];
        if (cached && cached.sid === state.sessionId && cached.stats && cached.stats.files) {
            return cached.stats.files + " 个文件（+" + (cached.stats.added || 0) + " / -" + (cached.stats.removed || 0) + "）";
        }
        const hit = touchedByRound[String(round)];
        if (!hit)
            return "";
        return hit.files + " 个文件 · " + hit.changes + " 次修改";
    }
    function paintHead(block, round) {
        // 标题固定“文件变更”，不带轮号（轮号体系见 updateButtons 注释）；只刷计数与展开态。
        const meta = block.querySelector ? block.querySelector(".round-diff-inline-meta") : null;
        if (meta)
            meta.textContent = headerMetaText(round);
        const head = block.querySelector ? block.querySelector(".round-diff-inline-head") : null;
        if (head)
            head.setAttribute("aria-expanded", block.open ? "true" : "false");
    }
    function buildBlock(round) {
        const block = el("details", "round-diff-inline");
        block.setAttribute("data-round", String(round));
        const head = el("summary", "round-diff-inline-head");
        head.appendChild(el("span", "round-diff-inline-title", "文件变更"));
        head.appendChild(el("span", "round-diff-inline-meta", headerMetaText(round)));
        block.appendChild(head);
        block.appendChild(el("div", "round-diff-inline-body"));
        block.addEventListener("toggle", function () {
            rememberOpen(round, !!block.open);
            paintHead(block, round);
            if (block.open)
                ensureLoaded(block, round, false);
        });
        if (readOpenChoice(round) === true)
            block.open = true;
        paintHead(block, round);
        return block;
    }
    function renderBodyState(block, text) {
        const body = block.querySelector ? block.querySelector(".round-diff-inline-body") : null;
        if (!body)
            return;
        body.innerHTML = "";
        body.appendChild(el("div", "round-diff-state", text));
    }
    function renderBodyError(block, round, msg) {
        const body = block.querySelector ? block.querySelector(".round-diff-inline-body") : null;
        if (!body)
            return;
        body.innerHTML = "";
        const wrap = el("div", "round-diff-state", "加载失败：" + msg + " ");
        const retry = el("button", "round-diff-retry", "重试");
        retry.type = "button";
        retry.addEventListener("click", function (e) {
            if (e && e.preventDefault)
                e.preventDefault();
            ensureLoaded(block, round, true);
        });
        wrap.appendChild(retry);
        body.appendChild(wrap);
    }
    function renderBody(block, round, cached) {
        const body = block.querySelector ? block.querySelector(".round-diff-inline-body") : null;
        if (!body)
            return;
        body.innerHTML = "";
        block._roundDiffLoadedFor = String(round);
        if (!cached.files.length) {
            body.appendChild(el("div", "round-diff-state", "本轮无文件改动"));
            return;
        }
        body.appendChild(App.messageDiff.buildDiffView({ files: cached.files }));
    }
    /** 展开内容懒加载：缓存命中（changes 一致）直接渲染，否则请求一次。 */
    function ensureLoaded(block, round, force) {
        const num = parseInt(round, 10);
        if (!(num >= 1))
            return;
        const key = choiceKey(round);
        const hit = touchedByRound[String(round)];
        const cached = diffCache[key];
        if (!force && cached && cached.sid === state.sessionId && hit && cached.changes === hit.changes) {
            // 编程式 open 会异步再触发一次 toggle：已渲染过就跳过重建（只刷头）
            const body = block.querySelector ? block.querySelector(".round-diff-inline-body") : null;
            if (block._roundDiffLoadedFor !== String(round) || !body || !body.children.length) {
                renderBody(block, round, cached);
            }
            paintHead(block, round);
            return;
        }
        if (loadInflight[key])
            return;
        const client = api();
        if (!client || !client.fileRoundDiff || !App.messageDiff) {
            renderBodyState(block, "加载组件缺失");
            return;
        }
        loadInflight[key] = true;
        if (!cached || cached.sid !== state.sessionId)
            renderBodyState(block, "加载中…");
        const sid = state.sessionId;
        client.fileRoundDiff(sid, num).then(function (data) {
            loadInflight[key] = false;
            if (!block.isConnected || state.sessionId !== sid)
                return;
            // 块已被重编号（插入后移）：内容归属漂移，丢弃本次结果等下次同步
            if (block.getAttribute("data-round") !== String(round))
                return;
            const files = (data && data.files) || [];
            const stats = (data && data.stats) || {};
            diffCache[key] = { sid: sid, changes: hit ? hit.changes : -1, stats: stats, files: files };
            renderBody(block, round, diffCache[key]);
            paintHead(block, round);
        }, function (err) {
            loadInflight[key] = false;
            if (!block.isConnected || state.sessionId !== sid)
                return;
            const msg = (err && (err.detail || err.message)) || "加载失败";
            renderBodyError(block, round, msg);
        });
    }
    /**
     * 轮底块全量同步（幂等）：清理锚点消失/新鲜数据下无改动的块；
     * 为每个有改动且已渲染的轮次建块并摆到轮底（用量行/直播容器之后）；
     * 展开中的块在改动数变化时刷新内容（直播追加工具时跟进）。
     */
    function updateInlineBlocks() {
        const inner = chatInner();
        if (!inner || !App.messageDiff)
            return;
        const sid = state.sessionId;
        const fresh = !!sid && sid === cacheSid;
        Array.from(inner.querySelectorAll(".round-diff-inline[data-round]")).forEach(function (block) {
            const r = block.getAttribute("data-round");
            if (!roundAnchor(r)) {
                block.remove();
                return;
            }
            if (fresh && !touchedByRound[String(r)])
                block.remove();
        });
        Object.keys(touchedByRound).forEach(function (r) {
            const anchor = roundAnchor(r);
            if (!anchor || !anchor.parentNode)
                return; // 本轮未渲染（分页窗口外）
            let block = findBlock(r);
            if (!block) {
                block = buildBlock(r);
                anchor.parentNode.insertBefore(block, anchor.nextSibling);
                if (block.open)
                    ensureLoaded(block, r, false); // 恢复展开态：缓存命中即渲染
            }
            else {
                // 同轮重复块清理（窗口恢复曾把游离旧块补回，与新建块并存）：只留首个
                Array.from(inner.querySelectorAll('.round-diff-inline[data-round="' + r + '"]')).forEach(function (dup) {
                    if (dup !== block)
                        dup.remove();
                });
                // 插入重编号导致内容归属漂移：清掉旧轮内容回懒加载
                if (block._roundDiffLoadedFor != null && String(block._roundDiffLoadedFor) !== String(r)) {
                    block._roundDiffLoadedFor = null;
                    const body = block.querySelector ? block.querySelector(".round-diff-inline-body") : null;
                    if (body)
                        body.innerHTML = "";
                }
                if (block.previousElementSibling !== anchor)
                    anchor.parentNode.insertBefore(block, anchor.nextSibling);
                paintHead(block, r);
                if (block.open)
                    ensureLoaded(block, r, false);
            }
        });
    }
    /** 「改动」按钮入口：滚动到轮底块并展开；块不存在时回退弹窗。 */
    function locate(round) {
        const num = parseInt(round, 10);
        if (!(num >= 1))
            return;
        const inner = chatInner();
        const block = inner ? inner.querySelector('.round-diff-inline[data-round="' + num + '"]') : null;
        if (!block) {
            open(round);
            return;
        }
        if (!block.open)
            block.open = true;
        // 编程式 open 不一定触发 toggle（如 jsdom）：手动补一次记忆+加载（幂等）
        rememberOpen(num, true);
        paintHead(block, num);
        ensureLoaded(block, num, false);
        try {
            if (block.scrollIntoView)
                block.scrollIntoView({ block: "nearest", behavior: "smooth" });
        }
        catch (_) {
            try {
                if (block.scrollIntoView)
                    block.scrollIntoView();
            }
            catch (_) { /* 无滚动环境 */ }
        }
        block.classList.add("is-flash");
        try {
            if (typeof setTimeout !== "undefined") {
                setTimeout(function () { block.classList.remove("is-flash"); }, 900);
            }
        }
        catch (_) { /* 无定时器环境保持高亮 */ }
    }
    // ---------- 弹窗（locate 回退路径保留） ----------
    function modalEls() {
        return {
            modal: document.getElementById("roundDiffModal"),
            title: document.getElementById("roundDiffTitle"),
            body: document.getElementById("roundDiffBody"),
        };
    }
    function close() {
        const { modal, body } = modalEls();
        if (!modal)
            return;
        modal.classList.add("hidden");
        modal.setAttribute("aria-hidden", "true");
        if (body)
            body.innerHTML = "";
    }
    function showState(html) {
        const { body } = modalEls();
        if (!body)
            return;
        body.innerHTML = "";
        const div = el("div", "round-diff-state", html);
        body.appendChild(div);
    }
    function open(round) {
        const num = parseInt(round, 10);
        if (!(num >= 1))
            return;
        const { modal, title } = modalEls();
        const client = api();
        if (!modal || !client || !client.fileRoundDiff || !App.messageDiff)
            return;
        if (title)
            title.textContent = "本轮文件改动";
        modal.classList.remove("hidden");
        modal.setAttribute("aria-hidden", "false");
        showState("加载中…");
        const sid = state.sessionId;
        client.fileRoundDiff(sid, num).then(function (data) {
            if (state.sessionId !== sid) {
                close();
                return;
            } // 会话已切换
            const files = (data && data.files) || [];
            if (!files.length) {
                showState("本轮无文件改动");
                return;
            }
            const { body } = modalEls();
            if (!body)
                return;
            body.innerHTML = "";
            const stats = data.stats || {};
            if (stats.files) {
                const bar = el("div", "round-diff-stats");
                bar.textContent = stats.files + " 个文件（+" + (stats.added || 0) + " / -" + (stats.removed || 0) + "）";
                body.appendChild(bar);
            }
            body.appendChild(App.messageDiff.buildDiffView({ files: files }));
        }, function (err) {
            const msg = (err && (err.detail || err.message)) || "加载失败";
            showState("加载失败：" + msg + "（可关闭重试）");
        });
    }
    App.roundDiff = {
        open: open,
        close: close,
        locate: locate,
        refresh: function () { refreshTouched(true); },
        noteFileChanged: function () { refreshTouched(false); },
        updateButtons: updateButtons,
        syncBlocks: updateInlineBlocks,
        noteSessionChanged: noteSessionChanged,
    };
    document.addEventListener("DOMContentLoaded", function () {
        const backdrop = document.getElementById("roundDiffBackdrop");
        const closeBtn = document.getElementById("roundDiffClose");
        if (backdrop)
            backdrop.addEventListener("click", close);
        if (closeBtn)
            closeBtn.addEventListener("click", close);
        document.addEventListener("keydown", function (e) {
            if (e.key === "Escape") {
                const modal = document.getElementById("roundDiffModal");
                if (modal && !modal.classList.contains("hidden")) {
                    e.stopPropagation();
                    close();
                }
            }
        });
        // 文件链变更 → 刷新触碰缓存（与徽标同源事件）
        try {
            const sync = window.FileHistorySync;
            if (sync)
                sync.subscribe(function () { refreshTouched(false); });
        }
        catch (_) { /* 无同步器时仅靠会话切换刷新 */ }
        window.addEventListener("focus", function () { refreshTouched(false); });
        noteSessionChanged();
    });
})(window.App);
