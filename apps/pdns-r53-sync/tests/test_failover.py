"""Failover: member resolution, decisions, hysteresis, Poweradmin bulk writes (mocked HTTP probes)."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml
from mock_poweradmin import MockPoweradmin

from pa_sync.failover import (
    Check,
    Failover,
    FailoverSettings,
    decide,
    groups_from,
    index_records,
    may_switch_now,
    plan_operations,
    probe,
    resolve_members,
)
from pa_sync.poweradmin import Poweradmin, PoweradminError
from pa_sync.settings import ConfigError

ZONE = 'example.com'


def group(**over):
    raw = {
        'name': 'edge',
        'mode': 'failover',
        'members': [{'name': 'edge.site1', 'priority': 10}, {'name': 'edge.site2', 'priority': 20}],
        'check': {'interval': '15s', 'timeout': '2s', 'fall': 3, 'rise': 2},
        'minSwitchInterval': '60s',
    }
    raw.update(over)
    return groups_from({'groups': [raw]})[0]


def zone_with_members(pa, extra=()):
    z = pa.add_zone(ZONE)
    pa.add(z, f'edge.site1.{ZONE}', 'A', '192.0.2.11')
    pa.add(z, f'edge.site2.{ZONE}', 'A', '192.0.2.12')
    pa.add(z, f'www.{ZONE}', 'CNAME', f'edge.{ZONE}')
    for name, rtype, content in extra:
        pa.add(z, name, rtype, content)
    return z


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class Prober:
    def __init__(self, up):
        self.up = dict(up)
        self.calls = []

    def __call__(self, address, check, host):
        self.calls.append((address, host))
        return self.up.get(address, False)


def make(pa, groups, prober, clock, dry_run=False):
    settings = FailoverSettings(
        zone=ZONE, poweradmin_url=pa.url, verify_tls=True, http_timeout=5, dry_run=dry_run, metrics_port=0,
        liveness_max_age=300, groups=tuple(groups),
    )
    return Failover(settings, client=Poweradmin(pa.url, pa.api_key), prober=prober, clock=clock)


def published(pa, zone_id, name='edge', rtype='A'):
    fqdn = f'{name}.{ZONE}'
    return sorted(r['content'] for r in pa.zones[zone_id]['records'] if r['name'] == fqdn and r['type'] == rtype and not r['disabled'])


def serial(pa, zone_id):
    return next(int(r['content'].split()[2]) for r in pa.zones[zone_id]['records'] if r['type'] == 'SOA')


def bulk_calls(pa):
    return [body for path, body, _ in pa.requests if path.endswith('/records/bulk')]


# --- config ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    'raw, message',
    [
        ({'name': 'edge'}, 'members and/or discover'),
        ({'name': 'edge', 'type': 'CNAME', 'members': [{'name': 'a'}]}, 'type must be'),
        ({'name': 'edge', 'mode': 'weighted', 'members': [{'name': 'a'}]}, 'mode must be'),
        ({'name': 'edge', 'members': [{'name': 'edge'}]}, 'other than the group name'),
        ({'name': 'edge', 'discover': {'regex': '('}}, 'discover.regex'),
        ({'name': 'edge', 'members': [{'name': 'a'}], 'check': {'timeout': '20s', 'interval': '15s'}}, 'timeout < interval'),
        ({'name': 'edge', 'members': [{'name': 'a'}], 'whenAllDown': 'drop'}, 'whenAllDown'),
        ({'name': 'Edge Bad', 'members': [{'name': 'a'}]}, 'relative to the zone'),
        ({'name': 'edge', 'members': [{'name': 'a'}], 'bogus': 1}, 'unknown keys'),
    ],
)
def test_invalid_groups(raw, message):
    with pytest.raises(ConfigError, match=message):
        groups_from({'groups': [raw]})


def test_settings_from_env(tmp_path):
    path = tmp_path / 'failover.yaml'
    path.write_text(yaml.safe_dump({'groups': [{'name': 'edge', 'discover': {'regex': r'^edge\.[a-z0-9-]+$'}}]}))
    env = {'PA_SYNC_ZONE': 'Example.com.', 'PA_SYNC_POWERADMIN_URL': 'https://pa.example.net', 'PA_FAILOVER_CONFIG': str(path)}
    s = FailoverSettings.from_env(env)
    assert s.zone == ZONE and s.dry_run is True and s.groups[0].check.port == 80 and s.groups[0].ttl == 60
    env['PA_FAILOVER_DRY_RUN'] = 'false'
    assert FailoverSettings.from_env(env).dry_run is False
    env['PA_SYNC_POWERADMIN_URL'] = 'http://pa.example.net'
    with pytest.raises(ConfigError, match='https'):
        FailoverSettings.from_env(env)


# --- members and decisions ---------------------------------------------------------------------------------


def records(*items):
    return [{'id': i + 1, 'name': n, 'type': t, 'content': c, 'ttl': 60, 'disabled': d} for i, (n, t, c, d) in enumerate(items)]


def test_discovery_by_regex_and_priorities():
    index = index_records(
        records(
            (f'edge.site1.{ZONE}', 'A', '192.0.2.11', False),
            (f'edge.site2.{ZONE}', 'A', '192.0.2.12', False),
            (f'edge.site3.{ZONE}', 'A', '192.0.2.13', False),
            (f'edge.site3.{ZONE}', 'AAAA', '2001:db8::13', False),
            (f'edge.off.{ZONE}', 'A', '192.0.2.99', True),  # disabled: no address, dropped
            (f'edge.{ZONE}', 'A', '192.0.2.11', False),  # the group itself is never a member
            (f'other.{ZONE}', 'A', '192.0.2.50', False),
        ),
        ZONE,
    )
    g = group(members=[{'name': 'edge.site3', 'priority': 5}], discover={'regex': r'^edge\.[a-z0-9-]+$'})
    members = resolve_members(g, index)
    assert [(m.name, m.priority, m.addresses) for m in members] == [
        ('edge.site3', 5, ['192.0.2.13']),
        ('edge.site1', 100, ['192.0.2.11']),
        ('edge.site2', 100, ['192.0.2.12']),
    ]
    v6 = resolve_members(group(type='AAAA', members=[], discover={'regex': r'^edge\.'}), index)
    assert [(m.name, m.addresses) for m in v6] == [('edge.site3', ['2001:db8::13'])]


def test_decide_failover_multivalue_and_all_down():
    index = index_records(records((f'edge.site1.{ZONE}', 'A', '192.0.2.11', False), (f'edge.site2.{ZONE}', 'A', '192.0.2.12', False)), ZONE)
    g = group()
    members = resolve_members(g, index)
    assert decide(g, members, {'192.0.2.11', '192.0.2.12'}, set()) == ({'192.0.2.11'}, 'member=edge.site1')
    assert decide(g, members, {'192.0.2.12'}, {'192.0.2.11'}) == ({'192.0.2.12'}, 'member=edge.site2')
    mv = group(mode='multivalue')
    assert decide(mv, members, {'192.0.2.11', '192.0.2.12'}, set())[0] == {'192.0.2.11', '192.0.2.12'}
    assert decide(mv, members, {'192.0.2.12'}, set())[0] == {'192.0.2.12'}
    # Nobody healthy: keep what is published, or publish everything when nothing is
    assert decide(g, members, set(), {'192.0.2.12'}) == ({'192.0.2.12'}, 'all-down-keep')
    assert decide(g, members, set(), set()) == ({'192.0.2.11', '192.0.2.12'}, 'all-down-publish-all')
    assert decide(group(whenAllDown='all'), members, set(), {'192.0.2.12'})[0] == {'192.0.2.11', '192.0.2.12'}
    # preempt=false sticks to the current healthy member after a failover
    sticky = group(preempt=False)
    assert decide(sticky, members, {'192.0.2.11', '192.0.2.12'}, {'192.0.2.12'}) == ({'192.0.2.12'}, 'sticky')


def test_may_switch_now():
    healthy = {'192.0.2.11', '192.0.2.12'}
    # current address dead: switch immediately even right after the last switch
    assert may_switch_now({'192.0.2.11'}, {'192.0.2.12'}, {'192.0.2.12'}, last_switch=990, now=1000, min_interval=60)
    # fail-back / addition while everything published is healthy: wait for minSwitchInterval
    assert not may_switch_now({'192.0.2.12'}, {'192.0.2.11'}, healthy, last_switch=990, now=1000, min_interval=60)
    assert may_switch_now({'192.0.2.12'}, {'192.0.2.11'}, healthy, last_switch=900, now=1000, min_interval=60)


def test_plan_operations_minimal():
    g = group()
    recs = records(
        (f'edge.{ZONE}', 'A', '192.0.2.11', False),
        (f'edge.{ZONE}', 'A', '192.0.2.12', False),
        (f'edge.{ZONE}', 'A', '192.0.2.13', True),
    )
    assert plan_operations(g, recs[:1], {'192.0.2.11'}) == []
    ops = plan_operations(g, recs, {'192.0.2.11', '192.0.2.13', '192.0.2.14'})
    assert ops == [
        {'action': 'create', 'name': 'edge', 'type': 'A', 'content': '192.0.2.14', 'ttl': 60, 'disabled': False},
        {'action': 'update', 'id': 3, 'ttl': 60, 'disabled': False},
        {'action': 'delete', 'id': 2},
    ]
    stale_ttl = [dict(recs[0], ttl=3600)]
    assert plan_operations(g, stale_ttl, {'192.0.2.11'}) == [{'action': 'update', 'id': 1, 'ttl': 60, 'disabled': False}]


# --- controller against the Poweradmin mock ----------------------------------------------------------------


def test_failover_switch_hysteresis_and_failback():
    clock = FakeClock()
    prober = Prober({'192.0.2.11': True, '192.0.2.12': True})
    with MockPoweradmin() as pa:
        z = zone_with_members(pa)
        fo = make(pa, [group()], prober, clock)
        fo.tick()
        assert published(pa, z) == ['192.0.2.11']
        assert ('192.0.2.11', f'edge.site1.{ZONE}') in prober.calls  # Host header = member FQDN
        s0 = serial(pa, z)

        # site1 fails twice: below fall=3, nothing changes
        prober.up['192.0.2.11'] = False
        for _ in range(2):
            clock.advance(15)
            fo.tick()
        assert published(pa, z) == ['192.0.2.11']
        clock.advance(15)
        fo.tick()  # third failure -> down -> switch to site2 at once
        assert published(pa, z) == ['192.0.2.12']
        assert serial(pa, z) == s0 + 1  # one bulk call, one serial bump for the sync daemon

        # site1 recovers: rise=2, then fail-back waits for minSwitchInterval (60s since the switch)
        prober.up['192.0.2.11'] = True
        clock.advance(15)
        fo.tick()
        clock.advance(15)
        fo.tick()  # healthy again, but only 30s after the switch
        assert published(pa, z) == ['192.0.2.12']
        clock.advance(15)
        fo.tick()
        clock.advance(15)
        fo.tick()  # 60s after the switch
        assert published(pa, z) == ['192.0.2.11']
        # no further writes once settled
        writes = len(bulk_calls(pa))
        for _ in range(3):
            clock.advance(15)
            fo.tick()
        assert len(bulk_calls(pa)) == writes


def test_multivalue_discovery_add_node_and_all_down_keep():
    clock = FakeClock()
    prober = Prober({'192.0.2.11': True, '192.0.2.12': True, '192.0.2.13': True})
    g = group(mode='multivalue', members=[], discover={'regex': r'^edge\.[a-z0-9-]+$'}, check={'fall': 1, 'rise': 1, 'timeout': '2s'})
    with MockPoweradmin() as pa:
        z = zone_with_members(pa)
        fo = make(pa, [g], prober, clock)
        fo.tick()
        assert published(pa, z) == ['192.0.2.11', '192.0.2.12']
        # a third node is added in Poweradmin only: picked up without config changes
        pa.add(z, f'edge.site3.{ZONE}', 'A', '192.0.2.13')
        clock.advance(61)
        fo.tick()
        assert published(pa, z) == ['192.0.2.11', '192.0.2.12', '192.0.2.13']
        # everything unreachable (e.g. the checker lost connectivity): keep the published set
        prober.up = {}
        clock.advance(61)
        fo.tick()
        assert published(pa, z) == ['192.0.2.11', '192.0.2.12', '192.0.2.13']


def test_dry_run_never_writes():
    clock = FakeClock()
    prober = Prober({'192.0.2.12': True})
    with MockPoweradmin() as pa:
        z = zone_with_members(pa)
        fo = make(pa, [group()], prober, clock, dry_run=True)
        for _ in range(3):
            fo.tick()
            clock.advance(15)
        assert bulk_calls(pa) == [] and published(pa, z) == []


def test_cname_conflict_is_refused():
    clock = FakeClock()
    with MockPoweradmin() as pa:
        z = zone_with_members(pa, extra=[(f'edge.{ZONE}', 'CNAME', f'edge.site1.{ZONE}')])
        fo = make(pa, [group()], Prober({'192.0.2.11': True}), clock)
        fo.tick()
        assert bulk_calls(pa) == [] and published(pa, z) == []


def test_bulk_errors_surface():
    with MockPoweradmin() as pa:
        z = pa.add_zone(ZONE)
        client = Poweradmin(pa.url, pa.api_key)
        with pytest.raises(PoweradminError, match='Record not found'):
            client.bulk(z, [{'action': 'delete', 'id': 999}])


# --- real HTTP probe ---------------------------------------------------------------------------------------


def test_probe_sends_host_header_and_checks_status():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('Host')))
            self.send_response(200 if self.path == '/healthz' else 503)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_port
        assert probe('127.0.0.1', Check(port=port, path='/healthz', timeout=2, interval=15), 'edge.site1.example.com')
        assert not probe('127.0.0.1', Check(port=port, path='/down', timeout=2, interval=15), 'edge.site1.example.com')
        assert seen[0] == ('/healthz', 'edge.site1.example.com')
    finally:
        server.shutdown()
    # nothing listening
    assert not probe('127.0.0.1', Check(port=port, timeout=1, interval=15), 'x.example.com')
