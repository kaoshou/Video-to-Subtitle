import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import {webcrypto} from 'node:crypto';

const require = createRequire(new URL('../../website/package.json', import.meta.url));
const {JSDOM} = require('jsdom');
const script = readFileSync(new URL('../../assets/scorm12.js', import.meta.url), 'utf8');

// Moodle updates its delta cache before it learns whether the network request succeeded.
// Repeating an identical LMSSetValue on retry therefore does not send it again.
async function open(t, {db={}, cache={}, student='learner-A', score=false, mode='normal',
                        id='unit', threshold=null, deny=false, refuseObjective=false, locks}={}) {
  const dom = new JSDOM('<main><header></header><video id="course-video"></video></main>',
    {url:'https://campus.example/', runScripts:'outside-only', pretendToBeVisual:true});
  const w=dom.window, v=w.document.querySelector('video');
  t.after(()=>w.close());
  Object.defineProperty(w,'crypto',{value:webcrypto});
  if(locks) Object.defineProperty(w.navigator,'locks',{value:locks});
  w.TextEncoder=TextEncoder;
  Object.defineProperty(w,'localStorage',{get(){
    if (deny) throw Error('storage blocked');
    return {getItem:k=>cache[k]??null, setItem:(k,s)=>cache[k]=s, removeItem:k=>delete cache[k],
      get length(){return Object.keys(cache).length}, key:i=>Object.keys(cache)[i]};
  }});
  let now=0, connected=true;
  const clocks=[], writes=[];
  w.performance.now=()=>now;
  w.setInterval=(f,ms)=>clocks.push({f,ms});
  v.play=()=>Promise.resolve();
  Object.defineProperty(v,'duration',{value:100});
  w.VTS_PLAYER_CONFIG={packageId:id,scormThreshold:threshold,scormReportScore:score,duration:100};
  const current={...db,'cmi.core.student_id':student,'cmi.core.lesson_mode':mode};
  let sent={...current};
  w.API={
    LMSInitialize:()=> 'true', LMSGetValue:k=>current[k]??'',
    LMSSetValue(k,value){
      if (refuseObjective && k.startsWith('cmi.objectives.')) return 'false';
      current[k]=value;return 'true';
    },
    LMSCommit(){
      const changes=Object.fromEntries(Object.entries(current).filter(([k,s])=>
        k!=='cmi.core.session_time' && sent[k]!==s));
      sent={...current};
      if (!connected) return 'false';
      Object.assign(db,changes);writes.push(changes);return 'true';
    },
    LMSFinish:()=> 'true'
  };
  await w.eval(script);
  const fire=(name,el=v)=>el.dispatchEvent(new w.Event(name));
  fire('loadedmetadata');
  function advance(n){
    for(let i=0;i<n;i++){
      now+=1000;
      if (v.playingTest) {v.currentTime++;fire('timeupdate')}
      for(const {f,ms} of clocks) if(now%ms===0) f();
    }
  }
  return {w,v,db,cache,writes,fire,advance,
    play(n,pause=true){
      v.playingTest=true;fire('playing');advance(n);
      if(pause){v.playingTest=false;fire('pause')}
    },
    net(on,notify=true){connected=on;if(notify)fire(on?'online':'offline',w)},
    text:()=>w.document.querySelector('header').textContent};
}

test('teacher can read the bookmark and report coverage without a grade',async t=>{
  const a=await open(t);a.play(15);a.v.currentTime=0;a.play(10);
  const loc=a.db['cmi.core.lesson_location'];
  assert.match(loc,/累積閱讀 00:00:25/);
  assert.match(loc,/已觀看 15%/);
  assert.match(loc,/續播 00:00:10/);
  assert.ok(loc.length<=255);
  assert.equal(a.db['cmi.objectives.0.id'],'ViewingPercent');
  assert.equal(a.db['cmi.objectives.0.score.raw'],'15');
  assert.equal(a.db['cmi.core.score.raw'],undefined);
  assert.equal(a.db['cmi.core.lesson_status'],'incomplete');
  assert.ok(a.db['cmi.suspend_data'].length<=4096);
});

test('legacy numeric location and a pre-existing objective survive migration',async t=>{
  const db={'cmi.suspend_data':'v2:unit:'+Buffer.alloc(2500).toString('base64')+'|0000:00:10.00',
    'cmi.core.lesson_location':'10.125','cmi.objectives._count':'1','cmi.objectives.0.id':'Quiz'};
  const a=await open(t,{db});a.w.document.querySelector('button').click();
  assert.equal(a.v.currentTime,10.125);a.play(5);
  assert.equal(db['cmi.objectives.0.id'],'Quiz');
  assert.equal(db['cmi.objectives.1.id'],'ViewingPercent');
  assert.equal(db['cmi.objectives.1.score.raw'],'5');
});

test('lost commit while paused resends the actual bookmark, not an empty acknowledgement',async t=>{
  const a=await open(t,{score:true});a.play(15);a.net(false,false);a.play(10);
  assert.match(a.text(),/未同步/);
  assert.equal(a.db['cmi.core.score.raw'],'15');
  a.net(true);
  assert.match(a.db['cmi.core.lesson_location'],/已觀看 25%/);
  assert.ok(a.writes.at(-1)['cmi.suspend_data']);
  assert.match(a.text(),/成績.*確認/);
  const b=await open(t,{db:a.db,score:true});
  assert.match(b.text(),/累積閱讀 00:00:25/);
  assert.equal(b.db['cmi.core.score.raw'],'25');
  assert.equal(b.db['cmi.objectives.0.score.raw'],'25');
});

test('a replacement package cannot overwrite a different course checkpoint or grade', async t=>{
  const a=await open(t,{score:true,threshold:80});
  a.play(82);
  const before={...a.db};
  const replacement=await open(t,{...a,id:'new',score:true});
  replacement.play(2);replacement.fire('pagehide',replacement.w);
  assert.match(replacement.text(),/教材.*預覽/);
  assert.equal(replacement.writes.length,0);
  assert.deepEqual(a.db,before);
  const fresh=await open(t,{db:{},id:'new',score:true});
  fresh.play(2);
  assert.equal(fresh.db['cmi.core.score.raw'],'2');
});

test('a lost completion transition remains unconfirmed even when the next score advances', async t=>{
  const a=await open(t,{score:true,threshold:80});
  a.play(79);a.net(false,false);a.play(1);a.net(true);a.play(2);
  assert.equal(a.db['cmi.core.score.raw'],'82');
  assert.equal(a.db['cmi.core.lesson_status'],'incomplete');
  assert.match(a.text(),/完成狀態.*待確認/);
  const b=await open(t,{...a,score:true,threshold:80});
  assert.equal(b.db['cmi.core.lesson_status'],'completed');
  assert.match(b.text(),/已完成/);
});

test('later offline progress survives a saved checkpoint whose response was lost', async t=>{
  const a=await open(t,{score:true});a.play(15);
  const submit=a.w.API.LMSCommit;
  a.w.API.LMSCommit=()=>{submit();return 'false'};
  a.play(5);a.net(false);a.play(10);
  assert.equal(a.db['cmi.core.score.raw'],'20');
  assert.match(a.text(),/已暫存/);
  const b=await open(t,{...a,score:true});
  assert.equal(b.db['cmi.core.score.raw'],'30');
  assert.match(b.text(),/累積閱讀 00:00:30/);
  assert.equal(Object.keys(a.cache).length,0);
});

test('a separate device checkpoint outranks unacknowledged uploads even when shorter',async t=>{
  const a=await open(t);a.play(15);
  const submit=a.w.API.LMSCommit;
  a.w.API.LMSCommit=()=>{submit();return 'false'};
  a.play(5);a.net(false);a.play(10);
  const other=await open(t,{db:a.db});other.play(2);
  const restored=await open(t,a);
  assert.match(restored.text(),/累積閱讀 00:00:22/);
  assert.equal(Object.keys(a.cache).length,0);
});

test('five-second local checkpoint survives a crash between LMS saves exactly once',async t=>{
  const a=await open(t);a.play(15);const count=a.writes.length;
  a.play(7,false);
  assert.equal(a.writes.length,count);
  assert.ok(Object.keys(a.cache).length);
  assert.doesNotMatch(JSON.stringify(a.cache),/learner-A/);
  const b=await open(t,a);
  assert.match(b.text(),/累積閱讀 00:00:20/);
  assert.equal(b.db['cmi.objectives.0.score.raw'],'20');
  assert.equal(Object.keys(b.cache).length,0);
  const c=await open(t,b);
  c.w.document.querySelector('button').click();assert.equal(c.v.currentTime,20);
  c.play(4);assert.match(c.text(),/累積閱讀 00:00:24/);
});

test('offline backup is private to the same learner, package and attempt',async t=>{
  const a=await open(t);a.play(15);a.net(false);a.play(9);
  assert.match(a.text(),/暫存/);
  for(const opts of [{student:'learner-B'},{db:{}},{id:'other'},{db:{'cmi.core.entry':'ab-initio'}}]){
    const b=await open(t,{db:{...a.db},cache:{...a.cache},...opts});
    assert.doesNotMatch(b.text(),/累積閱讀 00:00:24/);
  }
  const recovered=await open(t,a);
  assert.match(recovered.text(),/累積閱讀 00:00:24/);
  assert.match(recovered.text(),/已觀看 24%/);
});

test('a stale browser backup cannot replace newer LMS progress',async t=>{
  const a=await open(t);a.play(10);a.net(false);a.play(8);
  const newer=await open(t,{db:a.db});newer.play(30);
  const c=await open(t,a);
  assert.match(c.text(),/累積閱讀 00:00:40/);
  assert.match(c.text(),/已觀看 30%/);
});

test('blocked storage or objectives never block normal playback, grading or saving',async t=>{
  const a=await open(t,{deny:true,score:true,refuseObjective:true});a.play(22);
  assert.equal(a.db['cmi.core.score.raw'],'22');
  assert.match(a.db['cmi.core.lesson_location'],/22%/);
  a.net(false);a.play(2);assert.match(a.text(),/未同步/);
  assert.doesNotMatch(a.text(),/已暫存/);
});

test('known offline sessions keep unchanged scores out of the LMS delta cache until online',async t=>{
  const a=await open(t,{score:true});
  a.play(10);a.net(false);a.play(15);a.net(true);
  assert.equal(a.db['cmi.core.score.raw'],'25');
  assert.equal(a.db['cmi.objectives.0.score.raw'],'25');
  assert.doesNotMatch(a.text(),/未同步|待確認|離線/);
  a.net(false);a.net(true);assert.doesNotMatch(a.text(),/網路中斷/);
});

test('a read-only launch never consumes a pending backup',async t=>{
  const a=await open(t);a.play(12);a.net(false);a.play(7);
  const before={...a.cache};assert.ok(Object.keys(before).length);
  for (const mode of ['browse','review']) {
    const b=await open(t,{...a,mode});b.play(3);
    assert.equal(b.writes.length,0);assert.deepEqual(a.cache,before);
  }
});

test('recovery ignores expired or damaged data without losing the LMS copy',async t=>{
  const a=await open(t);a.play(15);a.net(false);a.play(9);
  const [key]=Object.keys(a.cache);
  assert.ok(key);
  for (const damaged of ['{',JSON.stringify({...JSON.parse(a.cache[key]),expires:1}),
    JSON.stringify({...JSON.parse(a.cache[key]),bits:Buffer.alloc(2500).toString('base64')}),
    JSON.stringify({...JSON.parse(a.cache[key]),bits:'x'.repeat(3336)})]) {
    const b=await open(t,{db:{...a.db},cache:{[key]:damaged}});
    assert.match(b.text(),/累積閱讀 00:00:15/);
    assert.deepEqual(b.cache,{});
  }
});

test('summary is a readable bookmark without losing fractional resume precision',async t=>{
  const a=await open(t);a.play(8);a.v.currentTime=8.125;
  a.play(1);
  const b=await open(t,a);
  b.w.document.querySelector('button').click();
  assert.equal(b.v.currentTime,9.125);
});

test('a lost first progress update does not leave the objective score nameless',async t=>{
  const a=await open(t);
  a.net(false,false);a.play(7);a.net(true);a.play(2);
  assert.equal(a.db['cmi.objectives.0.id'],'ViewingPercent');
  assert.equal(a.db['cmi.objectives.0.score.raw'],'9');
  assert.ok(!('cmi.core.score.raw' in a.db));
});

test('a host accepting only numeric bookmarks still receives the checkpoint',async t=>{
  const a=await open(t);
  const set=a.w.API.LMSSetValue;
  a.w.API.LMSSetValue=(k,v)=>k==='cmi.core.lesson_location' && !Number.isFinite(Number(v)) ? 'false' : set(k,v);
  a.play(7);
  assert.equal(a.db['cmi.core.lesson_location'],'7');
  const b=await open(t,a);
  assert.match(b.text(),/已觀看 7%/);
});

test('first launch without an LMS checkpoint does not promise recoverable storage',async t=>{
  const a=await open(t,{student:''});
  a.net(false);a.play(9);
  assert.match(a.text(),/請勿關閉/);
  assert.equal(Object.keys(a.cache).length,0);
});

test('a delayed shutdown does not replace another tab’s newer local backup',async t=>{
  const a=await open(t);a.play(8);
  const b=await open(t,a);
  b.net(false);b.play(20);
  a.net(false);a.play(5);
  const c=await open(t,a);
  assert.match(c.text(),/累積閱讀 00:00:28/);
});

function jump(a,n){
  a.fire('seeking');a.v.currentTime=n;a.fire('seeked');
}
function lessonControl(a,name){
  const el=a.w.document.querySelector(name);
  assert.ok(el,'Expected '+name);return el;
}
test('track preview and keyboard seek use the same fractional position as the video', async t=>{
  const a=await open(t);
  const track=lessonControl(a,'.lesson-track input');
  jump(a,12.75);
  assert.equal(track.step,'any');
  assert.equal(track.valueAsNumber,12.75);
  const key=key=>track.dispatchEvent(new a.w.KeyboardEvent('keydown',{key,cancelable:true,bubbles:true}));
  assert.equal(key('ArrowLeft'),false);
  assert.equal(a.v.currentTime,11.75);
  key('ArrowRight');
  assert.equal(a.v.currentTime,12.75);
  jump(a,0.15);
  key('ArrowLeft');
  assert.equal(a.v.currentTime,0);
});

test('trajectory identifies a gap and fills only the part actually replayed',async t=>{
  const a=await open(t,{score:true});
  const gap=lessonControl(a,'.lesson-catchup');
  assert.ok(gap.hidden);
  a.play(10);assert.ok(gap.hidden);
  jump(a,30);a.play(20);
  assert.equal(gap.hidden,false);
  const track=lessonControl(a,'.lesson-track input[type=range]');
  assert.match(track.getAttribute('aria-valuetext'),/0:50/);
  track.value='15';a.fire('input',track);
  assert.equal(a.v.currentTime,15);
  assert.match(track.getAttribute('aria-valuetext'),/未觀看/);
  assert.equal(a.db['cmi.core.score.raw'],'30');
  gap.click();assert.equal(a.v.currentTime,10);
  a.fire('seeking');a.fire('seeked');a.play(5);
  assert.equal(a.db['cmi.core.score.raw'],'35');
  gap.click();assert.equal(a.v.currentTime,15);
  a.fire('seeking');a.fire('seeked');a.play(15);
  assert.ok(gap.hidden);
  assert.equal(a.db['cmi.core.score.raw'],'50');
});

test('a different browser resumes the last LMS checkpoint and can fill an opening gap',async t=>{
  const a=await open(t);jump(a,20);a.play(15);a.fire('pagehide',a.w);
  const b=await open(t,{db:{...a.db},cache:{}});
  lessonControl(b,'.lesson-resume').click();
  assert.equal(b.v.currentTime,35);
  lessonControl(b,'.lesson-catchup').click();
  assert.equal(b.v.currentTime,0);
  assert.match(b.text(),/已觀看 15%/);
});

test('reading details are opt-in and distinguish session, cumulative time and unsent data',async t=>{
  const a=await open(t);a.play(11);
  const b=await open(t,{db:a.db});
  const button=lessonControl(b,'.lesson-details-toggle');
  const panel=lessonControl(b,'#lesson-details');
  assert.equal(button.getAttribute('aria-expanded'),'false');assert.ok(panel.hidden);
  button.click();assert.equal(panel.hidden,false);
  b.play(4);
  assert.match(panel.textContent,/本次閱讀\s*00:00:04/);
  assert.match(panel.textContent,/累積閱讀\s*00:00:15/);
  assert.match(panel.textContent,/已觀看\s*11%/);
  b.net(false);assert.match(panel.textContent,/暫存|尚未同步/);
  button.dispatchEvent(new b.w.KeyboardEvent('keydown',{key:'Escape',bubbles:true}));
  assert.ok(panel.hidden);assert.equal(b.w.document.activeElement,button);
});

test('a second tab cannot commit, count time or replace an active lesson',async t=>{
  const held=new Set();
  const locks={async request(name,opts,use){
    if(held.has(name)) return use(null);
    held.add(name);try {await use({name});} finally {held.delete(name)}
  }};
  const a=await open(t,{locks});a.play(10);
  const b=await open(t,{locks,db:a.db});
  assert.match(b.text(),/分頁/);
  b.play(25);b.fire('pagehide',b.w);
  assert.equal(b.writes.length,0);assert.match(a.db['cmi.core.lesson_location'],/10%/);
  const other=await open(t,{locks,student:'learner-B'});other.play(3);
  assert.match(other.text(),/已觀看 3%/);
  a.fire('pagehide',a.w);
  const c=await open(t,{locks,db:a.db});c.play(4);
  assert.match(c.text(),/累積閱讀 00:00:14/);
});
test('opening an already synchronized attempt does not replace its revision',async t=>{
  const a=await open(t);a.play(12);a.fire('pagehide',a.w);
  const record=a.db['cmi.suspend_data'];
  const b=await open(t,{db:a.db});b.fire('pagehide',b.w);
  assert.equal(a.db['cmi.suspend_data'],record);
});
