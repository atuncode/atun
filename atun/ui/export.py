"""Conversation export: a readable Markdown transcript of what was asked, what the agent did and what it answered."""
import html as _html
import re
import time
from typing import Dict, List

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from atun.llm.tokens import text_of


def to_markdown(history: List[BaseMessage], title: str = "atun session", root: str = "") -> str:
    out = [f"# {title}", f"*{time.strftime('%Y-%m-%d %H:%M')}*" + (f" · `{root}`" if root else ""), ""]
    for m in history:
        text = text_of(m.content).strip()
        if isinstance(m, HumanMessage):
            text = re.sub(r"^.*?---\nRequest: ", "", text, flags=re.S) if "Request: " in text[:2000] else text
            out += ["## You", text, ""]
        elif isinstance(m, AIMessage):
            for c in (m.tool_calls or []):
                args = ", ".join(f"{k}={str(v)[:80]!r}" for k, v in c["args"].items())
                out.append(f"- **{c['name']}**({args})")
            if text:
                out += ["", "## atun", re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip(), ""]
        elif isinstance(m, ToolMessage):
            body = text[:600] + ("…" if len(text) > 600 else "")
            out += ["  ```", "\n".join("  " + l for l in body.splitlines()[:15]), "  ```"]
    return "\n".join(out).strip() + "\n"


CSS = """
:root{--bg:#fff;--fg:#1f2937;--mut:#64748b;--line:#e5e7eb;--card:#f8fafc;--acc:#0b5fa5;--ok:#16a34a;--bad:#dc2626}
@media(prefers-color-scheme:dark){:root{--bg:#0f172a;--fg:#e2e8f0;--mut:#94a3b8;--line:#334155;--card:#1e293b;--acc:#7cc4ff;--ok:#4ade80;--bad:#f87171}}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.6 system-ui,Segoe UI,Helvetica,Arial,sans-serif}
main{max-width:900px;margin:0 auto;padding:24px 20px 80px}h1{font-size:22px;color:var(--acc);margin:0 0 2px}.meta{color:var(--mut);font-size:13px;margin-bottom:22px}
.you{margin:22px 0 8px;padding:10px 14px;border-left:4px solid var(--acc);background:var(--card);border-radius:0 8px 8px 0;white-space:pre-wrap}
.you b{color:var(--acc)}.ans{margin:10px 0 18px}.ans pre,.ans code{background:var(--card);border-radius:6px}.ans pre{padding:10px;overflow:auto}
details{margin:5px 0;border:1px solid var(--line);border-radius:8px;background:var(--card)}summary{cursor:pointer;padding:6px 12px;font:13px ui-monospace,Menlo,Consolas,monospace;list-style:none}
summary::-webkit-details-marker{display:none}summary:before{content:"\\25B8  ";color:var(--mut)}details[open]>summary:before{content:"\\25BE  "}
.ok{color:var(--ok)}.bad{color:var(--bad)}.sum{color:var(--mut)}pre.out{margin:0;padding:10px 14px;border-top:1px solid var(--line);overflow:auto;font:12.5px/1.5 ui-monospace,Menlo,Consolas,monospace;white-space:pre-wrap}
.bar{position:sticky;top:0;background:var(--bg);padding:8px 0;border-bottom:1px solid var(--line);margin-bottom:10px;font-size:13px}.bar button{margin-right:6px;padding:3px 10px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg);cursor:pointer}
"""


def _md_html(text: str) -> str:
    try:
        import markdown
        return markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
    except Exception:
        return "<pre>" + _html.escape(text) + "</pre>"


def to_html(history: List[BaseMessage], title: str = "atun session", root: str = "") -> str:
    """The conversation as ONE web page: your messages, the answers, and every tool step as a <details> block you click to expand."""
    from atun.ui.transcript import header, summarize
    results: Dict[str, str] = {m.tool_call_id: text_of(m.content) for m in history if isinstance(m, ToolMessage)}
    e = _html.escape
    body: List[str] = []
    for m in history:
        text = text_of(m.content).strip()
        if isinstance(m, HumanMessage):
            text = re.sub(r"^.*?---\nRequest: ", "", text, flags=re.S) if "Request: " in text[:2000] else text
            if text.startswith("[Summary of the conversation so far]"):
                body.append(f'<details><summary><span class="sum">earlier conversation (summary)</span></summary><pre class="out">{e(text)}</pre></details>')
            else:
                body.append(f'<div class="you"><b>you</b>\n{e(text)}</div>')
        elif isinstance(m, AIMessage):
            for c in m.tool_calls or []:
                out = results.get(c.get("id") or "", "")
                ok, brief, _ = summarize(c["name"], out)
                args = "\n".join(f"{k}: {str(v)[:2000]}" for k, v in (c.get("args") or {}).items())
                body.append(f'<details><summary><span class="{"ok" if ok else "bad"}">{"&#10003;" if ok else "&#10007;"}</span> '
                            f'{e(header(c["name"], c.get("args") or {}))} <span class="sum">· {e(brief)}</span></summary>'
                            f'<pre class="out">{e(args)}\n\n{e(out[:20000])}</pre></details>')
            if text:
                body.append('<div class="ans">' + _md_html(re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()) + "</div>")
    js = ("<div class='bar'><button onclick=\"document.querySelectorAll('details').forEach(d=>d.open=true)\">expand all</button>"
          "<button onclick=\"document.querySelectorAll('details').forEach(d=>d.open=false)\">collapse all</button></div>")
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{e(title)}</title><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<style>{CSS}</style></head><body><main><h1>{e(title)}</h1><div class='meta'>{time.strftime('%Y-%m-%d %H:%M')}"
            f"{' · ' + e(root) if root else ''}</div>{js}{''.join(body)}</main></body></html>")
