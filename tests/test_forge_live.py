"""Live forge tests — the only tests that let a real GitHub/GitLab answer.

Every other publisher test drives the adapters through a FakeTransport, which
records what we *meant* to send and asserts we sent it. That has zero distance
between the writer and the checker, and it is exactly why the GitLab
create-vs-update bug survived 199 offline tests: the payload was faithfully
what the code intended, and the intent was wrong. Only the forge can say so.

So the rules here are:

* The calls under test go out through kbforge's own clients over urllib.
  `gh`/`glab` never make a call on the code's behalf.
* Every assertion about the resulting state reads back through `gh`/`glab` —
  an independent implementation that cannot collude with ours.

Isolation: each run picks a fresh `live/<run-id>` base_path inside one
persistent scratch repo, so runs never see each other's files and no repo has
to be created or deleted (which would need a `delete_repo` scope we don't ask
for). The pipeline-level test additionally overrides the branch, because the
pipeline derives `branch_hint` from the connector and would otherwise put every
run on `sync/local_files`.

Two levels are tested here, and they fail differently. The publisher-level tests
hand-build a `ProposedChange`, so they pin the adapters. The pipeline-level test
drives `pipeline.run`, so it pins the *composition* — the mirror advancing, the
cursor persisting, and open-request detection all being right at once, which is
where the 0.3.0 data-loss bug lived while every piece was individually correct.

`GITLAB_TOKEN` must be a personal access token with the `api` scope, NOT the
credential `glab auth login` stores when it authenticates over OAuth. Both
clients read the same variable and send it differently: kbforge's client sends
`Authorization: Bearer`, which an OAuth access token satisfies, while `glab`
sends `PRIVATE-TOKEN`, which it does not. Handing `glab` an OAuth token is worse
than handing it nothing, because `GITLAB_TOKEN` overrides the working config it
would otherwise refresh from — so the publish under test succeeds and only the
read-back 401s, which reads like a kbforge bug and is not one. `gh` has no such
split: its token works either way.

Run with:

    GITHUB_TOKEN=$(gh auth token) \\
    GITLAB_TOKEN=glpat-...  # api scope; see above \\
    KBFORGE_LIVE_GITHUB_REPO=owner/kbforge-live-test \\
    KBFORGE_LIVE_GITLAB_REPO=user/kbforge-live-test \\
    uv run pytest tests/test_forge_live.py --run-live
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import pytest
import yaml

from kbforge.canonical import content_hash
from kbforge.models import (
    CanonicalDocument,
    ChangeSummary,
    ProposedChange,
    ResourceAnchor,
)
from kbforge.publishers.github import GitHubPublisher
from kbforge.publishers.gitlab import GitLabPublisher

RUN_ID = os.environ.get("KBFORGE_LIVE_RUN_ID") or str(int(time.time()))


def _require(var: str) -> str:
    value = os.environ.get(var, "")
    if not value:
        pytest.skip(f"{var} not set")
    return value


def _cli(*args: str) -> str:
    """Run a forge CLI as the independent oracle. Never used to perform the
    operation under test — only to set up, merge, and read back."""
    result = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise AssertionError(f"{args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def _change(branch: str, body: str) -> ProposedChange:
    return ProposedChange(
        branch_hint=branch,
        files={"concepts/checkout.md": body},
        summary=ChangeSummary(claims_added=["checkout accepts a cart"]),
    )


def _change_files(
    branch: str, files: dict[str, str], removed: list[str] | None = None
) -> ProposedChange:
    """Widened sibling of `_change`, for scenarios that touch several files and/or
    remove some, in one run.

    claims_removed is populated alongside files_removed, as the pipeline does."""
    return ProposedChange(
        branch_hint=branch,
        files=files,
        files_removed=removed or [],
        summary=ChangeSummary(
            claims_added=sorted(files), claims_removed=sorted(removed or [])
        ),
    )


# --------------------------------------------------------------------------
# GitHub
# --------------------------------------------------------------------------


def _gh(repo: str, path: str) -> Any:
    return json.loads(_cli("gh", "api", f"repos/{repo}{path}"))


def _gh_file(repo: str, ref: str, path: str) -> str:
    blob = _gh(repo, f"/contents/{quote(path)}?ref={quote(ref, safe='')}")
    return base64.b64decode(blob["content"]).decode()


def _gh_open_prs(repo: str, branch: str) -> list[dict]:
    prs = _gh(repo, "/pulls?state=open&per_page=100")
    return [pr for pr in prs if pr["head"]["ref"] == branch]


def _gh_merge(repo: str, number: int) -> None:
    """GitHub refuses a merge while it is still catching up with an earlier one
    into the same base, and asks to be tried again."""
    for attempt in range(5):
        try:
            _cli("gh", "pr", "merge", str(number), "--squash", "--repo", repo)
            return
        except AssertionError as exc:
            if "Base branch was modified" not in str(exc) or attempt == 4:
                raise
            time.sleep(3)


def _gh_tree(repo: str, ref: str) -> set[str]:
    """Every blob path on `ref`. A *positive* observation: absence of a path is
    read off a listing that succeeded, so a CLI failure makes this raise rather
    than silently satisfy an "it's gone" assertion."""
    head = _gh(repo, f"/commits/{ref}")
    tree = _gh(repo, f"/git/trees/{head['commit']['tree']['sha']}?recursive=1")
    assert not tree.get("truncated"), "tree listing truncated; assertion unsound"
    return {e["path"] for e in tree["tree"] if e["type"] == "blob"}


@pytest.mark.live
def test_pipeline_publishes_and_accumulates_across_runs(tmp_path):
    """The pipeline→publisher seam, against a real forge.

    Every other live test hand-builds a `ProposedChange` and calls a publisher
    directly, so the thing that *decides* what to publish is never exercised
    against a forge. That decision is stateful in three places at once — the
    mirror advances, the cursor persists, and the publisher looks for an open
    review request — and the 0.3.0 data-loss bug lived exactly there: each piece
    was correct alone and the composition was not. A clean 199-test offline
    suite did not see it.

    Isolation needs one thing the publisher-level tests do not. They scope a run
    by `base_path` alone, but the pipeline derives `branch_hint` from the
    connector, so every run would land on `sync/local_files`. The branch is
    overridden per run as well.
    """
    from kbforge.connectors.local_files import LocalFilesConnector
    from kbforge.pipeline import NoOp, Published
    from kbforge.pipeline import run as pipeline_run

    repo = _require("KBFORGE_LIVE_GITHUB_REPO")
    _require("GITHUB_TOKEN")

    branch = f"live-pipeline/{RUN_ID}"
    base_path = f"live/{RUN_ID}-pipeline"
    src = tmp_path / "src"
    src.mkdir()
    (src / "orders.md").write_text(
        "---\ntitle: Orders\nowner: team-a\n---\n\nOwns checkout.\n", "utf-8"
    )
    (src / "billing.md").write_text(
        "---\ntitle: Billing\nowner: team-b\n---\n\nIssues invoices.\n", "utf-8"
    )

    def _run():
        return pipeline_run(
            LocalFilesConnector(),
            GitHubPublisher(),
            config={"path": str(src)},
            mirror=str(tmp_path / "mirror"),
            state_dir=str(tmp_path / "state"),
            publish_config={"repo": repo, "base_path": base_path, "branch": branch},
        )

    orders = f"{base_path}/concepts/local_files/orders/overview.md"
    billing = f"{base_path}/concepts/local_files/billing/overview.md"

    # Run 1 — bootstrap. The whole chain runs: fetch, normalize, mirror, diff,
    # synthesize, validate, publish.
    first = _run()
    assert isinstance(first, Published), f"run 1 did not publish: {first}"
    prs = _gh_open_prs(repo, branch)
    assert len(prs) == 1, f"run 1 should open exactly one PR, got {len(prs)}"
    pr_number = prs[0]["number"]

    rendered = _gh_file(repo, branch, orders)
    assert "generated:" in rendered, f"not OKF v0.2 frontmatter: {rendered!r}"
    assert "sources:" in rendered, f"no provenance in the shipped file: {rendered!r}"
    assert "timestamp:" not in rendered, "retired v0.1 key reached the forge"

    # Run 2 — nothing changed at the source. The no-op rule is a trust guarantee,
    # and this is the only place it is checked with a real forge on the other
    # side: a second PR here would mean the rule fires on intent but not in
    # composition.
    second = _run()
    assert isinstance(second, NoOp), f"unchanged source must be a no-op: {second}"
    prs = _gh_open_prs(repo, branch)
    assert len(prs) == 1, f"a no-op run opened another PR: {len(prs)}"
    assert prs[0]["number"] == pr_number, "no-op run replaced the review request"

    # Run 3 — edit one source file. This is the composition claim: the run must
    # accumulate into the SAME request and leave the untouched concept alone.
    # It passes only if the mirror advanced, the cursor persisted, and the
    # publisher found the open PR.
    (src / "orders.md").write_text(
        "---\ntitle: Orders\nowner: team-c\n---\n\nOwns checkout and refunds.\n",
        "utf-8",
    )
    third = _run()
    assert isinstance(third, Published), f"a real change must publish: {third}"

    prs = _gh_open_prs(repo, branch)
    assert len(prs) == 1, f"three runs must share one review request, got {len(prs)}"
    assert prs[0]["number"] == pr_number, "run 3 opened a second review request"

    assert "refunds" in _gh_file(repo, branch, orders), (
        "the edit did not reach the forge"
    )
    # Read off a listing that succeeded, not off a failed read: _cli raises on any
    # non-zero exit, so a transient error must not look like "the file is there".
    paths = _gh_tree(repo, branch)
    assert billing in paths, "the untouched concept was rebuilt away"
    assert orders in paths

    # Merge to leave no open PR behind, as the other live tests do.
    _cli("gh", "pr", "merge", str(pr_number), "--squash", "--repo", repo)


@pytest.mark.live
def test_github_publish_update_and_republish_after_merge():
    repo = _require("KBFORGE_LIVE_GITHUB_REPO")
    _require("GITHUB_TOKEN")
    branch = f"sync/live-{RUN_ID}"
    base_path = f"live/{RUN_ID}"
    target = f"{base_path}/concepts/checkout.md"
    config = {"repo": repo, "base_path": base_path, "branch": branch}
    publisher = GitHubPublisher()

    # Phase 1 — fresh publish opens a branch and exactly one PR.
    url = publisher.kbforge_publish(_change(branch, "first"), config)
    assert repo in url
    assert _gh_file(repo, branch, target) == "first"
    prs = _gh_open_prs(repo, branch)
    assert len(prs) == 1, f"expected 1 open PR, got {len(prs)}"
    pr_number = prs[0]["number"]
    assert prs[0]["base"]["ref"] == _gh(repo, "")["default_branch"]

    # Phase 2 — republishing updates that PR instead of opening a second one.
    publisher.kbforge_publish(_change(branch, "second"), config)
    assert _gh_file(repo, branch, target) == "second"
    prs = _gh_open_prs(repo, branch)
    assert len(prs) == 1, f"republish opened a duplicate PR: {prs}"
    assert prs[0]["number"] == pr_number

    # Phase 3 — the regression case. Merge by hand so the files now exist on
    # base, then publish again: every path must go out as an update.
    _cli("gh", "pr", "merge", str(pr_number), "--squash", "--repo", repo)
    default = _gh(repo, "")["default_branch"]
    assert _gh_file(repo, default, target) == "second"

    publisher.kbforge_publish(_change(branch, "third"), config)
    assert _gh_file(repo, branch, target) == "third"
    prs = _gh_open_prs(repo, branch)
    assert len(prs) == 1, f"expected 1 open PR after re-publish, got {len(prs)}"
    assert prs[0]["number"] != pr_number


# --------------------------------------------------------------------------
# GitLab
# --------------------------------------------------------------------------


def _gl(repo: str, path: str) -> Any:
    project = quote(repo, safe="")
    return json.loads(_cli("glab", "api", f"projects/{project}{path}"))


def _gl_file(repo: str, ref: str, path: str) -> str:
    project = quote(repo, safe="")
    raw = _cli(
        "glab",
        "api",
        f"projects/{project}/repository/files/{quote(path, safe='')}"
        f"/raw?ref={quote(ref, safe='')}",
    )
    return raw.rstrip("\n")


def _gl_open_mrs(repo: str, branch: str) -> list[dict]:
    return _gl(
        repo, f"/merge_requests?state=opened&source_branch={quote(branch, safe='')}"
    )


def _gl_tree(repo: str, ref: str) -> set[str]:
    """Every blob path on `ref` — see _gh_tree for why this is a listing rather
    than a failed read."""
    paths: set[str] = set()
    for page in range(1, 21):
        entries = _gl(
            repo,
            f"/repository/tree?ref={quote(ref, safe='')}&recursive=true"
            f"&per_page=100&page={page}",
        )
        paths.update(e["path"] for e in entries if e["type"] == "blob")
        if len(entries) < 100:
            return paths
    raise AssertionError("tree listing did not finish; assertion unsound")


def _gl_merge(repo: str, iid: int) -> None:
    """Merge by hand, waiting for GitLab to finish computing mergeability."""
    project = quote(repo, safe="")
    for _ in range(30):
        mr = _gl(repo, f"/merge_requests/{iid}")
        if mr["detailed_merge_status"] in ("mergeable", "not_approved"):
            break
        time.sleep(2)
    _cli("glab", "api", "-X", "PUT", f"projects/{project}/merge_requests/{iid}/merge")


@pytest.mark.live
def test_gitlab_publish_update_and_republish_after_merge():
    repo = _require("KBFORGE_LIVE_GITLAB_REPO")
    _require("GITLAB_TOKEN")
    branch = f"sync/live-{RUN_ID}"
    base_path = f"live/{RUN_ID}"
    target = f"{base_path}/concepts/checkout.md"
    config = {"repo": repo, "base_path": base_path, "branch": branch}
    publisher = GitLabPublisher()

    # Phase 1 — fresh publish opens a branch and exactly one MR.
    url = publisher.kbforge_publish(_change(branch, "first"), config)
    assert repo in url
    assert _gl_file(repo, branch, target) == "first"
    mrs = _gl_open_mrs(repo, branch)
    assert len(mrs) == 1, f"expected 1 open MR, got {len(mrs)}"
    mr_iid = mrs[0]["iid"]
    assert mrs[0]["target_branch"] == _gl(repo, "")["default_branch"]

    # Phase 2 — republishing updates that MR instead of opening a second one.
    publisher.kbforge_publish(_change(branch, "second"), config)
    assert _gl_file(repo, branch, target) == "second"
    mrs = _gl_open_mrs(repo, branch)
    assert len(mrs) == 1, f"republish opened a duplicate MR: {mrs}"
    assert mrs[0]["iid"] == mr_iid

    # Phase 3 — the case that broke. Before the create-vs-update fix, this
    # raised 400 "A file with this name already exists", permanently wedging
    # every sync after the first human merge.
    _gl_merge(repo, mr_iid)
    default = _gl(repo, "")["default_branch"]
    assert _gl_file(repo, default, target) == "second"

    publisher.kbforge_publish(_change(branch, "third"), config)
    assert _gl_file(repo, branch, target) == "third"
    mrs = _gl_open_mrs(repo, branch)
    assert len(mrs) == 1, f"expected 1 open MR after re-publish, got {len(mrs)}"
    assert mrs[0]["iid"] != mr_iid


# --------------------------------------------------------------------------
# Accumulation and deletion, across both forges
# --------------------------------------------------------------------------
#
# Both defects this scenario guards live in the *steady state* between runs —
# never in any single run — so the offline suite (which drives each adapter
# through a FakeTransport, one call at a time) cannot see either one. Only a
# real forge, driven across several runs against one never-merged branch, can:
#
#   run 1: publish A and B
#   run 2: touch only B — A must survive (rebuilding the branch from base here
#           is the shipped 0.3.0 data-loss bug)
#   run 3: delete A — A must be gone
#   run 4: touch only B again — A must stay deleted (under the old model this
#           reset the branch to base, where A still exists unmerged)
#
# all four runs sharing exactly one open review request throughout.
#
# GitHub and GitLab run the identical scenario above; only the forge-specific
# plumbing (env vars, publisher class, how to read a file back, how to list
# open review requests) differs, so that plumbing is the only thing that
# varies per forge — captured as data in _ForgeUnderTest below — while the
# scenario itself is written once and parametrized over both.


@dataclass(frozen=True)
class _ForgeUnderTest:
    label: str
    repo_env: str
    token_env: str
    branch: str
    make_publisher: Callable[[], Any]
    read_file: Callable[[str, str, str], str]
    open_requests: Callable[[str, str], list[dict]]
    list_paths: Callable[[str, str], set[str]]
    body_key: str  # what the forge calls a review request's description
    host: str
    number_key: str
    merge: Callable[[str, int], None]


_FORGES = [
    _ForgeUnderTest(
        label="github",
        repo_env="KBFORGE_LIVE_GITHUB_REPO",
        token_env="GITHUB_TOKEN",
        branch=f"sync/accum-gh-{RUN_ID}",
        make_publisher=GitHubPublisher,
        read_file=_gh_file,
        open_requests=_gh_open_prs,
        list_paths=_gh_tree,
        body_key="body",
        host="github.com",
        number_key="number",
        merge=_gh_merge,
    ),
    _ForgeUnderTest(
        label="gitlab",
        repo_env="KBFORGE_LIVE_GITLAB_REPO",
        token_env="GITLAB_TOKEN",
        branch=f"sync/accum-{RUN_ID}",
        make_publisher=GitLabPublisher,
        read_file=_gl_file,
        open_requests=_gl_open_mrs,
        list_paths=_gl_tree,
        body_key="description",
        host="gitlab.com",
        number_key="iid",
        merge=_gl_merge,
    ),
]


@pytest.mark.live
@pytest.mark.parametrize("forge", _FORGES, ids=lambda f: f.label)
def test_accumulates_across_runs_and_deletes_without_resurrection(
    forge: _ForgeUnderTest,
) -> None:
    repo = _require(forge.repo_env)
    _require(forge.token_env)
    branch = forge.branch
    base_path = f"live/{RUN_ID}-accum-{forge.label}"
    config = {"repo": repo, "base_path": base_path, "branch": branch}
    publisher = forge.make_publisher()
    alpha, beta = "concepts/alpha.md", "concepts/beta.md"

    # Run 1 — two concepts.
    publisher.kbforge_publish(_change_files(branch, {alpha: "A1", beta: "B1"}), config)
    assert forge.read_file(repo, branch, f"{base_path}/{alpha}") == "A1"

    # Run 2 — touch only beta, do not merge. Alpha must survive: rebuilding the
    # branch from base here is the 0.3.0 data-loss bug.
    publisher.kbforge_publish(_change_files(branch, {beta: "B2"}), config)
    assert forge.read_file(repo, branch, f"{base_path}/{alpha}") == "A1", (
        "alpha was rebuilt away"
    )
    assert forge.read_file(repo, branch, f"{base_path}/{beta}") == "B2"

    # Run 3 — delete alpha. Asserted by *listing* the branch, not by failing to
    # read the file: `pytest.raises(AssertionError)` around a read cannot tell
    # "the file is gone" from "the CLI errored", since _cli raises
    # AssertionError on any non-zero exit — an expired token or a transient 5xx
    # would satisfy it. A listing that succeeds and does not contain the path is
    # a positive observation; a CLI failure makes it raise instead.
    publisher.kbforge_publish(
        _change_files(branch, {beta: "B3"}, removed=[alpha]), config
    )
    paths = forge.list_paths(repo, branch)
    assert f"{base_path}/{beta}" in paths, "listing did not see the branch's own files"
    assert f"{base_path}/{alpha}" not in paths, "alpha was not deleted"

    # The description covers the whole branch relative to its base (#43): alpha
    # was added and removed inside this one request, so it is not in the diff
    # and must not be claimed either way.
    open_reqs = forge.open_requests(repo, branch)
    assert len(open_reqs) == 1, f"expected one review request, got {len(open_reqs)}"
    body = open_reqs[0][forge.body_key] or ""
    assert beta in body, f"review body lost an earlier run's concept: {body!r}"
    assert alpha not in body, f"review body claims a path not in the diff: {body!r}"

    # Run 4 — an unrelated change must not resurrect alpha. Under the 0.3.0
    # model this reset the branch to base, where alpha still exists unmerged.
    publisher.kbforge_publish(_change_files(branch, {beta: "B4"}), config)
    paths = forge.list_paths(repo, branch)
    assert f"{base_path}/{alpha}" not in paths, "alpha was resurrected"
    assert forge.read_file(repo, branch, f"{base_path}/{beta}") == "B4"

    open_reqs = forge.open_requests(repo, branch)
    assert len(open_reqs) == 1, (
        f"four runs must share one review request, got {len(open_reqs)}"
    )


@pytest.mark.live
def test_grounding_drift_republishes_into_the_same_request(tmp_path):
    """A drift-triggered run against a real forge.

    Every other live pipeline run is *source*-triggered: the fetch carries a
    changed document. A drift run is structurally different — `changed_docs`
    comes from the mirror, not the fetch, and the run publishes a concept the
    connector did not return this cycle. That puts open-request detection and
    branch accumulation in a state nothing has exercised against a forge, which
    is the composition the 0.3.0 data-loss bug lived in.

    The drift is observable in the shipped bytes without trusting the
    synthesizer's prose: `sources` carries each anchor's `content_hash`, so when
    the grounding document changes in the other system, the owning concept's own
    file must come back with a different hash for that entry. Same file, same
    branch, same review request — new provenance.

    Two systems, ONE mirror and ONE state directory, which is the layout §7.1
    requires. Each system publishes to its own branch, as it would in a real
    deployment.
    """
    from kbforge.grounding import GroundingConfig
    from kbforge.models import ConnectorInfo, Cursor, FetchResult
    from kbforge.pipeline import NoOp, Published
    from kbforge.pipeline import run as pipeline_run
    from kbforge.synthesize import assemble

    repo = _require("KBFORGE_LIVE_GITHUB_REPO")
    _require("GITHUB_TOKEN")

    class _Grounding:
        """A grounding synthesizer with no model behind it: the seam under test
        is pipeline→publisher, and prose from an LLM would make the shipped
        bytes non-deterministic for no gain."""

        grounds = True

        def synthesize(
            self, changed_docs, changeset, existing_paths=frozenset(), grounding=None
        ):
            items = [(d, d.title, d.title, d.text) for d in changed_docs]
            return assemble(items, changeset, existing_paths, grounding=grounding)

    class _Conn:
        def __init__(self, name, docs):
            self._name, self._docs = name, docs

        def kbforge_connector_info(self):
            return ConnectorInfo(name=self._name, version="0.1.0", source_system="l")

        def kbforge_validate_config(self, config):
            return []

        def kbforge_fetch(self, config, cursor):
            return FetchResult(records=[], cursor=Cursor(connector=self._name))

        def kbforge_normalize(self, records):
            return list(self._docs)

    def _doc(system, native_id, title, text):
        return CanonicalDocument(
            anchor=ResourceAnchor(
                system=system,
                native_id=native_id,
                retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
                content_hash=content_hash(
                    CanonicalDocument(
                        anchor=ResourceAnchor(
                            system=system,
                            native_id=native_id,
                            retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
                            content_hash="",
                        ),
                        doc_id=f"{system}:{native_id}",
                        title=title,
                        text=text,
                    )
                ),
            ),
            doc_id=f"{system}:{native_id}",
            title=title,
            text=text,
        )

    base_path = f"live/{RUN_ID}-drift"
    branch_a = f"live-drift-a/{RUN_ID}"
    branch_b = f"live-drift-b/{RUN_ID}"
    cfg = GroundingConfig(grounding={"wiki:checkout": ["tickets:SVC0042"]})
    page = _doc("wiki", "checkout", "Checkout", "Checkout accepts a cart.")

    def _run(connector, branch):
        return pipeline_run(
            connector,
            GitHubPublisher(),
            config={"system": connector.kbforge_connector_info().name},
            mirror=str(tmp_path / "mirror"),
            state_dir=str(tmp_path / "state"),
            publish_config={"repo": repo, "base_path": base_path, "branch": branch},
            synthesizer=_Grounding(),
            grounding_config=cfg,
        )

    def _ticket(text):
        return _Conn("tickets", [_doc("tickets", "SVC0042", "Timeouts", text)])

    checkout = f"{base_path}/concepts/wiki/checkout/overview.md"

    def _hashes_in(rendered):
        front = yaml.safe_load(rendered.split("---")[1])
        return {s["resource"]: s["content_hash"] for s in front["sources"]}

    # The grounding target syncs first, into the shared mirror, on its own branch.
    assert isinstance(_run(_ticket("Times out at 30s."), branch_b), Published)

    # System A publishes a concept grounded in it.
    first = _run(_Conn("wiki", [page]), branch_a)
    assert isinstance(first, Published), f"run 1 did not publish: {first}"
    prs = _gh_open_prs(repo, branch_a)
    assert len(prs) == 1, f"expected one review request, got {len(prs)}"
    pr_number = prs[0]["number"]
    before = _hashes_in(_gh_file(repo, branch_a, checkout))
    assert set(before) == {"wiki:checkout", "tickets:SVC0042"}, before

    # Nothing moved anywhere: still a no-op, even with the scan armed.
    assert isinstance(_run(_Conn("wiki", [page]), branch_a), NoOp)
    assert len(_gh_open_prs(repo, branch_a)) == 1, "a no-op run opened another request"

    # The grounding document changes in ITS system, on ITS branch.
    assert isinstance(
        _run(_ticket("Times out at 30s; gateway raised to 60s."), branch_b), Published
    )

    # System A's source has not changed. Drift alone must republish it.
    drifted_run = _run(_Conn("wiki", [page]), branch_a)
    assert isinstance(drifted_run, Published), f"drift did not publish: {drifted_run}"

    prs = _gh_open_prs(repo, branch_a)
    assert len(prs) == 1, f"drift opened a second review request: {len(prs)}"
    assert prs[0]["number"] == pr_number, "drift replaced the review request"

    after = _hashes_in(_gh_file(repo, branch_a, checkout))
    assert after["wiki:checkout"] == before["wiki:checkout"], (
        "the owning document did not change; its hash must not either"
    )
    assert after["tickets:SVC0042"] != before["tickets:SVC0042"], (
        "the re-synthesized concept reached the forge still citing the OLD "
        "grounding hash — the drift rebuild did not carry new provenance"
    )
    assert checkout in _gh_tree(repo, branch_a)

    # And it settles: the fourth run has nothing left to do.
    assert isinstance(_run(_Conn("wiki", [page]), branch_a), NoOp)
    assert len(_gh_open_prs(repo, branch_a)) == 1


@pytest.mark.live
def test_gitlab_chunks_wait_for_merge_and_redo_reproposes(tmp_path):
    """The whole chunk loop against a real forge: chunk 1 opens a request, the
    next run waits, merging releases chunk 2, closing plus redo re-proposes it."""
    from kbforge.chunking import ChunkingConfig
    from kbforge.connectors.local_files import LocalFilesConnector
    from kbforge.pipeline import Published, Waiting, redo, run

    repo = _require("KBFORGE_LIVE_GITLAB_REPO")
    _require("GITLAB_TOKEN")
    branch = f"sync/live-{RUN_ID}-chunks"
    base_path = f"live/{RUN_ID}-chunks"
    src = tmp_path / "src"
    src.mkdir()
    for n in ["a", "b", "c", "d"]:
        (src / f"{n}.md").write_text(
            f"---\ntype: application\ntitle: {n}\n---\n{n}.\n", "utf-8"
        )
    common: dict[str, Any] = dict(
        config={"path": str(src)},
        mirror=str(tmp_path / "mirror"),
        state_dir=str(tmp_path / "state"),
        publish_config={"repo": repo, "base_path": base_path, "branch": branch},
    )
    connector, publisher = LocalFilesConnector(), GitLabPublisher()
    chunking = ChunkingConfig(max_concepts=2)

    def concept_files() -> set[str]:
        prefix = f"{base_path}/concepts/"
        return {p for p in _gl_tree(repo, branch) if p.startswith(prefix)}

    assert isinstance(run(connector, publisher, chunking=chunking, **common), Published)
    assert len(concept_files()) == 2
    [mr] = _gl_open_mrs(repo, branch)

    waiting = run(connector, publisher, chunking=chunking, **common)
    assert isinstance(waiting, Waiting), f"expected Waiting, got {waiting!r}"
    assert waiting.request == str(mr["iid"])

    _gl_merge(repo, mr["iid"])
    assert isinstance(run(connector, publisher, chunking=chunking, **common), Published)
    [mr2] = _gl_open_mrs(repo, branch)
    chunk2 = concept_files()

    project = quote(repo, safe="")
    _cli(
        "glab",
        "api",
        "-X",
        "PUT",
        f"projects/{project}/merge_requests/{mr2['iid']}",
        "-f",
        "state_event=close",
    )
    redo(connector, publisher, **common)
    assert isinstance(run(connector, publisher, chunking=chunking, **common), Published)
    [mr3] = _gl_open_mrs(repo, branch)
    assert mr3["iid"] != mr2["iid"], "redo must open a fresh request"
    assert concept_files() == chunk2, "the redone chunk must carry the same concepts"


@pytest.mark.live
@pytest.mark.parametrize("forge", _FORGES, ids=lambda f: f.label)
def test_a_bundle_at_the_old_paths_is_refused_migrated_and_carried_on(
    forge: _ForgeUnderTest, tmp_path, monkeypatch, capsys
) -> None:
    """The 0.18.0 upgrade against a real forge: a bundle published at the old
    paths, the refusal, `migrate-paths` on a real clone, and the next change."""
    from kbforge import grounding, links, llm_synthesizer, pipeline, synthesize
    from kbforge.__main__ import main
    from kbforge.connectors.local_files import LocalFilesConnector
    from kbforge.layout import legacy_concept_path
    from kbforge.links import LinksConfig
    from kbforge.pipeline import Aborted, NoOp, Published, run

    repo = _require(forge.repo_env)
    _require(forge.token_env)
    base_path = f"live/{RUN_ID}-paths-{forge.label}"
    for system, body in (("a", "One."), ("b", "Two.")):
        (tmp_path / system).mkdir()
        (tmp_path / system / "readme.md").write_text(
            f"---\ntitle: {system}\n---\n{body}\n", "utf-8"
        )
    (tmp_path / "b" / "two.md").write_text(
        "---\ntitle: two\n---\nLinks across.\n", "utf-8"
    )
    (tmp_path / "a" / "readme.md").rename(tmp_path / "a" / "one.md")

    across = LinksConfig.model_validate({"links": {"b:two.md": ["a:one.md"]}})

    def sync(system: str):
        return run(
            LocalFilesConnector(),
            forge.make_publisher(),
            config={"path": str(tmp_path / system), "system": system},
            mirror=str(tmp_path / "mirror"),
            state_dir=str(tmp_path / "state"),
            publish_config={
                "repo": repo,
                "base_path": base_path,
                "branch": f"sync/{RUN_ID}-paths-{forge.label}-{system}",
            },
            links_config=across,
        )

    def merge(branch: str) -> None:
        [request] = forge.open_requests(repo, branch)
        forge.merge(repo, request[forge.number_key])

    def publish_and_merge(system: str) -> None:
        result = sync(system)
        assert isinstance(result, Published), result
        assert result.notes == []
        merge(f"sync/{RUN_ID}-paths-{forge.label}-{system}")

    def bundle() -> set[str]:
        prefix = f"{base_path}/"
        paths = forge.list_paths(repo, "main")
        return {p.removeprefix(prefix) for p in paths if p.startswith(prefix)}

    with monkeypatch.context() as old_layout:
        for module in (synthesize, pipeline, links, grounding, llm_synthesizer):
            old_layout.setattr(module, "concept_path", legacy_concept_path)
        publish_and_merge("a")
        publish_and_merge("b")
    assert bundle() == {
        "concepts/one/overview.md",
        "concepts/readme/overview.md",
        "concepts/two/overview.md",
    }

    # Unchanged is still a no-op; a change is refused.
    assert isinstance(sync("a"), NoOp)
    (tmp_path / "a" / "one.md").write_text("---\ntitle: a\n---\nEdited.\n", "utf-8")
    refused = sync("a")
    assert isinstance(refused, Aborted), refused
    assert [f.law for f in refused.failures] == ["old-bundle-paths"]

    # The token stays in the environment: out of argv, the clone's config and
    # any credential store the machine has.
    helper = f'!f() {{ echo username=oauth2; echo "password=${forge.token_env}"; }}; f'
    git = ("git", "-c", "credential.helper=", "-c", f"credential.helper={helper}")
    clone = str(tmp_path / "clone")
    url = f"https://{forge.host}/{repo}.git"
    _cli(*git, "clone", "-q", "--depth", "1", url, clone)
    assert main(["migrate-paths", "--bundle", f"{clone}/{base_path}"]) == 0
    assert "Moved 3 concepts" in capsys.readouterr().out
    branch = f"migrate/{RUN_ID}-{forge.label}"
    me = ("-c", "user.name=kbforge live test", "-c", "user.email=live@example.invalid")
    _cli("git", "-C", clone, "checkout", "-q", "-b", branch)
    _cli("git", "-C", clone, "add", "-A")
    _cli("git", "-C", clone, *me, "commit", "-qm", "Move to system-qualified paths")
    _cli(*git, "-C", clone, "push", "-q", "origin", branch)
    title = "Move to system-qualified paths"
    if forge.label == "github":
        _cli(
            "gh",
            "api",
            f"repos/{repo}/pulls",
            "-f",
            f"title={title}",
            "-f",
            f"head={branch}",
            "-f",
            "base=main",
        )
    else:
        _cli(
            "glab",
            "api",
            "-X",
            "POST",
            f"projects/{quote(repo, safe='')}/merge_requests",
            "-f",
            f"title={title}",
            "-f",
            f"source_branch={branch}",
            "-f",
            "target_branch=main",
        )
    merge(branch)

    # The same change now publishes, at the new path, beside nothing old.
    publish_and_merge("a")
    assert bundle() == {
        "concepts/a/one/overview.md",
        "concepts/b/readme/overview.md",
        "concepts/b/two/overview.md",
    }
    two = forge.read_file(repo, "main", f"{base_path}/concepts/b/two/overview.md")
    assert "- concepts/a/one/overview.md" in two
    assert "](/concepts/a/one/overview.md)" in two
    assert "Edited." in forge.read_file(
        repo, "main", f"{base_path}/concepts/a/one/overview.md"
    )
    assert isinstance(sync("a"), NoOp) and isinstance(sync("b"), NoOp)
