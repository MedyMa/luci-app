'use strict';
'require view';
'require rpc';
'require poll';
'require ui';

const getRate = rpc.declare({ object:'luci.eip197.rates', method:'read', reject:true, nobatch:true });
const getStatus = rpc.declare({ object:'luci.eip197', method:'status', params:['history'], reject:true, nobatch:true });
const inspectCore = rpc.declare({ object:'luci.eip197', method:'core', reject:true, nobatch:true });
const applyMode = rpc.declare({ object:'luci.eip197', method:'apply', params:['mode','load'], reject:true, nobatch:true });
const setTx = rpc.declare({ object:'luci.eip197', method:'tx', params:['mode'], reject:true, nobatch:true });
const setMihomo = rpc.declare({ object:'luci.eip197', method:'mihomo', params:['mode'], reject:true, nobatch:true });
const checkMihomo = rpc.declare({ object:'luci.eip197', method:'mihomo_core', reject:true, nobatch:true });
const setXray = rpc.declare({ object:'luci.eip197', method:'xray', params:['mode'], reject:true, nobatch:true });
const checkXray = rpc.declare({ object:'luci.eip197', method:'xray_core', reject:true, nobatch:true });
const miLabels = {off:'关闭',rx:'仅接收',both:'接收和发送'};
const miKinds = {tcp:'Trojan TCP',ws:'Trojan WS',grpc:'Trojan gRPC',vision:'VLESS Vision'};
const miValid = value=>typeof value==='string' && value.split(' ').length===2 && value.split(' ').every(v=>known(miLabels,v));
const miLabel = value=>miValid(value)?value.split(' ').map(v=>miLabels[v]).join(' / '):'—';
const setVision = rpc.declare({ object:'luci.eip197', method:'vision', params:['mode'], reject:true, nobatch:true });
const visionLabels = {off:'关闭外层加速',rx:'仅接收',both:'接收和发送'};
const txLabels = {native:'Go 原生',batch:'Go 批量发送',ktls:'kTLS TX',eip:'EIP-197 优先'};
const messages = {
	mihomo_core:'请检查 Mihomo 加速支持。',
	xray_core:'请检查 Xray 加速支持。',
	core:'请检查 sing-box 加速支持，或选 Go 原生。',
	tls:'系统未提供 kTLS TX，请检查 kmod-tls。',
	board:'仅支持 MT7988A', device:'未找到 EIP-197 设备节点', occupied:'硬件已被其他驱动占用',
	network:'HNAT 尚未加载', module:'未安装匹配当前内核的 EIP 模块',
	attempt:'本次启动已尝试加载，请检查系统日志', legacy:'需要配套的受管驱动，无法在线切换旧驱动',
	health:'硬件未通过检查，请检查专用环和软件回退计数', firmware:'EIP 固件缺失或校验失败',
	load:'驱动加载失败，请检查内核日志', busy:'正在切换模式', timeout:'驱动响应超时，请检查系统日志',
	verify:'模式回读不一致', io:'无法写入驱动参数或保存配置', confirm:'请确认首次加载'
};
const states = {idle:'未加载',off:'未启用',testing:'自检中',ready:'已就绪',reset:'已复位',failed:'故障',quarantine:'已隔离 · 需重启'};
const modeLabels = {cpu:'软件模式',auto:'硬件优先'};
const isCounter = v=>typeof v==='string' && /^\d{1,20}$/.test(v) && BigInt(v)<(1n<<64n);
const isEpoch = v=>typeof v==='string' && /^[a-f0-9]{32}$/.test(v);
const known = (labels,v)=>typeof v==='string' && Object.prototype.hasOwnProperty.call(labels,v);
const isTime = v=>Number.isSafeInteger(v) && v>=0;

function runtime(s, activity) {
	// Driver health, applied policy and observed work are independent.
	if (!s.loaded) return ['未加载','',s.interrupted?'上次加载中断，已暂停自动加载。请检查系统日志。':
		known(messages,s.block)?messages[s.block]:''];
	if (!isEpoch(s.epoch)) return ['状态未知','warn','无法确认驱动代次，已暂停显示驱动统计。'];
	const unmanaged=!s.mode?'无法读取受管模式，请检查驱动接口。':'';
	switch (s.state) {
	case 'failed': return ['硬件故障','warn',messages.health];
	case 'quarantine': return ['已隔离','warn','专用环已隔离，请检查系统日志。'];
	case 'reset': return ['硬件已复位','warn','请检查系统日志和专用环状态。'];
	case 'testing': return ['自检中','info-state',''];
	case 'off': return ['硬件未启用','',unmanaged];
	case 'ready':
		if (!s.mode) return ['硬件就绪','on',unmanaged];
		if (activity===true) return ['硬件有吞吐','on',''];
		if (activity===false && s.pending==='0') return ['硬件待命','info-state',''];
		return ['硬件就绪','on',''];
	default: return ['状态未知','',unmanaged||'暂未读到硬件状态。'];
	}
}

const div = (cls,children)=>E('div',{'class':cls},children);
const count = v=>isCounter(v) ? BigInt(v).toLocaleString() : '—';

// Dedicated TLS completions are system-wide. The faster rate RPC advances
// sampled but carries no TLS counters, so only compare full status replies.
function tlsCompletions(prev, now, prefix) {
	if (!isTime(prev?.tlsSampled) || !isEpoch(now.epoch) || prev.epoch!==now.epoch ||
	    !now.mode || prev.mode!==now.mode || now.state!=='ready' || prev.state!=='ready' ||
	    now.sampled-prev.tlsSampled<500 || now.sampled-prev.tlsSampled>=10000 ||
	    prev[prefix+'registered']!=='1' || now[prefix+'registered']!=='1') return '—';
	const result=[];
	for (const suffix of ['hw','cpu']) {
		const a=prev[prefix+suffix], b=now[prefix+suffix];
		if (!isCounter(a) || !isCounter(b) || BigInt(b)<BigInt(a)) return '—';
		result.push((BigInt(b)-BigInt(a)).toLocaleString());
	}
	return result.join(' / ');
}

function rate(v) {
	if (v == null) return '—';
	if (v === 0) return '0 bps';
	const i = Math.max(0,Math.min(3,Math.floor(Math.log10(v)/3)));
	return (v/1000**i).toFixed(i ? 2 : 0)+' '+['bps','kbps','Mbps','Gbps'][i];
}

// Save only aggregate counters. A new page must confirm the driver lifetime
// and policy from a live reply before reusing any measurements.
function throughput() {
	const key='luci.eip197.history.v1';
	let scope, samples=[];
	const valid=p=>Array.isArray(p) && p.length===3 && isTime(p[0]) && isCounter(p[1]) && isCounter(p[2]);
	const follows=(a,b)=>a[0]<b[0] && BigInt(a[1])<=BigInt(b[1]) && BigInt(a[2])<=BigInt(b[2]);
	return s=>{
		const ready=s.ok && s.loaded && s.mode && s.state==='ready';
		const now=[s.sampled,s.tx,s.rx];
		const id=ready && known(modeLabels,s.mode) && isEpoch(s.epoch) ? s.epoch+'/'+s.mode : null;
		if (!id || !valid(now)) {
			samples=[]; scope=undefined;
			try { sessionStorage.removeItem(key); } catch (_) {}
			return [];
		}
		const next=id;
		if (scope===undefined && id) {
			try {
				const saved=JSON.parse(sessionStorage.getItem(key));
				if (saved?.scope===id && Array.isArray(saved.samples) && saved.samples.length<=64 &&
				    saved.samples.every((p,i,a)=>valid(p) && (!i || (p[0]-a[i-1][0]>=500 && follows(a[i-1],p)))))
					samples=saved.samples;
			} catch (_) {}
		} else if (scope!==next) {
			samples=[];
		}
		scope=next;
		// The router spans closed tabs and sleep. Keep the tab baseline
		// as a fallback for an older backend or a temporarily busy writer.
		const rows=s.history;
		if (Array.isArray(rows) && rows.length && rows.length<=22 &&
		    rows.every((p,i)=>valid(p) && now[0]-p[0]<=63000 && p[0]<=now[0] &&
		        BigInt(p[1])<=BigInt(now[1]) && BigInt(p[2])<=BigInt(now[2]) &&
		        (!i || (p[0]-rows[i-1][0]>=500 && follows(rows[i-1],p))))) {
			const usable=rows.filter(p=>now[0]-p[0]>=500);
			if (usable.length) samples=usable;
		}
		const prev=samples[samples.length-1];
		if (prev && !follows(prev,now) && !prev.every((v,i)=>v===now[i]))
			samples=[];
		// LuCI may poll immediately after render. Avoid treating a second
		// near-simultaneous reply as a new zero-throughput interval.
		if (!samples.length || now[0]-prev[0]>=500) samples.push(now);
		while (samples.length>64 || samples.length>1 && samples[1][0]<now[0]-60000) samples.shift();
		try {
			if (id) sessionStorage.setItem(key,JSON.stringify({scope,samples}));
			else sessionStorage.removeItem(key);
		} catch (_) {}
		const points=[];
		for (let i=1;i<samples.length;i++) {
			const a=samples[i-1], b=samples[i], dt=b[0]-a[0];
			points.push(dt>10000 ? null : [b[0], ...[1,2].map(j=>Number(BigInt(b[j])-BigInt(a[j]))*8000/dt)]);
		}
		return points;
	};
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
		tick.textContent=rate(value);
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
	handleSave:null, handleSaveApply:null, handleReset:null,
	render() {
		const writable = L.hasViewPermission();
		let current, retrying=false, busy=false, reading=false, selected=false, generation=0;
		const cells = {}, labels = {}, measure = throughput();
		const snapshot = E('details',{'class':'ei-snapshot',hidden:''});
		const remember = E('summary'), previous = E('div');
		snapshot.append(remember,previous);
		const field = (key,tag='b')=>cells[key]=E(tag,{},'—');
		const mode = E('select',{'aria-label':'受管模式'},[
			E('option',{value:'cpu'},'软件模式'), E('option',{value:'auto'},'硬件优先 · 自动回退')
		]);
		mode.selectedIndex=-1;
		const apply = E('button',{type:'button',disabled:true},'应用模式');
		const note = E('small');
		const diagnosticCounts = [];
		function metrics(name,counters,extra=[]) {
			for (const [,key] of counters) diagnosticCounts.push(key);
			return div('ei-diagnostic',[
				E('h3',{},name), ...extra.concat(counters).map(([title,key])=>{
					labels[key]=name+' · '+title;
					return div('ei-row',[E('span',{},title),field(key)]);
				})
			]);
		}
		function tlsMetrics(name,prefix,delta,bytes) {
			return metrics(name,[
				['硬件完成记录',prefix+'hw'],['软件完成记录',prefix+'cpu'],[bytes,prefix+'bytes']
			],[
				['接口状态',prefix+'registered'],['增量 · 硬件 / 软件',delta]
			]);
		}
		// Only configured SAs contribute host counters. Never mix these
		// resettable sums with record completions or the throughput graph.
		const xfrm=metrics('IPsec · XFRM',[],[
			['已配置 SA · TX / RX','saActive'],['待更新 SA · TX / RX','saRekey'],
			['TX 提交 · 包 / 字节','espTx'],['RX 交付 · 包 / 字节','espRx']
		]);
		xfrm.classList.add("ei-xfrm");
		// 64 KiB reader limit, at least 122 bytes per record.
		function renderXfrm(s) {
			const {tx,rx}=s?.ipsec || {};
			const valid=row=>{
				const sum=v=>typeof v==='string' && /^\d{1,23}$/.test(v) &&
					BigInt(v)<=BigInt(row.sa)*((1n<<64n)-1n);
				return row && [row.sa,row.stale].every(v=>Number.isInteger(v) && v>=0 && v<=Math.floor(65536/122)) &&
					sum(row.packets) && sum(row.bytes);
			};
			const ok=s?.sa_valid===true && valid(tx) && valid(rx) &&
				tx.sa+rx.sa===s.sa && tx.stale+rx.stale===s.stale;
			const totals=row=>[row.packets,row.bytes].map(v=>BigInt(v).toLocaleString()).join(' / ');
			cells.saActive.textContent=ok?tx.sa+' / '+rx.sa:'—';
			cells.saRekey.textContent=ok?tx.stale+' / '+rx.stale:'—';
			cells.espTx.textContent=ok?totals(tx):'—';
			cells.espRx.textContent=ok?totals(rx):'—';
			xfrm.hidden=!ok;
			return ok;
		}
		const sharedLabel='其中共享 DMA · 记录 / 字节';
		const sharedRow=div('ei-row',[E('span',{},sharedLabel),field('sharedRx')]);
		sharedRow.hidden=true;
		labels.sharedRx='TLS 1.3 · 下载 · '+sharedLabel;
		const download=tlsMetrics('TLS 1.3 · 下载','tls_rx_','tlsRxDelta','硬件解密字节');
		download.append(sharedRow);
		const diagnostics=div('ei-diagnostics',[
			tlsMetrics('TLS 1.3 · 上传','tls_','tlsDelta','硬件加密字节'),
			download,
			metrics('硬件与回退',[
				['加密成功','enc'],['解密成功','dec'],['自动回退','fallback'],
				['DMA 超时','dma_timeouts'],['RX 队列满','rx_queue_full']
			]), xfrm
		]);
		labels.sessions='系统 kTLS 会话累计 · TX / RX';
		const sessions=div('ei-row ei-sessions',[E('span',{},labels.sessions),field('sessions')]);
		const diagnosticNote=E('p',{role:'status'});
		const diagnosticFoot=div('ei-diagnostic-foot',[sessions,diagnosticNote]);
		const xfrmNote=E('span',{},'IPsec 为当前 SA 的主机计数，重建后重计。');
		function showDiagnostics(reason,hasSessions=false) {
			diagnostics.hidden=!!reason;
			sessions.hidden=!!reason || !hasSessions;
			diagnosticNote.textContent=reason || '';
			diagnosticNote.hidden=!reason;
			diagnosticFoot.hidden=!reason && !hasSessions;
			xfrmNote.hidden=!!reason || xfrm.hidden;
		}
		let txSelected=false, visionSelected=false;
		const visionMode=E('select',{'aria-label':'PassWall · Vision 外层 TLS'},Object.entries(visionLabels).map(([value,name])=>E('option',{value},name)));
		const txMode=E('select',{'aria-label':'PassWall · Trojan 加速'},Object.entries(txLabels).map(([value,name])=>E('option',{value},name)));
		txMode.selectedIndex=-1;
		const txApply=E('button',{type:'button',disabled:true,'aria-label':'应用 sing-box 策略'},'应用策略');
		const graph = div('ei-graph');
		const ns='http://www.w3.org/2000/svg', svg=document.createElementNS(ns,'svg');
		svg.setAttribute('viewBox','0 0 600 150');
		svg.setAttribute('preserveAspectRatio','none');
		const ticks=Array.from({length:6},()=>E('small'));
		const windowLabel=E('small',{},'最近 1 分钟');
		const scale=div('ei-scale',ticks);
		const curves=['ei-enc','ei-dec'].map(cls=>{
			const area=document.createElementNS(ns,'path');
			area.setAttribute('class',cls+' ei-area');
			svg.append(area);
			const path=document.createElementNS(ns,'path');
			path.setAttribute('class',cls);
			path.setAttribute('vector-effect','non-scaling-stroke');
			svg.append(path);
			return {path,area};
		});
		const closeTips=[];
		const info = (id, label, text, state=[])=>{
			const tip=E('span',{id,'class':'ei-tip',role:'tooltip',hidden:''},
				state.length ? [...state,E('span',{'class':'ei-explain'},text)] : text);
			const trigger=E('button',{type:'button','class':'ei-info-button','aria-label':label,
				'aria-describedby':id,'aria-expanded':'false'},'ⓘ');
			const wrap=E('span',{'class':'ei-info'},[trigger,tip]);
			const native=typeof tip.showPopover==='function';
			if (native) tip.setAttribute('popover','manual');
			let pinned=false, open=false, leave;
			function place() {
				if (!native || !open) return;
				const r=trigger.getBoundingClientRect();
				// Keep the selector below its help button clear when there is room above.
				const above=r.top-14, below=window.innerHeight-r.bottom-14;
				const up=above>=tip.scrollHeight+2 || above>below;
				tip.style.maxHeight=Math.max(0,up?above:below)+'px';
				const w=tip.offsetWidth, h=tip.offsetHeight;
				const left=Math.min(r.right-w,document.documentElement.clientWidth-w-8);
				tip.style.left=Math.max(8,left)+'px';
				tip.style.top=Math.max(8,up?r.top-h-6:r.bottom+6)+'px';
			}
			function outside(e) { if (!wrap.contains(e.target)) close(); }
			function escape(e) { if (e.key==='Escape') close(); }
			function show() {
				if (open) return;
				for (const other of closeTips) if (other!==close) other();
				open=true; tip.hidden=false;
				if (native) tip.showPopover();
				trigger.setAttribute('aria-expanded','true');
				place();
				document.addEventListener('pointerdown',outside,true);
				document.addEventListener('keydown',escape);
				window.addEventListener('scroll',place,true);
				window.addEventListener('resize',place);
			}
			function close() {
				clearTimeout(leave);
				pinned=false;
				if (!open) return;
				open=false;
				if (native && tip.matches(':popover-open')) tip.hidePopover();
				tip.hidden=true;
				trigger.setAttribute('aria-expanded','false');
				document.removeEventListener('pointerdown',outside,true);
				document.removeEventListener('keydown',escape);
				window.removeEventListener('scroll',place,true);
				window.removeEventListener('resize',place);
			}
			function enter(e) { if (e.pointerType==='mouse') { clearTimeout(leave); show(); } }
			function exit(e) { if (e.pointerType==='mouse' && !pinned) leave=setTimeout(close,160); }
			for (const node of [trigger,tip]) {
				node.addEventListener('pointerenter',enter);
				node.addEventListener('pointerleave',exit);
			}
			trigger.addEventListener('click',()=>{ if (pinned) close(); else { clearTimeout(leave); pinned=true; show(); } });
			trigger.addEventListener('focus',()=>{ if (trigger.matches(':focus-visible')) show(); });
			trigger.addEventListener('blur',()=>{ if (!wrap.matches(':hover')) close(); });
			closeTips.push(close);
			return wrap;
		};
		const diagnosticHelp=info('ei-diagnostic-info','关于诊断详情',[
			'增量取相邻两次采样之差。kTLS 可由软件处理。各组计数不可相加，— 表示缺测。',xfrmNote
		]);
		// A tap on the help button must not toggle the enclosing disclosure.
		diagnosticHelp.addEventListener('click',e=>e.preventDefault());
		const inspect = E('button',{type:'button','class':'ei-inspect','aria-label':'检查 sing-box 核心'},'检查核心');
		const inspected = E('p',{role:'status'});
		const support=(n,total)=>n===total?'支持':n===0?'未检出':('部分支持 '+n+'/'+total);
		const coreSource=r=>r.mixed===true?'运行与安装文件不同':r.source==='running'?'运行中':'已安装';
		const features = {tcp:'TCP 双向',ws:'WS 接收',grpc:'gRPC Lite 接收'};
		const marks = {};
		const results = div('ei-core-results',Object.entries(features).map(([key,title])=>
			div('ei-core-line',[E('span',{},title),marks[key]=E('b',{},'—')])));
		let coreRequest=0, lastCheck='';
		function cancelCheck() {
			cores.forEach(c=>c.cancel());
			coreRequest++;
			if (inspect.disabled) {
				inspect.disabled=false;
				inspect.textContent='检查核心';
				if (!lastCheck) inspected.textContent='检查已中断，请重试';
			}
		}
		// Check only on request, including when the saved policy is already
		// selected. The timestamp identifies a snapshot, not a live verdict.
		inspect.onclick=async()=>{
			if (inspect.disabled || document.hidden || !root.isConnected) return;
			const id=++coreRequest;
			inspect.disabled=true;
			inspect.textContent='检查中…';
			for (const mark of Object.values(marks)) mark.className='';
			inspected.textContent='检查中…'+(lastCheck?' 上次快照 · '+lastCheck:'');
			ui.showModal('PassWall · sing-box 核心',[
				inspected, results,
				E('p',{},'仅检查核心支持。诊断数据为全机统计。'),
				div('right',[E('button',{'class':'btn',type:'button',click:()=>{
					cancelCheck();
					ui.hideModal();
					inspect.focus();
				}},'关闭')])
			],'ei-core-dialog');
			const errors={absent:'未找到 sing-box',busy:'检查正在进行，请稍后重试',
				limit:'检查超出资源限制',changed:'核心已变化，请重新检查',
				timeout:'检查超时，请重试',unavailable:'无法读取核心文件'};
			let error='检查失败，请重试';
			try {
				const r=await bounded(inspectCore(),4000);
				if (id!==coreRequest || document.hidden || !root.isConnected) return;
				if (r?.ok!==true) {
					if (known(errors,r?.error)) error=errors[r.error];
					return;
				}
				if (!['running','installed'].includes(r.source) || !Number.isInteger(r.total) ||
					r.total<1 || r.total>4 || !Object.keys(features).every(k=>
						Number.isInteger(r.hits?.[k]) && r.hits[k]>=0 && r.hits[k]<=r.total)) return;
				const paired=r.hits.tcp_duplex;
				if (paired!==undefined && (!Number.isInteger(paired) || paired<0 || paired>r.hits.tcp)) return;
				for (const key of Object.keys(features)) {
					const n=key==='tcp'?paired:r.hits[key], mark=marks[key];
					if (key==='tcp' && (n===undefined || (n===0 && r.hits.tcp===r.total))) {
						mark.textContent=n===undefined?'未核实':'仅发送';
						mark.className='ei-missing';
						continue;
					}
					mark.textContent=support(n,r.total);
					mark.className=n===r.total?'ei-found':'ei-missing';
				}
				const source=coreSource(r);
				const vision=Number.isInteger(r.vision) && r.vision>=0 && r.vision<=r.total?' · Vision '+support(r.vision,r.total):'';
				lastCheck=source+vision+' · '+stamp();
				inspected.textContent=lastCheck;
				error='';
			} catch (_) {
				// Old rpcd versions have no core method. Never infer absence.
			} finally {
				if (id===coreRequest) {
					if (error) {
						inspected.textContent=error+(lastCheck?'。上次快照 · '+lastCheck:'');
						for (const mark of Object.values(marks)) {
							mark.className='';
							if (!lastCheck) mark.textContent='—';
						}
					}
					inspect.disabled=false;
					inspect.textContent='检查核心';
				}
			}
		};
		function coreHead(key,name,help,status) {
			const mark=E('span',{'class':'ei-mark ei-'+key,'aria-hidden':'true'});
			return div('ei-title ei-core-head',[mark,E('b',{},name),help,status]);
		}
		function tag(node,text,on) {
			node.textContent=text;
			node.className='ei-pill'+(on?' ei-on':'');
		}
		function corePanel(key, name, app, check, set) {
			const local={};
			const field=(id,tag)=>local[id]=cells[key+'_'+id]=E(tag,{},'—');
			let miSelected=false, miRequest=0;
			const miSelect=name=>E('select',{'aria-label':app+' · '+name},Object.entries(miLabels).map(([value,title])=>E('option',{value},title)));
			const miTrojan=miSelect('Trojan'), miVision=miSelect('Vision');
			const miValue=()=>miTrojan.value+' '+miVision.value;
			const miApply=E('button',{type:'button',disabled:true,'aria-label':'应用 '+name+' 策略'},'应用策略');
			const miCheck=E('button',{type:'button','class':'ei-inspect','aria-label':'检查 '+name+' 核心'},'检查核心');
			const summary=E('p',{role:'status'});
			const compatibility=E('b',{},'—');
			const coreMarks=Object.fromEntries(['TCP 双向','Vision 双向','WS 接收','gRPC 接收'].map(label=>[label,E('b',{},'—')]));
			const coreResults=div('ei-core-results',[
				div('ei-core-line',[E('span',{},'核心支持'),compatibility]),
				...Object.entries(coreMarks).map(([label,mark])=>div('ei-core-line',[E('span',{},label),mark]))
			]);
			miCheck.onclick=async()=>{
				if (miCheck.disabled || document.hidden || !root.isConnected) return;
				const id=++miRequest;
				miCheck.disabled=true;
				miCheck.textContent='检查中…';
				summary.textContent='检查中…';
				compatibility.textContent='—';
				compatibility.className='';
				for (const mark of Object.values(coreMarks)) {
					mark.textContent='—';
					mark.className='';
				}
				ui.showModal((key==='xray'?'PassWall':app)+' · '+name+' 核心',[
					summary,coreResults,
					E('p',{},'仅检查核心支持。诊断数据为全机统计。'),
					div('right',[E('button',{'class':'btn',type:'button',click:()=>{
						cancel();
						ui.hideModal();
						miCheck.focus();
					}},'关闭')])
				],'ei-core-dialog');
				try {
					const r=await bounded(check(),4000);
					if (id!==miRequest || document.hidden || !root.isConnected) return;
					if (r?.ok===true && ['running','installed'].includes(r.source) && Number.isInteger(r.total) &&
					    r.total>0 && r.total<=4 && Number.isInteger(r.matched) && r.matched>=0 && r.matched<=r.total) {
						summary.textContent=coreSource(r)+' · '+stamp();
						compatibility.textContent=support(r.matched,r.total);
						compatibility.className=r.matched===r.total?'ei-found':'ei-missing';
						// The backend exposes an aggregate marker, not separate
						// per-protocol counts. Do not infer partial support.
						for (const mark of Object.values(coreMarks)) {
							mark.textContent=r.matched===r.total?'支持':r.matched===0?'未检出':'未独立核实';
							mark.className=r.matched===r.total?'ei-found':'ei-missing';
						}
					} else summary.textContent=r?.error==='absent'?'未找到 '+name+' 核心':'检查未完成，请重试';
				} catch (_) { if (id===miRequest) summary.textContent='核心检查失败'; }
				finally {
					if (id===miRequest) {
						miCheck.disabled=false;
						miCheck.textContent='检查核心';
					}
				}
			};
			miTrojan.onchange=miVision.onchange=()=>{ miSelected=true; controls(); };
			miApply.onclick=async()=>{
				if (miApply.disabled || busy) return;
				busy=true; generation++; controls();
				try {
					const result=await set(miValue());
					if (!result.ok) throw new Error(messages[result.error]||app+' 策略切换失败');
					miSelected=false;
				} catch(e) { ui.addNotification(null,E('p',{},e.message),'error'); }
				finally { await readback(); }
			};
			function update(s) {
				if (!miSelected) [miTrojan.value,miVision.value]=miValid(s[key+'_mode'])?s[key+'_mode'].split(' '):['',''];
				const active=miValid(s[key+'_mode']) && s[key+'_mode']!=='off off';
				tag(local.miBadge,!miValid(s[key+'_mode'])?'未知':active?'策略开启':'未启用',active);
				local.miState.textContent='当前 · '+miLabel(s[key+'_mode'])+'\n已保存 · '+miLabel(s[key+'_saved']);
			}
			function enable(vrx,hw) {
				const miReady=miValue()==='off off' || (vrx && (!miValue().includes('both') || hw));
				miTrojan.disabled=miVision.disabled=busy || retrying || !writable || !miValid(current?.[key+'_mode']);
				miApply.disabled=miTrojan.disabled || !miValid(miValue()) || !miReady ||
					(!miSelected && miValue()===current?.[key+'_mode'] && miValue()===current?.[key+'_saved']);
				local.miHint.textContent=miValid(current?.[key+'_mode']) && !miReady?'请检查硬件模式和 kTLS。':'';
			}
			function cancel() {
				miRequest++;
				if (miCheck.disabled) summary.textContent='检查已中断，请重试';
				miCheck.disabled=false;
				miCheck.textContent='检查核心';
			}
			const help=info('ei-'+key,'关于 '+name+' 加速','Trojan 与 Vision 一起应用，仅新连接生效。TCP / Vision 双向，WS / gRPC 仅接收。',[field('miState','small')]);
			const card=div('ei-group',[
				coreHead(key,name,help,field('miBadge','span')),
				div('ei-protocol',[E('span',{},'Trojan'),miTrojan,miCheck]),
				div('ei-protocol',[E('span',{},'Vision'),miVision,miApply]),
				E('p',{role:'status'},field('miHint','small'))
			]);
			return {card,update,enable,cancel};
		}
		const xray=corePanel('xray','Xray','Xray',checkXray,setXray);
		const mihomo=corePanel('mihomo','Mihomo','OpenClash',checkMihomo,setMihomo);
		const cores=[xray,mihomo];
		// Switching applications only changes visibility. Keep both independent
		// selections and their status nodes across polls and core checks.
		const sbHelp=info('ei-singbox','关于 sing-box 加速','仅应用更改的策略。Trojan 和 Vision 分别保存，仅新连接生效。');
		const passwall=div('ei-app-panel',[
			div('ei-group',[
				coreHead('singbox','sing-box',sbHelp,field('sbBadge','span')),
				div('ei-protocol',[
					div('ei-title',[E('span',{},'Trojan'),info('ei-trojan','关于 Trojan 加速','TLS 1.3 · AES-GCM。TCP 双向，WS / gRPC Lite 仅接收。仅新连接生效。',[field('policy','small'),field('savedPolicy','small')])]),
					txMode,inspect
				]),
				div('ei-protocol',[
					div('ei-title',[E('span',{},'Vision'),info('ei-vision','关于 Vision 加速','仅加速外层 TLS。直通流量保留内层加密。',[field('visionState','small')])]),
					visionMode,txApply
				]),
				E('p',{role:'status'},field('hint','small')),
				E('p',{role:'status'},field('visionHint','small'))
			]),
			xray.card
		]);
		// This is the protocol scope, independent of the installed core check.
		const scope=div('ei-group ei-scope',[
			div('ei-title ei-core-head',[E('b',{},'策略范围'),info('ei-scope','关于策略范围','仅说明适用方向。当前版本支持情况请检查核心。')]),
			div('ei-scope-list',Object.entries(miKinds).map(([k,name])=>div('ei-row',[
				E('span',{},name),E('small',{},k==='tcp'?'双向':k==='vision'?'外层双向':'仅接收')
			])))
		]);
		const openclash=div('ei-app-panel',[mihomo.card,scope]);
		const panels=[passwall,openclash];
		const apps=['PassWall','OpenClash'].map((name,index)=>{
			const button=E('button',{type:'button','aria-pressed':String(index===0)},name);
			button.onclick=()=>{
				if (!panels[index].hidden) return;
				closeTips.forEach(close=>close());
				panels.forEach((panel,i)=>{
					panel.hidden=index!==i;
					apps[i].setAttribute('aria-pressed',String(index===i));
				});
			};
			return button;
		});
		openclash.hidden=true;
		const root = E('section',{'class':'ei-page','aria-label':'EIP-197'},[
			E('link',{rel:'stylesheet',href:L.resource('view/mtk/eip197.css')+'?v=1.0-r41'}),
			div('ei-overview',[
				div('ei-id',[E('span',{'class':'ei-chip','aria-hidden':'true'}),div('',[E('h2',{},'EIP-197'),E('small',{},'MT7988 · AES-GCM')])]),
				div('ei-head-state',[field('updated','small'),field('actual','span'),info('ei-about','关于 EIP-197','就绪表示自检通过。速率需两次采样，不含 IPsec。')])
			]),
			div('ei-monitor',[
				div('ei-card ei-speed',[
					div('ei-row ei-card-head',[div('ei-title',[E('h3',{},'硬件吞吐 · 全机'),
						info('ei-rates-info','吞吐统计与接收时间','共享计数，无法归属到单个应用。',[field('fresh','small')])]),
						div('ei-title ei-window',[field('peak','small'),windowLabel])]),
					div('ei-rates',[div('',[E('span',{},'加密'),field('encrypt')]),div('',[E('span',{},'解密'),field('decrypt')])]),
					graph,div('ei-row ei-axis',['60 秒前','45 秒前','30 秒前','15 秒前','现在'].map(t=>E('small',{},t))),
					snapshot
				]),
				div('ei-card ei-top',[
					div('ei-title ei-card-head',[E('h3',{},'加速模式'),
						info('ei-mode-info','驱动与已保存模式','当前模式来自驱动回读。',[field('applied','small'),field('savedMode','small'),note])]),
					div('ei-controls',[mode,apply])
				])
			]),
			div('ei-card ei-settings',[
				div('ei-row ei-app-head',[
					E('h3',{},'应用加速'),
					E('div',{'class':'ei-app-switch',role:'group','aria-label':'选择加速应用'},apps)
				]),
				...panels
			]),
			E('details',{'class':'ei-card ei-details'},[
				E('summary',{},[
					E('span',{'class':'ei-title'},[E('span',{},'诊断详情'),diagnosticHelp]),
					E('small',{},'全机统计')
				]),
				diagnostics,diagnosticFoot
			])
		]);
		function clearRates(reason) {
			cells.encrypt.textContent=cells.decrypt.textContent=cells.peak.textContent='—';
			graph.textContent=reason;
			windowLabel.textContent='最近 1 分钟';
			graph.classList.add('ei-empty');
		}
		function draw(s) {
			const points=measure(s);
			const latest=points[points.length-1];
			cells.encrypt.textContent=rate(latest?.[1]);
			cells.decrypt.textContent=rate(latest?.[2]);
			const plot=ratePlot(points,s.sampled,60000,ticks);
			if (!points.some(Boolean)) {
				clearRates(s.loaded && s.mode && s.state==='ready' && isEpoch(s.epoch) && isCounter(s.tx) && isCounter(s.rx)
					? '等待第二个有效样本' : '暂无硬件数据');
				return null;
			}
			cells.peak.textContent='峰值 '+rate(plot.peak);
			windowLabel.textContent=plot.log?'最近 1 分钟 · 对数刻度':'最近 1 分钟';
			curves.forEach(({path,area},i)=>{
				const {d,fill}=plot.path(i+1);
				area.setAttribute('d',fill);
				path.setAttribute('d',d);
			});
			graph.classList.remove('ei-empty');
			if (graph.firstChild!==svg) graph.replaceChildren(svg,scale);
			return latest ? latest[1]>0 || latest[2]>0 : null;
		}
		function controls() {
			// After fallback the live selection can differ from the next boot.
			// A missing preference alone must not make a control actionable.
			const saved=current?.saved;
			const modeChanged=known(modeLabels,saved?.mode) && mode.value!==saved.mode;
			const kernel=['ktls','eip'].includes(txMode.value);
			const hw=current?.tls_registered==='1' && current.mode==='auto' && current.state==='ready';
			const why=!current?'':kernel && !isCounter(current.tx_sw)?'未检测到 kTLS，请检查 kmod-tls。':
				!txSelected && hw && current.saved?.tx_mode==='eip' && current.tx_mode!=='eip'?
				'请重新选择 EIP-197 优先并应用。':
				txMode.value==='eip' && !hw?
				'请先启用硬件优先。':
				txMode.value==='eip' && current.tls_rx_registered!=='1'?
				'接收加速未就绪。':
				['batch','ktls'].includes(txMode.value)?'direct 转接使用 Go。硬件加速请选择 EIP-197 优先。':
				'';
			cells.hint.textContent=writable ? why : '';
			const vrx=current?.mode==='auto' && current.state==='ready' && current.tls_rx_registered==='1';
			const vready=vrx && (visionMode.value!=='both' || hw);
			cores.forEach(c=>c.enable(vrx,hw));
			visionMode.disabled=busy || retrying || !writable || !known(visionLabels,current?.vision_mode);
			cells.visionHint.textContent=!known(visionLabels,current?.vision_mode)?'':visionMode.value!=='off' && !vready?
				'请检查硬件模式和 kTLS。':'';
			txMode.disabled=busy || retrying || !writable || !current?.tx_mode;
			const invalidTx=txMode.disabled || !known(txLabels,txMode.value) ||
				(kernel && !isCounter(current?.tx_sw)) || (txMode.value==='eip' && !hw);
			const invalidVision=visionMode.disabled || !known(visionLabels,visionMode.value) ||
				(visionMode.value!=='off' && !vready);
			txApply.disabled=(!txSelected && !visionSelected) || (txSelected && invalidTx) || (visionSelected && invalidVision);
			mode.disabled=busy || retrying || !writable || !current || (current.loaded && !current.mode);
			apply.disabled=mode.disabled || (!selected && !modeChanged && mode.value===(current?.mode||'cpu') && !current?.interrupted) ||
				(mode.value==='auto' && !!current?.block) ||
				(mode.value==='auto' && current.loaded && current.state!=='ready');
			apply.textContent=busy?'处理中…':!writable?'只读':current && !current.loaded && mode.value==='auto'?'加载并启用':'应用模式';
		}
		// The slow snapshot and the fast rates have separate lifetimes. Use
		// router monotonic time for deltas, browser monotonic time for expiry.
		let fullStart, rateStart, lastGood, lastSample, fullStamp, readingRate=false, revision=0;
		let mounted=false, rateSource, missedRate=false, retryOnce=false, historyAfter=0;
		const stamp=()=>new Date().toLocaleTimeString('zh-CN',{hour12:false});
		const rateText=when=>'速率接收 '+when+'　加密 / 解密 '+cells.encrypt.textContent+' / '+cells.decrypt.textContent;
		function showSnapshot() {
			if (!lastGood) return;
			remember.textContent='上次有效快照 · '+lastGood.when+'（历史）';
			previous.textContent=[lastGood.text,lastGood.rate].filter(Boolean).join('\n');
			snapshot.hidden=false;
		}
		async function bounded(call,limit) {
			let timer;
			try {
				return await Promise.race([call,new Promise((_,reject)=>{
					timer=setTimeout(()=>reject(new Error('timeout')),limit);
				})]);
			} finally { clearTimeout(timer); }
		}
		function badge(s,activity) {
			const [label,tone,detail]=runtime(s,activity);
			cells.actual.textContent=label;
			cells.actual.className='ei-pill'+(tone?' ei-'+tone:'');
			note.textContent=detail;
		}
		function record(s) {
			const when=stamp();
			fullStamp=when;
			cells.updated.textContent='更新于 '+when;
			cells.fresh.textContent='状态接收 '+when;
			snapshot.hidden=true;
			if (s.loaded && (!isEpoch(s.epoch) || s.state==='unknown')) {
				if (lastGood && isEpoch(s.epoch) && lastGood.epoch!==s.epoch) lastGood=null;
				showSnapshot();
				return;
			}
			// Only retain the last full reply in this view, never in storage.
			const summary=[cells.actual.textContent,cells.applied.textContent,cells.savedMode.textContent,
				'PassWall · Trojan　'+cells.policy.textContent+'　'+cells.savedPolicy.textContent,
				'PassWall · Vision　'+cells.visionState.textContent,
				'PassWall · Xray　'+cells.xray_miState.textContent,'OpenClash · Trojan / Vision　'+cells.mihomo_miState.textContent];
			for (const key of Object.keys(labels))
				if (!diagnostics.hidden && !(key==='sessions' && sessions.hidden) && cells[key].textContent!=='—')
					summary.push(labels[key]+'　'+cells[key].textContent);
			lastGood={epoch:s.epoch,when,text:summary.filter(Boolean).join('\n'),
				rate:cells.encrypt.textContent==='—'?null:rateText(when)};
		}
		// A lost transport reply does not invalidate a still-fresh driver epoch.
		// Never renew its timestamps or enable writes before a full readback.
		function interrupted(reason) {
			checkAge();
			if (!current) {
				if (!rateSource) failed(reason);
				return;
			}
			// Borrow a fast tick for diagnostics only when both reads failed.
			if (!retrying) retryOnce=missedRate || !rateSource;
			retrying=true;
			cells.actual.textContent='正在重试';
			cells.actual.className='ei-pill ei-warn';
			cells.fresh.textContent=reason+' · 状态接收 '+fullStamp;
			note.textContent='诊断状态正在重试，策略操作已暂停。';
			controls();
		}
		function failed(reason,expired=false) {
			// Only a timeout can retain the last verified rate scope. Invalid
			// replies, changes of driver or mode and failed writes invalidate it.
			const keep=expired && rateSource;
			retrying=retryOnce=false;
			current=null;
			if (!keep) {
				rateSource=null;
				missedRate=false;
				revision++;
				measure({});
			}
			for (const [key,cell] of Object.entries(cells)) {
				if (keep && ['encrypt','decrypt','peak','updated'].includes(key)) continue;
				cell.textContent='—';
			}
			for (const node of [cells.sbBadge,cells.xray_miBadge,cells.mihomo_miBadge]) tag(node,'未知',false);
			cells.actual.textContent=keep?'诊断重试中':'读取失败';
			cells.actual.className='ei-pill ei-warn';
			cells.fresh.textContent=reason;
			if (!keep) clearRates('当前速率缺测');
			showDiagnostics('诊断数据暂不可用，等待刷新。');
			note.textContent='状态不可用，稍后自动重试。';
			showSnapshot();
			controls();
		}
		function rateMissing(reason) {
			showSnapshot();
			clearRates('速率暂缺');
			if (current && !retrying) badge(current,null);
			else cells.updated.textContent='—';
			cells.fresh.textContent=reason+' · 状态接收 '+fullStamp;
		}
		function checkAge() {
			if (busy) return;
			const now=performance.now();
			if ((current || rateSource) && (now<fullStart || now<rateStart)) return failed('本机时钟已变化');
			if (current && now-fullStart>=10000) failed('诊断状态已过期',true);
			if (rateSource && now-rateStart>=3000)
				rateMissing('速率已过期，等待新样本');
		}
		async function live() {
			if (!mounted) return;
			if (!root.isConnected) return detach();
			if (document.hidden || busy) return;
			checkAge();
			// Retry once early, then leave subsequent retries to the full poll.
			// Never run a slow diagnostic request on every one-second tick.
			if (retryOnce && !reading && (missedRate || !rateSource)) {
				retryOnce=false;
				return refresh();
			}
			const s=rateSource, id=generation, rev=revision;
			if (readingRate || !s) return;
			const start=performance.now();
			readingRate=true;
			try {
				let d;
				try { d=await bounded(getRate(),1800); }
				catch (_) {
					if (!busy && id===generation && rev===revision && s===rateSource && root.isConnected && !document.hidden) {
						missedRate=true;
						checkAge();
					}
					return;
				}
				if (busy || id!==generation || rev!==revision || !root.isConnected || document.hidden || s!==rateSource) return;
				const elapsed=performance.now()-start;
				if (elapsed<0 || elapsed>=1800 || !d || !isTime(d.sampled) ||
				    !isCounter(d.tx) || !isCounter(d.rx) || !isCounter(d.pending))
					return rateMissing('速率刷新失败，等待新样本');
				if (d.epoch!==s.epoch || d.mode!==s.mode)
					return failed('驱动代次或模式已变化，等待状态回读');
				checkAge();
				if (s!==rateSource) return;
				if (d.sampled<s.sampled) return rateMissing('采样时间倒退');
				if (d.sampled===s.sampled) {
					if (d.tx!==s.tx || d.rx!==s.rx) rateMissing('同一采样时间的计数不一致');
					return;
				}
				// A regular sample can beat the one-shot first-paint poll.
				clearTimeout(warm);
				missedRate=retryOnce=false;
				s.sampled=d.sampled;
				lastSample={epoch:s.epoch,sampled:d.sampled};
				s.tx=d.tx; s.rx=d.rx; s.pending=d.pending;
				rateStart=start;
				const activity=draw(s);
				if (current && !retrying) badge(s,activity);
				const when=stamp();
				cells.updated.textContent=(current && !retrying?'更新于 ':'速率更新于 ')+when;
				if (current && !retrying) {
					if (lastGood && cells.encrypt.textContent!=='—') lastGood.rate=rateText(when);
					snapshot.hidden=true;
				}
				cells.fresh.textContent='速率接收 '+when+' · 状态接收 '+fullStamp;
			} finally { readingRate=false; }
		}
		function update(s,start,prior) {
			if (s?.ok!==true || typeof s.loaded!=='boolean' || !isTime(s.sampled) ||
			    (s.sample_age_ms!==undefined && (!isTime(s.sample_age_ms) || s.sample_age_ms>=4000)))
				return failed(s?.error==='changed'?'驱动代次变化，等待重新采样':'未取得有效状态');
			const driver=s.loaded && isEpoch(s.epoch);
			// A lightweight sample can finish while diagnostics are in flight.
			// Only merge across the same ready driver and policy. Keep the
			// original diagnostic timestamp for TLS deltas and freshness.
			const diagnosticsSample=s;
			const fast=rateSource;
			const newer=driver && fast && lastSample!==prior && s.epoch===fast.epoch &&
				s.state==='ready' && s.mode===fast.mode &&
				s.sampled<=fast.sampled && (prior?.epoch!==s.epoch || s.sampled>=prior.sampled) &&
				isCounter(s.tx) && isCounter(s.rx) && isCounter(fast.tx) && isCounter(fast.rx) &&
				BigInt(s.tx)<=BigInt(fast.tx) && BigInt(s.rx)<=BigInt(fast.rx) &&
				(s.sampled<fast.sampled || (s.tx===fast.tx && s.rx===fast.rx));
			if (newer) {
				// A duplicate diagnosis must neither renew write access nor erase
				// an independent, newer rate received while it was in flight.
				if (prior?.epoch===s.epoch && prior.sampled===s.sampled) return checkAge();
				s={...s,sampled:fast.sampled,tx:fast.tx,rx:fast.rx,pending:fast.pending,history:null};
			} else if (driver && lastSample?.epoch===s.epoch && s.sampled<=lastSample.sampled) {
				if (current && s.sampled===current.sampled && s.mode===current.mode &&
				    s.state===current.state && s.tx===current.tx && s.rx===current.rx)
					return checkAge();
				return failed('采样时间未推进，等待重新采样');
			}
			if (driver) lastSample={epoch:s.epoch,sampled:s.sampled};
			const state=!s.loaded?'idle':
				driver && s.state!=='idle' && known(states,s.state)?s.state:'unknown';
			s={...s,state,mode:driver && known(modeLabels,s.mode)?s.mode:null,
				tx_mode:known(txLabels,s.tx_mode)?s.tx_mode:null};
			if (!driver) s.tls_registered=null;
			const saved=s.saved;
			const savedMode=known(modeLabels,saved?.mode)?modeLabels[saved.mode]:'—';
			const savedPolicy=known(txLabels,saved?.tx_mode)?txLabels[saved.tx_mode]:'—';
			retrying=retryOnce=missedRate=false;
			fullStart=Math.min(start,performance.now()-(s.sample_age_ms||0));
			if (!newer) rateStart=fullStart;
			s.tlsSampled=diagnosticsSample.sampled;
			cells.tlsDelta.textContent=tlsCompletions(current,diagnosticsSample,'tls_');
			cells.tlsRxDelta.textContent=tlsCompletions(current,diagnosticsSample,'tls_rx_');
			current=s;
			rateSource=driver && s.state==='ready' && s.mode ? s : null;
			cores.forEach(c=>c.update(s));
			tag(cells.sbBadge,s.core_present===true?'运行中':s.core_present===false?'未运行':'未知',s.core_present===true);
			if (!visionSelected) visionMode.value=known(visionLabels,s.vision_mode)?s.vision_mode:'';
			const label=v=>known(visionLabels,v)?visionLabels[v]:'—';
			cells.visionState.textContent='当前 · '+label(s.vision_mode)+'　已保存 · '+label(s.vision_saved);
			if (!txSelected) txMode.value=s.tx_mode||'';
			cells.policy.textContent=s.policy_valid===true && s.tx_mode?'策略文件 · '+txLabels[s.tx_mode]:
				s.policy_valid===false?'未读到有效策略':'策略文件 · —';
			cells.savedPolicy.textContent='已保存 · '+savedPolicy+'　'+(s.core_present===true?
				'运行中':s.core_present===false?'未运行':'状态未知');
			cells.savedMode.textContent='已保存 · '+savedMode;
			cells.sessions.textContent=count(s.tx_sw)+' / '+count(s.rx_sw);
			if (!selected) mode.value=s.loaded?(s.mode||''):'cpu';
			cells.actual.setAttribute('role','status');
			badge(s,draw(s));
			delete s.history;
			cells.applied.textContent=s.mode?'当前 · '+modeLabels[s.mode]:s.loaded?'当前 · —':'驱动未加载';
			for (const key of ['tls_registered','tls_rx_registered'])
				cells[key].textContent=!driver?'—':s[key]==='1'?'已注册':s[key]==='0'?'未注册':'—';
			for (const key of diagnosticCounts)
				cells[key].textContent=driver?count(s[key]):'—';
			sharedRow.hidden=!(driver && isCounter(s.shared_rx_records) && isCounter(s.shared_rx_bytes));
			cells.sharedRx.textContent=sharedRow.hidden?'—':count(s.shared_rx_records)+' / '+count(s.shared_rx_bytes);
			const hasXfrm=renderXfrm(driver?s:null);
			showDiagnostics(!s.loaded?'驱动未加载，暂无硬件诊断数据。':
				!driver?'无法确认驱动代次，等待重新采样。':
				hasXfrm || diagnosticCounts.some(key=>isCounter(s[key]))?'':'暂未读到硬件计数。',
				isCounter(s.tx_sw) || isCounter(s.rx_sw));
			controls();
			record(s);
			checkAge();
		}
		async function refresh(afterWrite=false) {
			if (busy || reading || document.hidden || (mounted && !root.isConnected)) return;
			clearTimeout(warm);
			reading=true;
			const prior=lastSample;
			const id=generation, rev=revision, start=performance.now();
			const unavailable=afterWrite ? failed : interrupted;
			try {
				const gap=!current || start-fullStart>=10000;
				// A failed history read must not prevent a current-only recovery.
				const history=start>=historyAfter && (gap || graph.classList.contains('ei-empty'));
				if (history) historyAfter=start+30000;
				const s=await bounded(getStatus(history),4000);
				if (mounted && !root.isConnected) return detach();
				if (id!==generation || rev!==revision || document.hidden) return;
				const elapsed=performance.now()-start;
				if (elapsed<0 || elapsed>=4000 || (s?.ok===true && isTime(s.sample_age_ms) && s.sample_age_ms>=4000))
					unavailable('状态响应超时');
				else update(s,start,prior);
			}
			catch (_) { if (id===generation && rev===revision && !document.hidden && (!mounted || root.isConnected)) unavailable('状态刷新失败'); }
			finally { if (id===generation) reading=false; }
		}
		function readback() {
			// A hidden tab can skip refresh() or discard its reply. Only a
			// fresh full snapshot may re-enable writes and the rate scope.
			busy=reading=false;
			retrying=true;
			retryOnce=missedRate=false;
			rateSource=null;
			clearRates('等待策略回读');
			cells.actual.textContent='等待回读';
			cells.actual.className='ei-pill ei-warn';
			controls();
			return refresh(true);
		}
		async function save(load) {
			if (apply.disabled || busy || !current || (load && current.loaded)) return;
			busy=true; generation++; controls();
			try {
				const r=await applyMode(mode.value,load);
				if(!r.ok) throw new Error(messages[r.error]||'切换失败，请检查系统日志');
				selected=false;
			} catch(e) { ui.addNotification(null,E('p',{},e.message),'error'); }
			finally { await readback(); }
		}
		visionMode.onchange=()=>{ visionSelected=true; controls(); };
		txMode.onchange=()=>{ txSelected=true; controls(); };
		txApply.onclick=async()=>{
			if (txApply.disabled || busy) return;
			// The two existing RPCs commit separately. Keep an unapplied
			// selection on failure and always read back both actual policies.
			const tx=txSelected?txMode.value:null, vision=visionSelected?visionMode.value:null;
			let savedTx=false;
			busy=true; generation++; controls();
			try {
				if (tx) {
					const result=await setTx(tx);
					if (!result.ok) throw new Error(messages[result.error]||'Trojan 策略切换失败');
					txSelected=false;
					savedTx=true;
					if (Array.isArray(result.missing_rx)) {
						const names=['tcp','ws','grpc'].filter(k=>result.missing_rx.includes(k)).map(k=>({tcp:'TCP',ws:'WS',grpc:'gRPC Lite'})[k]);
						if (names.length) ui.addNotification(null,E('p',{},'已应用。'+names.join('、')+' 接收加速未检出。'),'warning');
					}
				}
				if (vision) {
					const result=await setVision(vision);
					if (!result.ok) throw new Error(result.error==='core'?'请检查 sing-box 是否支持 Vision 加速。':
						messages[result.error]||'Vision 策略切换失败');
					visionSelected=false;
				}
			} catch(e) {
				ui.addNotification(null,E('p',{},(savedTx?'Trojan 已保存。':'')+e.message),'error');
			} finally { await readback(); }
		};
		mode.onchange=()=>{ selected=true;controls(); };
		apply.onclick=()=>{
			if (!current || apply.disabled) return;
			if (current.loaded || mode.value==='cpu') return save(false);
			ui.showModal('首次加载 EIP-197',[
				E('p',{},'将按需加载 PCE 和共享网络驱动并执行硬件自检。存在网络中断或内核无响应风险，请确保可以通过串口或断电恢复。启用后将在重启和保留配置升级时自动加载并自检。'),
				div('right',[E('button',{'class':'btn',click:()=>ui.hideModal()},'取消'),' ',
					E('button',{'class':'btn cbi-button-action',click:()=>{ui.hideModal();save(true);}},'确认加载')])
			]);
		};
		controls();
		function detach() {
			cancelCheck();
			generation++;
			clearTimeout(warm);
			for (const close of closeTips) close();
			poll.remove?.(live);
			poll.remove?.(full);
			document.removeEventListener('visibilitychange',resume);
			root.ownerDocument?.defaultView?.removeEventListener('pageshow',resume);
			root.ownerDocument?.defaultView?.removeEventListener('online',resume);
		}
		function full() {
			if (!mounted) return;
			if (!root.isConnected) return detach();
			if (!document.hidden) return refresh();
		}
		function resume(event) {
			if (event?.type==='pageshow' && !event.persisted) return;
			if (!root.isConnected) return detach();
			generation++;
			reading=false;
			if (document.hidden) {
				cancelCheck();
				if (current) current.tlsSampled=null;
				cells.tlsDelta.textContent=cells.tlsRxDelta.textContent='—';
				clearTimeout(warm);
				return;
			}
			checkAge();
			if (rateSource) rateMissing('重新获取速率');
			if (poll.active()) refresh();
		}
		let warm;
		return refresh().then(()=>{
			// LuCI can run the first poll inside add(), before render() returns the root.
			poll.add(live,1);
			poll.add(full,3);
			mounted=true;
			document.addEventListener('visibilitychange',resume);
			root.ownerDocument?.defaultView?.addEventListener('pageshow',resume);
			root.ownerDocument?.defaultView?.addEventListener('online',resume);
			if (current?.loaded && current.state==='ready' && current.mode && graph.classList.contains('ei-empty'))
				warm=setTimeout(full,800);
			return root;
		});
	}
});
