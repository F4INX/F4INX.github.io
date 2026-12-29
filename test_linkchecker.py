#!/usr/bin/env python3
"""Offline unit tests for linkchecker.py.

Covers the cache TTL bands, bot-block detection (Cloudflare/Akamai), the
primp recheck plumbing (with a mocked primp client), the sitemap fallback
for bot-blocked links (with a mocked primp client), and the summary
reporting. No network access required.

Run from the repository root:

    python3 test_linkchecker.py
"""

import gzip
import os
import sys
import types
from datetime import datetime, timedelta

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import linkchecker as lc


def ud(base_url='', url='', result='200 OK', valid=True, warnings=None):
    return types.SimpleNamespace(base_url=base_url, url=url or base_url,
                                 result=result, valid=valid,
                                 warnings=warnings or [])


fails = []


def check(name, cond):
    print(('PASS' if cond else 'FAIL'), name)
    if not cond:
        fails.append(name)


# --- _is_cloudflare_block (unchanged) ---
check('cloudflare 403 is block', lc._is_cloudflare_block(403, {'server': 'Cloudflare'}))
check('cloudflare 503 is block', lc._is_cloudflare_block(503, {'server': 'cloudflare'}))
check('cf-mitigated header is block',
      lc._is_cloudflare_block(403, {'cf-mitigated': 'challenge'}))
check('plain 403 is not', not lc._is_cloudflare_block(403, {'server': 'nginx'}))

# --- _is_akamai_block ---
check('akamai 403 is block', lc._is_akamai_block(403, {'server': 'AkamaiGHost'}))
check('akamai 503 is block', lc._is_akamai_block(503, {'server': 'akamaighost'}))
check('akamai 200 is not', not lc._is_akamai_block(200, {'server': 'AkamaiGHost'}))
check('akamai storage 403 is not (exact match)',
      not lc._is_akamai_block(403, {'server': 'AkamaiNetStorage'}))
check('edgesuite body 403 is block',
      lc._is_akamai_block(403, {'server': 'nginx'},
                          '<HTML>Access Denied ... errors.edgesuite.net/18 ...'))
check('plain 403 without body marker is not',
      not lc._is_akamai_block(403, {'server': 'nginx'}, '<HTML>Forbidden</HTML>'))
check('plain 200 is not', not lc._is_akamai_block(200, {'server': 'nginx'}))

# --- _is_bot_block: main function dispatches to both sub-functions ---
check('bot block returns cloudflare',
      lc._is_bot_block(403, {'server': 'cloudflare'}) == 'cloudflare')
check('bot block returns cloudflare via cf-mitigated',
      lc._is_bot_block(403, {'cf-mitigated': 'challenge'}) == 'cloudflare')
check('bot block returns akamai',
      lc._is_bot_block(403, {'server': 'AkamaiGHost'}) == 'akamai')
check('bot block returns akamai via body',
      lc._is_bot_block(403, {'server': 'nginx'},
                       'errors.edgesuite.net/18') == 'akamai')
check('bot block returns None for 200',
      lc._is_bot_block(200, {'server': 'nginx'}) is None)
check('bot block returns None for plain 403',
      lc._is_bot_block(403, {'server': 'nginx'}) is None)

# --- recheck_urls with a monkeypatched primp client ---
import primp


class FakeResponse:
    def __init__(self, status, headers, text=''):
        self.status_code = status
        self.headers = headers
        self.text = text


class FakeClient:
    instances = 0

    def __init__(self, *args, **kwargs):
        FakeClient.instances += 1
        self.instance_no = FakeClient.instances

    def get(self, url, timeout=30):
        # The first client (Chrome fingerprint) fails on flaky.example,
        # simulating a site that resets Chrome connections; the retry
        # client (Safari fingerprint) answers it.
        if 'flaky.example' in url and self.instance_no == 1:
            raise RuntimeError('stream error')
        if 'cf.example' in url:
            return FakeResponse(403, {'server': 'cloudflare'})
        if 'akamai.example' in url:
            return FakeResponse(403, {'server': 'AkamaiGHost'},
                                'Access Denied errors.edgesuite.net/18')
        if 'boom.example' in url:
            raise RuntimeError('connection reset')
        return FakeResponse(200, {'server': 'nginx'})


real_client = primp.Client
primp.Client = FakeClient
try:
    lines, results, _log = lc.recheck_urls(
        ['https://ok.example/', 'https://cf.example/',
         'https://akamai.example/', 'https://boom.example/'], rate=0)
finally:
    primp.Client = real_client

by_url = {r.url: r for r in results}
check('recheck ok result',
      by_url['https://ok.example/'] == lc.RecheckResult(
          url='https://ok.example/', status=200, ok=True, block=None))
check('recheck cloudflare result',
      by_url['https://cf.example/'] == lc.RecheckResult(
          url='https://cf.example/', status=403, ok=False,
          block='cloudflare'))
check('recheck akamai result',
      by_url['https://akamai.example/'] == lc.RecheckResult(
          url='https://akamai.example/', status=403, ok=False,
          block='akamai'))
check('recheck exception result',
      by_url['https://boom.example/'] == lc.RecheckResult(
          url='https://boom.example/', status=None, ok=False, block=None))
joined = '\n'.join(lines)
check('recheck lines split cloudflare/akamai',
      '🛡️ Cloudflare |     1' in joined and '🛡️ Akamai |     1' in joined)

# --- recheck_urls retries failed requests with a second fingerprint ---
FakeClient.instances = 0
primp.Client = FakeClient
try:
    _, retry_results, _ = lc.recheck_urls(['https://flaky.example/'], rate=0)
finally:
    primp.Client = real_client
check('chrome-failing url succeeds on safari retry',
      retry_results == [lc.RecheckResult(url='https://flaky.example/',
                                         status=200, ok=True, block=None)])
check('retry client was created', FakeClient.instances == 2)
FakeClient.instances = 0
primp.Client = FakeClient
try:
    _, boom_results, _ = lc.recheck_urls(['https://boom.example/'], rate=0)
finally:
    primp.Client = real_client
check('url failing on both fingerprints is an exception',
      boom_results == [lc.RecheckResult(url='https://boom.example/',
                                        status=None, ok=False, block=None)])
check('retry client reused for second failure', FakeClient.instances == 2)

# --- print_summary: separate Cloudflare/Akamai counts ---
out_lines = []


def collect(s=''):
    out_lines.append(s)


recheck_results = [
    lc.RecheckResult(url='https://ok.example/', status=200, ok=True, block=None),
    lc.RecheckResult(url='https://cf.example/', status=403, ok=False,
                     block='cloudflare'),
    lc.RecheckResult(url='https://akamai.example/', status=403, ok=False,
                     block='akamai'),
    lc.RecheckResult(url='https://fail.example/', status=404, ok=False,
                     block=None),
]
lc.print_summary([], [], out=collect, recheck_results=recheck_results)
summary = '\n'.join(out_lines)
check('summary has cloudflare row with count 1',
      '🛡️ Cloudflare blocked        |     1' in summary)
check('summary has akamai row with count 1',
      '🛡️ Akamai blocked             |     1' in summary)
check('summary has recheck errors row with count 1',
      '❌ Recheck errors             |     1' in summary)
check('summary has cloudflare section',
      '### Cloudflare-blocked sites (cached 30-45 days)' in summary)
check('summary has akamai section',
      '### Akamai-blocked sites (cached 30-45 days)' in summary)
check('summary lists akamai url under akamai section',
      '- 🛡️ 403 https://akamai.example/' in summary)

# --- print_summary: cached entries split per kind ---
out_lines2 = []


def collect2(s=''):
    out_lines2.append(s)


cache = {
    'https://cf-old.example/': {'result': '403', 'cloudflare': True,
                                'cached_at': datetime.now().isoformat()},
    'https://akamai-old.example/': {'result': '403', 'akamai': True,
                                    'cached_at': datetime.now().isoformat()},
    'https://sv-old.example/': {'result': '403', 'akamai': True,
                                'sitemap_verified': True,
                                'cached_at': datetime.now().isoformat()},
}
lc.print_summary([], [], out=collect2, cache=cache,
                 cached_urls=set(cache))
summary2 = '\n'.join(out_lines2)
check('cached cloudflare row', '🛡️ Cloudflare (cached)       |     1' in summary2)
check('cached akamai row', '🛡️ Akamai (cached)           |     1' in summary2)
check('cached sitemap row',
      '📄 Sitemap-verified (cached)  |     1' in summary2)
check('cached cloudflare section lists entry',
      '- 🛡️ 403 https://cf-old.example/' in summary2)
check('cached akamai section lists entry',
      '- 🛡️ 403 https://akamai-old.example/' in summary2)
check('cached sitemap section lists entry',
      '- 📄 403 https://sv-old.example/' in summary2)
check('cached sitemap entry not in akamai section',
      summary2.count('https://sv-old.example/') == 1)

# --- print_summary: sitemap-verified fresh results ---
out_lines3 = []


def collect3(s=''):
    out_lines3.append(s)


sv_results = [
    lc.RecheckResult(url='https://blocked.example/a.html', status=403, ok=False,
                     block='akamai', sitemap=True),
    lc.RecheckResult(url='https://blocked.example/missing.html', status=403,
                     ok=False, block='akamai', sitemap=False),
]
lc.print_summary([], [], out=collect3, recheck_results=sv_results)
summary3 = '\n'.join(out_lines3)
check('fresh sitemap row with count 1',
      '📄 Sitemap-verified           |     1' in summary3)
check('fresh sitemap section',
      '### Sitemap-verified bot-blocked links (cached 7-14 days)' in summary3)
check('fresh sitemap section lists verified url',
      '- 📄 403 https://blocked.example/a.html (akamai)' in summary3)
check('unverified block stays in akamai row',
      '🛡️ Akamai blocked             |     1' in summary3)
akamai_section = ''
if '### Akamai-blocked sites (cached 30-45 days)' in summary3:
    akamai_section = summary3.split(
        '### Akamai-blocked sites (cached 30-45 days)')[1].split('###')[0]
check('verified link not in akamai section, unverified is',
      'a.html' not in akamai_section and 'missing.html' in akamai_section)

# --- sitemap helpers ---
locs, is_index = lc._parse_sitemap_locs(
    '<?xml version="1.0"?><urlset><url><loc>https://x.example/a</loc></url>'
    '<url><loc>https://x.example/b</loc></url></urlset>')
check('parse urlset', locs == ['https://x.example/a', 'https://x.example/b']
      and not is_index)
locs, is_index = lc._parse_sitemap_locs(
    '<?xml version="1.0"?><sitemapindex>'
    '<sitemap><loc>https://x.example/s1.xml</loc></sitemap></sitemapindex>')
check('parse index', locs == ['https://x.example/s1.xml'] and is_index)
check('normalize sitemap url',
      lc._normalize_sitemap_url('https://x.example/a/?x=1&amp;y=2')
      == 'https://x.example/a/?x=1&y=2')
check('normalize sitemap url trailing slash',
      lc._normalize_sitemap_url('https://x.example/a/')
      == 'https://x.example/a')

# --- _SitemapFetcher with a mocked primp client ---
class SitemapFakeResponse:
    def __init__(self, content):
        self.status_code = 200
        self.content = content


class SitemapFakeClient:
    calls = []
    pages = {}

    def __init__(self, *args, **kwargs):
        pass

    def get(self, url, timeout=30):
        SitemapFakeClient.calls.append(url)
        content = SitemapFakeClient.pages.get(url)
        if content is None:
            raise RuntimeError('not found')
        return SitemapFakeResponse(content)


gz_xml = gzip.compress(
    b'<urlset><url><loc>https://gz.example/x</loc></url></urlset>')
SitemapFakeClient.pages = {
    'https://gz.example/sitemap.xml': gz_xml,
    'https://fail.example/robots.txt': None,
}
primp.Client = SitemapFakeClient
try:
    fetcher = lc._SitemapFetcher(rate=0)
    check('fetcher gunzips', fetcher.get('https://gz.example/sitemap.xml')
          == '<urlset><url><loc>https://gz.example/x</loc></url></urlset>')
    check('fetcher memoizes',
          fetcher.get('https://gz.example/sitemap.xml')
          == '<urlset><url><loc>https://gz.example/x</loc></url></urlset>'
          and SitemapFakeClient.calls.count('https://gz.example/sitemap.xml') == 1)
    check('fetcher failure returns None',
          fetcher.get('https://fail.example/robots.txt') is None)
finally:
    primp.Client = real_client

# --- verify_blocked_with_sitemaps with a mocked primp client ---
HOST = 'blocked.example'
SitemapFakeClient.calls = []
SitemapFakeClient.pages = {
    f'https://{HOST}/robots.txt': (
        'User-agent: *\n'
        f'Sitemap: https://{HOST}/sitemap_index.xml\n').encode(),
    f'https://{HOST}/sitemap_index.xml': (
        '<?xml version="1.0"?><sitemapindex>'
        f'<sitemap><loc>https://{HOST}/sitemap_a.xml</loc></sitemap>'
        f'<sitemap><loc>https://{HOST}/sitemap_b.xml</loc></sitemap>'
        '</sitemapindex>').encode(),
    f'https://{HOST}/sitemap_a.xml': (
        '<?xml version="1.0"?><urlset>'
        f'<url><loc>https://{HOST}/a.html</loc></url>'
        f'<url><loc>https://{HOST}/b.html</loc></url>'
        '</urlset>').encode(),
    f'https://{HOST}/sitemap_b.xml': (
        '<?xml version="1.0"?><urlset>'
        f'<url><loc>https://{HOST}/c.html</loc></url>'
        '</urlset>').encode(),
}
cfg = lc.load_config(os.path.join(SCRIPT_DIR, 'linkchecker-config.yaml'))


def make_results():
    return [
        lc.RecheckResult(url=f'https://{HOST}/a.html', status=403, ok=False,
                         block='akamai'),
        lc.RecheckResult(url=f'https://{HOST}/c.html', status=403, ok=False,
                         block='cloudflare'),
        lc.RecheckResult(url=f'https://{HOST}/missing.html', status=403,
                         ok=False, block='akamai'),
        lc.RecheckResult(url='https://ok.example/', status=200, ok=True,
                         block=None),
        lc.RecheckResult(url='https://nositemap.example/x', status=403,
                         ok=False, block='cloudflare'),
    ]


primp.Client = SitemapFakeClient
try:
    vcache = {}
    out = lc.verify_blocked_with_sitemaps(make_results(), vcache, cfg, rate=0)
finally:
    primp.Client = real_client
by_url = {r.url: r for r in out}
check('sitemap hit (akamai, first child)',
      by_url[f'https://{HOST}/a.html'].sitemap is True)
check('sitemap hit (cloudflare, second child)',
      by_url[f'https://{HOST}/c.html'].sitemap is True)
check('sitemap miss (not listed)',
      by_url[f'https://{HOST}/missing.html'].sitemap is False)
check('sitemap None for ok link', by_url['https://ok.example/'].sitemap is None)
check('sitemap None for host without sitemap',
      by_url['https://nositemap.example/x'].sitemap is None)
check('sitemap set cached per host',
      vcache.get(f'__sitemaps__{HOST}', {}).get('children')
      == [f'https://{HOST}/sitemap_a.xml', f'https://{HOST}/sitemap_b.xml'])
check('cached sitemap set has success ttl',
      7 * 24 <= vcache[f'__sitemaps__{HOST}']['ttl_hours'] <= 14 * 24)
n_calls_first = len(SitemapFakeClient.calls)

# second cycle: cached sitemap set must skip robots.txt and the index
primp.Client = SitemapFakeClient
try:
    out2 = lc.verify_blocked_with_sitemaps(make_results(), vcache, cfg, rate=0)
finally:
    primp.Client = real_client
calls_second = SitemapFakeClient.calls[n_calls_first:]
check('second cycle reuses cached sitemap set',
      f'https://{HOST}/robots.txt' not in calls_second
      and f'https://{HOST}/sitemap_index.xml' not in calls_second)
check('second cycle still fetches children',
      calls_second.count(f'https://{HOST}/sitemap_a.xml') == 1)
check('second cycle same verdicts',
      {r.url: r for r in out2}
      == {r.url: r for r in out})

# no blocked links -> no fetches at all
SitemapFakeClient.calls = []
primp.Client = SitemapFakeClient
try:
    out3 = lc.verify_blocked_with_sitemaps(
        [lc.RecheckResult(url='https://ok.example/', status=200, ok=True,
                         block=None)],
        {}, cfg, rate=0)
finally:
    primp.Client = real_client
check('no blocked links means no sitemap fetches',
      SitemapFakeClient.calls == [] and out3[0].sitemap is None)

# size budget: an over-cap child sitemap is not parsed
big_child = ('<?xml version="1.0"?><urlset>'
             + ''.join(f'<url><loc>https://{HOST}/u{i}.html</loc></url>'
                       for i in range(500))
             + '</urlset>').encode()
SitemapFakeClient.pages = {
    f'https://{HOST}/robots.txt':
        f'Sitemap: https://{HOST}/big.xml\n'.encode(),
    f'https://{HOST}/big.xml': big_child,
}
real_cap = lc.SITEMAP_MAX_BYTES_PER_SITEMAP
lc.SITEMAP_MAX_BYTES_PER_SITEMAP = 100
primp.Client = SitemapFakeClient
try:
    out4 = lc.verify_blocked_with_sitemaps(
        [lc.RecheckResult(url=f'https://{HOST}/u0.html', status=403, ok=False,
                          block='akamai')], {}, cfg,
        rate=0)
finally:
    primp.Client = real_client
    lc.SITEMAP_MAX_BYTES_PER_SITEMAP = real_cap
check('over-cap child sitemap is skipped (miss, never fails)',
      out4[0].sitemap is False)

# --- TTL bands (regression) ---
cache5 = {}
now = datetime.now()
lc.update_cache(cache5, [ud(f'https://site{i}.com/') for i in range(100)], now)
ttls = [e['ttl_hours'] for e in cache5.values()]
check('success ttls within [7,14] days', all(7 * 24 <= t <= 14 * 24 for t in ttls))
check('bot_cache_ttl_range from config', cfg['bot_cache_ttl_range'] == (30 * 24, 45 * 24))

# --- config: the edn.com link stays checked (recheck, not ignore) ---
ignore_patterns = [p.pattern for p in cfg['ignore']]
recheck_patterns = [p.pattern for p in cfg['recheck']]
check('edn.com stays checked (recheck, not ignore)',
      r'^https://www\.edn\.com$' in recheck_patterns
      and r'^https://www\.edn\.com$' not in ignore_patterns)

# --- rate-limited links (HTTP 429) are cached for 7 days ---
rate_limited_ud = ud(
    'https://github.com/F4INX/F4INX.github.io/blob/master/.github/workflows/link-check.yml',
    result='429 Too Many Requests',
    warnings=[('http-rate-limited', 'Rate limited (Retry-After: None)')])
cache6 = {}
lc.update_cache(cache6, [rate_limited_ud], now)
entry = cache6.get(rate_limited_ud.base_url)
check('rate-limited url is cached', entry is not None)
check('rate-limited entry flagged', bool(entry and entry.get('rate_limited')))
check('rate-limited ttl is 7 days',
      bool(entry) and entry['ttl_hours'] == 7 * 24)
check('rate-limited result stored',
      bool(entry) and entry['result'] == '429 Too Many Requests')

# fresh within the TTL, expired after it
fresh = lc.get_fresh_cached_urls(cache6, ttl_hours=24)
check('rate-limited entry fresh after 1 day',
      rate_limited_ud.base_url in fresh)
cache6[rate_limited_ud.base_url]['cached_at'] = (
    now - timedelta(hours=7 * 24 + 1)).isoformat()
fresh = lc.get_fresh_cached_urls(cache6, ttl_hours=24)
check('rate-limited entry expired after 7 days',
      rate_limited_ud.base_url not in fresh)

# other warnings and errors are still removed from the cache
other_cache = {}
lc.update_cache(other_cache, [
    ud('https://warn.example/', valid=True,
       warnings=[('http-empty-content', 'empty')]),
    ud('https://error.example/', valid=False, result='404 Not Found'),
    rate_limited_ud,
], now)
check('non-rate-limited warning still popped', 'https://warn.example/' not in other_cache)
check('error still popped', 'https://error.example/' not in other_cache)
check('rate-limited kept alongside pops',
      rate_limited_ud.base_url in other_cache)

# config: rate_limit_cache_ttl_hours parsed, overridable, validated
check('rate_limit_cache_ttl_hours from config',
      cfg['rate_limit_cache_ttl_hours'] == 168)
import tempfile
with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as f:
    f.write('rate_limit_cache_ttl_hours: 336\n')
    bad_cfg_path = f.name
try:
    check('rate_limit_cache_ttl_hours override',
          lc.load_config(bad_cfg_path)['rate_limit_cache_ttl_hours'] == 336)
    with open(bad_cfg_path, 'w') as f:
        f.write('rate_limit_cache_ttl_hours: oops\n')
    check('invalid rate_limit_cache_ttl_hours falls back to default',
          lc.load_config(bad_cfg_path)['rate_limit_cache_ttl_hours'] == 168)
finally:
    os.unlink(bad_cfg_path)

# summary: cached rate-limited links get their own row and section
out_lines4 = []


def collect4(s=''):
    out_lines4.append(s)


rl_cache = {
    rate_limited_ud.base_url: {
        'result': '429 Too Many Requests',
        'rate_limited': True,
        'cached_at': datetime.now().isoformat(),
        'ttl_hours': 168,
    },
}
lc.print_summary([], [], out=collect4, cache=rl_cache,
                 cached_urls=set(rl_cache))
summary4 = '\n'.join(out_lines4)
check('summary has rate-limited row with count 1',
      '⏳ Rate-limited (cached)      |     1' in summary4)
check('summary has rate-limited section',
      '### Rate-limited links (from cache, still within TTL)' in summary4)
check('summary lists rate-limited url',
      f'- ⏳ 429 {rate_limited_ud.base_url}' in summary4)

print()
print('FAILURES:', fails if fails else 'none')
sys.exit(1 if fails else 0)
