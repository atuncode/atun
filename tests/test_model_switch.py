"""/model: catalog listing, explanations, and keeping memory clean when switching local <-> API."""

from atun.llm import catalog, ollama


class FakeOllama:
    def __init__(self, installed, loaded):
        self.installed, self.loaded, self.calls = installed, list(loaded), []

    def install(self, monkeypatch):
        monkeypatch.setattr(ollama, "server_up", lambda url: True)
        monkeypatch.setattr(ollama, "list_models", lambda url: [(n, 16e9) for n in self.installed])
        monkeypatch.setattr(ollama, "loaded_names", lambda url: list(self.loaded))

        def unload(url, m):
            self.calls.append(("unload", m))
            self.loaded = [x for x in self.loaded if x != m]
            return True
        monkeypatch.setattr(ollama, "unload", unload)

        def ready(say, ask=None):
            import os
            self.calls.append(("ready", os.environ["ATUN_MODEL"]))
            if os.environ["ATUN_MODEL"] not in self.loaded:
                self.loaded.append(os.environ["ATUN_MODEL"])
            return True
        monkeypatch.setattr(ollama, "ensure_ready", ready)
        monkeypatch.setattr("atun.ui.repl.ensure_ready", ready)        # repl imported the name at load time
        return self


def test_catalog_lists_local_and_api_models_with_types_and_limits(monkeypatch):
    FakeOllama(["qwen-a", "qwen-b"], ["qwen-a"]).install(monkeypatch)
    items = catalog.entries(have_key=True)
    names = [e.name for e in items]
    assert names[:2] == ["qwen-a", "qwen-b"] and "gemini (free tier)" in names
    assert sum(1 for e in items if e.provider == "gemini") == 1 and "gemma-4-31b-it" not in names        # ONE Gemini row; models by name: /model gemini:<name>
    a = items[0]
    assert a.status == "loaded" and "none" in a.limits and items[1].status == "on disk"
    flash = catalog.find("gemini-3.8-flash", items)
    assert "20/day" in flash.limits and "stronger" in flash.kind and "overloaded" in catalog.explain(flash)
    assert catalog.find("gemma-4-31b-it", items).limits == "30/min · 14,400/day · 16k tok/min"
    assert catalog.find("gemini:gemma-4-31b-it", items).name == "gemma-4-31b-it" and catalog.find("gemini:my-new-model", items).name == "my-new-model"
    assert "needs sign-in" in next(e for e in catalog.entries(have_key=False) if e.key == "gemini").status and next(e for e in items if e.key == "gemini").status == "signed in"


def test_find_by_number_name_and_alias(monkeypatch):
    FakeOllama(["qwen-a", "qwen-b"], []).install(monkeypatch)
    items = catalog.entries()
    assert catalog.find("2", items).name == "qwen-b" and catalog.find("gemma-4-31b-it", items).key == "gemini:gemma-4-31b-it"
    assert catalog.find("local", items).name == "qwen-a" and catalog.find("gemini", items).key == "gemini" and catalog.find("zzz", items) is None
    assert "No quota" in catalog.explain(items[0]) and "free tier" in catalog.explain(catalog.find("gemini", items))


def test_leaving_local_unloads_and_returning_reuses_or_loads(monkeypatch):
    fake = FakeOllama(["qwen-a"], ["qwen-a"]).install(monkeypatch)
    monkeypatch.setenv("ATUN_MODEL", "qwen-a")                   # activate_local writes os.environ: let pytest restore it
    said = []
    catalog.release_local(said.append)
    assert fake.loaded == [] and ("unload", "qwen-a") in fake.calls and "freed" in said[0]
    assert catalog.activate_local("qwen-a", said.append) and fake.loaded == ["qwen-a"]      # not loaded: loads it
    fake.calls.clear()
    assert catalog.activate_local("qwen-a", said.append) and ("unload", "qwen-a") not in fake.calls   # loaded: reused, nothing unloaded


def test_switching_between_local_models_frees_the_other(monkeypatch):
    fake = FakeOllama(["qwen-a", "qwen-b"], ["qwen-a"]).install(monkeypatch)
    monkeypatch.setenv("ATUN_MODEL", "qwen-a")
    catalog.activate_local("qwen-b", lambda m: None)
    assert fake.loaded == ["qwen-b"] and ("unload", "qwen-a") in fake.calls


def test_repl_model_menu_and_switch(tmp_path, monkeypatch, capsys):
    fake = FakeOllama(["qwen-a"], ["qwen-a"]).install(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "x" * 35)
    for k in ("ATUN_PROVIDER", "ATUN_GEMINI_MODELS"):            # the REPL sets these in os.environ: make pytest restore them
        monkeypatch.setenv(k, "")
    monkeypatch.setenv("ATUN_PROVIDER", "ollama")
    monkeypatch.setenv("ATUN_MODEL", "qwen-a")
    it = iter(["/model", "/model gemma-4-31b-it", "/model 1", "/exit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    from atun.ui.repl import repl
    assert repl(root=tmp_path, mode="manual", start_model=True, confirm_dir=False, llm=None) == 0
    out = capsys.readouterr().out
    assert "Where should the model run?" in out and "Gemini · free tier" in out and "gemma-4-31b-it" in out and "Gemma 31B" in out
    assert "now using gemma-4-31b-it" in out and "unloaded qwen-a" in out and "reusing it" not in out
    assert ("ready", "qwen-a") in fake.calls and "loaded" in out


# ------------------------------------------------------------------ the short list
def test_the_model_list_is_short_one_line_per_row_and_one_row_per_provider(monkeypatch):
    FakeOllama(["qwen3:14b", "qwen3-coder:30b"], ["qwen3:14b"]).install(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-0123456789012345")
    items = catalog.entries(have_key=False)
    lines = catalog.render(items)
    assert len(lines) == len(items) == 6 and all("\n" not in line and len(line) < 80 for line in lines)
    text = "\n".join(lines)
    assert "qwen3:14b" in text and "this computer" in text and "loaded" in text
    assert "Gemini · free tier" in text and "Claude · claude-sonnet-5-5" in text and "ChatGPT · gpt-5" in text and "Your server" in text
    assert text.count("Claude ·") == 1 and text.count("ChatGPT ·") == 1 and text.count("Gemini ·") == 1                # models beyond the default: /model claude:<id>
    assert "ChatGPT · gpt-5" in text.split("signed in")[0] + "signed in" and "sign in" in text and "log in" in text
    assert "Limits" not in text and "pay per use" not in text and "Ollama stopped" not in text


def test_other_models_are_still_one_command_away():
    for token, name in (("claude-opus-5-5", "claude-opus-5-5"), ("gpt-5-mini", "gpt-5-mini"), ("claude:claude-future-1", "claude-future-1"), ("gemini:gemma-4-31b-it", "gemma-4-31b-it")):
        assert catalog.find(token, catalog.entries()).name == name
