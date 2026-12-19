// SPDX-License-Identifier: GPL-2.0-only
// node tests/test-throughput.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const code = fs.readFileSync(path.join(__dirname, '../htdocs/luci-static/resources/view/mtk/eip197.js'), 'utf8');
const load = new Function('sessionStorage','rpc', 'E', code.slice(0,code.indexOf('return view.extend('))+'return throughput();');
const rpc = {declare(){}};
let data;
const storage = {getItem:()=>data,setItem:(key,value)=>{data=value;},removeItem:()=>{data=undefined;}};
const open = (store=storage)=>load(store,rpc);
const sample = (sampled,n,opts={})=>({
	ok:true,loaded:true,state:'ready',mode:'auto',epoch:'f'.repeat(32),
	sampled,tx:String(9007199254740993n+BigInt(n)),rx:String(n*10),...opts
});
const first = open();
assert.deepEqual(first(sample(0,0)),[]);
assert.deepEqual(first(sample(3000,3000)),[[3000,8000,80000]]);
const reload = open();
const trend = [[3000,8000,80000],[6000,8000,80000]];
assert.deepEqual(reload(sample(6000,6000)),trend);
assert.deepEqual(reload(sample(6001,6000)),trend);
assert.deepEqual(reload(sample(20000,20000)),[...trend,null]);
assert.deepEqual(reload(sample(23000,20000)),[...trend,null,[23000,0,0]]);
const saved = data;
for (const change of [{epoch:'0'.repeat(32)}, {epoch:null}, {mode:'cpu'}, {state:'failed'}, {loaded:false},
		{sampled:100}, {sampled:99000}, {rx:'0'}, {tx:'0'}, {tx:'1e3'}]) {
	data=saved;
	assert.deepEqual(open()(sample(26000,26000,change)).filter(Boolean),[]);
}
for (const damaged of ['{', 'null', JSON.stringify({...JSON.parse(saved),samples:[[1,'invalid','0']]})]) {
	data=damaged;
	assert.deepEqual(open()(sample(26000,26000)),[]);
}
const blocked=open(new Proxy({},{get(){throw Error('unavailable');}}));
assert.deepEqual(blocked(sample(0,0)),[]);
assert.deepEqual(blocked(sample(3000,3000)),[[3000,8000,80000]]);
console.log('EIP-197 refresh and sample validity PASS');

// A new tab without any storage must start on the real router series.
const history = [0,3000].map(t=>{
	const {tx,rx}=sample(t,t);
	return [t,tx,rx];
});
assert.deepEqual(open({})(sample(6000,6000,{history})),trend);
for (const bad of [[-1,'0','0'],[7000,'1','1'],[5500,'0','0'],null])
	assert.deepEqual(open({})(sample(6000,6000,{history:[...history,bad]})),[]);
assert.deepEqual(open({})(sample(6000,6000,{state:'failed',history})),[]);
console.log('EIP-197 cold tab history PASS');
