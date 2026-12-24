'use strict';
'require view';
'require rpc';
'require dom';
'require poll';

var callDpdkSnapshot = rpc.declare({ object: 'luci.dpdk', method: 'snapshot', reject: true, nobatch: true });
var callNpuStatus = rpc.declare({ object: 'luci.traffic', method: 'getNpuStatus', reject: true, nobatch: true });
var callSummary = rpc.declare({ object: 'luci.traffic', method: 'getSummary', reject: true, nobatch: true });
var callHourlyChunk = rpc.declare({ object: 'luci.traffic', method: 'getHourlyChunk', reject: true, nobatch: true, params: [ 'hours', 'cursor', 'offset', 'revision' ] });
var callSeries  = rpc.declare({ object: 'luci.traffic', method: 'getSeries', reject: true, nobatch: true, params: [ 'range' ] });
var callResolveNow = rpc.declare({ object: 'luci.traffic', method: 'resolveNow' });
var callLive    = rpc.declare({ object: 'luci.traffic', method: 'getLive', reject: true, nobatch: true, params: [ 'compact' ] });

// Keep a stalled RPC out of the other pollers. Late settlements have no
// side effects. A chunked transfer gets a separate deadline per chunk.
function timed(read, ms) {
	return new Promise(function(resolve, reject) {
		var timer = setTimeout(function() { reject(new Error('timeout')); }, ms || 4500);
		try {
			read().then(function(value) { clearTimeout(timer); resolve(value); },
				function(err) { clearTimeout(timer); reject(err); });
		}
		catch (err) { clearTimeout(timer); reject(err); }
	});
}

function lastSeen(at) {
	return at ? _('Last sample') + ' ' + new Date(at).toLocaleTimeString() : _('Status unavailable');
}

function counter(n) { return Number.isSafeInteger(n) && n >= 0; }
function bytePair(obj) { return obj && counter(obj.down) && counter(obj.up); }
function appCounter(obj) { return bytePair(obj) && typeof obj.name === 'string' && obj.name !== ''; }

function npuPercent(milli) {
	if (!Number.isInteger(milli) || milli < 0 || milli > 100000) return '—';
	if (milli === 0) return '0%';
	if (milli < 10) return '<0.01%';
	// Rounding must not imply that throttling or saturation was reached.
	var hundredths = Math.round(milli / 10);
	var below = (hundredths === 9500 || hundredths === 10000) && milli < hundredths * 10;
	return (below ? '<' : '') + (hundredths / 100).toFixed(2) + '%';
}

/* Reassemble the complete snapshot before exposing any totals to the view. */
function callHourly(hours, current, known) {
	var chunks = [], cursor = '', offset = 0, total = null, revision = '';
	function next() {
		return timed(function() { return callHourlyChunk(hours, cursor, offset, offset ? '' : known || ''); }).then(function(p) {
			if (current && !current()) throw new Error('Range changed');
			if (p && p.error) throw new Error(p.error);
			if (p && p.unchanged === true) {
				if (offset || !known || p.revision !== known) throw new Error('Invalid history revision');
				return null;
			}
			if (!p || typeof p.cursor !== 'string' || !p.cursor ||
				(cursor && p.cursor !== cursor) || p.offset !== offset ||
				!Number.isInteger(p.total) || p.total < 1 || p.total > 67108864 ||
				(total !== null && p.total !== total) || typeof p.data !== 'string' || p.data.length > 43692 ||
				typeof p.done !== 'boolean') throw new Error('Invalid history chunk');
			var raw = atob(p.data), bytes = new Uint8Array(raw.length);
			if (!raw.length || raw.length > 32768 || p.next !== offset + raw.length ||
				p.next > p.total || p.done !== (p.next === p.total) ||
				(!p.done && raw.length !== 32768)) throw new Error('Incomplete history chunk');
			for (var i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
			if (!offset && typeof p.revision === 'string' && p.revision.length <= 64) revision = p.revision;
			chunks.push(bytes); cursor = p.cursor; total = p.total; offset = p.next;
			if (!p.done) return next();
			var all = new Uint8Array(total), at = 0;
			chunks.forEach(function(b) { all.set(b, at); at += b.length; });
			var result = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(all));
			if (!result || !Array.isArray(result.hours) || !result.hours.every(function(b) {
				return b && typeof b.hour === 'string' && (b.iface == null || bytePair(b.iface)) &&
					(b.apps == null || Array.isArray(b.apps) && b.apps.every(appCounter)) &&
					(b.clients == null || Array.isArray(b.clients)) &&
					(b.iface || b.apps || b.clients);
			})) throw new Error('Invalid history snapshot');
			if (revision) result.revision = revision;
			return result;
		});
	}
	return next();
}

/* Vivid, evenly spaced hues: bright enough to read on a light card and to keep
 * their identity on a dark one. */
var PALETTE = [
	'#00b4ff', '#ff7a45', '#36cfc9', '#ff4d8d', '#7c5cff',
	'#ffc53d', '#40d97b', '#ff9f1c', '#5cd1ff', '#b37feb'
];

/* The colour of the ring's "nothing could name this" slice, and the only one on
 * the page that is not derived from a name.  It is not an application, so it
 * must not wear an application's colour: a hue out of the palette above would
 * read as one more thing that had been identified.  Fixed rather than hashed
 * from the label, because the label is translated - a hash of 未归属 would put
 * the slice in a different colour on a Chinese page than on an English one. */
var UNATTR_COLOR = '#9aa5b1';

var ICON = 26;   /* one size everywhere: list rows, donut legend */

/* Throughput history.  The collector keeps two tiers, so the range selector on
 * the chart is a choice of granularity, not of window width: 10 s points for
 * the last hour, 1 min points for the last day.  A point is [epoch, down, up]
 * in bytes, and the rate is bytes divided by the tier's interval. */
var SERIES_RANGES = {
	'1h':  { label: 'Last hour',      interval: 10 },
	'12h': { label: 'Last 12 hours',  interval: 60 },
	'24h': { label: 'Last 24 hours',  interval: 60 },
	'7d':  { label: 'Last 7 days',    interval: 3600 }
};
/* The one range control on the page.  It picks the window the application table
 * aggregates over, and because the throughput curve is that same window drawn at
 * a coarser granularity, it picks the tier the curve is read from too.  The page
 * used to carry two dropdowns for this - one in the hero for the table and one on
 * the chart for the tier - and they could be set to disagree. */
var RANGE_OPTIONS = [
	/* "Since start" is not a window, so the curve cannot follow it: it keeps the
	 * day tier, which is what the page opens on.  Every other choice is a window
	 * and the curve shows exactly that window. */
	{ value: 'session', label: 'Since start',   tier: '24h' },
	{ value: '1',       label: 'Last hour',     tier: '1h'  },
	{ value: '12',      label: 'Last 12 hours', tier: '12h' },
	{ value: '24',      label: 'Last 24 hours', tier: '24h' },
	{ value: '168',     label: 'Last 7 days',   tier: '7d'  }
];

function tierOfRange(v) {
	for (var i = 0; i < RANGE_OPTIONS.length; i++)
		if (RANGE_OPTIONS[i].value === v) return RANGE_OPTIONS[i].tier;
	return '1h';
}

/* The right padding is wide enough to hold the value labels, so they sit beside
 * the plot instead of inside it: they are right-anchored on the plot's right
 * edge, and with a 10px margin the floor label sat where the upload curve runs,
 * which drew a line through "0 B/s".  A label a curve can cross is worse than a
 * slightly narrower plot. */
var CHART_W = 720, CHART_H = 190, CHART_PAD = { l: 10, r: 54, t: 14, b: 22 };
/* A phone gets its own canvas.  The chart is drawn in user units and its labels
 * are sized in those units, so a 720-unit box scaled into a 275px column renders
 * 9-unit text at about 3.5px and flattens the plot into a 72px ribbon - the curve
 * is there, and nobody can read it.  Fewer units across means the same labels come
 * out at a readable size, and a squarer box keeps a usable plot height. */
var CHART_NARROW_W = 300, CHART_NARROW_H = 130,
    CHART_NARROW_PAD = { l: 8, r: 42, t: 12, b: 20 },
    CHART_NARROW_MAX = 624;

/* Names that are not an application or a website but a bucket: a protocol
 * (SSL/TLS, QUIC, ...) or an infrastructure category (CDN, Ads, ...).  They are
 * drawn with their category glyph and muted text, so a row reads as "what kind
 * of traffic" rather than "which product".  Kept in sync with the bucket names
 * the collector produces and with the glyph files shipped for them. */
var BUCKETS = {
	'Ads': 1, 'Adult': 1, 'AI': 1, 'Android App Download': 1,
	'Automotive': 1, 'Blog': 1, 'Browser': 1, 'Business': 1,
	'CDN': 1, 'Certificate': 1, 'Cloud Storage': 1, 'Communication': 1,
	'Crypto': 1, 'DDNS': 1, 'DHCP': 1, 'DNS': 1,
	'Education': 1, 'Email': 1, 'Entertainment': 1, 'Finance': 1,
	'FLV': 1, 'RTMP': 1, 'Food': 1, 'Forums': 1, 'FTP': 1,
	'Games': 1, 'Geo': 1, 'Government': 1, 'Hardware': 1,
	'Health': 1, 'HTTP': 1, 'ICMP': 1, 'IPSec': 1,
	'IPTV': 1, 'L2TP': 1, 'Logistics': 1, 'Media': 1,
	'Media Server': 1, 'MQTT': 1, 'MSSQL': 1, 'MySQL': 1,
	'NTP': 1, 'Other': 1, 'PostgreSQL': 1, 'PPTP': 1,
	'Proxy': 1, 'QUIC': 1, 'RADIUS': 1, 'RDP': 1,
	'Redis': 1, 'RTSP': 1, 'Security': 1, 'Shopping': 1,
	'SIP': 1, 'SMB': 1, 'SMS': 1, 'SNMP': 1,
	'Social': 1, 'Software': 1, 'Speed Test': 1, 'SSH': 1,
	'SSL/TLS': 1, 'STUN': 1, 'Telnet': 1, 'Torrent': 1,
	'Tracker': 1, 'VPN': 1, 'Website': 1, 'Wiki': 1
};

function isBucket(name) { return BUCKETS[name] === 1; }

/* Only explicit, reviewed aliases are grouped.  A shared CDN is never treated
 * as the product whose files it happened to deliver. */
var SERVICE_ALIASES = {
	'samsung.com.cn': 'Samsung',
	'samsungcloudcn.com': 'Samsung',
	'samsunggalaxy.com.cn': 'Samsung',
	'aibixby.com.cn': 'Samsung',
	'srcgsre.com': 'Samsung',
	'producthunt.com': 'Product Hunt',
	'brandfetch.io': 'Brandfetch',
	'trip.com': 'Trip.com',
	'zohopublic.com.cn': 'Zoho'
};
var SERVICE_TARGETS = {};
Object.keys(SERVICE_ALIASES).forEach(function(k) { SERVICE_TARGETS[SERVICE_ALIASES[k]] = 1; });
var ICON_ALIASES = {
	/* Artwork only. Keep the original site labels and accounting separate. */
	'googlevideo.com': 'youtube', 'gvt1.com': 'google',
	'xn--ngstr-lra8j.com': 'google', 'oaistatic.com': 'openai',
	'小米': 'xiaomi', '红米': 'xiaomi', '联想': 'lenovo', '华为': 'huawei',
	'苹果': 'apple', '荣耀': 'honor', '三星': 'samsung', '一加': 'oneplus',
	'华硕': 'asus', '戴尔': 'dell', '惠普': 'hp', '群晖': 'synology',
	'威联通': 'qnap', '海康威视': 'hikvision', '佳能': 'canon', '大疆': 'dji',
	'WangSuKeJi': 'cdn', 'WangXinKeJi': 'cdn', 'z1cdn.com': 'cdn',
	'Product Hunt': 'producthunt', 'DigiCert': 'certificate',
	'digicert.com': 'certificate',
	'Rockstar': 'rockstargames', 'Rockstar Games': 'rockstargames',
	'Square Enix': 'squareenix', 'Steam Deck': 'steamdeck',
	'Mihoyo Cn': 'hoyoverse', 'PlayStation 5': 'playstation5',
	'PlayStation 4': 'playstation4', 'Blue Archive': 'bluearchive',
	'Heroic Games Launcher': 'heroicgameslauncher', 'Game Science': 'gamescience',
	'PlayStation Vita': 'playstationvita', 'PlayStation Portable': 'playstationportable',
	'PlayStation 2': 'playstation2', 'PlayStation 3': 'playstation3',
	'Roblox Studio': 'robloxstudio', 'YouTube Gaming': 'youtubegaming'
};

function iconName(name) { return ICON_ALIASES[name] || SERVICE_ALIASES[name] || name; }

function avatarLabel(name) {
	var host = websiteHost(name);
	return host ? host.replace(/^www\./, '').split('.')[0].slice(0, 2).toUpperCase() : (name || '?').charAt(0).toUpperCase();
}

function groupServices(items) {
	var groups = {}, out = [];
	items.forEach(function(a) {
		var service = SERVICE_ALIASES[a.name] || a.name;
		if (service !== a.name || SERVICE_TARGETS[service]) {
			if (!groups[service]) {
				groups[service] = { name: service, down: 0, up: 0, bytes: 0,
					children: [], clients: undefined, top: '' };
				out.push(groups[service]);
			}
			groups[service].down += a.down;
			groups[service].up += a.up;
			groups[service].bytes += a.bytes;
			groups[service].children.push(a);
		}
		else out.push(a);
	});
	out = out.map(function(a) {
		if (a.children && a.children.length === 1 && a.children[0].name === a.name)
			return a.children[0];
		return a;
	});
	return out.sort(function(a, b) { return b.bytes - a.bytes; });
}

/* The headline total of the session: what the box actually carried.
 *
 * It comes from the interface counters the collector publishes as summary.iface
 * (read from /proc/net/dev).  Those sit in the driver, below the fast path that
 * flow offloading uses, so they count the forwarded traffic that never reaches
 * netfilter or conntrack - which is why the old headline, the sum of the
 * per-application attribution (summary.totals), understated the traffic by about
 * twenty times on a router with offloading on.
 *
 * summary.totals is the fallback for a router whose WAN device could not be
 * identified, and it is a *session* reading either way: there is no interface
 * counter for a range, so the ranged view must never call this.
 *
 * Numbers, never NaN: a missing or non-numeric field falls back, and the source
 * is returned so the caller can label the figure honestly. */
function headlineTotals(s) {
	var t = (s && s.totals) || {};
	var ifc = s && s.iface;
	if (bytePair(ifc)) {
		var d = ifc.down, u = ifc.up;
		return { down: d, up: u, total: d + u, source: 'iface' };
	}
	d = Number(t.down) || 0;
	u = Number(t.up) || 0;
	return { down: d, up: u, total: d + u, source: 'totals' };
}

/* Address to device name, taken from the live snapshot, which carries the names
 * a DHCP lease gave.  The archive stores the address it saw; turning that into a
 * name is presentation, and the live map is the one place that knows it. */
var clientNames = {};
function clientName(v) { return (v && clientNames[v]) ? clientNames[v] : (v || ''); }
function rememberNames(s) {
	clientNames = {};
	((s && s.clients) || []).forEach(function(c) {
		if (c && c.ip && c.name) clientNames[c.ip] = c.name;
	});
}

/* A row is only worth drawing when something was actually measured. */
function hasTraffic(item) { return (item.down + item.up) > 0; }

function fmtBytes(n) {
	n = Number(n) || 0;
	var units = [ 'B', 'KiB', 'MiB', 'GiB', 'TiB' ], i = 0;
	while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
	if (i === 0) return n.toFixed(0) + ' B';
	return (n < 10 ? n.toFixed(2) : n < 100 ? n.toFixed(1) : n.toFixed(0)) + ' ' + units[i];
}

function fmtRate(bps) {
	if (!(bps > 0)) return '0 B/s';
	return fmtBytes(bps) + '/s';
}

/* Which icons exist, so the page never asks for one that does not.
 *
 * There are two sets: the ~860 shipped inside the package and whatever the
 * router has fetched into /traffic-icons.  Each has an index beside it, and each
 * index is one small request, so a page load costs two requests instead of one
 * doomed request per application without an icon - 381 of them on a real router,
 * which buried every other console message and made a working page look broken.
 *
 * The fallback differs on purpose.  An unreadable cache index means "the router
 * has fetched nothing", which is the honest answer and costs only a letter
 * avatar.  An unreadable SHIPPED index would mean showing no icons at all for a
 * whole page load, far worse than a few 404s, so in that case the URL is tried
 * as before. */
var shippedIcons = null, cachedIcons = null, shippedIndexFailed = false,
	iconIndexPromise = null, domainIcons = {}, websiteIcons = {};

/* These public resources must not carry an RPC cookie to a redirected origin.
 * Bound the response while streaming, rather than after allocating its body. */
function fetchIconIndex(url, limit, fresh) {
	var controller = typeof AbortController === 'function' ? new AbortController() : null;
	var timer = controller ? setTimeout(function() { controller.abort(); }, 4000) : null;
	var options = { credentials: 'same-origin', mode: 'same-origin', redirect: 'error', cache: fresh ? 'no-cache' : 'default' };
	if (controller) options.signal = controller.signal;
	return fetch(url, options).then(function(r) {
		var length = r.headers && Number(r.headers.get('content-length'));
		var type = r.headers && r.headers.get('content-type');
		if (!r.ok || length > limit || /^text\/html\b/i.test(type || '')) {
			if (controller) controller.abort();
			return null;
		}
		if (!r.body || typeof r.body.getReader !== 'function')
			return r.text().then(function(text) { return text.length <= limit ? text : null; });
		var reader = r.body.getReader(), chunks = [], size = 0;
		function next() {
			return reader.read().then(function(part) {
				if (part.done) {
					var bytes = new Uint8Array(size), at = 0;
					chunks.forEach(function(b) { bytes.set(b, at); at += b.length; });
					return new TextDecoder('utf-8', { fatal: true }).decode(bytes);
				}
				size += part.value.length;
				if (size > limit) { reader.cancel().catch(function() {}); return null; }
				chunks.push(part.value); return next();
			});
		}
		return next();
	}).catch(function() { return null; }).finally(function() { if (timer !== null) clearTimeout(timer); });
}

function websiteHost(name) {
	var host = String(name).trim().toLowerCase();
	if (/^https?:\/\//.test(host)) {
		try { var url = new URL(host); if (url.username || url.password) return null; host = url.hostname; }
		catch (e) { return null; }
	}
	host = host.replace(/\.$/, '');
	if (host.length > 253 || host.indexOf('.') < 0) return null;
	var labels = host.split('.'), tld = labels[labels.length - 1];
	if (labels.some(function(label) { return !label || label.length > 63 || !/^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$/.test(label); }) ||
		(!/^[a-z]{2,}$/.test(tld) && !/^xn--[a-z0-9-]+$/.test(tld)) ||
		/^(?:local|localhost|internal|invalid|test|example|home|lan)$/.test(tld)) return null;
	return host;
}

/* Keep in sync with the App's WebsiteHost and the Lua cache discoverer. */
var WEBSITE_SUFFIXES = {};
('com net org io cn ai app dev co tv me com.cn net.cn org.cn gov.cn edu.cn ' +
	'co.uk org.uk ac.uk gov.uk net.uk com.au net.au org.au edu.au gov.au ' +
	'co.jp ne.jp or.jp ac.jp go.jp co.nz net.nz org.nz co.kr com.tw com.hk com.sg com.br co.in co.za ' +
	'github.io gitlab.io codeberg.page pages.dev workers.dev vercel.app netlify.app appspot.com ' +
	'firebaseapp.com web.app blogspot.com blogspot.co.uk wordpress.com notion.site cloudfront.net ' +
	'azurewebsites.net azurestaticapps.net herokuapp.com readthedocs.io readthedocs.org surge.sh ' +
	'duckdns.org ddns.net synology.me myqnapcloud.com r2.dev').split(' ').forEach(function(s) { WEBSITE_SUFFIXES[s] = 1; });
function websiteParents(host) {
	var labels = host.split('.'), result = [];
	if (/\.amazonaws\.com$/.test(host)) return result;
	for (var i = 1; i < labels.length; i++) {
		if (WEBSITE_SUFFIXES[labels.slice(i).join('.')]) {
			for (var p = 1; p < i; p++) result.push(labels.slice(p).join('.'));
			break;
		}
	}
	return result;
}

function loadWebsiteIndex() {
	return fetchIconIndex('/traffic-site-icons/websites.tsv', 4 * 1024 * 1024, true)
		.then(function(text) {
			if (text === null) return websiteIcons;
			var map = {};
			text.split('\n').forEach(function(line) {
				var cols = line.trim().split('\t'), host = cols[0];
				if (cols.length < 2 || cols.length > 3 || websiteHost(host) !== host) return;
				if (cols[1] !== host + '.png' && cols[1] !== host + '.ico' && cols[1] !== host + '.svg') return;
				if (cols.length === 3 && !/^\d{1,16}$/.test(cols[2])) return;
				map[host] = cols[1] + (cols.length === 3 ? '?v=' + cols[2] : '');
			});
			return Object.keys(map).length || !text.trim() ? map : websiteIcons;
		}).catch(function() { return websiteIcons; });
}

/* Exact host first, then the closest cached parent above a known suffix.
 * Unknown suffixes stay exact-only. Shared hosting suffixes are boundaries too;
 * this conservative set is not a complete public-suffix database. */
function websiteIconFile(name, map) {
	var host = websiteHost(name);
	if (!host) return null;
	if (map[host]) return map[host];
	var parents = websiteParents(host);
	for (var i = 0; i < parents.length; i++) {
		var file = map[parents[i]];
		if (file) return file;
	}
	return null;
}

function refreshWebsiteIcons() {
	return loadWebsiteIndex().then(function(map) {
		var previous = websiteIcons; websiteIcons = map;
		document.querySelectorAll('.tf-icon[data-site]').forEach(function(box) {
			var name = box.getAttribute('data-site');
			if (websiteIconFile(name, map) !== websiteIconFile(name, previous) && box.parentNode)
				box.parentNode.replaceChild(makeIcon(name), box);
		});
	});
}

function loadIndex(url, onFail) {
	return fetchIconIndex(url, 128 * 1024, false)
		.then(function(t) {
			if (t === null) { onFail(); return {}; }
			var m = {};
			t.split('\n').forEach(function(l) {
				l = l.trim();
				if (l.length <= 128 && /^[a-z0-9-]+$/.test(l)) m[l] = 1;
			});
			return m;
		})
		.catch(function() { onFail(); return {}; });
}

function loadDomainIndex() {
	return fetchIconIndex(L.resource('traffic/icons/domains.tsv'), 1024 * 1024, false)
		.then(function(t) {
			var m = {};
			(t || '').split('\n').forEach(function(line) {
				if (!line || line.charAt(0) === '#') return;
				var cols = line.trim().split('\t');
				if (cols.length === 2 && websiteHost(cols[0]) === cols[0] &&
					/^[a-z0-9-]+$/.test(cols[1])) m[cols[0]] = cols[1];
			});
			return m;
		}).catch(function() { return {}; });
}

function ensureIconIndexes() {
	if (iconIndexPromise) return iconIndexPromise;
	iconIndexPromise = Promise.all([
		loadIndex(L.resource('traffic/icons/index.txt'), function() { shippedIndexFailed = true; }),
		loadIndex('/traffic-icons/index.txt', function() {}),
		loadDomainIndex(), loadWebsiteIndex()
	]).then(function(m) { shippedIcons = m[0]; cachedIcons = m[1]; domainIcons = m[2]; websiteIcons = m[3]; });
	return iconIndexPromise;
}

function slug(name) {
	return String(name).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
}

function iconKey(name) {
	var key = slug(iconName(name));
	if ((shippedIcons && shippedIcons[key]) || (cachedIcons && cachedIcons[key])) return key;
	/* A packaged domain index connects verified brand-owned sites to artwork
	 * even when the domain and official icon slugs differ.  Longest suffix first
	 * lets a subdomain use its parent's mark without querying a third party. */
	var host = websiteHost(name);
	if (host) {
		var parents = [host].concat(websiteParents(host));
		for (var i = 0; i < parents.length; i++) {
			var mapped = domainIcons[parents[i]];
			if (mapped && shippedIcons && shippedIcons[mapped]) return mapped;
		}
	}
	/* A bare site such as stripe.com can reuse the packaged stripe mark.  Only
	 * common public suffixes are accepted; arbitrary subdomains and similarly
	 * named CDN hosts must keep their own identity. */
	var m = /^([a-z0-9][a-z0-9-]*)\.(?:com|net|org|io|cn|ai|app|dev|co|tv|me|com\.cn|net\.cn|org\.cn)$/i.exec(name);
	if (m) {
		var root = slug(m[1]);
		if ((shippedIcons && shippedIcons[root]) || (cachedIcons && cachedIcons[root])) return root;
	}
	return key;
}

/* Colours are derived from the application name, never from its rank, so an
 * application keeps the same colour while the ranking moves around.  Two names
 * that hash to the same slot are separated in *name* order, which is also
 * rank-independent - so the palette stays stable across refreshes. */
var colorMap = {};

function baseIndex(name) {
	var h = 0, s = String(name);
	for (var i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0;
	return h % PALETTE.length;
}

function assignColors(items) {
	var used = {}, map = {};
	var names = items.map(function(a) { return a.name; })
		.filter(function(n, i, arr) { return arr.indexOf(n) === i; })
		.sort();
	names.forEach(function(n) {
		var i = baseIndex(n), guard = 0;
		while (used[i] && guard++ < PALETTE.length) i = (i + 1) % PALETTE.length;
		used[i] = true;
		map[n] = i;
	});
	return map;
}

function colorFor(name) {
	var i = (name in colorMap) ? colorMap[name] : baseIndex(name);
	return PALETTE[i];
}

/* Icon: a bundled SVG if one exists for this name, else a letter avatar in the
 * app's own colour.  Same box size either way, so rows never jump.
 *
 * There are two places an icon can come from: the SVGs shipped inside the
 * package, and a cache the router may have filled at runtime.  The packaged one
 * wins; the cache is only consulted when it is missing, and the letter avatar
 * stays when neither has it.  Nothing here reaches the network - a page must not
 * depend on an upstream icon host being reachable, which is the whole reason the
 * fetching, when it is enabled at all, happens on the router and not here.
 *
 * `color` overrides the name-derived colour for the rows that are not
 * applications - the ring's 未归属 slice - so the avatar agrees with the slice. */
function makeIcon(name, color) {
	var box = E('span', {
		'class': 'tf-icon',
		'data-site': String(name),
		'style': 'background:' + (color || colorFor(name))
	}, [ E('span', { 'class': 'tf-icon-letter' }, [ avatarLabel(name) ]) ]);

	function loadImage() {
	var tries = [];
	/* ask only for what an index says exists; if the shipped index could not be
	 * read, fall back to asking, because a failed index must not cost the whole
	 * page its icons */
	var key = iconKey(name);
	if (shippedIndexFailed || !shippedIcons || shippedIcons[key])
		tries.push(L.resource('traffic/icons/' + key + '.svg'));
	if (cachedIcons && cachedIcons[key])
		tries.push('/traffic-icons/' + key + '.svg');
	var site = websiteIconFile(name, websiteIcons);
	if (site) tries.push('/traffic-site-icons/' + site);
	/* Nothing is known to exist.  Do not create an <img> at all: an empty src
	 * makes the browser request the page itself, which is a worse request to
	 * emit than the one this was meant to avoid.  The letter avatar above is
	 * already the right answer. */
	if (!tries.length) return;
	var img = new Image();
	/* This image is attached only after onload, keeping the letter visible on
	 * failure. Lazy loading a detached image prevents onload from ever firing. */
	img.decoding = 'async';
	img.onload = function() {
		box.textContent = '';
		box.style.background = site || websiteHost(name) ? '#f8fafc' : 'transparent';
		box.style.boxShadow = 'none';
		img.className = 'tf-icon-img';
		box.appendChild(img);
	};
	img.onerror = function() {
		if (tries.length) img.src = tries.shift();
	};
	img.src = tries.shift();
	}
	if (iconIndexPromise && (!shippedIcons || !cachedIcons))
		iconIndexPromise.then(loadImage);
	else loadImage();
	return box;
}

/* Donut drawn with one stroked circle per slice (dash offset), which needs no
 * arc maths and stays crisp at any size.  `total` is the denominator of every
 * slice, so the slices add up to the whole circle; the caller passes the number
 * the headline and the table's first row show, not the sum of the named rows. */
function makeDonut(items, total) {
	var size = 168, stroke = 20, r = (size - stroke) / 2, c = 2 * Math.PI * r;
	var svg = S('svg', { 'width': size, 'height': size, 'viewBox': '0 0 ' + size + ' ' + size,
		'class': 'tf-donut-svg' });
	var g = S('g', { 'transform': 'translate(' + (size / 2) + ',' + (size / 2) + ') rotate(-90)' });

	if (!total || !items.length) {
		g.appendChild(S('circle', { 'class': 'tf-ring', 'r': r, 'fill': 'none', 'stroke': 'rgba(140,160,180,.22)', 'stroke-width': stroke }));
	}
	else {
		var offset = 0;
		for (var i = 0; i < items.length; i++) {
			var frac = items[i].bytes / total;
			var len = Math.max(frac * c - 2, 0.6);
			g.appendChild(S('circle', {
				'r': r, 'fill': 'none', 'stroke-linecap': 'butt',
				/* the marker, not the name, decides: the unattributed slice is
				 * named by a translated string and must stay neutral grey */
				'stroke': items[i].unattr ? UNATTR_COLOR : colorFor(items[i].name),
				'stroke-width': stroke,
				'stroke-dasharray': len + ' ' + (c - len),
				'stroke-dashoffset': -offset
			}));
			offset += frac * c;
		}
	}
	svg.appendChild(g);
	if (!total || !items.length) {
		svg.appendChild(S('text', { 'x': size / 2, 'y': size / 2 + 4, 'text-anchor': 'middle',
			'class': 'tf-donut-empty', 'text': _('No traffic recorded yet.') }));
	}
	return svg;
}

// TOPS is a static section on wide screens. The mobile button and its
// expanded state survive polling and viewport changes.
function hardwareHead(card, title, extra, mirror) {
	var parts = [ el('span', { 'class': 'tf-tops-title' }, [ title ]) ];
	if (card.topsToggle) parts.unshift(card.topsToggle);
	return el(card.topsToggle ? 'div' : 'summary',
		{ 'class': 'tf-tops-head' + (mirror ? ' tf-mirror-head' : '') }, parts.concat(extra));
}

function hardwareNote(card, title, state) {
	dom.content(card, [ hardwareHead(card, title, [
		el('span', { 'class': 'tf-tops-state' }, [ state ])
	]) ]);
	card.style.display = '';
}

function hardwareCard(title, tops) {
	var card = el(tops ? 'section' : 'details', { 'class': 'tf-card tf-tops-card' });
	if (tops) {
		card.topsToggle = el('button', { type: 'button', 'class': 'tf-tops-toggle',
			'aria-label': title, 'aria-expanded': 'false', click: function() {
				var open = card.classList.toggle('tf-tops-open');
				card.topsToggle.setAttribute('aria-expanded', String(open));
			} });
	}
	else {
		card.open = !(typeof window !== 'undefined' && window.matchMedia && window.matchMedia('(max-width: 52rem)').matches);
	}
	hardwareNote(card, title, _('Loading…'));
	return card;
}

function el(tag, attrs, children) { return E(tag, attrs || {}, children || []); }

/* Optional metadata only. Keep malformed or incomplete observations distinct
 * from a genuine empty table, and never feed these fields into byte totals.
 */
function topsDiagnosisModel(r, tunnels) {
	var uint = function(v, max) { return Number.isInteger(v) && v >= 0 && v <= max; };
	var sint = function(v, max) { return Number.isInteger(v) && Math.abs(v) <= max; };
	var u64 = function(v) { return typeof v === 'string' && /^(0|[1-9][0-9]{0,19})$/.test(v) &&
		(v.length < 20 || v <= '18446744073709551615'); };
	var address = function(v) { return typeof v === 'string' && v.length <= 45 && /^[0-9a-fA-F:.]+$/.test(v); };
	var reasons = {
		eligible: _('Tunnel recognized'), parameters: _('Parameters prepared'), sync_pending: _('Waiting for synchronization'),
		npu_not_ready: _('NPU not ready'), security_policy: _('Security policy restriction'),
		invalid_metadata: _('Invalid offload metadata'), unsupported_protocol: _('Unsupported packet format'),
		parameter_error: _('Parameter parsing failed'), no_tunnel: _('Tunnel or output device unavailable'),
		no_memory: _('Offload resources exhausted'), mark_excluded: _('Excluded by packet mark'),
		algorithm_excluded: _('ALG or offload policy excluded'), no_mac_header: _('Ethernet header unavailable'),
		no_flow_hash: _('No valid PPE flow slot'), no_route: _('Route or neighbor resolution failed'),
		unsupported_device: _('Output device cannot be offloaded'), vlan_policy: _('Excluded by VLAN policy'),
		dpi_wait: _('Waiting for traffic identification'), bind_threshold: _('Binding threshold not reached'),
		fragment: _('Fragmented packet'), mtu: _('MTU exceeds offload limit'),
		account_owner: _('Flow owner or version changed'), account_unavailable: _('Flow accounting unavailable'),
		prefill: _('Binding parameters staged'), bound: _('Binding submitted'),
		decap_pending: _('Waiting for decapsulation binding'), rejected: _('Binding condition not met')
	};
	var f = r.flow_diagnostics, c = r.firmware_communication, flows = [], cores = [], flowValid = false, commValid = false;
	if (f && f.schema === 1 && f.available === true && f.read_coverage === 'complete' &&
		f.source === 'hnat_owner_ledger' && f.max_entries === 32 && f.max_age_ms === 60000 &&
		u64(f.sampled_ms) && Array.isArray(f.entries) && f.entries.length <= 32) {
		var seen = Object.create(null);
		flowValid = f.entries.every(function(e) {
			if (!e || [2, 10].indexOf(e.family) < 0 || !uint(e.protocol, 255) ||
				!uint(e.ct_id, 4294967295) || !uint(e.netns, 4294967295) || !uint(e.zone, 65535) ||
				typeof e.tracked !== 'boolean' || typeof e.reply !== 'boolean' ||
				!address(e.source) || !address(e.destination) || !uint(e.source_port, 65535) ||
				!uint(e.destination_port, 65535) || !uint(e.paths, 3) ||
				!sint(e.tunnel, 31) || e.tunnel < -1 || !u64(e.tunnel_generation) ||
				!sint(e.classifier, 65535) || e.classifier < -1 || !u64(e.events) ||
				!uint(e.age_ms, 60000) || !Object.prototype.hasOwnProperty.call(reasons, e.reason) ||
				!sint(e.error, 4095) || typeof e.binding_verified !== 'boolean' ||
				typeof e.hardware_count_available !== 'boolean' || typeof e.npu_path !== 'boolean' ||
				e.counter_unit !== 'ppe_mib_bytes') return false;
			var id = [e.netns, e.zone, e.ct_id, e.reply, e.protocol, e.source, e.source_port, e.destination, e.destination_port].join('/');
			if (seen[id]) return false;
			seen[id] = true;
			if (e.ppe != null && (!uint(e.ppe, 2) || !uint(e.foe, 65535) || !u64(e.foe_generation))) return false;
			if (e.candidate_ppe != null && (!uint(e.candidate_ppe, 2) || !uint(e.candidate_foe, 32766))) return false;
			if (e.binding_verified && (!e.tracked || e.ppe == null || e.foe_generation === '0')) return false;
			if (e.hardware_count_available && (!e.binding_verified || !u64(e.hardware_bytes) ||
				!u64(e.hardware_packets) || !u64(e.counter_sampled_ms) || e.counter_sampled_ms === '0')) return false;
			if (e.npu_reason != null && (!Object.prototype.hasOwnProperty.call(reasons, e.npu_reason) || !sint(e.npu_error, 4095))) return false;
			var t = tunnels.filter(function(t) { return t.index === e.tunnel && t.generation === e.tunnel_generation; })[0];
			var live = !!t && t.synchronized && e.tunnel_generation !== '0';
			var counterAge = Number(f.sampled_ms) - Number(e.counter_sampled_ms);
			var currentCounter = e.hardware_count_available && Number.isSafeInteger(counterAge) && counterAge >= 0 && counterAge <= 10000;
			flows.push(Object.assign({}, e, {
				liveTunnel: live,
				tunnelPaths: t ? (t.encapsulation ? 1 : 0) | (t.decapsulation ? 2 : 0) : 0,
				classifier: e.classifier >= 0 ? e.classifier : live && uint(t.classifier_index, 65534) ? t.classifier_index : -1,
				counterCurrent: currentCounter,
				reasonText: reasons[e.reason],
				npuReasonText: e.npu_reason != null ? reasons[e.npu_reason] : '',
				site: typeof e.decision_site === 'string' && /^[A-Za-z0-9_]{1,47}$/.test(e.decision_site) && uint(e.line, 1000000) ? e.decision_site + ':' + e.line : ''
			}));
			return true;
		});
		if (!flowValid) flows = [];
	}
	if (c && c.schema === 1 && c.available === true && c.read_coverage === 'complete' &&
		c.source === 'host_mailbox_transport' && c.heartbeat_available === false && u64(c.sampled_ms) &&
		Array.isArray(c.cores) && c.cores.length === 5) {
		var coreSeen = {};
		commValid = c.cores.every(function(e) {
			if (!e || !uint(e.core, 4) || coreSeen[e.core] || !uint(e.last_command, 31) ||
				!uint(e.last_argument, 4294967295) || !sint(e.last_error, 4095) ||
				!['attempts','submitted','acknowledged','timeouts','errors','last_send_ms','last_ack_ms','last_timeout_ms'].every(function(k) { return u64(e[k]); })) return false;
			coreSeen[e.core] = true;
			var age = e.last_ack_ms === '0' ? null : Number(c.sampled_ms) - Number(e.last_ack_ms);
			if (age !== null && (!Number.isSafeInteger(age) || age < 0)) return false;
			cores.push(Object.assign({}, e, { ackAge: age }));
			return true;
		});
		if (!commValid) cores = [];
	}
	flows.sort(function(a, b) { return a.age_ms - b.age_ms; });
	return { flowAvailable: flowValid, flows: flows, communicationAvailable: commValid, cores: cores };
}

function topsDirectionState(diagnosis, tunnels, path) {
	var flag = path === 1 ? 'encapsulation' : 'decapsulation';
	var flows = diagnosis.flows.filter(function(f) { return (f.paths & path) !== 0; });
	if (flows.some(function(f) { return f.paths === path && (f.tunnelPaths & path) !== 0 && f.liveTunnel && f.npu_path && f.counterCurrent && f.hardware_packets !== '0'; }))
		return _('PPE counters observed');
	if (flows.some(function(f) { return f.paths === path && (f.tunnelPaths & path) !== 0 && f.liveTunnel && f.binding_verified; })) return _('HNAT binding verified');
	if (tunnels.some(function(t) { return t[flag] && t.synchronized; })) return _('Parameters synchronized');
	if (flows.some(function(f) { return f.reason === 'sync_pending' || f.npu_reason === 'sync_pending'; })) return _('Waiting for synchronization');
	if (flows.length) return _('Not yet verified');
	return diagnosis.flowAvailable ? _('No diagnostic samples') : _('Diagnostics unavailable');
}

function topsStatusModel(r) {
	if (!r || (r.schema !== 2 && r.schema !== 3 && r.schema !== 4) || !r.npu) return null;
	var n = r.npu, t = r.tunnels || {}, seen = {}, entries = [], invalid = false;
	var uint = function(x, max) { return Number.isInteger(x) && x >= 0 && x <= max; };
	var u64 = function(x) { return typeof x === 'string' && /^(0|[1-9][0-9]{0,19})$/.test(x) &&
		(x.length < 20 || x <= '18446744073709551615'); };
	if (typeof n.status_node_present !== 'boolean' || typeof n.firmware_ready !== 'boolean' ||
		typeof n.mcu_alive !== 'boolean' || !uint(n.registered_tunnel_types, 32)) return null;
	var ipv4 = function(x) {
		if (typeof x !== 'string') return false;
		var parts = x.split('.');
		return parts.length === 4 && parts.every(function(p) {
			return /^(0|[1-9][0-9]{0,2})$/.test(p) && Number(p) <= 255;
		});
	};
	var d = r.dataplane, observed = {}, dataplaneValid = false;
	if (d && d.schema === 1 && d.read_coverage === 'complete' &&
		d.source === 'rx_dma_tunnel_reason' && d.coverage === 'cpu_returns' &&
		d.unit === 'inner_frame_bytes' && d.complete_hardware_totals === false &&
		Array.isArray(d.entries) && d.entries.length <= 32) {
		dataplaneValid = d.entries.every(function(e) {
			if (!e || !uint(e.index, 31) || observed[e.index] || !u64(e.generation) ||
				e.generation === '0' || !uint(e.ifindex, 2147483647) || e.ifindex === 0 ||
				!u64(e.rx_packets) || !u64(e.rx_bytes)) return false;
			observed[e.index] = e;
			return true;
		});
	}
	if (!Array.isArray(t.entries)) invalid = true;
	(Array.isArray(t.entries) ? t.entries : []).slice(0, 32).forEach(function(e) {
		if (!e || !uint(e.index, 31) || seen[e.index] ||
			['gretap', 'vxlan', 'l2tpv2', 'pptp'].indexOf(e.protocol) < 0 ||
			!ipv4(e.local_address) || !ipv4(e.remote_address) ||
			!uint(e.local_port, 65535) || !uint(e.remote_port, 65535) ||
			typeof e.encapsulation !== 'boolean' || typeof e.decapsulation !== 'boolean' ||
			typeof e.synchronized !== 'boolean') { invalid = true; return; }
		if (e.sync_health != null) {
			var h = e.sync_health;
			if (!h || h.unit !== 'parameter_sync_attempts' || !u64(h.attempts) ||
				!u64(h.failures) || !u64(h.synced_generation) || !uint(h.stage, 6) ||
				!Number.isInteger(h.last_error) || Math.abs(h.last_error) > 4095) {
				invalid = true;
				e = Object.assign({}, e);
				delete e.sync_health;
			}
		}
		e = Object.assign({}, e);
		if (e.cdrt_index != null && !uint(e.cdrt_index, 255)) {
			delete e.cdrt_index;
			invalid = true;
		}
		// Independently sampled tables can race a tunnel reallocation/rekey.
		// Join the full live identity and never attach an old slot's counters.
		var sample = dataplaneValid && observed[e.index];
		if (sample && sample.generation === e.generation && sample.ifindex === e.ifindex)
			e.dataplane = sample;
		else delete e.dataplane;
		seen[e.index] = true;
		entries.push(e);
	});
	if (Array.isArray(t.entries) && t.entries.length > 32) invalid = true;
	if (t.count != null && t.count !== entries.length) invalid = true;
	var ready = n.status_node_present === true && n.coverage === 'complete' &&
		n.firmware_ready === true && n.mcu_alive === true;
	var usage = n.utilization;
	var utilization = ready && usage && usage.available === true &&
		usage.coverage === 'complete' && usage.unit === 'mean_core_busy_percent' &&
		usage.core_count === 5 && uint(usage.percent_milli, 100000) ? usage.percent_milli / 1000 : null;
	var cores = null;
	if (utilization !== null && 'cores' in usage) {
		var ids = ['Core0','Core1','Core2','Core3','CoreM'];
		if (usage.cores && typeof usage.cores === 'object' && Object.keys(usage.cores).length === 5 &&
			ids.every(function(id) { return uint(usage.cores[id], 100000); })) {
			var sum = ids.reduce(function(v, id) { return v + usage.cores[id]; }, 0);
			if ((sum ? Math.max(1, Math.floor(sum / 5)) : 0) === usage.percent_milli)
				cores = ids.map(function(id) { return { id: id, percent: usage.cores[id] / 1000 }; });
		}
		if (!cores) utilization = null;
	}
	return {
		diagnosis: topsDiagnosisModel(r, entries),
		cores: cores,
		platform: typeof r.platform === 'string' && r.platform.length <= 256 ? r.platform : '',
		firmwareInfo: ready && typeof n.firmware_info === 'string' && n.firmware_info.length <= 4096 ? n.firmware_info : '',
		present: n.status_node_present === true,
		ready: ready,
		readable: n.coverage === 'complete',
		types: uint(n.registered_tunnel_types, 32) ? n.registered_tunnel_types : 0,
		verified: ready && n.packet_offload_verified === true,
		utilization: utilization,
		capacity: uint(t.capacity, 32) && t.capacity > 0 ? t.capacity : 32,
		complete: t.coverage === 'complete' && !invalid,
		entries: entries,
		dataplaneAvailable: dataplaneValid,
		synced: entries.filter(function(e) { return e.synchronized; }).length,
		accounting: r.accounting || {}
	};
}

function topsEndpoint(address, port) {
	return address + (port ? ':' + port : '');
}

/* SVG needs its own namespace.
 *
 * LuCI's E() ends up in dom.create(), which calls document.createElement() -
 * and that never produces an SVG element, so a donut or a chart built with E()
 * simply does not render (it becomes an unknown HTML element with no size).
 * Everything drawn as SVG therefore goes through S(). */
var SVG_NS = 'http://www.w3.org/2000/svg';
function S(tag, attrs, children) {
	var n = document.createElementNS(SVG_NS, tag), k;
	for (k in (attrs || {})) {
		if (k === 'class') n.setAttribute('class', attrs[k]);
		else if (k === 'text') n.textContent = attrs[k];
		else if (attrs[k] !== null && attrs[k] !== undefined && attrs[k] !== '') n.setAttribute(k, attrs[k]);
	}
	(children || []).forEach(function(c) { if (c) n.appendChild(c); });
	return n;
}

/* Write text only when it actually changed.  The page polls every 5 s and most
 * of what it redraws is identical to the previous round; skipping the write
 * keeps the browser from invalidating layout and repainting for nothing. */
function setText(node, text) {
	text = String(text);
	if (node.__tfText === text) return;
	node.__tfText = text;
	node.textContent = text;
}

/* A range picker drawn by this page instead of by the browser.  A native
 * <select> can only be styled while it is closed: the list that opens is the
 * operating system's, so it keeps square corners and the system highlight while
 * every other control here is a rounded chip - which is exactly how it looked on
 * the router.  This is the same control built from elements the page owns, and
 * it keeps the keyboard behaviour a select has (Enter/Space opens, the arrows
 * move, Escape closes), so nothing is given up by not using one. */
function makeRangePicker(options, value, onChange) {
	var current = value, open = false;
	var label = el('span', { 'class': 'tf-dd-label' });
	var btn = el('button', { 'class': 'tf-range tf-dd-btn', 'type': 'button',
		'aria-haspopup': 'listbox', 'aria-expanded': 'false' }, [ label ]);
	var menu = el('div', { 'class': 'tf-dd-menu', 'role': 'listbox' });
	var wrap = el('div', { 'class': 'tf-dd' }, [ btn, menu ]);

	var rows = options.map(function(o) {
		var row = el('button', { 'class': 'tf-dd-item', 'type': 'button', 'role': 'option',
			'click': function(ev) { ev.stopPropagation(); pick(o.value); } }, [ o.label ]);
		menu.appendChild(row);
		return { value: o.value, label: o.label, row: row, cls: '' };
	});

	function paint() {
		var chosen = null;
		rows.forEach(function(r) {
			if (r.value === current) chosen = r;
			var on = (r.value === current);
			r.row.setAttribute('aria-selected', on ? 'true' : 'false');
			var cls = 'tf-dd-item' + (on ? ' tf-dd-on' : '');
			if (r.cls !== cls) { r.cls = cls; r.row.className = cls; }
		});
		setText(label, chosen ? chosen.label : '');
	}

	function show(on) {
		if (on === open) return;
		open = on;
		btn.setAttribute('aria-expanded', on ? 'true' : 'false');
		wrap.className = 'tf-dd' + (on ? ' tf-dd-open' : '');
	}

	function pick(v) {
		show(false);
		if (v === current) return;
		current = v;
		paint();
		onChange(v);
	}

	btn.addEventListener('click', function(ev) { ev.stopPropagation(); show(!open); });
	btn.addEventListener('keydown', function(ev) {
		var k = ev.key;
		if (k === 'Escape') { show(false); return; }
		if (k !== 'ArrowDown' && k !== 'ArrowUp' && k !== 'Enter' && k !== ' ') return;
		ev.preventDefault();
		if (!open) { show(true); return; }
		var at = -1;
		rows.forEach(function(r, i) { if (r.value === current) at = i; });
		var n = rows.length;
		var next = (k === 'ArrowUp') ? (at <= 0 ? n - 1 : at - 1) : (at >= n - 1 ? 0 : at + 1);
		if (rows[next]) pick(rows[next].value);
	});
	/* the menu must not close itself through the document handler below */
	menu.addEventListener('click', function(ev) { ev.stopPropagation(); });
	menu.addEventListener('keydown', function(ev) {
		if (ev.key === 'Escape') { show(false); btn.focus(); }
	});
	/* clicking anywhere else on the page closes it, the way a select does */
	document.addEventListener('click', function() { show(false); });

	paint();
	return {
		node: wrap,
		set: function(v) { if (v !== current) { current = v; paint(); } }
	};
}

/* A row is remembered by application name so a refresh can update the numbers
 * in place.  Rebuilding instead would recreate ~12 nodes, a letter avatar and
 * an <img> per row every 5 s - and the <img> would be decoded again each time. */
function makeRow(name, bucket, child, grouped) {
	var icon = makeIcon(name);
	var nameEl = el('span', { 'class': 'tf-app-name', 'title': name }, [ name ]);
	var toggle = grouped ? el('button', { 'class': 'tf-disclose', 'type': 'button',
		'aria-label': _('Show domains'), 'aria-expanded': 'false' }) : null;
	var cells = {
		total: el('td', { 'class': 'tf-num tf-total' }),
		down:  el('td', { 'class': 'tf-num tf-down' }),
		up:    el('td', { 'class': 'tf-num tf-up' }),
		top:   el('td', { 'class': 'tf-top' }),
		clients: el('td', { 'class': 'tf-num' })
	};
	var tr = el('tr', { 'class': (bucket ? 'tf-isbucket ' : '') +
		(child ? 'tf-domain-child' : grouped ? 'tf-service-group' : '') }, [
		/* No tag on a bucket row: "type" said nothing about what kind of thing the
		 * row was - every reader asked what type of what - and it took room from
		 * the column the names need.  The glyph, the italic name and the muted
		 * colour already carry the only distinction that matters: a kind of
		 * traffic rather than a product. */
		el('td', { 'class': 'tf-app' }, (toggle ? [ icon, nameEl, toggle ] : [ icon, nameEl ])),
		cells.total, cells.down, cells.up, cells.top, cells.clients
	]);
	return { tr: tr, cells: cells, toggle: toggle };
}

function shareLabel(bytes, total) {
	var share = total ? (100 * bytes / total) : 0;
	return share > 0 && share < 0.05 ? '<0.1%' : share.toFixed(1) + '%';
}

function updateRow(row, a, total, topScope) {
	var share = total ? (100 * a.bytes / total) : 0;
	setText(row.cells.total, fmtBytes(a.bytes) + ' (' + shareLabel(a.bytes, total) + ')');
	row.cells.total.setAttribute('title', share.toFixed(4) + '% ' + _('of all traffic'));
	setText(row.cells.down, fmtBytes(a.down));
	setText(row.cells.up, fmtBytes(a.up));
	var topText = '—';
	if (a.top) {
		var tb = a.top_bytes || 0;
		// Hourly leaders cannot establish a client's share of the whole range.
		topText = clientName(a.top) + (topScope === 'range' ? '' :
			' ' + fmtBytes(tb) + (!a.limited && a.bytes && tb <= a.bytes
				? ' (' + (100 * tb / a.bytes).toFixed(1) + '%)' : ''));
	}
	setText(row.cells.top, topText);
	setText(row.cells.clients, a.clients === undefined ? '—' : String(a.clients));
}

/* The legend rows are reused the same way: only the percentage moves.  A
 * protocol bucket gets the same mark the table gives it, so the ring's key
 * cannot read as a list of applications either.  `color` overrides the dot for
 * the slice that is not an application at all. */
function makeLegendRow(name, proto, color) {
	var pctEl = el('span', { 'class': 'tf-legend-pct' });
	var row = el('div', { 'class': 'tf-legend-row' + (proto ? ' tf-isbucket' : '') }, [
		el('span', { 'class': 'tf-legend-dot', 'style': 'background:' + (color || colorFor(name)) }),
		makeIcon(name, color),
		el('span', { 'class': 'tf-legend-name' }, [ name ]),
		pctEl
	]);
	return { row: row, pct: pctEl };
}

/* "14:05" for the axis labels, from an epoch in seconds. */
function hhmm(t) {
	var d = new Date((Number(t) || 0) * 1000);
	function p(n) { return (n < 10 ? '0' : '') + n; }
	return p(d.getHours()) + ':' + p(d.getMinutes());
}

/* Round the top of the axis to a value that also reads well: the ladder is
 * binary because fmtRate() labels in KiB/MiB, so 1.5 MiB/s is a nicer gridline
 * than 1.91 MiB/s. */
function niceTop(peak) {
	if (!(peak > 0)) return 1;
	var k = Math.floor(Math.log(peak) / Math.log(1024));
	if (k < 0) k = 0;
	var base = Math.pow(1024, k), m = peak / base;
	var ladder = [ 1, 1.5, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256, 384, 512, 768, 1024 ];
	for (var i = 0; i < ladder.length; i++)
		if (m <= ladder[i] + 1e-9) return ladder[i] * base;
	return 1024 * base;
}

/* The throughput chart: one smooth stroked curve per direction over a
 * translucent area, drawn by hand so it needs no chart library and inherits the
 * page's colours.  A flat zero reads as a line on the floor rather than as a
 * gap. */
function chartStats(series) {
	var stats = { avgMax: 0, down: 0, up: 0, pk: null, pu: null };
	var active = [];
	series.forEach(function(p, index) {
		stats.down += p.down;
		stats.up += p.up;
		var rate = Math.max(p.down, p.up);
		stats.avgMax = Math.max(stats.avgMax, rate);
		if (rate > 0) active.push(rate);
		if (!(p.pn > 0)) return;
		if (!stats.pk || p.pk > stats.pk.value) stats.pk = { index: index, value: p.pk };
		if (!stats.pu || p.pu > stats.pu.value) stats.pu = { index: index, value: p.pu };
	});
	stats.sampleMax = stats.pk ? Math.max(stats.pk.value, stats.pu.value) : 0;
	stats.top = niceTop(Math.max(stats.avgMax, stats.sampleMax));
	// Speed tests can dominate even the interval averages. Use the active
	// 90th percentile only to choose the scale, never to filter samples.
	if (active.length >= 10 && stats.top >= 16) {
		active.sort(function(a, b) { return a - b; });
		var typical = active[Math.ceil(active.length * 0.9) - 1];
		if (stats.top >= 16 * typical)
			stats.knee = Math.max(1, niceTop(typical / 8), stats.top / 65536);
	}
	// For short series an isolated one-second peak can still dwarf the curves.
	var avgTop = niceTop(stats.avgMax);
	stats.split = !stats.knee && stats.avgMax > 0 && stats.top > 4 * avgTop ? avgTop : 0;
	return stats;
}

function makeChart(series, interval, stats) {
	var narrow = (typeof window !== 'undefined') && (window.innerWidth || 0) > 0 &&
		window.innerWidth <= CHART_NARROW_MAX;
	var pad = narrow ? CHART_NARROW_PAD : CHART_PAD;
	if (stats.sampleMax > 0 && stats.sampleMax >= stats.avgMax)
		pad = { l: pad.l, r: pad.r, t: 21, b: pad.b };
	var W = narrow ? CHART_NARROW_W : CHART_W;
	var H = narrow ? CHART_NARROW_H : CHART_H;
	var iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
	var n = series.length;

	var top = stats.top, split = stats.split, knee = stats.knee;
	var logSpan = knee ? Math.log1p(top / knee) : 0;

	var start = n && series[0].t, span = n && series[n - 1].t - start;
	var x = function(k) { return pad.l + (span > 0 ? (series[k].t - start) * iw / span : iw / 2); };
	var y = function(v) {
		var ratio = v / top;
		if (knee) ratio = Math.log1p(v / knee) / logSpan;
		else if (split) ratio = v <= split ? 0.7 * v / split :
			0.7 + 0.3 * (v - split) / (top - split);
		return pad.t + ih * (1 - ratio);
	};
	var chunks = [], chunk = [];
	for (var i = 0; i < n; i++) {
		if (chunk.length && interval > 0 &&
			(series[i].t - series[i - 1].t > interval * 2.5 || series[i].t <= series[i - 1].t)) {
			chunks.push(chunk); chunk = [];
		}
		chunk.push(i);
	}
	if (chunk.length) chunks.push(chunk);

	var svg = S('svg', {
		'class': 'tf-chart-svg', 'viewBox': '0 0 ' + W + ' ' + H, 'role': 'img'
	});

	/* horizontal grid, with the value on each line */
	var ticks = split ? [0, split / 2, split, top] : [0, top / 2, top];
	if (knee) {
		// Invert the same transform for legible, non-overlapping rate ticks.
		ticks = [0];
		var divisions = narrow ? 4 : 5;
		for (var j = 1; j < divisions; j++) {
			var tick = niceTop(knee * Math.expm1(logSpan * j / divisions));
			if (y(ticks[ticks.length - 1]) - y(tick) >= 16 && y(tick) - y(top) >= 16)
				ticks.push(tick);
		}
		ticks.push(top);
	}
	// Align vertical guides and time labels on the same elapsed-time scale.
	var parts = narrow ? 2 : 6, columns = parts * 4;
	var mesh = S('g', { 'class': 'tf-chart-mesh', 'fill': 'none' });
	function guide(x1, y1, x2, y2) {
		mesh.appendChild(S('polyline', {
			'points': x1 + ',' + y1 + ' ' + x2 + ',' + y2,
			'vector-effect': 'non-scaling-stroke'
		}));
	}
	for (var col = 0; col <= columns; col++) {
		var gx = pad.l + iw * col / columns;
		guide(gx, pad.t, gx, pad.t + ih);
	}
	svg.appendChild(mesh);
	for (var gi = 0; gi < ticks.length; gi++) {
		var gv = ticks[gi], gy = y(gv);
		if (gi) {
			var height = y(ticks[gi - 1]) - gy;
			var rows = Math.max(1, Math.round(height / (narrow ? 19 : 16)));
			for (var row = 1; row < rows; row++) {
				var midY = gy + height * row / rows;
				guide(pad.l, midY, W - pad.r, midY);
			}
		}
		svg.appendChild(S('line', {
			'x1': pad.l, 'x2': W - pad.r, 'y1': gy, 'y2': gy,
			'class': 'tf-grid',
			'stroke-width': 1, 'vector-effect': 'non-scaling-stroke'
		}));
		/* anchored at the SVG's right edge, not the plot's: the right padding is
		 * the label's own gutter, and anchoring on the plot edge (which is what
		 * this did) left the label inside the plot no matter how wide the
		 * padding was, so the upload curve still ran through "0 B/s" */
		svg.appendChild(S('text', {
			'x': W - 3, 'y': gy - 3, 'text-anchor': 'end',
			'class': 'tf-chart-tick', 'text': fmtRate(gv)
		}));
	}

	if (split) svg.appendChild(S('text', {
		'x': W - pad.r / 2, 'y': (y(split) + y(top)) / 2, 'text-anchor': 'middle',
		'class': 'tf-chart-tick', 'text': '//'
	}));

	/* A smooth curve through the samples rather than a chain of straight
	 * segments.  Monotone cubic interpolation - the same shape d3 calls
	 * curveMonotoneX - gives each segment a cubic Bezier whose tangents are
	 * limited so the curve cannot overshoot the two samples it joins.
	 *
	 * That limit matters more here than the smoothness does.  An ordinary spline
	 * through traffic samples dips below the floor between a spike and the next
	 * low reading, which draws bytes that were never transferred, and invents a
	 * hump on a flat stretch.  Monotone keeps every value between its two
	 * neighbours, so the curve stays inside what was actually measured.
	 *
	 * Both colours come from classes: a stroke set as a presentation attribute
	 * cannot read a custom property, so the curve kept its light-mode blue on a
	 * dark page while the table under it turned over correctly. */
	function curve(key, indexes) {
		var pts = [], k;
		for (k = 0; k < indexes.length; k++) {
			var ix = indexes[k];
			pts.push({ x: x(ix), y: y(series[ix][key]) });
		}
		var d = 'M' + pts[0].x.toFixed(1) + ' ' + pts[0].y.toFixed(1);

		if (pts.length >= 3) {
			/* secant slope of each span, then the Fritsch-Carlson tangent at each
			 * sample: the weighted harmonic mean of the two secants, or zero at a
			 * local extreme where the sign flips. */
			var dx = [], sec = [], m = [];
			for (k = 0; k < pts.length - 1; k++) {
				dx[k] = pts[k + 1].x - pts[k].x || 1;
				sec[k] = (pts[k + 1].y - pts[k].y) / dx[k];
			}
			m[0] = sec[0];
			m[pts.length - 1] = sec[pts.length - 2];
			for (k = 1; k < pts.length - 1; k++) {
				if (sec[k - 1] * sec[k] <= 0) m[k] = 0;
				else {
					var w1 = 2 * dx[k] + dx[k - 1], w2 = dx[k] + 2 * dx[k - 1];
					m[k] = (w1 + w2) / (w1 / sec[k - 1] + w2 / sec[k]);
				}
			}
			for (k = 0; k < pts.length - 1; k++) {
				var h = dx[k];
				d += 'C' + (pts[k].x + h / 3).toFixed(1) + ' ' + (pts[k].y + m[k] * h / 3).toFixed(1) +
				     ' ' + (pts[k + 1].x - h / 3).toFixed(1) + ' ' + (pts[k + 1].y - m[k + 1] * h / 3).toFixed(1) +
				     ' ' + pts[k + 1].x.toFixed(1) + ' ' + pts[k + 1].y.toFixed(1);
			}
		}
		else {
			for (k = 1; k < pts.length; k++)
				d += 'L' + pts[k].x.toFixed(1) + ' ' + pts[k].y.toFixed(1);
		}
		return d;
	}

	function path(key) {
		var d = '', area = '';
		var base = (pad.t + ih).toFixed(1);
		/* the fill follows the same curve, so the area under it is the area the
		 * line encloses rather than a second, straighter shape. Each run closes
		 * independently so a missing interval is not painted as traffic. */
		chunks.forEach(function(indices) {
			var segment = curve(key, indices);
			if (indices.length === 1) {
				var only = indices[0];
				svg.appendChild(S('circle', { 'cx': x(only), 'cy': y(series[only][key]),
					'r': 1.8, 'class': 'tf-sample-' + key }));
				return;
			}
			d += segment;
			area += segment + 'L' + x(indices[indices.length - 1]).toFixed(1) + ' ' + base +
				' L' + x(indices[0]).toFixed(1) + ' ' + base + ' Z';
		});
		svg.appendChild(S('path', { 'd': area, 'class': 'tf-area-' + key, 'stroke': 'none' }));
		svg.appendChild(S('path', {
			'd': d, 'fill': 'none', 'class': 'tf-curve tf-curve-' + key,
			'stroke-width': 1.35, 'vector-effect': 'non-scaling-stroke',
			'stroke-linejoin': 'round', 'stroke-linecap': 'round'
		}));
	}

	if (!n) return svg;
	path('down');
	path('up');
	// The tip uses the same coordinates as the grid. Keep the two markers
	// on opposite sides of their tips if they share one time bucket.
	[['pk', 'down', _('Received')], ['pu', 'up', _('Sent')]].forEach(function(mark) {
		var found = stats[mark[0]];
		if (!found || !found.value) return;
		var mx = x(found.index), my = y(found.value);
		var meanY = y(series[found.index][mark[1]]);
		if (meanY - my > 10) svg.appendChild(S('line', {
			'x1': mx, 'x2': mx, 'y1': my, 'y2': meanY,
			'class': 'tf-guide-' + mark[1], 'stroke-dasharray': '2 3', 'opacity': 0.55
		}));
		var above = stats.pk.value >= stats.pu.value ? mark[0] === 'pk' : mark[0] === 'pu';
		if (above && found.value >= stats.avgMax) {
			svg.appendChild(S('text', {
				'x': Math.max(pad.l + 30, Math.min(W - pad.r - 30, mx)),
				'y': my - 10, 'text-anchor': 'middle',
				'class': 'tf-chart-tick', 'text': fmtRate(found.value)
			}));
		}
		svg.appendChild(S('path', {
			'd': 'M' + mx.toFixed(1) + ' ' + my.toFixed(1) + (above ? 'l-4 -7h8z' : 'l-4 7h8z'),
			'class': 'tf-peak-mark tf-peak-mark-' + mark[1]
		}, [S('title', { 'text': mark[2] + ' · ' + _('Peak (1 s)') + ' ' + fmtRate(found.value) })]));
	});

	// Place intermediate labels by elapsed time, including any missing intervals.
	function timeLabel(t) {
		if (span < 2 * 86400) return hhmm(t);
		var date = new Date(t * 1000);
		return (date.getMonth() + 1) + '/' + date.getDate() + ' ' + hhmm(t);
	}
	if (span >= parts * 60) {
		for (var p = 1; p < parts; p++)
			svg.appendChild(S('text', { 'x': pad.l + iw * p / parts, 'y': H - 6,
				'text-anchor': 'middle', 'class': 'tf-chart-tick', 'text': timeLabel(start + span * p / parts) }));
	}
	svg.appendChild(S('text', { 'x': pad.l, 'y': H - 6, 'class': 'tf-chart-tick',
		'text': timeLabel(series[0].t) }));
	svg.appendChild(S('text', { 'x': W - pad.r, 'y': H - 6, 'text-anchor': 'end',
		'class': 'tf-chart-tick', 'text': timeLabel(series[n - 1].t) }));

	return svg;
}

function fmtMbps(bytes) {
	return (bytes * 8 / 1000000).toFixed(bytes >= 125000000 ? 1 : 2) + ' Mbps';
}

/* The headline is one WAN observation. An unavailable or stale sample is
 * a dash, never a summary-window average presented as an instantaneous rate.
 * bps_down/up retain the RPC's historical bytes-per-second unit.
 */
function realtimeModel(r) {
	var finite = function(v) { return typeof v === 'number' && Number.isFinite(v) && v >= 0; };
	var packet = function(v) { return v === null || Number.isSafeInteger(v) && v >= 0; };
	if (!r || r.source !== 'iface' || !Number.isSafeInteger(r.at) || r.at <= 0 ||
		!finite(r.monotonic_ms) || (r.ready !== 0 && r.ready !== 1) ||
		typeof r.device !== 'string' || !/^[a-zA-Z0-9_.:@-]{1,64}$/.test(r.device) ||
		!finite(r.bps_down) || !finite(r.bps_up) || !packet(r.pps_down) || !packet(r.pps_up) ||
		(r.ready === 1 && (!finite(r.dt) || r.dt <= 0 || r.dt > 2.5))) return null;
	// New RPCs supply the age at read time. Older ones only have wall time.
	if (r.age_ms !== undefined)
		return { raw: r, fresh: counter(r.age_ms) && r.age_ms < 5000, age: r.age_ms };
	var age = Date.now() - r.at * 1000;
	return { raw: r, fresh: age >= -2000 && age < 5000, age: Math.max(0, age) };
}

return view.extend({
	summary: null,
	/* One day by default: it is the window the total, the donut and the table
	 * all describe, and the one the reference layout opens on.  "Since start"
	 * stays available for watching the current session move. */
	range: '24',

	load: function() { return Promise.resolve(); },

	render: function() {
		this.summary = null;
		// History revision belongs to the rendered DOM, not a previous view.
		this.historyRequest = null;
		this.historyAt = null;
		this.historyRevision = '';
		this.historyState = _('Loading…');
		this.summaryState = _('Loading…');
		var self = this;

		this.rateDown = el('b', {}, [ '—' ]);
		this.rateUp   = el('b', {}, [ '—' ]);
		this.packetsDown = el('b', {}, [ '—' ]);
		this.packetsUp = el('b', {}, [ '—' ]);
		this.totalEl  = el('div', { 'class': 'tf-grand-total' }, [ '—' ]);
		/* The ring and the total laid over its hole.  The total moves on every
		 * refresh while the ring is only rebuilt when the composition of it
		 * changed, so the two are separate nodes rather than one SVG. */
		this.donutFigEl   = el('div', { 'class': 'tf-donut-fig' });
		this.donutTotalEl = el('div', { 'class': 'tf-donut-total' }, [ '—' ]);
		/* The ring is the composition of the *whole* window now - its slices are
		 * the named applications, 其余应用 and 未归属 - so its own reading is the
		 * same total the headline above shows, and its caption is the headline's
		 * caption: 总计 while that number really is everything the box carried,
		 * 已归属 when the ring could only be built from the attributed sum (a
		 * ranged view whose archive has no device counters).  One number, one
		 * word, in both places. */
		this.donutCapEl = el('div', { 'class': 'tf-donut-cap' }, [ _('Attributed') ]);
		this.donutEl  = el('div', { 'class': 'tf-donut' }, [
			this.donutFigEl,
			el('div', { 'class': 'tf-donut-center' }, [
				this.donutTotalEl,
				this.donutCapEl
			])
		]);
		this.legendEl = el('div', { 'class': 'tf-legend' });
		this.rowsEl   = el('tbody');
		this.diagEl   = el('div', { 'class': 'tf-diag' });
		this.chartEl  = el('div', { 'class': 'tf-chart' });
		this.chartNote = el('span', { 'class': 'tf-chart-note' }, [ _('Loading…') ]);
		/* The key for the two curves.  They are drawn in the same colours the
		 * chart uses, so a small upload curve is identifiable rather than
		 * looking like a stray line at the floor. */
		this.chartLegend = el('div', { 'class': 'tf-chart-legend' }, [
			el('span', { 'class': 'tf-lg-down' }, [ el('i'), _('Received') ]),
			el('span', { 'class': 'tf-lg-up' }, [ el('i'), _('Sent') ])
		]);
		this.statusEl = el('div', { 'class': 'tf-stat-strip' });
		var statCard = el('div', { 'class': 'tf-card tf-stat-card' }, [ this.statusEl ]);
		/* the readings that do not belong in the strip, under the table they
		 * comment on.  Hidden until there is something to say. */
		this.diagCardEl = el('div', { 'class': 'tf-card tf-diag-card' }, [ this.diagEl ]);
		this.diagCardEl.style.display = 'none';
		this.topsCardEl = hardwareCard(_('NPU / TOPS'), true);
		this.topsHeader = null;
		// The 2s mirror poll owns this value; keep the node across 5s TOPS redraws.
		this.topsReturnsEl = el('span', {}, [ '—' ]);
		if (this.mirrorFields) this.mirrorFields.closeHint();
		this.mirrorFields = null;
		this.mirrorUntil = 0;
		this.mirrorCard = hardwareCard(_('DPDK passive sample'));
		/* One day by default: it is the window that answers "what has been
		 * happening", where the hour view is mostly the last few minutes. */
		/* the chart tier is derived from the range, never chosen separately */
		this.seriesRange = tierOfRange(this.range);
		this.series = null;

		this.rangePicker = makeRangePicker(
			RANGE_OPTIONS.map(function(o) { return { value: o.value, label: _(o.label) }; }),
			this.range,
			L.bind(this.setRange, this));

		var node = el('div', { 'class': 'tf-page' }, [
			/* One grid of three columns: the three captions on the first row and
			 * the three readings on the second.  The stylesheet says why this is
			 * a grid rather than three caption/reading pairs. */
			el('div', { 'class': 'tf-card tf-hero' }, [
				el('div', { 'class': 'tf-hero-stats' }, [
					/* The caption follows the reading: 总计 only while the number
					 * under it really is everything the box carried (the interface
					 * counters), 已归属 when it is the attributed sum - which is
					 * all a ranged view or a router without a WAN device can show. */
					this.heroCapEl = el('div', { 'class': 'tf-hero-cap' }, [ _('total') ]),
					el('div', { 'class': 'tf-hero-cap' }, [ _('Received') ]),
					el('div', { 'class': 'tf-hero-cap' }, [ _('Sent') ]),
					el('div', { 'class': 'tf-hero-cap' }, [ _('RX packets') ]),
					el('div', { 'class': 'tf-hero-cap' }, [ _('TX packets') ]),
					this.totalEl,
					el('div', { 'class': 'tf-rate tf-rate-down' }, [
						rateArrow(false), this.rateDown
					]),
					el('div', { 'class': 'tf-rate tf-rate-up' }, [
						rateArrow(true), this.rateUp
					]),
					el('div', { 'class': 'tf-rate tf-packets' }, [ this.packetsDown ]),
					el('div', { 'class': 'tf-rate tf-packets' }, [ this.packetsUp ])
				]),
				el('div', { 'class': 'tf-hero-ctl' }, [
					this.rangePicker.node,
					this.windowNote = el('small', {}, [ _('Loading…') ]),
					this.liveNote = el('small', {}, [ 'WAN · ' + _('Loading…') ])
				])
			]),


			el('div', { 'class': 'tf-mid' }, [
			el('div', { 'class': 'tf-card tf-chart-card' }, [
				el('div', { 'class': 'tf-chart-head' }, [
					el('h3', {}, [ _('Throughput') ])
				]),
				el('div', { 'class': 'tf-chart-sub' }, [
					this.chartNote,
					this.chartLegend
				]),
				this.chartEl
			]),

			statCard,
			this.topsCardEl,
			this.mirrorCard,

			/* The composition sits above the table rather than beside it: the two
			 * were a flexible two-column row, and below the tablet breakpoint that
			 * row stacked anyway, so the breakdown pushed the table down and left
			 * a band of empty page beside the donut.  Above the table it is one
			 * readable block at every width, and the legend can spread sideways
			 * instead of being squeezed into one column. */
			this.donutCardEl = el('div', { 'class': 'tf-card tf-donut-card' }, [
				el('div', { 'class': 'tf-donut-wrap' }, [
					this.donutEl,
					/* The legend is its own labelled block: as a bare list of names
					 * beside a ring it read as an unlabelled column of text. */
					el('div', { 'class': 'tf-legend-box' }, [
						/* The ring's key lists every slice of the ring, 未归属
						 * included - so it is neither 应用 (the table's name
						 * column) nor 已归属流量 (which it no longer is: the ring
						 * is the whole total now).  流量构成 is what it is: the
						 * breakdown of the total, named and unnamed alike. */
						el('div', { 'class': 'tf-legend-cap' }, [ _('Traffic breakdown') ]),
						this.legendEl
					])
				])
			]),
			]),

			this.listCardEl = el('div', { 'class': 'tf-card tf-list-card' }, [
				el('table', { 'class': 'tf-table' }, [
					/* the column widths: under fixed layout these are what the
					 * browser actually uses, and no theme rule on th/td can
					 * override them */
					el('colgroup', {}, [
						el('col', { 'class': 'tf-col-app' }),
						el('col', { 'class': 'tf-col-total' }),
						el('col', { 'class': 'tf-col-down' }),
						el('col', { 'class': 'tf-col-up' }),
						el('col', { 'class': 'tf-col-top' }),
						el('col', { 'class': 'tf-col-clients' })
					]),
					el('thead', {}, [ el('tr', {}, [
						el('th', { 'class': 'tf-app' }, [ _('Application') ]),
						el('th', { 'class': 'tf-num' }, [ _('Total traffic') ]),
						el('th', { 'class': 'tf-num' }, [ _('Received') ]),
						el('th', { 'class': 'tf-num' }, [ _('Sent') ]),
						this.topHead = el('th', { 'class': 'tf-top-h' }, [ _('Top client') ]),
						this.clientsHead = el('th', { 'class': 'tf-num' }, [ _('Client count') ])
					]) ]),
					this.rowsEl
				])
			]),

			this.diagCardEl
		]);

		this.listCardEl.hidden = true;
		injectCss();
		watchTheme(node);
		// LuCI may run its first tick immediately after render. Start reads
		// now, coalescing that tick without delaying the first paint.
		function watch(fn, seconds) {
			var start = performance.now(), first = fn.call(self);
			poll.add(function() {
				if (performance.now() - start < 300) return first;
				return fn.call(self);
			}, seconds);
		}
		this.refresh();
		this.loadSeries();
		watch(this.pollLive, 1);
		watch(this.pollMirror, 2);
		watch(this.pollTops, 5);
		// Timers may be suspended in a background tab.
		var topsCard = this.topsCardEl;
		document.addEventListener('visibilitychange', function visible() {
			if (!topsCard.isConnected || self.topsCardEl !== topsCard)
				return document.removeEventListener('visibilitychange', visible);
			if (!document.hidden) {
				self.pollTops();
				self.pollMirror();
			}
		});
		ensureIconIndexes();
		var started = performance.now();
		poll.add(L.bind(function() {
			if (performance.now() - started < 300) return;
			this.ticks = (this.ticks || 0) + 1;
			if (document.hidden) { this.seriesStale = true; return; }
			if (this.ticks % 12 === 0) refreshWebsiteIcons();
			/* the chart moves on a slower clock than the counters: a redraw
			 * every 5 s of 360 points is work nobody can see.  A tab that was
			 * hidden is refreshed at once, though, so it never shows stale
			 * numbers after being brought back. */
			if (this.seriesStale || this.ticks % 6 === 0) this.loadSeries();
			// A long archive transfer does not hold up the collector.
			this.refresh();
		}, this), 5);
		return node;
	},

	/* Read a single window. Never feed these observations into WAN accounting. */
	pollMirror: function() {
		var card = this.mirrorCard;
		if (document.hidden) return Promise.resolve();
		var seq = this.mirrorSeq = (this.mirrorSeq || 0) + 1;
		var started = performance.now();
		// An expired sample loses its numbers, not its place in the page.
		// Only an explicit stop or sustained unavailability collapses it.
		var stale = L.bind(function(reason) {
			if (this.mirrorCard !== card) return;
			this.mirrorUntil = 0;
			clearTimeout(this.mirrorExpiry);
			setText(this.topsReturnsEl, '—');
			if (!this.mirrorFields || this.mirrorFields.card !== card) return hardwareNote(card, _('DPDK passive sample'), reason || _('Status unavailable'));
			this.mirrorFields.caption.textContent = reason || _('Snapshot out of date') + ' · ' + lastSeen(this.mirrorAt);
			this.mirrorFields.values.forEach(function(v) { v.textContent = '—'; });
			if (reason) card.style.display = '';
		}, this);
		var stop = L.bind(function() {
			if (this.mirrorCard !== card) return;
			this.mirrorUntil = 0;
			clearTimeout(this.mirrorExpiry);
			clearTimeout(this.mirrorRemoval);
			setText(this.topsReturnsEl, '—');
			if (this.mirrorFields) this.mirrorFields.closeHint();
			card.style.display = 'none';
		}, this);
		// Background timers may have been suspended. Expire before awaiting RPC.
		if (this.mirrorUntil && started >= this.mirrorUntil) stale();
		return timed(callDpdkSnapshot, 1800).then(L.bind(function(r) {
			if (this.mirrorSeq !== seq || this.mirrorCard !== card) return;
			if (r && r.ok === true && r.monitoring === false) return stop();
			if (r && r.ok === true && r.monitoring === true && r.probing === true)
				return stale(_('CX0 self-check in progress, sampling has not started'));
			// current_sample() rejected the record (e.g. link changed or sample
			// expired). This successful reply invalidates the previous numbers.
			if (r && r.ok === true && r.monitoring === true && !r.stats) return stale();
			var s = r && r.stats;
			var age = r && r.age_ms + performance.now() - started;
			if (!s || r.ok !== true || !['lan', 'wan', 'dpdkmirror0'].includes(r.source) ||
			    typeof r.name !== 'string' || !/^[\w.-]{1,15}$/.test(r.name) ||
			    !Number.isInteger(r.age_ms) || r.age_ms < 0 ||
			    !['frames', 'bytes', 'duration_ms', 'ipv4', 'ipv6', 'arp', 'tagged'].every(function(k) {
				    return Number.isSafeInteger(s[k]) && s[k] >= 0;
			    }) || !s.duration_ms || !!s.frames !== !!s.bytes || (!s.frames && s.socket_drops > 0) ||
			    s.frames > 65536 || s.ipv4 + s.ipv6 + s.arp > s.frames ||
			    s.tagged > s.frames || s.limited !== (s.frames === 65536)) throw new Error('Invalid sample');

			if (age >= 8000) return stale();
			this.mirrorAt = Date.now() - age;
			this.mirrorUntil = started + 8000 - r.age_ms;
			var caption = r.name + ' · ' + s.duration_ms + ' ms' +
				(s.limited ? ' · ' + _('Sample limit reached') : '');
			var metrics = [[_('Sampled frames'), s.frames], [_('Sampled bytes'), fmtBytes(s.bytes)],
				['IPv4', s.ipv4], ['IPv6', s.ipv6], ['ARP', s.arp], ['VLAN', s.tagged]];
			var hasNpu = Number.isSafeInteger(s.npu_frames) && s.npu_frames >= 0 && s.npu_frames <= s.frames;
			if (s.cpu_frames !== undefined && (!hasNpu || !counter(s.cpu_frames) ||
			    s.cpu_frames + s.npu_frames !== s.frames)) throw new Error('Inconsistent frame counts');
			var drops = Number.isSafeInteger(s.socket_drops) && s.socket_drops >= 0 && s.socket_drops <= 4294967295;
			var loss = '—';
			if (drops && counter(s.socket_packets) && s.socket_packets > 0 &&
			    s.socket_packets <= 4294967295 && s.socket_packets >= s.socket_drops + s.frames) {
				var pct = 100 * s.socket_drops / s.socket_packets;
				loss = !s.socket_drops ? '0%' : pct < 0.001 ? '<0.001%' : pct.toFixed(3) + '%';
			}
			var truncated = Number.isSafeInteger(s.truncated) && s.truncated >= 0 && s.truncated <= s.frames;
			metrics.push([_('CX0 verified L2 frames'), hasNpu ? s.npu_frames : '—'],
				[_('CPU-only L2 frames'), hasNpu ? s.frames - s.npu_frames : '—'],
				[_('Capture socket drops'), drops ? s.socket_drops + ' · ' + loss : '—'],
				[_('Truncated copies'), truncated ? s.truncated : '—']);
			// Tuple metrics describe subsets of this sample, never additional bytes.
			var flow = s.flow;
			var tuples = flow && flow.enabled === true && flow.invalid === false &&
				['packets', 'hits', 'verified', 'throttled', 'errors'].every(function(k) {
					return Number.isSafeInteger(flow[k]) && flow[k] >= 0;
				}) && flow.packets <= s.ipv4 + s.ipv6 &&
				flow.hits + flow.verified + flow.throttled <= flow.packets;
			metrics.push([_('Parsed five-tuple frames'), tuples ? flow.packets : '—'],
				[_('Tuple cache hits'), tuples ? flow.hits : '—'],
				[_('CX0 verified frames'), tuples ? flow.verified : '—'],
				[_('Throttled tuple frames'), tuples ? flow.throttled : '—']);
			if ((flow && flow.invalid === true) || (s.ppe_delta && s.ppe_delta.rules_error === true))
				caption += ' · ' + _('Rule file unavailable or invalid');
			if (s.ppe_delta && s.ppe_delta.cx0_disabled === true)
				caption += ' · ' + _('PPE verification failed, using CPU');
			if (s.classifier_reason === 'probe_failed')
				caption += ' · ' + _('CX0 self-check failed, using CPU');
			if (s.classifier_reason === 'batch_failed')
				caption += ' · ' + _('L2 submission or verification failed, using CPU');
			if (tuples && flow.errors) caption += ' · ' + _('Tuple verification failed, using CPU');
			var d = s.tops_returns;
			var returns = d && Number.isSafeInteger(d.frames) && d.frames >= 0 &&
				Number.isSafeInteger(d.bytes) && d.bytes >= 0;
			setText(this.topsReturnsEl, returns ? d.frames + ' · ' + fmtBytes(d.bytes) : '—');
			if (s.reduced === true) {
				var reduced = s.reduced_reason === 'cooling' ? _('NPU load protection, slower sampling') :
					s.reduced_reason === 'load_unknown' ? _('Per-core load unavailable, slower sampling') :
					s.reduced_reason === 'rx_pressure' && s.socket_drops > 0 ? _('Capture drops, slower sampling') : _('Slower sampling');
				caption += ' · ' + reduced;
			}

			var fields = this.mirrorFields;
			if (!fields || fields.card !== card) {
				fields = this.mirrorFields = { card: card, values: [],
					caption: el('span', { 'class': 'tf-tops-subtitle' }) };
				var hint = el('span', { 'class': 'tf-mirror-tip', id: 'tf-mirror-tip', role: 'tooltip' },
					[ _('Samples may overlap and do not count toward traffic totals.') ]);
				var help = el('button', { 'class': 'tf-mirror-help', type: 'button', 'aria-describedby': 'tf-mirror-tip',
					'aria-label': _('DPDK passive sample'), 'aria-expanded': 'false' }, [ 'ⓘ' ]);
				var anchor = el('span', { 'class': 'tf-mirror-anchor' }, [ help ]);
				var pinned = false;
				// Keep the hint above the sampling grid. When the card is at
				// the top of the viewport, place it below the header.
				function placeHint() {
					if (hint.hidden) return;
					var header = anchor.parentNode;
					var above = header.getBoundingClientRect().top >= hint.offsetHeight + 12;
					hint.classList.toggle('tf-above', above);
					var left = help.offsetLeft + (help.offsetWidth - hint.offsetWidth) / 2;
					hint.style.left = Math.max(0, Math.min(left, header.clientWidth - hint.offsetWidth)) + 'px';
				}
				function dismiss(e) {
					if (e.key === 'Escape' || (e.type === 'pointerdown' && !anchor.contains(e.target) && !hint.contains(e.target))) closeHint();
				}
				function showHint(on) {
					hint.hidden = !on;
					help.setAttribute('aria-expanded', String(on));
					var listen = on ? 'addEventListener' : 'removeEventListener';
					document[listen]('keydown', dismiss);
					document[listen]('pointerdown', dismiss, true);
					window[listen]('resize', placeHint);
					window[listen]('scroll', placeHint, true);
					if (on) placeHint();
				}
				function closeHint() { pinned = false; showHint(false); }
				fields.closeHint = closeHint;
				fields.placeHint = placeHint;
				hint.hidden = true;
				anchor.addEventListener('pointerenter', function(e) { if (e.pointerType === 'mouse') showHint(true); });
				anchor.addEventListener('pointerleave', function() { if (!pinned) showHint(false); });
				help.addEventListener('focus', function() { showHint(true); });
				help.addEventListener('click', function(e) {
					e.preventDefault();
					help.focus({ preventScroll: true });
					pinned = !pinned;
					showHint(pinned);
				});
				hint.addEventListener('click', function(e) { e.preventDefault(); });
				help.addEventListener('blur', closeHint);
				function metric(pair) {
					var value = el('b', { 'class': 'tf-tops-value' });
					fields.values.push(value);
					var content = [ el('span', { 'class': 'tf-tops-label' }, [ pair[0] ]), value ];
					return el('div', { 'class': 'tf-tops-metric' }, content);
				}
				dom.content(card, [
					hardwareHead(card, _('DPDK passive sample'), [ anchor, fields.caption, hint ], true),
					el('div', { 'class': 'tf-tops-metrics' }, metrics.map(metric))
				]);
			}
			if (fields.caption.textContent !== caption) fields.caption.textContent = caption;
			metrics.forEach(function(pair, i) {
				var text = String(pair[1]);
				if (fields.values[i].textContent !== text) fields.values[i].textContent = text;
			});
			if (card.style.display === 'none') card.style.display = '';
			fields.placeHint();
			clearTimeout(this.mirrorExpiry);
			clearTimeout(this.mirrorRemoval);
			this.mirrorExpiry = setTimeout(stale, 8000 - age);
			this.mirrorRemoval = setTimeout(stop, 30000 - age);
		}, this)).catch(L.bind(function() {
			if (this.mirrorSeq !== seq || this.mirrorCard !== card) return;
			// The expiry timer still clears every metric eight seconds after sampling.
			if (card.style.display === 'none') return;
			if (!this.mirrorUntil || performance.now() >= this.mirrorUntil) return stale();
			this.mirrorFields.caption.textContent = lastSeen(this.mirrorAt);
		}, this));
	},

	/* Optional provider, metadata only. Never contributes to totals/rates. */
	expireTops: function() {
		if (!this.lastTops || performance.now() < this.topsUntil) return;
		this.renderTops(this.lastTops, true);
		this.lastTops = null;
		clearTimeout(this.topsExpiry);
	},

	pollTops: function() {
		if (document.hidden) return Promise.resolve();
		this.expireTops();
		var started = performance.now(), card = this.topsCardEl;
		var seq = this.topsSeq = (this.topsSeq || 0) + 1;
		return timed(callNpuStatus).then(L.bind(function(r) {
			if (seq !== this.topsSeq || card !== this.topsCardEl) return;
			if (r && r.available === false) {
				clearTimeout(this.topsExpiry);
				this.lastTops = this.topsHeader = null;
				if (r.coverage === 'provider_missing') card.style.display = 'none';
				else hardwareNote(card, _('NPU / TOPS'), _('Status unavailable'));
				return;
			}
			var model = topsStatusModel(r);
			if (!model || !counter(r.sampled_at) || !r.sampled_at) throw new Error('Invalid TOPS sample');
			if (r.age_ms !== undefined && !counter(r.age_ms)) throw new Error('Invalid TOPS age');
			var now = performance.now();
			var age = r.age_ms === undefined ? Date.now() - r.sampled_at * 1000 :
				r.age_ms + now - started;
			// A repeated read of the same cache cannot renew its lifetime.
			var key = r.sample_mono_ms === undefined ? 'wall:' + r.sampled_at : 'boot:' + r.sample_mono_ms;
			var until = now + 30000 - Math.max(0, age);
			if (age < -2000) until = now;
			if (this.topsKey === key) until = Math.min(until, this.topsUntil);
			else this.topsAt = Date.now() - age;
			this.topsKey = key;
			this.topsUntil = until;
			this.lastTops = model;
			clearTimeout(this.topsExpiry);
			if (now >= until) return this.expireTops();
			this.renderTops(model, false);
			this.topsExpiry = setTimeout(L.bind(this.expireTops, this), Math.ceil(until - now));
		}, this)).catch(L.bind(function() {
			if (seq !== this.topsSeq || card !== this.topsCardEl) return;
			this.expireTops();
			if (this.lastTops) this.renderTops(this.lastTops, false, true);
			else if (!this.topsHeader && card.style.display !== 'none')
				hardwareNote(card, _('NPU / TOPS'), _('Status unavailable'));
		}, this));
	},

	renderTops: function(m, stale, failed) {
		var metric = function(label, value, note) {
			return el('div', { 'class': 'tf-tops-metric' }, [
				el('span', { 'class': 'tf-tops-label' }, [ label ]),
				el('b', { 'class': 'tf-tops-value' }, [ value ]),
				el('span', { 'class': 'tf-tops-note' }, [ note ])
			]);
		};
		var firmware = !m.present ? _('Not loaded') : !m.readable ? _('Status unavailable') :
			m.ready ? _('Ready') : _('Not ready');
		// Keep the header and its mobile focus across five-second refreshes.
		if (!this.topsHeader) {
			this.topsHeader = { badge: el('span'), body: el('div') };
			dom.content(this.topsCardEl, [
				hardwareHead(this.topsCardEl, _('NPU / TOPS'), [
					el('span', { 'class': 'tf-tops-subtitle' }, [ _('Tunnel acceleration') ]),
					this.topsHeader.badge
				]),
				this.topsHeader.body
			]);
		}
		var badge = this.topsHeader.badge;
		badge.setAttribute('class', 'tf-tops-badge ' + (stale || failed ? 'tf-tops-warning' : m.ready ? 'tf-tops-ready' : ''));
		dom.content(badge, [ stale ? _('Snapshot out of date') + ' · ' + lastSeen(this.topsAt) : failed ? lastSeen(this.topsAt) : firmware ]);
		var versions = [], role = '';
		m.firmwareInfo.split(/\r?\n/).forEach(function(line) {
			if (/^npu-(mgmt|offload) FW information:$/.test(line)) role = line.indexOf('mgmt') >= 0 ? 'MGMT' : 'Offload';
			var v = /^version:\s*([0-9]+(?:\.[0-9]+){1,3})\s*$/.exec(line);
			if (role && v && v[1].length <= 32) { versions.push(role + ' ' + v[1]); role = ''; }
		});
		var content = [ el('div', { 'class': 'tf-tops-metrics tf-tops-summary' }, [
			metric(_('Firmware'), stale ? '—' : firmware, stale ? '' : versions.length ? versions.join(' · ') : m.platform),
			metric(_('NPU utilization'), stale || m.utilization == null ? '—' : npuPercent(Math.round(m.utilization * 1000)),
				!stale && m.cores ? m.cores.map(function(c) { return c.id + ': ' + npuPercent(Math.round(c.percent * 1000)); }).join(' · ') :
				stale || m.utilization == null ? _('Utilization unavailable') : _('Average busy time of five NPU cores')),
			metric(_('Synchronized tunnels'), !stale && m.complete ? String(m.synced) : '—',
				stale ? '' : _('Recorded') + ': ' + m.entries.length + ' / ' + m.capacity + ' · ' + _('Registered tunnel types') + ': ' + m.types),
			metric(_('TOPS tunnel returns to CPU'), this.topsReturnsEl, _('During the latest DPDK sample'))
		]) ];
		if (!stale && m.ready && m.complete && m.entries.length && m.diagnosis.flowAvailable) {
			content.push(el('div', { 'class': 'tf-tops-metrics' }, [1, 2].map(function(path) {
				return metric(path === 1 ? _('Encapsulation') : _('Decapsulation'),
					topsDirectionState(m.diagnosis, m.entries, path), _('Observed status for this direction'));
			})));
		}
		if (failed) content.push(el('div', { 'class': 'tf-tops-alert', 'role': 'status' },
			[ _('Unable to refresh; showing the last snapshot.') ]));
		if (!m.complete) content.push(el('div', { 'class': 'tf-tops-alert', 'role': 'status' },
			[ _('Tunnel state is incomplete or unavailable.') ]));
		if (!stale && m.entries.length) {
			var labels = [ _('Protocol'), _('Local endpoint'), _('Remote endpoint'), _('Direction'), _('NPU to CPU'), _('State') ];
			var protocols = { gretap: 'GRETAP', vxlan: 'VXLAN', l2tpv2: 'L2TPv2', pptp: 'PPTP' };
			var rows = m.entries.map(function(t) {
				var direction = t.encapsulation && t.decapsulation ? _('Bidirectional') :
					t.encapsulation ? _('Encapsulation') : t.decapsulation ? _('Decapsulation') : '—';
				var health = t.sync_health, syncFailed = !t.synchronized && health && health.last_error !== 0;
				var syncLabel = t.synchronized ? _('Parameters synchronized') :
					syncFailed ? _('Synchronization failed') : _('Pending');
				var syncContent = [ el('span', { 'class': 'tf-tops-badge ' + (t.synchronized ? 'tf-tops-ready' : '') }, [ syncLabel ]) ];
				if (t.cdrt_index > 0)
					syncContent.push(el('small', { 'class': 'tf-tops-index' }, [ _('IPsec context') + ': ' + t.cdrt_index ]));
				if (syncFailed) {
					var stages = [ _('Not started'), _('Classifier setup'), _('Pause NPU'), _('Management core ACK'),
						_('Offload core notification'), _('DIP filter setup'), _('Parameters synchronized') ];
					syncContent.push(el('small', { 'class': 'tf-tops-index' }, [ stages[health.stage] + ' (' + health.last_error + ')' ]));
				}
				var cells = [
					el('span', {}, [ protocols[t.protocol], el('small', { 'class': 'tf-tops-index' }, [ '#' + t.index ]) ]),
					el('span', { 'class': 'tf-tops-endpoint' }, [ topsEndpoint(t.local_address, t.local_port) ]),
					el('span', { 'class': 'tf-tops-endpoint' }, [ topsEndpoint(t.remote_address, t.remote_port) ]),
					direction,
					el('span', {}, !stale && t.dataplane ? [
						t.dataplane.rx_packets + ' ' + _('packets'),
						el('small', { 'class': 'tf-tops-index' }, [ fmtBytes(Number(t.dataplane.rx_bytes)) ])
					] : [ '—' ]),
					el('span', {}, syncContent)
				];
				return el('tr', {}, cells.map(function(c, i) { return el('td', { 'data-label': labels[i] }, [ c ]); }));
			});
			content.push(el('table', { 'class': 'tf-tops-table', 'aria-label': _('TOPS tunnels') }, [
				el('thead', {}, [ el('tr', {}, labels.map(function(x) { return el('th', { 'scope': 'col' }, [ x ]); })) ]),
				el('tbody', {}, rows)
			]));
		}

		dom.content(this.topsHeader.body, content);
		this.topsCardEl.style.display = '';
	},

	/* The picker calls this.  It is a method rather than a closure so that the
	 * two things a range change does - which window the table aggregates and
	 * which tier the curve reads - can be driven and checked as one step. */
	setRange: function(v) {
		if (this.range === v) return;
		this.range = v;
		this.historyRequest = null;
		this.historyAt = null;
		this.historyRevision = '';
		this.historyState = _('Loading…');
		this.archiveEmpty = false;
		this.lastSig = null;
		this.lastDrawStats = this.lastDrawItems = null;
		this.sumBits = [];
		this.drawDiag([]);
		this.listCardEl.hidden = this.donutCardEl.hidden = true;
		setText(this.totalEl, '—');
		this.setSeriesRange(tierOfRange(v));
		this.updateWindow();
		this.refresh();
	},

	setSeriesRange: function(range) {
		if (!SERIES_RANGES[range] || this.seriesRange === range) return;
		this.seriesRange = range;
		this.series = this.seriesAt = null;
		dom.content(this.chartEl, []);
		this.chartNote.textContent = _('Loading…');
		this.loadSeries();
	},

	loadSeries: function() {
		var self = this, range = this.seriesRange;
		var generation = this.seriesGeneration = (this.seriesGeneration || 0) + 1;
		/* a hidden tab has nobody looking at it: skip the RPC and the redraw
		 * until it comes back, then draw immediately (the poll below keeps
		 * running, so the first visible tick refreshes it) */
		if (document.hidden) {
			this.seriesStale = true;
			return Promise.resolve();
		}
		this.seriesStale = false;
		return timed(function() { return callSeries(range); }).then(function(s) {
			if (generation !== self.seriesGeneration || range !== self.seriesRange) return;
			if (!s || s.range !== range || !counter(s.interval) || !s.interval ||
				!Array.isArray(s.points) || !s.points.every(function(p) {
					return Array.isArray(p) && (p.length === 3 || p.length === 6) && p.every(counter);
				})) throw new Error('Invalid series');
			self.series = s;
			self.seriesAt = s.points.length ? Date.now() : null;
			self.drawSeries();
		}).catch(function() {
			if (generation !== self.seriesGeneration || range !== self.seriesRange) return;
			self.seriesStale = true;
			self.chartNote.textContent = lastSeen(self.seriesAt);
			if (!self.seriesAt) dom.content(self.chartEl, []);
		});
	},

	drawSeries: function() {
		var s = this.series, pts = (s && s.points) || [];
		var meta = SERIES_RANGES[(s && s.range) || this.seriesRange] || SERIES_RANGES['1h'];
		var iv = Number(s && s.interval) || meta.interval;

		while (this.chartEl.firstChild) this.chartEl.removeChild(this.chartEl.firstChild);

		var series = pts.map(function(p) {
			return { t: Number(p[0]) || 0, down: (Number(p[1]) || 0) / iv, up: (Number(p[2]) || 0) / iv,
				pk: Number(p[3]) || 0, pu: Number(p[4]) || 0, pn: Number(p[5]) || 0 };
		});
		var stats = chartStats(series);
		this.chartEl.appendChild(makeChart(series, iv, stats));
		if (!pts.length) {
			var empty = el('div', { 'class': 'tf-chart-empty' }, [ _('No samples yet') ]);
			this.chartEl.appendChild(empty);
			this.chartNote.textContent = _(meta.label) + ' · ' + iv + 's';
			return;
		}

		var first = series[0].t, last = series[series.length - 1].t;
		var notes = [];
		if (stats.pk) notes.push(_('Peak (1 s)') + ' ' + fmtRate(stats.sampleMax));
		if (!stats.pk || stats.avgMax > stats.sampleMax)
			notes.push(_('Peak (interval avg)') + ' ' + fmtRate(stats.avgMax));
		notes.push(_('%s s interval averages').replace('%s', String(iv)));
		if (stats.knee) notes.push(_('Logarithmic scale including zero'));
		if (stats.split) notes.push(_('Split vertical scale'));
		this.chartNote.textContent = notes.join(' · ') +
			' · ' + _('avg down') + ' ' + fmtRate(stats.down / series.length) +
			' / ' + _('up') + ' ' + fmtRate(stats.up / series.length) +
			' · ' + hhmm(first) + '–' + hhmm(last);
	},

	// Only the current range may replace the table. The collector, WAN
	// meter, chart and hardware panels have independent freshness clocks.
	updateWindow: function() {
		var s = this.summary, ranged = this.range !== 'session', notes = [];
		var session = !ranged || !this.historyAt;
		if (ranged && this.historyState) notes.push(this.historyState);
		if (session && !s) {
			this.listCardEl.hidden = this.donutCardEl.hidden = true;
			this.sumBits = [];
			this.drawDiag([]);
			setText(this.totalEl, '—');
		}
		if (session && s) {
			if (ranged) notes.push(_('Since start'));
			this.donutCardEl.hidden = false;
			this.renderLive(s);
			if (s.client_coverage === 'limited') notes.push(_('Client coverage limited'));
			else if (s.client_coverage === 'unavailable') notes.push(_('Client data unavailable'));
		}
		else if (s) this.drawStatus(s);
		else this.renderStrip();
		if (this.summaryState && notes.indexOf(this.summaryState) < 0)
			notes.push(this.historyAt ? _('State') + ' · ' + this.summaryState : this.summaryState);
		setText(this.windowNote, notes.join(' · '));
	},

	refresh: function() {
		var self = this, range = this.range;
		if (!this.summaryRequest) {
			this.summaryRequest = timed(callSummary).then(function(s) {
				if (!s || !counter(s.collected_at) || !s.collected_at ||
				    (!bytePair(s.iface) && (!bytePair(s.totals) ||
				      (s.rounds === 0 && !s.totals.down && !s.totals.up))) ||
				    (s.apps != null && (!Array.isArray(s.apps) || !s.apps.every(appCounter))) ||
				    (s.clients != null && !Array.isArray(s.clients))) throw new Error('No snapshot');
				self.summary = s;
				rememberNames(s);
				self.summaryState = s.interval && Date.now()/1000 - s.collected_at > 3*s.interval + 15
					? lastSeen(s.collected_at * 1000) : '';
			}).catch(function() {
				self.summaryState = self.summary ? lastSeen(self.summary.collected_at * 1000) : _('Status unavailable');
			}).then(function() {
				self.summaryRequest = null;
				self.updateWindow();
			});
		}
		if (range === 'session') return this.summaryRequest;
		if (!this.historyRequest) {
			var current = function() { return self.historyRequest === request && self.range === range; };
			// Recheck the archive periodically even if the collector is stopped.
			var age = Date.now() - this.historyAt;
			var known = age >= 0 && age < 30000 ? this.historyRevision : '';
			var request = this.historyRequest = callHourly(Number(range), current, known).then(function(h) {
				if (!current() || h === null) return;
				if (h.hours.length) {
					self.renderHourly(h);
					self.donutCardEl.hidden = false;
					self.lastSig = null;
				}
				self.archHours = h.hours.length;
				self.archiveEmpty = !self.archHours;
				self.historyState = self.archiveEmpty ? _('No samples yet') : '';
				self.historyAt = self.archiveEmpty ? null : Date.now();
				self.historyRevision = h.revision || '';
			}).catch(function() {
				if (current()) {
					self.historyRevision = '';
					self.historyState = _('History unavailable') +
						(self.historyAt ? ' · ' + lastSeen(self.historyAt) : '');
				}
			}).then(function() {
				if (!current()) return;
				self.historyRequest = null;
				self.updateWindow();
			});
		}
		return Promise.all([this.summaryRequest, this.historyRequest]);
	},

	/* The strip: one row of identical boxes holding the collector's own state and
	 * the totals of the window on screen.  The two sets are produced by two
	 * different callers - the state comes from the summary, which is fetched in
	 * every mode, and the totals come from whichever window is being shown - so
	 * they are stored separately and laid out together here.  Laying them out in
	 * one pass is the point: two rows would each share out their own width, and
	 * six boxes in one against four in the other cannot come out equally wide. */
	renderStrip: function() {
		if (!this.statusEl) return;
		var a = this.statBits || [], b = this.sumBits || [], bits = a.concat(b);
		var self = this;
		if (!this.statRows) this.statRows = [];
		if (!this.stripState) {
			this.stripState = el('div', { 'class': 'tf-stat-state' });
			this.stripRefresh = el('span', { 'class': 'tf-stat-refresh' });
			this.stripMetrics = el('div', { 'class': 'tf-stat-metrics' });
			this.stripMeta = el('div', { 'class': 'tf-stat-meta' });
			this.statusEl.appendChild(this.stripState);
			this.statusEl.appendChild(this.stripMetrics);
			this.statusEl.appendChild(this.stripMeta);
		}
		bits.forEach(function(x, i) {
			var r = self.statRows[i];
			if (!r) {
				var v = el('span', { 'class': 'tf-stat-val' });
				r = { v: v, k: null, tip: null, cls: null,
					row: el('div', { 'class': 'tf-stat' }, [
						el('span', { 'class': 'tf-stat-cap' }), v
					]) };
				r.k = r.row.firstChild;
				self.statRows[i] = r;
			}
			setText(r.k, x.k);
			var coreNumber = [ _('Flows'), _('Name hints'), _('Devices'), _('Apps and sites') ].indexOf(x.k) !== -1;
			setText(r.v, coreNumber && /^\d+$/.test(String(x.v))
				? Number(x.v).toLocaleString('en-US') : x.v);
			var rowClass = 'tf-stat' + (x.k === _('Collector version') ? ' tf-stat-version' :
				x.k === _('Counting method') ? ' tf-stat-source' :
				x.k === _('Bucket') ? ' tf-stat-period' :
				x.k === _('Browser clients') ? ' tf-stat-clients' :
				x.k === _('Router and tunnel') ? ' tf-stat-tunnel' : '');
			if (r.row.className !== rowClass) r.row.className = rowClass;
			/* a shortened value keeps its exact form in the tooltip, so nothing
			 * is lost by showing it short */
			var tip = x.title || '';
			if (r.tip !== tip) { r.tip = tip; r.row.setAttribute('title', tip); }
			var cls = 'tf-stat-val' + (x.warn ? ' tf-warn' : '') + (x.mono ? ' tf-mono' : '');
			if (r.cls !== cls) { r.cls = cls; r.v.className = cls; }
		});
		while (this.statRows.length > bits.length) {
			var extra = this.statRows.pop();
			if (extra.row.parentNode) extra.row.parentNode.removeChild(extra.row);
		}
		/* Keep the cached readings in their visual groups. Updates only move
		* nodes when a newly loaded summary changes the membership. */
		function place(parent, indexes, tail) {
			var want = indexes.filter(function(i) { return i < bits.length; })
				.map(function(i) { return self.statRows[i].row; });
			if (tail) want.push(tail);
			want.forEach(function(row, i) {
				if (parent.children[i] !== row)
					parent.insertBefore(row, parent.children[i] || null);
			});
		}
		var offset = a.length;
		place(this.stripState, a.length ? [0] : [], this.stripRefresh);
		place(this.stripMetrics, (a.length ? [1, 2] : []).concat(b.length ? [offset + 3, offset + 4] : []));
		place(this.stripMeta, b.length
			? (a.length ? [offset, offset + 1, 4, offset + 2, 3] : [offset, offset + 1, offset + 2])
			: (a.length ? [4, 3] : []));

	},

	/* The window's own totals: the four readings that describe whatever range is
	 * on screen rather than the collector.  Callers pass caption/value pairs, the
	 * same shape the note line takes; the strip itself works in k/v, so the two
	 * names meet here rather than at every call site. */
	drawSummary: function(list) {
		var hour = this.hourLabel;
		this.sumBits = (list || []).map(function(x) {
			var b = { k: x.cap, v: x.val, warn: x.warn, title: x.title, mono: x.mono };
			/* the archived-hour count is the reading the current bucket belongs
			 * to, so the bucket label hangs off it rather than taking a card */
			if (hour && x.cap === _('Bucket'))
				b.title = _('Current hour') + ': ' + hour;
			return b;
		});
		this.renderStrip();
	},

	/* Everything else: the readings that only exist in the session view, and the
	 * ones that are only present while something is wrong or still settling.
	 * They are notes rather than boxes - see the strip rules in the stylesheet -
	 * and the line hides itself when there is nothing to say.
	 *
	 * Two sources write here, for the same reason as the strip: the collector's
	 * own conditions and the window's rates are produced by different callers.
	 * Each keeps its list and this lays the two out together. */
	drawDiag: function(list) {
		this.viewDiag = list || [];
		this.renderDiag();
	},

	renderDiag: function() {
		if (!this.diagEl) return;
		var self = this;
		var list = (this.statDiag || []).concat(this.viewDiag || []);
		if (!this.diagRows) this.diagRows = [];
		list.forEach(function(d, i) {
			var r = self.diagRows[i];
			if (!r) {
				var v = el('span', { 'class': 'tf-diag-val' });
				r = { v: v, k: null, tip: null, cls: null,
					row: el('span', { 'class': 'tf-diag-item' }, [
						el('span', { 'class': 'tf-diag-cap' }), v
					]) };
				r.k = r.row.firstChild;
				self.diagRows[i] = r;
				self.diagEl.appendChild(r.row);
			}
			setText(r.k, d.cap);
			setText(r.v, d.val);
			var tip = d.title || '';
			if (r.tip !== tip) { r.tip = tip; r.row.setAttribute('title', tip); }
			var cls = 'tf-diag-val' + (d.warn ? ' tf-warn' : '');
			if (r.cls !== cls) { r.cls = cls; r.v.className = cls; }
		});
		while (this.diagRows.length > list.length) {
			var extra = this.diagRows.pop();
			if (extra.row.parentNode) extra.row.parentNode.removeChild(extra.row);
		}
		this.diagCardEl.style.display = list.length ? '' : 'none';
	},

	/* The strip's first six boxes, plus a note line and the strip's own two
	 * conditional readings.  A single strip that explains the state of the
	 * collector.  Without it an empty page is a dead end: the reader cannot tell
	 * "no traffic yet" from "the service is not running" or "the query log path
	 * is wrong". */
	drawStatus: function(s) {
		var now = Math.floor(Date.now() / 1000);
		var at = Number(s.collected_at) || 0;
		var age = at ? (now - at) : -1;
		var iv = Number(s.interval) || 0;

		var state, warn = false;
		if (this.summaryState) {
			state = this.summaryState;
			warn = true;
		}
		else if (!at) {
			state = _('Collector has not produced a snapshot yet');
			warn = true;
		}
		else if (iv && age > iv * 3 + 15) {
			state = _('Snapshot is stale') + ' (' + age + 's)';
			warn = true;
		}
		else {
			state = _('Running');
		}

		/* The five that are always there, in this order, so the strip does not
		 * reshuffle itself as the collector's state changes. */
		var bits = [
			{ k: _('State'), v: state, warn: warn },
			{ k: _('Flows'), v: counter(s.flows) ? String(s.flows) : '—' },
			{ k: _('Name hints'), v: counter(s.dnsmap_lines) ? String(s.dnsmap_lines) : '—' },
			/* which layer is producing the client totals: the nft counters see
			   every packet, the conntrack fallback only what the connection table
			   knows.  A fallback is not an error, but it must not look like one
			   and the same page, or a silent degradation reads as "the network
			   got quiet". */
			{ k: _('Counting method'), v: s.acct === 1 ? _('nft counters') : s.acct === 0 ? _('conntrack') : '—',
			  warn: !s.acct && !!s.acct_error },
			/* which collector build is running: the first thing to check when a
			   fix does not seem to be in effect after installing the package */
			{ k: _('Collector version'), v: s.version || '—', mono: !!s.version }
		];

		/* The rest are conditions rather than readings - they come and go with
		 * the state of the box - so they go on the note line, where a long value
		 * (an error string, the hour label) costs nothing the way it would in a
		 * box of fixed width. */
		var diag = [];
		if (s.alerts && at && age >= 0 && age <= iv * 3 + 15) {
			[
				['pps', _('Sustained WAN packet rate'), _('packets/s')],
				['cps', _('New connections observed by R4'), _('connections/s')],
				['drops', _('Sustained WAN drops'), _('drops/s')]
			].forEach(function(rule) {
				var reading = s.alerts[rule[0]];
				if (!reading || !reading.active || !Number.isFinite(reading.rate)) return;
				var port = rule[0] !== 'cps' && s.alerts.device ? s.alerts.device + ' · ' : '';
				diag.push({ cap: rule[1], val: port + reading.rate.toLocaleString(undefined, { maximumFractionDigits: 1 }) + ' ' + rule[2], warn: true });
			});
		}
		if (!s.acct && s.acct_error)
			diag.push({ cap: _('Counter error'), val: s.acct_error, warn: true });
		// The collector receipt belongs to one CT window. Do not infer it
		// from DPDK frame counts, firmware readiness or a five-core average.
		var cx = s.evidence && s.evidence.classifier;
		if (!warn && age >= 0 && cx && typeof cx.state === 'string' &&
		    (cx.state === 'verified' || (this.lastTops && this.lastTops.present))) {
			var reason = {
				boot_approval_required: _('Approval required for this boot'),
				root_unconfirmed: _('Persistent root unconfirmed'),
				no_sample: _('No eligible connections'),
				incomplete: _('Incomplete connection snapshot'),
				load_or_mcu_unavailable: _('Load or MCU check blocked submission'),
				busy: _('Classifier busy'),
				quarantined: _('Classifier suspended after a fault')
			};
			var receipt = cx.state === 'verified' && counter(cx.accepted) && cx.accepted > 0 &&
				cx.accepted <= 32 && (cx.abi === 'ACC6' || (cx.abi === 'FLOW' && cx.accepted <= 8));
			var info = receipt ? cx.abi + ' · ' + _('%s verified entries').replace('%s', String(cx.accepted)) :
				Object.prototype.hasOwnProperty.call(reason, cx.state) ? reason[cx.state] : _('No verified result');
			diag.push({ cap: _('Traffic classification') + ' · CX0', val: info, warn: cx.state === 'quarantined' });
		}
		/* The counters hang on the netfilter hooks and the firewall offloads: the
		 * forwarded traffic bypasses them, so the attribution is a fraction of
		 * what the box actually carried.  Said out loud, because nothing else on
		 * the page looks wrong when it happens.
		 *
		 * The gate used to be acct_offload, which the shipped auto mode never
		 * sets - the collector turns the nft counters off when it sees offloading
		 * - so the warning could not fire on the router it was written for.  The
		 * collector reports the condition itself now, in s.offload.
		 *
		 * Which wording is true depends on what the cards are showing: in the
		 * session view the totals come from the interface counters and are exact,
		 * in a ranged view they are the range's attributed bytes and nothing
		 * more.  One sentence for both would be a new wrong number in the place
		 * this fix is about. */
		/* The hour being accumulated is not a note.  It is a raw bucket label
		 * ("2026-09-17T10") that no reader acts on, and as a note it put a whole
		 * card at the bottom of every ordinary page load carrying nothing else -
		 * which is the one thing the note card was not for.  The question it does
		 * answer, which hour is being written, is worth keeping, so it rides as
		 * the tooltip on the 周期 box where it costs no space at all. */
		this.hourLabel = s.hour || '';

		this.statBits = bits;
		this.statDiag = diag;
		this.renderStrip();
		setText(this.stripRefresh, iv ? _('Updates every %s seconds').replace('%s', String(iv)) : '—');
		this.renderDiag();
	},

	/* Called only by the one-second WAN sampler, independently of the selected
	 * history period. All four readings become unavailable together.
	 */
	renderRealtime: function(r) {
		var m = realtimeModel(r), usable = m && m.fresh && r.ready === 1;
		var pps = function(v) { return Number.isSafeInteger(v) && v >= 0 ? v.toLocaleString() + ' PPS' : '—'; };
		setText(this.rateDown, usable ? fmtMbps(r.bps_down) : '—');
		setText(this.rateUp, usable ? fmtMbps(r.bps_up) : '—');
		setText(this.packetsDown, usable ? pps(r.pps_down) : '—');
		setText(this.packetsUp, usable ? pps(r.pps_up) : '—');
	},

	pollLive: function() {
		var self = this, started = performance.now();
		var seq = this.liveSeq = (this.liveSeq || 0) + 1;
		function clear() {
			clearTimeout(self.liveExpiry);
			self.liveAt = self.liveUntil = null;
			self.renderRealtime(null);
			setText(self.liveNote, 'WAN · ' + _('Status unavailable'));
		}
		if (document.hidden) { clear(); return Promise.resolve(); }
		return timed(function() { return callLive(1); }, 1500).then(function(r) {
			if (seq !== self.liveSeq) return;
			var m = realtimeModel(r);
			if ((r && r.ready === 0) || (m && !m.fresh)) return clear();
			if (!m) throw new Error('Invalid WAN sample');
			// Charge the entire round trip against the router's remaining TTL.
			// A duplicate reply cannot extend this observation's lifetime.
			var until = (r.age_ms === undefined ? performance.now() : started) + 5000 - m.age;
			if (self.liveMono === r.monotonic_ms && self.liveUntil != null)
				until = Math.min(until, self.liveUntil);
			if (performance.now() >= until) return clear();
			self.liveUntil = until;
			self.liveMono = r.monotonic_ms;
			self.liveAt = r.at * 1000;
			self.renderRealtime(r);
			setText(self.liveNote, '');
			clearTimeout(self.liveExpiry);
			self.liveExpiry = setTimeout(clear, Math.max(0, until - performance.now()));
		}).catch(function() {
			if (seq !== self.liveSeq) return;
			if (!self.liveAt || performance.now() >= self.liveUntil) return clear();
			setText(self.liveNote, 'WAN · ' + lastSeen(self.liveAt));
		});
	},

	renderLive: function(s) {
		var t = s.totals || {};
		/* The headline of the session: the interface counters when the collector
		 * identified the WAN device, the attributed sum when it did not.  Both
		 * readings here describe the same window - since the collector started -
		 * which is what makes iface usable at all; a ranged view has no interface
		 * counter and must not borrow this one. */
		var head = headlineTotals(s);
		var down = head.down, up = head.up;
		/* The attributed session total: what the application and client rows can
		 * name.  It is the denominator of every share the table and the ring show
		 * - those rows are a breakdown of this sum, not of the traffic the box
		 * carried - and it is not the headline. */
		var accDown = Number(t.down) || 0, accUp = Number(t.up) || 0;
		var accTotal = accDown + accUp;

		var coverage = s.client_coverage;
		// Older collectors omit coverage on normal rounds. Keep recorded
		// positives, but a zero needs evidence of a working counter source.
		function clientValue(v) {
			if (!counter(v) || coverage === 'unavailable') return undefined;
			if (v || coverage === 'observed' || (coverage == null && s.acct === 1)) return v;
		}
		var clientCount = clientValue(t.client_count), clientTotal = clientValue(t.client_bytes);
		var items = (s.apps || []).map(function(a) {
			var d = Number(a.down) || 0, u = Number(a.up) || 0;
			return {
				name: a.name, down: d, up: u, bytes: d + u,
				clients: clientValue(a.clients),
				top: clientValue(a.top_bytes) !== undefined ? a.top || '' : '',
				top_bytes: clientValue(a.top_bytes), limited: coverage === 'limited'
			};
		}).filter(hasTraffic);

		/* The status strip is drawn before the early return below, on purpose.
		 * Its whole job is to say when the snapshot stopped arriving, and the
		 * signature does not change while the collector is stuck - so skipping
		 * it would mean the page never gets to say "stale", and a dead collector
		 * would look exactly like a quiet network. */
		this.drawStatus(s);

		/* The collector writes a snapshot every interval while the page polls
		 * twice as often, so half the refreshes have nothing new in them: skip
		 * the table and the chart without touching the DOM. */
		var sig = [ Number(s.collected_at) || 0, head.source, down, up, accDown, accUp, items.length,
			coverage, clientTotal, clientCount, s.acct, this.archiveEmpty, this.archHours ].join('|');
		if (sig === this.lastSig) return;
		this.lastSig = sig;

		/* The grand-total row carries the busiest client overall.  Its share is
		 * of the attributed total - the same sum the row's own byte columns
		 * describe.  A figure above 100% is not a share at all: the client bytes
		 * and the application bytes come from different counters, so the ratio is
		 * left off rather than printed (it was the source of the 114.7%). */
		var topClient = (s.clients && s.clients.length) ? s.clients[0] : null;
		var topText = '—';
		if (topClient && (topClient.name || topClient.ip) && clientValue(topClient.bytes) !== undefined) {
			var tb = topClient.bytes;
			topText = (topClient.name || topClient.ip) + ' ' + fmtBytes(tb) +
				(coverage !== 'limited' && clientTotal > 0 && tb <= clientTotal
					? ' (' + (100 * tb / clientTotal).toFixed(1) + '%)' : '');
		}

		this.draw(items, {
			total: head.total, down: head.down, up: head.up,
			totalSource: head.source,
			/* The attributed sum is what the ring's named slices and the table's
			 * rows cover; draw() measures every percentage against the headline
			 * above instead, and shows the difference as 未归属.  It is also
			 * passed split by direction so that row's 下载/上传 columns can be
			 * filled and the three byte columns all reconcile. */
			shareTotal: accTotal, shareDown: accDown, shareUp: accUp,
			topText: topText,
			/* the grand row's client is the current run's, like the app cells */
			topScope: 'session',
			clientCount: clientCount
		});

		/* The three kinds partition the client traffic, so the shares add up to
		 * 100%.  exact/any only says which client's DNS answer did the naming. */
		var namedE = Number(t.exact) || 0, namedA = Number(t.any) || 0;
		var bucket = Number(t.bucket) || 0, residual = Number(t.residual) || 0;
		var named = namedE + namedA;
		var all = named + bucket + residual;
		/* Deliberately not shareLabel(): these are the diagnostics' own shares
		 * (attributed / accounted), where the interesting range is tens of
		 * percent and "0.0%" is an honest reading.  shareLabel's "<0.1%" is for
		 * a per-application share, where the table above the legend already
		 * says "<0.1%" and a "0.0%" underneath would contradict it. */
		var pct = function(v) { return all ? (100 * v / all).toFixed(1) + '%' : '—'; };

		/* When the per-host nft counters are running they are the honest total:
		 * they count every packet the clients sent or received, including the
		 * proxied traffic that never shows up in a DNS answer and the traffic
		 * the conntrack accounting can miss.  The application breakdown is then
		 * a share *of that total*, and the gap between the two is what the page
		 * should be honest about rather than hide. */
		var acct = coverage === 'unavailable' || coverage === 'limited' ? null : s.accounted;
		var acctAll = acct ? (Number(acct.down) || 0) + (Number(acct.up) || 0) : 0;
		/* The window's boxed readings.  They are the same five in both views so
		 * the strip keeps its shape when the range changes; in the session view
		 * there is no archive bucket count to read, and a dash is the honest
		 * answer rather than a number borrowed from another window.  The last one
		 * counts what the table below is listing, so a window that covers more
		 * applications than the table shows says so instead of quietly leaving
		 * the reader to assume the rows are all of them. */
		this.drawSummary([
			{ cap: _('Bucket'), val: this.archiveEmpty ? '0'
				: (this.archHours === undefined ? '—' : String(this.archHours)) },
			{ cap: _('Browser clients'), val: clientTotal === undefined ? '—' : fmtBytes(clientTotal) },
			{ cap: _('Router and tunnel'), val: counter(t.router) ? fmtBytes(t.router) : '—' },
			{ cap: _('Devices'), val: clientCount === undefined ? '—' : String(clientCount) },
			/* Count product and site rows; protocol buckets are visible in the
			 * ranked table but are not applications or sites. */
			{ cap: _('Apps and sites'), val: String(groupServices(items).filter(function(a) { return !isBucket(a.name); }).length) }
		]);

		/* The two numbers that belong together: what the box carried (the
		 * interface counters, and the headline above) and what the attribution
		 * could name (totals, and every byte in the table).  Their ratio is the
		 * one reading that says how much of the traffic the app and client lists
		 * actually explain - a few percent under flow offloading, where before
		 * the page showed the fraction as if it were the whole.  It is a session
		 * reading on both sides, so it belongs to this view and not to a range. */
		var diag = [];
		var ifc = s.iface;
		var carried = ifc ? (Number(ifc.down) || 0) + (Number(ifc.up) || 0) : 0;
		if (carried > 0) {
			var share = accTotal / carried;
			diag.push({ cap: _('Attributed'), val: (100 * share).toFixed(1) + '%',
				title: _('share of the traffic the router carried that the app and client accounting could name'),
				warn: share < 0.5 });
		}
		/* How much of the traffic the page managed to name, which is the only
		 * reading that says whether the DNS lookup is working at all. */
		diag.push(
			{ cap: _('Domain identified'), val: pct(named),
			  title: _('Same client or connection') + ': ' + pct(namedE) + ', ' + _('Legacy matches') + ': ' + pct(namedA) },
			{ cap: _('Categorised'), val: pct(bucket) },
			{ cap: _('Other'), val: pct(residual), warn: true }
		);
		if (acctAll > 0) {
			diag.push({ cap: _('Counter total'), val: fmtBytes(acctAll),
				title: _('every packet counted at the LAN interface, proxied traffic included') });
			diag.push({ cap: _('Accounted share'), val: (100 * all / acctAll).toFixed(1) + '%',
				warn: all / acctAll < 0.5 });
		}
		this.drawDiag(diag);

		/* New host names wait for the resolver's next pass, which is throttled
		 * so that browsing cannot make every poll pay for a fresh name.  When
		 * someone is actually looking at the page, ask for that pass now - it
		 * costs nothing while nobody is. */
		var pending = Number(s.pending) || 0;
		if (pending > 0 && !this.resolvePending) {
			this.resolvePending = true;
			callResolveNow().then(function() {}, function() {}).then(L.bind(function() {
				this.resolvePending = false;
			}, this));
		}
	},

	renderHourly: function(h) {
		var hours = (h && h.hours) || [];
		var agg = Object.create(null), clAgg = Object.create(null);
		hours.forEach(function(b) {
			(b.apps || []).forEach(function(a) {
				var k = a.name;
				if (!agg[k]) agg[k] = { name: k, down: 0, up: 0, top: '', top_bytes: 0, clients: undefined };
				agg[k].down += Number(a.down) || 0;
				agg[k].up += Number(a.up) || 0;
				/* The busiest client of this application, which the archive only
				 * started recording recently; across the hours the one with the most
				 * bytes wins.  The client count is the largest single hour rather
				 * than a sum: the archive has no way to tell whether the same device
				 * was counted in two hours, and a sum would overstate it. */
				var tb = a.top_bytes;
				if (a.top && counter(tb) && tb >= (agg[k].top_bytes || 0)) {
					agg[k].top = a.top;
					agg[k].top_bytes = tb;
				}
				if (counter(a.clients)) {
					var n = a.clients;
					if (agg[k].clients === undefined || n > agg[k].clients) agg[k].clients = n;
				}
			});
			(b.clients || []).forEach(function(c) {
				if (!c || typeof c.ip !== 'string' || !c.ip || !counter(c.bytes)) return;
				clAgg[c.ip] = (clAgg[c.ip] || 0) + c.bytes;
			});
		});
		var items = Object.keys(agg).map(function(k) {
			agg[k].bytes = agg[k].down + agg[k].up;
			return agg[k];
		}).filter(hasTraffic)
		  .sort(function(a, b) { return b.bytes - a.bytes; });

		var total = items.reduce(function(s, a) { return s + a.bytes; }, 0);
		var gd = items.reduce(function(s, a) { return s + a.down; }, 0);
		var gu = items.reduce(function(s, a) { return s + a.up; }, 0);

		/* The range in the device counters, which is what the box actually
		 * carried: since 0.1.91 roll_hour archives one "wan" row per hour, and
		 * the backend publishes it on the bucket as iface.  This is the range's
		 * own reading - never summary.iface, which is the session cumulative
		 * count from /proc/net/dev and would be a session figure under a 7-day
		 * label, the exact mix-up this page is being fixed for.
		 *
		 * Only a range the archive covers hour for hour can be totalised this
		 * way.  An archive written before the interface rows existed has none
		 * of them, and a range that mixes the two would sum device counters for
		 * some hours and a partial attribution for others - a number smaller
		 * than the attribution it replaces, presented as a total.  So the
		 * reading is used only when every bucket carries it, and otherwise the
		 * attributed sum stands, labelled 已归属 as it was before. */
		var ifDown = 0, ifUp = 0, ifHours = 0;
		hours.forEach(function(b) {
			var f = b && b.iface;
			if (!f) return;
			var d = Number(f.down), u = Number(f.up);
			if (!isFinite(d) || !isFinite(u) || d < 0 || u < 0) return;
			ifDown += d; ifUp += u; ifHours++;
		});
		var ifaceRange = (ifHours > 0 && ifHours === hours.length);
		var headDown = ifaceRange ? ifDown : gd;
		var headUp = ifaceRange ? ifUp : gu;
		var headTotal = headDown + headUp;

		/* Client rows are summed by IP across hours.  The grand row can then
		 * show the busiest device and the number of distinct IPs seen in the
		 * selected range.  The per-application client column is different: the
		 * archive has only a count per hour, so it shows that hour's peak count
		 * with an explicit label rather than claiming a deduplicated range count. */
		var cl = Object.keys(clAgg).map(function(ip) {
			return { ip: ip, bytes: clAgg[ip] };
		}).sort(function(a, b) { return b.bytes - a.bytes; });
		/* The share is of the client total, not of the application total.  The two
		 * are different sums - a client carries bytes no application row accounts
		 * for, the tunnel and anything the DNS correlation could not name - so
		 * dividing by the application total reported the busiest client as using
		 * more than all of the traffic (144.8% on a real page). */
		var clTotal = cl.reduce(function(s, c) { return s + c.bytes; }, 0);
		var topText = '—';
		if (cl.length && clTotal > 0) {
			topText = clientName(cl[0].ip) + ' ' + fmtBytes(cl[0].bytes) +
				' (' + (100 * cl[0].bytes / clTotal).toFixed(1) + '%)';
		}
		this.draw(items, {
			/* The range's own total, from the device counters when the archive
			 * carries them for every hour the range covers - that is when it is
			 * really 总计 - and from the range's attributed bytes otherwise,
			 * which draw() then labels 已归属.  summary.iface is deliberately NOT
			 * used here: it is a session cumulative count from /proc/net/dev,
			 * and showing that under a 7-day label would be a new wrong number
			 * of exactly the kind this page is being fixed for. */
			total: headTotal, down: headDown, up: headUp,
			totalSource: ifaceRange ? 'iface' : 'totals',
			/* The attributed sum - the range's own application rows - is what the
			 * ring's named slices cover and what the protocol buckets are a
			 * share of; every percentage the page prints is measured against the
			 * headline instead, and 未归属 carries the difference.  When the
			 * archive carries no device counters the two are the same number, the
			 * difference is zero, and the ring is exactly what it was before. */
			shareTotal: total, shareDown: gd, shareUp: gu,
			topText: topText, clientCount: cl.length || undefined,
			/* this row's client comes from the range's own client rows, so the
			 * cell must not claim to be the current run's */
			topScope: 'range'
		});
		/* The two rates are deliberately not written here.  They describe the
		 * sampling interval rather than the window, exactly as in the session
		 * view, and pollLive() keeps them current from WAN counters.  Dividing
		 * the window's bytes by the window's length, which is what this used to
		 * do, gave a figure that barely moved - and next to a total that does
		 * move, a rate that does not reads as a stalled page. */
		/* The footer says what the range held, from what the history actually
		 * keeps: the number of buckets, the client bytes, the tunnel and how many
		 * devices moved them.  The identification rates below are not here
		 * because the history does not store them - those counters live in the
		 * session, and inventing a range figure out of a session one is exactly
		 * the kind of number this page should not show. */
		var rt = 0;
		var routerValid = hours.length && hours.every(function(b) {
			if (!counter(b.router)) return false;
			rt += b.router;
			return true;
		});
		this.drawSummary([
			{ cap: _('Bucket'), val: String(hours.length) },
			{ cap: _('Browser clients'), val: cl.length ? fmtBytes(clTotal) : '—' },
			{ cap: _('Router and tunnel'), val: routerValid ? fmtBytes(rt) : '—' },
			{ cap: _('Devices'), val: cl.length ? String(cl.length) : '—' },
			{ cap: _('Apps and sites'), val: String(groupServices(items).filter(function(a) { return !isBucket(a.name); }).length) }
		]);
		/* nothing to add here: every note this view has is already in the strip */
		this.drawDiag([]);
	},

	draw: function(items, stats) {
		this.lastDrawItems = items;
		this.lastDrawStats = stats;
		if (this.topHead) {
			setText(this.topHead, stats.topScope === 'range' ? _('Top client') : _('Top client (this session)'));
			this.topHead.setAttribute('title', stats.topScope === 'range'
				? _('The total uses the selected range. Each application shows its highest archived client reading.')
				: _('Top client (this session)'));
		}
		if (this.clientsHead) {
			setText(this.clientsHead, stats.topScope === 'range' ? _('Peak clients/hour') : _('Client count'));
			this.clientsHead.setAttribute('title', stats.topScope === 'range'
				? _('maximum number of clients seen in any single hour of this range')
				: _('number of clients seen for this application in the current session'));
		}
		items = groupServices(items);
		/* Protocol buckets remain in the ranked table and ring.  isBucket marks
		 * their type without removing their bytes from either breakdown. */
		var apps = items;

		/* one palette assignment for everything drawn this round, so the donut,
		 * the legend and the table cannot disagree about a colour */
		colorMap = assignColors(items.slice(0, 30));
		/* the headline: what the box carried in the session view, or the window's
		 * own total in a ranged view */
		var total = stats.total;
		/* What the app and client accounting could name: the sum the table's own
		 * rows are part of, and the part of the total the ring's named slices
		 * cover.  The remainder of the total is the slice that says so. */
		var shareTotal = (stats.shareTotal === undefined) ? total : stats.shareTotal;
		/* the same two numbers split by direction, so the 未归属 row can fill the
		 * 下载/上传 columns instead of leaving them short */
		var shareDown = (stats.shareDown === undefined) ? stats.down : stats.shareDown;
		var shareUp = (stats.shareUp === undefined) ? stats.up : stats.shareUp;
		/* 总计 is only true when the number really is everything the box carried;
		 * otherwise the reading is the attributed sum and says so. */
		var exact = stats.totalSource === 'iface';
		var self = this;

		/* The ring is the whole window, not the named part of it: the ten named
		 * applications, 其余应用, and one slice for what nothing could name.  Its
		 * 100% is therefore the same number the headline and the table's first
		 * row show - which is the point of drawing it this way.  The ring used to
		 * be 100% of the *attributed* sum while the row above it read 7.32 GiB,
		 * so SSL/TLS was 46.1% of one number and 17.5% of the other on the same
		 * card, with nothing on the page saying which 100% it meant.
		 *
		 * 其余应用 is shareTotal minus the top ten, not the literal sum of ranks
		 * 11 and below.  The two are the same number whenever the publisher sent
		 * every application - the collector sends the top 300 - and taking the
		 * difference is what keeps the ring closed by construction when it did
		 * not: the gap the rest slice was added to remove would come back, only
		 * wider, if the slices were summed from a list that stops short. */
		/* Fractions below half a percent cannot be read as separate sectors at
		 * 168px. Keep their exact bytes in the attributed remainder and their
		 * individual rows in the table below. */
		var top = items.slice(0, 10).filter(function(a) {
			return total > 0 && a.bytes / total >= 0.005;
		});
		var topSum = 0;
		for (var ti = 0; ti < top.length; ti++) topSum += top[ti].bytes;
		var restBytes = Math.max(shareTotal - topSum, 0);
		var unattrBytes = Math.max(total - shareTotal, 0);
		var ring = top.slice();
		/* Names that arrive in the snapshot - applications, site names and the
		 * protocol buckets (SSL/TLS, QUIC, Other) - are shown exactly as the
		 * collector wrote them and are deliberately not passed through _().
		 * They are data, not interface copy: one summary.json is read by every
		 * language, and a bucket renamed in the browser would no longer match
		 * the same bucket in the snapshot, the hourly archive and the logs -
		 * which is exactly what makes a log line or a screenshot checkable
		 * against the page.  Only the two names this file invents are
		 * translated, and they are marked rest/unattr so the ring can colour
		 * them apart from the applications they are listed beside. */
		if (restBytes > 0) ring.push({ name: _('Attributed'), bytes: restBytes, rest: 1 });
		/* the marker is what gives this slice its neutral grey: it is not an
		 * application and must not borrow an application's colour, and the slice
		 * is drawn from a translated name, so hashing the name would not do */
		if (unattrBytes > 0) ring.push({ name: _('Unattributed'), bytes: unattrBytes, rest: 1, unattr: 1 });

		/* Everything below updates what is already on the page rather than
		 * replacing it.  Only structure that genuinely changed (a new
		 * application, a different order) touches the DOM tree. */
		if (!this.rowCache) { this.rowCache = {}; this.rowNames = []; this.legendCache = {}; }

		setText(this.totalEl, fmtBytes(total));
		if (this.heroCapEl) setText(this.heroCapEl, exact ? _('total') : _('Attributed'));

		/* The ring is the answer the ring center is a breakdown of, so it sits in
		 * the hole rather than only in the hero above.  It moves on every refresh,
		 * which is why it is its own node: folding it into the SVG would mean
		 * rebuilding the ring on every poll to change one line of text.  Its
		 * reading is the total the slices are measured against - the headline
		 * number, whatever that is - and its caption names that number the same
		 * way the headline does. */
		setText(this.donutTotalEl, fmtBytes(total));
		if (this.donutCapEl) setText(this.donutCapEl, exact ? _('total') : _('Attributed'));
		var off = (this.donutEl.className.indexOf('tf-donut-off') >= 0);
		if ((total <= 0) !== off)
			this.donutEl.className = total > 0 ? 'tf-donut' : 'tf-donut tf-donut-off';

		/* donut: redrawn only when its composition changed, not when the bytes
		 * behind the slices moved */
		var donutSig = ring.map(function(a) {
			return a.name + ':' + (total ? Math.round(1000 * a.bytes / total) : 0);
		}).join('|');
		if (donutSig !== this.donutSig) {
			this.donutSig = donutSig;
			dom.content(this.donutFigEl, makeDonut(ring, total));
		}

		/* legend, keyed by name so the rows survive a reshuffle.  It lists every
		 * slice of the ring, 其余应用 and 未归属 included: a key that leaves out
		 * the largest slice is not a key, and one that lists only the top ten
		 * cannot add up to the 100% the ring itself is measured in. */
		var legendSeen = {};
		ring.forEach(function(a) {
			legendSeen[a.name] = 1;
			var lr = self.legendCache[a.name];
			if (!lr) {
				lr = makeLegendRow(a.name, isBucket(a.name), a.unattr ? UNATTR_COLOR : null);
				self.legendCache[a.name] = lr;
			}
			setText(lr.pct, shareLabel(a.bytes, total));
		});
		Object.keys(this.legendCache).forEach(function(n) {
			if (legendSeen[n]) return;
			var lr = self.legendCache[n];
			if (lr.row.parentNode) lr.row.parentNode.removeChild(lr.row);
			delete self.legendCache[n];
		});
		/* Re-append in the order of the list, not in the order the rows were
		 * first created.  Only appending new rows (which is what this did) left
		 * the legend in first-seen order, so a slice that had grown to 11% could
		 * still sit below one at 2% - the table reordered, the legend did not,
		 * and the two disagreed about the same list.  Appending an attached node
		 * moves it, which is all that is needed. */
		/* ring is the top ten followed by the two aggregate slices, so this is the
		 * order the ring draws as well: the named rows, then the ones that are
		 * not applications */
		ring.forEach(function(a) {
			var lr = self.legendCache[a.name];
			if (lr) self.legendEl.appendChild(lr.row);
		});

		/* grand total row, built once */
		if (!this.grandRow) {
			var gc = {
				total: el('td', { 'class': 'tf-num tf-total' }),
				down:  el('td', { 'class': 'tf-num tf-down' }),
				up:    el('td', { 'class': 'tf-num tf-up' }),
				top:   el('td', { 'class': 'tf-top' }),
				clients: el('td', { 'class': 'tf-num' })
			};
			/* the label follows the same rule as the hero caption: 所有流量 only
			 * while the row's figures are the whole of what the box carried */
			var glabel = el('span', { 'class': 'tf-app-name' }, [ _('All traffic') ]);
			this.grandRow = {
				tr: el('tr', { 'class': 'tf-grand' }, [
					el('td', { 'class': 'tf-app' }, [ glabel ]),
					gc.total, gc.down, gc.up, gc.top, gc.clients
				]),
				label: glabel,
				cells: gc
			};
			this.rowsEl.appendChild(this.grandRow.tr);
		}
		setText(this.grandRow.label, exact ? _('All traffic') : _('Attributed'));
		setText(this.grandRow.cells.total, fmtBytes(total));
		setText(this.grandRow.cells.down, fmtBytes(stats.down));
		setText(this.grandRow.cells.up, fmtBytes(stats.up));
		setText(this.grandRow.cells.top, stats.topText || '—');
		this.grandRow.cells.top.setAttribute('title', stats.topScope === 'range'
			? _('the busiest client of the selected range, from the archived client rows')
			: _('the busiest client overall, for the current run'));
		setText(this.grandRow.cells.clients, stats.clientCount === undefined ? '—' : String(stats.clientCount));

		/* the 300 heaviest named rows, each row created once and then only
		 * nudged: this is what keeps a page open for hours flat in memory.  The
		 * ceiling matches the number the collector publishes (top_apps), so the
		 * session view is never showing fewer rows than the page is willing to
		 * draw; the ranged view builds its own rows from the archive, which
		 * keeps every name it saw.  Protocol buckets remain visible here with
		 * their type mark so the ranked list reconciles with the ring. */
		var wanted = apps.slice(0, 300);
		var seen = {}, order = [];
		wanted.forEach(function(a) {
			seen[a.name] = 1;
			order.push(a.name);
			var row = self.rowCache[a.name];
			/* The same service can gain or lose domain children between polls.
			 * Rebuild only when its disclosure structure changes. */
			if (row && !!row.toggle !== !!a.children) {
				if (row.tr.parentNode) row.tr.parentNode.removeChild(row.tr);
				row = null;
				self.orderSig = null;
			}
			if (!row) {
				row = makeRow(a.name, isBucket(a.name), false, !!a.children);
				self.rowCache[a.name] = row;
				self.rowsEl.appendChild(row.tr);
				if (row.toggle) row.toggle.addEventListener('click', function() {
					if (!self.expandedServices) self.expandedServices = {};
					self.expandedServices[a.name] = !self.expandedServices[a.name];
					self.draw(self.lastDrawItems, self.lastDrawStats);
				});
			}
			updateRow(row, a, total, stats.topScope);
			if (row.toggle) row.toggle.setAttribute('aria-expanded',
				self.expandedServices && self.expandedServices[a.name] ? 'true' : 'false');
			if (a.children && self.expandedServices && self.expandedServices[a.name]) {
				a.children.forEach(function(child) {
					var key = 'domain:' + a.name + ':' + child.name;
					seen[key] = 1;
					order.push(key);
					var childRow = self.rowCache[key];
					if (!childRow) {
						childRow = makeRow(child.name, false, true, false);
						self.rowCache[key] = childRow;
						self.rowsEl.appendChild(childRow.tr);
					}
					updateRow(childRow, child, total, stats.topScope);
				});
			}
		});
		Object.keys(this.rowCache).forEach(function(n) {
			if (seen[n]) return;
			var row = self.rowCache[n];
			if (row.tr.parentNode) row.tr.parentNode.removeChild(row.tr);
			delete self.rowCache[n];
		});

		/* reordering is 100 node moves, so it waits until the order really
		 * changed - which, sorted by bytes, is far less often than the bytes */
		var orderSig = order.join('\u0001');
		if (orderSig !== this.orderSig) {
			this.orderSig = orderSig;
			order.forEach(function(n) { self.rowsEl.appendChild(self.rowCache[n].tr); });
		}

		if (this.listCardEl) this.listCardEl.hidden = false;
		// An empty application list can still have a nonzero WAN total.
		if (!apps.length && total === 0) {
			if (!this.emptyRow) {
				this.emptyRow = el('tr', {}, [ el('td', { 'colspan': 6, 'class': 'tf-empty' }) ]);
				this.rowsEl.appendChild(this.emptyRow);
			}
			setText(this.emptyRow.firstChild, exact ? _('No traffic recorded yet.') : _('No samples yet'));
		}
		else if (this.emptyRow) {
			if (this.emptyRow.parentNode) this.emptyRow.parentNode.removeChild(this.emptyRow);
			this.emptyRow = null;
		}

		/* The row that reconciles the table with the total above it.  The rows
		 * below add up to the grand row only when the part of the total nothing
		 * could name is a row of its own; without it the reader sees 7.32 GiB,
		 * a list that adds to 2.78 GiB, and no explanation.
		 *
		 * It sits directly under the grand total - the row it is the remainder of
		 * - and not at the foot of a ranked list that can be 300 rows long, where
		 * the number it reconciles with is a screen away.  It is not an
		 * application, so it carries no icon: it lines up with 所有流量 instead,
		 * the other row that is about the total rather than about one app.
		 *
		 * Only split it by direction when both differences reconcile. */
		if (unattrBytes > 0) {
			if (!this.unattrRow) {
				var uc = {
					total: el('td', { 'class': 'tf-num tf-total' }),
					down:  el('td', { 'class': 'tf-num tf-down' }),
					up:    el('td', { 'class': 'tf-num tf-up' }),
					top:   el('td', { 'class': 'tf-top' }),
					clients: el('td', { 'class': 'tf-num' })
				};
				this.unattrRow = {
					tr: el('tr', { 'class': 'tf-unattr' }, [
						el('td', { 'class': 'tf-app' }, [
							el('span', { 'class': 'tf-app-name' }, [ _('Unattributed') ])
						]),
						uc.total, uc.down, uc.up, uc.top, uc.clients
					]),
					cells: uc
				};
			}
			var uDown = stats.down - shareDown, uUp = stats.up - shareUp;
			// WAN and attributed samples can straddle a window boundary.
			// Never move a discrepancy from one direction to the other.
			var balanced = counter(uDown) && counter(uUp) && uDown + uUp === unattrBytes;
			setText(this.unattrRow.cells.total, fmtBytes(unattrBytes) + ' (' +
				shareLabel(unattrBytes, total) + ')');
			setText(this.unattrRow.cells.down, balanced ? fmtBytes(uDown) : '—');
			setText(this.unattrRow.cells.up, balanced ? fmtBytes(uUp) : '—');
			setText(this.unattrRow.cells.top, '—');
			setText(this.unattrRow.cells.clients, '—');
			var firstApp = order.length ? self.rowCache[order[0]].tr : null;
			var anchor = firstApp || self.emptyRow || null;
			if (anchor) self.rowsEl.insertBefore(this.unattrRow.tr, anchor);
			else self.rowsEl.appendChild(this.unattrRow.tr);
		}
		else if (this.unattrRow) {
			if (this.unattrRow.tr.parentNode) this.unattrRow.tr.parentNode.removeChild(this.unattrRow.tr);
			this.unattrRow = null;
		}

	},

	handleSave: null,
	handleSaveApply: null,
	handleReset: null
});

function rateArrow(up) {
	return S('svg', { 'class': 'tf-rate-arrow', viewBox: '0 0 16 16', 'aria-hidden': 'true',
		fill: 'none', stroke: 'currentColor', 'stroke-width': 1.6, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' },
		[ S('path', { d: up ? 'M8 14V2M3.5 6.5L8 2l4.5 4.5' : 'M8 2v12M3.5 9.5L8 14l4.5-4.5' }) ]);
}

// The same centered, symmetric stroke for disclosures and the range picker.
function chevronMask() {
	return 'data:image/svg+xml;charset=utf-8,%3Csvg xmlns=%27http://www.w3.org/2000/svg%27' +
		' viewBox=%270 0 24 24%27 fill=%27none%27 stroke=%27black%27' +
		' stroke-width=%272.5%27 stroke-linecap=%27round%27 stroke-linejoin=%27round%27%3E' +
		'%3Cpolyline points=%276 9 12 15 18 9%27/%3E%3C/svg%3E';
}

/* Kept at the bottom so the view body reads as layout rather than styling.
 *
 * Argon adaptation: the accent colour and the card surface are taken from the
 * theme's own custom properties when it defines them (--primary, --card-color,
 * --font-color and friends), with bright fallbacks so the page also looks right
 * on the default theme.  Nothing here depends on Argon-only class names, and
 * dark mode is honoured through the class Argon sets on <body>. */
	/* Dark mode is decided by looking at the page rather than by guessing which
	 * marker the theme used.  The three selectors above cover the mechanisms seen
	 * so far, and a theme that switches some other way - or only follows the
	 * system preference - left the cards bright on a dark background, which is
	 * exactly how it looked on the router.  Reading the computed background of
	 * the document works for any of them, and the class it sets is one the
	 * stylesheet already knows: .tf-page.tf-dark. */
	function watchTheme(node) {
		if (typeof getComputedStyle !== 'function') return;
		function luminance(el) {
			if (!el) return null;
			var c = getComputedStyle(el).backgroundColor;
			var m = c && c.match(/^rgba?\(([^)]+)\)$/);
			if (!m) return null;
			var p = m[1].split(',').map(function(x) { return parseFloat(x); });
			if (p.length > 3 && p[3] === 0) return null;          /* transparent */
			return 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2];
		}
		function textLuminance(el) {
			if (!el) return null;
			var c = getComputedStyle(el).color;
			var m = c && c.match(/^rgba?\(([^)]+)\)$/);
			if (!m) return null;
			var p = m[1].split(',').map(function(x) { return parseFloat(x); });
			if (p.length > 3 && p[3] === 0) return null;
			return 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2];
		}
		function apply() {
			/* The background is the direct answer, but it is not always readable:
			 * a theme that paints with a gradient or an image has no opaque
			 * background colour at all, and that is exactly the case that left a
			 * bright table on a dark page - the measurement came back empty and
			 * this fell through to the markers, which is what had already failed.
			 * The text colour is the signal that survives it: a dark theme writes
			 * light text, a light theme writes dark text, whatever it does with
			 * its background.  Either measurement saying "dark" is taken. */
			var bg = luminance(document.body);
			if (bg === null) bg = luminance(document.documentElement);
			var fg = textLuminance(document.body);
			if (fg === null) fg = textLuminance(document.documentElement);
			var dark;
			if (bg === null && fg === null) {
				var b = document.body, r = document.documentElement;
				dark = !!(b && b.classList && b.classList.contains('dark')) ||
					!!(r && r.getAttribute && (r.getAttribute('data-darkmode') === 'true' ||
						r.getAttribute('data-theme') === 'dark'));
			}
			else {
				dark = (bg !== null && bg < 128) || (fg !== null && fg > 140);
			}
			var cls = dark ? 'add' : 'remove';
			if (node.classList && node.classList[cls]) node.classList[cls]('tf-dark');
		}
		apply();
		/* the theme can be switched while the page is open */
		try {
			var obs = new MutationObserver(apply);
			var opts = { attributes: true, attributeFilter: [ 'class', 'data-darkmode', 'data-theme' ] };
			obs.observe(document.documentElement, opts);
			if (document.body) obs.observe(document.body, opts);
		} catch (e) { /* no MutationObserver: the first answer stands */ }
		try {
			if (window.matchMedia) {
				var mq = window.matchMedia('(prefers-color-scheme: dark)');
				if (mq.addEventListener) mq.addEventListener('change', apply);
				else if (mq.addListener) mq.addListener(apply);
			}
		} catch (e2) { /* same */ }
	}

function injectCss() {
	if (document.getElementById('tf-css')) return;

	var DARK = '.dark .tf-page, [data-darkmode="true"] .tf-page, [data-theme="dark"] .tf-page, .tf-page.tf-dark';
	var css = [
		'.tf-page{--tf-accent:var(--primary,#00b4ff);--tf-accent2:#7c5cff;',
		/* The card surface, the two traffic colours and the secondary text are the
		 * design's palette.  They are written as rgba() rather than as the
		 * 8-digit hex the design shows (#FFFFFFCC, #2C2C2ECC): the colours are
		 * identical and rgba() is what every browser this page targets
		 * understands, including the older Safari the layout works around. */
		'--tf-chevron:center/contain no-repeat url("' + chevronMask() + '");',
		'--tf-card:rgba(255,255,255,.8);--tf-card-brd:rgba(255,255,255,.75);',
		'--tf-chip:rgba(140,160,180,.16);--tf-menu:rgba(255,255,255,.99);',
		/* Every line, tint and shadow on this page comes from a variable, so a
		 * theme that paints its dark mode some way this page cannot name still
		 * gets a page that is dark all through.  A hardcoded colour is what left
		 * a light table on a dark page. */
		'--tf-line:rgba(128,150,175,.20);--tf-tint:rgba(10,132,255,.07);',
		'--tf-icon-shadow:0 2px 6px rgba(31,66,102,.18);',
		'--tf-fg:var(--font-color,#20303d);--tf-dim:#68727c;',
		'--tf-shadow:0 6px 22px rgba(31,66,102,.10);',
		'--tf-down:#0a84ff;--tf-up:#30d158;--tf-tops-ok:#16734a;',
		'--tf-chart-down:#087fa9;--tf-chart-up:#8a46bd;--tf-plot:#f8fafc;--tf-mesh:#dbe3ea;',
		'--tf-area-down:rgba(8,127,169,.04);--tf-area-up:rgba(138,70,189,.03);',
		/* width, not just flex:1: the page is a flex item in the wrapper LuCI
		 * puts a view in, and as one it was sized by its own content.  With the
		 * cards laid out inside it that came out circular - the halves took
		 * their width from the page and the page from them - and the whole thing
		 * collapsed to a narrow column. */
		'width:100%;margin:-.4rem 0 0;color:var(--tf-fg);',
		/* The page is a wrapping flex column of full-width cards, with the
		 * composition and the curve sharing one row.  It was a grid placed by
		 * named areas, which read well but did not survive contact with a real
		 * browser here: the area template was ignored and the columns fell back
		 * to auto, so every card shrank to its own content and the page came out
		 * as a ragged left-aligned stack.  order does the same job with nothing
		 * to ignore, and the two halves are sized from the same calc() so they
		 * stay equal.
		 *
		 * No gap anywhere: flex gap needs Safari 14.1, and a browser without it
		 * silently drops the spacing - the cards would touch.  The gutter is a
		 * margin on the left half instead, which every browser has understood
		 * for a very long time. */
		'display:block;}',
		/* A plain block column, with the one side-by-side part stated locally in
		 * .tf-mid below.
		 *
		 * It used to be a single wrapping flex container with the cards placed by
		 * order, and on the router that came apart.  A flex container whose own
		 * width is not definite does not wrap at all, so every card went on one
		 * line - the full-width strip, the two halves, then the table, running off
		 * the right of the screen - and the line was then as tall as its tallest
		 * card, which is why the others stretched into huge empty boxes.  Block
		 * layout has no such failure mode: block children fill the width they are
		 * given, whatever that turns out to be. */
		/* One wrapping row holding the strip and the chart-and-ring pair: the strip
		 * is 100%, so it takes a line of its own and the two halves share the next.
		 * They are a row rather than three blocks because the two halves have to
		 * sit side by side and be the same height. */
		/* Argon gives the first div under #view a column flex layout.
		 * Keep the app table at its natural height, outside the chart row. */
		'#view > div.tf-page:first-child{display:block;}',
		'.tf-page .tf-mid{display:flex;flex-wrap:wrap;align-items:stretch;}',
		/* Keep card widths independent of the theme's box-sizing defaults. */
		'.tf-page,.tf-page *,.tf-page *:before,.tf-page *:after{box-sizing:border-box;}',
		'.tf-page .tf-stat-card{order:1;flex:0 0 100%;}',
		'.tf-page .tf-chart-card{order:2;flex:0 0 calc(50% - .5rem);max-width:calc(50% - .5rem);',
		'margin-right:1rem;}',
		'.tf-page .tf-donut-card{order:3;flex:0 0 calc(50% - .5rem);max-width:calc(50% - .5rem);}',

		/* cards: translucent + blurred, which is what gives the "bright" look */
		'.tf-page .tf-card{background:var(--tf-card);border:1px solid var(--tf-card-brd);',
		'border-radius:16px;box-shadow:var(--tf-shadow);backdrop-filter:blur(14px) saturate(150%);',
		'-webkit-backdrop-filter:blur(14px) saturate(150%);padding:1rem 1.15rem;margin-bottom:1rem;}',
		/* TOPS belongs to the same card surface; avoid theme h3/table headers
		 * which otherwise turn the compact status pane into a second banner. */
		'.tf-page .tf-tops-card{order:4;flex:0 0 100%;max-width:100%;}',
		'.tf-page .tf-tops-head{position:relative;display:flex;gap:.4rem;align-items:center;min-height:2.75rem;list-style:none;}',
		'.tf-page summary.tf-tops-head{cursor:pointer;}',
		'.tf-page summary.tf-tops-head::-webkit-details-marker{display:none;}',
		'.tf-page .tf-tops-head:focus-visible{outline:2px solid var(--tf-down);outline-offset:2px;}',
		'.tf-page .tf-tops-card[open]>.tf-tops-head,.tf-page section.tf-tops-card>.tf-tops-head:not(:last-child){margin-bottom:.9rem;}',
		'.tf-page .tf-tops-head>.tf-tops-state{max-width:45vw;overflow-wrap:anywhere;}',
		'.tf-page section.tf-tops-card>.tf-tops-head{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:0 .4rem;}',
		'.tf-page section.tf-tops-card .tf-tops-subtitle{grid-column:1;overflow-wrap:anywhere;}',
		'.tf-page section.tf-tops-card .tf-tops-badge{grid-column:2;grid-row:1/3;justify-self:end;max-width:12rem;overflow-wrap:anywhere;}',
		'.tf-page button.tf-tops-toggle{display:none;}',
		'.tf-page .tf-tops-head .tf-tops-title{display:flex;align-items:center;min-width:0;overflow-wrap:anywhere;}',
		'.tf-page .tf-tops-title::before,',
		'.tf-page .tf-disclose::before,.tf-page .tf-range::after{content:"";display:block;flex:none;',
		'width:1rem;height:1rem;background:currentColor;mask:var(--tf-chevron);-webkit-mask:var(--tf-chevron);transform:rotate(-90deg);}',
		'.tf-page .tf-tops-title::before{margin-right:.4rem;}',
		'.tf-page details[open]>.tf-tops-head .tf-tops-title::before,.tf-page .tf-tops-open .tf-tops-title::before,',
		'.tf-page .tf-disclose[aria-expanded="true"]::before,.tf-page .tf-range::after{transform:none;}',
		'.tf-page .tf-range::after{color:var(--tf-dim);}',
		'.tf-page .tf-range[aria-expanded="true"]::after{transform:rotate(180deg);}',
		'@media(max-width:52rem){',
		'.tf-page details.tf-tops-card:not([open]),.tf-page section.tf-tops-card:not(.tf-tops-open){padding-block:.35rem;}',
		'.tf-page section.tf-tops-card .tf-tops-subtitle{padding-left:1.4rem;}',
		'.tf-page section.tf-tops-card .tf-tops-badge{max-width:34vw;}',
		'.tf-page section.tf-tops-card:not(.tf-tops-open)>.tf-tops-head{margin-bottom:0;}',
		'.tf-page section.tf-tops-card:not(.tf-tops-open)>.tf-tops-head~*,',
		'.tf-page section.tf-tops-card:not(.tf-tops-open) .tf-tops-subtitle{display:none;}',
		'.tf-page button.tf-tops-toggle{position:absolute;inset:0;display:block;width:100%;height:100%;',
		'margin:0;padding:0;border:0;background:none;box-shadow:none;cursor:pointer;}',
		'.tf-page .tf-tops-toggle:focus-visible{outline:2px solid var(--tf-down);outline-offset:2px;}',
		'}',
		'@media not all and (max-width:52rem){.tf-page section.tf-tops-card .tf-tops-title::before{content:none;}}',
		'.tf-page .tf-mirror-head{flex-wrap:wrap;}',
		'.tf-page .tf-mirror-head .tf-tops-subtitle{margin-left:auto;overflow-wrap:anywhere;}',
		'.tf-page .tf-mirror-anchor{display:inline-flex;}',
		'.tf-page button.tf-mirror-help{display:inline-flex;align-items:center;justify-content:center;cursor:help;color:var(--tf-fg);font:500 1rem/1 sans-serif;',
		'background:transparent;border:0;box-shadow:none;padding:0;width:1.7rem;height:1.7rem;min-height:0;margin:0;border-radius:50%;}',
		'.tf-page button.tf-mirror-help:hover,.tf-page button.tf-mirror-help[aria-expanded="true"]{color:var(--tf-down);background:var(--tf-chip);}',
		'.tf-page button.tf-mirror-help:focus-visible{outline:2px solid var(--tf-down);outline-offset:2px;}',
		'.tf-page .tf-mirror-tip[hidden]{display:none!important;}',
		'.tf-page .tf-mirror-tip.tf-above{top:auto;bottom:calc(100% + 6px);}',
		'.tf-page .tf-mirror-tip {',
		'position:absolute;top:calc(100% + 6px);z-index:30;width:23rem;max-width:100%;',
		'color:var(--text-strong,CanvasText); background:transparent;',
		'box-sizing:border-box; padding:10px 13px; border:1px solid color-mix(in srgb,currentColor 18%,transparent); border-radius:13px;',
		'box-shadow:0 8px 24px rgba(0,0,0,.14),inset 0 1px 0 rgba(255,255,255,.22);',
		'-webkit-backdrop-filter:blur(22px) saturate(135%); backdrop-filter:blur(22px) saturate(135%);',
		'font:400 13px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","Noto Sans CJK SC",sans-serif;',
		'text-align:start; overflow-wrap:anywhere; white-space:normal;',
		'}',
		'@media (forced-colors:active){.tf-page .tf-mirror-tip{border-color:CanvasText;box-shadow:none;}}',
		'.tf-page .tf-tops-title{font-size:1.05rem;font-weight:650;line-height:1.5;}',
		'.tf-page .tf-tops-state,.tf-page .tf-tops-subtitle,.tf-page .tf-tops-note{font-size:.78rem;color:var(--tf-dim);}',
		'.tf-page .tf-tops-badge{display:inline-block;border-radius:999px;background:var(--tf-chip);',
		'color:var(--tf-dim);font-size:.73rem;font-weight:500;padding:.25rem .65rem;line-height:1.45;}',
		'.tf-page .tf-tops-ready{color:var(--tf-tops-ok);background:var(--tf-area-up);}',
		'.tf-page .tf-tops-warning{color:var(--tf-fg);}',
		'.tf-page .tf-tops-metrics{display:flex;flex-wrap:wrap;margin:0 -.35rem .8rem;}',
		'.tf-page .tf-tops-metric{flex:1 1 9rem;min-width:0;margin:.25rem .35rem;',
		'padding:.8rem .9rem;border:1px solid var(--tf-line);border-radius:11px;}',
		'.tf-page .tf-tops-summary{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));overflow-wrap:anywhere;}',
		'@media(max-width:72rem){.tf-page .tf-tops-summary{grid-template-columns:repeat(2,minmax(0,1fr));}}',
		'.tf-page .tf-tops-label{display:block;font-size:.76rem;color:var(--tf-dim);}',
		'.tf-page .tf-tops-value{display:block;font-size:1.2rem;font-weight:600;line-height:1.6;}',
		'.tf-page .tf-tops-note{display:block;line-height:1.5;}',
		'.tf-page .tf-tops-empty{display:flex;flex-direction:column;align-items:center;text-align:center;',
		'padding:1.35rem .8rem;border:1px dashed var(--tf-line);border-radius:11px;}',
		'.tf-page .tf-tops-empty b{font-size:.9rem;font-weight:550;margin-bottom:.3rem;}',
		'.tf-page .tf-tops-empty span{font-size:.8rem;color:var(--tf-dim);}',
		'.tf-page .tf-tops-alert{border-left:3px solid var(--tf-accent);background:var(--tf-tint);',
		'padding:.55rem .75rem;margin:.5rem 0;font-size:.82rem;border-radius:0 7px 7px 0;}',
		'.tf-page .tf-tops-table{border:0;border-collapse:collapse;table-layout:fixed;width:100%;margin:.3rem 0 0;}',
		'.tf-page .tf-tops-table th,.tf-page .tf-tops-table td{background:none;color:var(--tf-fg);',
		'border:0;border-bottom:1px solid var(--tf-line);padding:.75rem .4rem;text-align:left;font-size:.8rem;vertical-align:middle;}',
		'.tf-page .tf-tops-table th{font-size:.73rem;font-weight:500;color:var(--tf-dim);}',
		'.tf-page .tf-tops-table th:first-child{width:15%;}.tf-page .tf-tops-table th:last-child{width:21%;}',
		'.tf-page .tf-tops-flows th:first-child{width:30%;}.tf-page .tf-tops-flows th:last-child{width:23%;}',
		'.tf-page .tf-tops-table tr:last-child td{border-bottom:0;}',
		'.tf-page .tf-tops-index{display:block;color:var(--tf-dim);font-size:.7rem;margin-top:.15rem;}',
		'.tf-page .tf-tops-endpoint{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;',
		'font-size:.76rem;overflow-wrap:anywhere;word-break:break-word;}',
		'.tf-page .tf-tops-details{border-top:1px solid var(--tf-line);padding-top:.7rem;margin-top:.85rem;',
		'font-size:.78rem;color:var(--tf-dim);}',
		'.tf-page .tf-tops-details summary{cursor:pointer;font-weight:500;color:var(--tf-fg);}',
		'.tf-page .tf-tops-details p{margin:.6rem 0 0;font-size:inherit;line-height:1.6;}',
		'@media(max-width:39rem){.tf-page .tf-tops-metrics{margin-left:0;margin-right:0;}',
		'.tf-page .tf-tops-summary{grid-template-columns:minmax(0,1fr);}',
		'.tf-page .tf-tops-metric{flex-basis:100%;display:flex;align-items:center;flex-wrap:wrap;margin:.2rem 0;',
		'padding:.65rem .75rem;}.tf-page .tf-tops-label{flex:1 1 55%;}.tf-page .tf-tops-value{font-size:1rem;}',
		'.tf-page .tf-tops-note{flex-basis:100%;margin-top:.15rem;}',
		'.tf-page .tf-tops-table,.tf-page .tf-tops-table tbody,.tf-page .tf-tops-table tr{display:block;}',
		'.tf-page .tf-tops-table thead{display:none;}.tf-page .tf-tops-table tr{padding:.55rem 0;border-bottom:1px solid var(--tf-line);}',
		'.tf-page .tf-tops-table tr:last-child{border-bottom:0;}.tf-page .tf-tops-table td{display:flex;',
		'justify-content:space-between;align-items:baseline;border:0;padding:.35rem 0;}',
		'.tf-page .tf-tops-table td:before{content:attr(data-label);flex:0 0 6rem;color:var(--tf-dim);font-size:.73rem;}',
		'.tf-page .tf-tops-table td>span{min-width:0;text-align:right;}',
		'.tf-page .tf-tops-index{display:inline;margin-left:.45rem;}}',

		/* hero.  The big number has its own class: "tf-total" is also the class
		 * of the table's total cell, and sharing it made every row's total
		 * render at 2rem. */
		/* z-index is not decoration: the card blurs its backdrop, and an element
		 * with backdrop-filter starts a stacking context, so the range menu's own
		 * z-index only ever counted inside this card - the cards below painted
		 * over the open list and cut it off.  Lifting the card itself puts the
		 * menu above them, which is where a dropdown belongs. */
		'.tf-page .tf-hero{display:flex;align-items:flex-end;gap:1.4rem;flex-wrap:wrap;',
		'position:relative;z-index:5;}',
		/* The hero used to paint its own cyan-to-violet wash over the card.  The
		 * design gives it the same glass surface as every other card and lets the
		 * size of the number carry the emphasis, so the wash is gone: the palette
		 * has no violet in it, and a second material for one card is the opposite
		 * of the layered-but-uniform look the design asks for. */
		/* Align the five captions and readings on shared desktop baselines. */
		'.tf-page .tf-hero-stats{display:grid;grid-template-columns:repeat(5,auto);',
		'align-items:end;column-gap:1.6rem;row-gap:.1rem;}',
		'.tf-page .tf-hero-stats>*:nth-child(1){grid-area:1/1;}',
		'.tf-page .tf-hero-stats>*:nth-child(6){grid-area:2/1;}',
		'.tf-page .tf-hero-stats>*:nth-child(2){grid-area:1/2;}',
		'.tf-page .tf-hero-stats>*:nth-child(7){grid-area:2/2;}',
		'.tf-page .tf-hero-stats>*:nth-child(3){grid-area:1/3;}',
		'.tf-page .tf-hero-stats>*:nth-child(8){grid-area:2/3;}',
		'.tf-page .tf-hero-stats>*:nth-child(4){grid-area:1/4;}',
		'.tf-page .tf-hero-stats>*:nth-child(9){grid-area:2/4;}',
		'.tf-page .tf-hero-stats>*:nth-child(5){grid-area:1/5;}',
		'.tf-page .tf-hero-stats>*:nth-child(10){grid-area:2/5;}',
		'.tf-page .tf-grand-total{font-size:1.7rem;font-weight:700;line-height:1.1;letter-spacing:.4px;',
		'font-variant-numeric:tabular-nums;}',
		'.tf-page .tf-hero-cap{font-size:.74rem;color:var(--tf-dim);letter-spacing:.04em;}',
		'.tf-page .tf-rate{display:flex;align-items:baseline;gap:.35rem;font-size:1.05rem;',
		'font-weight:600;line-height:1.1;font-variant-numeric:tabular-nums;}',
		'.tf-page .tf-rate b{font-size:1.05rem;font-weight:600;}',
		'.tf-page .tf-rate-arrow{display:block;flex:none;align-self:center;width:.9em;height:.9em;}',
		'.tf-page .tf-rate-down .tf-rate-arrow,.tf-page .tf-rate-down b{color:var(--tf-down);}',
		'.tf-page .tf-rate-up .tf-rate-arrow,.tf-page .tf-rate-up b{color:var(--tf-up);}',
		'.tf-page .tf-hero-ctl small:empty{display:none;}',
		'.tf-page .tf-hero-ctl{flex-wrap:wrap;margin-left:auto;display:flex;flex-direction:column;gap:.4rem;align-items:flex-end;}',
		'.tf-page .tf-packets b{font-size:.95rem;}',

		/* throughput chart.  Title and range on one line, the reading and the
		 * colour key on the next: the title used to sit alone with the controls
		 * on the row below, which left the top of the card looking empty. */
		'.tf-page .tf-chart-head{display:flex;align-items:center;gap:.7rem;flex-wrap:wrap;margin-bottom:.3rem;}',
		'.tf-page .tf-chart-head h3{margin:0;font-size:.95rem;font-weight:600;}',
		'.tf-page .tf-chart-sub{display:flex;align-items:center;gap:.6rem 1rem;flex-wrap:wrap;margin-bottom:.45rem;}',
		'.tf-page .tf-chart-note{font-size:.76rem;color:var(--tf-dim);font-variant-numeric:tabular-nums;}',
		/* the colour key: the two curves are the same shape at different
		 * magnitudes, so without a key a small upload reads as a stray line */
		'.tf-page .tf-chart-legend{display:flex;gap:.9rem;margin-left:auto;font-size:.76rem;color:var(--tf-dim);}',
		'.tf-page .tf-chart-legend span{display:inline-flex;align-items:center;gap:.34rem;}',
		'.tf-page .tf-chart-card{--tf-down:var(--tf-chart-down);--tf-up:var(--tf-chart-up);}',
		'.tf-page .tf-chart-legend i{width:1rem;height:2px;border-radius:2px;display:inline-block;}',
		'.tf-page .tf-chart-legend .tf-lg-down i{background:var(--tf-down);}',
		'.tf-page .tf-chart-legend .tf-lg-up i{background:var(--tf-up);}',
		'.tf-page .tf-chart-svg{display:block;width:100%;height:auto;}',
		'.tf-page .tf-chart-mesh{stroke:var(--tf-mesh);stroke-width:1;opacity:.78;}',
		'.tf-page .tf-chart-tick{font-size:9px;fill:var(--tf-dim);}',
		'.tf-page .tf-chart{position:relative;background:var(--tf-plot);border-radius:6px;padding:.35rem;}',
		'.tf-page .tf-chart-empty{position:absolute;left:0;right:0;top:50%;transform:translateY(-50%);',
		'text-align:center;color:var(--tf-dim);font-size:.85rem;pointer-events:none;}',

		/* Status, four core readings, and two rows of auxiliary information. */
		'.tf-page .tf-stat-card{padding:.95rem 1.2rem;}',
		'.tf-page .tf-stat-strip{display:flex;flex-wrap:wrap;align-items:center;gap:16px;}',
		'.tf-page .tf-stat-state{position:relative;flex:0 0 144px;padding-right:1.2rem;}',
		'.tf-page .tf-stat-state:after,.tf-page .tf-stat-meta:before{content:"";position:absolute;top:0;bottom:0;width:1px;',
		'background:var(--tf-line);opacity:.45;pointer-events:none;}',
		'.tf-page .tf-stat-state:after{right:0;}',
		'.tf-page .tf-stat-meta:before{left:0;}',
		'.tf-page .tf-stat{display:flex;flex-direction:column;min-width:0;gap:.25rem;}',
		'.tf-page .tf-stat-cap{font-size:.75rem;color:var(--tf-dim);}',
		'.tf-page .tf-stat-val{font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap;}',
		'.tf-page .tf-stat-state .tf-stat-cap{display:none;}',
		'.tf-page .tf-stat-state .tf-stat-val{display:inline-flex;align-items:center;align-self:flex-start;gap:.45rem;',
		'background:rgba(38,194,129,.11);border-radius:999px;padding:.3rem .7rem;font-size:1rem;white-space:normal;}',
		'.tf-page .tf-stat-state .tf-stat-val:before{content:"";display:inline-block;width:.5rem;height:.5rem;flex:none;',
		'background:var(--tf-up);border-radius:50%;}',
		'.tf-page .tf-stat-state .tf-warn{background:rgba(255,143,31,.12);}',
		'.tf-page .tf-stat-state .tf-warn:before{background:currentColor;}',
		'.tf-page .tf-stat-refresh{display:block;font-size:.7rem;color:var(--tf-dim);margin:.25rem 0 0 1.65rem;}',
		'.tf-page .tf-stat-metrics{display:grid;grid-template-columns:repeat(4,120px);gap:28px;text-align:center;flex:1 0 564px;}',
		'.tf-page .tf-stat-metrics .tf-stat{align-items:center;}',
		'.tf-page .tf-stat-metrics .tf-stat-val{font-size:1.55rem;font-weight:700;line-height:1.2;}',
		'.tf-page .tf-stat-meta{position:relative;display:grid;grid-template-columns:32px 62px 74px 84px minmax(max-content,1fr);gap:.35rem 10px;',
		'padding-left:1.15rem;align-items:baseline;flex:0 0 408px;margin-left:auto;}',
		'.tf-page .tf-stat-meta .tf-stat{display:contents;}',
		'.tf-page .tf-stat-meta .tf-stat-cap{font-size:.75rem;white-space:nowrap;}',
		'.tf-page .tf-stat-meta .tf-stat-val{font-size:.7rem;}',
		'.tf-page .tf-stat-meta .tf-stat-period .tf-stat-cap{grid-area:1/1;}',
		'.tf-page .tf-stat-meta .tf-stat-period .tf-stat-val{grid-area:1/2;}',
		'.tf-page .tf-stat-meta .tf-stat-clients .tf-stat-cap{grid-area:2/3;}',
		'.tf-page .tf-stat-meta .tf-stat-clients .tf-stat-val{grid-area:2/4;}',
		'.tf-page .tf-stat-meta .tf-stat-tunnel .tf-stat-cap{grid-area:2/1;}',
		'.tf-page .tf-stat-meta .tf-stat-tunnel .tf-stat-val{grid-area:2/2;}',
		'.tf-page .tf-stat-meta .tf-stat-source .tf-stat-cap{grid-area:1/3;}',
		'.tf-page .tf-stat-meta .tf-stat-source .tf-stat-val{grid-area:1/4;}',
		'.tf-page .tf-stat-meta .tf-stat-version{display:flex;flex-direction:row;grid-area:1/5/3/6;align-self:center;justify-content:flex-end;}',
		'.tf-page .tf-stat-meta .tf-stat-version .tf-stat-val{font-size:.7rem;color:var(--tf-fg);',
		'background:var(--tf-chip);border:1px solid var(--tf-line);border-radius:999px;padding:.2rem .6rem;}',
		'.tf-page .tf-stat-meta .tf-stat-version .tf-stat-cap{display:none;}',
		'@media(max-width:52rem){.tf-page .tf-stat-card{display:none;}}',
		/* Long values (a query log path, the box own addresses) are normal text,
		 * not code: monospace here made two entries of one row look like they
		 * came from a different font, and read worse at this size. */
		'.tf-page .tf-mono{font-family:inherit;font-weight:600;font-size:.86rem;}',
		/* The readings that are conditional - present only while a counter is on
		 * a fallback, or while names are still resolving - and the ones that only
		 * exist in the session view are a note under the table rather than more
		 * boxes.  In the strip they would make the row longer than the ten boxes
		 * it is designed for, and a strip whose length changes with the state of
		 * the collector is a strip nobody can read at a glance. */
		'.tf-page .tf-diag-card{padding:.55rem 1.15rem;}',
		'.tf-page .tf-diag{display:flex;flex-wrap:wrap;align-items:baseline;gap:.15rem 1.1rem;',
		'font-size:.75rem;color:var(--tf-dim);font-variant-numeric:tabular-nums;}',
		'.tf-page .tf-diag-item{display:inline-flex;align-items:baseline;gap:.35rem;min-width:0;}',
		'.tf-page .tf-diag-val{color:var(--tf-fg);font-weight:600;}',

		/* layout: the donut card is a full-width block above the table, so these
		 * are ordinary cards rather than the two flexible columns they used to be */
		'.tf-page .tf-donut-card[hidden],.tf-page .tf-list-card[hidden]{display:none!important;}',
		'.tf-page .tf-list-card{min-width:0;padding-bottom:.4rem;overflow-x:auto;}',
		'.tf-page .tf-donut-wrap{display:flex;align-items:center;gap:1.1rem 1.6rem;flex-wrap:wrap;}',
		/* the ring is a fixed 168px figure, so it is the positioned box and the
		 * total is laid over its hole - no arc maths and no second copy of the
		 * number inside the SVG */
		'.tf-page .tf-donut{position:relative;flex:0 0 168px;width:168px;height:168px;}',
		'.tf-page .tf-donut-center{position:absolute;left:0;right:0;top:0;bottom:0;',
		'display:flex;flex-direction:column;align-items:center;justify-content:center;gap:.05rem;',
		'text-align:center;pointer-events:none;}',
		'.tf-page .tf-donut-total{font-size:1.05rem;font-weight:700;letter-spacing:-.02em;',
		'font-variant-numeric:tabular-nums;}',
		'.tf-page .tf-donut-cap{font-size:.72rem;color:var(--tf-dim);}',
		/* with nothing recorded the ring is empty and says so, and a "0 B" over
		 * that message would be two answers to the same question */
		'.tf-page .tf-donut-off .tf-donut-center{display:none;}',
		'.tf-page .tf-donut-svg{display:block;width:168px;height:168px;}',
		'.tf-page .tf-donut-empty{font-size:11px;fill:var(--tf-dim);}',
		/* The ring and the grid are drawn in SVG, where a colour cannot come from
		 * a variable: a presentation attribute has no var().  A class can, and a
		 * CSS rule outranks the attribute, so the literal stays as the fallback
		 * while the variable does the work - which is what keeps the empty ring
		 * and the grid from staying light on a dark page. */
		'.tf-page .tf-ring{stroke:var(--tf-line);}',
		'.tf-page .tf-grid{stroke:var(--tf-mesh);}',
		/* The curves and the two fills need the same treatment.  These were the
		 * last hardcoded colours on the page, and they showed: on a dark page the
		 * table numbers and the legend dots came out one shade of blue while the
		 * curve above them stayed the light-mode one. */
		'.tf-page .tf-guide-down,.tf-page .tf-curve-down{stroke:var(--tf-down);}',
		'.tf-page .tf-guide-up,.tf-page .tf-curve-up{stroke:var(--tf-up);}',
		'.tf-page .tf-peak-mark-down,.tf-page .tf-sample-down{fill:var(--tf-down);}',
		'.tf-page .tf-peak-mark-up,.tf-page .tf-sample-up{fill:var(--tf-up);}',
		'.tf-page .tf-area-down{fill:var(--tf-area-down);}',
		'.tf-page .tf-area-up{fill:var(--tf-area-up);}',

		/* legend: the ten rows spread across the width the card now has, instead
		 * of one narrow column with the rest of the card empty beside it */
		'.tf-page .tf-legend{flex:1 1 22rem;display:grid;min-width:0;',
		'grid-template-columns:repeat(auto-fill,minmax(13rem,1fr));gap:.3rem 1.1rem;}',
		'.tf-page .tf-legend-row{display:flex;align-items:center;gap:.45rem;font-size:.82rem;min-width:0;}',
		/* The legend gets the same marks as the list, miniaturised: at the list
		 * size (26px) they made every legend row twice as tall as the text in it,
		 * which is why the ten rows stopped fitting beside the ring. */
		/* The basis has to fit beside the ring, or the whole legend wraps under it
		 * and the donut card grows a head taller than the chart card next to it.
		 * 22rem (352px) did not fit in a 568px card: 168 of ring + 1.6rem of gap
		 * + 352 is more than the 529px of content, so it wrapped, took the full
		 * width, and split into two columns - the card came out 85px taller than
		 * the one beside it.  16rem leaves room beside the ring, and the legend
		 * then lays out in one column, which is what puts the percentages on a
		 * single right-hand edge instead of two. */
		'.tf-page .tf-legend-box{flex:1 1 16rem;min-width:0;display:flex;flex-direction:column;gap:.4rem;}',
		'.tf-page .tf-legend-box .tf-legend{flex:0 0 auto;}',
		'.tf-page .tf-legend-cap{font-size:.72rem;color:var(--tf-dim);letter-spacing:.04em;}',
		'.tf-page .tf-legend-row .tf-icon,.tf-page .tf-legend-row .tf-icon-img{',
		'width:16px;height:16px;flex:0 0 16px;border-radius:5px;box-shadow:none;}',
		'.tf-page .tf-legend-row .tf-icon-letter{font-size:.58rem;}',
		'.tf-page .tf-legend-dot{width:9px;height:9px;border-radius:50%;flex:0 0 9px;}',
		'.tf-page .tf-legend-name{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0;}',
		'.tf-page .tf-legend-pct{color:var(--tf-dim);font-variant-numeric:tabular-nums;}',

		/* table
		 *
		 * The widths live in a <colgroup> in the markup, not in rules on the
		 * cells.  Fixed layout takes its column widths from the first row, and
		 * the theme styles these cells too, so a percentage on a cell could be
		 * overridden and the name column collapsed to the width of its own
		 * ellipsis while the byte columns took the rest of the card.  A col is
		 * not something a theme rule on th/td can reach.
		 *
		 * The row backgrounds are set explicitly as well.  The theme stripes
		 * every second row of a .table, and the stripes came through behind the
		 * row that is tinted and the row under the pointer, which is what made
		 * the list look like it had bands in the wrong places. */
		'.tf-page .tf-table{margin:0;background:transparent;table-layout:fixed;',
		'width:100%;min-width:40rem;border-collapse:collapse;}',
		/* the name gets the room the numbers do not need: "528 KiB (32.4%)" is
		 * the widest figure in the table and it is nowhere near a third of it */
		/* the name column was 30% and sat half empty while the busiest-client
		 * column - the one whose content is always the longest - was squeezed.
		 * The widths now follow the content: a name needs room for about twenty
		 * characters, a client reading needs room for "Mac 8.09 MiB (104.2%)" */
		'.tf-page .tf-col-app{width:22%;}',
		'.tf-page .tf-col-total{width:16%;}',
		'.tf-page .tf-col-down{width:13%;}',
		'.tf-page .tf-col-up{width:13%;}',
		'.tf-page .tf-col-top{width:26%;}',
		'.tf-page .tf-col-clients{width:10%;}',
		'.tf-page .tf-table>thead>tr>th{border-bottom:1px solid var(--tf-line);',
		'font-size:.78rem;font-weight:600;color:var(--tf-dim);letter-spacing:.04em;padding:.5rem .6rem;',
		'white-space:nowrap;background:transparent;}',
		/* Alignment is per kind of column, and the header follows its own data:
		 * the theme centres every .table cell, which is what left the caption
		 * "总量" sitting in the middle of its column while the figure under it
		 * hugged the right edge - the two never lined up.  Numbers are centred
		 * (matching what the captions already did), the two text columns are
		 * left-aligned with their captions, so each column reads as one thing. */
		'.tf-page .tf-table>thead>tr>th.tf-app,.tf-page .tf-table>tbody>tr>td.tf-app,',
		'.tf-page .tf-table>thead>tr>th.tf-top-h,.tf-page .tf-table>tbody>tr>td.tf-top{text-align:left;}',
		'.tf-page .tf-table>thead>tr>th.tf-num,.tf-page .tf-table>tbody>tr>td.tf-num{text-align:center;}',
		/* the theme colours .table cells itself.  Left alone, a dark page got a
		 * light table with dark text - a bright slab in the middle of the page -
		 * and once the card is dark the same override would have given dark text
		 * on a dark card.  The page's own colour wins here. */
		'.tf-page .tf-table>thead>tr>th,.tf-page .tf-table>tbody>tr>td{color:inherit;}',
		'.tf-page .tf-table>tbody>tr{background:transparent;border:none;}',
		/* No rule under the data rows.  A line between every row made the list read
		 * as a stack of boxes, and with 20-odd rows on a dark card the repeated
		 * line was the loudest thing in the table.  Rows are told apart by the
		 * row height and by the hover tint; the header keeps its own rule, which
		 * is what still separates the captions from the data. */
		'.tf-page .tf-table>tbody>tr>td{border:none;',
		'padding:.5rem .6rem;vertical-align:middle;overflow:hidden;background:transparent;}',
		'.tf-page .tf-table>tbody>tr:hover>td{background:var(--tf-tint);}',
		'.tf-page .tf-num{white-space:nowrap;font-variant-numeric:tabular-nums;overflow:hidden;text-overflow:ellipsis;}',
		'.tf-page .tf-down{color:var(--tf-down);}',
		'.tf-page .tf-up{color:var(--tf-up);}',
		'.tf-page .tf-total{font-weight:600;}',
		/* the grand total leads the table, so it is tinted rather than roped off */
		'.tf-page .tf-table>tbody>tr.tf-grand>td{background:var(--tf-tint);font-weight:600;}',
		/* the unattributed row sits directly under it and wears the same tint, so
		 * the two read as one band - the total and its remainder - while the dim
		 * name keeps it from reading as a second total */
		'.tf-page .tf-table>tbody>tr.tf-unattr>td{background:var(--tf-tint);}',
		'.tf-page .tf-unattr .tf-app-name{color:var(--tf-dim);}',
		'.tf-page .tf-top{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;',
		'color:var(--tf-dim);font-size:.85rem;}',

		/* app cell + icon: one 26px box for both the avatar and a real SVG */
		'.tf-page .tf-app{display:flex;align-items:center;gap:.55rem;min-width:0;}',
		/* the name takes whatever the icon and the tag leave behind.  A fixed max
		 * width truncated it while the byte columns sat half empty, which is
		 * what "NetEase…" next to a wide 总量 column was. */
		'.tf-page .tf-app-name{flex:1 1 auto;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}',
		'.tf-page .tf-service-group .tf-app-name{flex:0 1 auto;}',
		'.tf-page button.tf-disclose{display:inline-flex;align-items:center;justify-content:center;flex:0 0 1.25rem;',
		'width:1.25rem;height:1.5rem;min-height:0;padding:0;margin:0;border:0;box-shadow:none;',
		'background:none;color:var(--tf-dim);cursor:pointer;}',
		'.tf-page .tf-disclose:focus-visible{outline:2px solid var(--tf-down);border-radius:3px;}',
		'.tf-page .tf-domain-child>.tf-app{padding-left:2rem;}',
		'.tf-page .tf-domain-child .tf-app-name{color:var(--tf-dim);font-size:.82rem;}',
		/* a bucket is a kind of traffic, not a product: muted name plus a tag,
		 * so it never reads as if it were an application */
		'.tf-page .tf-isbucket .tf-app-name{color:var(--tf-dim);font-style:italic;}',
		'.tf-page .tf-isbucket .tf-total{font-weight:400;color:var(--tf-dim);}',
		/* the same mark on the ring's key, where a protocol bucket would otherwise
		 * look exactly like an application */
		'.tf-page .tf-legend-row.tf-isbucket .tf-legend-name{color:var(--tf-dim);font-style:italic;}',
		/* nowrap on both axes: the tag is two characters wide, and letting it
		 * wrap is what stacked it as 类 over 型 in a narrow row */
		'.tf-page .tf-tag{flex:0 0 auto;white-space:nowrap;margin-left:.15rem;padding:.05rem .34rem;',
		'border-radius:6px;font-size:.62rem;line-height:1.5;',
		'letter-spacing:.04em;color:var(--tf-dim);background:rgba(128,150,175,.16);text-transform:uppercase;}',
		'.tf-page .tf-icon{width:' + ICON + 'px;height:' + ICON + 'px;flex:0 0 ' + ICON + 'px;',
		'border-radius:8px;display:inline-flex;align-items:center;justify-content:center;',
		'box-shadow:var(--tf-icon-shadow);}',
		'.tf-page .tf-icon-letter{color:#fff;font-size:.82rem;font-weight:700;line-height:1;}',
		'.tf-page .tf-icon-img{width:' + ICON + 'px;height:' + ICON + 'px;border-radius:8px;display:block;}',

		'.tf-page .tf-warn{color:#ff8f1f;}',
		'.tf-page .tf-empty{text-align:center;color:var(--tf-dim);padding:1.2rem 0;}',
		/* controls: every chip and field is a pill, so the toolbar reads as one
		 * row of soft shapes rather than as mismatched theme widgets.
		 *
		 * Every selector below names a class of this page own (tf-*); none of
		 * them rewrites a LuCI core class, so nothing here can leak into the
		 * core view action buttons on other pages.  The toolbar buttons carry
		 * no core button class either - they are described in full below,
		 * light and dark - so their look is this app business alone.
		 *
		 * border-radius carries !important only because themes style bare
		 * button elements too; the selectors match nothing but these controls. */
		/* The range picker, drawn here rather than by the browser: a native
		 * select can be styled only while closed, so its list kept square corners
		 * and the system highlight on a page where everything else is rounded.
		 * The button reuses .tf-range, so the pill, the chevron and the focus
		 * ring are the same ones the rest of the page uses. */
		'.tf-page .tf-range{display:inline-flex;align-items:center;font-family:inherit;',
		'text-align:left;',
		'-webkit-appearance:none;appearance:none;min-width:9.5rem;',
		'height:2.05rem;padding:0 .7rem 0 .9rem;gap:.35rem;font-size:.82rem;line-height:2.05rem;',
		'color:var(--tf-fg);background:var(--tf-chip);',
		'border:1px solid var(--tf-line);border-radius:999px!important;box-shadow:none;cursor:pointer;',
		'transition:background-color .15s,border-color .15s,box-shadow .15s;}',
		'.tf-page .tf-dd{position:relative;display:inline-flex;}',
		'.tf-page .tf-dd-label{flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;}',
		'.tf-page .tf-dd-menu{display:none;position:absolute;right:0;top:calc(100% + .35rem);z-index:30;',
		'min-width:100%;padding:.3rem;',
		'background:var(--tf-menu);border:1px solid var(--tf-line);border-radius:14px;',
		'box-shadow:var(--tf-shadow);}',
		'.tf-page .tf-dd-open .tf-dd-menu{display:block;}',
		'.tf-page .tf-dd-item{display:block;width:100%;margin:0;text-align:left;',
		'border:1px solid transparent;border-radius:10px;background:transparent;box-shadow:none;',
		'color:var(--tf-fg);font-family:inherit;font-size:.82rem;line-height:1.95;',
		'padding:0 .7rem;cursor:pointer;white-space:nowrap;}',
		'.tf-page .tf-dd-item:hover{background:rgba(140,160,180,.18);}',
		'.tf-page .tf-dd-on{background:rgba(0,168,232,.14);color:var(--tf-accent);font-weight:600;}',
		'.tf-page .tf-range:hover{background-color:rgba(140,160,180,.22);}',
		'.tf-page .tf-range:focus{outline:none;border-color:var(--tf-accent);',
		'box-shadow:0 0 0 3px rgba(0,168,232,.18);}',
		/* The dropdown carries no core control class, so the focus ring it used to
		 * inherit from one is spelled out here. */
		'.tf-page .tf-range:focus-visible{outline:2px solid var(--tf-accent);outline-offset:2px;}',
		'.tf-page .tf-hero-ctl{gap:.7rem;}',

		/* dark: Argon sets .dark on <body> when its dark mode is on */
		/* Translucent, and neutral.  Pointing these at the theme's panel colour made
		 * the cards opaque on a theme that defines it - Argon paints its panels
		 * #333333 - and the glass material went with it.
		 *
		 * The colour that did not match the theme was never "translucent": it was
		 * that the literal was dark *blue*.  Measured against the real page, the
		 * theme paints its panels and its page as neutral grey (#333333 and #1A1A1A,
		 * no channel offset) while every card here came out #1E2329.  A neutral
		 * white lift has no hue of its own, so it takes whatever the theme's
		 * background is and keeps the material.  Borders still come from the theme,
		 * where its own hairline colour is the right answer. */
		DARK + '{--tf-card:rgba(44,44,46,.8);',
		'--tf-card-brd:var(--border-color-low,rgba(255,255,255,.08));',
		'--tf-chip:rgba(255,255,255,.08);',
		/* the one surface that must stay legible over whatever is behind it, so it
		 * keeps a near-opaque neutral rather than going translucent - the same
		 * neutral the card uses, at nearly full alpha */
		'--tf-menu:rgba(44,44,46,.98);',
		'--tf-line:var(--border-color-low,rgba(255,255,255,.12));',
		/* the highlight follows the theme's accent too: it was a cyan of this
		 * page's own choosing, which is the same kind of mismatch as the surfaces
		 * were; --primary-low is the theme's own washed accent */
		'--tf-tint:var(--primary-low,rgba(255,255,255,.06));',
		'--tf-icon-shadow:0 2px 6px rgba(0,0,0,.45);',
		'--tf-fg:#e6edf3;--tf-dim:#aeb5bc;',
		'--tf-shadow:0 6px 22px rgba(0,0,0,.35);',
		'--tf-down:#55c7ff;--tf-up:#42d993;--tf-tops-ok:#66deb0;',
		'--tf-chart-down:#62c7ee;--tf-chart-up:#bb85e0;--tf-plot:#121416;--tf-mesh:#353a3f;',
		'--tf-area-down:rgba(98,199,238,.035);--tf-area-up:rgba(187,133,224,.025);}',
		/* Layout by width rather than by device: the cards stack as soon as they
		 * cannot both fit, and the two columns a phone cannot spare (the busiest
		 * client and the device count) drop out there instead of squeezing the
		 * numbers nobody can read at 320px. */
		'@media (max-width:52rem){.tf-page .tf-chart-card,.tf-page .tf-donut-card{',
		'flex:0 0 100%;max-width:100%;margin-right:0;}',
		'.tf-page .tf-hero{flex-wrap:wrap;gap:.6rem;}',
		'.tf-page .tf-hero-ctl{margin-left:0;width:100%;justify-content:flex-start;}',
		'.tf-page .tf-donut-wrap{justify-content:center;}',
		/* the list scrolls sideways here instead of squeezing the name column:
		 * every column stays readable and nothing wraps into a second line */
		'.tf-page .tf-table{min-width:34rem;}}',
		/* Stack totals, byte rates and packet rates as pairs on narrow screens. */
		'@media (max-width:54rem){.tf-page .tf-hero-stats{grid-template-columns:repeat(2,minmax(0,1fr));width:100%;column-gap:1rem;row-gap:.25rem;}',
		'.tf-page .tf-hero-stats>*:nth-child(1){grid-area:1/1/2/3;}',
		'.tf-page .tf-hero-stats>*:nth-child(6){grid-area:2/1/3/3;margin-bottom:.5rem;}',
		'.tf-page .tf-hero-stats>*:nth-child(2){grid-area:3/1;}',
		'.tf-page .tf-hero-stats>*:nth-child(7){grid-area:4/1;margin-bottom:.5rem;}',
		'.tf-page .tf-hero-stats>*:nth-child(3){grid-area:3/2;}',
		'.tf-page .tf-hero-stats>*:nth-child(8){grid-area:4/2;margin-bottom:.5rem;}',
		'.tf-page .tf-hero-stats>*:nth-child(4){grid-area:5/1;}',
		'.tf-page .tf-hero-stats>*:nth-child(9){grid-area:6/1;margin-bottom:.5rem;}',
		'.tf-page .tf-hero-stats>*:nth-child(5){grid-area:5/2;}',
		'.tf-page .tf-hero-stats>*:nth-child(10){grid-area:6/2;margin-bottom:.5rem;}',
		'.tf-page .tf-hero-ctl{width:100%;flex-direction:row-reverse;align-items:center;justify-content:space-between;}',
		'}',
		'@media (max-width:34rem){.tf-page .tf-rate{gap:.2rem;}.tf-page .tf-rate b{font-size:.875rem;white-space:nowrap;}',
		'.tf-page .tf-table{font-size:.86rem;min-width:0;}',
		'.tf-page .tf-table>thead>tr>th,.tf-page .tf-table>tbody>tr>td{padding:.35rem .3rem;}',
		/* A phone gets three columns: the application, and its two byte figures.
		 * The total is the one that goes, because it is the sum of the other two -
		 * it is also the widest cell, the only one carrying a share as well, so it
		 * is the column a phone can drop without losing a reading.
		 *
		 * The widths are set by column index, not by what each column means: the
		 * <col> elements line up with the columns positionally even when a column's
		 * cells are hidden, so a column that is hidden needs its width zeroed or it
		 * keeps holding space. */
		'.tf-page .tf-table>thead>tr>th:nth-child(2),.tf-page .tf-table>tbody>tr>td:nth-child(2),',
		'.tf-page .tf-table>thead>tr>th:nth-child(5),.tf-page .tf-table>tbody>tr>td:nth-child(5),',
		'.tf-page .tf-table>thead>tr>th:nth-child(6),.tf-page .tf-table>tbody>tr>td:nth-child(6){display:none;}',
		/* The widths are set by position, and that is the whole subtlety here: a
		 * hidden cell leaves the row with one cell fewer, and the remaining cells
		 * fall back onto the <col> elements in order.  Hiding column 2 therefore
		 * moves the download cell into <col> 2 - so a width given by column name
		 * lands on the wrong column, and the download cell rendered into the zero
		 * width this rule used to put on "total".  The first three <col> elements
		 * are the three visible cells, whatever they used to be called, and the
		 * rest are zeroed so the fixed layout cannot leave empty columns behind. */
		'.tf-page .tf-table colgroup col:nth-child(1){width:40%;}',
		'.tf-page .tf-table colgroup col:nth-child(2),',
		'.tf-page .tf-table colgroup col:nth-child(3){width:30%;}',
		'.tf-page .tf-table colgroup col:nth-child(4),',
		'.tf-page .tf-table colgroup col:nth-child(5),',
		'.tf-page .tf-table colgroup col:nth-child(6){width:0;}',
		'}'
	].join('');

	var st = document.createElement('style');
	st.id = 'tf-css';
	st.appendChild(document.createTextNode(css));
	document.head.appendChild(st);
}
