"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

// 扁平「最近」列表虚拟滚动：DOM 常驻窗口行（可见区 + 上下 15 overscan），
// N 万行不建 N 个节点；溢出检测只扫窗口节点（旧每批全量扫是 O(N²) 主凶）。
// jsdom 无布局（clientHeight/offsetHeight 均为 0）：走步长 40/视口 600 兜底，
// scrollTop 可赋值模拟滚动；rAF 用手动队列保证确定性。
const SOURCE = fs.readFileSync(path.join(__dirname, "../js/app/sessions.js"), "utf8");

function makeRows(n) {
  const rows = [];
  for (let i = 0; i < n; i++) {
    const day = String((i % 28) + 1).padStart(2, "0");
    rows.push({
      id: "s" + String(i).padStart(3, "0"),
      title: "会话" + i,
      updated_at: "2026-10-" + day + " 12:00:00",
      created_at: "",
    });
  }
  return rows;
}

function setup(summaries, apiOverrides) {
  const dom = new JSDOM(
    "<div id=\"sessionList\" class=\"session-list\"></div>",
    { runScripts: "outside-only", url: "http://localhost/" },
  );
  const { window } = dom;
  const { document } = window;
  const raf = [];
  window.requestAnimationFrame = function (cb) { raf.push(cb); return raf.length; };
  window.cancelAnimationFrame = function (id) { raf[id - 1] = null; };
  const toasts = [];
  const titlesSaved = [];
  window.App = {
    state: { sessionId: "", sessionRecency: {} },
    sessionList: document.querySelector("#sessionList"),
    $: function (sel) {
      const found = document.querySelector(sel);
      if (found) return found;
      // 模块加载期会给若干固定 id 接线：缺失时返回假节点（其它整模块用例同口径）
      const dummy = document.createElement("div");
      dummy.classList.add("test-dummy");
      return dummy;
    },
    el: function (tag, cls, text) {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    toast: function (msg) { toasts.push(String(msg)); },
    readTitleOverrides: function () { return {}; },
    SESSION_TITLE_KEY: "ytools-test-titles",
  };
  window.API = Object.assign({
    listSessionSummaries: async function () { return summaries; },
    updateSessionTitle: async function (id, title) { titlesSaved.push([id, title]); return {}; },
  }, apiOverrides || {});
  window.SessionUtils = require("../js/session_utils.js");
  window.SessionListUtils = require("../js/session_list_utils.js");
  window.eval(SOURCE);
  const list = document.querySelector("#sessionList");
  return {
    window, document, toasts, titlesSaved,
    App: window.App,
    list: list,
    flushRaf: function () {
      const pending = raf.splice(0, raf.length);
      pending.forEach(function (cb) { if (cb) cb(Date.now()); });
    },
    scrollTo: function (top) {
      list.scrollTop = top;
      list.dispatchEvent(new window.Event("scroll", { bubbles: false }));
    },
    rowIds: function () {
      return Array.from(list.querySelectorAll(".session-item"))
        .map(function (n) { return n.dataset.session; });
    },
    spacerHeights: function () {
      return Array.from(list.querySelectorAll(".session-virtual-spacer"))
        .map(function (n) { return n.style.height; });
    },
    close: function () { window.close(); },
  };
}

async function settle(ticks) {
  for (let i = 0; i < (ticks || 20); i++) await Promise.resolve();
}

test("大列表只渲染窗口：100 行常驻 30 行 + 底部占位条", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  // 视口 600/步长 40=15 行 + 上下 15 overscan = [0,30)
  assert.equal(x.list.querySelectorAll(".session-item").length, 30);
  assert.deepEqual(x.spacerHeights(), ["2798px"], "底部占位 (100-30)*40-2");
  // 首行应为 updated_at 最新的会话（s027: 10-28 日）
  assert.equal(x.rowIds()[0], "s027");
});

test("滚动移动窗口：占位条高度精确、总高度与全量一致", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  x.scrollTo(800); // 20 行
  x.flushRaf();
  // start=20-15=5, end=ceil((800+600)/40)+15=50 → [5,50)
  assert.equal(x.list.querySelectorAll(".session-item").length, 45);
  assert.deepEqual(x.spacerHeights(), ["198px", "1998px"]);
  // 总高度 = 100*38 + 99*2 = 3998（与全量渲染精确一致）
  const total = 45 * 38 + 198 + 1998 + (45 + 2 - 1) * 2;
  assert.equal(total, 100 * 38 + 99 * 2);
});

test("同窗口内滚动不重建节点", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  x.scrollTo(10); // 窗口 [0,30) → [0,31)
  x.flushRaf();
  const first = x.list.querySelector(".session-item");
  x.scrollTo(20); // 窗口仍是 [0,31)
  x.flushRaf();
  assert.equal(x.list.querySelector(".session-item"), first, "同窗口应复用节点");
  assert.ok(first.isConnected);
});

test("滚动到底部：只有顶部占位条", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  x.scrollTo(100 * 40 - 600); // maxTop=3400
  x.flushRaf();
  // start=85-15=70, end=min(100, ceil(4000/40)+15)=100 → [70,100)
  assert.equal(x.list.querySelectorAll(".session-item").length, 30);
  assert.deepEqual(x.spacerHeights(), ["2798px"]);
});

test("upsert 置顶：数据+窗口同步、回到顶部", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  x.scrollTo(800);
  x.flushRaf();
  assert.notEqual(x.rowIds()[0], "s-new");
  x.App.upsertLocalSession("s-new", { title: "新会话" });
  assert.equal(x.list.scrollTop, 0);
  assert.equal(x.rowIds()[0], "s-new");
  assert.equal(x.list.querySelector(".session-item .session-name-text").textContent, "新会话");
  // 数据 101 行：底部占位 (101-30)*40-2
  assert.deepEqual(x.spacerHeights(), ["2838px"]);
});

test("删除视口上方行：回补滚动量、视口内容不动", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  x.scrollTo(800);
  x.flushRaf();
  const beforeFirst = x.rowIds()[0];
  // 删窗口上方第 0 行（s027）
  x.App.forgetSession("s027");
  assert.equal(x.list.scrollTop, 760, "回补一行步长");
  assert.equal(x.rowIds()[0], beforeFirst, "视口首行不变");
  assert.ok(!x.rowIds().includes("s027"));
});

test("删除窗口内行：窗口重建补齐", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  const victim = x.rowIds()[5];
  x.App.forgetSession(victim);
  assert.equal(x.list.querySelectorAll(".session-item").length, 30, "窗口补齐一行");
  assert.ok(!x.rowIds().includes(victim));
  assert.deepEqual(x.spacerHeights(), ["2758px"], "数据 99 行：(99-30)*40-2");
});

test("删光最后一行：显示空提示", async t => {
  const x = setup(makeRows(1));
  t.after(x.close);
  await x.App.loadSessions();
  assert.equal(x.list.querySelectorAll(".session-item").length, 1);
  x.App.forgetSession(x.rowIds()[0]);
  assert.equal(x.list.querySelectorAll(".session-item").length, 0);
  assert.equal(x.list.querySelector(".empty-tip").textContent, "暂无历史会话");
});

test("标题回填窗口外行：只更新数据不重载，滚入后显示新标题", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  let calls = 0;
  x.window.API.listSessionSummaries = async function () { calls++; return makeRows(100); };
  await x.App.loadSessions();
  assert.equal(calls, 1);
  // s000 的 updated_at 最旧，排在窗口外
  assert.ok(!x.rowIds().includes("s000"));
  assert.equal(x.App.updateSessionListTitle("s000", "改名后"), true);
  assert.equal(calls, 1, "窗口外行回填不应触发重载");
  assert.equal(x.App.updateSessionListTitle("s-missing", "x"), false);
  // 滚到底部：s000 应带着新标题出现
  x.scrollTo(100 * 40 - 600);
  x.flushRaf();
  const node = x.list.querySelector('[data-session="s000"] .session-name-text');
  assert.ok(node, "滚入后应建行");
  assert.equal(node.textContent, "改名后");
});

test("窗口重建提交重命名编辑态（不丢保存）", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  const item = x.list.querySelector(".session-item");
  const sid = item.dataset.session;
  x.App.renameSession(sid, item);
  const editor = x.list.querySelector(".session-edit input");
  assert.ok(editor, "应进入编辑态");
  editor.value = "滚动时改名";
  x.scrollTo(800);
  x.flushRaf();
  await settle(30);
  assert.deepEqual(x.titlesSaved.map(function (c) { return [c[0], c[1]]; }), [[sid, "滚动时改名"]]);
  assert.equal(x.list.querySelector(".session-edit"), null, "编辑态已提交收尾");
  assert.equal(x.rowIds()[0], sid, "重命名后置顶");
});

test("滚动关闭会话菜单（锚点漂移即关）", async t => {
  const x = setup(makeRows(100));
  t.after(x.close);
  await x.App.loadSessions();
  const actions = x.list.querySelector(".session-item .session-actions");
  actions.dispatchEvent(new x.window.MouseEvent("click", { bubbles: true }));
  assert.ok(x.document.querySelector(".session-menu"), "应弹出菜单");
  x.scrollTo(800);
  x.flushRaf();
  assert.equal(x.document.querySelector(".session-menu"), null, "滚动后菜单应关闭");
});
