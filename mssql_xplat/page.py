"""page.py - the single HTML page served by web.py. All text from the server is inserted with textContent (never innerHTML),
so a database named <script> inside a hostile backup cannot run code in your browser."""

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MSSQL Windows &harr; Linux backup / restore</title>
<style>
:root{color-scheme:light dark;--line:#8886;--ok:#2e8b57;--info:#3b82f6;--warn:#d98e04;--block:#d33;--error:#d33;--step:#7c4dff}
*{box-sizing:border-box}
body{font:15px/1.5 system-ui,Segoe UI,sans-serif;max-width:1040px;margin:0 auto;padding:16px}
h1{font-size:1.3rem;margin:.2rem 0 1rem}h2{font-size:1.05rem;margin:0 0 .6rem}
.card{border:1px solid var(--line);border-radius:10px;padding:14px;margin:0 0 14px}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:end;margin:.4rem 0}
label{display:flex;flex-direction:column;font-size:.85rem;gap:3px;flex:1 1 150px}
label.chk{flex-direction:row;align-items:center;gap:6px;flex:0 1 auto}
input[type=text],input[type=password],input[type=number],select,textarea{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px;background:transparent;color:inherit;width:100%}
textarea{font-family:ui-monospace,Consolas,monospace;font-size:.85rem}
button{font:inherit;padding:7px 14px;border-radius:6px;border:1px solid var(--line);background:#3b82f61a;color:inherit;cursor:pointer}
button.primary{background:#2e8b57;color:#fff;border-color:#2e8b57}button:disabled{opacity:.45;cursor:not-allowed}
.hint{font-size:.8rem;opacity:.75;margin:.2rem 0}
.tabs button{border-radius:6px 6px 0 0}.tabs button.on{background:#3b82f633;font-weight:600}
.f{border-left:5px solid var(--info);padding:6px 10px;margin:6px 0;background:#8881;border-radius:0 6px 6px 0}
.f.ok{border-color:var(--ok)}.f.warn{border-color:var(--warn)}.f.block,.f.error{border-color:var(--block)}.f.step{border-color:var(--step)}
.f .t{font-weight:600}.f .why,.f .fix{font-size:.85rem;margin-top:2px}.f .tm{float:right;font-size:.75rem;opacity:.6}
.tag{font-size:.7rem;font-weight:700;padding:1px 6px;border-radius:4px;color:#fff;margin-right:6px;vertical-align:1px}
.tag.ok{background:var(--ok)}.tag.info{background:var(--info)}.tag.warn{background:var(--warn)}.tag.block,.tag.error{background:var(--block)}.tag.step{background:var(--step)}
table{border-collapse:collapse;width:100%;font-size:.82rem}th,td{border:1px solid var(--line);padding:4px 6px;text-align:left;vertical-align:top;word-break:break-all}
pre{white-space:pre-wrap;word-break:break-all;background:#8881;padding:8px;border-radius:6px;font-size:.8rem;max-height:320px;overflow:auto}
#log{max-height:460px;overflow:auto}
.bar{height:10px;background:#8883;border-radius:5px;overflow:hidden;margin:6px 0}.bar>div{height:100%;width:0;background:var(--ok);transition:width .6s}
.item{cursor:pointer;padding:2px 6px;border-radius:4px}.item:hover{background:#3b82f633}
[hidden]{display:none!important}
</style></head><body>
<h1>SQL Server backup / restore &mdash; Windows &harr; Linux</h1>
<p class="hint">The .bak format is the same on both systems. This tool checks <b>version compatibility</b>, rewrites the <b>file paths</b> (WITH MOVE) for the target OS, and explains every step. The file is never modified.</p>

<div class="card" id="c1"><h2>1. Connect to the SQL Server you want to restore INTO (or back up FROM)</h2>
<div class="row">
 <label>Server / host<input type="text" id="server" value="localhost"></label>
 <label style="flex:0 1 90px">Port<input type="text" id="port" placeholder="1433"></label>
 <label style="flex:0 1 170px">Login type<select id="auth"><option value="sql">SQL login</option><option value="windows">Windows (this PC)</option></select></label>
 <label>Login<input type="text" id="user" value="sa"></label>
 <label>Password<input type="password" id="password" autocomplete="off"></label>
 <label class="chk"><input type="checkbox" id="trust" checked>Trust server certificate</label>
 <button class="primary" id="btnConnect">Connect</button>
</div>
<div class="hint">The tool must be able to reach the server on TCP. Files are opened by the <b>SQL Server service</b>, so every path you type is a path <b>on the SQL Server machine</b>.</div>
<div id="srvinfo" class="f ok" hidden></div>
</div>

<div class="tabs"><button id="tabR" class="on">Restore a backup</button> <button id="tabB">Create a backup</button> <button id="tabM">Move / hand-off files</button></div>

<div class="card" id="restore">
<h2>2. Choose the backup file(s)</h2>
<div class="row"><label style="flex:3 1 300px">Folder on the SQL Server machine (browse)<input type="text" id="browsePath" placeholder="leave empty = default backup folder"></label><button id="btnBrowse">List folder</button></div>
<div id="browser" class="hint" hidden></div>
<label>Backup file path(s) &mdash; one per line. First = FULL backup; then optional differential / log backups in order.
<textarea id="files" rows="3" placeholder="/var/opt/mssql/data/Sales.bak     or     D:\Backups\Sales.bak"></textarea></label>
<div class="hint">File is on your Desktop or Downloads? SQL Server cannot read those. Use the <b>Move / hand-off files</b> tab: it copies the file into the SQL Server folder and fixes the permissions for you.</div>
<div class="row">
 <label class="chk"><input type="checkbox" id="stripes">The files are stripes of ONE backup</label>
 <label style="flex:0 1 220px">Backup set number (optional)<input type="number" id="position" min="1" placeholder="auto: newest full"></label>
</div>
<h2 style="margin-top:12px">3. Where should it go?</h2>
<div class="row">
 <label>Target database name<input type="text" id="tdb" placeholder="same as in the backup"></label>
 <label>Data folder (empty = server default)<input type="text" id="ddir"></label>
 <label>Log folder (empty = server default)<input type="text" id="ldir"></label>
</div>
<div class="row">
 <label class="chk"><input type="checkbox" id="replace">Replace existing database</label>
 <label class="chk"><input type="checkbox" id="force">Force disconnect users</label>
 <label class="chk"><input type="checkbox" id="verify">Verify backup first (slower)</label>
 <label class="chk"><input type="checkbox" id="checkdb">DBCC CHECKDB afterwards (slower)</label>
</div>
<div class="row"><button id="btnAnalyze">Analyze (changes nothing)</button><button class="primary" id="btnRestore" disabled>Restore now</button></div>
<div id="analysis" hidden>
 <h2>What I found</h2><div id="findings"></div>
 <div id="backupsBox"></div>
 <h2>Path conversion (edit the right-hand column if you want a different location)</h2>
 <table><thead><tr><th>Logical name</th><th>Type</th><th>Path inside the backup (source)</th><th>Path on this server (target)</th><th>Why</th></tr></thead><tbody id="mapbody"></tbody></table>
 <h2 style="margin-top:12px">The exact T-SQL that will run (you can copy and run it yourself)</h2><pre id="script"></pre>
</div></div>

<div class="card" id="backup" hidden>
<h2>Create a portable full backup on this server</h2>
<div class="row"><label>Database<select id="bdb"></select></label>
<label>Destination folder (on the server)<input type="text" id="bdir" placeholder="default backup folder"></label>
<label>File name (optional)<input type="text" id="bname" placeholder="auto: Db_date_sqlVERSION_os.bak"></label></div>
<div class="row">
 <label class="chk"><input type="checkbox" id="bcopy" checked>COPY_ONLY (does not disturb your normal backup chain)</label>
 <label class="chk"><input type="checkbox" id="bcomp" checked>Compress</label>
 <label class="chk"><input type="checkbox" id="bsum" checked>Checksum + verify</label>
 <label class="chk"><input type="checkbox" id="bover">Overwrite if the file exists</label>
</div>
<div class="row"><button class="primary" id="btnBackup" disabled>Create backup</button></div>
<div id="afterBackup" class="f ok" hidden><b>Backup created.</b> <span id="afterPath"></span><div class="row"><button class="primary" id="btnNext">Next: put it on a Desktop, ready for the other platform &rarr;</button></div></div>
</div>

<div class="card" id="move" hidden>
<h2>Move files between your folders and the SQL Server folder &mdash; permissions handled for you</h2>
<div id="notlocal" class="f warn" hidden><b>SQL Server is not on this computer.</b> Moving files only works on the computer where SQL Server runs. Run this tool there, or copy with scp / a network share. (If it IS this computer, tick the box below.)</div>
<div class="hint" id="permhint"></div>
<div class="row">
 <label>Administrator password (Linux sudo) &mdash; only if asked<input type="password" id="sudopw" autocomplete="off"></label>
 <label class="chk"><input type="checkbox" id="elevate" checked>Windows: show the administrator prompt when needed</label>
 <label class="chk"><input type="checkbox" id="assumeLocal">SQL Server is on this computer</label>
 <button id="btnSetup">One-time permission setup</button>
</div>
<div class="hint">The password is used once for the copy and never stored. <b>One-time setup</b> creates a shared folder (Linux: <code>/var/opt/mssql/backups</code>, Windows: <code>C:\SQLBackups</code>) that both you and SQL Server can use, so later copies need no password or prompt.</div>
<div id="picker" class="f info" hidden></div>

<h2 style="margin-top:14px">A. Move one file</h2>
<div class="row">
 <label style="flex:2 1 320px">Direction<select id="mdir">
  <option value="in">From my folder (Desktop, Downloads...)  &rarr;  INTO the SQL Server folder (so it can be restored)</option>
  <option value="out">OUT of the SQL Server folder  &rarr;  a user's Desktop / folder</option></select></label>
 <label class="chk"><input type="radio" name="mmode" value="copy" checked>Copy (keep the original)</label>
 <label class="chk"><input type="radio" name="mmode" value="move">Move (delete original after checking)</label>
</div>
<div class="row"><label style="flex:3 1 300px">File to take<input type="text" id="msrc" placeholder="/home/you/Desktop/Sales.bak   or   C:\Users\you\Desktop\Sales.bak"></label><button id="btnPickSrc">Browse...</button></div>
<div class="row">
 <label style="flex:3 1 260px">Destination folder<input type="text" id="mdst" placeholder="empty = SQL Server's folder (into) / your Desktop (out)"></label>
 <label>Quick pick: a user's Desktop<select id="mdesk"></select></label>
 <button id="btnPickDst">Browse...</button>
 <label class="chk"><input type="checkbox" id="msha">Also compare SHA-256 (slower)</label>
</div>
<div class="row"><button class="primary" id="btnMove">Copy / move now</button></div>

<h2 style="margin-top:14px">B. Prepare a ready-to-restore package for another computer</h2>
<div class="hint">Creates a folder with the backup + a restore script written for the platform you pick (it finds that server's own data/log folders, so nobody edits paths) + instructions. The .bak itself is never changed.</div>
<div class="row"><label style="flex:3 1 300px">Backup file (path on the SQL Server machine)<input type="text" id="hbak"></label><button id="btnPickBak">Browse...</button></div>
<div class="row">
 <b>Who will restore it?</b>
 <label class="chk"><input type="radio" name="hplat" value="windows">Windows (SSMS)</label>
 <label class="chk"><input type="radio" name="hplat" value="linux">Linux</label>
 <label style="flex:2 1 260px">Where the file will sit on THAT machine<input type="text" id="htarget" placeholder="choose a platform first"></label>
</div>
<div class="row">
 <label style="flex:3 1 260px">Save the package to (folder on this computer)<input type="text" id="hdst" placeholder="empty = your Desktop"></label>
 <label>Quick pick: a user's Desktop<select id="hdesk"></select></label>
 <button id="btnPickHdst">Browse...</button>
</div>
<div class="row">
 <label class="chk"><input type="checkbox" id="hmove">Move the .bak into the package (instead of copying)</label>
 <label class="chk"><input type="checkbox" id="hsha" checked>Create SHA-256 checksum</label>
 <button class="primary" id="btnHandoff">Prepare package</button>
</div>
</div>

<div class="card"><h2>Live messages</h2>
<div id="prog" hidden><div class="bar"><div id="barfill"></div></div><div class="hint" id="progtxt"></div></div>
<div id="log"><div class="hint">Nothing yet. Connect first.</div></div></div>

<script>
const TOKEN="__TOKEN__";
const $=id=>document.getElementById(id);
let server=null,busy=false;

function h(tag,attrs,...kids){const e=document.createElement(tag);for(const[k,v]of Object.entries(attrs||{})){if(k==="class")e.className=v;else e.setAttribute(k,v);}
 for(const c of kids.flat()){if(c==null||c==="")continue;e.append(c.nodeType?c:document.createTextNode(String(c)));}return e;}
async function api(path,body){let r;try{r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json","X-Token":TOKEN},body:JSON.stringify(body||{})});}
 catch(e){return{error:{title:"Cannot reach the tool",why:String(e),fix:"Is the terminal window still running?"}};}return r.json();}
const cfg=()=>({server:$("server").value.trim(),port:$("port").value.trim(),auth:$("auth").value,user:$("user").value,password:$("password").value,trust:$("trust").checked});

function renderFinding(f,showTime){
 const lv=f.level||"info";const label={ok:"OK",info:"INFO",warn:"WARNING",block:"BLOCKED",error:"ERROR",step:"STEP"}[lv]||lv;
 return h("div",{class:"f "+lv},showTime&&f.t?h("span",{class:"tm"},f.t):null,
  h("div",{class:"t"},h("span",{class:"tag "+lv},label),f.title),
  f.why?h("div",{class:"why"},"Why: "+f.why):null, f.fix?h("div",{class:"fix"},"What to do: "+f.fix):null);}
function logAdd(f){const L=$("log");if(L.firstElementChild&&L.firstElementChild.classList.contains("hint"))L.textContent="";L.append(renderFinding(f,true));L.scrollTop=L.scrollHeight;}
function showError(e){logAdd({level:"error",title:e.title||"Error",why:e.why||"",fix:e.fix||"",t:new Date().toLocaleTimeString()});}
function setBusy(b){busy=b;for(const id of["btnConnect","btnAnalyze","btnBrowse"])$(id).disabled=b;$("btnBackup").disabled=b||!server;if(b)$("btnRestore").disabled=true;}

$("btnConnect").onclick=async()=>{setBusy(true);const r=await api("/api/connect",{conn:cfg()});setBusy(false);
 if(r.error){server=null;$("srvinfo").hidden=true;return showError(r.error);}
 server=r.server;const i=$("srvinfo");i.hidden=false;i.textContent="";
 i.append(h("b",null,`${server.product_name} (${server.version}) on ${server.os} - ${server.edition}`),h("div",{class:"hint"},
  `Default data folder: ${server.data_dir} | log folder: ${server.log_dir} | backup folder: ${server.backup_dir}`));
 $("ddir").placeholder=server.data_dir;$("ldir").placeholder=server.log_dir;$("browsePath").placeholder=server.backup_dir;$("bdir").placeholder=server.backup_dir;
 $("bdb").textContent="";r.databases.forEach(d=>$("bdb").append(h("option",{value:d},d)));$("btnBackup").disabled=false;
 logAdd({level:"ok",title:`Connected: ${server.product_name} on ${server.os}`,why:"Paths you type must be valid on "+server.os+".",t:new Date().toLocaleTimeString()});loadTransfer();};

const TABS={R:["tabR","restore"],B:["tabB","backup"],M:["tabM","move"]};
function showTab(k){for(const[key,[t,c]]of Object.entries(TABS)){$(c).hidden=key!==k;$(t).classList.toggle("on",key===k);}}
$("tabR").onclick=()=>showTab("R");$("tabB").onclick=()=>showTab("B");$("tabM").onclick=()=>showTab("M");

async function browse(path){setBusy(true);const r=await api("/api/ls",{conn:cfg(),path});setBusy(false);
 if(r.error)return showError(r.error);const B=$("browser");B.hidden=false;B.textContent="";$("browsePath").value=r.path;
 B.append(h("div",null,"Folder (as SQL Server sees it): ",h("b",null,r.path)));
 const up=h("div",{class:"item"},"\u2B06 .. (parent folder)");up.onclick=()=>browse(r.parent);B.append(up);
 r.items.forEach(it=>{const d=h("div",{class:"item"},(it.is_file?"\uD83D\uDCC4 ":"\uD83D\uDCC1 ")+it.name);
  d.onclick=()=>{const full=r.path.replace(/[\\/]+$/,"")+r.sep+it.name;if(it.is_file){const t=$("files");t.value=(t.value.trim()?t.value.trim()+"\n":"")+full;}else browse(full);};B.append(d);});
 if(!r.items.length)B.append(h("div",{class:"hint"},"(empty, or the SQL Server account cannot list it)"));}
$("btnBrowse").onclick=()=>browse($("browsePath").value.trim());

function restorePayload(){const overrides={};document.querySelectorAll("#mapbody input").forEach(i=>{if(i.value.trim()&&i.value!==i.dataset.orig)overrides[i.dataset.logical]=i.value.trim();});
 return{conn:cfg(),files:$("files").value.split("\n").map(s=>s.trim()).filter(Boolean),stripes:$("stripes").checked,position:$("position").value||null,
 target_db:$("tdb").value.trim(),data_dir:$("ddir").value.trim(),log_dir:$("ldir").value.trim(),overrides,replace:$("replace").checked,force:$("force").checked,
 verify:$("verify").checked,checkdb:$("checkdb").checked};}

$("btnAnalyze").onclick=async()=>{setBusy(true);const r=await api("/api/analyze",restorePayload());setBusy(false);
 if(r.error)return showError(r.error);
 $("analysis").hidden=false;const F=$("findings");F.textContent="";r.findings.forEach(f=>F.append(renderFinding(f)));
 const BB=$("backupsBox");BB.textContent="";
 if(r.backups.length){const t=h("table",null,h("thead",null,h("tr",null,...["File","Set","Type","Database","Made by","Compat","Size","Finished"].map(x=>h("th",null,x)))));
  const tb=h("tbody");r.backups.forEach(b=>tb.append(h("tr",null,...[b.file,b.position,b.type,b.database,`${b.product} (${b.version})`,b.compat,b.size,b.finished].map(x=>h("td",null,x)))));t.append(tb);BB.append(h("h2",null,"Backup contents"),t);}
 const M=$("mapbody");M.textContent="";r.mapping.forEach(m=>{const inp=h("input",{type:"text",value:m.target});inp.dataset.logical=m.logical;inp.dataset.orig=m.target;
  M.append(h("tr",null,h("td",null,m.logical),h("td",null,m.type),h("td",null,m.source),h("td",null,inp),h("td",null,[m.why,m.note].filter(Boolean).join(" | "))));});
 $("script").textContent=r.script||"(no script - fix the blocked items first)";$("btnRestore").disabled=!r.can_run;};

async function follow(id,kind){const P=$("prog");P.hidden=false;let since=0;setBusy(true);
 const t=setInterval(async()=>{let j;try{const r=await fetch("/api/job?id="+id+"&since="+since,{headers:{"X-Token":TOKEN}});j=await r.json();}catch(e){return;}
  if(j.error){clearInterval(t);setBusy(false);return showError(j.error);}
  j.lines.forEach(logAdd);since=j.next;const pct=j.percent;$("barfill").style.width=(pct||0)+"%";
  $("progtxt").textContent=pct?`${pct}% complete`+(j.eta?` - about ${Math.round(j.eta)} s left`:""):(j.status==="running"?"working...":"");
  if(j.status!=="running"){clearInterval(t);setBusy(false);$("barfill").style.width=j.status==="done"?"100%":"0";$("progtxt").textContent=j.status==="done"?"Finished":"Stopped - read the messages above";
   if(j.need_sudo){showTab("M");$("sudopw").focus();}
   if(j.status==="done"&&j.result&&j.result.path){lastPath=j.result.path;
    if(kind==="backup"){$("afterBackup").hidden=false;$("afterPath").textContent=j.result.path;}
    if(kind==="move-in"){$("files").value=($("files").value.trim()?$("files").value.trim()+"\n":"")+j.result.path;}}}},1000);}
let lastPath="";

$("btnRestore").onclick=async()=>{const p=restorePayload();
 const msg="This writes database files on the SQL Server machine"+(p.replace?" and OVERWRITES any existing database with that name":"")+".\nContinue?";
 if(!confirm(msg))return;const r=await api("/api/restore",p);if(r.error)return showError(r.error);follow(r.job,"restore");};
$("btnBackup").onclick=async()=>{const r=await api("/api/backup",{conn:cfg(),database:$("bdb").value,dest_dir:$("bdir").value.trim(),file_name:$("bname").value.trim(),
 copy_only:$("bcopy").checked,compress:$("bcomp").checked,checksum:$("bsum").checked,overwrite:$("bover").checked});if(r.error)return showError(r.error);$("afterBackup").hidden=true;follow(r.job,"backup");};

let tinfo=null;
async function loadTransfer(){const r=await api("/api/transfer/info",{conn:cfg()});if(r.error)return showError(r.error);tinfo=r;
 $("notlocal").hidden=r.is_local;
 const sudoTxt={root:"running as root",ok:"sudo works without a password",needs_password:"sudo will ask for your password",unavailable:"sudo is not installed","n/a":"Windows uses an administrator prompt when needed"}[r.sudo];
 $("permhint").textContent=`This computer: ${r.local_os}. You are '${r.user}' (${sudoTxt}). SQL Server folder default: ${r.server.backup_dir}`+(r.service_account?`. SQL Server runs as ${r.service_account}.`:"")+(r.shared_exists?`. Shared folder ${r.shared_folder} exists - use it.`:`. Tip: press "One-time permission setup" to create ${r.shared_folder}.`);
 for(const id of["mdesk","hdesk"]){const S=$(id);S.textContent="";S.append(h("option",{value:""},"(choose)"));r.targets.forEach(t=>{const o=h("option",{value:t.desktop},`${t.user}${t.me?" (me)":""}`);o.dataset.user=t.user;S.append(o);});}
 if(r.shared_exists&&!$("bdir").value)$("bdir").value=r.shared_folder;
 if(r.server.style==="posix"&&!$("mdst").value)$("mdst").placeholder="empty = "+r.server.backup_dir+" (into) / your Desktop (out)";}
function chosenUser(selId,pathId){const S=$(selId);const o=S.options[S.selectedIndex];return(o&&o.dataset.user&&o.value===$(pathId).value.trim())?o.dataset.user:null;}
$("mdesk").onchange=()=>{if($("mdesk").value)$("mdst").value=$("mdesk").value;};
$("hdesk").onchange=()=>{if($("hdesk").value)$("hdst").value=$("hdesk").value;};

async function openPicker(inputId,local,start,folderMode){const r=await api("/api/ls",{conn:cfg(),local,path:start||""});if(r.error)return showError(r.error);
 const P=$("picker");P.hidden=false;P.textContent="";P.append(h("div",null,(local?"This computer: ":"SQL Server's view: "),h("b",null,r.path)));
 if(folderMode){const b=h("button",null,"Use this folder");b.onclick=()=>{$(inputId).value=r.path;P.hidden=true;};P.append(b);}
 const up=h("div",{class:"item"},"\u2B06 .. (parent folder)");up.onclick=()=>openPicker(inputId,local,r.parent,folderMode);P.append(up);
 r.items.forEach(it=>{if(folderMode&&it.is_file)return;const d=h("div",{class:"item"},(it.is_file?"\uD83D\uDCC4 ":"\uD83D\uDCC1 ")+it.name);
  d.onclick=()=>{const full=r.path.replace(/[\\/]+$/,"")+r.sep+it.name;if(it.is_file){$(inputId).value=full;P.hidden=true;}else openPicker(inputId,local,full,folderMode);};P.append(d);});
 P.scrollIntoView({block:"nearest"});}
const dirIn=()=>$("mdir").value==="in";
$("btnPickSrc").onclick=()=>openPicker("msrc",dirIn(),"",false);
$("btnPickDst").onclick=()=>openPicker("mdst",!dirIn(),"",true);
$("btnPickBak").onclick=()=>openPicker("hbak",false,"",false);
$("btnPickHdst").onclick=()=>openPicker("hdst",true,"",true);

const priv=()=>({sudo_password:$("sudopw").value,elevate:$("elevate").checked,assume_local:$("assumeLocal").checked});
$("btnMove").onclick=async()=>{const d=$("mdir").value;const dst=$("mdst").value.trim();
 const r=await api("/api/transfer/move",{conn:cfg(),direction:d,src:$("msrc").value.trim(),dst_dir:dst,move:document.querySelector('input[name=mmode]:checked').value==="move",
  sha256:$("msha").checked,dest_user:d==="out"?chosenUser("mdesk","mdst"):null,...priv()});if(r.error)return showError(r.error);follow(r.job,d==="in"?"move-in":"move-out");};
document.querySelectorAll("input[name=hplat]").forEach(e=>e.onchange=()=>{const v=e.value;$("htarget").value=(tinfo&&tinfo.default_target_folder[v])||(v==="windows"?"C:\\SQLBackups":"/var/opt/mssql/backups");});
$("btnHandoff").onclick=async()=>{const pl=document.querySelector("input[name=hplat]:checked");if(!pl)return showError({title:"Choose who will restore it",why:"The restore script and instructions depend on the platform.",fix:"Pick Windows or Linux."});
 const r=await api("/api/transfer/handoff",{conn:cfg(),backup_path:$("hbak").value.trim(),platform:pl.value,target_folder:$("htarget").value.trim(),dest_dir:$("hdst").value.trim(),
  dest_user:chosenUser("hdesk","hdst"),move:$("hmove").checked,sha256:$("hsha").checked,...priv()});if(r.error)return showError(r.error);follow(r.job,"handoff");};
$("btnSetup").onclick=async()=>{if(!confirm("Create the shared folder and (Linux) add you to the 'mssql' group? This needs administrator rights."))return;
 const r=await api("/api/transfer/setup",{conn:cfg(),...priv()});if(r.error)return showError(r.error);follow(r.job,"setup");};
$("btnNext").onclick=()=>{showTab("M");$("hbak").value=lastPath;$("msrc").value=lastPath;$("mdir").value="out";$("hbak").scrollIntoView();};
</script></body></html>
"""
