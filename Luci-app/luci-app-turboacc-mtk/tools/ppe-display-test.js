'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const src = fs.readFileSync(path.join(__dirname, '../htdocs/luci-static/resources/view/turboacc.js'), 'utf8');
const element = (tag, attrs, children) => ({ attrs, children });
const get = new Function('rpc', 'E', '_', src.slice(0, src.indexOf('return view.extend(')) +
	'return { summary: getPPESummary, render: renderPPEPanel };')({ declare() {} }, element, text => text);

const stat = { PPE_NUM: '2', STATS_VERSION: '2', AVAILABLE_PPE0: '1', ALL_PPE0: '32768',
	AVAILABLE_PPE1: '1', BIND_PPE1: '0', ALL_PPE1: '32768' };
const summary = diff => get.summary({ ...stat, ...diff });
const rows = model => get.render(model).children[1].children;
const label = row => row.children[0].children[1].children;

for (const [bound, pct] of [[0, '0.0000'], [1, '0.0031'], [163, '0.4974'], [164, '0.5005'], [32768, '100.0000']]) {
	const model = summary({ BIND_PPE0: bound });
	assert.equal(model.totalBound, bound);
	assert.equal(model.totalAll, 65536);
	const [row] = rows(model);
	assert.equal(label(row), bound + ' / 32768 (' + pct + '%)');
	assert.equal(row.children[1].children[0].attrs.style, 'width:' + (bound * 100 / 32768) + '%');
}

for (const diff of [{ AVAILABLE_PPE0: '0', BIND_PPE0: '0' }, { AVAILABLE_PPE0: undefined, BIND_PPE0: 42 },
	{}, { ALL_PPE0: 0, BIND_PPE0: 0 }, { BIND_PPE0: 32769 }, { BIND_PPE0: '1x' }]) {
	const model = summary(diff);
	assert.equal(model.totalBound, null);
	assert.equal(model.totalAll, null);
	const [missing, idle] = rows(model);
	assert.equal(label(missing), '暂不可用');
	assert.equal(missing.children.length, 1);
	assert.equal(label(idle), '0 / 32768 (0.0000%)');
}
assert.equal(get.summary({ PPE_NUM: 1, BIND_PPE0: 1, ALL_PPE0: 8192 }).totalBound, 1);
assert.deepEqual(get.summary({ PPE_NUM: 0 }).cards, []);
assert.deepEqual(get.summary({ PPE_NUM: 1000000 }).cards, []);
