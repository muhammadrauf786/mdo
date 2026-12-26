"""Managed gateway disconnects using real xwork, HTTP and isolated local authority."""
import argparse
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import socket
import tempfile
import threading

from test_online_model_auth_retry import PROBE, ROOT, write_site, run_probe


class Gateway(BaseHTTPRequestHandler):
    cases = ['upload', 'tool-start', 'tool-result', 'accepted', 'race', 'legacy', 'drain', 'unknown', 'hook-stop', 'deadline']
    keys = {}
    posts = Counter()
    probes = Counter()
    generations = Counter()
    tool_input = None
    protocol_version = 'HTTP/1.0'

    def log_message(self, *_):
        pass

    def reply(self, status, value):
        raw = json.dumps(value).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        assert self.path == '/api/v1/ai/request-status'
        key = self.headers['Idempotency-Key']
        name = self.keys[key]
        assert self.headers['Authorization'] == 'Bearer expired-fixture-token'
        self.probes[name] += 1
        if name == 'legacy':
            return self.reply(404, {})
        if name == 'upload' and self.probes[name] == 1:
            return self.reply(503, {})
        state = 'settled' if name == 'accepted' else 'absent'
        data = dict(state=state, key='mismatch' if name == 'unknown' else key)
        if name == 'accepted':
            data['request_id'] = 'b' * 32
        self.reply(200, dict(code=0, data=data))

    def do_POST(self):
        assert self.path == '/api/v1/ai/chat/completions'
        key = self.headers['Idempotency-Key']
        assert key and re.fullmatch('[a-f0-9]{32}', key)
        if key not in self.keys:
            self.keys[key] = self.cases[len(self.keys)]
        name = self.keys[key]
        self.posts[name] += 1
        n = self.posts[name]
        if name == 'upload' and n == 1:
            assert int(self.headers['Content-Length']) > 150000
            self.rfile.read(256)
        else:
            data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            if name == 'tool-start':
                assert data['messages'][-1]['content'] == 'tool'
                call = dict(id='read-once', type='function',
                            function=dict(name='read', arguments=json.dumps(dict(path='once.txt'))))
                return self.reply(200, dict(id='chatcmpl-tool', model='ornith-1.5-35b', choices=[
                    dict(index=0, message=dict(role='assistant', content=None, tool_calls=[call]),
                         finish_reason='tool_calls')]))
            if name == 'tool-result':
                assert data['messages'][-1]['role'] == 'tool'
                assert data['messages'][-1]['tool_call_id'] == 'read-once'
                assert 'reconnect-probe' in str(data['messages'][-1]['content']), str(data['messages'][-1]['content'])[:150]
                if n == 1:
                    Gateway.tool_input = data
                else:
                    assert Gateway.tool_input == data
            else:
                assert data['messages'][-1]['content'] == ('x' * 159999 if name == 'upload' else name)
        if n == 1:
            if name == 'drain':
                return self.reply(503, dict(error=dict(code='gateway_draining', message='restart')))
            if name == 'accepted':
                self.generations[name] += 1
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if name == 'race':
            return self.reply(409, dict(error=dict(code='request_already_exists', message='existing')))
        self.generations[name] += 1
        self.reply(200, dict(id='chatcmpl-test', model='ornith-1.5-35b', choices=[
            dict(index=0, message=dict(role='assistant', content='completed'), finish_reason='stop')]))


def run(host, retries):
    Gateway.keys.clear()
    Gateway.posts.clear()
    Gateway.probes.clear()
    Gateway.generations.clear()
    Gateway.tool_input = None
    with ThreadingHTTPServer(('127.0.0.1', 0), Gateway) as peer:
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix='reconnect-', dir=ROOT/'.build') as temp:
                base = Path(temp)
                site = base/'site'
                write_site(site)
                workspace = base/'workspace'
                workspace.mkdir()
                (workspace/'once.txt').write_text('reconnect-probe', encoding='utf8')
                defaults = site/'default-home/config/defaults.json'
                config = json.loads(defaults.read_bytes())
                config['settings']['agent']['recovery_retries'] = retries
                defaults.write_text(json.dumps(config), encoding='utf8')
                (site/'online-model-run.h').write_bytes((ROOT/'tests/fixtures/online-model-run.h').read_bytes())
                (site/'probe.c').write_text('#define MDO_RECONNECT_FIXTURE 1\n' + PROBE, encoding='utf8')
                output = run_probe(host, site, base/'home',
                    {'MDO_AUTH_FIXTURE_ORIGIN': f'http://127.0.0.1:{peer.server_port}',
                     'MDO_RECONNECT_ROOT': str(workspace)}, timeout_seconds=40)
        finally:
            peer.shutdown()
    print(output[output.find('case='):output.find('probe_done=')])
    assert 'probe_done=1' in output and 'bad_result=1' not in output, output[-1500:]
    for name in Gateway.cases:
        if name == 'tool-start':
            assert Gateway.posts[name] == 1 and not Gateway.probes[name]
            continue
        case = 'tool' if name == 'tool-result' else name
        row = next(line for line in output.splitlines() if line.startswith('case=' + case + ' '))
        fields = dict(pair.split('=', 1) for pair in row.split())
        assert fields['acquired'] == fields['released'], row
        assert Gateway.posts[name] == (2 if name in ('upload', 'legacy', 'drain', 'race','tool-result') else 1), row
        assert Gateway.probes[name] == (2 if name == 'upload' else 0 if name in ('hook-stop','deadline') else 1), row
        if name == 'unknown':
            assert fields['result'] == '-1' and fields['kind'] == 'request_unconfirmed', row
        elif name in ('accepted','race'):
            assert fields['result'] == '-1' and fields['kind'] == 'request_pending', row
        elif name in ('deadline','hook-stop'):
            assert fields['result'] != '0', row
        else:
            assert fields['result'] == '0' and int(fields['retries']) > 0, row
    assert Gateway.generations == Counter(['upload','accepted','legacy','drain','tool-result'])
    print(f'PASS retries={retries}: upload, outage, tool reuse, receipt, race, legacy gateway, drain, invalid receipt, stop, deadline')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', type=Path, default=ROOT/'.build/host/xs.exe')
    args = parser.parse_args()
    for retries in (0, 10):
        run(args.host.resolve(), retries)
