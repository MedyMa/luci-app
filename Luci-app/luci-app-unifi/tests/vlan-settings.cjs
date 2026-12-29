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
assert.ok(!rule.read.ubus['luci.unifi'].includes('vlan_restore'));
assert.ok(rule.write.ubus['luci.unifi'].includes('vlan_restore'));
for (const [name, entry] of Object.entries(acl))
    if (name !== 'luci-app-unifi') assert.doesNotMatch(JSON.stringify(entry), /vlan_(status|prepare|restore)/);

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
let current = original, outcome = 'success', request;
const restores = [];
String.prototype.format = function(...values) { return String(this).replace(/%[sd]/g, () => values.shift()); };
const fields = {};
const E = (tag, attrs, children = []) => {
    const events = {};
    const el = { tag, ...attrs, children, isConnected: true, scrollIntoView() {}, appendChild(c) { children.push(c); },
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
        return { ...current };
    };
    if (method === 'vlan_restore') {
        assert.deepEqual(params, ['revision', 'request']);
        return async (revision, token) => {
            assert.equal(revision, current.revision);
            assert.match(token, /^[0-9a-f]{24}$/);
            restores.push(revision);
            request = token;
            if (outcome === 'lost') throw Error('offline');
            return { state: 'working' };
        };
    }
    if (method === 'vlan_progress') return async token => {
        assert.equal(token, request);
        if (outcome === 'rollback') return { state: 'failed', restored: true, error: 'wireless' };
        if (outcome !== 'inconsistent') current = { ...current, revision: 'lan', enabled: false,
            passwall: false, ready: false, can_restore: false, ap_ports: 0 };
        return { state: 'done', action: 'vlan_restore', revision: current.revision, ap_ports: 0 };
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
const open = new Function('L', 'rpc', 'ui', 'E', 'document', '_', 'icon', 'CustomEvent', 'closeSettingsHelp', 'window',
    section('t', 'metric') + section('settingsTitle', 'closeSettingsHelp') +
    section('settingsCategories', 'assistSetting') +
    section('showSaveDialog', 'editModel') + section('vlanBridgeSettings', 'showSettings') + `
    return valid => {
        const error = E('p'), vlan = vlanBridgeSettings(valid);
        const categories = settingsCategories([{ key: 'basic', label: 'Basic', sections: [] }, vlan], error);
        showSaveDialog('Settings', true, categories.form, error, () => { throw Error('unexpected apply'); },
            null, { valid, vlan });
        return { ...categories, vlan, error };
    };`)({ hasViewPermission: () => writable }, rpc, ui, E, { createTextNode: String },
        s => s, s => s, CategoryEvent, () => {}, {
            crypto: require('node:crypto').webcrypto, setTimeout: cb => queueMicrotask(cb)
        });
const field = name => fields['uf-vlan-' + name];

async function main() {
    const { select, form, vlan, error } = open(() => valid);
    const [cancel, , save, refresh, generate] = footer;
    const panel = vlan.sections[0];
    const [, path, inputs, check, restore, message] = panel.children;
    assert.equal(check.class, 'uf-check-field');
    assert.equal(check.children[1].hidden, true);
    assert.match(restore.class, /uf-restore-lan/);
    assert.equal(reads, 0);
    assert.ok(generate.hidden && refresh.hidden);
    select('vlan');
    assert.ok(save.hidden && !generate.hidden && !refresh.hidden && generate.disabled);
    await save.click();
    assert.equal(error.textContent, '');
    await next();
    assert.equal(field('bridge').value, 'East-AP');
    assert.equal(restore.hidden, true); // Legacy adapter, no restore operation.
    field('bridge').value = 'New-AP';
    inputs.dispatchEvent({ type: 'input', target: field('bridge') });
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
    current = { ...original, can_restore: true, auto_apply: true, ap_ports: 3, passwall: true,
        ready: false, fallback: true };
    await refresh.click();
    assert.ok(!restore.hidden && !restore.disabled);
    field('passwall').checked = false;
    field('passwall').dispatchEvent({ type: 'input', target: field('passwall') });
    assert.ok(restore.disabled);
    await restore.click();
    await refresh.click();
    const buttons = footer;
    const decline = restore.click();
    assert.ok(form.disabled && restore.disabled && generate.disabled);
    assert.equal(footer[2].children, 'Restore LAN');
    footer[0].click();
    await decline;
    assert.equal(footer, buttons);
    assert.ok(!form.disabled && !restore.disabled);
    const stale = restore.click();
    valid = false;
    footer[2].click();
    await stale;
    valid = true;
    assert.deepEqual(restores, []);

    async function confirm(mode) {
        outcome = mode;
        const pending = restore.click();
        assert.notEqual(footer, buttons);
        footer[2].click();
        await Promise.all([pending, restore.click(), generate.click()]);
        assert.equal(footer, buttons);
        assert.ok(!form.disabled && !cancel.disabled);
    }
    await confirm('rollback');
    assert.match(message.textContent, /Rolled back/);
    assert.ok(!restore.disabled && !restore.hidden);
    await confirm('inconsistent');
    assert.match(message.textContent, /Unable to confirm/);
    assert.ok(generate.disabled && restore.hidden);
    await refresh.click();
    await confirm('lost');
    assert.match(message.textContent, /back on LAN/);
    assert.ok(restore.hidden && !field('passwall').checked);
    await restore.click();
    assert.deepEqual(restores, ['first', 'first', 'first']);
    assert.equal(writes.length, 2);

    current = { ...original, can_restore: true };
    writable = false;
    const readOnly = open(() => valid);
    readOnly.select('vlan');
    await next();
    assert.equal(footer.length, 4);
    const readPanel = readOnly.vlan.sections[0];
    assert.equal(readPanel.children[2].disabled, true);
    assert.equal(field('passwall').disabled, true);
    assert.ok(!readPanel.children.some(el => el.class?.includes('uf-restore-lan')));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
