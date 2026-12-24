# System-Qualified Bundle Paths Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every concept lives at `concepts/<system>/<id>/overview.md`, with an offline command that moves published bundles and a check that never lets old and new paths mix unnoticed (#42).

**Architecture:** `concept_path` gains the system; everything else follows it. A new `layout.py` owns the old path rule and the published-paths check, `migrate.py` moves a git checkout, and `retired.py` carries a reset source's old concepts to the run that removes them. Publishers gain one optional read-only hook.

**Tech Stack:** Python 3.12+, pydantic, PyYAML, pluggy hookspecs, git CLI via `subprocess`. No new dependency.

**Spec:** `docs/design/2026-12-24-system-qualified-paths-design.md`

## Global Constraints

- New path: `concepts/<system>/<stem>/overview.md`; the stem rule (`removesuffix(".md").strip("/")`) is unchanged.
- No setting for the old layout and no override flag for the check.
- No publisher gains a merge method. `grep -rn 'def .*merge' src/kbforge/publishers/` must not change.
- A no-op run makes no extra forge call. The check runs before synthesis.
- `migrate-paths` never commits, pushes, or contacts a forge, and writes nothing if anything is wrong.
- Paths are compared normalized (`posixpath.normpath`), because publishers normalize what they write (`safe_join`).
- Tests never touch the network. Prove each gate by breaking it in place and restoring with `git checkout --`; assert on messages, not only law slugs.
- Commits end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`. Only kbforge's version moves, and only in the release commit, which is not part of this plan.

## Review Focus

- **A concept file with CRLF endings or a byte-order mark** is moved with both intact (Task 4).
- **Ids with spaces, `#`, `%` or non-ASCII**: raw in `links`, percent-encoded in `## Related`, both rewritten (Task 4).
- **An id with a doubled slash (`a//b`)**, published at the normalized path, is still recognized (Tasks 3 and 4).
- **A brand-new project whose `base_path` does not exist on the forge yet** publishes without a refusal (Task 2).
- **`reset` run twice before the next `run`** still removes the old concepts (Task 6).

## File Structure

| File | Responsibility |
|---|---|
| `src/kbforge/synthesize.py` | `concept_path` (new layout), `sync_branch` |
| `src/kbforge/canonical.py` | fetch contract: the system must be a usable folder name |
| `src/kbforge/layout.py` (new) | `legacy_concept_path`, `check_layout`: pure, no I/O |
| `src/kbforge/hookspecs.py`, `src/kbforge/publishers/*` | optional `kbforge_published_paths` |
| `src/kbforge/pipeline.py` | runs the check; adds retired removals |
| `src/kbforge/migrate.py` (new) | plan and apply the move; the command |
| `src/kbforge/retired.py` (new) | `<state>/retired.json` and its rules |
| `src/kbforge/assembly.py`, `project_cli.py`, `__main__.py` | hints, notes, `migrate-paths`, reset wiring |

---

### Task 1: The new path

**Files:**
- Modify: `src/kbforge/synthesize.py` (`concept_path`, `assemble`), `src/kbforge/canonical.py` (`assert_fetch_contract`), `src/kbforge/pipeline.py` (`_scope_failures` docstring, the comment above `tombstoned`)
- Create: `src/kbforge/layout.py`
- Test: `tests/test_synthesize.py`, `tests/test_canonical.py`, `tests/test_pipeline.py`, new `tests/test_layout.py`; update literal `concepts/` paths in the existing suites

**Interfaces:**
- Produces: `concept_path(doc_id: str) -> str`; `sync_branch(system: str) -> str` (returns `f"sync/{system}"`, used by `assemble`); `layout.legacy_concept_path(doc_id: str) -> str` (the 0.17.0 rule, verbatim).

- [ ] **Step 1: Write the failing tests**

```python
def test_concept_path_carries_the_system():
    assert concept_path("products:42") == "concepts/products/42/overview.md"
    assert concept_path("local_files:a/b.md") == "concepts/local_files/a/b/overview.md"

def test_legacy_concept_path_is_the_old_rule():          # test_layout.py
    assert legacy_concept_path("products:42") == "concepts/42/overview.md"

@pytest.mark.parametrize("system", ["", " ", ".", "..", "a/b", "a\\b"])
def test_a_system_that_cannot_be_a_folder_is_rejected(system):   # test_canonical.py
    # one document with doc_id f"{system}:x"
    with pytest.raises(FetchContractError, match="cannot be a bundle folder"): ...

def test_two_systems_with_one_native_id_both_publish(tmp_path):  # test_pipeline.py
    # products:42 then applications:42 on one mirror: both Published,
    # files at concepts/products/42/… and concepts/applications/42/…

def test_one_system_still_collides_on_a_and_a_md(tmp_path):
    # Aborted, law "bundle-path-collision", message names both doc_ids
```

- [ ] **Step 2: Run them; expect failures on the old path and the missing module**

Run: `uv run pytest -q tests/test_synthesize.py tests/test_layout.py tests/test_canonical.py tests/test_pipeline.py`

- [ ] **Step 3: Implement**

The contract judges `doc_id.partition(":")[0]`, since that is what `concept_path` renders, and rejects blank, `.`, `..`, or anything containing `/` or `\`. Keep `_scope_failures`; its docstring now says it guards ids within one system. Keep the `existing` set scoped to `systems`; correct only the reason given in its comment.

- [ ] **Step 4: Update existing tests whose literal paths came from `concept_path`**

Rewrite expectations, never assertions' meaning. Hand-built paths that never went through `concept_path` (`test_forge.py`, `test_dry_run_publisher.py`, `test_strict_okf.py`, most of `test_related_section.py`) stay. A test that relied on two systems colliding is rewritten to collide within one system, or deleted if Step 1 replaces it; name each such test in the commit body.

- [ ] **Step 5: Run the whole suite**

Run: `uv run pytest -q` and `uv run pytest -q packages`. Expected: all pass, including okfquery's `test_roundtrip.py`.

- [ ] **Step 6: Commit** — `feat!: put the system in every bundle path (#42)`

---

### Task 2: Publishers say what is published

**Files:**
- Modify: `src/kbforge/hookspecs.py`, `src/kbforge/publishers/forge.py`, `github.py`, `gitlab.py`, `dry_run.py`
- Test: `tests/test_forge.py`, `tests/test_github_publisher.py`, `tests/test_gitlab_publisher.py`, `tests/test_dry_run_publisher.py`

**Interfaces:**
- Produces: hook `kbforge_published_paths(self, branch_hint: str, config: dict) -> frozenset[str]` (optional, documented like `kbforge_open_request`); `ForgeClient.list_paths(ref: str) -> set[str]`; `forge.published_paths(client: ForgeClient, branch_hint: str, cfg: ForgeConfig) -> frozenset[str]`.

- [ ] **Step 1: Write the failing tests** (`FakeForgeClient` gains `list_paths` backed by a `trees: dict[str, set[str]]`)

```python
def test_published_paths_are_the_target_branchs_bundle_relative():
    # base "main", base_path "knowledge", tree {"knowledge/concepts/x/overview.md", "README.md"}
    assert published_paths(client, "sync/a", cfg) == {"concepts/x/overview.md"}

def test_an_open_request_adds_its_branchs_paths(): ...      # union of both trees
def test_a_closed_request_adds_nothing(): ...               # only the target is listed
def test_a_configured_branch_wins_over_the_hint(): ...
def test_an_unset_base_uses_the_default_branch(): ...
def test_a_missing_base_path_is_an_empty_set(): ...         # GitLab 404 on the tree
def test_a_truncated_listing_raises(): ...                  # TreeListingTruncatedError, both forges
def test_dry_run_reports_nothing_published(tmp_path):
    # even when out_dir already holds concept files
```

- [ ] **Step 2: Run them; expect missing-attribute failures**

Run: `uv run pytest -q tests/test_forge.py tests/test_github_publisher.py tests/test_gitlab_publisher.py tests/test_dry_run_publisher.py`

- [ ] **Step 3: Implement**

`list_paths` reuses each client's `_existing_paths`: GitHub resolves `ref` to its tree sha through the same commits call `put_files` makes; GitLab passes `ref` straight through. `published_paths` resolves the branch as `open_request` does, strips `base_path/`, and drops anything outside it.

- [ ] **Step 4: Run them again; expect a pass. Confirm** `grep -rn 'def .*merge' src/kbforge/publishers/` **prints what it did before**

- [ ] **Step 5: Commit** — `feat: publishers can list what is already published`

---

### Task 3: The check in `run` and `plan`

**Files:**
- Modify: `src/kbforge/layout.py`, `src/kbforge/pipeline.py`, `src/kbforge/project_cli.py`, `src/kbforge/assembly.py` (`execute`, which formats results for both modes)
- Test: `tests/test_layout.py`, new `tests/test_pipeline_layout.py`, `tests/test_cli_project.py`

**Interfaces:**
- Consumes: `legacy_concept_path`, `concept_path`, `sync_branch`, `kbforge_published_paths`.
- Produces:

```python
@dataclass(frozen=True)
class LayoutCheck:
    unmoved: list[str]      # doc_ids whose old path is published and new one is not, sorted
    duplicated: list[str]   # doc_ids with both published, sorted

def check_layout(doc_ids: Iterable[str], known: Iterable[str], published: Collection[str]) -> LayoutCheck
```

  An old path equal to the new path of any id in `known` counts for neither list. `Published` and `Planned` gain `notes: list[str] = field(default_factory=list, compare=False)`. `pipeline._optional_hook(publisher, name: str) -> Callable | None` holds the "inherited spec default counts as missing" rule; `_open_request_hook` uses it.

- [ ] **Step 1: Write the failing unit tests for `check_layout`**

```python
def test_old_only_is_unmoved():
    assert check_layout(["p:42"], ["p:42"], {"concepts/42/overview.md"}).unmoved == ["p:42"]
def test_both_is_duplicated_not_unmoved(): ...
def test_neither_is_clean(): ...
def test_an_old_path_that_is_anothers_new_path_is_ignored():
    r = check_layout(["local_files:notes/a.md"], ["local_files:notes/a.md", "notes:a.md"],
                     {"concepts/notes/a/overview.md"})
    assert (r.unmoved, r.duplicated) == ([], [])
def test_a_doubled_slash_matches_the_normalized_path():
    assert check_layout(["p:a//b"], ["p:a//b"], {"concepts/a/b/overview.md"}).unmoved == ["p:a//b"]
```

- [ ] **Step 2: Write the failing pipeline tests** (a recording publisher whose `published` set is given, and which counts hook calls)

- an old file published: `Aborted`, law `old-bundle-paths`, `concept_path` is the old path, message exactly `312 concepts of system 'products' are still published at paths kbforge no longer writes (this one is now concepts/products/42/overview.md)`; for one, `1 concept of system 'products' is still published …`;
- it aborts before synthesis (a synthesizer that raises is never called), and mirror and cursor are untouched;
- a tombstone for an unmoved concept aborts too;
- a no-op run calls the hook zero times;
- both copies published: `Published`, and a summary note `concepts/42/overview.md: an older copy of concepts/products/42/overview.md is still published; delete it`;
- no hook, or `TreeListingTruncatedError`: `Published`, with `could not check the bundle for files at old paths: <reason>` in the summary notes and in `Published.notes`; any other `ForgeError` propagates;
- a dry run first, then a publisher reporting old files: the second still aborts;
- published at new paths, then the publisher reports old paths again (a reverted migration): the next change aborts;
- `plan()` returns the same `Aborted`; with `check_open_requests=False` it never calls the hook.

- [ ] **Step 3: Run them; expect failures**

Run: `uv run pytest -q tests/test_layout.py tests/test_pipeline_layout.py`

- [ ] **Step 4: Implement**

Place the check in `_run` directly after `_scope_failures` and before the `until_synthesis` return. `doc_ids` are the mirror's documents of this run's systems plus every fetched document, tombstones included; `known` is `by_id` plus those. One `Failure` per system, on its smallest unmoved doc_id. The branch hint is `sync_branch` of the first document to synthesize, else of the first removal, matching `assemble`.

- [ ] **Step 5: CLI tests, then implementation**

The two sentences below are printed as one `hint:` line after the abort, in project mode and in flag mode:

> `hint: merge any open kbforge request, run `kbforge migrate-paths` in a checkout of the bundle repository, and merge that change. If it already ran, move or delete the files it listed by hand.`

`notes` print to stderr as `note: …`. Where `plan` lacks publisher credentials, the existing line becomes `note: open request and published paths unknown (…); a run may wait or refuse instead`.

The `bundle-path-collision` hint about a renamed source can no longer fire, because two systems never share a path. Replace it: before the first source, `run` and `plan` print, for each stale `sources.json` entry whose system no source owns, `note: source 'old', no longer in the project file, recorded system 'products'. Run `kbforge reset old` to forget its documents.` Test: rename a source and its system together, and the note appears and the run still publishes.

- [ ] **Step 6: Run the whole suite; mutation-check** the `known` exemption, the no-op placement and the "both published" branch

- [ ] **Step 7: Commit** — `feat: refuse to publish beside files at old bundle paths`

---

### Task 4: Working out the migration

**Files:**
- Create: `src/kbforge/migrate.py`
- Test: new `tests/test_migrate.py`

**Interfaces:**
- Consumes: `concept_path`, `legacy_concept_path`, `related.MARKER`, `related._LINE`, `related._target`.
- Produces:

```python
@dataclass(frozen=True)
class Migration:
    moves: dict[str, str]        # every moved file, old → new, bundle-relative
    rewrites: dict[str, bytes]   # new path → content, only where it changed
    concepts: int                # concept files moved
    links: int                   # link entries and Related targets rewritten
    leftovers: list[str]         # "path: reason", needs a person
    mentions: list[str]          # "path:line: text", never edited
    problems: list[str]          # non-empty means refuse

def owner_id(front: dict) -> str | None
def plan_migration(files: Mapping[str, bytes]) -> Migration   # bundle-relative path → content; pure
```

- [ ] **Step 1: Write the failing tests.** Build old-layout bundles by running the real pipeline with `concept_path` monkeypatched to `legacy_concept_path` in `synthesize`, `pipeline`, `links`, `grounding` and `llm_synthesizer` (one fixture, `old_layout`)

```python
def test_a_migrated_bundle_equals_a_fresh_one(): ...
    # same sources, two systems, connector and editorial links across them.
    # Equal byte for byte after sorting `links` and the Related lines in both.
def test_owner_id_reads_sources_then_the_pre_0_5_resource_list():
    assert owner_id({"sources": [{"id": "p:42"}, {"id": "web:a"}]}) == "p:42"
    assert owner_id({"resource": [{"system": "p", "native_id": "42"}]}) == "p:42"
    assert owner_id({"resource": "https://x"}) is None
    assert owner_id({"title": "x"}) is None
```

Then one test each, asserting the exact `moves`, `rewrites` or report line:

- a second run (every file already at its new path): `moves`, `rewrites` and `leftovers` are empty;
- a concept already moved, linking to one that moves now, has its link rewritten;
- `local_files:notes/a.md` and `notes:a.md` both move, and neither overwrites the other;
- a destination held by a different document that is not moving: one `problems` entry naming both files;
- both copies of one id: neither moves, both are in `leftovers`, everything else moves, and links to that id are rewritten to the new path;
- a concept file with no id, and one whose id matches neither path: in `leftovers`;
- `concepts/42/img/a.png` moves with `42`; `concepts/42/7/overview.md` (its own concept) moves as itself; `concepts/notes.txt` stays;
- a hand-edited body, a hand-added key, comments and flow-style `links: [a, b]` survive byte for byte outside the link entries;
- CRLF endings and a byte-order mark survive;
- ids `C# tips`, `100%`, `a b` and `größe`: raw in `links`, encoded in `## Related`;
- an old path in prose, in a hand-added key and in a root `README.md`: `mentions` with the right line; `index.md` gives the single line `index.md: run 'okfquery index' again`;
- `![x](img/a.png)` still resolves and is not reported; `[y](../../references/x.md)` is reported; a link broken before the move is not;
- a text inside a fenced code block after an earlier copy of the marker is untouched: only the last marker's section is rewritten.

- [ ] **Step 2: Run them; expect import failures**

Run: `uv run pytest -q tests/test_migrate.py`

- [ ] **Step 3: Implement**

Rewriting `links` without re-serializing the frontmatter: `yaml.compose` the frontmatter text, take the `links` sequence node, and replace each scalar's own span, last first, so earlier offsets hold.

```python
for node in sorted(items, key=lambda n: n.start_mark.index, reverse=True):
    new = moved.get(posixpath.normpath(node.value))
    if new is not None:
        scalar = yaml.safe_dump([new], allow_unicode=True, width=float("inf"))[2:].rstrip("\n")
        text = text[: node.start_mark.index] + scalar + text[node.end_mark.index :]
```

An alias composes to its anchor's node, so dedupe nodes by start index. Afterwards parse old and new frontmatter: they must be equal apart from `links`, or it is a `problems` entry. Decode as UTF-8; an undecodable `overview.md` is a leftover, and any other undecodable file is moved but not searched. "Moves with the nearest concept above it" is judged on the old tree.

- [ ] **Step 4: Run them; expect a pass. Mutation-check** the normalization, the last-marker rule and the frontmatter comparison

- [ ] **Step 5: Commit** — `feat: work out a bundle's move to system-qualified paths`

---

### Task 5: `kbforge migrate-paths`

**Files:**
- Modify: `src/kbforge/migrate.py`, `src/kbforge/__main__.py`
- Test: `tests/test_migrate.py`

**Interfaces:**
- Consumes: `plan_migration`, `Migration`.
- Produces: `apply_migration(bundle: Path, m: Migration) -> None`; `cmd_migrate_paths(bundle: Path) -> int`; subcommand `migrate-paths` with `--bundle PATH` (default `.`).

- [ ] **Step 1: Write the failing tests** (real `git init` repositories, identity set with `-c`)

- after a run, `git status` shows only moves and link edits; nothing is committed; exit 0;
- `git add -A && git diff --cached -M -l0 --name-status` lists every concept as `R`;
- the printed undo, `git reset --hard && git clean -fd`, restores the original tree exactly;
- refusals, each exit 1 with nothing written and a message naming the cause: not a git checkout; a modified file; an untracked file; a missing `PATH`; a non-empty `problems`;
- a bundle under `knowledge/` moves inside it, and files outside are untouched;
- a git-ignored `.DS_Store` in a concept folder does not stop the run;
- leftovers: exit 2, and the rest has moved; nothing to do: exit 0 and `nothing to move`;
- a swap (one concept's old path is another's new one) leaves both contents correct;
- emptied old folders are gone.

- [ ] **Step 2: Run them; expect an argparse failure**

- [ ] **Step 3: Implement**

The file list is `git ls-files -z` run inside `PATH`, so ignored files are never touched and a clean tree makes it complete. Skip entries that are not regular files. Apply in two phases, every moved file into a temporary folder inside the bundle and then to its destination, so a chain or swap cannot overwrite; write `rewrites` last. The output ends with counts, then leftovers, mentions, the undo command, the review command, and `commit this and open a request; kbforge does neither`.

- [ ] **Step 4: Run them, then the whole suite; expect a pass**

- [ ] **Step 5: Commit** — `feat: kbforge migrate-paths`

---

### Task 6: A changed `system` removes its old concepts

**Files:**
- Create: `src/kbforge/retired.py`
- Modify: `src/kbforge/pipeline.py`, `src/kbforge/project_cli.py`
- Test: new `tests/test_retired.py`, `tests/test_reset.py`, `tests/test_cli_project.py`, `tests/test_pipeline_chunking.py`

**Interfaces:**
- Consumes: `check_layout`'s caller in `_run`, `Published`, `write_text_atomic`.
- Produces:

```python
class Retired(BaseModel):            # extra="forbid"; one reset's worth
    systems: list[str]
    doc_ids: list[str]
    settled: bool = False            # its removals were published

def read_retired(state: Path) -> dict[str, list[Retired]]          # <state>/retired.json, by source name
def write_retired(state: Path, records: dict[str, list[Retired]]) -> None
def retire(old: list[Retired], systems: Iterable[str], doc_ids: Iterable[str]) -> list[Retired]
def removable(records: Iterable[Retired], reported: frozenset[str], live: Container[str]) -> list[str]
def after_run(records: list[Retired], reported: frozenset[str], *, removed: bool) -> list[Retired]
```

  `run()` and `plan()` take `retired: Sequence[Retired] = ()`. `Published` and `Planned` gain `retired: list[str]` (doc_ids this request removes, default empty, `compare=False`); `Published` gains `pending: bool = False`.

- [ ] **Step 1: Write the failing rule tests**

```python
CATALOG = frozenset({"catalog"})
OLD = Retired(systems=["products"], doc_ids=["products:1", "products:2"])

def test_a_complete_move_removes_what_is_not_live():
    assert removable([OLD], CATALOG, {"products:2"}) == ["products:1"]
def test_an_ordinary_reset_removes_nothing_and_is_dropped():
    assert removable([OLD], frozenset({"products"}), set()) == []
    assert after_run([OLD], frozenset({"products"}), removed=False) == []
def test_an_empty_fetch_settles_nothing():
    assert removable([OLD], frozenset(), set()) == []
    assert after_run([OLD], frozenset(), removed=False) == [OLD]
def test_published_removals_are_settled_and_not_repeated():
    (done,) = after_run([OLD], CATALOG, removed=True)
    assert done.settled and removable([done], CATALOG, set()) == []
def test_another_reset_reopens_what_was_settled():
    # The request was closed unmerged; reset must bring the removal back.
    records = retire([OLD.model_copy(update={"settled": True})], ["catalog"], ["catalog:1"])
    assert removable(records, CATALOG, set()) == ["products:1", "products:2"]
def test_a_second_reset_before_any_run_keeps_the_record():
    assert retire([OLD], [], []) == [OLD]
```

- [ ] **Step 2: Write the failing end-to-end tests** (project mode, `local_files` with `system` changed)

- one request adds `concepts/catalog/…` and has exactly the old paths in `files_removed`; the summary lists them as removed, with the note `system 'products' was given up by this source: 2 concepts removed`;
- a document deleted at the source before the reset is removed too;
- a retired id that is live in the mirror under another source is left alone;
- chunked: only the last chunk's request removes; `kbforge redo` of that chunk reopens the record, and the next run removes again;
- a failed publish leaves the record unsettled;
- `plan` prints the removals and does not change `retired.json`;
- a retired concept still at its *old-layout* path makes the run refuse with `old-bundle-paths`;
- paths absent from a non-empty published listing are not claimed as removed;
- `reset` of a name no longer in the project file writes no record and prints `concepts/products/ stays in the bundle: delete that folder in the bundle repository`; no such line for a system another source owns;
- `reset` answered `n` writes nothing.

- [ ] **Step 3: Run them; expect import failures**

- [ ] **Step 4: Implement**

Order in `_reset`: write `retired.json`, then `apply_reset`, then drop the `sources.json` entry, so an interruption never forgets the documents without having recorded them. In `_run`, the removable ids join the check's `doc_ids`, and their paths join `proposal.files_removed` and `summary.claims_removed` only when the run leaves nothing pending. They are not added to `changeset`, so a run that is otherwise a no-op stays one and the removal waits for the next publish. `_run_sources` applies `after_run` for a `NoOp` or `Published`; `removed` is true for a `Published` that was not `pending`. The `source-system-changed` hint becomes:

> `hint: put the old system back, or run `kbforge reset NAME` and then run again: that request adds its documents under the new system and removes the old concepts.`

- [ ] **Step 5: Run the whole suite; mutation-check** each branch of `removable` and the write order in `_reset`

- [ ] **Step 6: Commit** — `feat: a changed system removes its old concepts in the same request`

---

### Task 7: Docs and live proof

**Files:**
- Modify: `docs/architecture.md` (§5.2, §5.4, §7.1, §7.4, §7.5, the path examples), `CLAUDE.md`, `README.md`, `CHANGELOG.md`, `packages/kbforge-sql/README.md`, `packages/kbforge-mcp/src/kbforge_mcp/slug.py` (comment), `docs/design/2026-08-08-okf-02-deferred-decisions.md` §2, `docs/design/2026-09-18-sql-source-connector-design.md` §6.5
- Delete: `docs/design/2026-12-24-system-qualified-paths-design.md`, once its rationale is in `architecture.md`
- Test: `tests/test_forge_live.py`

- [ ] **Step 1: Fold the design into `architecture.md`** and update every place that says paths leave the system out: `grep -rnE 'drops the system|leave the system out|system-qualified|#42' --include='*.md' --include='*.py' .` must afterwards show only history. `CLAUDE.md`'s explicit-deletion rule names the one addition: a source's own retired concepts, after `reset` and a complete move.

- [ ] **Step 2: README** gains an "Upgrading to 0.18" section with the four steps of design §6, and its `system`-change bullet loses the "run once more under the old system" advice and the `readme.md` collision warning.

- [ ] **Step 3: CHANGELOG `[Unreleased]`**: breaking path change first, with the upgrade steps; the command; the hook; the retired removals. Say that flag mode, which keeps no source record, no longer stops on a changed `system`.

- [ ] **Step 4: Update the live tests' expected paths, and add one live test per forge**: seed the repository with old-layout files through the publisher itself (the `old_layout` fixture), merge, see the refusal, migrate a real clone, push and merge it with `gh`/`glab`, and see the next change publish at the new path with nothing left at the old one.

- [ ] **Step 5: Live check by hand with the released package**: publish two sources with `uvx --from kbforge==0.17.0` to the GitHub scratch repository, merge, then upgrade to this branch and repeat the sequence. With an `llm` source, the first run after migrating is a `NoOp` with no model call.

Run: the command in `tests/test_forge_live.py`'s docstring, with `GITLAB_TOKEN` from `.env`. Expected: all pass.

- [ ] **Step 6: Run** `uv run pytest -q`, `uv run pytest -q packages` **and** `prek run --all-files`**; expect a pass**

- [ ] **Step 7: Commit** — `docs: system-qualified bundle paths`
