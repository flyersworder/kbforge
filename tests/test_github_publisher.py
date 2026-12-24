import pytest

from kbforge.publishers import github as github_module
from kbforge.publishers._http import ForgeError, TreeListingTruncatedError
from kbforge.publishers.forge import ForgeConfig
from kbforge.publishers.github import DEFAULTS, GitHubClient, GitHubPublisher


class FakeTransport:
    """Returns a canned response per (method, url-suffix); records every call."""

    def __init__(self, routes: dict, errors: dict | None = None) -> None:
        self.routes = routes
        self.errors = errors or {}
        self.calls: list[dict] = []

    def __call__(self, method, url, *, headers, payload=None):
        self.calls.append(
            {"method": method, "url": url, "headers": headers, "payload": payload}
        )
        key = (method, url)
        if key in self.errors:
            raise self.errors[key]
        for (m, suffix), response in self.routes.items():
            if m == method and url.endswith(suffix):
                return response
        raise AssertionError(f"unexpected call: {method} {url}")


API = "https://api.github.com"


def _cfg(**over) -> ForgeConfig:
    return ForgeConfig(repo="acme/kb", **{**DEFAULTS, **over})


def _client(routes, errors=None, **over):
    transport = FakeTransport(routes, errors)
    return GitHubClient(_cfg(**over), transport=transport), transport


def test_default_branch_reads_the_repo(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client({("GET", "/repos/acme/kb"): {"default_branch": "main"}})

    assert client.default_branch() == "main"
    assert transport.calls[0]["url"] == f"{API}/repos/acme/kb"


def test_requests_carry_bearer_auth_and_api_version(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "s3cret")
    client, transport = _client({("GET", "/repos/acme/kb"): {"default_branch": "main"}})
    client.default_branch()

    headers = transport.calls[0]["headers"]
    assert headers["Authorization"] == "Bearer s3cret"
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"


def test_api_base_override_targets_github_enterprise(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {("GET", "/repos/acme/kb"): {"default_branch": "main"}},
        api_base="https://ghe.acme/api/v3",
    )
    client.default_branch()

    assert transport.calls[0]["url"] == "https://ghe.acme/api/v3/repos/acme/kb"


def test_put_files_walks_tree_commit_ref(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/main"): {
            "sha": "base-sha",
            "commit": {"tree": {"sha": "base-tree"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "new-tree"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "new-commit"},
        ("PATCH", "/repos/acme/kb/git/refs/heads/sync/local-files"): {"ref": "ok"},
    }
    client, transport = _client(routes)

    client.put_files("sync/local-files", "main", {"a.md": "A\n"}, [], "msg")

    assert [c["method"] for c in transport.calls] == ["GET", "POST", "POST", "PATCH"]

    tree = transport.calls[1]["payload"]
    assert tree["base_tree"] == "base-tree"
    assert tree["tree"] == [
        {"path": "a.md", "mode": "100644", "type": "blob", "content": "A\n"}
    ]

    commit = transport.calls[2]["payload"]
    assert commit == {"message": "msg", "tree": "new-tree", "parents": ["base-sha"]}

    ref = transport.calls[3]["payload"]
    assert ref == {"sha": "new-commit", "force": True}


def test_put_files_sorts_entries_for_determinism(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/main"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
        ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
    }
    client, transport = _client(routes)

    client.put_files("b", "main", {"z.md": "Z", "a.md": "A"}, [], "msg")

    paths = [e["path"] for e in transport.calls[1]["payload"]["tree"]]
    assert paths == ["a.md", "z.md"]


def test_put_files_creates_the_ref_when_patch_reports_it_missing(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/main"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
        ("POST", "/repos/acme/kb/git/refs"): {"ref": "created"},
    }
    errors = {
        ("PATCH", f"{API}/repos/acme/kb/git/refs/heads/b"): ForgeError(
            422, "u", "Reference does not exist"
        )
    }
    client, transport = _client(routes, errors)

    client.put_files("b", "main", {"a.md": "A"}, [], "msg")

    assert transport.calls[-1]["method"] == "POST"
    assert transport.calls[-1]["url"].endswith("/git/refs")
    assert transport.calls[-1]["payload"] == {"ref": "refs/heads/b", "sha": "nc"}


def test_put_files_reraises_unexpected_ref_errors(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/main"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
    }
    errors = {
        ("PATCH", f"{API}/repos/acme/kb/git/refs/heads/b"): ForgeError(
            403, "u", "protected branch"
        )
    }
    client, _ = _client(routes, errors)

    with pytest.raises(ForgeError) as exc:
        client.put_files("b", "main", {"a.md": "A"}, [], "msg")
    assert exc.value.status == 403


def test_put_files_keeps_a_slashed_branch_intact_in_the_ref_path(monkeypatch):
    """A slash is structural in a ref name, so sync/local-files must reach the
    ref path unchanged."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/main"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
        ("PATCH", "/repos/acme/kb/git/refs/heads/sync/local-files"): {},
    }
    client, transport = _client(routes)

    client.put_files("sync/local-files", "main", {"a.md": "A"}, [], "msg")

    assert transport.calls[-1]["url"] == (
        f"{API}/repos/acme/kb/git/refs/heads/sync/local-files"
    )


def test_put_files_encodes_a_traversing_branch_in_the_ref_path(monkeypatch):
    """branch defaults to the connector-supplied branch_hint, so a '..' segment
    must not reach the URL path as '..'. Note quote('..', safe='') is still
    '..' — urllib never escapes a dot — so the segment is escaped by hand."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/main"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
        ("PATCH", "%2E%2E/%2E%2E/evil"): {},
    }
    client, transport = _client(routes)

    client.put_files("../../evil", "main", {"a.md": "A"}, [], "msg")

    url = transport.calls[-1]["url"]
    assert url == f"{API}/repos/acme/kb/git/refs/heads/%2E%2E/%2E%2E/evil"
    assert "/.." not in url


def test_created_ref_payload_carries_the_raw_branch_not_the_encoded_path(
    monkeypatch,
):
    """sync/local-files cannot discriminate here — its _ref_path()-encoded and
    raw forms are byte-identical, so it passes whether the POST body uses the
    encoded or the raw value. A branch with a character quote(safe="") escapes
    (here '+') is required: the PATCH URL must carry the encoded segment while
    the POST body carries the literal, unencoded ref name."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/main"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
        ("POST", "/repos/acme/kb/git/refs"): {"ref": "created"},
    }
    errors = {
        ("PATCH", f"{API}/repos/acme/kb/git/refs/heads/sync/kb%2Bdocs"): ForgeError(
            422, "u", "Reference does not exist"
        )
    }
    client, transport = _client(routes, errors)

    client.put_files("sync/kb+docs", "main", {"a.md": "A"}, [], "msg")

    patch_call, post_call = transport.calls[-2], transport.calls[-1]
    assert patch_call["method"] == "PATCH"
    assert patch_call["url"] == f"{API}/repos/acme/kb/git/refs/heads/sync/kb%2Bdocs"
    assert post_call["method"] == "POST"
    assert post_call["payload"] == {"ref": "refs/heads/sync/kb+docs", "sha": "nc"}


def test_base_ref_is_encoded_without_breaking_slashes(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/repos/acme/kb/commits/release/1.0"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
        ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
    }
    client, transport = _client(routes)

    client.put_files("b", "release/1.0", {"a.md": "A"}, [], "msg")

    assert transport.calls[0]["url"] == f"{API}/repos/acme/kb/commits/release/1.0"


def test_traversing_base_ref_is_encoded(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    routes = {
        ("GET", "/commits/%2E%2E/%2E%2E/etc"): {
            "sha": "s",
            "commit": {"tree": {"sha": "t"}},
        },
        ("POST", "/repos/acme/kb/git/trees"): {"sha": "nt"},
        ("POST", "/repos/acme/kb/git/commits"): {"sha": "nc"},
        ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
    }
    client, transport = _client(routes)

    client.put_files("b", "../../etc", {"a.md": "A"}, [], "msg")

    assert "/.." not in transport.calls[0]["url"]


def test_find_open_pr_returns_stringified_number(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {("GET", "&state=open"): [{"number": 42, "body": "earlier"}]}
    )

    found = client.find_open_pr("sync/local-files")
    assert found is not None and found.id == "42"
    assert found.body == "earlier"  # read back so a later run can merge into it
    assert "head=acme%3Async%2Flocal-files" in transport.calls[0]["url"]
    assert "state=open" in transport.calls[0]["url"]


def test_find_open_pr_reads_a_null_body_as_empty(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, _ = _client({("GET", "&state=open"): [{"number": 1, "body": None}]})
    found = client.find_open_pr("b")
    assert found is not None and found.body == ""


def test_find_open_pr_returns_none_when_empty(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, _ = _client({("GET", "&state=open"): []})
    assert client.find_open_pr("b") is None


def test_create_pr_returns_html_url(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {
            ("POST", "/repos/acme/kb/pulls"): {
                "html_url": "https://github.com/acme/kb/pull/1"
            }
        }
    )

    url = client.create_pr("b", "main", "T", "B")

    assert url == "https://github.com/acme/kb/pull/1"
    assert transport.calls[0]["payload"] == {
        "title": "T",
        "head": "b",
        "base": "main",
        "body": "B",
    }


def test_update_pr_patches_by_number(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {
            ("PATCH", "/repos/acme/kb/pulls/42"): {
                "html_url": "https://github.com/acme/kb/pull/42"
            }
        }
    )

    url = client.update_pr("42", "T", "B")

    assert url == "https://github.com/acme/kb/pull/42"
    assert transport.calls[0]["payload"] == {"title": "T", "body": "B"}


def test_publisher_info_names_it_github():
    info = GitHubPublisher().kbforge_publisher_info()
    assert info.name == "github"
    assert "GitHub" in info.source_system


def test_publisher_validates_config(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    problems = GitHubPublisher().kbforge_validate_publish_config({"repo": "acme/kb"})
    assert any("GITHUB_TOKEN" in p for p in problems)


def test_publisher_validate_accepts_good_config(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert GitHubPublisher().kbforge_validate_publish_config({"repo": "acme/kb"}) == []


def test_publisher_validate_reports_unknown_keys(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    problems = GitHubPublisher().kbforge_validate_publish_config(
        {"repo": "acme/kb", "reviewers": ["a"]}
    )
    assert any("reviewers" in p for p in problems)


def test_publisher_has_no_merge_method():
    assert not hasattr(GitHubPublisher(), "merge")
    assert not hasattr(GitHubClient, "merge")


def test_removed_paths_become_null_sha_tree_entries(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {
            ("GET", "/repos/acme/kb/commits/main"): {
                "sha": "c1",
                "commit": {"tree": {"sha": "t1"}},
            },
            ("GET", "/repos/acme/kb/git/trees/t1?recursive=1"): {
                "tree": [{"type": "blob", "path": "old.md"}],
                "truncated": False,
            },
            ("POST", "/repos/acme/kb/git/trees"): {"sha": "t2"},
            ("POST", "/repos/acme/kb/git/commits"): {"sha": "c2"},
            ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
        }
    )
    client.put_files("b", "main", {}, ["old.md"], "msg")

    tree = next(
        c["payload"]["tree"]
        for c in transport.calls
        if c["method"] == "POST" and c["url"].endswith("/git/trees")
    )
    assert {"path": "old.md", "mode": "100644", "type": "blob", "sha": None} in tree


def test_a_removal_absent_from_base_is_not_sent(monkeypatch):
    """GitHub answers 422 for a path absent from base_tree."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {
            ("GET", "/repos/acme/kb/commits/main"): {
                "sha": "c1",
                "commit": {"tree": {"sha": "t1"}},
            },
            ("GET", "/repos/acme/kb/git/trees/t1?recursive=1"): {
                "tree": [],
                "truncated": False,
            },
            ("POST", "/repos/acme/kb/git/trees"): {"sha": "t2"},
            ("POST", "/repos/acme/kb/git/commits"): {"sha": "c2"},
            ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
        }
    )
    client.put_files("b", "main", {"a.md": "A"}, ["never-there.md"], "msg")

    tree = next(
        c["payload"]["tree"]
        for c in transport.calls
        if c["method"] == "POST" and c["url"].endswith("/git/trees")
    )
    assert all(e["path"] != "never-there.md" for e in tree)


def test_a_truncated_base_tree_listing_raises(monkeypatch):
    """Mirrors gitlab's TreeListingTruncatedError: a partial listing would make
    a real deletion look absent from base and be silently skipped."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, _ = _client(
        {
            ("GET", "/repos/acme/kb/commits/main"): {
                "sha": "c1",
                "commit": {"tree": {"sha": "t1"}},
            },
            ("GET", "/repos/acme/kb/git/trees/t1?recursive=1"): {
                "tree": [],
                "truncated": True,
            },
        }
    )
    with pytest.raises(TreeListingTruncatedError):
        client.put_files("b", "main", {}, ["old.md"], "msg")


def test_files_and_removals_travel_in_one_sorted_tree(monkeypatch):
    """The mixed case: one call carrying both. Writes and deletes share a single
    tree, so a path in both lists or a mis-ordered entry would collide here."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {
            ("GET", "/repos/acme/kb/commits/main"): {
                "sha": "c1",
                "commit": {"tree": {"sha": "t1"}},
            },
            ("GET", "/repos/acme/kb/git/trees/t1?recursive=1"): {
                "tree": _gh_blobs("m.md", "old.md"),
                "truncated": False,
            },
            ("POST", "/repos/acme/kb/git/trees"): {"sha": "t2"},
            ("POST", "/repos/acme/kb/git/commits"): {"sha": "c2"},
            ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
        }
    )

    client.put_files("b", "main", {"z.md": "Z", "a.md": "A"}, ["old.md"], "msg")

    tree = next(
        c["payload"]["tree"]
        for c in transport.calls
        if c["method"] == "POST" and c["url"].endswith("/git/trees")
    )
    # Writes first (sorted), then removals (sorted) — one entry per path.
    assert tree == [
        {"path": "a.md", "mode": "100644", "type": "blob", "content": "A"},
        {"path": "z.md", "mode": "100644", "type": "blob", "content": "Z"},
        {"path": "old.md", "mode": "100644", "type": "blob", "sha": None},
    ]
    assert len({e["path"] for e in tree}) == len(tree), "duplicate path in one tree"


def _gh_blobs(*paths):
    return [{"type": "blob", "path": p} for p in paths]


_EMPTY_ROUTES = {
    ("GET", "/repos/acme/kb/commits/main"): {
        "sha": "c1",
        "commit": {"tree": {"sha": "t1"}},
    },
    ("GET", "/repos/acme/kb/commits/b"): {
        "sha": "c1",
        "commit": {"tree": {"sha": "t1"}},
    },
    ("GET", "/repos/acme/kb/git/trees/t1?recursive=1"): {
        "tree": [],
        "truncated": False,
    },
    ("POST", "/repos/acme/kb/git/commits"): {"sha": "c2"},
    ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
}


def test_nothing_to_commit_onto_the_branch_itself_sends_no_commit(monkeypatch):
    """files={} and every removal already gone from base. Reachable: put_files
    succeeds, update_pr fails on a blip, the mirror never advances, the next run
    re-emits the tombstone for a path the branch no longer has.

    base == branch, so the branch already holds exactly the intended state.
    Observed live: POST /git/trees with tree=[] answers 422 'Invalid tree info',
    so the degenerate payload does not merely look wrong, it fails.
    """
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(_EMPTY_ROUTES)

    client.put_files("b", "b", {}, ["already-gone.md"], "msg")

    assert [c["method"] for c in transport.calls] == ["GET", "GET"], transport.calls
    assert not any(c["url"].endswith("/git/trees") for c in transport.calls)


def test_nothing_to_commit_onto_a_new_branch_still_creates_it(monkeypatch):
    """base != branch, so the commit is also what creates the branch the review
    request will point at. Skipping it entirely would leave no branch, and
    GitHub refuses to open a PR from a branch with no commits ('No commits
    between main and b'). An empty commit — base's own tree, no /git/trees call
    — is what GitHub accepts, and it opens a PR from it."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(_EMPTY_ROUTES)

    client.put_files("b", "main", {}, ["already-gone.md"], "msg")

    assert not any(c["url"].endswith("/git/trees") for c in transport.calls)
    commit = next(c for c in transport.calls if c["url"].endswith("/git/commits"))[
        "payload"
    ]
    assert commit == {"message": "msg", "tree": "t1", "parents": ["c1"]}
    assert transport.calls[-1]["method"] == "PATCH"
    assert transport.calls[-1]["payload"] == {"sha": "c2", "force": True}


def test_ordinary_publish_makes_no_tree_listing_call(monkeypatch):
    """No removals means no reason to pay for the extra listing GET."""
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {
            ("GET", "/repos/acme/kb/commits/main"): {
                "sha": "c1",
                "commit": {"tree": {"sha": "t1"}},
            },
            ("POST", "/repos/acme/kb/git/trees"): {"sha": "t2"},
            ("POST", "/repos/acme/kb/git/commits"): {"sha": "c2"},
            ("PATCH", "/repos/acme/kb/git/refs/heads/b"): {},
        }
    )
    client.put_files("b", "main", {"a.md": "A"}, [], "msg")

    assert not any(c["url"].endswith("recursive=1") for c in transport.calls)


def test_publisher_open_request_resolves_the_branch_and_asks_the_client(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    seen: list[str] = []

    class _Client:
        def __init__(self, cfg):
            pass

        def find_open_pr(self, branch):
            seen.append(branch)
            return None

    monkeypatch.setattr(github_module, "GitHubClient", _Client)
    assert (
        GitHubPublisher().kbforge_open_request("sync/sys", {"repo": "acme/kb"}) is None
    )
    assert seen == ["sync/sys"]


def test_list_paths_resolves_the_ref_to_its_tree(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, transport = _client(
        {
            ("GET", "/repos/acme/kb/commits/sync/a"): {
                "sha": "c1",
                "commit": {"tree": {"sha": "t1"}},
            },
            ("GET", "/repos/acme/kb/git/trees/t1?recursive=1"): {
                "tree": [
                    {"path": "concepts", "type": "tree"},
                    {"path": "concepts/x.md", "type": "blob"},
                ],
                "truncated": False,
            },
        }
    )
    assert client.list_paths("sync/a") == {"concepts/x.md"}
    assert {c["method"] for c in transport.calls} == {"GET"}


def test_list_paths_raises_on_a_truncated_listing(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    client, _ = _client(
        {
            ("GET", "/repos/acme/kb/commits/main"): {
                "sha": "c1",
                "commit": {"tree": {"sha": "t1"}},
            },
            ("GET", "/repos/acme/kb/git/trees/t1?recursive=1"): {
                "tree": [],
                "truncated": True,
            },
        }
    )
    with pytest.raises(TreeListingTruncatedError):
        client.list_paths("main")


def test_publisher_published_paths_resolves_the_branch_and_asks(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    class _Client:
        def __init__(self, cfg):
            pass

        def default_branch(self):
            return "main"

        def find_open_pr(self, branch):
            assert branch == "sync/sys"
            return None

        def list_paths(self, ref):
            return {"kb/concepts/x.md", "other.md"}

    monkeypatch.setattr(github_module, "GitHubClient", _Client)
    assert GitHubPublisher().kbforge_published_paths(
        "sync/sys", {"repo": "acme/kb", "base_path": "kb"}
    ) == {"concepts/x.md"}
