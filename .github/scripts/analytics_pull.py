"""Pull the site's GoatCounter statistics (all of its history), lock them with the analytics
password, and write analytics.enc.json for the private analytics page (admin.html).

usage: python3 analytics_pull.py OUT_DIR [--previous PREVIOUS.enc.json] [--fixture RESPONSES.json]

env:
  GOATCOUNTER_CODE    site code (default: utbooklist)
  GOATCOUNTER_TOKEN   GoatCounter API key with the "Read statistics" permission
  ANALYTICS_PASSWORD  password that unlocks admin.html
  ANALYTICS_START     first day to ask GoatCounter for (default: 2026-08-01)

It reads GoatCounter's stats API, which keeps every day since counting began:
  /stats/hits          visits per page and per event, per day and hour
  /stats/{dimension}   referrers, browsers, systems, screen sizes, locations and campaigns,
                       for the last 7, 30 and 90 days and all time
About 30 requests per run, well inside GoatCounter's limits (4 a second, 500 an hour).

The file is AES-256-GCM encrypted with a key derived from the password (PBKDF2-SHA256), after
gzip. The browser page decrypts it with WebCrypto. GoatCounter's stats hold counts only, no
information about individual visitors.

Prints and writes to $GITHUB_OUTPUT one status: changed or unchanged.
"""
import base64, datetime as dt, gzip, hashlib, json, os, secrets, sys, time, urllib.error, urllib.parse, urllib.request

PBKDF2_ITER = 250_000
RANGES = ('7', '30', '90', 'all')
DIMENSIONS = ('toprefs', 'browsers', 'systems', 'sizes', 'locations', 'campaigns')
CENTRAL = dt.timezone(dt.timedelta(hours=-6))       # close enough for picking "today"; GoatCounter does the real dating
CALLS = {'n': 0}


def out_status(status, note=''):
    print(status + (': ' + note if note else ''))
    gh = os.environ.get('GITHUB_OUTPUT')
    if gh:
        with open(gh, 'a') as f:
            f.write('status=%s\n' % status)


class GoatCounter:
    def __init__(self, code, token, fixture=None):
        self.base = 'https://%s.goatcounter.com/api/v0' % code
        self.token, self.fixture = token, fixture

    def get(self, endpoint, params):
        CALLS['n'] += 1
        if self.fixture is not None:                       # offline testing with recorded answers
            key = endpoint + ('?' + params['range'] if 'range' in params else '')
            if endpoint == '/stats/hits':
                key += '#%d' % len((params.get('exclude_paths') or '').split(',') if params.get('exclude_paths') else [])
            return self.fixture[key]
        query = {k: v for k, v in params.items() if k != 'range'}
        url = self.base + endpoint + '?' + urllib.parse.urlencode(query)
        for attempt in range(6):
            req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + self.token,
                                                       'User-Agent': 'ut-booklist-analytics/2.0'})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    body = r.read()
                time.sleep(0.3)                               # stay under 4 requests a second
                return json.loads(body)
            except urllib.error.HTTPError as e:
                msg = e.read().decode('utf-8', 'replace')[:300]
                if e.code == 429 and attempt < 5:
                    wait = e.headers.get('X-Rate-Limit-Reset') or '2'
                    time.sleep(min(60, max(1, int(float(wait)))) + 1)
                    continue
                if e.code in (401, 403):
                    raise SystemExit('GoatCounter refused the API key (%d) on %s. The key needs the "Read statistics" '
                                     'permission (GoatCounter: Settings > API). %s' % (e.code, endpoint, msg))
                if e.code >= 500 and attempt < 3:
                    time.sleep(5)
                    continue
                raise SystemExit('GoatCounter %s failed (%d): %s' % (endpoint, e.code, msg))
            except urllib.error.URLError as e:
                if attempt < 3:
                    time.sleep(5)
                    continue
                raise SystemExit('Could not reach GoatCounter (%s)' % e.reason)
        raise SystemExit('GoatCounter kept rate-limiting %s' % endpoint)


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def pull(gc, start_day):
    now = dt.datetime.now(dt.timezone.utc)
    end = (now + dt.timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    start = dt.datetime.fromisoformat(start_day + 'T00:00:00+00:00')

    # Every page and event, with visits per day and per hour, 100 at a time.
    hits, seen = [], []
    while True:
        params = {'start': iso(start), 'end': iso(end), 'group': 'day', 'limit': 100}
        if seen:
            params['exclude_paths'] = ','.join(str(i) for i in seen)
        r = gc.get('/stats/hits', params)
        page = r.get('hits') or []
        hits += page
        seen += [h['path_id'] for h in page]
        if not r.get('more') or not page or len(hits) >= 3000:
            break

    days = set()
    for h in hits:
        for s in h.get('stats') or []:
            if s.get('daily'):
                days.add(s['day'])
    last_day = max([s['day'] for h in hits for s in (h.get('stats') or [])] or [now.astimezone(CENTRAL).date().isoformat()])
    first_day = min(days) if days else last_day
    d0 = dt.date.fromisoformat(first_day)
    day_list = [(d0 + dt.timedelta(days=i)).isoformat() for i in range((dt.date.fromisoformat(last_day) - d0).days + 1)]
    di = {d: i for i, d in enumerate(day_list)}

    paths, hours = [], {}
    for h in hits:
        daily = [[di[s['day']], s['daily']] for s in (h.get('stats') or []) if s.get('daily') and s['day'] in di]
        if not daily:
            continue
        ev = 1 if h.get('event') else 0
        paths.append({'p': h.get('path', ''), 't': (h.get('title') or '').strip(), 'e': ev, 'd': daily})
        if not ev:
            for s in h.get('stats') or []:
                if s.get('daily') and s['day'] in di and s.get('hourly'):
                    row = hours.setdefault(di[s['day']], [0] * 24)
                    for k, n in enumerate(s['hourly'][:24]):
                        row[k] += n or 0
    paths.sort(key=lambda x: (-sum(n for _, n in x['d']), x['p']))

    # Where visitors came from and what they used, for each range the page offers.
    today = now.astimezone(CENTRAL).date()
    dims = {}
    for rg in RANGES:
        if rg == 'all':
            rs = start
        else:
            rs = dt.datetime.combine(today - dt.timedelta(days=int(rg) - 1), dt.time(), dt.timezone.utc)
        dims[rg] = {}
        for dim in DIMENSIONS:
            r = gc.get('/stats/' + dim, {'start': iso(rs), 'end': iso(end), 'limit': 50, 'range': rg})
            dims[rg][dim] = [[(x.get('name') or x.get('id') or '').strip() if dim != 'sizes' else x.get('id', ''),
                              x.get('id', '') if dim == 'locations' else (x.get('ref_scheme') or '') if dim == 'toprefs' else '',
                              x.get('count', 0)] for x in (r.get('stats') or []) if x.get('count')]

    return {'v': 2, 'source': 'goatcounter-stats', 'days': day_list, 'paths': paths,
            'hours': sorted([k, v] for k, v in hours.items()), 'dims': dims, 'dims_as_of': today.isoformat()}


def derive(password, salt, iterations=PBKDF2_ITER):
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, iterations, 32)


def encrypt(obj, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    plain = gzip.compress(json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode('utf-8'), mtime=0)
    ct = AESGCM(derive(password, salt)).encrypt(iv, plain, None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {'v': 2, 'alg': 'AES-256-GCM', 'kdf': 'PBKDF2-SHA256', 'iter': PBKDF2_ITER, 'gzip': True,
            'salt': b64(salt), 'iv': b64(iv), 'ct': b64(ct), 'updated': obj['generated']}


def decrypt(env, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    d = lambda k: base64.b64decode(env[k])
    plain = AESGCM(derive(password, d('salt'), env['iter'])).decrypt(d('iv'), d('ct'), None)
    return json.loads(gzip.decompress(plain) if env.get('gzip') else plain)


def main():
    args = sys.argv[1:]
    opt = {}
    for flag in ('--previous', '--fixture'):
        if flag in args:
            i = args.index(flag); opt[flag] = args[i + 1]; del args[i:i + 2]
    out_dir = args[0]
    code = os.environ.get('GOATCOUNTER_CODE', 'utbooklist').strip()
    password = os.environ.get('ANALYTICS_PASSWORD', '')
    if len(password) < 8:
        raise SystemExit('ANALYTICS_PASSWORD must be set and at least 8 characters long')
    token = os.environ.get('GOATCOUNTER_TOKEN', '').strip()      # pasted keys often carry a stray space or line break
    fixture = json.load(open(opt['--fixture'])) if '--fixture' in opt else None
    if not token and fixture is None:
        raise SystemExit('GOATCOUNTER_TOKEN is not set')
    data = pull(GoatCounter(code, token, fixture), os.environ.get('ANALYTICS_START', '2026-08-01').strip() or '2026-08-01')
    data['site'] = code

    pv = sum(n for p in data['paths'] if not p['e'] for _, n in p['d'])
    ev = sum(n for p in data['paths'] if p['e'] for _, n in p['d'])
    summary = '%d page visits and %d events across %d pages/events, %s to %s (%d API calls)' % (
        pv, ev, len(data['paths']), data['days'][0] if data['days'] else '-', data['days'][-1] if data['days'] else '-', CALLS['n'])
    print(summary)
    print('::notice title=Analytics data::' + summary)

    prev_path = opt.get('--previous')
    if prev_path and os.path.exists(prev_path) and os.path.getsize(prev_path) > 0:
        try:
            prev = decrypt(json.load(open(prev_path)), password)
            prev.pop('generated', None)
            if prev == data:
                out_status('unchanged', 'no new visits since the last update'); return
        except Exception as e:      # different password or older format: just replace it
            print('previous file could not be compared (%s); replacing it' % type(e).__name__)
    data['generated'] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, 'analytics.enc.json'), 'w') as f:
        json.dump(encrypt(data, password), f)
    out_status('changed')


if __name__ == '__main__':
    # Report failures as a GitHub annotation so the reason shows on the run's summary page
    # (and through the API) without opening the log. Messages never include the key or password.
    try:
        main()
    except SystemExit as e:
        if e.code not in (None, 0):
            print('::error title=Analytics update failed::%s' % str(e.code).replace('\n', ' ')[:900])
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        print('::error title=Analytics update failed::%s: %s' % (type(e).__name__, str(e).replace('\n', ' ')[:900]))
        sys.exit(1)
