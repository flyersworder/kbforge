"""Pluggy hookspecs. The connector and publisher interfaces ARE the product (§5).
Kept minimal for the walking skeleton: one connector family, one publisher family."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

import pluggy

from kbforge.models import (
    CanonicalDocument,
    ConnectorInfo,
    Cursor,
    FetchResult,
    ProposedChange,
    RawRecord,
)

PROJECT = "kbforge"
hookspec = pluggy.HookspecMarker(PROJECT)
hookimpl = pluggy.HookimplMarker(PROJECT)

# Entry-point groups a third-party distribution advertises to be discovered. Kept
# separate so a package declares intent: a connector plugin vs a publisher plugin.
CONNECTOR_ENTRYPOINTS = "kbforge.connectors"
PUBLISHER_ENTRYPOINTS = "kbforge.publishers"


class ConnectorSpec(ABC):
    """One plugin object per system of record. Connectors never see the bundle,
    never call the LLM, never touch git (§4.1)."""

    @hookspec
    @abstractmethod
    def kbforge_connector_info(self) -> ConnectorInfo:
        """Static self-description."""

    @hookspec
    @abstractmethod
    def kbforge_validate_config(self, config: dict) -> list[str]:
        """Return human-readable problems ([] = ok). No network I/O."""

    @hookspec
    @abstractmethod
    def kbforge_fetch(self, config: dict, cursor: Cursor | None) -> FetchResult:
        """Pull raw records (cursor=None = full backfill / bootstrap)."""

    @hookspec
    @abstractmethod
    def kbforge_normalize(
        self, records: Sequence[RawRecord]
    ) -> list[CanonicalDocument]:
        """Deterministic, volatile-free, clock-free (§4.3)."""


class PublisherSpec(ABC):
    """Where proposals go. MUST NOT merge (§5.2)."""

    @hookspec
    @abstractmethod
    def kbforge_publisher_info(self) -> ConnectorInfo:
        """Static self-description."""

    @hookspec
    @abstractmethod
    def kbforge_validate_publish_config(self, config: dict) -> list[str]:
        """Return human-readable problems ([] = ok). No network I/O.

        Mirrors the connector family's kbforge_validate_config so the CLI can
        fail on a bad publisher config in under a second, rather than after a
        full fetch and synthesize."""

    @hookspec
    @abstractmethod
    def kbforge_publish(self, change: ProposedChange, config: dict) -> str:
        """Open a review request; return its URL/path. Never merges."""

    @hookspec
    def kbforge_open_request(self, branch_hint: str, config: dict) -> str | None:
        """The id of the review request open on `branch_hint`'s branch, or None.
        Read-only. Optional: only chunked runs (`--chunking`) and `kbforge redo`
        call it, and both refuse a publisher without it, because appending the
        next chunk to an open request is what chunking exists to prevent."""

    @hookspec
    def kbforge_published_paths(
        self, branch_hint: str, config: dict
    ) -> frozenset[str] | None:
        """Bundle-relative paths of every file on the target branch, and on
        `branch_hint`'s branch while its review request is open. Read-only.
        Optional: a run with something to publish asks, to refuse writing beside
        files still at the pre-0.18.0 paths; without it the run goes ahead and
        the review note says the check did not happen, as it does for None. Raise
        TreeListingTruncatedError rather than return part of a listing."""
