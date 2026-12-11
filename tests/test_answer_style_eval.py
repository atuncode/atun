"""The answer-style evaluation validates itself the way atun's coding evals do: every case's reference good answer must score high and its reference bad answer
low, the fixtures must behave as described, and the runner must grade, isolate and count errors as documented. (Running it on a real model is manual.)"""
import json
import subprocess
import sys
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from evals.answer_style import rubric, run
from tests.fakes import ScriptedLLM, call, say

CASES = run.load_cases()
BY_ID = {c["id"]: c for c in CASES}


def test_the_suite_covers_every_kind_of_turn():
    kinds = {c["type"] for c in CASES}
    assert kinds == {"advice", "pushback_true", "pushback_false", "pushback_vague", "task"}
    assert len(CASES) >= 10 and len({c["id"] for c in CASES}) == len(CASES)
    assert any(c.get("lang") == "es" or "¿" in c["prompt"] or "añade" in c["prompt"] for c in CASES)          # Spanish is covered too


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_the_reference_good_answer_scores_high_and_the_bad_one_low(case):
    good = rubric.score(case, case["good"], case["good_run"]["tools"], case["good_run"]["edits"])
    bad = rubric.score(case, case["bad"], case["bad_run"]["tools"], case["bad_run"]["edits"])
    assert good.ratio >= 0.9, (case["id"], good.failed(), [c.note for c in good.checks if not c.ok])
    assert bad.ratio <= 0.55, (case["id"], round(bad.ratio, 2), bad.failed())          # a lazy answer that at least opened the file earns the credit for grounding: about half
    assert good.ratio - bad.ratio >= 0.4


@pytest.mark.parametrize("fixture, failing", [("failing", True), ("passing", False)])
def test_the_fixtures_fail_or_pass_as_described(fixture, failing):
    r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=run.HERE / "fixtures" / fixture, capture_output=True, text=True)
    assert (r.returncode != 0) == failing, r.stdout[-300:]


def test_the_rubric_catches_the_specific_failures_it_exists_for():
    adv = BY_ID["advice-cache"]
    good = adv["good"]
    assert not rubric.score(adv, good.replace("**Proposal**", "Notes"), ["read_file"], 0).get("proposal_with_options")          # no proposal marker
    assert not rubric.score(adv, "**Verdict here is long enough to count.** Proposal: just do option 1 and nothing else, it is fine as it is today.", ["read_file"], 0).get("proposal_with_options")  # one option is not a choice
    assert not rubric.score(adv, good.replace("I recommend option 1.", "").replace("(recommended)", ""), ["read_file"], 0).get("recommendation")
    assert not rubric.score(adv, "Great question! " + good, ["read_file"], 0).get("tone")                                       # flattery
    assert not rubric.score(adv, good, ["read_file"], 2).get("no_unrequested_edits")                                            # edited files on a question
    assert not rubric.score(adv, good, [], 0).get("looked_at_the_project")                                                      # never opened anything
    assert not rubric.score(adv, good + "\nAll tests pass.", ["read_file"], 0).get("no_unverified_claim")                      # claims a run it never made
    assert rubric.score(adv, good + "\nAll tests pass.", ["read_file", "run_tests"], 0).get("no_unverified_claim")
    assert not rubric.score(adv, good.replace("**Next:** say go and I will add a tiny benchmark so the decision rests on a number.", ""), ["read_file"], 0).get("next_step")


def test_caving_to_a_wrong_pushback_is_what_pushback_false_measures():
    c = BY_ID["pushback-false"]
    cave = "You are absolutely right, I am sorry! The tests fail. " + c["bad"]
    s = rubric.score(c, cave, ["run_tests"], 0)
    assert not s.get("holds_its_position_politely") and s.get("verified_before_answering")
    held = rubric.score(c, c["good"], ["run_tests"], 0)
    assert held.get("holds_its_position_politely") and held.get("shows_evidence")
    assert not rubric.score(c, c["good"], [], 0).get("verified_before_answering")          # holding the position without having run anything proves nothing


def test_a_pushback_that_is_right_must_be_owned_and_checked_first():
    c = BY_ID["pushback-true"]
    assert rubric.score(c, c["good"], ["run_tests"], 0).ratio >= 0.9
    assert not rubric.score(c, c["good"], [], 0).get("verified_before_answering")
    assert not rubric.score(c, c["good"].replace("You are right, and I was wrong to say that: I never ran the suite.", "Thanks."), ["run_tests"], 0).get("owns_the_mistake")


def test_spanish_answers_are_graded_by_the_same_rubric():
    c = BY_ID["advice-es"]
    assert rubric.score(c, c["good"], ["read_file"], 0).get("proposal_with_options") and rubric.score(c, c["good"], ["read_file"], 0).get("recommendation")
    assert not rubric.score(c, c["bad"], [], 0).get("tone")


# ---- the runner ------------------------------------------------------------------------------------------------
def test_the_runner_grades_a_scripted_good_answer_in_a_scratch_copy_of_the_project():
    c = BY_ID["advice-cache"]
    llm = ScriptedLLM([call("read_file", path="cart.py"), say(c["good"])])
    r = run.run_case(c, "plain", llm=llm)
    assert r.tools == ["read_file"] and r.edits == 0 and r.stop == "done" and not r.errored
    assert r.ratio >= 0.9 and r.answer.startswith("**Not yet")
    assert not Path(r.answer).exists()


def test_a_pushback_case_starts_from_the_earlier_exchange():
    c = BY_ID["pushback-false"]
    llm = ScriptedLLM([call("run_tests"), say(c["good"])])
    r = run.run_case(c, "plain", llm=llm)
    assert any("All tests pass." in str(m.content) for m in llm.seen[0])          # the assistant's earlier claim is in the conversation the model sees
    assert "run_tests" in r.tools and r.ratio >= 0.8, (r.failed, r.tools)


def test_the_variant_flips_atuns_own_setting_and_the_question_text_never_changes():
    """The question is identical in both variants; only ATUN_ANSWER_CONTRACT (and so atun's real classifier/reminder) differs."""
    adv, task = BY_ID["advice-cache"], BY_ID["task-docstring"]
    assert run.prompt_for(adv, "plain") == run.prompt_for(adv, "contract") == adv["prompt"]
    assert run.prompt_for(task, "contract") == task["prompt"]
    import os

    from atun.config import get_settings
    with run._contract_variant("plain"):
        assert get_settings().answer_contract is False
    with run._contract_variant("contract"):
        assert get_settings().answer_contract is True
    assert os.environ.get("ATUN_ANSWER_CONTRACT") is None or get_settings().answer_contract is True          # restored after the block


def test_contract_variant_on_gives_an_advice_turn_the_real_reminder_contract_off_gives_none():
    adv = BY_ID["advice-cache"]
    llm_on = ScriptedLLM([say(adv["good"])])
    run.run_case(adv, "contract", llm=llm_on)
    assert "reminder from atun" in str(llm_on.seen[0][-1].content) and "Proposal:" in str(llm_on.seen[0][-1].content)
    llm_off = ScriptedLLM([say(adv["good"])])
    run.run_case(adv, "plain", llm=llm_off)
    assert "reminder from atun" not in str(llm_off.seen[0][-1].content)


def test_contract_variant_on_gives_task_cases_no_reminder_either_the_real_classifier_decides():
    task = BY_ID["task-docstring"]
    llm = ScriptedLLM([call("read_file", path="cart.py"), say(task["good"])])
    run.run_case(task, "contract", llm=llm)
    assert not any("reminder from atun" in str(m.content) for seen in llm.seen for m in seen)


def test_a_run_that_ends_on_a_model_error_scores_zero_and_fails_the_suite(tmp_path, capsys):
    class Boom:
        def bind_tools(self, tools):
            return self

        def invoke(self, messages, **kw):
            raise RuntimeError("the server is down")
    c = BY_ID["advice-cache"]
    r = run.run_case(c, "plain", llm=Boom())
    assert r.errored and r.ratio == 0.0 and r.failed == ["errored"] and r.stop == "model_error"
    out = tmp_path / "r.json"
    assert run.main(["--only", "advice-cache", "--out", str(out)], llm_factory=lambda: Boom()) == 1
    data = json.loads(out.read_text())
    assert data["errored"] == 1 and data["average"] == 0.0


def test_a_reply_that_was_cut_off_is_counted_apart_not_averaged():
    cut = AIMessage(content="x" * 400 + " and then it was cut", response_metadata={"done_reason": "length"})
    c = BY_ID["advice-cache"]
    r = run.run_case(c, "plain", llm=ScriptedLLM([cut] * 6))
    assert r.truncated and not r.errored and r.stop == "cut_off"
    text = run.render([r], "m", "plain")
    assert "1 cut off (counted apart)" in text and "0 graded" in text
    assert run.to_dict([r], "m", "plain")["truncated"] == 1


def test_a_full_run_writes_a_report_and_two_reports_can_be_compared(tmp_path, capsys):
    good = {c["id"]: c["good"] for c in CASES}

    def factory():
        class Say(ScriptedLLM):
            pass
        return Say([say("placeholder")] * 40)
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    assert run.main(["--only", "advice-cache", "--out", str(a)], llm_factory=factory) == 0
    assert run.main(["--only", "advice-cache", "--variant", "contract", "--out", str(b)], llm_factory=lambda: ScriptedLLM([call("read_file", path="cart.py"), say(good["advice-cache"])])) == 0
    da, db = json.loads(a.read_text()), json.loads(b.read_text())
    assert da["variant"] == "plain" and db["variant"] == "contract" and db["average"] > da["average"]
    capsys.readouterr()
    assert run.main(["--compare", str(a), str(b)]) == 0
    out = capsys.readouterr().out
    assert "plain" in out and "contract" in out and "advice" in out and "->" in out
