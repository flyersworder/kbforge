---
type: design-note
title: kbforge — Library Architecture & Connector Protocol (Sketch)
description: Package architecture, Pluggy hookspecs, connector protocol, and conformance rules for a Python library that standardizes the production side of OKF knowledge bundles.
tags: [okf, pluggy, connectors, knowledge-base, producer, agent-governance]
generated: { by: human:flyersworder, at: 2026-07-11T00:00:00Z }
status: draft
okf_version: "0.2"
---

# kbforge — Library Architecture & Connector Protocol

**Status:** describes kbforge 0.8.0; sections marked **not built** are specification, not shipped code · **Companion to:** [`context/knowledge-base-design.md`](context/knowledge-base-design.md)
**Name:** `kbforge` — *agent-first knowledge bases, forged from your systems of record.*
**Repo:** `flyersworder/kbforge` · connectors: `kbforge-<system>` · entry points: `kbforge.connectors`

## 0. What we are standardizing

OKF v0.3 standardizes the **artifact at rest** — files, frontmatter, `index.md`/`log.md`.
It says nothing about how bundles are produced, grounded, kept fresh, or trusted.
This library is the reference implementation of that missing half:

| Layer | Standardized by | Status |
|---|---|---|
| Artifact format | [OKF v0.3](https://github.com/open-knowledge-format/open-knowledge-format/blob/main/SPEC.md) | exists |
| Semantic vocabulary (`type` taxonomy) | us, per domain | our design doc §5.4 |
| **Production protocol** (connectors, canonicalization, diff, provenance, publish) | **this library** | this spec |
| Serving protocol | MCP — or a context database that ingests the bundle (§4.4) | exists |
| *(a worked consumer)* | `okfquery`, a sibling distribution — see `docs/design/2026-08-23-okfquery-design.md` | ships, not this spec |

Design stance carried over from the main doc: **the core ships zero credentialed
connectors, zero CI logic.** Connectors are plugins; deployments are separate
repos. The interface is the product. Publishers are the exception that proves
it: publishing is the producer's own delivery mechanism, not an integration with
someone's system of record, so `github` and `gitlab` ship in core — reading their
credentials from the environment, never from config.

---

## 1. Package architecture

```
kbforge (core, PyPI)
├── kbforge/
│   ├── models.py          # Pydantic data model (§3)
│   ├── hookspecs.py       # Pluggy specs (§5) — ConnectorSpec, PublisherSpec
│   ├── registry.py        # plugin discovery via entry points
│   ├── pipeline.py        # the sync algorithm (§7) — core, NOT pluggable
│   ├── canonical.py       # stability checker, hashing (§4.3)
│   ├── mirror.py          # the replay-safe mirror and diff
│   ├── synthesize.py      # the stub synthesizer + the shared emit frame
│   ├── llm_synthesizer.py # the grounded LLM synthesizer (kbforge[llm])
│   ├── validate.py        # strict producer-side OKF checks + the §4.4 laws
│   ├── connectors/        # local_files, git_commits (credential-free references)
│   ├── publishers/        # dry-run, github, gitlab
│   ├── project.py         # kbforge.yaml, and project_cli.py its commands (§7.5)
│   ├── lock.py            # one run at a time per mirror (§7.5)
│   └── __main__.py        # the CLI
│
kbforge-mcp          (packages/kbforge-mcp/ — any MCP server as a source, §4.1;
                      developed in this repo, released as its own distribution)
│
kbforge-<system>     (separate package per system of record, own release cycle;
                      none published yet — examples/github-issues-connector/ is
                      a complete worked reference, §6)
│
<deployment repo>          (private; config, credentials via CI vars, type vocab,
                            MR templates, schedule — everything org-specific)
```

**Not built:** `kbforge.testing`, the conformance test kit (§9), and the
`PipelineHooks` extension family (§5.3). Both are specified below and neither
ships; §10 sequences them.

Discovery: connectors register under the entry-point group **`kbforge.connectors`**.
`pip install kbforge-confluence` is the entire installation story.

```toml
# kbforge-confluence/pyproject.toml
[project.entry-points."kbforge.connectors"]
confluence = "kbforge_confluence.plugin"
```

**What is deliberately NOT pluggable:** the pipeline order (fetch → normalize →
mirror → diff → scope → synthesize → validate → publish), the no-op rule, and the
never-auto-merge rule. These are the trust guarantees of the standard; making them
pluggable would make them optional. Plugins extend *stages*; they cannot reorder or
remove them. (This is the same posture as ADR-2 in the main doc.)

---

## 2. Two plugin families

1. **Connectors** (`ConnectorSpec`, §5.1) — bring data *in* from a system of record.
   Two credential-free references ship in core; real systems of record are plugins.
2. **Publishers** (`PublisherSpec`, §5.2) — push proposals *out*. Three ship in core:
   `dry-run` (local), `github` (PR), `gitlab` (MR).

Synthesis (the LLM step) and validation are **core stages with narrow extension
hooks** (§5.3), not open plugin families — they carry the grounding contract and the
security posture, which we do not want third-party plugins silently weakening.

---

## 3. Data model (Pydantic)

```python
# kbforge/models.py
from datetime import datetime
from pydantic import BaseModel, Field


class ConnectorInfo(BaseModel):
    """Static self-description; used for registry listing and docs."""
    name: str                      # "confluence" — unique, entry-point name
    version: str
    source_system: str             # human label: "Atlassian Confluence"
    info_types: list[str]          # which KB info types this SoR is authoritative
                                   # for, e.g. ["runbook", "architecture-notes"]
    config_schema: type[BaseModel] # connector-specific config model


class Cursor(BaseModel):
    """Opaque incremental-sync watermark. Core persists it; only the owning
    connector interprets it (timestamp, sys_updated_on, etag set, git SHA...)."""
    connector: str
    payload: dict = Field(default_factory=dict)


class ResourceAnchor(BaseModel):
    """Provenance. Every document and every downstream concept claim carries one.
    Each anchor becomes one OKF `sources` entry at emit time (§5.1), whose
    REQUIRED `resource` field takes this anchor's `url` — or, when there is none,
    falls back to "system:native_id" (see `synthesize._source_entry` for why
    that fallback is honest but not spec-sanctioned)."""
    system: str                    # "servicenow"
    native_id: str                 # sys_id / page id / repo path
    url: str | None = None         # human-clickable deep link
    retrieved_at: datetime
    content_hash: str              # hash of the CANONICAL form (§4.3), not the raw


class RawRecord(BaseModel):
    """One record as fetched. Persisted to the mirror's raw side for audit;
    never diffed directly (raw exports are volatile — see §4.3)."""
    anchor_hint: dict              # enough to build a ResourceAnchor later
    media_type: str                # "application/json", "text/html", ...
    payload: bytes


class FetchResult(BaseModel):
    records: list[RawRecord]
    cursor: Cursor                 # new watermark; core persists on success
    complete: bool = True          # False => partial fetch (rate-limited); core
                                   # may continue but must not treat absent
                                   # records as deletions


class CanonicalDocument(BaseModel):
    """The diff-stable unit. This is what the mirror stores and what change
    detection runs on. The stability laws in §4.3 apply here."""
    anchor: ResourceAnchor
    doc_id: str                    # stable across syncs: f"{system}:{native_id}"
    title: str
    text: str                      # normalized plain text / markdown
    structured: dict = Field(default_factory=dict)   # typed fields (owner, env...)
    relations: list[str] = Field(default_factory=list)  # doc_ids this links to
    deleted: bool = False          # tombstone — deletions are explicit, never
                                   # inferred from absence (see FetchResult.complete)


class ChangeSet(BaseModel):
    """Output of the core diff stage; input to synthesis scoping."""
    added: list[str]
    modified: list[str]
    removed: list[str]             # tombstoned doc_ids
    unchanged_count: int

    @property
    def is_noop(self) -> bool:
        return not (self.added or self.modified or self.removed)


class ProposedChange(BaseModel):
    """What synthesis hands to a publisher: concept files + reviewable summary.
    The structured summary is what makes the MR a 90-second review, not
    archaeology (main doc §6 / reviewer-fatigue point)."""
    branch_hint: str
    files: dict[str, str]          # bundle-relative path -> full new content
    concepts: dict[str, "ConceptFrontmatter"]   # path -> validated frontmatter
                                   # projection; what the §4.4 validators check,
                                   # so the laws assert against structure, not
                                   # re-parsed markdown. `files` stays the
                                   # rendered content the publisher writes.
    summary: "ChangeSummary"


class ChangeSummary(BaseModel):
    """Producer-generated MR description, structured."""
    sources_changed: list[ResourceAnchor]
    claims_added: list[str]
    claims_modified: list[str]
    claims_removed: list[str]
    conflicts_flagged: list[str]   # "CMDB says owner=A; Confluence says owner=B"
    gaps_flagged: list[str]        # "no DR runbook found for app X"
    grounding_notes: list[str]     # claims whose evidence weakened


class ConceptFrontmatter(BaseModel):
    """The checkable head of an emitted OKF concept. Serialized to YAML
    frontmatter at write time; validated against the §4.4 laws before publish.
    OKF requires only a non-empty `type` and permits arbitrary extra keys.

    This is the §4.4 *projection*, not the whole frontmatter: the remaining
    strict-OKF fields (title, description, generated) live in the rendered
    file, where the strict validator checks them. At write time `generated_by`
    and `generated_at` serialize to the OKF `generated: {by, at}` block (§5.2,
    which supersedes v0.1's `timestamp`) and each anchor in `sources` to one
    OKF `sources` entry (§5.1) — so `whats_stale`, which reads the freshness
    stamp, sees law 4's."""
    type: str = ""                 # OKF's required field; validate checks non-empty
    facets: dict = Field(default_factory=dict)   # law 1: filterable keys
    sources: list[ResourceAnchor] = Field(default_factory=list)  # law 3: >=1,
                                   # enforced by validate (permissive so a
                                   # violation is reported, not a construct error)
    links: list[str] = Field(default_factory=list)   # law 2: must resolve
    generated_at: datetime | None = None         # law 4: retrieved_at; validate
                                   # requires presence. OKF `generated.at`.
    generated_by: str = ""         # OKF `generated.by`, an §7 actor:
                                   # "kbforge/<version>", or "kbforge/<model>"
                                   # when the LLM synthesizer wrote the prose
```

---

## 4. The connector protocol (contract, not just interface)

### 4.1 Lifecycle

```
validate_config ──▶ fetch(cursor) ──▶ normalize(records) ──▶ [core takes over]
     once/run          incremental        deterministic         mirror, diff,
                                                                scope, synth,
                                                                validate, publish
```

A connector implements exactly this and nothing downstream. Connectors never see
the bundle, never call the LLM, never touch git. (Rule-of-Two posture from main
doc §7: the component holding SoR credentials performs no consequential external
action — publishing is a different plugin family running in a different stage.)

**Transport is below the connector interface.** `fetch` names no protocol. A
connector may pull over REST, a vendor SDK, GraphQL, or an **MCP client** — the
core cannot tell and must not care. This is deliberate: baking HTTP (or MCP)
assumptions into the hookspec would leak transport into the trust boundary for no
benefit. Note the symmetry — kbforge already assumes MCP on the way *out*
(serving, §4.4); MCP on the way *in* is just one more transport under `fetch`.
kbforge can sit between MCP-in and MCP-out without *requiring* either.

**The MCP source connector, `kbforge-mcp` (shipped, not core).** When a SoR
already exposes an MCP server, a source is configuration rather than a package:
`packages/kbforge-mcp/` registers under `kbforge.connectors` like any third-party
connector and needs no core change. Where a connector lives follows from what it
costs to import, not from taste:

| Connector needs | Home |
|---|---|
| nothing beyond kbforge's own dependencies | core, registered explicitly |
| a third-party SDK, credentials, or a release cadence set elsewhere | its own distribution |

Core connectors are registered by direct import, so their dependencies become
*everyone's*: `local_files` (filesystem) and `git_commits` (subprocess `git`) are
free, `mcp` is not. An extra would not rescue it. Entry points ship in
distribution metadata unconditionally while an extra only decides what gets
*installed*, so a `kbforge[mcp]` would advertise a connector whose module-level
`import mcp` fails discovery — and discovery is eager, so it would break every
command, not just `kbforge list`. (`kbforge[llm]` escapes this because the
synthesizer is reached through a lazy import in a CLI branch, never enumerated.)

Two reasons outlive that mechanic, which a lazy import could otherwise defeat.
A separate distribution keeps kbforge's version off the MCP SDK's release clock —
core should not bump for churn in the fastest-moving dependency in the tree. And
it is the only end-to-end exercise of the drop-in seam: `tests/test_cli.py` proves
discovery with a spy, so `mcp` appearing in `kbforge list` from another
distribution's metadata is the sole live evidence that a third-party connector
installs and is found. Distribution count therefore grows with vendor SDKs, not
with connectors — one `kbforge-atlassian` would carry Confluence and Jira together.

*Fetch is two jobs, and only one of them must be deterministic.* This is the
general form of retriever-not-extractor, and it is what lets a RAG-backed or
agentic server be a source at all:

| | Job | May be non-deterministic? | Needs stable identity? |
|---|---|---|---|
| **Selector** | *which* documents are worth reading | **yes** | no |
| **Reader** | fetch those documents verbatim | **no** | **yes** |

A RAG search makes a fine selector even though its chunks are unusable as content:
they are consumed as a *pointer* and discarded, and the reader then fetches each
selected document whole, by id. Re-tune the chunker all you like — no identity
moves. The read-by-id requirement that falls out of this looks like a kbforge
quirk and is not one: §4.4 law 3 promises a reviewer can follow a concept's
`sources` entry back to the artifact it came from, and a source you can only
*search*, never *address*, cannot back that promise. A server lacking read-by-id
is not an awkward case to work around; it is a source that cannot yet be cited.

*Read-only is a structural tool set, not a config allowlist.* The constraint this
paragraph used to state — a connector may call only **read/resource** operations,
so the seven-tuple's **R = read-only** (§8) holds — cannot be enforced as written:
MCP exposes a tool's name and schema, never whether it has side effects, so
`delete_all` and `search` are indistinguishable to a client. The enforceable
substitute is stronger and costs no config at all: **the callable set is exactly
the two configured tool names**, the selector's and the reader's. There is no tool
discovery loop and no allowlist key, so there is nothing to widen, misconfigure,
or forget. A tool's `read_only_hint` annotation is defence in depth layered on
top — refused when explicitly `false`, permitted when unset, because the SDK's
sentinel for "never declared" and the spec's default of `false` are different
states. Conflating them would refuse any server that simply never set the
annotation, and that is the common case rather than the exotic one: all five tools
on the AWS Documentation server — one of this release's two live targets — declare
no hint at all, so the naive rule could not talk to it. Both layers constrain
*which* tools are reachable, never whether a reachable one is
side-effect-free: naming a mutating tool as the reader is a deployment error
kbforge cannot detect, which is why config should prefer a server-side read-only
endpoint wherever the server publishes one.

*Why the reader is a tool call, not `resources/read`.* MCP resources look like the
obvious reader — read-only by definition, stable URIs, spec-defined, no mapping
required — so this was measured rather than assumed before the mapping below was
designed. Across **eleven** MCP servers surveyed (GitHub, deepwiki, Context7,
BigQuery, Data Commons, Google Drive, Gmail, Calendar, Playwright, Chrome DevTools,
Vercel), `resources/list` returned **four** entries in total, all of them GitHub's
MCP-App UI templates (`ui://…`, `text/html;profile=mcp-app`). Not one content
resource anywhere. Servers put their content behind tools, so a design requiring
resources would work against approximately nothing — which is what makes the
mapping below unavoidable rather than a convenience.

*Mapping is protocol-first, and it does not reach every server.* MCP's own
content-block types are the mapping vocabulary — resource blocks first, then
`structuredContent`, then bare text — so the ordinary case needs no configuration
and no mini-language, and a selector response that is bare prose fails closed
rather than being guessed at. Protocol-first orders the *inference*, and an
explicitly configured `ids` mapping is not inference: it outranks the tiers
wherever it can apply, because an operator who named the key the ids live under
has said something the protocol cannot contradict. Tier 1 winning over a
configured mapping would have discarded it silently, which is the one outcome a
configuration should never have. **The limit, observed against a live server rather
than hypothesized: a server can be perfectly machine-readable and still be
unmappable as a selector.** GitHub's `search_code` returns machine-readable JSON
*inside a text block* and declares no `structuredContent`, so this mapping sees
bare text and refuses it; kbforge's own live test therefore drives GitHub from a
configured id list (`static_ids`) rather than from its search tool. "A new
MCP-backed source is configuration" holds unconditionally for the reader — where
identity is an *input*, so concatenating text blocks is complete rather than a
heuristic — and holds for the selector only when the server publishes its ids as
resource links or as `structuredContent`. Anything else needs a configured id
list, which means enumerating the corpus by hand. An opt-in flag that parsed a
text block as JSON before applying the id mapping would close the gap; 0.7.0 did
not take it. That option, and everything else this connector defers — deletion,
the manifest, and the cursor collision that blocks it — is in
[`design/2026-08-16-mcp-source-connector-design.md`](design/2026-08-16-mcp-source-connector-design.md).

*A read is one document in, one document out.* The reader is called with an id
kbforge already holds, so the response only has to supply bytes — and the
identity it supplies them under is the one that was asked for, never one derived
from the response. This matters because a server's own uri may encode volatile
state: GitHub returns `repo://owner/repo/sha/<commit-sha>/contents/<path>`, and
slugging that would put a commit sha inside every `native_id`, so identity would
churn on every upstream commit, every document would diff as `added` and never
`modified`, and stale concepts would accumulate with no tombstone to remove them.
A response carrying more than one content-bearing resource is therefore refused
rather than re-identified from its uris: nothing in a response reliably
distinguishes "your document, plus extras" from "the contents of the container
you asked for", and only the second would license that. A reader that genuinely
returns containers would need to say so explicitly; no live server surveyed
returns the shape, so there is nothing yet to design against.

*Retriever-not-extractor has an emit-side consequence.* Because the connector
never edits a source's bytes, the source's own framing arrives intact and reaches
the rendered concept. Two instances are known and neither is a connector defect:
AWS's documentation server prefixes every document with `AWS Documentation from
<url>:`, and a whole markdown document carries its own `#` heading, which
synthesis then renders *below* its own `# {title}` — a doubled heading. Any fix
belongs in synthesis, which is the stage allowed to interpret; a connector that
tidied either would be extracting.

*Untrusted content, bounded rather than eliminated.* Source content reaches the
synthesizer as data, and MCP's own ecosystem documentation warns about prompt
injection and tool poisoning through it. Nothing here is new — every connector
carries the same exposure — but MCP widens the set of sources that reach the
synthesizer, which is precisely what this release does, so the bound is worth
stating. kbforge's existing structural defences are what hold: cross-links are
resolved by kbforge from declared relations and never taken from model prose
(§4.4 law 2), and deletion is structure rather than prose — `files_removed` is
assigned by the pipeline, overwriting whatever a synthesizer sets. Those bound the
blast radius; they do not eliminate it, and no reading of them makes an untrusted
source safe to publish unreviewed. The human gate is the control.

*Agentic fetch is a transport, not a stage.* An agentic `fetch` — one that *decides
which* sources are worth reading and may follow leads, including via an agentic MCP
server behind the interface — is a permitted transport; kbforge cannot tell and must
not care. Two constraints bound it. It must be a **retriever, not an extractor**: it
returns source documents *verbatim*, each with a `ResourceAnchor`, and never its own
prose summary — interpretation is `synthesize`'s job (which reads only canonical
docs), and letting agent prose enter the canonical form breaks both provenance (§4.4
law 3) and no-op detection (unbounded volatility no `normalize` can strip). And the
**read-only** rule above is absolute no matter how capable the server is. Full
design (agentic retriever, refresh vs. discover, bootstrap):
[`design/2026-07-19-agentic-ingest-design.md`](design/2026-07-19-agentic-ingest-design.md).

**The SQL source connector, `kbforge-sql` (shipped, not core).** Any database
SQLAlchemy can reach becomes a source through one scoped query: one `SELECT`
per source defines the corpus, and each row (or grouped set of rows sharing an
id) becomes one canonical document. Because the fetch is a full snapshot
rather than an incremental one, the id set kbforge already holds from the last
published run is enough to derive deletions from this run's result — an id
that leaves the result becomes an explicit tombstone — which makes this the
first connector to emit them at all. Two guards keep a bad result from
emptying the bundle: an empty result fails the run, and a removal above
`max_removed_fraction` does too, until an operator reruns with
`KBFORGE_SQL_ALLOW_REMOVALS=<system>` — an environment variable rather than a
config key, because editing any config key moves the cursor slot and loses the
id set the deletion is derived from. Read-only here is a rolled-back
transaction plus the account's grants, not a proof: kbforge cannot tell
whether a configured SQL string has a side effect through a function call, a
procedure, or a dialect extension, the same limit `kbforge-mcp` has for a tool
it cannot inspect. Rationale and what remains deferred (incremental fetch,
relations between rows, deletion memory across a query edit) are in
[`design/2026-09-18-sql-source-connector-design.md`](design/2026-09-18-sql-source-connector-design.md).

### 4.2 Incremental contract

- `fetch(config, cursor)` where `cursor=None` means full backfill — this is the
  **bootstrap** path that first creates the KB. Refresh is the opposite: it re-runs the
  scheduled pipeline and lets core's `diff` (§7) detect change against the mirror,
  so it **cannot** bootstrap — over an empty mirror there is nothing to diff. Connectors
  stay bundle-blind either way; a feed-less refresh connector expresses its cursor as a
  `(native_id, content_hash)` manifest — keyed on `native_id` because that is the
  identity a connector *has* at fetch time, whereas `doc_id` only exists once
  `normalize` has run — so re-polls still reduce to only real change. See
  [`design/2026-07-19-agentic-ingest-design.md`](design/2026-07-19-agentic-ingest-design.md).
- The connector returns a new `Cursor`; the core persists it **only after** the
  whole pipeline run succeeds (so failed runs re-fetch — at-least-once semantics;
  normalize determinism makes replays harmless).
- Deletions must be **explicit tombstones** (`CanonicalDocument.deleted=True`).
  Absence from an incremental fetch never implies deletion; `FetchResult.complete`
  exists so rate-limited partial fetches don't trigger false "removed" diffs. This
  is enforced, not merely intended: `assert_fetch_contract` (§7) rejects a
  tombstone on an incomplete fetch before it ever reaches `diff`.
- `assert_fetch_contract` (§7) is the fetch-side law a connector's `normalize`
  output must satisfy, checked once per run, before `diff`:
  1. **Unique `doc_id`.** Two records sharing an id silently collapse onto one
     concept, last-write-wins, with nothing visibly broken.
  2. **Non-blank `native_id`.** A record without one cannot be cited — the
     fetch-side mirror of the §4.4 anchor-presence law.
  3. **No tombstone from an incomplete fetch** — the rule above, enforced.

### 4.3 Canonicalization laws (the load-bearing part)

`normalize()` must satisfy three laws. These are what defuse the noisy-diff risk
(main doc review: "SoR exports embed volatile fields; without normalization,
no-op detection fails and MR economics collapse").

1. **Determinism.** Same raw payload → byte-identical `CanonicalDocument`
   (stable key order, stable list order, normalized whitespace/encoding).
2. **Volatility exclusion.** Fields that change without meaning changing —
   export timestamps, view counters, `sys_mod_count`, ad-banner HTML — must not
   survive into the canonical form. `retrieved_at` lives on the anchor, which is
   excluded from the diff hash.
3. **Semantic sufficiency.** Everything synthesis is allowed to claim must be
   present in the canonical form — synthesis never reaches back to raw payloads.
   (Keeps the grounding contract checkable: claims trace to canonical docs,
   canonical docs trace to anchors.)

The core **enforces** law 1 mechanically: the test kit (§9) and an optional
runtime check normalize twice and compare hashes; a connector that fails is
rejected at registration in strict mode.

**The one thing that check cannot see.** Law 2 puts `retrieved_at` on the anchor
and the anchor outside the diff hash — so a `normalize` that called the clock
itself would produce a *different* document on the second pass and an *identical*
hash, and `assert_stability` would pass. The blind spot is structural, not a gap
to close: the hash excludes the anchor for good reasons. A connector with no
source-side mtime (an MCP source has none) is where the temptation to reach for
the clock in `normalize` is highest, and the only guard is a test that takes the
clock away between two `normalize` passes and requires the anchors to agree.
`kbforge-mcp` ships one.

**Why this cannot be deferred downstream.** Systems that index documents for
retrieval do deduplicate, but at the storage layer and on **byte identity** — hash
the incoming content, skip the write if it matches what is already stored. That
check is correct and nearly free, and on a real system-of-record export it
essentially never fires: serialization timestamps, collection ordering, and
rendered chrome differ on every pull, so the bytes differ, so the corpus is
re-stored and re-indexed in full on every refresh (and re-summarized, where the
index is LLM-generated). Volatility exclusion has to happen *before* the hash — at
ingest, inside the unit that knows which fields carry meaning, which is the
connector and nothing further downstream. That is why law 2 is a connector
obligation rather than a core utility, and why the no-op rule (§7) is stated over
`CanonicalDocument` and never over `RawRecord`. It is also the reason the no-op
rule is not merely a cost optimization: without it, every refresh presents as a
full-corpus change, and a human gate over a full-corpus change is not a gate.

### 4.4 Agent-facing artifact laws (the emit side)

§4.3 governs **ingest** (raw → canonical). These govern **emit** (canonical →
OKF concept), and carry the same status: load-bearing, mechanically checkable,
enforced at a fixed stage. They exist because the README's "agent-first" claim is
otherwise an *assumption about what happens after the MR merges* — kbforge is a
producer; the agent connects downstream via MCP and never touches this
architecture. These laws make the claim checkable.

**The serving contract we depend on (documented, not owned).** The main doc
§5.7 fixes the MCP read server's surface. Every affordance is powered by one of
three things in the artifact — naming them turns "serving is out of scope" into a
stated interface:

| MCP affordance | Powered by |
|---|---|
| `search_knowledge`, `list_concepts` — faceted browse | **frontmatter** |
| `related_concepts(id)` — graph neighbours | **resolvable links** + **anchors** |
| `whats_stale(area?)` — freshness | **frontmatter timestamps** |

kbforge guarantees the left column is satisfiable; it does **not** build the
serving layer — and deliberately does not require that layer to be an MCP server
we recognize. A context database that ingests the bundle (OpenViking and its kin)
is an equally valid consumer; it reads the same three artifact features under
different names. Enumerating the features rather than the API is what keeps the
serving side swappable: the laws are stated against *affordances*, so a bundle
that satisfies them is portable across serving implementations we have never
seen. `okfquery` — a sibling distribution in this repo, importing none of this
library — is a third consumer shape that is neither an MCP server nor a context
database: it loads a bundle into DuckDB and answers SQL. It reads the same three
features under a fourth set of names, which is the closest thing to evidence
this table has that enumerating features rather than an API was the right call.
The four laws are exactly "emit what those affordances read":

1. **Facet survival.** Every `structured` field synthesis relied on to make a
   claim appears as a **frontmatter key**, never only in prose. *Without it:*
   `list_concepts` / `search_knowledge` filters go dark (an agent asking "who owns
   app X" needs a structured answer, not prose to grep).
2. **Link resolvability.** Every cross-link **resolves** to an existing concept
   file (or is dropped, never dangling); meaning stays in the prose — OKF keeps
   links untyped, and we do not invent an edge vocabulary. *Without it:*
   `related_concepts` returns a broken graph, killing multi-hop reasoning.
   A dropped link is not lost for good: the pipeline rebuilds every published
   concept linking to a document the run deletes (so the dead link goes) or
   adds (so a link dropped while its target did not exist comes back).
3. **Anchor presence.** Every concept carries ≥1 `sources` entry in frontmatter
   (OKF §5.1), tracing to a canonical doc → a SoR. *Without it:* provenance and
   anchor-based `related_concepts`; the §4.3 grounding chain is only *useful* if
   it survives to the emitted frontmatter. A concept's `sources` may carry more
   than one entry: cross-source grounding (§7.1) lets synthesis cite documents
   resolved from *other* systems alongside the one that owns the concept's
   path, so this law's "≥1" was always the binding form of the requirement, not
   "exactly 1." The owning document's anchor is listed **first**, by
   convention — `_check_sources_shape` compares `sources` as a *set*, so the
   validator does not and will not enforce the order, which is exactly why it
   is written down here: order is what tells a reader which system owns the
   concept, without adding a field OKF does not have.
4. **Freshness legibility.** Every concept's frontmatter carries a machine-readable
   freshness stamp — `generated.at` (OKF §5.2), holding the anchor's
   `retrieved_at`. *Without it:* `whats_stale`, and the agent's ability to caveat
   a stale answer.

These four are the complete set for v0.1 of *this contract* (kbforge's own
versioning, not OKF's) — exactly what the serving affordances read,
no more (prose quality is synthesis's job, not mechanically checkable) and no fewer.

**The laws now speak OKF's vocabulary.** OKF v0.1 standardized only the artifact
shell, so laws 3 and 4 had to invent field names — `resource` for provenance,
`timestamp` for freshness. v0.2 makes provenance, trust, and lifecycle
first-class, and the laws now read its fields directly: law 3 checks `sources`
(§5.1), law 4 checks `generated.at` (§5.2). Nothing about what they enforce
changed; the encoding stopped being private. Two families v0.2 adds — `verified`
(§5.2) and `stale_after` (§5.5) — are deliberately not emitted yet, and neither
is `status: deprecated` (§5.4) in place of kbforge's hard delete; see
[`design/2026-08-08-okf-02-deferred-decisions.md`](design/2026-08-08-okf-02-deferred-decisions.md).
Not emitting them also means not letting a source emit them: `verified`,
`stale_after`, `usage_window`, `status`, `superseded_by`, `resource` and the
§10 Attested Computation keys are `OKF_RESERVED`, never facets, and the strict validator rejects a rendered concept
that carries one. `status` joined when OKF v0.3 §5.4 made a value outside
`draft | stable | deprecated` mean "not current": a source's own status column
(a product's `active`) would hide the concept from current-knowledge filters.

**What the runtime enforces vs. what the laws name.** The validators check what a
`ProposedChange` can decide alone, so two of the four run at reduced strength. The
reduction is deliberate and bounded, and stating it is the difference between a
checked claim and a slogan:

- **Law 1 is *well-formedness*, not *survival*.** The runtime check (slug
  `facet-wellformedness`) verifies that the facets present are filterable scalars
  or flat lists. It cannot verify the completeness direction — "a field the claim
  relied on must appear as a facet, not only in prose" — because that needs the
  source `CanonicalDocument.structured` synthesis read, which is not in a
  `ProposedChange`. Structurally impossible with the current inputs, not merely
  undecidable. Note the scope: the core checks presence of *the fields synthesis
  used*, never a fixed key list — which facet keys matter (owner, env, …) is a
  deployment vocabulary concern.
- **Law 3 checks anchor *presence*, not *validity*.** ≥1 anchor is required, but an
  anchor with empty identity fields still satisfies it. The grounding chain is only
  as strong as synthesis fills the anchor.
- **Law 2's confidence is contingent on normalization that does not exist yet.**
  Resolution is exact string membership, so it assumes links are already
  bundle-root-relative and normalized. A raw markdown cross-link
  (`../y/overview.md`, a `#section` anchor, a self-link) is not what it handles.
  Until the normalizing renderer lands, law 2 protects the *declared* `links`
  field under that precondition, not arbitrary body links.
  Part of that has since landed: the `## Related` section (§7.4) is a body
  carrier of `links` that `_check_related_section` binds to the projection.
  Other body links in a concept's prose are still unchecked.

Law 4 runs at full strength and additionally requires a timezone-aware stamp (a
naive one crashes `whats_stale`'s aware-minus-naive subtraction). Underneath the
four, a **projection↔files coherence** check runs first: the laws inspect
`concepts`, but the publisher writes `files`, so every non-reserved file must have
a projection and vice versa — otherwise a file ships unvalidated and
`run_validators == []` would be a false pass. The strict pass additionally binds
the OKF-owned keys by value (§7), because coherence binds path *sets* and the two
carriers are read by different consumers. A third binding under the same slug
requires `files` and `files_removed` to be disjoint: nothing else inspects
`files_removed`, so a path in both — the emit-side symptom of a duplicate
`doc_id` where one copy was tombstoned (§4.2) — would otherwise reach the
publisher as both a write and a delete with `run_validators() == []` still
reading clean.

**Named paths from reduced to full strength** (deferred, not blocking):

- **Law 1 survival.** Thread the source `CanonicalDocument.structured` into the
  validator so it can check that fields the claim relied on became facets.
- **Law 3 anchor validity.** Min-length constraints on `ResourceAnchor.system` /
  `native_id` / `content_hash`. A model-level constraint is acceptable here: an
  anchor with no identity is nonsensical to *represent*, unlike a law-violating
  but meaningful concept.
- **Law 2 link normalization.** Build the renderer that normalizes emitted
  cross-links to bundle-root-relative paths, and extract the links actually present
  in the rendered body rather than only the declared field.
- **Freshness sanity bound.** Law 4 rejects naive stamps but not future-dated ones.
  A "not in the future" check needs a clock, which the pure validator deliberately
  lacks — so it would live in the pipeline, if wanted.
- **Typed relations.** OKF keeps links untyped and we accept that. If a real
  multi-hop use case demands typed edges, revisit a governed private vocabulary
  (`depends_on`, `owned_by`) like the type vocabulary in §5.4 of the companion doc.

**Law 4 also dissolves the freshness-vs-human-gate tension.** The never-auto-merge
rule (a trust guarantee) seems to conflict with an agent's need for current data: a
CMDB owner change waits for MR review. But if staleness is *legible in the
artifact*, the agent (via `whats_stale`) caveats — "owner per CMDB as of 3 days
ago; update may be pending." Slow propagation becomes visible metadata, not a
silent correctness bug. Human gate intact, agent safe; no change to the rule.

---

## 5. Pluggy hookspecs

```python
# kbforge/hookspecs.py
import pluggy
from kbforge.models import (
    ConnectorInfo, Cursor, FetchResult, RawRecord,
    CanonicalDocument, ProposedChange,
)

PROJECT = "kbforge"
hookspec = pluggy.HookspecMarker(PROJECT)
hookimpl = pluggy.HookimplMarker(PROJECT)
```

### 5.1 `ConnectorSpec`

```python
class ConnectorSpec:
    """One plugin class per system of record."""

    @hookspec
    def kbforge_connector_info(self) -> ConnectorInfo:
        """Static self-description. Called at registration."""

    @hookspec
    def kbforge_validate_config(self, config: dict) -> list[str]:
        """Return human-readable problems ([] = ok). Called once per run,
        before any network I/O. Credential *presence* is checked here;
        credential *values* come from env/CI vars, never from the bundle."""

    @hookspec
    def kbforge_fetch(self, config: dict, cursor: Cursor | None) -> FetchResult:
        """Pull raw records changed since `cursor` (None = full backfill).
        Must respect rate limits internally; may return complete=False."""

    @hookspec
    def kbforge_normalize(self, records: list[RawRecord]) -> list[CanonicalDocument]:
        """Deterministic, volatile-free, semantically sufficient (§4.3).
        Pure function of its input: no network, no clock, no randomness."""
```

### 5.2 `PublisherSpec`

```python
class PublisherSpec:
    """Where proposals go. MUST NOT merge (§5.2)."""

    @hookspec
    def kbforge_publisher_info(self) -> ConnectorInfo: ...

    @hookspec
    def kbforge_validate_publish_config(self, config: dict) -> list[str]:
        """Problems with the publisher config ([] = ok). No network I/O."""

    @hookspec
    def kbforge_publish(self, change: ProposedChange, config: dict) -> str:
        """Open a review request (MR/PR). Returns its URL.
        MUST NOT merge. Must be idempotent per (branch_hint, content-hash):
        re-running a failed pipeline updates the same MR, never opens twins."""

    @hookspec
    def kbforge_open_request(self, branch_hint: str, config: dict) -> str | None:
        """Optional, read-only: the id of the review request open on
        branch_hint's branch, or None. Only --chunking and redo call it (§7.2);
        a publisher that does not override it cannot be used with either."""

    @hookspec
    def kbforge_published_paths(
        self, branch_hint: str, config: dict
    ) -> frozenset[str] | None:
        """Optional, read-only: the bundle-relative paths already published, on
        the target branch and on branch_hint's while its request is open. None:
        cannot tell. Asked before every publish (§5.4)."""
```

Three publishers ship in core: `dry-run` (default; writes to a directory),
`github` (pull requests) and `gitlab` (merge requests). All three implement
`kbforge_publish` and `kbforge_validate_publish_config`; none implements a merge
method, which is how §5.2's never-merge rule is enforced structurally rather
than by convention.

The two forge publishers sit behind a `ForgeClient` protocol whose methods name
intentions (`put_files`, `find_open_pr`) rather than REST endpoints, because the
forges decompose "commit these files" incompatibly — GitLab in one call, GitHub
in four. They are unconditional rather than gated behind an extra: both run on
stdlib `urllib`, so there is no dependency for an extra to install. Deliberately
absent, so their absence reads as a decision rather than an omission: labels,
reviewers and draft PRs; pagination in `find_open_pr` (a branch has at most one
open PR); rate-limit backoff (a run makes fewer than ten calls); and auto-merge,
which is excluded permanently rather than deferred.

Their offline tests inject a fake transport, which pins the request we intended
to make but cannot judge whether the intent was right — a real forge caught two
defects the offline suite structurally could not see. Hence `tests/test_forge_live.py`
(`--run-live`), which asserts through `gh`/`glab` rather than through kbforge's
own readers.

While a review request is open, a run sets the sync branch from the branch
itself rather than from the default branch, so successive runs accumulate into
one review request. When none is open the branch is rebuilt from the default
branch, so a merged or abandoned request leaves no stale *branch* behind.
The description accumulates with the branch: a run appending to an open request
reads its description back, parses kbforge's own sections, and merges this
run's summary in, per path and relative to the base (an addition later modified
is still an addition; one later removed drops out), replacing the notes only for
paths this run rewrote. Text kbforge did not render is not kept.

That is a property of the branch only, and emphatically not of the content.
The mirror advances after every successful publish, so a concept carried by a
request that is closed without merging is never re-proposed: the target repo
lacks it permanently. The same holds in reverse for a deletion — once published,
the doc is gone from the mirror, so a later tombstone is not even a removal.
Closing a kbforge review request without merging therefore discards its contents
for good. Abandon a request by merging it, or by resetting **both** the mirror
and the connector's cursor (`_load_cursor`/`_save_cursor` in `pipeline.py` keep
it in the state directory, at
`<state-dir>/cursor-<connector-name>-<config-digest>.json`, separate from the
mirror). Deleting the mirror alone is not enough for an
incremental connector: the surviving cursor still bounds `kbforge_fetch` to
records past it, so the next run can fetch few or no records, `ChangeSet.is_noop`
fires, and nothing is re-proposed. Only deleting both re-proposes everything
from scratch. `kbforge redo` (§7.2) is the one exception: it rolls the
last chunk of a chunked run back so the next run re-proposes it.

Deletions travel
as `ProposedChange.files_removed`, assigned by the pipeline rather than by a
synthesizer: deletion is structure, not prose, so a model cannot delete a
concept it dislikes.

Declined as scope, deliberately rather than by omission: rebasing the sync
branch when the default branch moves under an open review request (the branch
may go stale; the forge's own merge handles it, and conflicts are unlikely
because only kbforge writes concept files); inferring a deletion from a
document's absence (tombstones stay explicit — see §4.2); and flagging
non-kbforge commits pushed onto the sync branch in the review body (the README
documents the sharp edge instead).

### 5.3 Core-stage extension hooks (narrow, additive-only) — **not built**

Specified, not implemented: `hookspecs.py` defines `ConnectorSpec` and
`PublisherSpec` only, and `registry.build_registry` registers those two. Nothing
calls `kbforge_extra_validators` or `kbforge_run_observer` today, so a plugin
advertising them is silently inert. The shape below is the intended one; it is
recorded here so the §4.4 laws' "core, never additive" posture has something
concrete to contrast with.

```python
class PipelineHooks:
    """Observability + additive checks. Cannot veto-free the pipeline's own
    gates; a hook can only ADD failures, never remove them."""

    @hookspec
    def kbforge_extra_validators(self) -> list["Validator"]:
        """Contribute bundle validators run in CI stage: secret scan (gitleaks),
        PII scan (GDPR / contact-type concepts), external-URL link check, vocab
        conformance. Bundle-internal link resolvability is NOT an extra — that
        is §4.4 law 2, enforced core."""

    @hookspec
    def kbforge_run_observer(self, event: str, payload: dict) -> None:
        """Telemetry: stage timings, token spend (LiteLLM budget), diff sizes,
        no-op rate. Feeds the silent-staleness alerting from main-doc review."""
```

### 5.4 Registration and dispatch

Multiple connectors coexist. `build_registry()` returns one `PluginManager`
holding the in-tree built-ins, registered explicitly, plus every plugin advertising
the `kbforge.connectors` or `kbforge.publishers` entry-point group — installing a
distribution is the whole integration step.

Dispatch is **not** a fan-out. The CLI resolves a single connector by name and
`run` drives that one alone (§7), so `fetch` on Confluence never reaches
ServiceNow — no `subset_hook_caller` binding is needed, because no hook is ever
broadcast across connectors in the first place. Multi-source assembly is one
run per system of record, each with its own cursor and sync branch; a project
file (§7.5) is a loop of such runs, not a fan-out. That is what keeps the no-op
rule decidable from one run's inputs.

The **mirror is shared** across those runs, and cross-source grounding (§7.1)
*requires* that it is: drift is derived by reading the mirror whole, so a run
can only see another system's current hash if both write into the same
`--mirror`. Concretely, the supported layout is one `--mirror` for the whole
deployment, one `--state` directory, and a separate sync branch per system,
which the publisher derives from `branch_hint`. A project file has exactly that
layout under its `state_dir`, and no way to name another mirror (§7.5).

Cursor slots are keyed by connector name **and a digest of the connector's
config**, so a shared state directory cannot collide even between two instances
of one connector. Name alone is not enough and used not to be checked: a
generic connector's name is static while its `system` is per-instance config —
`kbforge-mcp` is named `mcp` and carries a configured `system` — so siblings
overwrote each other's slot. That silently crossed the connector-owned
`payload` between two systems, and once the slot began carrying `systems` it
was worse: an empty-fetch run inherited a sibling's scope and published that
system's concepts on that system's branch, the branch-per-system violation the
scoping exists to prevent. A slot written before this keying (0.8.0) is never
read: upgrading from that far back costs one full fetch. Nothing here fans out:
each run still fetches one system and publishes one system's concepts.

**Bundle paths carry the system**: `products:42` is
`concepts/products/42/overview.md`, so two systems can hold the same id (#42).
The system is a path segment, so the fetch contract rejects one that cannot be a
folder name. One collision is left: the stem rule folds `a` and `a.md` of one
system onto one path. The pipeline **aborts** with `[bundle-path-collision]`,
before synthesis, when two live documents claim one path, and that check is what
keeps links resolved by `doc_id` (§7.4) unambiguous.

**Bundles published before 0.18.0** have no system in their paths. Nothing would
ever update or remove those files, so new paths must not appear beside them:

- *The check.* A run with something to publish first asks the publisher what is
  already there (`kbforge_published_paths`). If any document of the run's
  systems, tombstones and backlog included, has a file at its old path and none
  at its new one, the run aborts with `[old-bundle-paths]`: after the no-op
  gates, so a no-op stays free, and before synthesis, so a refusal costs no
  tokens. An old path that is another known document's new path does not count;
  known includes what a reset source just forgot.
  It is asked every time and nothing is recorded, because a stored "already
  migrated" would outlive a dry run, a mistyped branch or a reverted migration.
  There is no override: the message names both paths, so a file can always be
  moved by hand. If both paths are published the run continues, since it updates
  the right file, and the review note names the probable old copy and how to tell
  whose it is. If the publisher
  cannot answer (no hook, a tree too large to list) the run also continues, and
  the review note and stderr say the check did not happen: refusing would stop
  every third-party publisher, new projects included.
- *The move.* `kbforge migrate-paths [--bundle PATH]` (`migrate.py`) moves a
  bundle in a clean git checkout. It needs no project, state or credentials,
  because each concept's first source is the document it was built from, and a
  file moves only if its path is exactly what kbforge gave that id. Two things
  change inside a file, `links` entries and `## Related` targets; the rest is
  kept byte for byte, so the review is renames plus link lines, and rerunning
  the command on the same commit reproduces it. Any other mention of an old path
  is listed, never edited. It is all or nothing, and commits nothing. Ids are
  file content, so a destination outside `concepts/`, through a link, under a
  name git reserves or already in use refuses the whole move. On a file system
  that ignores case, so do two folders whose names differ only by case; emptied
  folders go before new ones are made, or an old `Handbook/` would take in all of
  system `handbook`. A rerun repairs links to files that were moved by hand.

One release moved every project. A layout setting would have made every law, link
and companion support two layouts for good. Regenerating at the new paths costs a
model call per concept and shows a reviewer new wording instead of a move. OKF
§5.4's forwarding pages were left out: they double the file count and help only
links from outside the bundle.

*Known limit:* two mirrors publishing into one repository can see a false
refusal, when a new document's old path is a concept only the other mirror knows.
§7.1 already needs one shared mirror.

---

## 6. Example connector skeleton

```python
# kbforge_confluence/plugin.py
from kbforge.hookspecs import hookimpl
from kbforge.models import *


class ConfluenceConfig(BaseModel):
    base_url: str
    space_keys: list[str]
    token_env_var: str = "CONFLUENCE_TOKEN"   # name of the env var, never the value


class ConfluenceConnector:

    @hookimpl
    def kbforge_connector_info(self) -> ConnectorInfo:
        return ConnectorInfo(
            name="confluence",
            version="0.1.0",
            source_system="Atlassian Confluence",
            info_types=["runbook", "architecture-notes"],
            config_schema=ConfluenceConfig,
        )

    @hookimpl
    def kbforge_validate_config(self, config: dict) -> list[str]:
        problems = []
        cfg = ConfluenceConfig.model_validate(config)
        if not os.environ.get(cfg.token_env_var):
            problems.append(f"env var {cfg.token_env_var} not set")
        return problems

    @hookimpl
    def kbforge_fetch(self, config: dict, cursor: Cursor | None) -> FetchResult:
        cfg = ConfluenceConfig.model_validate(config)
        since = (cursor.payload.get("last_sync") if cursor else None)
        pages, watermark = _cql_pages_modified_since(cfg, since)   # handles paging
        return FetchResult(
            records=[_to_raw(p) for p in pages],
            cursor=Cursor(connector="confluence", payload={"last_sync": watermark}),
        )

    @hookimpl
    def kbforge_normalize(self, records: list[RawRecord]) -> list[CanonicalDocument]:
        docs = []
        for r in records:
            page = json.loads(r.payload)
            docs.append(CanonicalDocument(
                doc_id=f"confluence:{page['id']}",
                title=page["title"].strip(),
                text=_storage_format_to_markdown(page["body"]),  # strips macros,
                structured={"space": page["space"]["key"],       # view counters,
                            "labels": sorted(page["labels"])},   # volatile HTML
                relations=sorted(_extract_page_links(page)),
                anchor=_anchor(page, r),
            ))
        return docs
```

---

## 7. The core pipeline (fixed order — this IS the standard)

```python
# kbforge/pipeline.py — shape of the run loop; see the module for the real thing
def run(connector, publisher, *, config, mirror, state_dir, publish_config,
        synthesizer=None) -> NoOp | Aborted | Published:
    problems = connector.kbforge_validate_config(config)
    if problems: raise ConfigError(...)                       # fail fast, no I/O

    result = connector.kbforge_fetch(config, load_cursor(state_dir, name))
    docs = connector.kbforge_normalize(result.records)
    assert_stability(connector.kbforge_normalize, result.records)  # §4.3 law 1
    assert_fetch_contract(docs, complete=result.complete)      # §4.2 fetch contract
    changeset = diff(mirror, docs)

    if changeset.is_noop:
        return NoOp()                                         # no MR. ever.

    proposal = synthesizer.synthesize(                        # LLM stage; grounding
        changed_docs, changeset, existing_paths,              # contract lives here,
    )                                                         # scoped to changed

    failures = run_validators(proposal, existing_paths)       # strict OKF + §4.4
    if failures: return Aborted(failures)                     # laws, core only

    url = publisher.kbforge_publish(proposal, publish_config) # opens MR; never merges
    save_cursor(state_dir, result.cursor)                     # only on full success
    return Published(url=url)
```

`assert_fetch_contract` runs on `normalize` output rather than raw records —
`doc_id` is what the mirror keys on, and a tombstone only exists post-normalize.
Two things it deliberately leaves unchecked, so a reader does not credit it with
more than it does: it cannot confirm a fetched document is verbatim, since core
has no independent access to the source and so cannot distinguish a returned
document from an agent's summary of one — it closes the *identity* half of
retriever-not-extractor (§4.1), leaving the *verbatim* half a contract
obligation on the connector. And it does not make `normalize` clock-purity
checkable: `assert_stability` compares `content_hash`, which excludes the
anchor by design (§4.3 law 2, so `retrieved_at` doesn't make its own hash
circular), so a `datetime.now()` called inside `normalize` hashes identically
on both passes and passes that gate.

**One connector per run**, not a registry fan-out: the CLI resolves a single
connector by name and calls `run` with it, so multi-source assembly is a
deployment's business (run kbforge once per system of record, each with its own
cursor and sync branch, over one **shared** mirror — see §5.4 for the layout,
and §7.1 for why grounding requires the sharing) rather than the core's. That
keeps the no-op rule and the branch-per-system model decidable from one run's
inputs. The project layer (§7.5) declares those runs in one file and makes one
call to `run()` per source; it does not change what one call does.
Cross-source grounding (§7.1) does not weaken this: a run still fetches exactly
one system and publishes exactly one system's concepts. Grounding only lets
synthesis *cite* documents another run already put in the mirror — it never
fetches across systems, so branch-per-system stays decidable from one run's
inputs.

Everything main-doc §5.3 requires falls out of the seams: change-scoped updates
(diff drives synthesis scope), no-op detection (`is_noop` gate — restated, not
weakened, by grounding drift; see §7.1), grounding (synthesis reads only
canonical docs, emits `sources` = anchors), reviewability (`ChangeSummary`
becomes the MR body), and the security split (fetch stage holds credentials but
no external action; publish stage acts but holds no SoR access).

The §4.4 artifact laws are checked inside `run_validators` as **core** validators —
never the additive `kbforge_extra_validators` hook (§5.3). They are trust guarantees
of the standard, so making them opt-in would make them optional — the same posture
as the no-op and never-auto-merge rules. `synthesize` is a stage backed by a
`Synthesizer` object injected into `run` — `StubSynthesizer` by default,
`LLMSynthesizer`, `DescribeSynthesizer` (§7.3) or `TopicSynthesizer` (§7.6)
optionally; when the LLM is
used, it writes prose inside a kbforge-owned frame, and you *check* its
output against the laws, you do not trust it to emit them (same posture as
`assert_stability` for §4.3 law 1). A concept
that violates any law fails the run; no MR opens for a non-conformant artifact.
The LLM synthesizer is deliberately minimal — one canonical doc → one concept, a
per-concept token budget, oversized sources truncated with a `grounding_notes` flag,
the model reached through Pydantic AI's LiteLLM provider (so OpenRouter and a
self-hosted gateway share one config path), and `--llm-set instructions=...`
appended to its fixed prompt, never replacing it. Editing `instructions` alone
re-synthesizes nothing: a new prompt reaches a concept only when something it is
built from changes (the no-op rule; §7.3 takes the same posture). Deferred to
later increments: a faithfulness judge (a second pass verifying each prose claim traces to the source),
multi-doc merge/split, and recursive chunking for sources beyond the context window.
Law 2 is checkable purely within the
proposed bundle plus `main` — no network, no running MCP server. Fields are
permissive by design — the validate stage is the single accountable gate for the
laws, so a violating concept is constructed and reported, never rejected at
construction. `run_validators` therefore runs a **projection↔files coherence** check
before the per-concept laws (`_check_projection_coherence`): because the gate is the
single point of accountability, it must also catch the producer *omitting* a
projection for a file it ships — otherwise the gate is bypassed by silence, not by a
detectable bad emission.

### 7.1 Cross-source grounding

A subject documented in three systems otherwise produces three near-duplicate
concepts, each citing one system and blind to the other two. Cross-source
grounding keeps concept identity exactly as it is — one **owning** document
still alone determines a concept's path — but lets synthesis additionally read
**grounding** documents from *any* system, write a body informed by them, and
cite them in `sources` (§5.1, and law 3 above). Attribution becomes honest
across systems without concept identity moving. Promoting a grounding document
to co-owner (many documents collapsing onto one concept) is deliberately not
this: that is the *inverse* of the injectivity property the fetch-side law and
the `native_id` slug exist to guarantee, and is deferred until cross-system
subject resolution has proven robust here.

**`relations` is not the channel.** `synthesize.concept_path` turns `relations`
into `links` — a law-2 concern about *navigation between concepts*. Grounding
turns into `sources` — a law-3 concern about *provenance of this concept's
content*. Conflating them would make a citation out of a cross-reference, so
grounding gets a separate channel rather than a widened one.

**Declaring grounding: two sites, one consumption path.** Both reduce to the
same thing before synthesis sees anything:

```
grounding_ids(D) = D.grounded_by ∪ subject_map.get(D.doc_id, [])
```

- `CanonicalDocument.grounded_by: list[str]` — a default keeps every existing
  connector valid. Ids are **fully qualified `doc_id`s**, always, with no bare
  form accepted, even for same-system grounding. A bare form would have to be
  told from a qualified one by looking for a colon, and a `native_id` may
  contain one — `notes:draft.md` is either the document `draft.md` in system
  `notes` or a local file literally named `notes:draft.md`. Guessing between
  them is exactly the inference protocol-first mapping (`kbforge-mcp`) already
  refuses. This is also why `relations` cannot simply be widened to carry
  grounding: `local_files` already coerces every relation entry to its own
  system, so an existing relation containing a colon would change meaning
  under any new parsing rule. `local_files` reserves `grounded_by:` in
  frontmatter so it does not sweep into `structured` and then into facets.
- The **operator subject map** — a YAML file naming groupings from outside any
  connector, for systems of record whose documents cannot be edited. Map
  values and keys must both be fully qualified `doc_id`s; there is no emitting
  connector here to imply a system, so a bare id is a `problems_for()`-style
  config error, reported before any fetch, never discovered halfway through a
  run. Passed as `kbforge run --grounding PATH` — a **pipeline-level** flag,
  not `--set`: `--set` is connector config, and a connector must not know
  other systems exist, since `normalize` is pure and a connector reaching for
  a foreign system's ids would make it not so. The map is applied in the
  pipeline and **never merged into `docs`**: if it were, `commit()` would
  write config-dependent content into the mirror, and editing the map would
  mark documents modified for a reason that has nothing to do with the
  source. Drift in the map is still detected (below) — just not through the
  mirror's own change detection.

  ```yaml
  max_grounding_docs: 5        # optional; default 5, must be at least 1
  grounding:
    confluence:1234:           # an OWNING doc_id
      - servicenow:SVC0042     # the doc_ids it is grounded in
  ```

  Unknown top-level keys are rejected, so a typo is a config error rather than
  a silently empty map.

Whether a declared id **resolves** is a different question from whether it is
**shaped** correctly, and only shape is fatal: a key or value naming a system
that has not synced yet is dropped with a `grounding_notes` note, exactly as an
unresolvable value is. Making keys fatal while values are tolerated would
punish the same condition twice depending on which side of the map it fell on.

**Resolution** happens once, in the pipeline, against `mirror_docs ∪ docs`,
preferring `docs` when both carry an id — this run's copy is the fresher one,
and its hash is what the sidecar records. Then: self-reference is dropped
silently; an unresolvable id is dropped with a note (the target may live in a
system that has not synced yet, and failing the run would make one source's
sync depend on another's — exactly what one-connector-per-run exists to
prevent); a tombstoned target is dropped, same as a removed link target — though
**from the following run**, not this one, since `load_all` never returns a
tombstone and the pipeline filters this run's own tombstones out of the
resolution index, so a target deleted in this run still resolves against its
still-live mirror copy and is cited one last time, and is simply *not found*
once the mirror advances (the tombstone branch in `grounding.resolve` is
unreachable from the pipeline and kept as a contract for direct callers);
fan-in is capped at `max_grounding_docs` (default 5, a pipeline-level config key
because resolution happens in the pipeline, not in `LLMConfig` beside
`max_source_chars`, which governs prompt size rather than provenance — and
which the grounding documents **share as one budget, split evenly**, so a
grounded prompt stays bounded by `2 x max_source_chars` however many documents
ground it, rather than growing to `(1 + max_grounding_docs)` times an
ungrounded one) —
**deterministic**, sorted by `doc_id` and never the model's choice, since an
LLM picking which sources to cite would be an LLM editing provenance;
deduplication is by resource string (`anchor.url or f"{system}:{native_id}"`),
**including against the owning anchor**, because dropping self-reference by
`doc_id` alone is not enough when two distinct `doc_id`s share a `url`.
Resolution is a pipeline responsibility, never a synthesizer one: a
synthesizer that chose its own sources would be choosing its own provenance.

**Staleness is derived, never written across connectors.** A concept grounded
in another system's document goes stale when that document changes in the
*other* system's run — and that run must not touch the owning system's
concepts, or branch-per-system review dissolves. No dirty flag is needed: the
mirror is shared and read whole, so any run can already see another system's
*current* hash. The only missing fact is what that hash was **when this
concept was last built**, which a sidecar under `mirror/_grounding/<slug>.json`
records (one JSON object per grounded owning document, keyed by the same slug
`mirror` uses for the document itself — `load_all` globs `mirror/*.json` at the
root, so the `_grounding/` subdirectory is invisible to it). The sidecar is
written by the **pipeline**, not `mirror.commit()`, immediately after a
successful publish — `commit()` takes only documents, and grounding sets are
pipeline state. It lives in the mirror rather than beside cursors because it
describes *what was published last time*, which is the mirror's whole job, and
because the same `rm -rf` that resets a mirror must reset this, or the two
drift apart.

A sidecar is written through a temp file in the same directory and read
defensively: an unreadable one counts as *never grounded* rather than raising.
It records what a past run did, and the repair — republish and rewrite it — is
exactly what the never-grounded answer produces, whereas raising would wedge
every later run on the shared mirror permanently, since nothing on the failing
path ever reaches the delete below.

The sidecar is **deleted, not merely skipped**, when a document's grounding set
becomes empty and when its owner is tombstoned: not writing a file does not
remove the one already there, and a stale sidecar re-synthesizes its document
on **every** run forever (drift rule 3 below fires permanently against a
recorded set that no longer applies).

Scoping the scan is not derivable from the connector: `kbforge_connector_info()`
returns a **static** name, while a generic connector's `system` is
**per-instance** — `kbforge-mcp` is named `mcp` and carries a configured
`system`, so a name-keyed scope would be wrong for exactly the connector that
motivated this design. The pipeline scopes instead by the run's own output,
`{d.anchor.system for d in docs}`, falling back to `Cursor.systems` — a
core-owned field the pipeline stamps on every save, distinct from the
connector-owned `payload` — when this run's fetch is empty. The fallback is
what makes drift work for an incremental connector at all: drift exists to
republish when the owner's own source did **not** change, so the runs that
need it most are exactly the ones whose fetch carries nothing, and for those
`docs` names no system. It is a fallback, not a union: unioning would let a
reconfigured connector keep scanning a system it no longer owns.

The same scope binds three sites, and all three must have it — the drift scan,
`referrers`, and `existing`. Grounding requires one shared mirror, so each of
them now sees every system's documents. Scope one and not another and the
asymmetry is worse than scoping none: an unscoped `referrers` pulls another
system's concept into this run, and the scoped `existing` then strips every one
of *its* links as dangling under law 2 and republishes it on this run's
branch — `branch_hint` comes from the first item, and a deletion-only run has
no other.

On a later run, a mirror document whose `anchor.system` is in scope and which
is not already selected by this run's own diff is re-synthesized when any
holds: (1) a recorded grounding hash differs from that document's current hash
in the mirror; (2) a recorded id is now absent or tombstoned; (3) the current
*resolved* grounding set differs from the recorded key set — this is what
catches an edited subject map, and a `grounded_by` edit that a connector's
`content_hash` does not cover (`grounded_by` is deliberately **not** added to
`canonical.content_hash`'s payload for this reason: that payload is an
explicit allowlist, and adding a key would change every document's hash and
re-synthesize the whole mirror on first upgrade — rule 3 exists precisely so
the hash does not have to carry this). Rule 3 compares sets **after
resolution**, not as declared: a declared id that never resolves — a system not
yet synced, a typo — would otherwise be permanently absent from the recorded
side and permanently present on the declared side, re-synthesizing the
document on every run forever; that is the same failure the sidecar deletions
above prevent, from the other direction — what is recorded and what is
compared must be built by the same rule.

**Mutual grounding converges**, which is not obvious and is worth stating:
drift is keyed on the *source document's* `content_hash`, and re-synthesis
never changes that — it changes a concept, not a document. So A grounded in B
and B grounded in A rebuild at most once each, rather than ping-ponging
forever.

A document selected by both the drift scan and the pre-existing `referrers`
mechanism (§7, tombstone-driven re-synthesis) is deduplicated once, after both
expansions, before either feeds the synthesizer or `summary.sources_changed` —
`referrers` filters on "not already changed," which knows nothing about drift,
so the two can select the same document.

**The no-op rule, restated, not weakened.** §7's rule ("if `ChangeSet.is_noop`,
return `NoOp()` before synthesis") is a stated trust guarantee. Grounding drift
means a concept can need rebuilding when **nothing this connector fetched
changed** — returning `NoOp()` there would publish a lie by omission, since the
concept's own grounding moved. The invariant is therefore *a run synthesizes
only when something a concept is built from has changed*; today that is only
the owning document, and grounding adds grounding documents to that set. What
must not happen — synthesis for a concept nothing built it from has touched —
still cannot. The cost is real and stated plainly: the cheap no-op path returns
before the mirror is ever loaded, but detecting grounding drift needs mirror
state, so where grounding is declared or a sidecar exists from before, the load
moves ahead of the gate and a no-op run stops being free. Two things bound
that: the scan runs only when the synthesizer grounds, and only when
`mirror/_grounding/` is non-empty or something is newly declared — a directory
listing, not a mirror load, so the cost is proportional to grounding actually
being *used*, and a deployment that declares none keeps today's cheap no-op.
Where grounding is in use, every run pays O(mirror); a denormalized
`doc_id → content_hash` index would cut that to two small reads, but it can
disagree with the slots it summarizes, so it is not built until the cost is
measured and real.

**Emission.** `sources=[doc.anchor, *(g.anchor for g in grounding)]` is the
only change to `assemble()`; the owning-anchor-first convention is documented
under law 3 above. `ChangeSummary.sources_changed` is unchanged by grounding: it
carries the owning anchor of every document this run synthesized, so a grounding
anchor never appears there merely for being cited. Note that this is *not* the
same as "what this run fetched" — it never was. `assemble` appends one anchor
per rendered item, and items include documents pulled from the mirror by the
drift scan and by `referrers`, whose own sources this run did not fetch.

**The stub does not ground.** `StubSynthesizer` renders the canonical text
verbatim; citing a grounding document whose content never reached the body
would make `sources` claim a provenance the artifact does not have. Grounding
is therefore a **capability**, described by a second protocol rather than a
widened `Synthesizer`:

```python
class Synthesizer(Protocol):        # unchanged since 0.7.0
    def synthesize(self, changed_docs, changeset,
                    existing_paths=frozenset()) -> ProposedChange: ...

class GroundingSynthesizer(Protocol):
    grounds: bool
    def synthesize(self, changed_docs, changeset, existing_paths=frozenset(),
                    grounding: dict[str, list[CanonicalDocument]] | None = None,
                    ) -> ProposedChange: ...
```

Widening `Synthesizer` itself does not work, and a type checker is what
surfaced why: adding *either* `grounds` or the `grounding=` parameter to it
makes that member structurally required, so every synthesizer written before
0.8.0 stops being assignable — the exact population this split exists to keep
working. A protocol cannot express "a method that may or may not accept this
keyword," and a `Synthesizer`-typed caller invoking `.synthesize(...,
grounding=x)` against a pre-0.8.0 implementation really would raise
`TypeError` — the mismatch is a genuine bug, not checker pedantry. The pipeline
therefore guards on the runtime `grounds` flag and casts to narrow at the
single call site that passes `grounding=`; nothing declares conformance to
`GroundingSynthesizer`, which is satisfied structurally by having the
attribute and the parameter. `StubSynthesizer` keeps its 0.7.0 signature
exactly and sets `grounds = False`; the pipeline skips the whole drift scan
when `grounds` is `False`, since otherwise a stub run would re-synthesize a
document to produce a byte-identical file.

**Untrusted content, one system wider.** Grounding lets text from system B
reach a concept owned by system A — widening an existing surface (a source
document has always been untrusted input to synthesis) in a direction a
reviewer may not expect, since the concept's path and primary citation both
say "A." What bounds it is unchanged: kbforge owns the structural frame, the
model writes prose *inside* it, and `links`, `sources`, and `generated` are
assigned by kbforge from resolved anchors, never taken from model output. A
grounding document that contains instructions can therefore influence wording;
it cannot introduce a citation, a link, or a path, and the §4.4 laws check the
projection built from anchors the pipeline resolved. The honest residue: prose
in a concept owned by A can be shaped by B, and only the `sources` list
discloses that B was consulted — the reason the owning anchor is listed first
and the reason grounding is declared rather than inferred.

No new validator law is required: `_check_sources_shape` and
`_check_carriers_agree` already handle a multi-entry `sources`, since
`_expected_resources` maps every anchor, not the first.

**Grounding rules.** The subject map above names ids that must be known in
advance; a rule instead grounds a concept in whatever documents in the mirror
match a pattern, so evidence that arrives run by run — a web article naming a
product, a market report touching an application — can ground it without ever
being enumerated up front. Rules live in the same grounding YAML, keyed
`rules:`, and select owners by `for` (`type`, `system`, and/or `doc`, ANDed),
candidates by `from.system`, and relevance by `match`: phrases with `{field}`
placeholders (a list gives one phrase per entry; two lists in one phrase give none)
filled from the owner's facets or the reserved `native_id`/`title`,
matched case-insensitively on word boundaries against a candidate's title and
text:

```yaml
grounding:
  local:applications/ev-traction.md: [web:@www.bosch-semiconductors.com/stories-and-events/eg120]
rules:
  - for:   {type: product}
    from:  {system: web}
    match: ["{native_id}"]
    newest: 3
    by: published
  - for:   {doc: [local:applications/ev-traction.md]}
    from:  {system: web}
    match: ["traction inverter", "SiC MOSFET"]
    newest: 5
```

A rule is declared by the concept it grounds and evaluated deterministically
in the pipeline over the mirror, never by the search that found a candidate or
the system that fetched it: a URL found by both a curated list and a search
can only carry one system's stamp under a search-side rule, and a system-side
rule ("newest N docs of system X") forces one system per search and collides
two systems sharing a URL at the bundle-path abort. Selecting by rule over the
shared mirror avoids both — a document's origin is irrelevant to whether it
grounds something, so one `web` system keeps working under any number of
rules.

A run indexes which documents hold the words the rules look for, and runs the
exact pattern on those alone (`MatchIndex`). The index may only skip a document
the pattern would not match; which characters count as equal is `re.IGNORECASE`'s
answer, checked over every code point.

Explicit grounding still resolves first, under `max_grounding_docs` as before;
rule matches come on top, each rule capped at its own `newest` (default 3),
ranked newest-first and deduplicated against the explicit set — a hand-picked
source is never crowded out by news. Rank is by the rule's `by` date facet
when given and parseable, else by when kbforge first saw the document,
recorded once per document in `mirror/_first_seen/` beside `mirror/_grounding/`
— except that a document committed in the *same* run as the owner a rule is
ranking (one connector emitting both, or a same-system rule) has no first-seen
record yet and is dated by that run rather than left undated, so a later,
unchanged run still ranks it the same way and stays a no-op. The drift sidecar
under `mirror/_grounding/` does the staleness work unchanged: a newly matching
or edited document changes the recorded set or hash and the owner
re-synthesizes on its own run; rules need no staleness mechanism of their own.

See `docs/design/2026-09-18-grounding-rules-design.md` for the full rationale
— why matching is deterministic text rather than semantic, why recency falls
back to first-seen, the validation rules, and what's deferred (reader-provided
dates, more `from` keys, a semantic link proposer).

### 7.2 Chunked review

`kbforge run --chunking <file>` (`max_concepts`, optional `group_by`) caps how
many concepts one review request carries. When a run's added, modified and
drifted documents exceed the cap, `run` admits one chunk (whole `group_by`
groups in key order, split by `doc_id` only when one group exceeds the cap),
synthesizes and publishes only that, and commits only that to the mirror; the
rest stays visible to `diff`. Added and modified documents are admitted first
against the full cap; grounding-drift documents then fill the remaining room.
Removals are always admitted. Everything past admission sees the world as it
will be once the chunk merges: a link to a backlog concept is dropped under
§4.4 law 2, and restored when its target is admitted by rebuilding the
published referrer. The cursor is held until the final chunk. While a
non-final chunk's request is open, `run` returns `Waiting` before fetching,
using the publisher's optional read-only `kbforge_open_request` hook; a
publisher without it is refused under `--chunking`. A final chunk's request
stays open to small follow-ups, but a change that would leave a backlog also
returns `Waiting` (after the diff, before synthesis) while any recorded
request is open. `<state>/chunk-<connector>-<digest>.json` records the last
chunk, merged with every earlier run published into the same still-open
request, and `kbforge redo` restores the mirror files and cursor it recorded,
so a closed request can be re-proposed. Redo must run before the next `run`:
a run after closing proceeds to the next chunk, and closing alone discards. An
unchunked run that publishes deletes the instance's chunk record, so a later
`redo` can never roll back to a record left over from chunked days. Rationale:
[`design/2026-09-19-chunked-review-design.md`](design/2026-09-19-chunked-review-design.md).

### 7.3 The describe synthesizer

`kbforge run --synthesizer describe` (`DescribeSynthesizer`) keeps the stub's
body byte-for-byte and asks a model for exactly one thing: a one-sentence
`description` (OKF §4.1) — the field `okfquery index` and any snippet/preview
consumer actually read, and the one thing a verbatim stub concept never had.
It is a synthesizer, not a `--describe` flag on `stub`: one CLI choice keeps
one settings namespace (`--llm-set`) per behavior, and `stub` stays the
offline, LLM-free baseline unconditionally. `LLMSynthesizer` is not a
substitute — it rewrites the body, so a table or a verbatim report is
paraphrased or dropped, which is exactly what stub concepts exist to avoid.

`tags` come from a configured vocabulary two ways: deterministic keyword
matching (`tagging.keyword_tags`, pure, no cache — cheap enough to run on
every render) and, optionally, the model choosing among the vocabulary's
keys. Both draw from one vocabulary so a deployment's tags stay filterable
across sources regardless of which path assigned them. The vocabulary
constrains **model** tags only: source tags are the source's own data, and
keyword tags are drawn from the vocabulary by construction, so nothing there
needs re-checking.

Model output — `description` and the model's tags — is cached in
`mirror/_described/`, keyed by the document's `content_hash`, but a matching
hash is not by itself a hit: the cached model tags must also be a subset of
the *currently* allowed tags (narrowing `tags_vocabulary` or turning
`model_tags` off makes a previously-valid record a miss), and the stored
description must still pass the current description checks (non-blank, one
line, `len <= description_max_chars`). Both checks re-describe a cached
concept on its next render rather than ship a description or tag set no run
of the current config could produce. Two things deliberately do *not*
invalidate the cache: editing `instructions`, and switching `model`. The
no-op rule already means "the source did not change"; re-describing on every
config edit would make a cache that saves no model calls on the runs that
matter (referrer/arrival/drift re-renders, which are the majority of what
`describe` costs money on) — the same posture `LLMSynthesizer` takes toward
its own prompt. `generated.by` follows the same split: `actor_for(model)` on
a miss, the record's stored `actor` on a hit, so a model switch does not
relabel descriptions the previous model wrote.

Vocabulary membership and the length/single-line checks are enforced inside
the synthesizer (an output validator, retried, then `SynthesisError`), never
promoted to a §4.4 law: a law is unconditional core, and `tags_vocabulary` /
`description_max_chars` are deployment config — making a law depend on
config would make it optional, the posture §4.4 exists to rule out.
`SynthesisError` ends with the model's last retry reason (field path and
message only, never the model's own input, which could echo an entire
rejected body back).

The pipeline writes a `_described/` record after a successful publish, and
only for a concept whose record's `doc_id` matches the document it was built
for — a synthesizer does not get to write another concept's mirror state. A
rebuild that produces no record (a referrer or arrival rebuilt by another
synthesizer) deletes any stale one instead of leaving it behind, and a
tombstone deletes it outright, for the same reason the grounding sidecar is
deleted rather than left stale: a record describing a concept that no
longer ships its text is worse than no record.

`tags` is a kbforge-owned frontmatter key with a projection counterpart, the
same as `links` and `generated.at` — see "the dual-carrier rule" in
CLAUDE.md. Shipped tags are the sorted union of source tags, keyword tags,
and model tags.

**Deferred**:

- Keyword tags for every synthesizer, not just `describe` — worth doing if
  keyword tagging proves useful on its own; needs a pipeline-level
  vocabulary rather than an `--llm-set` key.
- Re-describing on an `instructions` or `model` change: a config fingerprint
  in the sidecar and a drift rule like grounding rule 3.

### 7.4 Editorial links

`kbforge run --links links.yaml` declares links that no source's data carries:
two taxonomies with no join key, or a requirement that closes a gap on another
slide. It is a pipeline flag, not connector config, for `--grounding`'s reason:
a connector must not know other systems exist (`normalize` is pure). Links
*implied* by shared tags or facets are deliberately not declared or
materialized here. OKF §3.1 puts such views on the consumer, so
`okfquery related` derives them at query time. It is always current, with no
mirror state, no drift and no every-pair rule evaluation to keep fresh.

```yaml
links:
  planning_deck:gaps/redundant-supply:
    - to: db_apps:applications/777
      note: the application this gap is about
      symmetric: true
    - planning_deck:requirements/diagnostics   # one-way, no note
```

An entry is a plain `doc_id` or `{to, note?, symmetric?}` (`extra="forbid"`,
so `symetric: true` is an error, not a one-way link). Keys and targets must be
qualified `doc_id`s, for §7.1's reason. A `note` is one line and renders after
the link; a symmetric entry's note renders on both sides. `links_problems`
rejects bad shape, self-links and duplicates before any fetch. A reference to a
document not in the mirror is not an error. Its system may not have synced
yet, it may be in this fetch but deferred to a later chunk, or it may have been
deleted, so the run drops the link with a review note that names all three
(`<path>: link to <id> (links.yaml) was dropped: its target is not in the
bundle …`), and the link appears once the target does. A project file passes
every source the same `links` (§7.5). In flag mode, a run without `--links`
strips its system's editorial links, as a `links.yaml` edit would, so every
run sharing a mirror must pass the same file.

**Resolution is by `doc_id`**, over `by_id` (the whole mirror overlaid with
this run, tombstones removed), as grounding resolves. A concept's declared
links are its connector `relations`, its `links.yaml` targets, and the reverses
of symmetric entries that name it. Those that resolve become the `relations` of
the copy the synthesizer receives, and their paths join `existing`, so
`assemble` and law 2 accept a cross-system target unchanged. Resolution by id
is unambiguous because `bundle-path-collision` (§5.4) guarantees one live
`doc_id` per bundle path across the whole mirror. What scoping `existing`
protects against is resolution *by path*, which this is not. The old abort on
a relation that crosses out of its system is therefore lifted, for connector
`relations` and `links.yaml` alike. Keeping it for relations would make the same link legal or
fatal depending on where it was declared. A same-system relation whose target
is missing is still dropped silently, as before. A missing `links.yaml` target
gets the note above, and so does a missing cross-system relation, as
`(relation into system <system>)`, so a relation the abort used to protect
never vanishes silently. Links reach the synthesis copy only, never the mirror:
`commit()` receives the connector's own documents, so no config-dependent
content lands there (§7.1's subject-map rule).

**`## Related`.** OKF §6.1 links are markdown in the body, and the prose around
them says what kind of link it is. kbforge's `links` frontmatter is a producer
extension a generic reader never follows, and it cannot say *why* two concepts
relate. So after synthesis the pipeline appends, to every rendered concept
whose projection has links, a section headed by the marker
`<!-- kbforge:related -->`. It has one line per link, in `links` order, with
the target's title as link text, a bundle-absolute path (`/concepts/…`, §6.1's
recommended form) and the note after an em dash. The pipeline renders it rather
than the synthesizer because it is frame, not prose: every synthesizer, a
third-party one included, gets the same section, and none can forge it. The
section is a second carrier of `links`, so `_check_related_section` binds it to
the projection. The targets after the **last** marker must equal
`concept.links`, and a concept with no links must have no marker. The marker
counts only as a whole line, so a title or prose line that merely contains its
text is not a section, but a source body with a line that is the marker alone
fails loudly instead of shipping ambiguous links. Titles and notes are escaped,
so neither can add a body link the projection does not carry. Titles can go stale by design. A retitled target shows its old
title in referrers until they are next rendered, because OKF readers follow the
path, not the text, and rebuilding every referrer for a cosmetic change is not
worth it. Existing bundles, `local_files` relations included, gain the section
as each linked concept is next rendered; nothing is rewritten to add it.

**Upkeep.** A same-system connector relation already stays current through
`referrers` and `arrivals` (§7). Every other link is **managed**: editorial,
or crossing into another system. `mirror/_links/<slot>.json` records a
concept's managed links with their notes, as last published. It is written
after a successful publish whenever the concept *declares* a managed link, even
when none resolved and the record is empty. It is deleted when nothing managed
is declared and when the owner is tombstoned. The empty record is grounding's
rule again. A concept whose only link was unresolvable at publish must still be
rescanned when its target arrives, and the sidecar is what trips the scan. The
scan runs when `--links` is given or `_links/` is non-empty (a directory
listing), so a deployment with neither pays nothing. It rebuilds a mirror
document of this run's systems whose managed set (targets and notes) differs
from its record. That covers a `links.yaml` edit, a note included; a target
added or tombstoned by another system's run; and a symmetric reverse owned
elsewhere. The referrer is always rebuilt on its own system's run, never on
the other system's branch. Titles are not compared, so a retitle does not
drift. Rebuilding never changes `relations`, the mirror or `links.yaml`, so it
converges. A concept in both grounding drift and link drift is rebuilt once,
with the grounding note. Unlike grounding drift, link drift runs under every
synthesizer, because links are frame. `describe` rebuilds from its
`_described/` cache with no model call, while `llm` re-synthesizes the body,
as referrers and arrivals already do.

**The no-op rule gains a clause, not an exception.** `links.yaml` and other
systems' documents are now things a concept is built from, so `run` returns
`NoOp()` before synthesis only when `ChangeSet.is_noop` and there is neither
grounding drift nor link drift. Under the scan's gate a no-op run loads the
mirror, as grounding's does; resolution itself is O(links declared). Under
`--chunking`, link drift counts toward `max_concepts` and is admitted after
changed documents and grounding drift, into the room that remains. A deferred
concept writes no sidecar, so the next run finds the same drift, and `redo`
restores `_links/` with the rest of a chunk.

**The merge-order window.** The mirror advances on publish, not merge. If
system A's request links to `B:x` while B's request is still open, merging A
first puts a link on `main` that dangles until B merges, or until B
re-proposes if its request is closed. Within one system this cannot happen,
because target and referrer ride one sync branch: a concept whose recorded
managed links name a document this run tombstones is a referrer (§7), rebuilt
in the same chunk regardless of the cap. OKF readers must tolerate
broken links (§6.1), so this is legal OKF; law 2 is stricter on purpose. The
window widens an existing hazard (the mirror ahead of `main` after a close,
which `redo` exists for) rather than adding a new kind. It is disclosed rather
than solved: the review note names every cross-system target,
`links to db_apps:applications/777 (system db_apps)`, so a reviewer can merge
in order. kbforge still never merges.

**Deferred**:

- Bundle-absolute paths in frontmatter `links`, to match the body. okfquery
  reads both forms since kbforge-okfquery 0.4.0.
- Relations from source data (e.g. a `relations` column in kbforge-sql):
  connector work, separate.
- Link-only rebuilds without re-synthesis under `llm`: re-render the frame
  around the previously published body. Worth it only if link drift under
  `llm` proves costly.
- Materialized rule links (#41's original `rules:`): only if consumer-side
  derivation proves insufficient, e.g. for readers that do not run okfquery.

### 7.5 The project layer

`kbforge.yaml` declares one knowledge base: its sources (each a connector, its
config, and optional `chunking`, `synthesizer` and `publisher` overrides), the
default synthesizer and publisher, `links`, `grounding` and `state_dir`.
`kbforge run`, `plan`, `redo`, `status` and `reset` without `--connector` read
it (`project.py`, `project_cli.py`). Project mode is a loop over §7's `run()`,
not a second pipeline: `resolve` turns each source into exactly the arguments
flag mode builds from its flags, and the sources run in file order, one
`run()` each. One connector per run still holds. Every model is
`extra="forbid"`, so there is no key that reorders a stage, makes the no-op
rule conditional or merges, and a typo is an error rather than a key that does
nothing.

What the layer adds is structure for the rules a deployment of several
`kbforge run` invocations otherwise has to remember. There is one mirror per
project, so every source grounds on the same one (§5.4). `links` and
`grounding` exist only at the top level, so every source's `run()` gets the
same `LinksConfig` (§7.4). The whole project is validated before any source
runs: every connector, publisher and synthesizer config, the links and the
grounding, with every problem printed and exit 2, so a project never publishes
source 1 and then finds source 3 misconfigured. After that a failing source
does not stop the others, since each is its own review request on its own
branch. An exception kbforge does not map to an outcome prints one
`<name>  error: <Type>: <message>` line and its traceback on stderr, which
keeps a bug in kbforge itself from reading as the plugin's. The CLI `chdir`s to the file's directory, so relative paths mean
"relative to `kbforge.yaml`", but connector config is never rewritten: it is
hashed into the cursor and chunk slot names (`instance_key`), and a path made
absolute would tie every slot to one checkout. That is also why moving a flag
deployment onto a project file is free: the same config finds the same slots,
and `plan` reporting `NoOp` for each source is the check.

**The lock.** `run`, `plan`, `redo` and `reset` hold an exclusive,
non-blocking OS advisory lock (`lock.py`) on `<mirror parent>/run.lock`,
beside the mirror directory (`<state_dir>/run.lock` in project mode), for the
whole invocation and across all its sources. Mirrors that share a parent
directory therefore share one lock: flag runs with `--mirror kb/a` and
`--mirror kb/b` exclude each other. Flag-mode `run` and `redo` take the same lock: it
belongs to the mirror, and a flag run racing a project run on one mirror is the
case it exists for. A second process exits 3 with `Locked: another kbforge run
holds <path>; nothing was read or written.` The lock sits beside the mirror,
not in it, because the mirror code owns that directory. The OS releases it
when the process dies, so there is no stale file to clean up, and the file is
never deleted, since unlinking races a waiter that already opened it. `status`
only reads and takes no lock. The lock removes overlap between kbforge runs; a
crash mid-`commit` is covered separately, by replacing each file whole
(`atomic.py`; `redo`, cursors and chunk records too), so it leaves some old and
some new but never a torn one.

kbforge owns no scheduler, so a webhook may trigger a run, and the lock is what
makes that safe. A change notification is a hint that a run may be worthwhile,
never input to one: the run still fetches and diffs, so a wrong or duplicated
notification costs one fetch and a `NoOp`. Acting on its payload ("the webhook
says X was deleted") would derive state from a view thinner than a partial
fetch, which §4.2 forbids. The periodic sweep stays even then, because
providers drop webhooks and not every source can notify (a tool-based MCP
server has no change channel), and "no events" looks the same as "no
changes". Debounce and retry are the receiver's: the lock turns a stampede into
exit-3 refusals, not a queue, and the right window depends on the source.

**Ownership.** Two sources reporting one `system` (two `local_files` sources
that leave it at its default, say) would share one doc_id namespace and one sync
branch, and `reset`, which selects mirror documents by system, would remove
both. `run()` takes
`foreign_systems` and `owners`, checked right after the fetch contract and
before the diff and both no-op gates: a fetched document whose `anchor.system`
is foreign aborts with `[source-ownership]`, committing nothing and saving no
cursor. So does an empty fetch whose prior cursor names a foreign system,
since those are the systems the run reports and `sources.json` would record.
Project mode passes the systems `sources.json` records for every other source
still in the file, as each earlier source in the same invocation rewrote its
record: an owner that stops fetching one of its systems frees it for a later
source.
`plan` makes the same rewrites in memory, so it agrees with `run`. A name no
longer in the file owns nothing, because a renamed source keeps its config,
and so its cursor, and must not be blocked by its old name. Flag mode passes
nothing and is unchanged. The abort is followed by a `hint:` line: give the
source its own `system`, or move it to a project of its own. Resetting an owner
that still fetches the system only lets it claim it again. An owner whose config
changed since its record may have given the system up without a run to say so
(two sources swapping systems block each other this way), so a second hint then
names `kbforge reset OWNER`.

**Changing a system.** A config edit that moves a source to another system
changes every doc_id, and the documents recorded under the old one would stay in
the mirror with nothing to update or tombstone them. `run()` takes
`previous_systems`, and aborts with `[source-system-changed]` when the fetch
reports none of them. Project mode passes the systems `sources.json` records,
and only when the config changed since: an unchanged connector spanning several
systems may report a different one each run. Here `reset` *is* the way out, and
the `hint:` says so.

The old concepts sit under `concepts/<old system>/`, so the run after the reset
removes them in the request that adds the new ones. `reset` first writes the
documents it is about to forget to `<state_dir>/state/retired.json`, by source
name (`retired.py`). The next run whose fetch reports none of their systems puts
their paths in `files_removed`, with a review note.

- Only a complete move removes anything. A fetch that still reports an old system
  means the reset was an ordinary one, and the record is dropped; an empty fetch
  settles nothing. An id that is live in the mirror belongs to whoever has the
  system now, and is left alone.
- The removals never cause a request by themselves. Under chunked review they go
  with the last chunk, and after an incomplete fetch they wait for a complete one,
  with a review note, so no concept disappears before its replacement has been
  proposed.
- A published record is marked settled, not deleted: if that request is closed
  unmerged, `reset` or `redo` opens it again along with everything else.

Absence still never implies deletion. The list is what kbforge recorded as
published for this source, a person changed the config and ran `reset`, and a
person merges the result.

By hand: a source dropped from the file, or renamed together with its system, has
no later run to carry the removals. `run` and `plan` print a note naming it, and
its `reset` prints the folder to delete. Flag mode keeps no source record, so a
changed `system` goes unnoticed there.

**`sources.json`.** `<state_dir>/state/sources.json`, written atomically and
only by project mode, after a source's `NoOp` or `Published`, records per
source name the connector and slot digest it last ran with, the systems its
last run fetched and when it last published. A run that reports no system leaves
all but the last of these as they were, so an empty fetch cannot hide a changed
system from the next one. Ownership reads the systems. `run`
compares the digest to print `note: config changed since the last run;
starting from a fresh cursor (the old one stays in state/, unused).`, which is
today's behavior made visible. It does not suggest `reset`: the run has
already recorded the new digest, so `reset` would find the new slots, not the
old ones, and remove the source's mirror documents.
`status` reads "last published" here rather than from the cursor's mtime,
since a chunked source's cursor is held until the final chunk. `reset` uses the
connector and digest to find the slots of a name already removed from the file.
`Cursor` and `ChunkRecord` keep their shapes: both are `extra="forbid"`, so a
new field would make a newer state directory unreadable to an older kbforge.

**`plan`.** `pipeline.plan()` is `run()`'s own body (`_run`) stopped after the
last pre-synthesis gate, so the two verdicts come from one function: the chunk
`Waiting` checks, fetch, stability, the fetch contract, ownership, the diff,
grounding and link drift, chunk admission, widening and the scope check. It
returns `Planned`, `NoOp`, `Waiting` or `Aborted` and writes nothing (no
mirror slot, cursor, chunk record, sidecar or `sources.json`; only the lock file
may be created). It needs only the sources' credentials: whether a synthesizer
grounds is a class attribute, read without constructing one, so no model
credential or `kbforge[llm]` is needed; a publisher whose config is incomplete
(say, its token unset) skips the open-request checks and `plan` says so instead
of failing. A §4.4 law needs synthesized output, so `plan` cannot predict that
abort and says `(validation runs at publish)`. It costs one fetch per source,
which is why `status` reads only local state and the forge's open requests.
`status` resolves less than `plan` too (`resolve_status`): per source only the
connector's name and config, which name its slots, and the publisher. It runs
no connector config check and loads no connector plugin, synthesizer, links or
grounding, so it answers where a run could not, say with a source's directory
gone or its credentials unset.

**`reset NAME`** forgets one source: its cursor and chunk slots, any slot an
earlier config left behind for the same systems (a watermark that outlived its
documents would skip them for good), the mirror documents of its systems with
their `_grounding/`, `_links/`, `_described/`, `_extracts/` and `_first_seen/`
entries, and its
`sources.json` entry. It never contacts the forge. Its systems come from `sources.json`, else from the cursor's stamped
`systems` and the chunk record's admitted ids; if neither knows, the slots go
and the mirror is left as is. It must never remove what another source owns.
Stale names own nothing, as above. A source still in the file owns the systems
its entry records and every slot it resolves to now or last ran with, and a
slot it takes protects the systems recorded for that slot (the cursor's stamped
`systems`, the chunk record's admitted ids, any entry naming the slot) even
before that source has run: a renamed source has no entry yet, and wiping its
documents would leave the cursor it inherited with no mirror behind it. A
deletion whose request was closed unmerged is beyond `reset`: it is gone from
the mirror and the source alike.

**Deferred**:

- Keying slots by `system` rather than a config digest, so editing a source's
  config keeps its cursor. The digest is what makes migration free today.
- Auto-filling a connector's `system` from the source name.
- A `kbforge watch` command or a trigger plugin family: a receiver is a shell
  script and a queue, with no kbforge contract to satisfy.

---

### 7.6 Topic pages

`TopicSynthesizer` (`topic`) reads a source document as a **brief** and writes
one page answering it from the documents that ground it (§7.1). `llm` cannot do
this job: it treats grounding as context for its own document, and cuts every
document to an equal share of `max_source_chars`. Seven long reports whose finding
sat at the end gave a page that listed all seven as sources and had seen none of
the findings.

**Choosing documents is not new.** A grounding rule does it, so drift, the no-op
rule and the review notes apply unchanged. `match: ["{phrases}"]` takes each
entry of a list field as a phrase of its own, so one rule serves every brief.
Select briefs with `for: {system: …}`: a rule's `for: {type: topic}` reads the
source's own `type`, which `local_files` does not carry.
Choosing by tag is deferred: with tags a model assigned, what a page is built
from would rest on a model's judgement.

**Reading.** A document that fits its share goes in whole; what it leaves unused
goes to the others. A longer one is read to the end in windows of
`max_source_chars`, by a call that returns only passage numbers. kbforge copies
the passages, so an extract is always the document's own words. A number that does
not exist is retried and then fails the run. Too large a selection is asked for
again once, then cut by relevance and disclosed.

What was picked is cached in `mirror/_extracts/`, one record per topic, keyed by
the brief's text and each document's `content_hash`: one new report costs one
reading, not all of them. The synthesizer writes this record itself, before the
review request exists, unlike every other sidecar. It is keyed by content and
says nothing about the bundle, and a run that fails at the last document must not
pay for the rest again. `reset` and a tombstone delete it. Editing `model` does
not invalidate it, for the reason §7.3 gives, nor does raising
`max_source_chars`; `reset` does.

**Citing.** Every paragraph, list item and table must cite; a line ending in a
colon that introduces a list, table or code block need not. The model writes
`[^2]`; kbforge turns it into an OKF footnote whose label is the `id` of a
`sources` entry (percent-encoded where markdown needs it) and renders the
definition, a link to the cited concept. `sources` lists the brief and what the
page cites; what matched and was not cited is a review note. `_check_citations`
(`okf-citations`) binds the footnotes in the file to `sources`. It proves that a
claim names a real source, not that the source supports it: that is the
reviewer's job, and the link is there to make it quick.

The check and the renderer must agree on what is a citation, or a claim passes
uncited or a link goes elsewhere. So a markdown parser decides, not patterns
(`markdown-it-py`, part of the `llm` extra): matching patterns was tried, and
random bodies kept finding pages the two read differently. The model is asked again
for a definition of its own, raw HTML, an open code block, or a marker inside code.
The law itself needs no parser, so it runs without the extra; it reads a label as
one only when its system is one the page cites, since a pattern in code can look
like any other. A bare URL gets a space before its marker, because GitHub links up
to the next one. A source's own `[^2]`
reaches the writer as `(note 2)`, so a copied sentence cannot cite document 2 by
accident.

**Frame.** The title is the brief's, and `type` is `topic` unless the source says
otherwise. What the brief asks and no document answers goes under `## Not
covered` and into the review request's gaps. A brief that nothing matches, or no
document speaks to, still gets a page saying so, without a call to write it:
skipping it would leave an earlier version, citing documents that no longer
match, in the bundle.

Both calls run with thinking off. `max_tokens` counts a model's private
reasoning, and measured on this repository's docs a third to a half of the reading
calls spent 4,096 tokens there and answered nothing; without it none failed.
A model that always thinks ignores the setting and may need a larger
`max_tokens`.

A definition links to a concept of another system, so it dangles until that
system's review request is merged. This is §7.4's merge-order window, disclosed in
the same way.

## 8. Connection to the agent-contracts family

kbforge is one of three sibling projects, each a *contract for agents* at a
different seam:

| Project | Governs | Substrate | Seam |
|---|---|---|---|
| [`ai-agent-contracts`](https://pypi.org/project/ai-agent-contracts/) | resources, time, lifecycle — the formal spine | any agent | runtime budget |
| [`agentic-data-contracts`](https://pypi.org/project/agentic-data-contracts/) | semantic consistency + rules, enforced at query time | **structured** data (SQL / metrics) | agent *consumes* structured data |
| **kbforge** | grounding, freshness, provenance of produced knowledge | **unstructured** knowledge (OKF docs) | agent *consumes* knowledge |

The two data-contract projects are the **consumption and production halves of
"what the agent knows"** — one structured, one unstructured. They converged
independently on the same primitive: **freshness must be legible to the agent.**
kbforge law 4 + `whats_stale` mirror `agentic-data-contracts`' `find_stale()` /
`last_reviewed` / `stale` — strong evidence the pattern is real, not retrofitted.

**Formal mapping (the spine).** Each connector is a bounded execution unit that
maps onto the seven-tuple: **I** = (config, cursor); **O** = (canonical docs,
cursor′); **S** = the SoR named in `ConnectorInfo`; **R** = read-only,
rate-limited; **T** = per-run invocation; **Φ** = the canonicalization laws (§4.3)
as checkable postconditions; **Ψ** = the stability/tombstone invariants the test
kit verifies. The §4.4 artifact laws extend this to the **emit** side: they are
additional **Φ** postconditions on the `synthesize → validate` composition, and
`run_validators` is their **Ψ** verifier. The pipeline is then a *composition* of
contracted units with the trust properties (no-op, human gate) provable at the
composition level — a small production instance of the Paper 2
conservation-under-composition argument, worth a footnote there.

**A future connection (not built).** `agentic-data-contracts`' `lookup_domain`
returns hand-authored YAML business context ("revenue is recognized at
fulfillment") that goes stale. kbforge produces exactly that kind of grounded,
provenanced, fresh domain knowledge as OKF concepts — so a `type: domain` concept
could *feed and refresh* what `lookup_domain` serves, via an `OkfSource` adapter on
ADC's side (sibling to its `YamlSource` / `DbtSource` / `CubeSource`), carrying
provenance and freshness across the boundary. The §4.4 laws are exactly what make
that adapter mechanizable. kbforge grounds *what a metric means and where it came
from*; ADC keeps owning the executable SQL. Full design (boundary artifact, the
three capabilities — grounded definitions, shared freshness, drift detection):
[`design/2026-07-18-datacontract-bridge-design.md`](design/2026-07-18-datacontract-bridge-design.md).
Cross-project, out of scope for v0.1; kbforge core needs no change for it.

---

## 9. Conformance & the contract-test kit — **not built**

`kbforge.testing` does not exist yet. What follows is the specification for it,
not a description of shipped code; a connector author today writes these checks
by hand, and `examples/github-issues-connector/tests/` is the closest worked
reference. Sequenced in §10.

The kit would ship a reusable suite any connector repo runs in its CI:

- **Stability test:** normalize the same fixtures twice → identical hashes (law 1).
- **Volatility test:** author provides two raw exports of the *same unchanged
  content taken at different times* (the "export twice a week apart" spike from
  the main-doc review, turned into a permanent fixture) → identical canonical
  docs (law 2).
- **Tombstone test:** deletions surface as explicit tombstones; partial fetches
  never produce `removed` entries.
- **Purity test:** `normalize` runs with network access blocked and a frozen clock.
- **Anchor test:** every doc carries a resolvable `ResourceAnchor`.
- **Agent-facing artifact test (§4.4):** given fixture canonical docs, run (or
  fixture) synthesis and assert all four emit-side laws hold — every claimed facet
  is in frontmatter (1), every link resolves (2), every concept carries a
  resolvable anchor (3), every concept carries a freshness stamp (4).

A connector passing the kit could claim **"kbforge conformant"** — that badge,
not the core code, is what would make the connector ecosystem trustworthy, and it
is the operational meaning of the "standard" we are materializing. Until the kit
ships, the badge does not exist and conformance is a claim an author makes for
themselves.

## 10. Build sequence

**Done.** Core is on PyPI, with the fixed pipeline, both credential-free
reference connectors, three publishers, the stub and LLM synthesizers, and the
§4.4 gate. Hookspecs are close to frozen: `ConnectorSpec` has not changed shape
since 0.1.0, and `PublisherSpec` has grown twice, `kbforge_validate_publish_config`
in 0.3.0 and the optional `kbforge_open_request` for chunked review (§7.2).
`examples/github-issues-connector/` is a complete worked credentialed connector
proving the plugin seam end to end. The project layer and the per-mirror run
lock (§7.5) are built: a deployment is one `kbforge.yaml`, and two runs can no
longer interleave over one mirror.

**Next, in order:**

1. **A credentialed system-of-record connector**, as a separate package. It is
   the first thing that will exercise tombstones and therefore deletion
   propagation against a real source, since neither built-in connector emits one.
2. **The contract-test kit** (§9) plus a `cookiecutter-kbforge-connector`
   template. That is the moment this becomes a standard others can implement
   rather than a library we happen to own — and it wants a real third-party
   connector (1) to have shaken out the interface first.
3. **`PipelineHooks`** (§5.3), if a deployment actually needs the additive
   validator or observer seam. Nothing has asked for it yet.

Open items: attachment/binary handling in the mirror (object store vs git), a
`SynthesizerSpec` decision (keep closed vs open cautiously), and async fetch
(likely `anyio` — cheap early, painful to retrofit).
