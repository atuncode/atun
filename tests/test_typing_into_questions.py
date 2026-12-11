"""The bug: words typed for the agent while a question (`allow? y/n`) popped up landed in the question's line, and a sentence ending in `a` could be read as
"[a]lways allow". Questions start empty, typed words are kept for the person's box, and only a bare choice is an answer."""
import os
import re
import select
import sys
import time

import pytest

from atun.ui import paste
from atun.ui.jobs import Approvals
from atun.ui.paste import PENDING, answer_or_park, parked_text

VALID = {"y", "yes", "n", "no", "s", "session", "a", "always", "p", "program"}


@pytest.fixture(autouse=True)
def clean():
    PENDING.clear()
    yield
    PENDING.clear()


# ------------------------------------------------------------------ what counts as an answer
@pytest.mark.parametrize("typed,answer", [("y", "y"), ("Y", "y"), (" n ", "n"), ("yes", "yes"), ("a", "a"), ("", ""), ("yes please", "yes"), ("no thanks", "no"), ("a ", "a")])
def test_a_bare_choice_is_an_answer(typed, answer):
    assert answer_or_park(typed, VALID) == answer and "text" not in PENDING


@pytest.mark.parametrize("typed", [
    "use option a", "please add a", "make the header smaller y", "do it s", "reduce space on top of the page below the menu", "no, use tabs", "yes and also add tests",
    "always check the logs a", "keep the a",
])
def test_a_sentence_is_a_message_for_the_agent_never_an_answer(typed, capsys):
    assert answer_or_park(typed, VALID) == "?"                                  # asked again
    assert PENDING["text"] == typed.strip() and "kept in your box" in capsys.readouterr().out


def test_one_stray_word_is_left_for_the_caller_to_call_not_a_choice():
    assert answer_or_park("maybe", VALID) == "maybe" and "text" not in PENDING


def test_messages_parked_twice_are_joined_in_order():
    answer_or_park("first words here", VALID)
    answer_or_park("and then more words", VALID)
    assert PENDING["text"] == "first words here and then more words"


# ------------------------------------------------------------------ the question starts empty and your words come back
class FakeReadline:
    def __init__(self):
        self.hook, self.inserted = None, []

    def set_pre_input_hook(self, fn):
        self.hook = fn

    def insert_text(self, t):
        self.inserted.append(t)

    def redisplay(self):
        pass

    def fire_input(self):
        """What readline does at the start of the next input(): run the hook if there is one."""
        if self.hook:
            self.hook()


def test_the_question_starts_on_an_empty_line_and_your_words_come_back_after(monkeypatch):
    rl = FakeReadline()
    monkeypatch.setitem(sys.modules, "readline", rl)
    monkeypatch.setattr(paste, "drain_typeahead", lambda: "typed ahead")
    paste.prefill("reduce space on top")                                           # the box handing your half-typed words back, as the REPL does
    assert rl.hook is not None
    seen = {}

    def question():
        rl.fire_input()                                                            # the question's input() starting
        seen["inserted"], seen["pending"] = list(rl.inserted), dict(PENDING)
        PENDING["text"] = "a message typed while answering"                        # and a message-like line was parked during it
        return "y"
    assert Approvals().wrap(question, "q")() == "y"
    assert seen["inserted"] == [] and seen["pending"] == {}                        # nothing was inserted into the question, nothing pending in its way
    assert PENDING["text"] == "reduce space on top typed ahead a message typed while answering"
    rl.inserted.clear()
    rl.fire_input()
    assert rl.inserted == ["reduce space on top typed ahead a message typed while answering"]      # and the NEXT prompt (the input box) gets all of it


def test_a_stale_hook_is_cleared_when_the_box_takes_the_text(monkeypatch):
    rl = FakeReadline()
    monkeypatch.setitem(sys.modules, "readline", rl)
    paste.prefill("words")
    paste.clear_prefill_hook()
    rl.fire_input()
    assert rl.inserted == []


def test_nothing_changes_for_a_question_when_nothing_was_typed(monkeypatch):
    monkeypatch.setattr(paste, "drain_typeahead", lambda: "")
    assert Approvals().wrap(lambda: "n", "q")() == "n" and PENDING == {}


def test_the_question_returns_even_if_the_prompt_raises(monkeypatch):
    monkeypatch.setattr(paste, "drain_typeahead", lambda: "kept")
    PENDING["text"] = "mine"

    def boom():
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        Approvals().wrap(boom, "q")()
    assert PENDING["text"] == "mine kept"                                          # a Ctrl+C at the question loses none of your words


# ------------------------------------------------------------------ the real terminal
@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
@pytest.mark.parametrize("fixed", [True, False])
def test_in_a_real_terminal_typed_words_stay_out_of_the_question(fixed):
    import pty
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    child = f'''
import sys; sys.path.insert(0, {repo!r})
from atun.ui import paste
from atun.ui.jobs import Approvals
paste.prefill("reduce space on top")
import time; time.sleep(0.6)
def question():
    return paste.answer_or_park(input("    allow? [y]es once / [n]o: "), {{"y", "n", "yes", "no"}})
ans = {"Approvals().wrap(question, 'q')()" if fixed else "question()"}
print("\\nANSWER=%r PENDING=%r" % (ans, paste.PENDING.get("text")))
'''
    pid, fd = pty.fork()
    if pid == 0:
        os.environ["TERM"] = "xterm"
        os.execv(sys.executable, [sys.executable, "-I", "-c", child])
    time.sleep(0.2)
    os.write(fd, b"typed ahead")
    out, deadline, sent = b"", time.time() + 15, False
    while time.time() < deadline:
        ready, _, _ = select.select([fd], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
        if b"allow?" in out and not sent:
            time.sleep(0.4)
            os.write(fd, b"y\r")
            sent = True
        if b"ANSWER=" in out and out.rstrip().endswith(b")") or b"ANSWER=" in out and b"PENDING=" in out:
            break
    try:
        os.waitpid(pid, os.WNOHANG)
    except OSError:
        pass
    text = re.sub(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b[()][A-Z0-9]|\r", b"", out).decode("utf-8", "ignore")
    prompt = next(ln for ln in text.splitlines() if "allow?" in ln)
    result = next(ln for ln in text.splitlines() if ln.startswith("ANSWER="))
    if fixed:
        assert prompt.rstrip().endswith("[n]o: y"), prompt                          # only what the person answered is on the question's line
        assert "ANSWER='y'" in result and "reduce space on top" in result and "typed ahead" in result      # accepted, and the words are kept for the box
    else:
        assert "reduce space on top" in prompt.split("[n]o:")[1]                    # (documents the bug this guards against: the words landed in the question)
