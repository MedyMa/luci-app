const assert = require('node:assert/strict');
const fs = require('node:fs');
const code = fs.readFileSync(process.argv[2] || __dirname+'/../htdocs/luci-static/resources/view/mtk/dpdk.js', 'utf8');
let checks=0;
function check(ok,msg){assert.ok(ok,msg);checks++;}
class Node {
	constructor(tag,content) {
		this.tag=tag; this.data=content??null; this.children=[]; this.attributes={}; this.events={};
		this.dataset={}; this.style={}; this.isConnected=false; this.hidden=false; this.className='';
		this.classList={toggle:(cl,on)=>{const set=new Set(this.className.split(/\s+/)); on?set.add(cl):set.delete(cl); this.className=[...set].join(' ');}};
	}
	append(...kids){
		for(const k of kids.flat(Infinity)) if(k!=null){
			const el=k instanceof Node?k:new Node('#text',String(k));
			if(el.tag!=='#text')el.parentElement=this;
			this.children.push(el);
		}
	}
	appendChild(node){this.append(node); return node;}
	replaceChildren(...kids){this.children=[];this.append(...kids);}
	addEventListener(n,f){(this.events[n]??=[]).push(f);}
	dispatch(n,e={}){for(const f of this.events[n]??[])f(e);}
	setAttribute(k,v){this.attributes[k]=String(v); if(k==='class')this.className=String(v);}
	removeAttribute(k){delete this.attributes[k];}
	getAttribute(k){return this.attributes[k]??null;}
	get textContent(){return this.data??this.children.map(x=>x.textContent).join('');}
	set textContent(v){this.data=String(v);this.children=[];}
	get firstElementChild(){return this.children.find(x=>x.tag!=='#text');}
	get lastElementChild(){return this.children.filter(x=>x.tag!=='#text').at(-1);}
	get options(){return this.children.filter(x=>x.tag==='option');}
	set value(v){this.ref=String(v);}
	get value(){return this.ref??this.options[0]?.attributes.value??'';}
	focus(){}
	matches(){return false;}
}
function E(tag,attrs,kids){
	const el=new Node(tag);
	for(const [k,v] of Object.entries(attrs||{})){if(typeof v==='function')el.addEventListener(k,v);else if(v!=null)el.setAttribute(k,v);}
	el.append(kids);return el;
}
function find(node,fn){return fn(node)?node:node.children.map(c=>find(c,fn)).find(Boolean);}
const view={extend:x=>x};
const rpcCalls=[];
let reply, refresh;
const rpc={declare:d=>(...args)=>{
	rpcCalls.push([d.method,args]);
	if(d.method==='status')return Promise.resolve(reply);
	if(d.method==='getNpuUsage')return Promise.resolve({});
	return Promise.reject(Error('unexpected write RPC '+d.method));
}};
const poll={add:f=>{refresh=f;}};
const L={hasViewPermission:()=>true};
const document={createTextNode:t=>new Node('#text',t),createElementNS:(_,tag)=>new Node(tag),scrollingElement:{scrollTop:0}};
const window={addEventListener:()=>{}};
const sessionStorage={getItem:()=>null,removeItem:()=>{}};
globalThis.ResizeObserver=class {observe() {}};
const installed=(new Function('view','rpc','poll','L','E','document','window','sessionStorage',code))(view,rpc,poll,L,E,document,window,sessionStorage);
const s={
	ok:true,mode:'monitor',hnat:true,engine:true,conflicts:[],
	ports:{lan:{name:'br-lan',index:8,rx:42,tx:43,up:true,sample:true}},
	monitor:{age_ms:25,source:'lan',stats:{rx_observer:'sampled',frames:2,bytes:64,ipv4:1,ipv6:1,npu_frames:0,duration_ms:1000,
		ppe_copies:{observed:11,keepalive:10,sampled:1,qdma:5,wdma:4,both:2,ipv4:7,ipv6:4,unmatched:0},
		path_l2:{frames:12,qdma:1,wdma:11,ipv4:8,ipv6:4,tagged:0,wifi_ipv4:2,wifi_tagged:0,verified:12,wifi:4,wifi_sampled:1,wifi_verified:4,from_wdma:2,to_wdma:3,both:1},
		tdma_rx:{attempts:600,attempted_rings:4,valid_rings:4,ipv4:4,ipv6:3,arp:2,vlan:1,frames:10,bytes:1280,qdma:3,wdma:7,rejected:2,
			wifi_bytes:960,wifi_ipv4:2,wifi_ipv6:2,wifi_arp:2,wifi_vlan:1,from_wdma:4,to_wdma:4,both:1,
			peak_pending:40,partial:2,limit_rings:1}}}
};

(async()=>{
	reply=structuredClone(s);
	const page=installed.render(reply);
	page.isConnected=true;
	const button=find(page,n=>n.attributes['aria-label']==='硬件路径');
	const tip=find(page,n=>n.attributes.id===button.attributes['aria-describedby']);
	check(tip.hidden,'tooltip starts closed');
	button.dispatch('click');
	check(!tip.hidden,'click opens tooltip');
	for(const t of ['全机抽样','内核可见入口 12','PPE 已有副本 11','保活 10','采样 1','PPE 副本中的 Wi-Fi 样本 4','其中采样副本 1','TDMA 接收队列观察 10','TDMA 中的 Wi-Fi 路径 7','双端 WDMA 1','仅 CPU 0','未归属 0','本轮可能漏采','来源可能重叠，不计入接口流量'])
		check(tip.textContent.includes(t),'missing '+t+' in '+tip.textContent);
	const stats=find(page,n=>n.className==='dp-sample');
	check(stats.children.filter(n=>n.className==='dp-sample-item').length===8,'same count of basic sample cells');
	reply.monitor.stats.path_l2={frames:0,qdma:0,wdma:0,verified:0};
	delete reply.monitor.stats.ppe_copies;
	reply.monitor.stats.tdma_rx={attempts:0,frames:0,bytes:0};
	await refresh();
	check(!tip.hidden,'poll keeps tooltip open');
	const idle=tip.textContent;
	check(idle.includes('内核可见入口 0'),'real zero stays visible');
	check(idle.includes('本轮无观察机会'),'no attempts correctly represented');
	check(!idle.includes('Wi-Fi 样本 0')&&!idle.includes('Wi-Fi 路径 0')&&!idle.includes('PPE 已有副本 11'),'old schema and stale fields not displayed');
	reply.monitor.stats.path_l2={frames:1,wdma:1,qdma:0,verified:0,ipv4:1,ipv6:0,tagged:0,wifi:0,wifi_sampled:0,wifi_verified:0,from_wdma:0,to_wdma:0,both:0,wifi_ipv4:0,wifi_tagged:0};
	reply.monitor.stats.tdma_rx={attempts:7,frames:0,rejected:7,partial:7,wdma:0,wifi_bytes:0};
	await refresh();
	check(tip.textContent.includes('PPE 副本中的 Wi-Fi 样本 —'),'copy observer absent');
	check(tip.textContent.includes('无有效样本')&&!tip.textContent.includes('Wi-Fi 路径 0'),'all rejected');
	reply.monitor.stats.ppe_copies={observed:0,sampled:0,keepalive:0,wdma:0};
	reply.monitor.stats.tdma_rx={attempts:1,frames:0,rejected:0,partial:0,wdma:0,wifi_bytes:0,both:0,from_wdma:0,to_wdma:0};
	await refresh();
	check(tip.textContent.includes('其中采样副本 0'),'measured zero');
	check(tip.textContent.includes('TDMA 接收队列观察 0 帧'),'valid empty RX');
	reply.monitor.stats.path_l2={frames:1,wifi:3,wifi_verified:4};
	delete reply.monitor.stats.tdma_rx;
	reply.monitor.stats.rx_observer='throttled';
	await refresh();
	check(tip.textContent.includes('PPE 副本中的 Wi-Fi 样本 —'),'missing sample count is unavailable');
	check(tip.textContent.includes('仅 CPU —'),'impossible remainder is not displayed as number');
	check(tip.textContent.includes('达到 95%，暂停观察'),'throttled is not confused with no samples');
	button.dispatch('keydown',{key:'Escape'});
	check(tip.hidden,'Escape closes');
	check(button.getAttribute('aria-expanded')==='false','ARIA tracks close');
	reply.monitor.stats=structuredClone(s.monitor.stats);
	reply.monitor.stats.mirror_observation={ingress:'valid',ppe:'valid',wifi:'limited',tdma:'limited'};
	await refresh();
	check(tip.textContent.includes('有效 4/4'),'queue coverage');
	check(page.textContent.includes('硬件路径 · 采样受限'),'limited status');
	reply.monitor.age_ms=7990;
	await refresh();
	await new Promise(resolve=>setTimeout(resolve,25));
	check(!tip.textContent.includes('队列 · 已检查'),'expiry clears stale queue status without another RPC');
	reply.monitor.age_ms=8000;
	await refresh();
	check(!tip.textContent.includes('达到 95%'),'expired sample clears the old tooltip');
	check(stats.textContent.includes('等待采样'),'expired sample clears counts');
	reply.mode='normal';
	await refresh();
	check(!tip.textContent.includes('PPE 副本中的 Wi-Fi 样本 3'),'prior monitoring data not displayed in normal mode');
	check(rpcCalls.every(([method])=>method==='status'||method==='getNpuUsage'),'view uses no write RPC');
	console.log(checks+' DPDK render / mock-DOM checks passed');
})().catch(e=>{console.error(e);process.exitCode=1;});
