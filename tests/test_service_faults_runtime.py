"""Transient transport loss and post-execution storage failures, real XS."""
import argparse
from pathlib import Path

from service_fixture import free_port, isolated, until
from test_service_access_runtime import change, provision
from test_service_artifacts_runtime import LongReply
from test_service_runs_runtime import finished, http, submit, task


class DisconnectOnce(LongReply):
    attempts = 0

    def do_POST(self):
        type(self).attempts += 1
        self.server.request_ids.append(self.headers.get("Idempotency-Key"))
        if self.attempts == 1:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.close_connection = True
            self.started.set()
            return
        super().do_POST()


def inject(f):
    # Emulate atomic replacement between the path lookup and opening the
    # actual handle, without scheduling-dependent races or production hooks.
    store = f.base / "src/service/store.c"
    source = store.read_text(encoding="utf-8")
    anchor = "MdoHomeOpenRead(Path)"
    assert source.count(anchor) == 1
    source = source.replace(anchor, "OpenSnapshot(Path)")
    store.write_text(source.replace("bool MdoServiceRead(", r'''
static xfile OpenSnapshot(cstr Path)
{
    bool swap=false;
    if (strstr(Path,"/result.json") &&
        MdoHomeExternalStat("service/swap",&swap,NULL) && swap) {
        const char next[]="{\"status\":\"succeeded\",\"terminal\":true,\"reason\":\"snapshot\"}";
        if (!MdoHomeAtomicWrite(Path,next,sizeof(next)-1,false)) return NULL;
    }
    return MdoHomeOpenRead(Path);
}
bool MdoServiceRead('''), encoding="utf-8")
    for file, anchor, name in [
        ("store.c", "    size_t Size = 0u;\n    char* Json = xrtJsonStringify", "result.json"),
        ("result_retry.inc.c", "    return MdoHomeAtomicWrite(Path,Text,Bytes,false);", "output.txt"),
    ]:
        path = f.base / "src/service" / file
        source = path.read_text(encoding="utf-8")
        assert source.count(anchor) == 1
        block = f'''    if (strstr(Path,"/{name}")) {{
        bool exists=false;
        xfileinfo stat;
        if (MdoHomeExternalStat("service/break-{name}", &exists, &stat) && exists) {{
            (void)MdoHomeAtomicWrite("service/paused-{name}","1",1,false);
            return false;
        }}
    }}
'''
        path.write_text(source.replace(anchor, block + anchor), encoding="utf-8")


def one_slot(f):
    inject(f)
    path = f.base / "src/service/result_retry.inc.c"
    source = path.read_text(encoding="utf-8")
    assert "#define MDO_PENDING_RESULTS 64u" in source
    path.write_text(source.replace("#define MDO_PENDING_RESULTS 64u",
                                   "#define MDO_PENDING_RESULTS 1u"), encoding="utf-8")


def check_backlog(host):
    with isolated(host, prepare=one_slot) as f:
        port = free_port()
        _, _, key = provision(f, scopes=["read", "submit"])
        change(f, "configure", enabled=True, port=port)
        marker = f.home / "service/break-result.json"
        marker.touch()
        first = submit(port, key, "first", dict(input="one", external_id="one"))["run_id"]
        until(lambda: task(port, key, first).get("reason") == "result_storage")
        f.model.hold = True
        second = submit(port, key, "second", dict(input="two", external_id="two"))["run_id"]
        # A different session must remain queued while the only slot is full.
        assert not f.model.started.wait(1)
        assert len(f.model.calls) == 1, len(f.model.calls)
        assert task(port, key, second)["status"] == "queued"
        marker.unlink()
        assert f.model.started.wait(8)
        f.model.release.set()
        for run in (first, second):
            assert finished(port, key, run)["status"] == "succeeded"
        assert len(f.model.calls) == 2
        print("PASS deferred result saturation holds and releases the next task exactly once")


def check(host):
    with isolated(host, handler=DisconnectOnce) as f:
        f.server.request_ids = []
        port = free_port()
        _, _, key = provision(f, scopes=["read", "submit"])
        change(f, "configure", enabled=True, port=port)
        run = submit(port, key, "uncertain", dict(input="report", external_id="uncertain"))["run_id"]
        assert finished(port, key, run)["status"] == "failed"
        assert f.server.request_ids == [None] and not f.model.calls
    # The first connection closes after accepting the POST. Only a provider
    # with an explicit deduplication contract permits that request to repeat.
    with isolated(host, handler=DisconnectOnce, prepare=inject, idempotent=True) as f:
        f.server.request_ids = []
        port = free_port()
        app, _, key = provision(f, scopes=["read", "submit", "files"])
        change(f, "configure", enabled=True, port=port)
        for i, name in enumerate(("result.json", "output.txt"), 1):
            marker = f.home / "service" / ("break-" + name)
            marker.touch()
            body = dict(input="report", external_id=name)
            run = submit(port, key, name, body)["run_id"]
            assert f.model.started.wait(5)
            until((marker.parent / ("paused-" + name)).exists, seconds=35)
            until(lambda: task(port, key, run).get("reason") == "result_storage")
            view = task(port, key, run)
            assert view["status"] == "waiting_service" and not view["terminal"]
            assert submit(port, key, name, body)["run_id"] == run
            result = marker.parent / "jobs" / run / "result.json"
            assert not result.exists()
            marker.unlink()
            until(result.exists)  # No polling client needed for recovery.
            f.stop()
            f.start()
            done = submit(port, key, name, body, 200)
            assert done["run_id"] == run and done["status"] == "succeeded"
            first = http(port, key, done["output"]["href"])
            last = http(port, key, done["output"]["href"] + "?offset=" + str(first["next_offset"]))
            assert first["text"] + last["text"] == LongReply.text
            assert len(f.model.calls) == i and f.model.attempts == i + 1
            ids = f.server.request_ids
            assert all(ids) and ids[0] == ids[1] and len(set(ids)) == i
        (f.home / "service/swap").touch()
        assert task(port, key, run)["reason"] == "snapshot"
        assert len(f.model.calls) == 2
        print("PASS reconnect, storage retry and snapshot replacement without re-execution")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", type=Path, required=True)
    host = parser.parse_args().host
    check_backlog(host)
    check(host)
