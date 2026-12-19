// SPDX-License-Identifier: GPL-2.0-only
// Requires Node, Playwright and Chromium. Optionally set CHROMIUM to the executable.
// Advance the router clock deterministically while exercising the actual LuCI views.
const assert=require('node:assert/strict'),fs=require('fs');
const {chromium}=require('playwright');
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM,args:['--disable-dev-shm-usage']});
 const path=require('node:path');
 try{
 for(const width of [390,1440]) for(const app of ['dpdk','eip197']){
 const page=await browser.newPage({viewport:{width,height:880}});
 const errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 const root=process.argv[2] || path.join(__dirname, '../../luci-app-'+app+'/htdocs/luci-static/resources/view/mtk/');
 const js=fs.readFileSync(root+app+'.js','utf8'),css=fs.readFileSync(root+app+'.css','utf8');
 await page.route('**/*',r=>r.fulfill(new URL(r.request().url()).pathname.endsWith('.css')?{body:css,contentType:'text/css'}:{body:'<!doctype html><meta charset=utf-8><body>',contentType:'text/html'}));
 await page.goto('http://localhost/'+app);
 const dp=app==='dpdk';
 const run=await page.evaluate(async ({js,dp})=>{
  const historyCalls=[];
  const now=dp?5000:3000;
  let t=360000;
  const port=(name,index,m)=>({up:true,name,index,mtu:1500,sample:true,rx:t*m*2,tx:t*m});
  const rows=m=>Array.from({length:dp?61:21},(_,i)=>t-now*((dp?61:21)-i)+100).map(time=>dp?[time,time*m*2,time*m]:[time,String(time*m),String(time*m*2)]);
  const reply=(want)=>{
    historyCalls.push(want);
    let s=dp?{ok:true,sampled:t,mode:'normal',saved_source:'lan',engine:true,conflicts:[],ports:{lan:port('br-lan',10,1000),wan:port('br-wan',12,3000)}}:
      {ok:true,loaded:true,state:'ready',sampled:t,mode:'auto',pending:'0',tx_mode:'eip',tls_registered:'1',epoch:'0'.repeat(32),tx:String(t*1000),rx:String(t*2000)};
    if(want)s.history=dp?{lan:rows(1000),wan:rows(3000)}:rows(1000);
    return s;
  };
  let hold, release, ticks=0, hidden=false;
  Object.defineProperty(document,'hidden',{get:()=>hidden});
  const poll={active:()=>true,add(f,n){ if(n===1){window.live=f; return;}window.tick=f; window.cadence=n;}},view={extend:v=>v},rpc={declare:spec=>async arg=>{
    if(spec.method==='read'){
      if(spec.object!==(dp?'luci.dpdk.rates':'luci.eip197.rates'))throw Error('method');
      ticks++;
      const z=dp?{...port(arg==='wan'?'br-wan':'br-lan',arg==='wan'?12:10,arg==='wan'?3000:1000),sampled:t}:
        {epoch:'0'.repeat(32),mode:'auto',tx:String(t*1000),rx:String(t*2000),sampled:t,pending:'0'};
      if(hold==='live') await new Promise(r=>{release=r});
      return z;
    }
    if(spec.method==='getNpuUsage')return {};
    if(spec.method!=='status')throw Error('unexpected call');
    const status=reply(arg);
    if(hold==='full')await new Promise(r=>{release=r});
    return status;
  }};
  const E=(name,attr,children)=>{
   const el=document.createElement(name);
   for(const [k,v] of Object.entries(attr||{})) if(typeof v==='function')el.addEventListener(k,v);else if(v!==false)el.setAttribute(k,String(v));
   if(children!=null)el.append(...(Array.isArray(children)?children:[children]));
   return el;
  };
  Object.defineProperty(window,'sessionStorage',{get(){throw Error('private');}});
  const V=new Function('view','rpc','poll','ui','L','E',js)(view,rpc,poll,{}, {resource:()=>'/app.css',hasViewPermission:()=>true},E);
  document.body.replaceChildren(await V.render(await V.load?.()));
  const sel=dp?'.dp-plot svg':'.ei-graph svg', rates=()=>[...document.querySelectorAll(dp?'.dp-legend b':'.ei-rates b')].map(n=>n.textContent);
  const count=()=>document.querySelector(sel+' path')?.getAttribute('d')?.match(/[LM]/g)?.length||0;
  const initial={calls:historyCalls.slice(),cadence:window.cadence,rates:rates(),count:count()};
  const graph=document.querySelector(sel);
  if(!graph)throw Error('no graph '+document.body.innerText.slice(0,180));
  if(dp) {
   const range=document.querySelector('select[aria-label="流量时间范围"]');range.value='300';range.dispatchEvent(new Event('change'));
  }
  const want=dp?['16 Mbps','8 Mbps']:['8.00 Mbps','16.00 Mbps'];
  for(let i=1;i<=370;i++){
    t+=1000;
    const pending=[window.live()];
    if(i%window.cadence===0)pending.push(window.tick());
    await Promise.all(pending);
    if(rates().join()!=want.join())throw Error('rate '+i+':'+rates());
  }
  const full=count();
  if(full<(dp?299:59))throw Error('lost history '+full);
  if(graph!==document.querySelector(sel))throw Error('new svg');
  const path=()=>document.querySelector(sel+' path').getAttribute('d');
  t+=1000; hold='full';const fullReq=window.tick();t+=1000;await window.live();
  const expected=path();hold=null;release();await fullReq;
  if(expected!==path())throw Error('stale status');
  t+=1000;hold='live';const req=window.live();hold=null;t+=1000;
  if(dp){
    const src=document.querySelector('select[aria-label="统计接口"]');src.value='wan';src.dispatchEvent(new Event('change'));
    await new Promise(r=>setTimeout(r,5));
  }else await window.tick();
  const before=path();release();await req;
  if(before!==path())throw Error('late live');
  if(dp && rates()[0]!=='48 Mbps')throw Error('WAN');
  hidden=true;const n=ticks; await window.live();if(n!==ticks)throw Error('hidden');
  hidden=false;document.dispatchEvent(new Event('visibilitychange'));await new Promise(r=>setTimeout(r,5));
  if(!document.querySelector(sel))throw Error('resume');
  return {initial,full,ticks,slowReply:true,switched:rates(),hidden:true};
 },{js,dp});
 console.log(width,app,JSON.stringify(run));
 assert.deepEqual(errors,[]);assert.equal(run.ticks,372);
 await page.close();
 }
 }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1});
