// Offline Chromium regression. Arguments: LuCI feed, Argon CSS dir,
// optional unpacked package root. Requests are synthetic and never leave the page.
const fs = require('node:fs'), path = require('node:path');
const assert = require('node:assert/strict');
const {chromium} = require('playwright');
const [feed,cssDir,root] = process.argv.slice(2);
const read = p => fs.readFileSync(p,'utf8');
const core = read(path.join(feed,'modules/luci-base/htdocs/luci-static/resources/luci.js'));
const asset = (project,file) => read(path.join(root ? root+'/www' :
  path.resolve(__dirname,'../../luci-app-'+project+'/htdocs'),'luci-static/resources/view',file));
const traffic = asset('traffic','traffic/overview.js'), dpdk = asset('dpdk','mtk/dpdk.js');
const css = ['base.css','admin.css'].map(f=>read(path.join(cssDir,f))).join('\n');
async function test(browser,width) {
 const page = await browser.newPage({offline:true,viewport:{width,height:860},timezoneId:'Asia/Shanghai'});
 const errors = [];
 page.on('pageerror',e=>errors.push(e.message));
 await page.route('**/*',r=>r.abort());
 await page.setContent('<!doctype html><body><div id="maincontent"><main id="mount"></main></div></body>');
 await page.addStyleTag({content:css});
 await page.addScriptTag({content:core});
 await page.clock.install({time:new Date('2026-12-19T05:00:00Z')});
 await page.clock.pauseAt(new Date('2026-12-19T05:00:01Z'));
 await page.evaluate(async js=>{
  window.L = Object.create(LuCI.prototype);
  L.resource = f=>'/resources/'+f;
  L.hasViewPermission=()=>false;
  window.E = L.dom.create.bind(L.dom);
  window._=s=>s;
  window.fetch=async()=>new Response('');
  window.pollers=[];window.calls=[];window.blocked={};window.reply={};
  window.factory=source=>new Function('view','rpc','dom','poll','_','E','L',source)(
   {extend:x=>x},{declare:o=>(...args)=>{
    calls.push([o.method,!!o.reject,!!o.nobatch]);
    const data=reply[o.method];
    if(data==='wait')return new Promise(resolve=>(blocked[o.method]??=[]).push(resolve));
    if(data==='error')return Promise.reject(Error('unavailable'));
    return Promise.resolve(typeof data==='function'?data(...args):data);
   }},L.dom,{active:()=>true,add:(fn,sec)=>pollers.push({fn,sec})},_,E,L);
  window.tm=()=>Math.floor(Date.now()/1000);
  window.summary=(coverage='observed',bytes=0)=>({collected_at:tm(),interval:10,rounds:2,flows:0,
   client_coverage:coverage,acct:0,dnsmap_lines:0,iface:{down:512,up:0},totals:{down:20,up:1,client_bytes:bytes,client_count:bytes?1:0},
   apps:[{name:'HTTPS',down:20,up:1,clients:bytes?1:0,top:'LAN',top_bytes:bytes}],clients:bytes?[{ip:'LAN',bytes}]:[]});
  window.bucket=(value=2048)=>({hour:'h',iface:{down:value,up:0},apps:[{name:'test',up:0,down:30}],clients:[{ip:'192.0.2.1',bytes:44}]});
  window.part=hours=>{
   const data=btoa(JSON.stringify({hours})),len=atob(data).length;
   return {cursor:'c',total:len,offset:0,next:len,done:true,data};
  };
  window.good=()=>({
   getSummary:summary(),getHourlyChunk:part([bucket()]),
   getSeries:range=>({range,interval:60,points:[[tm()-60,0,0],[tm(),0,0]]}),
   getLive:{at:tm(),source:'iface',device:'wan',ready:1,dt:1,monotonic_ms:9000+Math.floor(performance.now()),age_ms:0,bps_down:0,bps_up:0,pps_down:0,pps_up:0},
   getNpuStatus:{schema:3,sampled_at:tm()-3600,age_ms:100,npu:{status_node_present:true,firmware_ready:true,mcu_alive:true,registered_tunnel_types:3,coverage:'complete'},
     tunnels:{coverage:'complete',capacity:32,count:0,entries:[]},accounting:{}},
   snapshot:{ok:true,monitoring:true,name:'br-lan',source:'lan',age_ms:0,
     stats:{duration_ms:2000,frames:0,bytes:0,ipv4:0,ipv6:0,arp:0,tagged:0,limited:false}}
  });
  window.trafficSource=js;window.v=factory(js);
  window.readings=()=>[v.totalEl.textContent,v.sumBits?.[1].v,v.sumBits?.[3].v,v.windowNote.textContent,v.rateDown.textContent];
  window.rerun=()=>Promise.all([v.refresh(),v.pollLive(),v.pollTops(),v.pollMirror(),v.loadSeries()]);
  window.cards=()=>[v.topsCardEl,v.mirrorCard];
  window.hardwareOpen=()=>[!!v.topsCardEl.querySelector('.tf-tops-metrics')?.getClientRects().length,v.mirrorCard.open];
  window.reply={...good(),getSummary:'wait'};
  await v.load();
  document.getElementById('mount').append(v.render());
  pollers.forEach(p=>p.fn());
 },traffic);
 const first=await page.evaluate(()=>({calls,readings:readings(),open:hardwareOpen(),ready:cards().map(c=>c.style.display!=='none'&&!!c.querySelector('.tf-tops-value'))}));
 assert.deepEqual(first.calls.map(c=>c[0]).sort(),['getHourlyChunk','getLive','getNpuStatus','getSeries','getSummary','snapshot']);
 assert(first.calls.every(c=>c[1]&&c[2]));
 assert.deepEqual(first.readings.slice(0,3),['2.00 KiB','44 B','1']);
 assert.equal(first.readings[4],'0.00 Mbps');
 assert.deepEqual(first.ready,[true,true]);
 assert.equal(await page.evaluate(()=>cards()[0].textContent.includes('Snapshot out of date')),false);
 const desktop=width>832;
 assert.deepEqual(first.open,[desktop,desktop]);
 const samples=await page.evaluate(async()=>{
  const now=Date.now, snapshot=reply.snapshot;
  const values=()=>[0,6,7].map(i=>v.mirrorFields.values[i].textContent);
  const readings=[values()];
  try {
   reply.snapshot='error';
   for(const jump of [-3600000,3600000]) {
    Date.now=()=>now()+jump;
    await v.pollMirror();readings.push(values());
   }
  } finally {Date.now=now;reply.snapshot=snapshot;}
  reply.snapshot.stats.npu_frames=0;
  await v.pollMirror();readings.push(values());
  return readings;
 });
 assert.deepEqual(samples,[...Array(3).fill(['0','—','—']),['0','0','0']]);
 const gap=await page.evaluate(async()=>{
  const snapshot=reply.snapshot;
  const values=()=>[v.mirrorFields.values[0].textContent,v.topsReturnsEl.textContent];
  snapshot.stats.tops_returns={frames:0,bytes:0};
  await v.pollMirror();
  const result=[values()];
  reply.snapshot={ok:true,monitoring:true};
  await v.pollMirror();result.push(values());
  reply.snapshot='error';
  await v.pollMirror();result.push(values());
  reply.snapshot=snapshot;
  await v.pollMirror();result.push(values());
  return result;
 });
 assert.deepEqual(gap,[['0','0 · 0 B'],['—','—'],['—','—'],['0','0 · 0 B']]);
 const tops=page.locator('section.tf-tops-card');
 const title=tops.locator('.tf-tops-title');
 const toggle=tops.locator('button.tf-tops-toggle');
 assert.equal(await toggle.isVisible(),!desktop);
 assert.equal(await title.evaluate(n=>getComputedStyle(n,'::before').content==='none'),desktop);
 assert.equal(await tops.locator('summary').count(),0);
 assert.equal(await tops.getByRole('button').count(),desktop?0:1);
 assert.equal(await tops.locator('.tf-tops-head').evaluate(h=>h.tabIndex),-1);
 if(desktop) assert.notEqual(await title.evaluate(n=>getComputedStyle(n).cursor),'pointer');
 await page.evaluate(()=>{v.topsCardEl.querySelector('.tf-tops-head').click();});
 assert.deepEqual(await page.evaluate(()=>hardwareOpen()),[desktop,desktop]);
 if(!desktop) await toggle.evaluate(b=>b.click());
 await page.evaluate(()=>v.mirrorCard.querySelector('summary').click());
 await page.clock.runFor(4600);
 assert.match(await page.evaluate(()=>v.windowNote.textContent),/Status unavailable/);
 await page.evaluate(async()=>{
  blocked.getSummary[0](summary());
  reply={...good(),getSummary:summary('unavailable',120)};
  await rerun();
 });
 assert.deepEqual(await page.evaluate(()=>readings().slice(0,3)),['2.00 KiB','44 B','1']);
 assert.equal(await page.evaluate(()=>v.chartEl.querySelectorAll('path').length),4);
 await page.evaluate(()=>{for(const k of Object.keys(reply))reply[k]='wait';window.finished=rerun();});
 await page.clock.runFor(1600);
 assert.match(await page.evaluate(()=>v.liveNote.textContent),/Last sample/);
 await page.clock.runFor(3001);
 const stale=await page.evaluate(async()=>{await finished;return {reading:readings(),notes:[v.windowNote,v.chartNote,v.topsHeader.badge,v.mirrorFields.caption].map(n=>n.textContent)};});
 assert.deepEqual(stale.reading.slice(0,3),['2.00 KiB','44 B','1']);
 assert(stale.notes.every(t=>/Last sample.*\d\d:\d\d/.test(t)),JSON.stringify(stale.notes));
 await page.clock.runFor(3500);
 assert.equal(await page.evaluate(()=>v.rateDown.textContent),'—');
 assert.equal(await page.evaluate(()=>v.mirrorFields.values[0].textContent),'—');
 await page.evaluate(async()=>{reply=good();await rerun();});
 assert.deepEqual(await page.evaluate(()=>hardwareOpen()),[true,!desktop]);
 await page.setViewportSize({width:desktop?390:1280,height:860});
 assert.equal(await toggle.isVisible(),desktop);
 assert.deepEqual(await page.evaluate(()=>hardwareOpen()),[!desktop,!desktop]);
 await page.setViewportSize({width,height:860});
 assert.deepEqual(await page.evaluate(()=>hardwareOpen()),[true,!desktop]);
 assert.deepEqual(await page.evaluate(()=>readings()),['2.00 KiB','44 B','1','','0.00 Mbps']);
 await page.evaluate(async()=>{
  reply.getHourlyChunk='error';v.setRange('12');await v.refresh();
 });
 const fallback=await page.evaluate(()=>readings());
 assert.equal(fallback[0],'512 B');assert.match(fallback[3],/History unavailable.*Since start/);
 const states=await page.evaluate(async()=>{
  const results=[];
  v.setRange('session');await v.refresh();
  for(const c of ['observed','limited','unavailable',null,'absent','observed']){
   reply.getSummary=summary(c);if(c===null)delete reply.getSummary.client_coverage;
   await v.refresh();results.push(readings());
  }
  for(const c of ['limited','unavailable','observed']){
   reply.getSummary=summary(c,125);await v.refresh();
   results.push([...readings(),v.grandRow.cells.clients.textContent,v.grandRow.cells.top.textContent]);
  }
  delete reply.getSummary.totals.client_bytes;delete reply.getSummary.totals.client_count;
  await v.refresh();results.push(readings());
  return results;
 });
 assert.deepEqual(states.map(x=>x[1]),['0 B','—','—','—','—','0 B','125 B','—','125 B','—']);
 assert.deepEqual(states.map(x=>x[2]),['0','—','—','—','—','0','1','—','1','—']);
 assert(states.every(s=>s[0]==='512 B'&&s[4]==='0.00 Mbps'));
 assert.match(states[1][3],/limited/);assert.match(states[2][3],/unavailable/);
 assert(!states[6][6].includes('%'));assert.deepEqual(states[7].slice(5),['—','—']);
 await page.evaluate(async()=>{
  reply=good();reply.getHourlyChunk='wait';v.setRange('24');v.setRange('1');v.setRange('24');
  const pending=blocked.getHourlyChunk;
  pending.at(-1)(part([bucket(4096)]));await v.historyRequest;
  pending.at(-3)(part([bucket(8192)]));pending.at(-2)(part([bucket(8192)]));
  reply.getSummary='error';reply.getHourlyChunk='error';await v.refresh();
 });
 assert.equal(await page.evaluate(()=>v.totalEl.textContent),'4.00 KiB');
 await page.evaluate(async()=>{
  reply=good();reply.getHourlyChunk=part([]);reply.getSeries={range:'24h',interval:60,points:[]};await rerun();
 });
 assert.match(await page.evaluate(()=>v.windowNote.textContent),/No samples yet.*Since start/);
 assert.equal(await page.evaluate(()=>v.chartEl.querySelectorAll('path').length),0);
 await page.evaluate(async()=>{
  reply={...good(),getSummary:{collected_at:0},getHourlyChunk:'error',getLive:{ready:0},getSeries:'error',snapshot:'error',getNpuStatus:'error'};
  pollers=[];v=factory(trafficSource);document.getElementById("mount").replaceChildren(v.render());
  await v.refresh();
 });
 assert.equal(await page.evaluate(()=>v.totalEl.textContent),'—');
 assert.equal(await tops.locator('.tf-tops-state').isVisible(),true);
 assert.match(await tops.locator('.tf-tops-state').textContent(),/Status unavailable/);
 assert.match(await page.evaluate(()=>v.windowNote.textContent),/unavailable/);
 await page.clock.runFor(5000);
 await page.evaluate(async()=>{
  reply=good();
  await Promise.all(pollers.map(x=>x.fn()));
  await Promise.all([v.summaryRequest,v.historyRequest]);
 });
 assert.deepEqual(await page.evaluate(()=>readings()),['2.00 KiB','44 B','1','','0.00 Mbps']);
 assert.deepEqual(await page.evaluate(()=>hardwareOpen()),[desktop,desktop]);
 await page.evaluate(async()=>{
  reply.getHourlyChunk=part([{...bucket(0),clients:[],apps:[]}]);await v.refresh();
 });
 assert.deepEqual(await page.evaluate(()=>readings().slice(0,3)),['0 B','—','—']);
 await page.evaluate(async()=>{
  reply.getHourlyChunk=part([{...bucket(),clients:[{ip:'192.0.2.1',bytes:0}]}]);await v.refresh();
 });
 assert.deepEqual(await page.evaluate(()=>readings().slice(0,3)),['2.00 KiB','0 B','1']);
 // Simulate suspended browser timers and a visible tab with a failed RPC.
 await page.evaluate(async()=>{
  const r=reply.getNpuStatus;
  r.sample_mono_ms=1000;r.age_ms=29500;
  r.npu.utilization={available:true,coverage:'complete',unit:'mean_core_busy_percent',core_count:5,percent_milli:0};
  await v.pollTops();
  reply.getNpuStatus='error';
  await v.pollTops();
  reply.snapshot.age_ms=7500;
  await v.pollMirror();
  reply.snapshot='wait';
  clearTimeout(v.mirrorExpiry);
  Object.defineProperty(document,'hidden',{value:true,configurable:true});
  document.dispatchEvent(new Event('visibilitychange'));
  clearTimeout(v.topsExpiry);
 });
 assert.match(await page.evaluate(()=>v.topsCardEl.textContent),/NPU utilization0%.*Unable to refresh/);
 await page.clock.runFor(500);
 assert.deepEqual(await page.evaluate(()=>{
  delete document.hidden;
  document.dispatchEvent(new Event('visibilitychange'));
  return [v.topsCardEl.querySelectorAll('.tf-tops-value')[1].textContent,v.mirrorFields.values[0].textContent];
 }),['—','—']);
 await page.evaluate(async()=>{
  reply=good();reply.getNpuStatus.sample_mono_ms=31000;await v.pollTops();
 });
 assert.equal(await page.evaluate(()=>v.topsHeader.badge.textContent),'Ready');
 await page.evaluate(async js=>{
  pollers=[];
  window.result=[];
  const state=eip=>({ok:true,mode:'normal',saved_source:'lan',ports:{lan:{name:'br-lan',up:false,index:10,mtu:1500}},eip,conflicts:[]});
  const initial={loaded:true,sa_valid:true,sa:0,stale:0,state:'ready',enc:92,dec:32};
  const mount=document.getElementById('mount');
  mount.replaceChildren(factory(js).render(state(initial)));
  const sa=()=>[...mount.querySelectorAll('.dp-eip .dp-flow-grid b')].slice(-2).map(n=>n.textContent);
  result.push(sa());
  for(const change of [{sa:2,stale:1,state:'off'},{sa_valid:false},{sa_valid:undefined},{stale:null},{sa:-1},{loaded:false},{sa:1,stale:5}]){
   reply.status=state({...initial,...change});
   await pollers.find(p=>p.sec===5).fn();result.push(sa());
  }
 },dpdk);
 assert.deepEqual(await page.evaluate(()=>result),[['0','0'],['2','1'],...Array(5).fill(['—','—']),['1','5']]);
 assert.deepEqual(errors,[]);
 console.log('PASS',width,'parallel first paint, deadlines, fresh zeros, range isolation, coverage, toggles, clock jumps, classifier zeros, NPU and DPDK visibility expiry, explicit sample gap, Inline SA');
 await page.close();
}
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM||'/usr/bin/chromium',args:['--no-sandbox','--disable-background-networking']});
 try{for(const width of [390,832,833,1280])await test(browser,width);}finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
