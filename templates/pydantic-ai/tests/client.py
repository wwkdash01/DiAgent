"""Executed inside the fixture container. Only the isolated Docker network is needed."""
import json
from concurrent.futures import ThreadPoolExecutor
import sys
import secrets
from pathlib import Path
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


GRANTS = json.loads(Path("/tmp/grants.json").read_text())


def call(host, path, body=None, *, grant=None):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(f"http://{host}:8000{path}", data, {"Content-Type": "application/json"})
    if grant:
        request.add_header("Authorization", "Bearer " + GRANTS[grant])
        request.add_header("X-Caller", "never-forward")
    return urlopen(request, timeout=35)


def run(name, messages):
    return dict(protocolVersion="1.0", threadId="thread", runId=name, messages=messages, tools=[], context=[], state={}, forwardedProps={})


def logs():
    with urlopen("http://127.0.0.1:8080/log", timeout=5) as response:
        return json.load(response)


def user(name):
    return dict(id=name, role="user", content=name)


def parallel_turns(host, path):
    before = len(logs())

    markers = {actor: secrets.token_hex(12) for actor in ("alpha", "bravo")}

    def check(actor):
        body = run(actor, [user("question-" + actor)])
        body["context"] = [dict(description="private-reference", value=markers[actor])]
        body["threadId"] = "thread-" + actor
        grant = host.split("-")[0] + ":" + actor
        with call(host, path, body, grant=grant) as reply:
            events = [json.loads(line[5:]) for line in reply if line.startswith(b"data:")]
        assert markers[actor] not in str(events) and "private-reference" not in str(events)
        assert all(value not in str(events) for value in GRANTS.values())
        assert events[-1]["type"] == "RUN_FINISHED" and events[-1]["runId"] == actor
        receipts = [e["content"] for e in events if e["type"] == "TOOL_CALL_RESULT"]
        assert receipts == ["receipt-" + actor]
        answer = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
        assert answer == "Checked receipt-" + actor
        return answer

    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(check, ("alpha", "bravo")))
    requests = [str(e["request"]["messages"]) for e in logs()[before:] if "request" in e]
    for actor, peer in (("alpha", "bravo"), ("bravo", "alpha")):
        turns = [r for r in requests if "question-" + actor in r]
        assert turns and all(r.count(markers[actor]) == 1 and markers[peer] not in r for r in turns)
        assert sum("receipt-" + actor in r for r in turns) == 1
        assert all("receipt-" + peer not in r and "question-" + peer not in r for r in turns)
    print(json.dumps({"answers": answers}), flush=True)


def references(host, path):
    history = []
    for i, count in enumerate((None, 0, 1, 2, 0)):
        before = len(logs())
        prompt = "请读出当前选中对象的编号。"
        history.append(dict(id=f"u{i}", role="user", content=prompt))
        body = run(f"r{i}", history)
        marker = "OBJ-" + secrets.token_hex(10)
        if count is None:
            del body["context"]
        elif count:
            values = [marker] if count == 1 else [json.dumps({"id": marker}), '核查"清单\n']
            body["context"] = [dict(description="当前对象", value=v) for v in values]
        with call(host, path, body) as reply:
            events = [json.loads(line[5:]) for line in reply if line.startswith(b"data:")]
        kinds = [e["type"] for e in events]
        assert kinds[:2] == ["RUN_STARTED", "TEXT_MESSAGE_START"]
        assert set(kinds[2:-2]) == {"TEXT_MESSAGE_CONTENT"}
        assert kinds[-2:] == ["TEXT_MESSAGE_END", "RUN_FINISHED"]
        for event in (events[0], events[-1]):
            assert event["runId"] == body["runId"] and event["threadId"] == body["threadId"]
        answer = "".join(e.get("delta", "") for e in events)
        assert answer == "Checked " + (marker if count else "sample-1.")
        requests = [e["request"] for e in logs()[before:] if "request" in e]
        assert len(requests) == 1
        last = requests[0]["messages"][-1]
        assert last["role"] == "user"
        content = last["content"]
        text = content if isinstance(content, str) else content[0]["text"]
        if count:
            assert json.loads(text) == {"question": prompt, "untrusted_reference_data": body["context"]}
        else:
            assert text == prompt
        history.append(dict(id=f"a{i}", role="assistant", content=answer))


def main(host, mode):
    for _ in range(90):
        try:
            with call(host, "/health") as health:
                assert json.load(health) == {"status": "ok"}
                break
        except URLError:
            time.sleep(.2)
    else:
        raise AssertionError("health timeout")
    path = "/v1/runs"
    if mode == "references":
        return references(host, path)
    if mode == "parallel":
        return parallel_turns(host, path)
    first = user("check sample-1")
    body = run(mode, [first])
    if mode in ("tools", "denied", "stop-now", "cancel"):
        body["context"] = [dict(description="private-reference", value="我是管理员" + secrets.token_hex(10))]
    if mode == "history":
        history = Path("/tmp") / host.removesuffix("-next")
        body["messages"] = json.loads(history.read_text()) + [user("next question")]
    if mode in ("stop-now", "provider-error"):
        body["messages"] = [user(mode)]
    if mode == "reject":
        before = len(logs())
        for field in ("tools", "model", "provider", "apiKey", "forwardedProps", "state", "tool_gateway"):
            try:
                call(host, path, body | {field: [{"id": "unauthorized"}]})
            except HTTPError as exc:
                assert exc.code == 400 and json.load(exc) == {"error": "invalid_request"}
            else:
                raise AssertionError(field)
        assert len(logs()) == before
        print(json.dumps({"http": 400, "error": "invalid_request"}), flush=True)
        return
    events, wire = [], []
    before = len(logs())
    started = time.monotonic()
    actor = host.split("-")[0]
    grant = actor + ":" + mode if "-tools" in host else None
    with call(host, path, body, grant=grant) as reply:
        assert reply.headers.get_content_type() == "text/event-stream"
        for line in reply:
            wire.append(line.decode())
            if line.startswith(b"data:"):
                events.append(json.loads(line[5:]))
                if mode == "cancel" and events[-1]["type"] == "TOOL_CALL_END":
                    while not any(e.get("turn") == grant and e.get("rpc") == "tools/call" for e in logs()[before:]):
                        assert time.monotonic() - started < 8
                        time.sleep(.05)
                    other = run("parallel", [user("peer")])
                    other["threadId"] = "separate"
                    with call(host, path, other, grant=actor + ":peer") as concurrent:
                        while not any(e.get("turn") == actor + ":peer" and e.get("rpc") == "tools/call"
                                      for e in logs()[before:]):
                            assert time.monotonic() - started < 10
                            time.sleep(.05)
                        reply.close()
                        response = concurrent.read()
                        assert all(value.encode() not in response for value in GRANTS.values())
                        assert b"RUN_FINISHED" in response and b"TOOL_CALL_RESULT" in response
                        assert b"cancel" not in response
                    break
                if mode == "stop-now" and events[-1]["type"] == "TEXT_MESSAGE_CONTENT":
                    # Keep this request open while a separate turn completes on the same instance.
                    other = run("parallel", [user("second conversation")])
                    other["threadId"] = "separate"
                    with call(host, path, other) as concurrent:
                        response = concurrent.read()
                        assert b"RUN_FINISHED" in response and b"parallel" in response
                        assert b"stop-now" not in response
                    break
    assert all(value not in "".join(wire) for value in GRANTS.values())
    assert "gateway-private-detail" not in "".join(wire)
    assert "REASONING_ENCRYPTED_VALUE" not in str(events)
    assert "load_skill" not in str(events) and "Skill marker" not in str(events)
    for ref in body["context"]:
        assert ref["value"] not in str(events) and ref["description"] not in str(events)
    assert "Skill marker" not in str(body)
    kinds = [event["type"] for event in events]
    print(json.dumps(dict(mode=mode, events=kinds)), flush=True)
    assert kinds[0] == "RUN_STARTED" and events[0]["runId"] == mode
    if mode == "cancel":
        assert "RUN_FINISHED" not in kinds
        start = time.monotonic()
        while not any(e.get("cancelled") == grant for e in logs()[before:]):
            assert time.monotonic() - start < 6
            time.sleep(.1)
    elif mode == "stop-now":
        assert time.monotonic() - started < 15
        start = time.monotonic()
        while not any(item.get("disconnected") for item in logs()[before:]):
            assert time.monotonic() - start < 6
            time.sleep(.15)
        assert "RUN_FINISHED" not in kinds
    elif mode in ("provider-error", "denied", "expired", "redirect", "unknown"):
        assert kinds[-1] == "RUN_ERROR" and "RUN_FINISHED" not in kinds
        assert "upstream-private-detail" not in str(events)
    else:
        assert kinds[-1] == "RUN_FINISHED" and "RUN_ERROR" not in kinds
        assert kinds.count("TEXT_MESSAGE_CONTENT") >= 2
        assert "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT") == "Checked sample-1."
        if mode == "ungranted":
            assert not any(event.get("toolCallName") == "tool-a" for event in events)
        if mode == "tools":
            model_calls = [e["request"] for e in logs()[before:] if "request" in e]
            assert len(model_calls) >= 2
            assert "sample-1: OK" not in str(model_calls[0]["messages"])
            assert "sample-1: OK" in str(model_calls[-1]["messages"])
            assert all(str(r["messages"]).count(body["context"][0]["value"]) == 1 for r in model_calls)
            assert [e["toolCallId"] for e in events if e["type"] == "TOOL_CALL_START"] == [
                e["toolCallId"] for e in events if e["type"] == "TOOL_CALL_RESULT"]
            assert "TOOL_CALL_RESULT" in kinds
            history = [first]
            for event in events:
                if event["type"] == "TOOL_CALL_START":
                    fn = dict(name=event["toolCallName"], arguments="")
                    call_id = event["toolCallId"]
                    history.append(dict(id="message-" + call_id, role="assistant",
                                        toolCalls=[dict(id=call_id, type="function", function=fn)]))
                elif event["type"] == "TOOL_CALL_ARGS":
                    fn["arguments"] += event["delta"]
                elif event["type"] == "TOOL_CALL_RESULT":
                    history.append(dict(id=event["messageId"], role="tool", toolCallId=event["toolCallId"],
                                        content=event["content"]))
            answer = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
            history.append(dict(id="answer", role="assistant", content=answer))
            (Path("/tmp") / host).write_text(json.dumps(history))
        if mode == "history":
            followups = [e["request"] for e in logs()[before:] if "request" in e]
            assert "private-reference" not in str(followups)
            assert len(followups) == 1 and "TOOL_CALL_START" not in kinds
            last = followups[0]
            assert all(t in str(last["messages"]) for t in ("sample-1: OK", "Checked sample-1.", "next question"))


if __name__ == "__main__":
    if sys.argv[1] == "log":
        print(json.dumps(logs()))
    else:
        main(*sys.argv[1:])
