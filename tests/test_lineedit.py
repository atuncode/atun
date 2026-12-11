"""The docked input box's line editor: wrapping, cursor placement, key decoding, editing. No terminal needed."""
from atun.ui.lineedit import INDENT, Editor, KeyParser, cell_width, locate, text_width, wrap


def rows_of(text, width):
    return [text[s:e] for s, e in wrap(text, width)]


def test_wrap_breaks_at_spaces_keeps_the_last_column_free_and_honours_newlines():
    assert rows_of("hello", 40) == ["hello"] and rows_of("", 40) == [""]
    r = rows_of("one two three four five six seven", 17)                       # 17 - 2 indent - 1 spare = 14 columns
    assert all(len(x) <= 14 for x in r) and "".join(r) == "one two three four five six seven" and r[0] == "one two three "
    assert rows_of("a" * 30, 12) == ["a" * 9, "a" * 9, "a" * 9, "aaa"]                # no space: broken mid-word
    assert rows_of("ab\n\ncd", 40) == ["ab", "", "cd"] and rows_of("ab\n", 40) == ["ab", ""]
    assert text_width("日本語") == 6 and cell_width("a") == 1 and cell_width("́") == 0 and cell_width("🙂") == 2
    assert all(text_width(x) <= 9 for x in rows_of("日本語日本語日本語日本語", 12))                       # wide characters count double


def test_locate_puts_the_cursor_on_the_right_row_and_column():
    t = "ab\ncd ef gh"
    rows = wrap(t, 40)
    assert locate(t, 0, rows) == (0, INDENT) and locate(t, 2, rows) == (0, INDENT + 2) and locate(t, 3, rows) == (1, INDENT)
    assert locate(t, len(t), rows) == (1, INDENT + 8)
    t2 = "x" * 20
    rows2 = wrap(t2, 12)                                                    # 9 columns per row: rows end at 9, 18, 20
    assert locate(t2, 9, rows2) == (1, INDENT) and locate(t2, 20, rows2) == (2, INDENT + 2)
    assert locate("ab\n", 3, wrap("ab\n", 40)) == (1, INDENT)               # the empty last line


def keys(parser, data, idle=False):
    return parser.feed(data, idle)


def test_key_parser_arrows_alt_sequences_paste_and_split_input():
    p = KeyParser()
    assert keys(p, b"a\xc3\xa9") == [("char", "a"), ("char", "é")]
    assert keys(p, b"\xe6\x97") == [] and keys(p, b"\xa5") == [("char", "日")]            # a UTF-8 character split across reads
    assert keys(p, b"\x1b[A\x1b[B\x1b[C\x1b[D\x1b[H\x1b[F\x1b[3~") == [("key", k) for k in ("up", "down", "right", "left", "home", "end", "delete")]
    assert keys(p, b"\x1bOA\x1bOH") == [("key", "up"), ("key", "home")]
    assert keys(p, b"\x1b[Z\x1bm\x1b[1;5C\x1b[1;3D\x1bb\x1bf") == [("key", k) for k in ("shift-tab", "alt-m", "word-right", "word-left", "word-left", "word-right")]
    assert keys(p, b"\r\n\x7f\t\x0f\x03\x04") == [("key", k) for k in ("enter", "newline", "backspace", "tab", "ctrl-o", "ctrl-c", "ctrl-d")]
    assert keys(p, b"\x1b\r") == [("key", "newline")]                                     # Alt+Enter
    assert keys(p, b"\x1b[") == [] and keys(p, b"A") == [("key", "up")]                   # an escape sequence split in two
    assert keys(p, b"\x1b") == [] and keys(p, b"", idle=True) == [("key", "esc")]          # a lone ESC is the Escape key once nothing follows
    assert keys(p, b"\x1b[200~line one\r\nline two\x1b[201~") == [("paste", "line one\nline two")]
    assert keys(p, b"\x1b[200~par") == [] and keys(p, b"t two\x1b[201~x") == [("paste", "part two"), ("char", "x")]      # a paste arriving in pieces


def typed(e, s):
    for c in s:
        e.apply(("char", c))
    return e


def test_editing_keys():
    e = typed(Editor(), "hello world")
    assert e.apply(("key", "kill-word")) is None and e.text == "hello " and e.cur == 6
    e.apply(("key", "home"))
    e.apply(("key", "delete"))
    assert e.text == "ello "
    e.apply(("key", "end"))
    e.apply(("key", "backspace"))
    assert e.text == "ello" and e.cur == 4
    e.apply(("key", "word-left"))
    assert e.cur == 0
    e.apply(("key", "word-right"))
    assert e.cur == 4
    typed(e, " more")
    e.apply(("key", "kill-bol"))
    assert e.text == "" and e.cur == 0                                         # everything from the start of the line to the cursor


def test_multiline_lines_home_end_kill_and_vertical_movement():
    e = typed(Editor(), "first line")
    e.apply(("key", "newline"))
    typed(e, "second")
    assert e.text == "first line\nsecond"
    e.apply(("key", "home"))
    assert e.cur == 11                                                         # start of THIS logical line
    e.apply(("key", "up"))
    assert e.cur == 0                                                          # same column on the row above
    e.apply(("key", "end"))
    assert e.cur == 10
    e.apply(("key", "down"))
    assert e.cur == 17                                                         # the row below is shorter: the cursor goes to its end
    e.apply(("key", "up"))
    assert e.cur == 6                                                          # back up to the same column
    e.apply(("key", "kill-eol"))
    assert e.text == "first \nsecond"                                           # only the rest of THIS line is removed


def test_backslash_enter_makes_a_new_line_and_plain_enter_submits():
    e = typed(Editor(), "line one\\")
    assert e.apply(("key", "enter")) is None and e.text == "line one\n"
    typed(e, "line two")
    assert e.apply(("key", "enter")) == "submit" and e.submitted() == "line one\nline two"
    assert e.history == ["line one\nline two"]


def test_history_up_down_keeps_the_unsent_draft_and_skips_duplicates():
    h = ["first", "second"]
    e = typed(Editor(history=h), "draft")
    e.width = 80
    e.apply(("key", "up"))
    assert e.text == "second"
    e.apply(("key", "up"))
    assert e.text == "first"
    e.apply(("key", "up"))
    assert e.text == "first"                                                   # the oldest stays
    e.apply(("key", "down"))
    e.apply(("key", "down"))
    assert e.text == "draft"                                                   # back to what was being typed
    e2 = typed(Editor(history=["same"]), "same")
    e2.apply(("key", "enter"))
    e2.submitted()
    assert e2.history == ["same"]


def test_up_inside_a_wrapped_message_moves_within_it_before_touching_history():
    e = Editor(history=["old"])
    e.width = 14                                                                # 11 columns per row
    typed(e, "word " * 8)
    start = e.cur
    e.apply(("key", "up"))
    assert e.text.startswith("word") and e.cur < start and e.text != "old"
    for _ in range(10):
        e.apply(("key", "up"))
    assert e.text == "old"                                                      # on the first row, up goes to the history


def test_ctrl_c_clears_then_exits_and_ctrl_d_deletes_or_exits():
    e = typed(Editor(), "something")
    assert e.apply(("key", "ctrl-c")) is None and e.text == ""
    assert e.apply(("key", "ctrl-c")) is None and "again" in e.hint
    assert e.apply(("key", "ctrl-c")) == "interrupt"
    e2 = typed(Editor(), "ab")
    e2.apply(("key", "home"))
    assert e2.apply(("key", "ctrl-d")) is None and e2.text == "b"
    assert Editor().apply(("key", "ctrl-d")) == "eof"
    e3 = Editor()
    e3.apply(("key", "ctrl-c"))
    typed(e3, "x")                                                              # typing in between resets the double press
    e3.apply(("key", "ctrl-c"))
    assert e3.apply(("key", "ctrl-c")) is None


def test_macro_keys_and_paste():
    e = typed(Editor(), "typed")
    assert e.apply(("key", "shift-tab")) == "cycle" and e.apply(("key", "alt-m")) == "cycle" and e.apply(("key", "ctrl-o")) == "expand"
    assert e.text == "typed"                                                    # the text is untouched: the dock hands it back after the macro
    e.apply(("paste", "a\nb"))
    assert e.text == "typeda\nb" and e.cur == len(e.text)


def test_tab_completion_inserts_the_common_prefix_and_lists_the_choices():
    names = ["/model", "/mode", "/memory"]

    def complete(text, i, buf):
        opts = [n for n in names if n.startswith(text)]
        return opts[i] if i < len(opts) else None
    e = typed(Editor(complete=complete), "/mo")
    e.apply(("key", "tab"))
    assert e.text == "/mode" and "model" in e.hint and "mode" in e.hint                  # common prefix inserted, the choices shown
    e2 = typed(Editor(complete=complete), "/me")
    e2.apply(("key", "tab"))
    assert e2.text == "/memory" and e2.hint == ""
    e2.apply(("char", "x"))
    assert e2.hint == ""
