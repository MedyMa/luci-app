const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
class Elem {
  constructor(tag,a={},c){this.tag=tag;this.attrs=a;this.children=c;this.textContent=typeof c==='string'?c:'';this.className=a.class||'';this.isConnected=true;this.value='';this.style={};this.classList={add:k=>this.className+=' '+k,remove:k=>this.className=this.className.split(' ').filter(x=>x!==k).join(' '),contains:k=>this.className.split(' ').includes(k)}}
  append(...c){this.children=[...(Array.isArray(this.children)?this.children:[]),...c];this.firstChild=this.children[0]}
  replaceChildren(...c){this.children=c;this.firstChild=c[0];this.textContent=''}
  setAttribute(k,v){this.attrs[k]=v}
  addEventListener(){}
}
let pending=[],callbacks={},returned; const E=(t,a,c)=>new Elem(t,a,c);
const ctx=vm.createContext({console,E,Date,performance:{now:()=>123},setTimeout:()=>0,clearTimeout:()=>{},
  sessionStorage:{getItem(){return null},setItem(){}},L:{resource:v=>v,hasViewPermission:()=>true},
  document:{hidden:false,createElementNS:(_,t)=>E(t),addEventListener(){},removeEventListener(){}},
  rpc:{declare(o){return (...args)=>new Promise(resolve=>pending.push({resolve,o,args}))}},
  poll:{add(fn,ms){callbacks[ms]=fn},active:()=>true},view:{extend(o){returned=o}},
  ui:{addNotification(){}}});
let source=fs.readFileSync(process.argv[2] || require('node:path').join(__dirname,'../htdocs/luci-static/resources/view/mtk/eip197.js'),'utf8').replace('return view.extend(', 'view.extend(');
vm.runInContext(source,ctx);
function flatten(n){if(!n)return [];if(Array.isArray(n))return n.flatMap(flatten);if(typeof n!=='object')return [];return [n,...flatten(n.children)]}
const field=(root,label)=>{const rows=flatten(root).filter(n=>Array.isArray(n.children)&&n.children[0]?.textContent===label);assert.equal(rows.length,1,label);return rows[0].children[1]};
(async()=>{
 const ipsec={tx:{sa:1,stale:1,packets:'9',bytes:'72'},rx:{sa:2,stale:0,packets:'3',bytes:'36893488147419103230'}};
 const p=returned.render();pending.shift().resolve({ok:true,loaded:true,state:'ready',mode:'auto',epoch:'a'.repeat(32),sampled:1,tx:'0',rx:'0',pending:'0',tls_rx_registered:'1',tls_rx_hw:'9',shared_rx_records:'5',shared_rx_bytes:'9007199254740993',tls_rx_bytes:'9007199254740993',tls_rx_cpu:'0',tls_rx_bad:'0',dma_timeouts:'1',quarantines:'0',rx_queue_full:'2',enc:'42',sa_valid:true,sa:3,stale:1,ipsec});
 const root=await p;
 const submitted=field(root,'TX 提交 · 包 / 字节'),delivered=field(root,'RX 交付 · 包 / 字节');
 assert.equal(submitted.textContent,'9 / 72');
 assert.equal(delivered.textContent,'3 / '+BigInt(ipsec.rx.bytes).toLocaleString());
 assert.equal(field(root,'待更新 SA · TX / RX').textContent,'1 / 0');
 assert.equal(field(root,'已配置 SA · TX / RX').textContent,'1 / 2');
 const rx=field(root,'硬件解密字节');assert.equal(rx.textContent,BigInt('9007199254740993').toLocaleString());
 const shared=field(root,'其中共享 DMA · 记录 / 字节');
 const sharedRow=flatten(root).find(el=>el.children?.[1]===shared);
 assert.equal(sharedRow.hidden,false);
 assert.equal(shared.textContent,'5 / '+BigInt('9007199254740993').toLocaleString());
 const dma=field(root,'DMA 超时'), full=field(root,'RX 队列满'), total=field(root,'加密成功');
 assert.equal(dma.textContent,'1');assert.equal(full.textContent,'2');assert.equal(total.textContent,'42');
 const receive=callbacks[1]();
 pending.shift().resolve({epoch:'a'.repeat(32),mode:'auto',sampled:1001,tx:'400',rx:'200',pending:'0'});
 await receive;
 const peak=field(root,'60 秒前');
 assert.match(peak.textContent,/^峰值 /);
 const late=callbacks[1](), old=pending.shift();
 let p2=callbacks[3]();pending.shift().resolve({});await p2;
 old.resolve({epoch:'a'.repeat(32),mode:'auto',sampled:2001,tx:'800',rx:'400',pending:'0'});
 await late;
 for(const n of [rx,dma,full,total,peak,submitted,delivered])assert.equal(n.textContent,'—');
 p2=callbacks[3]();pending.shift().resolve({ok:true,loaded:true,state:'ready',mode:'auto',epoch:'a'.repeat(32),sampled:4000,tx:'0',rx:'0',pending:'0',tls_rx_registered:'0',tls_rx_hw:'0',tls_rx_bytes:'0',dma_timeouts:'0',rx_queue_full:'0',enc:'0'});await p2;
 assert.equal(sharedRow.hidden,true); assert.equal(shared.textContent,'—');
 for(const n of [rx,dma,full,total])assert.equal(n.textContent,'0');
 assert.equal(peak.textContent,'—');
 p2=callbacks[3]();
 pending.shift().resolve({ok:true,loaded:true,state:'unknown',sampled:5000,tx_sw:'7',rx_sw:'0'});
 await p2;
 for(const n of [rx,dma,full,total,peak,submitted,delivered])assert.equal(n.textContent,'—');
 assert.equal(field(root,'系统 kTLS 会话累计 · TX / RX').textContent,'7 / 0');
 let n=6000;
 for(const [patch,expected] of [[{},'9 / 72'],[{sa:2},'—'],[{ipsec:{...ipsec,rx:{...ipsec.rx,packets:'-1'}}},'—'],[{sa_valid:false},'—']]){
   p2=callbacks[3]();
   pending.shift().resolve({ok:true,loaded:true,epoch:'a'.repeat(32),state:'unknown',sampled:n++,sa_valid:true,sa:3,stale:1,ipsec,...patch});
   await p2;
   assert.equal(submitted.textContent,expected);
   assert.equal(rx.textContent,'—');
 }
 console.log('PASS separate XFRM accounting and invalidation without TLS counters');
 console.log('PASS late rate, peak, epoch loss and global counters');
 console.log('PASS complete render: separate RX/TX fields, full precision, failure clears stale diagnostics, real zero recovery');
})().catch(e=>{console.error(e);process.exitCode=1});
