import pytest

from atun.core.toolcalls import extract_text_calls, specs_of
from atun.runtime.session import Session
from atun.tools.registry import make_tools


@pytest.fixture
def specs(tmp_path):
    return specs_of(make_tools(Session(root=tmp_path)))


# The EXACT reply Qwen3-Coder-30B (HF GGUF) gave twice instead of calling the tool. Regression guard.
OBSERVED = r'''I need to fix the `average` function to handle empty lists by returning 0.0 instead of causing a division by zero error.

```python
replace_lines(path="stats.py", start_line=1, end_line=3, new="def average(xs):\n    """Mean of a list of numbers; 0.0 for an empty list."""\n    return sum(xs) / len(xs) if xs else 0.0")
```'''


def test_the_observed_30b_failure_is_recovered(specs):
    [c] = extract_text_calls(OBSERVED, specs)
    assert c["name"] == "replace_lines"
    assert c["args"]["path"] == "stats.py" and c["args"]["start_line"] == 1 and c["args"]["end_line"] == 3
    new = c["args"]["new"]
    assert new.startswith("def average(xs):\n    ") and '"""Mean of a list of numbers; 0.0 for an empty list."""' in new
    assert new.endswith("return sum(xs) / len(xs) if xs else 0.0")           # real newlines, quotes intact


def test_qwen3_coder_xml_format(specs):
    text = """Sure.
<tool_call>
<function=edit_file>
<parameter=path>
a.py
</parameter>
<parameter=old>
x = 1
</parameter>
<parameter=new>
x = 2
</parameter>
</function>
</tool_call>"""
    [c] = extract_text_calls(text, specs)
    assert c == {"name": "edit_file", "args": {"path": "a.py", "old": "x = 1", "new": "x = 2"}}


def test_json_in_tool_call_tags_and_fences_and_string_arguments(specs):
    a = '<tool_call>\n{"name": "read_file", "arguments": {"path": "a.py", "start_line": 5}}\n</tool_call>'
    b = '```json\n{"name": "read_file", "arguments": "{\\"path\\": \\"b.py\\"}"}\n```'
    c = '{"function": {"name": "search", "arguments": {"pattern": "foo"}}}'
    assert extract_text_calls(a, specs) == [{"name": "read_file", "args": {"path": "a.py", "start_line": 5}}]
    assert extract_text_calls(b, specs) == [{"name": "read_file", "args": {"path": "b.py"}}]
    assert extract_text_calls(c, specs) == [{"name": "search", "args": {"pattern": "foo"}}]


def test_positional_and_no_argument_calls(specs):
    assert extract_text_calls('read_file("stats.py")', specs) == [{"name": "read_file", "args": {"path": "stats.py"}}]
    assert extract_text_calls("```\nbg_status()\n```", specs) == [{"name": "bg_status", "args": {}}]


def test_several_calls_keep_text_order(specs):
    text = 'First read_file(path="a.py")\nthen\nedit_file(path="a.py", old="x", new="y")'
    names = [c["name"] for c in extract_text_calls(text, specs)]
    assert names == ["read_file", "edit_file"]


def test_multiline_values_are_not_unescaped(specs):
    text = 'write_file(path="p.py", content="""print("a\\n")\nprint("b")\n""")'
    [c] = extract_text_calls(text, specs)
    assert c["args"]["content"].startswith('print("a\\n")\nprint("b")')       # a literal \n inside code survives


def test_param_name_inside_a_value_does_not_split_it(specs):
    [c] = extract_text_calls('edit_file(path="a.py", old="x = 1", new="path = 2")', specs)
    assert c["args"] == {"path": "a.py", "old": "x = 1", "new": "path = 2"}


@pytest.mark.parametrize("text", [
    "You can use edit_file to change files.",                     # prose mention
    "I will call read_file next.",
    "def read_file_helper(): pass",
    "unknown_tool(path='a')",                                       # not a known tool
    'edit_file(path="a.py")',                                       # required arguments missing
    "read_file(path='a.py', start_line='abc')",                     # bad integer
    "",
])
def test_prose_and_invalid_calls_are_not_calls(specs, text):
    assert extract_text_calls(text, specs) == []


def test_hallucinated_extra_arguments_are_dropped(specs):
    [c] = extract_text_calls('read_file(path="a.py", verbose=True)', specs)
    assert c["args"] == {"path": "a.py"}


def test_a_call_quoted_in_backticks_as_an_example_is_not_recovered(specs):
    """Regression guard: a CODE_REVIEW.md-writing run quoted `read_file("a.py")` in backticks as an illustrative
    example inside a long prose answer, with no closing fence anywhere after it. The old code fell back to
    `body.rfind(")")` over the rest of the (unbounded) text, which grabbed hundreds of characters of unrelated
    prose as the `path` argument and produced a bogus, broken recovered call. Inline-backtick mentions must not
    be recovered at all, and even if they were, the match must never reach past the call's own ')'."""
    text = ('the parsers can mis-recover tool calls hidden in prose (e.g. a model answer that quotes '
            '`read_file("a.py")`). Add a cheap pre-filter (only run when no structured calls exist AND '
            'the text has a fence/call-like shape) plus a test matrix.')
    assert extract_text_calls(text, specs) == []


def test_an_unfenced_call_never_swallows_unrelated_trailing_text(specs):
    """Even without the backtick guard, the matcher must stop at the call's OWN ')', not the last ')' anywhere in
    the rest of the message — the actual bug: unbounded `rfind(")")` turned trailing prose into the argument."""
    text = 'read_file("a.py") and then separately we discuss other things (like this) and more (stuff).'
    assert extract_text_calls(text, specs) == [{"name": "read_file", "args": {"path": "a.py"}}]


def test_recovery_is_capped(specs):
    text = "\n".join(f'read_file(path="f{i}.py")' for i in range(12))
    assert len(extract_text_calls(text, specs)) == 5


def test_code_that_looks_like_kwargs_inside_a_value_is_kept(specs):
    text = 'write_file(path="p.py", content="""print("a", end="")\nprint("b", flush=True)\n""")'
    [c] = extract_text_calls(text, specs)
    assert c["args"]["content"] == 'print("a", end="")\nprint("b", flush=True)\n'
