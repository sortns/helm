"""Health-checked DNS failover written to PowerDNS through the Poweradmin API v2.

Each group manages one RRset (A or AAAA) in the zone, e.g. ``edge``. Its members are other names in the
same zone (listed explicitly or discovered by regex, e.g. ``edge.site1``); their addresses are read from
Poweradmin, never from public DNS. Every member address is probed over HTTP(S) on its IP with a Host
header; the group RRset is then rewritten with the addresses of

  * ``failover``:   the most preferred healthy member (lowest priority value, then name), or
  * ``multivalue``: every healthy member.

Writes go through ``POST /api/v2/zones/{id}/records/bulk`` (one transaction, one SOA serial bump), so the
pdns-r53-sync daemon picks the change up from the serial and mirrors it to Route53 like any other edit.
Nothing is ever written to Route53 directly.

  python -m pa_sync failover
"""

import ipaddress
import logging
import os
import re
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import certifi
import urllib3
import yaml
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Info, generate_latest

from . import __version__
from .poweradmin import Poweradmin, PoweradminError, ZoneNotFound
from .settings import ConfigError, _bool

log = logging.getLogger('pa_sync.failover')

MODES = ('failover', 'multivalue')
TYPES = ('A', 'AAAA')
ALL_DOWN = ('keep', 'all')
_NAME = re.compile(r'^(@|[a-z0-9_*]([a-z0-9_-]*[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?)*)$')

BUILD = Info('pa_failover_build', 'pdns-r53-sync failover build information')
BUILD.info({'version': __version__})
DRY_RUN = Gauge('pa_failover_dry_run', '1 when failover decisions are only logged, never written to Poweradmin')
MEMBER_UP = Gauge('pa_failover_member_up', 'Health of a member address after fall/rise hysteresis', ['group', 'member', 'address'])
LAST_CHECK = Gauge('pa_failover_last_check_timestamp_seconds', 'Unix time of the last completed probe round', ['group'])
HEALTHY = Gauge('pa_failover_healthy_addresses', 'Member addresses currently healthy', ['group'])
ALL_DOWN_G = Gauge('pa_failover_all_down', '1 when no member address of the group is healthy', ['group'])
PUBLISHED = Gauge('pa_failover_published', 'Addresses currently published for the group (value is always 1)', ['group', 'address'])
SWITCHES = Counter('pa_failover_switches_total', 'Changes of the published address set written to Poweradmin', ['group'])
PROBES = Counter('pa_failover_probes_total', 'Health probes', ['group', 'result'])
API_ERRORS = Counter('pa_failover_api_errors_total', 'Failed Poweradmin API calls', ['op'])
GROUP_ERRORS = Counter('pa_failover_group_errors_total', 'Groups skipped because of a configuration conflict', ['group', 'reason'])


def _seconds(value, name):
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    for suffix, mult in (('ms', 0.001), ('s', 1), ('m', 60), ('h', 3600)):
        if text.endswith(suffix):
            try:
                return float(text[: -len(suffix)]) * mult
            except ValueError:
                break
    try:
        return float(text)
    except ValueError:
        raise ConfigError(f'{name}: not a duration: {value!r}') from None


@dataclass(frozen=True)
class Check:
    scheme: str = 'http'
    port: int = 80
    path: str = '/healthz'
    host_header: str = ''
    expect_status: tuple = (200,)
    timeout: float = 5.0
    interval: float = 15.0
    fall: int = 3
    rise: int = 2
    insecure_skip_verify: bool = False


@dataclass(frozen=True)
class Group:
    name: str
    rtype: str
    ttl: int
    mode: str
    members: tuple  # ((name, priority), ...)
    discover: object  # compiled regex or None
    discover_priority: int
    check: Check
    when_all_down: str
    min_switch_interval: float
    preempt: bool

    @property
    def key(self):
        return f'{self.name}/{self.rtype}'


def _check_from(raw, where):
    raw = raw or {}
    unknown = set(raw) - {
        'scheme', 'port', 'path', 'hostHeader', 'expectStatus', 'timeout', 'interval', 'fall', 'rise', 'insecureSkipVerify'
    }
    if unknown:
        raise ConfigError(f'{where}.check: unknown keys {sorted(unknown)}')
    scheme = str(raw.get('scheme', 'http')).lower()
    if scheme not in ('http', 'https'):
        raise ConfigError(f'{where}.check.scheme must be http or https')
    expect = raw.get('expectStatus', 200)
    expect = tuple(int(x) for x in (expect if isinstance(expect, list) else [expect]))
    path = str(raw.get('path', '/healthz'))
    if not path.startswith('/'):
        raise ConfigError(f'{where}.check.path must start with /')
    c = Check(
        scheme=scheme,
        port=int(raw.get('port', 443 if scheme == 'https' else 80)),
        path=path,
        host_header=str(raw.get('hostHeader', '') or ''),
        expect_status=expect,
        timeout=_seconds(raw.get('timeout', '5s'), f'{where}.check.timeout'),
        interval=_seconds(raw.get('interval', '15s'), f'{where}.check.interval'),
        fall=int(raw.get('fall', 3)),
        rise=int(raw.get('rise', 2)),
        insecure_skip_verify=_bool(raw.get('insecureSkipVerify', False)),
    )
    if not 0 < c.port < 65536:
        raise ConfigError(f'{where}.check.port out of range')
    if c.timeout <= 0 or c.interval < 1 or c.timeout >= c.interval:
        raise ConfigError(f'{where}.check: need 0 < timeout < interval and interval >= 1s')
    if c.fall < 1 or c.rise < 1:
        raise ConfigError(f'{where}.check: fall and rise must be >= 1')
    return c


def groups_from(config):
    """Validate the failover config (the ``failover.groups`` values rendered into failover.yaml)."""
    raw_groups = (config or {}).get('groups') or []
    if not isinstance(raw_groups, list) or not raw_groups:
        raise ConfigError('failover config: at least one group is required')
    groups, seen = [], set()
    for i, raw in enumerate(raw_groups):
        where = f'groups[{i}]'
        unknown = set(raw) - {
            'name', 'type', 'ttl', 'mode', 'members', 'discover', 'check', 'whenAllDown', 'minSwitchInterval', 'preempt'
        }
        if unknown:
            raise ConfigError(f'{where}: unknown keys {sorted(unknown)}')
        name = str(raw.get('name', '')).strip().lower().rstrip('.')
        if not name or not _NAME.match(name):
            raise ConfigError(f'{where}.name must be a record name relative to the zone (or @)')
        rtype = str(raw.get('type', 'A')).upper()
        if rtype not in TYPES:
            raise ConfigError(f'{where}.type must be one of {TYPES}')
        mode = str(raw.get('mode', 'failover')).lower()
        if mode not in MODES:
            raise ConfigError(f'{where}.mode must be one of {MODES}')
        members = []
        for j, m in enumerate(raw.get('members') or []):
            mname = str(m.get('name', '')).strip().lower().rstrip('.') if isinstance(m, dict) else ''
            if not mname or not _NAME.match(mname) or mname == name:
                raise ConfigError(f'{where}.members[{j}].name must be a relative name other than the group name')
            members.append((mname, int(m.get('priority', 100))))
        if len({m for m, _ in members}) != len(members):
            raise ConfigError(f'{where}.members: duplicate names')
        discover = raw.get('discover') or None
        pattern, dprio = None, 100
        if discover:
            try:
                pattern = re.compile(str(discover['regex']))
            except (KeyError, TypeError, re.error) as e:
                raise ConfigError(f'{where}.discover.regex: {e}') from None
            dprio = int(discover.get('priority', 100))
        if not members and pattern is None:
            raise ConfigError(f'{where}: set members and/or discover.regex')
        ttl = int(raw.get('ttl', 60))
        if ttl < 1:
            raise ConfigError(f'{where}.ttl must be >= 1')
        when = str(raw.get('whenAllDown', 'keep')).lower()
        if when not in ALL_DOWN:
            raise ConfigError(f'{where}.whenAllDown must be one of {ALL_DOWN}')
        g = Group(
            name=name,
            rtype=rtype,
            ttl=ttl,
            mode=mode,
            members=tuple(members),
            discover=pattern,
            discover_priority=dprio,
            check=_check_from(raw.get('check'), where),
            when_all_down=when,
            min_switch_interval=_seconds(raw.get('minSwitchInterval', '60s'), f'{where}.minSwitchInterval'),
            preempt=_bool(raw.get('preempt', True)),
        )
        if g.key in seen:
            raise ConfigError(f'{where}: group {g.key} is defined twice')
        seen.add(g.key)
        groups.append(g)
    return groups


@dataclass(frozen=True)
class FailoverSettings:
    zone: str
    poweradmin_url: str
    verify_tls: bool
    http_timeout: float
    dry_run: bool
    metrics_port: int
    liveness_max_age: float
    groups: tuple

    @classmethod
    def from_env(cls, environ=os.environ):
        def req(name):
            value = environ.get(name, '').strip()
            if not value:
                raise ConfigError(f'{name} is required')
            return value

        path = environ.get('PA_FAILOVER_CONFIG', '/config/failover.yaml')
        try:
            with open(path, encoding='utf-8') as fh:
                config = yaml.safe_load(fh)
        except OSError as e:
            raise ConfigError(f'PA_FAILOVER_CONFIG: cannot read {path}: {e.strerror}') from None
        groups = tuple(groups_from(config))
        s = cls(
            zone=req('PA_SYNC_ZONE').rstrip('.').lower(),
            poweradmin_url=req('PA_SYNC_POWERADMIN_URL'),
            verify_tls=_bool(environ.get('PA_SYNC_VERIFY_TLS', 'true')),
            http_timeout=float(environ.get('PA_SYNC_HTTP_TIMEOUT', '10')),
            # Anything but an explicit "false" keeps the safe mode
            dry_run=environ.get('PA_FAILOVER_DRY_RUN', 'true').strip().lower() != 'false',
            metrics_port=int(environ.get('PA_SYNC_METRICS_PORT', '9100')),
            liveness_max_age=float(environ.get('PA_FAILOVER_LIVENESS_MAX_AGE', '300')),
            groups=groups,
        )
        if not s.poweradmin_url.startswith('https://') and not _bool(environ.get('PA_SYNC_ALLOW_HTTP', 'false')):
            raise ConfigError('PA_SYNC_POWERADMIN_URL must be https://')
        shortest = min(g.check.interval for g in groups)
        if s.liveness_max_age < 3 * shortest:
            raise ConfigError('PA_FAILOVER_LIVENESS_MAX_AGE must be at least 3 check intervals')
        return s


# --- zone snapshot -----------------------------------------------------------------------------------------


def relative(fqdn, zone):
    name = fqdn.rstrip('.').lower()
    if name == zone:
        return '@'
    if name.endswith('.' + zone):
        return name[: -len(zone) - 1]
    return None


def index_records(records, zone):
    """{(relative name, TYPE): [record, ...]} for records inside the zone."""
    out = {}
    for r in records:
        rel = relative(str(r.get('name', '')), zone)
        if rel is None or not r.get('type'):
            continue
        out.setdefault((rel, str(r['type']).upper()), []).append(r)
    return out


def _addresses(recs, rtype):
    version = 4 if rtype == 'A' else 6
    out = []
    for r in recs:
        if r.get('disabled'):
            continue
        try:
            ip = ipaddress.ip_address(str(r.get('content', '')).strip())
        except ValueError:
            continue
        if ip.version == version and str(ip) not in out:
            out.append(str(ip))
    return out


@dataclass
class Member:
    name: str
    priority: int
    addresses: list


def resolve_members(group, index):
    """Members with their current addresses from the zone; members without addresses are dropped."""
    prio = dict(group.members)
    names = set(prio)
    if group.discover is not None:
        for name, rtype in index:
            if rtype == group.rtype and name != group.name and group.discover.search(name):
                names.add(name)
    members = []
    for name in sorted(names):
        addresses = _addresses(index.get((name, group.rtype), []), group.rtype)
        if addresses:
            members.append(Member(name, prio.get(name, group.discover_priority), addresses))
    members.sort(key=lambda m: (m.priority, m.name))
    return members


# --- decision ----------------------------------------------------------------------------------------------


def decide(group, members, healthy, current):
    """Address set to publish and the reason. ``healthy`` is a set of addresses, ``current`` the published set."""
    every = [a for m in members for a in m.addresses]
    alive = [a for a in every if a in healthy]
    if not alive:
        if group.when_all_down == 'keep' and current:
            return set(current), 'all-down-keep'
        return set(every), 'all-down-publish-all'
    if group.mode == 'multivalue':
        return set(alive), 'healthy'
    if not group.preempt:
        for m in members:
            mine = {a for a in m.addresses if a in healthy}
            if mine and set(current) & set(m.addresses):
                return mine, 'sticky'
    for m in members:
        mine = {a for a in m.addresses if a in healthy}
        if mine:
            return mine, f'member={m.name}'
    return set(every), 'all-down-publish-all'  # unreachable: alive is non-empty


def may_switch_now(current, desired, healthy, last_switch, now, min_interval):
    """Changes that drop a dead address are urgent; additions and fail-backs wait for minSwitchInterval."""
    if set(current) == set(desired):
        return True
    if not current or any(a not in healthy for a in current):
        return True
    return now - last_switch >= min_interval


def plan_operations(group, recs, desired):
    """Bulk operations turning the group's RRset into ``desired`` (creates, then updates, then deletes)."""
    creates, updates, deletes = [], [], []
    seen = set()
    for r in recs:
        content = str(r.get('content', '')).strip()
        try:
            content = str(ipaddress.ip_address(content))
        except ValueError:
            pass
        rid = int(r['id'])
        if content in desired and content not in seen:
            seen.add(content)
            if r.get('disabled') or int(r.get('ttl', 0)) != group.ttl:
                updates.append({'action': 'update', 'id': rid, 'ttl': group.ttl, 'disabled': False})
        elif not r.get('disabled') or content not in desired:
            deletes.append({'action': 'delete', 'id': rid})
    for address in sorted(desired - seen):
        creates.append(
            {'action': 'create', 'name': group.name, 'type': group.rtype, 'content': address, 'ttl': group.ttl, 'disabled': False}
        )
    return creates + updates + deletes


# --- probing -----------------------------------------------------------------------------------------------


def probe(address, check, host):
    """True when the member answers the health check. Connects to the IP, sends Host (and SNI) = host."""
    timeout = urllib3.Timeout(total=check.timeout)
    try:
        if check.scheme == 'https':
            pool = urllib3.HTTPSConnectionPool(
                address,
                check.port,
                timeout=timeout,
                retries=False,
                server_hostname=host,
                assert_hostname=False if check.insecure_skip_verify else host,
                cert_reqs='CERT_NONE' if check.insecure_skip_verify else 'CERT_REQUIRED',
                ca_certs=None if check.insecure_skip_verify else certifi.where(),
            )
        else:
            pool = urllib3.HTTPConnectionPool(address, check.port, timeout=timeout, retries=False)
        with pool:
            resp = pool.request('GET', check.path, headers={'Host': host, 'User-Agent': f'pdns-r53-sync-failover/{__version__}'},
                                redirect=False, preload_content=True)
        return resp.status in check.expect_status
    except Exception as e:  # noqa: BLE001 - any failure is a failed probe
        log.debug('probe %s failed: %s: %s', address, e.__class__.__name__, e)
        return False


@dataclass
class Health:
    up: bool
    ok_streak: int = 0
    fail_streak: int = 0

    def record(self, ok, check):
        if ok:
            self.ok_streak, self.fail_streak = self.ok_streak + 1, 0
            if not self.up and self.ok_streak >= check.rise:
                self.up = True
        else:
            self.fail_streak, self.ok_streak = self.fail_streak + 1, 0
            if self.up and self.fail_streak >= check.fall:
                self.up = False


@dataclass
class GroupState:
    health: dict = field(default_factory=dict)  # (member, address) -> Health
    last_switch: float = float('-inf')
    next_check: float = 0.0
    published: frozenset = frozenset()
    logged: tuple = ()


# --- controller --------------------------------------------------------------------------------------------


class Failover:
    def __init__(self, settings, client=None, prober=probe, clock=time.monotonic):
        self.s = settings
        self.client = client
        self.prober = prober
        self.clock = clock
        self.stop = threading.Event()
        self.state = {g.key: GroupState() for g in settings.groups}
        self.zone_id = None
        self.heartbeat = clock()
        self.ready = False
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='probe')

    def _client(self):
        if self.client is None:
            self.client = Poweradmin(
                self.s.poweradmin_url, os.environ.get('POWERADMIN_API_KEY', ''), timeout=self.s.http_timeout, verify_tls=self.s.verify_tls
            )
        return self.client

    def _snapshot(self):
        client = self._client()
        try:
            if self.zone_id is None:
                self.zone_id = client.find_zone_id(self.s.zone)
            return index_records(client.records(self.zone_id), self.s.zone)
        except ZoneNotFound as e:
            self.zone_id = None
            API_ERRORS.labels('read').inc()
            log.error('failover: %s', e)
        except PoweradminError as e:
            API_ERRORS.labels('read').inc()
            log.error('failover: cannot read zone: %s', e)
        return None

    def _probe_group(self, group, members, st):
        jobs = []
        for m in members:
            host = group.check.host_header or (m.name + '.' + self.s.zone if m.name != '@' else self.s.zone)
            for a in m.addresses:
                jobs.append(((m.name, a), self._pool.submit(self.prober, a, group.check, host)))
        alive = {k for k, _ in jobs}
        for k in [k for k in st.health if k not in alive]:
            del st.health[k]
            MEMBER_UP.remove(group.key, k[0], k[1])
        for k, fut in jobs:
            ok = bool(fut.result())
            PROBES.labels(group.key, 'ok' if ok else 'fail').inc()
            h = st.health.get(k)
            if h is None:
                st.health[k] = Health(up=ok, ok_streak=int(ok), fail_streak=int(not ok))
            else:
                h.record(ok, group.check)
            MEMBER_UP.labels(group.key, k[0], k[1]).set(1 if st.health[k].up else 0)
        LAST_CHECK.labels(group.key).set(time.time())

    def tick(self):
        """One loop iteration: probe due groups and write the groups whose address set must change."""
        now = self.clock()
        due = [g for g in self.s.groups if now >= self.state[g.key].next_check]
        if not due:
            return
        index = self._snapshot()
        if index is None:
            return
        for group in due:
            st = self.state[group.key]
            st.next_check = now + group.check.interval
            self._handle(group, st, index, now)
        self.ready = True

    def _handle(self, group, st, index, now):
        if (group.name, 'CNAME') in index:
            GROUP_ERRORS.labels(group.key, 'cname-conflict').inc()
            log.error('failover group=%s skipped: a CNAME exists at %s', group.key, group.name)
            return
        members = resolve_members(group, index)
        if not members:
            GROUP_ERRORS.labels(group.key, 'no-members').inc()
            log.error('failover group=%s skipped: no member has %s records', group.key, group.rtype)
            return
        self._probe_group(group, members, st)
        healthy = {a for (_, a), h in st.health.items() if h.up}
        recs = index.get((group.name, group.rtype), [])
        current = set(_addresses(recs, group.rtype))
        HEALTHY.labels(group.key).set(len(healthy))
        ALL_DOWN_G.labels(group.key).set(0 if healthy else 1)
        desired, reason = decide(group, members, healthy, current)
        self._publish_metric(group, current)
        if desired != current and not may_switch_now(current, desired, healthy, st.last_switch, now, group.min_switch_interval):
            self._log_once(st, ('held', tuple(sorted(desired))), 'failover group=%s change held by minSwitchInterval: %s -> %s (%s)',
                           group.key, sorted(current), sorted(desired), reason)
            return
        ops = plan_operations(group, recs, desired)
        if not ops:
            st.logged = ()
            return
        if self.s.dry_run:
            self._log_once(st, ('dry', tuple(sorted(desired))), 'failover group=%s dry_run=true would publish %s (now %s, %s) ops=%d',
                           group.key, sorted(desired), sorted(current), reason, len(ops))
            return
        try:
            self._client().bulk(self.zone_id, ops)
        except PoweradminError as e:
            API_ERRORS.labels('write').inc()
            log.error('failover group=%s write failed: %s', group.key, e)
            return
        if desired != current:
            st.last_switch = now
            SWITCHES.labels(group.key).inc()
        self._publish_metric(group, desired)
        st.logged = ()
        log.warning('failover group=%s published=%s previous=%s reason=%s healthy=%s ops=%d',
                    group.key, sorted(desired), sorted(current), reason, sorted(healthy), len(ops))

    def _publish_metric(self, group, addresses):
        st = self.state[group.key]
        addresses = frozenset(addresses)
        for a in st.published - addresses:
            PUBLISHED.remove(group.key, a)
        for a in addresses:
            PUBLISHED.labels(group.key, a).set(1)
        st.published = addresses

    @staticmethod
    def _log_once(st, key, msg, *args):
        if st.logged != key:
            st.logged = key
            log.info(msg, *args)

    def run(self):
        DRY_RUN.set(1 if self.s.dry_run else 0)
        log.info('failover starting: zone=%s dry_run=%s groups=%s', self.s.zone, str(self.s.dry_run).lower(),
                 ','.join(g.key for g in self.s.groups))
        while not self.stop.is_set():
            self.heartbeat = self.clock()
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 - keep the loop alive, surface via metrics/logs
                log.error('failover tick failed: %s: %s', e.__class__.__name__, e)
                log.debug('tick failure details', exc_info=True)
            self.stop.wait(1.0)
        self._pool.shutdown(wait=False)
        log.info('failover stopped')


def serve_http(port, controller, max_age):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            age = time.monotonic() - controller.heartbeat
            if self.path == '/metrics':
                body, ctype, code = generate_latest(), CONTENT_TYPE_LATEST, 200
            elif self.path == '/healthz':
                code = 200 if age < max_age else 503
                body, ctype = f'loop heartbeat {age:.0f}s ago\n'.encode(), 'text/plain'
            elif self.path == '/readyz':
                code = 200 if controller.ready and age < max_age else 503
                body, ctype = (b'ready\n' if code == 200 else b'not ready\n'), 'text/plain'
            else:
                body, ctype, code = b'not found\n', 'text/plain', 404
            self.send_response(code)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('', port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name='http', daemon=True).start()
    return server


def main(settings):
    controller = Failover(settings)

    def _stop(signum, _frame):
        log.info('received %s, finishing current iteration', signal.Signals(signum).name)
        controller.stop.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    serve_http(settings.metrics_port, controller, settings.liveness_max_age)
    controller.run()
