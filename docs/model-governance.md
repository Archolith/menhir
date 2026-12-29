# Model and version governance record (AI-G01)

**Purpose:** record every configurable LLM and embedding role Menhir invokes, where its
code default is defined, and how an operator changes it without a silent model upgrade.

**Verified against source:** 2026-12-01, package version `0.3.22`, Python `>=3.12`.

This document records source behavior. It does not claim which models a live deployment
currently uses. Deployment selection belongs in that deployment's protected environment
and release evidence, not in the public repository.

## Governance stance

- Model identifiers and providers are explicit configuration. Menhir does not query a
  provider for a `latest` model or silently rewrite configured identifiers.
- Chat, Graphiti extraction, embedding, and reranking resolve independently. This allows
  an operator to separate generation from extraction or embedding without changing code.
- Empty role-specific settings inherit the documented parent provider or model; they do
  not invoke automatic model discovery.
- API keys and operator credentials are secrets. Model identifiers are not.
- Experimental paths remain subject to the repository's
  [activation ledger](../.agent/default-off-features.md), regardless of model choice.

## Models by role

Defaults are defined in `src/menhir/config/settings_model.py` and can be overridden by the
listed environment variables.

| Role | Setting | Environment override | Code default |
|---|---|---|---|
| Chat provider | `chat_provider` | `LLM_CHAT_PROVIDER` / `MEMORY_CHAT_PROVIDER` | `local` |
| Local chat model | `local_llm_chat_model` | `LOCAL_LLM_CHAT_MODEL` / `LLAMA_CHAT_MODEL` | `qwen3.5-35b-a3b` |
| Local embedding model | `local_llm_embed_model` | `LOCAL_LLM_EMBED_MODEL` / `LLAMA_EMBED_MODEL` | empty |
| OpenAI chat model | `openai_chat_model` | `OPENAI_CHAT_MODEL` | `gpt-6-luna` |
| OpenAI embedding model | `openai_embed_model` | `OPENAI_EMBED_MODEL` | `text-embedding-3-small` |
| Graphiti extraction provider | `graphiti_provider` | `GRAPHITI_LLM_PROVIDER` / `MEMORY_GRAPHITI_PROVIDER` / `GRAPHITI_PROVIDER` | `local` |
| Graphiti embedding provider | `graphiti_embed_provider` | `GRAPHITI_EMBED_PROVIDER` / `MEMORY_GRAPHITI_EMBED_PROVIDER` | inherits extraction provider |
| Graphiti reranker provider | `graphiti_reranker_provider` | `GRAPHITI_RERANKER_PROVIDER` / `MEMORY_GRAPHITI_RERANKER_PROVIDER` | inherits extraction provider |
| Recall cross-encoder (local ONNX, default on) | `recall_rerank_model_dir` | `MENHIR_RECALL_RERANK_MODEL_DIR` | empty: the server downloads `cross-encoder/ms-marco-MiniLM-L6-v2` @233902d2 into the Hugging Face cache (`MENHIR_RECALL_RERANK_AUTO_DOWNLOAD`, default true; cache location `MENHIR_RECALL_RERANK_CACHE_DIR`, else `HF_HOME`); only a model whose sha256 is in `PINNED_MODELS` (`services/cross_encoder_rerank.py`) loads |
| Anchored-time resolver model | `anchored_time_resolver_model` | `MENHIR_ANCHORED_TIME_MODEL` | empty; inherits the ingest chat model |
| Anchored-time attach check model | `anchored_time_attach_model` | `MENHIR_ANCHORED_TIME_ATTACH_MODEL` | empty; inherits the resolver model |
| Personal-memory consolidation model | `personal_memory_consolidation_chat_model` | `MENHIR_PERSONAL_MEMORY_CHAT_MODEL` | empty; inherits global chat model |

Provider-specific base URLs and credentials are configured separately. See
[`.env.example`](../.env.example) for the complete operator-facing contract.

## Provider libraries

The checked-in [`sbom.json`](../sbom.json) inventories the installed environment used for
its generation. AI and graph client versions in that artifact are:

| Library | Version |
|---|---:|
| `openai` | 2.54.0 |
| `archolith-graphiti-core` | 1.0.1.post1 |
| `joserfc` | 1.8.0 |
| `neo4j` | 6.3.1 |
| `pydantic` | 2.14.4 |

Those are SBOM observations, not substitutes for source dependency pins or a live release
manifest. Review `pyproject.toml`, regenerate the SBOM from the release build environment,
and bind both into release authority when dependencies or models change.

## Audit procedure

1. Compare the `MemorySettings` defaults in `src/menhir/config/settings_model.py` and the
   environment aliases in `src/menhir/config/settings_model_env.py` with the table above.
2. Check `.env.example` for every public operator-facing setting. Do not read or publish a
   real `.env` as repository documentation.
3. Regenerate `sbom.json` from the clean release build environment using the procedure in
   [`governance.md`](governance.md).
4. Record live model choices only in protected deployment and release evidence.
