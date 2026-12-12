const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function loadPrism() {
  const sandbox = { window: {} };
  sandbox.window.Prism = undefined;
  vm.createContext(sandbox);
  for (const f of ['prism-core.min.js', 'prism-python.min.js', 'prism-python-imports.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../js/vendor/prism', f), 'utf8'), sandbox);
  }
  // prism-core 把 Prism 挂到 window（浏览器全局模拟）
  const Prism = sandbox.window.Prism || sandbox.Prism;
  assert.ok(Prism && Prism.languages.python, 'Prism python 应加载成功');
  return Prism;
}

function tokenTypes(Prism, code, lang) {
  const tokens = Prism.tokenize(code, Prism.languages[lang || 'python']);
  const out = [];
  const walk = (t) => {
    if (typeof t === 'string') {
      if (t.trim()) t.trim().split(/\s+/).forEach(w => out.push([w, null]));
    } else {
      const text = (function str(x) {
        if (typeof x === 'string') return x;
        if (Array.isArray(x)) return x.map(str).join('');
        return str(x.content);
      })(t.content);
      out.push([text, t.type]);
      if (Array.isArray(t.content)) t.content.forEach(c => { if (typeof c !== 'string') walk(c); });
    }
  };
  tokens.forEach(walk);
  return out;
}

test('全大写单词(2字符+)命中 caps-constant，单字符不命中', () => {
  const Prism = loadPrism();
  const got = Object.fromEntries(tokenTypes(Prism, 'NUMBER = ENV_VAR + PI + A'));
  assert.equal(got['NUMBER'], 'caps-constant');
  assert.equal(got['ENV_VAR'], 'caps-constant');
  assert.equal(got['PI'], 'caps-constant');
  assert.notEqual(got['A'], 'caps-constant', '单字符不算常量（实际走类名兜底或纯文本）');
});

test('关键字/内建/类名不受 caps 规则影响', () => {
  const Prism = loadPrism();
  const got = Object.fromEntries(tokenTypes(Prism, 'for x in None:\n    len(MyClass)'));
  assert.equal(got['for'], 'keyword');
  assert.equal(got['in'], 'keyword');
  assert.equal(got['None'], 'py-none');
  assert.equal(got['len'], 'py-builtin-type');
  assert.equal(got['MyClass'], 'pascalcase-class');
});

test('C++全大写单词命中 caps-constant（与Python同口径）', () => {
  const sandbox = { window: {} };
  vm.createContext(sandbox);
  for (const f of ['prism-core.min.js', 'prism-clike.min.js', 'prism-c.min.js', 'prism-cpp.min.js', 'prism-c-caps.js']) {
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../js/vendor/prism', f), 'utf8'), sandbox);
  }
  const Prism = sandbox.window.Prism || sandbox.Prism;
  assert.ok(Prism && Prism.languages.cpp, 'Prism cpp 应加载成功');
  const got = Object.fromEntries(tokenTypes(Prism, 'int x = MAX_SIZE + NULL;\nfor (int A = 0; A < N; A++) {}', 'cpp'));
  assert.equal(got['MAX_SIZE'], 'caps-constant');
  assert.equal(got['NULL'], 'caps-constant', 'C固定名单常量统一紫色');
  assert.equal(got['int'], 'keyword');
  assert.equal(got['for'], 'keyword');
  assert.notEqual(got['A'], 'caps-constant', '单字符不算');
  assert.notEqual(got['N'], 'caps-constant', '单字符不算');
});

test('CSS：caps-constant 独立紫色变量（与 constant 解耦）', () => {
  const css = fs.readFileSync(path.join(__dirname, '../css/main.css'), 'utf8');
  assert.match(css, /\.token\.caps-constant\s*\{[^}]*var\(--prism-caps\)/);
  assert.match(css, /--prism-caps:\s*#5a4ae0/);
  assert.match(css, /--prism-caps:\s*#beb7ff/);
  // 浅色 Python/C++ 关键字用深蓝（非纯蓝 #0000ff、非浅蓝 #0070c0）
  assert.match(css, /\.codeblock code\.language-python[^}]*--prism-keyword:\s*#0033b3/);
  assert.match(css, /\.codeblock code\.language-cpp[^}]*--prism-keyword:\s*#0033b3/);
});
