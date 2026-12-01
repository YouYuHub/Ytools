const test=require('node:test'),assert=require('node:assert/strict');
const fs=require('node:fs'),path=require('node:path'),{JSDOM}=require('jsdom');

function setup(t){
  const dom=new JSDOM('<main></main>',{runScripts:'outside-only'});t.after(()=>dom.window.close());
  const w=dom.window;
  w.App={state:{workDir:'/one'},el(tag,cls,text){const node=w.document.createElement(tag);node.className=cls||'';if(text!=null)node.textContent=text;return node;}};
  w.eval(fs.readFileSync(path.join(__dirname,'../js/app/message_diff.js'),'utf8'));
  return w;
}

test('diff renderer works independently of message orchestration and escapes source text',t=>{
  const w=setup(t), api=w.App.messageDiff;
  const view=api.buildDiffView({diff:'--- a/x.js\n+++ b/x.js\n@@ -1 +1 @@\n-old\n+<img src=x onerror=alert(1)>',lines_added:1,lines_removed:1});
  assert.equal(view.querySelectorAll('.is-add').length>0,true);
  assert.equal(view.querySelectorAll('img,script').length,0);
  assert.match(view.textContent,/<img src=x/);
});

test('tool path labels still follow the current session work directory',t=>{
  const w=setup(t),api=w.App.messageDiff;
  assert.equal(api.resolveToolPath('x.py'),'/one/x.py');
  w.App.state.workDir='C:\\two';
  assert.equal(api.resolveToolPath('x.py'),'C:\\two\\x.py');
  assert.equal(api.resolveToolPath('/absolute/x.py'),'/absolute/x.py');
  assert.equal(api.extractPathFromArgsValue('{"path":"partial.py"','edit_file'),'partial.py');
});

test('超长单行跳过 Prism 高亮（防灾难回溯），回退纯文本',t=>{
const w=setup(t),api=w.App.messageDiff;
const seen=[];
w.Prism={languages:{python:{}},util:{encode:x=>x},Token:{stringify:()=>'HIGHLIGHTED'},
tokenize:(text)=>{seen.push(text.length);return [text];}};
const longLine='x'.repeat(3000);
const view=api.buildDiffView({diff:'--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n-short\n+'+longLine,lines_added:1,lines_removed:1});
assert.ok(seen.every(n=>n<=2000),'Prism 不应收到超长行，实际：'+JSON.stringify(seen));
const cells=Array.from(view.querySelectorAll('.diff-text'));
assert.equal(cells[1].textContent,longLine);
assert.equal(cells[1].innerHTML.indexOf('HIGHLIGHTED'),-1,'超长行不应被高亮替换');
});

test('多文件头首个子节点是 SVG chevron（替代文本字形，严格居中）',t=>{
const w=setup(t),api=w.App.messageDiff;
const view=api.buildDiffView({files:[
{key:'a',display_path:'a.py',action:'update',lines_added:1,lines_removed:0,diff:'--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y'},
{key:'b',display_path:'b.py',action:'add',lines_added:2,lines_removed:0,diff:'--- a/b.py\n+++ b/b.py\n@@ -0,0 +1,2 @@\n+a\n+b'}]});
const heads=Array.from(view.querySelectorAll('.diff-file-head'));
assert.equal(heads.length,2);
heads.forEach(h=>{
const first=h.firstChild;
assert.equal(first.tagName.toLowerCase(),'svg');
assert.ok(first.classList.contains('diff-chevron'));
});
});
