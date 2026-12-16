'use strict';
// Pass the patched traffic/overview.js. Use the real pollMirror code with DOM/RPC stubs.
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const src = fs.readFileSync(process.argv[2] || __dirname+'/../htdocs/luci-static/resources/view/traffic/overview.js', 'utf8');
const helper = src.slice(src.indexOf('function wifiMirrorCoverage'), src.indexOf('function fmtBytes'));
// SDK minification removes whitespace and comments. Use the adjacent method as the boundary.
const poll = src.slice(src.indexOf('pollMirror:'), src.indexOf('pollTops:'));
assert.ok(poll.startsWith('pollMirror:') && helper.length > 0);
let timerId, timers, next, now = 0;
const _ = x => x;
const el = (tag, attrs, children) => ({
  tag, attrs, children, style: {}, textContent: '', setAttribute(){}, addEventListener(){}
});
const ctx = vm.createContext({ _, el, document: {hidden:false, addEventListener(){}, removeEventListener(){}}, window: {addEventListener(){}, removeEventListener(){}}, performance: {now: () => now},
  L: {bind: (fn, self) => fn.bind(self)}, fmtBytes: x => x + ' B', setText: (node, val) => { if (node.__tfText !== val) node.textContent = node.__tfText = val; },
  callDpdkSnapshot: () => typeof next === 'function' ? next() : Promise.resolve(next),
  dom: {content: (target, children) => { target.children = children; }},
  setTimeout: (fn, delay) => { timers.set(++timerId,{fn,delay}); return timerId; },
  clearTimeout: id => timers.delete(id)
});
vm.runInContext(helper + '\nthis.fn = ({' + poll + '}).pollMirror;', ctx);
let checks = 0;
function check(actual, expected) { ++checks; assert.deepEqual(actual, expected); }
const valid = {ppe_copies:{observed:5,sampled:2,keepalive:3,wdma:4},path_l2:{frames:5,wdma:4,wifi:3,wifi_sampled:2},
  tdma_rx:{rejected:0,attempts:8,frames:7,wdma:5,from_wdma:4,to_wdma:3,both:2}};
const zero = {ppe_copies:{observed:0,sampled:0,keepalive:0,wdma:0},path_l2:{frames:0,wdma:0,wifi:0,wifi_sampled:0},
  tdma_rx:{rejected:0,attempts:1,frames:0,wdma:0,from_wdma:0,to_wdma:0,both:0}};
const get = input => Array.from(ctx.wifiMirrorCoverage(input));
check(get(valid), [4,2,4,3]); check(get(zero), [0,0,0,0]); check(get({}), [null,null,null,null]);
check(get({tdma_rx:{...zero.tdma_rx,attempts:0}}), [null,null,null,null]);
check(get({path_l2:{frames:5,wdma:1},tdma_rx:{rejected:0,attempts:8,frames:7,wdma:5}}), [1,null,null,null]);
for (const n of [-1, '2', null, false, 1.5, NaN, Infinity, 1e18]) {
  check(get({path_l2:{...valid.path_l2,wifi_sampled:n}}), [4,null,null,null]);
  check(get({tdma_rx:{...valid.tdma_rx,both:n}}), [null,null,null,null]);
}
check(get({path_l2:{frames:110,wdma:4,wifi:32,wifi_sampled:2}}), [4,null,null,null]);
check(get({path_l2:{frames:129,wdma:4,wifi:3,wifi_sampled:2}}), [null,null,null,null]);
check(get({tdma_rx:{...valid.tdma_rx,both:1}}), [null,null,null,null]);
check(get({tdma_rx:{...valid.tdma_rx,frames:2049}}), [null,null,null,null]);
check(get({path_l2:zero.path_l2}), [0,null,null,null]);
check(get({...valid,ppe_copies:zero.ppe_copies}), [4,null,4,3]);
check(get({...valid,tdma_rx:{...zero.tdma_rx,rejected:1,partial:1}}), [4,2,null,null]);
check(get({...valid,tdma_rx:{...zero.tdma_rx,partial:1}}), [4,2,null,null]);
check(get({...valid,tdma_rx:{...valid.tdma_rx,rejected:1,partial:1}}), [4,2,4,3]);
timerId=0; timers=new Map();
// When the sibling app is present, exercise both views on actual RPC output.
const dpdk = __dirname + '/../../luci-app-dpdk';
if (fs.existsSync(dpdk)) {
  const {execFileSync} = require('node:child_process');
  const windows = JSON.parse(execFileSync('python3', ['-B', __dirname + '/mirror-fixtures.py'], {encoding:'utf8'}));
  const js = fs.readFileSync(process.argv[3] || dpdk + '/htdocs/luci-static/resources/view/mtk/dpdk.js', 'utf8');
  const render = vm.runInNewContext(js.slice(js.indexOf('const num ='), js.indexOf('function rate(')) +
    '\nhardwarePathLines', {bytes:String});
  const legacy = structuredClone(windows.consistent);
  delete legacy.tdma_rx.from_wdma;
  delete legacy.tdma_rx.to_wdma;
  delete legacy.tdma_rx.wifi_bytes;
  check(get(legacy), [4,2,null,null]);
  check(ctx.mirrorQuality(legacy)[0], 'Observer gaps');
  check(ctx.mirrorQuality(legacy)[1].includes('Direction unavailable'), true);
  check(render(legacy).includes('TDMA 无线方向 —'), true);
  check(get({...valid,tdma_rx:{...valid.tdma_rx,valid_rings:3,attempted_rings:2}}), [4,2,null,null]);
  check(ctx.mirrorQuality(windows.observed)[0], 'Limited sampling');
  check(ctx.mirrorQuality(windows.observed)[1].includes('Valid queues 1/4'), true);
  check(ctx.mirrorQuality(windows.consistent)[0], 'Valid window');
  check(ctx.mirrorQuality(windows.idle)[0], 'Observer gaps');
  check(ctx.mirrorQuality(windows.missing)[1].includes('No valid samples'), true);
  for (const [name, expected, ppe, rx] of [
    ['observed', [4,2,4,3], '3 帧 · 其中采样副本 2', '7 帧'],
    ['consistent', [4,2,4,3], '3 帧 · 其中采样副本 2', '7 帧'],
    ['contradiction', [4,null,4,3], '—', '7 帧'],
    ['partial', [4,null,null,null], '—', '— · 无有效样本'],
    ['idle', [4,null,null,null], '—', null],
    ['missing', [4,null,null,null], '—', '— · 无有效样本 · 跳过异常 7'],
    ['empty', [4,0,0,0], '0 帧 · 其中采样副本 0', '0 帧'],
    ['mixed', [null,null,4,3], '—', '7 帧']
  ]) {
    const stats = windows[name], lines = render(stats);
    check(get(stats), expected);
    check(lines.some(line => line.startsWith('PPE 副本中的 Wi-Fi 样本 ' + ppe)), true);
    check(lines.some(line => line.startsWith('TDMA 接收队列观察 ' + (rx || '· 本轮无观察机会'))), true);
    check(lines.some(line => line.startsWith('TDMA 中的 Wi-Fi 路径 ')), expected[2] !== null);
  }
}

const root = {mirrorCard:{style:{display:'none'}},topsReturnsEl:el('span')};
const sample = stats => ({ok:true,source:'lan',name:'br-lan',age_ms:100,stats:{
  frames:7,bytes:900,duration_ms:2000,ipv4:6,ipv6:1,arp:0,tagged:0,limited:false,...stats
}});
const fields = () => Array.from(root.mirrorFields.values.slice(-4), n => n.textContent);
(async () => {
  next=sample(valid); await ctx.fn.call(root); check(fields(), ['4','2','4','3']);
  const values = root.mirrorFields.values;
  const expiry = root.mirrorExpiry;
  check(timers.get(expiry).delay,7900); check(root.mirrorCard.style.display,'');
  next=sample(zero); await ctx.fn.call(root); check(fields(), ['0','0','0','0']); check(root.mirrorFields.values,values);
  check(timers.has(expiry),false);
  timers.get(root.mirrorExpiry).fn(); check(fields(), ['—','—','—','—']);
  check(root.mirrorCard.style.display,'');
  check(root.mirrorFields.status.textContent,'—');
  next=sample(zero); await ctx.fn.call(root);
  check(root.mirrorFields.status.textContent,'Samples only');
  next=sample(valid); next.age_ms=8000; await ctx.fn.call(root); check(fields(), ['—','—','—','—']);
  let resolve;
  next=() => new Promise(r => resolve=r);
  const delayed=ctx.fn.call(root); next=sample(zero); await ctx.fn.call(root);
  resolve(sample(valid)); await delayed; check(fields(), ['0','0','0','0']);
  next={ok:true,monitoring:false}; await ctx.fn.call(root); check(root.mirrorCard.style.display,'none'); check(timers.size,0);
  console.log('Traffic JS checks passed: '+checks);
})().catch(err => { console.error(err);process.exitCode=1; });
