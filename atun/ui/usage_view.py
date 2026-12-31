"""The /usage screen (Ctrl+U on an empty input box): balance, totals and bar graphs that fit the terminal's width."""
import os
import re
import select
import shutil
import sys
import time
from datetime import datetime, timedelta
from typing import Callable, List, Optional

from atun.llm import usage
from atun.ui.render import cyan, dim, green, red, yellow
from atun.ui.status import fmt_tokens

PARTS = ((green, "█", "cached input"), (yellow, "▓", "new input"), (cyan, "▒", "output"))


def money(v: float) -> str:
    return f"${v:,.2f}" if v >= 1 else f"${v:.4f}"


def _bar(value: float, top: float, width: int) -> str:
    n = round(width * value / top) if top else 0
    return "█" * max(n, 1 if value > 0 else 0)


def _stack(parts: List[int], top: int, width: int) -> str:
    """One bar made of the three kinds of tokens, to scale; plain text length is at most `width`."""
    total = sum(parts)
    if not total or not top:
        return ""
    length = max(1, round(width * total / top))
    out, done, used = "", 0, 0
    for (color, char, _name), value in zip(PARTS, parts, strict=True):
        done += value
        upto = round(length * done / total)
        if upto > used:
            out += color(char * (upto - used))
        used = upto
    return out


def _total(rows: List[dict]) -> dict:
    return {"requests": len(rows), "input": sum(r["input"] for r in rows), "cached": sum(r["cached"] for r in rows),
            "output": sum(r["output"] for r in rows), "cost": sum(r.get("cost") or 0.0 for r in rows)}


def _summary(label: str, t: dict, width: int) -> List[str]:
    pct = f" ({100 * t['cached'] // t['input']}% cached)" if t["input"] else ""
    head = f"  {label:<10} {t['requests']:>6,} requests  {money(t['cost'])}"
    tokens = f"in {fmt_tokens(t['input'])}{pct}  out {fmt_tokens(t['output'])}"
    return [f"{head}  {tokens}"] if width >= 90 else [head, f"             {tokens}"]


def render(rows: List[dict], balance: Optional[dict], days: int, width: int, now: Optional[float] = None) -> str:
    now = now or time.time()
    today = datetime.fromtimestamp(now).date()
    dates = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    by_day: dict = {d: [] for d in dates}
    for r in rows:
        d = datetime.fromtimestamp(r["ts"]).date()
        if d in by_day:
            by_day[d].append(r)
    totals = {d: _total(v) for d, v in by_day.items()}
    shown = [r for v in by_day.values() for r in v]
    out = [cyan("DeepSeek usage")]
    if balance is None:
        out.append(dim("  balance: no API key saved (/login deepseek)"))
    elif "error" in balance:
        out.append(red(f"  balance: {balance['error']}"))
    else:
        for b in balance["balances"]:
            out.append(f"  balance {b.get('total_balance', '?')} {b.get('currency', '')}  "
                       + dim(f"(topped up {b.get('topped_up_balance', '?')}, granted {b.get('granted_balance', '?')})"))
        if not balance["available"]:
            out.append(red("  not enough balance for API calls: top up at https://platform.deepseek.com/top_up"))
    out.append("")
    out += _summary("today", totals[today], width)
    out += _summary(f"{days} days", _total(shown), width)
    out += _summary("all time", _total(rows), width)
    if not shown:
        out += ["", dim(f"  no requests from atun in the last {days} days")]
    else:
        room = max(10, width - 24)
        top_cost = max(t["cost"] for t in totals.values())
        out += ["", "  estimated cost per day"]
        out += [f"  {d:%m-%d} {_bar(t['cost'], top_cost, room):<{room}} {money(t['cost']) if t['requests'] else '-':>9}" for d, t in totals.items()]
        top = max(t["input"] + t["output"] for t in totals.values())
        out += ["", "  tokens per day   " + "  ".join(color(char) + dim(" " + name) for color, char, name in PARTS)]
        for d, t in totals.items():
            bar = _stack([t["cached"], t["input"] - t["cached"], t["output"]], top, room)
            length = max(1, round(room * (t["input"] + t["output"]) / top)) if t["requests"] else 0
            out.append(f"  {d:%m-%d} {bar}{' ' * (room - length)} {fmt_tokens(t['input'] + t['output']) if t['requests'] else '-':>9}")
        out += ["", "  by model"]
        for model in sorted({r["model"] for r in shown}):
            out += _summary(model.replace("deepseek-", ""), _total([r for r in shown if r["model"] == model]), width)
    out += ["", dim("  Counted by atun on this machine since it started logging; costs are estimates from list prices."),
            dim("  Account-wide history and top-ups: https://platform.deepseek.com/usage"),
]
    return "\n".join(out)


ANSI = re.compile(r"(\x1b\[[0-9;]*m)")
KEYS = "  Ctrl+U back · 1/7/3 = 1, 7 or 30 days · r refresh"
DAYS = {"1": 1, "7": 7, "3": 30}


def clip(line: str, width: int) -> str:
    """At most `width` visible characters; colour codes are kept and closed."""
    out, room = "", width
    for piece in ANSI.split(line):
        if ANSI.fullmatch(piece):
            out += piece
        else:
            out += piece[:room]
            room -= len(piece[:room])
    return out


def frame(rows: List[dict], balance: Optional[dict], days: int, width: int, height: int, top: int, status: str = "") -> tuple:
    """One screenful: (the text, the scroll position actually used)."""
    body = render(rows, balance, days, width).split("\n")
    room = max(1, height - 2)
    top = max(0, min(top, len(body) - room))
    view = body[top:top + room]
    lines = view + [""] * (room - len(view)) + [f"  {status}" if status else "", dim(KEYS)]
    return "\r\n".join(clip(ln, width - 1) for ln in lines), top


def _balance() -> Optional[dict]:
    from atun.config import get_api_key
    from atun.llm.deepseek import DEEPSEEK_URL
    key = get_api_key("DEEPSEEK_API_KEY")
    return usage.balance(key, DEEPSEEK_URL) if key else None


def show(arg: str = "", live: Optional[Callable[[], str]] = None) -> None:
    """Full screen until Ctrl+U (or q / Esc), redrawn when the window changes size. `live` is the running task's progress line (time, tokens,
    step), kept on the screen so opening it hides nothing; new requests appear in the totals as they finish. Without a terminal it just prints."""
    days = max(1, min(int(arg), 90)) if arg.strip().isdigit() else 7
    try:
        import termios
        import tty
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd) if sys.stdout.isatty() else None
    except (ImportError, OSError, ValueError):
        saved = None
    if saved is None:
        print(render(usage.rows(), _balance(), days, shutil.get_terminal_size().columns))
        return
    out = sys.__stdout__                                   # straight to the terminal: this screen is not part of the conversation
    top, size, rows, balance, status, ticked = 0, None, [], None, "", 0.0
    out.write("\x1b[?1049h\x1b[?25l\x1b[r\x1b[H\x1b[2J  reading the balance…")
    out.flush()
    try:
        tty.setcbreak(fd)
        raw = termios.tcgetattr(fd)
        raw[3] &= ~(termios.ISIG | termios.IEXTEN)          # Ctrl+C closes the screen, it does not stop the agent
        termios.tcsetattr(fd, termios.TCSADRAIN, raw)
        rows, balance = usage.rows(), _balance()
        while True:
            now = shutil.get_terminal_size()
            if live is not None and time.time() - ticked >= 1.0:      # a task is running: its line moves, and its new requests are counted
                ticked, latest = time.time(), live()
                if latest or status:
                    status, rows, size = latest, usage.rows(), None
            if now != size:
                size = now
                text, top = frame(rows, balance, days, size.columns, size.lines, top, status)
                out.write("\x1b[H\x1b[2J" + text)
                out.flush()
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            key = os.read(fd, 64).decode("utf-8", "ignore")
            if key in ("\x15", "q", "\x1b", "\x03", "\x04", ""):
                return
            if key in DAYS:
                days, top = DAYS[key], 0
            elif key == "r":
                rows, balance = usage.rows(), _balance()
            elif key in ("\x1b[A", "k"):
                top -= 1
            elif key in ("\x1b[B", "j"):
                top += 1
            size = None                                     # redraw
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()
