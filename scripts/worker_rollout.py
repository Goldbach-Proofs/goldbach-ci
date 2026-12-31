#!/usr/bin/python3 -I
import base64
import fcntl
import http.client
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tarfile
import time
import tomllib
from datetime import datetime
from pathlib import Path

REPO = 'Goldbach-Proofs/goldbach-ci'
ROOT = Path('/var/lib/goldbach-worker-release')
CONFIG = Path('/etc/goldbach-ci-v4/worker-release.toml')
SYSTEM = Path('/etc/systemd/system')


def approved(run, sha):
    return (run['head_sha'] == sha and run['event'] == 'push' and run['head_branch'] == 'main'
            and run['status'] == 'completed' and run['conclusion'] == 'success'
            and run['path'] == '.github/workflows/worker-release.yml'
            and isinstance(run['head_repository'], dict) and run['head_repository']['full_name'] == REPO)


def matches(events, call, builds):
    if set(events) != {'started', 'plan', 'finished'} or events['finished'] != call:
        return False
    if any(e['path'] != 'formal' or e['invocation_key'] != call['invocation_key'] or
           [e['checker_build'], e['replay_worker_build']] != builds for e in events.values()):
        return False
    plan, report = call['plan'], call['report']
    if not plan or not report or events['plan']['plan'] != plan:
        return False
    modules = plan['modules']
    return (call['termination'] == 'exit' and call['exit_code'] == 0 and call['report_status'] == 'captured'
            and report['schema_version'] == 2 and report['matches_goal'] is True
            and report['module_outcome'] == report['outcome'] == 'verified' and report['code'] == 'matched'
            and all(m['state'] in ('replayed', 'reused') for m in report['modules'])
            and all(re.fullmatch('[0-9a-f]{64}', x or '') for x in (plan['digest'], call['goal_binding']))
            and any(m['role'] == 'entry' and m['target'] is True for m in modules)
            and len({m['key'] for m in modules}) == len(modules) == plan['module_count'] == len(report['modules'])
            and {(m['key'], m['artifact']) for m in modules} == {(m['key'], m['artifact']) for m in report['modules']})


def rollout(run):
    def require(step, *args):
        if run(step, *args) is not True:
            raise RuntimeError(f'{step} 未确认，停止发布')

    require('master')
    targets = run('inventory')
    if not isinstance(targets, list) or not targets or not all(
        isinstance(t, str) and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}', t) for t in targets
    ) or len(set(targets)) != len(targets):
        raise ValueError('正式实例清单为空、重复或无效')
    for target in targets:
        require('prepare', target)
    for target in targets:
        require('master')
        require('capacity', target)
        try:
            for step in ('drain', 'switch', 'health', 'resume', 'audit', 'commit'):
                require(step, target)
        except BaseException:
            require('restore', target)
            raise


def cmd(*args, timeout=60, data=None, cwd=None):
    return subprocess.run(args, input=data, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=timeout, check=True, cwd=cwd).stdout.strip()


def candidate():
    def api(path):
        return json.loads(cmd('gh', 'api', f'repos/{REPO}/{path}'))

    branch = api('branches/main')
    sha = branch['commit']['sha']
    if not branch['protected'] or not re.fullmatch('[0-9a-f]{40}', sha):
        raise RuntimeError('需要受保护的 main')
    runs = api(f'actions/workflows/worker-release.yml/runs?event=push&branch=main&head_sha={sha}')['workflow_runs']
    if runs and approved(runs[0], sha):
        return sha
    raise RuntimeError('当前 main 尚未通过发布检查')


def atomic(path, text):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)
    directory = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def wait_for(predicate, seconds=90):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError('发布条件未满足')
        time.sleep(5)


SQL = """
SELECT jsonb_build_array(audit, jsonb_object_agg(e.event_kind, e.call_json::jsonb))
FROM (SELECT id, attempts, target_id, result_json::jsonb->'_leck_audit' audit
      FROM jobs WHERE id=:'job' AND attempts=:'attempt' AND kind='verify' AND stage='accepted') j
JOIN leck_observation_events e ON e.job_id=j.id AND e.attempt=j.attempts AND e.revision_id=j.target_id
WHERE e.call_json::jsonb->>'invocation_key'=audit->'admission'->>'adopted'
AND audit->'admission'->>'state'='accepted' AND audit->'admission'->>'revision_key'=target_id::text
AND audit->'admission'->>'attempt'=attempts::text GROUP BY audit HAVING count(*)=3;
"""


class Release:
    def __init__(self, config, sha):
        self.cfg = config
        self.sha = sha
        self.slot = ROOT / sha
        self.pending = ROOT / 'pending'
        self.changed = False
        self.workers = config['workers']
        if not self.workers or not all(re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}', t) for t in self.workers):
            raise ValueError('实例名不合法')
        self.builds = config['builds']
        if len(self.builds) != 2 or not all(re.fullmatch('[a-f0-9]{64}', h) for h in self.builds):
            raise ValueError('成对工具链摘要无效')
        if len(set(self.workers.values())) != len(self.workers) or not all(
            re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9_.-]*', w) for w in self.workers.values()
        ):
            raise ValueError('实例与 Worker ID 必须一一对应')

    def api(self, path, body=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.cfg['master_port'], timeout=10)
        credential = Path(os.environ['CREDENTIALS_DIRECTORY']) / 'admin'
        try:
            conn.request('GET' if body is None else 'POST', '/api/admin/v1/' + path,
                         None if body is None else json.dumps(body),
                         {'Authorization': 'Bearer ' + credential.read_text().strip(), 'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f'Master HTTP {response.status}')
            return json.load(response)
        finally:
            conn.close()

    def query(self, job, attempt):
        return cmd('psql', '-XAtq', '-v', 'ON_ERROR_STOP=1', '-v', f'job={job}', '-v', f'attempt={attempt}',
                   data='BEGIN READ ONLY; SET LOCAL statement_timeout=3000;\n' + SQL + '\nROLLBACK;', timeout=10)

    def master(self):
        cap = self.api('worker-release')
        if not 0 <= cap['pending_bytes'] < cap['limit_bytes'] / 2 or candidate() != self.sha:
            raise RuntimeError('积压超过预算或主线已变化')
        self.query('', 0)

    def rows(self):
        return {r['worker_id']: r for r in self.api('workers')}

    def capacity(self, target):
        rows = self.rows()
        w = rows[self.workers[target]]

        def idle(row):
            return (row['status'] == 'online' and not row['drain_requested'] and row['trust'] == 'trusted'
                    and row['tier'] == w['tier'] and not row['active_job_id'] and not row['active_sandboxes']
                    and abs(time.time() - datetime.fromisoformat(row['last_heartbeat_at']).timestamp()) < 45)

        host = self.cfg.get('hosts', {}).get(target, socket.gethostname().split('.')[0])
        if w['hostname'] != host or w['tier'] == 'background_build' or not idle(w) or not any(r != w and idle(r) for r in rows.values()):
            raise RuntimeError('本机实例非空闲或同层无备用容量')

    def evidence(self, target):
        with sqlite3.connect(Path(self.cfg['master_db']).as_uri() + '?mode=ro', uri=True, timeout=2) as db:
            row = db.execute("SELECT job_id, attempt FROM jobs WHERE worker_id=? AND kind='verify_proof' "
                             "AND verdict='accepted' AND julianday(started_at)>julianday(?,'unixepoch') "
                             'ORDER BY finished_at LIMIT 1', (self.workers[target], self.since)).fetchone()
            if row is None:
                return False
            payload = self.query(*row)
            if not payload:
                return False
            audit, events = json.loads(payload)
            decision = audit['admission']
            key = decision['adopted']
            call, = [c for c in audit['checker']['calls'] if c['invocation_key'] == key]
            if (not matches(events, call, self.builds) or not decision['registered_goal_sha256']
                    or decision['registered_goal_sha256'] != call['registered_goal_sha256']):
                raise RuntimeError('真实核验报告与采纳记录不一致')
            return db.execute("SELECT count(*) FROM web_outbox WHERE job_id=? AND event_type='leck_observation' "
                              "AND delivered_at IS NOT NULL AND last_error='' AND event_id IN (?,?,?)",
                              (row[0], *(f'{key}:{k}' for k in events))).fetchone()[0] == 3

    def audit(self, target):
        def check():
            if self.show(target, 'MainPID') != self.pid or self.show(target, 'ActiveState') != 'active':
                raise RuntimeError('等待审计期间进程发生变化')
            return self.evidence(target)
        wait_for(check, 900)

    def unit(self, target):
        return f'goldbach-ci-worker@{target}.service'

    def override(self, target):
        return SYSTEM / (self.unit(target) + '.d') / '90-audit-release.conf'

    def node(self, target, action, **options):
        host = self.cfg.get('hosts', {}).get(target)
        if host is None:
            return self.local(target, action, **options)
        if not re.fullmatch('[a-zA-Z0-9][a-zA-Z0-9-]*', host):
            raise ValueError('节点名不合法')
        request = dict(target=target, worker=self.workers[target], sha=self.sha, action=action,
                       builds=self.builds, options=options)
        return json.loads(cmd('ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                              '-o', 'ConnectTimeout=10', host, 'sudo -n /usr/local/libexec/goldbach-worker-node',
                              data=json.dumps(request), timeout=900))

    def local(self, target, action, **options):
        path = self.override(target)
        if action == 'show':
            return cmd('systemctl', 'show', self.unit(target), '-p', options['key'], '--value')
        if action == 'read':
            return path.read_text() if path.exists() else None
        if action == 'process':
            proc = Path('/proc') / self.show(target, 'MainPID')
            return ((proc / 'cwd').resolve() == self.slot and
                    b'GOLDBACH_LECK_OBSERVATION=1' in (proc / 'environ').read_bytes().split(b'\0'))
        if action == 'prepare':
            if 'archive' in options:
                self.build(options['archive'])
            self.preflight(target)
            return socket.gethostname().split('.')[0]
        if action == 'apply':
            text = options['text']
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(exist_ok=True)
                atomic(path, text)
            self.restart(target)
            return
        raise ValueError('不支持的节点操作')

    def show(self, target, key):
        return self.node(target, 'show', key=key)

    def prepare(self, target):
        host = self.cfg.get('hosts', {}).get(target)
        options = {}
        if host:
            archive = subprocess.check_output(['git', 'archive', '--format=tar.gz', self.sha], cwd=self.slot, timeout=60)
            options['archive'] = base64.b64encode(archive).decode()
        if self.node(target, 'prepare', **options) != (host or socket.gethostname().split('.')[0]):
            raise RuntimeError('预检主机不符')

    def preflight(self, target):
        template = SYSTEM / 'goldbach-ci-worker@.service'
        overrides = self.show(target, 'DropInPaths').split()
        expected = self.override(target)
        allowed = {str(expected)} if expected.exists() else set()
        slice_dropin = SYSTEM / 'goldbach-ci-worker@.service.d/10-slice.conf'
        if (str(slice_dropin) in overrides and not slice_dropin.is_symlink() and slice_dropin.is_file() and
                slice_dropin.read_bytes() == b'[Service]\nSlice=goldbach-ci.slice\nMemoryAccounting=yes\n'
                b'CPUAccounting=yes\nMemoryMin=64M\nCPUWeight=500\n'):
            allowed.add(str(slice_dropin))
        if (self.show(target, 'FragmentPath') != str(template) or
                template.read_bytes() != (self.slot / 'deploy/systemd' / template.name).read_bytes() or
                len(overrides) != len(allowed) or set(overrides) != allowed or
                self.show(target, 'NeedDaemonReload') != 'no' or self.show(target, 'ActiveState') != 'active'):
            raise RuntimeError('不支持自定义或未加载的服务定义')
        check = cmd('systemd-run', '--quiet', '--wait', '--pipe', '--collect', '-p',
                    f'EnvironmentFile=/etc/goldbach-ci-v4/workers/{target}.env', '-p',
                    f'EnvironmentFile={self.slot}/audit.env', '-p', f'WorkingDirectory={self.slot}',
                    self.slot / '.venv/bin/goldbach-ci', 'worker', 'check', '--config',
                    '/etc/goldbach-ci-v4/worker.toml', timeout=180)
        if (not re.search(rf'worker_id={re.escape(self.workers[target])} tier=(?!background_build )\S+ trust=trusted\b', check) or
                f'plan=1 report=2 leck={self.builds[0]} leck-worker={self.builds[1]}' not in check):
            raise RuntimeError('预检身份或工具链不符')

    def set_drain(self, target, flag):
        worker = self.workers[target]
        reply = self.api(f'workers/{worker}/drain', {'drain': flag})
        if reply != {'worker_id': worker, 'drain_requested': flag}:
            raise RuntimeError('排空状态未确认')
        if flag:
            def idle():
                row = self.rows()[worker]
                with sqlite3.connect(Path(self.cfg['master_db']).as_uri() + '?mode=ro', uri=True) as db:
                    leased = db.execute('SELECT 1 FROM jobs WHERE worker_id=? AND finished_at IS NULL LIMIT 1',
                                        (worker,)).fetchone()
                return row['drain_requested'] and not row['active_job_id'] and not row['active_sandboxes'] and not leased
            wait_for(idle, 180)

    def drain(self, target):
        old = self.node(target, 'read')
        self.changed = True
        atomic(self.pending, json.dumps({'target': target, 'sha': self.sha, 'old': old,
                                         'host': self.cfg.get('hosts', {}).get(target), 'worker': self.workers[target]}))
        self.set_drain(target, True)

    def restart(self, target):
        cmd('systemctl', 'daemon-reload')
        cmd('systemctl', 'restart', self.unit(target), timeout=180)
        self.started = time.time()

    def switch(self, target):
        self.node(target, 'apply', text=self.definition())
        self.started = time.time()

    def definition(self):
        return (f'[Service]\nWorkingDirectory={self.slot}\nEnvironmentFile={self.slot}/audit.env\n'
                f'ExecStart=\nExecStart={self.slot}/.venv/bin/goldbach-ci worker run '
                '--config /etc/goldbach-ci-v4/worker.toml\n')

    def heartbeat(self, target):
        row = self.rows()[self.workers[target]]
        return (self.show(target, 'ActiveState') == 'active' and row['status'] == 'draining'
                and datetime.fromisoformat(row['last_heartbeat_at']).timestamp() > self.started)

    def health(self, target):
        wait_for(lambda: self.heartbeat(target), 180)
        self.pid = self.show(target, 'MainPID')
        if not self.node(target, 'process'):
            raise RuntimeError('进程槽位或采集开关不匹配')

    def resume(self, target):
        self.since = time.time()
        self.set_drain(target, False)

    def commit(self, target):
        if self.show(target, 'MainPID') != self.pid or self.rows()[self.workers[target]]['status'] != 'online':
            raise RuntimeError('采集期间进程发生变化')
        self.master()
        atomic(ROOT / ('ok-' + target), self.marker(target))
        self.pending.unlink()
        self.changed = False

    def restore(self, target):
        if not self.pending.exists():
            return
        saved = json.loads(self.pending.read_text())
        if saved['target'] != target:
            raise RuntimeError('恢复目标不一致')
        if saved['worker'] != self.workers[target] or saved['host'] != self.cfg.get('hosts', {}).get(target):
            raise RuntimeError('恢复清单发生变化')
        if saved.get('restoring') or self.node(target, 'read') != saved['old']:
            self.set_drain(target, True)
            atomic(self.pending, json.dumps({**saved, 'restoring': True}))
            self.node(target, 'apply', text=saved['old'])
            self.started = time.time()
            wait_for(lambda: self.heartbeat(target), 180)
        self.set_drain(target, False)
        (ROOT / ('ok-' + target)).unlink(missing_ok=True)
        self.pending.unlink()

    def marker(self, target):
        return json.dumps([self.sha, self.workers[target], self.cfg.get('hosts', {}).get(target), self.builds])

    def current(self, target):
        marker = ROOT / ('ok-' + target)
        if not marker.exists() or marker.read_text() != self.marker(target):
            return False
        if self.node(target, 'read') != self.definition() or not self.node(target, 'process'):
            raise RuntimeError('已验收实例运行状态漂移')
        return True

    def run(self, step, *args):
        print(step, *args, flush=True)
        if step == 'inventory':
            return self.targets
        getattr(self, step)(*args)
        return True

    def build(self, archive=None):
        if self.slot.exists():
            if (self.slot / '.ready').read_text() != self.sha:
                raise RuntimeError('候选构建未完成')
            return
        if archive is None:
            cmd('git', 'clone', '--single-branch', '--branch', 'main', '--depth=1',
                f'https://github.com/{REPO}.git', self.slot, timeout=180)
            if cmd('git', 'rev-parse', 'HEAD', cwd=self.slot) != self.sha:
                raise RuntimeError('拉取时主线发生变化')
        else:
            self.slot.mkdir()
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(archive)), mode='r:gz') as source:
                if source.pax_headers.get('comment') != self.sha:
                    raise RuntimeError('归档与主线不一致')
                source.extractall(self.slot, filter='data')
        cmd('uv', 'sync', '--locked', '--no-dev', '--no-editable', cwd=self.slot, timeout=600)
        atomic(self.slot / 'audit.env', 'GOLDBACH_LECK_OBSERVATION=1\n')
        atomic(self.slot / '.ready', self.sha)


def main():
    with (ROOT / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = tomllib.loads(CONFIG.read_text())
        pending = ROOT / 'pending'
        blocked = ROOT / 'blocked'
        if pending.exists():
            saved = json.loads(pending.read_text())
            atomic(blocked, 'interrupted')
            Release(config, saved['sha']).restore(saved['target'])
        if blocked.exists():
            raise RuntimeError('上次发布异常，需人工核查后解除阻断')
        sha = candidate()
        release = Release(config, sha)
        release.targets = [t for t in release.workers if not release.current(t)]
        if not release.targets:
            return
        release.build()
        try:
            rollout(release.run)
        except BaseException:
            if release.pending.exists() or release.changed:
                atomic(blocked, sha)
            raise


def node_main():
    request = json.load(sys.stdin)
    config = tomllib.loads(CONFIG.read_text())
    sha, target = request['sha'], request['target']
    if not re.fullmatch('[a-f0-9]{40}', sha) or config.get('hosts'):
        raise ValueError('节点配置或版本不合法')
    release = Release(config, sha)
    if request['worker'] != release.workers[target] or request['builds'] != release.builds:
        raise ValueError('节点清单或工具链不一致')
    action, options = request['action'], request['options']
    if action == 'show' and options['key'] not in {'MainPID', 'ActiveState', 'DropInPaths', 'FragmentPath', 'NeedDaemonReload'}:
        raise ValueError('不支持的服务属性')
    if action == 'apply' and options['text'] is not None:
        match = re.search(r'WorkingDirectory=.+/([0-9a-f]{40})\n', options['text'])
        if not match or options['text'] != Release(config, match[1]).definition():
            raise ValueError('只允许标准发布配置')
        if (ROOT / match[1] / '.ready').read_text() != match[1]:
            raise RuntimeError('未完成构建')
    with (ROOT / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        print(json.dumps(release.local(target, action, **options)))


if __name__ == '__main__':
    if Path(sys.argv[0]).name == 'goldbach-worker-node':
        node_main()
    else:
        main()
