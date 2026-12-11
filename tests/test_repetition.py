"""A local model that loops on repeated text is cut off by Ollama ("token repeat limit reached"): atun must answer that differently from a crashed
server (not retry the identical request), and run Qwen3-Coder with the sampling its model card recommends so it loops less."""
import time

from langchain_core.messages import HumanMessage

from atun.config import sampling_for
from atun.core.agent import STOP_REASONS
from atun.core.loop import AgentLoop
from atun.llm.factory import ollama_llm
from tests.fakes import ScriptedLLM, say

ABORT = "ResponseError: prediction aborted, token repeat limit reached (status code: -1)"


class Failing(ScriptedLLM):
    """Raises the given errors on its first calls, then answers normally."""

    def __init__(self, replies, errors):
        super().__init__(replies)
        self.errors, self.calls = list(errors), []

    def invoke(self, messages, **kw):
        self.calls.append(list(messages))
        if self.errors:
            raise RuntimeError(self.errors.pop(0))
        return super().invoke(messages, **kw)


def test_a_repetition_abort_is_retried_with_a_note_and_not_with_the_identical_request():
    llm = Failing([say("Here is the diagram as a flow block.")], [ABORT])
    loop = AgentLoop(llm, [], "system", budget_tokens=10**5)
    events = []
    loop._progress = events.append
    t0 = time.time()
    res = loop.run([HumanMessage(content="draw the architecture")])
    assert res.stop == "done" and res.final == "Here is the diagram as a flow block." and time.time() - t0 < 2      # no 4-second "server restarted" pause
    assert len(llm.calls) == 2 and llm.calls[0] != llm.calls[1]
    nudge = llm.calls[1][-1].content
    assert "cut off because you started repeating" in nudge and "NO ASCII-art" in nudge and "::: flow" in nudge     # it is told what to do differently
    assert any(e.get("type") == "retry" and "repeating itself" in e["reason"] for e in events)


def test_a_second_repetition_abort_stops_with_a_reason_the_user_can_act_on():
    llm = Failing([], [ABORT, ABORT])
    res = AgentLoop(llm, [], "system", budget_tokens=10**5).run([HumanMessage(content="draw it")])
    assert res.stop == "repetition" and "token repeat limit" in res.error and len(llm.calls) == 2
    assert "ASCII" in STOP_REASONS["repetition"] and "diagram tool" in STOP_REASONS["repetition"]


def test_a_real_server_crash_is_still_retried_unchanged_and_other_errors_still_stop():
    llm = Failing([say("recovered")], ["unexpected EOF"])
    loop = AgentLoop(llm, [], "system", budget_tokens=10**5)
    loop.retry_pause = 0.0
    assert loop.run([HumanMessage(content="hi")]).final == "recovered" and llm.calls[0] == llm.calls[1]
    res = AgentLoop(Failing([], ["401 unauthorized"]), [], "system", budget_tokens=10**5).run([HumanMessage(content="hi")])
    assert res.stop == "model_error"


def test_qwen3_coder_gets_the_sampling_its_model_card_recommends_and_other_models_keep_theirs(monkeypatch):
    for k in ("ATUN_TEMPERATURE", "ATUN_TOP_P", "ATUN_TOP_K", "ATUN_REPEAT_PENALTY"):
        monkeypatch.delenv(k, raising=False)
    assert sampling_for("qwen3-coder:30b") == {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "repeat_penalty": 1.05}
    assert sampling_for("atun-qwen3-coder-30b-a3b-instruct-gguf-ud-q3_k_xl:latest")["repeat_penalty"] == 1.05
    assert sampling_for("hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M") == {"temperature": 0.6, "top_p": 0.95, "top_k": 20, "repeat_penalty": 1.05}      # any Qwen3.x: low temperature loops
    assert sampling_for("atun-qwen3.8:latest")["temperature"] == 0.6 and sampling_for("llama3.1:8b") == {"temperature": 0.1}
    monkeypatch.setenv("ATUN_TEMPERATURE", "0.2")
    monkeypatch.setenv("ATUN_REPEAT_PENALTY", "1.2")
    monkeypatch.setenv("ATUN_TOP_K", "40")
    assert sampling_for("qwen3-coder:30b") == {"temperature": 0.2, "top_p": 0.8, "top_k": 40, "repeat_penalty": 1.2}      # the user's settings win
    assert sampling_for("llama3.1:8b") == {"temperature": 0.2, "top_k": 40, "repeat_penalty": 1.2}                           # ...for any model


def test_the_ollama_client_is_built_with_those_options(monkeypatch):
    for k in ("ATUN_TEMPERATURE", "ATUN_TOP_P", "ATUN_TOP_K", "ATUN_REPEAT_PENALTY"):
        monkeypatch.delenv(k, raising=False)
    c = ollama_llm("qwen3-coder:30b")
    assert (c.temperature, c.top_p, c.top_k, c.repeat_penalty) == (0.7, 0.8, 20, 1.05)
    d = ollama_llm("llama3.1:8b")
    assert d.temperature == 0.1 and d.top_k is None and d.repeat_penalty is None


def test_the_instructions_tell_the_model_not_to_draw_ascii_art():
    import tempfile
    from pathlib import Path

    from atun.core.prompts import SYSTEM
    from atun.runtime.session import Session
    from atun.tools.registry import make_tools
    doc_write = {t.name: t for t in make_tools(Session(root=Path(tempfile.mkdtemp()), mode="auto"))}["doc_write"]
    assert "NEVER draw diagrams as ASCII art" in doc_write.description and "write it in parts" in doc_write.description
    assert "Never draw ASCII-art" in SYSTEM
