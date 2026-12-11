"""`atun setup-model`: make the configured model issue real tool calls (Qwen3-Coder needs a dedicated renderer)."""
import os
import sys
from typing import Optional

from atun.config import get_settings
from atun.llm import ollama as ol
from atun.ui.menus import save_state


def run_setup_model(model: Optional[str], pull: bool = False) -> int:
    if model:
        os.environ["ATUN_MODEL"] = model
    s = get_settings()
    say = lambda m: print(f"[atun] {m}", file=sys.stderr)
    if s.provider != "ollama":
        say(f"provider {s.provider}: nothing to set up")
        return 0
    if not ol.server_up(s.ollama_url) and not (ol.start_server(s.ollama_url, say) and ol.server_up(s.ollama_url)):
        say("Ollama is not running and could not be started")
        return 1
    from atun import gpu
    say(f"GPU: {gpu.describe()}; model {s.model}, context {s.num_ctx:,}")
    if not ol.has_model(s.ollama_url, s.model):
        if not pull:
            say(f"model not installed: {s.model}  (run `ollama pull {s.model}`, or `atun setup-model --pull`)")
            return 1
        say(f"downloading {s.model} (this can take a while)...")
        if not ol.pull_model(s.model):
            say("the download failed")
            return 1
    if ol.native_renderer_for(s.model) is None:
        say(f"{s.model} needs no special setup")
        return 0
    if ol.has_native_tools(s.ollama_url, s.model):
        say(f"{s.model} already uses the native tool-call format")
        save_state(model=s.model)
        return 0
    name = ol.find_native_variant(s.ollama_url, s.model) or ol.create_native_variant(s.model, say)
    if not name:
        return 1
    save_state(model=name)
    say(f"done: atun will use {name} from now on")
    return 0
