"""Backfill content embeddings on Menhir `:Episodic` nodes (source-memory lane).

WHY THIS EXISTS
The lane's ingest step (`services/enrichment_steps.embed_episode_content`) is
forward-fill only and gated by MENHIR_FRONTIER_SOURCE_MEMORIES, so every episode
enriched before the flag was enabled (or while it was off) has no
`content_embedding` and can never surface in the source-memory recall section.
This script pages through `list_episodes_missing_content_embedding` -- the same
structural/visibility predicates the read query uses, so it only embeds episodes
generic recall could ever surface -- and writes embeddings with the same
`set_episode_content_embedding` helper the ingest step uses.

IDEMPOTENT: a written embedding removes the node from the listing (unless stamped by a
different embedder model, which is re-embedded), so re-running
writes nothing new. Safe to re-run after a partial batch.

Usage:
  python scripts/backfill_episode_embeddings.py --dry-run
  python scripts/backfill_episode_embeddings.py --namespace default --limit 500
  python scripts/backfill_episode_embeddings.py --namespace lme-x --batch 100
  python scripts/backfill_episode_embeddings.py --require-complete   # build gate: exit 3 on gaps

Exit codes: 0 ok; 2 embedder refused/misconfigured; 3 --require-complete found READY episodes
without an embedding; 4 one or more vectors were refused for being shorter than the configured
dimension (nothing written for them; never returned by --dry-run). When both 3 and 4 apply, 3 wins:
it is the completeness contract, and refused episodes stay unembedded so the gate fails anyway.

Read-only unless run WITHOUT --dry-run. Embeds via the configured Graphiti
embedder (the same embedder recall uses), truncating content to 8,000 chars.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from menhir.domain.secret_scrub import embed_input_text
from menhir.infrastructure.embedding_dimensions import (
    configured_embedding_dimension,
    fit_embedding_dimension,
)
from menhir.infrastructure.episode_repository import EpisodeRepository
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.observability import build_async_openai_client
from menhir.infrastructure.providers import ProviderConfig
from menhir.services.embedding_identity import comparable_model
from menhir.services.source_embedding_write import (
    EmbedFailed,
    embed_and_write,
    openai_embed_text,
)


def _load_settings() -> Any:
    from menhir.config import MemorySettings

    repo_root = Path(__file__).resolve().parents[1]
    load_dotenv(os.getenv("ENV_FILE") or repo_root / ".env")
    return MemorySettings.from_env()


def _resolve_embedder(settings: Any) -> tuple[Any, str]:
    """Build the OpenAI-compatible embed client + model name (same embedder recall uses)."""
    provider = ProviderConfig.for_graphiti_embedder(settings)
    if not provider.supports_graphiti_openai_contract():
        raise RuntimeError(
            f"Graphiti embed provider is not OpenAI-compatible: {provider.kind.value}"
        )
    # Stripped: the stamp must equal the selector's and recall's comparable_model() form.
    embed_model = (provider.embed_model or "").strip()
    if not embed_model:
        raise RuntimeError("Graphiti embed model is blank.")
    client = build_async_openai_client(
        base_url=provider.base_url,
        api_key=provider.api_key,
        settings=settings,
    )
    return client, embed_model


async def _embed_text(client: Any, *, model: str, text: str) -> list[float]:
    return await openai_embed_text(client, model=model, text=text)


def _eligible_content(row: dict[str, Any]) -> tuple[str, str] | None:
    """Return the listed and bounded content when this row is an apply candidate."""
    listed_content = str(row.get("content") or "")
    # Redacted like the ingest step, before truncation; the listed value stays the write premise.
    content = embed_input_text(listed_content)
    if not content.strip():
        return None
    return listed_content, content


async def _run(args: argparse.Namespace) -> int:
    settings = _load_settings()
    neo4j = Neo4jRepository(
        uri=settings.neo4j_uri,
        database=settings.neo4j_database,
        user=settings.neo4j_user,
        password=settings.neo4j_password,
    )
    repo = EpisodeRepository(neo4j)
    written = 0
    skipped = 0
    wrong_dimension = 0
    embed_dim: int | None = None
    # Re-embed vectors stamped by a different model too (audit F2); None = model unresolved.
    model = comparable_model(ProviderConfig.for_graphiti_embedder(settings).embed_model)
    client = None
    preview_count = 0
    # Exclusive uuid cursor (audit F1): a row skipped below is never re-listed ahead of the rest,
    # and the loop ends only on an empty page.
    after_uuid: str | None = None
    try:
        while True:
            if args.limit is not None and written >= args.limit:
                break
            batch_limit = args.batch
            if args.limit is not None:
                batch_limit = min(batch_limit, args.limit - written)
            erasure_epochs = dict(repo.namespace_erasure_epochs())
            rows = repo.list_episodes_missing_content_embedding(
                args.namespace, limit=batch_limit, after_uuid=after_uuid, model=model
            )
            if not rows:
                break
            after_uuid = str(rows[-1]["uuid"])
            if not args.dry_run and client is None:
                client, embed_model = _resolve_embedder(settings)
                embed_dim = configured_embedding_dimension(embed_model)
            for row in rows:
                eligible = _eligible_content(row)
                if eligible is None:
                    skipped += 1
                    continue
                listed_content, content = eligible
                if args.dry_run:
                    if preview_count < 5:
                        preview = content[:70].replace("\n", " ")
                        if preview_count == 0:
                            print("[dry-run] eligible episodes (up to five previews):")
                        print(f"  {row.get('uuid')} {preview!r}")
                        preview_count += 1
                    written += 1
                    continue
                # Same cut as the service's Graphiti embedder; recall ignores any other size.
                async def embed(text: str) -> list[float] | None:
                    return fit_embedding_dimension(
                        await _embed_text(client, model=embed_model, text=text), embed_dim
                    )

                # The bounded text is the model input; the full listed value is the conditional
                # write premise, so a change after listing cannot stamp a stale vector.
                try:
                    outcome = await embed_and_write(
                        repo, {"uuid": row["uuid"], "content": listed_content},
                        embed=embed, model=embed_model, since=erasure_epochs,
                    )
                except EmbedFailed as failure:  # unchanged: an embedder error stops the script
                    raise failure.cause from None
                if outcome == "written":
                    written += 1
                elif outcome == "empty":  # only a short vector is refused as empty here
                    wrong_dimension += 1
                    skipped += 1
                else:
                    skipped += 1
        if args.dry_run:
            print(f"[dry-run] {written} embedding candidate(s); skipped {skipped}.")
        else:
            print(f"wrote {written} embedding(s); skipped {skipped}.")
            if wrong_dimension:
                print(f"REFUSED {wrong_dimension} vector(s) shorter than the configured dimension "
                      f"({embed_dim}); nothing was written for them.", file=sys.stderr)
        if getattr(args, "require_complete", False):
            missing = _count_ready_missing(repo, args.namespace)
            if missing:
                print(f"INCOMPLETE: {missing} READY episode(s) still have no content embedding.",
                      file=sys.stderr)
                return 3
            print("complete: every READY episode has a content embedding.")
    finally:
        neo4j.close()
    # Exit 3 (completeness) returned above wins; refusals alone still must not look like success.
    if wrong_dimension and not args.dry_run:
        return 4
    return 0


def _count_ready_missing(repo: Any, namespace: str | None) -> int:
    """READY episodes with no embedding at all, under the listing's own predicates.

    Missing only (``model=None``): a vector from another embedder is a migration question, not
    a gap in the source-memory lane.
    """
    count = 0
    after_uuid: str | None = None
    while True:
        rows = repo.list_episodes_missing_content_embedding(
            namespace, limit=500, after_uuid=after_uuid, ready_only=True
        )
        if not rows:
            return count
        count += len(rows)
        after_uuid = str(rows[-1]["uuid"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--namespace", default=None,
                        help="restrict to one namespace silo (default: all)")
    parser.add_argument("--batch", type=int, default=100,
                        help="episodes per page (default: 100)")
    parser.add_argument("--limit", type=int, default=None,
                        help="stop after this many episodes (default: no limit)")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be embedded without writing")
    parser.add_argument("--require-complete", action="store_true",
                        help="afterwards, exit 3 if any READY episode still has no embedding "
                             "(with --dry-run: check only, write nothing)")
    args = parser.parse_args()
    if args.batch < 1:
        parser.error("--batch must be >= 1")
    if args.limit is not None and args.limit < 0:
        parser.error("--limit must be >= 0")
    try:
        return asyncio.run(_run(args))
    except RuntimeError as exc:
        print(f"REFUSING: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
