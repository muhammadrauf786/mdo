"""Interrupt real streaming responses on loopback, with isolated credentials and Home."""
import argparse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import tempfile
import threading
import time

from test_online_model_auth_retry import PROBE, ROOT, write_site, run_probe


def chunk(delta, finish=None):
    choice = dict(index=0, delta=delta, finish_reason=finish)
    return ('data: ' + json.dumps(dict(id='chatcmpl-test', model='ornith-1.5-35b',
                                       choices=[choice])) + '\n\n').encode()


class Gateway(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_):
        pass

    def reply(self, data, mime='application/json', status=200):
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Content-Type', mime)
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_GET(self):
        assert self.path == '/api/v1/ai/request-status'
        key = self.headers['Idempotency-Key']
        self.server.probes.append(key)
        self.reply(json.dumps(dict(code=0, data=dict(state='absent', key=key))).encode())

    def do_POST(self):
        assert self.path == '/api/v1/ai/chat/completions'
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        last = request['messages'][-1]
        name = 'after-tool' if last['role'] == 'tool' else last['content']
        # The empty-response correction appends an instruction to the original input.
        if any(m.get('content') == 'empty' for m in request['messages']):
            name = 'empty'
        if any(m.get('content') == 'split-batch' for m in request['messages']):
            name = 'split-batch'
        assert request['stream'] and 'unfinished-draft' not in str(request)
        posts = self.server.posts[name]
        posts.append(self.headers['Idempotency-Key'])
        if name == 'split-batch':
            if len(posts) == 1:
                first = dict(index=0, id='unrun', type='function',
                             function=dict(name='read', arguments='{"path":"once.txt"}'))
                bad = dict(index=1, id='broken-call', type='function',
                           function=dict(name='read', arguments='{"path":"bad-fragment"}'))
                duplicate = dict(index=1, function=dict(arguments='{"path":"bad-fragment"}'))
                return self.reply(chunk(dict(tool_calls=[first, bad])) +
                                  chunk(dict(tool_calls=[duplicate]), 'tool_calls') +
                                  b'data: [DONE]\n\n', 'text/event-stream')
            assert all(s not in str(request) for s in ('unrun', 'broken-call', 'bad-fragment'))
            assert str(request).count('invalid JSON arguments') == 1
            if len(posts) == 2:
                assert last['role'] == 'user' and 'No tools in that batch ran.' in last['content']
                assert not any(m['role'] == 'tool' for m in request['messages'])
            else:
                assert last['role'] == 'tool' and last['tool_call_id'] == 'once'
                assert 'read-once' in str(last['content'])
        if name in ('tool','after-tool') and self.server.before_each and len(posts)==1:
            return self.reply(b'{"error":{"code":"service_unavailable"}}', status=503)
        if name == 'tool' or (name == 'split-batch' and len(posts) == 2):
            call = dict(id='once', type='function',
                        function=dict(name='read', arguments=json.dumps(dict(path='once.txt'))))
            choice = dict(index=0, message=dict(role='assistant', content=None, tool_calls=[call]),
                          finish_reason='tool_calls')
            return self.reply(json.dumps(dict(id='chatcmpl-tool', model='ornith-1.5-35b',
                                              choices=[choice])).encode())
        if name == 'after-tool':
            assert last['tool_call_id'] == 'once' and 'read-once' in str(last['content'])
            if len(posts) == 1 or self.server.before_each:
                self.server.tool_body = request
            else:
                assert self.server.tool_body == request
        if len(posts) > 1 and name != 'repeat':
            return self.reply(chunk(dict(content='completed'), 'stop') + b'data: [DONE]\n\n',
                              'text/event-stream')
        if name == 'service':
            return self.reply(b'{"error":{"code":"service_unavailable"}}', status=503)
        if name == 'empty':
            return self.reply(chunk(dict(content=''), 'stop') + b'data: [DONE]\n\n', 'text/event-stream')
        if name == 'eof':
            return self.reply(chunk(dict(content='unfinished-draft')), 'text/event-stream')
        if name != 'before':
            self.send_response(200)
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('X-Request-Id', 'unsafe id' if name == 'unsafe' else 'req.12:ab')
            self.send_header('Transfer-Encoding', 'chunked')
            self.send_header('Connection', 'close')
            self.end_headers()

            def send(data):
                self.wfile.write(f'{len(data):x}\r\n'.encode() + data + b'\r\n')
                self.wfile.flush()

            send(chunk(dict(content='unfinished-draft')))
            if name in ('heartbeat', 'arguments'):
                for index in range(5):
                    time.sleep(.32)
                    if name == 'heartbeat':
                        try:
                            send(b': ping\n\n')
                        except OSError:
                            return
                    else:
                        args = dict(arguments='hidden-argument')
                        call = dict(index=0, function=args)
                        if not index:
                            call.update(id='unfinished', type='function')
                            args.update(name='read', arguments='{"path":"')
                        send(chunk(dict(tool_calls=[call])))
            time.sleep(.05)
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def run(host, ordinary, stream, names):
    with ThreadingHTTPServer(('127.0.0.1', 0), Gateway) as peer, \
            tempfile.TemporaryDirectory(prefix='mdo-stream-') as temp:
        peer.posts = defaultdict(list)
        peer.before_each = ordinary == 1 and 'tool' in names
        peer.probes = []
        threading.Thread(target=peer.serve_forever, daemon=True).start()
        try:
            base = Path(temp)
            site = base/'site'
            write_site(site)
            workspace = base/'workspace'
            workspace.mkdir()
            (workspace/'once.txt').write_text('read-once', encoding='utf8')
            defaults = site/'default-home/config/defaults.json'
            config = json.loads(defaults.read_bytes())
            agent = config['settings']['agent']
            agent.update(recovery_retries=ordinary, model_request_timeout_seconds=1)
            if stream is not None:
                agent['stream_retries'] = stream
            else:
                assert agent.get('stream_retries') == 2
                stream = 2
            defaults.write_text(json.dumps(config), encoding='utf8')
            (site/'online-model-run.h').write_bytes((ROOT/'tests/fixtures/online-model-run.h').read_bytes())
            cases = ','.join(json.dumps(name) for name in names)
            (site/'probe.c').write_text('#define MDO_RECONNECT_FIXTURE 1\n#define MDO_STREAM_FIXTURE '
                                        + cases + '\n' + PROBE, encoding='utf8')
            out = run_probe(host, site, base/'home', {
                'MDO_AUTH_FIXTURE_ORIGIN': f'http://127.0.0.1:{peer.server_port}',
                'MDO_RECONNECT_ROOT': str(workspace)}, timeout_seconds=120)
        finally:
            peer.shutdown()
    print(f'ordinary={ordinary} stream={stream}')
    print('\n'.join(line for line in out.splitlines() if line.startswith(('draft=', 'case=', 'bad_result'))))
    assert 'probe_done=1' in out and 'bad_result=1' not in out, out[-1700:]
    rows = [dict(field.split('=', 1) for field in line.split()) for line in out.splitlines()
            if line.startswith(('draft=', 'case='))]
    assert peer.probes == ([peer.posts['before'][0]] if 'before' in names else [])
    for name in names:
        detail, = [r for r in rows if r.get('draft') == name]
        row, = [r for r in rows if r.get('case') == name]
        assert row['acquired'] == row['released']
        posts = peer.posts['after-tool' if name == 'tool' else name]
        if name == 'tool' and peer.before_each:
            assert len(peer.posts['tool']) == len(posts) == 2 and row['result']=='0', row
            assert len(set(peer.posts['tool']+posts)) == 2 and row['attempts']=='4'
            assert detail['ordinary']=='2' and detail['streams']=='0' and detail['tools']=='1'
            continue
        if name == 'split-batch':
            assert len(posts) == len(set(posts)) == 3 and all(posts) and row['result'] == '0', row
            assert detail['streams'] == detail['ordinary'] == '0'
            assert detail['tools'] == detail['resets'] == '1'
            continue
        if name == 'before':
            assert len(posts) == 2 and posts[0] == posts[1] and row['result'] == '0'
            assert detail['streams'] == detail['ordinary'] == '0'
            continue
        if name in ('service', 'empty'):
            assert len(posts) == 1 + ordinary and int(detail['ordinary']) == ordinary
            assert detail['streams'] == '0' and (row['result'] == '0') == bool(ordinary)
            continue
        if name == 'hook-stop':
            assert len(posts) == 1 and row['result'] == '-2' and detail['resets'] == '0'
            continue
        if name == 'heartbeat' and not stream:
            assert len(posts) == 1 and row['kind'] == 'timeout' and detail['cause'] == 'stream_timeout'
            assert detail['progress'] == 'text' and 900 <= int(detail['total']) - int(detail['last']) < 1500
            continue
        retries = 0 if name == 'resumed' else stream if name == 'repeat' else min(stream, 1)
        assert len(set(posts)) == len(posts) == 1 + retries
        assert int(detail['streams']) == (stream if name == 'resumed' else retries)
        assert detail['ordinary'] == '0' and int(detail['resets']) == retries
        assert int(detail['tools']) == int(name == 'tool')
        if not retries or name == 'repeat':
            assert row['result'] == '-1'
            assert detail['reason'] == detail['cause'] == ('stream_exhausted' if stream else 'stream_disabled')
        else:
            assert row['result'] == '0' and detail['cause'] == 'waiting_stream'
        if name != 'eof':
            assert detail['receipt'] == ('' if name == 'unsafe' else 'req.12:ab')
            assert detail['status'] == '200' and int(detail['transport']) and detail['phase']
        if name == 'arguments':
            assert detail['progress'] == 'tool' and int(detail['last']) > 1400
            assert int(detail['total']) - int(detail['last']) < 500
        if name == 'heartbeat':
            assert detail['progress'] == 'text' and int(detail['total']) - int(detail['last']) >= 900
    print('PASS', names)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', type=Path, default=ROOT/'.build/host/xs.exe')
    host = parser.parse_args().host.resolve()
    run(host, 0, None, ['before', 'during', 'tool', 'repeat', 'eof', 'hook-stop', 'resumed',
                        'service', 'empty', 'unsafe', 'heartbeat', 'arguments', 'split-batch'])
    run(host, 1, 0, ['during', 'eof', 'service', 'empty', 'heartbeat','tool'])
    run(host, 0, 1, ['during', 'repeat'])
