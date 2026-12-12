const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const { JSDOM } = require('jsdom');

try {
  global.katex = require(path.join(__dirname, '..', 'js', 'vendor', 'katex', 'katex.min.js'));
} catch (_) { /* 无 katex：降级路径 */ }
global.DOMPurify = require('dompurify')(new JSDOM('').window);
const Markdown = require(path.join(__dirname, '..', 'js', 'markdown.js'));

function rowCells(mdRow) {
  const html = Markdown.render('| H1 | H2 | H3 |\n| --- | --- | --- |\n' + mdRow);
  const dom = new JSDOM('<!DOCTYPE html><body>' + html + '</body>');
  return Array.from(dom.window.document.querySelectorAll('tbody td')).map(td => td.textContent);
}

test('公式内裸竖线不拆列（截图用例）', () => {
  assert.deepEqual(rowCells('| 裸竖线 | $|x| + |y|$ | 预期 |'), ['裸竖线', '$|x| + |y|$', '预期']);
});

test('价格 $100 | $200 正常分列（不误保护）', () => {
  assert.deepEqual(rowCells('| 价格 | $100 | $200 |'), ['价格', '$100', '$200']);
});

test('多公式同行各保各的', () => {
  assert.deepEqual(rowCells('| 组合 | $a|b$ 和 $c|d$ | 尾 |'), ['组合', '$a|b$ 和 $c|d$', '尾']);
});

test('行内代码段仍优先保护', () => {
  assert.deepEqual(rowCells('| 代码 | `$|$` | 尾 |'), ['代码', '$|$', '尾']);
});

test('转义竖线行正常', () => {
  const cells = rowCells('| 转义 | $\\|x\\| + \\|y\\|$ | 正常 |');
  assert.equal(cells.length, 3);
  assert.equal(cells[0], '转义');
  assert.equal(cells[2], '正常');
});

test('\\(\\) 行内公式内竖线不拆列', () => {
  const cells = rowCells('| 括号 | \\(|x|\\) | 尾 |');
  assert.equal(cells.length, 3);
  assert.equal(cells[0], '括号');
  assert.equal(cells[2], '尾');
});
