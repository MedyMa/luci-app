'use strict';
'require view';
'require rpc';
'require poll';

const getUsage = rpc.declare({ object:'router.status', method:'getNpuUsage', reject:true, nobatch:true });
const getRate = rpc.declare({ object:'luci.dpdk.rates', method:'read', params:['source'], reject:true, nobatch:true });
const api = {};
function npuPercent(milli) {
	if (!Number.isInteger(milli) || milli < 0 || milli > 100000) return '—';
	if (milli === 0) return '0%';
	if (milli < 10) return '<0.01%';
	// Rounding must not imply that throttling or saturation was reached.
	var hundredths = Math.round(milli / 10);
	var below = (hundredths === 9500 || hundredths === 10000) && milli < hundredths * 10;
	return (below ? '<' : '') + (hundredths / 100).toFixed(2) + '%';
}

// Bound read-only polling. A late settlement cannot refresh the page.
// Never time out or replay a mode-changing request here.
const RATE_WINDOW=15000;
async function readWithin(request,ms) {
	let timer;
	try {
		return await Promise.race([request,new Promise(resolve=>{
			timer=setTimeout(()=>resolve(null),ms);
		})]);
	} catch (_) { return null; }
	finally { clearTimeout(timer); }
}

function npuUsage(u) {
	if (u?.schema!==1 || u.available!==true || u.unit!=='mean_core_busy_percent' ||
	    u.coverage!=='complete' || u.core_count!==5) return null;
	const valid=v=>Number.isInteger(v) && v>=0 && v<=100000;
	const mean=u.percent_milli;
	if (!valid(mean)) return null;
	// Match the monitor verifier. Older providers only report the mean.
	if (u.cores===undefined) return mean;
	const keys=['Core0','Core1','Core2','Core3','CoreM'];
	if (!u.cores || Object.keys(u.cores).length!==keys.length || !keys.every(k=>valid(u.cores[k])))
		return null;
	const sum=keys.reduce((n,k)=>n+u.cores[k],0);
	return mean===(sum?Math.max(1,Math.floor(sum/5)):0)?mean:null;
}

async function readStatus(withHistory=false) {
	const started=performance.now();
	let s;
	try { s=await readWithin(api.status(withHistory),RATE_WINDOW); }
	catch (_) { return null; }
	if (performance.now()-started>=RATE_WINDOW) return null;
	if (s?.ok) s.sampleStarted=started;
	if (s?.ok && s.mode==='normal') {
		s.npu_milli=null;
		const since=performance.now();
		let u;
		try { u=await readWithin(getUsage(),3000); } catch (_) { u=null; }
		if (performance.now()-since>=3000) u=null;
		s.npu_milli=npuUsage(u);
	}
	return s;
}
for (const method of ['status','monitor','start','stop','lookup','add','del'])
	api[method] = rpc.declare({
		object: 'luci.dpdk', method, reject: true, nobatch: true,
		params: method === 'status' ? ['history'] : method === 'monitor' ? ['source'] : method === 'lookup' ? ['mac'] : ['add','del'].includes(method) ? ['mac','port'] : []
	});

const modes = {
	normal: ['普通模式', '由系统处理网络流量，保留原有路由和硬件加速。'],
	monitor: ['旁路监测模式', 'LAN / WAN 首次有效采样后保存，保留配置升级或重启时自动恢复。恢复失败退回普通模式，选择普通模式可取消下次恢复。只采样所选接口可见的流量，每轮最多 2 秒或 65,536 帧。不保存报文，硬件卸载流量可能不可见。NPU 使用率为五核平均估计值，Core0 取原厂忙时和镜像分类占用的较高值。任一核达到 95% 时延长采样间隔。旁路通过 AF_PACKET 采样，无需 UIO。兼容固件开机准备 CX0 和 RX。采样时自动校验 CX0，失败时由 CPU 接替。分核负载有效且全部低于 95% 时开启 RX 观察。采样丢帧仅指采样套接字，不代表网络丢包。TOPS 回送单独统计。'],
	isolated: ['独立网口模式', '两个无 IP 的独立网口做二层转发，绕过路由和防火墙。掉链或心跳超时自动释放，恢复后需重新启动。'],
	full: ['完整接管模式', '自研 ePMD 直接使用双 SFP+ 的 DMA 队列。只能用独立 RAM 镜像从串口冷启动，普通固件无法在线切换。']
};
let helpId=0, closeActiveHelp;
function help(title, description) {
	const id='dp-tip-'+(++helpId);
	const tip=E('span',{id,class:'dp-tip',role:'tooltip',popover:'manual'},[text(description)]);
	const button=E('button',{type:'button',class:'dp-info','aria-label':title,'aria-describedby':id,'aria-expanded':'false'},[icon('info')]);
	const host=E('span',{class:'dp-help'},[button,tip]);
	let pinned=false, timer;
	tip.hidden=true;

	// Keep all hints out of the card layout, including during live updates.
	function place() {
		if (tip.hidden) return;
		const r=button.getBoundingClientRect(), edge=10, gap=6;
		const w=document.documentElement.clientWidth, h=window.innerHeight;
		if (!r.width || r.bottom<=0 || r.top>=h) return close();
		const above=r.top-gap-edge, below=h-r.bottom-gap-edge;
		tip.style.maxHeight=Math.max(0,above,below)+'px';
		const left=Math.min(w-edge-tip.offsetWidth,r.left+r.width/2-tip.offsetWidth/2);
		tip.style.left=Math.max(edge,left)+'px';
		tip.style.top=(tip.offsetHeight<=below || below>=above ?
			r.bottom+gap : r.top-gap-tip.offsetHeight)+'px';
	}
	const observer=new ResizeObserver(place);
	function dismiss(e) {
		if (e.key==='Escape' || (e.type==='pointerdown' && !host.contains(e.target))) close();
	}
	function listen(on) {
		const method=on?'addEventListener':'removeEventListener';
		window[method]('resize',place);
		window[method]('scroll',place,true);
		document[method]('keydown',dismiss);
		document[method]('pointerdown',dismiss,true);
	}
	function close() {
		clearTimeout(timer);
		pinned=false;
		if (tip.hidden) return;
		closeActiveHelp=null;
		observer.disconnect();
		listen(false);
		tip.hidePopover?.();
		tip.hidden=true;
		button.setAttribute('aria-expanded','false');
	}
	function show() {
		clearTimeout(timer);
		if (!tip.hidden || !host.isConnected) return;
		closeActiveHelp?.();
		closeActiveHelp=close;
		button.setAttribute('aria-expanded','true');
		tip.hidden=false;
		tip.showPopover?.();
		listen(true);
		observer.observe(tip);
		observer.observe(button);
		place();
	}
	host.addEventListener('pointerenter',e=>{if(e.pointerType==='mouse') show();});
	// Allow the pointer to cross the gap to scroll long hardware samples.
	host.addEventListener('pointerleave',()=>{if(!pinned) timer=setTimeout(close,150);});
	button.addEventListener('focus',()=>{if(button.matches(':focus-visible')) show();});
	button.addEventListener('click',()=>{
		button.focus({preventScroll:true});
		if (pinned) return close();
		pinned=true;
		show();
	});
	button.addEventListener('blur',close);
	return {host,close,set:msg=>{
		if (tip.textContent!==msg) tip.textContent=msg;
		if (!tip.hidden) place();
	}};
}
const names = ['dpdklab0', 'dpdklab1'];
const paths = {
	refresh: 'M20 11a8 8 0 1 0-2 6M20 4v7h-7',
	chip: 'M5 5h14v14H5z M9 9h6v6H9z M9 2v3m6-3v3M9 19v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3',
	port: 'M3 4h18v13h-4v3H7v-3H3z M7.5 8v3m3-3v3m3-3v3m3-3v3',
	in: 'M12 3v13m-5-5 5 5 5-5M4 16v4h16v-4',
	out: 'M12 16V3M7 8l5-5 5 5M4 16v4h16v-4',
	play: 'M6 4v16l13-8z', stop: 'M5 5h14v14H5z',
	shield: 'M12 2l8 3v6c0 5-3 8-8 11-5-3-8-6-8-11V5z M8 12l3 3 5-6',
	scope: 'M2 12h5l3-8 4 16 3-8h5',
	info: 'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 11v5m0-9v.3',
	filter: 'M2 4h20l-8 9v6l-4 2v-8z',
	find: 'M16 10a6 6 0 1 1-12 0 6 6 0 1 1 12 0m-2 4 6 6'
};
function svg(tag, attrs, parent) {
	const el = document.createElementNS('http://www.w3.org/2000/svg',tag);
	for (const key in attrs) el.setAttribute(key,attrs[key]);
	if (parent) parent.appendChild(el);
	return el;
}
function icon(name) {
	const el = svg('svg',{viewBox:'0 0 24 24',class:'dp-icon','aria-hidden':true});
	if (name === 'logo') {
		svg('path',{d:'M1 3h12l5 5-5 5H7l4-4H1z',fill:'#479aff',stroke:'none'},el);
		svg('path',{d:'M23 21H11l-5-5 5-5h6l-4 4h10z',fill:'#435bed',stroke:'none'},el);
	} else svg('path',{d:paths[name]},el);
	return el;
}
const div = (cls,children) => E('div',{class:cls},children);
const text = x => document.createTextNode(String(x));
const label = (str,cls='') => E('span',{class:cls},[text(str)]);
const num = n => n.toLocaleString('en-US',{maximumFractionDigits:1});
const valid = n => Number.isSafeInteger(n) && n >= 0;
function bytes(n) {
	if (!valid(n)) return '—';
	let unit = 0;
	while (n >= 1024 && unit < 5) { n /= 1024; unit++; }
	return num(n) + ' ' + ['B','KiB','MiB','GiB','TiB','PiB'][unit];
}
function hardwarePathLines(m) {
	const detail=[];
	if (!m) return detail;
	const count=n=>valid(n)?num(n):'—';
	const remaining=(n,v)=>valid(n)&&valid(v)&&v<=n?count(n-v):'—';
	const directions=r=>'来源 WDMA '+count(r.from_wdma)+' · 目的 WDMA '+count(r.to_wdma)+
		' · 双端 WDMA '+count(r.both);
	const q=m.mirror_observation;
	const usable=k=>!q || ['valid','limited'].includes(q[k]);
	const p=usable('ingress') && m.path_l2, c=usable('ppe') && m.ppe_copies, r=m.tdma_rx;
	const status={valid:'有效',limited:'受限',unavailable:'缺测',invalid:'无效',
		idle:'无观察机会',incomplete:'无有效样本',local:'未启用',throttled:'负载保护',load_unknown:'等待负载'};
	if (q) detail.push('入口 '+(status[q.ingress]||'—')+' · PPE '+(status[q.ppe]||'—')+
		' · 无线副本 '+(status[q.wifi]||'—')+' · TDMA '+(status[q.tdma]||'—'));
	if (valid(p?.frames)) {
		detail.push('内核可见入口 '+count(p.frames)+' 帧 · QDMA '+count(p.qdma)+
			' · WDMA '+count(p.wdma)+' · CX0 校验 '+count(p.verified)+
			' · 仅 CPU '+remaining(p.frames,p.verified));
	}
	if (usable('tdma') && valid(r?.stride) && r.stride>1 && valid(r.candidates))
		detail.push('TDMA 已核验候选 '+count(r.candidates)+' 帧 · 每队列抽样 1/'+r.stride);
	const d=m.ppe_delta;
	if (valid(d?.total) && valid(d.skipped) && valid(d.tcp) && valid(d.udp) &&
		d.tcp+d.udp+d.skipped===d.total && valid(d.npu) && valid(d.cpu) && d.npu+d.cpu===d.records) {
		detail.push('全机 PPE 增量 '+bytes(d.total)+' · TCP '+bytes(d.tcp)+' · UDP '+bytes(d.udp)+
			' · 未分类 '+bytes(d.skipped)+' · CX0 '+count(d.npu)+' 条 · CPU '+count(d.cpu)+' 条');
		if (valid(d.bridge_bytes) && d.bridge_bytes<=d.total-d.skipped)
			detail.push('其中桥接 '+bytes(d.bridge_bytes));
		if (d.rules_error) detail.push('PPE 规则读取失败或格式无效');
		if (d.cx0_disabled) detail.push('PPE 汇总校验失败，本次监测已停用 CX0 汇总');
		else if (d.errors) detail.push('PPE 批处理异常，已回退 CPU');
	}
	const observed=valid(c?.observed) && c.observed<=4096 && valid(c.sampled) && valid(c.keepalive) &&
		c.observed===c.keepalive+c.sampled && valid(c.wdma) && c.wdma<=c.observed;
	if (observed) {
		detail.push('PPE 已有副本 '+count(c.observed)+' 帧 · 保活 '+count(c.keepalive)+
			' · 采样 '+count(c.sampled)+' · QDMA 路径 '+count(c.qdma)+
			' · WDMA 路径 '+count(c.wdma)+' · 重叠 '+count(c.both)+' · 未归属 '+count(c.unmatched));
	}
	// A path window can be open without a PPE copy observer. Its zeroed
	// Wi-Fi counters in that case are not measurements.
	const wifi=usable('wifi') && observed && valid(p?.wifi) && p.wifi<=32 && p.wifi<=c.wdma &&
		valid(p.frames) && valid(p.wdma) && p.wdma<=p.frames && p.frames+p.wifi<=128 && valid(p.wifi_sampled) &&
		p.wifi_sampled<=Math.min(p.wifi,c.sampled) && p.wifi-p.wifi_sampled<=c.keepalive;
	if (wifi) {
		detail.push('PPE 副本中的 Wi-Fi 样本 '+count(p.wifi)+' 帧 · 其中采样副本 '+count(p.wifi_sampled)+
			' · CX0 校验 '+count(p.wifi_verified)+' · 仅 CPU '+remaining(p.wifi,p.wifi_verified),directions(p));
	} else if (p || c || q) {
		detail.push('PPE 副本中的 Wi-Fi 样本 —');
	}
	if (valid(r?.attempts) && (!m.rx_observer || ['sampled','idle','incomplete'].includes(m.rx_observer))) {
		if (valid(r.moved_rings) && r.moved_rings<=4)
			detail.push('TDMA 指针有变化的队列 '+count(r.moved_rings)+'/4');
		if (valid(r.attempted_rings) && r.attempted_rings<=4 && valid(r.valid_rings) && r.valid_rings<=r.attempted_rings)
			detail.push('TDMA 队列 · 已检查 '+r.attempted_rings+'/4 · 有效 '+r.valid_rings+'/4');
		const rings=r.valid_rings===undefined && r.attempted_rings===undefined ||
			valid(r.valid_rings) && r.valid_rings>0 && valid(r.attempted_rings) &&
			r.valid_rings<=r.attempted_rings && r.attempted_rings<=Math.min(4,r.attempts);
		const measured=usable('tdma') && rings && (!m.rx_observer || m.rx_observer==='sampled') &&
			r.attempts>0 && r.attempts<=2048 && valid(r.frames) &&
			valid(r.rejected) && r.frames+r.rejected<=r.attempts &&
			(r.frames>0 || !(r.rejected || r.partial));
		detail.push(measured ? 'TDMA 接收队列观察 '+count(r.frames)+' 帧 · '+bytes(r.bytes)+
			' · QDMA '+count(r.qdma)+' · WDMA '+count(r.wdma)+' · 跳过异常 '+count(r.rejected) :
			r.attempts ?
			'TDMA 接收队列观察 — · 无有效样本 · 跳过异常 '+count(r.rejected) :
			r.moved_rings ? 'TDMA 队列有活动，未取得有效样本' : 'TDMA 接收队列观察 · 本轮无观察机会');
		if (measured && valid(r.wifi_bytes) && valid(r.wdma) && r.wdma<=r.frames &&
		    [r.from_wdma,r.to_wdma,r.both].every(valid) && r.both<=Math.min(r.from_wdma,r.to_wdma) &&
		    r.from_wdma+r.to_wdma-r.both===r.wdma) {
			detail.push('TDMA 中的 Wi-Fi 路径 '+count(r.wdma)+' 帧 · '+bytes(r.wifi_bytes)+
				' · IPv4 '+count(r.wifi_ipv4)+' · IPv6 '+count(r.wifi_ipv6)+
				' · ARP '+count(r.wifi_arp)+' · VLAN '+count(r.wifi_vlan),directions(r));
		} else if (measured) {
			detail.push('TDMA 无线方向 —');
		}
		if (r.attempts && valid(r.peak_pending))
			detail.push('单环最大待收 '+count(r.peak_pending)+' / 51 · 提前结束 '+count(r.partial)+' 次');
		if (r.limit_rings || r.partial || r.rejected)
			detail.push((r.limit_rings ? count(r.limit_rings)+' 个队列达到采样上限 · ' : '')+
				'本轮可能漏采，主链路丢包需单独核对');
	} else if (m.rx_observer!=='local') {
		const reason={load_unknown:'等待有效负载',throttled:'负载达到 95%，暂停观察',
			unavailable:'观察器未就绪或忙',invalid:'本轮数据无效'};
		detail.push('TDMA 接收队列观察 · '+(reason[m.rx_observer]||'本轮无数据'));
	}
	return detail;
}

function rate(n) {
	return n == null ? '—' : n < 1 ? num(n * 1000) + ' kbps' :
		n >= 1000 ? (n / 1000).toFixed(2) + ' Gbps' : num(n) + ' Mbps';
}
function difference(a,b,dt,key) {
	if (!a || !b || !a.up || !b.up || a.name !== b.name || a.index !== b.index || !valid(a[key]) ||
	    !valid(b[key]) || b[key] < a[key] || !Number.isFinite(dt) || dt <= 0 || dt > RATE_WINDOW) return null;
	return (b[key]-a[key])*8/(dt*1000);
}

// History is validated against the live interface by the RPC. Never turn
// a reset, a missing direction or a long gap into negative/zero traffic.
function rateHistory(rows, port, now) {
	if (!port?.up || !valid(port.rx) || !valid(port.tx) || !valid(now) || !Array.isArray(rows) || rows.length>62) return [];
	const points=[];
	let prev;
	for (const row of rows) {
		if (!Array.isArray(row) || row.length!==3 || !row.every(valid)) return [];
		const [t,rx,tx]=row;
		if (t>now || now-t>305000 ||
		    prev && (t<=prev[0] || rx<prev[1] || tx<prev[2])) return [];
		// Prefer the live counter when both readings describe the same instant.
		if (now-t<500) continue;
		if (rx>port.rx || tx>port.tx) return [];
		if (prev && now-t<=300000) {
			const dt=t-prev[0];
			points.push({t,v:dt<=RATE_WINDOW ? [(rx-prev[1])*8/(dt*1000),(tx-prev[2])*8/(dt*1000)] : [null,null]});
		}
		prev=row;
	}
	if (prev && now-prev[0]<=RATE_WINDOW)
		points.push({t:now,v:[(port.rx-prev[1])*8/((now-prev[0])*1000),(port.tx-prev[2])*8/((now-prev[0])*1000)]});
	else if (points.length)
		points.push({t:now,v:[null,null]});
	return points;
}

// Argon scrolls the content pane. Other themes scroll the document.
function scrollContainer(page) {
	for (let p=page.parentElement; p && p!==document.body; p=p.parentElement)
		if (/^(auto|scroll)$/.test(getComputedStyle(p).overflowY) && p.scrollHeight>p.clientHeight)
			return p;
	return document.scrollingElement;
}

// LuCI attaches the view after its RPCs resolve, too late for native reload restoration.
function restoreOnReload(page) {
	const key='luci.dpdk.scrollTop';
	window.addEventListener('pagehide',()=>{
		if (!page.isConnected) return;
		try { sessionStorage.setItem(key,String(scrollContainer(page).scrollTop)); }
		catch (_) { /* Storage may be blocked. */ }
	});
	let top;
	try {
		top=Number(sessionStorage.getItem(key));
		sessionStorage.removeItem(key);
	} catch (_) { return; }
	if (!(top>0) || performance.getEntriesByType?.('navigation')[0]?.type!=='reload') return;
	requestAnimationFrame(()=>{
		if (!page.isConnected) return;
		const pane=scrollContainer(page);
		if (!pane.scrollTop) pane.scrollTop=top;
	});
}

// Match Traffic's scale in bits/s. The percentile only selects the axis,
// never filters a peak. Both packages can be installed independently.
function ratePlot(points,end,span,ticks) {
	const active=[];
	for (const p of points) {
		const v=p && Math.max(p[1]??0,p[2]??0);
		if (v>0) active.push(v);
	}
	active.sort((a,b)=>a-b);
	const peak=active[active.length-1]||0;
	function nice(v) {
		const base=10**Math.floor(Math.log10(Math.max(1,v)));
		return ([1,1.5,2,3,4,5,6,8].find(n=>n*base>=v)||10)*base;
	}
	const top=nice(Math.max(5,peak));
	const typical=active[Math.ceil(active.length*.9)-1];
	const knee=active.length>=10 && top>=16*typical ? Math.max(1,nice(typical/8),top/65536) : 0;
	const log=knee && Math.log1p(top/knee);
	ticks.forEach((tick,i)=>{
		const f=1-i/(ticks.length-1);
		const value=log ? knee*Math.expm1(f*log) : top*f;
		tick.textContent=value<1000 ? Math.round(value)+' bps' : rate(value/1e6);
	});
	function path(i) {
		let d='',fill='',run=[];
		const fmt=v=>v.toFixed(3);
		function finish() {
			if (!run.length) return;
			// Monotone cubic interpolation. Horizontal tangents at extrema
			// keep each segment between its two measured endpoints.
			let part='M'+fmt(run[0].x)+' '+fmt(run[0].y);
			if (run.length===1) part+='h0';
			for (let j=1;j<run.length;j++) {
				const a=run[j-1], b=run[j], dx=(b.x-a.x)/3;
				part+='C'+fmt(a.x+dx)+' '+fmt(a.y+dx*a.m)+' '+fmt(b.x-dx)+' '+fmt(b.y-dx*b.m)+' '+fmt(b.x)+' '+fmt(b.y);
			}
			d+=part;
			fill+=part+'V150H'+fmt(run[0].x)+'Z';
			run=[];
		}
		for (const p of points) {
			if (p?.[i]==null) { finish(); continue; }
			const x=600*(1-(end-p[0])/span);
			const y=150*(1-(log ? Math.log1p(p[i]/knee)/log : p[i]/top));
			const a=run[run.length-1], b=run[run.length-2];
			if (a && x<=a.x) finish();
			else if (b) {
				const h=a.x-b.x, k=x-a.x, left=(a.y-b.y)/h, right=(y-a.y)/k;
				if (left*right>0) a.m=3*(h+k)/((h+2*k)/left+(2*h+k)/right);
			}
			run.push({x,y,m:0});
		}
		finish();
		return {d,fill};
	}
	return {peak,log,path};
}

return view.extend({
	handleSave: null, handleSaveApply: null, handleReset: null,
	load: function() {
		const link = E('link',{rel:'stylesheet',href:L.resource('view/mtk/dpdk.css')+'?v=1.0-r70'});
		const ready = new Promise(resolve => {
			const timer = setTimeout(resolve, 3000);
			link.onload = link.onerror = () => { clearTimeout(timer); resolve(); };
		});
		document.head.appendChild(link);
		return Promise.all([readStatus(true), ready]).then(r=>r[0]);
	},
	render: function(data) {
		const writable = L.hasViewPermission(), buttons = {}, commands = {};
		const notice = div('dp-feedback'), saved = div('dp-feedback');
		for (const node of [notice,saved]) node.setAttribute('role','status');
		let state = {}, allowed = {}, busy = false, serial = 0, history = [], range = 60, baseline;
		const mac = E('input',{placeholder:'02:00:00:00:00:01',maxlength:17,'aria-label':'MAC 地址',autocomplete:'off',spellcheck:false});
		const port = E('select',{'aria-label':'逻辑端口'},Array.from({length:11},(_,i)=>
			E('option',{value:String(i)},i ? 'LAN '+(i-1)+' · 位 '+i : 'WAN · 位 0')));
		const refreshBtn = E('button',{type:'button',title:'刷新状态','aria-label':'刷新状态',class:'dp-square',
			click:async()=>{
				if (busy || pending) return;
				refreshBtn.disabled=true;
				try { await refresh(true); } finally { refreshBtn.disabled=false; }
			}},[icon('refresh')]);
		const headline = div('dp-status'), updated = label(''), totals = [E('strong'),E('strong')];
		const header = div('dp-hero',[
			div('dp-brand',[icon('logo'),div('',[E('h2',{},'DPDK'),E('small',{},'BPI-R4 · MT7988')])]),
			div('dp-numbers',[['in','接收速率'],['out','发送速率']].map(([glyph,title],i)=>
				div('dp-stat dp-c'+i,[icon(glyph),div('',[E('small',{},title),totals[i]])]))),
			div('dp-actions',[refreshBtn])
		]);
		const statusText = label(''), scope = div('dp-detail'), chart = div('dp-graph'), legend = div('dp-legend');
		const rows = div('dp-rows'), route = div('dp-counter');
		const npu = label('');
		const period = E('select',{'aria-label':'流量时间范围',change:()=>{range=Number(period.value);draw();}},
			[1,5].map(n=>E('option',{value:n*60},'近 '+n+' 分钟')));
		let dirty=false;
		const modeHelp=help('模式说明','');
		const select=E('select',{'aria-label':'模式',change:()=>{
			dirty=select.value!==state.mode;
			guide.hidden=true;
			notice.textContent='';
			renderMode();
		}},Object.entries(modes).map(([value,[name]])=>E('option',{value},name)));
		const badge=label('','dp-current');
		const sampleTitle=label('—'), sampleTime=label('—');
		const sampleLabels=['帧数','流量','IPv4','IPv6','ARP','VLAN','CX0 已核验','仅 CPU 分类'];
		const sampleValues=sampleLabels.map(()=>label('—'));
		const metrics=div('dp-flow-grid'), rules=div('dp-rules');
		const pathScope='全机抽样，来源可能重叠，不计入接口流量。';
		const quality=help('截断帧数','等待采样'), pathsHelp=help('硬件路径','等待采样');
		const observationLabel=label('硬件路径 · 仅抽样');
		const hardware=div('dp-observation',[observationLabel,pathsHelp.host]);
		const flowState=label('—'), eipState=label('—'), guardState=label('—');
		const guardText=div(''), eipModules=div('dp-flow-grid'), eipCounters=div('dp-rules');
		function panel(name,title,status,children) {
			const attrs={'class':'dp-fold dp-'+name};
			// Initially collapsed on every screen. Polling must respect manual toggles.
			return E('details',attrs,[
				E('summary',{},[label(title),status]),...children
			]);
		}
		const services=div('dp-card dp-services',[
			panel('flow','五元组分类与耗时',flowState,[metrics,rules,hardware]),
			panel('eip','EIP-197',eipState,[eipModules,eipCounters]),
			panel('guard','PassWall',guardState,[guardText])
		]);
		const flowPanel=services.firstElementChild;
		flowPanel.addEventListener('toggle',()=>{if (!flowPanel.open) pathsHelp.close();});
		// Polling only changes text. Keep the disclosure, focus and grid cells.
		function metricGrid(node,titles) {
			const cells=titles.map(title=>{
				const value=E('b');
				node.append(div('dp-reading',[label(title),value]));
				return value;
			});
			return values=>{
				node.hidden=!values;
				cells.forEach((cell,i)=>{
					setText(cell,values?.[i] ?? '—');
				});
			};
		}
		const showMetrics=metricGrid(metrics,['解析帧数','缓存及批内复用','CX0 校验','限流转 CPU','每批 CPU 匹配','每批 CX0 往返']);
		const showRules=metricGrid(rules,Array.from({length:8},(_,i)=>'规则 '+(i+1)+' 命中'));
		const showModules=metricGrid(eipModules,['AF_ALG AEAD','Inline','已配置 SA','待更新 SA']);
		const showCounters=metricGrid(eipCounters,['Lookaside','有效载荷','加密成功','解密成功',
			'待处理','队列拒绝','认证失败','硬件或自检错误']);
		function showEip(info) {
			const states={off:'已关闭',testing:'自检中',ready:'就绪',failed:'故障停用',
				reset:'复位后停用',quarantine:'队列已隔离，需重启'};
			const loaded=info?.loaded===true;
			const hasSA=loaded && info.sa_valid===true && valid(info.sa) && valid(info.stale);
			const state=loaded && typeof info.state==='string' && Object.hasOwn(states,info.state) && states[info.state];
			const count=n=>valid(n)?num(n):'—';
			setText(eipState,info?.loaded===false?'驱动未加载':loaded?'AES-GCM · '+(state||'—'):'—');
			showModules([info?.af_alg===true?'已加载':info?.af_alg===false?'未检测到':'—',
				loaded?'已加载':info?.loaded===false?'未加载':'—',
				hasSA?count(info.sa):'—',hasSA?count(info.stale):'—']);
			showCounters(state ? [state,bytes(info.bytes),count(info.enc),count(info.dec),
				count(info.pending),count(info.rejected),count(info.bad_tag),count(info.faults)] : null);
		}
		const stats=div('dp-sample',[
			div('dp-sample-head',[E('span',{},[sampleTitle,quality.host]),sampleTime]),
			...sampleLabels.map((title,i)=>
				div('dp-sample-item',[label(title),sampleValues[i]]))
		]);
		stats.hidden=true;
		function setText(node,value) {
			if (node.textContent!==value) node.textContent=value;
		}
		const checks=div('dp-checks');
		const checkTitle=E('strong'), checkSummary=E('small');
		const guide=div('dp-guide',[
			E('strong',{},'双 SFP+ · 串口启动'),
			E('ol',{},[
				E('li',{},'先确认两端无二层环路，接好独立串口并确保正常启动介质可用。'),
				E('li',{},'用匹配的 dpdk-dma.itb 从 RAM 启动。不要刷入闪存或使用系统升级。'),
				E('li',{},'串口执行 status，再执行 test。确认自检通过后执行 start-sfp，看到 ACTIVE 才表示开始转发。'),
				E('li',{},'执行 stop 或 return 重启回原系统。接管最长 15 分钟。')
			])
		]);
		guide.id='dp-serial-guide';
		guide.hidden=true;
		const preflight=div('dp-preflight',[div('dp-check-title',[checkTitle,checkSummary]),checks,guide]);
		preflight.hidden=true;
		function showChecks(target) {
			const full=target==='full', isolated=target==='isolated';
			preflight.hidden=!full&&!isolated;
			if (!full) guide.hidden=true;
			if (preflight.hidden) return;
			preflight.classList.toggle('dp-exclusive',full);
			const s=state, known=s.ok===true;
			const items=[];
			function check(title,value,good) {
				items.push([title,known?value:'—',known&&good]);
			}
			const blocks=Array.isArray(s.conflicts)?s.conflicts:null;
			if (full) {
				setText(checkTitle,'完整接管需独立启动');
				setText(checkSummary,'接管后路由、Wi-Fi 和网页管理将中断。此处只检查当前环境。');
				check('专用设备树',s.dma_reserved===true?'已预留':s.dma_reserved===false?'未预留':'未知',s.dma_reserved);
				check('原生 DMA',s.dma_registered===true?'已注册':s.dma_registered===false?'未注册':'未知',s.dma_registered);
			} else {
				setText(checkTitle,'独立网口检查');
				setText(checkSummary,'需独立管理通道。仅使用已隔离的两个 MT7988 网口，关闭 GRO 和 LRO。');
				check('双口 UIO v2',s.uio?'已注册':'未就绪',s.uio);
				check('隔离网络',s.isolated?'dpdklab':'未建立',s.isolated);
				for (const k of names) {
					const p=s.ports?.[k];
					check(k,!p?'未检测到':!p.up?'链路断开':p.mtu!==1500?'需 MTU 1500':
						p.unaddressed!==true?'存在 IP 或地址未核实':!p.ready?'检查桥接和接口类型':'链路正常',p?.ready&&p.unaddressed===true);
				}
			}
			const other=blocks?.filter(b=>!full||b!=='DMA');
			check('资源冲突',!other?'未知':other.length?other.join('、'):'未检测到',other?.length===0);
			const signature=JSON.stringify(items);
			if (checks.dataset.signature!==signature) {
				checks.dataset.signature=signature;
				checks.replaceChildren(...items.map(([k,v,ok])=>div('dp-check',[label(k),label(v,ok?'dp-ok':'')])));
			}
		}
		const apply=E('button',{type:'button',class:'dp-primary',click:()=>{
			if (busy || apply.disabled) return;
			if (select.value==='full') {
				guide.hidden=!guide.hidden;
				renderMode();
				return;
			}
			commands[apply.dataset.key]?.();
		}});
		headline.setAttribute('role','status');
		const modeBar=div('dp-modebar',[
			div('dp-runtime',[label('运行状态'),headline,badge]),
			div('dp-config',[div('dp-field',[label('模式'),modeHelp.host]),select,apply])
		]);
		const source=E('select',{'aria-label':'统计接口',change:()=>{
			history=[]; baseline=null;
			update(state);
			refresh(true);
		}});
		function renderMode() {
			const target=select.value;
			const unknown=!state.ok || !['normal','isolated','monitor','conflict'].includes(state.mode);
			const full=target==='full';
			const running=!!allowed.stop && state.mode!=='normal';
			const cancel=!running && !!allowed.stop && target==='normal';
			// Browsing a different mode must never stop the active service.
			const stop=cancel || (running && (target==='normal'||target===state.mode));
			const key=full?'':stop?'stop':target==='isolated'?'start':target==='monitor'?'monitor':'';
			const reason=full?'':unknown?'无法读取服务状态，请刷新重试。':!writable?'只有管理权限可以切换模式。':
				running&&!stop?'切换前，请先选择普通模式并停止当前服务。':
				stop||!key?'':state.saved_source&&(key==='start'||source.value==='dpdkmirror0')?'请先在普通模式取消自动恢复。':!state.engine?'转发程序不可用。':
				key==='monitor'&&!allowed.monitor?'请选择已连接的以太网接口，并检查 DMA 所有权。':
				key==='start'&&state.conflicts?.length?'资源冲突，当前启用了 '+state.conflicts.join('、')+'。':
				key==='start'&&!state.uio?'需要匹配的双口 UIO 驱动。':
				key==='start'&&!allowed.start?'请核对隔离接口、链路和 MTU 1500。':'';
			modeHelp.set((modes[target]?.[1]||'')+(reason?' '+reason:''));
			showChecks(target);
			select.disabled=busy;
			source.disabled=busy||!state.ports||!source.options.length||state.mode==='monitor'||unknown;
			apply.dataset.key=key;
			apply.className=stop?'dp-danger':'dp-primary';
			apply.disabled=busy||(!full&&(!!reason||!allowed[key]));
			if (full) {
				apply.setAttribute('aria-expanded',String(!guide.hidden));
				apply.setAttribute('aria-controls',guide.id);
			} else {
				apply.removeAttribute('aria-expanded');
				apply.removeAttribute('aria-controls');
			}
			setText(apply,busy?'处理中':full?(guide.hidden?'启动指引':'收起指引'):unknown?'状态未知':!writable?'只读':
				cancel?'取消自动恢复':stop?'恢复普通模式':running?'请先停止':target==='normal'?'已应用':reason?'未就绪':
				key==='monitor'?'启动监测':'启动转发');
		}
		// Update a fixed SVG tree in place. Disconnected intervals use
		// separate subpaths instead of generating more DOM nodes.
		const labels=['RX','TX'].map((name,i)=>{
			const value=E('b',{},'—');
			legend.append(div('dp-c'+i,[label(name,'dp-dot'),value]));
			return value;
		});
		const marks=Array.from({length:6},()=>label('')), axis=div('dp-axis',marks);
		const times=Array.from({length:5},()=>label('')), clock=div('dp-time',times);
		const rateTitle=label('接口速率');
		const graph=svg('svg',{viewBox:'0 0 600 150',preserveAspectRatio:'none','aria-hidden':true});
		const scale=div('dp-scale',[div('dp-plot',[graph]),axis]);
		const series=[0,1].map(i=>{
			const group=svg('g',{class:'dp-c'+i},graph);
			return {
				area:svg('path',{fill:'currentColor',opacity:'.04'},group),
				line:svg('path',{stroke:'currentColor','stroke-width':1.35,fill:'none','stroke-linecap':'round',
					'stroke-linejoin':'round','vector-effect':'non-scaling-stroke'},group)
			};
		});
		let rateExpiry;
		function currentRate() {
			return state.ok && state.ports?.[source.value]?.up && baseline && performance.now() < baseline.until ?
				history[history.length-1] : null;
		}
		function draw() {
			const end=history[history.length-1]?.t;
			const latest=currentRate();
			for (let i=0;i<2;i++) labels[i].textContent=rate(latest?.v[i]);
			const points=history.filter(p=>end-p.t<=range*1000)
				.map(p=>[p.t,...p.v.map(v=>v==null?null:v*1e6)]);
			if (!points.some(p=>p[1]!=null || p[2]!=null)) {
				setText(rateTitle,'接口速率');
				chart.replaceChildren(icon('scope'),label(!state.ok?'无法读取统计':!state.ports?.[source.value]?.up?
					'接口未连接':'等待下一次采样'));
				return;
			}
			const plot=ratePlot(points,end,range*1000,marks);
			times.forEach((tick,i)=>{
				const seconds=range*(4-i)/4;
				setText(tick,!seconds ? (latest?'现在':'上次采样') :
					seconds%60 ? seconds+' 秒前' : seconds/60+' 分钟前');
			});
			setText(rateTitle,plot.log?'接口速率 · 对数刻度':'接口速率');
			series.forEach(({area,line},i)=>{
				const {d,fill}=plot.path(i+1);
				area.setAttribute('d',fill);
				line.setAttribute('d',d);
			});
			if (!chart.contains(scale)) chart.replaceChildren(scale,clock);
		}
		// One clock for both replies. A slower full status must never replace
		// a more recent counter or overwrite the new interface after a switch.
		function accept(key,p,at,started,seed) {
			if (!p?.up || !valid(at) || !valid(p.rx) || !valid(p.tx)) {
				history=[]; baseline=null;
				return;
			}
			const old=baseline;
			const same=old && old.key===key && old.name===p.name && old.index===p.index;
			if (same && at<=old.t) return;
			const reset=!same || p.rx<old.rx || p.tx<old.tx;
			if (reset) history=[];
			if (seed?.length) history=seed;
			else if (!reset) {
				const dt=at-old.t;
				if (dt<500) return;
				history.push({t:at,v:[difference(old,p,dt,'rx'),difference(old,p,dt,'tx')]});
				while (history.length>310 || history[0]?.t<at-300000) history.shift();
			}
			baseline={key,name:p.name,index:p.index,up:true,t:at,rx:p.rx,tx:p.tx,until:started+RATE_WINDOW};
			clearTimeout(rateExpiry);
			const remaining=baseline.until-performance.now();
			if (remaining>0) rateExpiry=setTimeout(()=>{
				if (page.isConnected) showRates();
			},Math.ceil(remaining));
		}
		function showRates() {
			const last=currentRate();
			for (let i=0;i<2;i++) setText(totals[i],rate(last?.v[i]));
			draw();
		}
		let expiry;
		function monitorRemaining(s) {
			const age=s.monitor.age_ms;
			return valid(age) ? 8000-age-(performance.now()-s.sampleStarted) : 0;
		}
		function checkMonitor(s) {
			if (!page.isConnected || state!==s || s.mode!=='monitor' || !s.monitor) return;
			clearTimeout(expiry);
			const remaining=monitorRemaining(s);
			if (remaining>0) {
				expiry=setTimeout(()=>checkMonitor(s),Math.ceil(remaining));
				return;
			}
			const stamp=updated.textContent;
			update({...s,monitor:null,ppe:null,npu_milli:null});
			updated.textContent=stamp;
		}
		function update(s) {
			clearTimeout(expiry);
			// Re-rendering the same status must not extend its lifetime.
			if (s?.ok && !Number.isFinite(s.sampleStarted)) s={...s,sampleStarted:performance.now()};
			if (s?.mode==='monitor' && s.monitor) {
				const remaining=monitorRemaining(s);
				if (remaining<=0) s={...s,monitor:null,ppe:null,npu_milli:null};
				else expiry=setTimeout(()=>checkMonitor(s),Math.ceil(remaining));
			}
			const c=s?.ok?s:{}, all=c.ports||{};
			const ports=names.map(name=>all[name]);
			const online=c.running, filter=['available','full'].includes(c.npu);
			const blocks=Array.isArray(c.conflicts)?c.conflicts:['未核验'];
			const pairReady=ports.every(p=>p?.ready&&p.unaddressed===true);
			const active=c.mode==='isolated'&&!c.hnat&&!blocks.length&&online&&c.pair_active===true&&pairReady&&c.uio;
			const monitoring=c.mode==='monitor';
			const probing=monitoring && c.probing===true;
			const known=['normal','monitor','isolated'].includes(c.mode);
			const warning=c.mode==='conflict'||(online&&!active);
			const current=!c.ok?'连接中断':c.mode==='conflict'?'服务冲突':online&&!active?'独立网口未就绪':known?modes[c.mode][0]:'状态未知';
			if (!active && notice.dataset.pending==='pair') {
				notice.textContent=''; delete notice.dataset.pending;
			}
			const keys=(online?names:['lan','wan','dpdkmirror0']).filter(k=>all[k]);
			const last=source.value;
			// Do not reset a known interface or its rate graph during a sample gap.
			const samePort=state.mode==='monitor' && all[last] && all[last].index===state.ports?.[last]?.index &&
				all[last].name===state.ports?.[last]?.name;
			const selected=monitoring?(c.monitor?.source || (samePort?last:c.saved_source)):(last||c.saved_source);
			const signature=JSON.stringify(keys.map(k=>[k,all[k].name]));
			if (c.ports && source.dataset.signature!==signature) {
				source.replaceChildren(...keys.map(k=>E('option',{value:k},k===all[k].name?k:k.toUpperCase()+' · '+all[k].name)));
				source.dataset.signature=signature;
			}
			const nextSource=keys.includes(selected)?selected:monitoring?'':keys.find(k=>all[k].sample)||keys[0]||'';
			if (c.ports && source.value!==nextSource) source.value=nextSource;
			const key=source.value, p=all[key];
			if (c.ok && c.ports) {
				accept(key,p,c.sampled,c.sampleStarted,rateHistory(c.history?.[key],p,c.sampled));
				if (p && baseline && baseline.t>c.sampled) {
					p.rx=baseline.rx;
					p.tx=baseline.tx;
				}
			}
			delete c.history;
			state=c;
			if (monitoring && c.monitor && notice.dataset.pending==='sample') {
				notice.textContent=''; delete notice.dataset.pending;
			}
			if (headline.textContent!==current) headline.textContent=current;
			headline.className='dp-status'+(warning?' dp-error':known?' dp-live':'');
			badge.textContent=!known?'':online?(active?'双口已接入':'检查链路后重启转发'):probing?'CX0 自检中':monitoring?(c.monitor?'采样中':'等待中'):c.saved_source?'下次启动恢复 '+c.saved_source.toUpperCase()+' 监测':'';
			if (c.mode==='conflict' && !dirty) select.value='normal';
			if (known && (!dirty || select.value===c.mode)) {
				if (select.value!==c.mode) select.value=c.mode;
				dirty=false;
			}
			// Keep the same cells during a gap. Never reuse the previous interface's values.
			if (c.ok) stats.hidden=!monitoring;
			{
				const m=c.ok && monitoring && !probing && p ? c.monitor?.stats : null;
				const n=m?.npu_frames, classified=valid(n) && valid(m?.frames) && n<=m.frames;
				setText(sampleTitle,p && monitoring?p.name:'—');
				setText(sampleTime,probing?'本轮尚未采样':valid(m?.duration_ms)?m.duration_ms+' ms':'等待采样');
				const values=[m?.frames,bytes(m?.bytes),m?.ipv4,m?.ipv6,m?.arp,m?.tagged,
					classified?n:null,classified?m.frames-n:null];
				values.forEach((v,i)=>setText(sampleValues[i],i===1?v:valid(v)?num(v)+(i>=6?' 帧':''):'—'));
				const delta=m?.tops_returns, notes=[];
				const flow=m?.flow, detail=[];
				if (classified) {
					const share=m.frames ? ((m.frames-n)*100/m.frames).toFixed(2)+'%' : '—';
					detail.push('仅 CPU 分类占比 '+share+' · CX0 批次也由 CPU 逐帧计算参考结果，核验帧数不代表 CPU 节省量');
				}
				if (m?.rx_wait==='socket' || m?.rx_wait==='timer')
					detail.push('空闲接收 · '+(m.rx_wait==='socket'?'有包唤醒':'定时轮询'));
				if (m) {
					const total=m.socket_packets, lost=m.socket_drops;
					const known=valid(total) && total>0 && valid(lost) && total>=lost+m.frames;
					const pct=known ? 100*lost/total : null;
					const loss=!known?'—':!lost?'0%':pct<0.001?'<0.001%':pct.toFixed(3)+'%';
					detail.push('采样套接字丢帧率 '+loss+(known?' · '+num(lost)+' / '+num(total)+' 帧':''));
				}
				const reason = {
					load_gate:'本轮未获负载许可', unavailable:'镜像设备不可用',
					probe_busy:'自检时邮箱忙', probe_failed:'自检请求或校验失败',
					expired:'负载读数过期', batch_failed:'帧头提交或校验失败',
					flow_failed:'五元组提交或校验失败'
				}[m?.classifier_reason];
				if (reason) notes.push('CX0 · '+reason+'，由 CPU 接手');
				if (valid(m?.l2_busy_frames) && valid(m.l2_deferred_frames) &&
					(m.l2_busy_frames || m.l2_deferred_frames))
					detail.push('帧头由 CPU 处理 · 邮箱忙 '+num(m.l2_busy_frames)+
						' 帧 · 提交间隔内 '+num(m.l2_deferred_frames)+' 帧');
				if (flow?.invalid) notes.push('五元组规则读取失败或格式无效');
				const grid=!stats.hidden ? [] : null;
				const active=flow?.enabled && [flow.packets,flow.verified,flow.hits].every(valid);
				const us=n=>valid(n) && valid(flow.batches) && flow.batches ? (n/flow.batches/1000).toFixed(2)+' μs' : '—';
				showMetrics(active ? [flow.packets,flow.hits,flow.verified,flow.throttled]
					.map(n=>valid(n)?num(n)+' 帧':'—').concat(us(flow.cpu_ns),us(flow.ioctl_ns)) : grid);
				showRules(active && Array.isArray(flow.matches) ?
					flow.matches.slice(0,8).map(n=>valid(n)?num(n):'—') : grid);
				if (active && flow.errors) notes.push('五元组校验异常，已转 CPU');
				const status=!c.ok?'—':!monitoring?'未采样':!m?'等待采样':flow?.invalid?'规则读取失败或格式无效':flow?.enabled===false?'未启用':
					!active?'暂无数据':flow.errors?'已转 CPU':num(flow.packets)+' 帧';
				setText(flowState,status);
				if (!active) detail.push(!c.ok?'状态读取失败':!monitoring?'旁路监测模式下提供分类统计':
					m?'五元组分类未启用或暂无数据':'等待采样');
				const q=m?.mirror_observation;
				const limited=m?.socket_drops>0 || m?.limited || m?.reduced ||
					(q && Object.values(q).some(v=>v==='limited' || v==='throttled'));
				const gaps=q && (Object.values(q).some(v=>v!=='valid' && v!=='limited') ||
					!valid(m.tdma_rx?.from_wdma) || !valid(m.tdma_rx?.to_wdma));
				setText(observationLabel,'硬件路径 · '+(!m?'待采样':gaps?'观测不全':limited?'采样受限':
					!q?'仅抽样':'观测有效'));
				detail.push(...hardwarePathLines(m));
				const hw=c.ppe;
				if (m && valid(hw?.mib_read_bytes) && valid(hw.ct_written_bytes) && valid(hw.poll_active_owned_slots)) {
					detail.push('PPE 累计读取 '+bytes(hw.mib_read_bytes)+' · 写回连接跟踪 '+bytes(hw.ct_written_bytes)+
						' · 连接跟踪槽位 '+num(hw.poll_active_owned_slots)+'（不叠加到采样流量）');
					if (valid(hw.bridge_bytes) && valid(hw.bridge_active))
						detail.push('累计桥接 '+bytes(hw.bridge_bytes)+' · 桥接槽位 '+num(hw.bridge_active));
					if (hw.bridge_stale || hw.bridge_nomem)
						detail.push('桥接绑定失效 '+(valid(hw.bridge_stale)?num(hw.bridge_stale):'—')+' · 分配失败 '+(valid(hw.bridge_nomem)?num(hw.bridge_nomem):'—'));
					if (valid(hw.unowned_bytes)) detail.push('累计未归属 '+bytes(hw.unowned_bytes));
					if (hw.paused || hw.quarantine) notes.push('部分 PPE 统计暂停或隔离');
				}
				quality.set(!c.ok?'状态读取失败':!m?'等待采样':valid(m.truncated)?'截断 '+num(m.truncated)+' 帧':'截断 —');
				if (m?.socket_drops>0) notes.push('采样丢帧 '+num(m.socket_drops));
				if (m?.limited) notes.push('已达上限');
				if (m?.reduced) notes.push(({load_unknown:'分核负载缺测', cooling:'NPU 负载保护',
					rx_pressure:'接收压力'}[m.reduced_reason] || '采样受限')+'，降低采样频率');
				if (valid(delta?.frames) && valid(delta?.bytes))
					notes.push('同期 TOPS 隧道回送 '+num(delta.frames)+' 帧 · '+bytes(delta.bytes));
				pathsHelp.set([pathScope,...notes,...detail].join('\n'));
				pathsHelp.host.classList.toggle('dp-alert',!!(m?.socket_drops || m?.reduced ||
					m?.limited || flow?.invalid || flow?.errors || hw?.paused || hw?.quarantine));
				if (stats.hidden) quality.close();
			}
			updated.textContent=c.ok?'更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false}):'刷新失败';
			const desc = p=>!p?'—':p.up?'已连接':'未连接';
			statusText.textContent=desc(p);
			route.replaceChildren(...[['接收',p?.rx],['发送',p?.tx]].map(([k,v],i)=>
				div('dp-c'+i,[label(k),E('strong',{},bytes(v))])));
			showEip(c.ok?c.eip:null);
			const policy=c.ok?c.passwall:undefined;
			const protection=policy?.mode==='hold'?'暂停新流加速':policy?.mode==='guard'?'分流保护已启用':
				policy?.mode==='off'?'分流保护未启用':'—';
			setText(guardState,protection);
			setText(guardText,policy?'上次失效的硬件流 · '+(valid(policy.retired)?num(policy.retired)+' 条':'—'):'暂无 HNAT 分流保护数据');
			const sample=monitoring&&!probing&&p?c.monitor?.stats:null;
			const cx0=probing?'自检中':!sample?'等待采样':sample.classifier==='fallback'?'已转 CPU':
				sample.npu_frames>0?'已核验':sample.classifier==='ready'?'已就绪':
				sample.classifier==='cpu'?'CPU 分类':'—';
			const uio=!c.ok?'—':active?'已接入':c.uio?'已注册':
				online?'未就绪':'未启用';
			scope.replaceChildren(...[monitoring?['CX0',cx0]:['UIO',uio],['HNAT',!c.ok?'—':c.hnat?'已加载':'未加载'],
				['NPU 使用率',npuPercent(c.npu_milli)]].map(([k,v])=>div('',[label(k),E('b',{},v)])));
			// Keep existing rows on transient read failures, but clear stale metrics.
			const devices=Object.values(all);
			const count=c.ports?devices.length:rows.childElementCount;
			while (rows.childElementCount>count) rows.lastElementChild.remove();
			for (let i=0;i<count;i++) {
				let row=rows.children[i];
				if (!row) {
					row=div('dp-row',[div('dp-ident',[icon('port'),label('')]),label(''),label(''),label('','dp-c0'),label('','dp-c1')]);
					rows.append(row);
				}
				const device=devices[i], cells=row.children;
				const name=cells[0].lastElementChild;
				if (device && name.textContent!==device.name) name.textContent=device.name;
				cells[1].classList.toggle('dp-good',!!device?.up);
				[desc(device),device?.mtu?String(device.mtu):'—',bytes(device?.rx),bytes(device?.tx)].forEach((value,k)=>{
					if (cells[k+1].textContent!==value) cells[k+1].textContent=value;
				});
			}
			filterPanel.hidden=!filter;
			if (!filter) filterHelp.close();
			npu.textContent=c.npu==='full'?'表已满':'有空位';
			allowed={monitor:c.mode==='normal'&&c.engine&&p?.sample&&!blocks.includes('DMA'),
				start:c.mode==='normal'&&!c.hnat&&!blocks.length&&c.engine&&c.isolated&&c.uio&&pairReady,
				stop:['monitor','isolated','conflict'].includes(c.mode)||(c.mode==='normal'&&!!c.saved_source),lookup:filter,add:filter&&c.mode==='normal'&&blocks.every(b=>b==='NPU'),
				del:filter&&c.mode==='normal'&&blocks.every(b=>b==='NPU')};
			for (const [k,b] of Object.entries(buttons))
				b.disabled=busy||!c.ok||!allowed[k]||(!writable&&k!=='lookup');
			renderMode();
			mac.disabled=busy||!filter;
			port.disabled=busy||!filter||!writable;
			showRates();
		}
		async function live() {
			// Monitor samples expire after 8 s and may already be several seconds
			// old on arrival. Fetch the next window before the five-second poll.
			if (state.mode==='monitor' && !pending && !busy && performance.now()-lastReply>=1800 &&
			    (!state.monitor || monitorRemaining(state)<=3500)) refresh();
			const key=source.value, port=state.ports?.[key];
			if (busy || document.hidden || !page.isConnected || !state.ok || !port?.up) return;
			// Only the existing backend can read dpdklab in its own namespace.
			if (key!=='lan' && key!=='wan') return pending ? undefined : refresh();
			const started=performance.now();
			const result=await readWithin(getRate(key),RATE_WINDOW);
			if (busy || document.hidden || !page.isConnected || key!==source.value || !state.ok ||
			    state.ports?.[key]!==port || !port.up || result?.name!==port.name || result.index!==port.index ||
			    !valid(result.sampled) || !valid(result.rx) || !valid(result.tx) ||
			    (baseline && result.sampled<=baseline.t)) return;
			accept(key,{...result,up:true},result.sampled,started);
			port.rx=result.rx;
			port.tx=result.tx;
			const cells=route.querySelectorAll('strong');
			if (cells.length===2) {
				setText(cells[0],bytes(port.rx));
				setText(cells[1],bytes(port.tx));
			}
			const row=rows.children[Object.keys(state.ports).indexOf(key)];
			if (row) {
				setText(row.children[3],bytes(port.rx));
				setText(row.children[4],bytes(port.tx));
			}
			showRates();
		}
		let lastReply=performance.now(), pending=0;
		async function refresh(force=false) {
			if (!page.isConnected || document.hidden) return;
			const id=++serial, previous=baseline;
			pending++;
			const next=await readStatus(force===true || !history.length || !state.ok || performance.now()-lastReply>RATE_WINDOW)
				.finally(()=>{ pending--; });
			if (serial!==id || !page.isConnected) return;
			// The router's monotonic clock restarts at boot. A status requested
			// after a known tick cannot precede it in the same boot. Compare
			// against the tick at dispatch so a faster live reply cannot reset it.
			if (next?.ok && previous && valid(next.sampled) && next.sampled<previous.t) {
				history=[];
				baseline=null;
			}
			if (next?.ok) lastReply=performance.now();
			else if (!next && !force && !busy && state.mode==='monitor' && state.monitor && monitorRemaining(state)>0) {
				// Keep the original expiry timer. Never infer a new sample or zero.
				updated.textContent='刷新延迟 · 正在重试';
				return;
			}
			// Read the position after the async request so scrolling during it wins.
			const pane=scrollContainer(page), top=pane.scrollTop;
			// A missing sample or a shorter set of counters must not collapse
			// the page underneath a reader. Release the height on a mode change.
			const keepHeight=top>0 && (!next?.ok || !state.ok || next.mode===state.mode);
			page.style.minHeight=keepHeight?page.offsetHeight+'px':'';
			update(next);
			if (pane.scrollTop!==top) pane.scrollTop=top;
		}
		function action(key,title,target,glyph,cls='',confirm) {
			const perform=async()=>{
				if (busy || !state.ok || !allowed[key] || (!writable && key!=='lookup')) return;
				const args=key==='monitor'?[source.value]:[];
				if (target===saved) {
					const addr=mac.value.trim().toLowerCase();
					if (!/^(?:[a-f0-9]{2}:){5}[a-f0-9]{2}$/.test(addr) || addr==='00:00:00:00:00:00') {
						target.textContent='请输入有效的 MAC 地址。';return;
					}
					args.push(addr);
					if (key!=='lookup') args.push(Number(port.value));
				}
				const question=key==='stop'&&state.mode==='normal'?'确认取消开机自动恢复旁路监测？':confirm;
				if (question && !window.confirm(question+(args.length?'\n'+args.join(' · 逻辑位 '):''))) return;
				busy=true;serial++;renderMode();
				for (const b of Object.values(buttons)) b.disabled=true;
				mac.disabled=port.disabled=true;
				target.textContent='正在执行…';
				try {
					const r=await api[key](...args);
					if (!r?.ok) throw new Error(r?.error);
					switch(key) {
					case 'lookup': target.textContent=args[0]+' · '+r.result;break;
					case 'add': case 'del':
						target.textContent=(key==='add'?'已添加':'已删除')+'并回读驱动表 · '+args[0]+' · 位 '+args[1];break;
					default:
						dirty=false;
						if (r.ready==='pending') target.dataset.pending='sample';
						else if (r.ready==='attached') target.dataset.pending='pair';
						else delete target.dataset.pending;
						target.textContent=r.ready==='pending'?'尚未收到有效采样，请查看当前状态或系统日志。':
							r.ready==='attached'?'内核已接入双口，实际收发请查看接口计数。':'';
					}
				} catch(e) {
					target.textContent=e.message==='busy'?'已有操作正在执行，请稍后再试。':e.message==='timeout'?'请求超时，请刷新核对状态。':
						key==='lookup'?'未找到条目或查询失败。':'操作失败，请检查接口、权限和系统日志。';
				} finally {busy=false;await refresh(true);}
			};
			if (!title) { commands[key]=perform;return; }
			return buttons[key]=E('button',{type:'button',class:cls,click:perform},glyph?[icon(glyph),text(title)]:[text(title)]);
		}
		const rateHelp=help('统计范围','根据所选接口的接收和发送字节增量计算，不叠加 LAN 和 WAN。');
		const filterHelp=help('规则说明','逻辑位与机身端口编号可能不同。规则在停止转发后保留，回读结果来自驱动表。');
		const topology=div('dp-card dp-block',[div('dp-head',[E('h3',{},'统计接口'),statusText]),source,route,scope]);
		const traffic=div('dp-card dp-block',[div('dp-head',[E('h3',{},[rateTitle,rateHelp.host]),period]),legend,chart]);
		const filter=div('dp-filter',[
			div('dp-head',[E('h3',{},[icon('filter'),text('NPU MAC 过滤'),filterHelp.host]),npu]),
			div('dp-fields',[E('label',{},['MAC 地址',mac]),E('label',{},['逻辑端口',port]),
				div('dp-controls',[action('lookup','查询',saved,'find'),action('add','添加',saved,null,'dp-primary','确认写入该 MAC 的端口位？'),
					action('del','删除',saved,null,'dp-danger','确认删除该 MAC 的端口位？')])]),
			saved
		]);
		action('start',null,notice,null,'','转发将绕过路由和防火墙，确认有独立管理通道、两个接口均已隔离且无二层环路？');
		action('monitor',null,notice);
		action('stop',null,notice,null,'','确认停止当前 DPDK 服务？已隔离的网口不会自动移回 LAN 或 WAN。');
		const table=div('dp-table',[div('dp-row dp-thead',['接口','链路状态','MTU','接收总量','发送总量'].map(t=>label(t))),rows]);
		const filterPanel=div('dp-card dp-block',[filter]);
		const page=div('dp-page',[div('dp-card dp-summary',[header,modeBar,preflight,notice,stats]),div('dp-grid',[topology,traffic]),services,
			div('dp-card dp-block',[div('dp-head',[E('h3',{},'接口状态'),updated]),table]),filterPanel]);
		update(data);
		restoreOnReload(page);
		poll.add(live,1);
		poll.add(()=>pending || busy ? undefined : refresh(),5);
		document.addEventListener('visibilitychange',function resume() {
			if (!page.isConnected) document.removeEventListener('visibilitychange',resume);
			else if (!document.hidden) {
				checkMonitor(state);
				showRates();
				if (!busy && !pending && poll.active()) refresh(true);
			}
		});
		if (!history.length && state.ports?.[source.value]?.up)
			setTimeout(()=>{ if (!history.length && !busy) refresh(); },800);
		return page;
	}
});
