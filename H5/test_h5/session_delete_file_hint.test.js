"use strict";
// 删除会话确认弹窗的文件版本提示：被删会话确有文件改动时追加全局库说明。
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const SOURCE = fs.readFileSync(path.join(__dirname, "../js/app/sessions.js"), "utf8");
const tick = () => new Promise((r) => setTimeout(r, 10));
const DEFAULT_DESC = "删除后将无法恢复该会话及其历史记录，确定继续吗？";

function setup(fileCounts) {
  const dom = new JSDOM(
    '<div id="sessionList" class="session-list"></div>' +
    '<div id="deleteModal" class="hidden">' +
    '<h3 id="deleteModalTitle">删除会话？</h3><p>' + DEFAULT_DESC + "</p>" +
    '<button id="deleteCancel">取消</button><button id="deleteConfirm">删除</button></div>' +
    '<div id="sessionBulkBar" class="hidden"></div>' +
    '<button id="bulkModeBtn"></button>',
    { runScripts: "outside-only", url: "http://localhost/" },
  );
  const { window } = dom;
  const { document } = window;
  window.App = {
    state: { sessionId: "", sessionRecency: {} },
    sessionList: document.querySelector("#sessionList"),
    deleteModal: document.querySelector("#deleteModal"),
    deleteCancel: document.querySelector("#deleteCancel"),
    deleteConfirm: document.querySelector("#deleteConfirm"),
    $: (sel) => {
      const found = document.querySelector(sel);
      if (found) return found;
      const dummy = document.createElement("div");
      dummy.classList.add("test-dummy");
      return dummy;
    },
    el: (tag, cls, text) => {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    toast() {}, readTitleOverrides: () => ({}), SESSION_TITLE_KEY: "ytools-test-titles",
    isMobile: false, setEmpty() {}, setSidebarCollapsed() {}, scrollToBottom() {},
    enhancePanel() {}, chatInner: document.createElement("div"), input: document.createElement("div"),
  };
  window.API = {
    listSessionSummaries: async () => [
      { id: "s1", title: "会话1", updated_at: "2026-10-01 12:00:00", created_at: "" },
      { id: "s2", title: "会话2", updated_at: "2026-10-02 12:00:00", created_at: "" },
    ],
    listFileChanges: async (sid) => ({
      files: new Array((fileCounts || {})[sid] || 0).fill(0).map((_, i) => ({ key: "k" + i })),
      stats: {},
    }),
    deleteSession: async () => ({}),
  };
  window.SessionUtils = require("../js/session_utils.js");
  window.SessionListUtils = require("../js/session_list_utils.js");
  window.eval(SOURCE);
  return {
    window, document,
    desc: () => document.querySelector("#deleteModal p").textContent,
    close: () => window.close(),
  };
}

test("有文件改动的会话：删除弹窗追加全局库说明", async (t) => {
  const h = setup({ s1: 3 });
  t.after(h.close);
  h.window.App.openDeleteModal("s1", null);
  await tick();
  assert.match(h.desc(), /3 个文件的版本将同步到全局库/);
  assert.match(h.desc(), /可在文件编辑页面查看 diff/);
});

test("无文件改动的会话：保持默认文案", async (t) => {
  const h = setup({});
  t.after(h.close);
  h.window.App.openDeleteModal("s1", null);
  await tick();
  assert.equal(h.desc(), DEFAULT_DESC);
});

test("文件数查询失败：保持默认文案", async (t) => {
  const h = setup({});
  t.after(h.close);
  h.window.API.listFileChanges = async () => { throw new Error("boom"); };
  h.window.App.openDeleteModal("s1", null);
  await tick();
  assert.equal(h.desc(), DEFAULT_DESC);
});

test("批量删除：汇总有改动的会话数与文件数", async (t) => {
  const h = setup({ s1: 2, s2: 0 });
  t.after(h.close);
  await h.window.App.loadSessions();
  await tick();
  h.window.App.enterBulkMode();
  const checks = h.document.querySelectorAll("#sessionList .session-check");
  assert.equal(checks.length, 2);
  checks[0].click();
  checks[1].click();
  h.window.App.openBulkDeleteModal();
  await tick();
  assert.match(h.desc(), /所选 1 个会话（共 2 个文件）的版本将同步到全局库/);
  assert.match(h.desc(), /可在文件编辑页面查看 diff/);
});
