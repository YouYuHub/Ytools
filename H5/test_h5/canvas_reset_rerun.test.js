"use strict";
// 回归：画布「重置」回到初始运行态（免二次运行/免二次确认），重置/停止不退出全屏。
// 对构建产物 H5/js/app/messages_canvas.js 做 jsdom 点击级测试（iframe 不实际执行，
// 只断言父页状态机：确认次数/运行态/iframe 重建/占位文案/全屏恢复）。
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { JSDOM } = require("jsdom");

const SRC = fs.readFileSync(path.join(__dirname, "../js/app/messages_canvas.js"), "utf8");

function harness() {
  const dom = new JSDOM('<!doctype html><html><body><div id="chat"></div></body></html>',
    { runScripts: "outside-only", pretendToBeVisual: true });
  const { window } = dom;
  const chatInner = window.document.getElementById("chat");
  const calls = { confirm: 0, fullscreen: 0 };
  window.confirm = () => { calls.confirm++; return true; };
  window.App = {
    el: (id) => window.document.getElementById(id),
    chatInner,
    zoomScaleOf: () => 1,
    toast: () => {},
  };
  window.Markdown = {
    unescapeHtml: (s) => String(s || ""),
    fullscreenIcons: null,
    renderMermaidInto: () => Promise.resolve(),
  };
  window.eval(SRC);
  const block = window.document.createElement("div");
  block.className = "md-svg-block md-canvas-block";
  block.dataset.svgCode = "console.log('hi');";
  block.dataset.canvasId = "md-canvas-1";
  block.dataset.canvasState = "idle";
  block.innerHTML =
    '<div class="md-svg-head"><div class="md-svg-actions">' +
    '<button type="button" data-canvas-action="run">\u25b6 \u8fd0\u884c</button>' +
    '<button type="button" data-canvas-action="full">\u5168\u5c4f</button>' +
    '<button type="button" data-canvas-action="reset">\u21ba \u91cd\u7f6e</button>' +
    "</div></div>" +
    '<div class="md-svg-view md-canvas-view" data-svg-view="image">' +
    '<div class="md-canvas-placeholder">\u672a\u8fd0\u884c</div></div>';
  chatInner.appendChild(block);
  let mockFS = null;
  block.requestFullscreen = () => { calls.fullscreen++; mockFS = block; return Promise.resolve(); };
  Object.defineProperty(window.document, "fullscreenElement", { configurable: true, get: () => mockFS });
  return {
    window, block, calls,
    setFS: (v) => { mockFS = v; },
    click: (action) => block.querySelector('[data-canvas-action="' + action + '"]').click(),
    frame: () => block.querySelector(".md-canvas-frame"),
    close: () => window.close(),
  };
}

test("运行需一次确认并进入运行态", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  assert.equal(h.calls.confirm, 1);
  assert.equal(h.block.dataset.canvasState, "running");
  assert.ok(h.frame(), "应创建沙箱 iframe");
});

test("重置运行中的块：免确认直接重跑回运行态", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  const oldFrame = h.frame();
  h.click("reset");
  assert.equal(h.calls.confirm, 1, "重置重跑不应二次确认");
  assert.equal(h.block.dataset.canvasState, "running");
  assert.ok(h.frame(), "应重建 iframe");
  assert.notEqual(h.frame(), oldFrame, "旧 iframe 应被换掉");
  assert.equal(h.block.querySelector(".md-canvas-placeholder"), null, "不应留占位");
});

test("重置从未运行的块：保持未运行占位，不执行", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("reset");
  assert.equal(h.calls.confirm, 0);
  assert.equal(h.block.dataset.canvasState, "idle");
  assert.equal(h.frame(), null);
  assert.match(h.block.querySelector(".md-canvas-placeholder").textContent, /未运行/);
});

test("重置已完成的一次性脚本：重跑", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  h.block.dataset.canvasState = "idle"; // 模拟 canvas-done 复位（iframe 仍在）
  const oldFrame = h.frame();
  h.click("reset");
  assert.equal(h.calls.confirm, 1);
  assert.equal(h.block.dataset.canvasState, "running");
  assert.notEqual(h.frame(), oldFrame);
});

test("停止后重置：重跑回运行态", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  h.click("run"); // ■ 停止
  assert.match(h.block.querySelector(".md-canvas-placeholder").textContent, /已停止/);
  h.click("reset");
  assert.equal(h.calls.confirm, 1);
  assert.equal(h.block.dataset.canvasState, "running");
  assert.ok(h.frame());
});

test("停止：回到已停止占位，不重跑", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  h.click("run");
  assert.equal(h.block.dataset.canvasState, "idle");
  assert.equal(h.frame(), null);
  assert.match(h.block.querySelector(".md-canvas-placeholder").textContent, /已停止/);
  assert.equal(h.calls.confirm, 1);
});

test("全屏未丢失时重置/停止不重复请求全屏", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  h.setFS(h.block);
  h.click("reset");
  assert.equal(h.calls.fullscreen, 0, "全屏完好时不应重入");
  h.click("run"); // 停止
  assert.equal(h.calls.fullscreen, 0);
});

test("全屏在 DOM 操作中丢失时重置/停止重新进入", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  h.setFS(h.block);
  // 模拟某些浏览器移除 iframe 时顺带退出全屏
  const frame = h.frame();
  const origRemove = frame.remove.bind(frame);
  frame.remove = () => { origRemove(); h.setFS(null); };
  h.click("reset");
  assert.equal(h.calls.fullscreen, 1, "重置应恢复全屏");
  assert.equal(h.block.dataset.canvasState, "running");
  // 停止路径同样恢复
  const frame2 = h.frame();
  const origRemove2 = frame2.remove.bind(frame2);
  frame2.remove = () => { origRemove2(); h.setFS(null); };
  h.click("run");
  assert.equal(h.calls.fullscreen, 2, "停止应恢复全屏");
  assert.equal(h.block.dataset.canvasState, "idle");
});

test("停止后再点运行免二次确认（canvasApproved 记忆，全屏内不弹框）", async (t) => {
  const h = harness();
  t.after(h.close);
  h.click("run");
  assert.equal(h.calls.confirm, 1);
  assert.equal(h.block.dataset.canvasApproved, "1");
  h.click("run"); // 停止
  assert.equal(h.block.dataset.canvasState, "idle");
  h.click("run"); // 重跑：不再确认
  assert.equal(h.calls.confirm, 1, "二次运行不应再弹确认框");
  assert.equal(h.block.dataset.canvasState, "running");
  assert.ok(h.frame(), "应重建沙箱 iframe");
});
