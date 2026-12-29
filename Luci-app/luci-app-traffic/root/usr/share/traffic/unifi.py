# SPDX-License-Identifier: Apache-2.0
"""Offline UniFi catalogue import. No credentials or traffic leave the router."""
import json
import os
import stat
import sys

CATALOG = '/etc/traffic/unifi-applications.json'
BUNDLED = '/usr/share/unifi/dpi-applications.json'
LIMIT = 32768
MAX_SIZE = 4 * 1024 * 1024


def canonical(name):
    if (not isinstance(name, str) or not name.strip() or len(name) > 160
            or not name.isprintable()):
        raise ValueError('invalid application name')
    # Preserve punctuation and qualifiers. A substring is not an alias.
    return ' '.join(name.split()).casefold()


# Only equivalent labels. Resolve IDs against the current controller's
# catalogue. Never guess a category or strip arbitrary domain suffixes.
ALIASES = {
    '115': '115.com', '56': '56.com', 'alibaba': 'alibaba.com',
    'alipay': 'alipay.com', 'amazonprimevideo': 'amazon video',
    'apple tvplus': 'apple tv+', 'bing': 'bing.com', 'ck101': 'ck101.com',
    'cnn': 'cnn.com', 'craigslist': 'craigslist.org', 'fenghuangwang': 'ifeng.com',
    'hm': 'h&m', 'imdb': 'imdb.com', 'mailcom': 'mail.com',
    'mailru': 'mail.ru', 'messenger': 'facebook messenger',
    'microsoft 365': 'microsoft office 365', 'mixi': 'mixi.jp',
    'ookla speedtest': 'speedtest.net', 'outlook': 'outlook.com',
    'paypal': 'paypal.com', 'plex': 'plex.tv', 'prime video': 'amazon video',
    'primevideo': 'amazon video', 'renren': 'renren.com', 'sina': 'sina.com',
    'sogou': 'sogou.com', 'sohu': 'sohu.com', 'steam': 'valve steam',
    'udn': 'udn.com', 'wargaming': 'wargaming.net', 'x (twitter)': 'x',
    'youku': 'youku.com',
}


def match(names, label):
    if not names or not isinstance(label, str) or not 0 < len(label) < 96:
        return None, None
    try:
        name = canonical(label)
    except ValueError:
        return None, None
    if name == 'unknown':
        return None, None
    # An ambiguous literal match must never fall through to an alias.
    if name in names:
        ident, method = names[name], 'name'
    else:
        ident, method = names.get(ALIASES.get(name)), 'alias'
    return (ident, method) if ident else (None, None)


def index(entries):
    if not isinstance(entries, list) or not 0 < len(entries) <= LIMIT:
        raise ValueError('invalid catalogue size')
    ids, by_name = set(), {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('invalid entry')
        ident = entry.get('id')
        if type(ident) is not int or not 0 < ident <= 2147483647 or ident in ids:
            raise ValueError('duplicate or invalid application ID')
        ids.add(ident)
        name = canonical(entry.get('name'))
        by_name[name] = ident if name not in by_name else None
    return by_name


def _catalogue_bytes(stream, size, cache):
    # Verify content even for a same-size replacement. Compare in blocks
    # against the cached bytes without allocating another full catalogue.
    block = 65536
    prior = cache.get('raw') if cache is not None else None
    if size > block and isinstance(prior, bytes) and len(prior) == size:
        for pos in range(0, size, block):
            part = stream.read(min(block, size - pos))
            if len(part) != min(block, size - pos) or not prior.startswith(part, pos):
                stream.seek(0)
                break
        else:
            return prior
    return stream.read(size + 1)


def load(path=None, cache=None):
    try:
        def opener(name, flags):
            return os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)

        # Only a missing default selects the packaged index. Never mask a
        # broken override, follow its symlink or substitute an explicit path.
        if path is None:
            try:
                os.lstat(CATALOG)
            except FileNotFoundError:
                path = BUNDLED
            else:
                path = CATALOG
        with open(path, 'rb', opener=opener) as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SIZE:
                raise ValueError('invalid catalogue')
            raw = _catalogue_bytes(stream, st.st_size, cache)
            after = os.fstat(stream.fileno())
            if (len(raw) != st.st_size or after.st_size != st.st_size or
                    after.st_ctime_ns != st.st_ctime_ns or
                    not os.path.samestat(after, os.lstat(path))):
                raise ValueError('catalogue changed during read')
            # A replacement can have the same length and timestamp. Reuse
            # only an identical validated catalogue, never a stale fallback.
            if cache is not None:
                if cache.get('raw') == raw:
                    return 'ready', cache['names']
                cache.clear()
            names = index(json.loads(raw))
            if cache is not None:
                cache.update(raw=raw, names=names)
            return 'ready', names
    except FileNotFoundError:
        if cache is not None:
            cache.clear()
        return 'missing', {}
    except (OSError, ValueError, RecursionError):
        if cache is not None:
            cache.clear()
        return 'invalid', {}


def install(pages, dest=CATALOG):
    import tempfile
    entries, total = [], None
    for page in pages:
        if not isinstance(page, dict) or not isinstance(page.get('data'), list):
            raise ValueError('expected a DPI application page')
        if not all(type(page.get(k)) is int for k in ('offset', 'count', 'totalCount')):
            raise ValueError('missing pagination')
        if total is None:
            total = page['totalCount']
        if (page['offset'] != len(entries) or total != page['totalCount'] or
                not 0 < total <= LIMIT or not 0 < page['count'] == len(page['data']) <= 200 or
                len(entries) + page['count'] > total):
            raise ValueError('inconsistent pagination')
        entries.extend(page['data'])
    if len(entries) != total:
        raise ValueError('incomplete DPI catalogue')
    names = index(entries)
    data = json.dumps([dict(id=e['id'], name=e['name']) for e in entries],
                      ensure_ascii=False, separators=(',', ':')).encode()
    if len(data) > MAX_SIZE:
        raise ValueError('oversize catalogue')
    with tempfile.NamedTemporaryFile(dir=os.path.dirname(dest), delete=False) as out:
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, dest)
        finally:
            if os.path.exists(out.name):
                os.unlink(out.name)
    return dict(entries=total, ambiguous_names=sum(i is None for i in names.values()))


if __name__ == '__main__':
    try:
        raw = sys.stdin.buffer.read(2 * MAX_SIZE + 1)
        if len(raw) > 2 * MAX_SIZE:
            raise ValueError('input too large')
        pages = json.loads(raw)
        print(json.dumps(install(pages if isinstance(pages, list) else [pages])))
    except (OSError, ValueError, RecursionError) as err:
        raise SystemExit('DPI catalogue import failed: ' + str(err))
