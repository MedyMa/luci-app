const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
class Elem {
  constructor(tag,a={},c){this.tag=tag;this.attrs=a;this.children=c;this.textContent=typeof c==='string'?c:'';this.className=a.class||'';this.isConnected=true;this.value='';this.style={};this.classList={add:k=>this.className+=' '+k,remove:k=>this.className=this.className.split(' ').filter(x=>x!==k).join(' '),contains:k=>this.className.split(' ').includes(k)}}
  append(...c){this.children=[...(Array.isArray(this.children)?this.children:[]),...c];this.firstChild=this.children[0]}
  replaceChildren(...c){this.children=c;this.firstChild=c[0];this.textContent=''}
  setAttribute(k,v){this.attrs[k]=v}
  addEventListener(){}
}
let modal;
let pending=[],callbacks={},returned; const E=(t,a,c)=>new Elem(t,a,c);
const ctx=vm.createContext({console,E,Date,performance:{now:()=>123},setTimeout:()=>0,clearTimeout:()=>{},
  sessionStorage:{getItem(){return null},setItem(){}},L:{resource:v=>v,hasViewPermission:()=>true},
  document:{hidden:false,createElementNS:(_,t)=>E(t),addEventListener(){},removeEventListener(){}},
  rpc:{declare(o){return (...args)=>new Promise((resolve,reject)=>pending.push({resolve,reject,o,args}))}},
  poll:{add(fn,ms){callbacks[ms]=fn},active:()=>true},view:{extend(o){returned=o}},
  ui:{showModal(title,body){modal=body},addNotification(){}}});
let source=fs.readFileSync(process.argv[2] || require('node:path').join(__dirname,'../htdocs/luci-static/resources/view/mtk/eip197.js'),'utf8').replace('return view.extend(', 'view.extend(');
vm.runInContext(source,ctx);
function flatten(n){if(!n)return [];if(Array.isArray(n))return n.flatMap(flatten);if(typeof n!=='object')return [];return [n,...flatten(n.children)]}
const field=(root,label)=>{const rows=flatten(root).filter(n=>Array.isArray(n.children)&&n.children[0]?.textContent===label);assert.equal(rows.length,1,label);return rows[0].children[1]};
(async()=>{
 const ipsec={tx:{sa:1,stale:1,packets:'9',bytes:'72'},rx:{sa:2,stale:0,packets:'3',bytes:'36893488147419103230'}};
 const p=returned.render();pending.shift().resolve({ok:true,loaded:true,state:'ready',mode:'auto',epoch:'a'.repeat(32),sampled:1,xray_mode:'off off',xray_saved:'off off',xray_stats:{vision:{direct_rx:'11',direct_tx:'22'}},mihomo_mode:'off off',mihomo_saved:'off off',mihomo_stats:{vision:{direct_rx:'0',direct_tx:'9007199254740993'}},vision_mode:'off',vision_saved:'off',vision_stats:{direct_rx:'9007199254740993',direct_tx:'0'},tx:'0',rx:'0',pending:'0',tls_rx_registered:'1',tls_rx_hw:'9',shared_rx_records:'5',shared_rx_bytes:'9007199254740993',tls_rx_bytes:'9007199254740993',tls_rx_cpu:'0',tls_rx_bad:'0',dma_timeouts:'1',quarantines:'0',rx_queue_full:'2',enc:'42',sa_valid:true,sa:3,stale:1,ipsec});
 const root=await p;
 const details=flatten(root).find(n=>n.className==='ei-card ei-details');
 const help=flatten(details.children[0]).find(n=>n.attrs?.id==='ei-diagnostic-info');
 const foot=flatten(details).find(n=>n.className==='ei-diagnostic-foot');
 assert.equal(help.attrs.role,'tooltip');
 assert.match(help.children[0],/增量取相邻两次采样之差/);
 assert.equal(help.children[1].hidden,false);
 assert.equal(foot.children[1].hidden,true);
 assert.equal(foot.children[1].textContent,'');
 const settings=flatten(root).find(n=>n.className==='ei-card ei-settings');
 assert.equal(flatten(settings).filter(n=>n.tag==='summary'||n.textContent.endsWith('统计')).length,0);
 assert.equal(flatten(root).some(n=>/应用计数|Vision 直通|Mihomo 直通|Xray 直通|接管失败次数/.test(n.textContent)),false);
 const xrBtn=flatten(root).find(n=>n.attrs?.['aria-label']==='应用 Xray 策略');
 const xrV=flatten(root).find(n=>n.attrs?.['aria-label']==='Xray · Vision');
 assert.equal(xrBtn.disabled,true);
 xrV.value='rx';xrV.onchange();assert.equal(xrBtn.disabled,false);
 const tabs=flatten(settings).filter(n=>n.tag==='button'&&['PassWall','OpenClash'].includes(n.textContent));
 const panels=flatten(settings).filter(n=>n.className==='ei-app-panel');
 assert.equal(tabs.length,2);
 tabs[1].onclick();assert.deepEqual(panels.map(n=>n.hidden),[true,false]);
 tabs[0].onclick();assert.deepEqual(panels.map(n=>n.hidden),[false,true]);
 assert.equal(xrV.value,'rx');assert.equal(xrBtn.disabled,false);
 const xrCheck=flatten(root).find(n=>n.attrs?.['aria-label']==='检查 Xray 核心');
 const checking=xrCheck.onclick(), req=pending.shift();
 assert.equal(req.o.method,'xray_core');
 req.resolve({ok:true,matched:1,total:1,source:'installed'});await checking;
 assert.equal(field(modal,'核心支持').textContent,'支持');
 for (const label of ['TCP 双向','Vision 双向','WS 接收','gRPC 接收']) assert.equal(field(modal,label).textContent,'支持');
 const inspect=flatten(root).find(n=>n.textContent==='检查核心');
 const reading=inspect.onclick(),scan=pending.shift();
 assert.equal(scan.o.method,'core');
 scan.resolve({ok:true,total:1,source:'running',mixed:true,hits:{tcp:1,tcp_duplex:0,ws:1,grpc:0},vision:1});
 await reading;
 assert.equal(field(modal,'TCP 双向').textContent,'仅发送');
 assert.equal(field(modal,'WS 接收').textContent,'支持');
 assert.equal(field(modal,'gRPC Lite 接收').textContent,'未检出');
 assert.ok(flatten(modal).some(n=>n.textContent.includes('运行与安装文件不同 · Vision 支持')));
 const miV=flatten(root).find(n=>n.attrs?.['aria-label']==='OpenClash · Vision');
 const miT=flatten(root).find(n=>n.attrs?.['aria-label']==='OpenClash · Trojan');
 const miBtn=flatten(root).find(n=>n.attrs?.['aria-label']==='应用 Mihomo 策略');
 assert.equal(miBtn.disabled,true);
 miV.value='rx';miV.onchange();assert.equal(miBtn.disabled,false);
 miT.value='both';miT.onchange();assert.equal(miBtn.disabled,true);
 const check=flatten(root).find(n=>n.attrs?.['aria-label']==='检查 Mihomo 核心');
 const checked=check.onclick();const job=pending.shift();assert.equal(job.o.method,'mihomo_core');
 job.resolve({ok:true,matched:1,total:2,source:'running'});await checked;
 assert.equal(field(modal,'核心支持').textContent,'部分支持 1/2');
 for (const label of ['TCP 双向','Vision 双向','WS 接收','gRPC 接收']) assert.equal(field(modal,label).textContent,'未独立核实');
 const select=flatten(root).find(n=>n.attrs?.['aria-label']==='PassWall · Vision 外层 TLS');
 const button=flatten(root).find(n=>n.attrs?.['aria-label']==='应用 sing-box 策略');
 assert.equal(select.value,'off');assert.equal(button.disabled,true);
 select.value='rx';select.onchange();assert.equal(button.disabled,false);
 select.value='both';select.onchange();assert.equal(button.disabled,true);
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
 assert.equal(flatten(root).filter(n=>n.tag==='path'&&n.attrs?.['vector-effect']==='non-scaling-stroke').length,2);
 const peak=flatten(root).find(n=>n.className==='ei-title ei-window').children[0];
 assert.match(peak.textContent,/^峰值 /);
 const missed=callbacks[1]();pending.shift().reject(Error('timeout'));await missed;
 assert.match(peak.textContent,/^峰值 /);
 const lost=callbacks[3]();pending.shift().reject(Error('offline'));await lost;
 assert.equal(total.textContent,'42');assert.equal(button.disabled,true);
 const recovered=callbacks[1](), retry=pending.shift();
 assert.equal(retry.o.method,'status');
 retry.resolve({ok:true,loaded:true,state:'ready',mode:'auto',epoch:'a'.repeat(32),sampled:1501,tx:'500',rx:'300',pending:'0',enc:'44'});
 await recovered;assert.equal(total.textContent,'44');
 const late=callbacks[1](), old=pending.shift();
 let p2=callbacks[3]();pending.shift().resolve({});await p2;
 old.resolve({epoch:'a'.repeat(32),mode:'auto',sampled:2001,tx:'800',rx:'400',pending:'0'});
 await late;
 assert.equal(foot.hidden,false);
 assert.match(foot.children[1].textContent,/诊断数据暂不可用/);
 assert.equal(help.children[1].hidden,true);
 assert.equal(xrBtn.disabled,true);
 assert.equal(miBtn.disabled,true);
 assert.equal(button.disabled,true);
 for(const n of [rx,dma,full,total,peak,submitted,delivered])assert.equal(n.textContent,'—');
 p2=callbacks[3]();pending.shift().resolve({ok:true,loaded:true,state:'ready',mode:'auto',epoch:'a'.repeat(32),sampled:4000,tx:'0',rx:'0',pending:'0',tls_rx_registered:'0',tls_rx_hw:'0',tls_rx_bytes:'0',dma_timeouts:'0',rx_queue_full:'0',enc:'0'});await p2;
 assert.equal(foot.hidden,true);
 assert.equal(sharedRow.hidden,true); assert.equal(shared.textContent,'—');
 for(const n of [rx,dma,full,total])assert.equal(n.textContent,'0');
 assert.equal(peak.textContent,'—');
 p2=callbacks[3]();
 pending.shift().resolve({ok:true,loaded:true,state:'unknown',sampled:5000,tx_sw:'7',rx_sw:'0'});
 await p2;
 for(const n of [rx,dma,full,total,peak,submitted,delivered])assert.equal(n.textContent,'—');
 assert.equal(field(root,'系统 kTLS 会话累计 · TX / RX').textContent,'7 / 0');
 ctx.performance.now=()=>10123;
 const expired=callbacks[3]();pending.shift().reject(Error('offline'));await expired;
 assert.equal(field(root,'系统 kTLS 会话累计 · TX / RX').textContent,'—');
 console.log('PASS dropped reply, full readback on retry and expiry');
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
