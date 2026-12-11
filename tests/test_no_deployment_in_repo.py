"""Nothing of a particular deployment may sit in the repository: no real host names, and the compose file reads its settings from the user's folder."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = {".venv", "__pycache__", ".git", "atun.egg-info", "node_modules", "workspace"}
TEXT = {".py", ".md", ".yml", ".yaml", ".conf", ".sh", ".toml", ".json", ".txt", ".example", ".cfg", ".html", ".js", ".css"}
FORBIDDEN = ["strata" + "analytics", "cloud" + "leap.", "strata" + "-analytics"]          # built from pieces so this file does not match itself


def repo_text_files():
    for p in ROOT.rglob("*"):
        if p.is_file() and not (set(p.relative_to(ROOT).parts) & SKIP) and (p.suffix in TEXT or p.name in (".env.example", "Dockerfile", "LICENSE", "NOTICE")) and p.name != ".install.log":
            yield p


def test_no_real_host_names_or_company_domains_are_published():
    hits = [f"{p.relative_to(ROOT)}: {w}" for p in repo_text_files() for w in FORBIDDEN if w in p.read_text(errors="ignore").lower()]
    assert not hits, hits


def test_the_compose_file_takes_env_and_mcp_config_from_the_users_server_folder():
    text = (ROOT / "server" / "docker-compose.yml").read_text()
    assert "${ATUN_SERVER_HOME:-.}/.env" in text and "${ATUN_SERVER_HOME:-./config}/mcp.json" in text
    assert "dockerfile: server/Dockerfile" in text and re.search(r"ATUN_ALLOWED_HOSTS: \$\{ATUN_ALLOWED_HOSTS:-localhost,127\.0\.0\.1\}", text)      # safe default: this machine only


def test_the_example_env_is_a_template_that_says_where_the_real_one_goes():
    text = (ROOT / "server" / ".env.example").read_text()
    assert "~/.atun/server/.env" in text and "atun.example.com" in text


def test_no_secret_files_or_deployment_settings_are_present():
    for name in (".env", "server/.env", "server/config/tokens.json", "login.txt"):
        assert not (ROOT / name).exists(), name
