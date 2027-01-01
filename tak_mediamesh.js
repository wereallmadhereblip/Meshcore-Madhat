(function(){
  const st = document.createElement('style');
  st.textContent = `
    body[data-theme="tron"] .dashboard-header {
      flex-wrap: nowrap !important;
      align-items: center !important;
      gap: 6px !important;
    }
    body[data-theme="tron"] .noise-floor {
      flex: 1 1 280px !important;
      min-width: 220px !important;
      max-width: 330px !important;
    }
    body[data-theme="tron"] .noise-floor-canvas {
      width: 100% !important;
    }
    body[data-theme="tron"] .header-meta {
      margin-left: auto !important;
      flex: 0 1 auto !important;
      gap: 6px !important;
    }
    body[data-theme="tron"] .tron-quick-tabs {
      flex: 0 0 auto !important;
      gap: 4px !important;
    }
    .chat-panel form {
      display: flex !important;
      align-items: center !important;
      gap: 6px !important;
    }
    .chat-panel form button[type="button"],
    .chat-panel form .mc-emoji-btn,
    .chat-panel form .mm-attach-btn {
      width: 28px !important;
      min-width: 28px !important;
      max-width: 28px !important;
      height: 28px !important;
      min-height: 28px !important;
      padding: 0 !important;
      font-size: 13px !important;
      display: inline-flex !important;
      align-items: center !important;
      justify-content: center !important;
      flex: 0 0 28px !important;
    }
    .chat-panel form input[type="text"],
    .chat-panel form input:not([type]) {
      flex: 1 1 auto !important;
      width: 100% !important;
      min-width: 0 !important;
    }
    .chat-panel form button:not([type="button"]) {
      flex: 0 0 auto !important;
    }
  `;
  document.head.appendChild(st);
})();

document.addEventListener('DOMContentLoaded', () => {
  const navs = document.querySelectorAll('.nav-tab[data-view="energy"]');
  navs.forEach(btn => {
    const b = document.createElement('button');
    b.type = 'button'; if (!btn.closest('.tron-quick-tabs')) b.className = 'nav-tab'; b.dataset.view = 'opentak';
    b.setAttribute('aria-pressed', 'false'); b.textContent = 'Open TAK';
    b.onclick = () => { showView('opentak'); loadOpenTakState(); };
    btn.after(b);
  });
  const themeTab = document.querySelector('.settings-tab[data-settings-tab="preferences"]');
  const settingsCard = document.querySelector('#settings-view .card');
  if (themeTab && settingsCard) {
    const mt = document.createElement('button');
    mt.type = 'button'; mt.className = 'settings-tab'; mt.dataset.settingsTab = 'mediamesh';
    mt.setAttribute('aria-pressed', 'false'); mt.textContent = 'MediaMesh';
    mt.onclick = () => { showSettingsTab('mediamesh'); loadMediaMeshSettings(); };
    themeTab.after(mt);
    const sec = document.createElement('section');
    sec.id = 'settings-mediamesh-panel'; sec.className = 'settings-tab-panel'; sec.hidden = true;
    sec.innerHTML = `<div class="settings-grid" id="mm-grid"></div><div class="settings-actions" style="margin-top:10px"><button type="button" onclick="saveMediaMeshSettings()">Save MediaMesh</button><p id="mm-save-status" class="settings-status"></p></div>`;
    settingsCard.appendChild(sec);
  }
  const mmg = document.getElementById('mm-grid');
  if (mmg) mmg.innerHTML = `
    <div class="settings-item"><span class="header-label">RADIO2</span><h3>MediaMesh Radio2</h3>
      <label><input type="checkbox" id="mm-radio2-enabled"> Enable radio2</label>
      <label>Sent on radio2<select id="mm-sent-on"><option value="photos_voice">Photos & voice</option><option value="voice_only">Voice only</option><option value="all_media">All media</option><option value="main_only">Main mesh only</option></select></label>
      <label><input type="checkbox" id="mm-r2-prefix" checked> #r2-... channels always use radio2</label>
    </div>
    <div class="settings-item"><span class="header-label">RF PRESET</span><h3>Modulation</h3>
      <label>Preset<select id="mm-preset" onchange="applyMediaMeshPreset()"><option value="fast_250">250 kHz · fast (911.150 MHz, SF7, 4/5)</option><option value="range_125">125 kHz · range (911.150 MHz, SF7, 4/5)</option><option value="custom">Custom</option></select></label>
      <label>Freq (MHz)<input type="number" id="mm-freq" step="0.001" value="911.150"></label>
      <label>BW (kHz)<select id="mm-bw"><option value="62.5">62.5</option><option value="125">125</option><option value="250" selected>250</option><option value="500">500</option></select></label>
      <label>SF<select id="mm-sf"><option>6</option><option selected>7</option><option>8</option><option>9</option><option>10</option><option>11</option><option>12</option></select></label>
      <label>CR<select id="mm-cr"><option value="5" selected>4/5</option><option value="6">4/6</option><option value="7">4/7</option><option value="8">4/8</option></select></label>
    </div>`;
  if (mmg) mmg.innerHTML += `
    <div class="settings-item"><span class="header-label">CODECS</span><h3>Voice &amp; Photos</h3>
      <label>Voice Codec<select id="mm-voice-codec" onchange="window._mmVoiceCodec=this.value"><option value="mimi_1100">Mimi 1.1 kb/s (max 20s)</option><option value="codec2_1200">Codec2 1200 bit/s</option><option value="codec2_1600">Codec2 1600 bit/s</option><option value="codec2_3200">Codec2 3200 bit/s</option></select></label>
      <label>Photo Detail<select id="mm-photo-quality"><option value="standard">Standard (~2.7 KB)</option><option value="more_detail">More detail (~5.4 KB)</option><option value="sharp">Sharp (~11 KB)</option><option value="super_sharp">Super Sharp (~38.5 KB)</option></select></label>
      <label><input type="checkbox" id="mm-sharpen" checked> Sharpen text &amp; faces</label>
      <label><input type="checkbox" id="mm-autoplay-dm" checked> Auto-play voice DMs</label>
      <label><input type="checkbox" id="mm-autodownload-media" checked> Auto-download attachments</label>
    </div>
    <div class="settings-item"><span class="header-label">TEMP &amp; CLI</span><h3>Temporary Radio2</h3>
      <p id="mm-temp-status" class="settings-description">No temporary override.</p>
      <div style="display:flex;gap:6px;flex-wrap:wrap"><button type="button" class="secondary" style="width:auto" onclick="setMediaMeshTemp(15)">15m</button><button type="button" class="secondary" style="width:auto" onclick="setMediaMeshTemp(60)">1h</button><button type="button" class="secondary" style="width:auto" onclick="setMediaMeshTemp(0)">Stop</button></div>
      <div style="display:flex;gap:6px;margin-top:8px"><input type="text" id="mm-cli-cmd" placeholder="radio2 status"><button type="button" style="width:auto" onclick="runMediaMeshCmd()">Run</button></div>
      <pre id="mm-cli-out" style="margin-top:6px;font-size:11px">Ready.</pre>
    </div>`;
  const sv = document.getElementById('settings-view');
  if (sv) {
    const m = document.createElement('main');
    m.id = 'opentak-view'; m.className = 'view-panel page-view'; m.hidden = true;
    m.innerHTML = `<div class="settings-layout"><section class="card"><div class="panel-heading"><div><span class="eyebrow">MESHCORE OPEN TAK</span><h2>Tactical &amp; ATAK Bridge</h2></div><div style="display:flex;gap:6px"><button type="button" style="width:auto;background:#dc2626;color:#fff" onclick="triggerTakAlert('SOS / 911')">SOS</button><button type="button" style="width:auto;background:#d97706;color:#fff" onclick="triggerTakAlert('In contact')">Contact</button><button type="button" class="secondary" style="width:auto" onclick="triggerTakAlert('Ring the bell')">Bell</button></div></div><div id="tak-alert-box" hidden style="padding:8px;margin-bottom:8px;border:1px solid #ef4444;border-radius:6px"><strong id="tak-alert-txt"></strong> <button type="button" class="secondary" style="width:auto" onclick="cancelTakAlert()">Cancel</button></div><div class="settings-grid" id="tak-grid"></div></section></div>`;
    sv.before(m);
  }
  const tg = document.getElementById('tak-grid');
  if (tg) tg.innerHTML = `
    <div class="settings-item"><span class="header-label">TEAM</span><h3>Identity &amp; Position</h3>
      <label><input type="checkbox" id="tak-team-enabled"> Enable Team Mode</label>
      <label>Callsign<input type="text" id="tak-callsign" value="MADHAT-1"></label>
      <label>Role<select id="tak-role"><option>Command / HQ</option><option>Team lead</option><option>Team member</option><option>Medic</option><option>Navigator</option><option>Comms</option></select></label>
      <label>Status<select id="tak-status"><option>OK</option><option>Busy</option><option>Need help</option><option>Returning</option><option>Resting</option></select></label>
      <label>Lat<input type="number" id="tak-lat" step="0.000001" value="41.7689"></label>
      <label>Lon<input type="number" id="tak-lon" step="0.000001" value="-72.9634"></label>
    </div>
    <div class="settings-item"><span class="header-label">ATAK / TAK SERVER</span><h3>Cursor-on-Target</h3>
      <label><input type="checkbox" id="tak-local-multicast" checked> Local ATAK Wi-Fi (239.2.3.1:6969)</label>
      <label><input type="checkbox" id="tak-server-enabled"> Enable TAK Server</label>
      <label>Host<input type="text" id="tak-server-host" placeholder="tak.example.org"></label>
      <label>Port<input type="number" id="tak-server-port" value="8087"></label>
      <div style="display:flex;gap:6px;margin-top:8px"><button type="button" style="width:auto" onclick="saveOpenTakSettings()">Save &amp; Sync</button><a href="/api/opentak/export?format=zip" class="button secondary" style="padding:5px 10px;text-decoration:none">TAK .ZIP</a><a href="/api/opentak/export?format=gpx" class="button secondary" style="padding:5px 10px;text-decoration:none">GPX</a></div>
      <p id="tak-save-status" class="settings-status"></p>
    </div>
    <div class="settings-item"><span class="header-label">PINS</span><h3>Tactical Pins</h3>
      <label>Kind<select id="tak-pin-kind"><option>Point</option><option>Hazard</option><option>Landing zone</option><option>Medical</option><option>Staging / command post</option><option>Last known point</option></select></label>
      <label>Label<input type="text" id="tak-pin-label" placeholder="LZ Alpha"></label>
      <label>Note<input type="text" id="tak-pin-note" placeholder="Details"></label>
      <button type="button" style="width:auto;margin-top:6px" onclick="dropTakPin()">Drop Pin</button>
      <div id="tak-pins-list" style="margin-top:8px;font-size:12px"></div>
    </div>
    <div class="settings-item"><span class="header-label">REPORTS</span><h3>SALUTE / CASEVAC</h3>
      <label>Form<select id="tak-rep-form"><option value="SALUTE">SALUTE</option><option value="CASEVAC">CASEVAC 9-Line</option><option value="Report">General Report</option></select></label>
      <label>Level<select id="tak-rep-level"><option>Critical</option><option>Active</option><option selected>Observed</option><option>Other</option></select></label>
      <label>Summary<input type="text" id="tak-rep-summary" placeholder="Report details..."></label>
      <button type="button" style="width:auto;margin-top:6px" onclick="submitTakReport()">File Report</button>
      <div id="tak-reports-list" style="margin-top:8px;font-size:12px"></div>
    </div>`;
});
function applyMediaMeshPreset(){
  const p=document.getElementById('mm-preset')?.value;
  if(p==='fast_250'){document.getElementById('mm-freq').value='911.150';document.getElementById('mm-bw').value='250';document.getElementById('mm-sf').value='7';document.getElementById('mm-cr').value='5';}
  else if(p==='range_125'){document.getElementById('mm-freq').value='911.150';document.getElementById('mm-bw').value='125';document.getElementById('mm-sf').value='7';document.getElementById('mm-cr').value='5';}
}
async function loadMediaMeshSettings(){
  const d=await (await fetch('/api/mediamesh')).json();
  document.getElementById('mm-radio2-enabled').checked=!!d.radio2_enabled;
  document.getElementById('mm-sent-on').value=d.sent_on_radio2||'photos_voice';
  document.getElementById('mm-preset').value=d.preset||'fast_250';
  document.getElementById('mm-freq').value=d.freq_mhz||911.150;
  document.getElementById('mm-bw').value=String(d.bw_khz||250);
  document.getElementById('mm-sf').value=String(d.sf||7);
  document.getElementById('mm-cr').value=String(d.cr||5);
  document.getElementById('mm-r2-prefix').checked=d.r2_prefix_auto!==false;
  document.getElementById('mm-voice-codec').value=d.voice_codec||'codec2_1200';
  document.getElementById('mm-photo-quality').value=d.photo_quality||'standard';
  document.getElementById('mm-sharpen').checked=d.sharpen_text_faces!==false;
  document.getElementById('mm-autoplay-dm').checked=d.autoplay_voice_dm!==false;
  const adEl=document.getElementById('mm-autodownload-media'); if(adEl) adEl.checked=d.autodownload_media!==false; window._mmAutoDl=(d.autodownload_media!==false);
  document.getElementById('mm-temp-status').textContent=d.temp_profile?'Temp active until '+new Date(d.temp_profile.expires_at*1000).toLocaleTimeString():'No temporary override.';
}
async function saveMediaMeshSettings(){
  const body={radio2_enabled:document.getElementById('mm-radio2-enabled').checked,sent_on_radio2:document.getElementById('mm-sent-on').value,preset:document.getElementById('mm-preset').value,freq_mhz:Number(document.getElementById('mm-freq').value),bw_khz:Number(document.getElementById('mm-bw').value),sf:Number(document.getElementById('mm-sf').value),cr:Number(document.getElementById('mm-cr').value),r2_prefix_auto:document.getElementById('mm-r2-prefix').checked,voice_codec:document.getElementById('mm-voice-codec').value,photo_quality:document.getElementById('mm-photo-quality').value,sharpen_text_faces:document.getElementById('mm-sharpen').checked,autoplay_voice_dm:document.getElementById('mm-autoplay-dm').checked};
  await fetch('/api/mediamesh',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  document.getElementById('mm-save-status').textContent='MediaMesh settings saved.';
}
async function setMediaMeshTemp(minutes){
  await fetch('/api/mediamesh/temp',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({minutes,freq_mhz:Number(document.getElementById('mm-freq').value),bw_khz:Number(document.getElementById('mm-bw').value),sf:Number(document.getElementById('mm-sf').value),cr:Number(document.getElementById('mm-cr').value)})});
  loadMediaMeshSettings();
}
async function runMediaMeshCmd(){
  const cmd=document.getElementById('mm-cli-cmd').value.trim();if(!cmd)return;
  const d=await (await fetch('/api/mediamesh/cmd',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cmd})})).json();
  document.getElementById('mm-cli-out').textContent=d.output;
}
function renderOpenTakState(d){
  document.getElementById('tak-team-enabled').checked=!!d.team_enabled;
  document.getElementById('tak-callsign').value=d.callsign||'MADHAT-1';
  document.getElementById('tak-role').value=d.role||'Command / HQ';
  document.getElementById('tak-status').value=d.status||'OK';
  document.getElementById('tak-lat').value=d.lat??41.7689;
  document.getElementById('tak-lon').value=d.lon??-72.9634;
  document.getElementById('tak-local-multicast').checked=d.local_atak_multicast!==false;
  document.getElementById('tak-server-enabled').checked=!!d.tak_server_enabled;
  document.getElementById('tak-server-host').value=d.tak_server_host||'';
  document.getElementById('tak-server-port').value=d.tak_server_port||8087;
  const ab=document.getElementById('tak-alert-box');
  if(d.active_alert){ab.hidden=false;document.getElementById('tak-alert-txt').textContent='ALERT: '+d.active_alert.type+' ('+d.active_alert.author+')';}else{ab.hidden=true;}
  document.getElementById('tak-pins-list').innerHTML=(d.pins||[]).map(p=>`<div>[${p.kind}] <strong>${p.label}</strong> (${p.lat}, ${p.lon}) <button type="button" class="secondary" style="width:auto;padding:1px 6px" onclick="deleteTakPin('${p.id}')">✕</button></div>`).join('')||'No pins.';
  const peers=(d.external_tak_peers||[]).map(p=>`<div style="color:#38bdf8">ATAK Peer: <strong>${p.callsign}</strong> (${p.lat}, ${p.lon})</div>`).join('');
  document.getElementById('tak-reports-list').innerHTML=peers+((d.reports||[]).map(r=>`<div>[${r.form}·${r.level}] ${r.summary}</div>`).join('')||'No reports.');
}
async function loadOpenTakState(){renderOpenTakState(await (await fetch('/api/opentak')).json());}
async function saveOpenTakSettings(){
  const body={team_enabled:document.getElementById('tak-team-enabled').checked,callsign:document.getElementById('tak-callsign').value,role:document.getElementById('tak-role').value,status:document.getElementById('tak-status').value,lat:Number(document.getElementById('tak-lat').value),lon:Number(document.getElementById('tak-lon').value),local_atak_multicast:document.getElementById('tak-local-multicast').checked,tak_server_enabled:document.getElementById('tak-server-enabled').checked,tak_server_host:document.getElementById('tak-server-host').value,tak_server_port:Number(document.getElementById('tak-server-port').value)};
  const d=await (await fetch('/api/opentak',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();
  renderOpenTakState(d.tak);document.getElementById('tak-save-status').textContent='Saved & sent '+d.cot_sent+' CoT packet(s).';
}
async function dropTakPin(){
  const body={action:'add',kind:document.getElementById('tak-pin-kind').value,label:document.getElementById('tak-pin-label').value||'Pin',note:document.getElementById('tak-pin-note').value,lat:Number(document.getElementById('tak-lat').value),lon:Number(document.getElementById('tak-lon').value)};
  renderOpenTakState((await (await fetch('/api/opentak/pin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json()).tak);
}
async function deleteTakPin(id){renderOpenTakState((await (await fetch('/api/opentak/pin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:'delete',id})})).json()).tak);}
async function submitTakReport(){
  const body={form:document.getElementById('tak-rep-form').value,level:document.getElementById('tak-rep-level').value,summary:document.getElementById('tak-rep-summary').value,lat:Number(document.getElementById('tak-lat').value),lon:Number(document.getElementById('tak-lon').value)};
  if(!body.summary)return;document.getElementById('tak-rep-summary').value='';
  renderOpenTakState((await (await fetch('/api/opentak/report',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json()).tak);
}
async function triggerTakAlert(type){renderOpenTakState((await (await fetch('/api/opentak/alert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type,lat:Number(document.getElementById('tak-lat').value),lon:Number(document.getElementById('tak-lon').value)})})).json()).tak);}
async function cancelTakAlert(){renderOpenTakState((await (await fetch('/api/opentak/alert',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cancel:true})})).json()).tak);}
document.addEventListener('DOMContentLoaded', () => {
  ['node', 'channel'].forEach(kind => {
    const inp = document.getElementById(kind + '-message');
    if (!inp || !inp.parentElement) return;
    const btn = document.createElement('button');
    btn.type = 'button'; btn.className = 'secondary'; btn.textContent = '+';
    btn.title = 'Send Photo or Voice Message (MediaMesh)';
    btn.style.cssText = 'width:auto;padding:0 11px;font-size:18px;font-weight:700';
    btn.onclick = () => openMediaComposer(kind);
    inp.parentElement.prepend(btn);
  });
});
let _mmRec = null, _mmChunks = [], _mmAudioUrl = '', _mmPhotoUrl = '', _mmTargetKind = 'node';
function openMediaComposer(kind) {
  _mmTargetKind = kind;
  const sel = kind === 'node' ? (typeof selectedNodeId !== 'undefined' ? selectedNodeId : '') : (typeof selectedChannelId !== 'undefined' ? selectedChannelId : '');
  if (!sel) { alert('Select a ' + kind + ' first.'); return; }
  let m = document.getElementById('mm-media-modal');
  if (!m) {
    m = document.createElement('div'); m.id = 'mm-media-modal';
    m.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,0.72);z-index:2000;display:flex;align-items:center;justify-content:center;padding:12px';
    m.innerHTML = `<div class="card" style="max-width:420px;width:100%;padding:16px"><div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px"><strong>Send Photo or Voice (MediaMesh)</strong><button type="button" class="secondary" style="width:auto;padding:2px 8px" onclick="document.getElementById('mm-media-modal').hidden=true">✕</button></div><div id="mm-modal-body"></div></div>`;
    document.body.appendChild(m);
  }
  m.hidden = false;
  const peer = kind==='node'?(document.getElementById('node-chat-title')?.textContent||'Peer'):(document.getElementById('channel-chat-title')?.textContent||'Channel');
  const bps = window._mmCodec2Bps || 1200;
  document.getElementById('mm-modal-body').innerHTML = `<div style="margin-bottom:12px;padding-bottom:12px;border-bottom:1px solid var(--border)"><div style="font-weight:700;margin-bottom:6px">Photo to ${peer.replace(/</g,'&lt;')}</div><div style="display:flex;gap:8px;margin-bottom:8px"><button type="button" class="secondary" style="flex:1;padding:8px" onclick="document.getElementById('mm-cam-in').click()">📷 Take Photo</button><button type="button" class="secondary" style="flex:1;padding:8px" onclick="document.getElementById('mm-gal-in').click()">🖼️ Choose from Gallery</button></div><input type="file" id="mm-cam-in" accept="image/*" capture="environment" hidden onchange="previewMeshPhoto(this)"><input type="file" id="mm-gal-in" accept="image/*" hidden onchange="previewMeshPhoto(this)"><div id="mm-photo-ed" hidden><img id="mm-photo-img" style="max-width:100%;max-height:210px;border-radius:10px;display:block;margin:0 auto 8px"><div id="mm-q-pills" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px"><button type="button" class="secondary" data-q="standard" onclick="setMmPhotoQuality('standard')" style="width:auto;padding:4px 10px;border-radius:999px;font-size:12px">Standard</button><button type="button" class="secondary" data-q="more_detail" onclick="setMmPhotoQuality('more_detail')" style="width:auto;padding:4px 10px;border-radius:999px;font-size:12px">More detail</button><button type="button" class="secondary" data-q="sharp" onclick="setMmPhotoQuality('sharp')" style="width:auto;padding:4px 10px;border-radius:999px;font-size:12px">Sharp</button><button type="button" class="secondary" data-q="super_sharp" onclick="setMmPhotoQuality('super_sharp')" style="width:auto;padding:4px 10px;border-radius:999px;font-size:12px">Super Sharp</button></div><div id="mm-q-desc" style="font-size:11px;color:var(--muted);margin-bottom:8px"></div><label style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;cursor:pointer"><span><strong>Sharpen text and faces</strong></span><input type="checkbox" id="mm-sh-tog" checked onchange="refreshMmPhotoEstimate()"></label><input id="mm-photo-cap" maxlength="60" placeholder="Add a caption" style="margin-bottom:8px"><div style="display:flex;justify-content:space-between;align-items:center"><span id="mm-photo-prev" style="font-size:11px;color:var(--muted)">Ready</span><button type="button" id="mm-photo-send" style="width:auto;padding:6px 14px" onclick="sendMeshMedia('photo')">➤ Send</button></div></div></div><div style="text-align:center"><div style="font-weight:700">Voice message to ${peer.replace(/</g,'&lt;')}</div><div style="font-size:11px;color:var(--muted);margin:3px 0 8px">${(window._mmVoiceCodec||document.getElementById('mm-voice-codec')?.value)==='mimi_1100'?'Mimi ~1.1 kb/s · max 20s':('Codec2 '+bps+' bps · max 20s')}</div><button type="button" class="secondary" style="width:auto;padding:4px 10px;font-size:12px;margin-bottom:8px" onclick="document.getElementById('mm-media-modal').hidden=true;showView('settings');showSettingsTab('mediamesh');if(typeof loadMediaMeshSettings==='function')loadMediaMeshSettings();">⚙ Voice settings</button><div id="mm-rec-status" style="font-weight:600;margin-bottom:8px">Tap to record</div><button type="button" id="mm-rec-btn" onclick="toggleMeshVoiceRec()" style="width:62px;height:62px;border-radius:50%;background:#2563eb;color:#fff;border:0;font-size:24px">🎙</button><audio id="mm-audio-prev" controls hidden style="width:100%;margin-top:8px"></audio><div style="margin-top:6px"><button type="button" id="mm-voice-send" hidden style="width:auto" onclick="sendMeshMedia('voice')">Send Voice</button></div></div>`;
}
function previewMeshPhoto(inp) {
  const file = inp.files && inp.files[0]; if (!file) return;
  const reader = new FileReader();
  reader.onload = e => {
    const img = new Image();
    img.onload = () => {
      const q = document.getElementById('mm-photo-quality')?.value || 'standard';
      const maxW = q === 'sharp' ? 320 : (q === 'more_detail' ? 220 : 160);
      const scale = Math.min(1, maxW / img.width);
      const c = document.createElement('canvas');
      c.width = Math.round(img.width * scale); c.height = Math.round(img.height * scale);
      c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
      _mmPhotoUrl = c.toDataURL('image/jpeg', q === 'sharp' ? 0.65 : 0.45);
      const kb = (Math.round(_mmPhotoUrl.length * 0.75 / 102.4) / 10).toFixed(1);
      document.getElementById('mm-photo-prev').innerHTML = `<img src="${_mmPhotoUrl}" style="max-width:100%;border-radius:6px;margin:4px 0"><br>Mesh size: ~${kb} KB (${c.width}×${c.height})`;
      document.getElementById('mm-photo-send').hidden = false;
    };
    img.src = e.target.result;
  };
  reader.readAsDataURL(file);
}
async function toggleMeshVoiceRec() {
  const btn = document.getElementById('mm-rec-btn'), st = document.getElementById('mm-rec-status');
  if (_mmRec && _mmRec.state === 'recording') { _mmRec.stop(); btn.textContent = '🎙'; return; }
  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    _mmChunks = []; _mmRec = new MediaRecorder(stream);
    _mmRec.ondataavailable = e => { if (e.data.size) _mmChunks.push(e.data); };
    _mmRec.onstop = () => {
      stream.getTracks().forEach(t => t.stop());
      const blob = new Blob(_mmChunks, { type: 'audio/webm' });
      const r = new FileReader();
      r.onload = e => {
        _mmAudioUrl = e.target.result;
        const au = document.getElementById('mm-audio-prev'); au.src = _mmAudioUrl; au.hidden = false;
        document.getElementById('mm-voice-send').hidden = false; st.textContent = 'Recorded (' + (blob.size / 1024).toFixed(1) + ' KB)';
      };
      r.readAsDataURL(blob);
    };
    _mmRec.start(); btn.textContent = '⏹ Stop'; st.textContent = 'Recording (max 20s)...';
    setTimeout(() => { if (_mmRec && _mmRec.state === 'recording') { _mmRec.stop(); btn.textContent = '🎙'; } }, 20000);
  } catch (err) { st.innerHTML = !navigator.mediaDevices ? 'Mic blocked on HTTP: open <code>chrome://flags/#unsafely-treat-insecure-origin-as-secure</code>, add <code>' + location.origin + '</code>, set Enabled &amp; Relaunch.' : ('Mic error: ' + err.message); }
}
async function sendMeshMedia(type) {
  const data_url = type === 'photo' ? _mmPhotoUrl : _mmAudioUrl; if (!data_url) return;
  const payload = type==='photo' ? {kind:type,data_url,quality:window._mmPhotoQuality||'standard',sharpen:!!document.getElementById('mm-sh-tog')?.checked,caption:document.getElementById('mm-photo-cap')?.value||''} : {kind:type,data_url};
  const res = await (await fetch('/api/mediamesh/send', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) })).json();
  const box = document.getElementById(_mmTargetKind + '-message');
  if (box) {
    const chunks = Math.max(1, Math.ceil((res.bytes || 2400) / 180));
    box.value = type === 'photo' ? `VI1:${res.id}:${chunks}:i:23 IMAGE` : `VE3:${res.id}:${chunks}:v:5 VOICE`;
    if (res.text) box.value = res.text;
    document.getElementById('mm-media-modal').hidden = true;
    box.form.requestSubmit();
  }
}
function upgradeMediaBubbles() {
  document.querySelectorAll('.chat-message-body').forEach(el => {
    if (el.dataset.mmUpgraded) return;
    const txt = (el.textContent || '').trim();
    const mLoc = txt.match(/(Photo|Voice)\s+#([a-z0-9]+)/i);
    if (mLoc) {
      el.dataset.mmUpgraded = '1';
      const isP = mLoc[1].toLowerCase() === 'photo', id = mLoc[2];
      fetch('/api/mediamesh/media/' + id).then(r => r.json()).then(d => {
        if (!d.data_url) return;
        el.innerHTML = isP
          ? '<img src="' + d.data_url + '" style="max-width:230px;border-radius:8px;display:block;cursor:pointer" onclick="window.open(this.src)">'
          : '<audio controls src="' + d.data_url + '" style="max-width:230px;height:34px"></audio>';
      }).catch(() => {});
      return;
    }
    const mTak = txt.match(/(VE3|VI1):([a-z0-9]+):(\d+)\s+(IMAGE|VOICE|PTT)/i);
    if (mTak) {
      el.dataset.mmUpgraded = '1';
      const proto = mTak[1], id = mTak[2], kb = (Number(mTak[3]) / 1024).toFixed(1), kind = mTak[4].toUpperCase();
      const label = kind === 'IMAGE' ? 'Photo' : 'Voice (PTT)';
      el.innerHTML = '<div style="padding:6px 8px;border-radius:8px;background:rgba(56,189,248,0.16);border:1px solid rgba(56,189,248,0.5)">'
        + '<div style="font-weight:700;font-size:12px">Open TAK ' + label + ' (' + kb + ' KB)</div>'
        + '<div style="font-size:10px;opacity:0.85">ID: ' + id + ' (' + proto + ')</div>'
        + '<button type="button" class="secondary" style="width:auto;padding:2px 8px;font-size:11px;margin-top:4px" onclick="pullOpenTakMedia(\'' + id + '\',\'' + kind + '\',this)">Pull Media</button></div>';
    }
  });
}
async function pullOpenTakMedia(id, kind, btn) {
  btn.disabled = true; btn.textContent = 'Pulling...';
  const r = await fetch('/api/mediamesh/media/' + id);
  if (r.ok) {
    const d = await r.json();
    btn.parentElement.innerHTML = kind === 'IMAGE'
      ? '<img src="' + d.data_url + '" style="max-width:230px;border-radius:8px">'
      : '<audio controls src="' + d.data_url + '" style="max-width:230px;height:34px"></audio>';
    return;
  }
  await fetch('/api/mediamesh/cmd', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ cmd: 'radio2 pull ' + id }) });
  setTimeout(() => { btn.disabled = false; btn.textContent = 'Retry Pull (' + id + ')'; }, 2000);
}
setInterval(upgradeMediaBubbles, 500);

;(function () {
  var RE = /(VE3|VI1|VM1):([0-9a-z]+(?::[0-9a-z]+){2,})(?:\s+(.*))?$/i;
  async function card(el) {
    el.dataset.mmCard = '1';
    var m = (el.textContent || '').trim().match(RE);
    if (!m) return;
    var type = m[1].toUpperCase(), f = m[2].split(':'), id = f[0];
    var note = (m[3] || '').replace(/^(IMAGE|VOICE|PTT)\b\s*/i, '');
    var isImg = type === 'VI1', title = isImg ? '\uD83D\uDCF7 Photo' : '\uD83C\uDF99 Voice message';
    if (type === 'VE3' && f.length >= 4) title += ' \u00B7 ' + parseInt(f[3], 36) + ' s';
    el.title = m[0];
    try {
      var r = await fetch('/api/mediamesh/media/' + id);
      if (r.ok) {
        var d = await r.json();
        if (d.data_url) {
          el.innerHTML = isImg
            ? '<img src="' + d.data_url + '" style="max-width:240px;border-radius:8px;display:block;cursor:pointer" onclick="window.open(this.src)">'
            : '<audio controls src="' + d.data_url + '" style="max-width:240px;height:34px"></audio>';
          if (note) { var c = document.createElement('div'); c.textContent = note; el.appendChild(c); }
          return;
        }
      }
    } catch (e) {}
    var head = document.createElement('strong'), btn = document.createElement('button');
    head.textContent = title + ' (' + id + ')';
    btn.type = 'button'; btn.className = 'secondary'; btn.textContent = 'Pull via Radio2';
    btn.style.cssText = 'width:auto;padding:2px 8px;font-size:11px;margin-top:4px;display:block';
    btn.onclick = function () { pullOpenTakMedia(id, isImg ? 'IMAGE' : 'VOICE', btn); };
    if (window._mmAutoDl !== false && !el.dataset.mmAutoStarted) {
      el.dataset.mmAutoStarted = '1';
      btn.textContent = 'Auto-downloading via Radio2...';
      setTimeout(() => pullOpenTakMedia(id, isImg ? 'IMAGE' : 'VOICE', btn), 150);
    }
    el.replaceChildren(head, btn);
    if (note) { var cap = document.createElement('div'); cap.textContent = note; el.appendChild(cap); }
  }
  function scan() { document.querySelectorAll('.chat-message-body:not([data-mm-card])').forEach(card); }
  new MutationObserver(scan).observe(document.body, {childList: true, subtree: true});
  scan();
})();

fetch('/api/mediamesh').then(r=>r.json()).then(d=>{window._mmAutoDl=(d.autodownload_media!==false);}).catch(()=>{});


(function(){
  const KEY = 'madhat_noise_samples_v1';
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) || '[]');
    if (Array.isArray(saved) && saved.length && typeof noiseSamples !== 'undefined') {
      noiseSamples.splice(0, noiseSamples.length, ...saved.slice(-90));
      const last = noiseSamples[noiseSamples.length - 1];
      const lbl = document.getElementById('noise-floor-value');
      if (lbl && last && typeof last.v === 'number') {
        lbl.textContent = last.v + ' dBm';
        if (typeof noiseHealthInfo === 'function') lbl.style.color = noiseHealthInfo(last.v).color;
      }
      if (typeof drawNoiseScope === 'function') setTimeout(drawNoiseScope, 50);
    }
  } catch (e) {}
  setInterval(() => {
    try {
      if (typeof noiseSamples !== 'undefined' && noiseSamples.length) {
        localStorage.setItem(KEY, JSON.stringify(noiseSamples.slice(-90)));
      }
    } catch (e) {}
  }, 2000);
})();


(function(){
  setTimeout(() => { if (typeof drawNoiseScope === 'function') drawNoiseScope(); }, 150);
  setInterval(() => {
    if (typeof pollNoiseFloor === 'function') pollNoiseFloor();
  }, 1500);
})();


(function(){
  const _origLoadMM = window.loadMediaMeshSettings;
  window.loadMediaMeshSettings = async function(){
    if (typeof _origLoadMM === 'function') await _origLoadMM.apply(this, arguments);
    if (typeof injectVoiceSettingsCard === 'function') injectVoiceSettingsCard();
  };
})();

const MM_Q_INFO={standard:'Same airtime as one voice message · ~18 packets · ~3s air',more_detail:'2× a voice message · ~36 packets · ~7s air',sharp:'About 2× resolution, 4× a voice message · ~71 packets · ~14s air',super_sharp:'Up to 1024 px, 14× a voice message · ~247 packets · ~47s air'};
window.setMmPhotoQuality=function(q){window._mmPhotoQuality=q;document.querySelectorAll('#mm-q-pills button').forEach(b=>{const a=b.dataset.q===q;b.style.background=a?'#2563eb':'';b.style.color=a?'#fff':'';});const d=document.getElementById('mm-q-desc');if(d)d.textContent=MM_Q_INFO[q]||MM_Q_INFO.standard;refreshMmPhotoEstimate();};
window.refreshMmPhotoEstimate=async function(){if(!_mmPhotoUrl)return;const p=document.getElementById('mm-photo-prev');if(p)p.textContent='Encoding preview...';try{const r=await fetch('/api/mediamesh/send',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({kind:'photo',data_url:_mmPhotoUrl,quality:window._mmPhotoQuality||'standard',sharpen:!!document.getElementById('mm-sh-tog')?.checked,preview_only:true})});const d=await r.json();if(d.stats&&p)p.textContent=`${d.stats.bytes} bytes · sent at ${d.stats.w}×${d.stats.h} · ${d.stats.packets} packets · ~${d.stats.air_sec}s air`;}catch(e){}};
window.previewMeshPhoto=function(inp){const f=inp?.files?.[0];if(!f)return;const r=new FileReader();r.onload=e=>{_mmPhotoUrl=e.target.result;const ed=document.getElementById('mm-photo-ed');if(ed)ed.hidden=false;const im=document.getElementById('mm-photo-img');if(im)im.src=_mmPhotoUrl;setMmPhotoQuality(window._mmPhotoQuality||'standard');};r.readAsDataURL(f);};
window.quickReactMedia=function(em){const box=document.getElementById((_mmTargetKind||(typeof selectedNodeId!=='undefined'&&selectedNodeId?'node':'channel'))+'-message');if(box&&box.form){box.value=em;box.form.requestSubmit();}};
