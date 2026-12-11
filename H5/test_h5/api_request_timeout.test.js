"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { JSDOM } = require("jsdom");

// request() 超时熔断：后端重启窗口期的半开连接会让 fetch 既不成功也不失败
// （等 OS TCP 超时，分钟级），调用方单飞守卫永不释放，页面卡死“加载中”。
// timeoutMs 到时中止并抛可读错误，调用方走正常失败路径（错误态+重试）。
const API_JS = fs.readFileSync(path.join(__dirname, "../js/api.js"), "utf8");

function loadRequest(fetchStub) {
  const start = API_JS.indexOf("async function request(");
  const end = API_JS.indexOf("\n    function terminalSessionQuery(");
  assert.ok(start >= 0 && end > start, "应能切片出 request");
  const box = {
    BASE: "http://test.local",
    fetch: fetchStub,
    AbortController: AbortController,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
  };
  vm.createContext(box);
  vm.runInContext(API_JS.slice(start, end) + "\nthis.request = request;", box);
  return box.request;
}

function hangingFetch() {
  // 模拟半开连接：永不自行 settle，abort 时按真实 fetch 语义拒绝
  return function (url, options) {
    return new Promise(function (_, reject) {
      const sig = options && options.signal;
      if (!sig) return; // 无 signal 则永远挂起（测例只用于有超时场景）
      if (sig.aborted) reject(new Error("aborted"));
      else sig.addEventListener("abort", function () { reject(new Error("aborted")); });
    });
  };
}

test("半开连接在 timeoutMs 内熔断并抛可读错误", async () => {
  const request = loadRequest(hangingFetch());
  const t0 = Date.now();
  await assert.rejects(request("/x", { timeoutMs: 40 }), /请求超时（0s），请重试/);
  assert.ok(Date.now() - t0 < 5000, "应在远小于 TCP 超时的时间内返回");
});

test("正常响应不受超时影响", async () => {
  const seen = [];
  const request = loadRequest(async function (url, options) {
    seen.push(options);
    return { ok: true, json: async () => ({ hello: 1 }) };
  });
  const data = await request("/x", { timeoutMs: 5000 });
  assert.deepEqual(data, { hello: 1 });
  assert.ok(seen[0] && seen[0].signal, "应附带 AbortSignal");
  assert.ok(!("timeoutMs" in seen[0]), "timeoutMs 不应透传给 fetch");
});

test("不传 timeoutMs：行为与原来一致（不注入 signal）", async () => {
  const seen = [];
  const request = loadRequest(async function (url, options) {
    seen.push(options);
    return { ok: true, json: async () => ({}) };
  });
  const opts = { method: "POST" };
  await request("/x", opts);
  assert.equal(seen[0], opts, "应原样透传 options");
  await request("/y");
  assert.equal(seen[1], undefined, "无 options 时保持 undefined");
});

test("外部 signal 取消：透传原始中止错误，不转成超时", async () => {
  const request = loadRequest(hangingFetch());
  const ctrl = new AbortController();
  const pending = assert.rejects(request("/x", { timeoutMs: 10000, signal: ctrl.signal }), /aborted/);
  ctrl.abort();
  await pending;
});

test("fileRoundDiff/fileRoundsTouched 接通超时链路", async t => {
  const dom = new JSDOM("<body></body>", { url: "http://localhost/ui/", runScripts: "outside-only" });
  t.after(() => dom.window.close());
  const w = dom.window;
  const calls = [];
  w.fetch = async function (url, options) {
    calls.push({ url: url, options: options });
    return { ok: true, json: async () => ({}) };
  };
  w.eval(API_JS);
  await w.API.fileRoundDiff("s", 1);
  await w.API.fileRoundsTouched("s");
  assert.equal(calls.length, 2);
  assert.ok(calls.every(c => c.options && c.options.signal), "带超时请求应附带 AbortSignal");
  assert.match(calls[0].url, /round_diff\?session_id=s&round=1/);
  assert.ok(calls.every(c => c.options && c.options.priority === "high"), "diff 请求应带高优先级（刷新洪峰期优先）");
});

test("源码约定：file_diff 读接口超时 30s", () => {
  const src = fs.readFileSync(path.join(__dirname, "../src/api.ts"), "utf8");
  const i1 = src.indexOf("function fileRoundsTouched");
  const i2 = src.indexOf("function fileRoundDiff");
  assert.ok(i1 >= 0 && i2 >= 0);
  assert.match(src.slice(i1, i1 + 300), /timeoutMs:\s*30000/);
  assert.match(src.slice(i2, i2 + 400), /timeoutMs:\s*30000/);
});
