"""The model's reply is read as it is generated: live token counts (thinking and writing), tool calls assembled from pieces, a stop that
takes effect mid-reply, and a plain call for providers that cannot stream."""
from langchain_core.messages import AIMessage, AIMessageChunk

from atun.core.agent import ProjectAgent
from atun.runtime.session import Session


class StreamLLM:
    """Streams; a plain invoke() is a test failure (it must not be used when streaming is possible)."""

    def __init__(self, replies, invoke_reply=None):
        self.replies, self.invoke_reply, self.streams = list(replies), invoke_reply, 0

    def bind_tools(self, tools):
        return self

    def invoke(self, messages, **kw):
        if self.invoke_reply is None:
            raise AssertionError("plain invoke used although the model can stream")
        return self.invoke_reply

    def stream(self, messages, **kw):
        self.streams += 1
        yield from self.replies.pop(0)


def text_reply(*pieces, usage=(7, 2)):
    chunks = [AIMessageChunk(content=p) for p in pieces[:-1]]
    chunks.append(AIMessageChunk(content=pieces[-1], usage_metadata={"input_tokens": usage[0], "output_tokens": usage[1], "total_tokens": sum(usage)}))
    return chunks


def agent_for(tmp_path, llm):
    return ProjectAgent(Session(root=tmp_path, mode="auto"), llm=llm)


def test_a_streamed_reply_is_assembled_and_its_tokens_are_counted(tmp_path):
    a = agent_for(tmp_path, StreamLLM([text_reply("Hel", "lo ", "there", usage=(11, 3))]))
    events = []
    a.progress_callback = events.append
    assert a.ask("hi") == "Hello there"
    live = [e for e in events if e["type"] == "model_tokens"]
    assert live and live[0]["text_chars"] > 0                                           # the user could watch it count up
    end = next(e for e in events if e["type"] == "model_end")
    assert end["input"] == 11 and end["output"] == 3                                    # the exact numbers replace the estimate when it ends


def test_thinking_text_is_counted_separately_from_the_answer(tmp_path):
    thinking = [AIMessageChunk(content="", additional_kwargs={"reasoning_content": "let me think about this carefully"}),
                AIMessageChunk(content="", additional_kwargs={"reasoning_content": " and more"})]
    a = agent_for(tmp_path, StreamLLM([thinking + text_reply("Answer.")]))
    events = []
    a.progress_callback = events.append
    assert a.ask("hard question") == "Answer."
    seen = [e for e in events if e["type"] == "model_tokens"]
    assert seen[0] == {"type": "model_tokens", "text_chars": 0, "think_chars": len("let me think about this carefully")}      # the first chunk: all thinking, no answer yet


def test_a_tool_call_arrives_in_pieces_and_is_executed(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    call_pieces = [AIMessageChunk(content="", tool_call_chunks=[{"name": "read_file", "args": '{"pa', "id": "c1", "index": 0}]),
                   AIMessageChunk(content="", tool_call_chunks=[{"name": None, "args": 'th": "a.py"}', "id": None, "index": 0}])]
    llm = StreamLLM([call_pieces, text_reply("It sets x.")])
    a = agent_for(tmp_path, llm)
    assert a.ask("what is in a.py?") == "It sets x."
    assert llm.streams == 2
    tool_results = [m.content for m in a.history if m.type == "tool"]
    assert tool_results and "x = 1" in tool_results[0]


def test_a_stop_takes_effect_in_the_middle_of_a_long_reply(tmp_path):
    long_reply = [AIMessageChunk(content=f"word{i} ") for i in range(2000)]
    llm = StreamLLM([long_reply])
    a = agent_for(tmp_path, llm)

    def on_event(ev):
        if ev["type"] == "model_tokens":
            a.cancel()                                                                  # the user pressed Ctrl+C twice while it was generating
    a.progress_callback = on_event
    a.ask("write a very long answer")
    assert a.last_stop == "interrupted"                                                 # stopped within a chunk, not after 2,000 of them
    assert not llm.replies


def test_atun_stream_0_and_models_that_cannot_stream_use_a_plain_call(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_STREAM", "0")
    llm = StreamLLM([[AIMessageChunk(content="never used")]], invoke_reply=AIMessage(content="plain answer"))
    assert agent_for(tmp_path, llm).ask("hi") == "plain answer" and llm.streams == 0
    monkeypatch.delenv("ATUN_STREAM")
    from tests.fakes import ScriptedLLM, say
    assert agent_for(tmp_path, ScriptedLLM([say("scripted")])).ask("hi") == "scripted"      # no .stream at all: unchanged behavior


def todo_call(tasks):
    """The model writing (or updating) its own task list in this turn."""
    import json
    return [AIMessageChunk(content="", tool_call_chunks=[{"name": "todo_write", "args": json.dumps({"tasks": tasks}), "id": "t1", "index": 0}])]


def tool_reply():
    return [AIMessageChunk(content="", tool_call_chunks=[{"name": "list_dir", "args": '{"path": "."}', "id": "c1", "index": 0}])]


def test_silence_after_the_work_gets_asked_for_a_report_once(tmp_path):
    llm = StreamLLM([tool_reply(), text_reply(""), text_reply("It lists fine; nothing is wrong.")])
    out = agent_for(tmp_path, llm).ask("check the folder")
    assert "nothing is wrong" in out
    assert llm.streams == 3


def test_if_it_stays_silent_the_record_of_steps_is_shown(tmp_path):
    llm = StreamLLM([tool_reply(), text_reply(""), text_reply("")])
    out = agent_for(tmp_path, llm).ask("check the folder")
    assert "only the record" in out and "listing" in out


def test_it_may_not_stop_while_its_own_todo_list_has_open_items(tmp_path):
    llm = StreamLLM([todo_call("- [ ] fix the paths"), text_reply("done for now"), text_reply("still done"), text_reply("really done"), text_reply("I give up, fine")])
    a = agent_for(tmp_path, llm)
    out = a.ask("fix everything")
    assert llm.streams == 5 and "give up" in out          # it wrote the list, then: three nudges, and only then it is allowed to stop


def test_a_finished_todo_list_does_not_hold_it_back(tmp_path):
    llm = StreamLLM([text_reply("all done")])
    a = agent_for(tmp_path, llm)
    a.sess.todos = [{"text": "fix the paths", "status": "done"}]
    assert a.ask("fix everything") == "all done" and llm.streams == 1


def test_a_finished_todo_list_from_a_different_task_is_cleared_before_a_new_question(tmp_path):
    """From the bug report: a crash on a brand-new, unrelated question showed /continue's stale 6/6-done checklist from the
    PREVIOUS (already finished) task, as if it were the new task's status. A genuinely new question starts with a clean list
    when the old one is fully done; it is untouched when the old one still has open work, and a /continue (resume) never clears it."""
    llm = StreamLLM([text_reply("ok")])
    a = agent_for(tmp_path, llm)
    a.sess.todos = [{"text": "old finished task", "status": "done"}]
    a.ask("a brand new, unrelated question")
    assert a.sess.todos == []

    llm2 = StreamLLM([text_reply("ok")])
    b = agent_for(tmp_path, llm2)
    b.sess.todos = [{"text": "still going", "status": "doing"}]
    b.ask("a brand new, unrelated question")
    assert b.sess.todos == [{"text": "still going", "status": "doing"}]          # open work is never silently dropped

    llm3 = StreamLLM([text_reply("ok")])
    c = agent_for(tmp_path, llm3)
    c.sess.todos = [{"text": "old finished task", "status": "done"}]
    c.ask(c.resume_prompt())
    assert c.sess.todos == [{"text": "old finished task", "status": "done"}]     # /continue itself is never treated as the "new question" case


def test_announcing_an_action_without_doing_it_gets_pushed_on(tmp_path):
    llm = StreamLLM([tool_reply(), text_reply("Now I have all the photos. Let me rewrite the document with the title fix:"), tool_reply(),
                     text_reply("Rewritten: title fixed, photos added.")])
    out = agent_for(tmp_path, llm).ask("fix the document")
    assert "Rewritten" in out and llm.streams == 4


def test_a_plain_finished_answer_is_not_pushed(tmp_path):
    llm = StreamLLM([tool_reply(), text_reply("The document is fixed. I replaced the title and added the photos.")])
    out = agent_for(tmp_path, llm).ask("fix the document")
    assert "is fixed" in out and llm.streams == 2


def test_a_closing_offer_is_not_mistaken_for_an_unkept_promise(tmp_path):
    llm = StreamLLM([tool_reply(), text_reply("Done: the report is saved in report.docx. Let me know if you want changes.")])
    out = agent_for(tmp_path, llm).ask("make the report")
    assert "report.docx" in out and llm.streams == 2


def test_the_todo_list_is_shown_with_current_statuses_when_it_is_told_to_continue(tmp_path):
    llm = StreamLLM([todo_call("- [x] read the code\n- [~] fix the paths\n- [ ] run the build"), text_reply("done for now"), text_reply("ok, done"), text_reply("ok"), text_reply("ok")])
    a = agent_for(tmp_path, llm)
    lines = []
    a.ask("fix everything", on_event=lines.append)
    shown = "\n".join(lines)
    assert "Todo list: 1/3 done" in shown
    assert "✔ read the code" in shown and "◐ fix the paths" in shown and "☐ run the build" in shown


def test_todo_view_is_aligned_counts_done_and_is_empty_without_items():
    from atun.tools.planning import todo_view
    assert todo_view([]) == ""
    v = todo_view([{"text": f"t{i}", "status": "done" if i < 3 else "failed" if i == 3 else "pending"} for i in range(1, 11)])
    rows = v.splitlines()
    assert rows[0] == "Todo list: 2/10 done" or rows[0].startswith("Todo list: 2/10")
    assert rows[1].startswith("   1. ✔ t1") and rows[10].startswith("  10. ☐ t10") and "✗ t3" in rows[3]


class SeenLLM(StreamLLM):
    def __init__(self, replies):
        super().__init__(replies)
        self.sent = []

    def stream(self, messages, **kw):
        self.sent.append(list(messages))
        yield from super().stream(messages, **kw)


def test_the_open_todo_list_is_in_every_request_but_never_stored(tmp_path):
    llm = SeenLLM([text_reply("all done")])
    a = agent_for(tmp_path, llm)
    a.sess.todos = [{"text": "read the code", "status": "done"}, {"text": "fix the paths", "status": "doing"}]
    a.ask("spin up the server")
    last = llm.sent[0][-1]
    assert "reminder from atun" in last.content and "[~] fix the paths" in last.content and "[x] read the code" in last.content
    assert not any("reminder from atun" in str(getattr(m, "content", "")) for m in a.history)     # shown, not remembered
    llm2 = SeenLLM([text_reply("fine")])
    b = agent_for(tmp_path, llm2)
    b.sess.todos = [{"text": "x", "status": "done"}]
    b.ask("hi")
    assert not any("reminder from atun" in str(m.content) for m in llm2.sent[0])                          # nothing open: nothing added


def test_progress_between_nudges_resets_the_allowance(tmp_path):
    """Three nudges used to end the turn with items open even when the model worked in between."""
    replies = [todo_call("- [ ] many things")]
    for _ in range(5):
        replies += [text_reply("step done, more to do"), tool_reply()]
    replies += [todo_call("- [x] many things"), text_reply("finished everything")]
    llm = StreamLLM(replies)
    a = agent_for(tmp_path, llm)
    assert a.ask("do it all") == "finished everything"
    assert llm.streams == len(replies)                       # five rounds of (stall, nudge, real tool step): more than 3 nudges in total, all allowed


LONG_ANSWER = "Here is what happened with the audio player. " + "The player is fine; the files are GSM 6.10, which browsers cannot play. " * 4


def test_the_answer_is_not_lost_when_later_replies_are_empty_or_short(tmp_path):
    """Reported: 'save this to an .md' -> nudges -> '(no final answer; stopped: done)'."""
    llm = StreamLLM([tool_reply(), text_reply(LONG_ANSWER), text_reply(""), text_reply("ok")])
    a = agent_for(tmp_path, llm)
    a.sess.todos = [{"text": "old item", "status": "pending"}]
    out = a.ask("explain what happened")
    assert "GSM 6.10" in out and "no final answer" not in out


def test_open_items_from_an_earlier_request_do_not_hijack_a_new_one(tmp_path):
    llm = StreamLLM([tool_reply(), text_reply("Saved the notes to NOTES.md. Come back whenever you like.")])
    a = agent_for(tmp_path, llm)
    a.sess.todos = [{"text": "finish the old work", "status": "pending"}, {"text": "and more", "status": "pending"}]    # not touched in this turn
    out = a.ask("save this on an .md, I'll come back later")
    assert "Saved the notes" in out and llm.streams == 2                       # no nudge to carry on with the old list


def test_a_list_written_in_this_turn_still_holds_it_to_finishing(tmp_path):
    llm = StreamLLM([todo_call("- [ ] a\n- [ ] b"), text_reply("planned it, done for now"), todo_call("- [x] a\n- [x] b"), text_reply("really finished")])
    a = agent_for(tmp_path, llm)
    out = a.ask("build the thing")
    assert out == "really finished" and llm.streams == 4                       # one nudge, then it carried on and closed the list


def test_a_resumed_task_counts_its_open_items(tmp_path):
    llm = StreamLLM([text_reply("stopping"), todo_call("- [x] carry on"), text_reply("finished")])
    a = agent_for(tmp_path, llm)
    a.sess.todos = [{"text": "carry on", "status": "doing"}]
    out = a.ask(a.resume_prompt())
    assert out == "finished" and llm.streams == 3


def cut_reply(text="Now I'll write the comprehensive enterprise guide.", reason="length", out=4096):
    return [AIMessageChunk(content=text, response_metadata={"done_reason": reason},
                           usage_metadata={"input_tokens": 100, "output_tokens": out, "total_tokens": 100 + out})]


def test_a_reply_cut_off_at_the_length_limit_gets_a_split_it_up_instruction(tmp_path):
    """Reported: a whole guide in one call is cut off, nothing valid comes out, and 'it said it would act' was nudged three times in vain."""
    llm = SeenLLM([tool_reply(), cut_reply(), tool_reply(), text_reply("The guide is written in parts and the document is built.")])
    a = agent_for(tmp_path, llm)
    lines = []
    out = a.ask("write the enterprise guide", on_event=lines.append)
    assert any("at the length limit" in ln and "1/3" in ln for ln in lines)
    nudge = llm.sent[2][-1].content                       # what the model got after the cut-off
    assert "CUT OFF" in nudge and "append=true" in nudge and "doc_write" in nudge
    assert "keeping it going" not in "\n".join(lines)     # it was not misread as 'announced an action and did nothing'
    assert "built" in out and a.last_stop == "done"


def test_a_reply_that_used_the_whole_budget_counts_as_cut_off_even_without_a_reason(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_MAX_TOKENS", "4096")                          # a user-set cap: a reply that reaches it was cut off
    cap = 4096
    llm = SeenLLM([tool_reply(), cut_reply(reason="", out=cap), text_reply("Done in smaller parts.")])
    a = agent_for(tmp_path, llm)
    lines = []
    a.ask("write the guide", on_event=lines.append)
    assert any("at the length limit" in ln for ln in lines)


def test_a_normal_short_stop_is_not_taken_for_a_cut_off(tmp_path):
    llm = SeenLLM([tool_reply(), cut_reply(text="All finished, here is the summary of what I did.", reason="stop", out=40)])
    a = agent_for(tmp_path, llm)
    lines = []
    out = a.ask("check", on_event=lines.append)
    assert "summary" in out and not any("cut off" in ln for ln in lines)


def test_when_the_nudges_run_out_it_says_it_stalled_instead_of_showing_its_promise_as_the_answer(tmp_path):
    promise = "Now I will write the guide and then generate the documents."
    llm = StreamLLM([todo_call("- [ ] write\n- [ ] build"), tool_reply()] + [text_reply(promise)] * 5)
    a = agent_for(tmp_path, llm)
    out = a.ask("write the guide")
    assert a.last_stop == "stalled"
    assert "(stopped: the model kept saying what it would do next" in out and "/continue" in out
    assert "todo item(s) still open" in out


def test_a_cut_off_is_only_retried_three_times(tmp_path):
    llm = SeenLLM([tool_reply()] + [cut_reply()] * 6)
    a = agent_for(tmp_path, llm)
    lines = []
    a.ask("write it all", on_event=lines.append)
    assert sum("at the length limit" in ln for ln in lines) == 3


def test_an_object_given_for_a_string_parameter_is_passed_as_its_json_text(tmp_path):
    """Reported: diagram(spec={...}) was rejected five times with 'spec: Input should be a valid string'; the model then settled for a plainer diagram."""
    import json

    from langchain_core.tools import tool

    from atun.core.toolcalls import fit_args

    @tool
    def draw(path: str, spec: str = "", overwrite: bool = False) -> str:
        """Draw."""
        return "drew " + path + " " + json.dumps(json.loads(spec), sort_keys=True)
    spec = {"title": "T", "nodes": [{"id": "a", "label": "A"}], "edges": []}
    fitted = fit_args(draw, {"path": "d.png", "spec": spec, "overwrite": "True"})
    assert isinstance(fitted["spec"], str) and json.loads(fitted["spec"]) == spec
    assert fitted["overwrite"] == "True"                                   # booleans in text are the validator's job, left alone
    assert fit_args(draw, {"path": 7})["path"] == "7"                      # a number for a string parameter
    assert draw.invoke(fitted).startswith("drew d.png")
    assert fit_args(draw, {"path": "x", "spec": "already text"})["spec"] == "already text"


def test_the_loop_runs_a_tool_whose_string_argument_arrived_as_an_object(tmp_path):
    from langchain_core.tools import tool

    from atun.core.loop import AgentLoop
    seen = []

    @tool
    def draw(path: str, spec: str) -> str:
        """Draw."""
        seen.append(spec)
        return "drew " + path

    class L(StreamLLM):
        def bind_tools(self, tools):
            return self
    llm = L([[AIMessageChunk(content="", tool_call_chunks=[{"name": "draw", "args": '{"path": "a.png", "spec": {"title": "T", "nodes": []}}', "id": "d1", "index": 0}])],
             text_reply("drawn")])
    from langchain_core.messages import HumanMessage
    res = AgentLoop(llm, [draw], "sys", budget_tokens=8000).run([HumanMessage(content="draw it")])
    assert res.final == "drawn" and seen and '"title": "T"' in seen[0]


def test_still_cut_off_after_the_retries_is_reported_as_cut_off_not_as_done(tmp_path):
    """Reported twice: 4,096 tokens, no answer, '(no final answer; stopped: done)'."""
    llm = SeenLLM([tool_reply()] + [cut_reply(text="", out=4096)] * 5)
    a = agent_for(tmp_path, llm)
    out = a.ask("finish the doc")
    assert a.last_stop == "cut_off" and "cut off" in out and "length limit" in out and "/continue" in out
    assert "no final answer" not in out


def test_a_reply_that_is_only_thinking_and_hits_the_cap_is_a_cut_off_too(tmp_path):
    llm = SeenLLM([tool_reply(), cut_reply(text="<think>" + "planning the guide " * 200, reason="length"), tool_reply(), text_reply("Written in parts.")])
    a = agent_for(tmp_path, llm)
    lines = []
    out = a.ask("write the guide", on_event=lines.append)
    assert any("at the length limit" in ln for ln in lines) and out == "Written in parts."


def test_write_file_append_adds_to_the_end_so_a_long_file_can_be_written_in_parts(tmp_path):
    from atun.runtime.session import Session
    from atun.tools.registry import make_tools
    s = Session(root=tmp_path, mode="auto")
    w = next(t for t in make_tools(s) if t.name == "write_file")
    assert not w.invoke({"path": "guide.md", "content": "# Guide\n\nPart one.\n"}).startswith("error")
    assert not w.invoke({"path": "guide.md", "content": "\nPart two.\n", "append": True}).startswith(("error", "REFUSED"))
    w.invoke({"path": "guide.md", "content": "Part three, no newline before it", "append": True})
    text = (tmp_path / "guide.md").read_text()
    assert text.startswith("# Guide\n\nPart one.\n") and "Part two." in text and text.rstrip().endswith("Part three, no newline before it")
    assert text.index("Part one") < text.index("Part two") < text.index("Part three")
    w.invoke({"path": "new.md", "content": "first", "append": True})                 # append to a file that does not exist yet just creates it
    assert (tmp_path / "new.md").read_text().strip() == "first"
    s.shutdown()


def test_with_no_cap_a_long_reply_is_not_taken_for_a_cut_off(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    monkeypatch.setenv("ATUN_MAX_TOKENS", "0")                  # 0 = no cap (the atun-model default is now the server's 8192)
    llm = SeenLLM([tool_reply(), cut_reply(text="The whole guide, finished. " * 40, reason="stop", out=30000)])
    a = agent_for(tmp_path, llm)
    lines = []
    out = a.ask("write the guide", on_event=lines.append)
    assert "finished" in out and a.last_stop == "done" and not any("cut off" in ln for ln in lines)


def test_a_reply_still_running_when_the_turn_time_is_up_is_cut_there(tmp_path):
    import time

    from langchain_core.messages import HumanMessage

    from atun.core.loop import AgentLoop

    class Endless(StreamLLM):
        def bind_tools(self, tools):
            return self

        def stream(self, messages, **kw):
            for _ in range(10000):
                time.sleep(0.001)
                yield AIMessageChunk(content="blah ")
    res = AgentLoop(Endless([]), [], "sys", budget_tokens=8000, deadline=time.time() + 0.3).run([HumanMessage(content="go")])
    assert res.stop in ("timeout", "done", "stalled", "cut_off") and res.steps >= 1
    assert len(res.messages[-1].content if res.messages else "") < 10000 * 5          # it stopped long before the endless stream did


def test_a_cut_off_because_the_window_was_full_says_so_and_trims_the_history(tmp_path, monkeypatch):
    """Reported: three cut-offs in a row. The client budgeted 100k tokens for a 32k window; Ollama then drops what does not fit and the reply has no room."""
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    monkeypatch.setenv("ATUN_REMOTE_NUM_CTX", "32768")
    monkeypatch.delenv("ATUN_MAX_TOKENS", raising=False)
    full = [AIMessageChunk(content="Now I will write it.", response_metadata={"done_reason": "length"},
                           usage_metadata={"input_tokens": 29000, "output_tokens": 3700, "total_tokens": 32700})]
    llm = SeenLLM([tool_reply(), full, tool_reply(), text_reply("Written in parts.")])
    a = agent_for(tmp_path, llm)
    lines = []
    out = a.ask("write the guide", on_event=lines.append)
    joined = "\n".join(lines)
    assert "29,000 prompt + 3,700 reply tokens of a 32,768 window" in joined and "filled the model's window" in joined
    assert out == "Written in parts."


def test_a_cut_off_with_room_left_is_reported_as_the_length_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    monkeypatch.setenv("ATUN_REMOTE_NUM_CTX", "32768")
    short = [AIMessageChunk(content="x", response_metadata={"done_reason": "length"}, usage_metadata={"input_tokens": 3000, "output_tokens": 4000, "total_tokens": 7000})]
    llm = SeenLLM([tool_reply(), short, text_reply("ok")])
    lines = []
    agent_for(tmp_path, llm).ask("go", on_event=lines.append)
    text = "\n".join(lines)
    assert "at the length limit" in text and "filled the model's window" not in text


def test_a_full_window_shrinks_the_history_budget_for_the_next_request():
    from langchain_core.messages import HumanMessage

    from atun.core.loop import AgentLoop
    full = [AIMessageChunk(content="x", response_metadata={"done_reason": "length"}, usage_metadata={"input_tokens": 31000, "output_tokens": 1500, "total_tokens": 32500})]

    class L(SeenLLM):
        def bind_tools(self, tools):
            return self
    loop = AgentLoop(L([full, text_reply("fine")]), [], "sys", budget_tokens=20000, window=32768)
    loop.run([HumanMessage(content="write")])
    assert loop.guard.budget == 12000                       # 20,000 -> 60%


def test_a_path_meant_from_the_project_root_is_not_buried_in_the_folder_the_shell_moved_to(tmp_path):
    """Reported: after `cd front`, write_file('front/tests/paths.test.ts') said 'edited' but the file went to front/front/tests/ and vitest found no tests."""
    from atun.runtime.session import Session
    from atun.tools.registry import make_tools
    (tmp_path / "front" / "src").mkdir(parents=True)
    s = Session(root=tmp_path, mode="auto")
    s.cwd = tmp_path / "front"                                           # the persistent shell is inside front/
    w = next(t for t in make_tools(s) if t.name == "write_file")
    out = w.invoke({"path": "front/tests/paths.test.ts", "content": "test\n"})
    assert (tmp_path / "front" / "tests" / "paths.test.ts").exists() and not (tmp_path / "front" / "front").exists()
    assert "written to" not in out                                       # it went exactly where it was asked: nothing to warn about
    w.invoke({"path": "tests/local.test.ts", "content": "x\n"})          # a path meant from the shell's folder still works from there
    assert (tmp_path / "front" / "tests" / "local.test.ts").exists()
    w.invoke({"path": "src/new.ts", "content": "y\n"})                   # exists in the shell's folder: that wins
    assert (tmp_path / "front" / "src" / "new.ts").exists() and not (tmp_path / "src").exists()
    s.shutdown()


def test_a_write_that_lands_somewhere_unexpected_says_where(tmp_path):
    from atun.runtime.session import Session
    from atun.tools.registry import make_tools
    (tmp_path / "sub").mkdir()
    s = Session(root=tmp_path, mode="auto")
    s.cwd = tmp_path / "sub"
    w = next(t for t in make_tools(s) if t.name == "write_file")
    out = w.invoke({"path": "brand/new/file.txt", "content": "x\n"})      # matches neither: relative to the shell, and the result says so
    assert (tmp_path / "sub" / "brand" / "new" / "file.txt").exists() and "written to sub/brand/new/file.txt" in out
    s.shutdown()


STATUS = ("Here's the honest status. What I found: audio playback, the code is actually correct: the /api/files/[name] route probes each file with ffprobe and "
          "transparently transcodes your GSM 6.10 telephony .wav files to MP3 on the fly via ffmpeg, so the browser")


def test_a_long_answer_cut_off_mid_sentence_is_continued_not_restarted_and_arrives_whole(tmp_path):
    """Reported: the final report stopped at '...so the browser' and was labelled stalled."""
    first = [AIMessageChunk(content=STATUS, response_metadata={"done_reason": "length"}, usage_metadata={"input_tokens": 12000, "output_tokens": 400, "total_tokens": 12400})]
    llm = SeenLLM([tool_reply(), first, text_reply(" can play them. Next: the upload flow and the tests still need work.")])
    a = agent_for(tmp_path, llm)
    lines = []
    out = a.ask("explain what you found", on_event=lines.append)
    assert out == STATUS.rstrip() + " " + " can play them. Next: the upload flow and the tests still need work."
    assert "continue from where it stopped" in "\n".join(lines)
    nudge = llm.sent[2][-1].content
    assert "CUT OFF" in nudge and "so the browser" in nudge and "without repeating" in nudge
    assert a.last_stop == "done"


def test_a_cut_off_that_never_recovers_is_reported_as_cut_off_not_as_stalled(tmp_path, monkeypatch):
    monkeypatch.setenv("ATUN_PROVIDER", "atun-model")
    monkeypatch.setenv("ATUN_REMOTE_NUM_CTX", "32768")
    full = [AIMessageChunk(content="Now I will write the rest.", response_metadata={"done_reason": "length"},
                           usage_metadata={"input_tokens": 30000, "output_tokens": 2500, "total_tokens": 32500})]
    llm = SeenLLM([todo_call("- [ ] write\n- [ ] build"), tool_reply()] + [full] * 6)
    a = agent_for(tmp_path, llm)
    out = a.ask("finish it")
    assert a.last_stop == "cut_off" and "stalled" not in out and "the model kept saying" not in out
    assert "filled the model's context window" in out and "ATUN_NUM_CTX" in out and "[30,000 prompt + 2,500 reply tokens of a 32,768 window]" in out


def test_a_half_written_answer_is_dropped_when_the_model_goes_back_to_work(tmp_path):
    first = [AIMessageChunk(content=STATUS, response_metadata={"done_reason": "length"}, usage_metadata={"input_tokens": 5000, "output_tokens": 400, "total_tokens": 5400})]
    llm = SeenLLM([tool_reply(), first, tool_reply(), text_reply("All done: the files are in place.")])
    a = agent_for(tmp_path, llm)
    out = a.ask("go")
    assert out == "All done: the files are in place."           # the superseded half answer is not glued in front of it


def test_a_truncated_reply_is_never_kept_as_the_best_answer(tmp_path):
    cut_long = [AIMessageChunk(content="x" * 500 + " and then it was cut", response_metadata={"done_reason": "length"})]
    llm = SeenLLM([tool_reply()] + [cut_long] * 4)
    a = agent_for(tmp_path, llm)
    out = a.ask("go")
    assert a.last_stop == "cut_off" and out.count("and then it was cut") <= 4              # the retries are in the text once each, never doubled by "kept"


def test_an_advice_question_gets_the_contract_reminder_appended_but_never_stored(tmp_path):
    llm = SeenLLM([text_reply("Short verdict. **Proposal:** 1. do nothing 2. add it. **Next:** say go.")])
    a = agent_for(tmp_path, llm)
    out = a.ask("What do you think about adding a cache here? Should we do it?")
    last = llm.sent[0][-1]
    assert "reminder from atun" in last.content and "Proposal:" in last.content and "Do not edit files" in last.content
    assert not any("reminder from atun" in str(m.content) for m in a.history)          # shown, never remembered
    assert "Proposal" in out


def test_a_pushback_after_a_real_assistant_turn_gets_the_pushback_contract(tmp_path):
    llm = SeenLLM([text_reply("All tests pass."), tool_reply(), text_reply("You are right, I was wrong. **Proposal:** fix it. **Next:** apply it.")])
    a = agent_for(tmp_path, llm)
    a.ask("run the tests")                                      # establishes a real prior assistant turn
    a.ask("that's wrong, two tests actually fail")
    last_before_tool_round = llm.sent[1][-1]
    assert "pushing back" in last_before_tool_round.content and "check the claim with a" in last_before_tool_round.content.lower()


def test_an_ordinary_task_gets_no_contract_reminder_at_all(tmp_path):
    llm = SeenLLM([tool_reply(), text_reply("done")])
    a = agent_for(tmp_path, llm)
    a.ask("add a file a.py with x = 1")
    assert not any("reminder from atun, not from the user] This looks like a question" in str(m.content) for seen in llm.sent for m in seen)
    assert not any("pushing back" in str(m.content) for seen in llm.sent for m in seen)


def test_the_same_pushback_words_with_no_prior_turn_get_no_contract(tmp_path):
    """Classification needs a real assistant turn to push back on; the very first message of a session never qualifies."""
    llm = SeenLLM([text_reply("ok")])
    a = agent_for(tmp_path, llm)
    a.ask("that's wrong, it doesn't work")
    assert not any("pushing back" in str(m.content) for m in llm.sent[0])
