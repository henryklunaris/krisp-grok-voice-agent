const $ = id => document.getElementById(id);
let ws, ctx, mic, playAt = 0, sources = [];

const worklet = `registerProcessor('pcm', class extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0][0];
    if (ch) {
      const out = new Int16Array(ch.length);
      for (let i = 0; i < ch.length; i++) out[i] = Math.max(-1, Math.min(1, ch[i])) * 32767;
      this.port.postMessage(out.buffer, [out.buffer]);
    }
    return true;
  }
});`;

function play(buf) {
  const pcm = new Int16Array(buf);
  const audio = ctx.createBuffer(1, pcm.length, 16000);
  audio.getChannelData(0).set(Float32Array.from(pcm, v => v / 32768));
  const src = ctx.createBufferSource();
  src.buffer = audio;
  src.connect(ctx.destination);
  playAt = Math.max(playAt, ctx.currentTime);
  src.start(playAt);
  playAt += audio.duration;
  sources.push(src);
  src.onended = () => sources = sources.filter(s => s !== src);
}

function stopAudio() {
  sources.forEach(s => s.stop());
  sources = [];
  playAt = 0;
}

const wsUrl = path => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${path}`;
async function start() {
  pauseAudio();
  // Browser noise suppression stays off so the test is fair
  mic = await navigator.mediaDevices.getUserMedia({
    audio: { noiseSuppression: false, autoGainControl: false, echoCancellation: true, channelCount: 1 }
  });
  ctx = new AudioContext({ sampleRate: 16000 });
  await ctx.audioWorklet.addModule(URL.createObjectURL(new Blob([worklet], { type: 'text/javascript' })));
  ws = new WebSocket(wsUrl('/ws'));
  ws.binaryType = 'arraybuffer';
  $('status').textContent = 'Connecting...';
  ws.onmessage = e => {
    if (typeof e.data !== 'string') return play(e.data);
    const m = JSON.parse(e.data);
    if (m.type === 'ready') {
      $('status').textContent = 'Connected, start talking';
      const node = new AudioWorkletNode(ctx, 'pcm');
      node.port.onmessage = ev => ws.readyState === 1 && ws.send(ev.data);
      const gain = ctx.createGain();
      gain.gain.value = 4; // quiet mics fall below Grok's voice detection
      ctx.createMediaStreamSource(mic).connect(gain).connect(node);
    } else if (m.type === 'stop_audio') stopAudio();
    else if (m.type === 'hang_up') setTimeout(stop, Math.max(0, playAt - ctx.currentTime) * 1000);
    else if (m.type === "error") warn(m.text);
  };
  ws.onclose = () => { if (!live && !$('takes').value) $('status').textContent = 'Call ended'; stop(); };
  $('btn').textContent = 'End call';
}

function stop() {
  if (!ctx) return;
  stopAudio();
  mic.getTracks().forEach(t => t.stop());
  ctx.close();
  ctx = null;
  ws?.close();
  $('btn').textContent = 'Start call';
}

$('btn').onclick = () => ctx ? stop() : start().catch(e => warn(e.message));

const paths = ['raw','clean'];
const warn = text => $('warning').textContent = text;
const fmt = seconds => [Math.floor(seconds/60),Math.floor(seconds%60)].map(v=>String(v).padStart(2,'0')).join(':');
const part = (p,sel) => $(p).querySelector(sel);
const historyBars = {raw:[],clean:[]};
let live=null, monitor, version=0, dual=true;
for(const p of paths){
  $(p).append($('panel').content.cloneNode(true));
  const state=p==='raw'?'OFF':'ON';
  part(p,'h2').setAttribute('aria-label','Krisp '+state);
  part(p,'h2 span').textContent=state;
  const wave=part(p,'.wave'), hint=part(p,'output');
  function position(e){
    const {left,width}=wave.getBoundingClientRect();
    const x=Math.max(0,Math.min(width,e.clientX-left));
    return {x,width,time:length*x/width};
  }
  wave.onpointermove=e=>{
    if(!wave.classList.contains('seekable') || e.pointerType==='touch')return;
    const {x,width,time}=position(e);
    hint.style.setProperty('--x',x+'px');
    hint.style.setProperty('--shift',(Math.max(27,Math.min(width-27,x))-x)+'px');
    hint.dataset.time=fmt(time);
    hint.hidden=false;
  };
  wave.onpointerleave=()=>hint.hidden=true;
  wave.onclick=e=>{
    if(wave.classList.contains('seekable'))seekTo(position(e).time);
  };
}
function paint(p,values,position){
  const g=part(p,'canvas').getContext('2d');
  g.clearRect(0,0,960,150);
  g.fillStyle=getComputedStyle($(p)).getPropertyValue('--ink');
  for(let i=0;i<120;i++){
    const h=Math.max(1,70*Math.sqrt(values[i+values.length-120]||0));
    g.fillRect(i*8,75-h,5,2*h);
  }
  if(position!=null){g.fillStyle='white';g.fillRect(957*position,0,3,150)}
}
function metrics(p,s){
  part(p,'.stats').replaceChildren();
  for(const [k,label] of Object.entries({speech:'Speech starts',overlaps:'Overlaps',clears:'Clears',cancelled:'Cancelled'})){
    const box=document.createElement('span'), n=document.createElement('b');
    n.textContent=s?.[k]??'–';
    box.append(n,' '+label);
    part(p,'.stats').append(box);
  }
}
function enableSeeking(enabled){
  for(const p of paths){
    part(p,'.wave').classList.toggle('seekable',enabled && !!buffers[p]);
    part(p,'output').hidden=true;
  }
}
function reset(){
  enableSeeking(false);
  version++; pauseAudio(); buffers={}; offset=0; summary=null; warn('');
  $('mix').hidden=true;
  for(const p of paths)$(p).classList.remove('listening');
  $('status').title='';
  $('player').hidden=$('zip').hidden=true;
  $('clock').textContent='00:00';
  $('delay').textContent='Krisp round trip · —';
  for(const p of paths){
    historyBars[p]=[];paint(p,[]);metrics(p);
    part(p,'.log').replaceChildren();part(p,'small').textContent='';
  }
}
function addLine(p,line){
  const log=part(p,'.log');
  let d=log.lastElementChild;
  const key=JSON.stringify([line.ms,line.role,line.key]);
  if(!d || d.dataset.key!==key){
    d=document.createElement('div');d.className='entry';d.dataset.key=key;
    const label=document.createElement('div');label.className='role';
    label.textContent=(line.role==='caller'?'Caller':'Grok')+'  ·  '+fmt(line.ms/1000);
    d.append(label,document.createElement('div'));log.append(d);
  }
  d.lastChild.textContent=line.text;log.scrollTop=log.scrollHeight;
}
let armed=false, bypassed=false;
function layout(off){
  bypassed=off;
  $('grid').classList.toggle('single',off);
  $('clean').hidden=$('b').hidden=off;
  if(off) $('delay').textContent='Krisp OFF · Direct to Grok';
}
function controls(){
  const connected=monitor?.readyState===WebSocket.OPEN;
  $('history').disabled=!!live;
  $('bypass').disabled=!connected || !!live;
  $('bypass').setAttribute('aria-pressed',armed);
  $('bypass').textContent=armed?'Next phone call · Krisp OFF (cancel)':'Bypass Krisp next phone call';
  $('route').disabled=!connected || !dual || armed || !!(live && bypassed);
}
$('bypass').onclick=()=>monitor.send(JSON.stringify({bypass_next:!armed}));
function labels(){
  controls();
  if($('takes').value)return;
  if(!live){
    layout(armed);
    if(!armed)$('delay').textContent='Krisp round trip · —';
  }
  if(bypassed){part('raw','small').textContent='● Live agent';return}
  for(const p of paths)part(p,'small').textContent=(!dual && p==='raw')?'Audio only':p===$('route').value?'● Live agent':'Comparison';
}
function callDate(id){
  const [date,t]=id.split('-');
  const zone=location.hostname==='localhost'?'':'Z'; // Render uses UTC
  const when=new Date(date.slice(0,4)+'-'+date.slice(4,6)+'-'+date.slice(6)+'T'+t.slice(0,2)+':'+t.slice(2,4)+':'+t.slice(4)+zone);
  return when.toLocaleString(undefined,{dateStyle:'medium',timeStyle:'medium'});
}
function insertTake(id){
  if(!Array.from($('takes').options).some(o=>o.value===id))
    $('takes').add(new Option(callDate(id)+' · '+id.split('-')[2],id),1);
}
async function listTakes(){
  const ids=await getJSON('/recordings/list');
  for(const id of [...ids].reverse())insertTake(id);
  return ids;
}
let remaining=[];
function showPage(){
  for(const id of remaining.splice(0,10)){
    const row=document.createElement('button'),info=document.createElement('span');
    const title=document.createElement('strong'),desc=document.createElement('small');
    const duration=document.createElement('time'),arrow=document.createElement('span');
    row.className='take';row.setAttribute('aria-current',String(id===$('takes').value));
    title.textContent=callDate(id);
    const source=id.includes('-phone-')?'Phone':'Browser';
    desc.textContent=source;arrow.className='arrow';arrow.textContent='▶';
    info.append(title,desc);row.append(info,duration,arrow);
    row.onclick=()=>openReplay(id);
    $('calls').append(row);
    getJSON('/recordings/'+id+'/summary.json').then(s=>{
      duration.textContent=fmt(s.duration/1000);
      desc.textContent=source+' · '+(s.krisp_bypassed?'Krisp OFF only':s.paths.length===2?'Krisp OFF + ON':'One Grok session');
    }).catch(()=>desc.textContent=source+' · Details unavailable');
  }
  $('more').hidden=!remaining.length;
}
function setFocus(on){
  document.body.classList.toggle('film',on);
  $('film').textContent=on?'Exit focus':'Focus view';
}
function openReplay(id){
  if(live)return;
  $('library').close();
  $('takes').value=id;
  setFocus(!!id);
  review().catch(fail);
}
$('more').onclick=showPage;
$('goLive').onclick=()=>openReplay('');
let libraryVersion=0;
$('history').onclick=async()=>{
  if(live)return;
  pauseAudio();
  const n=++libraryVersion;
  $('calls').replaceChildren();$('more').hidden=true;
  $('historyCount').textContent='';
  $('historyNote').textContent='Loading calls…';
  $('library').showModal();
  try{
    const ids=await listTakes();
    if(n!==libraryVersion || !$('library').open)return;
    remaining=ids;
    $('historyCount').textContent=ids.length+' saved '+(ids.length===1?'call':'calls');
    $('historyNote').textContent=ids.length?'Newest first · Local time · Select a call to open focus view.':'Completed calls will appear here after hangup.';
    showPage();
  }catch(e){$('historyNote').textContent='Could not load call history. Refresh the page and sign in again.'}
};
function show(m){
  if(m.type==='bypass'){armed=m.armed;labels()}
  else if(m.type==='toggle'){
    dual=m.dual;$('route').disabled=!dual;$('route').value=m.krisp?'clean':'raw';labels();
    if(!dual)warn('Single agent mode. Set SHOW_RAW=1 for both Grok sessions.');
  }else if(m.type==='call'){
    $('library').close();reset();live=m.id;layout(!m.paths.includes('clean'));$('takes').value='';$('takes').disabled=true;labels();
    $('status').textContent='Live · '+m.source;
    for(const p of paths)for(const line of m.lines?.[p]||[])addLine(p,line);
  }else if(m.type==='error')warn(m.text);
  else if(m.type==='saved'){
    insertTake(m.id);
    if(live===m.id){live=null;$('takes').disabled=false;controls();$('takes').value=m.id;review().catch(fail)}
  }else if(m.id===live && m.type==='line')addLine(m.path,m.line);
  else if(m.id===live && m.type==='meter'){
    $('clock').textContent=fmt(m.ms/1000);
    if(!bypassed)$('delay').textContent='Krisp round trip · '+(m.delay??'—')+' ms';
    for(const p of paths){
      const bars=historyBars[p];bars.push(m.levels[p]);if(bars.length>120)bars.shift();
      paint(p,bars);metrics(p,m.stats[p]);
    }
  }
}
function watch(){
  monitor=new WebSocket(wsUrl('/monitor'));
  monitor.onopen=()=>{$('connection').textContent='● Connected'};
  monitor.onmessage=e=>show(JSON.parse(e.data));
  monitor.onclose=()=>{
    $('connection').textContent='Reconnecting…';$('route').disabled=true;
    live=null;$('history').disabled=false;$('bypass').disabled=true;$('takes').disabled=false;setTimeout(watch,2000);
  };
}
$('route').onchange=()=>monitor.send(JSON.stringify({krisp:$('route').value==='clean'}));
$('film').onclick=()=>{setFocus(!document.body.classList.contains('film'))};

let summary,ac,buffers={},nodes=[],selected='clean',offset=0,origin=0,length=0,frame;
const fail=e=>warn(e.message);
async function fetchOK(url){
  const res=await fetch(url,{cache:'no-store'});
  if(!res.ok)throw Error('Could not load '+url);
  return res;
}
async function getJSON(url){return (await fetchOK(url)).json()}
async function review(){
  reset();
  const id=$('takes').value,v=version;
  if(!id){$('status').textContent='Waiting for a call';labels();return}
  $('status').textContent='Loading take…';
  const base='/recordings/'+id+'/';
  $('zip').href=base+'take.zip';$('zip').hidden=false;
  const s=await getJSON(base+'summary.json');
  if(v!==version)return;
  summary=s;
  $('track').querySelector('[value=agent]').disabled=!s.paths.some(p=>s.samples?.['agent-'+p]!==0);
  $('status').textContent='Replay · '+id.split('-')[2];
  $('status').title=callDate(id);
  $('clock').textContent=fmt(s.duration/1000);
  $('delay').textContent='Krisp round trip · median '+(s.latency_ms[50]??'—')+' ms';
  $('summary').textContent='Live agent routing · '+s.routes.map(r=>fmt(r.ms/1000)+' '+r.path).join(' → ')+
    '  ·  Krisp p95 '+(s.latency_ms[95]??'—')+' ms  ·  Replies include generated audio that may never have played.';
  layout(!!s.krisp_bypassed);
  if(bypassed)$('summary').textContent='Krisp bypassed for the entire call · One Grok session · Generated replies may include unplayed audio.';
  if(s.errors.length)warn(s.errors.map(e=>e.text).join(' · '));
  ac ||= new AudioContext();
  await Promise.all(paths.map(async p=>{
    if(s.paths.includes(p)){
      const lines=await getJSON(base+'transcript-'+p+'.json');
      if(v!==version)return;
      metrics(p,s.stats[p]);for(const l of lines)addLine(p,l);
      part(p,'.log').scrollTop=0;
    }
    part(p,'small').textContent=s.routes.some(r=>r.path===p)?'Sent to caller if available':s.paths.includes(p)?'Comparison':'Audio only';
  }));
  if(v!==version)return;
  $('track').value='full';selected='raw';await loadTracks();
}
// capture.py writes mono 16-bit PCM with a standard 44-byte WAV header.
// Keep the original rate so long recordings don't expand to 48 kHz in memory.
async function samplesFor(base,key,s){
  if(s.samples[key]===0 || !(key in s.samples))return null;
  const bytes=await (await fetchOK(base+key+'.wav')).arrayBuffer();
  const header=new DataView(bytes);
  if(bytes.byteLength!==44+2*s.samples[key] || header.getUint32(24,true)!==s.rate)
    throw Error('Incomplete audio for '+key);
  return new Int16Array(bytes,44);
}
function combine(caller,agent,rate,delay){
  const count=Math.max(agent?.length||0,caller?caller.length+delay:0);
  if(!count)return null;
  const buffer=ac.createBuffer(1,count,rate), values=buffer.getChannelData(0);
  if(agent)for(let i=0;i<agent.length;i++)values[i]=agent[i]/32768;
  if(caller)for(let i=0;i<caller.length;i++)values[i+delay]+=caller[i]/32768;
  return buffer;
}
async function loadTracks(){
  enableSeeking(false);
  pauseAudio();
  const v=++version, role=$('track').value,s=summary;
  const base='/recordings/'+$('takes').value+'/';
  $('player').hidden=$('mix').hidden=true;
  $('status').textContent='Loading audio…';
  const data={};
  buffers={};
  try{
    await Promise.all(paths.map(async p=>{
      if(bypassed && p==='clean')return;
      const [caller,agent]=await Promise.all([
        role==='agent'?null:samplesFor(base,'caller-'+p,s),
        role==='caller'?null:samplesFor(base,'agent-'+p,s)
      ]);
      if(v!==version)return;
      const delay=role==='full'?Math.round((s.first_input_ms||0)*s.rate/1000):0;
      const buffer=combine(caller,agent,s.rate,delay);
      if(buffer)data[p]=buffer;
    }));
  }catch(e){
    if(v!==version)return;
    $('status').textContent='Audio unavailable';
    $('player').hidden=false;
    $('play').disabled=$('a').disabled=$('b').disabled=true;
    buffers={};length=offset=0;draw();throw e;
  }
  if(v!==version)return;
  $('status').textContent='Replay · '+$('takes').value.split('-')[2];
  // Apply the same headroom to both versions when voices overlap.
  let peak=1;
  for(const buffer of Object.values(data)){
    const x=buffer.getChannelData(0);
    for(let i=0;i<x.length;i++)peak=Math.max(peak,Math.abs(x[i]));
  }
  if(peak>1)for(const buffer of Object.values(data)){
    const x=buffer.getChannelData(0);
    for(let i=0;i<x.length;i++)x[i]/=peak;
  }
  buffers=data;length=Math.max(0,...Object.values(data).map(b=>b.duration));
  offset=0;
  $('seek').max=length;$('player').hidden=false;$('play').disabled=!length;
  $('a').disabled=!data.raw;$('b').disabled=!data.clean;
  $('mix').hidden=role!=='full' || !length;
  enableSeeking(length>0);
  choose(data[selected]?selected:data.raw?'raw':'clean');
  for(const p of paths){
    const samples=data[p]?.getChannelData(0), step=(data[p]?.sampleRate||0)*length/120;
    historyBars[p]=Array.from({length:120},(_,i)=>{
      let peak=0;
      for(let j=Math.floor(i*step);j<(i+1)*step && j<samples?.length;j++)peak=Math.max(peak,Math.abs(samples[j]));
      return peak;
    });
  }
  draw();
}
function choose(p){
  selected=p;
  for(const side of paths)$(side).classList.toggle('listening',p===side && !!buffers[p]);
  $('mix').textContent='Save full call WAV · '+(p==='raw'?'Krisp OFF':'Krisp ON');
  $('a').setAttribute('aria-pressed',p==='raw');$('b').setAttribute('aria-pressed',p==='clean');
  for(const n of nodes)n.gain.gain.setTargetAtTime(n.p===p?1:0,ac.currentTime,.004);
}
function pauseAudio(){
  if(nodes.length)offset=Math.max(0,Math.min(length,ac.currentTime-origin));
  for(const n of nodes)n.src.stop();
  nodes=[];cancelAnimationFrame(frame);$('play').textContent='Play';
}
function draw(){
  const pos=nodes.length?Math.max(0,ac.currentTime-origin):offset;
  $('seek').value=pos;$('time').textContent=fmt(Math.min(length,pos))+' / '+fmt(length);
  for(const p of paths)paint(p,historyBars[p],length?pos/length:0);
  if(nodes.length && pos>=length)pauseAudio();
  else if(nodes.length)frame=requestAnimationFrame(draw);
}
function playAudio(){
  ac.resume().catch(fail);
  if(offset>=length)offset=0;
  const start=ac.currentTime+.015;origin=start-offset;
  for(const [p,buffer] of Object.entries(buffers)){
    if(offset>=buffer.duration)continue;
    const src=ac.createBufferSource(),gain=ac.createGain();
    gain.gain.value=p===selected?1:0;src.buffer=buffer;src.connect(gain).connect(ac.destination);
    src.start(start,offset);nodes.push({p,src,gain});
  }
  $('play').textContent='Pause';draw();
}
$('play').onclick=()=>nodes.length?pauseAudio():playAudio();
function listen(path){
  choose(path);
  if(!nodes.length)playAudio();
}
$('a').onclick=()=>listen('raw');
$('b').onclick=()=>listen('clean');
function seekTo(seconds){
  if(!length || $('player').hidden || !Number.isFinite(seconds))return;
  const playing=nodes.length>0;
  pauseAudio();
  offset=Math.max(0,Math.min(length,seconds));
  if(playing && offset<length)playAudio();
  else draw();
}
$('seek').oninput=()=>seekTo(Number($('seek').value));
$('track').onchange=()=>loadTracks().catch(fail);
$('takes').onchange=()=>review().catch(fail);
function fullWav(buffer){
  const samples=buffer.getChannelData(0), rate=buffer.sampleRate;
  const file=new ArrayBuffer(44+2*samples.length), wav=new DataView(file);
  function tag(i,s){for(let j=0;j<s.length;j++)wav.setUint8(i+j,s.charCodeAt(j))}
  tag(0,'RIFF');wav.setUint32(4,file.byteLength-8,true);tag(8,'WAVEfmt ');
  wav.setUint32(16,16,true);wav.setUint16(20,1,true);wav.setUint16(22,1,true);
  wav.setUint32(24,rate,true);wav.setUint32(28,rate*2,true);
  wav.setUint16(32,2,true);wav.setUint16(34,16,true);tag(36,'data');
  wav.setUint32(40,samples.length*2,true);
  for(let i=0;i<samples.length;i++)wav.setInt16(44+i*2,Math.min(32767,Math.round(samples[i]*32768)),true);
  return file;
}
$('mix').onclick=()=>{
  const link=document.createElement('a');
  link.href=URL.createObjectURL(new Blob([fullWav(buffers[selected])],{type:'audio/wav'}));
  link.download=$('takes').value+'-full-'+selected+'.wav';
  link.click();setTimeout(()=>URL.revokeObjectURL(link.href),30000);
};
reset();watch();listTakes().catch(fail);
