"""Check compact TCC imports and application includes across XS reload and rollback."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from locked_sdk import sdk_root


def run(host: Path) -> None:
    sdk = sdk_root()
    sys.path.insert(0, str(sdk / "tools"))
    import lifecycle_reload_test as xs

    with tempfile.TemporaryDirectory(prefix="mdo-xs-reload-") as raw:
        site = Path(raw)
        (site / "wwwroot").mkdir()
        script = site / "script"
        script.mkdir()
        port = xs.free_port()
        xs.write_config(site / "xs.json", port)
        source = (sdk / "release/script/http_main.c").read_text(encoding="utf-8")
        assert source.count('"xs3 http ok"') == 1
        (script / "http_main.c").write_text(
            '#ifdef XRT_MODULE_ALL\n#error Full XRT enabled in compact TCC\n#endif\n'
            '#include "revision.h"\n' + source.replace('"xs3 http ok"', 'REVISION'),
            encoding="utf-8")
        header = script / "revision.h"
        header.write_text('#define REVISION "first"\n', encoding="ascii")
        with (site / "run.log").open("w+b") as log:
            process = subprocess.Popen(
                [str(host), "xs.json"], cwd=site, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            try:
                xs.wait_body(port, "/text", "first")
                for route, content, status, expected in (
                    ("/reload-svr", '#define REVISION "second"', "succeeded", "second"),
                    ("/reload-all", "#error broken candidate", "failed", "second"),
                    ("/reload-all", '#define REVISION "third"', "succeeded", "third"),
                ):
                    header.write_text(content + "\n", encoding="ascii")
                    result = xs.wait_reload(port, xs.submit_reload(port, route))
                    assert result["status"] == status, result
                    assert xs.get(port, "/text") == (200, expected)
            except Exception:
                log.seek(0)
                print(log.read().decode("utf-8", errors="replace")[-3000:])
                raise
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
    print("PASS compact TCC, application header reload, rollback and recovery")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", type=Path, required=True)
    run(parser.parse_args().host.resolve())
