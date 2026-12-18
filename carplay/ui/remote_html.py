"""Remote control web page template, translated in the active language."""

from carplay.i18n import get_language, t

_TEMPLATE = r"""<!doctype html>
<html lang="{{lang}}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>py-bareplay Control</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box;margin:0;padding:0}
body{background:#111;color:#e5e5e5;font:14px/1.45 system-ui,-apple-system,sans-serif;padding:24px 16px;display:flex;justify-content:center}
main{width:100%;max-width:560px;display:flex;flex-direction:column;gap:22px}
header{display:flex;flex-direction:column;gap:8px;padding-bottom:16px;border-bottom:1px solid #2a2a2a}
h1{font-size:16px;font-weight:600;color:#f5f5f5}
#status{white-space:pre-line;color:#8a8a8a;font-size:12px;line-height:1.6}
.section{display:flex;flex-direction:column;gap:10px}
.title{font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.08em;color:#737373}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
button{border:1px solid #2e2e2e;border-radius:4px;padding:8px 14px;background:#1a1a1a;color:#e5e5e5;font:inherit;font-size:13px;cursor:pointer}
button:hover{background:#242424;border-color:#3d3d3d}
button:active{background:#0c0c0c}
button.ok{background:#e5e5e5;border-color:#e5e5e5;color:#111;font-weight:600}
button.ok:hover{background:#fff;border-color:#fff}
button.danger{color:#d49a9a;border-color:#3a2a2a}
button.danger:hover{background:#241a1a;border-color:#523535}
button:disabled{opacity:.4;cursor:not-allowed}
.arrows{display:grid;grid-template-columns:repeat(3,56px);grid-template-rows:repeat(3,44px);gap:6px;justify-content:center;margin:4px 0}
.arrows button{font-size:16px;padding:0}
.up{grid-column:2;grid-row:1}
.left{grid-column:1;grid-row:2}
.down{grid-column:2;grid-row:2}
.right{grid-column:3;grid-row:2}
label{display:flex;justify-content:space-between;align-items:center;font-size:12px;color:#a3a3a3;margin-top:2px}
input,textarea,select{width:100%;background:#1a1a1a;color:#f1f1f1;border:1px solid #2e2e2e;border-radius:4px;padding:8px 10px;font:inherit;font-size:13px;outline:none}
input:focus,textarea:focus{border-color:#555}
input[type=range]{padding:0;height:4px;background:#2e2e2e;border:none;border-radius:2px;-webkit-appearance:none;appearance:none;cursor:pointer}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;appearance:none;width:14px;height:14px;border-radius:50%;background:#d4d4d4;cursor:pointer}
textarea{min-height:120px;font:12px/1.4 ui-monospace,monospace;resize:vertical}
small{color:#737373;font-size:11px}
.live{color:#a3a3a3;font-weight:600}
.error{color:#d49a9a;font-weight:600}
details{background:transparent}
summary{cursor:pointer;font-size:12px;color:#8a8a8a;padding:4px 0;user-select:none;font-weight:600}
summary:hover{color:#f1f1f1}
</style>
</head>
<body><main>
<header>
<h1>py-bareplay Control</h1>
<div id="status">{{loading}}</div>
<div class="row" style="margin-top:4px">
<input id="token" placeholder="{{token_placeholder}}" autocomplete="off" style="flex:1">
<button onclick="saveToken()">{{use_token}}</button>
</div>
</header>

<div class="section">
<span class="title">{{music}}</span>
<div class="row">
<button data-media="previous" title="{{previous}}">⏮</button>
<button class="ok" data-media="play_pause" title="{{play_pause}}">⏯</button>
<button data-media="next" title="{{next}}">⏭</button>
</div>
</div>

<div class="section">
<span class="title">{{navigation}}</span>
<div class="arrows">
<button class="up" data-input="up" title="{{up}}">▲</button>
<button class="left" data-input="left" title="{{left}}">◀</button>
<button class="down" data-input="down" title="{{down}}">▼</button>
<button class="right" data-input="right" title="{{right}}">▶</button>
</div>
<div class="row" style="justify-content:center">
<button data-input="select">{{select}}</button>
<button data-input="back">{{back}}</button>
<button data-input="home">{{home}}</button>
<button data-input="siri">{{siri}}</button>
</div>
<small style="text-align:center">{{keyboard_hint}}</small>
</div>

<div class="section">
<div class="row" style="justify-content:space-between">
<span class="title">{{audio}}</span>
<span id="audioState" class="live">{{live}}</span>
</div>
<label>{{music}} <span id="musicLabel"></span></label>
<input id="music" type="range" min="0" max="100">
<label>{{apps_voice}} <span id="appLabel"></span></label>
<input id="app" type="range" min="0" max="100">
<label>{{output_device}}</label>
<input id="output" placeholder="{{output_placeholder}}">
<small>{{volume_hint}}</small>
</div>

<details class="section">
<summary>{{advanced_json}}</summary>
<div style="margin-top:8px;display:flex;flex-direction:column;gap:8px">
<small>{{advanced_hint}}</small>
<textarea id="settings"></textarea>
<div class="row">
<button class="ok" onclick="applyJson()">{{apply_json}}</button>
<button onclick="loadSettings()">{{reload}}</button>
</div>
</div>
</details>

<div class="section" style="padding-top:6px">
<button class="danger" onclick="restartApp()" style="width:100%">{{restart}}</button>
</div>
</main>
<script>
let token = new URLSearchParams(location.search).get('token') || sessionStorage.getItem('carplay-token') || '';
let audioTimer = null, audioBusy = false, audioAgain = false, audioSent = '';
const T = {
  connected: '{{connected}}', yes: '{{yes}}', no: '{{no}}',
  music: '{{music_short}}', appsVoice: '{{apps_voice_short}}', output: '{{output_short}}',
  system: '{{system_lower}}', live: '{{live}}', applying: '{{applying}}',
  restarting: '{{restarting}}', restartConfirm: '{{restart_confirm}}',
  invalidJson: '{{invalid_json}}', errorPrefix: '{{error_prefix}}'
};
const $ = id => document.getElementById(id);
const errText = msg => T.errorPrefix.replace('{msg}', msg);
function saveToken(){ token = $('token').value.trim(); sessionStorage.setItem('carplay-token', token); refresh(); loadSettings(); }
async function api(path, options={}){
  const headers = Object.assign({'Content-Type':'application/json'}, options.headers || {});
  if(token) headers['X-Control-Token'] = token;
  const response = await fetch(path, Object.assign({}, options, {headers}));
  let data = {}; try { data = await response.json(); } catch(e) {}
  if(!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
  return data;
}
async function refresh(){
  try {
    const s = await api('/api/status');
    $('status').textContent = T.connected + ': ' + (s.connected ? T.yes : T.no) +
      '\n' + T.music + ': ' + (s.audio?.music_volume ?? '?') + '% · ' + T.appsVoice + ': ' + (s.audio?.app_volume ?? '?') + '%' +
      '\n' + T.output + ': ' + (s.audio?.audio_output || T.system);
  } catch(e) { $('status').textContent = errText(e.message); }
}
async function loadSettings(){
  try {
    const s = await api('/api/settings');
    $('settings').value = JSON.stringify(s, null, 2);
    $('music').value = s.music_volume ?? 100; $('app').value = s.app_volume ?? 100;
    $('musicLabel').textContent = $('music').value + '%'; $('appLabel').textContent = $('app').value + '%';
    $('output').value = s.audio_output || 'system';
    audioSent = JSON.stringify(audioPayload());
  } catch(e) { $('status').textContent = errText(e.message); }
}
function audioPayload(){
  return {
    music_volume:Number($('music').value),
    app_volume:Number($('app').value),
    audio_output:$('output').value.trim() || 'system'
  };
}
function setAudioState(text, ok=true){
  const state = $('audioState');
  state.textContent = text;
  state.className = ok ? 'live' : 'error';
}
function scheduleAudio(delay=90){
  clearTimeout(audioTimer);
  audioTimer = setTimeout(pushAudio, delay);
}
async function pushAudio(){
  if(audioBusy){ audioAgain = true; return; }
  const payload = audioPayload();
  const key = JSON.stringify(payload);
  if(key === audioSent){ setAudioState(T.live, true); return; }
  audioBusy = true;
  setAudioState(T.applying, true);
  try {
    await api('/api/audio', {method:'PATCH', body:key});
    audioSent = key;
    setAudioState(T.live, true);
  } catch(e) {
    setAudioState(errText(e.message), false);
  } finally {
    audioBusy = false;
    if(audioAgain){ audioAgain = false; pushAudio(); }
  }
}
async function applyJson(){
  let data; try { data = JSON.parse($('settings').value); } catch(e) { return alert(T.invalidJson.replace('{msg}', e.message)); }
  try { await api('/api/settings', {method:'PATCH', body:JSON.stringify(data)}); await loadSettings(); await refresh(); }
  catch(e) { alert(e.message); }
}
async function sendInput(action){
  try { await api('/api/input', {method:'POST', body:JSON.stringify({action})}); }
  catch(e) { $('status').textContent = errText(e.message); }
}
async function sendMedia(action){
  try { await api('/api/media', {method:'POST', body:JSON.stringify({action})}); await refresh(); }
  catch(e) { $('status').textContent = errText(e.message); }
}
async function restartApp(){
  if(!confirm(T.restartConfirm)) return;
  try { await api('/api/restart', {method:'POST', body:'{}'}); $('status').textContent = T.restarting; }
  catch(e) { alert(e.message); }
}
document.querySelectorAll('[data-input]').forEach(b => b.onclick = () => sendInput(b.dataset.input));
document.querySelectorAll('[data-media]').forEach(b => b.onclick = () => sendMedia(b.dataset.media));
$('music').oninput = () => { $('musicLabel').textContent = $('music').value + '%'; scheduleAudio(); };
$('app').oninput = () => { $('appLabel').textContent = $('app').value + '%'; scheduleAudio(); };
$('music').onchange = () => scheduleAudio(0);
$('app').onchange = () => scheduleAudio(0);
$('output').onchange = () => scheduleAudio(0);
document.addEventListener('keydown', event => {
  if(event.target.matches('input,textarea,select')) return;
  const maps = {ArrowUp:'up',ArrowDown:'down',ArrowLeft:'left',ArrowRight:'right',Enter:'select',Escape:'back'};
  const action = maps[event.key];
  if(action){ event.preventDefault(); sendInput(action); }
});
$('token').value = token;
refresh(); loadSettings(); setInterval(refresh, 3000);
</script>
</body></html>
"""

_TOKENS = (
    "loading", "token_placeholder", "use_token", "music", "previous",
    "play_pause", "next", "navigation", "up", "left", "down", "right",
    "select", "back", "home", "siri", "keyboard_hint", "audio", "live",
    "applying", "apps_voice", "output_device", "output_placeholder",
    "volume_hint", "advanced_json", "advanced_hint", "apply_json", "reload",
    "restart", "restart_confirm", "restarting", "connected", "yes", "no",
    "music_short", "apps_voice_short", "output_short", "system_lower",
    "invalid_json", "error_prefix",
)


def render_remote_html() -> str:
    """Builds the remote control page in the active language."""
    html = _TEMPLATE.replace("{{lang}}", get_language())
    for token in _TOKENS:
        html = html.replace("{{" + token + "}}", t("remote." + token))
    return html
