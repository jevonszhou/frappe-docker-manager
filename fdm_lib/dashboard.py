PAGE="""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FDM · 运维控制台</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6fa;color:#182741;font:15px/1.55 system-ui,sans-serif}
main,header>div{max-width:1100px;margin:auto;padding:20px}header{background:#102746;color:white}
header>div,.row{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
header strong{letter-spacing:2px;color:#84e1ce}span#user{margin-left:auto;color:#c8d9ec}
h1{font-size:26px;margin:9px 0 18px}h2{font-size:17px;margin:0 0 12px}
section,article{border:1px solid #dce4ec;border-radius:13px;background:white;padding:20px;margin-bottom:16px}
nav{display:flex;gap:4px;overflow:auto;margin:20px 0 12px}
button,input,select{color:inherit;border:1px solid #cbd7e5;background:white;padding:10px 15px;border-radius:8px;font:inherit}
button{cursor:pointer;white-space:nowrap}nav button{background:transparent;border:none}
button:hover,button.active,#go,#login{background:#11665e;color:white}
input{min-width:0;flex:1}p,small{color:#586d86}#alert{color:#b03320}
article{margin:9px 0;padding:14px}summary{cursor:pointer;overflow-wrap:anywhere}
pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#edf3f8;padding:14px;border-radius:6px}
.done{color:#067055}.failed,.interrupted{color:#b72d26}#tasks{max-height:60vh;overflow:auto}
</style>
<header><div><strong>FDM</strong> Frappe Docker Manager <span id="user">本机控制台</span></div></header>
<main><form id="auth"><section><h1>连接运维控制台</h1><p>输入个人访问令牌。令牌仅保存在当前页面内存中。</p>
<div class="row"><input required type="password" id="token" placeholder="访问令牌" autocomplete="off"><button id="login">连接</button></div></section></form>
<div id="app" hidden><div class="row"><h1>运维概览</h1><select id="instance" aria-label="实例"></select><button id="logout">退出</button></div>
<nav id="tabs"></nav><section><h2 id="title"></h2><div class="row"><select id="action" aria-label="操作"></select>
<input id="value" aria-label="操作参数"><button id="go">执行</button></div><p id="hint"></p></section>
<h2>任务与审计记录</h2><small>最新 40 条 · 每 4 秒刷新 · 展开查看结果</small><div id="tasks"></div></div>
<p id="alert" role="alert"></p></main>
<script>
const el=id=>document.getElementById(id), groups={
'实例':{report:'运行报告',start:'启动',stop:'停止',restart:'重启'},
'站点':{select:'切换当前站点',migrate:'迁移数据库'},
'APP':{matrix:'版本与依赖矩阵',update:'预检最新兼容版本'},
'升级':{upgrade:'单站升级预检',group:'共享升级预检'},
'备份':{backups:'备份列表',verify:'深度检查',backup:'创建完整备份'},
'监控':{health:'检查备份时效',readiness:'全站上线检查'}};
let key='',data,timer,rendered='';
async function api(path,body){
 const r=await fetch('/api/'+path,{method:body?'POST':'GET',headers:{Authorization:'Bearer '+key,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
 if(!r.ok)throw Error(r.status===401?'令牌无效':'操作被拒绝，请核对参数和权限。HTTP '+r.status);
 return r.json()
}
function fields(){
 const a=el('action').value, v=el('value');v.value='';
 v.placeholder=['upgrade','group'].includes(a)?'镜像标签，如 v16.64.1':a==='update'?'APP 名称':['select','backup','backups','verify','migrate','health'].includes(a)?'站点域名':'';
 v.hidden=!v.placeholder;el('hint').textContent=['upgrade','group','update'].includes(a)?'仅执行预检。正式切换和回滚请在主机终端核实后操作。':'';
}
function show(n){
 el('title').textContent=n+'管理';
 for(const b of el('tabs').children)b.classList.toggle('active',b.textContent===n);
 el('action').replaceChildren();
 for(const [a,t] of Object.entries(groups[n]))if(data.actions.includes(a))el('action').add(new Option(t,a));
 fields()
}
async function refresh(){
 data=await api('status');
 const str=JSON.stringify(data.jobs);if(str===rendered)return;rendered=str;
 const box=el('tasks'),open=[...box.querySelectorAll('details[open]')].map(d=>d.id);box.replaceChildren();
 for(const j of data.jobs){
 const d=document.createElement('details'),s=document.createElement('summary'),p=document.createElement('pre');
 d.id=j.id;d.open=open.includes(j.id);s.className=j.status;
 s.textContent=[new Date(j.ts*1000).toLocaleString(),j.instance,j.actor,j.action,j.value,j.status].filter(Boolean).join(' · ');
 p.textContent=j.output||j.id;d.append(s,p);box.append(d)}
}
function error(e){el('alert').textContent=e.message}
el('auth').onsubmit=async e=>{e.preventDefault();key=el('token').value.trim();el('token').value='';
 try{await refresh();el('alert').textContent='';el('user').textContent=data.actor+' / '+data.role;
 for(const n of data.instances)el('instance').add(new Option(n,n));
 for(const [n,obj] of Object.entries(groups))if(Object.keys(obj).some(a=>data.actions.includes(a))){
 const b=document.createElement('button');b.textContent=n;b.onclick=()=>show(n);el('tabs').append(b)}
 show('实例');el('auth').hidden=true;el('app').hidden=false;timer=setInterval(()=>refresh().catch(error),4000)
 }catch(e){key='';error(e)}};
el('action').onchange=fields;el('logout').onclick=()=>{key='';clearInterval(timer);location.reload()};
el('go').onclick=async()=>{const instance=el('instance').value,action=el('action').value,value=el('value').value.trim(),body={instance,action,value};
 if(['select','migrate','stop','start','restart'].includes(action)){
 const expected=[instance,action,value].join('/');if(prompt('确认变更，请输入 '+expected)!==expected)return;body.confirm=expected}
 el('go').disabled=true;try{await api('jobs',body);el('alert').textContent='';await refresh()}catch(e){error(e)}finally{el('go').disabled=false}};
</script></html>"""
