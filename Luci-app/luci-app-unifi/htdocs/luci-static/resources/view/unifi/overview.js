'use strict';
'require view';
'require rpc';
'require poll';
'require ui';

const getStatus = rpc.declare({ object: 'luci.unifi', method: 'status', nobatch: true, params: ['radio_details', 'client_details'], expect: { '': {} } });
const configure = rpc.declare({ object: 'luci.unifi', method: 'configure', nobatch: true, params: ['previous', 'settings'], expect: { '': {} } });
const recoverAdoption = rpc.declare({ object: 'luci.unifi', method: 'recover_adoption', nobatch: true, params: ['url', 'mac'], expect: { '': {} } });
const gatewayInfo = rpc.declare({ object: 'luci.unifi', method: 'gateway_info', nobatch: true, expect: { '': {} } });
const gatewayChange = rpc.declare({ object: 'luci.unifi', method: 'gateway_change', nobatch: true, params: ['action', 'value'], expect: { '': {} } });
const getDirect = rpc.declare({ object: 'luci.unifi', method: 'direct_info', expect: { '': {} } });
const applyDirect = rpc.declare({ object: 'luci.unifi', method: 'direct_apply', nobatch: true, params: ['change'], expect: { '': {} } });
const directProgress = rpc.declare({ object: 'luci.unifi', method: 'direct_progress', params: ['request'], expect: { '': {} } });
const setModel = rpc.declare({ object: 'luci.unifi', method: 'set_model', nobatch: true, params: ['mac', 'previous', 'model', 'revision'], expect: { '': {} } });
const bands = { ng: '2.4 GHz', na: '5 GHz', '6e': '6 GHz' };
const unknown = '—';

let stylesheetReady;
function loadStylesheet() {
	if (!stylesheetReady) {
		const link = E('link', { rel: 'stylesheet', href: L.resource('view/unifi/style.css') + '?v=2.0-r77' });
		stylesheetReady = new Promise(resolve => {
			const timer = setTimeout(() => {
				link.onload = link.onerror = null;
				link.remove();
				stylesheetReady = null;
				resolve();
			}, 3000);
			link.onload = () => { clearTimeout(timer); resolve(); };
			link.onerror = () => {
				clearTimeout(timer);
				link.remove();
				stylesheetReady = null;
				resolve();
			};
		});
		document.head.appendChild(link);
	}
	return stylesheetReady;
}

function t(value) {
	return document.createTextNode(value == null || value === '' ? unknown : String(value));
}

function div(cls, children) {
	return E('div', { 'class': cls }, children);
}

function btn(label, cls, action) {
	return E('button', { type: 'button', 'class': cls, click: action }, t(label));
}

function metric(label, value) {
	return div('uf-metric', [E('dt', {}, t(label)), E('dd', {}, t(value))]);
}

function chip(label, tone) {
	return E('span', { 'class': 'uf-chip ' + (tone || '') }, [E('i'), t(label)]);
}

function bytes(n) {
	if (!Number.isFinite(n)) return unknown;
	const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
	const index = Math.min(units.length - 1, Math.floor(Math.log2(Math.max(1, n)) / 10));
	return (n / Math.pow(1024, index)).toLocaleString(undefined, { maximumFractionDigits: 1 }) + ' ' + units[index];
}

function phyRate(kbps) {
	return Number.isFinite(kbps) && kbps > 0
		? (kbps / 1000).toLocaleString(undefined, { maximumFractionDigits: 1 }) + ' Mbps' : unknown;
}

function linkRates(c) {
	const lines = [];
	for (const dir of ['rx', 'tx']) {
		const value = phyRate(c[dir + '_rate']);
		lines.push(E(dir === 'rx' ? 'div' : 'small', {}, t(dir.toUpperCase() + ' ' + value)));
		if (value !== unknown) {
			if (dir === 'rx' && c.rx_width_mhz === 320 && c.rx_allocation_mhz === 240)
				lines.push(E('small', {}, t('240 MHz · 3×996 RU')));
			continue;
		}

		const issue = c[dir + '_rate_issue'];
		if (issue === 'invalid_cck') {
			lines.push(E('small', {}, t(_('Invalid CCK sample'))));
			continue;
		}
		if (issue !== 'mu_no_ru' && issue !== 'tb_no_ru') continue;
		const mcs = c[dir + '_mcs'], nss = c[dir + '_nss'], width = c[dir + '_width_mhz'];
		const type = issue === 'mu_no_ru' ? 'MU' : 'TB';
		lines.push(E('small', {}, t(_('%s · RU unknown').format(type))));
		if (Number.isInteger(mcs) && mcs >= 0 && Number.isInteger(nss) && nss > 0 && width > 0)
			lines.push(E('small', {}, t('MCS ' + mcs + ' · ' + nss + 'SS · ' + width + ' MHz')));
	}
	if (c.mld_mac && c.rx === 0 && c.tx === 0)
		lines.push(E('small', {}, t(_('No data bytes recorded'))));
	return lines;
}

function traffic(aps, key) {
	return aps.length && aps.every(a => Number.isFinite(a[key]))
		? bytes(aps.reduce((total, ap) => total + ap[key], 0)) : unknown;
}

function trafficPair(aps) {
	return E('span', { 'class': 'uf-traffic-pair' }, [
		E('span', { title: _('Wireless RX total') }, t('RX ' + traffic(aps, 'rx'))),
		E('span', { title: _('Wireless TX total') }, t('TX ' + traffic(aps, 'tx')))
	]);
}

function recentInform(d) {
	return Number.isFinite(d.inform_age) && d.inform_age >= 0 && d.inform_age <= 120;
}

function connection(d) {
	if (!d.settings.enabled) return [_('Disabled'), ''];
	if (!d.running) return [_('Agent stopped'), 'warn'];
	if (d.state_error) return [_('Check adoption'), 'warn'];
	if (!d.paired) return [_('Awaiting adoption'), 'warn'];
	if (d.adoption_recovery === 'requested') return [_('Retrying adoption'), 'warn'];
	if (d.adoption_recovery === 'available') return [_('Inform returned HTTP %s').format(400), 'warn'];
	if (recentInform(d)) return [_('Connected'), 'ok'];
	if (Number.isInteger(d.inform_error)) return [_('Inform returned HTTP %s').format(d.inform_error), 'warn'];
	if (d.inform_error === 'reply') return [_('Invalid inform response'), 'warn'];
	if (d.inform_error === 'transport') return [_('Inform connection failed'), 'warn'];
	return [d.last_inform ? _('Paired · response overdue') : _('Paired · awaiting response'), 'warn'];
}

// Apple model identifiers published at support.apple.com/102852.
const macMiniModels = new Map([
	['Mac16,10', 'Mac mini (2024)'], ['Mac16,11', 'Mac mini (2024)'],
	['Mac14,3', 'Mac mini (2023)'], ['Mac14,12', 'Mac mini (2023)'],
	['Macmini9,1', 'Mac mini (M1, 2020)']
]);

const clientShapes = [
	// A product family may include several form factors. Resolve known models first.
	['tablet', /\b(?:(?:yoga|legion)[ -]?tab|magic[ -]?pad)(?:[ -]?\d{1,2})?\b/i],
	['watch', /\bmagic[ -]?watch(?:[ -]?\d{1,2})?\b/i],
	['desktop', /\b(?:yoga[ -]?aio(?:[ -]?\d{1,2}i?)?|matestation)\b/i],
	['endpoint', /\bmateview\b/i],
	['phone', /\bhonor[ -]?magic[ -]?(?:v[ -]?)?\d{1,2}\b/i],
	['watch', /\b(?:apple[ -]?watch|galaxy[ -]?watch|huawei[ -]?watch|honor[ -]?watch|(?:mi|redmi|xiaomi)[ -]?(?:watch|band)|fitbit|garmin[ -]?(?:venu|forerunner|fenix)|watch[ -]?gt\d*)\b|手表|手环/i],
	['tablet', /\b(?:ipad(?:[ -]?(?:air|mini|pro))?(?:[ -]?\d{1,2})?|tablet|galaxy[ -]?tab|(?:huawei[ -]?)?matepad|(?:honor|xiaomi|redmi|lenovo|mi)[ -]?pad|xiaoxin[ -]?pad|(?:thinkpad[ -]?)?x12[ -]?detachable)\b|平板|小新[ -]?pad/i],
	['laptop', /\b(?:macbook(?:[ -]?(?:air|pro))?|thinkpad|thinkbook|ideapad|yoga|legion[ -]?(?:5|7|pro|slim)|matebook|magicbook|redmi[ -]?book|mi[ -]?notebook|xiaomi[ -]?book|laptop|notebook)\b|笔记本|拯救者|小新[ -]?(?:pro|air)/i],
	['speaker', /\b(?:homepod|audioaccessory|speaker|sonos|sound[ -]?box)\b|音箱/i],
	['television', /\b(?:apple[ -]?tv|smart[ -]?tv|chromecast|(?:xiaomi|redmi|mi|huawei|honor)[ -]?(?:tv|vision))\b|电视|智慧屏/i],
	['phone', /\b(?:iphone(?:[ -]?\d{1,2}(?:[ -]?(?:pro(?:[ -]?max)?|mini|max|plus|e))?)?|smartphone|pixel[ -]?\d{1,2}(?:a|pro|fold|\b)|(?:(?:galaxy|samsung)[ -]?)?z[ -]?(?:flip|fold)(?:[ -]?\d{1,2})?|(?:galaxy|samsung)[ -]?(?:flip|fold|[sa][ -]?\d{1,2}|note[ -]?\d{1,2})|sm[ -]?[fsan]\d{3,4}[a-z0-9]*|(?:huawei[ -]?)?(?:mate[ -]?(?:x[ -]?)?\d{1,2}|pura[ -]?\d{1,2}|nova[ -]?\d{1,2})|huawei[ -]?p[ -]?\d{1,2}|(?:xiaomi|mi|redmi|poco|honor)[ -]?(?:note[ -]?\d{1,2}|[kxmfc][ -]?\d{1,2}|\d{1,2})(?:[ -]?(?:pro|ultra|lite|plus|t|s))?|redmi[ -]?(?:turbo|note)[ -]?\d{1,2}|(?:xiaomi|mi)[ -]?mix(?:[ -]?(?:fold|flip|\d{1,2}))?|oneplus[ -]?\d{1,2})\b|手机|华为[ -]?(?:mate|pura|p[ -]?\d{1,2}\b|nova|畅享)|荣耀[ -]?(?:magic|数字|畅玩)|小米[ -]?\d|红米[ -]?(?:note|k|turbo)/i],
	['desktop', /\b(?:imac|mac[ -]?(?:mini|studio|pro)|desktop|workstation|thinkcentre|thinkstation|ideacentre|optiplex)\b|台式|工作站/i]
];

// Keep the glyphs in the view so they are ready for the first styled frame.
const iconSymbols = new DOMParser().parseFromString(`<svg xmlns="http://www.w3.org/2000/svg">
  <symbol id="ubiquiti" viewBox="48 52 160 160">
    <g fill="#006fff" stroke="none">
      <path d="M187.998 67h-7.999v7.999h7.999V67Z"/>
      <path d="M160.01 123.02v-16.026l.004.005h15.993v15.997H192v5.071c0 5.861-.498 12.806-1.644 18.26-.642 3.048-1.615 6.077-2.756 8.986-1.169 2.976-2.516 5.827-3.982 8.382a62.78 62.78 0 0 1-6.695 9.547l-.136.158-.224.262c-.617.724-1.227 1.44-1.898 2.139a63.215 63.215 0 0 1-2.415 2.415c-10.237 9.859-23.575 16.017-37.521 17.431-1.678.172-5.047.35-6.729.35-1.687-.005-5.051-.178-6.729-.35-13.946-1.414-27.284-7.577-37.52-17.431a63.155 63.155 0 0 1-2.416-2.415c-.704-.729-1.339-1.477-1.98-2.233l-.002-.002-.276-.324a62.662 62.662 0 0 1-6.695-9.547c-1.466-2.559-2.813-5.406-3.983-8.382-1.14-2.909-2.113-5.938-2.755-8.986-1.146-5.459-1.644-12.399-1.644-18.26V68.002h31.99v55.018s0 4.218.053 5.598l.012.322v.002c.067 1.785.133 3.534.319 5.274.527 4.941 1.62 9.628 3.872 13.592.652 1.145 1.313 2.257 2.104 3.311 4.812 6.417 12.135 11.234 21.27 12.576 1.087.158 3.282.297 4.38.297 1.098 0 3.292-.139 4.38-.297 9.135-1.342 16.458-6.159 21.27-12.576.795-1.054 1.452-2.166 2.104-3.311 2.252-3.964 3.345-8.651 3.872-13.592.186-1.744.252-3.495.319-5.284l.012-.314c.053-1.38.053-5.598.053-5.598Z"/>
      <path d="M164.002 79h12v11.996H192v15.998h-15.998V91.001h-12v-12Z"/>
    </g>
  </symbol>
  <symbol id="timer" viewBox="0 0 24 24">
    <circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>
  </symbol>
  <symbol id="refresh" viewBox="0 0 24 24">
    <path d="M20.4 9A8.8 8.8 0 0 0 5.3 6.1L3.1 8.5m0-5v5h5M3.6 15a8.8 8.8 0 0 0 15.1 2.9l2.2-2.4m0 5v-5h-5"/>
  </symbol>
  <symbol id="clients" viewBox="0 0 24 24">
    <path fill="currentColor" fill-opacity=".12" stroke="none" d="M3 4.7h14.4v10.4H3zM16.8 10.2h4v9.6h-4z"/>
    <path d="M12.8 15.5H3.1a1.1 1.1 0 0 1-1.1-1.1V5.5a1.1 1.1 0 0 1 1.1-1.1h13.4a1.1 1.1 0 0 1 1.1 1.1v1.7M7.5 19.2h5.2m-3.7-3.7v3.7"/>
    <rect x="15.3" y="9.3" width="6.7" height="11.3" rx="1.6"/>
    <path d="M18 18.6h1.3" stroke-width="1.25"/>
  </symbol>
  <symbol id="wire" viewBox="0 0 24 24">
    <path fill="currentColor" fill-opacity=".13" stroke="none" d="M3 4.6h18v12.9h-4.1v2.1H7.1v-2.1H3z"/>
    <path d="M4 4.4h16a1 1 0 0 1 1 1v11.1a1 1 0 0 1-1 1h-3.2v2.1H7.2v-2.1H4a1 1 0 0 1-1-1V5.4a1 1 0 0 1 1-1ZM6.9 7.5v3.2m3.4-3.2v3.2m3.4-3.2v3.2m3.4-3.2v3.2"/>
  </symbol>
  <symbol id="receive" viewBox="0 0 24 24"><path d="M12 2.9v11.3m-4.4-4.3 4.4 4.4 4.4-4.4M4.2 14.8v4.3a1.7 1.7 0 0 0 1.7 1.7h12.2a1.7 1.7 0 0 0 1.7-1.7v-4.3"/></symbol>
  <symbol id="send" viewBox="0 0 24 24"><path d="M12 14.5V3.2M7.6 7.6 12 3.2l4.4 4.4M4.2 14.8v4.3a1.7 1.7 0 0 0 1.7 1.7h12.2a1.7 1.7 0 0 0 1.7-1.7v-4.3"/></symbol>
  <symbol id="radio" viewBox="0 0 24 24">
    <path d="M5.8 4.8a9.4 9.4 0 0 0 0 14.4m12.4-14.4a9.4 9.4 0 0 1 0 14.4M8.5 7.8a5.4 5.4 0 0 0 0 8.4m7-8.4a5.4 5.4 0 0 1 0 8.4"/>
    <circle cx="12" cy="12" r="1.7" fill="currentColor" stroke="none"/>
  </symbol>
  <symbol id="controller" viewBox="0 0 24 24">
    <path d="M12 6v3M8.9 14.1l-3.2 2M15.1 14.1l3.2 2"/>
    <circle cx="12" cy="3.9" r="2"/><circle cx="4.1" cy="17.4" r="2"/><circle cx="19.9" cy="17.4" r="2"/>
    <path d="m12 8.4 3.6 2.1v4.1L12 16.7l-3.6-2.1v-4.1z" fill="currentColor" fill-opacity=".18"/>
  </symbol>
  <symbol id="phone" viewBox="0 0 24 24">
    <rect x="6.1" y="2" width="11.8" height="20" rx="2.8" fill="currentColor" fill-opacity=".12"/>
    <path d="M9.8 4.5h4.4m-3.9 15.1h3.4" stroke-width="1.4"/>
  </symbol>
  <symbol id="tablet" viewBox="0 0 24 24">
    <rect x="3.9" y="2.4" width="16.2" height="19.2" rx="2.5" fill="currentColor" fill-opacity=".12"/>
    <circle cx="12" cy="4.5" r=".68" fill="currentColor" stroke="none"/>
    <path d="M10.1 19.2h3.8" stroke-width="1.3"/>
  </symbol>
  <symbol id="laptop" viewBox="0 0 24 24">
    <rect x="4.15" y="4.25" width="15.7" height="11.8" rx="1.6" fill="currentColor" fill-opacity=".12"/>
    <path d="m3.9 16.1-2.3 2.5c-.4.5-.1 1.2.6 1.2h19.6c.7 0 1-.7.6-1.2l-2.3-2.5M9.7 17.7h4.6" stroke-width="1.5"/>
  </symbol>
  <symbol id="desktop" viewBox="0 0 24 24">
    <rect x="2.2" y="3.8" width="19.6" height="13.5" rx="1.8" fill="currentColor" fill-opacity=".12"/>
    <path d="M2.9 14.2h18.2M9.7 17.5l-.5 2.8m5.1-2.8.5 2.8M7.4 20.5h9.2"/>
  </symbol>
  <symbol id="speaker" viewBox="0 0 24 24">
    <rect x="5.4" y="2.3" width="13.2" height="19.4" rx="3" fill="currentColor" fill-opacity=".12"/>
    <circle cx="12" cy="14.3" r="3.55"/><circle cx="12" cy="6.9" r="1.05" fill="currentColor" stroke="none"/>
  </symbol>
  <symbol id="television" viewBox="0 0 24 24">
    <rect x="1.8" y="4.2" width="20.4" height="13.5" rx="1.65" fill="currentColor" fill-opacity=".12"/>
    <path d="m6.5 17.9-1.6 2.2m12.6-2.2 1.6 2.2"/>
  </symbol>
  <symbol id="watch" viewBox="0 0 24 24">
    <rect x="6" y="6" width="12" height="12" rx="3" fill="currentColor" fill-opacity=".12"/>
    <path d="M9 6V2.5h6V6M9 18v3.5h6V18M12 9.5v3l2 1.5M18 10h1.5"/>
  </symbol>
  <symbol id="endpoint" viewBox="0 0 24 24">
    <rect x="5" y="5" width="14" height="14" rx="3.4" fill="currentColor" fill-opacity=".12"/>
    <rect x="9.1" y="9.1" width="5.8" height="5.8" rx="1.2"/>
    <path d="M9 2.5v2m6-2v2m4.5 4.5h2m-2 6h2M9 19.5v2m6-2v2M2.5 9h2m-2 6h2" stroke-width="1.4"/>
  </symbol>
</svg>`, 'image/svg+xml');

function icon(name) {
	const symbol = iconSymbols.getElementById(name);
	const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
	svg.setAttribute('viewBox', symbol.getAttribute('viewBox'));
	svg.setAttribute('width', '20');
	svg.setAttribute('height', '20');
	svg.setAttribute('fill', 'none');
	svg.setAttribute('stroke', 'currentColor');
	svg.setAttribute('aria-hidden', 'true');
	svg.setAttribute('focusable', 'false');
	svg.setAttribute('class', 'uf-icon');
	for (const shape of symbol.children)
		svg.appendChild(document.importNode(shape, true));
	return svg;
}

// DNS-SD can return an Apple hardware identifier rather than a product name.
// A generic Mac identifier only establishes a form factor when the exact model is known.
const appleIdentifierKinds = new Map([
	['iphone', 'phone'], ['ipad', 'tablet'], ['watch', 'watch'],
	['appletv', 'television'], ['applewatch', 'watch'],
	['macbook', 'laptop'], ['macbookair', 'laptop'], ['macbookpro', 'laptop'],
	['imac', 'desktop'], ['imacpro', 'desktop'], ['macmini', 'desktop'],
	['macpro', 'desktop'], ['macstudio', 'desktop'],
	['audioaccessory', 'speaker'], ['homepod', 'speaker']
]);

function clientKind(value, hostname = false) {
	if (typeof value !== 'string') return;
	const hint = value.trim();
	// Ignore DNS suffixes but keep display text such as "Mac.lan (Mac mini)".
	const subject = hostname ? hint.replace(/\.[^\s()]*/g, '') : hint;
	const id = /^([a-z]+)(\d{1,3},\d{1,3})$/i.exec(subject);
	if (id) {
		const family = id[1].toLowerCase();
		if (family === 'mac' && macMiniModels.has('Mac' + id[2])) return 'desktop';
		return appleIdentifierKinds.get(family);
	}
	if (hostname) {
		const personal = /^[a-z0-9_-]*?(iphone|ipad)\d{0,2}$/i.exec(subject);
		if (personal) return personal[1].toLowerCase() === 'iphone' ? 'phone' : 'tablet';
	}
	return clientShapes.find(([, pattern]) => pattern.test(subject))?.[0];
}

function clientMark(client) {
	// The reported model takes precedence over the local hostname. This is a display hint only.
	const kind = clientKind(client.model) || clientKind(client.name, true) || 'endpoint';
	return E('span', { 'class': 'uf-client-mark', 'data-kind': kind }, [icon(kind)]);
}

function rate(link) {
	if (!link || !Number.isFinite(link.speed) || link.speed <= 0) return unknown;
	return link.speed >= 1000 ? (link.speed / 1000).toLocaleString() + ' GbE' : link.speed + ' Mb/s';
}

function subtitle(d) {
	return [d.hostname || _('Access point management'), d.model].filter(Boolean).join(' · ');
}

function summaryMetric(label, cls, glyph) {
	return div('uf-metric ' + cls, [E('dt', {}, [icon(glyph), t(label)]), E('dd', {}, t(unknown))]);
}

function setMetric(metric, value) {
	const cell = metric.lastElementChild;
	const text = String(value ?? unknown);
	if (cell.textContent === text) return;
	const space = text.lastIndexOf(' ');
	if (space < 0) cell.textContent = text;
	else cell.replaceChildren(t(text.slice(0, space)), E('span', { 'class': 'uf-unit' }, t(text.slice(space))));
}

function summaryCard(reload, openSettings) {
	const buttons = [E('button', { type: 'button', 'class': 'uf-cmd uf-icon-only',
		title: _('Refresh'), 'aria-label': _('Refresh'), click: reload }, [icon('refresh')])];
	const settings = L.hasViewPermission() !== false ? btn(_('Settings'), 'btn cbi-button cbi-button-apply', openSettings) : null;
	if (settings) {
		settings.disabled = true;
		buttons.push(settings);
	}
	const caption = E('p', { role: 'status' });
	const mast = div('uf-mast', [div('uf-id', [
		div('uf-mark', [icon('ubiquiti')]),
		div('uf-title', [E('h2', {}, t('UniFi')), caption])
	]), div('uf-actions', buttons)]);
	const total = summaryMetric(_('Wireless clients'), 'uf-total', 'clients');
	const speed = summaryMetric(_('Wired uplink'), 'uf-speed', 'wire');
	const rx = summaryMetric(_('Wireless RX total'), 'uf-rx', 'receive');
	const tx = summaryMetric(_('Wireless TX total'), 'uf-tx', 'send');
	const metrics = E('dl', { 'class': 'uf-metrics' }, [total, speed, rx, tx]);
	const node = E('section', { 'class': 'uf-card uf-hero uf-summary' }, [mast, metrics]);

	return { node, loading() {
		caption.textContent = _('Loading…');
		metrics.setAttribute('aria-busy', 'true');
	}, update(d, stale, sampledAt) {
		const message = d ? subtitle(d) + (stale ? ' · ' + _('Last successful local snapshot') + ' ' + new Date(sampledAt).toLocaleTimeString() : '') : _('Unable to read the UniFi agent.');
		if (caption.textContent !== message) caption.textContent = message;
		metrics.removeAttribute('aria-busy');
		if (settings) settings.disabled = !reload.hasSettings();
		if (!d) return;
		if (d.radio_error) caption.textContent = message + ' · ' + _('Radio data unavailable');
		const aps = d.radio_error || d.radios.some(r => r.incomplete_associations || r.up == null) ? [] : d.radios.flatMap(r => r.aps);
		setMetric(total, d.total);
		setMetric(speed, rate(d.uplink));
		setMetric(rx, traffic(aps, 'rx'));
		setMetric(tx, traffic(aps, 'tx'));
	} };
}

function controllerAddress(url) {
	try { return new URL(url).host; } catch { return unknown; }
}

function topologyNode(glyph, title, address) {
	return div('uf-device uf-' + glyph, [div('uf-node-mark', [icon(glyph)]),
		E('strong', {}, t(title)), E('small', { dir: 'ltr' }, t(address))]);
}

function reportedVersion(d) {
	return d.last_version || d.settings.firmware_version || d.default_version;
}

function hostState(d) {
	if (!d.settings.enabled || !d.settings.wired_host) return _('Disabled');
	const host = d.wired_host || {};
	if (host.state === 'leased' && host.ip) return host.ip;
	if (host.state === 'dhcp') return _('Waiting for DHCP');
	if (host.state === 'retrying') return _('Retrying DHCP');
	if (host.state === 'starting') return _('Awaiting wired client status');
	if (host.state === 'stopped') return _('Wired client stopped');
	if (host.state === 'error') return _('Interface unavailable');
	return _('Waiting for Ethernet');
}

function gatewayState(d) {
	const host = d.wired_host || {};
	if (!d.settings.enabled || !d.settings.wired_host) return _('Disabled');
	if (host.state === 'dhcp' || host.state === 'retrying') return _('Waiting for a lease to check the gateway');
	if (host.state !== 'leased') return hostState(d);
	if (typeof host.gateway_reachable === 'boolean') {
		const result = host.gateway_reachable ? _('Gateway replied') : _('No ping response');
		return host.gateway ? host.gateway + ' · ' + result : result;
	}
	if (host.probe_error) return _('Gateway probe unavailable');
	return host.gateway ? _('Checking gateway') : _('No gateway in DHCP lease');
}

function confirmRecovery(d, reload) {
	const valid = reload.capture();
	const error = E('p', { 'class': 'uf-error', role: 'alert' });
	const cancel = btn(_('Cancel'), 'btn cbi-button', ui.hideModal);
	const retry = btn(_('Retry adoption'), 'btn cbi-button cbi-button-apply', async () => {
		if (retry.disabled) return;
		if (!valid()) {
			error.textContent = _('Refresh to check the current adoption status.');
			return;
		}
		retry.disabled = cancel.disabled = true;
		try {
			const reply = await recoverAdoption(d.settings.inform_url, d.mac);
			if (reply.requested) {
				ui.hideModal();
				await reload(true);
				return;
			}
			error.textContent = reply.error === 'busy' ? _('Another configuration is still being applied. Please try again.') :
				_('Refresh to check the current adoption status.');
		} catch {
			error.textContent = _('Refresh to check the current adoption status.');
		} finally {
			retry.disabled = cancel.disabled = false;
		}
	});
	ui.showModal(_('Retry adoption'), [
		helpLine(_('Allow %s to adopt E7 (%s) again for the next five minutes?').format(controllerAddress(d.settings.inform_url), d.mac)),
		helpLine(_('If E7 appears as pending in UniFi Network, select Adopt.')), error, div('right', [cancel, t(' '), retry])
	]);
}

function topology(d, stale, reload) {
	const port = d.uplink?.name;
	const [status, tone] = stale ? [_('Refresh failed · showing last data'), 'warn'] : connection(d);
	const online = tone === 'ok' && d.uplink?.up !== false;
	const linkRate = d.uplink?.up === false ? _('Down') : rate(d.uplink);
	const connectionLabel = port ? [port, linkRate].filter(x => x !== unknown).join(' · ') : _('Inform');
	const graph = div('uf-graph' + (online ? ' uf-online' : ''), [
		topologyNode('controller', _('Controller'), controllerAddress(d.settings.inform_url)),
		E('div', { 'class': 'uf-edge' + (d.uplink?.up ? ' uf-carrier' : ''), title: _('R4 uplink') }, [
			E('span', { 'class': 'uf-edge-label', title: connectionLabel }, t(connectionLabel)),
			E('span', { 'class': 'uf-rail', 'aria-hidden': 'true' }, [
				E('i', { 'class': 'uf-report' }), E('i', { 'class': 'uf-reply' })])
		]),
		topologyNode('radio', 'BPI-R4 · BE14', d.ip)
	]);
	// Keep the pulse in phase when fresh telemetry rebuilds the graph.
	if (online) graph.style.setProperty('--uf-phase', -Math.round(performance.now()) + 'ms');
	return E('section', { 'class': 'uf-card uf-topology' }, [
		div('uf-card-head', [E('h3', {}, t(_('Network topology'))),
			!stale && d.adoption_recovery === 'available' && L.hasViewPermission() !== false
				? div('uf-actions', [chip(status, tone), btn(_('Retry adoption'), 'btn cbi-button', () => confirmRecovery(d, reload))])
				: chip(status, tone)]),
		graph,
		...(d.settings.wired_host && d.settings.enabled ? [div('uf-host', [
			icon('wire'), E('strong', {}, t(_('BPI-R4 wired client'))),
			E('small', { dir: 'auto' }, t(hostState(d)))
		])] : [])
	]);
}

function distribution(d, active, select, current) {
	const radio = new Map(d.radios.map(r => [r.band, r]));
	const keys = Object.keys(bands);
	const complete = keys.every(k => Number.isInteger(radio.get(k)?.links) && radio.get(k).links >= 0);
	const count = complete ? keys.reduce((sum, k) => sum + radio.get(k).links, 0) : null;
	const arcs = [];
	let used = 0;
	const legend = Object.entries(bands).map(([key, title]) => {
		const r = radio.get(key);
		const aps = r?.aps || [];
		const channel = r?.up == null ? _('Unavailable') : !r.up ? _('Radio down') : r.channel;
		const width = r?.up && (operatingWidth(r) || (r.configured && _('Configured %s').format(r.configured)));
		const share = count ? r.links / count : 0;
		if (share > 0) {
			const start = used;
			used += r.links;
			arcs.push('var(--uf-band-' + key + ') ' + (100 * start / count) + '% ' + (100 * used / count) + '%');
		}
		return E('button', { type: 'button', 'class': 'uf-legend-row', 'data-band': key,
			'aria-pressed': String(active === key), click: () => select(key) }, [
			E('span', { 'class': 'uf-band-id' }, [
				E('strong', { 'class': 'uf-band-name' }, [E('i', { 'aria-hidden': 'true' }), t(title)]),
				...(aps.length ? [E('span', { 'class': 'uf-band-aps' }, aps.map(ap =>
					E('span', { 'class': 'uf-band-ap' }, [
						E('span', { dir: 'ltr' }, t(ap.ifname)), E('bdi', {}, t(ap.ssid))
					])))] : [])
			]),
			E('span', { 'class': 'uf-band-channel' }, [
				...(r?.up ? [E('span', { 'class': 'uf-compact-label' }, t(_('Channel') + ' '))] : []),
				t(channel), ...(width ? [E('small', {}, t(width))] : [])
			]),
			E('span', { 'class': 'uf-band-count', title: _('Associated radio links') }, [
				E('span', { 'class': 'uf-band-meter', 'aria-hidden': 'true' }, [
					E('i', { style: 'width:' + (100 * share) + '%' })]), t(r?.links)])
		]);
	});
	const ring = div('uf-ring', [
		E('i', { 'class': 'uf-ring-fill', 'aria-hidden': 'true',
			style: arcs.length ? 'background-image:conic-gradient(' + arcs.join(',') + ')' : '' }),
		div('uf-ring-value', [E('b', {}, t(count)), E('small', {}, t(_('Radio links')))])
	]);
	const apCount = d.radios.reduce((n, r) => n + r.aps.length, 0);
	const caption = !d.radio_error && keys.every(k => typeof radio.get(k)?.up === 'boolean' && !radio.get(k).incomplete_associations)
		? _('%s / 3 radios up').format(d.radios.filter(r => r.up).length) + ' · ' +
			N_(apCount, '%d AP interface', '%d AP interfaces').format(apCount)
		: _('Unavailable');
	if (current) {
		current.querySelector('.uf-caption').textContent = caption;
		const previous = current.querySelector('.uf-ring');
		if (!previous.isEqualNode(ring)) previous.replaceWith(ring);
		current.querySelectorAll('.uf-legend-row').forEach((row, i) => {
			row.setAttribute('aria-pressed', legend[i].getAttribute('aria-pressed'));
			if (!row.isEqualNode(legend[i])) row.replaceChildren(...legend[i].childNodes);
		});
		return current;
	}
	return E('section', { 'class': 'uf-card uf-composition' }, [
		div('uf-card-head', [E('h3', {}, t(_('Band distribution'))),
			E('small', { 'class': 'uf-caption' }, t(caption))]),
		div('uf-composition-body', [ring, div('uf-legend', [
			E('div', { 'class': 'uf-band-columns', 'aria-hidden': 'true' }, [
				_('Band / SSID'), _('Channel / width'), _('Radio links')
			].map(label => E('span', {}, t(label)))), ...legend
		])])]);
}

function devices(d) {
	const link = d.uplink || {};
	const group = (title, items) => E('section', { 'class': 'uf-detail-record' }, [
		E('h4', {}, t(title)), E('dl', { 'class': 'uf-facts' }, items)
	]);
	return div('uf-record-grid', [
		group(_('Device identity'), [metric(_('Hardware'), d.board), metric(_('Operating system'), d.system),
			metric(_('UniFi model'), d.model), metric(_('Reported firmware'), reportedVersion(d))]),
		group(_('Wired uplink'), [metric(_('Ethernet port'), link.name),
			metric(_('Negotiated link'), link.name && link.up === false ? _('Down') : rate(link)),
			metric(_('BPI-R4 wired client'), hostState(d)), ...(d.settings.wired_host ? [
				metric(_('Wired client MAC'), d.wired_host?.mac?.toUpperCase()), metric(_('Wired gateway check'), gatewayState(d))
			] : [])]),
		group(_('Controller connection'), [
			metric(_('Management interface'), [d.settings.management_network, d.management_device].filter(Boolean).join(' · ')),
			metric(_('Management MAC'), d.mac?.toUpperCase()),
			metric(_('Last inform response'), d.last_inform ? new Date(d.last_inform * 1000).toLocaleTimeString() : unknown)
		])
	]);
}

function muDirections(config, key) {
	const dl = config?.[key + '_dl'], ul = config?.[key + '_ul'];
	if (typeof dl !== 'boolean' && typeof ul !== 'boolean') return unknown;
	if (dl === true && ul === true) return 'UL + DL';
	if (dl === false && ul === false) return _('Disabled');
	if (dl === true && ul === false) return 'DL';
	if (dl === false && ul === true) return 'UL';
	const state = value => typeof value === 'boolean' ? (value ? _('On') : _('Off')) : unknown;
	return _('UL %s · DL %s').format(state(ul), state(dl));
}

function packetCount(value) {
	return Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString() : unknown;
}

function retryCount(value) {
	return Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString() : '-';
}

function radiosPanel(d) {
	if (!d.radios.length)
		return E('p', { 'class': 'uf-empty' }, t(d.radio_error ? _('Radio data could not be read.') : _('No radios reported.')));
	const groups = div('uf-record-grid', d.radios.map(r => E('section', { 'class': 'uf-detail-record uf-radio-group', 'data-band': r.band }, [
		div('uf-radio-head', [E('h4', {}, t(bands[r.band])),
			chip(r.up == null ? _('Unavailable') : r.up ? _('Radio up') : _('Radio down'), r.up ? 'ok' : '')]),
		E('dl', { 'class': 'uf-radio-facts' }, [
			metric(_('Channel'), r.channel), metric(_('Configured mode'), r.configured),
			metric(r.up && operatingWidth(r) ? _('Operating width') : _('Channel width'), radioWidth(r))
		]),
		r.aps.length ? E('ul', { 'class': 'uf-aps', 'aria-label': _('Controller WLAN') }, r.aps.map(ap =>
			E('li', { 'class': 'uf-ap' }, [
				div('uf-ap-identity', [
					div('uf-ap-name', [
						E('bdi', {}, t(ap.ssid)),
						...(ap.mlo_enabled === true ? [E('span', { 'class': 'uf-mlo', title: _('MLO enabled on this Wi-Fi'),
							'aria-label': _('MLO enabled on this Wi-Fi') }, 'MLO')] : [])
					]),
					E('small', { dir: 'ltr' }, t([ap.ifname, ap.bssid?.toUpperCase()].filter(Boolean).join(' · ')))
				]),
				chip(ap.matched ? _('Matched') : _('Unmatched'), ap.matched ? 'ok' : ''),
				div('uf-ap-stats', [
					E('small', {}, t(_('Associated radio links') + ' ' + (ap.links ?? unknown))),
					trafficPair([ap])
				]),
				E('dl', { 'class': 'uf-ap-details' }, [
					metric(_('OFDMA configuration'), muDirections(ap.multi_user, 'ofdma')),
					metric(_('MU-MIMO configuration'), muDirections(ap.multi_user, 'mumimo')),
					metric(_('Interface RX / TX drops'), packetCount(ap.rx_dropped) + ' / ' + packetCount(ap.tx_dropped)),
					metric(_('Downlink retries (current clients)'), ap.clients === 0 ? '-' : retryCount(ap.sta_tx_retries))
				])
			]))) : E('small', { 'class': 'uf-ap-empty' }, t([r.ifname, r.up == null || r.incomplete_associations ? _('Unavailable') : _('No wireless interfaces reported.')].filter(Boolean).join(' · ')))
	])));
	return groups;
}

function operatingWidth(r) {
	// The inform reports total MHz; 160 alone does not distinguish contiguous 160 from 80+80.
	if (r.width === 160) {
		if (r.width_layout === '80+80') return '80+80 MHz';
		if (r.width_layout === '160') return '160 MHz';
		return _('%s MHz total (layout unknown)').format(160);
	}
	return [5, 10, 20, 40, 80, 240, 320].includes(r.width) ? r.width + ' MHz' : null;
}

function radioWidth(r) {
	if (r.up == null) return unknown;
	if (!r.up) return _('Radio down');
	return operatingWidth(r) || (r.configured && _('Configured %s').format(r.configured)) || unknown;
}

function settingsTitle(title, device) {
	return E('span', { 'class': 'uf-dialog-heading' }, [
		E('span', { 'class': 'uf-mark' }, [icon('ubiquiti')]),
		E('span', {}, [E('span', {}, t(title)), ...(device ? [E('small', {}, t(device))] : [])])
	]);
}

function helpLine(message) {
	return E('p', {}, t(message));
}

function closeSettingsHelp(scope) {
	const trigger = scope.querySelector('.uf-help-trigger[aria-expanded="true"]');
	if (!trigger) return;
	const body = scope.querySelector('#' + trigger.getAttribute('aria-controls'));
	trigger.setAttribute('aria-expanded', 'false');
	body.hidden = true;
	delete body.dataset.side;
	delete body.dataset.preview;
}

function settingsHelp(id, title, notes) {
	const body = div('uf-help-body', typeof notes === 'string' ? [helpLine(notes)] : notes);
	body.id = 'uf-' + id + '-help';
	body.hidden = true;
	const trigger = E('button', { type: 'button', 'class': 'uf-help-trigger', 'aria-label': _('Help for %s').format(title),
		'aria-controls': body.id, 'aria-expanded': 'false' }, [E('span', { 'aria-hidden': 'true' }, t('i'))]);
	let hideTimer;
	function open(preview) {
		window.clearTimeout(hideTimer);
		if (preview && !body.hidden) return;
		closeSettingsHelp(trigger.closest('.uf-settings'));
		body.hidden = false;
		trigger.setAttribute('aria-expanded', 'true');
		if (!preview && !trigger.closest('.uf-gateway, .uf-gw-message')) return;
		if (preview) body.dataset.preview = '';
		else delete body.dataset.preview;
		// Narrow fields stack the input below the label. Use the inline help slot.
		const field = trigger.closest('.uf-field');
		if (field && window.matchMedia('(max-width: 700px)').matches) return;
		// Measure in the scrollable area so the balloon avoids both the footer and clipped edges.
		body.dataset.side = 'below';
		const bounds = trigger.closest('.uf-settings-content, .uf-direct-form, .uf-gw-message').getBoundingClientRect();
		const anchor = trigger.getBoundingClientRect(), host = body.offsetParent;
		const origin = host.getBoundingClientRect(), box = body.getBoundingClientRect();
		const row = field ? field.getBoundingClientRect() : anchor;
		let top = row.bottom + 4;
		if (top + box.height > bounds.bottom - 4) {
			if (row.top - 4 - box.height < bounds.top + 4) { delete body.dataset.side; return; }
			top = row.top - 4 - box.height;
			body.dataset.side = 'above';
		}
		const left = Math.max(0, Math.min(anchor.left - origin.left, host.clientWidth - box.width));
		body.style.setProperty('--uf-tip-x', left + 'px');
		body.style.setProperty('--uf-tip-y', (top - origin.top - host.clientTop) + 'px');
	}
	const canHover = () => window.matchMedia('(hover: hover)').matches;
	trigger.addEventListener('pointerenter', ev => { if (ev.pointerType === 'mouse' && canHover()) open(true); });
	trigger.addEventListener('focus', () => { if (canHover() && trigger.matches(':focus-visible')) open(true); });
	trigger.addEventListener('click', () => {
		if (body.hidden || body.hasAttribute('data-preview')) open(false);
		else closeSettingsHelp(trigger.closest('.uf-settings'));
	});
	for (const part of [trigger, body]) {
		part.addEventListener('pointerenter', () => window.clearTimeout(hideTimer));
		part.addEventListener('pointerleave', () => {
			if (body.hasAttribute('data-preview')) hideTimer = window.setTimeout(() => {
				if (body.isConnected && body.hasAttribute('data-preview') && !trigger.matches(':focus-visible'))
					closeSettingsHelp(trigger.closest('.uf-settings'));
			}, 150);
		});
	}
	return { trigger, body };
}

// LuCI handles Escape on the overlay, which also owns focus when help opens on hover.
function dismissSettingsHelp(ev) {
	const form = ev.currentTarget.querySelector('.uf-settings-dialog .uf-settings');
	const trigger = form?.querySelector('.uf-help-trigger[aria-expanded="true"]');
	if (!trigger) return;
	if (ev.type === 'keydown') {
		if (ev.key === 'Tab') { closeSettingsHelp(form); return; }
		if (ev.key !== 'Escape') return;
		ev.preventDefault();
		ev.stopImmediatePropagation();
	}
	else if (trigger.contains(ev.target) || ev.target.closest('.uf-help-body')) return;
	closeSettingsHelp(form);
}

function settingsGroup(title, children, help) {
	const header = div('uf-form-caption uf-group-head', [E('h5', {}, t(title)), ...(help ? [help.trigger] : [])]);
	return E('section', { 'class': 'uf-settings-group' }, [header, ...(help ? [help.body] : []), ...children]);
}

function settingsField(id, title, control, notes) {
	control.id = 'uf-' + id;
	const help = notes && settingsHelp(id, title, notes);
	const error = E('small', { id: control.id + '-error', 'class': 'uf-error', role: 'alert' });
	control.setAttribute('aria-describedby', help ? help.body.id + ' ' + error.id : error.id);
	control.addEventListener('input', () => {
		control.removeAttribute('aria-invalid');
		error.textContent = '';
	});
	const caption = div('uf-form-caption', [E('label', { for: control.id }, t(title)), ...(help ? [help.trigger] : [])]);
	return div('uf-field', [caption, control, error, ...(help ? [help.body] : [])]);
}

function invalidField(control, message) {
	control.setAttribute('aria-invalid', 'true');
	control.closest('.uf-field, .uf-bands').querySelector('.uf-error').textContent = message;
	window.requestAnimationFrame(() => control.focus());
	return false;
}

function showSaveDialog(title, apply, form, error, submit, reload, { back = ui.hideModal, minWait = 1, layout, valid = reload.capture() } = {}) {
	const cancel = btn(_('Cancel'), 'btn cbi-button', back);
	const save = btn(apply ? _('Save and apply') : _('Save'),
		apply ? 'btn cbi-button cbi-button-apply important' : 'btn cbi-button cbi-button-save', async () => {
		if (save.disabled) return;
		if (!valid()) {
			error.textContent = _('Client or settings changed. Close and refresh before retrying.');
			return;
		}
		form.disabled = cancel.disabled = save.disabled = true;
		error.textContent = '';
		let progress;

		// Only an explicit busy reply guarantees that this attempt wrote nothing.
		async function send(request, readOnly = () => false) {
			const timeout = (apply ? Math.max(minWait, Number(L.env.apply_rollback) || 90) : 30) * 1000;
			const deadline = Date.now() + timeout;
			progress = E('p', { role: 'status' });
			const update = () => {
				progress.textContent = apply ? _('Applying configuration changes… %ds').format(
					Math.max(0, Math.ceil((deadline - Date.now()) / 1000))) : _('Saving…');
			};
			update();
			ui.showModal(null, [progress], 'alert-message', 'notice', 'spinning');
			const interval = apply ? window.setInterval(update, 1000) : null;
			let timer;
			const expired = new Promise((_, reject) => { timer = window.setTimeout(reject, timeout); });
			try {
				while (Date.now() < deadline) {
					// A modal may outlive a failed poll. Only check progress of
					// an already submitted operation while the snapshot is stale.
					if (!readOnly() && !valid())
						throw new Error(_('Client or settings changed. Close and refresh before retrying.'));
					let reply;
					try { reply = await Promise.race([request(), expired]); }
					catch (e) { throw new Error(_('R4 did not confirm the save. Reopen settings to check the current values.')); }
					if (reply.error !== 'busy') {
						if ((!reply.saved || reply.error) && progress.isConnected) openForm();
						return reply;
					}
					await new Promise(resolve => window.setTimeout(resolve, Math.min(1500, Math.max(0, deadline - Date.now()))));
				}
				throw new Error(_('Another configuration is still being applied. Please try again.'));
			} finally {
				window.clearInterval(interval);
				window.clearTimeout(timer);
			}
		}

		try {
			if (await submit(send)) {
				const refreshed = reload(true);
				if (progress?.isConnected) {
					const done = E('p', { role: 'status' }, apply ? _('Configuration changes applied.') : _('Settings saved.'));
					ui.showModal(null, [done], 'alert-message', 'notice');
					const displayed = new Promise(resolve => window.setTimeout(resolve, (L.env.apply_display ?? 1.5) * 1000));
					await Promise.all([refreshed, displayed]);
					if (done.isConnected) back();
				}
				else await refreshed;
			}
		} catch (e) {
			if (progress?.isConnected) openForm();
			error.textContent = e.message || _('Could not apply settings.');
			error.scrollIntoView({ block: 'nearest' });
		} finally {
			form.disabled = cancel.disabled = save.disabled = false;
		}
	});
	const buttons = div('right', [cancel, t(' '), save]);
	function openForm() {
		if (layout) {
			const modal = ui.showModal(title, [form, buttons], 'uf-settings-dialog', layout);
			for (const event of ['keydown', 'click'])
				modal.parentElement.addEventListener(event, dismissSettingsHelp, true);
		}
		else ui.showModal(title, [form, buttons]);
	}
	openForm();
	return openForm;
}

function editModel(links, reload) {
	const client = links[0];
	const owner = client.mld_mac || client.mac;
	const input = E('input', { type: 'text', maxlength: 96 });
	input.value = client.manual_model || '';
	input.placeholder = client.model || '';
	const err = E('p', { 'class': 'uf-error', role: 'alert' });
	const form = E('fieldset', { 'class': 'uf-settings' }, [
		E('label', { 'class': 'uf-field' }, [E('span', { dir: 'ltr' }, t(client.mld_mac ? 'MLD ' + owner : owner)), input,
			E('small', {}, t(_('Enter the model of this device, or leave empty to use discovery.')))]), err]);
	showSaveDialog(_('Client model'), false, form, err, async send => {
		const res = await send(() => setModel(owner, client.manual_model || '', input.value.trim(), client.model_revision));
		if (!res.saved) throw new Error(res.error === 'model' ? _('Enter a printable model name of up to 96 bytes.') :
			_('Client or settings changed. Close and refresh before retrying.'));
		return true;
	}, reload);
}

function modelCell(client, links, reload, stale) {
	const discovered = client.model_source === 'mdns';
	const product = discovered && macMiniModels.get(client.model);
	const name = client.conflicting ? _('Conflicting models') : product || client.model || _('Not identified');
	let primary = t(name);
	if (!stale && L.hasViewPermission() !== false && links[0].model_revision &&
	    links.every(c => c.model_revision === links[0].model_revision)) {
		primary = btn(name, 'uf-link', () => editModel(links, reload));
		primary.title = _('Edit device model');
	}
	const source = discovered ? (product ? client.model + ' · mDNS' : 'mDNS') :
		client.model_source === 'manual' ? _('Manual') : '';
	return source ? [primary, E('small', {}, t(source))] : [primary];
}

const signalLifetime = 30000;

function validSignal(dbm) {
	return Number.isInteger(dbm) && dbm < 0 && dbm > -127;
}

// Keep only the immediately preceding verified associations in this view.
// model_revision covers the driver cookie, association generation, BSSID,
// network and MLO membership. Never extend the deadline on a missing poll.
function signalHistory(expire) {
	let samples = new Map(), timer;
	return function(clients) {
		const next = new Map(), now = Date.now();
		const deadlines = new Set();
		const rows = clients.map(c => {
			if (c.raw_link || !c.model_revision || !c.mac || !c.ifname || !c.band || !c.ssid) return c;
			const key = JSON.stringify([c.model_revision, c.mld_mac, c.mac, c.ifname, c.band, c.ssid]);
			if (validSignal(c.signal)) {
				next.set(key, { dbm: c.signal, until: now + signalLifetime });
				return c;
			}
			const last = samples.get(key);
			if (!last || last.until <= now || last.until > now + signalLifetime) return c;
			next.set(key, last);
			deadlines.add(last.until);
			return { ...c, lastSignal: last };
		});
		samples = next;
		clearTimeout(timer);
		// Several links can lose their samples on different polls.
		const pending = [...deadlines].sort((a, b) => a - b);
		function schedule() {
			if (pending.length) timer = setTimeout(() => {
				expire();
				schedule();
			}, pending.shift() - Date.now());
		}
		schedule();
		return rows;
	};
}

function signalReading(c) {
	const last = c.lastSignal;
	let dbm = c.signal, source;
	if (!validSignal(dbm)) {
		if (last && last.until > Date.now()) {
			dbm = last.dbm;
			source = _('Last signal on this link (within 30 seconds)');
		} else if (validSignal(c.radio_signal)) {
			dbm = c.radio_signal;
			source = _('Radio signal on this link');
		} else {
			return E('small', { 'class': 'uf-signal' }, t(unknown));
		}
	}
	const bars = E('span', { 'class': 'uf-signal-bars', 'aria-hidden': 'true' },
		[-Infinity, -75, -67, -55].map(min => E('i', { 'class': dbm >= min ? 'on' : '' })));
	const label = dbm + ' dBm';
	return E('small', { 'class': 'uf-signal', ...(source ? { title: source, 'aria-label': source + ' ' + label } : {}) },
		[bars, t(label)]);
}

function sampledPhy(c) {
	const mode = dir => {
		const n = c[dir + '_wifi'];
		if (Number.isInteger(n) && n >= 4 && n <= 7) return 'Wi-Fi ' + n;
		// Legacy frames have no HT/VHT/HE/EHT flag. Match only iwinfo's
		// 20 MHz legacy table for this direction of a verified MLO link.
		if (!c.mld_mac || n != null || c[dir + '_rate_issue'] || c[dir + '_width_mhz'] !== 20)
			return null;
		const kbps = c[dir + '_rate'];
		if ([6000, 9000, 12000, 18000, 24000, 36000, 48000, 54000].includes(kbps))
			return 'OFDM';
		if (c.band === 'ng' && [2000, 5500, 11000].includes(kbps)) return 'CCK';
		return null;
	};
	const r = mode('rx'), t = mode('tx');
	if (!r && !t) return unknown;
	if (r && r === t) return r;
	return 'RX ' + (r || unknown) + ' / TX ' + (t || unknown);
}

// Only rows with their own verified MLD and SSID can share a device.
function clientGroups(clients) {
	const groups = new Map();
	for (const c of clients) {
		if (c.raw_link) continue;
		const key = c.mld_mac && c.ssid ? JSON.stringify([c.ssid, c.mld_mac]) : c;
		if (!groups.has(key)) groups.set(key, []);
		groups.get(key).push(c);
	}
	return groups.values();
}

// Sample each visible radio once per tick, using the existing iwinfo read permission.
const readPeers = rpc.declare({ object: 'iwinfo', method: 'assoclist', nobatch: true, params: ['device'], expect: { '': {} } });
function count(n) { return Number.isSafeInteger(n) && n >= 0; }

function liveOwner(c, clients) {
	// Some MLO drivers repeat device totals on each link.
	return !c.raw_link && !c.mld_mac && c.ifname && /^[0-9a-f]{64}$/.test(c.model_revision) &&
		/^([0-9a-f]{2}:){5}[0-9a-f]{2}$/.test(c.mac) && /^[a-zA-Z0-9_.-]{1,15}$/.test(c.ifname) &&
		count(c.association_s) && c.association_s >= 3 && clients.every(other => other === c ||
			(other.mac !== c.mac && other.mld_mac !== c.mac && other.model_revision !== c.model_revision));
}

// connected_time is an integer driver tick counter. MTK can advance it
// more slowly than elapsed time. Use it only to reject a changed session,
// never to time a byte delta. A new association cannot predate this census.
function peerSample(c, rows, now, age) {
	if (!Array.isArray(rows) || !(age >= 0 && age <= 20000)) return;
	const matches = rows.filter(r => typeof r?.mac === 'string' && r.mac.toLowerCase() === c.mac);
	const p = matches[0];
	if (matches.length !== 1 || !count(p.connected_time) || !count(p.rx?.bytes) || !count(p.tx?.bytes) ||
		p.connected_time < c.association_s || p.connected_time <= Math.floor(age / 1000) ||
		p.connected_time > c.association_s + age / 1000 + 6) return;
	return { now, up: p.rx.bytes, down: p.tx.bytes, seconds: p.connected_time };
}

function clientRate(prev, next) {
	if (!prev || !next || next.seconds < prev.seconds || next.up < prev.up || next.down < prev.down) return;
	const elapsed = next.now - prev.now;
	if (elapsed < 350 || elapsed > 4000 || next.seconds - prev.seconds > elapsed / 1000 + 2) return;
	return { up: (next.up - prev.up) * 8000 / elapsed, down: (next.down - prev.down) * 8000 / elapsed };
}

function rateText(n) {
	if (!Number.isFinite(n)) return unknown;
	const i = Math.min(3, Math.floor(Math.log10(Math.max(1, n)) / 3));
	return (n / 1000 ** i).toLocaleString(undefined, { maximumFractionDigits: 1 }) + ' ' + ['bps','Kbps','Mbps','Gbps'][i];
}

function paintRate(el, rate) {
	// Keep both slots mounted, including during warmup and gaps.
	const down = '↓ ' + rateText(rate?.down);
	const up = '↑ ' + rateText(rate?.up);
	if (el.firstElementChild.textContent !== down) el.firstElementChild.textContent = down;
	if (el.lastElementChild.textContent !== up) el.lastElementChild.textContent = up;
}

function clientActivity(root) {
	let current;
	const previous = new Map(), inFlight = new Map();
	const clock = () => performance.now();
	const elements = () => root.querySelectorAll('[data-uf-rate]');
	function expire(el, now) {
		const prev = previous.get(el.dataset.ufRate);
		if (!prev || now - prev.now > 2500) paintRate(el);
		if (prev && now - prev.now > 4000) previous.delete(el.dataset.ufRate);
	}
	function reset() {
		previous.clear();
		inFlight.clear();
	}
	async function sample(name, start) {
		// Independent requests prevent a delayed radio from blocking another.
		const last = inFlight.get(name);
		if (last && start - last.at < 2500) return;
		const request = { at: start, owners: current.peers };
		inFlight.set(name, request);
		let rows;
		try { rows = (await readPeers(name))?.results; }
		catch (_) { return; }
		finally {
			if (inFlight.get(name) === request) inFlight.delete(name);
			else rows = null;
		}
		const now = clock();
		if (!current || !Array.isArray(rows) || document.hidden || !root.isConnected ||
			now - start > 2000 || now - current.at > 20000) return;
		// A full refresh can replace the DOM while iwinfo is running. Resolve
		// current nodes by verified revision and never resurrect an old peer.
		for (const el of elements()) {
			const key = el.dataset.ufRate, c = current.peers.get(key), from = request.owners.get(key);
			if (!el.isConnected || !c || c.ifname !== name || from?.mac !== c.mac || from.ifname !== name) continue;
			const next = peerSample(c, rows, now, now - current.at);
			const prev = previous.get(key);
			if (!next) {
				if (request.owners !== current.peers) continue;
				previous.delete(key);
				paintRate(el);
				continue;
			}
			if (prev && now - prev.now < 350 && next.seconds >= prev.seconds &&
				next.up >= prev.up && next.down >= prev.down) continue;
			next.rate = clientRate(prev, next);
			previous.set(key, next);
			paintRate(el, next.rate);
		}
	}
	function refresh() {
		const now = clock();
		if (!current || !root.isConnected || document.hidden || now - current.at > 20000) {
			if (current) {
				reset();
				for (const el of elements()) paintRate(el);
			}
			return;
		}
		const names = new Set();
		for (const el of elements()) {
			const c = current.peers.get(el.dataset.ufRate);
			if (!c) continue;
			expire(el, now);
			names.add(c.ifname);
		}
		if (!names.size) reset();
		for (const name of names) sample(name, now);
	}
	return {
		bind(d) {
			const peers = new Map();
			for (const c of d?.clients || [])
				if (liveOwner(c, d.clients)) peers.set(c.model_revision, c);
			for (const key of previous.keys()) {
				const c = peers.get(key), old = current?.peers.get(key);
				if (!c || c.mac !== old?.mac || c.ifname !== old.ifname || c.association_s < old.association_s)
					previous.delete(key);
			}
			if (!peers.size) reset();
			current = peers.size ? { peers, at: clock() } : null;
		},
		line(c, stale) {
			const key = c.model_revision;
			if (current?.peers.get(key) !== c && !(stale && !c.mld_mac && count(c.association_s))) return [];
			const recent = previous.get(key);
			const prior = recent && clock() - recent.now <= 2500 ? recent.rate : null;
			const rate = E('span', { dir: 'ltr', 'data-uf-rate': key, title: _('Wi-Fi download / upload') },
				[E('bdi'), t(' '), E('bdi')]);
			paintRate(rate, prior);
			return [E('small', { 'class': 'uf-live' }, [rate])];
		},
		refresh
	};
}

function clientBody(group, links, columns, reload, stale) {
	const first = group[0];
	const names = new Set(group.map(c => c.name).filter(Boolean));
	// Per-link overrides can reveal a conflict. Display only the model accepted by the RPC.
	const models = new Set(group.flatMap(c => [c.model, c.manual_model]).filter(Boolean));
	const model = models.size === 1 ? group.find(c => c.model) : null;
	const client = { name: names.size === 1 ? [...names][0] : null, model: model?.model,
		model_source: model?.model_source, conflicting: models.size > 1 || group.some(c => c.model_conflict) };
	const owner = first.mld_mac || first.mac;
	const label = client.name || (first.mld_mac ? _('MLO client') : owner);
	const identity = div('uf-client', [clientMark(client), div('', [
		div('uf-client-title', [E('strong', {}, t(label)), ...(first.mld_mac && client.name ?
			[E('span', { 'class': 'uf-mlo' }, t('MLO'))] : [])]),
		...(first.mld_mac || client.name ? [E('small', { dir: 'ltr' }, t(first.mld_mac ? 'MLD ' + owner : owner))] : []),
		...(first.ssid ? [E('small', {}, [t('SSID '), E('bdi', {}, t(first.ssid))])] : []),
		...(group.length === 1 && reload.activity ? reload.activity.line(first, stale) : [])
	])]);
	const v4 = group.map(c => c.ip).filter(Boolean);
	const hints = new Set(group.flatMap(c => [c.uplink_ip, c.ip_hint]).filter(Boolean));
	const showHint = !v4.length && hints.size === 1;
	const addresses = [...new Set(v4.length ? v4 : group.flatMap(c => c.ipv6 || []))];
	const shared = links.length > 1 ? { rowspan: links.length } : {};
	const deviceCells = [
		E('th', { scope: links.length > 1 ? 'rowgroup' : 'row', ...shared }, [identity]),
		E('td', { 'data-label': columns[1], ...shared }, modelCell(client, group, reload, stale)),
		E('td', { 'data-label': columns[2], ...shared }, (showHint || addresses.length) ? [
			...(showHint ? [E('div', { dir: 'ltr' }, t([...hints][0]))] : []),
			...addresses.map(ip => E('div', { dir: 'ltr' }, t(ip)))
		] : t(unknown))
	];
	return E('tbody', {}, links.map((c, i) => E('tr', { 'data-band': c.band }, [
		...(i === 0 ? deviceCells : []),
		E('td', { 'data-label': columns[3] }, [
			E('span', { 'class': 'uf-link-band' }, [E('i', { 'aria-hidden': 'true' }), t(bands[c.band])]),
			E('small', { dir: 'ltr' }, t([c.ifname, c.mld_mac && c.mac !== c.mld_mac ? c.mac : null].filter(Boolean).join(' · ')))
		]),
		E('td', { 'data-label': columns[4] }, [t(sampledPhy(c)), signalReading(c)]),
		E('td', { 'data-label': columns[5] }, linkRates(c)),
		E('td', { 'data-label': columns[6] }, [E('span', { 'class': 'uf-received' }, t('RX ' + bytes(c.rx))),
			E('small', { 'class': 'uf-sent' }, t('TX ' + bytes(c.tx))),
			E('small', {}, t(_('Downlink retries') + ' ' + retryCount(c.tx_retries)))])
	])));
}

function clientsPanel(d, band, reload, stale) {
	const columns = [_('Client'), _('Device model'), _('IP address'), _('Radio link'),
		_('Observed PHY / signal'), _('AP PHY rate'), _('AP traffic / retries')];
	const bodies = [];
	for (const group of clientGroups(d.clients)) {
		const links = band ? group.filter(c => c.band === band) : group;
		if (links.length) bodies.push(clientBody(group, links, columns, reload, stale));
	}
	const incomplete = d.radio_error || (band ? d.radios.find(r => r.band === band)?.clients == null : d.total == null);
	const raw = d.clients.filter(c => c.raw_link === true && c.raw_verified === true && (!band || c.band === band));
	const seen = d.radios.some(r => (!band || r.band === band) && r.links > 0) ||
		d.clients.some(c => c.raw_link && (!band || c.band === band));
	const empty = seen ? _('Wireless connections were detected, but their client identities are unverified.') :
		incomplete ? _('Association data is unavailable.') : _('No associated clients.');
	const table = bodies.length ? E('table', { 'class': 'uf-table' }, [
		E('thead', {}, [E('tr', {}, columns.map(col => E('th', { scope: 'col' }, t(col))))]), ...bodies
	]) : E('p', { 'class': 'uf-empty' }, t(empty));
	return div('', [d.identity_mode === 'driver_unavailable' ?
		E('small', {}, t(_('The running driver or reporting package does not support verified client identities.'))) : null,
		incomplete && bodies.length ? E('small', {}, t(_('Some associations could not be verified.'))) : null, table,
		...(!stale && raw.length ? [E('small', {}, t(_('Local radio observations only; client identity and traffic attribution are unverified.'))),
			E('table', { 'class': 'uf-table' }, [E('thead', {}, [E('tr', {}, columns.slice(3, 6).map(col => E('th', { scope: 'col' }, t(col))))]),
				E('tbody', {}, raw.map(c => E('tr', {}, [
					E('td', { 'data-label': columns[3] }, [t(bands[c.band]), E('small', {}, t(c.ifname))]),
					E('td', { 'data-label': columns[4] }, [t(sampledPhy({ ...c, mld_mac: null })), signalReading({ signal: c.signal })]),
					E('td', { 'data-label': columns[5] }, linkRates({ ...c, mld_mac: null, rx: null, tx: null }))
				])))])] : [])].filter(Boolean));
}

function detailPanel(change, clear, reload) {
	const tabs = [['clients', _('Associated clients')], ['radios', _('Radios')], ['device', _('Device information')]];
	const buttons = tabs.map(([key, name]) => E('button', { type: 'button', role: 'tab', id: 'uf-tab-' + key,
		'data-panel': key, 'aria-controls': 'uf-panel-' + key, click: () => change(key) }, t(name)));
	const bodies = tabs.map(([key]) => E('div', { role: 'tabpanel', id: 'uf-panel-' + key,
		'aria-labelledby': 'uf-tab-' + key, tabindex: 0 }));
	const strip = E('div', { 'class': 'uf-tabs', role: 'tablist', 'aria-label': _('Access point management'),
		keydown: navigate }, buttons);
	const filter = btn('', 'uf-filter', clear);
	const head = div('uf-detail-head', [strip, filter]);
	const panel = E('section', { 'class': 'uf-card uf-detail' }, [head, ...bodies]);

	function navigate(event) {
		const index = buttons.indexOf(event.target);
		if (index < 0 || event.altKey || event.ctrlKey || event.metaKey) return;
		const forward = getComputedStyle(strip).direction === 'rtl' ? -1 : 1;
		let next;
		switch (event.key) {
		case 'ArrowRight': next = index + forward; break;
		case 'ArrowLeft': next = index - forward; break;
		case 'Home': next = 0; break;
		case 'End': next = buttons.length - 1; break;
		default: return;
		}
		event.preventDefault();
		const button = buttons[(next + buttons.length) % buttons.length];
		button.focus({ preventScroll: true });
		change(button.dataset.panel);
	}

	return { head, panel, update(d, tab, band, stale) {
		const index = buttons.findIndex(button => button.dataset.panel === tab);
		strip.style.setProperty('--uf-tab-index', index);
		buttons.forEach((button, i) => {
			const active = i === index;
			button.setAttribute('aria-selected', String(active));
			button.tabIndex = active ? 0 : -1;
			bodies[i].hidden = !active;
			if (!active && bodies[i].firstChild) bodies[i].replaceChildren();
		});
		filter.hidden = tab !== 'clients' || !band;
		if (!filter.hidden) filter.textContent = bands[band] + ' ×';
		const body = bodies[index];
		const next = tab === 'device' ? devices(d) : tab === 'radios' ? radiosPanel(d) : clientsPanel(d, band, reload, stale);
		if (!body.firstElementChild?.isEqualNode(next)) body.replaceChildren(next);
	} };
}

// Argon scrolls .main-right; other LuCI themes scroll the document.
function scrollParent(node) {
	for (let p = node.parentElement; p && p !== document.body; p = p.parentElement)
		if (/(auto|scroll)/.test(getComputedStyle(p).overflowY) && p.scrollHeight > p.clientHeight) return p;
	return document.scrollingElement;
}

function keepReadingPosition(detail, visuals, draw, switching) {
	if (!detail.panel.isConnected || getComputedStyle(detail.head).position !== 'sticky') return draw();
	const scroll = scrollParent(detail.panel);
	const scrolled = scroll.scrollTop > 0;
	const top = scroll === document.scrollingElement ? 0 : scroll.getBoundingClientRect().top + scroll.clientTop;
	const bottom = Math.min(window.innerHeight, top + scroll.clientHeight);
	const bar = detail.head.getBoundingClientRect();
	let anchor = visuals.lastElementChild;
	if (anchor.getBoundingClientRect().top > top) anchor = visuals;
	let wanted = anchor.getBoundingClientRect().top;
	if (bar.top < bottom && bar.bottom > top) {
		anchor = detail.panel;
		const inset = anchor.clientTop + parseFloat(getComputedStyle(anchor).paddingTop);
		wanted = switching ? bar.top - inset : anchor.getBoundingClientRect().top;
	}
	draw();
	const shift = anchor.getBoundingClientRect().top - wanted;
	if (scrolled && Math.abs(shift) > 1) scroll.scrollTop += shift;
}

function settingsCategories(items, error) {
	const buttons = items.map(({ key, label }) => E('button', { type: 'button', id: 'uf-category-' + key,
		'aria-controls': 'uf-settings-' + key, click: () => select(key) }, t(label)));
	const nav = E('nav', { 'class': 'uf-settings-nav', 'aria-label': _('Settings categories') }, buttons);
	const panels = items.map(({ key, sections }) => E('section', { id: 'uf-settings-' + key,
		'class': 'uf-settings-panel', 'aria-labelledby': 'uf-category-' + key }, sections));
	const content = div('uf-settings-content', [...panels, error]);
	const form = E('fieldset', { 'class': 'uf-settings uf-settings-layout' }, [nav, content]);
	form.addEventListener('input', () => { error.textContent = ''; });
	let current;
	function select(key) {
		if (current === key) return;
		closeSettingsHelp(form);
		current = key;
		error.textContent = '';
		items.forEach((item, i) => {
			const active = item.key === key;
			panels[i].hidden = !active;
			if (active) buttons[i].setAttribute('aria-current', 'page');
			else buttons[i].removeAttribute('aria-current');
			if (active && item.onShow) item.onShow();
		});
		content.scrollTop = 0;
	}
	select(items[0].key);
	return { form, select };
}

function gatewaySettings(reload, back) {
	const area = div('uf-gateway', []);
	const caption = _('Internet usage and applications');
	const control = settingsGroup(caption, [area]);
	const valid = reload.capture();
	const text = s => E('small', {}, t(s));
	const error = _('Could not apply changes. Check the R4 uplink, PassWall and local Wi-Fi settings.');
	const action = (title, cb) => btn(title, 'btn cbi-button cbi-button-action', cb);
	const toggle = E('input', { type: 'checkbox', role: 'switch' });
	const title = _('Use UCG Default for all three local Wi-Fi networks');
	const nativeInfo = _('Clients use 192.168.1.x and UCG accounting. No VLAN or VPN is required. Without a VPN policy, clients bypass R4 PassWall.');
	const hint = settingsHelp('gw-native', title, [helpLine(nativeInfo)]);
	toggle.disabled = toggle.indeterminate = true;
	toggle.setAttribute('aria-describedby', hint.body.id);
	const row = div('uf-check-field', [div('uf-form-caption', [
		E('label', { 'class': 'uf-check' }, [toggle, t(title)]), hint.trigger]), hint.body]);
	const notice = E('small', { 'class': 'uf-error', role: 'status' });
	const status = E('span', { 'class': 'uf-gw-status', role: 'status' });
	const optional6 = _('IPv6 return is optional. Depending on UCG policy, IPv6 may go direct or be blocked.');
	const ipv6Help = settingsHelp('gw-ipv6', 'IPv6', optional6);
	ipv6Help.trigger.classList.add('uf-gw-ipv6');
	ipv6Help.trigger.textContent = 'IPv6';
	ipv6Help.trigger.setAttribute('aria-describedby', ipv6Help.body.id);
	const families = E('span', { 'class': 'uf-gw-families' }, [t('IPv4'), ipv6Help.trigger]);
	const stateLabel = E('span');
	status.hidden = true;
	families.hidden = true;
	status.append(families, stateLabel);
	const refresh = E('button', { type: 'button', 'class': 'uf-gw-refresh', 'aria-label': _('Refresh'),
		click: () => load() }, [icon('refresh')]);
	const returnHelp = settingsHelp('gw-return', _('PassWall return'), [
		helpLine(_('With Default, only traffic routed back by the UCG reaches PassWall.')),
		helpLine(_('Keep your current Wi-Fi on R4 LAN. Set up a separate Wi-Fi in Check PassWall return and test one device first.'))]);
	const pairLabel = E('strong', {}, t(_('Pair WireGuard')));
	const pairInfo = _('Create a VPN client on the UCG and exchange public keys.');
	const pairNote = helpLine(pairInfo);
	const pairHelp = settingsHelp('gw-pair', pairLabel.textContent, [pairNote]);
	const guideTitle = _('UCG policy guide');
	const guideHelp = settingsHelp('gw-guide', guideTitle, _('Choose which devices use the tunnel in UniFi Network.'));
	function step(number, label, help, cb) {
		const button = E('button', { type: 'button', 'class': 'uf-gw-step',
			'aria-describedby': help.body.id, click: cb }, [
			E('span', { 'class': 'uf-gw-index', 'aria-hidden': 'true' }, t(number)), label]);
		return { button, row: div('uf-gw-row', [button, help.trigger, help.body]) };
	}
	const first = step(1, pairLabel, pairHelp, beginPair);
	const pairStep = first.button;
	const guide = step(2, E('strong', {}, t(guideTitle)), guideHelp, showGuide);
	const verifyTitle = _('Check PassWall return');
	const verifyHelp = settingsHelp('gw-verify', verifyTitle, _('Test a single device on a separate Wi-Fi before switching the three networks.'));
	const verify = step(3, E('strong', {}, t(verifyTitle)), verifyHelp, showCheck);
	const steps = div('uf-gw-steps', [first.row, guide.row, verify.row]);
	area.append(row, div('uf-gw-heading', [E('strong', {}, t(_('PassWall return'))), returnHelp.trigger,
		status, refresh, returnHelp.body, ipv6Help.body]), steps, notice);
	let current, checkedAt, reading = false, editing = false;

	// LuCI has a single modal. Reuse the settings DOM so Cancel preserves edits.
	function dialog(title, body, buttons) {
		const content = div('uf-gw-message', body);
		const modal = ui.showModal(settingsTitle(title), [content, div('right', buttons)],
			'uf-settings-dialog', 'uf-gw-dialog');
		for (const event of ['keydown', 'click'])
			modal.parentElement.addEventListener(event, dismissSettingsHelp, true);
		modal.setAttribute('aria-label', title);
		buttons[0].focus({ preventScroll: true });
		return content;
	}

	const unavailable = _('Check WireGuard pairing, the UCG route and PassWall, then retry.');
	const restoreLAN = _('Restore R4 LAN before changing the return tunnel.');
	const waitRadios = _('Waiting for the radios and management connection. Checking automatically…');
	function returnMessage(code, fallback) {
		switch (code) {
		case 'return_unavailable': return unavailable;
		case 'restore_lan': return restoreLAN;
		case 'protected_required': return _('PassWall is paired. Refresh and check the tunnel before switching.');
		case 'return_reset': return _('The tunnel or verification window changed. Cancel or revert, then start again.');
		case 'confirm_failed': return _('Could not confirm the wireless configuration. Retry or revert the changes.');
		case 'expired': return _('This switch is no longer pending. Refresh to check the current network.');
		default: return fallback;
		}
	}
	function showSamples(summary, start, data) {
		const now = data?.sample;
		if (!data?.connected || !now) {
			summary.textContent = !now ? unavailable : _('Waiting for a UCG handshake');
			return null;
		}
		const rows = [], changed = start && now.index !== start.index;
		const base = !start || changed ? { ...now } : start;
		for (const family of ['v4', 'v6']) {
			const sent = family + '_proxy', received = family + '_response';
			const available = sent in now && received in now;
			const reset = changed || now[sent] < base[sent] || now[received] < base[received];
			if (!available || reset || base[sent] == null) {
				base[sent] = now[sent];
				base[received] = now[received];
			}
			const request = now[sent] > base[sent], response = now[received] > base[received];
			const ok = request && response;
			const message = !available ? (current?.vpn_state?.ipv6 ? _('IPv6 not ready · retrying automatically') : _('Return not configured')) :
				reset ? _('Counters reset. Test again.') : ok ? _('New proxy traffic in both directions') :
				request ? _('No proxy response yet') : response ? _('Only proxy replies observed') : _('No new proxy traffic');
			rows.push(div('uf-gw-sample', [E('b', {}, t('IP' + family)), E('span', {
				'class': ok ? 'uf-gw-ok' : 'uf-gw-optional'
			}, t(message))]));
		}
		summary.replaceChildren(...rows);
		return base;
	}
	function showCheck() {
		closeSettingsHelp(area);
		let start;
		const summary = E('div', { 'class': 'uf-gw-samples', role: 'status' });
		const trial = btn(_('Set up a test Wi-Fi'), 'btn cbi-button', () => {
			if (!valid()) return;
			content.parentElement.removeAttribute('aria-label');
			showDirectWifi(() => { done(); load(); }, reload);
		});
		trial.disabled = !valid() || !!current?.remaining || !!current?.enabled;
		const done = () => {
			content.parentElement?.removeAttribute('aria-label');
			back();
			verify.button.focus({ preventScroll: true });
		};
		const check = action(_('Check again'), sample);
		const content = dialog(verifyTitle, [
			E('p', {}, t(_('Start a new proxied IPv4 connection on a UCG test device, then check again. IPv6 is optional.'))),
			summary,
			text(_('Tunnel counters are shared. Check the device in UniFi Flows. Traffic is optional for switching.')),
			...(trial.disabled ? [] : [div('uf-gw-trial', [trial, text(_('Only the selected band may briefly reconnect.'))])])
		], [btn(_('Back'), 'btn', done), check]);
		async function sample() {
			if (check.disabled) return;
			check.disabled = true;
			const data = await gatewayChange('probe', '').catch(() => null);
			if (!content.isConnected) return;
			check.disabled = false;
			start = showSamples(summary, start, data);
		}
		sample();
	}

	function ask(origin, title, detail, label, execute, destination) {
		closeSettingsHelp(area);
		let running = false;
		const note = E('small', { 'role': 'status', 'aria-live': 'polite' });
		function restore() {
			if (!content.isConnected) return;
			content.parentElement.removeAttribute('aria-label');
			back();
			origin.focus({ preventScroll: true });
		}
		const cancel = btn(_('Cancel'), 'btn', restore);
		const apply = btn(label, destination ? 'btn cbi-button cbi-button-apply important' :
			'btn cbi-button cbi-button-negative', async () => {
			if (running || !content.isConnected) return;
			if (!valid()) {
				note.textContent = _('Client or settings changed. Close and refresh before retrying.');
				return;
			}
			running = cancel.disabled = apply.disabled = true;
			note.textContent = _('Applying configuration changes…');
			try {
				await execute(restore);
			}
			catch (err) {
				note.textContent = returnMessage(err?.error, error);
				running = cancel.disabled = false;
				apply.disabled = err?.error === 'return_reset';
			}
		});
		const body = destination ? [div('uf-gw-route', [E('strong', {}, t(destination[0])),
			E('span', { 'aria-hidden': 'true' }, t('→')), E('strong', {}, t(destination[1]))])] : [];
		body.push(typeof detail === 'string' ? E('p', {}, t(detail)) : detail, note);
		const content = dialog(title, body, [cancel, apply]);
	}

	function countdown(job, protectedMode) {
		const end = Date.now() + job.remaining * 1000;
		const info = E('p', { role: 'timer' });
		const note = E('small', { role: 'alert' });
		const undo = btn(_('Revert now'), 'btn', () => finish('revert'));
		const keep = btn(_('Keep changes'), 'btn cbi-button cbi-button-apply important', () => finish('confirm'));
		const controls = [info];
		const summary = div('uf-gw-samples', []);
		const idle = _('Tunnel connected. Return traffic is unverified. You can keep the changes.');
		const restoring = _('Restoring the PassWall return tunnel…');
		const dual = E('input', { type: 'checkbox' });
		let baseline, lastProbe;
		let ready = false, checking = false, nextCheck = 0, resolving = false;
		keep.disabled = true;
		note.textContent = waitRadios;
		if (protectedMode) {
			summary.hidden = true;
			controls.push(summary);
			if (current?.vpn_state?.pair_id && !current.vpn_state.ipv6) {
				dual.checked = true;
				controls.push(E('label', { 'class': 'uf-check' }, [dual,
					t(_('Enable IPv6 return on the R4 when saving (requires IPv6 on the UCG)'))]));
			}
			controls.push(text(optional6));
		}
		const content = dialog(_('Check Wi-Fi connectivity'), [...controls, note], [undo, keep]);
		function stopVerification(code) {
			if (code === 'return_reset' || code === 'expired') {
				nextCheck = Infinity;
				ready = false;
				keep.disabled = true;
			}
			if (code === 'expired') {
				window.clearInterval(timer);
				info.textContent = '';
				keep.remove();
				undo.replaceWith(btn(_('Close'), 'btn', close));
			}
		}
		function close() {
			window.clearInterval(timer);
			if (!content.isConnected) return;
			content.parentElement.removeAttribute('aria-label');
			ui.hideModal();
			reload(true);
		}
		// Bound each request across a radio restart. A timeout does not mean the
		// write failed, so only read the receipt until its outcome is known.
		async function request(op) {
			let timeout;
			try {
				return await Promise.race([
					gatewayChange(op, op === 'probe' ? '' : job.token),
					new Promise(resolve => { timeout = window.setTimeout(() => resolve(null), 6000); })
				]) || {};
			} catch (_) { return {}; }
			finally { window.clearTimeout(timeout); }
		}
		async function finish(op) {
			if (undo.disabled || !content.isConnected || (op === 'confirm' && keep.disabled)) return;
			undo.disabled = keep.disabled = dual.disabled = true;
			note.textContent = op === 'confirm' ? _('Saving…') : _('Reverting changes…');
			handleResult(await request(op === 'confirm' && dual.checked ? 'confirm-dual' : op));
		}
		function handleResult(reply) {
			if (!content.isConnected) return;
			if (reply.saved === true) {
				close();
				if (reply.ipv6_error)
					ui.addNotification(null, E('p', {}, t(_('Wi-Fi saved. Could not enable IPv6 return. Check the R4 gateway service.'))), 'warning');
				return;
			}
			resolving = false;
			if (reply.error === 'trial_pending') {
				window.clearInterval(timer);
				info.textContent = _('Could not save confirmation. The previous network will be restored on reboot.');
				note.textContent = '';
				undo.replaceWith(btn(_('Close'), 'btn', close));
				return;
			}
			if ((!reply.error && !reply.pending) || reply.error === 'busy') {
				resolving = true;
				nextCheck = Date.now() + 1000;
				note.textContent = _('Checking whether the changes were saved…');
				return;
			}
			if (reply.error === 'wait' || reply.error === 'return_unavailable') {
				ready = false;
				summary.hidden = true;
				nextCheck = 0;
			}
			undo.disabled = dual.disabled = false;
			keep.disabled = !ready;
			stopVerification(reply.error);
			note.textContent = returnMessage(reply.error, ready ? _('Changes are still pending. Retry or revert.') : waitRadios);
		}
		async function checkReturn() {
			checking = true;
			const op = resolving ? 'result' : ready ? 'probe' : 'reconnected';
			const result = await request(op);
			checking = false;
			if (op === 'result') return handleResult(result);
			if (nextCheck === Infinity) return;
			if (!content.isConnected || undo.disabled || (op === 'probe' && !ready)) return;
			nextCheck = Date.now() + (ready ? 3000 : 1500);
			if (!protectedMode) {
				ready = result.ready === true;
				keep.disabled = !ready;
				stopVerification(result.error);
				note.textContent = ready ? '' : returnMessage(result.error, waitRadios);
				return;
			}
			if (ready) {
				const now = result.sample;
				if (now && (now.pair_id !== lastProbe.pair_id || now.index !== lastProbe.index ||
					now.v4_proxy < lastProbe.v4_proxy || now.v4_response < lastProbe.v4_response)) {
					// The server rechecks the bridge and pairing before rebasing.
					ready = false;
					keep.disabled = true;
					nextCheck = 0;
					note.textContent = restoring;
					summary.hidden = true;
					return;
				}
				if (now) lastProbe = now;
				keep.disabled = !result.connected || !now;
				const observed = now && ['v4', 'v6'].some(family =>
					now[family + '_proxy'] > baseline[family + '_proxy'] &&
					now[family + '_response'] > baseline[family + '_response']);
				baseline = showSamples(summary, baseline, result) || baseline;
				note.textContent = keep.disabled ? restoring : observed ?
					_('Tunnel counters are shared. Check this device in UniFi Flows.') : idle;
				return;
			}
			ready = result.ready === true && !!result.baseline;
			if (ready) {
				lastProbe = result.baseline;
				baseline = showSamples(summary, null, { connected: true, sample: result.baseline });
				summary.hidden = false;
			}
			keep.disabled = !ready;
			stopVerification(result.error);
			note.textContent = ready ? idle : result.error === 'return_unavailable' ? restoring :
				returnMessage(result.error, waitRadios);
		}
		function tick() {
			if (!content.isConnected) return window.clearInterval(timer);
			const remaining = Math.ceil((end - Date.now()) / 1000);
			info.textContent = _('Check client access. Automatic rollback in %ds.').format(Math.max(0, remaining));
			if (remaining <= 0) return close();
			const verify = !undo.disabled && (!ready || (protectedMode && baseline));
			if ((resolving || verify) && !checking && Date.now() >= nextCheck) checkReturn();
		}
		const timer = window.setInterval(tick, 1000);
		tick();
	}

	// The R4 can see handshakes, but only UniFi Network can confirm policy matches.
	function showGuide(event) {
		const origin = event.currentTarget;
		closeSettingsHelp(area);
		const item = (label, value, detail, warning) => div('uf-gw-instruction', [
			E('strong', {}, t(label)),
			E('b', {}, t(value)),
			text(detail),
			...(warning ? [E('small', { 'class': 'uf-gw-caution' }, t(warning))] : [])
		]);
		const guide = div('uf-gw-guide', [
			text(_('UniFi Network → Settings → Policy Engine → Policy-Based Routes → Create')),
			div('uf-gw-instructions', [
				item(_('Interface'), _('WireGuard client'),
					_('Select the tunnel paired with this router by its name in UCG.')),
				item(_('Kill Switch'), _('On (recommended)'),
					_('If the VPN drops, matching traffic stops. Other traffic can still go direct.')),
				item(_('Source'), _('Device / Network'),
					_('Select only the clients that need PassWall, such as your Mac.'),
					_('Avoid Any, the entire Default network and the R4 itself to prevent routing loops.')),
				item(_('Destination'), 'Any',
					_('Let PassWall handle public TCP and UDP traffic, including CDN connections.')),
				item(_('DNS'), '223.5.5.5',
					_('For R4 DNS, set this on the client and route TCP/UDP port 53. For dual stack, add 2400:3200::1.')),
				item(_('IPv6'), _('Optional'),
					_('Check IPv4 first. Only add IPv6 when return is available and the UCG translates the source to the tunnel IPv6 address.'))
			]),
			div('uf-gw-verify', [icon('controller'), div('', [
				E('b', {}, t(_('Check the return path'))),
				E('span', {}, t(_('Open a new connection on the selected device. In UniFi Flows, check that it uses the R4 VPN. A handshake alone does not confirm the route.')))
			])])
		]);
		const done = btn(_('Back'), 'btn cbi-button', () => {
			content.parentElement.removeAttribute('aria-label');
			back();
			origin.focus({ preventScroll: true });
		});
		const content = dialog(_('UCG policy guide'), [guide], [done]);
		content.parentElement.classList.add('uf-gw-guide-dialog');
	}

	function showState(d) {
		current = d;
		const vpn = d?.vpn_state;
		const waiting = !!d?.remaining;
		const available = d?.available === true;
		toggle.indeterminate = !available || waiting;
		toggle.checked = d?.enabled === true;
		const single = vpn?.paired && (!vpn.ipv6 || vpn.ipv6_active === false);
		toggle.disabled = !available || waiting || (!d.enabled && d.vpn && !vpn);
		const help = [helpLine(available ? nativeInfo :
			_('Requires three local R4 radios on LAN, a native UCG uplink and no controller provisioning.'))];
		if (d?.hardware) help.push(helpLine([
			d.hardware.ppe ? _('PPE enabled') : _('PPE unavailable'),
			d.hardware.mcu ? _('NPU ready') : _('NPU unavailable'),
			_('WireGuard runs in software')].join(' · ')));
		hint.body.replaceChildren(...help);
		pairStep.disabled = !d?.vpn || !vpn || waiting || !!d.enabled;
		pairLabel.textContent = vpn?.paired ? _('Disconnect PassWall return') : _('Pair WireGuard');
		pairHelp.trigger.setAttribute('aria-label', _('Help for %s').format(pairLabel.textContent));
		pairNote.textContent = d?.enabled ? restoreLAN : vpn?.paired ? _('Remove the UCG route before disconnecting.') : pairInfo;
		status.classList.toggle('uf-gw-connected', !!vpn?.connected);
		status.hidden = false;
		const state = !d ? unknown : !d.vpn ? _('Not installed') : !vpn ? unknown :
			!vpn.paired ? _('Not paired') : vpn.incomplete ? _('Incomplete pairing') : vpn.connected ? _('Recent WireGuard handshake') :
				vpn.active ? _('Waiting for a UCG handshake') : _('Return tunnel stopped');
		if (!single && !ipv6Help.body.hidden) closeSettingsHelp(area);
		families.hidden = !single;
		stateLabel.textContent = !vpn?.paired ? state : single ? '· ' + state : _('Dual stack') + ' · ' + state;
		notice.textContent = !d || (d.vpn && !vpn) ? _('Gateway status unavailable. Refresh to retry.') :
			waiting ? _('A Wi-Fi change is waiting for confirmation. It will roll back automatically.') :
				!d.vpn ? _('Install be14-ucg-gateway to pair with the UCG.') :
					d.enabled && !vpn.paired ? restoreLAN :
					vpn.incomplete ? _('Check the saved keys and permissions. Restore the original pairing or disconnect and pair again.') : '';
	}

	// Prefetch on opening settings. Keep the form mounted on tab changes, including
	// an unfinished public key. No gateway state or keys are stored between dialogs.
	async function load() {
		if (reading || editing) return;
		reading = refresh.disabled = true;
		area.setAttribute('aria-busy', 'true');
		toggle.disabled = pairStep.disabled = true;
		try {
			const d = await gatewayInfo().catch(() => null);
			const ok = typeof d?.available === 'boolean';
			checkedAt = ok && !d.remaining && (!d.vpn || d.vpn_state) ? performance.now() : null;
			showState(ok ? d : null);
		} finally {
			reading = refresh.disabled = false;
			area.removeAttribute('aria-busy');
		}
	}
	function show() {
		if (checkedAt == null || performance.now() - checkedAt >= 15000) load();
	}

	async function beginPair() {
		if (editing || reading || pairStep.disabled) return;
		if (!valid()) {
			notice.textContent = _('Client or settings changed. Close and refresh before retrying.');
			return;
		}
		if (current.vpn_state.paired) {
			ask(pairStep, _('Disconnect PassWall return'),
				_('Remove the UCG policy first. Stop the R4 tunnel and forget the paired public key?'),
				_('Disconnect'), async restore => {
					if (!(await gatewayChange('unpair', '')).saved) throw Error();
					restore();
					await load();
				});
			return;
		}
		editing = true;
		refresh.disabled = pairStep.disabled = toggle.disabled = true;
		notice.textContent = '';
		const s = await gatewayChange('server', '').catch(() => null);
		if (!s?.public || !valid() || !area.isConnected) {
			editing = refresh.disabled = false;
			showState(current);
			notice.textContent = error;
			return;
		}
		const dual = E('input', { type: 'checkbox' });
		const extra = div('uf-gw-params uf-gw-v6', []);
		dual.checked = !!(s.address6 && s.dns6);
		extra.hidden = !dual.checked;
		dual.addEventListener('change', () => { extra.hidden = !dual.checked; });
		const key = E('input', { type: 'text', readonly: 'readonly', value: s.public, click: e => e.target.select() });
		const peer = E('input', { type: 'text', maxlength: 44, autocomplete: 'off', spellcheck: 'false' });
		const copy = btn(_('Copy'), 'uf-gw-link', async () => {
			key.select();
			try {
				await navigator.clipboard.writeText(s.public);
				copy.textContent = _('Copied');
			} catch {
				key.focus();
				key.select();
				copy.textContent = _('Copy selection');
			}
		});
		const parameter = (label, value) => div('uf-gw-param', [text(label), E('b', {}, t(value))]);
		const alert = E('small', { 'class': 'uf-error', role: 'alert' });
		const guideLink = btn(guideTitle, 'uf-gw-link', showGuide);
		const cancel = btn(_('Cancel'), 'btn cbi-button', () => finish(false));
		const pair = action(_('Pair and start'), async () => {
			if (!valid()) {
				alert.textContent = _('Client or settings changed. Close and refresh before retrying.');
				return;
			}
			if (!/^[a-zA-Z0-9+/]{43}=$/.test(peer.value.trim()) || peer.value.trim() === s.public) {
				alert.textContent = _('Enter the UCG client public key only.');
				peer.focus();
				return;
			}
			pair.disabled = cancel.disabled = dual.disabled = guideLink.disabled = true;
			peer.readOnly = true;
			alert.textContent = '';
			try {
				if (!(await gatewayChange(dual.checked ? 'pair-dual' : 'pair', peer.value.trim())).saved) throw Error();
				finish(true);
			} catch {
				alert.textContent = dual.checked ? _('Check IPv6 uplink, PassWall IPv6 TPROXY and the shared rules before retrying.') : error;
				peer.readOnly = pair.disabled = cancel.disabled = dual.disabled = guideLink.disabled = false;
			}
		});
		function finish(saved) {
			peer.value = '';
			panel.remove();
			for (const child of area.children) child.hidden = false;
			editing = refresh.disabled = false;
			if (saved) {
				load();
				guide.button.focus({ preventScroll: true });
			} else {
				showState(current);
				pairStep.focus({ preventScroll: true });
			}
		}
		if (s.address6 && s.dns6) extra.append(parameter('Tunnel IPv6', s.address6), parameter('DNS IPv6', s.dns6));
		const panel = div('uf-gw-pair', [
			div('uf-gw-line', [E('strong', {}, t(_('Pair WireGuard'))), guideLink]),
			text(_('In UCG VPN Client, choose WireGuard → Manual and generate a key pair.')),
			div('uf-gw-params', [parameter('Tunnel IP', s.address), parameter('Server', s.endpoint),
				parameter('Port', s.port), parameter('DNS', s.dns)]),
			...(s.address6 && s.dns6 ? [E('label', { 'class': 'uf-check uf-gw-dual' },
				[dual, t(_('Also route IPv6'))]), extra] : []),
			div('uf-gw-field', [div('uf-gw-line', [E('label', { for: 'uf-gw-server' }, t(_('Public Server Key'))), copy]), key]),
			E('label', { 'class': 'uf-gw-field' }, [t(_('UCG client public key')), peer]),
			text(_('PassWall requires shared TCP/UDP TPROXY rules with per-device ACLs off.')),
			alert, div('uf-gw-actions', [cancel, pair])
		]);
		key.id = 'uf-gw-server';
		closeSettingsHelp(area);
		for (const child of area.children) child.hidden = true;
		area.appendChild(panel);
		copy.focus({ preventScroll: true });
	}

	toggle.addEventListener('change', async () => {
		const target = toggle.checked;
		toggle.checked = !target;
		if (reading || editing || !current?.available) return;
		if (!valid()) {
			notice.textContent = _('Client or settings changed. Close and refresh before retrying.');
			return;
		}
		const d = current;
		const paired = target && d.vpn_state?.paired;
		let ticket;
		if (paired) {
			// The check starts while the main radios are still on LAN.
			reading = toggle.disabled = pairStep.disabled = refresh.disabled = true;
			const result = await gatewayChange('prepare', d.revision).catch(() => ({}));
			reading = refresh.disabled = false;
			if (!valid() || !area.isConnected || d !== current) return;
			showState(d);
			if (!result.ticket) {
				notice.textContent = returnMessage(result.error, unavailable);
				return;
			}
			ticket = result.ticket;
		}
		const route = ['R4 LAN · 192.168.2.x', 'Default · 192.168.1.x'];
		const items = [
			['radio', _('Wi-Fi link'), _('Devices on all three bands will reconnect. Use wired or remote management.')]
		];
		if (target) items.push(['controller', _('VPN policy'),
			_('Without a UCG return policy, sites that require PassWall may be unreachable.')]);
		items.push(['timer', _('Timeout'), _('Otherwise, the previous settings will be restored.')]);
		const notes = items.map(([symbol, , message], i) => E('p', {
			id: 'uf-advice-' + i, 'class': i === 0 ? 'uf-selected' : ''
		}, [icon(symbol), E('span', {}, [
			...(symbol === 'timer' ? [E('strong', {}, t(_('Confirm within 100 seconds.'))), t(' ')] : []),
			t(message)
		])]));
		const choices = items.map(([symbol, name], i) => E('button', {
			type: 'button', 'aria-pressed': String(i === 0), 'aria-controls': notes[i].id,
			click: () => {
				choices.forEach((button, n) => {
					button.setAttribute('aria-pressed', String(n === i));
					notes[n].classList.toggle('uf-selected', n === i);
				});
				deadline.hidden = i === items.length - 1;
			}
		}, [icon(symbol), t(name)]));
		const deadline = E('small', { 'class': 'uf-gw-deadline' }, t(_('Automatic rollback if not confirmed in 100 seconds.')));
		const advice = div('uf-gw-advice', [div('uf-gw-choices', choices), ...notes, deadline]);
		const protect = E('input', { type: 'checkbox' });
		if (target) {
			protect.checked = true;
			protect.disabled = !!paired;
			const title = _('Protect PassWall access');
			const label = E('label', { 'class': 'uf-check' }, [protect, t(title)]);
			if (paired) {
				const help = settingsHelp('gw-protect', title,
					_('Switch within 3 minutes. IPv4 reconnects automatically. Dual-stack pairings also retry IPv6. No proxy traffic is required.'));
				protect.setAttribute('aria-describedby', help.body.id);
				advice.appendChild(div('uf-settings uf-gw-protect', [
					div('uf-form-caption', [label, help.trigger]), help.body]));
			} else {
				const impact = text('');
				function explain() {
					impact.textContent = protect.checked ? _('Pair a return tunnel first to protect PassWall access.') :
						_('Switch without checking PassWall. Sites that depend on it may be unavailable.');
				}
				protect.addEventListener('change', explain);
				explain();
				advice.appendChild(div('uf-gw-protect', [label, impact]));
			}
		}
		ask(toggle, target ? _('Switch Wi-Fi to UCG Default?') : _('Restore Wi-Fi to R4 LAN?'),
			advice,
			target ? _('Switch to Default') : _('Restore R4 LAN'), async () => {
				const protectedMode = target && protect.checked;
				if (protectedMode && !ticket) throw { error: 'return_unavailable' };
				protect.disabled = true;
				try {
					const job = await gatewayChange(protectedMode ? 'on-protected' : target ? 'on' : 'off', ticket || d.revision);
					if (!job.token) throw job;
					countdown(job, protectedMode);
				} finally {
					protect.disabled = !!paired;
				}
			}, target ? route : route.reverse());
	});
	load();
	return { key: 'gateway', label: _('Gateway'), sections: [control], onShow: show };
}

function assistSetting(toggle) {
	const title = _('NPU-assisted traffic statistics');
	const help = settingsHelp('npu-assist', title, [
		helpLine(_('The R4 uses PPE samples and verified NPU calculations. Traffic identifies applications locally.')),
		helpLine(_('Includes wired clients. Does not send application usage to the UCG or change routing.'))
	]);
	toggle.setAttribute('aria-describedby', help.body.id);
	return div('uf-check-field', [div('uf-form-caption', [
		E('label', { 'class': 'uf-check' }, [toggle, t(title)]), help.trigger]), help.body]);
}

function localWifiSettings(reload, back, assist) {
	const manage = btn(_('Configure direct Wi-Fi'), 'btn cbi-button cbi-button-action', () => showDirectWifi(() => {
		back();
		loadPaths();
		manage.focus({ preventScroll: true });
	}, reload));
	const paths = div('uf-paths', []);
	const routingNotes = div('uf-help-lines', []);
	const localTitle = _('Local Wi-Fi via UCG');
	const local = settingsGroup(localTitle, [manage], settingsHelp('local-wifi', localTitle,
		_('A separate Wi-Fi uses the UCG gateway. Your existing Wi-Fi keeps its routing rules.')));
	local.classList.add('uf-settings-action');
	function loadPaths() {
		const loading = E('small', { role: 'status' }, t(_('Loading…')));
		paths.replaceChildren(loading);
		routingNotes.replaceChildren();
		getDirect().then(d => {
			if (loading.parentNode !== paths) return;
			if (!Array.isArray(d.aps) || d.issue === 'unavailable') throw new Error();
			const entries = d.aps.map(a => E('li', {}, [
				div('uf-path-ssid', [E('strong', {}, t(a.ssid)), E('small', {}, t(bands[a.band]))]),
				E('span', { 'class': 'uf-path-route' }, t([a.ifname, a.bridge, a.direct ? _('UCG uplink') : null].filter(Boolean).join(' → ')))]));
			paths.replaceChildren(entries.length ? E('ul', {}, entries) : E('small', {}, t(_('No wireless interfaces reported.'))));
			if (d.masquerade) routingNotes.appendChild(helpLine(_('The R4 uplink has IPv4 masquerading configured. Translated connections share the R4 address.')));
			if (d.proxy) routingNotes.appendChild(helpLine(_('PassWall is enabled on the R4. For proxied connections the UCG sees the proxy endpoint.')));
		}).catch(() => {
			if (loading.parentNode === paths) paths.replaceChildren(
				E('small', { role: 'alert' }, t(_('Could not read the local Wi-Fi configuration.'))),
				btn(_('Retry'), 'btn cbi-button', loadPaths));
		});
	}
	const title = _('Current Wi-Fi paths');
	const pathHelp = settingsHelp('paths', title, [
		helpLine(_('“UCG uplink” means that clients on this Wi-Fi use the UCG as their gateway.')), routingNotes]);
	return { key: 'advanced', label: _('Advanced options'), sections: [assistSetting(assist), local, settingsGroup(title, [paths], pathHelp)],
		onShow: loadPaths };
}

async function showDirectWifi(back, reload) {
	const valid = reload.capture();
	if (!valid()) return;
	const title = _('Local Wi-Fi via UCG');
	const pending = E('p', { 'class': 'spinning' }, t(_('Loading…')));
	const goBack = div('right', [btn(_('Back'), 'btn cbi-button', back)]);
	ui.showModal(title, [pending, goBack]);
	const d = await getDirect().catch(() => ({}));
	if (!pending.isConnected) return;
	if (!Array.isArray(d.profiles)) {
		ui.showModal(title, [E('p', {}, t(_('Could not read the local Wi-Fi configuration.'))), goBack]);
		return;
	}
	const action = E('select', {}, [E('option', { value: '' }, t(_('Create a direct Wi-Fi network'))),
		...d.profiles.map(p => E('option', { value: p.id }, t(_('Remove %s').format(p.ssid) + ' · ' + p.bands.map(b => bands[b]).join(' / '))))]);
	const ssid = E('input', { type: 'text', value: d.aps.some(a => a.ssid === 'BPI-R4-UCG') ? '' : 'BPI-R4-UCG',
		maxlength: 32, autocomplete: 'off', spellcheck: 'false' });
	const key = E('input', { type: 'password', autocomplete: 'new-password', maxlength: 63 });
	const available = Object.keys(bands).filter(b => d.bands[b]);
	const checks = available.map(b => {
		const input = E('input', { type: 'checkbox', value: b, 'aria-describedby': 'uf-direct-bands-error' });
		input.checked = b === (available.includes('na') ? 'na' : available[0]);
		return { b, input, node: E('label', { 'class': 'uf-check' }, [input, t(bands[b])]) };
	});
	const upstream = d.issue === 'native_vlan' ? _('The uplink has no verified native VLAN for a new Wi-Fi interface.') :
		d.issue === 'upstream_dhcp' ? _('A local DHCP or IPv6 service is active on the UCG uplink.') :
		_('Save the UCG inform address and connect the R4 to a bridge where the UCG is the client gateway.');
	const nameHelp = _('Choose a unique Wi-Fi name with up to 32 bytes of printable text.');
	const keyHelp = _('Use 8–63 characters for the password. You can use English letters, digits, spaces and ASCII punctuation.');
	const errors = {
		slot: _('No spare wireless interface on the selected bands.'),
		duplicate: _('A local AP already uses this Wi-Fi name.'), conflict: _('The wireless configuration changed. Reopen this dialog.'),
		uplink_changed: _('The uplink changed before the Wi-Fi could be confirmed.'),
		readback: _('The wireless interface did not reach the requested state. The change was rolled back.') };
	const bandError = E('small', { id: 'uf-direct-bands-error', 'class': 'uf-error', role: 'alert' });
	const bandGroup = E('fieldset', { 'class': 'uf-bands' }, [E('legend', {}, t(_('Radio bands'))), ...checks.map(c => c.node), bandError]);
	bandGroup.addEventListener('input', () => {
		checks[0]?.input.removeAttribute('aria-invalid');
		bandError.textContent = '';
	});
	const routeNote = E('small', { 'class': d.issue ? 'uf-note uf-caution' : 'uf-route-note', tabindex: -1 },
		t(d.issue ? upstream : _('%s · %s · Gateway %s').format(d.network, d.bridge, d.gateway)));
	const create = settingsGroup(_('Create a direct Wi-Fi network'), [
		routeNote,
		settingsField('direct-ssid', _('Wi-Fi name (SSID)'), ssid, nameHelp),
		settingsField('direct-key', _('WPA3-Personal password'), key, keyHelp),
		bandGroup,
		...(d.issue ? [] : [E('small', { 'class': 'uf-note uf-caution' },
			t(available.length ? _('Applying may briefly disconnect clients on the selected bands.') : errors.slot))])
	]);
	const removal = E('small', { 'class': 'uf-note uf-caution' });
	function select() {
		create.hidden = !!action.value;
		removal.hidden = !action.value;
		if (action.value) removal.textContent = _('Clients using %s will disconnect.').format(d.profiles.find(p => p.id === action.value).ssid);
	}
	action.addEventListener('change', select);
	select();
	const err = E('p', { 'class': 'uf-error', role: 'alert' });
	const form = E('fieldset', { 'class': 'uf-settings uf-direct-form' }, [
		...(d.profiles.length ? [settingsField('direct-action', _('Action'), action)] : []), create, removal, err]);
	let request = d.request;
	showSaveDialog(settingsTitle(title), true, form, err, async send => {
		const profile = d.profiles.find(p => p.id === action.value);
		const change = profile ? { action: 'remove', id: profile.id, revision: profile.revision } :
			{ action: 'create', ssid: ssid.value, key: key.value, bands: checks.filter(c => c.input.checked).map(c => c.b),
				network: d.network, bridge: d.bridge, gateway: d.gateway };
		if (!profile) {
			if (d.issue) {
				routeNote.className = 'uf-note uf-error';
				window.requestAnimationFrame(() => routeNote.focus());
				return false;
			}
			if (!ssid.value.trim()) return invalidField(ssid, _('Enter a name for the new Wi-Fi.'));
			const size = new TextEncoder().encode(ssid.value).length;
			if (size > 32) return invalidField(ssid, _('This Wi-Fi name uses %d bytes. Shorten it to 32 bytes or fewer.').format(size));
			if (!/^[ -~]{8,63}$/.test(key.value)) return invalidField(key, keyHelp);
			if (!change.bands.length) {
				if (checks.length) return invalidField(checks[0].input, _('Select at least one radio band.'));
				throw new Error(errors.slot);
			}
		}
		change.request = request;
		let started = false;
		const result = await send(async () => {
			const reply = started ? await directProgress(request).catch(() => ({ state: 'working' })) :
				await applyDirect(JSON.stringify(change)).catch(() => ({ error: 'busy' }));
			if (reply.state === 'working') { started = true; return { error: 'busy' }; }
			return reply.state === 'done' ? { saved: true } : reply;
		}, () => started);
		if (!result.saved) {
			request = (await getDirect()).request;
			if (result.error === 'duplicate') return invalidField(ssid, errors.duplicate);
			if (result.error === 'credentials') return invalidField(ssid, _('Use visible characters and regular spaces in the Wi-Fi name.'));
			throw new Error(errors[result.error] || (result.error?.startsWith('upstream_') || result.error === 'native_vlan' ? upstream : _('Could not apply settings.')));
		}
		key.value = '';
		return true;
	}, reload, { back, minWait: 90, layout: 'uf-direct-dialog', valid });
}

function showSettings(d, reload) {
	const basicOnly = !!d.radio_error;
	const old = d.settings;
	let previous = old;
	const input = (value, attrs) => E('input', Object.assign({ type: 'text', value: value || '', autocomplete: 'off' }, attrs));
	const enabled = E('input', { type: 'checkbox' });
	enabled.checked = old.enabled;
	const wired = E('input', { type: 'checkbox' });
	wired.checked = old.wired_host;
	const assist = E('input', { type: 'checkbox', role: 'switch', id: 'uf-npu-assist' });
	assist.checked = old.npu_assist === true;
	const firstInform = 'http://192.168.1.1:8080/inform';
	const url = input(old.inform_url || (old.enabled ? firstInform : ''), { placeholder: _('Controller IP address'),
		dir: 'ltr', inputmode: 'url', spellcheck: 'false', autocapitalize: 'none', maxlength: 250 });
	function invalidUrl(message = _('Enter a controller IP such as 192.168.1.1, or a valid HTTP(S) inform URL.')) {
		categories.select('basic');
		return invalidField(url, message);
	}
	enabled.addEventListener('change', () => {
		if (enabled.checked && !url.value.trim() && !old.inform_url) {
			url.value = firstInform;
		}
		url.dispatchEvent(new Event('input'));
	});
	const version = input(old.firmware_version, { placeholder: d.default_version, maxlength: 27 });
	const net = E('select', {}, [...new Set([...d.networks, old.management_network])].filter(Boolean)
		.map(n => E('option', { value: n }, t(n))));
	net.value = old.management_network;
	const wid = input(old.wlan_id, { maxlength: 24 });
	const choices = new Map((basicOnly ? [] : d.candidates).map(x => [x.section, bands[x.band]]));
	for (const section of old.sections) if (!choices.has(section)) choices.set(section, '');
	const checks = [...choices].map(([section, band]) => {
		const field = E('input', { type: 'checkbox', value: section });
		field.checked = old.sections.includes(section);
		return { section, field, node: E('label', { 'class': 'uf-check' }, [field, t([section, band].filter(Boolean).join(' · '))]) };
	});
	const option = (value, label) => E('option', { value: value }, t(label));
	const bridges = d.provision_bridges || {};
	const provisionNet = d.provision_network || old.management_network;
	const bridge = E('select', {}, [...new Set([...Object.keys(bridges), provisionNet])].filter(Boolean)
		.map(n => option(n, bridges[n] && bridges[n] !== n ? n + ' · ' + bridges[n] : n)));
	bridge.value = provisionNet;
	const mode = E('select', {}, [option('off', _('Report only')), option('auto', _('Automatic · dedicated AP')),
		option('manual', _('Manual binding'))]);
	mode.value = old.auto_provision ? 'auto' : old.wlan_id ? 'manual' : 'off';
	const wlans = basicOnly ? [] : d.controller_wlans || [];
	const wlan = E('select', {}, [option('', _('Choose a controller Wi-Fi network')),
		...wlans.map(w => {
			const item = option(w.id, w.ssid + ' · ' + (w.in_use ? _('SSID already in use') : w.bands.map(b => bands[b]).join(' / ')));
			item.disabled = w.in_use;
			item.selected = old.auto_provision && w.id === old.wlan_id;
			return item;
		})]);
	const bandFields = div('uf-slot-fields');
	const reconnectNote = E('small', { 'class': 'uf-note uf-caution' }, t(_('Applying may briefly disconnect clients on the selected bands.')));
	let targets = [], bindingEdited = false;
	bandFields.addEventListener('input', () => {
		for (const field of targets) {
			field.removeAttribute('aria-invalid');
			field.closest('.uf-field').querySelector('.uf-error').textContent = '';
		}
	});
	function chooseTargets() {
		const selected = wlans.find(w => w.id === wlan.value);
		targets = [];
		bandFields.replaceChildren();
		reconnectNote.hidden = !selected;
		if (!selected) return;
		for (const b of Object.keys(bands).filter(b => selected.bands.includes(b))) {
			const slots = (basicOnly ? [] : d.slots || []).filter(s => s.band === b);
			const select = E('select', {}, [option('', slots.length ? _('Skip this band') : _('No spare secondary AP')),
				...slots.map(s => option(s.section, s.create ? _('Create a dedicated AP') : [s.ssid, s.section].filter(Boolean).join(' · ')))]);
			const saved = old.auto_provision && old.wlan_id === selected.id;
			select.value = (saved ? slots.find(s => old.sections.includes(s.section)) : slots.find(s => s.create))?.section || '';
			select.disabled = !slots.length;
			select.addEventListener('change', () => { bindingEdited = true; });
			targets.push(select);
			bandFields.appendChild(settingsField('band-' + b, bands[b], select));
		}
	}
	wlan.addEventListener('change', () => { bindingEdited = true; chooseTargets(); });
	chooseTargets();
	const defaultProvisionState = d.withdrawn ? _('WLAN withdrawn by controller') : d.provisioned ?
		_('Controller Wi-Fi applied') : _('Waiting for an applicable controller configuration');
	const provisionNotices = [];
	if (d.mlo_retry_paused)
		provisionNotices.push(_('MLO was rolled back. Update the Wi-Fi settings in UniFi Network to retry.'));
	else if (d.mlo_status === 'configured' && d.mlo_bands?.length >= 2)
		provisionNotices.push(_('MLO configured on %s').format(d.mlo_bands.map(b => bands[b]).join(' / ')));
	else if (d.mlo_status === 'busy')
		provisionNotices.push(_('Broadcasting independently. The MLO group is in use.'));
	else if (d.mlo_status === 'links')
		provisionNotices.push(_('Broadcasting independently. MLO needs at least two selected Wi-Fi 7 radios.'));
	else if (d.mlo_status === 'policy')
		provisionNotices.push(_('Broadcasting independently. MLO links need matching Wi-Fi and security settings.'));
	if (d.scheduled_bands?.length)
		provisionNotices.push(_('Paused by Wi-Fi schedule on %s').format(d.scheduled_bands.map(b => bands[b]).join(', ')));
	if (d.restricted_bands?.length)
		provisionNotices.push(_('Paused on %s due to an unsupported access policy').format(d.restricted_bands.map(b => bands[b]).join(', ')));
	if (d.acl_retry_bands?.length)
		provisionNotices.push(_('MAC filter could not be verified on %s. Update the Wi-Fi settings in UniFi Network to retry.').format(d.acl_retry_bands.map(b => bands[b]).join(', ')));
	const provisionState = provisionNotices.length ? provisionNotices.join(' · ') : defaultProvisionState;
	const uplinkMessages = {
		upstream_device: _('No active network device was found for %s.'),
		upstream_bridge: _('%s is not a network bridge. Select the bridge connected to the UCG.'),
		upstream_dhcp: _('Local DHCP or router advertisements are enabled on %s. Select the uplink served by the UCG.'),
		upstream_ipv4: _('Dedicated APs require the UCG IPv4 address in the inform URL.'),
		upstream_route: _('The route to the UCG does not go directly through %s.'),
		upstream_gateway: _('The UCG could not be confirmed as the client gateway on %s. Check the gateway assigned by DHCP.')
	};
	const uplinkNote = E('small', { id: 'uf-uplink-note', 'aria-live': 'polite' });
	function showUplink(issue, rejected, conflicts) {
		const iface = bridge.selectedOptions[0]?.textContent || bridge.value;
		const edited = bridge.value !== provisionNet || url.value.trim() !== old.inform_url;
		uplinkNote.className = 'uf-note';
		uplinkNote.classList.toggle('uf-error', rejected);
		uplinkNote.classList.toggle('uf-caution', !rejected && !edited && !!(issue || !d.upstream_ready));
		if (rejected) bridge.setAttribute('aria-invalid', 'true');
		else bridge.removeAttribute('aria-invalid');
		if (edited && !rejected)
			uplinkNote.textContent = _('The uplink will be checked when you apply the settings.');
		else if (issue === 'upstream_dhcp' && Array.isArray(conflicts) && conflicts.length) {
			const modes = { server: _('Server mode'), relay: _('Relay mode'), hybrid: _('Hybrid mode') };
			const services = { dhcpv4: 'DHCPv4', ra: 'RA', dhcpv6: 'DHCPv6' };
			uplinkNote.textContent = conflicts.map(row => {
				const configured = Object.keys(services).filter(k => row[k])
					.map(k => '%s (%s)'.format(services[k], modes[row[k]] || row[k]));
				return _('Under Network → Interfaces → %s → DHCP Server, check %s.').format(row.interface, configured.join(', '));
			}).concat(_('To use UCG for client addresses, disable the listed services on this uplink.')).join(' ');
		}
		else if (issue || (!edited && !d.upstream_ready))
			uplinkNote.textContent = (uplinkMessages[issue] || _('Could not verify the uplink for %s.')).format(iface);
		else
			uplinkNote.textContent = '';
	}
	showUplink(d.upstream_error, false, d.upstream_conflicts);
	bridge.addEventListener('change', () => showUplink(d.upstream_error, false, d.upstream_conflicts));
	url.addEventListener('input', () => showUplink(d.upstream_error, false, d.upstream_conflicts));
	const bridgeField = settingsField('uplink', _('Dedicated AP uplink'), bridge,
		_('Choose the bridge connected to the UCG. The UCG gives clients their IP addresses.'));
	bridgeField.appendChild(uplinkNote);
	bridge.setAttribute('aria-describedby', bridge.getAttribute('aria-describedby') + ' ' + uplinkNote.id);
	const wlanField = settingsField('wlan', _('Wi-Fi name (SSID)'), wlan,
		_('Choose a native personal or OWE network assigned to the E7. Create a secondary AP here or select an unused, disabled AP.'));
	const selectableWlan = wlans.some(w => !w.in_use);
	const emptyWlan = d.settings_received ? _('Assign a Wi-Fi with a new name to this E7 in UniFi Network, then reopen settings.') :
		_('Wait for the adopted E7 to receive Wi-Fi settings from the UCG.');
	if (!selectableWlan && !old.auto_provision) {
		wlanField.appendChild(E('small', { id: 'uf-wlan-empty', 'class': 'uf-note' }, t(emptyWlan)));
		wlan.setAttribute('aria-describedby', wlan.getAttribute('aria-describedby') + ' uf-wlan-empty');
	}
	const quick = settingsGroup(_('Controller Wi-Fi'), [wlanField, bandFields, reconnectNote,
		...(old.auto_provision ? [E('small', { 'class': 'uf-provision-state' }, t(provisionState))] : [])]);
	const manual = settingsGroup(_('Manual binding'), [
		settingsField('wlan-id', _('Controller WLAN ID'), wid, _('Leave unbound to report existing SSIDs. Select independent BSS interfaces to allow provisioning.')),
		...(checks.length ? checks.map(c => c.node) : [E('small', {}, t(_('No eligible independent BSS interfaces.')))])]);
	const modeHelp = E('p');
	const modeDescriptions = { off: _('Report existing Wi-Fi networks to the UCG.'),
		auto: _('Each SSID uses its radio’s channel. Enable MLO on the UCG Wi-Fi to group links across radios.'),
		manual: _('Link a controller WLAN ID to specific local APs.') };
	function switchMode() {
		bridgeField.hidden = quick.hidden = mode.value !== 'auto';
		manual.hidden = mode.value !== 'manual';
		modeHelp.textContent = modeDescriptions[mode.value];
	}
	mode.addEventListener('change', switchMode);
	switchMode();
	const err = E('p', { 'class': 'uf-error', role: 'alert' });
	const errors = { network: _('Select an available management interface.'),
		controller_config: _('Wait for the adopted E7 to receive Wi-Fi settings from the UCG.'),
		version: _('Use three or four numeric components, for example 8.8.16.20189.'),
		binding: _('Select one independent AP at most per band and enter its controller WLAN ID.'),
		slot: _('The chosen secondary AP is no longer available. Reopen settings to refresh.'),
		controller_wlan: _('Select a new, distinctly named WLAN assigned to this E7 in UniFi Network.'),
		conflict: _('Settings changed in another session. Close and reopen this form.'),
		service: _('Settings were saved. The agent could not reload. Tap Save and apply to retry.') };
	let reopen;
	const managementField = settingsField('management', _('Management interface'), net, _('Select the interface the E7 uses to reach its controller.'));
	if (d.paired && !recentInform(d)) {
		managementField.appendChild(E('small', { id: 'uf-management-note', 'class': 'uf-note uf-caution' },
			t(_('If the E7 went offline after switching interfaces, select the interface used for adoption. The dedicated AP uplink is under Wi-Fi provisioning.'))));
		net.setAttribute('aria-describedby', net.getAttribute('aria-describedby') + ' uf-management-note');
	}
	const connection = settingsGroup(_('Controller connection'), [
		E('label', { 'class': 'uf-check' }, [enabled, t(_('Enable UniFi agent'))]),
		settingsField('inform', _('Controller inform URL'), url, [
			helpLine(_('Enter the controller IP to use HTTP port 8080, or paste the full address.')),
			E('code', { dir: 'ltr' }, t(firstInform))]), managementField]);
	const wiredTitle = _('Show BPI-R4 as a wired client');
	const wiredHelp = settingsHelp('wired', wiredTitle, _('BPI-R4 requests its own DHCP address so it appears alongside the E7 in the UCG client list.'));
	wired.setAttribute('aria-describedby', wiredHelp.body.id);
	const identity = settingsGroup(_('Device identity'), [
		div('uf-check-field', [div('uf-form-caption', [E('label', { 'class': 'uf-check' }, [wired, t(wiredTitle)]), wiredHelp.trigger]), wiredHelp.body]),
		settingsField('firmware', _('Reported E7 firmware'), version, _('Leave empty to report %s to the controller.').format(d.default_version))]);
	const provisioning = settingsGroup(_('WLAN provisioning'), [settingsField('mode', _('Provisioning mode'), mode, [modeHelp]), bridgeField]);
	const categories = settingsCategories([
		{ key: 'basic', label: _('Basic settings'), sections: [connection, identity] },
		...(basicOnly ? [] : [
			{ key: 'wifi', label: _('Wi-Fi provisioning'), sections: [provisioning, quick, manual] },
			gatewaySettings(reload, () => reopen()),
			localWifiSettings(reload, () => reopen(), assist)
		])
	], err);
	reopen = showSaveDialog(settingsTitle(_('UniFi settings'), subtitle(d)), true, categories.form, err, async send => {
		const auto = basicOnly ? old.auto_provision : mode.value === 'auto', manualMode = mode.value === 'manual';
		const uplinkChanged = !old.auto_provision || net.value !== old.management_network || bridge.value !== provisionNet;
		let wlanId = '', sections = [];
		if (basicOnly || (auto && old.auto_provision && !bindingEdited)) {
			// The controller can reassign a withdrawn WLAN. Keep its binding across unrelated saves.
			wlanId = old.wlan_id;
			sections = old.sections.slice();
		} else if (auto) {
			wlanId = wlan.value;
			sections = targets.map(f => f.value).filter(Boolean);
		} else if (manualMode) {
			wlanId = wid.value.trim();
			sections = checks.filter(c => c.field.checked).map(c => c.section);
		}
		const cfg = { enabled: enabled.checked, wired_host: wired.checked, npu_assist: assist.checked, inform_url: url.value.trim(), firmware_version: version.value.trim(),
			management_network: net.value, provision_network: !basicOnly && auto && uplinkChanged ? bridge.value : old.provision_network || '',
			auto_provision: auto, wlan_id: wlanId, sections: sections.sort() };
		if (cfg.enabled && !cfg.inform_url) return invalidUrl();
		if (!basicOnly && auto && (!cfg.wlan_id || !sections.length)) {
			categories.select('wifi');
			if (!cfg.wlan_id) return invalidField(wlan, selectableWlan ? _('Choose a Wi-Fi from the list.') : emptyWlan);
			const available = targets.find(f => !f.disabled);
			return invalidField(available || wlan, available ? _('Select at least one radio band.') : errors.slot);
		}
		const reply = await send(() => configure(JSON.stringify(previous), JSON.stringify(cfg)));
		if (reply.error === 'url') return invalidUrl();
		if (reply.error === 'paired_url') return invalidUrl(_('The saved adoption belongs to another controller. Complete re-adoption before changing this URL.'));
		if (reply.error === 'upstream_ipv4') return invalidUrl(uplinkMessages.upstream_ipv4);
		if (reply.saved) {
			url.value = cfg.inform_url = reply.inform_url ?? cfg.inform_url;
			previous = cfg;
		}
		if (!basicOnly && Object.prototype.hasOwnProperty.call(uplinkMessages, reply.error)) {
			categories.select('wifi');
			showUplink(reply.error, true, reply.upstream_conflicts);
			window.requestAnimationFrame(() => bridge.focus());
			return false;
		}
		if (!reply.saved || reply.error) {
			if (reply.error === 'version' || reply.error === 'network') {
				categories.select('basic');
				return invalidField(reply.error === 'version' ? version : net, errors[reply.error]);
			}
			if (!basicOnly && ['controller_config', 'binding', 'slot', 'controller_wlan'].includes(reply.error)) {
				categories.select('wifi');
				return invalidField(manualMode ? wid : wlan, errors[reply.error]);
			}
			throw new Error(errors[reply.error] || _('Could not apply settings.'));
		}
		return true;
	}, reload, { layout: 'uf-category-dialog', valid: reload.capture(true) });
}

return view.extend({
	render() {
		const styles = loadStylesheet();
		let band = null, tab = 'clients', latest = null, stale = false, inFlight = null;
		let latestMode = null, sampledAt = 0, cancel, suspended = false, selection = 0;
		let management = null, generation = 0;
		const summary = summaryCard(reload, () => {
			if (reload.canEdit(true)) showSettings(management, reload);
		});
		const root = div('uf-page', [summary.node]);
		reload.activity = clientActivity(root);
		reload.hasSettings = () => !!management;
		reload.canEdit = basic => root.isConnected && L.hasViewPermission() !== false &&
			(basic ? !!management : !!latest && !stale);
		// Refreshing later cannot revive an editor that crossed a failed read.
		reload.capture = basic => {
			const opened = generation;
			return () => opened === generation && reload.canEdit(basic);
		};
		const visuals = div('uf-visuals');
		const detail = detailPanel(show, () => choose(band), reload);
		const rememberSignals = signalHistory(() => {
			if (tab === 'clients' && root.isConnected) detail.update(latest, tab, band, stale);
		});
		function show(key) {
			if (tab === key) return;
			if (tab === 'clients') reload.activity.bind(null);
			tab = key;
			selection++;
			keepReadingPosition(detail, visuals, () => detail.update(latest, tab, band, stale), true);
			refreshDetails();
		}
		function choose(key) {
			band = band === key ? null : key;
			if (tab !== 'clients') selection++;
			tab = 'clients';
			keepReadingPosition(detail, visuals, draw);
			refreshDetails();
		}
		function refreshDetails() {
			if (!inFlight && (latestMode !== tab || tab === 'clients')) reload();
		}
		function draw() {
			summary.update(latest, stale, sampledAt);
			// A failed radio census can still contain a fresh management receipt.
			const separate = stale && management?.radio_error === true &&
				typeof management.running === 'boolean' && typeof management.paired === 'boolean';
			const graph = separate ? topology(management, false, reload) : topology(latest, stale, reload);
			if (root.contains(detail.panel)) {
				visuals.firstElementChild.replaceWith(graph);
				distribution(latest, band, choose, visuals.lastElementChild);
			} else {
				visuals.replaceChildren(graph, distribution(latest, band, choose));
				root.append(visuals, detail.panel);
			}
			detail.update(latest, tab, band, stale);
		}
		function accept(data, requested, started) {
			// rpcd returns settings and two empty arrays on a failed radio read.
			// Keep a real zero-client snapshot distinct from this envelope.
			const cfg = data?.settings;
			const received = !data?.error && typeof cfg?.enabled === 'boolean';
			const rows = list => Array.isArray(list) && list.every(row =>
				row && typeof row === 'object' && !Array.isArray(row));
			const ok = received && !data.radio_error && rows(data.radios) && rows(data.clients);
			if (tab !== requested) return;
			const configOK = received && (data.radio_error === true || (ok && Array.isArray(data.candidates))) &&
				Array.isArray(data.networks) && data.networks.every(n => typeof n === 'string') &&
				Array.isArray(cfg.sections) && cfg.sections.every(s => typeof s === 'string') &&
				['wired_host','auto_provision'].every(k => typeof cfg[k] === 'boolean') &&
				['inform_url','management_network','provision_network','firmware_version','wlan_id']
					.every(k => typeof cfg[k] === 'string');
			const fresh = configOK ? data : null;
			const changed = !!management !== !!fresh || !!management?.radio_error !== !!fresh?.radio_error ||
				JSON.stringify(management?.settings) !== JSON.stringify(fresh?.settings);
			if (changed || (!ok && !stale)) generation++;
			management = fresh;
			latestMode = ok ? requested : null;
			if (!ok) {
				reload.activity.bind(null);
				const wasStale = stale;
				if (!stale) rememberSignals([]);
				stale = true;
				if (!latest) { summary.update(management); return; }
				if (wasStale && !management && !changed) return;
			} else {
				latest = { ...data, clients: rememberSignals(data.clients) };
				reload.activity.bind(requested === 'clients' ? latest : null);
				sampledAt = started;
				stale = false;
			}
			keepReadingPosition(detail, visuals, draw);
		}
		// Ignore obsolete replies, including failures. An inactive browser may
		// suspend all timers for longer than the RPC deadline.
		function reload(fresh) {
			if (suspended || document.hidden) return Promise.resolve();
			if (inFlight) return fresh === true ? inFlight.then(() => reload(true)) : inFlight;
			loadStylesheet();
			if (!latest) summary.loading();
			const requested = tab, selected = selection;
			const skip = {};
			let timer;
			const interrupted = new Promise(resolve => { cancel = () => resolve(skip); });
			async function read() {
				for (let attempt = 0; attempt < 2; attempt++) {
					const started = Date.now(), begin = globalThis.performance?.now();
					const limit = attempt ? 5000 : 12000;
					const timeout = new Promise(resolve => { timer = setTimeout(() => resolve(null), limit); });
					let data;
					try {
						data = await Promise.race([interrupted, timeout,
							getStatus(requested === 'radios', requested === 'clients')]);
					} catch (_) { data = null; }
					finally { clearTimeout(timer); }
					if (data === skip || suspended || document.hidden || selected !== selection) return;
					const elapsed = globalThis.performance?.now() - begin;
					if (elapsed >= limit || elapsed < 0) data = null;
					if (!attempt && (data == null || data.error === 'busy' || data.error === 'unavailable' ||
						(typeof data === 'object' && !Object.keys(data).length))) continue;
					accept(data || {}, requested, started);
					return;
				}
			}
			inFlight = read().finally(() => {
				cancel = inFlight = null;
				if (selected !== selection && !suspended) reload();
			});
			return inFlight;
		}
		function visibility() {
			if (!root.isConnected && latest) {
				document.removeEventListener('visibilitychange', visibility);
				cancel?.();
				return;
			}
			if (document.hidden) {
				suspended = true;
				cancel?.();
				reload.activity.bind(null);
			} else if (suspended) {
				suspended = false;
				reload(true);
			}
		}
		document.addEventListener?.('visibilitychange', visibility);
		if (document.hidden) suspended = true;
		else reload();
		poll.add(reload.activity.refresh, 1);
		poll.add(reload, 15);
		return styles.then(() => root);
	},
	handleSaveApply: null, handleSave: null, handleReset: null
});
