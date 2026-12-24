"""okfquery against a bundle kbforge actually produced.

The unit tests prove the parser handles the shapes this package expects. This
one proves those are the shapes kbforge emits -- it is the only thing standing
between a change to synthesize._render, or to validate's reserved rule, and a
loader that silently reports wrong counts. It also guards `parse.RESERVED` and
`parse.OKF_OWNED`, the two constants okfquery copies from kbforge rather than
import: `test_replicated_constants_have_not_drifted` checks the copies still
equal the originals, and the facets assertion in
`test_every_rendered_concept_loads_without_problems`'s bundle checks the values
those constants gate, not just their identity.

kbforge is a dev dependency only. Nothing under src/okfquery imports it, which is
what keeps "reads any OKF bundle" true rather than aspirational."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from okfquery import load
from okfquery.parse import is_reserved

pytest.importorskip("kbforge")


def _build_bundle(tmp_path: Path) -> Path:
    """Run kbforge end to end over a tiny local_files source; return the bundle root.

    DryRunPublisher never opens a review request, so this needs no credentials
    and no network."""
    from kbforge.connectors.local_files import LocalFilesConnector
    from kbforge.pipeline import Published, run
    from kbforge.publishers.dry_run import DryRunPublisher

    src = tmp_path / "src"
    src.mkdir()
    (src / "b.md").write_text(
        "---\ntype: application\ntitle: B\nowner: platform\n---\nB body.\n", "utf-8"
    )
    (src / "a.md").write_text(
        "---\ntype: application\ntitle: A\nrelations:\n  - b.md\n---\nA body.\n",
        "utf-8",
    )
    result = run(
        LocalFilesConnector(),
        DryRunPublisher(),
        config={"path": str(src)},
        mirror=str(tmp_path / "mirror"),
        state_dir=str(tmp_path / "state"),
        publish_config={"out_dir": str(tmp_path / "out")},
    )
    assert isinstance(result, Published), result
    return Path(result.url)


def test_every_rendered_concept_loads_without_problems(tmp_path):
    bundle = _build_bundle(tmp_path)
    con = load(bundle)
    rows = con.execute("select path, kind, detail from problems").fetchall()
    assert rows == [], f"kbforge-rendered concepts failed to parse: {rows}"


def test_rendered_concepts_are_all_present(tmp_path):
    bundle = _build_bundle(tmp_path)
    con = load(bundle)
    # Subtract fenceless reserved names rather than comparing against every
    # concepts/**/*.md: if kbforge ever emits an OKF §8 directory listing, that
    # file is correctly excluded from `concepts`, and this test must not fail
    # against a correct loader for saying so.
    on_disk = {
        p.relative_to(bundle).as_posix()
        for p in (bundle / "concepts").rglob("*.md")
        if not is_reserved(p.name)
    }
    loaded = {p for (p,) in con.execute("select path from concepts").fetchall()}
    assert loaded == on_disk


def test_the_related_section_and_the_links_key_name_the_same_edges(tmp_path):
    """kbforge writes each link twice: in its `links` key and as an OKF §6.1
    body link in `## Related`, which validate binds together. Read through §6
    resolution, the two must name the same concept -- or a reader using one and
    a reader using the other see different graphs."""
    con = load(_build_bundle(tmp_path))
    edges = con.execute(
        "select via, path, resolved from links where via in ('body', 'links') "
        "and resolved in (select path from concepts) order by via, path, resolved"
    ).fetchall()
    by_via = {v: {(p, r) for w, p, r in edges if w == v} for v in ("body", "links")}
    assert by_via["links"], "the bundle should carry a link (a.md relates to b.md)"
    assert by_via["body"] == by_via["links"]


def test_sources_ordinal_zero_is_the_owning_anchor(tmp_path):
    # synthesize.assemble puts the owning anchor first. If that convention ever
    # changes, "which system owns this concept" silently starts lying.
    bundle = _build_bundle(tmp_path)
    con = load(bundle)
    owners = con.execute(
        "select distinct split_part(id, ':', 1) from sources where ordinal = 0"
    ).fetchall()
    assert owners == [("local_files",)]


def test_generated_at_survives_as_an_aware_timestamp(tmp_path):
    bundle = _build_bundle(tmp_path)
    con = load(bundle)
    nulls = con.execute(
        "select count(*) from concepts where generated_at is null"
    ).fetchone()[0]
    assert nulls == 0


def test_facets_are_exactly_the_source_fields_okf_does_not_own(tmp_path):
    # b.md's only non-OKF frontmatter key is `owner`. If kbforge's OKF_OWNED
    # ever stops covering a key it should, that key leaks into facets here and
    # this catches it -- the same failure mode the dual-carrier rule exists to
    # prevent, one layer down.
    bundle = _build_bundle(tmp_path)
    con = load(bundle)
    raw = con.execute(
        "select facets from concepts where path = 'concepts/local_files/b/overview.md'"
    ).fetchone()[0]
    assert json.loads(raw) == {"owner": "platform"}


def test_describe_synthesizer_description_reaches_the_index(tmp_path):
    """The whole point of #40: a stub concept's `okfquery index` line carries a
    model-written description instead of nothing. Scripted model, no network --
    `test_pipeline_describe.py` already proves the pipeline/cache mechanics;
    this proves the rendered file is what okfquery's index reads."""
    pytest.importorskip("pydantic_ai")
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import AgentInfo, FunctionModel

    from kbforge.connectors.local_files import LocalFilesConnector
    from kbforge.llm_synthesizer import DescribeConfig, DescribeSynthesizer
    from kbforge.pipeline import Published, run
    from kbforge.publishers.dry_run import DryRunPublisher
    from okfquery.index import render_bundle

    src = tmp_path / "src"
    src.mkdir()
    (src / "x.md").write_text("---\ntitle: X\n---\nX body.\n", "utf-8")

    def fn(messages, info: AgentInfo):
        return ModelResponse(
            parts=[
                ToolCallPart(
                    info.output_tools[0].name,
                    {"description": "Says what X is.", "tags": []},
                )
            ]
        )

    config = DescribeConfig()
    agent = DescribeSynthesizer._build_agent(config, model=FunctionModel(fn))
    synthesizer = DescribeSynthesizer(config, mirror=tmp_path / "mirror", agent=agent)

    result = run(
        LocalFilesConnector(),
        DryRunPublisher(),
        config={"path": str(src)},
        mirror=str(tmp_path / "mirror"),
        state_dir=str(tmp_path / "state"),
        publish_config={"out_dir": str(tmp_path / "out")},
        synthesizer=synthesizer,
    )
    assert isinstance(result, Published), result
    bundle = Path(result.url)

    assert "- Says what X is." in render_bundle(bundle)


def test_replicated_constants_have_not_drifted():
    """The duplication in parse.py is justified by this test existing.

    okfquery cannot import kbforge at runtime (that is the whole boundary), so it
    copies two constants. A copy with no equality check is just a stale value
    waiting to happen -- the same defect the dual-carrier rule exists to prevent.

    `tags` is the one deliberate divergence: kbforge owns and writes the key, but
    to a reader it is a filterable facet like any other, so okfquery's OKF_OWNED
    must never gain it (see the comment above okfquery's OKF_OWNED). Everything
    else must still match exactly.
    """
    from kbforge.synthesize import OKF_OWNED as KB_OWNED
    from kbforge.validate import _RESERVED as KB_RESERVED
    from okfquery import parse

    assert parse.RESERVED == KB_RESERVED
    assert parse.OKF_OWNED == KB_OWNED - {"tags"}
    assert "tags" not in parse.OKF_OWNED
