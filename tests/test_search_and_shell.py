from jarvis.tools.search import Grep
from jarvis.tools.shell import CheckBackground, RunCommand
from jarvis.background import BackgroundManager


def test_grep_finds_content_with_line_numbers(ctx):
    result = Grep().run(ctx, {"pattern": r"def greet"})
    assert result.ok
    assert "src/app.py:1" in result.content


def test_grep_respects_glob(ctx):
    result = Grep().run(ctx, {"pattern": "Demo", "glob": "*.py"})
    assert "No matches" in result.content


def test_grep_ignores_vendor_dirs(ctx):
    result = Grep().run(ctx, {"pattern": "should_be_ignored"})
    assert "No matches" in result.content


def test_grep_files_mode(ctx):
    result = Grep().run(ctx, {"pattern": "def ", "mode": "files"})
    assert result.content.strip() == "src/app.py"


def test_grep_count_mode(ctx):
    result = Grep().run(ctx, {"pattern": "def ", "mode": "count"})
    assert "src/app.py" in result.content
    assert "2" in result.content


def test_grep_invalid_regex_is_reported(ctx):
    result = Grep().run(ctx, {"pattern": "("})
    assert not result.ok
    assert "invalid regular expression" in result.content


def test_grep_case_sensitivity(ctx):
    assert "No matches" in Grep().run(
        ctx, {"pattern": "DEF GREET", "case_sensitive": True}
    ).content
    assert Grep().run(ctx, {"pattern": "DEF GREET"}).ok


def test_run_command_captures_output_and_exit_code(ctx):
    result = RunCommand().run(ctx, {"command": "python -c \"print('hello from jarvis')\""})
    assert result.ok
    assert "hello from jarvis" in result.content
    assert "exit code: 0" in result.content


def test_run_command_reports_failure(ctx):
    result = RunCommand().run(ctx, {"command": "python -c \"import sys; sys.exit(3)\""})
    assert not result.ok
    assert "exit code: 3" in result.content


def test_run_command_times_out(ctx):
    result = RunCommand().run(
        ctx, {"command": "python -c \"import time; time.sleep(10)\"", "timeout": 2}
    )
    assert not result.ok
    assert "timed out" in result.content


def test_run_command_runs_in_project_root(ctx, project):
    result = RunCommand().run(ctx, {"command": "python -c \"import os; print(os.getcwd())\""})
    assert str(project).lower() in result.content.lower()


def test_background_job_lifecycle(ctx, tmp_path):
    ctx.background = BackgroundManager(log_dir=tmp_path / "jobs")
    started = RunCommand().run(
        ctx,
        {
            "command": "python -c \"import time;print('up', flush=True);time.sleep(30)\"",
            "background": True,
        },
    )
    assert started.ok
    job_id = started.metadata["job_id"]

    job = ctx.background.get(job_id)
    assert job is not None
    for _ in range(40):
        if "up" in job.tail():
            break
        import time

        time.sleep(0.25)

    checked = CheckBackground().run(ctx, {"job_id": job_id})
    assert checked.ok
    assert "running" in checked.content

    assert ctx.background.stop(job_id)
    import time

    time.sleep(0.5)
    assert not job.is_running()


def test_check_background_unknown_job(ctx, tmp_path):
    ctx.background = BackgroundManager(log_dir=tmp_path / "jobs")
    result = CheckBackground().run(ctx, {"job_id": "nope"})
    assert not result.ok
