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
 * 末尾（用户节点创建/缓存刷新全覆盖）+ 直播恢复/回放裁剪/渲染收尾显式 syncBlocks。
 * 单文件保留/撤销 + 整轮保留/撤销：二次确认后调 keep/rollback（to_version=from_v）
 * 真实改写文件；已确认文件本地隐藏（localStorage 持久化），整轮完成撤栏。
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
    // 守卫启动时间戳：fetch 自带 30s 超时仍被卡住时（同步抛错/未知 hung），35s 后强制释放。
    let loadStartedAt = {};
    // 缓存世代：插入重编使旧轮号整体失效，旧世代的飞行响应直接丢弃
    // （否则会按过期轮号落缓存/渲染到错轮）。
    let cacheEpoch = 0;
    // 展开态记忆（窗口重建恢复，上限 500 条，与压缩块选择同口径）
    const openChoices = new Map();
    // 已确认（保留/撤销）持久化：localStorage 按会话+轮次记录，避免刷新重建后
    // 已确认的文件重新冒出来。entry = {changes, filesCount, files:[keys], done:[keys]}。
    // done 只在触碰快照一致时有效：轮内新增改动则重置重审；undo 自身追加的版本
    // 由 pendingBump 在下次刷新时精确豁免（响应缺版本号时盲对齐）。
    const DONE_STORE_KEY = "ytools.rounddiff.done.v1";
    const DONE_STORE_MAX_ROUNDS = 200;
    let doneMem = {};
    function doneStorage() {
        try {
            return window.localStorage || null;
        }
        catch (_) {
            return null;
        }
    }
    (function hydrateDoneStore() {
        try {
            const st = doneStorage();
            const raw = st ? st.getItem(DONE_STORE_KEY) : null;
            const obj = raw ? JSON.parse(raw) : null;
            if (obj && typeof obj === "object")
                doneMem = obj;
        }
        catch (_) {
            doneMem = {};
        }
    })();
    function persistDoneStore() {
        try {
            const st = doneStorage();
            if (!st)
                return;
            const keys = Object.keys(doneMem);
            while (keys.length > DONE_STORE_MAX_ROUNDS)
                delete doneMem[keys.shift()];
            st.setItem(DONE_STORE_KEY, JSON.stringify(doneMem));
        }
        catch (_) { /* 持久化失败不影响本次操作（内存照常隐藏） */ }
    }
    function doneStoreKey(round) {
        return (state.sessionId || "") + ":" + String(round);
    }
    function readDoneEntry(round) {
        const e = doneMem[doneStoreKey(round)];
        return e && typeof e === "object" ? e : null;
    }
    function writeDoneEntry(round, entry) {
        const k = doneStoreKey(round);
        delete doneMem[k]; // 刷新插入序（LRU：最近处理的轮次最后被淘汰）
        doneMem[k] = entry;
        persistDoneStore();
    }
    // 待消费的自有版本增量：undo 成功且落点为本轮时 +1（精确值）；响应缺版本号
    // 时记 null（下次刷新盲对齐）。applyTouched 里消费：只有“我追加的版本”被
    // 精确豁免，模型同期写入仍会触发重置重审。
    const pendingBump = {};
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
            // 整轮已确认处理则隐藏入口（块本身同样撤掉，见 updateInlineBlocks）
            const resolved = !!hit && isRoundResolved(round);
            btn.classList.toggle("hidden", !hit || !!resolved);
            if (hit && !resolved) {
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
        // 消费自有版本增量：精确值直接加上（与本次拉到的计数对齐）；null 盲对齐。
        // 之后仍对不上说明轮内有模型新增改动 → 后续渲染自动重置重审。
        Object.keys(pendingBump).forEach(function (rk) {
            const bump = pendingBump[rk];
            delete pendingBump[rk];
            const nhit = map[rk];
            if (!nhit)
                return;
            const entry = readDoneEntry(rk);
            if (!entry)
                return;
            if (bump == null) {
                entry.changes = nhit.changes;
                entry.filesCount = nhit.files;
            }
            else {
                entry.changes += bump;
            }
            writeDoneEntry(rk, entry);
        });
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
        loadStartedAt = {};
        Object.keys(pendingBump).forEach(function (rk) { delete pendingBump[rk]; });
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
    /**
     * 插入重编后的轮号重置（回答轮插入时调用）：插入点之后所有轮次整体 +1，
     * 旧轮号键全部失效。块的 data-round 已由插入手术同步重编，但块闭包轮号、
     * 缓存/守卫键还是旧的——不重置的话，展开重编后的块会请求旧轮号，结果渲染
     * 到错轮或无处可去（末轮每次插入都被平移，受影响最明显）。
     * 处理：世代 +1（飞行中的旧响应直接丢弃）→ 清缓存/守卫/触碰 →
     * 确认态与展开记忆随轮平移（不丢失）→ 移除全部旧块 → 拉新触碰重建。
     */
    function resetForRenumber(insertAfterRound) {
        const cut = parseInt(insertAfterRound, 10);
        if (!(cut >= 0))
            return;
        const sid = state.sessionId || "";
        cacheEpoch += 1;
        diffCache = {};
        loadInflight = {};
        loadStartedAt = {};
        touchedByRound = {};
        Object.keys(lastRendered).forEach(function (k) { delete lastRendered[k]; });
        Object.keys(pendingBump).forEach(function (rk) { delete pendingBump[rk]; });
        shiftKeyedStore(doneMem, sid + ":", cut, function (entry) { return entry; });
        persistDoneStore();
        shiftOpenChoices(sid, cut);
        try {
            const inner = chatInner();
            if (inner)
                inner.querySelectorAll(".round-diff-inline").forEach(function (n) { n.remove(); });
        }
        catch (_) { /* 忽略 */ }
        refreshTouched(true);
    }
    /** 按轮平移普通对象存储（doneMem）：sid 前缀 + 轮号后缀，cut 之后 +1。 */
    function shiftKeyedStore(store, prefix, cut, mapValue) {
        const keys = Object.keys(store);
        if (!keys.length)
            return;
        const next = {};
        keys.forEach(function (k) {
            if (k.indexOf(prefix) !== 0) {
                next[k] = store[k];
                return;
            }
            const num = parseInt(k.slice(prefix.length), 10);
            if (!(num > cut)) {
                next[k] = store[k];
                return;
            }
            next[prefix + String(num + 1)] = mapValue(store[k]);
        });
        Object.keys(store).forEach(function (k) { delete store[k]; });
        Object.keys(next).forEach(function (k) { store[k] = next[k]; });
    }
    /** 按轮平移展开记忆（openChoices 键形如 sid:rounddiff:N）。 */
    function shiftOpenChoices(sid, cut) {
        if (!openChoices.size)
            return;
        const prefix = sid + ":rounddiff:";
        const next = new Map();
        openChoices.forEach(function (v, k) {
            if (k.indexOf(prefix) !== 0) {
                next.set(k, v);
                return;
            }
            const num = parseInt(k.slice(prefix.length), 10);
            next.set(!(num > cut) ? k : prefix + String(num + 1), v);
        });
        openChoices.clear();
        next.forEach(function (v, k) { openChoices.set(k, v); });
    }
    // ---------- 轮底内联汇总块 ----------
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
        if (meta) {
            meta.textContent = headerMetaText(round);
            const prog = doneProgress(round);
            if (prog && prog.done > 0 && prog.done < prog.total) {
                meta.textContent += " · 已处理 " + prog.done + "/" + prog.total + " 个";
            }
        }
        const head = block.querySelector ? block.querySelector(".round-diff-inline-head") : null;
        if (head)
            head.setAttribute("aria-expanded", block.open ? "true" : "false");
    }
    function doneProgress(round) {
        const hit = touchedByRound[String(round)];
        const entry = readDoneEntry(round);
        if (!hit || !entry || !Array.isArray(entry.done) || !entry.done.length)
            return null;
        if (entry.changes !== hit.changes || entry.filesCount !== hit.files)
            return null;
        const total = Array.isArray(entry.files) ? entry.files.length : 0;
        if (!total)
            return null;
        return { done: entry.done.length, total: total };
    }
    function buildBlock(round) {
        const block = el("details", "round-diff-inline");
        block.setAttribute("data-round", String(round));
        // 闭包轮号镜像：data-round 可能被外部 DOM 手术串改，复用时比对自愈
        block._roundDiffRound = String(round);
        const head = el("summary", "round-diff-inline-head");
        head.innerHTML = '<svg class="icon diff-chevron" viewBox="0 0 24 24"><path d="m9 6 6 6-6 6"/></svg>';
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
    function fileKeysOf(files) {
        return (Array.isArray(files) ? files : []).map(function (f) {
            return f && f.key != null ? String(f.key) : "";
        });
    }
    /** 本轮可见（未确认）文件子集；触碰计数变化说明轮内新增改动，重置重审。 */
    function resolveVisibleFiles(round, files) {
        const list = Array.isArray(files) ? files : [];
        lastRendered[choiceKey(round)] = list;
        const keys = fileKeysOf(list);
        const hit = touchedByRound[String(round)];
        if (!hit)
            return { visible: list, total: list.length, doneCount: 0 };
        let entry = readDoneEntry(round);
        if (!entry || entry.changes !== hit.changes || entry.filesCount !== hit.files) {
            entry = { changes: hit.changes, filesCount: hit.files, files: keys, done: [] };
            writeDoneEntry(round, entry);
            return { visible: list, total: list.length, doneCount: 0 };
        }
        entry.files = keys;
        writeDoneEntry(round, entry);
        const doneSet = {};
        (entry.done || []).forEach(function (k) { doneSet[String(k)] = true; });
        const visible = list.filter(function (_f, i) { return !doneSet[keys[i]]; });
        return { visible: visible, total: list.length, doneCount: list.length - visible.length };
    }
    function markFileDone(round, key, totalKeys) {
        const r = String(round);
        const hit = touchedByRound[r];
        const prev = readDoneEntry(r);
        const done = prev && Array.isArray(prev.done) ? prev.done.slice() : [];
        const k = String(key);
        if (done.indexOf(k) < 0)
            done.push(k);
        // 快照记当前触碰计数（操作自身追加的版本由 pendingBump 在下次刷新时精确豁免）
        writeDoneEntry(r, {
            changes: hit ? hit.changes : (prev && prev.changes != null ? prev.changes : 0),
            filesCount: hit ? hit.files : totalKeys.length,
            files: totalKeys.slice(),
            done: done,
        });
    }
    /** 整轮是否已全部确认（且触碰快照一致，无新增改动）。 */
    function isRoundResolved(round) {
        const r = String(round);
        const hit = touchedByRound[r];
        if (!hit)
            return false;
        const entry = readDoneEntry(r);
        if (!entry || !Array.isArray(entry.done))
            return false;
        if (entry.changes !== hit.changes || entry.filesCount !== hit.files)
            return false;
        const files = Array.isArray(entry.files) ? entry.files : [];
        if (!files.length)
            return false;
        return files.every(function (k) { return entry.done.indexOf(String(k)) >= 0; });
    }
    function toast(msg) {
        if (App.toast) {
            try {
                App.toast(msg);
            }
            catch (_) { }
        }
    }
    /** 写操作后的联动刷新：徽标/面板数据 + 触碰缓存 + 跨窗口广播。 */
    function notifyChainChanged() {
        try {
            const sync = window.FileHistorySync;
            if (sync && sync.markDirty)
                sync.markDirty();
        }
        catch (_) { }
        try {
            if (App.fileHistory && App.fileHistory.refreshBadge)
                App.fileHistory.refreshBadge(undefined, true);
        }
        catch (_) { }
        refreshTouched(true);
    }
    function askUserConfirm(message, onConfirm) {
        const ask = App.fileHistory && App.fileHistory.askConfirm;
        // 确认框缺失时宁可中止也不静默执行破坏性操作
        if (typeof ask !== "function") {
            toast("确认组件缺失，操作已中止");
            return;
        }
        ask(message, onConfirm);
    }
    function apiErrorText(err) {
        return (err && (err.detail || err.message)) || "操作失败";
    }
    function fileLabel(file) {
        return (file && (file.display_path || file.path)) || "文件";
    }
    /** 单文件执行（保留/撤销）：返回 {ok, skipped?, error?}，成功即记确认。 */
    function runFileAction(round, act, file, totalKeys) {
        const client = api();
        const key = file && file.key;
        const sid = state.sessionId;
        if (!client || key == null || !sid)
            return Promise.resolve({ ok: false, error: "参数缺失，操作已中止" });
        if (act === "keep") {
            if (!client.fileKeep)
                return Promise.resolve({ ok: false, error: "保留接口不可用" });
            return client.fileKeep(sid, key).then(function () {
                markFileDone(round, key, totalKeys);
                return { ok: true };
            }, function (err) {
                return { ok: false, error: apiErrorText(err) };
            });
        }
        if (file.from_v == null)
            return Promise.resolve({ ok: false, skipped: true, error: "无轮次起点版本" });
        if (!client.fileRollback)
            return Promise.resolve({ ok: false, error: "回退接口不可用" });
        return client.fileRollback(sid, key, { to_version: file.from_v }).then(function (resp) {
            const landed = resp && resp.version ? resp.version.round : null;
            markFileDone(round, key, totalKeys);
            // undo 自身追加一个新版本：落点为本轮则精确 +1 豁免；落点未知则盲对齐；
            // 落点在其它轮不影响本轮快照。模型同期写入仍会触发重置重审。
            const rk = String(round);
            if (landed != null && Number(landed) === Number(round)) {
                // null（盲对齐）优先保留，不被数字覆盖
                if (pendingBump[rk] !== null)
                    pendingBump[rk] = (pendingBump[rk] || 0) + 1;
            }
            else if (landed == null) {
                pendingBump[rk] = null;
            }
            return { ok: true, diskRemoved: !!(resp && resp.disk_removed) };
        }, function (err) {
            return { ok: false, error: apiErrorText(err) };
        });
    }
    function confirmFileAction(round, act, file, btns) {
        const name = fileLabel(file);
        const msg = act === "keep"
            ? "保留后，“" + name + "”的当前版本链将封版锁定（不可再撤回），并以当前内容开启新代基线。此操作不可逆，是否继续？"
            : file.action === "add"
                ? "撤销后，“" + name + "”将恢复为未创建状态（本轮新建的文件），磁盘文件将被删除。此操作不可逆，是否继续？"
                : "撤销后，“" + name + "”将恢复到本轮开始前的版本" +
                    (file.from_v != null ? "（v" + file.from_v + "）" : "") +
                    "，磁盘文件同步改写；本轮及之后对该文件的修改都将被覆盖。此操作不可逆，是否继续？";
        askUserConfirm(msg, function () {
            setBusy(btns, true);
            runFileAction(round, act, file, lastTotalKeys(round)).then(function (r) {
                if (r.ok) {
                    toast((act === "keep" ? "已保留 " : "已撤销 ") + name + (r.diskRemoved ? "（磁盘文件已删除）" : ""));
                }
                else if (!r.skipped) {
                    toast((act === "keep" ? "保留失败：" : "撤销失败：") + r.error);
                }
                afterActionsChanged(round);
            });
        });
    }
    /** 整轮执行：按顺序逐个文件调用，汇总成功/失败/跳过。 */
    function runRoundAction(round, act, files) {
        const list = Array.isArray(files) ? files : [];
        const totalKeys = fileKeysOf(lastRenderedFiles(round));
        const ok = [];
        const failed = [];
        const skipped = [];
        let chain = Promise.resolve(null);
        list.forEach(function (file) {
            chain = chain.then(function () {
                return runFileAction(round, act, file, totalKeys);
            }).then(function (r) {
                if (r.ok)
                    ok.push(fileLabel(file));
                else if (r.skipped)
                    skipped.push(fileLabel(file));
                else
                    failed.push({ name: fileLabel(file), error: r.error });
            });
        });
        return chain.then(function () { return { ok: ok, failed: failed, skipped: skipped }; });
    }
    function confirmRoundAction(round, act, files, btns) {
        const list = Array.isArray(files) ? files : [];
        if (!list.length) {
            toast("没有可处理的文件");
            return;
        }
        const n = list.length;
        const skipped = act === "undo"
            ? list.filter(function (f) { return f.from_v == null; }).length : 0;
        const skipNote = skipped > 0 ? "（其中 " + skipped + " 个无起点版本，将跳过）" : "";
        const msg = act === "keep"
            ? "保留本轮全部 " + n + " 个文件？每个文件的当前版本链都将封版锁定（不可再撤回），并以当前内容开启新代基线。此操作不可逆，是否继续？"
            : "撤销本轮全部 " + n + " 个文件的修改？" + skipNote +
                "每个文件都将恢复到本轮开始前的版本，磁盘文件同步改写；本轮及之后的修改都将被覆盖。此操作不可逆，是否继续？";
        askUserConfirm(msg, function () {
            setBusy(btns, true);
            runRoundAction(round, act, list).then(function (r) {
                const verb = act === "keep" ? "保留" : "撤销";
                let text = "本轮" + verb + "完成：成功 " + r.ok.length + " 个";
                if (r.failed.length)
                    text += "，失败 " + r.failed.length + " 个（" +
                        r.failed.map(function (f) { return f.name + "：" + f.error; }).join("；") + "）";
                if (r.skipped.length)
                    text += "，跳过 " + r.skipped.length + " 个";
                toast(text);
                afterActionsChanged(round);
            });
        });
    }
    function setBusy(btns, busy) {
        (Array.isArray(btns) ? btns : []).forEach(function (b) {
            if (b)
                b.disabled = !!busy;
        });
    }
    // 最近一次渲染的文件清单（整轮操作的 totalKeys 来源；key=会话:轮次）
    const lastRendered = {};
    function lastRenderedFiles(round) {
        return lastRendered[choiceKey(round)] || [];
    }
    function lastTotalKeys(round) {
        return fileKeysOf(lastRenderedFiles(round));
    }
    /** 操作完成后的统一收尾：本地即时隐藏已处理 + 弹窗联动 + 数据刷新。 */
    function afterActionsChanged(round) {
        updateButtons(); // 整轮完成时撤栏+藏按钮
        const block = findBlock(round);
        if (block && block.open) {
            const cached = diffCache[choiceKey(round)];
            if (cached)
                renderBody(block, round, cached);
        }
        if (modalRound != null && String(modalRound) === String(round)) {
            if (isRoundResolved(round))
                close();
            else
                open(modalRound); // 重拉渲染（undo 可能改变本轮内容）
        }
        notifyChainChanged();
    }
    /** 操作条 + 文件 diff 联合渲染（内联块与弹窗共用）。 */
    function renderFilesWithActions(container, round, resolved) {
        const bar = el("div", "round-diff-round-actions");
        const label = el("span", "round-diff-round-label", "本轮 " + resolved.total + " 个文件" +
            (resolved.doneCount > 0 ? "（已处理 " + resolved.doneCount + " 个）" : ""));
        const keepAll = el("button", "round-diff-btn", "保留整轮");
        const undoAll = el("button", "round-diff-btn is-danger", "撤销整轮");
        keepAll.type = "button";
        undoAll.type = "button";
        keepAll.title = "接受本轮全部文件的修改并封版";
        undoAll.title = "把本轮全部文件恢复到本轮开始前的版本";
        keepAll.addEventListener("click", function (e) {
            e.preventDefault();
            e.stopPropagation();
            confirmRoundAction(round, "keep", resolved.visible, [keepAll, undoAll]);
        });
        undoAll.addEventListener("click", function (e) {
            e.preventDefault();
            e.stopPropagation();
            confirmRoundAction(round, "undo", resolved.visible, [keepAll, undoAll]);
        });
        bar.appendChild(label);
        bar.appendChild(keepAll);
        bar.appendChild(undoAll);
        container.appendChild(bar);
        container.appendChild(App.messageDiff.buildDiffView({ files: resolved.visible }, {
            fileActions: function (file, _section, head) {
                const wrap = el("span", "round-diff-file-actions");
                const keep = el("button", "round-diff-btn", "保留");
                const undo = el("button", "round-diff-btn is-danger", "撤销");
                keep.type = "button";
                undo.type = "button";
                keep.title = "接受该文件本轮的修改并封版（之后不可再撤回）";
                if (file.from_v == null) {
                    undo.disabled = true;
                    undo.title = "无轮次起点版本，无法撤销";
                }
                else {
                    undo.title = "将该文件恢复到本轮开始前的版本";
                }
                keep.addEventListener("click", function (e) {
                    e.preventDefault();
                    e.stopPropagation();
                    confirmFileAction(round, "keep", file, [keep, undo]);
                });
                undo.addEventListener("click", function (e) {
                    e.preventDefault();
                    e.stopPropagation();
                    confirmFileAction(round, "undo", file, [keep, undo]);
                });
                wrap.appendChild(keep);
                wrap.appendChild(undo);
                head.appendChild(wrap);
            },
        }));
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
        const files = cached.files || [];
        if (!files.length) {
            body.appendChild(el("div", "round-diff-state", "本轮无文件改动"));
            return;
        }
        const resolved = resolveVisibleFiles(round, files);
        if (!resolved.visible.length) {
            body.appendChild(el("div", "round-diff-state", "本轮文件均已确认处理"));
            return;
        }
        renderFilesWithActions(body, round, resolved);
    }
    /** renderBody 的异常兜底：渲染抛错时显错+重试，不抛未捕获异常、不留半截 DOM。 */
    function safeRenderBody(block, round, cached) {
        try {
            renderBody(block, round, cached);
        }
        catch (err) {
            if (typeof console !== "undefined" && console.warn)
                console.warn("[round-diff] round " + round + " render failed", err);
            renderBodyError(block, round, (err && err.message) || "渲染失败");
        }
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
            // 编程式 open 会异步再触发一次 toggle：已渲染过就跳过重建（只刷头）；
            // 但 body 若只是占位态（加载中/失败/空），必须重建，否则缓存就绪了还卡在占位上。
            const body = block.querySelector ? block.querySelector(".round-diff-inline-body") : null;
            const bodyHasContent = !!body && !!body.children.length && !body.querySelector(".round-diff-state");
            if (block._roundDiffLoadedFor !== String(round) || !bodyHasContent) {
                safeRenderBody(block, round, cached);
            }
            paintHead(block, round);
            return;
        }
        if (loadInflight[key]) {
            // 安全阀：fetch 自带 30s 超时，正常 30s 内必 settle；超过 35s 仍占位说明守卫已卡死
            // （同步抛错/未知 hung），强制释放并继续，避免永久“加载中”。
            const started = loadStartedAt[key] || 0;
            if (started && Date.now() - started > 35000) {
                loadInflight[key] = false;
                delete loadStartedAt[key];
                if (typeof console !== "undefined" && console.warn)
                    console.warn("[round-diff] round " + num + " load guard stuck, force released");
            }
            else {
                return;
            }
        }
        const client = api();
        if (!client || !client.fileRoundDiff || !App.messageDiff) {
            renderBodyState(block, "加载组件缺失");
            return;
        }
        const sid = state.sessionId;
        if (!sid) {
            // 刷新恢复期会话未就绪：不发空会话请求（后端返回空结果会污染缓存并显“无改动”），
            // 会话就绪后块重建/用户重展时再加载
            renderBodyState(block, "会话加载中…");
            return;
        }
        loadInflight[key] = true;
        loadStartedAt[key] = Date.now();
        const epoch = cacheEpoch;
        if (!cached || cached.sid !== state.sessionId)
            renderBodyState(block, "加载中…");
        const fetchStart = (typeof performance !== "undefined" && performance.now) ? performance.now() : 0;
        let promise = null;
        try {
            promise = client.fileRoundDiff(sid, num);
        }
        catch (err) {
            // 同步抛错（如参数异常）：必须清守卫并显错，否则后续全部 early-return 卡死
            loadInflight[key] = false;
            delete loadStartedAt[key];
            renderBodyError(block, round, (err && (err.detail || err.message)) || "加载失败");
            return;
        }
        if (!promise || typeof promise.then !== "function") {
            loadInflight[key] = false;
            delete loadStartedAt[key];
            renderBodyError(block, round, "加载接口返回异常");
            return;
        }
        promise.then(function (data) {
            loadInflight[key] = false;
            delete loadStartedAt[key];
            if (epoch !== cacheEpoch)
                return; // 重编后旧响应直接丢弃（轮号已失效）
            if (fetchStart) {
                const cost = performance.now() - fetchStart;
                // 慢请求打点（>2s）：区分“请求慢”与“渲染慢”，便于定位性能问题
                if (cost > 2000 && typeof console !== "undefined" && console.warn) {
                    console.warn("[round-diff] round " + num + " fetch took " + Math.round(cost) + "ms");
                }
            }
            // 先落缓存再判归属：即使发起块已被重建移除，数据也不丢，新块命中缓存即渲染。
            // （key 含会话，跨会话旧响应落到旧 key，不污染新会话；noteSessionChanged 会整体清掉。）
            const files = (data && data.files) || [];
            const stats = (data && data.stats) || {};
            diffCache[key] = { sid: sid, changes: hit ? hit.changes : -1, stats: stats, files: files };
            if (state.sessionId !== sid)
                return; // 会话已切换：只留缓存，不碰 DOM
            // 渲染目标：发起块（若仍在位）优先，同轮其余块中展开态的一并渲染——
            // 窗口恢复偶发同轮重复块时 findBlock 只命中首个，渲染若落到不可见的
            // 块上，用户眼前的块就永远“加载中”，直到下次 toggle 命中缓存
            // （“多试几次可显示”）。折叠块只刷头，展开时命中缓存。
            collectRoundBlocks(block, round).forEach(function (target) {
                if (!target.open) {
                    paintHead(target, round);
                    return;
                }
                safeRenderBody(target, round, diffCache[key]);
                paintHead(target, round);
            });
        }, function (err) {
            loadInflight[key] = false;
            delete loadStartedAt[key];
            if (epoch !== cacheEpoch)
                return; // 重编后旧响应直接丢弃（轮号已失效）
            if (state.sessionId !== sid)
                return;
            const openTargets = collectRoundBlocks(block, round).filter(function (t) { return t.open; });
            if (!openTargets.length)
                return;
            // 若缓存恰好就绪（并发成功），优先渲染缓存而不是报错
            const nowCached = diffCache[key];
            if (nowCached && nowCached.sid === state.sessionId) {
                openTargets.forEach(function (target) {
                    safeRenderBody(target, round, nowCached);
                    paintHead(target, round);
                });
                return;
            }
            const msg = (err && (err.detail || err.message)) || "加载失败";
            openTargets.forEach(function (target) { renderBodyError(target, round, msg); });
        });
    }
    /** 同轮渲染目标收集：发起块优先去重，其余同轮块按文档序补齐。 */
    function collectRoundBlocks(block, round) {
        const seen = new Set();
        const targets = [];
        if (block && block.isConnected && block.getAttribute
            && block.getAttribute("data-round") === String(round)) {
            targets.push(block);
            seen.add(block);
        }
        const inner = chatInner();
        if (inner) {
            Array.from(inner.querySelectorAll('.round-diff-inline[data-round="' + round + '"]'))
                .forEach(function (b) {
                if (!seen.has(b)) {
                    targets.push(b);
                    seen.add(b);
                }
            });
        }
        return targets;
    }
    /**
     * 轮底块全量同步（幂等）：清理锚点消失/新鲜数据下无改动的块；
     * 为每个有改动且已渲染的轮次建块并摆到轮底（用量行/直播容器之后）；
     * 展开中的块在改动数变化时刷新内容（直播追加工具时跟进）。
     * 单遍实现：一次子节点扫描建锚点表 + 一次块查询按轮分组，避免原先
     * 每轮一次子树扫描（O(轮数×DOM)，活跃轮 1.5s 节奏下会拖慢主线程）。
     */
    function updateInlineBlocks() {
        const inner = chatInner();
        if (!inner || !App.messageDiff)
            return;
        const sid = state.sessionId;
        const fresh = !!sid && sid === cacheSid;
        // 一遍子节点扫描：轮次 → 本轮最后一个直接子节点（跳过汇总块自身）
        const anchorByRound = {};
        const kids = inner.children;
        for (let i = 0; i < kids.length; i++) {
            const n = kids[i];
            if (n.nodeType !== 1 || !n.getAttribute)
                continue;
            if (n.classList && n.classList.contains("round-diff-inline"))
                continue;
            const r = n.getAttribute("data-round");
            if (r != null)
                anchorByRound[String(r)] = n;
        }
        // 一次块查询：按轮分组（文档序，首个为保留块）
        const blocksByRound = {};
        Array.from(inner.querySelectorAll(".round-diff-inline[data-round]")).forEach(function (block) {
            const r = String(block.getAttribute("data-round"));
            (blocksByRound[r] || (blocksByRound[r] = [])).push(block);
        });
        Object.keys(blocksByRound).forEach(function (r) {
            const list = blocksByRound[r];
            if (!anchorByRound[r]) {
                list.forEach(function (b) { b.remove(); });
                return;
            }
            if (fresh && !touchedByRound[r]) {
                list.forEach(function (b) { b.remove(); });
                return;
            }
            // 整轮已确认：撤栏（保留块的移除在第二阶段统一处理，此处只清重复块）
            if (isRoundResolved(r)) {
                list.forEach(function (b) { b.remove(); });
                return;
            }
        });
        Object.keys(touchedByRound).forEach(function (r) {
            if (isRoundResolved(r))
                return; // 整轮已确认：不再建栏
            const anchor = anchorByRound[r];
            if (!anchor || !anchor.parentNode)
                return; // 本轮未渲染（分页窗口外）
            const list = (blocksByRound[r] || []).filter(function (b) { return b.isConnected; });
            let block = list[0] || null;
            // 同轮重复块清理（窗口恢复曾把游离旧块补回，与新建块并存）：只留首个
            for (let i = 1; i < list.length; i++)
                list[i].remove();
            // 闭包/属性分裂自愈：data-round 被外部串改后与 toggle 闭包不一致，
            // 复用会导致请求旧轮/渲染错位，直接重建（新闭包与属性一致）。
            if (block && block._roundDiffRound != null && String(block._roundDiffRound) !== String(r)) {
                block.remove();
                block = null;
            }
            if (!block) {
                block = buildBlock(r);
                anchor.parentNode.insertBefore(block, anchor.nextSibling);
                if (block.open)
                    ensureLoaded(block, r, false); // 恢复展开态：缓存命中即渲染
            }
            else {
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
    let modalRound = null;
    let modalFiles = [];
    function modalEls() {
        return {
            modal: document.getElementById("roundDiffModal"),
            title: document.getElementById("roundDiffTitle"),
            body: document.getElementById("roundDiffBody"),
        };
    }
    function close() {
        const { modal, body } = modalEls();
        modalRound = null;
        modalFiles = [];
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
        modalRound = num;
        modal.classList.remove("hidden");
        modal.setAttribute("aria-hidden", "false");
        showState("加载中…");
        const sid = state.sessionId;
        client.fileRoundDiff(sid, num).then(function (data) {
            if (state.sessionId !== sid) {
                close();
                return;
            } // 会话已切换
            modalFiles = (data && data.files) || [];
            renderModalBody(num, (data && data.stats) || null);
        }, function (err) {
            const msg = (err && (err.detail || err.message)) || "加载失败";
            showState("加载失败：" + msg + "（可关闭重试）");
        });
    }
    function renderModalBody(num, stats) {
        const { body } = modalEls();
        if (!body)
            return;
        body.innerHTML = "";
        const resolved = resolveVisibleFiles(num, modalFiles);
        if (!resolved.visible.length) {
            showState(modalFiles.length ? "本轮文件均已确认处理" : "本轮无文件改动");
            return;
        }
        if (stats && stats.files) {
            const bar = el("div", "round-diff-stats");
            bar.textContent = stats.files + " 个文件（+" + (stats.added || 0) + " / -" + (stats.removed || 0) + "）";
            body.appendChild(bar);
        }
        renderFilesWithActions(body, num, resolved);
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
        resetForRenumber: resetForRenumber,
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
