"""Self-contained status page. All backend data is loaded through the authenticated API."""

DASHBOARD = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>模型控制台 · Local LLM</title>
<style>
:root{--ink:#182e37;--muted:#576e77;--line:#dce5e6;--teal:#006c60;--mint:#e1f6ef}
*{box-sizing:border-box}
[hidden]{display:none!important}
body{margin:0;background:#f4f7f7;color:var(--ink);font:15px/1.55 system-ui,"Microsoft YaHei",sans-serif}
main,nav{max-width:1140px;margin:auto;padding:0 28px}
header{background:white;border-bottom:1px solid var(--line)}
nav,.row,.brand,.actions{display:flex;align-items:center;gap:12px}
nav,.row{justify-content:space-between}
nav{height:68px}
.brand{letter-spacing:-.4px;font-size:18px;font-weight:750}
.brand svg{color:white;background:var(--teal);border-radius:10px;padding:6px}
h1,h2,p{margin:0}
h1{font-size:clamp(24px,4vw,32px);letter-spacing:-1px}
h2{font-size:17px}
.title{margin:34px 0 22px}
small,.hint,.empty{font-size:13px;color:var(--muted)}
button,input{font:inherit;border:1px solid #cbd9da;border-radius:8px;padding:9px 15px;background:white;color:var(--ink)}
button{font-size:14px;font-weight:600;cursor:pointer;white-space:nowrap}
button:hover:enabled{background:#eff7f6;border-color:var(--teal)}
button:disabled{opacity:.53;cursor:default}
button:focus-visible,input:focus-visible{outline:3px solid #64bbae;outline-offset:2px}
.primary{background:var(--teal);color:white;border-color:var(--teal)}
.primary:hover:enabled{background:#00554a}
.warm{color:var(--teal);background:#f5fcfa;border-color:#b9dcd4}
.stop,.error{color:#a13429}
#state{display:flex;align-items:center;gap:7px;color:var(--muted);font-size:13px}
#state:before{content:"";width:8px;height:8px;border-radius:50%;background:#c3892b}
#state.live:before{background:#00947b;box-shadow:0 0 0 4px var(--mint)}
.panel,.summary{background:white;border:1px solid var(--line);border-radius:16px;box-shadow:0 3px 6px #162c3604}
.summary{display:grid;grid-template-columns:repeat(4,1fr);padding:20px 0;margin-bottom:24px}
.summary div{padding:0 26px;border-left:1px solid var(--line)}
.summary div:first-child{border:none}
.summary b{display:block;font-size:28px;font-weight:650;line-height:1.4;margin-top:4px;font-variant-numeric:tabular-nums}
#running{color:var(--teal)}
.grid{display:grid;grid-template-columns:1.17fr 1fr;gap:22px;align-items:start}
.panel,.info{min-width:0}
.heading,.item,.empty{padding:19px 22px}
.heading{border-bottom:1px solid var(--line)}
.item+.item{border-top:1px solid #e9eeee}
.info,.item,#message{overflow-wrap:anywhere}
.info small{display:block;margin-top:4px}
.empty{text-align:center;padding:42px 18px}
.tag{padding:3px 9px;border-radius:6px;background:var(--mint);color:var(--teal);font-size:12px;font-weight:600}
.clock{margin-top:16px;font-size:13px;font-variant-numeric:tabular-nums;color:var(--muted)}
progress{appearance:none;width:100%;height:6px;border:0;border-radius:8px;overflow:hidden;background:#e7eeee;accent-color:var(--teal)}
progress::-webkit-progress-bar{background:#e7eeee}
progress::-webkit-progress-value{background:#109481}
progress::-moz-progress-bar{background:#109481}
#message:not(:empty){padding:12px 16px;margin-bottom:18px;background:var(--mint);color:var(--teal);border-radius:10px}
#message.error:not(:empty){background:#fff0ec;color:#9e3323}
#login{padding:26px;max-width:500px;margin:45px auto}
#login p{margin:8px 0 16px}
input{min-width:0;flex:1}
footer{padding:18px 0 35px}
@media(max-width:780px){
 main,nav{padding:0 16px}.grid{grid-template-columns:1fr}.summary{grid-template-columns:1fr 1fr;row-gap:18px}
 .summary div{padding:0 18px}.summary div:nth-child(odd){border:0}.summary b{font-size:23px}
 .heading,.item{padding:16px}.title{margin:23px 0 16px}.actions,.brand{gap:8px}
 .title small{display:none}button{padding:8px 11px}
}
</style>
</head>
<body>
<header><nav>
  <div class="brand"><svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M2 7l10-5 10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5"/></svg>Local LLM</div>
  <div class="actions"><span id="state">连接中</span><button id="lock" hidden>锁定</button></div>
</nav></header>
<main>
  <div class="row title">
    <div><h1>模型控制台</h1><small id="policy">按需加载 · 本地推理</small></div>
    <button id="reload" disabled>重载配置</button>
  </div>
  <p id="message" role="status"></p>
  <section id="login" class="panel" hidden>
    <h2>连接代理</h2><p class="hint">请输入代理密钥。刷新或锁定页面后需重新输入。</p>
    <div class="actions"><input id="secret" type="password" autocomplete="off" aria-label="代理密钥">
      <button id="connect" class="primary">连接</button></div>
  </section>
  <div id="content" hidden>
    <section class="summary" aria-label="运行概览">
      <div><small>已发现模型</small><b id="found"></b></div>
      <div><small>运行中后端</small><b id="running"></b></div>
      <div><small>处理中</small><b id="busy"></b></div>
      <div><small>空闲回收</small><b id="timeout"></b></div>
    </section>
    <div class="grid">
      <section class="panel"><div class="row heading"><h2>模型列表</h2><small>按模型预热</small></div>
        <div id="models"></div></section>
      <section class="panel"><div class="row heading"><h2>运行中后端</h2><small>仅显示托管进程</small></div>
        <div id="backends"></div></section>
    </div>
    <footer class="row"><small id="updated"></small><small>每 5 秒自动刷新</small></footer>
  </div>
</main>
<script>
"use strict";
const $ = id => document.getElementById(id);
let key = "", locked = false, pending = false, generation = 0, session = 0, clocks = [];
function element(tag, text, cls) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
}
function note(text, error=false) {
  $("message").textContent = text;
  $("message").className = error ? "error" : "";
}
function state(text, live=false) {
  $("state").textContent = text;
  $("state").className = live ? "live" : "";
}
function lock(message) {
  session++;
  generation++;
  key = $("secret").value = "";
  locked = true;
  clocks = [];
  $("content").hidden = $("lock").hidden = true;
  $("models").replaceChildren();
  $("backends").replaceChildren();
  for (const id of ["found","running","busy","timeout","policy","updated"]) $(id).textContent = "";
  $("reload").disabled = true;
  $("login").hidden = false;
  $("secret").focus();
  state("待验证");
  note(message, true);
}
async function api(path, payload) {
  const headers = {};
  if (key) headers.Authorization = "Bearer " + key;
  const options = {headers, cache:"no-store", redirect:"error"};
  if (payload) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path, options);
  if (response.status === 401) {
    const error = new Error(key ? "密钥无效，请重新输入。" : "");
    error.unauthorized = true;
    throw error;
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error?.message || "操作失败");
  return data;
}
function duration(seconds) {
  const s = Math.max(0, Math.ceil(seconds));
  return s >= 60 ? Math.floor(s/60) + " 分 " + s%60 + " 秒" : s + " 秒";
}
function tick() {
  for (const {label, bar, deadline} of clocks) {
    const left = Math.max(0, (deadline - performance.now()) / 1000);
    bar.value = left;
    label.textContent = left ? "预计 " + duration(left) + " 后回收" : "等待回收";
  }
}
function row(parent, title, subtitle) {
  const line = element("div", undefined, "row");
  const info = element("div", undefined, "info");
  info.append(element("strong", title), element("small", subtitle));
  line.append(info);
  parent.append(line);
  return line;
}
function button(label, cls, run, disabled=false) {
  const btn = element("button", label, cls);
  btn.disabled = disabled || pending;
  btn.onclick = run;
  return btn;
}
function render(data) {
  const {models, managed_processes: processes, backend_stats: stats, idle_timeout_sec: timeout} = data;
  const active = Object.entries(processes).filter(([,p]) => p.alive);
  $("found").textContent = models.length;
  $("running").textContent = active.length;
  $("busy").textContent = Object.values(stats).reduce((sum,s) => sum + s.in_flight, 0);
  $("timeout").textContent = timeout ? duration(timeout) : "已关闭";
  $("policy").textContent = (data.exclusive_gpu_slot ? "单卡互斥" : "多后端并行") +
    (data.autostart ? " · 按需启动" : " · 仅连接已有服务");
  $("models").replaceChildren();
  $("backends").replaceChildren();
  clocks = [];
  if (!models.length) $("models").append(element("p","未发现模型，请检查配置后重载。","empty"));
  for (const model of models) {
    const item = element("div", undefined, "item");
    const details = [model.provider];
    if (model.max_context) details.push("上下文 " + model.max_context.toLocaleString());
    if (model.aliases.length) details.push("别名 " + model.aliases.join("、"));
    const line = row(item, model.id, details.join(" · "));
    if (processes[model.backend_key]?.alive) line.append(element("span","已启动","tag"));
    else line.append(button("预热", "warm", () => perform("/admin/preload", {model:model.id}, "正在预热 " + model.id),
      data.exclusive_gpu_slot && active.some(([,p]) => p.in_flight)));
    $("models").append(item);
  }
  if (!active.length) $("backends").append(element("p","暂无托管进程，可预热模型或直接发起请求。","empty"));
  for (const [backend,p] of active) {
    const item = element("div", undefined, "item");
    const names = models.filter(m => m.backend_key === backend).map(m => m.id);
    const line = row(item, names.join("、") || backend, "PID " + p.pid + " · 累计 " + p.request_count + " 次请求");
    line.append(button("立即卸载","stop",() => perform("/admin/unload", {backend_key:backend}, "正在卸载"), p.in_flight > 0));
    const label = element("p", p.in_flight ? "启动或处理中 · " + p.in_flight + " 项" : "已关闭空闲回收", "clock");
    item.append(label);
    if (timeout && !p.in_flight) {
      const bar = element("progress");
      bar.max = timeout;
      bar.setAttribute("aria-label","空闲回收剩余时间");
      item.append(bar);
      clocks.push({label, bar, deadline:performance.now() + (timeout - p.idle_seconds)*1000});
    }
    $("backends").append(item);
  }
  tick();
  $("updated").textContent = "更新于 " + new Date().toLocaleTimeString();
  $("lock").hidden = !key;
  $("login").hidden = true;
  $("content").hidden = false;
  $("reload").disabled = pending;
  state("已连接", true);
}
async function refresh() {
  if (locked) return;
  const version = ++generation;
  try {
    const data = await api("/admin/status");
    if (version === generation) render(data);
  } catch (err) {
    if (version !== generation) return;
    if (err.unauthorized) lock(err.message);
    else state("连接中断，等待重试");
  }
}
async function perform(path, payload, message) {
  if (pending || locked) return;
  const owner = session;
  pending = true;
  note(message + "…");
  $("reload").disabled = true;
  document.querySelectorAll("#content button").forEach(btn => btn.disabled = true);
  try {
    const data = await api(path, payload);
    if (owner !== session) return;
    if (data.stopped) note(data.stopped.length ? "后端已卸载。" : "未卸载，后端正在使用或已停止。");
    else note(data.model ? data.model + " 已就绪。" : "配置已重载。");
  } catch (err) {
    if (owner !== session) return;
    if (err.unauthorized) lock(err.message);
    else note(err.message, true);
  } finally {
    pending = false;
    await refresh();
  }
}
$("connect").onclick = () => {
  key = $("secret").value.trim();
  $("secret").value = "";
  if (!key) return note("请输入代理密钥。", true);
  locked = false;
  note("");
  refresh();
};
$("secret").onkeydown = event => { if (event.key === "Enter") $("connect").click(); };
$("lock").onclick = () => lock("");
window.addEventListener("pagehide", () => { if (key) lock(""); });
$("reload").onclick = () => perform("/admin/reload", {}, "正在重载配置");
setInterval(tick, 1000);
setInterval(refresh, 5000);
refresh();
</script>
</body></html>""".encode("utf-8")
