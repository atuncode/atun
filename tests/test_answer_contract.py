"""The response contract (atun/core/contract.py): advice and pushback turns get a reminder to answer with a verdict, grounded facts, a
proposal and a next step; an ordinary task gets nothing. Classification must stay conservative: a miss falls back to today's behaviour,
and the real risk (a false positive on a task, telling the model not to edit when the user asked for an edit) must not happen."""
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from atun.core.contract import classify_request, contract_for, had_assistant_turn

ADVICE_PROMPTS = [
    "What do you think about adding caching to total()? Should we do it?",
    "review cart.py and tell me what you would improve",
    "¿qué opinas de cómo está escrito cart.py? ¿qué mejorarías?",
    "how could we make this project easier to test?",
    "should we switch from tuples to a dataclass for the items? give me your recommendation",
]
PUSHBACK_PROMPTS = [
    "that's wrong, I just ran them and two fail",
    "no, I think they fail, you didn't run anything",
    "that doesn't work",
]
TASK_PROMPTS = [
    "add a one-line docstring at the top of the cart module",
    "añade un test para un descuento de 0.5",
    "fix the bug in parser.py",
    "create a new file called utils.py with a helper function",
    "run the tests",
    "hello, how are you",
    "what is 2+2",
]


@pytest.mark.parametrize("prompt", ADVICE_PROMPTS)
def test_advice_prompts_are_classified_as_advice(prompt):
    assert classify_request(prompt, has_prior_turn=False) == "advice"
    assert classify_request(prompt, has_prior_turn=True) == "advice"          # advice does not depend on prior history


@pytest.mark.parametrize("prompt", PUSHBACK_PROMPTS)
def test_pushback_prompts_need_a_prior_assistant_turn(prompt):
    assert classify_request(prompt, has_prior_turn=True) == "pushback"
    assert classify_request(prompt, has_prior_turn=False) == ""              # nothing to push back on yet: never misread as advice either


@pytest.mark.parametrize("prompt", TASK_PROMPTS)
def test_ordinary_tasks_and_chat_get_no_contract_the_real_risk_case(prompt):
    """The one failure mode that matters: a task wrongly classified as advice/pushback would tell the model not to edit files."""
    assert classify_request(prompt, has_prior_turn=False) == ""
    assert classify_request(prompt, has_prior_turn=True) == ""


def test_empty_text_is_never_classified():
    assert classify_request("", True) == "" and classify_request("   ", True) == ""


def test_contract_text_names_the_required_shape_and_never_both_at_once():
    advice, pushback = contract_for("advice"), contract_for("pushback")
    assert "Proposal:" in advice and "Next:" in advice and "Do not edit files" in advice
    assert "Proposal:" in pushback and "Next:" in pushback and "check the claim with a" in pushback.lower()
    assert advice != pushback
    assert contract_for("") == "" and contract_for("task") == "" and contract_for("anything else") == ""


def test_had_assistant_turn():
    assert not had_assistant_turn([])
    assert not had_assistant_turn([HumanMessage(content="hi")])
    assert not had_assistant_turn([AIMessage(content="")])                    # empty content: nothing was really said
    assert had_assistant_turn([HumanMessage(content="hi"), AIMessage(content="hello")])


def test_atun_answer_contract_setting_defaults_on_and_is_togglable(monkeypatch):
    from atun.config import get_settings
    monkeypatch.delenv("ATUN_ANSWER_CONTRACT", raising=False)
    assert get_settings().answer_contract is True
    monkeypatch.setenv("ATUN_ANSWER_CONTRACT", "0")
    assert get_settings().answer_contract is False
