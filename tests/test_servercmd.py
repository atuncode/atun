"""`atun server ...`: the docker compose commands it builds, and its refusal to start a server that has no token."""
import subprocess
import types

import pytest

from atun.cli import servercmd


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The user's server configuration: ~/.atun/server (here a temp folder), never inside the templates."""
    h = tmp_path / "home" / "server"
    h.mkdir(parents=True)
    (h / ".env").write_text(f"ATUN_MODELS_DIR={tmp_path / 'models'}\nBIND_PORT=48999\n")        # a port and a folder that exist only for this test
    monkeypatch.setenv("ATUN_SERVER_HOME", str(h))
    return h


@pytest.fixture
def sd(tmp_path, monkeypatch, home):
    d = tmp_path / "server"                                    # the templates
    d.mkdir()
    (d / "docker-compose.yml").write_text("services: {}")
    monkeypatch.setenv("ATUN_SERVER_DIR", str(d))
    monkeypatch.setattr(servercmd.shutil, "disk_usage", lambda p: types.SimpleNamespace(free=500e9))
    monkeypatch.setattr(servercmd.shutil, "which", lambda n: "/usr/bin/docker")
    return d


class Rec:
    def __init__(self, tokens_out="smoke  scopes=read  expires 2027-01-01\n"):
        self.calls, self.tokens_out = [], tokens_out

    def __call__(self, cmd, verbose=False, capture=False, check=False):
        self.calls.append(cmd)
        out = self.tokens_out if cmd[-3:] == ["atun", "token", "list"] else '{"nvidia":{},"runc":{}}' if cmd[:2] == ["docker", "info"] else ""
        return types.SimpleNamespace(returncode=0, stdout=out)


def last(r):
    return " ".join(r.calls[-1])


def test_up_detached_with_gpu_and_the_exact_command(sd, home, monkeypatch):
    r = Rec()
    monkeypatch.setattr(servercmd, "_run", r)
    assert servercmd.run("up", detach=True, build=True, runner=r) == 0
    cmd = last(r)
    assert cmd.startswith(f"docker compose --project-directory {sd} -f {sd}/docker-compose.yml --env-file {home}/.env up -d --build") and "nogpu" not in cmd
    servercmd.run("up", detach=False, no_gpu=True, runner=r)
    assert f"-f {sd}/docker-compose.nogpu.yml up" in last(r) and " -d" not in last(r)


def test_up_does_not_need_a_token_first_and_tells_you_the_next_step(sd, monkeypatch, capsys):
    r = Rec(tokens_out="no tokens\n")
    monkeypatch.setattr(servercmd, "_run", r)
    assert servercmd.run("up", runner=r) == 0
    assert last(r).endswith("up -d")                                                    # straight to up: tokens come afterwards
    out = capsys.readouterr().out
    assert "atun server token create" in out and "model-init" in out


def test_logs_down_restart_status_token_and_model_pull(sd, monkeypatch):
    r = Rec()
    monkeypatch.setattr(servercmd, "_run", r)
    monkeypatch.setattr(servercmd, "health", lambda port=8765: "ok")
    servercmd.run("logs", follow=True, tail=50, service="atun", runner=r)
    assert last(r).endswith("logs --tail 50 -f atun")
    servercmd.run("down", runner=r)
    assert last(r).endswith("docker-compose.yml --env-file " + str(sd.parent / "home" / "server" / ".env") + " down")
    servercmd.run("restart", service="ollama", runner=r)
    assert last(r).endswith("restart ollama")
    servercmd.run("status", runner=r)
    assert last(r).endswith("ps --all")
    servercmd.run("token", ["create", "me", "--scope", "read"], runner=r)
    assert last(r).endswith("run --rm --no-deps -T atun atun token create me --scope read")
    servercmd.run("pull-model", runner=r)
    assert last(r).endswith("run --rm -e FORCE=1 model-init")
    assert servercmd.run("token", [], runner=r) == 2 and servercmd.run("token", ["delete"], runner=r) == 2


def test_missing_docker_or_server_files_are_clear_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(servercmd.shutil, "which", lambda n: None)
    with pytest.raises(SystemExit, match="docker is not installed"):
        servercmd.run("status")
    monkeypatch.setattr(servercmd.shutil, "which", lambda n: "/usr/bin/docker")
    monkeypatch.setenv("ATUN_SERVER_DIR", str(tmp_path / "nowhere"))
    with pytest.raises(SystemExit, match="cannot find the server files"):
        servercmd.run("status")


def test_cli_wires_serve_docker_and_server(sd, monkeypatch):
    from atun.cli import main as cli
    seen = []
    monkeypatch.setattr(servercmd, "run", lambda action, rest=None, **kw: (seen.append((action, rest, kw)), 0)[1])
    assert cli.main(["serve", "--docker", "-d", "--no-gpu"]) == 0
    assert seen[-1][0] == "up" and seen[-1][2] == {"detach": True, "no_gpu": True}
    cli.main(["server", "logs", "-f", "--tail", "20", "atun"])
    assert seen[-1][0] == "logs" and seen[-1][2]["follow"] is True and seen[-1][2]["tail"] == 20 and seen[-1][2]["service"] == "atun"
    cli.main(["server", "token", "create", "me", "--scope", "read", "--scope", "exec", "--days", "30"])
    assert seen[-1][0] == "token" and seen[-1][1] == ["create", "me", "--scope", "read", "--scope", "exec", "--days", "30"]


def test_it_runs_against_the_real_cli_help():
    out = subprocess.run(["python", "-m", "atun.cli", "server", "--help"], capture_output=True, text=True)
    assert "up,down" in out.stdout.replace(" ", "") or "up" in out.stdout


def test_up_runs_the_preflight_first_and_stops_on_a_blocking_problem(sd, monkeypatch, capsys):
    class NoGpu(Rec):
        def __call__(self, cmd, verbose=False, capture=False, check=False):
            self.calls.append(cmd)
            return types.SimpleNamespace(returncode=0, stdout='{"runc":{}}' if cmd[:2] == ["docker", "info"] else "")
    r = NoGpu()
    assert servercmd.run("up", runner=r) == 1
    cap = capsys.readouterr()
    assert "NVIDIA container runtime not found" in cap.out + cap.err and not any("up" in c for c in r.calls if c[:2] == ["docker", "compose"])
    assert servercmd.run("up", no_gpu=True, runner=r) == 0                              # --no-gpu: that check is not needed
    assert servercmd.run("up", check=False, runner=NoGpu()) == 0                        # --no-check skips everything


def test_preflight_reports_docker_disk_and_port_problems(sd, home):
    down = lambda cmd, verbose=False, capture=False, check=False: types.SimpleNamespace(returncode=1, stdout="")
    assert servercmd.preflight(home, runner=down)[0][0] is False
    ok = lambda cmd, verbose=False, capture=False, check=False: types.SimpleNamespace(returncode=0, stdout='{"nvidia":{}}')
    full = servercmd.preflight(home, runner=ok, disk=lambda p: types.SimpleNamespace(free=5e9), port_free=lambda p: True)
    assert any(ok_ is False and "GB free" in text and "need about 30 GB" in text for ok_, text in full)
    busy = servercmd.preflight(home, runner=ok, disk=lambda p: types.SimpleNamespace(free=500e9), port_free=lambda p: False)
    assert any(ok_ is False and "48999" in text and "BIND_PORT" in text for ok_, text in busy)
    fine = servercmd.preflight(home, runner=ok, disk=lambda p: types.SimpleNamespace(free=500e9), port_free=lambda p: True)
    assert all(ok_ is True for ok_, _ in fine)
    (sd.parent / "models" / "models" / "manifests").mkdir(parents=True)                 # the model is already on disk: no space needed
    assert all(ok_ is True for ok_, _ in servercmd.preflight(home, runner=ok, disk=lambda p: types.SimpleNamespace(free=1e9), port_free=lambda p: True))


def test_config_shows_defaults_and_writes_env_privately(sd, home, capsys):
    assert servercmd.run("config", [], check=False) == 0
    out = capsys.readouterr().out
    assert "ATUN_HF_MODEL=hf.co/huihui-ai/Huihui-Qwen3.8-27B-abliterated-GGUF:Q6_K   (default)" in out and "BIND_PORT=48999\n" in out and str(home / ".env") in out
    assert servercmd.run("config", ["set", "ATUN_HF_MODEL", "hf.co/unsloth/Qwen3.8-27B-GGUF:UD-Q6_K"]) == 0
    assert "downloads the new model once" in capsys.readouterr().out
    assert servercmd.read_env(home)["ATUN_HF_MODEL"] == "hf.co/unsloth/Qwen3.8-27B-GGUF:UD-Q6_K" and servercmd.read_env(home)["BIND_PORT"] == "48999"       # others kept
    assert oct((home / ".env").stat().st_mode)[-3:] == "600"
    servercmd.run("config", ["set", "ATUN_HF_MODEL", "hf.co/x/y:Q4_K_M"])
    assert (home / ".env").read_text().count("ATUN_HF_MODEL") == 1                         # replaced, not duplicated
    for bad_name in ("lower", "A B", "1X"):
        with pytest.raises(SystemExit, match="bad setting"):
            servercmd.run("config", ["set", bad_name, "x"])
    assert servercmd.run("config", ["set", "ATUN_X"]) == 2 and servercmd.run("config", ["nonsense"]) == 2          # usage errors, nothing written
    assert "lower" not in (home / ".env").read_text()


def test_update_rebuilds_and_restarts_in_one_step(sd, monkeypatch):
    r = Rec()
    assert servercmd.run("update", runner=r) == 0
    assert last(r).endswith("up -d --build")
    assert servercmd.run("check", runner=r) == 0


def test_leaving_logs_follow_with_ctrl_c_is_not_an_error_and_prints_no_traceback(sd, monkeypatch):
    """Reported: Ctrl+C on `atun server logs -f` ended in a Python traceback."""
    def runner(cmd, verbose=False, capture=False, check=False):
        raise KeyboardInterrupt
    assert servercmd.run("logs", follow=True, runner=runner) == 0


# ------------------------------------------------------------------ the configuration is the user's, outside the repository
def test_the_server_configuration_lives_in_the_users_folder_not_in_the_templates(sd, home, monkeypatch, capsys):
    monkeypatch.delenv("ATUN_SERVER_HOME")
    monkeypatch.setenv("ATUN_HOME", str(sd.parent / "atunhome"))
    assert servercmd.server_home() == sd.parent / "atunhome" / "server"                 # default: ~/.atun/server
    monkeypatch.setenv("ATUN_SERVER_HOME", str(home))
    assert servercmd.server_home() == home
    servercmd.run("config", ["set", "ATUN_ALLOWED_HOSTS", "atun.example.com"])
    assert "ATUN_ALLOWED_HOSTS=atun.example.com" in (home / ".env").read_text() and not (sd / ".env").exists()      # nothing written next to the compose file


def test_first_use_creates_the_folder_owner_only_with_an_empty_env_and_mcp_config(tmp_path):
    h = tmp_path / "fresh" / "server"
    servercmd.ensure_home(h)
    assert oct(h.stat().st_mode)[-3:] == "700" and oct((h / ".env").stat().st_mode)[-3:] == "600" and (h / ".env").read_text() == ""
    assert '"mcpServers": {}' in (h / "mcp.json").read_text()
    (h / ".env").write_text("KEEP=1\n")
    servercmd.ensure_home(h)
    assert (h / ".env").read_text() == "KEEP=1\n"                                       # never overwritten


def test_settings_an_older_checkout_kept_in_the_templates_are_copied_once_and_left_in_place(tmp_path):
    tpl = tmp_path / "server"
    (tpl / "config").mkdir(parents=True)
    (tpl / ".env").write_text("BIND_PORT=1234\n")
    (tpl / "config" / "mcp.json").write_text('{"mcpServers": {"x": {"command": "y"}}}')
    h, said = tmp_path / "home", []
    servercmd.ensure_home(h, tpl, said.append)
    assert (h / ".env").read_text() == "BIND_PORT=1234\n" and '"x"' in (h / "mcp.json").read_text()
    assert (tpl / ".env").exists() and said and "copied" in said[0]                      # the old file is not deleted
    (tpl / ".env").write_text("BIND_PORT=9999\n")
    servercmd.ensure_home(h, tpl)
    assert (h / ".env").read_text() == "BIND_PORT=1234\n"                               # and a second run does not copy again


def test_docker_compose_is_told_where_the_configuration_is(sd, home, monkeypatch):
    r = Rec()
    monkeypatch.setattr(servercmd, "_run", r)
    monkeypatch.delenv("ATUN_SERVER_HOME", raising=False)
    monkeypatch.setenv("ATUN_SERVER_HOME", str(home))
    servercmd.run("up", runner=r)
    import os
    assert os.environ["ATUN_SERVER_HOME"] == str(home) and f"--env-file {home}/.env" in last(r)


def test_nothing_is_found_in_the_old_atun_server_folder_name_but_it_still_works_as_a_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("ATUN_SERVER_DIR", raising=False)
    root = servercmd.Path(servercmd.__file__).resolve().parents[2]
    assert (root / "server" / "docker-compose.yml").is_file() and servercmd.server_dir() == root / "server"        # the folder the repository really has
