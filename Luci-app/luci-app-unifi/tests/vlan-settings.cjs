'use strict';
// Exercise the real UniFi category, footer and editor with synthetic replies.
// No router, UCI writes or network reloads.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const read = name => fs.readFileSync(path.join(__dirname, '..', name), 'utf8');
const source = read('htdocs/luci-static/resources/view/unifi/overview.js');
const acl = JSON.parse(read('root/usr/share/rpcd/acl.d/luci-app-unifi.json'));
const rule = acl['luci-app-unifi'];
assert.ok(rule.read.ubus['luci.unifi'].includes('vlan_status'));
assert.ok(!rule.read.ubus['luci.unifi'].includes('vlan_prepare'));
assert.ok(rule.write.ubus['luci.unifi'].includes('vlan_prepare'));
for (const [name, entry] of Object.entries(acl))
    if (name !== 'luci-app-unifi') assert.doesNotMatch(JSON.stringify(entry), /vlan_(status|prepare)/);

// Test the adapter's policy reader only. The runtime status and generator
// entry points are never sourced. Simulate the bridge MAC without sysfs.
const helper = read('root/usr/lib/be14-ucg/luci-vlan-bridge.sh');
const matcher = helper.slice(helper.indexOf('policy_matches() {'), helper.indexOf('\nstatus() {'));
assert.match(matcher, /^policy_matches\(\)/);
const { spawnSync } = require('node:child_process');
function policyMatches(policy, filtering, proxy, record) {
    const result = spawnSync('/bin/sh', ['-c', matcher + `
        cat() { echo 02:00:00:00:00:01; }
        network=office bridge=East-AP vid=407 current=9 gateway=10.24.7.1
        policy=$1 filtering=$2 proxy=$3
        policy_matches
    `, 'fixture', policy, filtering, proxy], { input: record + '\n', encoding: 'utf8' });
    assert.equal(result.stderr, '');
    assert.ok(result.status === 0 || result.status === 1);
    return result.status === 0;
}
const direct = 'office East-AP 407 9 direct';
const proxied = 'office East-AP 407 9 02:00:00:00:00:01 10.24.7.1 02:00:00:00:00:02 0x1 1 2001:db8:7::/64';
assert.ok(policyMatches('0', '0', '0', direct));
assert.ok(policyMatches('0', '1', '0', 'office East-AP 407 9 bridge'));
assert.ok(policyMatches('1', '1', '1', proxied));
assert.ok(!policyMatches('1', '1', '0', proxied));
assert.ok(!policyMatches('0', '1', '0', direct));
for (const bad of [proxied.replace('2001:db8:7::/64', '-'), proxied.replace('office', 'staff'), proxied.replace('10.24.7.1', '10.24.7.2'),
    proxied.replace(' 9 ', ' 12 '), proxied.replace('01 ', '03 '), 'office East-AP 407 9'])
    assert.ok(!policyMatches('1', '1', '1', bad));

const next = () => new Promise(resolve => setImmediate(resolve));
const original = { network: 'office', bridge: 'East-AP', vid: '407', gateway: '10.24.7.1',
    revision: 'first', enabled: true, passwall: false, ready: true, ap_ports: 1 };
const report = { ...original, vid: 407, age: 10, associated: 1, addresses: 1, scored: 1, fresh: 1 };
String.prototype.format = function(...values) { return String(this).replace(/%[sd]/g, () => values.shift()); };
const fields = {};
const E = (tag, attrs, children = []) => {
    const events = {};
    const el = { tag, ...attrs, children, appendChild(c) { children.push(c); },
        addEventListener(k, cb) { (events[k] ||= []).push(cb); },
        dispatchEvent(e) { for (const cb of events[e.type] || []) cb(e); },
        setAttribute(k, v) { this[k] = v; }, removeAttribute(k) { delete this[k]; }, focus() {} };
    if (el.id) fields[el.id] = el;
    return el;
};
class CategoryEvent { constructor(type, opts) { Object.assign(this, { type }, opts); } }
let writes = [], reads = 0, writable = true, valid = true, footer, failRead = false;
let reply = { ...original, passwall: true, revision: 'second' };
const rpc = { declare({ object, method, params }) {
    assert.equal(object, 'luci.unifi');
    if (method === 'vlan_status') return async () => {
        reads++;
        if (failRead) throw Error('offline');
        return { ...original };
    };
    assert.equal(method, 'vlan_prepare');
    assert.deepEqual(params, ['network', 'bridge', 'vid', 'gateway', 'passwall', 'revision']);
    return async (...args) => { writes.push(args); return reply; };
} };
const ui = { hideModal() {}, showModal(title, children) { footer = children[1].children; } };
function section(from, to) {
    const start = source.indexOf('function ' + from + '(');
    const end = source.indexOf('function ' + to + '(', start);
    assert.ok(start >= 0 && end > start);
    return source.slice(start, end);
}
const open = new Function('L', 'rpc', 'ui', 'E', 'document', '_', 'icon', 'CustomEvent', 'closeSettingsHelp',
    section('t', 'metric') + section('settingsCategories', 'assistSetting') +
    section('showSaveDialog', 'editModel') + section('vlanBridgeSettings', 'showSettings') + `
    return (report, valid) => {
        const error = E('p'), vlan = vlanBridgeSettings(report, valid);
        const categories = settingsCategories([{ key: 'basic', label: 'Basic', sections: [] }, vlan], error);
        showSaveDialog('Settings', true, categories.form, error, () => { throw Error('unexpected apply'); },
            null, { valid, vlan });
        return { ...categories, vlan, error };
    };`)({ hasViewPermission: () => writable }, rpc, ui, E, { createTextNode: String },
        s => s, s => s, CategoryEvent, () => {});
const field = name => fields['uf-vlan-' + name];

async function main() {
    const { select, form, vlan, error } = open(report, () => valid);
    const [cancel, , save, refresh, generate] = footer;
    const panel = vlan.sections[0];
    const [, path, , receipt, inputs, , message] = panel.children;
    assert.equal(reads, 0);
    assert.ok(generate.hidden && refresh.hidden);
    select('vlan');
    assert.ok(save.hidden && !generate.hidden && !refresh.hidden && generate.disabled);
    await save.click();
    assert.equal(error.textContent, '');
    await next();
    assert.equal(field('bridge').value, 'East-AP');
    assert.equal(receipt.hidden, false);
    field('bridge').value = 'New-AP';
    inputs.dispatchEvent({ type: 'input', target: field('bridge') });
    assert.equal(receipt.hidden, true);
    assert.equal(path.children[2].children[1].textContent, 'New-AP');
    select('basic');
    assert.ok(!save.hidden && generate.hidden && refresh.hidden);
    await generate.click();
    select('vlan');
    assert.equal(reads, 1);
    assert.equal(field('bridge').value, 'New-AP');
    for (const [key, bad] of [['bridge', '../bad'], ['bridge', 'br-wan'], ['bridge', 'rai0'],
        ['network', 'a-b'], ['network', 'lan'], ['vid', '1'], ['vid', '4095'], ['vid', '0030'],
        ['gateway', '10.24.7.255'], ['gateway', '127.0.0.1'], ['gateway', '10.024.7.1']]) {
        field(key).value = bad;
        await generate.click();
        assert.equal(field(key)['aria-invalid'], 'true');
        assert.equal(writes.length, 0);
        field(key).value = original[key];
        inputs.dispatchEvent({ type: 'input', target: field(key) });
    }
    field('passwall').checked = true;
    const saving = generate.click();
    assert.ok(form.disabled && cancel.disabled && generate.disabled && refresh.disabled);
    await Promise.all([saving, generate.click(), refresh.click()]);
    assert.ok(!form.disabled && !cancel.disabled && !generate.disabled);
    assert.deepEqual(writes, [['office', 'East-AP', '407', '10.24.7.1', '1', 'first']]);
    assert.equal(receipt.hidden, true);
    assert.equal(reads, 1);
    reply = { error: 'conflict' };
    field('passwall').checked = false;
    await generate.click();
    assert.deepEqual(writes[1].slice(-2), ['0', 'second']);
    assert.match(message.textContent, /changed/);
    assert.ok(generate.disabled && !refresh.disabled);
    await generate.click();
    assert.equal(writes.length, 2);
    failRead = true;
    await refresh.click();
    assert.ok(generate.disabled && !refresh.disabled);
    failRead = false;
    await refresh.click();
    assert.equal(generate.disabled, false);
    valid = false;
    await generate.click();
    assert.equal(writes.length, 2);
    valid = true;
    writable = false;
    const readOnly = open({ ...report, age: 120 }, () => valid);
    readOnly.select('vlan');
    await next();
    assert.equal(footer.length, 4);
    assert.equal(readOnly.vlan.sections[0].children[3].hidden, true);
    assert.equal(readOnly.vlan.sections[0].children[4].disabled, true);
}
main().catch(error => { console.error(error); process.exitCode = 1; });
