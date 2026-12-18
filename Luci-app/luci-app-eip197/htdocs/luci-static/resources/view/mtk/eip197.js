'use strict';
'require view';
'require rpc';
'require poll';
'require ui';

const getStatus = rpc.declare({ object:'luci.eip197', method:'status', reject:true, nobatch:true });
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
	if (!s.ok) return ['读取失败','warn','状态读取失败，稍后自动重试'];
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

return view.extend({
	handleSave:null, handleSaveApply:null, handleReset:null,
	render() {
		const writable = L.hasViewPermission();
		let last, current, busy=false, reading=false, selected=false, generation=0;
		const cells = {}, lines = [[],[]];
		const field = (key,tag='b')=>cells[key]=E(tag,{},'—');
		const mode = E('select',{'aria-label':'受管模式'},[
			E('option',{value:'cpu'},'软件模式'), E('option',{value:'auto'},'硬件优先 · 自动回退')
		]);
		const apply = E('button',{type:'button',disabled:true},'应用模式');
		const note = E('p',{'role':'status'});
		const metrics = (name,pairs)=>div('ei-diagnostic',[
			E('h3',{},name), ...pairs.map(([title,key])=>div('ei-row',[E('span',{},title),field(key)]))
		]);
		let txSelected=false;
		const txMode=E('select',{'aria-label':'Trojan 发送策略'},Object.entries(txLabels).map(([value,name])=>E('option',{value},name)));
		const txApply=E('button',{type:'button',disabled:true},'应用策略');
		const graph = div('ei-graph');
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
						div('ei-head-state',[field('policy','span'),info('ei-trojan','关于 Trojan 发送策略','升级 sing-box 后仍需 MTK 发送补丁，未适配的版本沿用 Go。仅对新建 Trojan TCP 连接生效，重启后按保存的策略恢复，条件不足时保留 Go。kTLS 仅用于标准 TLS 或 uTLS 的 TLS 1.3 AES-GCM 发送，接收仍由 Go 处理。不修改或重启 PassWall。')])]),
					div('ei-controls',[txMode,txApply]), E('p',{'role':'status'},field('hint','small'))
				])
			]),
			E('details',{'class':'ei-card ei-details'},[
				E('summary',{},[E('span',{},'诊断详情'),E('small',{},'TLS · 硬件 · 驱动')]),
				div('ei-diagnostics',[
					metrics('TLS 1.3 · 专用 TX',[['系统 kTLS 会话累计 · TX / RX','sessions'],['硬件完成记录','tls_hw'],['硬件字节','tls_bytes'],['软件完成记录','tls_cpu'],['队列繁忙次数','tls_busy']]),
					metrics('硬件请求 · Lookaside',[['有效载荷 · 字节','bytes'],['加密成功','enc'],['解密成功','dec'],['处理中 / 排队','pending'],['队列拒绝','rejected'],['认证失败','bad'],['引擎故障','faults']]),
					metrics('受管回退与驱动',[['软件成功（含回退）','software'],['其中自动回退','fallback'],['软件认证失败','cpu_bad'],['软件错误','cpu_errors'],['专用环 1','health'],['AF_ALG 模块','af'],['IPsec SA · 有效 / 待更新','sa']])
				])
			])
		]);
		function draw(s) {
			const dt=s.sampled-last?.sampled;
			const sample=s.ok && s.loaded && s.mode && s.state==='ready' && isTime(s.sampled) && isCounter(s.tx) && isCounter(s.rx);
			const valid=sample && last && dt>0 && dt<=10000 && s.state===last.state && s.mode===last.mode &&
				['tx','rx'].every(k=>BigInt(s[k])>=BigInt(last[k]));
			if (!valid) lines.forEach(a=>a.length=0);
			['tx','rx'].forEach((k,i)=>{
				const n=valid ? Number(BigInt(s[k])-BigInt(last[k]))*8000/dt : null;
				cells[i?'decrypt':'encrypt'].textContent=rate(n);
				if (valid) lines[i].push([s.sampled,n]);
				while (lines[i].length && lines[i][0][0]<s.sampled-60000) lines[i].shift();
			});
			last=sample?s:null;
			const peak=Math.max(0,...lines.flat().map(p=>p[1]));
			cells.peak.textContent=valid?'峰值 '+rate(peak):'—';
			if (!valid) {
				graph.textContent=sample?'等待采样':'暂无硬件数据';
				graph.classList.add('ei-empty');
				return null;
			}
			const ns='http://www.w3.org/2000/svg', svg=document.createElementNS(ns,'svg');
			svg.setAttribute('viewBox','0 0 600 110');
			svg.setAttribute('preserveAspectRatio','none');
			lines.forEach((line,i)=>{
				const path=document.createElementNS(ns,'polyline');
				const points=line.map(([t,n])=>[598-(s.sampled-t)*.00994,106-n*102/(peak||1)]);
				path.setAttribute('points',points.concat([points[points.length-1]]).join(' '));
				path.setAttribute('class',i?'ei-dec':'ei-enc');
				svg.append(path);
			});
			graph.classList.remove('ei-empty');
			graph.replaceChildren(svg);
			return lines.some(line=>line[line.length-1][1]>0);
		}
		function controls() {
			const kernel=['ktls','eip'].includes(txMode.value);
			const hw=current?.tls_registered==='1' && current.mode==='auto' && current.state==='ready';
			const why=kernel && current?.tx_sw==null?'未检测到 kTLS，请检查 kmod-tls。':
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
		function update(s) {
			if (s?.ok!==true || typeof s.loaded!=='boolean') s={};
			if (!s.loaded || !['cpu','auto'].includes(s.mode)) s={...s,mode:null};
			current=s.ok?s:null;
			if (!txSelected) txMode.value=s.tx_mode||'native';
			cells.policy.textContent=txLabels[s.tx_mode]?'已选：'+txLabels[s.tx_mode]:'—';
			cells.sessions.textContent=count(s.tx_sw)+' / '+count(s.rx_sw);
			if (!selected) mode.value=s.mode||'cpu';
			const [label,tone,detail]=runtime(s,draw(s));
			cells.actual.setAttribute('role','status');
			if (cells.actual.textContent!==label) cells.actual.textContent=label;
			cells.actual.className='ei-pill'+(tone?' ei-'+tone:'');
			cells.applied.textContent=s.mode?'当前：'+modeLabels[s.mode]:'';
			note.textContent=detail;
			cells.health.textContent=states[s.state]||'—';
			cells.af.textContent=typeof s.af==='boolean'?(s.af?'已加载':'未检测到'):'—';
			cells.sa.textContent=[s.sa,s.stale].every(v=>Number.isSafeInteger(v) && v>=0)?s.sa+' / '+s.stale:'—';
			for (const k of ['tls_hw','tls_bytes','tls_cpu','tls_busy','bytes','enc','dec','pending','bad','faults','rejected','software','fallback','cpu_bad','cpu_errors'])
				cells[k].textContent=count(s[k]);
			controls();
		}
		async function refresh() {
			if (busy || reading) return;
			reading=true;
			const id=generation;
			try { const s=await getStatus(); if(id===generation) update(s); }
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
		poll.add(refresh,3);
		return refresh().then(()=>root);
	}
});
