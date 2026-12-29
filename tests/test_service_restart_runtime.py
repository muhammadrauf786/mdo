"""Kill the host while the provider is holding a request. Never use real models."""
import argparse
import threading
from pathlib import Path

from service_fixture import free_port, isolated, until
from test_service_access_runtime import change, provision
from test_service_runs_runtime import submit, task, finished, cancel


def inject_resume_outage(f):
    # Fail the service binding read before any run can claim the restart.
    path = f.base / "src/service/job.c"
    source = path.read_text(encoding="utf-8")
    anchor = "        MdoServiceFindSession(&T,O->SessionId,&Info,&Failure) &&"
    assert source.count(anchor) == 1
    path.write_text(source.replace(anchor, '''        (!O->Resume || !block ||
            (MdoHomeAtomicWrite("service/resume-observed","1",1,false) &&
             MdoServiceUnavailable(&Failure))) &&
''' + anchor).replace("    MdoTurnRecovery Turn;", '''    MdoTurnRecovery Turn;
    bool block=false;
    (void)MdoHomeExternalStat("service/block-resume",&block,NULL);'''), encoding="utf-8")


def check(host):
    with isolated(host, prepare=inject_resume_outage) as f:
        port = free_port()
        _, _, key = provision(f)
        change(f, "configure", enabled=True, port=port)

        def interrupted(name, follow=False, stop=False):
            f.model.started.clear()
            f.model.hold = True
            f.model.release.clear()
            body = dict(input=name, external_id=name)
            run = submit(port, key, name, body)["run_id"]
            assert f.model.started.wait(5)
            if follow:
                second = submit(port, key, name+"-next", dict(input="next", external_id=name))["run_id"]
            f.stop()
            f.model.release.set()
            f.model.started.clear()
            if stop:
                f.model.release = threading.Event()
                f.model.hold = True
            block = f.home / "service/block-resume"
            if name == "single":
                block.touch()
            calls = len(f.model.calls)
            f.start()
            if name == "single":
                until((f.home / "service/resume-observed").exists)
                assert len(f.model.calls) == calls
                block.unlink()
            if stop:
                assert f.model.started.wait(5)
                assert task(port,key,run)["status"] == "running"
                cancel(port,key,run)
                f.model.release.set()
            result = finished(port,key,run)
            assert result["status"] == ("cancelled" if stop else "succeeded"), result
            assert result["resumes"] == 1 and result["usage"]["model_calls"] == 2, result
            if follow:
                assert finished(port,key,second)["status"] == "succeeded"
            assert submit(port,key,name,body,200)["run_id"] == run

        interrupted("single")
        interrupted("paired", follow=True)
        interrupted("cancel", stop=True)
        assert len(f.model.calls) == 7
        print("interrupted solo with temporary binding outage, predecessor, resumed cancellation and replay PASS")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", type=Path, required=True)
    check(parser.parse_args().host)
