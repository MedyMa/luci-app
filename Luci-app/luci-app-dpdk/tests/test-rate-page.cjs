// SPDX-License-Identifier: GPL-2.0-only
// node tests/test-rate-page.cjs /path/to/luci/feed [installed root]
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const read = p => fs.readFileSync(p, 'utf8');
const core = read(path.join(process.argv[2], 'modules/luci-base/htdocs/luci-static/resources/luci.js'));
const js = read(path.join(process.argv[3] ? process.argv[3]+'/www' : __dirname+'/../htdocs',
 'luci-static/resources/view/mtk/dpdk.js'));

async function run(browser,width) {
 const page=await browser.newPage({offline:true,viewport:{width,height:800}});
 const errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 await page.route('**/*',r=>r.abort());
 await page.setContent('<body><main></main></body>');
 await page.addScriptTag({content:core});
 await page.clock.install({time:new Date('2026-01-01T00:00:00Z')});
 await page.clock.pauseAt(new Date('2026-01-01T00:00:01Z'));
 await page.evaluate(src=>{
  window.L=Object.create(LuCI.prototype);
  L.hasViewPermission=()=>false;
  const E=L.dom.create.bind(L.dom);
  window.fn={};
  window.reply={};
  const rpc={declare:o=>()=> {
   const value=reply[o.method];
   if(value==='wait')return new Promise(resolve=>{window.release=resolve;});
   if(value==null)return Promise.reject(Error('unavailable'));
   return Promise.resolve(value);
  }};
  const poll={add:(cb,s)=>{fn[s]=cb;},active:()=>true};
  window.v=new Function('view','rpc','poll','E','L',src)({extend:x=>x},rpc,poll,E,L);
  window.port=(rx=1000,tx=1000)=>({name:'br-lan',up:true,index:8,mtu:1500,sample:true,rx,tx});
  window.statusData=(sampled,history)=>({ok:true,mode:'normal',saved_source:'lan',ports:{lan:port()},
   sampled,history:{lan:history},conflicts:[]});
  document.querySelector('main').append(v.render(statusData(20000,[[19000,1000,0]])));
 },js);
 assert.deepEqual(await page.locator("details").evaluateAll(rows=>rows.map(row=>row.open)),[false,false,false]);
 await page.locator("details").first().evaluate(row=>{row.open=true;});
 const values=()=>page.evaluate(()=>Array.from(document.querySelectorAll('.dp-stat strong,.dp-legend b'),e=>e.textContent));
 const missing=['—','—','—','—'];
 const initial=await values();
 assert.match(initial[0],/^0 kbps$/);
 assert.deepEqual(initial.slice(0,2),initial.slice(2));
 assert.notEqual(initial[1],'—');
 await page.evaluate(()=>{reply.status='wait';window.inflight=fn[5]();});
 await page.clock.runFor(1000);
 await page.evaluate(()=>fn[1]());
 await page.clock.runFor(13999);
 assert.deepEqual(await values(),initial);
 await page.clock.runFor(1);
 assert.deepEqual(await values(),missing,'expired rates with both RPC paths stalled');
 await page.evaluate(async()=>{release(statusData(21000,[[20000,1000,0]]));await inflight;});
 assert.deepEqual(await values(),missing,'late status must not revive rates');
 await page.evaluate(async()=>{reply.status=statusData(50000,[[1000,100,100],[2000,200,200]]);await fn[5]();});
 assert.deepEqual(await values(),missing,'history with a gap must not appear live');
 await page.evaluate(async()=>{reply.read={...port(2000,1000),sampled:51000};await fn[1]();});
 const recovered=await values();
 assert.equal(recovered[1],'0 kbps');
 assert.notEqual(recovered[0],'—');
 // A repeated status and a wall-clock jump must not renew the deadline.
 await page.clock.runFor(14000);
 await page.evaluate(async()=>{
  const now=Date.now;
  Date.now=()=>now()-3600000;
  try {
   reply.status={...statusData(51000),ports:{lan:port(2000,1000)}};
   await fn[5]();
  } finally { Date.now=now; }
 });
 await page.clock.runFor(999);
 assert.deepEqual(await values(),recovered);
 await page.clock.runFor(1);
 assert.deepEqual(await values(),missing,'duplicate tick cannot renew expiry');
 assert.match(await page.locator('.dp-time').textContent(),/上次采样/);
 await page.evaluate(async()=>{
  reply.status={...statusData(52000),mode:'monitor',monitor:{source:'lan',age_ms:7500,
   stats:{frames:0,bytes:0,duration_ms:1000,ipv4:0,ipv6:0,arp:0,tagged:0,npu_frames:0}}};
  await fn[5]();
 });
 const cells=()=>page.evaluate(()=>Array.from(document.querySelectorAll('.dp-sample-item'),e=>e.lastElementChild.textContent));
 assert.equal((await cells())[0],'0');
 await page.evaluate(async()=>{reply.status=null;await fn[5]();});
 assert.equal((await cells())[0],'0','a lost RPC must not blank a valid sample');
 await page.clock.runFor(500);
 assert.equal((await cells())[0],'—');
 await page.evaluate(async()=>{reply.status=statusData(53000);await fn[5]();});
 assert.ok(await page.evaluate(()=>document.querySelector('.dp-sample').hidden &&
  document.querySelector('.dp-current').textContent.includes('LAN')));
 // An overlapping full reply older than a live sample must not reset it.
 await page.evaluate(async()=>{
  reply.status='wait';window.lagging=fn[5]();
  reply.read={...port(2000,2000),sampled:54000};await fn[1]();
  release(statusData(53500));await lagging;
 });
 assert.deepEqual(await values(),['8 kbps','8 kbps','8 kbps','8 kbps']);
 // Same ifindex on a new boot: forget both counters until the second tick.
 await page.evaluate(async()=>{
  reply.status={...statusData(1000),ports:{lan:port(5,1)}};await fn[5]();
 });
 assert.deepEqual(await values(),missing);
 await page.evaluate(async()=>{
  reply.read={...port(1005,2001),sampled:2000};await fn[1]();
 });
 assert.deepEqual(await values(),['8 kbps','16 kbps','8 kbps','16 kbps']);
 // Hold the optional normal-mode usage RPC. Status still completes.
 await page.evaluate(()=>{
  reply.status=statusData(54000);reply.getNpuUsage='wait';window.usageDone=false;
  fn[5]().then(()=>{window.usageDone=true;});
 });
 await page.clock.runFor(3000);
 assert.ok(await page.evaluate(()=>usageDone));
 await page.evaluate(()=>{
  release({schema:1,available:true,unit:'mean_core_busy_percent',coverage:'complete',core_count:5,percent_milli:0});
 });
 assert.equal(await page.locator('.dp-detail b').last().textContent(),'—');
 // Advance the monotonic clock without running timers, as in a suspended tab.
 await page.evaluate(async()=>{
  reply.status={...statusData(55000),mode:'monitor',monitor:{source:'lan',age_ms:0,
   stats:{frames:0,bytes:0,duration_ms:1000,ipv4:0,ipv6:0,arp:0,tagged:0}}};
  await fn[5]();
  Object.defineProperty(document,'hidden',{configurable:true,value:true});
  document.dispatchEvent(new Event('visibilitychange'));
  const resumed=performance.now()+16000;
  Object.defineProperty(performance,'now',{configurable:true,value:()=>resumed});
  reply.status='wait';
  delete document.hidden;
  document.dispatchEvent(new Event('visibilitychange'));
 });
 assert.deepEqual(await values(),missing,'rates on foreground');
 assert.equal((await cells())[0],'—','sample on foreground before status resolves');
 assert.deepEqual(errors,[]);
 console.log('PASS',width,'measured zero, stalled reads, expired rates, delayed status, history gap, recovery, 8s sample expiry, normal mode saved LAN, duplicate tick, clock rollback, usage timeout, suspended timers');
 assert.equal(await page.locator("details").first().evaluate(row=>row.open),true);
 await page.close();
}
async function helpLayout(browser,width) {
 const touch = width < 600;
 const page=await browser.newPage({offline:true,viewport:{width,height:660},hasTouch:touch});
 const errors=[];
 page.on('pageerror',e=>errors.push(e.message));
 await page.setContent('<!doctype html><body><main></main></body>');
 if (process.env.ARGON_CSS) for (const file of ['base.css','admin.css'])
  await page.addStyleTag({path:path.join(process.env.ARGON_CSS,file)});
 await page.addStyleTag({content:read(path.join(process.argv[3] ? process.argv[3]+'/www' : __dirname+'/../htdocs',
  'luci-static/resources/view/mtk/dpdk.css'))});
 await page.addScriptTag({content:core});
 await page.evaluate(src=>{
  window.L=Object.create(LuCI.prototype);
  L.hasViewPermission=()=>true;
  const E=L.dom.create.bind(L.dom);
  window.state={ok:true,mode:'normal',npu:'available',ports:{lan:{name:'br-lan',index:5,up:false,mtu:1500}},conflicts:[]};
  const poll={add:(cb,n)=>{if(n===5)window.refreshPage=cb;},active:()=>true};
  const rpc={declare:o=>()=>Promise.resolve(o.method==='status'?state:{})};
  const v=new Function('view','rpc','poll','E','L',src)({extend:x=>x},rpc,poll,E,L);
  document.querySelector('main').append(v.render(state));
  document.querySelectorAll('details').forEach(d=>d.open=true);
 },js);
 const layout=()=>page.evaluate(()=>[
  document.documentElement.scrollWidth,document.documentElement.scrollHeight,
  ...Array.from(document.querySelectorAll('.dp-page,.dp-card'),n=>[n.offsetTop,n.offsetHeight])
 ]);
 for(const mode of ['dark','light']) {
  await page.evaluate(mode=>document.documentElement.dataset.argonMode=mode,mode);
  for(const name of ['硬件路径','统计范围','规则说明','模式说明','截断帧数']) {
   await page.evaluate(async monitoring=>{
    state.mode=monitoring?'monitor':'normal';
    state.monitor=monitoring?{source:'lan',age_ms:0,stats:{frames:0,bytes:0,duration_ms:1000,ipv4:0,ipv6:0,arp:0,tagged:0,npu_frames:0}}:null;
    await refreshPage();
   },name==='截断帧数');
   const btn=page.locator('button.dp-info[aria-label="'+name+'"]');
   const tip=page.locator('#'+await btn.getAttribute('aria-describedby'));
   await btn.evaluate(n=>n.scrollIntoView({block:'center'}));
   const start=await layout();
   if (touch) await btn.tap(); else await btn.hover();
   await tip.waitFor({state:'visible',timeout:2000});
   assert.deepEqual(await layout(),start,name);
   const geometry=()=>tip.evaluate(e=>{
    const r=e.getBoundingClientRect(),s=getComputedStyle(e);
    return [r.left>=0 && r.right<=innerWidth && r.top>=0 && r.bottom<=innerHeight,
     s.backgroundColor,s.position,e.clientHeight,e.scrollHeight];
   });
   const info=await geometry();
   assert.deepEqual(info.slice(0,3),[true,'rgba(0, 0, 0, 0)','fixed'],name);
   if (name==='硬件路径') {
    assert(info[3]<100 && info[4]<=info[3]+1,'short help must fit its text');
    await tip.evaluate(e=>e.textContent='PPE / TOPS\n'.repeat(48));
    await page.waitForTimeout(60);
    const long=await geometry();
    assert(long[0] && long[3]<long[4], 'long help scrolls inside the viewport');
    assert.deepEqual(await layout(),start);
   }
   if(touch) await btn.tap(); else await page.keyboard.press('Escape');
   await tip.waitFor({state:'hidden',timeout:1000});
   assert.equal(await btn.getAttribute('aria-expanded'),'false');
   await page.mouse.move(1,1);
  }
 }
 assert.deepEqual(errors,[]);
 await page.close();
 console.log('PASS',width,'five floating hints, both themes, short and scrolling content, stable page and card sizes');
}
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROMIUM||'/usr/bin/chromium',args:['--no-sandbox','--disable-background-networking']});
 try {
  for (const width of [390,1280]) await run(browser,width);
  for (const width of [320,390,1280]) await helpLayout(browser,width);
 } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
