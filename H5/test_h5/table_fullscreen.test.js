const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { JSDOM } = require('jsdom');

try {
  global.katex = require(path.join(__dirname, '..', 'js', 'vendor', 'katex', 'katex.min.js'));
} catch (_) { /* 无 katex：降级路径 */ }
global.DOMPurify = require('dompurify')(new JSDOM('').window);
const Markdown = require(path.join(__dirname, '..', 'js', 'markdown.js'));

const TABLE = '| 数据集 | shape |\n| --- | --- |\n| load_iris | (150, 4) |';

test('表格操作区含全屏按钮（复制/全屏/更多顺序）', () => {
  const html = Markdown.render('前言\n\n' + TABLE);
  const dom = new JSDOM('<!DOCTYPE html><body>' + html + '</body>');
  const block = dom.window.document.querySelector('.md-table-block');
  assert.ok(block, '应渲染表格块');
  const btns = Array.from(block.querySelectorAll(':scope > .md-table-actions > .md-table-btn, :scope > .md-table-actions > .md-table-more > .md-table-more-btn'))
    .map(b => b.dataset.tableAction);
  assert.deepEqual(btns, ['copy', 'fullscreen', 'more']);
  const full = block.querySelector('[data-table-action="fullscreen"]');
  assert.equal(full.textContent, '全屏');
});

test('点击全屏按钮调用块requestFullscreen；fullscreenchange同步文案', async () => {
  const dom = new JSDOM('<!DOCTYPE html><body>' + Markdown.render(TABLE) + '</body>', { url: 'http://localhost/' });
  const { window } = dom;
  const { document } = window;
  // 装配 messages_tables 依赖的全局环境
  const sandbox = {
    window, document, navigator: window.navigator,
    Markdown, App: { toast: () => {} }, TableCanvas: {}, API: {},
  };
  sandbox.globalThis = sandbox;
  const vm = require('node:vm');
  vm.createContext(sandbox);
  // 构建产物是裸 IIFE（用 document/window 全局）：在上下文内执行
  const src = fs.readFileSync(path.join(__dirname, '..', 'js', 'app', 'messages_tables.js'), 'utf8');
  vm.runInContext(src, sandbox, { filename: 'messages_tables.js' });

  const block = document.querySelector('.md-table-block');
  const btn = block.querySelector('[data-table-action="fullscreen"]');
  let requested = null;
  block.requestFullscreen = function () { requested = block; return Promise.resolve(); };
  Object.defineProperty(document, 'fullscreenEnabled', { value: true, configurable: true });
  let fsEl = null;
  Object.defineProperty(document, 'fullscreenElement', { get: () => fsEl, configurable: true });

  btn.dispatchEvent(new window.MouseEvent('click', { bubbles: true }));
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(requested, block, '应请求块元素全屏');

  // 进入全屏后文案变「退出全屏」，退出后恢复
  fsEl = block;
  document.dispatchEvent(new window.Event('fullscreenchange'));
  assert.equal(btn.textContent, '退出全屏');
  fsEl = null;
  document.dispatchEvent(new window.Event('fullscreenchange'));
  assert.equal(btn.textContent, '全屏');
});

test('CSS：全屏布局 + 无hover静态行', () => {
  const css = fs.readFileSync(path.join(__dirname, '..', 'css', 'main.css'), 'utf8');
  assert.match(css, /\.md-table-block:fullscreen\s*\{[^}]*display:\s*flex/);
  assert.match(css, /\.md-table-block:fullscreen \.md-table-scroll\s*\{[^}]*overflow:\s*auto/);
  assert.match(css, /@media \(hover: none\)\s*\{[^}]*\.md-table-actions\s*\{[^}]*position:\s*static/);
  assert.match(css, /@container main-area \(max-width: 420px\)\s*\{[^}]*\.md-table-actions\s*\{[^}]*position:\s*static/);
  // 全屏按钮默认隐藏、fullbar 点亮显示；无 hover 全屏底部独占一行；表格纵向安全居中
  assert.match(css, /\.md-table-block:fullscreen \.md-table-actions\s*\{[^}]*opacity:\s*0/);
  assert.match(css, /\.md-table-block:fullscreen\.is-bar-visible \.md-table-actions\s*\{[^}]*opacity:\s*1/);
  assert.match(css, /\.md-table-block:fullscreen \.md-table-scroll table\s*\{[^}]*margin-top:\s*auto/);
});

test('全屏表格接入fullbar：顶部移动点亮、内容区移动收起', async () => {
  const dom = new JSDOM('<!DOCTYPE html><body>' + Markdown.render(TABLE) + '</body>', { url: 'http://localhost/' });
  const { window } = dom;
  const { document } = window;
  const vm = require('node:vm');
  const chatInner = document.createElement('div');
  document.body.appendChild(chatInner);
  const sandbox = {
    window, document, navigator: window.navigator, console,
    setTimeout, clearTimeout,
    App: { el: () => {}, chatInner, toast: () => {} },
    Markdown, ZoomUtils: {},
  };
  sandbox.window.App = sandbox.App;
  vm.createContext(sandbox);
  vm.runInContext(
    fs.readFileSync(path.join(__dirname, '..', 'js', 'app', 'messages_widgets.js'), 'utf8'),
    sandbox, { filename: 'messages_widgets.js' });

  const block = document.querySelector('.md-table-block');
  let fsEl = null;
  Object.defineProperty(document, 'fullscreenElement', { get: () => fsEl, configurable: true });
  const move = (y) => document.dispatchEvent(new window.MouseEvent('mousemove', { bubbles: true, clientY: y }));

  // 进全屏默认隐藏
  fsEl = block;
  document.dispatchEvent(new window.Event('fullscreenchange'));
  assert.equal(block.classList.contains('is-bar-visible'), false);
  // 顶部移动点亮
  move(10);
  assert.equal(block.classList.contains('is-bar-visible'), true);
  // 内容区移动 400ms 后收起（content 一次性倒计时）
  move(500);
  await new Promise(r => setTimeout(r, 600));
  assert.equal(block.classList.contains('is-bar-visible'), false);
  // 退出全屏清理
  fsEl = null;
  document.dispatchEvent(new window.Event('fullscreenchange'));
  assert.equal(block.classList.contains('is-bar-visible'), false);
});
