const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const src = fs.readFileSync(path.join(__dirname, '../src/app/slash_commands.ts'), 'utf8');

test('/ 文件变更：定位最后一轮轮底块并展开，无块回退累计面板', () => {
  assert.match(src, /id: "changes"[\s\S]*?querySelectorAll\("\.round-diff-inline\[data-round\]"\)/);
  assert.match(src, /blocks\[blocks\.length - 1\]/);
  assert.match(src, /App\.roundDiff\.locate\(round\)/);
  assert.match(src, /App\.fileHistory\) App\.fileHistory\.togglePanel\(\)/);
});

test('/ 菜单项点击阻断冒泡（防面板开完即关）', () => {
  assert.match(src, /button\.addEventListener\("click", function \(e: any\) \{[\s\S]*?stopPropagation\(\);[\s\S]*?execute\(command\);/);
});

test('/ 归档选项改名为搜索归档', () => {
  assert.match(src, /id: "archives", title: "搜索归档"/);
  assert.doesNotMatch(src, /id: "archives", title: "归档会话"/);
});
