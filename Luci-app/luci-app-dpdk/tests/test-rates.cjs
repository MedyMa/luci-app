// SPDX-License-Identifier: GPL-2.0-only
// node tests/test-rates.cjs
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const src = fs.readFileSync(path.join(__dirname, '../htdocs/luci-static/resources/view/mtk/dpdk.js'), 'utf8');
const rpc = {declare(){}};
const rates = new Function('rpc', src.slice(0, src.indexOf('return view.extend(')) + 'return rateHistory;')(rpc);
const port = {up:true, rx:3000000, tx:1500000};
const samples = [[0,0,0], [5000,1000000,500000], [10000,2000000,1000000]];
const expected = [5000,10000,15000].map(t=>({t, v:[1.6,.8]}));
assert.deepEqual(rates(samples,port,15000), expected);
assert.deepEqual(rates([...samples,[14999,3000000,1500000]],port,15000), expected);
assert.deepEqual(rates(samples,{...port,up:false},15000),[]);
assert.deepEqual(rates(samples,{...port,tx:5},15000),[]);
for (const row of [[15001,1,1],[14000,-1,3],[11000,1,1],[10000,2,3],[11000,3,null],null])
	assert.deepEqual(rates([...samples,row],port,15000),[]);
assert.deepEqual(rates([samples[0],[20000,2000000,1000000]],port,25000),
	[{t:20000,v:[null,null]},{t:25000,v:[1.6,.8]}]);
console.log('DPDK rate history PASS');
assert.deepEqual(rates(samples,port,30000).at(-1),{t:30000,v:[null,null]});
console.log('DPDK trailing gap PASS');

const usage = new Function('rpc', src.slice(0, src.indexOf('return view.extend(')) + 'return npuUsage;')(rpc);
const u = {schema:1,available:true,unit:'mean_core_busy_percent',coverage:'complete',core_count:5,percent_milli:0};
const cores = {Core0:0,Core1:0,Core2:0,Core3:0,CoreM:0};
assert.equal(usage(u),0);
assert.equal(usage({...u,cores}),0);
assert.equal(usage({...u,percent_milli:1,cores:{...cores,Core0:1}}),1);
for(const invalid of [null,{}, {...cores,CoreM:null},{...cores,CoreM:100000},{...cores,CoreM:0.5},{...cores,extra:0}])
 assert.equal(usage({...u,cores:invalid}),null);
console.log('PASS consistent five-core samples and legacy average');
