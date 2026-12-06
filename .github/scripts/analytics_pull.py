"""Pull every GoatCounter pageview and event for the site, compact it, lock it with the analytics
password, and write analytics.enc.json for the private analytics page (admin.html).

usage: python3 analytics_pull.py OUT_DIR [--csv EXPORT.csv] [--previous PREVIOUS.enc.json]

env:
  GOATCOUNTER_CODE    site code (default: utbooklist)
  GOATCOUNTER_TOKEN   GoatCounter API key with permission to export   (not needed with --csv)
  ANALYTICS_PASSWORD  password that unlocks admin.html

The file is AES-256-GCM encrypted with a key derived from the password (PBKDF2-SHA256), after
gzip. The browser page decrypts it with WebCrypto. Only aggregate-friendly fields are kept: no IP
addresses exist in GoatCounter exports, and session IDs are replaced with small numbers.

Prints and writes to $GITHUB_OUTPUT one status: changed, unchanged or skipped.
"""
import base64, csv, datetime as dt, gzip, hashlib, io, json, os, secrets, sys, time, urllib.error, urllib.parse, urllib.request

PBKDF2_ITER = 250_000


def out_status(status, note=''):
    print(status + (': ' + note if note else ''))
    gh = os.environ.get('GITHUB_OUTPUT')
    if gh:
        with open(gh, 'a') as f:
            f.write('status=%s\n' % status)


def api(method, url, token, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
                                          'User-Agent': 'ut-booklist-analytics/1.0'})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, r.read()


EXPORT_INFO = {}


def export_csv(code, token):
    base = 'https://%s.goatcounter.com/api/v0' % code
    try:
        status, raw = api('POST', base + '/export', token, {'format': 'csv'})
    except urllib.error.HTTPError as e:
        msg = e.read().decode('utf-8', 'replace')[:300]
        if e.code == 429 or 'hour' in msg.lower() or 'rate' in msg.lower():
            return None, 'GoatCounter allows one export per hour; the next hourly run will pick up new visits'
        if e.code in (401, 403):
            raise SystemExit('GoatCounter refused the API key (%d). Check that GOATCOUNTER_TOKEN is right and allows exports. %s' % (e.code, msg))
        raise SystemExit('GoatCounter export failed (%d): %s' % (e.code, msg))
    ex = json.loads(raw)
    eid = ex['id']
    for _ in range(100):                          # up to ~5 minutes
        if ex.get('error'):
            raise SystemExit('GoatCounter export error: %s' % ex['error'])
        if ex.get('finished_at'):
            break
        time.sleep(3)
        ex = json.loads(api('GET', '%s/export/%s' % (base, eid), token)[1])
    else:
        raise SystemExit('GoatCounter export did not finish in time')
    info = 'export %s: %s rows, %s MB, finished %s' % (eid, ex.get('num_rows'), ex.get('size'), ex.get('finished_at'))
    print(info)
    # The file can lag a moment behind "finished"; GoatCounter answers 202 (or nothing) until it's ready.
    data, status = b'', 0
    for _ in range(20):
        try:
            status, data = api('GET', '%s/export/%s/download' % (base, eid), token)
        except urllib.error.HTTPError as e:
            status, data = e.code, b''
            if e.code not in (202, 404):
                raise SystemExit('GoatCounter download failed (%d): %s' % (e.code, e.read().decode('utf-8', 'replace')[:300]))
        if status == 200 and data.strip():
            break
        time.sleep(3)
    if data[:2] == b'\x1f\x8b':
        data = gzip.decompress(data)
    text = data.decode('utf-8-sig')
    print('download: HTTP %s, %d bytes' % (status, len(text)))
    EXPORT_INFO['text'] = '%s; download HTTP %s, %d bytes' % (info, status, len(text))
    if not text.strip():
        if str(ex.get('num_rows')) == '0':
            return '', None
        raise SystemExit('GoatCounter returned an empty export file (%s; download HTTP %s)' % (info, status))
    return text, None


def short_name(s):
    """'Chrome 131' -> 'Chrome', 'macOS 14.5' -> 'macOS', 'iOS 18.1' -> 'iOS'."""
    s = (s or '').strip()
    if not s:
        return ''
    parts = s.split(' ')
    while len(parts) > 1 and any(ch.isdigit() for ch in parts[-1]):
        parts.pop()
    return ' '.join(parts)


def device(size):
    try:
        w = float((size or '').split(',')[0])
    except ValueError:
        return 0
    if w <= 0:
        return 0
    return 1 if w < 640 else (2 if w < 1100 else 3)       # 1 phone, 2 tablet, 3 desktop, 0 unknown


def ref_name(ref, scheme):
    ref = (ref or '').strip()
    if not ref:
        return ''
    if scheme == 'h' or '://' in ref or '.' in ref.split('/')[0]:
        host = urllib.parse.urlparse(ref if '://' in ref else 'https://' + ref).hostname or ref
        return host[4:] if host.startswith('www.') else host
    return ref[:60]


def compact(text, code):
    rd = csv.reader(io.StringIO(text))
    header = next(rd, None) or ['2,Path']        # an empty export: no visits recorded yet
    version = header[0][:1]
    names = [h.split(',', 1)[1] if i == 0 and ',' in h else h for i, h in enumerate(header)]
    ix = {n.strip().lower(): i for i, n in enumerate(names)}
    col = lambda r, n: r[ix[n]] if n in ix and ix[n] < len(r) else ''
    dicts = {k: [] for k in ('path', 'ref', 'browser', 'system', 'loc')}
    pos = {k: {} for k in dicts}
    sessions, titles, rows = {}, {}, []

    def idx(kind, value):
        if value not in pos[kind]:
            pos[kind][value] = len(dicts[kind]); dicts[kind].append(value)
        return pos[kind][value]

    for r in rd:
        if not r or not any(r):
            continue
        bot = col(r, 'bot').strip()
        if bot not in ('', '0'):
            continue
        when = col(r, 'date').strip()
        try:
            t = int(dt.datetime.fromisoformat(when.replace('Z', '+00:00')).timestamp() // 60)
        except ValueError:
            continue
        path = col(r, 'path')
        ev = 1 if col(r, 'event').strip().lower() in ('true', '1', 't') else 0
        sess = col(r, 'session')
        s = sessions.setdefault(sess, len(sessions)) if sess else -1
        browser = col(r, 'browser') if version != '1' else ''
        rows.append([t, idx('path', path), ev, s, idx('ref', ref_name(col(r, 'referrer'), col(r, 'referrer scheme'))),
                     idx('browser', short_name(browser)), idx('system', short_name(col(r, 'system'))),
                     device(col(r, 'screen size')), idx('loc', col(r, 'location').strip()),
                     1 if col(r, 'firstvisit').strip().lower() in ('true', '1', 't') else 0])
        title = col(r, 'title').strip()
        if title:
            titles[path] = title
    rows.sort(key=lambda x: x[0])
    return {'v': 1, 'site': code, 'tz': 'America/Chicago',
            'cols': ['t_min', 'path', 'event', 'session', 'ref', 'browser', 'system', 'device', 'loc', 'first'],
            'dict': dicts, 'titles': titles, 'rows': rows}


def derive(password, salt):
    return hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, PBKDF2_ITER, 32)


def encrypt(obj, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    salt, iv = secrets.token_bytes(16), secrets.token_bytes(12)
    plain = gzip.compress(json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode('utf-8'), mtime=0)
    ct = AESGCM(derive(password, salt)).encrypt(iv, plain, None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {'v': 1, 'alg': 'AES-256-GCM', 'kdf': 'PBKDF2-SHA256', 'iter': PBKDF2_ITER, 'gzip': True,
            'salt': b64(salt), 'iv': b64(iv), 'ct': b64(ct), 'updated': obj['generated']}


def decrypt(env, password):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    d = lambda k: base64.b64decode(env[k])
    plain = AESGCM(hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), d('salt'), env['iter'], 32)).decrypt(d('iv'), d('ct'), None)
    return json.loads(gzip.decompress(plain) if env.get('gzip') else plain)


def main():
    args = sys.argv[1:]
    opt = {}
    for flag in ('--csv', '--previous'):
        if flag in args:
            i = args.index(flag); opt[flag] = args[i + 1]; del args[i:i + 2]
    out_dir = args[0]
    code = os.environ.get('GOATCOUNTER_CODE', 'utbooklist')
    password = os.environ.get('ANALYTICS_PASSWORD', '')
    if len(password) < 8:
        raise SystemExit('ANALYTICS_PASSWORD must be set and at least 8 characters long')
    if '--csv' in opt:
        text = open(opt['--csv'], encoding='utf-8-sig').read()
    else:
        token = os.environ.get('GOATCOUNTER_TOKEN', '').strip()   # pasted keys often carry a stray space or line break
        if not token:
            raise SystemExit('GOATCOUNTER_TOKEN is not set')
        text, why = export_csv(code, token)
        if text is None:
            out_status('skipped', why); return
    data = compact(text, code)
    summary = 'rows %d, pages/events %d, sessions %d' % (len(data['rows']), len(data['dict']['path']), len({r[3] for r in data['rows']}))
    print(summary)
    print('::notice title=Analytics data::%s; %s' % (summary, EXPORT_INFO.get('text', 'from a local CSV')))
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
