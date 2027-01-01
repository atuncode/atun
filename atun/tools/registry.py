"""Assembles the tool set for a session, in a stable order.

make_tools returns EVERY tool (used by tests and by plugins); the agent uses active_tools: a small CORE set plus whatever the model has
loaded with `tool_search`. A smaller prompt is faster on the local model, spends less quota on Gemini and gives a small model fewer wrong
choices. Loaded tools stay loaded for the session, so the prompt only changes the first time a tool is needed."""
from typing import Dict, Optional

from langchain_core.tools import tool

from atun.runtime.session import Session
from atun.tools.background import make_background_tools
from atun.tools.browser import make_browser_tools
from atun.tools.cloud import make_cloud_tools
from atun.tools.common import cut as _cut
from atun.tools.cve import make_cve_tools
from atun.tools.data import make_data_tools
from atun.tools.diagrams.tools import make_diagram_tools
from atun.tools.documents import make_document_tools
from atun.tools.files import make_file_tools
from atun.tools.git import make_git_tools
from atun.tools.graphical import make_graphical_tools
from atun.tools.hooking import make_hooked
from atun.tools.kb import make_kb_tools
from atun.tools.patch import make_patch_tools
from atun.tools.planning import make_planning_tools
from atun.tools.quality import make_quality_tools
from atun.tools.scripts import make_script_tools
from atun.tools.search import make_search_tools
from atun.tools.security_scan import make_security_tools
from atun.tools.shell import make_shell_tools
from atun.tools.skills import make_skill_tools
from atun.tools.vision import make_vision_tools
from atun.tools.web import make_web_tools

ORDER = ["repo_map", "kb", "find_symbol", "glob", "list_dir", "read_file", "search", "edit_file", "replace_lines",
         "multi_edit", "apply_patch", "write_file", "format_code", "diagnose_file", "undo_last_edit", "run_tests", "run_shell", "run_code", "ask_model", "bg_start", "bg_logs", "bg_status", "bg_stop",
         "http_check", "todo_write", "todo_read", "remember", "web", "browse", "browse_save", "browser", "fetch_file", "image_read", "git", "cloud", "doc_read", "doc_write", "sql", "deps", "diagram", "aws_icons",
         "security_scope", "recon", "exploit", "sast_scan", "secret_scan", "dep_scan", "security_report", "cve", "skill_create", "ask_user", "delegate", "skill"]


def make_tools(sess: Session) -> list:
    hooked = make_hooked(sess)
    by_name = {}
    for group in (make_search_tools(sess, hooked), make_file_tools(sess, hooked), make_shell_tools(sess, hooked),
                  make_background_tools(sess, hooked), make_planning_tools(sess, hooked),
                  make_script_tools(sess, hooked), make_kb_tools(sess, hooked), make_web_tools(sess, hooked), make_browser_tools(sess, hooked), make_graphical_tools(sess, hooked), make_git_tools(sess, hooked), make_cloud_tools(sess, hooked), make_vision_tools(sess, hooked), make_patch_tools(sess, hooked), make_quality_tools(sess, hooked), make_document_tools(sess, hooked), make_data_tools(sess, hooked), make_diagram_tools(sess, hooked), make_security_tools(sess, hooked), make_cve_tools(sess, hooked), make_skill_tools(sess, hooked)):
        for t in group:
            by_name[t.name] = t
    out = [by_name[n] for n in ORDER if n in by_name]
    out += [t for t in getattr(sess, "extra_tools", []) if t.name not in by_name]            # tools from skill folders (never replace a built-in)
    out += [t for t in getattr(sess, "mcp_tools", []) if t.name not in by_name and t.name not in {x.name for x in out}]   # tools from MCP servers
    return out


CORE = ["repo_map", "kb", "glob", "list_dir", "read_file", "search", "edit_file", "replace_lines", "write_file", "undo_last_edit",
        "run_tests", "run_shell", "run_code", "ask_model", "todo_write", "ask_user", "skill"]
# one-line purpose of every tool that is NOT in CORE (shown to the model so it knows what it can load)
DEFERRED = {
    "find_symbol": "where a function/class is defined and used", "multi_edit": "several exact replacements in one file at once",
    "apply_patch": "apply a unified diff (several files/hunks), all or nothing", "format_code": "run the language's formatter",
    "diagnose_file": "linters / type checkers on a file",
    "bg_start": "start a server or long process", "bg_logs": "read a background process's output",
    "bg_status": "list background processes", "bg_stop": "stop a background process", "http_check": "call a URL and show the response",
    "todo_read": "show the task list", "remember": "save a durable note about this project", "web": "search the internet, read pages, GitHub/StackOverflow",
    "browse": "scrape a page with a real browser (JS, CSS selectors, the page's API calls)", "browse_save": "save a scraped page as pdf, png, html, md, json, csv or docx",
    "browser": "a visible browser window you drive: open, click, type, scroll, read, extract, screenshot (JavaScript sites, logins, forms)",
    "fetch_file": "download a file from a URL", "image_read": "read an image or screenshot (OCR, vision)", "git": "status, diff, log, blame, commit, branches, PR", "cloud": "AWS/GCP/Azure/Terraform: whoami, plan/state, logs, explain an error", "doc_read": "read Word/PDF/Excel/PowerPoint files",
    "doc_write": "create docx, pdf, xlsx, html documents", "sql": "read-only queries on SQLite or CSV files", "deps": "outdated or vulnerable dependencies",
    "diagram": "architecture/dependency/flow diagrams (AWS icons)", "aws_icons": "find official AWS icons", "delegate": "a read-only research sub-agent",
    "security_scope": "authorize a scan target", "recon": "network/web recon (nmap, nikto...)", "exploit": "active scan/exploit (authorized target)",
    "sast_scan": "static code security scan", "secret_scan": "find secrets in code/history", "dep_scan": "dependency CVE scan",
    "security_report": "coverage/findings/SARIF",
    "cve": "look up and reproduce CVEs",
    "skill_create": "create a skill (instructions, Python tools, commands)",
}


def deferred_of(sess: Optional[Session] = None) -> Dict[str, str]:
    """Built-in deferred tools plus the ones skill folders added."""
    return {**DEFERRED, **(getattr(sess, "extra_deferred", {}) if sess is not None else {}), **(getattr(sess, "mcp_deferred", {}) if sess is not None else {})}


def deferred_index(sess: Optional[Session] = None) -> str:
    """The static list shown in the system prompt (static, so the model server's prompt cache stays valid)."""
    own = {**DEFERRED, **(getattr(sess, "extra_deferred", {}) if sess is not None else {})}       # MCP tools are NOT listed: they change after connecting
    return "; ".join(f"{n} ({d})" for n, d in own.items())


def load_tool(sess: Session, name: str) -> bool:
    """Make a deferred tool available to the model from the next call on. False when there is no such deferred tool."""
    if name not in deferred_of(sess):
        return False
    if name not in sess.loaded_tools:
        sess.loaded_tools.add(name)
        sess.tools_changed = True
    return True


def active_tools(sess: Session) -> list:
    """What the model is offered now: CORE + loaded tools (+ tool_search while something is still deferred)."""
    every = {t.name: t for t in make_tools(sess)}

    @tool
    def tool_search(query: str) -> str:
        """Load more tools, by name or keyword, from the list in the system prompt (for example "web", "git commit", "documents", "diagram"). They are available on your next step; the result says how to use each."""
        known = deferred_of(sess)
        words = [w for w in query.lower().replace(",", " ").split() if w]
        wanted = [w for w in words if w in known]
        if not wanted:
            scored = []
            for name, purpose in known.items():
                text = f"{name} {purpose}".lower()
                score = sum(1 for w in words if w in text)
                if score:
                    scored.append((score, name))
            wanted = [n for _s, n in sorted(scored, reverse=True)[:4]]
        if not wanted:
            return f"no tool matches {query!r}. Available to load: {', '.join(known)}"
        lines = []
        for n in wanted[:6]:
            if load_tool(sess, n) and n in every:
                lines.append(f"- {n}: {_cut((every[n].description or '').strip(), 700)}")
        return "loaded (usable on your next step):\n" + "\n".join(lines)
    out = [every[n] for n in ORDER if n in every and (n in CORE or n in sess.loaded_tools)]
    out += [every[n] for n in {**getattr(sess, "extra_deferred", {}), **getattr(sess, "mcp_deferred", {})} if n in sess.loaded_tools and n in every]
    if len(sess.loaded_tools) < len(deferred_of(sess)):
        out.append(tool_search)
    return out
