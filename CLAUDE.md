# kbforge — working notes for coding agents

kbforge turns a system of record into a reviewed [OKF](https://github.com/open-knowledge-format/open-knowledge-format/blob/main/SPEC.md)
v0.3 bundle: fetch → normalize → mirror → diff → scope → synthesize → validate →
publish. `docs/architecture.md` is the spec; sections headed **not built** are
specification, not shipped code.

```bash
uv sync --all-extras --dev
prek install                 # ruff + ty on every commit
uv run pytest                # never touches the network
uv run pytest --run-live     # opt-in; calls a real forge / LLM (needs credentials)
```

## Invariants — do not weaken these

These are the trust guarantees. Each is currently enforced *structurally*, and
that is the point: a guarantee you can only break by deleting code is worth more
than one held up by convention.

- **The pipeline order is fixed and not pluggable.** Plugins extend stages; they
  cannot reorder or remove them. Same for the two rules below — making them
  configurable would make them optional.
- **The no-op rule.** A run synthesizes only when something a concept is built
  from has changed, and returns `NoOp()` *before* synthesis otherwise. That is
  `ChangeSet.is_noop` **and** no grounding drift (§7.1) and no link drift
  (§7.4) — grounding added a second thing a concept is built from, and
  `links.yaml` and other systems' documents added a third, so the rule covers
  all of them or it stops meaning anything. It is still never "open a review
  request and see": no review request is ever opened for a concept nothing
  changed under. This is also what makes `generated.at` honest and the token
  bill bounded.
- **kbforge never merges.** No publisher defines a merge method — check with
  `grep -rn 'def .*merge' src/kbforge/publishers/`. Keep it that way; don't add
  one "just for tests".
- **The §4.4 emit-side laws are core validators.** The additive extension hook
  they must never move into is specified in architecture.md §5.3 but not built;
  if you build it, the laws stay core. Opt-in trust guarantees aren't guarantees.
- **`normalize` is pure** — no network, no clock, no randomness. `assert_stability`
  runs it twice per run and rejects a connector whose output differs.
- **One bundle path, one owner.** `concept_path` puts the system in the path
  (`concepts/<system>/<id>/overview.md`), so systems cannot collide. Within one,
  `a` and `a.md` still render the same file, and the pipeline aborts on it.
  Cross-system links resolve by `doc_id` (architecture.md §7.4), which that
  abort keeps unambiguous; the merge-order window they open is disclosed in the
  review note, not solved by merging. A run also refuses to publish beside files
  at the pre-0.18.0 paths (`[old-bundle-paths]`, §5.4), and asks the repository
  every time: do not cache that answer.
- **Deletions are explicit tombstones** (`CanonicalDocument.deleted=True`).
  Absence from an incremental fetch never implies deletion; `FetchResult.complete`
  exists so a rate-limited partial fetch can't manufacture removals. The one
  addition is a source's own retired concepts (§7.5): recorded by `kbforge reset`
  and removed only once its fetch has completely left their system.

## The dual-carrier rule (where the bugs live)

`ProposedChange` carries the same concept twice: `.files` is the rendered markdown
the publisher writes, `.concepts` is the `ConceptFrontmatter` projection the laws
check. **A consumer reads the file; the gate reads the projection.** If they
disagree, a concept ships unvalidated while `run_validators() == []` says it's fine.

Four mechanisms keep them honest, and all must survive any refactor:

- `_check_projection_coherence` binds the path *sets* — every non-reserved file has
  a projection and vice versa.
- `_check_strict_okf` binds the *values* for the keys with a projection counterpart
  (`type`, `links`, `tags`, `generated.at`, `sources`).
- `_check_related_section` binds the `## Related` body section to `links`. The
  pipeline renders it after synthesis, so a synthesizer can't forge it.
- `_check_citations` binds a topic page's footnotes to `sources`. The model writes
  `[^n]`; kbforge writes the labels and definitions, so it can't cite a document
  it wasn't given.

Facets merge into top-level frontmatter, so a source field named like an OKF key
would shadow it in the file while the projection kept the good value. `_facets`
drops anything in `OKF_OWNED` for exactly this reason, and anything in
`OKF_RESERVED` — OKF keys kbforge doesn't emit, where a facet would be the only
writer and consumers act on the value (`validate` rejects them on the file too).
If you touch either side, re-read `synthesize._render`, `related.render_section`
and `validate._check_carriers_agree` together.

## Emit-side vocabulary is OKF v0.3

Provenance is `sources` (§5.1), freshness is `generated: {by, at}` (§5.2). The v0.1
keys `resource` (as a list) and `timestamp` are retired and must not come back —
`local_files` keeps them reserved so a v0.1-era source document can't reintroduce
one as a facet. `generated.by` follows the §7 actor convention `<producer>/<version>`,
which is two segments: `actor_for()` exists because model ids are often
provider-qualified and interpolating one whole yields three.

Facets and `links` keep their plain names: v0.3 §4.1's `x-<producer>-<name>` is a
SHOULD, and renaming breaks published bundles. When a new OKF version defines a key,
add it to `OKF_RESERVED` (rationale: `docs/design/2026-08-08-okf-02-deferred-decisions.md` §5).

## Verifying a gate

A test over a gate is worth what it catches. Break the thing it guards and confirm
it fails, mutating **in place** and restoring with `git checkout --` — a `cp -R` of
the repo keeps a `.venv` that resolves the package to the original source, so
nothing is actually mutated and everything passes. Assert on failure *messages*,
not just law slugs, or a test passes on a different violation than the one it names.

## Releasing

Three distributions ship from this workspace and **version independently**. Bump
only the one that changed. kbforge 0.8.0 → 0.9.0 carried nothing but packaging and
docs — the whole change was `kbforge-okfquery` 0.1.0 arriving — and a consumer
diffing those two kbforge releases finds nothing. Don't repeat that: if only a
companion changed, only the companion's version moves.

- **Tags name what is being released, and only that uploads.** `vX.Y.Z` is
  kbforge. A companion gets its full *distribution* name: `kbforge-okfquery-v0.2.0`,
  not `okfquery-v0.2.0` — the publish guard parses the tag to know what to check,
  then moves every other built distribution out of `dist/`. Two releases from one
  commit (kbforge + a companion) are two tags, each publishing its own.
- **CHANGELOG sections are keyed by tag**, not by kbforge's version, for the same
  reason. Everything through `[0.9.0]` predates this rule and stays as it is.
- **The guard fails a release that would publish nothing.**
  `.github/scripts/check_release_target.py` runs after the build and fails unless
  the tagged distribution was built at the tagged version *and* that version is
  absent from PyPI (a first release, 404 on PyPI, passes) — a forgotten bump must
  not look like a green release. `skip-existing: true` remains only for a manual
  `workflow_dispatch` publish, which has no tag and uploads every distribution.

## Docs layout

`docs/architecture.md` is the library spec. `docs/design/` holds specs for
**unbuilt** work only — fold one into `architecture.md` once it ships, keeping just
the rationale. `docs/context/` holds the originating system design; leave it there,
it's a different subject. A doc drifts when it restates something the code owns.
