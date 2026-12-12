const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// 从构建产物切片提取纯函数（editor.js 为 IIFE，无导出）
function loadBlockFns() {
  const src = fs.readFileSync(path.join(__dirname, '../js/app/editor.js'), 'utf8');
  const start = src.indexOf('function splitHighlightedLines');
  const end = src.indexOf('/**\n     * 取整块预计算的高亮');
  assert.ok(start > 0 && end > start, '应能定位整块高亮函数切片');
  const slice = src.slice(start, end);
  assert.match(slice, /function highlightBlock/);
  const sandbox = { window: {} };
  vm.createContext(sandbox);
  for (const f of ['prism-core.min.js', 'prism-python.min.js', 'prism-python-imports.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../js/vendor/prism', f), 'utf8'), sandbox);
  }
  vm.runInContext('var Prism = window.Prism || Prism; var BLOCK_HL_MAX_CHARS = 400000;\n' +
    'function prismReady(lang) { return !!(Prism && Prism.languages && Prism.languages[lang]); }\n' +
    slice, sandbox);
  return sandbox;
}

function stripTags(html) {
  return html.replace(/<\/?span[^>]*>/g, '')
    .replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>');
}
function spanBalanced(html) {
  const open = (html.match(/<span /g) || []).length;
  const close = (html.match(/<\/span>/g) || []).length;
  return open === close;
}

test('docstring跨行整体着色：每行自闭合且含py-docstring', () => {
  const sb = loadBlockFns();
  const code = 'class A:\n    """doc第一行\n    第二行\n    """\n    x = 1';
  const r = vm.runInContext('highlightBlock(' + JSON.stringify(code) + ', "python")', sb);
  assert.ok(r, '应返回预计算结果');
  assert.equal(r.html.length, 5);
  assert.equal(r.src.length, 5);
  code.split('\n').forEach((line, i) => assert.equal(r.src[i], line));
  // docstring 三行都应含 py-docstring（不再是 "" 空串 + 游离引号）
  for (const i of [1, 2, 3]) {
    assert.match(r.html[i], /py-docstring/, `第${i}行应整体着色`);
    assert.ok(spanBalanced(r.html[i]), `第${i}行span应自闭合`);
  }
  // 拼接去标签还原原文
  assert.equal(r.html.map(stripTags).join('\n'), code);
  // 非docstring行不受影响
  assert.match(r.html[0], /keyword/);
  assert.match(r.html[4], /number/);
});

test('行数错位/超限/未知语言返回null', () => {
  const sb = loadBlockFns();
  assert.equal(vm.runInContext('highlightBlock("x=1", "no-such-lang")', sb), null);
  assert.equal(vm.runInContext('highlightBlock("x".repeat(400001), "python")', sb), null);
  assert.equal(vm.runInContext('highlightBlock("x=1\\n", "python").html.length', sb), 2);
});

test('cleanHlFor文本一致性：错位自动失配', () => {
  const src = fs.readFileSync(path.join(__dirname, '../js/app/editor.js'), 'utf8');
  const start = src.indexOf('function cleanHlFor');
  const end = src.indexOf('function fileNameOf');
  assert.ok(start > 0 && end > start, '应能定位cleanHlFor切片');
  const sandbox = { st: null };
  vm.createContext(sandbox);
  vm.runInContext('var st = null;\n' + src.slice(start, end) +
    '\nthis.__set = function(v) { st = v; };', sandbox);
  const st = {
    curHl: { src: ['a = 1', 'b = 2'], html: ['<i>1</i>', '<i>2</i>'] },
    baseHl: { src: ['old = 0'], html: ['<i>0</i>'] },
  };
  vm.runInContext('__set(' + JSON.stringify(st).replace(/</g, '\\u003c') + ')', sandbox);
  const q = (row, v) => vm.runInContext(
    'cleanHlFor(' + JSON.stringify(row) + ', ' + JSON.stringify(v) + ')', sandbox);
  assert.equal(q({ kind: 'ctx', newNo: 2 }, 'b = 2'), '<i>2</i>');
  assert.equal(q({ kind: 'ctx', newNo: 2 }, 'b = 3'), null, '文本变化失配');
  assert.equal(q({ kind: 'ctx', newNo: 9 }, 'b = 2'), null, '行号越界失配');
  assert.equal(q({ kind: 'del', oldNo: 1 }, 'old = 0'), '<i>0</i>');
  assert.equal(q({ kind: 'ctx', newNo: 1 }, ''), null, '空行不查');
});
