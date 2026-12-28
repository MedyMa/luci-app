#!/usr/bin/env node
const fs=require('fs'),assert=require('assert');
const src=fs.readFileSync(__dirname+'/../htdocs/luci-static/resources/view/traffic/overview.js','utf8');
const build=fn=>new Function('view','rpc','dom','_','document',src.replace('return view.extend(', 'view.read = callHourly; return view.extend('))(
 {extend(x){return {page:x,read:this.read};}},{declare:s=>(...args)=>fn(s.method,...args)},{content(){}},s=>s,{hidden:false});
const reader=rpc=>build((_,...a)=>rpc(...a)).read;
(async()=>{
 const payload={hours:Array.from({length:168},(_,i)=>({hour:String(i),apps:[{name:'网站'.repeat(200),down:i,up:5}],clients:[{ip:'::1',bytes:i+5}]}))};
 const bytes=Buffer.from(JSON.stringify(payload));let calls=0;
 const read=reader(async(hours,cursor,offset)=>{
  assert.equal(hours,168);assert.equal(cursor,calls?'token':'');calls++;
  const end=Math.min(offset+32768,bytes.length);
  return {cursor:'token',offset,next:end,total:bytes.length,done:end===bytes.length,data:bytes.subarray(offset,end).toString('base64')};
 });
 assert.deepEqual(await read(168),payload);assert(calls>1);
 await assert.rejects(reader(async()=>({error:'expired'}))(168),/expired/);
 await assert.rejects(reader(async()=>({cursor:'t',offset:0,next:100,total:100,done:true,data:'e30='}))(168));
 let n=0;
 await assert.rejects(reader(async(h,c,o)=>{
  if(n++)throw Error('network stopped');
  return {cursor:'t',offset:0,next:32768,total:65536,done:false,data:Buffer.alloc(32768).toString('base64')};
 })(168),/network stopped/);
 const part=(h)=>{const b=Buffer.from(JSON.stringify({hours:[{hour:h,apps:[]}]}));
  return {cursor:'x',offset:0,total:b.length,next:b.length,done:true,data:b.toString('base64')};};
 await assert.rejects(reader(async()=>({...part('x'),data:Buffer.alloc(part('x').total,255).toString('base64')}))(24));
 // Same-range polls share the transfer. A change, even A -> B -> A, invalidates it.
 const ranges=['session','1','12','24','168'];
 for(const from of ranges) for(const to of ranges){
  const queue=[],rendered=[];
  const v=build((method,hours)=>{
   if(method==='getSummary')return Promise.resolve({collected_at:100,totals:{down:1,up:0}});
   assert.equal(method,'getHourlyChunk');
   return new Promise(resolve=>queue.push({hours,resolve}));
  }).page;
  Object.assign(v,{range:from,donutCardEl:{},listCardEl:{},totalEl:{},drawDiag(){},renderHourly:h=>rendered.push(h.hours[0].hour),
   renderLive:()=>rendered.push('session'),windowNote:{},drawStatus(){}});
  const a=v.refresh();
  if(from!==to){v.historyRequest=null;v.range=to;}
  const b=v.refresh();
  assert.equal(queue.length,Number(from!=='session')+Number(to!=='session'&&from!==to));
  if(to!=='session')queue.at(-1).resolve(part(to));
  await b;
  if(from!==to && from!=='session')queue[0].resolve(part('stale'));
  await a;
  assert.equal(rendered.at(-1),to);
  assert(!rendered.includes('stale'));
 }
 for(const staleFailure of [false,true]){
  const requests=[],drawn=[];
  const v=build((_,range)=>new Promise((resolve,reject)=>requests.push({range,resolve,reject}))).page;
  Object.assign(v,{seriesRange:'7d',chartNote:{},drawSeries(){drawn.push(this.series.range);}});
  const a=v.loadSeries();v.seriesRange='1h';const b=v.loadSeries();
  const good={range:'1h',interval:10,points:[[100,0,0]]};
  requests[1].resolve(good);await b;
  if(staleFailure)requests[0].reject(Error('old network error'));else requests[0].resolve({...good,range:'7d'});
  await a;assert.deepEqual(drawn,['1h']);assert(!v.seriesStale);
  const failed=v.loadSeries();requests[2].reject(Error('network error'));await failed;
  assert.equal(v.series,good);assert.match(v.chartNote.textContent,/Last sample/);assert(v.seriesStale);
  const recovered=v.loadSeries();requests[3].resolve({...good,points:[]});await recovered;
  assert.deepEqual(drawn,['1h','1h']);assert(!v.seriesStale);
 }
 console.log('PASS UTF-8, chunk continuity and failures, 25 range pairs, stale series, failure and recovery');
})().catch(e=>{console.error(e);process.exitCode=1;});
