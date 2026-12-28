const fs = require('fs'), vm = require('vm'), assert = require('node:assert/strict');
const src = fs.readFileSync(process.argv[2], 'utf8');
let now = 100000, rates = [], calls = 0, error = false, assoc, deferred;
assert.doesNotMatch(src,/luci\.traffic|R4 applications/);
const element = (tag, attrs = {}, children) => ({
	get firstElementChild() { return children[0]; }, get lastElementChild() { return children.at(-1); },
	get textContent() { return children?.map(c=>typeof c === 'string' ? c : c.textContent).join(''); },
	set textContent(v) { children=[v]; },
	tag, attrs, children, dataset: { ufRate: attrs['data-uf-rate'] }, isConnected: true,
	replaceChildren(...list) { this.children = list; }
});
const ctx = vm.createContext({
	DOMParser: class {parseFromString(){return {}; }},
	document: { createTextNode: String, hidden: false }, performance: { now: () => now },
	E: element, _: s => s, rpc: { declare(spec) {
		if (spec.method === 'assoclist') return async name => {
			assert.equal(name, 'rai0'); calls++; if (error) throw Error(); if (deferred) return new Promise(resolve=>{deferred=resolve}); return {results:assoc};
		};
	} }
});
vm.runInContext(src.slice(0, src.lastIndexOf('return view.extend(')), ctx);
const client = { mac:'02:00:00:00:00:01', ifname:'rai0', model_revision:'a'.repeat(64), association_s:3600 };
const other = { ...client, mac:'02:00:00:00:00:02', model_revision:'b'.repeat(64), association_s:1800 };
const clients = [client, other];
for (const f of [{ raw_link:true }, { mld_mac:client.mac }, { model_revision:'' }, { association_s:1 }]) {
	const c={...client,...f};assert.equal(ctx.liveOwner(c,ctx.ownerIndex([c])),false);
}
assert.equal(ctx.liveOwner(client,ctx.ownerIndex(clients)),true);
for (const f of [{mac:client.mac}, {mld_mac:client.mac}, {model_revision:client.model_revision}]) {
	const raw = { ...other, ...f, raw_link:true };
	for (const rows of [[client,raw],[raw,client]])
		assert.equal(ctx.liveOwner(client,ctx.ownerIndex(rows)),false);
}
const station = (c, rx, tx, elapsed=0) => ({ mac:c.mac.toUpperCase(), connected_time:c.association_s+elapsed,
	rx:{bytes:rx}, tx:{bytes:tx} });
const a = station(client,10000,20000), b = station(client,10896,29760,1), z = station(other,400,600);
assert.equal(ctx.peerSample(client, ctx.peerIndex([a,a]), now, 0),undefined);
assert.equal(ctx.peerSample(client, ctx.peerIndex([a,b,a]), now, 0),undefined);
assert.equal(ctx.peerSample(client, ctx.peerIndex([z]), now, 0),undefined);
assert.equal(ctx.peerSample(client, ctx.peerIndex([{...a,connected_time:0}]), now, 0),undefined);
const first = ctx.peerSample(client,ctx.peerIndex([a]),now,0), second = ctx.peerSample(client,ctx.peerIndex([b]),now+1000,1000);
assert.equal(ctx.clientRate(first,second).up,7168);
assert.equal(ctx.clientRate(first,second).down,78080);
for (const replacement of [{down:1}, {up:0}, {now:now+4001}, {seconds:80}, {now}])
	assert.equal(ctx.clientRate(first,{...second,...replacement}),undefined);
console.log('PASS exact MAC, ambiguous MAC, MLO, reset, association boundary');
(async () => {
	const root={ isConnected:true, querySelectorAll:()=>rates };
	const action=ctx.clientActivity(root);
	const wait=()=>new Promise(resolve=>setImmediate(resolve));
	const poll=async()=>{ action.refresh(); await wait(); };
	action.bind({clients});
	const lines=clients.map(c=>action.line(c));
	rates=lines.map(l=>l[0].children[0]);
	assoc=[a,z]; await poll();
	assert.equal(calls,1); assert.equal(rates[0].textContent,'↓ — ↑ —');
	now+=1000; assoc=[b,z]; await poll();
	assert.match(rates[0].textContent,/78.1 Kbps.*7.2 Kbps/);
	assert.match(rates[1].textContent,/0 bps.*0 bps/);
	const duplicates=ctx.peerIndex([null, a, z, a, b]);
	assert.equal(ctx.peerSample(client,duplicates,now,1000),undefined);
	assert.equal(ctx.peerSample(other,duplicates,now,1000).up,400);
	assert.equal(lines[0].length,1);
	now+=1000;assoc=[station(client,20000000,80000000,2)];await poll();
	assert.equal(rates[1].textContent,'↓ — ↑ —');
	const recent=rates[0].textContent;now+=1000;error=true;await poll();assert.equal(rates[0].textContent,recent);
	error=false;now+=1000;assoc=[station(client,20010000,80000000,4)];await poll();
	assert.match(rates[0].textContent,/40 Kbps/);
	now+=1000;assoc=[station(client,20010100,80000000,5)];await poll();
	assert.match(rates[0].textContent,/800 bps/);
	// Delayed driver ticks across a 15 s census must not reject either peer.
	for (let sec=6;sec<=14;sec++) {
		now+=1000;
		assoc=[station(client,20010100+(sec-5)*100,80000000,sec-Math.floor(sec/4)),station(other,400,600,sec-Math.floor(sec/4))];
		await poll();
		assert.match(rates[0].textContent,/800 bps/);
		if (sec > 6) assert.match(rates[1].textContent,/0 bps.*0 bps/);
	}
	now+=1000;deferred=true;action.refresh();
	const newer={...client,association_s:client.association_s+11};
	action.bind({clients:[newer]});
	rates=[action.line(newer)[0].children[0]];
	deferred({results:[station(client,20011100,80000000,12)]});deferred=null;await wait();
	assert.match(rates[0].textContent,/800 bps/);
	now+=1000;assoc=[station(client,1,1,13)];await poll();assert.equal(rates[0].textContent,'↓ — ↑ —');
	now+=1000;assoc=[station(client,101,101,14)];await poll();assert.match(rates[0].textContent,/800 bps/);
	now+=1000;assoc=[station(client,201,201,0)];await poll();assert.equal(rates[0].textContent,'↓ — ↑ —');
	now+=1000;assoc=[station(client,301,301,16)];await poll();assert.equal(rates[0].textContent,'↓ — ↑ —');
	now+=1000;assoc=[station(client,401,401,17)];await poll();assert.match(rates[0].textContent,/800 bps/);
	error=true;now+=3000;await poll();assert.equal(rates[0].textContent,'↓ — ↑ —');
	error=false;now+=2000;assoc=[station(client,901,901,22)];await poll();assert.equal(rates[0].textContent,'↓ — ↑ —');
	console.log('PASS 3s driver lag, short IPC failure, late sample across redraw, rollback, reassociation, bounded expiration');
	const before=calls;
	ctx.document.hidden=true;await poll();assert.equal(calls,before);
	action.bind(null);ctx.document.hidden=false;await poll();assert.equal(calls,before);
	assert.equal(action.line(client).length,0);
	console.log('PASS two terminals on one radio, byte direction, idle vs missing, no application UI or Traffic RPC, ACL failure, recovery, stale and hidden status');
})().catch(e=>{console.error(e);process.exitCode=1;});
