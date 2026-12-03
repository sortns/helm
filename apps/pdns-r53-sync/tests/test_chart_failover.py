"""Chart: the optional failover Deployment renders a config the failover command accepts."""

import pytest
from test_chart import BASE, CHART, pytestmark, render, render_error  # noqa: F401

from pa_sync.failover import FailoverSettings

GROUPS = '''
failover:
  enabled: true
  groups:
    - name: edge
      members: [{name: edge.site1, priority: 10}, {name: edge.site2, priority: 20}]
      check: {scheme: https, hostHeader: health.example.com, interval: 10s, timeout: 3s}
    - name: api
      type: AAAA
      mode: multivalue
      discover: {regex: '^api\\.[a-z0-9-]+$'}
'''


@pytest.fixture
def values(tmp_path):
    path = tmp_path / 'values.yaml'
    path.write_text(GROUPS)
    return str(path)


def by_kind(docs, kind):
    return {name: d for (k, name), d in docs.items() if k == kind}


def test_disabled_by_default():
    docs = render('--set', 'secretEnv.existingSecret=dns-sync')
    assert not any('failover' in name for _, name in docs)


def test_failover_deployment_invariants(values, tmp_path):
    docs = render('-f', values, '--set', 'secretEnv.existingSecret=dns-sync', '--set', 'serviceMonitor.enabled=true',
                  '--set', 'networkPolicy.enabled=true', '--set', 'prometheusRule.enabled=true')
    deps = by_kind(docs, 'Deployment')
    sync, fo = deps['dns-sync-pdns-r53-sync'], deps['dns-sync-pdns-r53-sync-failover']
    assert fo['spec']['replicas'] == 1 and fo['spec']['strategy'] == {'type': 'Recreate'}
    # selectors must not overlap, or the sync Service/NetworkPolicy would pick up failover pods
    s_sel, f_sel = sync['spec']['selector']['matchLabels'], fo['spec']['selector']['matchLabels']
    assert s_sel['app.kubernetes.io/name'] != f_sel['app.kubernetes.io/name']
    assert not set(s_sel.items()) <= set(fo['spec']['template']['metadata']['labels'].items())
    pod = fo['spec']['template']['spec']
    c = pod['containers'][0]
    assert c['args'] == ['failover']
    env = {e['name']: e.get('value') for e in c['env']}
    assert env['PA_FAILOVER_DRY_RUN'] == 'true'
    assert not any(k.startswith('AWS') or k == 'PA_SYNC_HOSTED_ZONE_ID' for k in env)
    secret_vol = next(v for v in pod['volumes'] if v['name'] == 'secret-env')
    assert [i['key'] for i in secret_vol['secret']['items']] == ['POWERADMIN_API_KEY']
    assert c['readinessProbe']['httpGet']['path'] == '/readyz'
    assert 'dns-sync-pdns-r53-sync-failover' in by_kind(docs, 'Service')
    assert 'dns-sync-pdns-r53-sync-failover' in by_kind(docs, 'ServiceMonitor')
    np = by_kind(docs, 'NetworkPolicy')['dns-sync-pdns-r53-sync-failover']
    probe_rule = np['spec']['egress'][-1]
    assert sorted(p['port'] for p in probe_rule['ports']) == [80, 443]
    rules = by_kind(docs, 'PrometheusRule')['dns-sync-pdns-r53-sync']['spec']['groups'][0]['rules']
    assert {'PdnsFailoverAllDown', 'PdnsFailoverStale', 'PdnsFailoverPoweradminErrors'} <= {r['alert'] for r in rules}

    # the rendered config is accepted by the failover command
    cfg = tmp_path / 'failover.yaml'
    cfg.write_text(by_kind(docs, 'ConfigMap')['dns-sync-pdns-r53-sync-failover']['data']['failover.yaml'])
    environ = {k: v for k, v in env.items() if v is not None}
    environ['PA_FAILOVER_CONFIG'] = str(cfg)
    s = FailoverSettings.from_env(environ)
    assert [g.key for g in s.groups] == ['edge/A', 'api/AAAA']
    assert s.groups[0].check.port == 443 and s.groups[0].check.host_header == 'health.example.com'
    assert s.groups[1].mode == 'multivalue' and s.groups[1].discover.pattern == r'^api\.[a-z0-9-]+$'


def test_existing_secret_key_mapping(values):
    docs = render('-f', values, '--set', 'secretEnv.existingSecret=dns-sync',
                  '--set', 'secretEnv.existingSecretKeys.POWERADMIN_API_KEY=pa-key',
                  '--set', 'secretEnv.existingSecretKeys.AWS_ACCESS_KEY_ID=ak',
                  '--set', 'secretEnv.existingSecretKeys.AWS_SECRET_ACCESS_KEY=sk')
    fo = by_kind(docs, 'Deployment')['dns-sync-pdns-r53-sync-failover']
    env = {e['name']: e.get('value') for e in fo['spec']['template']['spec']['containers'][0]['env']}
    assert env['POWERADMIN_API_KEY__FILE'].endswith('/pa-key')


def test_separate_editor_key(values):
    docs = render('-f', values, '--set', 'secretEnv.existingSecret=dns-sync', '--set', 'failover.apiKeySecretKey=PA_EDITOR_KEY')
    deps = by_kind(docs, 'Deployment')
    fo = deps['dns-sync-pdns-r53-sync-failover']['spec']['template']['spec']
    assert [i['key'] for i in next(v for v in fo['volumes'] if v['name'] == 'secret-env')['secret']['items']] == ['PA_EDITOR_KEY']
    env = {e['name']: e.get('value') for e in fo['containers'][0]['env']}
    assert env['POWERADMIN_API_KEY__FILE'].endswith('/PA_EDITOR_KEY')
    # the sync keeps its own key
    sync = deps['dns-sync-pdns-r53-sync']['spec']['template']['spec']['containers'][0]['env']
    assert any(e['name'] == 'POWERADMIN_API_KEY__FILE' and e['value'].endswith('/POWERADMIN_API_KEY') for e in sync)


def _secret_items(pod_spec):
    return [i['key'] for i in next(v for v in pod_spec['volumes'] if v['name'] == 'secret-env')['secret']['items']]


def _env(pod_spec):
    return {e['name']: e.get('value') for e in pod_spec['containers'][0]['env']}


VALUES_SECRETS = ['--set', 'secretEnv.existingSecret=', '--set', 'secretEnv.values.POWERADMIN_API_KEY=ro-key',
                  '--set', 'secretEnv.values.AWS_ACCESS_KEY_ID=ak', '--set', 'secretEnv.values.AWS_SECRET_ACCESS_KEY=sk']


def test_separate_editor_key_from_secret_env_values(values):
    """Without existingSecret the chart builds the Secret from secretEnv.values; the editor key goes to failover only."""
    docs = render('-f', values, *VALUES_SECRETS, '--set', 'secretEnv.values.POWERADMIN_FAILOVER_API_KEY=editor-key',
                  '--set', 'failover.apiKeySecretKey=POWERADMIN_FAILOVER_API_KEY')
    secret = by_kind(docs, 'Secret')['dns-sync-pdns-r53-sync-env']
    assert secret['stringData']['POWERADMIN_FAILOVER_API_KEY'] == 'editor-key'
    deps = by_kind(docs, 'Deployment')
    fo = deps['dns-sync-pdns-r53-sync-failover']['spec']['template']['spec']
    assert _secret_items(fo) == ['POWERADMIN_FAILOVER_API_KEY']
    fo_env = _env(fo)
    assert fo_env['POWERADMIN_API_KEY__FILE'].endswith('/POWERADMIN_FAILOVER_API_KEY')
    assert not any(k.startswith('AWS') for k in fo_env)
    sync = deps['dns-sync-pdns-r53-sync']['spec']['template']['spec']
    assert 'POWERADMIN_FAILOVER_API_KEY' not in _secret_items(sync)
    assert sorted(_secret_items(sync)) == ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'POWERADMIN_API_KEY']
    sync_env = _env(sync)
    assert 'POWERADMIN_FAILOVER_API_KEY__FILE' not in sync_env
    assert sync_env['POWERADMIN_API_KEY__FILE'].endswith('/POWERADMIN_API_KEY')


def test_editor_key_stays_out_of_sync_even_when_failover_disabled():
    docs = render(*VALUES_SECRETS, '--set', 'secretEnv.values.POWERADMIN_FAILOVER_API_KEY=editor-key',
                  '--set', 'failover.apiKeySecretKey=POWERADMIN_FAILOVER_API_KEY')
    sync = by_kind(docs, 'Deployment')['dns-sync-pdns-r53-sync']['spec']['template']['spec']
    assert 'POWERADMIN_FAILOVER_API_KEY' not in _secret_items(sync)
    assert 'POWERADMIN_FAILOVER_API_KEY__FILE' not in _env(sync)


def test_editor_key_mapped_in_existing_secret_keys_is_not_given_to_sync(values):
    docs = render('-f', values, '--set', 'secretEnv.existingSecret=dns-sync',
                  '--set', 'secretEnv.existingSecretKeys.POWERADMIN_API_KEY=pa-ro',
                  '--set', 'secretEnv.existingSecretKeys.AWS_ACCESS_KEY_ID=ak',
                  '--set', 'secretEnv.existingSecretKeys.AWS_SECRET_ACCESS_KEY=sk',
                  '--set', 'secretEnv.existingSecretKeys.AWS_SESSION_TOKEN=pa-editor',
                  '--set', 'failover.apiKeySecretKey=pa-editor')
    deps = by_kind(docs, 'Deployment')
    sync = deps['dns-sync-pdns-r53-sync']['spec']['template']['spec']
    assert 'pa-editor' not in _secret_items(sync)
    assert _secret_items(deps['dns-sync-pdns-r53-sync-failover']['spec']['template']['spec']) == ['pa-editor']


def test_sync_key_name_as_failover_key_means_shared_key(values):
    docs = render('-f', values, *VALUES_SECRETS, '--set', 'failover.apiKeySecretKey=POWERADMIN_API_KEY')
    deps = by_kind(docs, 'Deployment')
    assert _secret_items(deps['dns-sync-pdns-r53-sync-failover']['spec']['template']['spec']) == ['POWERADMIN_API_KEY']
    assert 'POWERADMIN_API_KEY' in _secret_items(deps['dns-sync-pdns-r53-sync']['spec']['template']['spec'])


@pytest.mark.parametrize(
    'args, message',
    [
        (['--set', 'failover.enabled=true'], 'at least one entry in failover.groups'),
        (['--set', 'failover.enabled=true', '--set', 'failover.groups[0].name=edge'], 'members'),
        (['--set', 'failover.enabled=true', '--set', 'failover.groups[0].name=edge', '--set', 'failover.groups[0].members[0].name=a',
          '--set', 'filters.rejectNames[0]=edge'], 'rejectNames'),
        (['--set', 'failover.enabled=true', '--set', 'failover.groups[0].name=edge', '--set', 'failover.groups[0].members[0].name=a',
          '--set', 'failover.groups[0].mode=weighted'], 'mode'),
        (['--set', 'failover.enabled=true', '--set', 'failover.groups[0].name=edge', '--set', 'failover.groups[0].members[0].name=a',
          '--set', 'failover.apiKeySecretKey=POWERADMIN_FAILOVER_API_KEY', '--set', 'secretEnv.existingSecret=',
          '--set', 'secretEnv.values.POWERADMIN_API_KEY=x', '--set', 'secretEnv.values.AWS_ACCESS_KEY_ID=x',
          '--set', 'secretEnv.values.AWS_SECRET_ACCESS_KEY=x'], 'failover.apiKeySecretKey=POWERADMIN_FAILOVER_API_KEY not found in secretEnv.values'),
        (['--set', 'failover.enabled=true', '--set', 'failover.groups[0].name=edge', '--set', 'failover.groups[0].members[0].name=a',
          '--set', 'secretEnv.existingSecret=', '--set', 'secretEnv.values.POWERADMIN_API_KEY=x', '--set', 'secretEnv.values.AWS_ACCESS_KEY_ID=x',
          '--set', 'secretEnv.values.AWS_SECRET_ACCESS_KEY=x', '--set', 'secretEnv.values.POWERADMIN_FAILOVR_KEY=y'],
         'secretEnv.values.POWERADMIN_FAILOVR_KEY is not used'),
    ],
)
def test_rejected_failover_values(args, message):
    assert message in render_error('--set', 'secretEnv.existingSecret=dns-sync', *args)
