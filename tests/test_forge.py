import pytest

from kbforge.models import ChangeSummary, ProposedChange
from kbforge.publishers.forge import (
    ForgeConfig,
    OpenPR,
    PathError,
    build_config,
    open_request,
    publish_to_forge,
    published_paths,
    safe_join,
)
from kbforge.publishers.summary import parse_summary_md, summary_md

DEFAULTS = {"api_base": "https://api.example", "token_env": "EXAMPLE_TOKEN"}


class FakeForgeClient:
    """Records calls so the orchestration can be asserted without a network."""

    def __init__(
        self,
        open_pr: str | None = None,
        default: str = "main",
        body: str = "",
        trees: dict[str, set[str]] | None = None,
    ) -> None:
        self._trees = trees or {}
        self.calls: list[tuple] = []
        self._open_pr = None if open_pr is None else OpenPR(open_pr, body)
        self._default = default

    def default_branch(self) -> str:
        self.calls.append(("default_branch",))
        return self._default

    def put_files(self, branch, base, files, removed, message) -> None:
        self.calls.append(("put_files", branch, base, files, removed, message))

    def find_open_pr(self, branch):
        self.calls.append(("find_open_pr", branch))
        return self._open_pr

    def list_paths(self, ref):
        self.calls.append(("list_paths", ref))
        return set(self._trees[ref])

    def create_pr(self, branch, base, title, body):
        self.calls.append(("create_pr", branch, base, title, body))
        return "https://forge.example/pr/1"

    def update_pr(self, pr_id, title, body):
        self.calls.append(("update_pr", pr_id, title, body))
        return "https://forge.example/pr/7"


def _change():
    return ProposedChange(
        branch_hint="sync/local-files",
        files={"concepts/x/overview.md": "# X\n"},
        summary=ChangeSummary(claims_added=["concepts/x/overview.md"]),
    )


def _cfg(**over) -> ForgeConfig:
    return ForgeConfig(repo="acme/kb", **{**DEFAULTS, **over})


# --- safe_join -------------------------------------------------------------


def test_safe_join_without_base_path_returns_rel():
    assert safe_join("", "concepts/x/overview.md") == "concepts/x/overview.md"


def test_safe_join_prefixes_base_path():
    assert safe_join("knowledge", "concepts/x.md") == "knowledge/concepts/x.md"


def test_safe_join_normalizes_redundant_separators():
    assert safe_join("knowledge/", "concepts//x.md") == "knowledge/concepts/x.md"


@pytest.mark.parametrize(
    "base_path, rel",
    [
        ("", "../../.github/workflows/deploy.yml"),
        ("..", "x.md"),
        ("/etc", "passwd"),
        ("", "/etc/passwd"),
        ("knowledge", "../../../x.md"),
    ],
)
def test_safe_join_rejects_traversal_and_absolute_paths(base_path, rel):
    with pytest.raises(PathError):
        safe_join(base_path, rel)


def test_safe_join_rejects_empty_rel():
    with pytest.raises(PathError):
        safe_join("knowledge", "")


# --- ForgeConfig -----------------------------------------------------------


def test_validate_config_accepts_a_good_config(monkeypatch):
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    assert _cfg().validate_config() == []


def test_validate_config_accepts_nested_gitlab_subgroups(monkeypatch):
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    cfg = ForgeConfig(repo="group/subgroup/project", **DEFAULTS)
    assert cfg.validate_config() == []


def test_validate_config_reports_missing_repo(monkeypatch):
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    problems = ForgeConfig(repo="", **DEFAULTS).validate_config()
    assert any("repo" in p for p in problems)


def test_validate_config_reports_malformed_repo(monkeypatch):
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    problems = ForgeConfig(repo="justname", **DEFAULTS).validate_config()
    assert any("owner/name" in p for p in problems)


def test_validate_config_rejects_a_traversing_repo(monkeypatch):
    """Every segment of 'acme/../../x' is non-empty, so the owner/name shape
    check alone accepts it."""
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    problems = ForgeConfig(repo="acme/../../x", **DEFAULTS).validate_config()
    assert any(".." in p for p in problems)


def test_validate_config_rejects_a_bare_dot_segment(monkeypatch):
    """'acme/./kb' normalizes to the same repo as 'acme/kb' — nothing escapes —
    but '..' is already rejected by segment, and a bare '.' segment is never a
    meaningful repo path either, so it should be rejected the same way rather
    than quietly accepted."""
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    problems = ForgeConfig(repo="acme/./kb", **DEFAULTS).validate_config()
    assert problems != []


@pytest.mark.parametrize(
    "repo",
    ["acme/kb?x=1", "acme/kb#frag", "acme/../x", "acme/k b", "acme/kb%2F"],
)
def test_validate_config_rejects_repos_with_illegal_characters(monkeypatch, repo):
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    assert ForgeConfig(repo=repo, **DEFAULTS).validate_config() != []


@pytest.mark.parametrize(
    "repo", ["acme/kb", "group/subgroup/project", "acme-co/kb.docs_v2"]
)
def test_validate_config_still_accepts_ordinary_repos(monkeypatch, repo):
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    assert ForgeConfig(repo=repo, **DEFAULTS).validate_config() == []


def test_validate_config_reports_unset_token_env(monkeypatch):
    monkeypatch.delenv("EXAMPLE_TOKEN", raising=False)
    problems = _cfg().validate_config()
    assert any("EXAMPLE_TOKEN" in p for p in problems)


def test_validate_config_reports_traversing_base_path(monkeypatch):
    monkeypatch.setenv("EXAMPLE_TOKEN", "t")
    problems = _cfg(base_path="../outside").validate_config()
    assert any("base_path" in p for p in problems)


def test_token_reads_the_named_env_var(monkeypatch):
    monkeypatch.setenv("EXAMPLE_TOKEN", "s3cret")
    assert _cfg().token() == "s3cret"


def test_build_config_applies_defaults_then_overrides():
    cfg = build_config({"repo": "acme/kb", "api_base": "https://ghe.acme"}, DEFAULTS)
    assert cfg.repo == "acme/kb"
    assert cfg.api_base == "https://ghe.acme"
    assert cfg.token_env == "EXAMPLE_TOKEN"


def test_build_config_rejects_unknown_keys():
    with pytest.raises(ValueError) as exc:
        build_config({"repo": "acme/kb", "reviewers": ["a"]}, DEFAULTS)
    assert "reviewers" in str(exc.value)


# --- publish_to_forge ------------------------------------------------------


def test_publish_creates_a_pr_when_none_is_open():
    client = FakeForgeClient(open_pr=None)
    url = publish_to_forge(client, _change(), _cfg(base="main"))

    assert url == "https://forge.example/pr/1"
    names = [c[0] for c in client.calls]
    assert names == ["find_open_pr", "put_files", "create_pr"]


def test_publish_updates_the_open_pr_when_one_exists():
    client = FakeForgeClient(open_pr="7")
    url = publish_to_forge(client, _change(), _cfg(base="main"))

    assert url == "https://forge.example/pr/7"
    names = [c[0] for c in client.calls]
    assert names == ["find_open_pr", "put_files", "update_pr"]
    assert client.calls[-1][1] == "7"


def test_appending_keeps_earlier_runs_in_the_description():
    """#43: the description accounts for the whole accumulated diff, not just
    the last run -- PR #90 lost run 1's Added list when run 3 appended."""
    earlier = summary_md(
        ChangeSummary(
            claims_added=["concepts/a/overview.md", "concepts/x/overview.md"],
            grounding_notes=["concepts/x/overview.md: link to z was dropped"],
        )
    )
    client = FakeForgeClient(open_pr="7", body=earlier)
    change = ProposedChange(
        branch_hint="sync/local-files",
        files={"concepts/x/overview.md": "# X\n"},
        summary=ChangeSummary(
            grounding_notes=["concepts/x/overview.md: re-synthesized, links changed"]
        ),
    )
    publish_to_forge(client, change, _cfg(base="main"))

    body = client.calls[-1][3]
    assert parse_summary_md(body) == ChangeSummary(
        claims_added=["concepts/a/overview.md", "concepts/x/overview.md"],
        grounding_notes=["concepts/x/overview.md: re-synthesized, links changed"],
    )


def test_a_new_request_gets_only_this_runs_summary():
    client = FakeForgeClient(open_pr=None)
    publish_to_forge(client, _change(), _cfg(base="main"))
    assert client.calls[-1][4] == summary_md(_change().summary)


def test_publish_resolves_default_branch_when_base_is_unset():
    client = FakeForgeClient(default="trunk")
    publish_to_forge(client, _change(), _cfg())

    assert ("default_branch",) in client.calls
    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[2] == "trunk"


def test_publish_uses_branch_hint_when_branch_is_unset():
    client = FakeForgeClient()
    publish_to_forge(client, _change(), _cfg(base="main"))

    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[1] == "sync/local-files"


def test_publish_prefers_configured_branch_over_hint():
    client = FakeForgeClient()
    publish_to_forge(client, _change(), _cfg(base="main", branch="kb/sync"))

    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[1] == "kb/sync"


def test_publish_prefixes_files_with_base_path():
    client = FakeForgeClient()
    publish_to_forge(client, _change(), _cfg(base="main", base_path="knowledge"))

    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[3] == {"knowledge/concepts/x/overview.md": "# X\n"}


def test_publish_sends_the_summary_as_the_pr_body():
    client = FakeForgeClient(open_pr=None)
    publish_to_forge(client, _change(), _cfg(base="main"))

    create = next(c for c in client.calls if c[0] == "create_pr")
    assert create[4].startswith("# Proposed change")
    assert "concepts/x/overview.md" in create[4]


def test_publish_uses_the_title_as_the_commit_message():
    client = FakeForgeClient()
    publish_to_forge(client, _change(), _cfg(base="main", title="kbforge: sync"))

    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[5] == "kbforge: sync"


def test_publish_rejects_a_traversing_file_key():
    client = FakeForgeClient()
    change = ProposedChange(
        branch_hint="sync/x",
        files={"../../.github/workflows/deploy.yml": "evil"},
    )
    with pytest.raises(PathError):
        publish_to_forge(client, change, _cfg(base="main"))
    assert client.calls == []  # nothing reached the forge


def test_publish_rejects_a_traversing_file_key_before_resolving_default_branch():
    """cfg.base unset means "resolve the default branch", which is a live
    forge API call. File-path validation must happen before that call, not
    after, or a traversing key reaches the network before being rejected."""
    client = FakeForgeClient()
    change = ProposedChange(
        branch_hint="sync/x",
        files={"../../.github/workflows/deploy.yml": "evil"},
    )
    with pytest.raises(PathError):
        publish_to_forge(client, change, _cfg())
    assert client.calls == []  # not even default_branch() was called


def test_forge_client_protocol_has_no_merge_method():
    from kbforge.publishers import forge

    assert not hasattr(forge.ForgeClient, "merge")
    assert not any("merge" in name for name in dir(forge.ForgeClient))


def test_an_open_review_request_makes_the_branch_build_on_itself():
    """The 0.3.0 data-loss bug: resetting to base rebuilt away anything an
    earlier run put on a branch whose review request had not merged."""
    client = FakeForgeClient(open_pr="7")
    change = ProposedChange(branch_hint="sync/x", files={"a.md": "A"})

    publish_to_forge(client, change, _cfg())

    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[2] == "sync/x", "base must be the branch when a review request is open"
    assert client.calls[0][0] == "find_open_pr", "must be asked before put_files"
    assert ("default_branch",) not in client.calls, (
        "an open review request resolves base from the branch itself; "
        "default_branch() must never be reached on this path"
    )


def test_no_open_review_request_rebuilds_from_the_default_branch():
    client = FakeForgeClient(open_pr=None, default="main")
    change = ProposedChange(branch_hint="sync/x", files={"a.md": "A"})

    publish_to_forge(client, change, _cfg())

    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[2] == "main"


def test_a_new_review_request_targets_the_default_branch_not_the_sync_branch():
    client = FakeForgeClient(open_pr=None, default="main")
    change = ProposedChange(branch_hint="sync/x", files={"a.md": "A"})

    publish_to_forge(client, change, _cfg())

    create = next(c for c in client.calls if c[0] == "create_pr")
    assert create[2] == "main"


def test_removed_paths_are_prefixed_and_path_checked_like_files():
    client = FakeForgeClient(open_pr=None)
    change = ProposedChange(
        branch_hint="sync/x", files={"a.md": "A"}, files_removed=["old.md"]
    )

    publish_to_forge(client, change, _cfg(base_path="kb"))

    put = next(c for c in client.calls if c[0] == "put_files")
    assert put[4] == ["kb/old.md"]


def test_a_traversing_removal_path_is_rejected_before_any_network_call():
    client = FakeForgeClient(open_pr=None)
    change = ProposedChange(
        branch_hint="sync/x", files={}, files_removed=["../../.github/workflows/x.yml"]
    )

    with pytest.raises(PathError):
        publish_to_forge(client, change, _cfg())

    assert client.calls == [], "no call may be made before paths are validated"


# --- open_request ----------------------------------------------------------


def test_open_request_asks_about_the_hinted_branch():
    client = FakeForgeClient(open_pr="7")
    assert open_request(client, "sync/sys", _cfg()) == "7"
    assert client.calls == [("find_open_pr", "sync/sys")]


def test_open_request_prefers_the_configured_branch_like_publish_does():
    client = FakeForgeClient()
    assert open_request(client, "sync/sys", _cfg(branch="kb/sync")) is None
    assert client.calls == [("find_open_pr", "kb/sync")]


# --- published_paths -------------------------------------------------------


def test_published_paths_are_the_target_branchs_bundle_relative():
    client = FakeForgeClient(
        trees={
            "main": {
                "knowledge/concepts/x/overview.md",
                "knowledge-old/concepts/y/overview.md",
                "README.md",
            }
        }
    )
    cfg = _cfg(base="main", base_path="knowledge/")
    assert published_paths(client, "sync/a", cfg) == {"concepts/x/overview.md"}


def test_an_open_request_adds_its_branchs_paths():
    """What the open request adds is about to be published beside the rest."""
    client = FakeForgeClient(
        open_pr="7", trees={"main": {"a.md"}, "sync/a": {"a.md", "b.md"}}
    )
    assert published_paths(client, "sync/a", _cfg(base="main")) == {"a.md", "b.md"}


def test_a_closed_request_adds_nothing():
    client = FakeForgeClient(trees={"main": {"a.md"}})
    assert published_paths(client, "sync/a", _cfg(base="main")) == {"a.md"}
    assert ("list_paths", "sync/a") not in client.calls


def test_a_configured_branch_wins_over_the_hint_for_published_paths():
    client = FakeForgeClient(open_pr="7", trees={"main": set(), "kb/sync": {"b.md"}})
    cfg = _cfg(base="main", branch="kb/sync")
    assert published_paths(client, "sync/a", cfg) == {"b.md"}


def test_an_unset_base_lists_the_default_branch():
    client = FakeForgeClient(default="trunk", trees={"trunk": {"a.md"}})
    assert published_paths(client, "sync/a", _cfg()) == {"a.md"}
