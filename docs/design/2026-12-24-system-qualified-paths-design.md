---
type: design-note
title: kbforge — the system in every bundle path
description: Concepts move from concepts/<id>/ to concepts/<system>/<id>/ in one breaking release, with an offline command that moves a published bundle in one reviewable change and a check that refuses to publish beside files still at their old paths.
tags: [okf, bundle, paths, migration, publisher]
generated: { by: human:flyersworder, at: 2026-12-24T00:00:00Z }
status: draft
okf_version: "0.3"
---

# kbforge — the system in every bundle path

**The short version.** `concept_path` puts the system in the path, for every
project, in kbforge 0.18.0 (#42). `kbforge migrate-paths` moves a published
bundle in a git checkout: files move, links between them follow, no text is
regenerated. Until that change is merged, a run with something to publish finds
the old files in the target repository and refuses.

## 1. Why

`products:42` and `applications:42` render one file, `concepts/42/overview.md`,
so the pipeline aborts with `[bundle-path-collision]`. Numeric SQL keys make that
likely, and since 0.17.0 one project can hold two folders that both have a
`readme.md`. The workaround is a kind prefix on every id in the query.

    today   concepts/42/overview.md
    after   concepts/products/42/overview.md
            concepts/applications/42/overview.md

Now rather than later, because every bundle published first is one more to move,
and topic pages (#44) will add more kinds of concept under `concepts/`.

**Goals.** Two systems can hold the same id. A published bundle moves in one
review a person can check. No model call. Old and new paths never mix unnoticed.

**Non-goals.** Forwarding pages at the old paths (§7). Collisions inside one
system: `a` and `a.md` still share a path, so the check stays. Paths differing
only by case.

**Anti-goal.** A migration the reviewer has to trust. The diff is renames plus
link lines, and the command is deterministic, so a reviewer can also rerun it on
the same commit and compare trees.

## 2. Approaches

- **Change every project, with a move command (chosen).** One layout to support,
  one step per bundle.
- **A layout setting, old by default.** Nothing breaks on upgrade, but every law,
  link and companion supports two layouts for good, and whoever hits a collision
  needs the move anyway.
- **Regenerate at the new paths.** No command to build. It costs a model call per
  `llm` concept and produces new wording nobody can review as a move.

Moving files inside a normal run is not possible: the mirror holds source
documents, not published text, and publishers write files but never read them.

## 3. The path

`concept_path("system:native")` returns `concepts/<system>/<stem>/overview.md`;
the stem rule is unchanged. Links, `## Related`, removals and the validators all
go through that function, so they follow. `concepts/` stays, because okfquery's
CI recipes look for it.

The system becomes a path segment, so the fetch contract rejects one that is
blank, `.`, `..` or contains `/`. The three connectors with a `system` setting
already forbid those; this covers third-party ones.

Nothing recorded depends on a path. Grounding, link and description sidecars, and
the mirror, are keyed by `doc_id`, so the change causes no drift and an unchanged
source stays a no-op.

## 4. `kbforge migrate-paths [--bundle PATH]`

Works on a git checkout of the bundle repository. `PATH` (default `.`) is the
bundle root: the repository root, or the publisher's `base_path` inside it. It
needs no project file, state or credentials, because each file says what it is:
`sources[0].id` is the owning document's `system:native_id`. A concept last
written before 0.5.0 has a `resource` list instead, whose first entry carries
`system` and `native_id`; that is read as a fallback, since those bundles
migrate one concept at a time and can still hold some.

For each `concepts/**/overview.md`:

| The file's path is | Then |
|---|---|
| the old path for its id | it moves to the new one |
| the old path, and the new one is taken by the same id | both stay, and are listed: someone must delete one |
| the new path for its id | already moved; left alone |
| neither, or there is no id | not kbforge's, or edited; left and listed |

Any other file under `concepts/` (an image added by hand, in a subfolder or not)
moves with the nearest concept above it.

In each concept file, moved now or earlier, exactly two things change:

- entries of the frontmatter `links` list that name a moved concept;
- targets in the `## Related` section after kbforge's marker, likewise.

Entries keep their order. Only the `links` block of the frontmatter is rewritten.
The rest is kept byte for byte, since re-serializing YAML would bury the renames
in noise and OKF §4 asks producers not to. `generated.at` stays: OKF §5.2 says a
link repair does not change it.

Everything else is **reported with file and line, never edited**: any other
mention of an old path, in prose, a hand-added key or another file, and any
relative link that resolved before the move and does not after it. `index.md`
gets one line saying to run `okfquery index` again.

**All or nothing.** The whole result is computed and checked first: no
destination is held by a different document that is not itself moving away, and
each file's frontmatter parses the same as before apart from `links`. Any
problem is printed and nothing is written. Moves are applied together, because an
old path can equal another concept's new one (`local_files:notes/a.md` and
`notes:a.md`).

It refuses if `PATH` is not in a git checkout or `git status` is not clean,
untracked files included. It does not commit, push or open a request. It ends by
printing how to undo it (`git reset --hard && git clean -fd`; `git checkout`
alone would leave the new files behind) and how to view it. Git stops pairing
edited renames above 1,000 files and shows adds and deletes instead, so the
review command is `git add -A && git diff --cached -M -l0`; checked on 1,200
linked concepts. The forges' own review pages have limits this cannot lift.

Exit codes: 0 done or nothing to do, 1 refused, 2 done but some files at old
paths were left for a person.

## 5. The check in `run`

New paths beside old ones is the failure to prevent: the old files would never be
updated or removed. So a run that has something to publish first asks the
publisher what is already there.

- **New optional publisher hook:** `kbforge_published_paths(branch_hint, config)`
  returns the bundle-relative paths on the target branch, together with those on
  the sync branch when its review request is open. Read-only. GitHub and GitLab
  already list a tree to filter removals and reuse that. `dry-run` returns an
  empty set: its output directory is not a published bundle.
- **The check:** take the run's systems' documents, from the mirror and from this
  fetch, tombstones included. A document is *unmoved* if its old path is
  published and its new path is not. An old path that is some known document's
  new path does not count. Any unmoved document aborts with `[old-bundle-paths]`.
- **Where:** after the no-op gates and before synthesis, so a refusal costs no
  tokens, a no-op stays as cheap as today, and `plan` gives the same verdict.
  When `plan` has no publisher credentials it says the check was skipped, as it
  does for open requests.
- **Asked on every publishing run, and nothing is recorded.** A stored "already
  migrated" would outlive a dry run, a mistyped branch or a reverted migration,
  each of which would then mix paths silently. The price is one or two listings
  per publishing run.

```
products  Aborted: 1 validation failure(s):
products    [old-bundle-paths] concepts/42/overview.md: 312 concepts of system
            'products' are still published at paths kbforge no longer writes
            (this one is now concepts/products/42/overview.md)
products  hint: merge any open kbforge request, run `kbforge migrate-paths` in a
          checkout of the bundle repository, and merge that change. If it already
          ran, move or delete the files it listed by hand.
```

The answer comes from the repository, not from someone confirming a step, so it
also holds in CI, where the state and the checkout are on different machines. The
message names both paths, so a file the command could not identify can always be
moved by hand. There is no override flag.

**When both paths are published** (an older kbforge wrote after the migration),
the run continues, since it updates the right file, and the review note names the
old copy to delete.

**When it cannot be answered** (a publisher without the hook, a tree too large to
list), the run also continues, and the review note and stderr both say the check
did not happen. Stopping would block every third-party publisher, new projects
included, over something `migrate-paths` can still repair. Any other error from
the forge aborts, as it would when publishing.

**Known limit:** two mirrors publishing into one repository can hit a false
refusal, when a new document's old path is a concept only the other mirror knows.
Grounding and cross-system links already need one shared mirror
(architecture.md §7.1), and project mode always has one.

## 6. Upgrading

1. Merge open kbforge requests. Closing one discards its concepts, as today; if
   you must, `kbforge redo` or `kbforge reset SOURCE` brings them back.
2. Upgrade every runner. Runs with something to publish now refuse.
3. Run `kbforge migrate-paths` in a checkout; commit, review, merge.
4. Regenerate `index.md`, if the bundle's CI does not. Runs continue.

A project in the middle of a chunked import does the same, and its remaining
chunks arrive at the new paths. Id prefixes added as a workaround can stay.
Removing one changes the document's id, which is a new concept.

### 6.1 Changing a source's `system` later

Today a document keeps its path, so after `reset` the new system overwrites the
old file. With the system in the path, every old concept would stay behind in
`concepts/<old system>/` beside its new copy. So the next run removes them:

1. `run` refuses the change with `[source-system-changed]`, as today.
2. `kbforge reset SOURCE` forgets the old documents, as today, and first writes
   their doc_ids and systems to a *retired* record under the source's name.
3. The next `run` proposes the documents under the new system. If its fetch
   reports none of the retired systems, the retired concepts' paths join
   `files_removed` in the same review request, and the review note says why.

- **Only a complete move removes anything**, by the rule `[source-system-changed]`
  already uses. A fetch that still reports a retired system means the reset was
  an ordinary one, so the record is dropped. An empty fetch settles nothing and
  keeps it.
- **A doc_id back in the mirror is never removed:** another source has taken the
  system over. If that source publishes later instead, the two requests touch the
  same file and git reports a conflict rather than losing either (tried).
- **Under chunked review** the removals go with the last chunk, so no concept
  disappears before its replacement has been proposed.
- **After a successful publish the record is marked done, not deleted.** If that
  request is closed unmerged, `reset` or `redo` reopens it along with everything
  else they bring back. `plan` lists the removals and changes nothing. Retired
  documents count in the §5 check.

This does not weaken "absence never implies deletion". The list is what kbforge
recorded as published for this source, the trigger is a person changing the
config and running `reset`, and a person merges the result. It also replaces the
advice to run once more under the old system first: a deletion still pending
there is in the list.

Still by hand: a source dropped from the project, or renamed together with its
system, has no later run under its name to carry the removals. `reset` prints the
folder to delete. Until now the path collision was what exposed a renamed source;
with the system in the path nothing collides, so `run` and `plan` print a note
naming the dropped source and its `reset` instead. Flag mode keeps no source
record, so there a changed `system` is no longer noticed.

## 7. Left out: forwarding pages

OKF v0.3 §5.4 suggests a short `deprecated` page at the old path with
`superseded_by`. It would double the file count, and only helps links from
outside the bundle. Nothing here blocks adding it later: the migration commit
records every old path.

## 8. Tests that matter

- Two systems with the same id publish in one project.
- **The migrated bundle equals a fresh one:** publish with the old layout,
  migrate, and compare with the same sources published at the new layout by the
  stub synthesizer. Identical apart from the order of links, which kbforge sorts
  by path.
- A hand-edited body, a hand-added key and unusual YAML survive unchanged.
- An old path that is another concept's new path; a taken destination; both
  copies of one id; a pre-0.5.0 concept; an image in a subfolder; a relative link
  the move breaks; a dirty tree; a second run; a bundle under `base_path`. The
  printed undo restores the tree.
- The check: old file on the target branch; old file only on an open request's
  branch; both copies; no hook; a listing too large; a dry run first and then a
  forge; a reverted migration; a no-op run asks nothing; `plan` and `run` agree.
- A changed `system`: one request adds the new concepts and removes exactly the old
  ones; an ordinary reset removes nothing; an empty fetch keeps the record; a
  system another source took over is left alone; chunked, only the last chunk
  removes; a failed publish keeps the record.
- After migrating, a run with an `llm` source is a `NoOp` with no model call.
- **Live, on the GitHub and GitLab scratch repositories:** publish with 0.17.0
  and merge, upgrade, see the refusal, migrate, merge, run again.

## 9. Left to the builder

Module names, how the hook shares the tree listing, and exact wording. Docs to
update: `architecture.md` §5.4, §7.1, §7.4 and §7.5 (its "Changing a system"
paragraph changes meaning, §6.1 above), `CLAUDE.md`'s one-path-one-owner and
explicit-deletion rules, the
README's notes on colliding paths and on changing a `system`, the kbforge-sql
README's note on id prefixes, and the kbforge-mcp comment that quotes the old
layout. No companion needs a release.
