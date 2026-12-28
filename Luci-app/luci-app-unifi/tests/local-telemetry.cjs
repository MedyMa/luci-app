const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const src = fs.readFileSync(process.argv[2], 'utf8');
let log=[], rpcPending=[], rendered, pollStep, returned;
function node(tag, attrs, children) {
  return {tag, attrs, children, isConnected:true, textContent:'', firstElementChild:{replaceWith(){}}, lastElementChild:{}, contains(){return false}, append(){}, replaceChildren(){}, style:{setProperty(){}}};
}
function flatten(n) { if (Array.isArray(n)) return n.flatMap(flatten); if (!n || typeof n!=='object') return [String(n??'')]; return flatten(n.children??[]); }
const ctx=vm.createContext({DOMParser:class {parseFromString(){return {}}},console, Date, setTimeout, clearTimeout, _:s=>s, N_:(_,s)=>s,
  E:node, document:{createTextNode:v=>String(v),addEventListener(k,cb){if(k==='visibilitychange')ctx.visibility=cb;}}, L:{hasViewPermission:()=>true},
  poll:{add(fn){pollStep=fn}}, view:{extend(o){returned=o;return o}},
  rpc:{declare(){return (...args)=>new Promise(resolve=>rpcPending.push({resolve,args}));}}
});
const end=src.lastIndexOf('return view.extend(');
assert.ok(end>0);
vm.runInContext(src.slice(0,end)+`
loadStylesheet=()=>Promise.resolve();
summaryCard=(reload,open)=>{globalThis.reload=reload;globalThis.open=open;return {node:{},loading(){}, update(d,stale,sampledAt){log.push({kind:'summary',data:d,stale,sampledAt})}}};
globalThis.realTopology=topology;icon=()=>null;
topology=(d,stale)=>{log.push({kind:'topology',stale}); return {}};
distribution=()=>({});
detailPanel=show=>{globalThis.select=show;return {panel:{},update(d,tab,band,stale){log.push({kind:'detail',tab,stale,data:d})}}};
signalHistory=()=>rows=>rows;
keepReadingPosition=(_d,_v,draw)=>draw();
view.extend(`+src.slice(end+'return view.extend('.length),ctx);
ctx.log=log;
async function wait() { await new Promise(r=>setImmediate(r)); }
(async()=>{
  const settings={enabled:true,wired_host:false,auto_provision:false,inform_url:'',provision_network:'',
      management_network:'lan',wlan_id:'',firmware_version:'',sections:[]};
  const first={settings,networks:['lan'],running:true,paired:true,radio_error:true};
  let opened;
  ctx.showSettings=d=>{opened=d;};
  returned.render();
  rpcPending.shift().resolve(first);await wait();
  assert.equal(ctx.reload.canEdit(),false);
  assert.equal(ctx.reload.hasSettings(),true);
  ctx.open();assert.equal(opened,first);
  const captured=[], error={};let submitted=0;
  ctx.ui={hideModal(){},showModal(title,children){captured.push(children)}};
  const form = new EventTarget();
  ctx.showSaveDialog('settings',true,form,error,()=>{submitted++;},ctx.reload,{valid:ctx.reload.capture(true)});
  const apply=captured.pop()[1].children[2];
  // VLAN settings own their save action. Restore the shared button on return.
  for (const [detail, hidden] of [['vlan', true], ['basic', false]]) {
    form.dispatchEvent(Object.assign(new Event('uf-category'), {detail}));
    assert.equal(apply.hidden, hidden);
  }
  await apply.attrs.click();assert.equal(submitted,1);
  pollStep();rpcPending.shift().resolve({});await wait();rpcPending.shift().resolve({});await wait();
  assert.equal(ctx.reload.hasSettings(),false);
  const fresh={...first,settings:{...settings,management_network:'wan'}};
  pollStep();rpcPending.shift().resolve(fresh);await wait();
  ctx.open();assert.equal(opened,fresh);
  await apply.attrs.click();assert.equal(submitted,1);
  for(const age of [-1,null,undefined,NaN,Infinity,-Infinity,false,'0',121])
    assert.notEqual(ctx.connection({...first,inform_age:age})[1],'ok');
  for(const age of [0,119,120])assert.equal(ctx.connection({...first,inform_age:age})[1],'ok');
  ctx.performance={now:()=>10};
  const online={...first,inform_age:1,settings:{...settings,wired_host:true}};
  const graph=ctx.realTopology(online,false);
  assert.equal(ctx.connection(online)[0],'Connected');
  assert.ok(flatten(graph).includes('Connected'));
  assert.deepEqual(Array.from(graph.children,x=>x.tag),['div','div','div']);
  assert.ok(flatten(graph).includes('BPI-R4 wired client'));
  assert.equal(ctx.realTopology({...online,settings},false).children.length,2);
  assert.ok(!flatten(ctx.realTopology(online,true)).includes('Connected'));
  console.log('PASS first radio failure, current settings only, recovery invalidates stale editor, bounded receipt age');
  log=[];ctx.log=log;submitted=0;
  returned.render();
  let initial=rpcPending.shift(); assert.deepEqual(initial.args,[false,true]);
  initial.resolve({settings:{enabled:true},radios:[],clients:[{mac:'fake',raw_link:false}],total:1});
  await wait(); assert.equal(log.findLast(x=>x.kind==='summary').data.total,1);
  log=[];ctx.log=log;
  assert.equal(ctx.reload.canEdit(),true);
  vm.runInContext("String.prototype.format=function(){return String(this)}",ctx);
  ctx.confirmRecovery({...first,mac:"02:00:00:00:00:01"},ctx.reload);
  const recovery=captured.pop().at(-1).children.at(-1);
  ctx.ui={hideModal(){},showModal(title,children){captured.push(children)}};
  ctx.showSaveDialog('edit',false,new EventTarget(),error,()=>{submitted++;},ctx.reload);
  const save=captured[0][1].children[2];
  pollStep(); rpcPending.shift().resolve({settings:{enabled:true},radio_error:true,radios:[],clients:[]});await wait();
  let s=log.findLast(x=>x.kind==='summary');assert.equal(s.stale,true);assert.equal(s.data.total,1);assert.ok(s.sampledAt>0);
  assert.equal(ctx.reload.canEdit(),false);
  await save.attrs.click();assert.equal(submitted,0);assert.match(error.textContent,/refresh/);
  const stamp=s.sampledAt;
  pollStep();rpcPending.shift().resolve({});await wait();rpcPending.shift().resolve({});await wait();assert.equal(log.filter(x=>x.kind==='summary').length,1);
  pollStep();rpcPending.shift().resolve({settings:{enabled:true},radios:[],clients:[],total:0});await wait();
  s=log.findLast(x=>x.kind==='summary');assert.equal(s.stale,false);assert.equal(s.data.total,0);
  assert.equal(ctx.reload.canEdit(),true);
  assert.ok(s.sampledAt>=stamp);
  await save.attrs.click();assert.equal(submitted,0);
  const retry=recovery.attrs.click();assert.equal(rpcPending.length,0);await retry;
  ctx.showSaveDialog('edit',false,new EventTarget(),error,()=>{submitted++;},ctx.reload);
  await captured.at(-1)[1].children[2].attrs.click();assert.equal(submitted,1);
  console.log('PASS old client and recovery dialogs rejected after recovery, reopened dialog accepted');
  pollStep();rpcPending.shift().resolve({settings:{enabled:true}});await wait();
  s=log.findLast(x=>x.kind==='summary');assert.equal(s.stale,true);assert.equal(s.data.total,0);
  assert.equal(ctx.reload.canEdit(),false);
  console.log('PASS radio_error, existing edit dialog submission blocked, zero retained');
  console.log('PASS original render: initial, malformed response, last-good stale, repeated failure, recovered real zero');
  // Late failures, fast switch-back and suspended timers must not poison the current tab.
  const full={...online,radio_error:false,clients:[],radios:[],total:2,candidates:[]};
  pollStep();rpcPending.shift().resolve(full);await wait();
  log=[];ctx.log=log;
  pollStep();let oldRead=rpcPending.shift();ctx.select('device');
  oldRead.resolve({error:'unavailable'});await wait();
  assert.ok(!log.some(x=>x.stale));
  let device=rpcPending.shift();assert.deepEqual(device.args,[false,false]);
  ctx.select('radios');ctx.select('device');
  device.resolve({radio_error:true});await wait();
  assert.ok(!log.some(x=>x.stale));
  device=rpcPending.shift();assert.deepEqual(device.args,[false,false]);
  device.resolve(full);await wait();
  ctx.select('clients');let stalled=rpcPending.shift();
  ctx.document.hidden=true;ctx.visibility();await wait();
  pollStep();assert.equal(rpcPending.length,0);
  ctx.document.hidden=false;ctx.visibility();await wait();
  let visible=rpcPending.shift();assert.deepEqual(visible.args,[false,true]);
  visible.resolve(full);await wait();stalled.resolve({});await wait();
  assert.ok(!log.some(x=>x.stale));
  pollStep();rpcPending.shift().resolve({error:'busy'});await wait();
  rpcPending.shift().resolve(full);await wait();
  assert.ok(!log.some(x=>x.stale));
  pollStep();rpcPending.shift().resolve(online);await wait();
  assert.equal(log.findLast(x=>x.kind==='topology').stale,false);
  assert.equal(log.findLast(x=>x.kind==='detail').stale,true);
  assert.equal(ctx.reload.canEdit(),false);
  pollStep();rpcPending.shift().resolve({error:'unavailable'});await wait();
  rpcPending.shift().resolve({error:'unavailable'});await wait();
  assert.equal(log.findLast(x=>x.kind==='topology').stale,true);
  pollStep();rpcPending.shift().resolve(full);await wait();
  assert.equal(log.findLast(x=>x.kind==='detail').stale,false);
  assert.equal(ctx.connection({...full,running:false})[1],'warn');
  console.log('PASS discarded tab results, switch-back, hidden requests, foreground read, isolated radio errors, retry budget and genuine failures');
  // Load original functions again to exercise real clientsPanel via fake DOM.
  const ctx2=vm.createContext({DOMParser:class {parseFromString(){return {}}},console, Date, setTimeout,clearTimeout,_:s=>s,N_:(_,s)=>s,E:node,
    document:{createTextNode:v=>String(v)},L:{hasViewPermission:()=>true},view:{extend:o=>o},rpc:{declare:()=>()=>{}}});
  vm.runInContext(src.slice(0,end)+'; globalThis.makePanel=clientsPanel;',ctx2);
  const raw={raw_link:true,raw_verified:true,mac:'02:00:00:00:00:01',band:'na',ifname:'rai1',rx_rate:960000,tx_rate:0,rx_wifi:7,signal:-65,ip:'192.0.2.10',rx:1234};
  const data={radios:[{band:'na',clients:null,links:1}],clients:[raw],total:null};
  const strings=flatten(ctx2.makePanel(data,null,()=>{},false)).join(' ');
  assert.ok(strings.includes('960 Mbps')); assert.ok(strings.includes('Local radio observations only'));
  assert.ok(!strings.includes('192.0.2.10'));assert.ok(!strings.includes(raw.mac));assert.ok(!strings.includes('1234'));
  const old=flatten(ctx2.makePanel({...data,clients:[{...raw,raw_verified:false}]},null,()=>{},false)).join(' ');
  assert.ok(!old.includes('960 Mbps'));
  const stale=flatten(ctx2.makePanel(data,null,()=>{},true)).join(' ');
  assert.ok(!stale.includes('960 Mbps'));
  console.log('PASS original clientsPanel: verified raw PHY only, no owner/address/traffic, legacy raw withheld, stale raw withheld');
})().catch(e=>{console.error(e);process.exitCode=1});
