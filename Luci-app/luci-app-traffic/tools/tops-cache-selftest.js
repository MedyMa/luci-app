// Run the production view against independent browser, wall and RPC clocks.
const assert = require('node:assert/strict');
const source = require('fs').readFileSync(require('path').join(__dirname,
 '../htdocs/luci-static/resources/view/traffic/overview.js'),'utf8');
let ms=0, wall=1700000000000, answer, timer=0;
const tasks=new Map();
function after(fn,dt){tasks.set(++timer,{at:ms+dt,fn});return timer;}
function advance(dt){
 ms+=dt;
 for(const [id,t] of tasks) if(t.at<=ms){tasks.delete(id);t.fn();}
}
class Wall extends Date { static now(){return wall;} }
const doc={hidden:false};
const el=(tag,attrs={},children=[])=>({tag,attrs,children,style:{},setAttribute(k,v){this.attrs[k]=v;}});
const txt=n=>typeof n==='string'?n:(n?.children||[]).map(txt).join(' ');
const v=new Function('view','rpc','dom','poll','_','E','L','document','performance','Date','setTimeout','clearTimeout',source)(
 {extend:x=>x},{declare:()=>()=>answer?Promise.resolve(answer):Promise.reject(Error('offline'))},
 {content:(n,c)=>n.children=c},{},x=>x,el,{bind:(f,c)=>f.bind(c)},doc,{now:()=>ms},Wall,after,id=>tasks.delete(id));
v.topsCardEl=el('details');
v.topsReturnsEl=el('span');
const sample=(age_ms=0,percent_milli=0)=>({schema:3,age_ms,sample_mono_ms:100000+ms-age_ms,sampled_at:1700000000,
 npu:{status_node_present:true,coverage:'complete',firmware_ready:true,mcu_alive:true,registered_tunnel_types:3,
 utilization:{available:true,coverage:'complete',core_count:5,unit:'mean_core_busy_percent',percent_milli}},
 tunnels:{coverage:'complete',capacity:32,count:0,entries:[]},accounting:{}});
const poll=async data=>{answer=data;await v.pollTops();};
function expect(name,re){assert.match(txt(v.topsCardEl),re,name);console.log('PASS',name);}
(async()=>{
 await poll(); expect('cold failure',/Status unavailable/);
 await poll(sample()); expect('valid zero',/NPU utilization 0%/);
 const stamp=v.topsAt;
 advance(500);wall+=3600000;await poll();
 expect('500ms failure retains zero',/NPU utilization 0%/);
 expect('refresh warning',/Unable to refresh/);
 assert.equal(v.topsAt,stamp);
 wall-=7200000;advance(29499);await poll();
 expect('29999ms after rollback',/NPU utilization 0%/);
 advance(1);expect('30000ms timer without RPC',/NPU utilization —/);
 await poll(sample(12000,50000));expect('recovery with age',/NPU utilization 50.00%/);
 doc.hidden=true;ms+=18001;await poll();
 doc.hidden=false;answer=null;
 const pending=v.pollTops();
 expect('visible before RPC settles',/NPU utilization —/);
 await pending;
 await poll(sample(30000));expect('already expired',/Snapshot out of date/);
 await poll(sample(29999));expect('one millisecond left',/NPU utilization 0%/);
 advance(1);expect('remaining lifetime only',/NPU utilization —/);
 await poll(sample());await poll({available:false,coverage:'collector_invalid'});
 expect('explicit unavailable',/Status unavailable/);
 await poll();expect('no resurrected cache',/Status unavailable/);
 await poll(sample());await poll({available:false,coverage:'provider_missing'});
 assert.equal(v.topsCardEl.style.display,'none');console.log('PASS provider gone');
 await poll(sample());expect('provider recovery',/NPU utilization 0%/);
 let resolve;

 answer=new Promise(r=>resolve=r);const late=v.pollTops();
 await poll(sample(0,50000));resolve(sample());await late;
 expect('late response ignored',/NPU utilization 50.00%/);
 const repeated=sample(0,50000);
 advance(29000);await poll(repeated);
 advance(1000);expect('re-read cannot extend lifetime',/NPU utilization —/);
 const slow=sample(29500);
 answer=new Promise(r=>resolve=r);const pendingSlow=v.pollTops();
 advance(500);resolve(slow);await pendingSlow;
 expect('RPC time included',/NPU utilization —/);
 await poll(sample());
 answer=new Promise(()=>{});const timeout=v.pollTops();
 advance(4500);await timeout;
 expect('timeout before expiry',/NPU utilization 0%/);
 expect('timeout is labelled',/Unable to refresh/);
 const missing=sample();missing.npu.utilization.available=false;
 await poll(missing);expect('explicit missing utilization',/NPU utilization —/);
})().catch(e=>{console.error(e);process.exitCode=1;});
