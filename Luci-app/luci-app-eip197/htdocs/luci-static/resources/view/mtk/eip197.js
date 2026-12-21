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

return view.extend({
	handleSave:null, handleSaveApply:null, handleReset:null,
	render() {
		const writable = L.hasViewPermission();
		let current, busy=false, reading=false, selected=false, generation=0;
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
		const note = E('p',{'role':'status'});
		const metrics = (name,pairs)=>div('ei-diagnostic',[
			E('h3',{},name), ...pairs.map(([title,key])=>{
				labels[key]=name+' · '+title;
				return div('ei-row',[E('span',{},title),field(key)]);
			})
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
		const closeTips=[];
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
			trigger.addEventListener('blur',()=>{ if (!wrap.matches(':hover')) close(); });
			closeTips.push(close);
			return wrap;
		};
		const root = E('section',{'class':'ei-page','aria-label':'EIP-197'},[
			E('link',{rel:'stylesheet',href:L.resource('view/mtk/eip197.css')+'?v=1.0-r16'}),
			div('ei-overview',[
				div('ei-id',[E('span',{'class':'ei-chip','aria-hidden':'true'}),div('',[E('h2',{},'EIP-197'),E('small',{},'MT7988 · AES-GCM')])]),
				div('ei-head-state',[field('actual','span'),info('ei-about','关于 EIP-197','“已保存”来自配置文件，“当前”来自驱动回读。先选择模式，再点应用。硬件就绪只表示通过自检，有吞吐需要同一代次的两个有效样本。软件模式下仍可能有其他硬件请求。速率不含 IPsec。')])
			]),
			div('ei-card ei-speed',[
				div('ei-row ei-card-head',[E('h3',{},'硬件吞吐 · 全机'),E('small',{},'最近 1 分钟')]),
				div('ei-rates',[div('',[E('span',{},'加密'),field('encrypt')]),div('',[E('span',{},'解密'),field('decrypt')])]),
				graph,div('ei-row ei-axis',[E('small',{},'60 秒前'),field('peak','small'),E('small',{},'现在')]),
				div('ei-meta',[E('small',{},'共享计数，无法归属到单个应用。'),field('fresh','small')]),
				snapshot
			]),
			div('ei-card ei-settings',[
				div('ei-setting ei-top',[
					div('ei-row ei-card-head',[E('h3',{},'加速模式'),field('applied','small')]),
					div('ei-controls',[mode,apply]),note,field('savedMode','small')
				]),
				div('ei-setting ei-tx',[
					div('ei-row ei-card-head',[E('h3',{},'Trojan 发送策略'),
						div('ei-head-state',[field('policy','span'),info('ei-trojan','关于 Trojan 发送策略','已保存的策略与当前策略文件可能不同。检测到进程也不能确认策略生效。仅对新建 Trojan TCP 连接生效，重启后按保存的策略恢复，条件不足时保留 Go。kTLS 适用于标准 TLS 或 uTLS 的 TLS 1.3 AES-GCM。EIP 优先时，配套核心和驱动也可接管接收，条件不足时由 Go 接收。RX 诊断与 TX 独立，注册不代表实际完成，统计覆盖全机，不能与 Lookaside 直接叠加。不修改或重启 PassWall。')])]),
					div('ei-controls',[txMode,txApply]), E('p',{'role':'status'},field('hint','small')),field('savedPolicy','small')
				])
			]),
			E('details',{'class':'ei-card ei-details'},[
				E('summary',{},[E('span',{},'诊断详情'),E('small',{},'TLS · 硬件 · 驱动')]),
				E('p',{'class':'ei-explain'},'0 表示实际读数为零，— 表示缺测。计数为累计值，接口注册不代表有流量。自动回退已计入软件成功，专用 TLS 和硬件请求不能相加。策略只影响新建连接，页面无法确认某条连接实际使用的路径。'),
				div('ei-diagnostics',[
					metrics('TLS 1.3 · 专用 TX',[['系统 kTLS 会话累计 · TX / RX','sessions'],['TX 接口注册','tls_registered'],['硬件完成记录','tls_hw'],['硬件字节','tls_bytes'],['软件完成记录','tls_cpu'],['队列繁忙次数','tls_busy']]),
					metrics('TLS 1.3 · 专用 RX（下载）',[['RX 接口注册','tls_rx_registered'],['硬件完成记录','tls_rx_hw'],['硬件解密字节','tls_rx_bytes'],['软件完成记录','tls_rx_cpu'],['队列繁忙次数','tls_rx_busy'],['同步调用次数','tls_rx_inline'],['认证失败','tls_rx_bad']]),
					metrics('队列诊断',[['DMA 超时','dma_timeouts'],['隔离次数','quarantines'],['RX 队列满','rx_queue_full']]),
					metrics('硬件请求 · Lookaside',[['有效载荷 · 字节','bytes'],['加密成功','enc'],['解密成功','dec'],['处理中 / 排队','pending'],['队列拒绝','rejected'],['认证失败','bad'],['引擎故障','faults']]),
					metrics('受管回退与驱动',[['软件成功（含回退）','software'],['其中自动回退 · 累计','fallback'],['软件认证失败','cpu_bad'],['软件错误','cpu_errors'],['专用环 1','health'],['AF_ALG 模块','af'],['IPsec SA · 有效 / 待更新','sa']])
				])
			])
		]);
		function clearRates(reason) {
			cells.encrypt.textContent=cells.decrypt.textContent=cells.peak.textContent='—';
			graph.textContent=reason;
			graph.classList.add('ei-empty');
		}
		function draw(s) {
			const points=measure(s);
			const latest=points[points.length-1];
			cells.encrypt.textContent=rate(latest?.[1]);
			cells.decrypt.textContent=rate(latest?.[2]);
			let peak=0;
			for (const p of points) if (p) peak=Math.max(peak,p[1],p[2]);
			if (!points.some(Boolean)) {
				clearRates(s.loaded && s.mode && s.state==='ready' && isEpoch(s.epoch) && isCounter(s.tx) && isCounter(s.rx)
					? '等待第二个有效样本' : '暂无硬件数据');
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
			const why=!current?'':kernel && !isCounter(current.tx_sw)?'未检测到 kTLS，请检查 kmod-tls。':
				txMode.value==='eip' && !hw?
				'先启用硬件优先并通过自检。':'';
			cells.hint.textContent=writable ? why : '';
			txMode.disabled=busy || !writable || !current?.tx_mode;
			txApply.disabled=txMode.disabled || (!txSelected && txMode.value===current?.tx_mode) ||
				(kernel && !isCounter(current?.tx_sw)) || (txMode.value==='eip' && !hw);
			mode.disabled=busy || !writable || !current || (current.loaded && !current.mode);
			apply.disabled=mode.disabled || (!selected && mode.value===(current?.mode||'cpu') && !current?.interrupted) ||
				(mode.value==='auto' && !!current?.block) ||
				(mode.value==='auto' && current.loaded && current.state!=='ready');
			apply.textContent=busy?'处理中…':!writable?'只读':current && !current.loaded && mode.value==='auto'?'加载并启用':'应用模式';
		}
		// The slow snapshot and the fast rates have separate lifetimes. Use
		// router monotonic time for deltas, browser monotonic time for expiry.
		let fullStart, rateStart, lastGood, lastSample, fullStamp, readingRate=false, revision=0;
		let mounted=false;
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
			cells.fresh.textContent='状态接收 '+when;
			snapshot.hidden=true;
			if (s.loaded && (!isEpoch(s.epoch) || s.state==='unknown')) {
				if (lastGood && isEpoch(s.epoch) && lastGood.epoch!==s.epoch) lastGood=null;
				showSnapshot();
				return;
			}
			// Only retain the last full reply in this view, never in storage.
			const summary=[cells.actual.textContent,cells.applied.textContent,cells.policy.textContent,
				cells.savedMode.textContent,cells.savedPolicy.textContent];
			for (const key of Object.keys(labels))
				if (cells[key].textContent!=='—') summary.push(labels[key]+'　'+cells[key].textContent);
			lastGood={epoch:s.epoch,when,text:summary.filter(Boolean).join('\n'),
				rate:cells.encrypt.textContent==='—'?null:rateText(when)};
		}
		function failed(reason) {
			current=null;
			revision++;
			measure({});
			for (const cell of Object.values(cells)) cell.textContent='—';
			cells.actual.textContent='读取失败';
			cells.actual.className='ei-pill ei-warn';
			cells.fresh.textContent=reason;
			clearRates('当前速率缺测');
			note.textContent='状态不可用，稍后自动重试。';
			showSnapshot();
			controls();
		}
		function rateMissing(reason) {
			showSnapshot();
			clearRates('速率暂缺');
			badge(current,null);
			cells.fresh.textContent=reason+' · 状态接收 '+fullStamp;
		}
		function checkAge() {
			if (!current || busy) return;
			const now=performance.now();
			if (now<fullStart || now<rateStart || now-fullStart>=10000) failed('状态已过期');
			else if (current.state==='ready' && current.mode && now-rateStart>=3000)
				rateMissing('速率已过期，等待新样本');
		}
		async function live() {
			if (!root.isConnected) return detach();
			if (document.hidden || busy) return;
			checkAge();
			const s=current, id=generation, rev=revision;
			if (reading || readingRate || !s?.loaded || !isEpoch(s.epoch) || !s.mode || s.state!=='ready') return;
			const start=performance.now();
			readingRate=true;
			try {
				let d;
				try { d=await bounded(getRate(),1800); } catch (_) { d=null; }
				if (busy || id!==generation || rev!==revision || !root.isConnected || document.hidden || s!==current) return;
				const elapsed=performance.now()-start;
				if (elapsed<0 || elapsed>=1800 || !d || !isTime(d.sampled) ||
				    !isCounter(d.tx) || !isCounter(d.rx) || !isCounter(d.pending))
					return rateMissing('速率刷新失败，等待新样本');
				if (d.epoch!==s.epoch || d.mode!==s.mode)
					return failed('驱动代次或模式已变化，等待状态回读');
				if (performance.now()-fullStart>=10000) return failed('状态已过期');
				if (d.sampled<s.sampled) return rateMissing('采样时间倒退');
				if (d.sampled===s.sampled) {
					if (d.tx!==s.tx || d.rx!==s.rx) rateMissing('同一采样时间的计数不一致');
					return;
				}
				s.sampled=d.sampled;
				lastSample={epoch:s.epoch,sampled:d.sampled};
				s.tx=d.tx; s.rx=d.rx; s.pending=d.pending;
				cells.pending.textContent=count(s.pending);
				rateStart=start;
				badge(s,draw(s));
				const when=stamp();
				if (lastGood && cells.encrypt.textContent!=='—') lastGood.rate=rateText(when);
				snapshot.hidden=true;
				cells.fresh.textContent='速率接收 '+when+' · 状态接收 '+fullStamp;
			} finally { readingRate=false; }
		}
		function update(s,start) {
			if (s?.ok!==true || typeof s.loaded!=='boolean' || !isTime(s.sampled) ||
			    (s.sample_age_ms!==undefined && (!isTime(s.sample_age_ms) || s.sample_age_ms>=4000)))
				return failed(s?.error==='changed'?'驱动代次变化，等待重新采样':'未取得有效状态');
			const driver=s.loaded && isEpoch(s.epoch);
			if (driver && lastSample?.epoch===s.epoch && s.sampled<=lastSample.sampled) {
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
			fullStart=rateStart=Math.min(start,performance.now()-(s.sample_age_ms||0));
			current=s;
			if (!txSelected) txMode.value=s.tx_mode||'';
			cells.policy.textContent=s.policy_valid===true && s.tx_mode?'策略文件 · '+txLabels[s.tx_mode]:
				s.policy_valid===false?'未读到有效策略':'策略文件 · —';
			cells.savedPolicy.textContent='已保存 · '+savedPolicy+'　'+(s.core_present===true?
				'检测到核心进程':s.core_present===false?'未检测到核心进程':'进程状态未知');
			cells.savedMode.textContent='已保存 · '+savedMode;
			cells.sessions.textContent=count(s.tx_sw)+' / '+count(s.rx_sw);
			if (!selected) mode.value=s.loaded?(s.mode||''):'cpu';
			cells.actual.setAttribute('role','status');
			badge(s,draw(s));
			delete s.history;
			cells.applied.textContent=s.mode?'当前 · '+modeLabels[s.mode]:s.loaded?'当前 · —':'驱动未加载';
			cells.health.textContent=states[state];
			cells.af.textContent=typeof s.af==='boolean'?(s.af?'已加载':'未检测到'):'—';
			cells.sa.textContent=driver && s.sa_valid===true &&
				[s.sa,s.stale].every(isTime)?s.sa+' / '+s.stale:'—';
			for (const key of ['tls_registered','tls_rx_registered'])
				cells[key].textContent=!driver?'—':s[key]==='1'?'已注册':s[key]==='0'?'未注册':'—';
			for (const k of ['tls_rx_hw','tls_rx_bytes','tls_rx_cpu','tls_rx_busy','tls_rx_inline','tls_rx_bad','dma_timeouts','quarantines','rx_queue_full','tls_hw','tls_bytes','tls_cpu','tls_busy','bytes','enc','dec','pending','bad','faults','rejected','software','fallback','cpu_bad','cpu_errors'])
				cells[k].textContent=driver?count(s[k]):'—';
			controls();
			record(s);
			checkAge();
		}
		async function refresh() {
			if (busy || reading || document.hidden || (mounted && !root.isConnected)) return;
			reading=true;
			revision++;
			const id=generation, start=performance.now();
			try {
				const gap=!current || start-fullStart>=10000;
				const s=await bounded(getStatus(gap || graph.classList.contains('ei-empty')),4000);
				if (mounted && !root.isConnected) return detach();
				if (id!==generation || document.hidden) return;
				const elapsed=performance.now()-start;
				if (elapsed<0 || elapsed>=4000) failed('状态响应超时');
				else update(s,start);
			}
			catch (_) { if (id===generation && !document.hidden && (!mounted || root.isConnected)) failed('状态刷新失败'); }
			finally { if (id===generation) reading=false; }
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
			generation++;
			clearTimeout(warm);
			for (const close of closeTips) close();
			poll.remove?.(live);
			poll.remove?.(full);
			document.removeEventListener('visibilitychange',resume);
		}
		function full() {
			if (!root.isConnected) return detach();
			if (!document.hidden) return refresh();
		}
		function resume() {
			if (!root.isConnected) return detach();
			generation++;
			reading=false;
			if (document.hidden) {
				clearTimeout(warm);
				return;
			}
			checkAge();
			if (current?.state==='ready') rateMissing('重新获取速率');
			if (poll.active()) refresh();
		}
		let warm;
		return refresh().then(()=>{
			mounted=true;
			poll.add(live,1);
			poll.add(full,3);
			document.addEventListener('visibilitychange',resume);
			if (current?.loaded && current.state==='ready' && current.mode && graph.classList.contains('ei-empty'))
				warm=setTimeout(full,800);
			return root;
		});
	}
});
