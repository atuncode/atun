import shutil
from pathlib import Path

import pytest

from atun.evals.runner import Report, load_tasks, run_suite, run_task, verify
from tests.fakes import ScriptedLLM, call, say

TASKS = load_tasks()
NEEDS = {"c": "gcc", "perl": "perl", "javascript": "node", "python": "python3"}


def overlay(src: Path, dst: Path):
    shutil.copytree(src, dst, dirs_exist_ok=True)


@pytest.mark.parametrize("task", TASKS, ids=lambda t: t.id)
def test_every_task_fails_as_shipped_and_passes_with_the_reference_solution(task, tmp_path):
    if shutil.which(NEEDS.get(task.language, "python3")) is None:
        pytest.skip(f"{task.language} toolchain not installed")
    overlay(task.dir / "files", tmp_path)
    if (task.dir / "hidden").is_dir():
        overlay(task.dir / "hidden", tmp_path)
    assert verify(task.test_cmd, tmp_path).returncode != 0, "task must start broken"
    assert (task.dir / "solution").is_dir(), "every task needs a reference solution"
    overlay(task.dir / "solution", tmp_path)
    proc = verify(task.test_cmd, tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_task_catalog_is_well_formed():
    assert {t.id for t in TASKS} >= {"py_stats", "py_multi", "py_feature", "c_sum", "perl_wc", "js_chunk"}
    for t in TASKS:
        assert t.kind in ("fix", "feature") and t.test_cmd and (t.kind != "feature" or t.prompt)
        assert (t.dir / "files").is_dir()


def py_stats():
    return next(t for t in TASKS if t.id == "py_stats")


GOOD_EDIT = call("replace_lines", path="stats.py", start_line=1, end_line=9, new=(
    Path(__file__).parent.parent / "atun/evals/tasks/py_stats/solution/stats.py").read_text().rstrip("\n"))


def test_run_task_scores_a_correct_model_as_pass():
    llm = ScriptedLLM([GOOD_EDIT, say("fixed both bugs")])
    res = run_task(py_stats(), llm=llm)
    assert res.passed and res.edits == 1 and res.iterations == 2 and res.tool_calls == 1


def test_run_task_scores_a_model_that_only_talks_as_fail():
    res = run_task(py_stats(), llm=ScriptedLLM([], default="I think the bug is in average."))
    assert not res.passed and "no progress" in res.stop or res.edits == 0


def test_a_failing_model_is_a_failed_run_not_a_crashed_suite():
    class Boom(ScriptedLLM):
        def invoke(self, messages):
            raise RuntimeError("model server exploded")
    res = run_task(py_stats(), llm=Boom([]))
    assert not res.passed and res.stop == "model_error" and "exploded" in res.detail


def test_hidden_tests_are_invisible_to_the_agent_until_it_finishes():
    task = next(t for t in TASKS if t.id == "py_feature")
    seen = {}

    def spy(messages):
        seen["system"] = messages[0].content
        return say("done")

    res = run_task(task, llm=ScriptedLLM([spy]))
    assert "test_acceptance" not in seen["system"] and not res.passed     # nothing was written


def test_suite_aggregates_and_isolates_settings(monkeypatch):
    monkeypatch.setenv("ATUN_CONFIG_DIR", "/definitely/not/used")
    llms = iter([ScriptedLLM([GOOD_EDIT, say("ok")]), ScriptedLLM([], default="no idea")])
    report = run_suite([py_stats()], runs=2, model="fake", llm_factory=lambda: next(llms))
    assert [r.passed for r in report.results] == [True, False] and report.pass_rate == 0.5
    import os
    assert os.environ["ATUN_CONFIG_DIR"] == "/definitely/not/used"            # restored afterwards
    text = report.render()
    assert "py_stats" in text and "1/2" in text and "fake: 1/2 runs passed (50%)" in text
    assert report.to_dict()["pass_rate"] == 0.5


def test_report_render_handles_empty():
    assert "0/0" in Report(model="m", runs=1).render()
