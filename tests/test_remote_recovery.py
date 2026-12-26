"""Device permission survives transient relay failures but never overrides a revoke."""
import argparse
import json
from pathlib import Path
from test_remote_manager import ROOT, WEBSITE_HOST, run


# Only compiled into the disposable client. Reject one refresh through the
# real website's 410 path without reading or exporting the stored credential.
HOOK = r'''
static bool TestExpireLogin(MdoApiContext* c) {
    xrtMutexLock(g_MdoAccount.Lock);
    memset(g_MdoAccount.Tokens.Refresh,'0',64);
    bool ok = MdoAccountQueueLocked(MDO_ACCOUNT_WORK_REFRESH);
    xrtMutexUnlock(g_MdoAccount.Lock);
    return ok ? MdoApiReplySuccessTake(c,200u,MdoRemoteSnapshot(),NULL) :
        MdoApiReplyError(c,500u,"test_failed","Refresh failed",NULL);
}
'''


def recovery(app, action, until, login, call, website, port, admin, bearer, device, home):
    config = home/'config/remote.json'
    saved = config.read_bytes()
    assert json.loads(saved)['allow_remote']

    def listing():
        return call(port,'GET','/api/v1/devices',headers=bearer)[0]['data']['devices'][0]

    def reload_plugin():
        assert call(port,'POST','/admin/plugin/reload',{'name':'mdo'},admin)[0]['result']

    def restored():
        current = until(lambda v: v['stage']=='online','automatic recovery',22)
        assert current['device_id'] == device and current['allow_remote'] and current['status'] == 101
        assert not current['close_code'] and not current['error'] and config.read_bytes() == saved
        assert listing()['updated_at'] == updated, 'recovery must not register/reactivate'

    updated = listing()['updated_at']
    missing = '0'*32
    denied = action('/connector/devices',{'action':'connect','device_id':missing,'mode':'control'},False)
    assert denied['job']['status'] == 404 and denied['job']['error'] == 'remote_device_not_found'
    assert denied['stage']=='online' and denied['status']==101
    invalid = call(port,'POST','/api/v1/devices/ticket',
                   {'device_id':device,'role':'device','device_secret':'0'*64},bearer,status=403)[0]
    assert invalid['data'] == {'device_id':device,'reason':'device_proof_invalid'}
    assert website.parent.name.startswith('mdo-remote-native-')
    src = website/'plugin/mdo/modules/devices/src'
    tickets = src/'tickets.c'
    protocol = src/'protocol.c'
    before = '    Relay_TicketsPrune();xvalue* body=Relay_Body(req);'
    admission = '    if(connection->channel!=channel||!Relay_DeviceAllowed(connection))'
    # Exercise the real relay, service client and parser, including a well
    # formed revoke for a different device. No mock of the connection worker.
    for file, key, fault, http, ws in [
        (tickets,before,'Relay_Reply(response,404,"route unavailable",NULL);return;',404,0),
        (tickets,before,'xvalue* d=ValueObject();ValueSetText(d,"reason","device_revoked");'
         'ValueSetText(d,"device_id","00000000000000000000000000000000");'
         'Relay_Reply(response,403,"wrong device",d);return;',403,0),
        (protocol,admission,'XAdmin_ChannelClose(Handle,channel,1008);return;',101,1008),
    ]:
        original = file.read_text(encoding='utf-8')
        assert original.count(key) == 1
        try:
            file.write_text(original.replace(key,'    '+fault+'\n'+key),encoding='utf-8')
            reload_plugin()
            failing = until(lambda v: v['stage']=='reconnecting' and v['status']==http and
                            v['close_code']==ws,'ambiguous relay failure')
            assert failing['allow_remote'] and config.read_bytes() == saved
            if not ws:
                failed = action('/connector/devices',{'action':'connect','device_id':device,'mode':'control'},False)
                assert failed['job']['error'] == 'remote_service_unavailable' and failed['job']['status'] == http
        finally:
            file.write_text(original,encoding='utf-8')
            reload_plugin()
        restored()

    # A definite refresh rejection disconnects even an active socket. The
    # permission survives a native manager restart without an account.
    app(path='/test-expire-login')
    waiting = until(lambda v: v['stage']=='waiting_login','credential expiry')
    assert waiting['allow_remote'] and config.read_bytes() == saved
    assert app(path='/account')['state'] == 'expired'
    assert app(path='/test-remote-lifecycle')['stage'] == 'waiting_login'
    # The website processes the peer's TCP close on its own event loop.
    until(lambda v: v['stage']=='waiting_login' and not listing()['online'],'relay saw disconnect',3)
    login('remote_manager_one')
    restored()
    # An unreadable identity may never cause replacement or registration.
    sealed = home/'data/remote/accounts'/f"{json.loads(saved)['member_id']}.bin"
    parked = sealed.with_suffix('.parked')
    sealed.rename(parked)
    try:
        app(path='/test-remote-lifecycle')
        unavailable = until(lambda v: v['error']=='remote_identity_unavailable','missing identity')
        assert unavailable['allow_remote'] and config.read_bytes()==saved and not sealed.exists()
    finally:
        parked.rename(sealed)
    restored()
    # Logout without a live socket must still persist the explicit opt-out.
    app(path='/test-expire-login')
    until(lambda v: v['stage']=='waiting_login','second credential expiry')
    app('POST','/account/logout',{})
    assert not app()['allow_remote'] and not json.loads(config.read_bytes())['allow_remote']
    login('remote_manager_one')
    assert not app()['allow_remote']
    action('/remote',{'allow_remote':True,'name':'native manager'})
    until(lambda v: v['stage']=='online','manual enable after logout')
    log = (home/'data/remote/connection.ndjson').read_text(encoding='utf-8')
    rows = list(map(json.loads,log.splitlines()))
    assert device not in log and 'secret' not in log and 'token' not in log
    assert all(set(row)=={'utc_ms','stage','reason','error','http','ws','allow_remote'} for row in rows)
    assert {'login_expired','login_restored','logout'} <= {row['reason'] for row in rows}
    assert {(404,0),(403,0),(101,1008)} <= {(row['http'],row['ws']) for row in rows}
    print('PASS 404, wrong-device 403, WS 1008, expiry, same-owner restore, offline logout and redacted history')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host',type=Path,default=ROOT/'.build/host/xs.exe')
    parser.add_argument('--website-host',type=Path,default=WEBSITE_HOST)
    args = parser.parse_args()
    run(args.host.resolve(),args.website_host.resolve(),recovery=recovery,native_hook=HOOK,
        native_routes=' {"/api/v1/test-expire-login",XHTTP_METHOD_GET,"GET",TestExpireLogin,false},')
