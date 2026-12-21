const fs = require('fs'), vm = require('vm'), assert = require('assert/strict');
const src = fs.readFileSync(process.argv[2], 'utf8');
let log=[], rpcPending=[], rendered, pollStep, returned;
function node(tag, attrs, children) {
  return {tag, attrs, children, isConnected:true, textContent:'', firstElementChild:{replaceWith(){}}, lastElementChild:{}, contains(){return false}, append(){}, replaceChildren(){}, style:{setProperty(){}}};
}
function flatten(n) { if (Array.isArray(n)) return n.flatMap(flatten); if (!n || typeof n!=='object') return [String(n??'')]; return flatten(n.children??[]); }
const ctx=vm.createContext({DOMParser:class {parseFromString(){return {}}},console, Date, setTimeout, clearTimeout, _:s=>s, N_:(_,s)=>s,
  E:node, document:{createTextNode:v=>String(v)}, L:{hasViewPermission:()=>true},
  poll:{add(fn){pollStep=fn}}, view:{extend(o){returned=o;return o}},
  rpc:{declare(){return (...args)=>new Promise(resolve=>rpcPending.push({resolve,args}));}}
});
const end=src.lastIndexOf('return view.extend(');
assert.ok(end>0);
vm.runInContext(src.slice(0,end)+`
loadStylesheet=()=>Promise.resolve();
summaryCard=(reload)=>{globalThis.reload=reload;return {node:{},loading(){}, update(d,stale,sampledAt){log.push({kind:'summary',data:d,stale,sampledAt})}}};
topology=(d,stale)=>{log.push({kind:'topology',stale}); return {}};
distribution=()=>({});
detailPanel=()=>({panel:{},update(d,tab,band,stale){log.push({kind:'detail',stale,data:d})}});
signalHistory=()=>rows=>rows;
keepReadingPosition=(_d,_v,draw)=>draw();
view.extend(`+src.slice(end+'return view.extend('.length),ctx);
ctx.log=log;
async function wait() { await new Promise(r=>setImmediate(r)); }
(async()=>{
  returned.render();
  let initial=rpcPending.shift(); assert.deepEqual(initial.args,[false,true]);
  initial.resolve({settings:{enabled:true},radios:[],clients:[{mac:'fake',raw_link:false}],total:1});
  await wait(); assert.equal(log.findLast(x=>x.kind==='summary').data.total,1);
  log=[];ctx.log=log;
  assert.equal(ctx.reload.canEdit(),true);
  const captured=[], error={}; let submitted=0;
  ctx.ui={hideModal(){},showModal(title,children){captured.push(children)}};
  ctx.showSaveDialog('edit',false,{},error,()=>{submitted++;},ctx.reload);
  const save=captured[0][1].children[2];
  pollStep(); rpcPending.shift().resolve({settings:{enabled:true},radio_error:true,radios:[],clients:[]});await wait();
  let s=log.findLast(x=>x.kind==='summary');assert.equal(s.stale,true);assert.equal(s.data.total,1);assert.ok(s.sampledAt>0);
  assert.equal(ctx.reload.canEdit(),false);
  await save.attrs.click();assert.equal(submitted,0);assert.match(error.textContent,/refresh/);
  const stamp=s.sampledAt;
  pollStep();rpcPending.shift().resolve({});await wait();assert.equal(log.filter(x=>x.kind==='summary').length,1);
  pollStep();rpcPending.shift().resolve({settings:{enabled:true},radios:[],clients:[],total:0});await wait();
  s=log.findLast(x=>x.kind==='summary');assert.equal(s.stale,false);assert.equal(s.data.total,0);
  assert.equal(ctx.reload.canEdit(),true);
  assert.ok(s.sampledAt>=stamp);
  pollStep();rpcPending.shift().resolve({settings:{enabled:true}});await wait();
  s=log.findLast(x=>x.kind==='summary');assert.equal(s.stale,true);assert.equal(s.data.total,0);
  assert.equal(ctx.reload.canEdit(),false);
  console.log('PASS radio_error, existing edit dialog submission blocked, zero retained');
  console.log('PASS original render: initial, malformed response, last-good stale, repeated failure, recovered real zero');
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
