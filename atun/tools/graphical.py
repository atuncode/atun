"""browser: the tool the model uses to drive a real browser window (see tools/chrome.py for the driver).

Like a person browsing: open a page, read it, click, type, scroll, go back, extract, download, attach a file, compose a Gmail draft, and the
user can watch. `web` (search) and `browse` (one-shot headless scraping) are separate tools.
Safeguards: every request must target a public http(s) host; text that looks like an API key is never typed into a page; in plan mode only
the passive actions run; page content is labelled untrusted; buttons that send/submit/apply/post/pay/delete always ask the user first
(`commit_gate`), in every mode, and are refused when nobody can be asked."""
import os
import re
import urllib.parse
from typing import Any, Optional

from langchain_core.tools import tool

from atun.runtime import deps
from atun.runtime.session import Session
from atun.tools.browser import INSTALL_HINT
from atun.tools.chrome import (  # noqa: F401  (re-exported: tests and callers import the driver pieces from here)
    CAPTCHA,
    CONSENT_BUTTON,
    DL_TYPES,
    BrowserSession,
    ensure_chrome,
    profile_dir,
    want_visible,
)
from atun.tools.common import cut as _cut
from atun.tools.web import UNTRUSTED, check_url, scrub

PASSIVE = ("open", "read", "links", "extract", "scroll", "back", "close", "elements", "hover", "move", "wait", "tabs", "tab", "newtab", "closetab",
           "human", "cookies", "images", "imageat", "options", "copy", "compose")
ACTIVE = ("click", "type", "press", "screenshot", "select", "clickat", "download", "paste", "upload")

COMMIT_LABEL = re.compile(r"^\W*(send( message| now| email)?|enviar( mensaje| correo)?|submit( application| form)?|easy apply|apply( now| for this job)?|"
                          r"solicitar|postular(me)?|aplicar|enviar solicitud|post|publish|publicar|place order|buy( now)?|purchase|pay( now)?|comprar|pagar|"
                          r"confirm( order| payment| purchase)?|delete( account| forever)?|remove|eliminar|borrar|unsubscribe|"
                          r"send|reply|forward|share|tweet)\b", re.I)
YES = {"y", "yes", "yep", "ok", "okay", "si", "sí", "sure", "send", "go", "adelante", "dale", "claro"}


def commit_gate(sess: Session, label: str, url: str, page_text: str) -> Optional[str]:
    """None when clicking `label` may go ahead; else the refusal text. Only the user can allow it (never a rule, mode or the model)."""
    if not label or not COMMIT_LABEL.match(label.strip()):
        return None
    if sess.ask_user is None:
        return (f"REFUSED: {label.strip()[:40]!r} sends or submits something on the user's behalf and nobody can be asked right now. "
                "Leave the draft ready, tell the user exactly what is filled in, and let them press it.")
    q = (f"atun is about to click {label.strip()[:60]!r} on {url[:100]}.\nWhat the page shows now:\n{page_text[:700]}\n"
         "This cannot be undone. Allow it? (yes / no)")
    ans = (sess.ask_user(q) or "").strip().lower().rstrip(".!")
    if ans in YES or ans.startswith(("yes", "sí", "si ", "y ")):
        sess.log("browser", action="commit_approved", label=label.strip()[:60], url=scrub(url)[:150])
        return None
    sess.log("browser", action="commit_declined", label=label.strip()[:60], url=scrub(url)[:150])
    return "USER DECLINED. Do not click it again or look for another way to send; ask what they want to change."



def gui_of(sess: Session) -> Any:
    """The session's browser (injected in tests), created on first use; replaced after `close`."""
    inj = getattr(sess, "gui_driver", None)
    if inj is not None:
        return inj
    g = getattr(sess, "_gui", None)
    if g is None or g._ex is None:
        g = sess._gui = BrowserSession()
    return g


def describe(sess: Session, g: Any, limit: int) -> str:
    s = g.snapshot(limit)
    blocked = getattr(g, "blocked", [])
    note = f"\n[refused by safety check: {'; '.join(blocked[-3:])}]" if blocked else ""
    if CAPTCHA.search(s["url"] + " " + s["text"][:1500]):
        note += ("\n[ROBOT CHECK: this site is asking to prove you are human. Do not try to bypass it. Call browser action=human: it brings the window forward and waits "
                 "while the user solves it by hand (tell them in your message if you can ask), then continues. If it stays blocked, say so plainly; never switch sources silently.]")
    return UNTRUSTED + scrub(f"{s['title']}\n{s['url']}\n\n" + _cut(s["text"], limit)) + note


def make_graphical_tools(sess: Session, hooked) -> list:
    @tool
    @hooked
    def browser(action: str, url: str = "", selector: str = "", text: str = "", key: str = "", amount: int = 0, path: str = "", max_chars: int = 3000, ref: int = 0, x: int = -1, y: int = -1, to: str = "", subject: str = "", body: str = "") -> str:
        """Drive a real, visible browser window (the user can watch it) that stays open between calls. Typical flow: open (url) -> elements (numbered list of buttons, links and fields) -> click/type with ref=N -> read. Actions: open, read (visible text), elements (buttons, links and fields, each with its current value/checked/selected state so you can see what a form already holds before touching it), links, extract (selector), click (ref=N, selector, or text= visible label), type (ref/selector, text; key=Enter submits), press (key), hover (ref/selector/text), move (x, y: pixel position of the mouse pointer), clickat (x, y), select (ref/selector for the dropdown, text=option label: works on a native <select> and, by opening it like a click would, on the floating list most sites render instead), options (ref/selector of a dropdown/combobox: opens it and lists its options with ref numbers, without picking one — use this first when `select` can't find a matching label, then click ref=N), wait (selector, or amount=ms), scroll (amount px, default 600, negative = up), back, images (the largest pictures on the page with ref numbers, 20 at a time; click a search result, then `images`, then download ref=N; pass amount=20/40/... for more if the one you want isn't shown), imageat (x, y: the exact image under that point, given ref=1, for when you've located it in a screenshot rather than the `images` list), cookies (accept a cookie banner; `open` already tries it), human (robot check: waits up to amount seconds, default 120, while the user solves it by hand in the window), tabs, tab (amount=tab number), newtab (url), closetab, download (url=, or ref/selector of an image or link; path= file name in the project, extension added from the type if missing), compose (Gmail draft: to, subject, body; opens it filled in, never sends), copy (ref/selector, or the current selection: the text is kept for paste and returned), paste (ref/selector: types the copied text), upload (ref/selector of a file input or an Attach/Upload button, path= a file such as a CV in the project or an allowed folder), screenshot (path= a .png in the project), close. Buttons that send, submit, apply, post, pay or delete (Send, Easy Apply, Submit application...) always ask the user first; never look for another way around a refusal. To write in a long field use type; a draft is finished only when the user has pressed Send or approved it. A password field's current value is never echoed back, only whether it has one. Each action returns the page's title, URL and visible text afterwards. Use it for sites that need JavaScript, clicking through, forms or a login the user does by hand; for searching the internet use `web`. Open URLs from search results, never guessed ones."""
        a = action.strip().lower()
        if a not in PASSIVE + ACTIVE:
            return f"error: unknown action {action!r}; use one of {', '.join(PASSIVE + ACTIVE)}"
        if sess.plan_only and a in ACTIVE:
            return f"plan mode: {a} is disabled (it can change things on a site); open/read/links/extract/scroll/back still work."
        if ref and not selector:
            selector = f'[data-atun-ref="{int(ref)}"]'                  # numbers come from `elements`; re-run it after the page changes
        try:
            lim = max(500, min(max_chars, 20000))
            if a == "close":
                g = getattr(sess, "_gui", None) or getattr(sess, "gui_driver", None)
                if g is not None:
                    g.close()
                return "browser closed"
            if getattr(sess, "gui_driver", None) is None and getattr(sess, "_gui", None) is None and not deps.chromium_ok() \
                    and not deps.ensure(sess, "chromium"):
                return "error: " + INSTALL_HINT
            g = gui_of(sess)
            if a == "open":
                bad = check_url(url, local=True)
                if bad:
                    return f"error: {bad}"
                sess.log("browser", action="open", url=scrub(url)[:200])
                said = g.goto(url)
                using = getattr(g, "take_notice", lambda: "")()
                return describe(sess, g, lim) + (f"\n[{said}]" if said else "") + (f"\n[browser: {using}. Tell the user which browser this is.]" if using else "")
            if a == "read":
                return describe(sess, g, lim)
            if a == "links":
                rows = [f"- {t or '(no text)'}: {h}" for t, h in g.links() if h.startswith("http")]
                return UNTRUSTED + scrub(f"{len(rows)} links\n" + "\n".join(rows[:120]))
            if a == "extract":
                if not selector:
                    return "error: extract needs a CSS selector"
                items = g.items(selector)
                if not items:
                    sess.__dict__["_selector_misses"] = misses = sess.__dict__.get("_selector_misses", 0) + 1
                    if misses >= 2:                      # guessing selectors one after another (.heading4, .heading5 ...): send it back to what it already has
                        return (f"error: no element matches {selector!r} (miss {misses} in a row). STOP guessing selectors: use `read` (the page text; scroll for more) "
                                "or `elements`, and write your result from what you already read.")
                    return f"error: no element matches {selector!r} on the current page (read it first; it may load later or need a scroll)"
                sess.__dict__["_selector_misses"] = 0
                return UNTRUSTED + scrub(f"{len(items)} elements for {selector!r}\n" + "\n".join(
                    f"{i}. {' / '.join(it['text'].split(chr(10)))[:300]}" + (f"  [{(it['href'] or it['src'])[:200]}]" if it.get("href") or it.get("src") else "")
                    for i, it in enumerate(items, 1)))
            if a == "elements":
                rows = [f"[{n}] {kind} {label!r}" + (f" -> {href}" if href else "") + (f"  ({state})" if state else "")
                        for n, kind, label, href, state in g.elements()]
                return UNTRUSTED + scrub(f"{len(rows)} interactive elements (use ref=N; numbers change when the page does):\n" + "\n".join(rows))
            if a == "cookies":
                said = g.accept_cookies()
                return describe(sess, g, lim) + f"\n[{said or 'no cookie banner found'}]"
            if a == "human":
                ok = g.wait_human(amount or 120)
                return describe(sess, g, lim) if ok else "the robot check is still there after waiting: tell the user plainly that the page is blocked by it and what they can do (solve it in the window and ask you to continue, or use another source)"
            if a == "images":
                off = max(0, amount)
                items = g.images(off)
                rows = [f"[{n}] {w}x{h} {src} {alt!r}" for n, w, h, src, alt in items]
                more = f" (there may be more: call images again with amount={off + 20} if you don't see the one you want)" if len(items) == 20 else ""
                return UNTRUSTED + scrub(f"{len(rows)} images from offset {off} (biggest first; use download with ref=N, numbers replace the `elements` ones){more}:\n" + "\n".join(rows))
            if a == "imageat":
                if x < 0 or y < 0:
                    return "error: imageat needs x and y (pixels from the top-left of the page window)"
                row = g.image_at(x, y)
                if not row:
                    return f"no image at ({x}, {y}); move the pointer there first, or use action=images to list them instead"
                n, w, h, src, alt = row
                return UNTRUSTED + scrub(f"[{n}] {w}x{h} {src} {alt!r} (ref={n}; download it with action=download ref={n})")
            if a == "options":
                if not selector:
                    return "error: options needs ref or selector of the dropdown/combobox trigger"
                rows = g.open_list(selector)
                if not rows:
                    return "no options found after opening it; it may be a native <select> (use action=select) or markup atun doesn't recognise — try action=elements or read instead"
                return UNTRUSTED + scrub(f"{len(rows)} options (click ref=N, or use action=select text=<label>):\n" +
                                          "\n".join(f"[{n}] {label!r}" + (" (selected)" if sel else "") for n, label, sel in rows))
            if a == "compose":
                if not (to or subject or body):
                    return "error: compose needs to=, subject= and/or body="
                if scrub(body + subject) != body + subject:
                    return "REFUSED: that text looks like an API key or token; atun never puts secrets into emails or web pages."
                q = urllib.parse.urlencode({"view": "cm", "fs": "1", "to": to, "su": subject, "body": body}, quote_via=urllib.parse.quote)
                sess.log("browser", action="compose", to=to[:80], chars=len(body))
                g.goto("https://mail.google.com/mail/?" + q, cookies=False)
                return describe(sess, g, lim) + "\n[draft opened and filled in; NOT sent. Attach files with upload (selector='input[type=file]'), then click Send: the user will be asked to approve it.]"
            if a == "copy":
                txt = g.text_of(selector)
                if not txt:
                    return "nothing to copy: give ref/selector, or select text in the window first"
                sess.clip = txt[:50000]
                return UNTRUSTED + scrub(f"copied {len(txt)} characters:\n" + _cut(txt, lim))
            if a == "paste":
                clip = sess.clip
                if not clip:
                    return "error: nothing copied yet; use action=copy first"
                if not selector:
                    return "error: paste needs ref/selector of the field"
                if scrub(clip) != clip:
                    return "REFUSED: the copied text looks like an API key or token; atun never types secrets into web pages."
                sess.log("browser", action="paste", selector=selector[:100], chars=len(clip))
                g.fill_text(selector, clip)
                return describe(sess, g, lim)
            if a == "upload":
                if not selector or not path:
                    return "error: upload needs ref/selector (a file input or an Attach/Upload button) and path= the file to attach"
                f = sess.resolve(path, "read")
                if sess.policy.decide("Read", sess.rel(f), str(f)) == "deny":
                    return f"DENIED by a permission rule: {sess.rel(f)} cannot be attached."
                if not f.is_file():
                    return f"error: {path} is not a file"
                if f.stat().st_size > 25_000_000:
                    return "error: file is larger than 25 MB"
                sess.log("browser", action="upload", file=sess.rel(f), bytes=f.stat().st_size)
                g.upload(selector, str(f))
                return describe(sess, g, lim) + f"\n[attached {f.name} ({f.stat().st_size:,} bytes)]"
            if a == "hover":
                if not (selector or text):
                    return "error: hover needs ref, selector or text"
                g.hover(selector, text)
                return describe(sess, g, lim)
            if a in ("move", "clickat"):
                if x < 0 or y < 0:
                    return f"error: {a} needs x and y (pixels from the top-left of the page window)"
                if a == "clickat":
                    sess.log("browser", action="clickat", x=x, y=y)
                    snap = g.snapshot(700)
                    refusal = commit_gate(sess, g.label_at(x, y), snap["url"], snap["text"])
                    if refusal:
                        return refusal
                g.mouse(x, y, click=a == "clickat")
                return describe(sess, g, lim)
            if a == "select":
                if not selector or not text:
                    return "error: select needs ref/selector for the dropdown and text= the option label"
                g.select(selector, text)
                return describe(sess, g, lim)
            if a == "wait":
                ok = g.wait(selector, amount or 3000)
                return (describe(sess, g, lim) if ok else f"{selector!r} did not appear in time; read the page to see what is there")
            if a == "tabs":
                return UNTRUSTED + scrub("\n".join(f"{'*' if cur else ' '} {i}. {t} {u}" for i, t, u, cur in g.tabs()) or "no tabs open")
            if a == "tab":
                g.switch_tab(amount or 1)
                return describe(sess, g, lim)
            if a == "newtab":
                if url:
                    bad = check_url(url, local=True)
                    if bad:
                        return f"error: {bad}"
                g.new_tab(url)
                return describe(sess, g, lim)
            if a == "closetab":
                g.close_tab()
                return describe(sess, g, lim)
            if a == "download":
                from atun.tools.documents import approve_write
                src = url or (g.source_of(selector) if selector else "")
                if not src or not path:
                    return "error: download needs path= and either url= or ref/selector of an image or link (see `elements`/`extract`)"
                if not src.startswith("data:") and (bad := check_url(src, local=bool(getattr(g, "local", False)))):
                    return f"error: {bad}"
                ctype, data = g.fetch_bytes(src)
                if not ctype.startswith(DL_TYPES) or ctype == "text/html":
                    return f"REFUSED: {ctype or 'unknown type'} is not a downloadable type here (images, pdf, text, json, zip; to save a web page use browse_save)"
                ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif", "image/svg+xml": ".svg", "application/pdf": ".pdf"}.get(ctype, "")
                if ext and not os.path.splitext(path)[1]:
                    path += ext
                f = sess.resolve(path, "write")
                if f.exists():
                    return f"REFUSED: {sess.rel(f)} already exists. Pick another name."
                refusal = approve_write(sess, f, path, f"(downloaded from {src[:60]})")
                if refusal:
                    return refusal
                sess.log("browser", action="download", url=scrub(src)[:200], bytes=len(data))
                sess.before_mutation()
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(data)
                sess.edits.append((sess.rel(f), None))
                return f"saved {sess.rel(f)}: {len(data):,} bytes ({ctype}) from {src[:100]}"
            if a == "scroll":
                g.scroll(amount or 600)
                return describe(sess, g, lim)
            if a == "back":
                g.back()
                return describe(sess, g, lim)
            if a == "click":
                if not (selector or text):
                    return "error: click needs a selector or the visible text of the element"
                sess.log("browser", action="click", selector=selector[:100], text=text[:100])
                snap = g.snapshot(700)
                refusal = commit_gate(sess, g.label_of(selector, text), snap["url"], snap["text"])
                if refusal:
                    return refusal
                g.click(selector, text)
                return describe(sess, g, lim)
            if a == "type":
                if not selector or not text:
                    return "error: type needs a selector for the field and the text"
                if scrub(text) != text:
                    return "REFUSED: that text looks like an API key or token; atun never types secrets into web pages. Ask the user to type it in the window."
                sess.log("browser", action="type", selector=selector[:100], chars=len(text))
                g.type(selector, text, submit=key.lower() == "enter")
                return describe(sess, g, lim)
            if a == "press":
                if not key:
                    return "error: press needs a key, e.g. Enter"
                g.press(key)
                return describe(sess, g, lim)
            # screenshot
            from atun.tools.documents import approve_write
            if not path.lower().endswith(".png"):
                return "error: screenshot needs path=<name>.png inside the project"
            f = sess.resolve(path, "write")
            if f.exists():
                return f"REFUSED: {sess.rel(f)} already exists. Pick another name."
            refusal = approve_write(sess, f, path, "(browser screenshot)")
            if refusal:
                return refusal
            data = g.screenshot()
            sess.before_mutation()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(data)
            sess.edits.append((sess.rel(f), None))
            return f"saved {sess.rel(f)}: {len(data):,} bytes"
        except Exception as e:
            msg = str(e)
            if ref and "data-atun-ref" in msg:
                return (f"error: ref {ref} no longer exists: the page changed and the numbers were reassigned. Run action=elements again and use the new numbers. "
                        "If you cannot do what the user asked, say so plainly; a screenshot is not a downloaded file.")
            return f"error: {type(e).__name__}: {msg[:300]}"

    return [browser]
