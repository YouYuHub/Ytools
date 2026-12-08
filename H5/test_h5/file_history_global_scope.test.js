"use strict";
// 面板作用域页签（本会话 / 全部文件）：全局库浏览入口。
// jsdom + 构建产物 filehistory.js，API 桩按 session_id 返回不同列表。
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const SOURCE = fs.readFileSync(path.join(__dirname, "../js/app/filehistory.js"), "utf8");
const GLOBAL_ID = "file_global";
const tick = () => new Promise((r) => setTimeout(r, 10));

const SESSION_FILES = [
  { key: "a", path: "/repo/a.py", display_path: "a.py", added: 3, removed: 1 },
];
const GLOBAL_FILES = [
  { key: "a", path: "/repo/a.py", display_path: "a.py", added: 5, removed: 2 },
  { key: "b", path: "/repo/b.md", display_path: "b.md", added: 1, removed: 0 },
];

function setup() {
  const dom = new JSDOM(`<body>
    <button id="fileChangesBtn"><span class="fh-badge hidden"></span></button>
    <div id="fileChangesPanel" class="hidden">
      <div class="fh-panel-head"><strong>文件变更</strong>
        <span class="fh-scope-tabs">
          <button type="button" class="fh-scope-tab is-active" data-fh-scope="session">本会话</button>
          <button type="button" class="fh-scope-tab" data-fh-scope="global">全部文件</button>
        </span>
        <span id="fileChangesStats"></span>
      </div>
      <div id="fileChangesList"></div>
      <div id="fileChangesFoot" class="hidden">
        <span class="fh-foot-actions">
          <span class="fh-filter-wrap">
            <button type="button" id="fileChangesFilterBtn">全部后缀 ▾</button>
            <div id="fileChangesFilterMenu" class="hidden"></div>
          </span>
          <button type="button" id="fileChangesKeepAll">全部保留</button>
          <button type="button" id="fileChangesRevertAll">全部撤回</button>
          <button type="button" id="fileChangesCleanup">清理留档</button>
        </span>
      </div>
    </div>
    <div id="fhConfirmModal" class="hidden">
      <div id="fhConfirmBackdrop"></div>
      <p id="fhConfirmMessage"></p>
      <button id="fhConfirmOk">确定</button>
      <button id="fhConfirmCancel">取消</button>
    </div>
  </body>`, { url: "http://localhost/ui/", runScripts: "outside-only" });
  const w = dom.window;
  const requested = [];
  let openedUrl = "";
  w.API = {
    FILE_HISTORY_GLOBAL_ID: GLOBAL_ID,
    listFileChanges: async (sid) => {
      requested.push(sid);
      const files = sid === GLOBAL_ID ? GLOBAL_FILES : SESSION_FILES;
      return { files: files.slice(), stats: { total: files.length, added: 1, removed: 0 } };
    },
  };
  w.App = {
    state: { sessionId: "s1" },
    el(tag, cls, text) { const n = w.document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; },
    toast() {}, closeMenus() {},
  };
  w.open = (url) => { openedUrl = url; return { opener: 1 }; };
  w.eval(SOURCE);
  w.document.dispatchEvent(new w.Event("DOMContentLoaded"));
  return {
    w, requested,
    opened: () => openedUrl,
    resetRequests: () => { requested.length = 0; },
    stats: () => w.document.getElementById("fileChangesStats").textContent,
    rows: () => Array.from(w.document.querySelectorAll("#fileChangesList .fh-file-name")).map((n) => n.textContent),
    tabActive: (scope) => w.document.querySelector(`[data-fh-scope="${scope}"]`).classList.contains("is-active"),
    bulkHidden: () => ["fileChangesKeepAll", "fileChangesRevertAll", "fileChangesCleanup"]
      .map((id) => w.document.getElementById(id).classList.contains("hidden")),
    clickTab: (scope) => w.document.querySelector(`[data-fh-scope="${scope}"]`).click(),
    openPanel: () => w.document.getElementById("fileChangesBtn").click(),
    close: () => w.close(),
  };
}

test("默认本会话：按 state.sessionId 拉列表", async (t) => {
  const h = setup();
  t.after(h.close);
  await tick();
  h.resetRequests();
  h.openPanel();
  await tick();
  assert.deepEqual(h.requested, ["s1"]);
  assert.deepEqual(h.rows(), ["a.py"]);
  assert.ok(h.tabActive("session"));
  assert.ok(!h.tabActive("global"));
  assert.match(h.stats(), /个未决文件/);
});

test("切到全部文件：按保留字拉全局库，批量按钮隐藏", async (t) => {
  const h = setup();
  t.after(h.close);
  await tick();
  h.resetRequests();
  h.openPanel();
  await tick();
  h.clickTab("global");
  await tick();
  assert.deepEqual(h.requested, ["s1", GLOBAL_ID]);
  assert.deepEqual(h.rows(), ["a.py", "b.md"]);
  assert.ok(h.tabActive("global"));
  assert.deepEqual(h.bulkHidden(), [true, true, true]);
  assert.match(h.stats(), /共 2 个文件/);
});

test("切回本会话：恢复会话请求与按钮", async (t) => {
  const h = setup();
  t.after(h.close);
  await tick();
  h.resetRequests();
  h.openPanel();
  await tick();
  h.clickTab("global");
  await tick();
  h.clickTab("session");
  await tick();
  assert.deepEqual(h.requested, ["s1", GLOBAL_ID, "s1"]);
  assert.deepEqual(h.bulkHidden(), [false, false, false]);
  assert.match(h.stats(), /个未决文件/);
});

test("页签偏好落盘 localStorage", async (t) => {
  const h = setup();
  t.after(h.close);
  h.openPanel();
  await tick();
  h.clickTab("global");
  assert.equal(h.w.localStorage.getItem("ytools-fh-scope"), "global");
  h.clickTab("session");
  assert.equal(h.w.localStorage.getItem("ytools-fh-scope"), "session");
});

test("点文件按当前作用域打开编辑器", async (t) => {
  const h = setup();
  t.after(h.close);
  h.openPanel();
  await tick();
  h.clickTab("global");
  await tick();
  h.w.document.querySelector("#fileChangesList .fh-file-row").click();
  assert.match(h.opened(), new RegExp("session_id=" + GLOBAL_ID + "&key=a"));
});

test("全局空列表文案区分", async (t) => {
  const h = setup();
  t.after(h.close);
  // 抽空全局列表
  GLOBAL_FILES.splice(0, GLOBAL_FILES.length);
  try {
    h.openPanel();
    await tick();
    h.clickTab("global");
    await tick();
    assert.match(h.w.document.querySelector("#fileChangesList").textContent, /全局库还没有文件记录/);
  } finally {
    GLOBAL_FILES.push(
      { key: "a", path: "/repo/a.py", display_path: "a.py", added: 5, removed: 2 },
      { key: "b", path: "/repo/b.md", display_path: "b.md", added: 1, removed: 0 },
    );
  }
});
