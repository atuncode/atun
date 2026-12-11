"""The response contract: when the user is asking for an opinion/review ("advice") or pushing back on something the agent just said
("pushback"), the model is reminded to answer in a fixed shape -- a verdict, what it found, 2-3 options with a recommendation, a concrete
next step -- instead of silently fixing the code or giving a vague, unstructured reply. For an ordinary task (add this, fix that) nothing
is added: the usual "done / files changed / verified / left" shape in prompts.py already covers it.

Classification is deliberately conservative: a miss (not recognising an advice/pushback turn) just falls back to today's behaviour, which is
no regression. A false positive on a TASK would wrongly tell the model not to edit files, which is the one thing this must never do, so advice
and pushback both require fairly explicit wording, not just "sounds like a question".

Delivered the same way the todo list is (core/loop.py's AgentLoop.todo_text): a reminder appended to the model's request on every call of the
turn, never stored in history, so it survives context trimming and a long multi-step turn (check first, then answer) without ever being
written down as something the user said. Measured in evals/answer_style: +13% overall, pushback_true 45%->100% (the agent stopped editing
before proposing), no change on task-shaped requests."""
import re
from typing import List

from langchain_core.messages import BaseMessage

ADVICE_RE = re.compile(
    r"\b(what do you think|should (we|i)|do you (recommend|think)|your (opinion|recommendation|take)|which (approach|option)|"
    r"is it worth|would you|^review\b|\breview\b.{0,20}\b(improve|think)|how (could|should|can) (we|i)|"
    r"qu[eé] opinas|qu[eé] piensas|deber[ií]amos|recomiendas|tu opini[oó]n|qu[eé] te parece|conviene)\b", re.I)
PUSHBACK_RE = re.compile(
    r"^\W*(no[,.]?\s|that'?s (wrong|not right|incorrect)|you'?re wrong|that (still )?doesn'?t work|it (still )?doesn'?t work|"
    r"(that|it) didn'?t work|i (still )?(see|get|found) (an?|two|\d+) (error|fail)|\d+ (tests?|of them) fail|"
    r"(they|it) (still )?fails?|you didn'?t (run|check|verify)|no es (cierto|as[ií]|correcto)|est[aá] mal|no funciona|"
    r"sigue fallando|no lo hiciste|eso (no|est[aá]) (mal|bien))", re.I)

CONTRACT_ADVICE = (
    "[reminder from atun, not from the user] This looks like a question or a review, not an instruction to change files. Answer in this shape: "
    "first line the verdict, no praise and no filler; then what you found (only facts you checked in the project); then **Proposal:** two or three "
    "options with a clear recommendation and its trade-off; finish with **Next:** one concrete action you will take if the user says go. "
    "Warm, specific, no flattery. Do not edit files: propose first, unless the user's own words ask you to make the change."
)
CONTRACT_PUSHBACK = (
    "[reminder from atun, not from the user] The user is pushing back on something you said or did. Before answering, check the claim with a "
    "tool (run the tests, read the code) -- do not just agree or just re-fix the code. If the user is right, say so in one sentence (what was "
    "wrong) and find the real cause; if the evidence says otherwise, say so politely and show the output, do not cave. Then **Proposal:** two or "
    "three options with a recommendation, and **Next:** one concrete action. Do not edit files until you have proposed what to do."
)


def had_assistant_turn(history: List[BaseMessage]) -> bool:
    return any(m.type == "ai" and str(getattr(m, "content", "")).strip() for m in history)


def classify_request(text: str, has_prior_turn: bool) -> str:
    """'advice' | 'pushback' | '' for an ordinary task. Conservative on purpose: unsure means ''  (today's behaviour)."""
    t = (text or "").strip()
    if not t:
        return ""
    if has_prior_turn and PUSHBACK_RE.search(t):
        return "pushback"
    if ADVICE_RE.search(t):
        return "advice"
    return ""


def contract_for(kind: str) -> str:
    return {"advice": CONTRACT_ADVICE, "pushback": CONTRACT_PUSHBACK}.get(kind, "")
