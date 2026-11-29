"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

// 分组隐藏/显示（类资源管理器）：默认过滤隐藏分组，眼睛按钮切换显示模式，
// 单个分组经 … 菜单隐藏/取消隐藏（乐观更新 + 失败回滚），显示模式记 localStorage。
const SOURCE = fs.readFileSync(path.join(__dirname, "../js/app/session_groups.js"), "utf8");
const UTILS = require("../js/session_group_utils.js");

function setup(api, seed) {
  const dom = new JSDOM(
    "<div id=\"sessionGroups\">" +
      "<div id=\"sessionGroupsHead\"><span id=\"sessionGroupsCount\"></span>" +
      "<button id=\"sessionGroupHiddenBtn\"></button>" +
      "<button id=\"sessionGroupAddBtn\"></button></div>" +
      "<div id=\"sessionGroupsBody\"></div>" +
    "</div><div id=\"sessionList\"></div>",
    { runScripts: "outside-only", url: "http://localhost/" },
  );
  const { window } = dom;
  const { document } = window;
  if (seed && seed.showHidden) {
    window.localStorage.setItem("ytools-session-groups-show-hidden", "1");
  }
  const toasts = [];
  window.App = {
    state: { sessionId: "s" },
    sessionList: document.querySelector("#sessionList"),
    $: function (sel) { return document.querySelector(sel); },
    el: function (tag, cls, text) {
      const n = document.createElement(tag);
      if (cls) n.className = cls;
      if (text != null) n.textContent = text;
      return n;
    },
    toast: function (msg) { toasts.push(String(msg)); },
    buildSessionItem: function (id, title) {
      const item = document.createElement("div");
      item.className = "session-item";
      item.dataset.session = id;
      const name = document.createElement("span");
      name.className = "session-name";
      name.textContent = title || id;
      item.appendChild(name);
      return item;
    },
    bindTitleMarquee: function () {},
    refreshBulkGroupedView: function () {},
    stopTitleMarqueeIn: function () {},
    closeSessionMenus: function () {},
  };
  window.API = api;
  window.SessionGroupUtils = UTILS;
  window.eval(SOURCE);
  return {
    window, document, toasts,
    App: window.App,
    host: document.querySelector("#sessionGroups"),
    body: document.querySelector("#sessionGroupsBody"),
    count: document.querySelector("#sessionGroupsCount"),
    eye: document.querySelector("#sessionGroupHiddenBtn"),
    close: () => window.close(),
  };
}

function apiStub(overrides) {
  return Object.assign({
    listSessionGroups: async function () { return { groups: [], assignments: {} }; },
    createSessionGroup: async function () { throw new Error("unexpected create"); },
    assignSessionGroup: async function () { return {}; },
    updateSessionGroup: async function () { return {}; },
    deleteSessionGroup: async function () { return {}; },
  }, overrides || {});
}

async function settle(ticks) {
  for (let i = 0; i < (ticks || 20); i++) await Promise.resolve();
}

function groupNames(x) {
  return Array.from(x.body.querySelectorAll(".session-group .session-group-name"))
    .map(function (n) { return n.textContent; });
}

function click(node, window) {
  node.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
}

function openGroupMenu(x, groupId) {
  const block = x.body.querySelector('[data-group="' + groupId + '"]');
  assert.ok(block, "应找到分组块：" + groupId);
  click(block.querySelector(".session-group-actions"), x.window);
  const menu = x.document.querySelector(".session-group-menu");
  assert.ok(menu, "应弹出分组菜单");
  return menu;
}

function clickMenuItem(menu, label, window) {
  const items = Array.from(menu.querySelectorAll(".menu-item"));
  const target = items.find(function (n) {
    const lab = n.querySelector(".menu-item-label");
    return lab && lab.textContent === label;
  });
  assert.ok(target, "应找到菜单项：" + label);
  click(target, window);
}

test("默认过滤隐藏分组：计数显示 可见/全部", async t => {
  const x = setup(apiStub({
    listSessionGroups: async function () {
      return {
        groups: [
          { id: "g-1", name: "可见组", hidden: false },
          { id: "g-2", name: "隐藏组", hidden: true },
        ],
        assignments: {},
      };
    },
  }));
  t.after(x.close);
  await x.App.sessionGroups.refresh();
  await settle();
  assert.deepEqual(groupNames(x), ["可见组"]);
  assert.equal(x.count.textContent, "1/2");
  assert.equal(x.eye.classList.contains("active"), false);
  assert.equal(x.eye.getAttribute("aria-pressed"), "false");
});

test("缺 hidden 老数据视为可见", async t => {
  const x = setup(apiStub({
    listSessionGroups: async function () {
      return { groups: [{ id: "g-old", name: "老分组" }], assignments: {} };
    },
  }));
  t.after(x.close);
  await x.App.sessionGroups.refresh();
  await settle();
  assert.deepEqual(groupNames(x), ["老分组"]);
  assert.equal(x.count.textContent, "1");
});

test("眼睛按钮：切换显示隐藏分组（淡化）并持久化", async t => {
  const x = setup(apiStub({
    listSessionGroups: async function () {
      return {
        groups: [
          { id: "g-1", name: "可见组", hidden: false },
          { id: "g-2", name: "隐藏组", hidden: true },
        ],
        assignments: {},
      };
    },
  }));
  t.after(x.close);
  await x.App.sessionGroups.refresh();
  await settle();
  assert.deepEqual(groupNames(x), ["可见组"]);

  click(x.eye, x.window);
  await settle();
  assert.deepEqual(groupNames(x), ["可见组", "隐藏组"]);
  const hiddenBlock = x.body.querySelector('[data-group="g-2"]');
  assert.equal(hiddenBlock.classList.contains("is-hidden-group"), true);
  assert.equal(x.eye.classList.contains("active"), true);
  assert.equal(x.eye.title, "隐藏已隐藏的分组");
  assert.equal(x.count.textContent, "2");
  assert.equal(x.window.localStorage.getItem("ytools-session-groups-show-hidden"), "1");
  assert.equal(x.host.classList.contains("pinned"), false, "点眼睛不应触发钉住切换");

  click(x.eye, x.window);
  await settle();
  assert.deepEqual(groupNames(x), ["可见组"]);
  assert.equal(x.eye.classList.contains("active"), false);
  assert.equal(x.window.localStorage.getItem("ytools-session-groups-show-hidden"), "0");
});

test("显示模式跨加载恢复（localStorage 预置）", async t => {
  const x = setup(apiStub({
    listSessionGroups: async function () {
      return {
        groups: [{ id: "g-2", name: "隐藏组", hidden: true }],
        assignments: {},
      };
    },
  }), { showHidden: true });
  t.after(x.close);
  await x.App.sessionGroups.refresh();
  await settle();
  assert.deepEqual(groupNames(x), ["隐藏组"]);
  assert.equal(x.eye.classList.contains("active"), true);
});

test("全部隐藏时显示提示文案", async t => {
  const x = setup(apiStub({
    listSessionGroups: async function () {
      return { groups: [{ id: "g-2", name: "隐藏组", hidden: true }], assignments: {} };
    },
  }));
  t.after(x.close);
  await x.App.sessionGroups.refresh();
  await settle();
  assert.equal(x.body.querySelectorAll(".session-group").length, 0);
  assert.match(x.body.querySelector(".session-groups-empty").textContent, /已隐藏 1 个分组/);
  assert.equal(x.count.textContent, "0/1");
});

test("菜单隐藏/取消隐藏：调 API 并乐观更新", async t => {
  const calls = [];
  const x = setup(apiStub({
    listSessionGroups: async function () {
      return {
        groups: [
          { id: "g-1", name: "甲组", hidden: false },
          { id: "g-2", name: "乙组", hidden: true },
        ],
        assignments: {},
      };
    },
    updateSessionGroup: async function (id, payload) {
      calls.push([id, payload]);
      return {};
    },
  }));
  t.after(x.close);
  await x.App.sessionGroups.refresh();
  await settle();

  // 隐藏可见组：块立即消失
  clickMenuItem(openGroupMenu(x, "g-1"), "隐藏分组", x.window);
  await settle();
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "g-1");
  assert.equal(calls[0][1].hidden, true);
  assert.deepEqual(groupNames(x), []);

  // 显示模式下取消隐藏：块恢复且不再淡化
  click(x.eye, x.window);
  await settle();
  clickMenuItem(openGroupMenu(x, "g-2"), "取消隐藏", x.window);
  await settle();
  assert.equal(calls.length, 2);
  assert.equal(calls[1][0], "g-2");
  assert.equal(calls[1][1].hidden, false);
  const block = x.body.querySelector('[data-group="g-2"]');
  assert.equal(block.classList.contains("is-hidden-group"), false);
});

test("隐藏保存失败：回滚显示并 toast", async t => {
  const x = setup(apiStub({
    listSessionGroups: async function () {
      return { groups: [{ id: "g-1", name: "甲组", hidden: false }], assignments: {} };
    },
    updateSessionGroup: async function () { throw new Error("boom"); },
  }));
  t.after(x.close);
  await x.App.sessionGroups.refresh();
  await settle();

  clickMenuItem(openGroupMenu(x, "g-1"), "隐藏分组", x.window);
  await settle(40);
  assert.deepEqual(groupNames(x), ["甲组"], "失败应回滚恢复显示");
  assert.match(x.toasts.join("\n"), /分组隐藏状态保存失败/);
});
