import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
const require = createRequire(new URL('../../website/package.json', import.meta.url));
const {JSDOM} = require('jsdom');
const script = readFileSync(new URL('../../assets/scorm12.js', import.meta.url), 'utf8');

function lesson(t, state={}, offline=false, threshold=80, duration=100, score=false) {
  const dom = new JSDOM('<main><header></header><video id="course-video"></video></main>',
    {runScripts:'outside-only', pretendToBeVisual:true});
  const w = dom.window, v = w.document.querySelector('video');
  t.after(() => w.close());
  let now=0, finishes=0, commits=0;
  w.performance.now = () => now;
  v.play = () => Promise.resolve();
  Object.defineProperty(v, 'duration', {value:duration});
  w.VTS_PLAYER_CONFIG = {packageId:'unit', scormThreshold:threshold, scormReportScore:score};
  if (!offline) w.API = {
    LMSInitialize:()=> 'true', LMSGetValue:k=> state[k] || '',
    LMSSetValue:(k,val)=> {state[k]=val; return 'true';},
    LMSCommit:()=> {commits++; return 'true';},
    LMSFinish:()=> {finishes++; return 'true';}
  };
  w.eval(script);
  const event = (name,el=v) => el.dispatchEvent(new w.Event(name));
  const play = n => {
    event('playing');
    for(let i=0;i<n;i++){ now+=1000; v.currentTime+=v.playbackRate; event('timeupdate'); }
    event('pause');
  };
  const seek = x => {v.currentTime=x; event('seeking'); event('seeked');};
  event('loadedmetadata');
  return {w,v,event,play,seek,state,advance:ms=>{now+=ms;},finishes:()=>finishes, commits:()=>commits};
}
test('browse and review do not write over student attempts', t=>{
  for (const mode of ['browse','review']) {
    const a=lesson(t,{'cmi.core.lesson_mode':mode},false,80,100,true);
    a.play(90);
    assert.equal(a.commits(),0);
    assert.equal(a.state['cmi.core.score.raw'],undefined);
    assert.equal(a.state['cmi.core.lesson_status'],undefined);
    assert.match(a.w.document.body.textContent,/不記錄/);
    a.event('pagehide',a.w);
    assert.equal(a.finishes(),1);
  }
});
test('enabled score tracks distinct coverage across replays, seeks, 2x and resume', t=>{
  const state={};
  const a=lesson(t,state,false,80,100,true);
  assert.equal(state['cmi.core.score.raw'],undefined);
  a.v.playbackRate=2;
  a.play(20); a.seek(0); a.play(20); a.seek(98); a.play(1);
  assert.equal(state['cmi.core.score.raw'],'42');
  assert.equal(state['cmi.core.score.min'],'0');
  assert.equal(state['cmi.core.score.max'],'100');
  assert.equal(state['cmi.core.lesson_status'],'incomplete');
  a.event('pagehide',a.w);
  const b=lesson(t,state,false,80,100,true);
  b.seek(40); b.play(38);
  assert.equal(state['cmi.core.score.raw'],'80');
  assert.equal(state['cmi.core.lesson_status'],'completed');
  b.play(20);
  assert.equal(state['cmi.core.score.raw'],'100');
});
test('score never rounds a partial viewing up to the completion threshold',t=>{
  const a=lesson(t,{},false,80,100,true);
  a.play(79); a.event('playing'); a.advance(990); a.v.currentTime=79.99; a.event('pause');
  assert.equal(a.state['cmi.core.score.raw'],'79');
  assert.equal(a.state['cmi.core.lesson_status'],'incomplete');
  Object.defineProperty(a.w.document,'hidden',{value:true});
  a.event('visibilitychange',a.w.document); a.play(5);
  assert.equal(a.state['cmi.core.score.raw'],'79');
});
test('a rejected grade still commits progress and can retry without additional playback',t=>{
  const a=lesson(t,{},false,80,100,true);
  const set=a.w.API.LMSSetValue;
  a.w.API.LMSSetValue=(k,v)=>k==='cmi.core.score.raw'?'false':set(k,v);
  const before=a.commits();
  a.play(80);
  assert.ok(a.commits()>before);
  assert.equal(a.state['cmi.core.lesson_status'],'completed');
  assert.match(a.w.document.body.textContent,/成績未同步/);
  a.w.API.LMSSetValue=set;
  a.event('pagehide',a.w);
  assert.equal(a.state['cmi.core.score.raw'],'80');
});
test('untargeted lessons display cumulative foreground time and grade without marking complete',t=>{
  const state={'cmi.core.total_time':'01:59:58.50','cmi.core.lesson_status':'not attempted'};
  const a=lesson(t,state,false,null,10,true);
  const bar=a.w.document.querySelector('header');
  assert.match(bar.textContent,/累積閱讀 01:59:58/);
  a.v.playbackRate=2;
  a.play(5);
  assert.match(bar.textContent,/已觀看 100%/);
  assert.match(bar.textContent,/累積閱讀 02:00:03/);
  assert.doesNotMatch(bar.textContent,/目標|已完成|未完成/);
  assert.equal(state['cmi.core.score.raw'],'100');
  assert.equal(state['cmi.core.lesson_status'],'incomplete');
  assert.equal(state['cmi.core.exit'],'suspend');
  a.seek(0); a.play(2);
  assert.match(bar.textContent,/累積閱讀 02:00:05/);
  assert.equal(state['cmi.core.session_time'],'0000:00:07.00');
  assert.equal(state['cmi.core.total_time'],'01:59:58.50');
});
test('a resumed lesson counts prior time once and reports just the current session', t=>{
  const a=lesson(t,{},false,null);
  a.play(12); a.event('pagehide',a.w);
  for(const prior of ['0000:00:12.00','', 'malformed']){
    const b=lesson(t,{...a.state,'cmi.core.total_time':prior},false,null);
    b.w.document.querySelector('button').click();
    b.play(5);
    assert.match(b.w.document.querySelector('header').textContent,/累積閱讀 00:00:17/);
    assert.equal(b.state['cmi.core.session_time'],'0000:00:05.00');
    assert.equal(b.state['cmi.core.score.raw'],undefined);
    assert.ok(b.state['cmi.suspend_data'].length<=4096);
  }
});
test('time display updates during playback even when rounded coverage stays unchanged',t=>{
  const a=lesson(t,{},false,null,7200);
  a.event('playing'); a.advance(2000); a.v.currentTime=2; a.event('timeupdate');
  assert.match(a.w.document.querySelector('header').textContent,/累積閱讀 00:00:02/);
  Object.defineProperty(a.w.document,'hidden',{value:true});
  a.event('visibilitychange',a.w.document); a.play(10);
  assert.match(a.w.document.querySelector('header').textContent,/累積閱讀 00:00:02/);
});
test('callback jitter must not progressively undercount foreground time',t=>{
  const a=lesson(t);
  a.event('playing');
  for(let i=0;i<20;i++){
    a.advance(i%2 ? 290:210);
    a.v.currentTime+=.25;
    a.event('timeupdate');
  }
  a.event('pause');
  assert.equal(a.state['cmi.core.session_time'],'0000:00:05.00');
});
test('resuming a short film does not introduce gaps through rounding',t=>{
  const a=lesson(t,{},false,100,10);
  a.event('playing'); a.advance(1006); a.v.currentTime=1.006;
  a.event('pause'); a.event('pagehide',a.w);
  const b=lesson(t,a.state,false,100,10);
  b.w.document.querySelector('button').click();
  assert.equal(b.v.currentTime,1.006);
  b.play(8); b.event('playing'); b.advance(994); b.v.currentTime=10; b.event('ended');
  assert.equal(b.state['cmi.core.lesson_status'],'completed');
});
test('resume seeks can advance before seeked without losing the final point',t=>{
  const a=lesson(t,{},false,100,10,true);
  a.play(2); a.event('pagehide',a.w);
  const b=lesson(t,a.state,false,100,10,true);
  b.w.document.querySelector('button').click();
  b.event('seeking'); b.event('waiting');
  b.v.currentTime=2.005; b.event('seeked'); b.event('playing');
  b.advance(995); b.v.currentTime=3; b.event('timeupdate');
  b.play(7);
  assert.equal(b.state['cmi.core.score.raw'],'100');
  assert.equal(b.state['cmi.core.lesson_status'],'completed');
});
test('manual seeks after resuming never receive credit for a short gap',t=>{
  const a=lesson(t,{},false,100,10,true);
  a.play(2); a.event('pagehide',a.w);
  const b=lesson(t,a.state,false,100,10,true);
  b.w.document.querySelector('button').click();
  b.seek(2); b.seek(2.05);
  b.event('playing'); b.advance(950); b.v.currentTime=3; b.event('timeupdate');
  b.play(7);
  assert.equal(b.state['cmi.core.score.raw'],'99');
  assert.equal(b.state['cmi.core.lesson_status'],'incomplete');
});
test('progress stays current between commits and exposes a labelled meter',t=>{
  const a=lesson(t);
  a.event('playing'); a.advance(3000); a.v.currentTime=3; a.event('timeupdate');
  const meter=a.w.document.querySelector('header progress[aria-label]');
  assert.ok(meter);
  assert.equal(meter.value,3);
  assert.equal(meter.max,100);
  assert.ok(a.commits()<=1);
});
test('returning from browser cache never silently continues a finished session',t=>{
  const a=lesson(t); a.play(3); a.event('pagehide',a.w);
  a.w.dispatchEvent(new a.w.PageTransitionEvent('pageshow',{persisted:true}));
  assert.match(a.w.document.body.textContent,/重新開啟/);
});
test('100% counts playback between play and playing but never counts a seek',t=>{
  const a=lesson(t,{},false,100);
  a.event('play'); a.advance(12); a.v.currentTime=.012;
  a.event('playing'); a.advance(988); a.v.currentTime=1; a.event('timeupdate');
  a.play(99);
  assert.equal(a.state['cmi.core.lesson_status'],'completed');
  const b=lesson(t,{},false,100);
  b.event('play'); b.seek(1); b.play(99);
  assert.equal(b.state['cmi.core.lesson_status'],'incomplete');
});

test('2x, replays and skips keep wall time and unique coverage separate', t => {
  const {w,v,play,event,seek,state,finishes}=lesson(t);
  v.playbackRate=2;
  play(20); seek(0); play(20); seek(98); play(1);
  assert.equal(state['cmi.core.session_time'],'0000:00:41.00');
  assert.equal(state['cmi.core.lesson_status'],'incomplete');
  seek(40); play(20);
  assert.equal(state['cmi.core.lesson_status'],'completed');
  assert.ok(state['cmi.suspend_data'].length<=4096);
  assert.equal(state['cmi.core.score.raw'],undefined);
  event('pagehide',w); event('unload',w);
  assert.equal(finishes(),1);
});
test('resume only on request, preserve position when reopening, new session resets time', t => {
  const a=lesson(t); a.play(45); a.event('pagehide',a.w);
  const b=lesson(t,a.state);
  assert.equal(b.v.currentTime,0);
  b.event('pagehide',b.w);
  const c=lesson(t,a.state);
  c.w.document.querySelector('button').click();
  assert.equal(c.v.currentTime,45);
  c.play(35);
  assert.equal(c.state['cmi.core.lesson_status'],'completed');
  assert.equal(c.state['cmi.core.session_time'],'0000:00:35.00');
});
test('five minutes then three: report each session once, retain combined coverage',t=>{
  const a=lesson(t,{},false,80,600);
  a.play(300);
  a.event('pagehide',a.w);
  assert.equal(a.state['cmi.core.session_time'],'0000:05:00.00');
  assert.equal(a.state['cmi.core.exit'],'suspend');
  assert.equal(a.state['cmi.core.lesson_status'],'incomplete');
  const b=lesson(t,a.state,false,80,600);
  b.w.document.querySelector('button').click();
  b.play(180);
  b.event('pagehide',b.w);
  assert.equal(b.state['cmi.core.session_time'],'0000:03:00.00');
  assert.equal(b.state['cmi.core.lesson_status'],'completed');
  assert.equal(b.state['cmi.core.total_time'],undefined);
  assert.equal(a.finishes()+b.finishes(),2);
});

test('waiting, paused, hidden and discontinuous playback get no credit', t => {
  const {w,v,event,play,state,advance}=lesson(t);
  play(1); advance(60000); event('playing'); event('waiting');
  advance(10000); event('timeupdate'); event('playing');
  v.currentTime=90; advance(500); event('timeupdate');
  Object.defineProperty(w.document,'hidden',{value:true}); event('visibilitychange',w.document);
  play(5); event('ended');
  assert.equal(state['cmi.core.session_time'],'0000:00:01.00');
  assert.equal(state['cmi.core.lesson_status'],'incomplete');
});
test('offline previews and commit failures are visible, passed stays passed',t=>{
  assert.match(lesson(t,{},true).w.document.body.textContent,/預覽/);
  const {w,play,state}=lesson(t,{'cmi.core.lesson_status':'passed'});
  w.API.LMSCommit=()=> 'false'; play(2);
  assert.match(w.document.body.textContent,/未同步/);
  assert.equal(state['cmi.core.lesson_status'],'passed');
  w.API.LMSCommit=()=> 'true'; play(1);
  assert.doesNotMatch(w.document.body.textContent,/未同步/);
});
