"""Dock.begin() asks the terminal for the cursor position once at start-up; on a loaded machine the first reply can simply be slow, not
absent. A single miss must not permanently fall back to classic mode for the rest of the session (this is the real cause behind an
intermittent CI failure in test_dock_resize.py: the box never left line-buffered mode because `begin()` had already given up)."""
import io

from atun.ui import dock as dock_mod
from atun.ui.dock import Dock


class FakeOut(io.StringIO):
    def isatty(self):
        return True


def test_a_slow_first_reply_does_not_disable_the_box(monkeypatch):
    calls = []

    def fake_cursor_pos(out, timeout=0.4):
        calls.append(timeout)
        return None if len(calls) == 1 else (5, 1)

    monkeypatch.setattr(dock_mod, "cursor_pos", fake_cursor_pos)
    d = Dock(left=lambda: "", out=FakeOut(), enabled=True, editor=True)
    monkeypatch.setattr(d, "_size", lambda: setattr(d, "h", 30) or setattr(d, "w", 80))
    assert d.begin() is True
    assert d.active is True
    assert d.enabled is True
    assert len(calls) == 2                      # the quick try, then one slower retry before giving up


def test_no_reply_at_all_still_falls_back_to_classic(monkeypatch):
    monkeypatch.setattr(dock_mod, "cursor_pos", lambda out, timeout=0.4: None)
    d = Dock(left=lambda: "", out=FakeOut(), enabled=True, editor=True)
    assert d.begin() is False
    assert d.active is False
    assert d.enabled is False
