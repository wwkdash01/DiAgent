"""One build ID, no public ports, no external accounts or model traffic."""
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
from contextlib import ExitStack


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, text=True, stdout=subprocess.PIPE)


def smoke(image, root, stack):
    image_id = docker("image", "inspect", "--format", "{{.Id}}", image).stdout.strip()
    print(image_id, flush=True)
    group = "dual-" + secrets.token_hex(5)
    docker("network", "create", "--internal", group)
    stack.callback(docker, "network", "rm", group, check=False)
    docker("volume", "create", group)
    stack.callback(docker, "volume", "rm", group, check=False)
    tests = Path(__file__).resolve().parent
    key = secrets.token_hex(20)
    (root / "model_key").write_text(key)
    skill = root / "skills/check"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: check\ndescription: Check a sample\n---\nSkill marker")
    base = ["run", "--network", group, "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev"]
    socket = "/shared/channel.sock"
    script = ["python", "-m", "dual_agent"]
    entry = [*base, "-v", f"{root}/model_key:/run/secrets/model_key:ro",
             "-v", f"{root}/skills:/opt/dios/skills:ro"]

    def start(name, args, command):
        container = docker(*base, "-d", "--network-alias", name, *args, image_id, *command).stdout.strip()
        stack.callback(docker, "rm", "-f", container, check=False)
        return container

    scenarios = ("tools", "history", "expired", "denied", "unknown", "redirect", "ungranted", "cancel", "peer", "alpha", "bravo")
    grants = {f"{provider}:{mode}": secrets.token_urlsafe(32)
              for provider in ("openai", "anthropic") for mode in scenarios}
    (root / "grants.json").write_text(json.dumps(grants))
    fixture = start("mock", ["--user", "0", "-v", f"{root}/grants.json:/tmp/grants.json:ro", "-v", f"{tests}:/tests:ro", "-v", f"{group}:/shared",
                             "-e", f"FIXTURE_SOCKET={socket}", "-e", f"FIXTURE_KEY={key}"],
                    ["python", "/tests/fixture.py"])

    def client(*args):
        data = docker("exec", fixture, "python", "/tests/client.py", *args).stdout
        assert key not in data and all(value not in data for value in grants.values())
        if args != ("log",):
            print(*args, data, flush=True)
        return data

    for provider in ("openai", "anthropic"):
        cfg = dict(provider=provider, model="demo",
                   base_url="http://mock:8080" + ("/v1" if provider == "openai" else ""))
        for enabled in (False, True):
            config = cfg | (dict(tools=["tool-a"], skills=["check"]) if enabled else {})
            file = root / f"{provider}-{enabled}.json"
            file.write_text(json.dumps(config))
            payload = dict(goal="Check sample-1", sample={"id": "sample-1"}) if enabled else dict(prompt="hello")
            task = [*entry, "--rm", "-v", f"{file}:/opt/dios/agent.json:ro"]
            if enabled:
                task += ["-v", f"{group}:/shared:ro", "-e", "DIOS_TOOL_SOCKET=" + socket]
            result = docker(*task, "-e", "DIOS_WORK_INPUT=" + json.dumps(payload), image_id, *script, "task", check=False)
            print(provider, enabled, result.stdout, flush=True)
            frames = list(map(json.loads, result.stdout.splitlines()))
            assert result.returncode == 0 and key not in result.stdout
            assert [f["type"] for f in frames] == ["session", "output", "usage", "result"]
            assert frames[-1]["session_id"] == frames[2]["session_id"] == frames[0]["session_id"]
            assert frames[-1]["result"]["summary"] == frames[1]["text"] == "Checked sample-1."
            assert frames[-1]["result"]["evidence"][0].startswith("tool-a:" if enabled else "output:")
            assert frames[2]["values"]["totalTokens"] == (30 if enabled else 10)
            if enabled:
                file = root / f"{provider}-service.json"
                catalog = ["tool-a"] + [f"sample-{n}" for n in range(22)]
                file.write_text(json.dumps(config | {"tool_gateway": "http://mock:8080/v1/service-tools/mcp",
                                                    "tools": catalog, "tool_limit": 23}))
            host = provider + ("-tools" if enabled else "-empty")
            instance = start(host, [*entry[len(base):], "-v", f"{file}:/opt/dios/agent.json:ro"], [*script, "service"])
            if not enabled:
                for invalid in (dict(prompt="hello", model="override"), dict(prompt="hello", apiKey="override")):
                    failure = docker(*task, "-e", "DIOS_WORK_INPUT=" + json.dumps(invalid), image_id, *script, "task", check=False)
                    frames = list(map(json.loads, failure.stdout.splitlines()))
                    assert failure.returncode and [f["type"] for f in frames] == ["session", "error"]
                    assert frames[-1]["code"] == "RESULT_FORMAT_INVALID"
                    print("rejected task", failure.stdout)
            else:
                failure = docker(*entry, "--rm", "-v", f"{file}:/opt/dios/agent.json:ro",
                                 "-e", "DIOS_WORK_INPUT=" + json.dumps(payload), image_id, *script, "task", check=False)
                assert failure.returncode and "AGENT_EXECUTION_REJECTED" in failure.stdout
                assert '"result"' not in failure.stdout
                print("missing channel", failure.stdout)
            client(host, "tools" if enabled else "empty")
            if not enabled:
                for scenario in ("reject", "provider-error", "stop-now", "references"):
                    client(host, scenario)
            else:
                second = host + "-next"
                start(second, [*entry[len(base):], "-v", f"{file}:/opt/dios/agent.json:ro"], [*script, "service"])
                client(second, "history")
                for mode in ("expired", "denied", "unknown", "redirect", "ungranted", "cancel", "parallel"):
                    client(host, mode)
                logs = subprocess.check_output(["docker", "logs", instance], stderr=subprocess.STDOUT, text=True)
                assert "private-reference" not in logs
                assert all(value not in logs for value in grants.values())
    records = json.loads(client("log"))
    assert not any(r.get("redirect_arrived") for r in records)
    assert "gateway-private-detail" not in str(records)
    methods = [r["method"] for r in records if "method" in r]
    assert methods == ["ready", "describe", "describe", "request", "advance", "verify_required"] * 2
    for turn in grants:
        rpc = [e["rpc"] for e in records if e.get("turn") == turn]
        mode = turn.split(":")[1]
        assert rpc[0] in ("server/discover", "initialize")
        assert rpc.count("tools/call") == int(mode in ("tools", "denied", "unknown", "cancel", "peer", "alpha", "bravo"))
        if mode not in ("expired", "redirect"):
            assert rpc.count("initialize") == 1 and rpc.count("tools/list") == 1
    assert sum(bool(r.get("disconnected")) for r in records) == 2
    for path in ("/v1/messages", "/v1/chat/completions"):
        requests = [r["request"] for r in records if r.get("path") == path]
        for stream in (False, True):
            calls = [r for r in requests if bool(r.get("stream")) == stream]
            assert calls and all(r["model"] == "demo" and "unselected" not in str(r) for r in calls)
            assert not calls[0].get("tools")
            controlled = [r for r in calls if r.get("tools")]
            if stream:
                names = {tool.get("function", tool)["name"] for tool in controlled[0]["tools"]}
                assert names == set(catalog) | {"load_skill"}
            assert "Skill marker" not in str(controlled[0])
            assert any("Skill marker" in str(r) and "sample-1: OK" in str(r) for r in controlled)
    print("PASS")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
        smoke(sys.argv[1], Path(directory), stack)
