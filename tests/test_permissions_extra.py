"""Auto mode must not let the agent discard uncommitted work (an agent ran `git checkout <file>` and lost a user's edits)."""
import pytest

from atun.security.permissions import auto_ok


@pytest.mark.parametrize("cmd", [
    "git checkout atun.SlackBuild", "git checkout -- file.py", "git restore file.py", "git restore --staged .", "git stash",
    "git reset HEAD~1", "git reset --hard", "git clean -fd", "git -C /repo checkout main", "git revert abc123",
    "cd slackbuild\ngit checkout atun.SlackBuild\nls", "git switch -f other", "git apply -R x.patch",
])
def test_commands_that_discard_work_are_never_auto_approved(cmd):
    assert not auto_ok(cmd)


MULTILINE_PY = 'python3 -c "\nimport os\nprint(os.getcwd())\n"'


@pytest.mark.parametrize("cmd", [
    f"cd /tmp && {MULTILINE_PY}",
    f"mkdir -p out && {MULTILINE_PY} && ls out",
    "perl -e '$x=1;\n$y=2;\nprint $x+$y'",
])
def test_has_inline_script_detects_a_multiline_interpreter_script(cmd):
    from atun.security.permissions import has_inline_script
    assert has_inline_script(cmd)


@pytest.mark.parametrize("cmd", [
    "npm run build 2>&1 | tail -30",             # a pipeline of ordinary commands, no embedded script
    "cd front && npm test",
    "echo $(whoami)",                            # genuinely hides what runs: not an inline script
    "echo `whoami`",
    "ls > out.log",
])
def test_has_inline_script_is_false_for_ordinary_compounds_and_true_obfuscation(cmd):
    from atun.security.permissions import has_inline_script
    assert not has_inline_script(cmd)


@pytest.mark.parametrize("cmd", [
    f"cd /tmp && {MULTILINE_PY}",
    f"mkdir -p out && {MULTILINE_PY} && ls -la out",
])
def test_script_session_ok_allows_ordinary_work_around_the_script(cmd):
    from atun.security.permissions import script_session_ok
    assert script_session_ok(cmd)


@pytest.mark.parametrize("cmd", [
    f"rm -rf build && {MULTILINE_PY}",
    f"{MULTILINE_PY} && git push origin main",
    f"{MULTILINE_PY} && terraform apply -auto-approve",
    f"{MULTILINE_PY} && aws secretsmanager get-secret-value --secret-id s",
    f"{MULTILINE_PY} > src/index.ts",            # redirect over a real source file: never benign
])
def test_script_session_ok_refuses_destructive_secret_or_infra_parts(cmd):
    from atun.security.permissions import script_session_ok
    assert not script_session_ok(cmd)

