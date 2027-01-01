"""Recover tool calls that a model wrote as TEXT instead of issuing them through the tool interface.

Observed with Qwen3-Coder GGUF imports: the model knows the right edit but prints
    ```python
    replace_lines(path="stats.py", start_line=1, end_line=3, new="...")
    ```
and the loop, seeing no structured call, treats the turn as finished. We parse the common shapes and hand back real
calls, validated against the tool schemas (unknown tool, missing required argument, or bad types -> not a call).
Parsers are tried in priority order and the first that yields calls wins:
  1. XML        <function=name><parameter=key>value</parameter></function>   (Qwen3-Coder's native format)
  2. JSON       {"name": ..., "arguments": {...}} inside <tool_call> tags, a fence, or bare
  3. Python     name(key=value, ...)  (lenient: values may contain unescaped quotes)
"""
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

MAX_RECOVERED = 5


@dataclass(frozen=True)
class ToolSpec:
    name: str
    params: Dict[str, str]            # param -> json-schema type
    required: frozenset


def specs_of(tools: Iterable[Any]) -> Dict[str, ToolSpec]:
    out: Dict[str, ToolSpec] = {}
    for t in tools:
        props = getattr(t, "args", None) or {}
        types = {k: str(v.get("type", "string")) for k, v in props.items()}
        try:
            required = frozenset(t.get_input_schema().model_json_schema().get("required", []))
        except Exception:  # schema introspection differs between tool classes; fall back to "nothing required"
            required = frozenset()
        out[t.name] = ToolSpec(t.name, types, required)
    return out


def _coerce(value: Any, typ: str) -> Any:
    if typ == "integer":
        return int(str(value).strip())
    if typ == "number":
        return float(str(value).strip())
    if typ == "boolean":
        if isinstance(value, bool):
            return value
        s = str(value).strip().lower()
        if s in ("true", "1", "yes"):
            return True
        if s in ("false", "0", "no"):
            return False
        raise ValueError(value)
    return value if isinstance(value, str) else json.dumps(value) if isinstance(value, (dict, list)) else str(value)


def rename_aliases(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
    """Names models keep using for a parameter. `run_code` is confused with `run_shell`: command= means code=, and with no language it is a shell script.
    Done before the tool runs, so every safety check sees the script under its real name."""
    if name != "run_code" or args.get("code") or not args.get("command"):
        return args
    out = dict(args)
    out["code"] = out.pop("command")
    if not out.get("language"):
        out["language"] = "bash"
    return out


def fit_args(tool: Any, args: Dict[str, Any]) -> Dict[str, Any]:
    """The model's arguments shaped to the tool's declared types, before strict validation. Local models often send a JSON OBJECT where the tool wants the JSON as
    a STRING (`diagram(spec={...})` against `spec: str`) and then repeat the same rejected call: an object/array for a string parameter becomes its JSON text,
    a number for a string parameter becomes its text. Everything else is left to the tool's own validation."""
    try:
        schema = tool.args_schema if isinstance(tool.args_schema, dict) else tool.args_schema.model_json_schema()
    except Exception:
        return args
    props = schema.get("properties") or {}
    args = rename_aliases(getattr(tool, "name", ""), args)
    out = dict(args)
    for k, v in args.items():
        decl = props.get(k) or {}
        types = {decl.get("type")} | {x.get("type") for x in decl.get("anyOf", []) if isinstance(x, dict)}
        types.discard(None)
        if isinstance(v, (dict, list)) and "string" in types and not ({"object", "array"} & types):
            out[k] = json.dumps(v, ensure_ascii=False)
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and types == {"string"}:
            out[k] = str(v)
    return out


def _validate(spec: ToolSpec, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    clean: Dict[str, Any] = {}
    for k, v in rename_aliases(spec.name, args).items():
        if k not in spec.params:
            continue                       # ignore hallucinated extra arguments
        try:
            clean[k] = _coerce(v, spec.params[k])
        except (ValueError, TypeError):
            return None
    return clean if spec.required <= set(clean) else None


# ---------------------------------------------------------------- 1. XML
_XML_FN = re.compile(r"<function=([\w.\-]+)>(.*?)</function>", re.S)
_XML_PARAM = re.compile(r"<parameter=([\w.\-]+)>\n?(.*?)\n?</parameter>", re.S)


def _xml_calls(text: str, specs: Dict[str, ToolSpec]) -> List[dict]:
    out = []
    for m in _XML_FN.finditer(text):
        spec = specs.get(m.group(1))
        if not spec:
            continue
        args = _validate(spec, {k: v for k, v in _XML_PARAM.findall(m.group(2))})
        if args is not None:
            out.append({"name": spec.name, "args": args})
    return out


# ---------------------------------------------------------------- 2. JSON
def _json_objects(text: str):
    dec, i = json.JSONDecoder(), 0
    while True:
        j = text.find("{", i)
        if j < 0:
            return
        try:
            obj, end = dec.raw_decode(text, j)
        except ValueError:
            i = j + 1
            continue
        yield obj
        i = end


def _json_calls(text: str, specs: Dict[str, ToolSpec]) -> List[dict]:
    out = []
    for obj in _json_objects(text):
        if not isinstance(obj, dict):
            continue
        inner_fn = obj.get("function")
        fn: Dict[str, Any] = inner_fn if isinstance(inner_fn, dict) else obj
        name = fn.get("name")
        raw = fn.get("arguments", fn.get("parameters", fn.get("args", {})))
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                continue
        spec = specs.get(name) if isinstance(name, str) else None
        if spec and isinstance(raw, dict):
            args = _validate(spec, raw)
            if args is not None:
                out.append({"name": spec.name, "args": args})
    return out


# ---------------------------------------------------------------- 3. Python-style call
_ESCAPES = (("\\n", "\n"), ("\\t", "\t"), ('\\"', '"'), ("\\'", "'"), ("\\\\", "\\"))


# `value", verbose=True`: an unknown trailing keyword argument glued onto the previous value. Only bare literals
# (True/False/None/number) directly after a closing quote are cut, so code like print("a", end="") is untouched.
_TRAILING_KWARG = re.compile(r"""^(.*["'])\s*,\s*[A-Za-z_]\w*\s*=\s*(?:True|False|None|-?\d+(?:\.\d+)?)\s*$""", re.S)


def _drop_trailing_kwargs(raw: str) -> str:
    for _ in range(3):
        m = _TRAILING_KWARG.match(raw)
        if not m:
            break
        raw = m.group(1)
    return raw


def _unquote(raw: str) -> str:
    s = raw.strip()
    if s[:3] in ('"""', "'''"):
        q, s = s[:3], s[3:]
        if s.endswith(q):
            s = s[:-3]
        return s
    if s[:1] in ('"', "'"):
        q, s = s[0], s[1:]
        if s.endswith(q):
            s = s[:-1]
    if "\n" not in s and "\\n" in s:          # single-line literal with escapes -> real newlines
        for a, b in _ESCAPES:
            s = s.replace(a, b)
    return s


def _matching_close_paren(s: str) -> int:
    """Index in `s` of the ')' that closes the '(' already consumed right before `s` starts (depth 1), skipping
    parens inside quoted strings ('...', "...", '''...''', \"\"\"...\"\"\", with backslash-escapes honoured).
    -1 if the call is never closed within `s`."""
    depth, i, n = 1, 0, len(s)
    while i < n:
        if s[i:i + 3] in ('"""', "'''"):
            j = s.find(s[i:i + 3], i + 3)
            if j == -1:
                return -1
            i = j + 3
            continue
        if s[i] in ('"', "'"):
            q = s[i]
            i += 1
            while i < n and s[i] != q:
                i += 2 if s[i] == "\\" else 1
            i += 1
            continue
        if s[i] == "(":
            depth += 1
        elif s[i] == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _py_calls(text: str, specs: Dict[str, ToolSpec]) -> List[dict]:
    names = "|".join(re.escape(n) for n in sorted(specs, key=len, reverse=True))
    if not names:
        return []
    starts = [(m.start(), m.end(), m.group(1)) for m in re.finditer(rf"(?<![\w.])({names})\s*\(", text)]
    out = []
    for idx, (name_start, body_start, name) in enumerate(starts):
        if text[name_start - 1:name_start] == "`" and text[max(0, name_start - 3):name_start] != "```":
            continue                     # `read_file("a.py")` in backticks: an inline-code EXAMPLE, not a call the model is making
        spec = specs[name]
        limit = len(text)
        fence = text.find("```", body_start)
        fenced = fence != -1
        if fenced:
            limit = fence
        if idx + 1 < len(starts):
            limit = min(limit, starts[idx + 1][0])
            fenced = fenced and fence <= starts[idx + 1][0]     # the next call, not the fence, is what actually bounds it
        body = text[body_start:limit]
        close = _matching_close_paren(body)
        if close == -1 and fenced:
            # Real models (observed: Qwen3-Coder GGUF) sometimes write a call inside ```fences``` with quoting that
            # is not valid Python (e.g. an unescaped \"\"\"...\"\"\" nested inside a "..." string) — still clearly an
            # abandoned tool call, not prose. The closing fence tightly bounds the block, so it is safe here (and
            # only here) to fall back to "the last ')' before the fence" instead of giving up.
            close = body.rfind(")")
        if close == -1:                                 # no fence to bound a blind search: never swallow unrelated
            continue                                     # trailing prose as the argument (the original bug)
        inner = body[:close]
        found = []
        for p in spec.params:
            m = re.search(rf"(?:^|[,(\s])({re.escape(p)})\s*=\s*", inner)
            if m:
                found.append((m.start(1), m.end(), p))
        found.sort()
        args: Dict[str, Any] = {}
        if found:
            for i, (_pos, vstart, p) in enumerate(found):
                vend = found[i + 1][0] if i + 1 < len(found) else len(inner)
                raw = _drop_trailing_kwargs(inner[vstart:vend].rstrip().rstrip(",").rstrip())
                args[p] = _unquote(raw) if spec.params[p] == "string" else raw.strip()
        elif inner.strip() and len(spec.params) >= 1:         # positional: read_file("a.py")
            first = next(iter(spec.params))
            args[first] = _unquote(inner) if spec.params[first] == "string" else inner.strip()
        elif not inner.strip() and not spec.required:         # a no-argument call: bg_status()
            args = {}
        else:
            continue
        valid = _validate(spec, args)
        if valid is not None:
            out.append({"name": name, "args": valid})
    return out


def extract_text_calls(text: str, specs: Dict[str, ToolSpec]) -> List[dict]:
    """Tool calls hidden in `text`: [{"name", "args"}]. Empty when the text is just prose."""
    if not text or not specs:
        return []
    for parser in (_xml_calls, _json_calls, _py_calls):
        calls = parser(text, specs)
        if calls:
            return calls[:MAX_RECOVERED]
    return []
