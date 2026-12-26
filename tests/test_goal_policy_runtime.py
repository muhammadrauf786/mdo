"""Run Goal policy and cost regressions with a loopback-only Chat Completions peer."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from test_api_runtime import ROOT, free_port, request, wait_ready, write_site
from test_goal_runtime import wait_for
from test_packed_home_lease import site, start, stop, wait_bootstrap
from test_packed_queue_start_recovery import configure_model


def check(host, packed):
    history = []
    release = threading.Event()
    release.set()

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = payload["messages"]
            prompts = [m["content"] for m in messages if m["role"] == "user"
                       and str(m["content"]).startswith("Continue the active goal")]
            current = messages[-1]
            task = prompts[-1].split("Objective:\n")[-1].splitlines()[0]
            generation = int(re.search(r"generation=(\d+)", prompts[-1])[1])
            history.append(payload)
            release.wait(12)
            calls = []

            def tool(name, **args):
                calls.append(dict(id=f"tool_{len(history)}_{len(calls)}", type="function",
                                  function=dict(name=name, arguments=json.dumps(args))))

            def update(result, evidence, **options):
                tool("goal", action="update", result=result, generation=generation,
                     evidence=evidence, **options)

            if task.startswith("loop"):
                if len(history) <= 16:
                    if task in ("loop read", "loop mixed"):
                        tool("read", path="part1.txt")
                    if task in ("loop lookup", "loop mixed"):
                        tool("goal", action="get")
                    if task == "loop update":
                        update("progress", "No change.")
            elif task == "Quick resume":
                if len(history) == 1:
                    tool("read", path="part1.txt")
                elif len(history) == 2:
                    tool("goal", action="get")
                elif len(history) == 3:
                    generation = int(re.search(r'"generation"\s*:\s*(\d+)', current["content"])[1])
                    update("complete", "Resumed with current generation.", checks=["Current goal verified."])
            elif task == "Wait" and len(prompts) == 1 and len(history) == 2:
                found = re.search(r'"task_id"\s*:\s*(\d+)', current["content"])
                if found:
                    update("progress", "Waiting for the fixture process.", wait_task_id=int(found[1]))
            elif task == "Read five" and len(prompts) == 5 and current["role"] == "tool":
                if "part5.txt" in current["content"]:
                    update("complete", "2+5+10+17+26 = 60", checks=["All five receipts sum to 60."])
            elif current["role"] == "user":
                if task in ("Pause", "Clear", "Change", "Lower"):
                    tool("read", path="part1.txt")
                elif task == "Approval":
                    tool("write", path="stale.txt", content="Should not be written.")
                elif task == "Read five":
                    tool("read", path=f"part{len(prompts)}.txt")
                elif task == "Repeat across turns":
                    tool("read", path="part1.txt")
                elif task == "Alternating":
                    update("progress", "Still checking." if len(prompts) % 2 else "Checking still.")
                elif task == "Blocked":
                    update("blocked", "Waiting on dependency", blocker="dependency")
                elif task == "Permission":
                    update("blocked", "Requires authorization.", blocker="permission")
                elif task in ("False completion", "No criteria"):
                    update("complete", "ok")
                elif task == "No task":
                    update("progress", "unverified", wait_task_id=987654321)
                elif task == "Wait" and len(prompts) == 1:
                    tool("spawn", argv=[sys.executable, "-c", "import time; time.sleep(3)"])
                else:
                    update("complete", "Verified against the fixture.", checks=["Fixture verified."])
            answer = dict(role="assistant", content="End of round.")
            if calls:
                answer.update(content=None, tool_calls=calls)
            usage = dict(prompt_tokens=1000, completion_tokens=25, total_tokens=1025,
                         prompt_tokens_details=dict(cached_tokens=900))
            data = json.dumps(dict(id="policy", object="chat.completion", usage=usage,
                choices=[dict(index=0, message=answer, finish_reason="tool_calls" if calls else "stop")])).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass  # Explicit cancellation closes the in-flight socket.

    peer = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    try:
        with tempfile.TemporaryDirectory(prefix="goal-policy-", dir=ROOT / ".build") as tmp:
            folder = Path(tmp)
            docs = folder / "documents"
            docs.mkdir()
            for n in range(1, 6):
                (docs / f"part{n}.txt").write_text(str(n*n+1), encoding="utf8")
            env = dict(os.environ, MDO_HOME=str(folder / "home"), USE_WEBVIEW="0", USERPROFILE=tmp,
                       MDO_QUEUE_FIXTURE_KEY="fixture-only")
            with (folder / "server.log").open("wb") as log:
                if packed:
                    app, port = site(folder, "app", host)
                    process = start(app, host, folder / "home", env)
                else:
                    port = free_port()
                    config = write_site(folder, port)
                    process = subprocess.Popen([str(host), str(config)], cwd=folder, env=env,
                        stdout=log, stderr=log, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                try:
                    if packed:
                        status, response = wait_bootstrap(process, port, app / "packed.log")
                        assert status == 200 and response["data"]["ready"], response
                    else:
                        wait_ready(port, process)
                    configure_model(port, f"http://127.0.0.1:{peer.server_port}/v1/chat/completions")
                    exercise(port, docs, history, release)
                finally:
                    release.set()
                    stop(process)
    finally:
        peer.shutdown()
        peer.server_close()
        thread.join(timeout=2)


def exercise(port, docs, history, release):
    def api(method, path, body=None, etag=None):
        headers = {"Content-Type": "application/json"}
        if etag:
            headers["If-Match"] = etag
        code, response, data = request(port, method, "/api/v1" + path, headers=headers,
            body=json.dumps(body).encode() if body is not None else None)
        assert code in (200, 201), (method, path, code, data)
        return json.loads(data)["data"], response.get("etag")

    api("POST", "/projects", dict(id="audit", name="Audit", workspace_root=str(docs),
                                  default_model_id="queue-fixture"))

    def change(path, action, **options):
        _, tag = api("GET", path)
        return api("PUT", path, dict(action=action, **options), tag)[0]

    def run(task, budget=5000, path=None):
        history.clear()
        if not path:
            session, _ = api("POST", "/sessions", dict(project_id="audit", title=task,
                model_id="queue-fixture", reasoning_effort="none",
                permission_profile="full-access" if task == "Wait" else "balanced"))
            path = f'/projects/audit/sessions/{session["id"]}/goal'
        control = task in ("Pause", "Clear", "Change", "Lower", "Quick resume")
        if control:
            release.clear()
        criteria = "" if task == "No criteria" else "Verify the fixture"
        change(path, "create", objective=task, criteria=criteria, token_budget=budget)
        if control:
            wait_for(lambda: history, task)
            if task == "Change":
                change(path, "edit", objective="Replacement")
            elif task == "Lower":
                change(path, "edit", objective=task, token_budget=100)
            elif task == "Quick resume":
                change(path, "pause")
                change(path, "resume")
            else:
                change(path, task.lower())
            release.set()
        if task == "Approval":
            approvals = wait_for(lambda: api("GET", "/approvals")[0]["items"], "no write approval")
            assert len(approvals) == 1, approvals
            change(path, "edit", objective=task, token_budget=100)
            api("PUT", "/approvals/" + str(approvals[0]["id"]), dict(decision="allow"))
        if task == "Wait":
            def waiting():
                state = api("GET", path)[0]
                assert state["status"] == "active", (state, history[-1]["messages"][-1])
                return state["execution_state"] == "waiting_task"
            wait_for(waiting, "no live wait")
            size = len(history)
            time.sleep(1.1)
            assert len(history) == size == 3, history[-1]["messages"][-1]

        def stopped():
            goal, _ = api("GET", path)
            return goal if goal["status"] != "active" and not goal["round_pending"] else None

        g = wait_for(stopped, task)
        print(task, len(history), g["status"], g["reason"], g["tokens"], g["raw_tokens"], flush=True)
        for old, new in zip(history, history[1:]):
            assert old["tools"] == new["tools"]
            assert old["messages"] == new["messages"][:len(old["messages"])], task
        return g, path

    for task in ("loop read", "loop lookup", "loop mixed", "loop update"):
        g, _ = run(task)
        assert g["status"] == "waiting" and len(history) == 9, g
        assert "Repeated tool results without progress" in str(history[-1]["messages"])
    g, _ = run("Read five", 1375)
    assert g["status"] == "complete" and g["rounds"] == 5 and g["budget_reached"], g
    assert g["tokens"] == 1375 and g["raw_tokens"] == 11275 and not g["unknown_usage"], g
    assert len(history) == 11 and "part5.txt" in str(history[-1]["messages"])
    ack = history[-1]["messages"][-1]["content"]
    assert '"round_tokens":250' in ack and '"completion_pending":true' in ack, ack
    assert "Verify the fixture" not in ack
    for task in ("Alternating", "Repeat across turns", "False completion", "No criteria", "No task"):
        g, _ = run(task)
        assert g["reason"] == "no_progress" and g["idle_rounds"] == 3 and g["rounds"] <= 4, g
    g, path = run("Blocked")
    assert g["reason"] == "reported_blocker" and g["rounds"] == 3, g
    changed = change(path, "edit", objective="Blocked", token_budget=6000)
    assert changed["evidence"] == g["evidence"] and changed["generation"] == g["generation"]
    g, _ = run("Permission")
    assert g["reason"] == "reported_blocker" and g["rounds"] == 1, g
    for name, expected in (("Lower", "budget_limited"), ("Pause", "paused"), ("Clear", "none")):
        g, path = run(name)
        assert g["status"] == expected and len(history) == 1, g
        if name == "Clear":
            fresh, _ = run("New goal", path=path)
            assert fresh["status"] == "complete", fresh
    g, _ = run("Change")
    assert g["status"] == "complete" and g["rounds"] == 1 and not g["idle_rounds"], g
    assert len(history) == 3 and "Replacement" in history[1]["messages"][-1]["content"]
    g, _ = run("Wait")
    assert g["status"] == "complete" and g["rounds"] == 2 and len(history) == 5, g
    g, _ = run("Quick resume")
    assert g["status"] == "complete" and len(history) == 4, g
    assert "part1.txt" not in str(history[1]["messages"]), history[1]["messages"][-1]
    g, _ = run("Approval")
    assert g["status"] == "budget_limited" and len(history) == 1, g
    assert not (docs / "stale.txt").exists(), "Approval returned after the budget was exhausted."


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--host", type=Path)
    source.add_argument("--packed", type=Path)
    args = parser.parse_args()
    check((args.packed or args.host).resolve(), bool(args.packed))
