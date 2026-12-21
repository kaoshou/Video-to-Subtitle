import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
const require = createRequire(new URL('../../website/package.json', import.meta.url));
const {JSDOM} = require('jsdom');
const script = readFileSync(new URL('../../assets/scorm12.js', import.meta.url), 'utf8');

function lesson(t, state={}, offline=false, threshold=80, duration=100) {
  const dom = new JSDOM('<main><header></header><video id="course-video"></video></main>',
    {runScripts:'outside-only', pretendToBeVisual:true});
  const w = dom.window, v = w.document.querySelector('video');
  t.after(() => w.close());
  let now=0, finishes=0, commits=0;
  w.performance.now = () => now;
  v.play = () => Promise.resolve();
  Object.defineProperty(v, 'duration', {value:duration});
  w.VTS_PLAYER_CONFIG = {packageId:'unit', scormThreshold:threshold};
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
    const a=lesson(t,{'cmi.core.lesson_mode':mode});
    a.play(90);
    assert.equal(a.commits(),0);
    assert.equal(a.state['cmi.core.lesson_status'],undefined);
    assert.match(a.w.document.body.textContent,/不記錄/);
    a.event('pagehide',a.w);
    assert.equal(a.finishes(),1);
  }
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
