"""The problem-solver layer: the model as a tool (ask_model), the bridge scripts use, and data creation end to end."""
import json
import urllib.error
import urllib.request

import pytest

from atun.core.agent import ProjectAgent, extract_json
from atun.runtime.llmbridge import LLMBridge
from atun.runtime.session import Session
from atun.runtime.shell import supported
from atun.security.audit import audit_dir
from atun.tools.registry import make_tools
from tests.fakes import ScriptedLLM, call, say


def agent_for(tmp_path, replies):
    proj = tmp_path / "proj"
    proj.mkdir(exist_ok=True)
    sess = Session(root=proj, mode="auto")
    return ProjectAgent(sess, llm=ScriptedLLM(replies)), sess, proj


def post(bridge, body, token=None, path="/ask"):
    req = urllib.request.Request(bridge.url + path, json.dumps(body).encode() if body is not None else b"",
                                 {"X-Atun-Token": token or "", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


# ------------------------------------------------------------------ extract_json
@pytest.mark.parametrize("text,expected", [
    ('{"a": 1}', {"a": 1}),
    ('```json\n[1, 2, 3]\n```', [1, 2, 3]),
    ('Sure! Here you go: {"name": "Ana", "tags": ["x"]} hope it helps', {"name": "Ana", "tags": ["x"]}),
    ('[{"n": "a"}, {"n": "b"}]', [{"n": "a"}, {"n": "b"}]),
])
def test_extract_json_finds_the_json_inside_chatter(text, expected):
    assert json.loads(extract_json(text)) == expected


def test_extract_json_returns_none_when_there_is_none():
    assert extract_json("no data here") is None and extract_json("{broken") is None


# ------------------------------------------------------------------ ask_model
def test_ask_model_returns_text_without_tools_and_counts_usage(tmp_path):
    a, sess, _ = agent_for(tmp_path, [])
    a._llm.replies = [__import__("langchain_core.messages", fromlist=["AIMessage"]).AIMessage(
        content="<think>hm</think>A red kettle.", usage_metadata={"input_tokens": 30, "output_tokens": 5, "total_tokens": 35})]
    out = {t.name: t for t in a.tools}["ask_model"].invoke({"prompt": "Describe a red kettle in 3 words"})
    assert out == "A red kettle."
    sent = a._llm.seen[0]
    assert len(sent) == 2 and sent[1].content == "Describe a red kettle in 3 words" and not a._llm.bound_tools
    assert a.usage == {"input": 30, "output": 5, "calls": 1}


def test_ask_model_json_is_validated_and_retried_once(tmp_path):
    a, sess, _ = agent_for(tmp_path, [say("Here are the rows, enjoy"), say('```json\n[{"name": "Ana"}]\n```')])
    out = {t.name: t for t in a.tools}["ask_model"].invoke({"prompt": "rows please", "as_json": True})
    assert json.loads(out) == [{"name": "Ana"}]
    assert "not valid JSON" in a._llm.seen[1][-1].content and a.usage["calls"] == 2


def test_ask_model_json_gives_up_with_a_clear_error(tmp_path):
    a, _, _ = agent_for(tmp_path, [say("nope"), say("still nope")])
    out = {t.name: t for t in a.tools}["ask_model"].invoke({"prompt": "x", "as_json": True})
    assert out.startswith("error: the model call failed") and "valid JSON" in out


def test_the_model_is_only_a_tool_when_one_is_attached(tmp_path):
    sess = Session(root=tmp_path, mode="auto")
    assert "no model is attached" in {t.name: t for t in make_tools(sess)}["ask_model"].invoke({"prompt": "x"})


# ------------------------------------------------------------------ the bridge
def test_bridge_answers_with_the_right_token_and_only_then():
    calls = []
    b = LLMBridge(lambda p, s, j, n: calls.append((p, s, j, n)) or f"echo:{p}").start()
    try:
        assert post(b, {"prompt": "hi", "system": "s", "json": True, "max_tokens": 99}, b.token) == (200, {"text": "echo:hi"})
        assert calls == [("hi", "s", True, 99)]
        assert post(b, {"prompt": "hi"}, "wrong-token")[0] == 403 and post(b, {"prompt": "hi"}, None)[0] == 403
        assert post(b, {"nope": 1}, b.token)[0] == 400 and post(b, {"prompt": "x"}, b.token, "/other")[0] == 404
        assert len(calls) == 1                                                     # rejected requests never reach the model
    finally:
        b.stop()


def test_bridge_limits_calls_size_and_tokens():
    seen = []
    b = LLMBridge(lambda p, s, j, n: seen.append(n) or "ok", max_calls=2).start()
    try:
        assert post(b, {"prompt": "a", "max_tokens": 10**6}, b.token)[0] == 200 and seen == [4000]   # token request capped
        assert post(b, {"prompt": "b"}, b.token)[0] == 200
        code, body = post(b, {"prompt": "c"}, b.token)
        assert code == 429 and "limit of 2" in body["error"]
        b.reset()
        assert post(b, {"prompt": "d"}, b.token)[0] == 200
        req = urllib.request.Request(b.url + "/ask", b"x" * 300_000, {"X-Atun-Token": b.token})
        with pytest.raises((urllib.error.HTTPError, urllib.error.URLError, ConnectionError)):
            urllib.request.urlopen(req, timeout=5)                                  # oversized body is refused
    finally:
        b.stop()


def test_bridge_turns_model_failures_into_errors_not_hangs():
    def boom(*a):
        raise ConnectionError("ollama is down")
    b = LLMBridge(boom).start()
    try:
        code, body = post(b, {"prompt": "x"}, b.token)
        assert code == 502 and "ollama is down" in body["error"]
    finally:
        b.stop()


def test_bridge_is_loopback_only_and_stops():
    b = LLMBridge(lambda *a: "x").start()
    assert b.url.startswith("http://127.0.0.1:")
    url = b.url
    b.stop()
    with pytest.raises(OSError):
        urllib.request.urlopen(url + "/health", timeout=2)


# ------------------------------------------------------------------ scripts calling the model, and data creation end to end
pytestmark_shell = pytest.mark.skipif(not supported(), reason="needs bash")


@pytestmark_shell
def test_a_script_can_call_the_model_and_the_token_stays_out_of_logs(tmp_path):
    a, sess, proj = agent_for(tmp_path, [say("a vivid red kettle")])
    code = "from atun_llm import ask\nprint('MODEL SAID:', ask('describe a kettle'))"
    out = {t.name: t for t in a.tools}["run_code"].invoke({"language": "python", "code": code})
    assert "MODEL SAID: a vivid red kettle" in out and "[exit 0]" in out
    token = sess._bridge.token
    logged = " ".join(f.read_text() for f in audit_dir().glob("audit-*.jsonl"))
    assert token not in logged and token not in out                                # secret lives in a 0600 file only
    sess.shutdown()
    assert sess._bridge is None


@pytestmark_shell
def test_other_languages_reach_the_model_with_curl(tmp_path):
    import shutil
    if not shutil.which("curl"):
        pytest.skip("no curl")
    a, sess, _ = agent_for(tmp_path, [say("pong")])
    code = 'curl -s -H "X-Atun-Token: $ATUN_LLM_TOKEN" -d \'{"prompt":"ping"}\' "$ATUN_LLM_URL/ask"'
    out = {t.name: t for t in a.tools}["run_code"].invoke({"language": "bash", "code": code})
    assert '"text": "pong"' in out
    sess.shutdown()


@pytestmark_shell
def test_scripts_without_the_helper_do_not_start_the_bridge(tmp_path):
    a, sess, _ = agent_for(tmp_path, [])
    {t.name: t for t in a.tools}["run_code"].invoke({"language": "python", "code": "print(1)"})
    assert sess._bridge is None
    sess.shutdown()


@pytestmark_shell
def test_the_scenario_the_user_described_create_data_with_code_and_the_model(tmp_path):
    """The agent understands the need, writes a script, the script uses the model for the realistic part, then verifies."""
    script = '''import csv
from atun_llm import ask_json

people = ask_json("Give 3 realistic customers as a JSON list of {name, city, bio} (bio: one short sentence).")
with open("customers.csv", "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=["id", "name", "city", "bio"])
    w.writeheader()
    for i, p in enumerate(people, 1):
        w.writerow({"id": i, **p})
print("rows written:", len(people))
'''
    model_rows = [{"name": "Lucía Fernández", "city": "Rosario", "bio": "Runs a family bakery."},
                  {"name": "Tomás Okafor", "city": "Córdoba", "bio": "Builds drones on weekends."},
                  {"name": "Ana Petrova", "city": "Mendoza", "bio": "Teaches chemistry."}]
    proj = tmp_path / "proj"
    plan_and_build = call("run_code", language="python", code=script, save_as="make_customers")
    plan_and_build.content = "Need: a customers.csv with realistic rows. Approach: a script that asks the model for the fuzzy fields."
    a, sess, _ = agent_for(tmp_path, [
        plan_and_build,                                                                 # states the plan AND builds/runs the script
        say(json.dumps(model_rows)),                                                    # ...the script's call reaches the model
        call("run_shell", command=f"wc -l < {proj}/customers.csv"),                     # verification
        say("Created customers.csv with 3 realistic rows and verified it."),
    ])
    out = a.ask("create a customers dataset with realistic data")
    csv_text = (proj / "customers.csv").read_text() if (proj / "customers.csv").exists() else ""
    assert out.startswith("Created customers.csv") or "customers.csv" in out
    assert "Lucía Fernández" in csv_text and "Rosario" in csv_text and csv_text.count("\n") == 4
    assert (proj / ".atun" / "scripts" / "make_customers" / "main.py").exists()        # the script was kept for reuse
    sess.shutdown()


# ------------------------------------------------------------------ the guidance
def test_the_system_prompt_teaches_problem_solving_and_the_new_tools(tmp_path):
    a, _, _ = agent_for(tmp_path, [])
    s = a.system
    assert "problem solver" in s and "run_code" in s and "ask_model" in s and "atun_llm" in s
    assert {"run_code", "ask_model"} <= {t.name for t in a.tools}
