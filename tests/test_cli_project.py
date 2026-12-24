"""Project mode: `kbforge run` over a `kbforge.yaml` (architecture.md §7.5)."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from kbforge.__main__ import main
from kbforge.lock import lock_path
from kbforge.project import ProjectError, load_project
from kbforge.project_cli import resolve
from kbforge.publishers.dry_run import DryRunPublisher
from kbforge.registry import build_registry
from kbforge.synthesize import concept_path

DOC = "---\ntype: application\ntitle: {title}\n---\n{title} does things.\n"

HINT = (
    "hint: a system belongs to one source. Give this one its own 'system' if its "
    "connector takes one in 'config', or move it to a project of its own."
)

NOTE = (
    "note: config changed since the last run; starting from a fresh cursor "
    "(the old one stays in state/, unused)."
)

_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_AUTHOR_NAME": "Tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "Tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        env={"PATH": os.environ.get("PATH", ""), **_GIT_ENV},
        capture_output=True,
        text=True,
        check=True,
    )


def _repo(root: Path, name: str = "repo") -> Path:
    repo = root / name
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "file.txt").write_text("hello\n", "utf-8")
    _git(repo, "add", "file.txt")
    _git(repo, "commit", "-q", "-m", "Add the file")
    return repo


def _docs(root: Path, name: str, *stems: str) -> Path:
    d = root / name
    d.mkdir()
    for stem in stems:
        (d / f"{stem}.md").write_text(DOC.format(title=stem), "utf-8")
    return d


def _project(root: Path, sources: dict, **top) -> Path:
    yml = root / "kbforge.yaml"
    yml.write_text(yaml.safe_dump({**top, "sources": sources}, sort_keys=False))
    return yml


def _entries(root: Path) -> dict:
    path = root / ".kbforge" / "state" / "sources.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else {}


def _lines(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


@pytest.fixture
def at(tmp_path, monkeypatch):
    """Run from the project directory unless a test says otherwise; the CLI
    chdirs itself, this only keeps a failing test from leaking a cwd."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_project_run_syncs_every_source_then_noops(at, capsys):
    _docs(at, "handbook", "app-x")
    _repo(at)
    yml = _project(
        at,
        {
            "handbook": {"connector": "local_files", "config": {"path": "./handbook"}},
            "commits": {"connector": "git_commits", "config": {"repo": "./repo"}},
        },
    )
    assert main(["run", "--project", str(yml)]) == 0
    out = _lines(capsys)
    assert len(out) == 2
    assert out[0].startswith("handbook  Published:")
    assert out[1].startswith("commits   Published:")

    entries = _entries(at)
    assert list(entries) == ["handbook", "commits"]
    assert entries["handbook"]["connector"] == "local_files"
    assert entries["handbook"]["systems"] == ["local_files"]
    assert entries["commits"]["systems"] == ["git_commits"]
    assert entries["handbook"]["last_published"].endswith("+00:00")

    assert main(["run", "--project", str(yml)]) == 0
    out = _lines(capsys)
    assert out == [
        "handbook  NoOp: no change detected; no MR opened.",
        "commits   NoOp: no change detected; no MR opened.",
    ]
    # A NoOp keeps the last publish time it already had.
    assert (
        _entries(at)["handbook"]["last_published"]
        == (entries["handbook"]["last_published"])
    )


def test_relative_connector_paths_resolve_against_the_project_file(
    tmp_path, monkeypatch, capsys
):
    _docs(tmp_path, "handbook", "app-x")
    yml = _project(
        tmp_path,
        {"handbook": {"connector": "local_files", "config": {"path": "./handbook"}}},
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    assert main(["run", "--project", str(yml)]) == 0
    assert Path.cwd() == elsewhere
    out = tmp_path / ".kbforge" / "out" / "sync-local_files"
    assert _lines(capsys) == [f"handbook  Published: {out}"]
    assert (out / "MR_BODY.md").exists()
    assert not (elsewhere / ".kbforge").exists()


def test_the_default_project_file_is_the_one_in_the_cwd(at, capsys):
    _docs(at, "handbook", "app-x")
    _project(
        at,
        {"handbook": {"connector": "local_files", "config": {"path": "./handbook"}}},
    )
    assert main(["run"]) == 0
    assert _lines(capsys)[0].startswith("handbook  Published:")


def test_a_missing_project_file_exits_2(at, capsys):
    assert main(["run"]) == 2
    assert _lines(capsys) == [f"kbforge.yaml: not found in {at.resolve()}"]


def test_one_misconfigured_source_runs_nothing(at, capsys):
    _docs(at, "handbook", "app-x")
    yml = _project(
        at,
        {
            "a": {"connector": "local_files", "config": {"path": "./handbook"}},
            "b": {"connector": "local_files", "config": {"path": "./nope"}},
            "c": {"connector": "nope"},
            "d": {
                "connector": "local_files",
                "config": {"path": "./handbook"},
                "synthesizer": {"name": "imaginary"},
            },
        },
        publisher={"name": "dry-run", "out_dir": ""},
    )
    assert main(["run", "--project", str(yml)]) == 2
    out = _lines(capsys)
    assert "b: config 'path' is not a readable directory: './nope'" in out
    assert any(
        line.startswith("c: unknown connector 'nope'; available: ") for line in out
    )
    assert (
        "d: unknown synthesizer 'imaginary'; available: stub, llm, describe, topic"
        in out
    )
    assert "publisher: 'out_dir' is required" in out
    assert not any(line.startswith("a  ") for line in out)
    assert not (at / ".kbforge" / "mirror").exists()
    assert not (at / ".kbforge" / "state").exists()
    assert not (at / ".kbforge" / "out").exists()


def test_project_level_problems_are_reported_with_the_rest(at, capsys):
    yml = _project(
        at,
        {"a": {"connector": "local_files", "config": {"path": "./nope"}}},
        links="missing-links.yaml",
    )
    assert main(["run", "--project", str(yml)]) == 2
    out = _lines(capsys)
    assert "a: config 'path' is not a readable directory: './nope'" in out
    assert any(
        line.startswith(f"links config {at / 'missing-links.yaml'}: ") for line in out
    )


def test_llm_synthesizer_without_credentials_exits_2(at, capsys, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    _docs(at, "handbook", "app-x")
    yml = _project(
        at,
        {"a": {"connector": "local_files", "config": {"path": "./handbook"}}},
        synthesizer={"name": "llm", "model": "openrouter/x"},
    )
    assert main(["run", "--project", str(yml)]) == 2
    out = _lines(capsys)
    assert len(out) == 1 and out[0].startswith("synthesizer: ")
    assert "OPENROUTER_API_KEY" in out[0]
    assert not (at / ".kbforge" / "mirror").exists()


def test_a_failing_source_does_not_stop_the_next(at, capsys):
    _docs(at, "one", "a")
    _docs(at, "two", "b")
    _repo(at)
    yml = _project(
        at,
        {
            "a": {"connector": "local_files", "config": {"path": "./one"}},
            "b": {"connector": "local_files", "config": {"path": "./two"}},
            "c": {"connector": "git_commits", "config": {"repo": "./repo"}},
        },
    )
    assert main(["run", "--project", str(yml)]) == 1
    out = _lines(capsys)
    assert out[0].startswith("a  Published:")
    assert out[1] == "b  Aborted: 1 validation failure(s):"
    assert out[2].startswith("b    [source-ownership] ")
    assert out[3] == f"b  {HINT}"
    assert out[4].startswith("c  Published:")
    assert len(out) == 5
    # An aborted source writes nothing to sources.json.
    assert list(_entries(at)) == ["a", "c"]


def test_two_local_files_sources_second_aborts(at, capsys):
    _docs(at, "one", "a")
    _docs(at, "two", "b")
    yml = _project(
        at,
        {
            "a": {"connector": "local_files", "config": {"path": "./one"}},
            "b": {"connector": "local_files", "config": {"path": "./two"}},
        },
    )
    failure = (
        f"b    [source-ownership] {concept_path('local_files:b.md')}: "
        "system 'local_files' is already owned by source 'a'"
    )
    assert main(["run", "--project", str(yml)]) == 1
    out = _lines(capsys)
    aborted = ["b  Aborted: 1 validation failure(s):", failure, f"b  {HINT}"]
    assert out[1:] == aborted

    # A later invocation selecting only b knows a's claim from sources.json.
    assert main(["run", "--project", str(yml), "b"]) == 1
    assert _lines(capsys) == aborted

    # plan gives the same hint.
    assert main(["plan", "--project", str(yml), "b"]) == 1
    assert _lines(capsys) == aborted


def test_renaming_a_source_keeps_its_cursor_and_ownership(at, capsys):
    _docs(at, "handbook", "app-x")
    config = {"connector": "local_files", "config": {"path": "./handbook"}}
    yml = _project(at, {"handbook": config})
    assert main(["run", "--project", str(yml)]) == 0
    assert _lines(capsys)[0].startswith("handbook  Published:")

    _project(at, {"docs": config})
    assert main(["run", "--project", str(yml)]) == 0
    assert _lines(capsys) == ["docs  NoOp: no change detected; no MR opened."]
    # The old name's entry stays (status lists it as stale; reset still works).
    assert set(_entries(at)) == {"handbook", "docs"}


def test_config_change_prints_the_note(at, capsys):
    _docs(at, "handbook", "app-x")
    yml = _project(
        at,
        {"handbook": {"connector": "local_files", "config": {"path": "./handbook"}}},
    )
    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()

    _project(
        at,
        {
            "handbook": {
                "connector": "local_files",
                "config": {"path": "./handbook", "ignore_globs": ["drafts"]},
            }
        },
    )
    assert main(["run", "--project", str(yml)]) == 0
    out = _lines(capsys)
    assert out[0] == "handbook  " + NOTE.format(name="handbook")
    assert len(out) == 2 and out[1].startswith("handbook  ")

    assert main(["run", "--project", str(yml)]) == 0
    assert not any("note:" in line for line in _lines(capsys))


HOLDER = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from kbforge.lock import mirror_lock\n"
    "with mirror_lock(Path(sys.argv[1])):\n"
    "    print('held', flush=True)\n"
    "    time.sleep(60)\n"
)


def test_project_run_exits_3_while_a_flag_run_holds_the_lock(at, capsys):
    _docs(at, "handbook", "app-x")
    yml = _project(
        at,
        {"handbook": {"connector": "local_files", "config": {"path": "./handbook"}}},
    )
    mirror = at / ".kbforge" / "mirror"
    # What a flag-mode `run --mirror .kbforge/mirror` holds while it works.
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", HOLDER, str(mirror)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "held"
        code = main(["run", "--project", str(yml)])
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait()
        if proc.stdout:
            proc.stdout.close()
    assert code == 3
    assert _lines(capsys) == [
        f"Locked: another kbforge run holds {lock_path(mirror)}; "
        "nothing was read or written."
    ]
    assert not mirror.exists()
    assert not (at / ".kbforge" / "state").exists()


def test_select_sources_by_name_and_unknown_name_exits_2(at, capsys):
    _docs(at, "handbook", "app-x")
    _repo(at)
    yml = _project(
        at,
        {
            "a": {"connector": "local_files", "config": {"path": "./handbook"}},
            "c": {"connector": "git_commits", "config": {"repo": "./repo"}},
        },
    )
    assert main(["run", "--project", str(yml), "c"]) == 0
    out = _lines(capsys)
    assert len(out) == 1 and out[0].startswith("c  Published:")
    assert list(_entries(at)) == ["c"]

    assert main(["run", "--project", str(yml), "zzz", "c"]) == 2
    assert _lines(capsys) == ["unknown source 'zzz'; known: a, c"]


@pytest.mark.parametrize(
    "extra, flag",
    [
        (["--set", "path=x"], "--set"),
        (["--publish-set", "out_dir=x"], "--publish-set"),
        (["--llm-set", "model=x"], "--llm-set"),
        (["--synthesizer", "stub"], "--synthesizer"),
        (["--publisher", "dry-run"], "--publisher"),
        (["--grounding", "g.yaml"], "--grounding"),
        (["--chunking", "c.yaml"], "--chunking"),
        (["--links", "l.yaml"], "--links"),
        (["--mirror", "m"], "--mirror"),
        (["--state", "s"], "--state"),
        (["--out", "o"], "--out"),
    ],
)
def test_flag_options_without_connector_exit_2(at, capsys, extra, flag):
    assert main(["run", *extra]) == 2
    assert _lines(capsys) == [
        f"{flag} needs --connector; a project's sources are configured in kbforge.yaml"
    ]


def test_flag_mode_still_requires_its_plumbing(at, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["run", "--connector", "local_files", "--set", "path=x"])
    assert exc.value.code == 2
    assert "the following arguments are required: --mirror, --state, --out" in (
        capsys.readouterr().err
    )
    with pytest.raises(SystemExit) as exc:
        main(["redo", "--connector", "local_files", "--mirror", "m"])
    assert exc.value.code == 2
    assert "the following arguments are required: --state" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra",
    [["--project", "kbforge.yaml"], ["handbook"]],
)
def test_flag_mode_refuses_project_arguments(at, capsys, extra):
    plumbing = ["--mirror", "m", "--state", "s", "--out", "o"]
    with pytest.raises(SystemExit) as exc:
        main(["run", "--connector", "local_files", *plumbing, *extra])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert ("--project" in err or "handbook" in err) and "--connector" in err


def test_resolve_for_plan_needs_no_credentials(at, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    _docs(at, "handbook", "app-x")
    yml = _project(
        at,
        {"a": {"connector": "local_files", "config": {"path": "./handbook"}}},
        synthesizer={"name": "llm", "model": "openrouter/x"},
        publisher={"name": "dry-run", "out_dir": ""},
    )
    project = load_project(yml)
    [rs] = resolve(project, build_registry(), [], for_plan=True)
    assert rs.synthesizer is None and rs.grounds is True
    assert rs.publisher_problems == ["'out_dir' is required"]

    with pytest.raises(ProjectError) as exc:
        resolve(project, build_registry(), [], for_plan=False)
    assert exc.value.problems == [
        "publisher: 'out_dir' is required",
        "synthesizer: env var OPENROUTER_API_KEY is not set",
    ]


def test_resolve_for_plan_still_checks_the_synthesizer_shape(at):
    _docs(at, "handbook", "app-x")
    yml = _project(
        at,
        {"a": {"connector": "local_files", "config": {"path": "./handbook"}}},
        synthesizer={"name": "llm", "no_such_setting": 1},
    )
    with pytest.raises(ProjectError) as exc:
        resolve(load_project(yml), build_registry(), [], for_plan=True)
    [problem] = exc.value.problems
    assert problem.startswith("synthesizer: ") and "no_such_setting" in problem


def _snapshot(root: Path) -> dict[str, bytes]:
    """Names and bytes of every file, but the empty lock file taking the
    lock leaves behind."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and p.name != "run.lock"
    }


def test_plan_then_run_agree(at, capsys):
    _docs(at, "handbook", "a")
    yml = _project(
        at,
        {"local_files": {"connector": "local_files", "config": {"path": "./handbook"}}},
    )
    assert main(["plan", "--project", str(yml)]) == 0
    assert _lines(capsys) == [
        "local_files  1 added, 0 modified, 0 removed, 0 drifted, 0 rebuilt "
        "→ would propose 1 concept (validation runs at publish)",
        "local_files    + local_files:a.md  added",
    ]
    assert main(["run", "--project", str(yml)]) == 0
    assert _lines(capsys)[0].startswith("local_files  Published:")
    assert main(["plan", "--project", str(yml)]) == 0
    assert _lines(capsys) == ["local_files  no change → NoOp"]


def test_plan_writes_nothing_under_state_dir(at, capsys):
    _docs(at, "handbook", "a", "b", "c")
    yml = _project(
        at,
        {
            "local_files": {
                "connector": "local_files",
                "config": {"path": "./handbook"},
                "chunking": {"max_concepts": 1},
            }
        },
        links={"links": {"local_files:a.md": ["local_files:b.md"]}},
    )
    state = at / ".kbforge" / "state"
    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()
    # The fixture must keep exercising what a stray write would hide in.
    assert list(state.glob("chunk-*.json"))
    assert list((at / ".kbforge" / "mirror").rglob("_links/*"))

    (at / "handbook" / "a.md").write_text(DOC.format(title="a edited"), "utf-8")
    before = _snapshot(at / ".kbforge")
    assert main(["plan", "--project", str(yml)]) == 0
    out = _lines(capsys)
    assert _snapshot(at / ".kbforge") == before
    assert out == [
        "local_files  0 added, 1 modified, 0 removed, 0 drifted, 0 rebuilt "
        "→ would propose 1 concept; 2 more follow in later chunks "
        "(validation runs at publish)",
        "local_files    ~ local_files:a.md  modified",
    ]


def test_plan_needs_no_model_credentials(at, monkeypatch, capsys):
    import builtins

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    real = builtins.__import__

    def blocked(name, *a, **k):
        if name.startswith("pydantic_ai"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", blocked)
    monkeypatch.delitem(sys.modules, "kbforge.llm_synthesizer", raising=False)
    _docs(at, "handbook", "a")
    yml = _project(
        at,
        {"h": {"connector": "local_files", "config": {"path": "./handbook"}}},
        synthesizer={"name": "llm", "model": "x"},
    )
    assert main(["plan", "--project", str(yml)]) == 0
    assert _lines(capsys)[0].startswith("h  1 added, 0 modified")


def test_plan_with_forge_publisher_and_no_token(at, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _docs(at, "handbook", "a")
    yml = _project(
        at,
        {
            "h": {
                "connector": "local_files",
                "config": {"path": "./handbook"},
                "chunking": {"max_concepts": 5},
            }
        },
        publisher={"name": "github", "repo": "acme/kb"},
    )
    assert main(["plan", "--project", str(yml)]) == 0
    out = _lines(capsys)
    assert out[0].startswith("h  note: open request and published paths unknown (")
    assert "env var GITHUB_TOKEN is not set" in out[0]
    assert out[0].endswith("); a run may wait or refuse instead")
    assert out[1].startswith("h  1 added")


def test_migration_from_flag_mode_plans_noop(at, capsys):
    docs = _docs(at, "handbook", "a")
    x = at / "X"
    out = at / "out"
    assert (
        main(
            [
                "run",
                "--connector",
                "local_files",
                "--set",
                f"path={docs}",
                "--mirror",
                str(x / "mirror"),
                "--state",
                str(x / "state"),
                "--publisher",
                "dry-run",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    capsys.readouterr()
    yml = _project(
        at,
        {"h": {"connector": "local_files", "config": {"path": str(docs)}}},
        state_dir="X",
    )
    # state_dir X puts the mirror at X/mirror and state at X/state.
    assert main(["plan", "--project", str(yml)]) == 0
    assert _lines(capsys) == ["h  no change → NoOp"]


def test_plan_skips_the_open_request_check_when_the_publisher_is_unusable(
    at, monkeypatch, capsys
):
    import kbforge.project_cli as pc

    seen = []
    real = pc.plan

    def spy(*a, **k):
        seen.append(k["check_open_requests"])
        return real(*a, **k)

    monkeypatch.setattr(pc, "plan", spy)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _docs(at, "handbook", "a")
    yml = _project(
        at,
        {"h": {"connector": "local_files", "config": {"path": "./handbook"}}},
        publisher={"name": "github", "repo": "acme/kb"},
    )
    assert main(["plan", "--project", str(yml)]) == 0
    capsys.readouterr()
    assert seen == [False]


_PUBLISHED = r"last published \d{4}-\d\d-\d\d \d\d:\d\d UTC"


def test_status_before_and_after_a_run(at, capsys):
    import re

    _docs(at, "handbook", "a")
    yml = _project(
        at, {"h": {"connector": "local_files", "config": {"path": "./handbook"}}}
    )
    assert main(["status", "--project", str(yml)]) == 0
    assert _lines(capsys) == ["h  never run"]

    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()
    assert main(["status", "--project", str(yml)]) == 0
    [line] = _lines(capsys)
    assert re.fullmatch(f"h  {_PUBLISHED} · no open request", line), line


def test_status_shows_a_pending_chunk(at, monkeypatch, capsys):
    import re

    from kbforge.publishers.dry_run import DryRunPublisher

    _docs(at, "handbook", "a", "b")
    _repo(at)
    yml = _project(
        at,
        {
            "docs": {
                "connector": "local_files",
                "config": {"path": "./handbook"},
                "chunking": {"max_concepts": 1},
            },
            "other": {"connector": "git_commits", "config": {"repo": "./repo"}},
        },
    )
    assert main(["run", "--project", str(yml), "docs"]) == 0
    capsys.readouterr()

    assert main(["status", "--project", str(yml)]) == 0
    docs_line, other_line = _lines(capsys)
    assert re.fullmatch(
        f"docs   {_PUBLISHED} · no open request · next chunk proposes on the next run",
        docs_line,
    ), docs_line
    assert other_line == "other  never run"

    monkeypatch.setattr(
        DryRunPublisher, "kbforge_open_request", lambda self, hint, config: "!12"
    )
    assert main(["status", "--project", str(yml)]) == 0
    docs_line, _ = _lines(capsys)
    assert re.fullmatch(
        f"docs   {_PUBLISHED} · review request !12 open · "
        "chunk of 1 open as !12, more to follow",
        docs_line,
    ), docs_line


def test_status_lists_a_removed_source_as_stale(at, capsys):
    import re

    _docs(at, "handbook", "a")
    _repo(at)
    yml = _project(
        at,
        {
            "h": {"connector": "local_files", "config": {"path": "./handbook"}},
            "gone": {"connector": "git_commits", "config": {"repo": "./repo"}},
        },
    )
    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()
    _project(at, {"h": {"connector": "local_files", "config": {"path": "./handbook"}}})
    assert main(["status", "--project", str(yml)]) == 0
    h_line, gone_line = _lines(capsys)
    assert re.fullmatch(f"h     {_PUBLISHED} · no open request", h_line), h_line
    assert re.fullmatch(
        f"gone  {_PUBLISHED} · "
        r"not in kbforge\.yaml \(kbforge reset gone clears its state\)",
        gone_line,
    ), gone_line


def test_status_exits_2_on_a_bad_project_and_notes_publisher_problems(
    at, monkeypatch, capsys
):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _docs(at, "handbook", "a")
    yml = _project(
        at,
        {"h": {"connector": "local_files", "config": {"path": "./handbook"}}},
        publisher={"name": "github", "repo": "acme/kb"},
    )
    assert main(["status", "--project", str(yml)]) == 0
    assert _lines(capsys) == ["h  never run"]

    from kbforge.pipeline import instance_key

    state = at / ".kbforge" / "state"
    state.mkdir(parents=True)
    (state / "sources.json").write_text(
        json.dumps(
            {
                "h": {
                    "connector": "local_files",
                    "digest": instance_key({"path": "./handbook"}),
                    "systems": ["local_files"],
                    "last_published": "2026-10-28T16:02:00+02:00",
                }
            }
        )
    )
    assert main(["status", "--project", str(yml)]) == 0
    [line] = _lines(capsys)
    assert line.startswith(
        "h  last published 2026-10-28 14:02 UTC · open request unknown ("
    )
    assert "env var GITHUB_TOKEN is not set" in line

    yml.write_text("sources: {}\nbogus: 1\n")
    assert main(["status", "--project", str(yml)]) == 2


def test_status_reports_a_forge_failure_as_unknown_and_exits_0(at, monkeypatch, capsys):
    from kbforge.publishers._http import ForgeError
    from kbforge.publishers.dry_run import DryRunPublisher

    _docs(at, "handbook", "a")
    yml = _project(
        at, {"h": {"connector": "local_files", "config": {"path": "./handbook"}}}
    )
    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()

    def boom(self, hint, config):
        raise ForgeError(0, "https://forge.example/api", "timed out")

    monkeypatch.setattr(DryRunPublisher, "kbforge_open_request", boom)
    assert main(["status", "--project", str(yml)]) == 0
    [line] = _lines(capsys)
    assert line.endswith(
        " · open request unknown (0 from https://forge.example/api: timed out)"
    ), line
    assert line.startswith("h  last published ")


def test_project_redo_reproposes_the_last_chunk(at, capsys):
    _docs(at, "handbook", "a", "b")
    yml = _project(
        at,
        {
            "docs": {
                "connector": "local_files",
                "config": {"path": "./handbook"},
                "chunking": {"max_concepts": 1},
            }
        },
    )
    mirror = at / ".kbforge" / "mirror"
    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()
    assert len(list(mirror.glob("*.json"))) == 1

    assert main(["redo", "docs", "--project", str(yml)]) == 0
    assert _lines(capsys) == [
        "docs  Redone: 1 document(s) will be proposed again on the next run."
    ]
    assert list(mirror.glob("*.json")) == []

    assert main(["run", "--project", str(yml)]) == 0
    assert _lines(capsys)[0].startswith("docs  Published:")
    assert len(list(mirror.glob("*.json"))) == 1

    assert main(["redo", "docs", "--project", str(yml)]) == 0
    capsys.readouterr()
    assert main(["redo", "docs", "--project", str(yml)]) == 1
    assert _lines(capsys) == [
        "docs  Redo refused: local_files: no chunk to redo (no chunk record in "
        f"{at / '.kbforge' / 'state'}; only a run with --chunking writes one)"
    ]


def test_project_redo_takes_one_known_source(at, capsys):
    _docs(at, "handbook", "a")
    yml = _project(
        at, {"docs": {"connector": "local_files", "config": {"path": "./handbook"}}}
    )
    assert main(["redo", "nope", "--project", str(yml)]) == 2
    assert _lines(capsys) == ["unknown source 'nope'; known: docs"]
    assert main(["redo", "--project", str(yml)]) == 2
    assert _lines(capsys) == ["kbforge redo takes exactly one SOURCE"]
    assert main(["redo", "docs", "docs", "--project", str(yml)]) == 2
    assert _lines(capsys) == ["kbforge redo takes exactly one SOURCE"]


def test_project_redo_needs_a_usable_publisher(at, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    _docs(at, "handbook", "a")
    yml = _project(
        at,
        {"docs": {"connector": "local_files", "config": {"path": "./handbook"}}},
        publisher={"name": "github", "repo": "acme/kb"},
    )
    assert main(["redo", "docs", "--project", str(yml)]) == 2
    [line] = _lines(capsys)
    assert line.startswith("docs: "), line
    assert "env var GITHUB_TOKEN is not set" in line


INIT_LINES = [
    "wrote kbforge.yaml",
    "next: kbforge plan",
    "keep .kbforge/ between runs: it holds the mirror that makes re-runs free",
]


def test_init_writes_a_project_that_plans_and_runs(at, capsys):
    _docs(at, "docs", "a")
    assert main(["init"]) == 0
    assert _lines(capsys) == INIT_LINES
    assert main(["plan"]) == 0
    assert "docs    + local_files:a.md  added" in _lines(capsys)
    assert main(["run"]) == 0
    assert _lines(capsys)[0].startswith("docs  Published:")


def test_init_takes_the_docs_path_verbatim_and_a_project_target(at, capsys):
    (at / "sub").mkdir()
    assert (
        main(["init", "../kb/handbook", "--project", str(at / "sub" / "p.yaml")]) == 0
    )
    written = yaml.safe_load((at / "sub" / "p.yaml").read_text("utf-8"))
    assert written["sources"]["docs"]["config"] == {"path": "../kb/handbook"}


def test_init_never_overwrites(at, capsys):
    (at / "kbforge.yaml").write_text("mine: true\n", "utf-8")
    assert main(["init"]) == 2
    assert _lines(capsys) == ["kbforge.yaml already exists; not overwritten"]
    assert (at / "kbforge.yaml").read_text("utf-8") == "mine: true\n"


def test_init_template_uncommented_blocks_validate(at, capsys):
    """Uncomment exactly the example blocks (a `# synthesizer:` / `# publisher:`
    line and the `#   ` lines under it) in place of the live defaults."""
    from kbforge.project_cli import INIT_TEMPLATE

    out, block = [], False
    for line in INIT_TEMPLATE.format(docs_path="./docs").splitlines():
        if line.startswith(("synthesizer:", "publisher:")):
            continue  # the live default the example replaces
        if line in ("# synthesizer:", "# publisher:") or (
            block and line.startswith("#   ")
        ):
            block = True
            out.append(line[2:])
        else:
            block = False
            out.append(line)
    (at / "kbforge.yaml").write_text("\n".join(out), "utf-8")
    project = load_project(at / "kbforge.yaml")
    assert project.synthesizer.name == "llm"
    assert (project.synthesizer.model_extra or {}).get("model")
    assert project.publisher.name == "github"
    assert project.publisher.model_extra == {
        "repo": "acme/knowledge-base",
        "token_env": "GITHUB_TOKEN",
    }


class SqlSourceError(Exception):
    """Stands in for a third-party connector's own exception type."""


class _BoomConnector:
    """A connector whose fetch raises an exception kbforge does not know."""

    def kbforge_connector_info(self):
        from kbforge.models import ConnectorInfo

        return ConnectorInfo(name="boom", version="0.1.0", source_system="t")

    def kbforge_validate_config(self, config):
        return []

    def kbforge_fetch(self, config, cursor):
        raise SqlSourceError("unable to open database file")

    def kbforge_normalize(self, records):
        return []


def _registry_with(monkeypatch, *plugins):
    import kbforge.project_cli as pc

    def build():
        pm = build_registry()
        for plugin in plugins:
            pm.register(plugin)
        return pm

    monkeypatch.setattr(pc, "build_registry", build)


def _boom_project(at: Path) -> Path:
    _docs(at, "one", "a")
    _repo(at)
    return _project(
        at,
        {
            "a": {"connector": "local_files", "config": {"path": "./one"}},
            "b": {"connector": "boom"},
            "c": {"connector": "git_commits", "config": {"repo": "./repo"}},
        },
    )


BOOM = "b  error: SqlSourceError: unable to open database file"


def test_a_connector_exception_does_not_stop_later_sources_in_run(
    at, monkeypatch, capsys
):
    _registry_with(monkeypatch, _BoomConnector())
    yml = _boom_project(at)
    assert main(["run", "--project", str(yml)]) == 1
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    # The one-line summary keeps stdout readable; the traceback goes to stderr
    # so a bug in kbforge itself is not reduced to one line.
    assert "Traceback (most recent call last)" in captured.err
    assert "SqlSourceError: unable to open database file" in captured.err
    assert out[0].startswith("a  Published:")
    assert out[1] == BOOM
    assert out[2].startswith("c  Published:")
    assert len(out) == 3
    assert list(_entries(at)) == ["a", "c"]


def test_a_connector_exception_does_not_stop_later_sources_in_plan(
    at, monkeypatch, capsys
):
    _registry_with(monkeypatch, _BoomConnector())
    yml = _boom_project(at)
    assert main(["plan", "--project", str(yml)]) == 1
    captured = capsys.readouterr()
    out = captured.out.splitlines()
    assert "Traceback (most recent call last)" in captured.err
    assert out[0].startswith("a  1 added, 0 modified")
    assert out[1] == "a    + local_files:a.md  added"
    assert out[2] == BOOM
    assert out[3].startswith("c  1 added, 0 modified")
    assert not (at / ".kbforge" / "state").exists()


def test_migrated_sources_sharing_a_system_cannot_both_own_it(at, capsys):
    """Two flag-mode git_commits runs on one mirror, moved onto a project: the
    second source's fetch is empty (nothing new since its cursor), and its
    cursor's systems are what it would record, so it must abort rather than
    be recorded as a second owner."""
    x, out = at / "X", at / "out"
    repos = []
    for name in ("r1", "r2"):
        repo = at / name
        repo.mkdir()
        _git(repo, "init", "-q")
        (repo / f"{name}.txt").write_text(f"{name}\n", "utf-8")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", f"Add {name}")
        repos.append(repo)
        flag = [
            "run",
            "--connector",
            "git_commits",
            "--set",
            f"repo={repo}",
            "--mirror",
            str(x / "mirror"),
            "--state",
            str(x / "state"),
            "--publisher",
            "dry-run",
            "--out",
            str(out),
        ]
        assert main(flag) == 0
    capsys.readouterr()

    yml = _project(
        at,
        {
            "c1": {"connector": "git_commits", "config": {"repo": str(repos[0])}},
            "c2": {"connector": "git_commits", "config": {"repo": str(repos[1])}},
        },
        state_dir="X",
    )
    aborted = [
        "c2  Aborted: 1 validation failure(s):",
        "c2    [source-ownership] git_commits: "
        "system 'git_commits' is already owned by source 'c1'",
        f"c2  {HINT}",
    ]
    assert main(["plan", "--project", str(yml)]) == 1
    assert _lines(capsys) == ["c1  no change → NoOp", *aborted]

    assert main(["run", "--project", str(yml)]) == 1
    assert _lines(capsys) == [
        "c1  NoOp: no change detected; no MR opened.",
        *aborted,
    ]
    entries = json.loads((x / "state" / "sources.json").read_text("utf-8"))
    assert {name: e["systems"] for name, e in entries.items()} == {
        "c1": ["git_commits"]
    }


def test_status_needs_no_source_credentials_or_valid_connector_config(
    at, monkeypatch, capsys
):
    import re
    import shutil

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("DENODO_URL", raising=False)
    _docs(at, "handbook", "a")
    sources = {"h": {"connector": "local_files", "config": {"path": "./handbook"}}}
    yml = _project(at, sources)
    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()

    # The source's directory gone, a model with no key, a links file that is
    # not there, and a connector whose plugin is not installed here: a run
    # could do none of it, and status needs none of it.
    shutil.rmtree(at / "handbook")
    _project(
        at,
        {
            **sources,
            "products": {
                "connector": "not-installed",
                "config": {"system": "products", "url_env": "DENODO_URL"},
            },
        },
        synthesizer={"name": "llm", "model": "x"},
        links="missing-links.yaml",
    )
    assert main(["run", "--project", str(yml)]) == 2
    capsys.readouterr()
    assert main(["status", "--project", str(yml)]) == 0
    h_line, products_line = _lines(capsys)
    assert re.fullmatch(f"h         {_PUBLISHED} · no open request", h_line), h_line
    assert products_line == "products  never run"


def test_status_still_rejects_an_unknown_publisher(at, capsys):
    _docs(at, "handbook", "a")
    yml = _project(
        at,
        {
            "a": {"connector": "local_files", "config": {"path": "./handbook"}},
            "b": {"connector": "local_files", "config": {"path": "./handbook"}},
        },
        publisher={"name": "nope"},
    )
    assert main(["status", "--project", str(yml)]) == 2
    [line] = _lines(capsys)
    assert line.startswith("publisher: unknown publisher 'nope'; available: ")
    assert "dry-run" in line


def test_init_notes_a_docs_path_that_does_not_exist(at, capsys):
    assert main(["init"]) == 0
    assert _lines(capsys) == [
        INIT_LINES[0],
        "note: ./docs does not exist yet; create it or edit sources.docs.config.path",
        *INIT_LINES[1:],
    ]


def test_init_reads_the_docs_path_relative_to_the_project_file(at, capsys):
    (at / "sub").mkdir()
    (at / "kb" / "handbook").mkdir(parents=True)
    target = at / "sub" / "p.yaml"
    assert main(["init", "../kb/handbook", "--project", str(target)]) == 0
    assert not any(line.startswith("note:") for line in _lines(capsys))
    assert main(["init", "../handbook", "--project", str(at / "kb" / "q.yaml")]) == 0
    assert (
        "note: ../handbook does not exist yet; "
        "create it or edit sources.docs.config.path"
    ) in _lines(capsys)


def _tdoc(native_id: str, text: str = "", *, deleted: bool = False):
    from datetime import UTC, datetime

    from kbforge.canonical import content_hash
    from kbforge.models import CanonicalDocument, ResourceAnchor

    doc = CanonicalDocument(
        anchor=ResourceAnchor(
            system="t",
            native_id=native_id,
            retrieved_at=datetime(2024, 1, 1, tzinfo=UTC),
            content_hash="",
        ),
        doc_id=f"t:{native_id}",
        title=native_id,
        text=text or native_id,
        deleted=deleted,
    )
    doc.anchor.content_hash = content_hash(doc)
    return doc


class _TombConnector:
    """Emits `docs`, which a test edits between runs (tombstones included)."""

    def __init__(self, docs):
        self.docs = docs

    def kbforge_connector_info(self):
        from kbforge.models import ConnectorInfo

        return ConnectorInfo(name="tomb", version="0.1.0", source_system="t")

    def kbforge_validate_config(self, config):
        return []

    def kbforge_fetch(self, config, cursor):
        from kbforge.models import Cursor, FetchResult

        return FetchResult(records=[], cursor=Cursor(connector="tomb"))

    def kbforge_normalize(self, records):
        return self.docs


def test_plan_counts_a_removal_as_part_of_the_proposal(at, monkeypatch, capsys):
    connector = _TombConnector([_tdoc("a"), _tdoc("b"), _tdoc("c")])
    _registry_with(monkeypatch, connector)
    yml = _project(at, {"t": {"connector": "tomb"}})
    assert main(["plan", "--project", str(yml)]) == 0
    assert _lines(capsys)[0] == (
        "t  3 added, 0 modified, 0 removed, 0 drifted, 0 rebuilt "
        "→ would propose 3 concepts (validation runs at publish)"
    )
    assert main(["run", "--project", str(yml)]) == 0
    capsys.readouterr()

    connector.docs = [_tdoc("a"), _tdoc("b", deleted=True), _tdoc("c")]
    assert main(["plan", "--project", str(yml)]) == 0
    assert _lines(capsys) == [
        "t  0 added, 0 modified, 1 removed, 0 drifted, 0 rebuilt "
        "→ would propose 1 removal (validation runs at publish)",
        "t    - t:b  removed",
    ]

    connector.docs = [
        _tdoc("a", "a, edited"),
        _tdoc("b", deleted=True),
        _tdoc("c", deleted=True),
    ]
    assert main(["plan", "--project", str(yml)]) == 0
    assert _lines(capsys) == [
        "t  0 added, 1 modified, 2 removed, 0 drifted, 0 rebuilt "
        "→ would propose 1 concept and 2 removals (validation runs at publish)",
        "t    ~ t:a  modified",
        "t    - t:b  removed",
        "t    - t:c  removed",
    ]


def test_plan_lists_and_counts_each_document_once():
    from kbforge.pipeline import Planned
    from kbforge.project_cli import _planned_lines

    # A deferred drift that a removal's referrers rebuild is promoted back into
    # the drift list and is in `rebuilt` as well.
    p = Planned(
        added=[],
        modified=[],
        removed=["t:gone"],
        grounding_drift=["t:x"],
        link_drift=[],
        rebuilt=["t:x", "t:y"],
        deferred=0,
        systems=frozenset({"t"}),
    )
    assert _planned_lines(p) == [
        "0 added, 0 modified, 1 removed, 1 drifted, 1 rebuilt "
        "→ would propose 2 concepts and 1 removal (validation runs at publish)",
        "  - t:gone  removed",
        "  ↻ t:x  grounding drift",
        "  ↻ t:y  rebuilt for links",
    ]


class _SystemConnector:
    """One document per configured system, `<system>:<name>`: a source whose
    systems a config edit can change."""

    def kbforge_connector_info(self):
        from kbforge.models import ConnectorInfo

        return ConnectorInfo(name="sys", version="0.1.0", source_system="t")

    def kbforge_validate_config(self, config):
        return []

    def kbforge_fetch(self, config, cursor):
        from kbforge.models import Cursor, FetchResult, RawRecord

        records = [
            RawRecord(
                media_type="text/plain", payload=f"{s}:{config['name']}-{s}".encode()
            )
            for s in config["systems"]
        ]
        return FetchResult(records=records, cursor=Cursor(connector="sys"))

    def kbforge_normalize(self, records):
        docs = []
        for doc_id in (r.payload.decode() for r in records):
            system, name = doc_id.split(":")
            doc = _tdoc(name)
            doc.anchor.system = system
            doc.doc_id = doc_id
            docs.append(doc)
        return docs


def test_plan_sees_an_earlier_source_release_a_system(at, monkeypatch, capsys):
    """run updates each source's record before the next source runs, so an
    owner that stops fetching one of its systems frees it for a later source in
    the same invocation. plan must agree, not judge the later source by the
    stale record."""
    _registry_with(monkeypatch, _SystemConnector())

    def write(*a_systems: str) -> Path:
        return _project(
            at,
            {
                "a": {
                    "connector": "sys",
                    "config": {"systems": list(a_systems), "name": "a"},
                },
                "b": {"connector": "sys", "config": {"systems": ["x"], "name": "b"}},
            },
        )

    yml = write("x", "y")
    assert main(["run", "--project", str(yml)]) == 1
    out = _lines(capsys)
    assert out[0].startswith("a  Published:")
    assert out[2].endswith("system 'x' is already owned by source 'a'")

    write("y")  # a gives x up
    assert main(["plan", "--project", str(yml)]) == 0
    assert [line for line in _lines(capsys) if line.startswith("b")] == [
        "b  1 added, 0 modified, 0 removed, 0 drifted, 0 rebuilt → would "
        "propose 1 concept (validation runs at publish)",
        "b    + x:b-x  added",
    ]

    assert main(["run", "--project", str(yml)]) == 0
    out = _lines(capsys)
    assert out[-1].startswith("b  Published:")
    assert {n: e["systems"] for n, e in _entries(at).items()} == {
        "a": ["y"],
        "b": ["x"],
    }


def _local(path: str, **config) -> dict:
    return {"connector": "local_files", "config": {"path": path, **config}}


MOVED = (
    "h    [source-system-changed] handbook: this source now fetches system "
    "'handbook', but its earlier documents are recorded under 'local_files', "
    "where nothing would update or remove them"
)
MOVED_HINT = (
    "h  hint: put the old system back; or merge any open request of this source, "
    "run `kbforge reset h` and then run again: that request adds its documents "
    "under the new system and removes the old concepts."
)


REFUSED = ["h  Aborted: 1 validation failure(s):", MOVED, MOVED_HINT]


def test_two_local_files_sources_with_their_own_systems_run_in_one_project(at, capsys):
    _docs(at, "one", "a")
    _docs(at, "two", "b")
    _project(at, {"a": _local("./one"), "b": _local("./two", system="notes")})
    assert main(["run"]) == 0
    assert [line.split()[1] for line in _lines(capsys)] == ["Published:"] * 2
    assert {n: e["systems"] for n, e in _entries(at).items()} == {
        "a": ["local_files"],
        "b": ["notes"],
    }
    assert main(["run"]) == 0
    noop = "NoOp: no change detected; no MR opened."
    assert _lines(capsys) == [f"a  {noop}", f"b  {noop}"]


def test_changing_a_sources_system_is_refused_until_it_is_reset(at, capsys):
    _docs(at, "docs", "a")
    _project(at, {"h": _local("./docs")})
    assert main(["run"]) == 0
    before = _entries(at)
    capsys.readouterr()

    _project(at, {"h": _local("./docs", system="handbook")})
    assert main(["plan"]) == 1
    assert _lines(capsys) == REFUSED
    # Refused every time, not only on the first run after the edit.
    for _ in range(2):
        assert main(["run"]) == 1
        assert _lines(capsys) == [f"h  {NOTE}", *REFUSED]
    assert _entries(at) == before

    assert main(["reset", "h", "--yes"]) == 0
    assert _lines(capsys) == ["h: removed 1 mirror document(s) and 1 state file(s)"]
    assert main(["run"]) == 0
    assert _entries(at)["h"]["systems"] == ["handbook"]
    [slot] = (at / ".kbforge" / "mirror").glob("*.json")
    assert json.loads(slot.read_text("utf-8"))["doc_id"] == "handbook:a.md"


def test_an_empty_fetch_does_not_forget_that_the_system_changed(at, capsys):
    """An empty fetch names no system, so it cannot be refused. Recording the
    new config then would make the next run's move look like no change."""
    docs = _docs(at, "docs", "a")
    _project(at, {"h": _local("./docs")})
    assert main(["run"]) == 0

    _project(at, {"h": _local("./docs", system="handbook")})
    (docs / "a.md").rename(at / "a.md")
    assert main(["run"]) == 0
    (at / "a.md").rename(docs / "a.md")
    capsys.readouterr()
    assert main(["run"]) == 1
    assert MOVED in _lines(capsys)


def test_an_unchanged_source_may_report_another_of_its_systems(at, monkeypatch, capsys):
    """An incremental connector spanning systems fetches only those with news,
    so without a config edit a different system is not a move."""
    connector = _SystemConnector()
    _registry_with(monkeypatch, connector)
    fetch = connector.kbforge_fetch
    config = {"systems": ["x", "y"], "name": "a"}
    _project(at, {"a": {"connector": "sys", "config": config}})
    for only in ("x", "y"):
        monkeypatch.setattr(
            connector,
            "kbforge_fetch",
            lambda c, cursor, only=only: fetch({**c, "systems": [only]}, cursor),
        )
        assert main(["run"]) == 0
        assert _lines(capsys)[-1].startswith("a  Published:")


def _sys(name: str, *systems: str) -> dict:
    return {"connector": "sys", "config": {"systems": list(systems), "name": name}}


def _owner_hint(name: str, owner: str) -> str:
    return (
        f"{name}  hint: source '{owner}' recorded that system before its config "
        f"changed. If it has given the system up, run `kbforge reset {owner}`; "
        "that frees it."
    )


def test_two_sources_swapping_systems_are_told_to_reset(at, monkeypatch, capsys):
    """Each is blocked by the other's old record, which neither can rewrite, so
    the usual advice (give this one its own system) leads nowhere."""
    _registry_with(monkeypatch, _SystemConnector())
    _project(at, {"a": _sys("a", "x"), "b": _sys("b", "y")})
    assert main(["run"]) == 0
    _project(at, {"a": _sys("a", "y"), "b": _sys("b", "x")})
    for verb in ("plan", "run"):
        capsys.readouterr()
        assert main([verb]) == 1
        out = _lines(capsys)
        assert _owner_hint("a", "b") in out
        assert _owner_hint("b", "a") in out

    assert main(["reset", "a", "--yes"]) == 0
    assert main(["reset", "b", "--yes"]) == 0
    assert main(["run"]) == 0
    assert {n: e["systems"] for n, e in _entries(at).items()} == {
        "a": ["y"],
        "b": ["x"],
    }


def test_an_unchanged_owner_is_not_offered_for_reset(at, capsys):
    _docs(at, "one", "a")
    _docs(at, "two", "b")
    _project(at, {"a": _local("./one"), "b": _local("./two")})
    assert main(["run"]) == 1
    assert _lines(capsys)[-1] == f"b  {HINT}"


STALE = (
    "note: source 'docs', no longer in the project file, recorded system "
    "'local_files'. Run `kbforge reset docs` to forget its documents."
)


def test_renaming_a_source_and_its_system_together_names_the_old_one(at, capsys):
    """Nothing collides now that the system is in the path, so without the note
    the old concepts would stay in the bundle with nothing to say so."""
    _docs(at, "docs", "a")
    _project(at, {"docs": _local("./docs")})
    assert main(["run"]) == 0
    _project(at, {"handbook": _local("./docs", system="handbook")})
    for verb in ("plan", "run"):
        capsys.readouterr()
        assert main([verb]) == 0
        assert _lines(capsys)[0] == STALE
    assert main(["reset", "docs", "--yes"]) == 0
    capsys.readouterr()
    assert main(["run"]) == 0
    assert not any("note:" in line for line in _lines(capsys))


def test_a_system_another_source_took_over_gets_no_stale_note(at, capsys):
    _docs(at, "docs", "a")
    _docs(at, "other", "b")
    _project(at, {"docs": _local("./docs")})
    assert main(["run"]) == 0
    _project(at, {"new": _local("./other")})
    assert main(["run"]) == 0
    capsys.readouterr()
    assert main(["run"]) == 0
    assert not any("no longer in the project file" in x for x in _lines(capsys))


def test_a_renamed_source_keeping_its_system_gets_no_stale_note(at, capsys):
    _docs(at, "docs", "a")
    _project(at, {"docs": _local("./docs")})
    assert main(["run"]) == 0
    _project(at, {"handbook": _local("./docs")})
    assert main(["run"]) == 0  # handbook now owns local_files
    capsys.readouterr()
    assert main(["run"]) == 0
    assert not any("no longer in the project file" in x for x in _lines(capsys))


def test_moving_to_another_connector_and_system_is_refused(at, monkeypatch, capsys):
    """Same config, so same digest: only the connector's name says it changed."""
    config = {"path": "./docs", "systems": ["x"], "name": "a"}
    _registry_with(monkeypatch, _SystemConnector())
    _docs(at, "docs", "a")
    _project(at, {"h": {"connector": "local_files", "config": config}})
    assert main(["run"]) == 0
    capsys.readouterr()
    _project(at, {"h": {"connector": "sys", "config": config}})
    assert main(["run"]) == 1
    assert any("[source-system-changed] x:" in line for line in _lines(capsys))


def test_two_folders_with_the_same_file_name_both_publish(at, capsys):
    _docs(at, "one", "readme")
    _docs(at, "two", "readme")
    _project(
        at,
        {"a": _local("./one", system="one"), "b": _local("./two", system="two")},
    )
    assert main(["run"]) == 0
    assert [line.split()[1] for line in _lines(capsys)] == ["Published:", "Published:"]


def test_a_source_that_never_fetched_anything_records_its_new_config(at, capsys):
    """No systems to protect, so nothing keeps the old config on record and the
    config-changed note prints once, not on every run."""
    (at / "docs").mkdir()
    _project(at, {"h": _local("./docs")})
    assert main(["run"]) == 0
    _project(at, {"h": _local("./docs", system="handbook")})
    assert main(["run"]) == 0
    assert f"h  {NOTE}" in _lines(capsys)
    assert main(["run"]) == 0
    assert f"h  {NOTE}" not in _lines(capsys)


OLD_PATHS_HINT = (
    "hint: merge any open kbforge request, run `kbforge migrate-paths` in a checkout "
    "of the bundle repository, and merge that change. If it already ran, move the "
    "files it listed by hand; if it lists none, the file is another source's: run "
    "that source first."
)


def test_old_paths_are_refused_with_the_way_out(at, monkeypatch, capsys):
    monkeypatch.setattr(
        DryRunPublisher,
        "kbforge_published_paths",
        lambda self, branch_hint, config: frozenset({"concepts/a/overview.md"}),
    )
    _docs(at, "docs", "a")
    _project(at, {"docs": _local("./docs")})
    for verb in ("plan", "run"):
        capsys.readouterr()
        assert main([verb]) == 1
        out = _lines(capsys)
        assert "[old-bundle-paths] concepts/a/overview.md: 1 concept" in out[1]
        assert out[2:] == [f"docs  {OLD_PATHS_HINT}"]
    assert _entries(at) == {}


def test_a_check_that_could_not_run_reaches_stderr(at, monkeypatch, capsys):
    monkeypatch.delattr(DryRunPublisher, "kbforge_published_paths")
    _docs(at, "docs", "a")
    _project(at, {"docs": _local("./docs")})
    for verb in ("plan", "run"):
        assert main([verb]) == 0
        captured = capsys.readouterr()
        assert (
            "note: could not check the bundle for files at old paths: publisher "
            "'dry-run' cannot list published files\n"
        ) in captured.err
        assert "could not check" not in captured.out
