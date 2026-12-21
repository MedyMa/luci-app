'use strict';
'require view';
'require rpc';
'require poll';
'require ui';

const getRate = rpc.declare({ object:'luci.eip197.rates', method:'read', reject:true, nobatch:true });
const getStatus = rpc.declare({ object:'luci.eip197', method:'status', params:['history'], reject:true, nobatch:true });
const applyMode = rpc.declare({ object:'luci.eip197', method:'apply', params:['mode','load'], reject:true, nobatch:true });
const setTx = rpc.declare({ object:'luci.eip197', method:'tx', params:['mode'], reject:true, nobatch:true });
const txLabels = {native:'Go 原生',batch:'Go 批量发送',ktls:'kTLS TX',eip:'kTLS TX · EIP-197 优先'};
const messages = {
	core:'无法确认 sing-box 支持 MTK 发送策略。请检查运行中的核心，或选择 Go 原生。',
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
const isCounter = v=>typeof v==='string' && /^\d{1,19}$/.test(v);
const isTime = v=>Number.isSafeInteger(v) && v>=0;

function runtime(s, activity) {
	// Driver health, applied policy and observed work are independent.
	if (!s.loaded) return ['未加载','',messages[s.block]||(s.interrupted?'上次加载中断，已暂停自动加载。请重新选择模式并应用。':'')];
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
const count = v=>typeof v==='string' && /^\d+$/.test(v) ? BigInt(v).toLocaleString() : '—';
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
		const id=ready && /^[a-f0-9]{32}$/.test(s.epoch||'') ? s.epoch+'/'+s.mode : null;
		if (!ready || !valid(now)) {
			samples=[]; scope=undefined;
			try { sessionStorage.removeItem(key); } catch (_) {}
			return [];
		}
		const next=id || s.mode;
		if (scope===undefined && id) {
			try {
				const saved=JSON.parse(sessionStorage.getItem(key));
				if (saved?.scope===id && Array.isArray(saved.samples) && saved.samples.length<=64 &&
				    saved.samples.every((p,i,a)=>valid(p) && (!i || follows(a[i-1],p))))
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
		        (!i || follows(rows[i-1],p)))) {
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

return view.extend({
	handleSave:null, handleSaveApply:null, handleReset:null,
	render() {
		const writable = L.hasViewPermission();
		let current, busy=false, reading=false, selected=false, generation=0;
		const cells = {}, measure = throughput();
		const field = (key,tag='b')=>cells[key]=E(tag,{},'—');
		const mode = E('select',{'aria-label':'受管模式'},[
			E('option',{value:'cpu'},'软件模式'), E('option',{value:'auto'},'硬件优先 · 自动回退')
		]);
		mode.selectedIndex=-1;
		const apply = E('button',{type:'button',disabled:true},'应用模式');
		const note = E('p',{'role':'status'});
		const metrics = (name,pairs)=>div('ei-diagnostic',[
			E('h3',{},name), ...pairs.map(([title,key])=>div('ei-row',[E('span',{},title),field(key)]))
		]);
		let txSelected=false;
		const txMode=E('select',{'aria-label':'Trojan 发送策略'},Object.entries(txLabels).map(([value,name])=>E('option',{value},name)));
		txMode.selectedIndex=-1;
		const txApply=E('button',{type:'button',disabled:true},'应用策略');
		const graph = div('ei-graph');
		const ns='http://www.w3.org/2000/svg', svg=document.createElementNS(ns,'svg');
		svg.setAttribute('viewBox','0 0 600 110');
		svg.setAttribute('preserveAspectRatio','none');
		const curves=['ei-enc','ei-dec'].map(cls=>{
			const path=document.createElementNS(ns,'path');
			path.setAttribute('class',cls);
			svg.append(path);
			return path;
		});
		const info = (id, label, text)=>{
			const tip=E('span',{id,'class':'ei-tip',role:'tooltip',hidden:''},text);
			const trigger=E('button',{type:'button','class':'ei-info-button','aria-label':label,
				'aria-describedby':id,'aria-expanded':'false'},'ⓘ');
			const wrap=E('span',{'class':'ei-info'},[trigger,tip]);
			const native=typeof tip.showPopover==='function';
			if (native) tip.setAttribute('popover','manual');
			let pinned=false, open=false, leave;
			function place() {
				if (!native || !open) return;
				const r=trigger.getBoundingClientRect();
				const w=tip.offsetWidth, h=tip.offsetHeight;
				tip.style.left=Math.max(8,Math.min(r.right-w,document.documentElement.clientWidth-w-8))+'px';
				const below=r.bottom+6, above=r.top-h-6;
				tip.style.top=Math.max(8,below+h>window.innerHeight-8 && above>=8 ? above : below)+'px';
			}
			function outside(e) { if (!wrap.contains(e.target)) close(); }
			function escape(e) { if (e.key==='Escape') close(); }
			function show() {
				if (open) return;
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
				if (native) tip.hidePopover();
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
			trigger.addEventListener('blur',()=>{ if (!wrap.matches(':hover')) close(); });
			return wrap;
		};
		const root = E('section',{'class':'ei-page','aria-label':'EIP-197'},[
			E('link',{rel:'stylesheet',href:L.resource('view/mtk/eip197.css')+'?v=1.0-r8'}),
			div('ei-overview',[
				div('ei-id',[E('span',{'class':'ei-chip','aria-hidden':'true'}),div('',[E('h2',{},'EIP-197'),E('small',{},'MT7988 · AES-GCM')])]),
				div('ei-head-state',[field('actual','span'),info('ei-about','关于 EIP-197','状态反映专用环；吞吐按相邻采样计算，含受管和纯硬件请求，不含 IPsec。软件模式下仍可能有硬件吞吐。模式仅控制受管 AES-GCM 和专用 TLS 发送，保存后在重启和保留配置升级时恢复。')])
			]),
			div('ei-card ei-speed',[
				div('ei-row ei-card-head',[E('h3',{},'硬件吞吐'),E('small',{},'最近 1 分钟')]),
				div('ei-rates',[div('',[E('span',{},'加密'),field('encrypt')]),div('',[E('span',{},'解密'),field('decrypt')])]),
				graph,div('ei-row ei-axis',[E('small',{},'60 秒前'),field('peak','small'),E('small',{},'现在')])
			]),
			div('ei-card ei-settings',[
				div('ei-setting ei-top',[
					div('ei-row ei-card-head',[E('h3',{},'加速模式'),field('applied','small')]),
					div('ei-controls',[mode,apply]),note
				]),
				div('ei-setting ei-tx',[
					div('ei-row ei-card-head',[E('h3',{},'Trojan 发送策略'),
						div('ei-head-state',[field('policy','span'),info('ei-trojan','关于 Trojan 发送策略','升级 sing-box 后仍需 MTK 发送补丁，未适配的版本沿用 Go。仅对新建 Trojan TCP 连接生效，重启后按保存的策略恢复，条件不足时保留 Go。kTLS 适用于标准 TLS 或 uTLS 的 TLS 1.3 AES-GCM。EIP 优先时，配套核心和驱动也可接管接收，条件不足时由 Go 接收。RX 诊断与 TX 独立，注册不代表实际完成，统计覆盖全机，不能与 Lookaside 直接叠加。不修改或重启 PassWall。')])]),
					div('ei-controls',[txMode,txApply]), E('p',{'role':'status'},field('hint','small'))
				])
			]),
			E('details',{'class':'ei-card ei-details'},[
				E('summary',{},[E('span',{},'诊断详情'),E('small',{},'TLS · 硬件 · 驱动')]),
				div('ei-diagnostics',[
					metrics('TLS 1.3 · 专用 TX',[['系统 kTLS 会话累计 · TX / RX','sessions'],['硬件完成记录','tls_hw'],['硬件字节','tls_bytes'],['软件完成记录','tls_cpu'],['队列繁忙次数','tls_busy']]),
					metrics('TLS 1.3 · 专用 RX（下载）',[['RX 接口注册','tls_rx_registered'],['硬件完成记录','tls_rx_hw'],['硬件解密字节','tls_rx_bytes'],['软件完成记录','tls_rx_cpu'],['队列繁忙次数','tls_rx_busy'],['同步调用次数','tls_rx_inline'],['认证失败','tls_rx_bad']]),
					metrics('队列诊断',[['DMA 超时','dma_timeouts'],['隔离次数','quarantines'],['RX 队列满','rx_queue_full']]),
					metrics('硬件请求 · Lookaside',[['有效载荷 · 字节','bytes'],['加密成功','enc'],['解密成功','dec'],['处理中 / 排队','pending'],['队列拒绝','rejected'],['认证失败','bad'],['引擎故障','faults']]),
					metrics('受管回退与驱动',[['软件成功（含回退）','software'],['其中自动回退','fallback'],['软件认证失败','cpu_bad'],['软件错误','cpu_errors'],['专用环 1','health'],['AF_ALG 模块','af'],['IPsec SA · 有效 / 待更新','sa']])
				])
			])
		]);
		function draw(s) {
			const points=measure(s);
			const latest=points[points.length-1];
			cells.encrypt.textContent=rate(latest?.[1]);
			cells.decrypt.textContent=rate(latest?.[2]);
			let peak=0;
			for (const p of points) if (p) peak=Math.max(peak,p[1],p[2]);
			if (!points.some(Boolean)) {
				graph.textContent=s.loaded && s.mode && s.state==='ready'?'等待采样':'暂无硬件数据';
				graph.classList.add('ei-empty');
				cells.peak.textContent='—';
				return null;
			}
			cells.peak.textContent='峰值 '+rate(peak);
			for (const i of [1,2]) {
				const path=curves[i-1];
				let d='', start=true;
				for (const point of points) {
					if (!point) { start=true; continue; }
					const x=598-(s.sampled-point[0])*.00994, y=106-point[i]*102/(peak||1);
					d+=(start?'M':'L')+x.toFixed(2)+' '+y.toFixed(2)+(start?'h0':'');
					start=false;
				}
				path.setAttribute('d',d);
			}
			graph.classList.remove('ei-empty');
			if (graph.firstChild!==svg) graph.replaceChildren(svg);
			return latest ? latest[1]>0 || latest[2]>0 : null;
		}
		function controls() {
			const kernel=['ktls','eip'].includes(txMode.value);
			const hw=current?.tls_registered==='1' && current.mode==='auto' && current.state==='ready';
			const why=!current?'':kernel && current.tx_sw==null?'未检测到 kTLS，请检查 kmod-tls。':
				txMode.value==='eip' && !hw?
				'先启用硬件优先并通过自检。':'';
			cells.hint.textContent=writable ? why : '';
			txMode.disabled=busy || !writable || !current?.tx_mode;
			txApply.disabled=txMode.disabled || (!txSelected && txMode.value===current?.tx_mode) ||
				(kernel && current?.tx_sw==null) || (txMode.value==='eip' && !hw);
			mode.disabled=busy || !writable || !current || (current.loaded && !current.mode);
			apply.disabled=mode.disabled || (!selected && mode.value===(current?.mode||'cpu') && !current?.interrupted) ||
				(mode.value==='auto' && !!current?.block) ||
				(mode.value==='auto' && current.loaded && current.state!=='ready');
			apply.textContent=busy?'处理中…':!writable?'只读':current && !current.loaded && mode.value==='auto'?'加载并启用':'应用模式';
		}
		function showRates(s) {
			const [label,tone,detail]=runtime(s,draw(s));
			if (cells.actual.textContent!==label) cells.actual.textContent=label;
			cells.actual.className='ei-pill'+(tone?' ei-'+tone:'');
			if (note.textContent!==detail) note.textContent=detail;
		}
		async function live() {
			const s=current, id=generation;
			if (document.hidden || !root.isConnected || busy || !s?.loaded || !s.epoch || !s.mode || s.state!=='ready') return;
			const d=await getRate().catch(()=>null);
			if (busy || id!==generation || !root.isConnected || document.hidden || s!==current ||
			    d?.epoch!==s.epoch || d.mode!==s.mode || !isTime(d.sampled) || d.sampled<=s.sampled ||
			    !isCounter(d.tx) || !isCounter(d.rx) || !isCounter(d.pending)) return;
			s.sampled=d.sampled;
			s.tx=d.tx; s.rx=d.rx; s.pending=d.pending;
			cells.pending.textContent=count(s.pending);
			showRates(s);
		}
		function update(s) {
			if (s?.ok!==true || typeof s.loaded!=='boolean') {
				current=null;
				cells.actual.textContent='读取失败';
				cells.actual.className='ei-pill ei-warn';
				// Discard both the displayed peak and the tab's previous baseline.
				draw({});
				for (const cell of Object.values(cells))
					if (cell!==cells.actual) cell.textContent='—';
				note.textContent='状态读取失败，稍后自动重试。';
				controls();
				return;
			}
			if (!s.loaded || !['cpu','auto'].includes(s.mode)) s={...s,mode:null};
			if (current?.epoch && s.epoch===current.epoch && s.mode===current.mode &&
			    current.state==='ready' && s.state==='ready' && s.sampled<current.sampled) {
				for (const key of ['sampled','tx','rx','pending']) s[key]=current[key];
				delete s.history;
			}
			current=s;
			if (!txSelected) txMode.value=s.tx_mode||'';
			cells.policy.textContent=txLabels[s.tx_mode]?'已选：'+txLabels[s.tx_mode]:'—';
			cells.sessions.textContent=count(s.tx_sw)+' / '+count(s.rx_sw);
			if (!selected) mode.value=s.loaded?(s.mode||''):'cpu';
			cells.actual.setAttribute('role','status');
			showRates(s);
			delete s.history;
			cells.applied.textContent=s.mode?'当前：'+modeLabels[s.mode]:'';
			cells.health.textContent=states[s.state]||'—';
			cells.af.textContent=typeof s.af==='boolean'?(s.af?'已加载':'未检测到'):'—';
			cells.sa.textContent=s.loaded && s.sa_valid===true &&
				[s.sa,s.stale].every(v=>Number.isSafeInteger(v) && v>=0)?s.sa+' / '+s.stale:'—';
			cells.tls_rx_registered.textContent=s.tls_rx_registered==='1'?'已注册':s.tls_rx_registered==='0'?'未注册':'—';
			for (const k of ['tls_rx_hw','tls_rx_bytes','tls_rx_cpu','tls_rx_busy','tls_rx_inline','tls_rx_bad','dma_timeouts','quarantines','rx_queue_full','tls_hw','tls_bytes','tls_cpu','tls_busy','bytes','enc','dec','pending','bad','faults','rejected','software','fallback','cpu_bad','cpu_errors'])
				cells[k].textContent=count(s[k]);
			controls();
		}
		let lastReply=0;
		async function refresh() {
			if (busy || reading) return;
			reading=true;
			const id=generation;
			try {
				const gap=!current || performance.now()-lastReply>10000;
				const s=await getStatus(gap || graph.classList.contains('ei-empty'));
				if (id===generation) { lastReply=performance.now(); update(s); }
			}
			catch (_) { if(id===generation) update({}); }
			finally { reading=false; }
		}
		async function save(load) {
			if (apply.disabled || busy || !current || (load && current.loaded)) return;
			busy=true; generation++; controls();
			try {
				const r=await applyMode(mode.value,load);
				if(!r.ok) throw new Error(messages[r.error]||'切换失败，请检查系统日志');
				selected=false;
			} catch(e) { ui.addNotification(null,E('p',{},e.message),'error'); }
			finally { busy=false; reading=false; await refresh(); controls(); }
		}
		txMode.onchange=()=>{ txSelected=true; controls(); };
		txApply.onclick=async()=>{
			if(txApply.disabled || busy) return;
			busy=true; generation++; controls();
			try {
				const result=await setTx(txMode.value);
				if(!result.ok) throw new Error(messages[result.error]||'发送策略切换失败');
				txSelected=false;
			} catch(e) { ui.addNotification(null,E('p',{},e.message),'error'); }
			finally { busy=false; reading=false; await refresh(); controls(); }
		};
		mode.onchange=()=>{ selected=true;controls(); };
		apply.onclick=()=>{
			if (current.loaded || mode.value==='cpu') return save(false);
			ui.showModal('首次加载 EIP-197',[
				E('p',{},'将按需加载 PCE 和共享网络驱动并执行硬件自检。存在网络中断或内核无响应风险，请确保可以通过串口或断电恢复。启用后将在重启和保留配置升级时自动加载并自检。'),
				div('right',[E('button',{'class':'btn',click:()=>ui.hideModal()},'取消'),' ',
					E('button',{'class':'btn cbi-button-action',click:()=>{ui.hideModal();save(true);}},'确认加载')])
			]);
		};
		controls();
		poll.add(live,1);
		poll.add(()=>document.hidden ? undefined : refresh(),3);
		document.addEventListener('visibilitychange',function resume() {
			if (!root.isConnected) document.removeEventListener('visibilitychange',resume);
			else if (!document.hidden && poll.active()) refresh();
		});
		return refresh().then(()=>{
			// With no previous baseline, get a real second reading without
			// waiting for the first full poll or reporting an invented zero.
			if (current?.loaded && current.state==='ready' && current.mode && graph.classList.contains('ei-empty'))
				setTimeout(()=>{ if (root.isConnected) refresh(); },800);
			return root;
		});
	}
});
