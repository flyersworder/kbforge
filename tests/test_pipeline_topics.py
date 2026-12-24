"""Topic pages end to end, through a project file (architecture.md §7.6)."""

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

pytest.importorskip("pydantic_ai")

from pydantic_ai.messages import ModelResponse, ToolCallPart  # noqa: E402
from pydantic_ai.models.function import AgentInfo, FunctionModel  # noqa: E402

from kbforge import grounding, topic_synthesizer  # noqa: E402
from kbforge.__main__ import main  # noqa: E402
from kbforge.canonical import content_hash  # noqa: E402
from kbforge.extracts import Extract, read_extracts, write_extracts  # noqa: E402
from kbforge.models import (  # noqa: E402
    CanonicalDocument,
    ConnectorInfo,
    Cursor,
    FetchResult,
    ResourceAnchor,
)
from kbforge.pipeline import run  # noqa: E402
from kbforge.publishers.dry_run import DryRunPublisher  # noqa: E402

PAGE = "concepts/topics/sic/overview.md"
FILLER = "\n".join(f"Filler line {n}." for n in range(900))


@pytest.fixture
def calls(monkeypatch):
    """Every model call, as 'read' or 'write'. The reader picks FINDING lines."""
    log: list[str] = []

    def fn(messages, info: AgentInfo):
        tool = info.output_tools[0]
        prompt = str(messages[0].parts[-1].content)
        if "passages" in tool.parameters_json_schema["properties"]:
            log.append("read")
            found = [int(n) for n in re.findall(r"^\[(\d+)\] FINDING", prompt, re.M)]
            answer = {"passages": [{"first": n, "last": n} for n in found]}
        else:
            log.append("write")
            found = re.findall(r"FINDING .*", prompt)
            body = "\n".join(f"- {f}[^{n}]" for n, f in enumerate(found, 1))
            answer = {"description": "SiC findings.", "body": body}
        return ModelResponse(parts=[ToolCallPart(tool.name, answer)])

    real = topic_synthesizer.build_agent
    monkeypatch.setattr(
        topic_synthesizer,
        "build_agent",
        lambda c, output, text, _, **kw: real(c, output, text, FunctionModel(fn), **kw),
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    return log


@pytest.fixture
def at(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("reports").mkdir()
    Path("topics").mkdir()
    for i in (1, 2, 3):
        _report(i)
    Path("topics/sic.md").write_text(
        "---\ntitle: SiC prices\ntype: topic\nphrases: [SiC MOSFET, silicon carbide]\n"
        "---\nWhere are prices going?\n"
    )
    Path("kbforge.yaml").write_text(
        yaml.safe_dump(
            {
                "sources": {
                    n: {
                        "connector": "local_files",
                        "config": {"path": f"./{n}", "system": n},
                        **extra,
                    }
                    for n, extra in {
                        "reports": {},
                        "topics": {"synthesizer": {"name": "topic"}},
                    }.items()
                },
                "grounding": {
                    "rules": [
                        {
                            "for": {"system": "topics"},
                            "from": {"system": "reports"},
                            "match": ["{phrases}"],
                            "newest": 12,
                        }
                    ]
                },
            }
        )
    )
    return tmp_path


def _report(i: int, phrase: str = "SiC MOSFET") -> None:
    Path(f"reports/r{i}.md").write_text(
        f"---\ntitle: Report {i}\n---\n{FILLER}\nFINDING {i}: {phrase} fell {i}%.\n"
    )


def _page() -> str:
    [path] = Path(".kbforge/out").rglob(PAGE)
    return path.read_text()


def test_a_topic_page_is_written_kept_and_updated(at, calls, capsys):
    assert main(["run"]) == 0
    assert calls == ["read"] * 3 + ["write"]
    text = _page()
    for i in (1, 2, 3):
        assert f"FINDING {i}: SiC MOSFET fell {i}%.[^reports:r{i}.md]" in text
        link = f"[Report {i}](/concepts/reports/r{i}/overview.md)"
        assert f"[^reports:r{i}.md]: {link}\n" in text
    body = Path(".kbforge/out/sync-topics/MR_BODY.md").read_text()
    assert "cites concepts of system reports; merge that system's open" in body

    capsys.readouterr()
    assert main(["run"]) == 0
    assert "topics" in capsys.readouterr().out and len(calls) == 4

    _report(4, "Silicon carbide")
    _report(5, "Gallium nitride")
    del calls[:]
    assert main(["run"]) == 0
    assert calls == ["read", "write"]
    assert "[^reports:r4.md]" in _page() and "r5.md" not in _page()

    assert main(["reset", "topics", "--yes"]) == 0
    del calls[:]
    assert main(["run", "topics"]) == 0
    assert calls == ["read"] * 4 + ["write"]


def test_plan_calls_no_model(at, calls):
    assert main(["plan"]) == 0
    assert calls == []


def test_a_deleted_topic_leaves_no_cache_behind(tmp_path):
    def doc(native_id, deleted):
        d = CanonicalDocument(
            anchor=ResourceAnchor(
                system="topics",
                native_id=native_id,
                retrieved_at=datetime(2024, 1, 1, tzinfo=UTC),
                content_hash="",
            ),
            doc_id=f"topics:{native_id}",
            title=native_id,
            text="t",
            deleted=deleted,
        )
        d.anchor.content_hash = content_hash(d)
        return d

    class Source:
        def __init__(self, docs):
            self.docs = docs

        def kbforge_connector_info(self):
            return ConnectorInfo(name="c", version="0", source_system="t")

        def kbforge_validate_config(self, config):
            return []

        def kbforge_fetch(self, config, cursor):
            return FetchResult(records=[], cursor=Cursor(connector="c"))

        def kbforge_normalize(self, records):
            return self.docs

    def go(*docs):
        run(
            Source(list(docs)),
            DryRunPublisher(),
            config={},
            mirror=str(tmp_path / "m"),
            state_dir=str(tmp_path / "s"),
            publish_config={"out_dir": str(tmp_path / "o")},
        )

    go(doc("a", False), doc("b", False))
    for i in ("topics:a", "topics:b"):
        write_extracts(tmp_path / "m", i, "k", {"r:1": Extract(content_hash="h")})
    go(doc("a", True))
    assert read_extracts(tmp_path / "m", "topics:a", "k") == {}
    assert read_extracts(tmp_path / "m", "topics:b", "k") != {}


def test_a_run_searches_only_documents_holding_a_topic_s_words(at, calls, monkeypatch):
    """A no-op run resolves every rule again, so a scan here is paid every time."""
    for i in range(20):
        Path(f"reports/other{i}.md").write_text(f"Nothing to see {i}.\n", "utf-8")
    assert main(["run"]) == 0
    given: list[int] = []
    real = grounding.MatchIndex.documents

    def documents(self, system, phrases):
        found = real(self, system, phrases)
        given.append(len(found))
        return found

    monkeypatch.setattr(grounding.MatchIndex, "documents", documents)
    assert main(["run"]) == 0
    assert given == [3]
