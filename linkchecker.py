#!/usr/bin/env python3
"""Run LinkChecker via its Python API and produce a formatted summary.

Usage:
    ./linkchecker.py [--ignored ignored-urls.log]
    ./linkchecker.py --ci
    ./linkchecker.py --local-server [--port PORT]
    ./linkchecker.py --no-cache

By default the script auto-detects a running Hugo dev server on
localhost:1313 and checks links against it. If no server is found, it
falls back to checking files in public/. Use --local-server to require
the dev server and exit with an error if it is not running.

External links that were successfully checked are cached in
.linkchecker-cache.json, each with a random TTL drawn from
cache_ttl_range in the config file (7-14 days by default), so that
rechecks are spread over time instead of happening in a burst on every
run. Bot-blocked links get a random TTL from bot_cache_ttl_range
(30-45 days). --cache-ttl only applies to legacy entries that have no
per-entry TTL. Use --no-cache to bypass the cache and check all links.

Bot-blocked links are additionally verified against their host's current
sitemap (robots.txt -> sitemap index -> child sitemaps, fetched with
primp within a size budget). A link listed in its host's sitemap is
verified alive and cached on the success TTL (7-14 days); a link that is
not listed stays bot-blocked (30-45 days) — absence from a sitemap is
ambiguous, so it never fails the check.
"""

import argparse
import gzip
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from dataclasses import asdict, dataclass, field
from html import unescape
from typing import Optional
from urllib.parse import unquote, urlparse

import yaml

from linkcheck import configuration
from linkcheck.cmdline import aggregate_url
from linkcheck.director import check_urls, get_aggregate
from linkcheck.logger import _Logger

# Optional dependencies, imported guarded so the script still runs
# (with reduced functionality) when they are not installed.
try:
    import certifi
except ImportError:
    certifi = None
try:
    import primp
except ImportError:
    primp = None

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_SERVER_PORT = 1313
CACHE_FILE = '.linkchecker-cache.json'
DEFAULT_CACHE_TTL_HOURS = 24
# Prune horizon for the cache. Must exceed the bot-blocked TTL range
# plus the run cadence, so that entries are always refreshed by a
# recheck before they can be pruned.
CACHE_MAX_AGE_DAYS = 60
# Cache TTL ranges in hours, drawn randomly per link at cache time.
DEFAULT_CACHE_TTL_RANGE = (7 * 24, 14 * 24)
DEFAULT_BOT_CACHE_TTL_RANGE = (30 * 24, 45 * 24)
# TTL for rate-limited links (HTTP 429): cached for a fixed period so a
# throttled shared-runner IP does not fail CI on every run. Only the
# main LinkChecker run caches 429s; the primp recheck path does not.
DEFAULT_RATE_LIMIT_CACHE_TTL_HOURS = 7 * 24
# Shorter TTL for 503s seen on the primp recheck path (e.g. web.archive.org
# rate-limiting the runner IP): the limit window resets in hours, not days.
DEFAULT_RATE_LIMIT_RECHECK_TTL_HOURS = 24
# Warning tag the linkchecker package attaches to HTTP 429 responses
# (linkcheck.checker.const.WARN_HTTP_RATE_LIMITED).
RATE_LIMITED_TAG = 'http-rate-limited'
# Sitemap fallback for bot-blocked links: fetch timeout in seconds, and
# size budgets per child sitemap and per host per run (child sitemaps can
# be several MB on large sites).
SITEMAP_FETCH_TIMEOUT = 30
SITEMAP_MAX_BYTES_PER_SITEMAP = 5 * 1024 * 1024
SITEMAP_MAX_BYTES_PER_HOST = 10 * 1024 * 1024
# Reserved cache key prefix for per-host sitemap sets (never a real URL).
SITEMAP_CACHE_PREFIX = '__sitemaps__'
DEFAULT_RECHECK_RATE = 0.5
CONFIG_FILE = 'linkchecker-config.yaml'
# Extra intermediate CA certificates (one PEM file) that some servers
# fail to send in their TLS handshake. When present, they are appended
# to the certifi bundle and the combined bundle is used via
# REQUESTS_CA_BUNDLE/SSL_CERT_FILE so that verification succeeds.
EXTRA_INTERMEDIATES_FILE = os.path.join('certs', 'extra-intermediates.pem')
USER_AGENT = ('f4inx-site-linkchecker/1.0 '
              '(https://f4inx.github.io; hadrien.theveneau@mailo.com)')


def _report_unexpected(e, context):
    """Report an unexpected exception type without killing the run."""
    print(f'Warning: unexpected {type(e).__name__} {context}: {e}',
          file=sys.stderr)


def setup_ca_bundle(base_dir):
    """Point requests/urllib3 at a CA bundle extended with extra intermediates.

    Args:
        base_dir (str): Repo root.

    Returns:
        str or None: the combined bundle path, or None when no extra
        intermediates file exists or setup fails.

    Some hosts (e.g. web.ece.ucsb.edu) send only their leaf certificate
    and omit the intermediate, so verification fails against a standard
    CA bundle. certs/extra-intermediates.pem holds the missing
    intermediates; when it exists, a combined bundle is written next to
    the cache and exported through REQUESTS_CA_BUNDLE and SSL_CERT_FILE.
    """
    path = os.path.join(base_dir, EXTRA_INTERMEDIATES_FILE)
    if not os.path.isfile(path) or certifi is None:
        return
    try:
        with open(certifi.where(), encoding='utf-8') as f:
            bundle = f.read()
        with open(path, encoding='utf-8') as f:
            bundle += '\n' + f.read()
        combined = os.path.join(base_dir, '.ca-bundle.pem')
        with open(combined, 'w', encoding='utf-8') as f:
            f.write(bundle)
        os.environ.setdefault('REQUESTS_CA_BUNDLE', combined)
        os.environ.setdefault('SSL_CERT_FILE', combined)
        print(f'CA bundle: using {combined} '
              f'(certifi + {EXTRA_INTERMEDIATES_FILE})')
        return combined
    except (ImportError, OSError) as e:
        print(f'Warning: could not set up extended CA bundle: {e}',
              file=sys.stderr)
        return None
    except Exception as e:
        _report_unexpected(e, 'while setting up the CA bundle')
        return None


class CollectorLogger(_Logger):
    """Collect url_data objects in a list instead of writing to a file."""

    LoggerName = "collector"
    LoggerArgs = {}

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.rows = []
        # Fetch time per row, parallel to rows (url_data uses __slots__,
        # so the timestamp cannot be attached to it directly).
        self.times = []

    def start_output(self):
        super().start_output()

    def log_url(self, url_data):
        self.rows.append(url_data)
        self.times.append(time.time())

    def end_output(self, **kwargs):
        pass


def probe_server(port=DEFAULT_SERVER_PORT, timeout=2):
    """Check whether a Hugo dev server is reachable on localhost.

    Args:
        port (int): Port to probe.
        timeout (float): HEAD request timeout in seconds.

    Returns:
        str or None: the server URL if reachable, else None.
    """
    url = f'http://localhost:{port}/'
    try:
        req = urllib.request.Request(url, method='HEAD')
        urllib.request.urlopen(req, timeout=timeout)
        return url
    except (urllib.error.URLError, OSError):
        return None
    except Exception as e:
        _report_unexpected(e, f'while probing {url}')
        return None


def _fetch_one_ip(url, timeout):
    """Fetch one public-IP endpoint. Returns the IP string, or None."""
    try:
        return urllib.request.urlopen(
            url, timeout=timeout).read().decode().strip()
    except (urllib.error.URLError, OSError):
        return None
    except Exception as e:
        _report_unexpected(e, f'while fetching {url}')
        return None


def fetch_public_ip(timeout=5):
    """Fetch the runner's public IPv4 and IPv6 addresses.

    Returns a string suitable for display in the summary, with 'none'
    for a family whose lookup failed.
    """
    ipv4 = _fetch_one_ip('https://api.ipify.org', timeout)
    ipv6 = _fetch_one_ip('https://api6.ipify.org', timeout)
    return f'IPv4: {ipv4 or "none"} | IPv6: {ipv6 or "none"}'


@dataclass
class ParserVars:
    """Shared context for the config parsers: the CheckerConfig being
    filled, the raw YAML data, and the config file path for warnings."""
    result: 'CheckerConfig'
    data: dict
    path: Optional[str]


def _parse_float(ctx, key, default):
    """Parse a float config value into result[key]; warn and fall
    back to the default when the config value is invalid."""
    result, data, path = ctx.result, ctx.data, ctx.path
    try:
        result[key] = float(data.get(key, default))
    except (TypeError, ValueError):
        print(f'Warning: invalid {key} in {path}: {data.get(key)!r}, '
              f'using {default}', file=sys.stderr)
        result[key] = default


def _parse_ttl_range(ctx, key, default):
    """Parse a [min, max] TTL range in days into result[key], in
    hours; fall back to the default (hours) when missing/invalid."""
    result, data, path = ctx.result, ctx.data, ctx.path
    value = data.get(key)
    if value is None:
        result[key] = default
        return
    try:
        lo, hi = (float(v) for v in value)
        if lo <= 0 or hi < lo:
            raise ValueError
    except (TypeError, ValueError):
        print(f'Warning: invalid {key} in {path}: {value!r}, '
              f'using {[d / 24 for d in default]} days', file=sys.stderr)
        result[key] = default
        return
    result[key] = (lo * 24, hi * 24)


def _parse_patterns(ctx, section):
    """Compile the regex patterns of one config section into
    result[section]; invalid patterns are skipped with a warning."""
    result, data, path = ctx.result, ctx.data, ctx.path
    patterns = []
    for line in data.get(section, []) or []:
        try:
            patterns.append(re.compile(line))
        except re.error as e:
            print(f'Warning: invalid regex in {path} [{section}]: '
                  f'{line!r}: {e}', file=sys.stderr)
    result[section] = patterns


def load_config(path):
    """Load link checker configuration from a YAML file.

    Returns a CheckerConfig with the pattern lists ('ignore',
    'recheck', 'silent', 'insecure_ssl') and the scalar settings.
    """
    result = CheckerConfig()
    data = {}
    if path and os.path.isfile(path):
        with open(path, encoding='utf-8') as f:
            data = yaml.safe_load(f) or {}

    ctx = ParserVars(result=result, data=data, path=path)
    _parse_float(ctx, 'recheck_rate', DEFAULT_RECHECK_RATE)
    _parse_float(ctx, 'rate_limit_cache_ttl_hours',
                 DEFAULT_RATE_LIMIT_CACHE_TTL_HOURS)
    _parse_float(ctx, 'rate_limit_recheck_ttl_hours',
                 DEFAULT_RATE_LIMIT_RECHECK_TTL_HOURS)
    _parse_ttl_range(ctx, 'cache_ttl_range', DEFAULT_CACHE_TTL_RANGE)
    _parse_ttl_range(ctx, 'bot_cache_ttl_range',
                     DEFAULT_BOT_CACHE_TTL_RANGE)
    _parse_patterns(ctx, 'ignore')
    _parse_patterns(ctx, 'recheck')
    _parse_patterns(ctx, 'silent')
    _parse_patterns(ctx, 'insecure_ssl')
    return result


def update_config(args, config):
    """Apply command-line overrides to the loaded config."""
    if args.recheck_rate is not None:
        config.recheck_rate = args.recheck_rate
    return config


def _externlinks_from_patterns(patterns):
    """Convert compiled regex patterns to LinkChecker externlinks entries."""
    return [
        {'pattern': p, 'negate': False, 'strict': 1}
        for p in patterns
    ]


def run_linkchecker(public_dir, ignore_entries, entry_url=None, base_url=None,
                    ca_bundle=None):
    """Run LinkChecker via its Python API.

    Args:
        public_dir (str): Built site directory.
        ignore_entries (list[dict]): externlinks dicts to skip.
        entry_url (str, optional): Crawl start (server URL or file path).
        base_url (str, optional): When given, switches to server mode.
        ca_bundle (str, optional): PEM file for TLS verification.

    Returns:
        CheckRun: .rows are the url_data objects, .times the parallel
        fetch-timestamp list.

    Uses a custom CollectorLogger that collects url_data objects directly,
    eliminating the need for CSV files and text output parsing.

    entry_url is the URL to start crawling from. In file mode this is a
    file:// path; in server mode it is an http://localhost:PORT/ URL.
    ca_bundle, when given, is a PEM file used for TLS verification
    (see setup_ca_bundle).
    """
    config = configuration.Configuration()
    config.sanitize()
    if ca_bundle:
        config['sslverify'] = ca_bundle

    config.logger_add(CollectorLogger)
    config['logger'] = config.logger_new('collector')
    config['checkextern'] = True
    config['verbose'] = True
    config['warnings'] = False
    config['status'] = False
    config['useragent'] = USER_AGENT
    config['maxrequestspersecond'] = 5
    config['externlinks'] = ignore_entries
    if not base_url:
        config['localwebroot'] = 'file://' + public_dir.replace(' ', '%20') + '/'

    aggregate = get_aggregate(config)
    aggregate_url(aggregate, entry_url or (public_dir + '/'))
    check_urls(aggregate)

    return CheckRun(rows=config['logger'].rows,
                     times=config['logger'].times)


def _is_error(ud):
    """Check if a url_data object indicates an error."""
    return not ud.valid and ud.result != 'filtered'


def _is_warning(ud):
    """Check if a url_data object has a real warning (not a redirect)."""
    return bool(ud.warnings) and all(
        'Redirected' not in w[1] for w in ud.warnings
    )


def _is_rate_limited(ud):
    """Check if a url_data object was rate limited (HTTP 429)."""
    return any(w[0] == RATE_LIMITED_TAG for w in ud.warnings or [])


def _is_ignored(ud):
    """Check if a url_data object was ignored (mailto, tel, etc.)."""
    return any(w[0] == 'ignored' for w in ud.warnings) if ud.warnings else False


def count_status(rows, cached_urls=None, cache=None, recovered=None):
    """Count result categories over the LinkChecker rows.

    Args:
        rows (list[UrlData]): url_data objects from run_linkchecker.
        cached_urls (set[str], optional): URLs skipped via the cache.
        cache (dict, optional): Full cache dict (for cached-redirect detection).
        recovered (set[str], optional): Error URLs cleared by the primp recheck.

    Returns:
        dict: stats with keys total, ok, redirects, filtered, ignored,
        warnings, errors, cached, cached_redirects.

    Cached URLs appear as 'filtered' in the results (they were added to the
    ignore list). The cached_urls set lets us separate them from links
    filtered by the ignore patterns file. Cached URLs that have a
    final_url in the cache are counted separately as cached redirects.
    URLs in the `recovered` set (error URLs cleared by the primp
    recheck) are not counted as errors.
    """
    recovered = recovered or set()
    total = len(rows)

    errors = sum(1 for r in rows
                 if _is_error(r) and r.base_url not in recovered)
    redirects = sum(1 for r in rows
                    if any('Redirected' in w[1] for w in r.warnings))
    warnings = sum(1 for r in rows if _is_warning(r))
    ignored = sum(1 for r in rows if _is_ignored(r))

    cached_urls = cached_urls or set()
    cached = 0
    cached_redirects = 0
    filtered = 0
    for r in rows:
        if r.result == 'filtered':
            if r.url in cached_urls or r.base_url in cached_urls:
                cached += 1
                if cache:
                    key = r.base_url if r.base_url in cache else r.url
                    if key in cache and isinstance(cache[key], CacheEntry) \
                            and cache[key].final_url is not None:
                        cached_redirects += 1
            else:
                filtered += 1

    ok = total - errors - redirects - ignored - filtered - cached

    return {
        'total': total, 'ok': ok, 'redirects': redirects,
        'filtered': filtered, 'ignored': ignored,
        'warnings': warnings, 'errors': errors, 'cached': cached,
        'cached_redirects': cached_redirects,
    }


def extract_errors(rows, recovered=None):
    """Extract error URLs from url_data objects as formatted strings.

    Args:
        rows (list[UrlData]): url_data objects.
        recovered (set[str], optional): Error URLs cleared by the primp recheck (excluded).

    Returns:
        list[str]: 'URL: ...' strings with the result.
    """
    recovered = recovered or set()
    errors = []
    for r in rows:
        if _is_error(r) and r.base_url not in recovered:
            url = r.base_url
            real = r.url
            result = r.result
            if real and real != url:
                errors.append(f'URL: {url}\n  Real URL: {real}\n  {result}')
            else:
                errors.append(f'URL: {url}\n  {result}')
    return errors


def extract_warnings(rows):
    """Extract warning URLs from url_data objects (excluding redirects).

    Returns:
        list[str]: 'URL: ...' strings with the warning messages.
    """
    warnings = []
    for r in rows:
        if _is_warning(r):
            url = r.base_url
            ws = '\n'.join(w[1] for w in r.warnings)
            if url:
                warnings.append(f'URL: {url}\n  {ws}')
    return warnings


def normalize_url(url):
    """Normalize a URL for comparison by percent-decoding it.

    LinkChecker sometimes percent-encodes characters like ':' in paths,
    causing false-positive redirects (e.g. File: vs File%3A). Decoding
    both sides before comparing eliminates these.
    """
    return unquote(url)


def renormalize_cache(cache):
    """Fix existing cache entries affected by false-positive redirects.

    Removes 'final_url' from entries where the normalized base URL and
    final URL are identical (i.e., the only difference was percent-encoding).
    This is a one-time migration step for caches written before the
    normalization fix.
    """
    for url, entry in cache.items():
        if isinstance(entry, CacheEntry) and entry.final_url \
                and normalize_url(url) == normalize_url(entry.final_url):
            entry.final_url = None
    return cache


def extract_redirects(rows):
    """Return (original_url, final_url) pairs from url_data objects with redirects.

    Redirects where the normalized URLs are identical (i.e., the only
    difference is percent-encoding) are skipped as false positives.
    """
    redirects = []
    for r in rows:
        if any('Redirected' in w[1] for w in r.warnings):
            url = r.base_url
            real = r.url
            if url and real and url != real:
                if normalize_url(url) == normalize_url(real):
                    continue
                redirects.append((url, real))
    return redirects


def extract_ignored_urls(rows, silent_patterns, cached_urls=None):
    """Return ignored/filtered URLs, minus silent-ignore patterns and
    cached URLs.

    Returns:
        list[str]: sorted URL strings.

    Cached URLs (skipped via the cache) are excluded — they are not
    manually ignored and don't need checking.
    """
    cached_urls = cached_urls or set()
    urls = set()
    for r in rows:
        if _is_ignored(r) or r.result == 'filtered':
            url = r.url
            if url and url not in cached_urls and r.base_url not in cached_urls:
                if not any(p.search(url) for p in silent_patterns):
                    urls.add(url)
    return sorted(urls)


def is_external_url(url):
    """Check if a URL is an external link (http/https, not localhost)."""
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        return False
    if parsed.hostname in ('localhost', '127.0.0.1', '::1'):
        return False
    return True


def load_cache(path):
    """Load the external-link cache from a JSON file.

    Returns:
        dict[str, CacheEntry | SitemapSetEntry]: the cache, or an empty
        dict when missing or unreadable.
    """
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return {
            k: (SitemapSetEntry(**v)
                if k.startswith(SITEMAP_CACHE_PREFIX) else CacheEntry(**v))
            for k, v in data.items()
        }
    except (json.JSONDecodeError, OSError) as e:
        print(f'Warning: could not read cache {path}: {e}', file=sys.stderr)
        return {}


def save_cache(path, cache):
    """Write the cache to disk as JSON."""
    try:
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({k: asdict(v) for k, v in cache.items()}, f,
                      indent=2, sort_keys=True)
    except OSError as e:
        print(f'Warning: could not write cache {path}: {e}', file=sys.stderr)


def get_fresh_cached_urls(cache, ttl_hours):
    """Return the set of URLs whose cache entry is still within the TTL.

    Only OK results and rate-limited results are stored in the cache, so
    every fresh entry is a link that was reachable (or merely throttled)
    last time and can be skipped. Cloudflare-blocked entries carry their
    own longer ttl_hours so they are skipped for a month instead of the
    default TTL.
    """
    now = datetime.now()
    fresh = set()
    for url, entry in cache.items():
        try:
            cached_at = datetime.fromisoformat(entry.cached_at)
        except (ValueError, TypeError):
            continue
        cutoff = now - timedelta(hours=entry.ttl_hours or ttl_hours)
        if cached_at > cutoff:
            fresh.add(url)
    return fresh


def update_cache(cache, rows, now, ttl_range=DEFAULT_CACHE_TTL_RANGE,
                 rate_limit_ttl_hours=DEFAULT_RATE_LIMIT_CACHE_TTL_HOURS):
    """Update cache with results for external URLs that were actually checked.

    Uses base_url (the URL as it appears in the HTML) as the cache key,
    so that redirecting links are cached by their original URL — the one
    LinkChecker will encounter on the next run.

    OK results are stored with a random TTL drawn from ttl_range (in
    hours), so that rechecks are spread over time. Rate-limited results
    (HTTP 429) are stored with the fixed rate_limit_ttl_hours, so a
    throttled host does not fail CI on every run. Other error/warning
    entries are removed so they will be rechecked on the next run. When
    a URL was redirected, the final URL is stored as 'final_url' so the
    redirect can be displayed even on cached runs.
    """
    for ud in rows:
        url = ud.base_url
        if not url or not is_external_url(url):
            continue
        if ud.result in ('filtered', 'ignored'):
            continue
        if _is_rate_limited(ud):
            cache[url] = CacheEntry(
                result=ud.result,
                cached_at=now.isoformat(),
                ttl_hours=rate_limit_ttl_hours,
                rate_limited=True,
            )
        elif _is_error(ud) or _is_warning(ud):
            cache.pop(url, None)
        else:
            real = ud.url
            cache[url] = CacheEntry(
                result=ud.result,
                cached_at=now.isoformat(),
                ttl_hours=random.uniform(*ttl_range),
                final_url=(real if real and real != url
                           and normalize_url(url) != normalize_url(real)
                           else None),
            )
    return cache


def prune_cache(cache, max_age_days=CACHE_MAX_AGE_DAYS):
    """Remove entries older than max_age_days.

    Returns:
        dict: the pruned cache."""
    cutoff = datetime.now() - timedelta(days=max_age_days)
    pruned = {}
    for url, entry in cache.items():
        try:
            cached_at = datetime.fromisoformat(entry.cached_at)
        except (ValueError, TypeError):
            continue
        if cached_at > cutoff:
            pruned[url] = entry
    return pruned


def build_cache_entries(urls):
    """Build externlinks dicts matching each URL exactly.

    Returns:
        list[dict]: externlinks dicts."""
    return [
        {'pattern': re.compile(f'^{re.escape(url)}$'), 'negate': False, 'strict': 1}
        for url in sorted(urls)
    ]


def _is_cloudflare_block(status, headers):
    """Detect a Cloudflare bot-protection block from response headers.

    Returns True when the response carries a cf-mitigated header, or when
    the server is Cloudflare and the status is 403/503.
    """
    if 'cf-mitigated' in headers:
        return True
    server = headers.get('server', '').lower()
    if server == 'cloudflare' and status in (403, 503):
        return True
    return False


def _is_akamai_block(status, headers, body=''):
    """Detect an Akamai Bot Manager denial from a response.

    Returns True when the server is AkamaiGHost and the status is 403/503
    (e.g. analog.com article pages), or when the body is the classic
    errors.edgesuite.net "Access Denied" page. The server is matched
    exactly so that genuine 403s from AkamaiNetStorage (stored files) are
    not misclassified as bot blocks.
    """
    if status not in (403, 503):
        return False
    if headers.get('server', '').lower() == 'akamaighost':
        return True
    return 'errors.edgesuite.net' in body


def _is_bot_block(status, headers, body=''):
    """Detect a bot-protection block from a response.

    Calls both sub-detectors and returns which one matched: 'cloudflare',
    'akamai', or None when the response is not a bot-protection block.
    """
    if _is_cloudflare_block(status, headers):
        return 'cloudflare'
    if _is_akamai_block(status, headers, body):
        return 'akamai'
    return None


def _server_retry_delay(headers, default=2.0, cap=30.0):
    """Extract a server-provided retry delay in seconds from response headers.

    Honors Retry-After (delta-seconds) and the Wayback Machine's
    refresh header ('2' or '2; url=...'). A 50% margin is added to the
    server-proposed delay to account for timer inaccuracy. Returns
    default when absent.
    """
    delay = None
    ra = headers.get('retry-after') or headers.get('Retry-After')
    if ra:
        try:
            delay = float(ra)
        except ValueError:
            pass
    if delay is None:
        rf = headers.get('refresh') or headers.get('Refresh')
        if rf:
            try:
                delay = float(rf.split(';')[0].strip())
            except ValueError:
                pass
    if delay is None:
        delay = default
    return min(delay * 1.5, cap)


@dataclass(frozen=True)
class RecheckResult:
    """Outcome of one primp recheck. sitemap is None until
    verify_blocked_with_sitemaps fills it in for bot-blocked links.

    Dataclasses are used instead of NamedTuples for these records (see
    link-checker-setup.md): attribute access reads better at the many
    consumption sites than positional unpacking.
    """
    url: str
    status: Optional[int]
    ok: bool
    block: Optional[str]
    sitemap: Optional[bool] = None


@dataclass(frozen=True)
class RecheckLogEntry:
    """One timestamped recheck log line: a per-attempt entry has
    attempt set and ok/block None; the final verdict entry has them
    filled in and attempt None."""
    ts: str
    url: str
    status: Optional[int]
    ok: Optional[bool]
    block: Optional[str]
    headers: Optional[dict] = None
    attempt: Optional[int] = None


class LazyClient:
    """Lazily create a primp.Client with the given impersonation
    settings on first use, then reuse it."""
    def __init__(self, **client_kwargs):
        self._client_kwargs = client_kwargs
        self._client = None

    def get(self):
        """Return the underlying primp.Client, building it on first call.

        Returns:
            primp.Client: the built client."""
        if self._client is None:
            self._client = primp.Client(**self._client_kwargs)
        return self._client

    def fetch(self, url, timeout=30):
        """GET url through the lazily built client.

        Args:
            url (str): URL to fetch.
            timeout (float): Timeout in seconds.

        Returns:
            The primp response object."""
        return self.get().get(url, timeout=timeout)


def _fetch_with_retry(url, primary_client, retry_client, log):
    """GET url with the primary client, falling back to the Safari retry
    client when the primary raises (some sites, e.g. edn.com, reset
    connections for the Chrome fingerprint), and retry 503s up to 3 times
    with the server-provided delay (Retry-After or Wayback's refresh
    header; snapshots still being fetched answer 503 and succeed shortly
    after). Logs every attempt. Returns the final response, or None when
    all attempts failed.
    """
    response = None
    for attempt in range(3):
        # Both clients are LazyClient: .get() builds the underlying
        # primp client on first use, so the Safari fallback client is
        # only created when the primary actually fails.
        for client in (primary_client, retry_client):
            try:
                response = client.fetch(url, timeout=30)
                break
            except (OSError, ValueError):
                response = None
            except Exception as e:
                _report_unexpected(e, f'while rechecking {url}')
                response = None
        # Log every attempt, not just the final one.
        if response is None:
            log.append(RecheckLogEntry(
                ts=datetime.now().isoformat(),
                url=url,
                status=None,
                ok=False,
                block=None,
                headers=None,
                attempt=attempt + 1
            ))
            break
        log.append(RecheckLogEntry(
            ts=datetime.now().isoformat(),
            url=url,
            status=response.status_code,
            ok=None,
            block=None,
            headers=dict(response.headers),
            attempt=attempt + 1
        ))
        if response.status_code != 503 or attempt == 2:
            break
        time.sleep(_server_retry_delay(response.headers))
    return response


def _recheck_one(url, primary_client, retry_client, log):
    """Recheck a single URL. Returns a RecheckResult dataclass
    (sitemap is None here; it is filled in by
    verify_blocked_with_sitemaps) and appends the final verdict to log.
    """
    response = _fetch_with_retry(url, primary_client, retry_client, log)
    if response is None:
        result = RecheckResult(url=url, status=None, ok=False, block=None)
    else:
        status = response.status_code
        block = _is_bot_block(status, dict(response.headers), response.text)
        result = RecheckResult(
            url=url,
            status=status,
            ok=200 <= status < 400,
            block=block
        )
    log.append(RecheckLogEntry(
        ts=datetime.now().isoformat(),
        url=result.url,
        status=result.status,
        ok=result.ok,
        block=result.block,
        headers=(dict(response.headers) if response else None)
    ))
    return result


def recheck_urls(urls, rate=DEFAULT_RECHECK_RATE, insecure_ssl=()):
    """Recheck URLs using primp with browser impersonation.

    Args:
        urls (list[str]): URLs to recheck.
        rate (float): Requests per second (0 for no limit).
        insecure_ssl (list[re.Pattern]): Regex patterns rechecked with TLS verification off.

    Returns:
        tuple[list[str], list[RecheckResult], list[RecheckLogEntry]]:
        summary lines, results, log.

    Requests are paced at `rate` per second to avoid tripping bot
    protection. Requests that fail with the Chrome fingerprint are
    retried once with a Safari fingerprint (some sites, e.g. edn.com,
    reset connections for Chrome but answer Safari). Returns (lines,
    results, log) where lines is a list of strings
    for the summary, results is a list of RecheckResult dataclasses,
    and log holds RecheckLogEntry entries (one per fetch attempt plus
    one final verdict per URL). ok is True for
    2xx/3xx status codes. block is
    the kind of bot-protection block detected ('cloudflare' or 'akamai'),
    or None. sitemap is None here; it is filled in by
    verify_blocked_with_sitemaps for blocked links.
    """
    lines = []

    if primp is None:
        lines.append('### Rechecked links (primp)')
        lines.append('')
        lines.append('primp not available — skipped.')
        lines.append('')
        return lines, [], []

    results = []
    log = []
    ok_count = 0
    fail_count = 0
    cloudflare_count = 0
    akamai_count = 0

    client = LazyClient(impersonate="chrome", follow_redirects=True)
    # URLs matching the insecure_ssl patterns have a broken TLS chain
    # (e.g. expired certificate) but are otherwise alive; recheck them
    # with certificate verification disabled.
    insecure_client = LazyClient(impersonate="chrome",
                                  follow_redirects=True, verify=False)
    # Some sites reset connections for the Chrome fingerprint (e.g.
    # edn.com); requests that fail are retried once with a Safari
    # fingerprint before giving up. The client is created lazily and
    # reused across URLs.
    retry_client = LazyClient(impersonate="safari", follow_redirects=True)

    delay = 1.0 / rate if rate > 0 else 0.0

    for i, url in enumerate(sorted(urls)):
        if i and delay:
            time.sleep(delay)
        use_client = client
        if any(p.search(url) for p in insecure_ssl):
            use_client = insecure_client
        try:
            result = _recheck_one(url, use_client, retry_client, log)
        except Exception as e:
            _report_unexpected(e, f'while rechecking {url}')
            result = RecheckResult(url=url, status=None, ok=False, block=None)
            log.append(RecheckLogEntry(
                ts=datetime.now().isoformat(),
                url=url,
                status=None,
                ok=False,
                block=None,
                headers=None
            ))
        results.append(result)
        if result.block == 'cloudflare':
            cloudflare_count += 1
        elif result.block == 'akamai':
            akamai_count += 1
        elif result.ok:
            ok_count += 1
        else:
            fail_count += 1

    lines.append('### Rechecked links (primp, browser impersonation)')
    lines.append('')
    lines.append('| Status | Count |')
    lines.append('|--------|-------|')
    lines.append(f'| ✅ OK   | {ok_count:>5} |')
    lines.append(f'| ❌ Fail | {fail_count:>5} |')
    if cloudflare_count:
        lines.append(f'| 🛡️ Cloudflare | {cloudflare_count:>5} |')
    if akamai_count:
        lines.append(f'| 🛡️ Akamai | {akamai_count:>5} |')
    lines.append('')

    for r in results:
        if r.block:
            lines.append(f'- 🛡️ {r.status} {r.url}')
        elif r.ok:
            lines.append(f'- ✅ {r.status} {r.url}')
        elif r.status in (429, 503):
            lines.append(f'- ⏳ {r.status} {r.url} (cached as rate-limited)')
        elif r.status is not None:
            lines.append(f'- ❌ {r.status} {r.url}')
        else:
            lines.append(f'- ❌ (exception) {r.url}')

    lines.append('')
    return lines, results, log


class _SitemapFetcher:
    """Fetch sitemap documents via primp, paced like the recheck."""

    def __init__(self, rate):
        self.client = primp.Client(impersonate="chrome",
                                  follow_redirects=True)
        self.delay = 1.0 / rate if rate > 0 else 0.0
        self.count = 0
        self.memo = {}

    def get(self, url):
        """Paced GET with in-run memoization.

        Returns:
            str or None: the decoded text (gunzipped when needed), or None on failure."""
        if url in self.memo:
            return self.memo[url]
        if self.count and self.delay:
            time.sleep(self.delay)
        self.count += 1
        text = None
        try:
            response = self.client.get(url, timeout=SITEMAP_FETCH_TIMEOUT)
            body = response.content
            if body[:2] == b'\x1f\x8b':
                body = gzip.decompress(body)
            text = body.decode('utf-8', 'replace')
        except (OSError, ValueError):
            text = None
        except Exception as e:
            _report_unexpected(e, f'while fetching sitemap {url}')
            text = None
        self.memo[url] = text
        return text


def _sitemap_cache_key(host):
    """Reserved cache key for a host's sitemap set (never a real URL)."""
    return f'{SITEMAP_CACHE_PREFIX}{host}'


def _normalize_sitemap_url(url):
    """Normalize a URL for sitemap membership comparison: XML entities
    unescaped, percent-decoded, no trailing slash."""
    return normalize_url(unescape(url)).strip().rstrip('/')


def _parse_sitemap_locs(xml_text):
    """Parse a sitemap XML document.

    Returns:
        tuple[list[str], bool]: (loc values, is_index); is_index is True
        for a <sitemapindex> document."""
    is_index = '<sitemapindex' in xml_text
    locs = re.findall(r'<loc>([^<]+)</loc>', xml_text)
    return locs, is_index


def _resolve_sitemap_set(fetcher, host):
    """Resolve a host's sitemap set: robots.txt -> declared sitemaps ->
    child sitemaps (when the declared sitemap is an index).

    Args:
        fetcher (_SitemapFetcher): Fetcher to use.
        host (str): Hostname to resolve.

    Returns:
        list[str] or None: sitemap URLs to fetch, or None when the host
        declares no reachable sitemap.
    """
    robots = fetcher.get(f'https://{host}/robots.txt')
    if robots is None:
        return None
    declared = []
    for line in robots.splitlines():
        if line.lower().startswith('sitemap:'):
            value = line.split(':', 1)[1].strip()
            if value:
                declared.append(value)
    if not declared:
        return None
    sitemaps = []
    for url in declared:
        text = fetcher.get(url)
        if text is None:
            continue
        locs, is_index = _parse_sitemap_locs(text)
        if is_index:
            sitemaps.extend(locs)
        else:
            sitemaps.append(url)
    return sitemaps or None


def _collect_listed_urls(fetcher, sitemap_urls, wanted):
    """Fetch sitemaps until all wanted URLs are found or the size budget
    runs out. Returns the set of listed URLs (normalized)."""
    listed = set()
    remaining = {_normalize_sitemap_url(u) for u in wanted}
    queue = list(sitemap_urls)
    budget = SITEMAP_MAX_BYTES_PER_HOST
    while queue and remaining and budget > 0:
        url = queue.pop(0)
        text = fetcher.get(url)
        if text is None:
            continue
        budget -= len(text)
        locs, is_index = _parse_sitemap_locs(text)
        if is_index:
            queue.extend(locs)
            continue
        if len(text) > SITEMAP_MAX_BYTES_PER_SITEMAP:
            continue
        listed.update(_normalize_sitemap_url(loc) for loc in locs)
        remaining = {u for u in remaining if u not in listed}
    return listed


def verify_blocked_with_sitemaps(recheck_results, cache, config,
                                 rate=DEFAULT_RECHECK_RATE):
    """Verify bot-blocked links against their host's current sitemap.

    Args:
        recheck_results (list[RecheckResult]): Recheck results.
        cache (dict): Cache dict, mutated with per-host SitemapSetEntry values.
        config (CheckerConfig): TTL bands.
        rate (float): Sitemap fetch rate in requests per second.

    Returns:
        list[RecheckResult]: new results with the sitemap field filled in
        for blocked links.

    For each host with bot-blocked URLs, the sitemap set is resolved
    (robots.txt -> sitemap index -> child sitemaps) and cached per host
    under a reserved key with the success TTL, so the robots.txt and
    index fetches are not repeated on every cycle. Child sitemaps are
    fetched within a size budget and each blocked URL is checked for
    membership: a hit means the site itself lists the link right now.

    Takes recheck results as RecheckResult dataclasses
    and returns new ones where sitemap is True (listed in the host's
    current sitemap), False (checked, not listed), or None (no sitemap
    check) for blocked links.
    """
    blocked_by_host = {}
    for r in recheck_results:
        if r.block:
            host = urlparse(r.url).hostname
            if host:
                blocked_by_host.setdefault(host, []).append(r.url)
    if not blocked_by_host or primp is None:
        return list(recheck_results)
    fetcher = _SitemapFetcher(rate)

    now = datetime.now()
    verified = set()
    checked = set()

    for host, urls in sorted(blocked_by_host.items()):
        sitemaps = None
        entry = cache.get(_sitemap_cache_key(host))
        if entry:
            try:
                cached_at = datetime.fromisoformat(entry.cached_at)
                ttl = entry.ttl_hours or config.cache_ttl_range[0]
                if cached_at > now - timedelta(hours=ttl):
                    sitemaps = entry.children
            except (ValueError, TypeError, AttributeError):
                sitemaps = None
        if sitemaps is None:
            sitemaps = _resolve_sitemap_set(fetcher, host)
            if sitemaps:
                cache[_sitemap_cache_key(host)] = SitemapSetEntry(
                    children=sitemaps,
                    cached_at=now.isoformat(),
                    ttl_hours=random.uniform(*config.cache_ttl_range),
                )
        if not sitemaps:
            continue
        listed = _collect_listed_urls(fetcher, sitemaps, urls)
        for u in urls:
            checked.add(u)
            if _normalize_sitemap_url(u) in listed:
                verified.add(u)

    results = []
    for r in recheck_results:
        if r.block and r.url in verified:
            sitemap = True
        elif r.block and r.url in checked:
            sitemap = False
        else:
            sitemap = None
        results.append(RecheckResult(
            url=r.url,
            status=r.status,
            ok=r.ok,
            block=r.block,
            sitemap=sitemap
        ))
    return results


FAILURE_LOG_FILE = 'linkchecker-failures.log'


def write_failure_report(rows, path, timeout=20):
    """Write a diagnostics report for failing URLs to path.

    Args:
        rows (list[UrlData]): url_data objects.
        path (str): Report file path.
        timeout (float): Per-URL diagnostic GET timeout in seconds.

    Returns:
        int: number of failing URLs written.

    For each error, records the LinkChecker result and warnings plus a
    fresh diagnostic GET (status line, response headers, body snippet)
    made with this script's user agent, so failures can be diagnosed
    from the CI artifact.
    """
    failures = [r for r in rows if _is_error(r) and getattr(r, 'base_url', None)]
    with open(path, 'w', encoding='utf-8') as f:
        f.write(f'Failure diagnostics generated {datetime.now().isoformat()}\n')
        f.write(f'User-Agent: {USER_AGENT}\n\n')
        if not failures:
            f.write('No failing URLs.\n')
            return 0
        for r in failures:
            f.write('=' * 70 + '\n')
            f.write(f'URL: {r.base_url}\n')
            f.write(f'Result: {r.result}\n')
            for w in (r.warnings or []):
                f.write(f'Warning: {w[0]}: {w[1]}\n')
            try:
                req = urllib.request.Request(
                    r.base_url, headers={'User-Agent': USER_AGENT})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    f.write(f'Diagnostic GET status: {resp.status} {resp.reason}\n')
                    for k, v in resp.headers.items():
                        f.write(f'  {k}: {v}\n')
                    body = resp.read(2000).decode('utf-8', 'replace')
                    f.write('Body snippet:\n' + body + '\n')
            except urllib.error.HTTPError as e:
                f.write(f'Diagnostic GET status: {e.code} {e.reason}\n')
                for k, v in (e.headers or {}).items():
                    f.write(f'  {k}: {v}\n')
                f.write('Body snippet:\n'
                        + e.read(2000).decode('utf-8', 'replace') + '\n')
            except Exception as e:
                f.write(f'Diagnostic GET failed: {type(e).__name__}: {e}\n')
            f.write('\n')
    return len(failures)


CHECK_LOG_FILE = 'linkchecker-report.log'


def write_check_report(rows, path, times=None, recheck_log=None):
    """Write a full check report to path: every URL with its fetch timestamp.

    Args:
        rows (list[UrlData]): url_data objects.
        path (str): Report file path.
        times (list[float], optional): Parallel timestamp list from run_linkchecker.
        recheck_log (list[RecheckLogEntry], optional): Recheck log from recheck_urls.

    Returns:
        int: number of rows written.

    Includes successful, redirected, filtered and failed URLs, plus the
    primp rechecks with their own timestamps. Uploaded as a CI artifact.
    """
    with open(path, 'w', encoding='utf-8') as f:
        f.write(f'Link check report generated {datetime.now().isoformat()}\n')
        f.write(f'User-Agent: {USER_AGENT}\n\n')
        f.write('## LinkChecker results\n\n')
        for i, r in enumerate(rows):
            ts = times[i] if times and i < len(times) else None
            ts_str = (datetime.fromtimestamp(ts).isoformat()
                      if ts else 'unknown')
            f.write(f'{ts_str}  {r.base_url}  ->  {r.result}\n')
            for w in (r.warnings or []):
                f.write(f'    warning: {w[0]}: {w[1]}\n')
        if recheck_log:
            f.write('\n## Primps rechecks\n\n')
            for entry in recheck_log:
                verdict = ('ok' if entry.ok else
                           ('blocked:' + entry.block if entry.block
                            else 'error'))
                suffix = (f' [attempt {entry.attempt}]' if entry.attempt
                          else '')
                f.write(f'{entry.ts}  {entry.url}  ->  {entry.status} '
                        f'({verdict}){suffix}\n')
                for k, v in (entry.headers or {}).items():
                    f.write(f'    {k}: {v}\n')
    return len(rows)


@dataclass
class SummaryData:
    """Everything computed from a run before rendering the summary."""
    stats: dict
    recovered: set
    recheck_results: list
    recheck_ok: int = 0
    recheck_fail: int = 0
    recheck_rate_limited: int = 0
    recheck_cloudflare: int = 0
    recheck_akamai: int = 0
    recheck_sitemap: int = 0
    cached_cloudflare: list = field(default_factory=list)
    cached_akamai: list = field(default_factory=list)
    cached_sitemap: list = field(default_factory=list)
    cached_rate_limited: list = field(default_factory=list)
    recheck_urls_set: set = field(default_factory=set)


def compute_summary(rows, cached_urls, recheck_results, cache):
    """Compute the stats, recheck counts and cached groups.

    Returns:
        SummaryData: everything print_summary renders.
    """
    # Error URLs cleared by the primp recheck: either the target
    # responds to a browser-like client (link works, not an error), or
    # it is a bot-protection block, which is cached and reported
    # separately.
    recovered = set()
    if recheck_results:
        for r in recheck_results:
            if r.ok or r.block:
                recovered.add(r.url)
    stats = count_status(rows, cached_urls=cached_urls, cache=cache,
                         recovered=recovered)

    data = SummaryData(stats=stats, recovered=recovered,
                       recheck_results=recheck_results or [])
    if recheck_results:
        for r in recheck_results:
            if r.block:
                if r.sitemap:
                    data.recheck_sitemap += 1
                elif r.block == 'cloudflare':
                    data.recheck_cloudflare += 1
                else:
                    data.recheck_akamai += 1
            elif r.ok:
                data.recheck_ok += 1
            elif r.status in (429, 503):
                # Transient rate-limit (cached as rate-limited): a
                # warning, not an error.
                data.recheck_rate_limited += 1
            else:
                data.recheck_fail += 1
            data.recheck_urls_set.add(r.url)

    # Cached bot-blocked URLs (from cache, not rechecked this run)
    if cache and cached_urls:
        for url, entry in cache.items():
            if url not in cached_urls:
                continue
            if not isinstance(entry, CacheEntry):
                continue
            if entry.sitemap_verified:
                data.cached_sitemap.append((url, int(entry.result)))
            elif entry.cloudflare:
                data.cached_cloudflare.append((url, int(entry.result)))
            elif entry.akamai:
                data.cached_akamai.append((url, int(entry.result)))
            elif entry.rate_limited:
                data.cached_rate_limited.append(url)
    data.cached_cloudflare.sort()
    data.cached_akamai.sort()
    data.cached_sitemap.sort()
    data.cached_rate_limited.sort()
    return data


def _print_table(out, data, public_ip):
    """Print the runner IP line and the status table."""
    stats = data.stats
    if public_ip:
        out(f'**Runner IP:** {public_ip}')
        out()

    out('## Link Checker Results')
    out()
    out( '| Status                       | Count |')
    out( '|------------------------------|-------|')
    out(f'| 🔍 Total                     | {stats["total"]:>5} |')
    out(f'| ✅ Successful                | {stats["ok"]:>5} |')
    out(f'| 🔀 Redirected                | {stats["redirects"]:>5} |')
    out(f'| 👻 Filtered (ignore list)    | {stats["filtered"]:>5} |')
    out(f'| 👻 Ignored (e.g. mailto: )    | {stats["ignored"]:>5} |')
    if stats['cached'] > 0:
        out(f'| 💾 Cached (skipped)          | {stats["cached"]:>5} |')
        if stats['cached_redirects'] > 0:
            out(f'|  └🔀 Cached redirects       | {stats["cached_redirects"]:>5} |')
    out(f'| ⚠️ Warnings                   | {stats["warnings"]:>5} |')
    out(f'| ❌ Errors                     | {stats["errors"]:>5} |')
    if data.recheck_results:
        out(f'| 🔄 Rechecked (primp)         | {data.recheck_ok:>5} |')
        out(f'| ❌ Recheck errors             | {data.recheck_fail:>5} |')
        if data.recheck_rate_limited:
            out(f'| ⏳ Recheck rate-limited (cached) | {data.recheck_rate_limited:>5} |')
        if data.recheck_cloudflare:
            out(f'| 🛡️ Cloudflare blocked        | {data.recheck_cloudflare:>5} |')
        if data.recheck_akamai:
            out(f'| 🛡️ Akamai blocked             | {data.recheck_akamai:>5} |')
        if data.recheck_sitemap:
            out(f'| 📄 Sitemap-verified           | {data.recheck_sitemap:>5} |')
    if data.cached_cloudflare:
        out(f'| 🛡️ Cloudflare (cached)       | {len(data.cached_cloudflare):>5} |')
    if data.cached_akamai:
        out(f'| 🛡️ Akamai (cached)           | {len(data.cached_akamai):>5} |')
    if data.cached_sitemap:
        out(f'| 📄 Sitemap-verified (cached)  | {len(data.cached_sitemap):>5} |')
    if data.cached_rate_limited:
        out(f'| ⏳ Rate-limited (cached)      | {len(data.cached_rate_limited):>5} |')
    out()


def _print_run_sections(out, rows, silent_patterns, cached_urls, cache, data):
    """Print errors, warnings, redirects, cached redirects and the
    filtered/ignored list."""
    stats = data.stats
    if stats['errors'] > 0:
        out('### Errors')
        out()
        for err in extract_errors(rows, data.recovered):
            out(err)
        out()

    if stats['warnings'] > 0:
        out('### Warnings')
        out()
        for warn in extract_warnings(rows):
            out(warn)
        out()

    redirects = extract_redirects(rows)
    if redirects:
        out('### Redirects')
        out()
        for url, real in redirects:
            out(f'- {url} --> {real}')
        out()

    # Cached redirects (from cache entries with a final_url)
    cached_redirects = []
    if cache and cached_urls:
        for url, entry in cache.items():
            if (url in cached_urls and isinstance(entry, CacheEntry)
                    and entry.final_url is not None):
                cached_redirects.append((url, entry.final_url))
    if cached_redirects:
        cached_redirects.sort()
        out('### Cached redirects (from cache)')
        out()
        for url, real in cached_redirects:
            out(f'- {url} --> {real}')
        out()

    # Filtered and ignored links (exclude rechecked URLs)
    out('### Filtered and ignored links (manual check recommended)')
    out()
    for url in extract_ignored_urls(rows, silent_patterns,
                                     cached_urls=cached_urls):
        if url not in data.recheck_urls_set:
            out(f'- {url}')
    out()


def _print_recheck_sections(out, data):
    """Print the primp recheck detail sections."""
    recheck_results = data.recheck_results
    if not recheck_results:
        return
    # Results that are not bot-protection blocks
    non_blocked = [(r.url, r.status, r.ok)
                   for r in recheck_results
                   if not r.block]
    if non_blocked:
        out('### Rechecked links (primp, browser impersonation)')
        out()
        for url, status, ok in non_blocked:
            if ok:
                out(f'- ✅ {status} {url}')
            elif status in (429, 503):
                out(f'- ⏳ {status} {url} (cached as rate-limited)')
            elif status is not None:
                out(f'- ❌ {status} {url}')
            else:
                out(f'- ❌ (exception) {url}')
        out()

    # Cloudflare-blocked results (fresh)
    cf_results = [(r.url, r.status)
                  for r in recheck_results
                  if r.block == 'cloudflare' and not r.sitemap]
    if cf_results:
        out('### Cloudflare-blocked sites (cached 30-45 days)')
        out()
        for url, status in cf_results:
            out(f'- 🛡️ {status} {url}')
        out()

    # Akamai-blocked results (fresh)
    akamai_results = [(r.url, r.status)
                      for r in recheck_results
                      if r.block == 'akamai' and not r.sitemap]
    if akamai_results:
        out('### Akamai-blocked sites (cached 30-45 days)')
        out()
        for url, status in akamai_results:
            out(f'- 🛡️ {status} {url}')
        out()

    # Sitemap-verified bot-blocked results (fresh)
    sitemap_results = [(r.url, r.status, r.block)
                       for r in recheck_results
                       if r.sitemap]
    if sitemap_results:
        out('### Sitemap-verified bot-blocked links (cached 7-14 days)')
        out()
        for url, status, block in sitemap_results:
            out(f'- 📄 {status} {url} ({block})')
        out()


def _print_cached_sections(out, data):
    """Print the cached bot-blocked and rate-limited sections."""
    if data.cached_cloudflare:
        out('### Cloudflare-blocked sites (from cache, still within TTL)')
        out()
        for url, status in data.cached_cloudflare:
            out(f'- 🛡️ {status} {url}')
        out()
    if data.cached_akamai:
        out('### Akamai-blocked sites (from cache, still within TTL)')
        out()
        for url, status in data.cached_akamai:
            out(f'- 🛡️ {status} {url}')
        out()
    if data.cached_sitemap:
        out('### Sitemap-verified bot-blocked links '
            '(from cache, still within TTL)')
        out()
        for url, status in data.cached_sitemap:
            out(f'- 📄 {status} {url}')
        out()

    # Rate-limited sites (not requested this run, cached within TTL)
    if data.cached_rate_limited:
        out('### Rate-limited links (from cache, still within TTL)')
        out()
        for url in data.cached_rate_limited:
            out(f'- ⏳ 429 {url}')
        out()


def print_summary(rows, silent_patterns, out=print, cached_urls=None,
                  public_ip=None, recheck_results=None, cache=None):
    """Print the formatted summary. Returns the stats dict.

    Args:
        rows (list[UrlData]): url_data objects from the main run.
        silent_patterns (list[re.Pattern]): silent-ignore patterns.
        out: Line output callable (print, or a tee to the step summary).
        cached_urls (set[str], optional): URLs skipped via the cache.
        public_ip (str, optional): Runner IP shown above the table.
        recheck_results (list[RecheckResult], optional): primp results.
        cache (dict, optional): Full cache dict.

    Returns:
        dict: the stats from count_status.
    """
    data = compute_summary(rows, cached_urls, recheck_results, cache)
    _print_table(out, data, public_ip)
    _print_run_sections(out, rows, silent_patterns, cached_urls, cache, data)
    _print_recheck_sections(out, data)
    _print_cached_sections(out, data)
    stats = data.stats
    out(f"That's it. {stats['total']} links checked. {stats['warnings']} warnings, {stats['errors']} errors.")
    return stats


def parse_args(argv=None):
    """Parse command-line arguments.

    Args:
        argv (list, optional): Argument list (defaults to sys.argv).

    Returns:
        argparse.Namespace: parsed arguments."""
    parser = argparse.ArgumentParser(description='Run LinkChecker and produce a summary.')
    parser.add_argument('--ignored', metavar='FILE', help='Write ignored URLs to this file')
    parser.add_argument('--ci', action='store_true', help='CI mode (use GITHUB_WORKSPACE)')
    parser.add_argument('--local-server', action='store_true',
                        help='Check the local dev server instead of files in public/')
    parser.add_argument('--port', type=int, default=DEFAULT_SERVER_PORT,
                        help=f'Port for the local dev server (default: {DEFAULT_SERVER_PORT})')
    parser.add_argument('--cache-ttl', type=float, default=DEFAULT_CACHE_TTL_HOURS,
                        metavar='HOURS',
                        help='Fallback TTL in hours for legacy cache '
                             'entries without a per-entry TTL '
                             f'(default: {DEFAULT_CACHE_TTL_HOURS})')
    parser.add_argument('--no-cache', action='store_true',
                        help='Disable external link cache (always check all links)')
    parser.add_argument('--recheck-rate', type=float, default=None,
                        metavar='RPS',
                        help='Requests per second for the primp recheck '
                             f'(overrides recheck_rate in {CONFIG_FILE}, '
                             '0 for no limit)')
    return parser.parse_args(argv)


def resolve_paths(args):
    """Determine (base_dir, public_dir, config_path) from args/env.

    Exits if the config file is missing.

    Returns:
        tuple[str, str, str]: (base_dir, public_dir, config_path)."""
    if args.ci or os.environ.get('GITHUB_WORKSPACE'):
        base_dir = os.environ['GITHUB_WORKSPACE']
    else:
        base_dir = SCRIPT_DIR
    public_dir = os.path.join(base_dir, 'public')
    config_path = os.path.join(base_dir, CONFIG_FILE)
    if not os.path.isfile(config_path):
        print(f'Error: {config_path} not found.', file=sys.stderr)
        sys.exit(1)
    return base_dir, public_dir, config_path


@dataclass
class CheckerConfig:
    """Parsed linkchecker-config.yaml (see load_config)."""
    ignore: list = field(default_factory=list)
    recheck: list = field(default_factory=list)
    silent: list = field(default_factory=list)
    insecure_ssl: list = field(default_factory=list)
    recheck_rate: float = DEFAULT_RECHECK_RATE
    rate_limit_cache_ttl_hours: float = DEFAULT_RATE_LIMIT_CACHE_TTL_HOURS
    rate_limit_recheck_ttl_hours: float = DEFAULT_RATE_LIMIT_RECHECK_TTL_HOURS
    cache_ttl_range: tuple = DEFAULT_CACHE_TTL_RANGE
    bot_cache_ttl_range: tuple = DEFAULT_BOT_CACHE_TTL_RANGE

    def __getitem__(self, key):
        return getattr(self, key)

    def __setitem__(self, key, value):
        setattr(self, key, value)


@dataclass
class CacheEntry:
    """One cached external-link check result. Serialized to JSON as a
    plain dict (see load_cache/save_cache)."""
    result: str
    cached_at: str
    ttl_hours: float
    final_url: Optional[str] = None
    rate_limited: bool = False
    cloudflare: bool = False
    akamai: bool = False
    sitemap_verified: bool = False


@dataclass
class SitemapSetEntry:
    """Cached sitemap set for one host, under a reserved cache key."""
    children: list
    cached_at: str
    ttl_hours: float


@dataclass
class CheckRun:
    """Results of one LinkChecker run: rows plus parallel fetch times."""
    rows: list
    times: list


@dataclass
class CacheState:
    """Cache-related state threaded through main()."""
    ignore_entries: list
    cache: dict
    cache_path: Optional[str]
    fresh_cached: set


def prepare_cache(args, base_dir, config):
    """Build the externlinks ignore entries and load the URL cache.

    Returns:
        CacheState: (ignore_entries, cache, cache_path, fresh_cached)."""
    ignore_entries = _externlinks_from_patterns(config.ignore + config.recheck)
    if args.no_cache:
        return CacheState(ignore_entries=ignore_entries, cache={},
                          cache_path=None, fresh_cached=set())
    cache_path = os.path.join(base_dir, CACHE_FILE)
    cache = load_cache(cache_path)
    renormalize_cache(cache)
    fresh_cached = get_fresh_cached_urls(cache, args.cache_ttl)
    if fresh_cached:
        print(f'Cache: {len(fresh_cached)} external links skipped '
              f'(TTL {args.cache_ttl}h)')
    ignore_entries += build_cache_entries(fresh_cached)
    return CacheState(ignore_entries=ignore_entries, cache=cache,
                      cache_path=cache_path, fresh_cached=fresh_cached)


def resolve_server(args, public_dir):
    """Decide server vs file mode; build the site in file mode if needed.

    Server mode is never used in CI. Returns the server URL or None.
    """
    server_url = None
    if not args.ci:
        server_url = probe_server(port=args.port)
        if args.local_server and not server_url:
            print(f'Error: no dev server found on localhost:{args.port}.',
                  file=sys.stderr)
            print('Start one with: hugo server', file=sys.stderr)
            sys.exit(1)
        if server_url:
            print(f'Dev server detected at {server_url}')
        else:
            print('No dev server detected, checking local files instead.')
            print('Start one with: hugo server')
    if server_url:
        print(f'Checking links on {server_url}')
    elif not args.ci and not os.path.isdir(public_dir):
        print('Building site...')
        subprocess.run(
            ['hugo', '--minify', '--baseURL', 'https://f4inx.github.io/'],
            cwd=SCRIPT_DIR, check=True,
        )
    return server_url


def run_recheck(rows, config, state, recheck_rate):
    """Recheck filtered/errored URLs with primp (browser impersonation).

    Args:
        rows (list[UrlData]): url_data objects from the main run.
        config (CheckerConfig): Parsed config.
        state (CacheState): Cache and fresh_cached set.
        recheck_rate (float): Requests per second.

    Returns:
        tuple[list[RecheckResult], list[RecheckLogEntry]]: results, log.

    Error URLs are rechecked regardless of patterns so that
    Cloudflare-protected targets are detected and cached instead of
    failing CI until a pattern is added by hand. Returns (results, log).
    """
    if not config.recheck:
        return [], []
    filtered_urls = extract_ignored_urls(rows, config.silent,
                                        cached_urls=state.fresh_cached)
    urls_to_recheck = {u for u in filtered_urls
                       if any(p.search(u) for p in config.recheck)}
    urls_to_recheck |= {r.base_url for r in rows
                        if _is_error(r) and r.base_url}
    if not urls_to_recheck:
        return [], []
    _, results, log = recheck_urls(
        sorted(urls_to_recheck),
        rate=recheck_rate,
        insecure_ssl=config.insecure_ssl)
    # Verify bot-blocked links against their host's current
    # sitemap (see link-checker-fallback.md).
    results = verify_blocked_with_sitemaps(results, state.cache, config,
                                            rate=recheck_rate)
    return results, log


def write_outputs(args, run, recheck_results, recheck_log,
                  config, state):
    """Print the summary (stdout + GITHUB_STEP_SUMMARY in CI) and write
    the failure/check reports and the --ignored file.

    Args:
        run (CheckRun): rows and parallel fetch times from run_linkchecker.
        recheck_log (list[RecheckLogEntry]): Recheck log from run_recheck.
        state (CacheState): Cache state.

    Returns:
        dict: the stats from print_summary."""
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    public_ip = fetch_public_ip() if args.ci else None
    if public_ip:
        print(f'Runner IP: {public_ip}')
    if args.ci and step_summary:
        with open(step_summary, 'a', encoding='utf-8') as f:
            # Tees to stdout and the step summary file. Captures f from the
            # enclosing with block, so out is only valid while it is open —
            # print_summary must call it synchronously, not store it.
            def out(s=''):
                print(s, file=sys.stdout)
                print(s, file=f)
            stats = print_summary(run.rows, config.silent, out=out,
                                  cached_urls=state.fresh_cached,
                                  public_ip=public_ip,
                                  recheck_results=recheck_results,
                                  cache=state.cache)
    else:
        stats = print_summary(run.rows, config.silent,
                              cached_urls=state.fresh_cached,
                              public_ip=public_ip,
                              recheck_results=recheck_results,
                              cache=state.cache)

    # Diagnostics report for failing URLs; the CI workflow uploads it as
    # an artifact for manual inspection.
    failure_log = os.path.join(SCRIPT_DIR, FAILURE_LOG_FILE)
    n_fail = write_failure_report(run.rows, failure_log)
    print(f'Failure diagnostics: {n_fail} failing URL(s) written to {failure_log}')
    check_log = os.path.join(SCRIPT_DIR, CHECK_LOG_FILE)
    n_rows = write_check_report(run.rows, check_log, times=run.times,
                                recheck_log=recheck_log)
    print(f'Check report: {n_rows} URL(s) written to {check_log}')

    if args.ignored:
        urls = extract_ignored_urls(run.rows, config.silent,
                                    cached_urls=state.fresh_cached)
        with open(args.ignored, 'w') as f:
            for url in urls:
                f.write(url + '\n')
        print(f'Ignored URLs written to {args.ignored}')
        print(f'Ignored: {len(urls)}')
    return stats


def update_and_save_cache(state, rows, recheck_results, config, n_cached):
    """Fold this run's results into state.cache, prune and save it.

    Args:
        state (CacheState): cache_path selects whether saving happens.
        n_cached (int): stats['cached'], for the log line."""
    if state.cache_path is None:
        return
    now = datetime.now()
    update_cache(state.cache, rows, now, ttl_range=config.cache_ttl_range,
                 rate_limit_ttl_hours=config.rate_limit_cache_ttl_hours)
    # Add successfully rechecked URLs to the cache
    for r in recheck_results:
        if r.ok:
            state.cache[r.url] = CacheEntry(
                result=str(r.status),
                cached_at=now.isoformat(),
                ttl_hours=random.uniform(*config.cache_ttl_range),
            )
        elif r.block:
            entry = CacheEntry(
                result=str(r.status),
                cached_at=now.isoformat(),
                ttl_hours=random.uniform(*config.bot_cache_ttl_range),
                **{r.block: True},
            )
            if r.sitemap:
                # Listed in the host's current sitemap: the link is
                # verified alive, so re-verify on the success cadence.
                entry.sitemap_verified = True
                entry.ttl_hours = random.uniform(
                    *config.cache_ttl_range)
            state.cache[r.url] = entry
        elif r.status in (429, 503):
            # Transient rate-limit (e.g. web.archive.org throttling the
            # runner IP, x-rl: 0): cache as rate-limited with a short
            # TTL so it is re-verified on a later run instead of
            # failing every run.
            state.cache[r.url] = CacheEntry(
                result=str(r.status),
                cached_at=now.isoformat(),
                ttl_hours=config.rate_limit_recheck_ttl_hours,
                rate_limited=True,
            )
    state.cache = prune_cache(state.cache)
    save_cache(state.cache_path, state.cache)
    checked = len(rows) - n_cached
    print(f'Cache: {len(state.cache)} entries saved to {state.cache_path} '
          f'({checked} links checked this run)')


def main():
    args = parse_args()
    base_dir, public_dir, config_path = resolve_paths(args)
    ca_bundle = setup_ca_bundle(base_dir)
    config = update_config(args, load_config(config_path))

    state = prepare_cache(args, base_dir, config)
    server_url = resolve_server(args, public_dir)
    entry_url = server_url if server_url else public_dir + '/'
    run = run_linkchecker(public_dir, state.ignore_entries,
                          entry_url=entry_url, base_url=server_url,
                          ca_bundle=ca_bundle)
    if not run.rows:
        print('Error: LinkChecker did not produce any results.', file=sys.stderr)
        sys.exit(1)

    recheck_results, recheck_log = run_recheck(run.rows, config, state,
                                                 config.recheck_rate)
    stats = write_outputs(args, run, recheck_results, recheck_log,
                         config, state)
    update_and_save_cache(state, run.rows, recheck_results, config,
                          stats['cached'])

    # Fail CI on errors only; warnings are reported in the summary but
    # do not fail the job (a failing job mails the owner without details).
    if stats['errors'] > 0:
        print(
            f"\nLink check failed: {stats['errors']} error(s), "
            f"{stats['warnings']} warning(s).",
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == '__main__':
    main()
