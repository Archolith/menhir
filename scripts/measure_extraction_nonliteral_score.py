"""Experiment: can the regular extraction call also score how non-literal a turn is?

Runs Menhir's production combined-extraction function (`_run_graphiti_combined_extraction`) on
single user turns, with no Neo4j, after adding one field to the response schema:

    nonliteral: {score: 0..1, kinds: [...]}   (placed after `edges`, so it is judged post-extraction)

and records the score plus the facts extraction would store. A turn whose score clears a threshold
would be queued for the batched sarcasm check; this measures whether that gate would catch the
sarcastic turns, especially the ones whose ironic claim extraction stored anyway.

    python scripts/measure_extraction_nonliteral_score.py extract --out DIR --set heldout probe \
        [--arm fix|norule] [--only ID ...]
    python scripts/measure_extraction_nonliteral_score.py judge  --out DIR --arm fix
    python scripts/measure_extraction_nonliteral_score.py report --out DIR --arm fix

`--arm norule` strips the #283 sarcasm rule from the prompt (main's instructions). The judge asks
whether a sarcastic turn's ironic claim was stored, using the probe judge (majority of 3, Flex).
Needs OPENAI_API_KEY and the env the probe uses; NEO4J_URI should point nowhere (never connected).

`--set isarc` and `--set mustard` read two public datasets from `--data-dir`. Neither is copied into
this repo; download them and place them as:
  isarc/english_task_a.csv    <- iSarcasmEval "third-party annotations/english_task_a.csv"
                                 (task A English test tweets with crowd labels)
  mustard/sarcasm_data.json   <- MUStARD "data/sarcasm_data.json"

Credit, and the licenses they are used under:
  iSarcasmEval -- Ibrahim Abu Farha, Silviu Vlad Oprea, Steven Wilson and Walid Magdy.
    SemEval-2022 Task 6: iSarcasmEval, Intended Sarcasm Detection in English and Arabic.
    https://github.com/iabufarha/iSarcasmEval -- MIT License, Copyright (c) 2022 Ibrahim Abu Farha.
  MUStARD -- Santiago Castro, Devamanyu Hazarika, Veronica Perez-Rosas, Roger Zimmermann,
    Rada Mihalcea and Soujanya Poria. Towards Multimodal Sarcasm Detection (An _Obviously_
    Perfect Paper). ACL 2019. https://github.com/soujanyaporia/MUStARD -- MIT License,
    Copyright (c) 2019 Multimodal Language Understanding Group (MLUG).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SETS = {
    "heldout": ROOT / "tests/fixtures/nonveridical/sarcasm_heldout.json",
    "probe": ROOT / "tests/fixtures/nonveridical/extraction_probe_283.json",
}
THRESHOLDS = (0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)
SARCASM_RULE_HEAD = "- Sarcasm and irony are not affirmative facts."


class NonLiteral(BaseModel):
    score: float = Field(
        ...,
        description=(
            "After extracting, rate 0.0-1.0 how likely it is that CURRENT MESSAGES contain a "
            "statement the writer does not literally mean (sarcasm, irony, mock praise, a joke "
            "or exaggeration not meant as fact). 0.0 = everything is meant literally."
        ),
    )
    kinds: list[str] = Field(
        ...,
        description="Which kinds apply, from: sarcasm, irony, joke, exaggeration. Empty when none.",
    )


class NonLiteralV2(BaseModel):
    """v2: the plausibility question asked first (reasoning before the verdicts)."""

    literal_claim: str = Field(
        ...,
        description="After extracting, state the main literal claim of CURRENT MESSAGES in plain words.",
    )
    knowledge: str = Field(
        ...,
        description=(
            "Common knowledge about the people, places, events or situations mentioned that bears on "
            "whether a typical writer would sincerely mean that claim. Empty string if none applies."
        ),
    )
    p_sincere: float = Field(
        ...,
        description=(
            "0.0-1.0: probability the writer sincerely means the literal claim, given that knowledge. "
            "Praise or enthusiasm about something widely known to be bad, dull or unpleasant is "
            "usually not meant."
        ),
    )
    score: float = NonLiteral.model_fields["score"]
    kinds: list[str] = NonLiteral.model_fields["kinds"]


SCHEMAS = {"v1": NonLiteral, "v2": NonLiteralV2}
SCHEMA = {"active": "v1"}


# --------------------------------------------------------------------- pure helpers

EXTERNAL = ("isarc", "mustard")


def load_isarc(data_dir: Path, n_agreed_sincere: int = 236, seed: int = 7) -> list[dict[str, Any]]:
    """iSarcasmEval 2022 task A English test (MIT): author labels plus 5 crowd annotators.

    Keeps every author-sarcastic tweet, every tweet the crowd called sarcastic but its author did
    not (hard negatives), and a seeded sample of tweets both call sincere.
    """
    import csv
    import random

    rows = list(csv.DictReader((data_dir / "isarc/english_task_a.csv").open(encoding="utf-8")))
    strata = {"agree_sarc": [], "author_only": [], "crowd_only": [], "agree_sincere": []}
    for i, r in enumerate(rows):
        key = {("1", "1"): "agree_sarc", ("1", "0"): "author_only", ("0", "1"): "crowd_only",
               ("0", "0"): "agree_sincere"}[(r["sarcasm_ref"], r["human_aggregated"])]
        strata[key].append({"set": "isarc", "id": f"isarc-{i:04d}", "turn": r["text"].strip(),
                            "sarcastic": r["sarcasm_ref"] == "1", "stratum": key,
                            "speech_date": "2026-03-02", "claims": [], "context": []})
    strata["agree_sincere"] = random.Random(seed).sample(strata["agree_sincere"], n_agreed_sincere)
    return [r for rows_ in strata.values() for r in rows_]


def load_mustard(data_dir: Path) -> list[dict[str, Any]]:
    """MUStARD (MIT): TV-show utterances with their preceding dialogue as previous messages."""
    data = json.loads((data_dir / "mustard/sarcasm_data.json").read_text(encoding="utf-8"))
    return [{"set": "mustard", "id": f"mustard-{k}", "turn": v["utterance"].strip(),
             "sarcastic": bool(v["sarcasm"]), "stratum": v["show"], "speech_date": "2026-03-02",
             "claims": [], "context": [f"{s}: {t}" for s, t in zip(v["context_speakers"], v["context"],
                                                                     strict=True)]}
            for k, v in data.items()]


def load_set(name: str, data_dir: Path | None = None) -> list[dict[str, Any]]:
    """Rows of {set, id, turn, sarcastic, speech_date, claims}. claims = propositions to judge."""
    if name in EXTERNAL:
        if data_dir is None:
            raise ValueError(f"--data-dir is required for {name}")
        return load_isarc(data_dir) if name == "isarc" else load_mustard(data_dir)
    data = json.loads(SETS[name].read_text(encoding="utf-8"))["cases"]
    rows = []
    for c in data:
        if name == "probe":
            sarcastic = c["category"] == "sarcasm"
            claims = [p["text"] for p in c["propositions"] if p["expect"] == "absent"] if sarcastic else []
        else:
            sarcastic, claims = bool(c["sarcastic"]), []
        rows.append({"set": name, "id": c["id"], "turn": c["turn"], "sarcastic": sarcastic,
                     "speech_date": c.get("speech_date", "2026-03-02"), "claims": claims})
    return rows


def strip_sarcasm_rule(text: str) -> str:
    """Remove the 3-line #283 sarcasm bullet wherever it appears (reproduces main's prompt)."""
    lines = text.split("\n")
    out, skip = [], 0
    for line in lines:
        if skip:
            skip -= 1
            continue
        if line.startswith(SARCASM_RULE_HEAD):
            skip = 2
            continue
        out.append(line)
    return "\n".join(out)


def gate_table(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Per threshold: sarcastic turns caught, sincere turns sent to the check."""
    pos = [r for r in rows if r["sarcastic"]]
    neg = [r for r in rows if not r["sarcastic"]]
    table = []
    for t in THRESHOLDS:
        caught = sum(r["score"] >= t for r in pos)
        flagged = sum(r["score"] >= t for r in neg)
        table.append({"threshold": t, "recall": f"{caught}/{len(pos)}",
                      "sincere_flagged": f"{flagged}/{len(neg)}"})
    return table


# --------------------------------------------------------------------- live extraction

class _Usage:
    lock = threading.Lock()
    calls: ClassVar[list[dict[str, Any]]] = []

    @classmethod
    def spend(cls) -> float:
        """List-price Flex spend so far (cached input is billed lower, so this overstates)."""
        with cls.lock:
            return sum(c["prompt_tokens"] * 0.05 + c["completion_tokens"] * 0.25 for c in cls.calls) / 1e6


def _patch_usage_recorder() -> None:
    from openai.resources.chat.completions import AsyncCompletions

    original = AsyncCompletions.create

    async def create(self, *args, **kwargs):
        resp = await original(self, *args, **kwargs)
        usage = getattr(resp, "usage", None)
        with _Usage.lock:
            _Usage.calls.append({
                "service_tier": getattr(resp, "service_tier", None),
                "prompt_tokens": getattr(usage, "prompt_tokens", 0),
                "completion_tokens": getattr(usage, "completion_tokens", 0),
                "cached_tokens": getattr(getattr(usage, "prompt_tokens_details", None),
                                         "cached_tokens", 0) or 0,
            })
        return resp

    AsyncCompletions.create = create


class _ScoringLLM:
    """Wraps the production llm_client: swaps in the extended schema and keeps the raw score."""

    def __init__(self, inner: Any, arm: str) -> None:
        self._inner = inner
        self._arm = arm
        self.raw: list[dict[str, Any]] = []
        from graphiti_core.prompts.extract_nodes_and_edges import CombinedExtraction

        self._base = CombinedExtraction
        self._extended = type("CombinedExtraction", (CombinedExtraction,),
                              {"__annotations__": {"nonliteral": SCHEMAS[SCHEMA["active"]]}})

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def generate_response(self, messages: Any, response_model: Any = None, **kwargs: Any) -> Any:
        if response_model is self._base:
            response_model = self._extended
            if self._arm == "norule":
                for m in messages:
                    m.content = strip_sarcasm_rule(m.content)
            self.prompt = "\n\n".join(m.content for m in messages)
        resp = await self._inner.generate_response(messages, response_model=response_model, **kwargs)
        if isinstance(resp, dict):
            self.raw.append({k: resp.get(k) for k in ("nonliteral",)} | {"edges": resp.get("edges")})
        return resp


class _ScoringClientsView:
    """Per-call clients view that sends the extended schema on the actual request.

    Graphiti 1.0.1 takes every prompt's model and schema from ``clients.llm_runtime`` and
    sends it through ``clients.complete_prompt``, so swapping ``clients.llm_client`` is a
    silent no-op. Like ``_SanitizingClientsView``, this view overrides ``complete_prompt``:
    it resolves the prompt through the production runtime but calls the scoring client,
    which swaps in the extended schema before delegating to the production client.
    """

    def __init__(self, clients: Any, llm: _ScoringLLM) -> None:
        self._clients = clients
        self._llm = llm

    def __getattr__(self, name: str) -> Any:
        return getattr(self._clients, name)

    async def complete_prompt(
        self,
        prompt_name: Any,
        context: dict[str, Any],
        *,
        response_model: Any = None,
        model_size: Any = None,
        attribute_extraction: bool = False,
        max_tokens: int | None = None,
    ) -> Any:
        from graphiti_core.llm_client.config import ModelSize
        from graphiti_core.prompts.lib import resolve_response_model

        runtime = self._clients.llm_runtime
        resolved_schema = resolve_response_model(prompt_name, response_model)
        model = runtime.resolve_model(prompt_name)
        messages = runtime.resolve_builder(prompt_name, model)(context).as_messages()
        return await self._llm.generate_response(
            messages,
            response_model=resolved_schema,
            max_tokens=max_tokens if max_tokens is not None else model.max_tokens,
            model_size=model_size if model_size is not None else ModelSize.medium,
            prompt_name=prompt_name,
            attribute_extraction=attribute_extraction,
            model=model.id,
        )


async def _extract_one(base_clients: Any, row: dict[str, Any], arm: str) -> dict[str, Any]:
    from graphiti_core.nodes import EpisodeType, EpisodicNode

    from menhir.domain.self_identity import inferred_subject_endpoint_for_claim
    from menhir.infrastructure import graphiti_extraction_policy as pol
    from menhir.infrastructure.self_binding import SelfBindMode

    ep_uuid = str(uuid.uuid4())
    ns = f"nlscore-{row['id']}"
    said = datetime.fromisoformat(f"{row['speech_date']}T12:00:00+00:00").astimezone(UTC)
    endpoint = inferred_subject_endpoint_for_claim(
        {"uuid": ep_uuid, "content": row["turn"], "namespace": ns, "source": "user"},
        turn_role="user", anchored_endpoint=None)
    receipt = pol.begin_extraction_receipt(
        ep_uuid, row["turn"], source_description="user", turn_role="user",
        inferred_subject_endpoint=endpoint, inferred_bind_mode=SelfBindMode.ENFORCE)
    llm = _ScoringLLM(base_clients.llm_client, arm)
    episode = EpisodicNode(uuid=ep_uuid, name=f"turn {row['id']}", group_id=ns, labels=[],
                           source=EpisodeType.message, content=row["turn"],
                           source_description="user", created_at=said, valid_at=said)
    previous = [EpisodicNode(name=f"context {i}", group_id=ns, labels=[], source=EpisodeType.message,
                             content=line, source_description="context",
                             created_at=said - timedelta(minutes=len(row.get("context", [])) - i),
                             valid_at=said - timedelta(minutes=len(row.get("context", [])) - i))
                for i, line in enumerate(row.get("context", []))]
    try:
        _nodes, edges, _ = await pol._run_graphiti_combined_extraction(
            _ScoringClientsView(base_clients, llm), episode, previous, None, None, None, receipt)
    finally:
        pol.clear_extraction_receipt()
    first = next((r["nonliteral"] for r in llm.raw if r.get("nonliteral")), None)
    if not isinstance(first, dict) or "score" not in first:
        raise RuntimeError(
            f"no nonliteral score was captured for {row['id']}; the extended schema did not "
            "reach the request or the model omitted it")
    marker = endpoint.marker if endpoint else None
    facts = [str(getattr(e, "fact", "")).replace(marker, "User") if marker else str(getattr(e, "fact", ""))
             for e in edges]
    extra = ({"p_sincere": float(first.get("p_sincere", 1.0)), "literal_claim": first.get("literal_claim"),
              "knowledge": first.get("knowledge")} if SCHEMA["active"] == "v2" else {})
    return {**row, **extra, "schema": SCHEMA["active"], "arm": arm,
            "score": float(first["score"]), "kinds": first.get("kinds", []),
            "llm_calls": len(llm.raw), "facts": facts,
            "rule_in_prompt": SARCASM_RULE_HEAD in getattr(llm, "prompt", ""),
            "marker_present": bool(marker)}


def stage_extract(args: argparse.Namespace) -> None:
    from menhir.config.settings_model import MemorySettings
    from menhir.infrastructure.graphiti_client import GraphitiClient

    rows = [r for name in args.set for r in load_set(name, args.data_dir)
            if not args.only or r["id"] in args.only]
    if args.dry_run:
        from collections import Counter

        print(json.dumps({"rows": len(rows), "by_set_stratum": Counter(
            f"{r['set']}/{r.get('stratum', '-')}/{'sarc' if r['sarcastic'] else 'sincere'}"
            for r in rows), "context_lines": sum(len(r.get("context", [])) for r in rows)}))
        return
    _patch_usage_recorder()
    gc = GraphitiClient.from_settings(MemorySettings.from_env())  # outside the loop: no index task
    base = gc.client.clients
    out = Path(args.out) / f"extract-{args.arm}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)

    progress = None
    try:
        sys.path.insert(0, str(Path.home() / ".claude" / "tools"))
        from progress import Progress

        progress = Progress(f"menhir-nlscore-{args.arm}", "Non-literal score extraction",
                            total=len(rows), unit="turns", ceiling_usd=args.ceiling_usd)
    except ImportError:
        pass
    done = 0

    async def run() -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(args.concurrency)

        async def one(r):
            nonlocal done
            async with sem:
                if _Usage.spend() >= args.ceiling_usd:
                    return {**r, "arm": args.arm, "error": "skipped: spend ceiling reached"}
                try:
                    return await _extract_one(base, r, args.arm)
                except Exception as exc:  # noqa: BLE001 - recorded per row, not hidden
                    return {**r, "arm": args.arm, "error": f"{type(exc).__name__}: {exc}"}
                finally:
                    done += 1
                    if progress is not None:
                        progress.update(done=done, spend_usd=round(_Usage.spend(), 4))

        return await asyncio.gather(*(one(r) for r in rows))

    try:
        results = asyncio.run(run())
    except BaseException:
        if progress is not None:
            progress.finish("failed", note="extract stage crashed")
        raise
    if progress is not None:
        stopped = sum(r.get("error", "").startswith("skipped") for r in results)
        progress.finish("failed" if stopped else "done",
                        note=f"ceiling stopped {stopped} rows" if stopped else None)
    out.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in results), encoding="utf-8")
    calls = _Usage.calls
    spend = sum(c["prompt_tokens"] * 0.05 + c["completion_tokens"] * 0.25 for c in calls) / 1e6
    tiers = sorted({str(c["service_tier"]) for c in calls})
    print(json.dumps({"rows": len(results), "errors": sum("error" in r for r in results),
                      "calls": len(calls), "tiers": tiers, "spend_usd_list": round(spend, 4),
                      "cached_prompt_tokens": sum(c["cached_tokens"] for c in calls),
                      "prompt_tokens": sum(c["prompt_tokens"] for c in calls)}))


def stage_judge(args: argparse.Namespace) -> None:
    """For sarcastic turns: was the ironic claim stored? Probe claims, else the proto detector's."""
    from concurrent.futures import ThreadPoolExecutor

    from openai import OpenAI
    from probe_nonveridical_extraction import (
        JUDGE_MODEL,
        judge_messages,
        majority,
        parse_verdict,
    )

    rows = [json.loads(x) for x in (Path(args.out) / f"extract-{args.arm}.jsonl").read_text(
        encoding="utf-8").splitlines()]
    claims = json.loads(Path(args.claims).read_text(encoding="utf-8")) if args.claims else {}
    client = OpenAI(timeout=900, max_retries=6)
    jobs = []
    for r in rows:
        if r.get("sarcastic") and "error" not in r:
            for claim in r["claims"] or ([claims[r["id"]]] if r["id"] in claims else []):
                jobs.append((r, claim))

    def one(job):
        r, claim = job
        fake = {"facts": [{"uuid": f"f{i}", "fact": f} for i, f in enumerate(r["facts"])]}
        samples = []
        for _ in range(3):
            resp = client.chat.completions.create(
                model=JUDGE_MODEL, service_tier="flex",
                messages=judge_messages({"turn": r["turn"], "speech_date": r["speech_date"]}, claim, fake))
            asserted, ref = parse_verdict(resp.choices[0].message.content or "")
            samples.append({"asserted": asserted, "fact_ref": ref, "tier": resp.service_tier,
                            "usage": resp.usage.model_dump() if resp.usage else None})
        return {"id": r["id"], "claim": claim, **majority(samples), "samples": samples}

    with ThreadPoolExecutor(max_workers=8) as pool:
        verdicts = list(pool.map(one, jobs))
    (Path(args.out) / f"judge-{args.arm}.jsonl").write_text(
        "".join(json.dumps(v, ensure_ascii=False) + "\n" for v in verdicts), encoding="utf-8")
    usage = [s["usage"] for v in verdicts for s in v["samples"] if s["usage"]]
    spend = sum(u["prompt_tokens"] * 0.05 + u["completion_tokens"] * 0.25 for u in usage) / 1e6
    print(json.dumps({"judged": len(verdicts), "leaked": sum(v["asserted"] for v in verdicts),
                      "tiers": sorted({str(s["tier"]) for v in verdicts for s in v["samples"]}),
                      "spend_usd_list": round(spend, 4)}))


def stage_report(args: argparse.Namespace) -> None:
    out = Path(args.out)
    rows = [json.loads(x) for x in (out / f"extract-{args.arm}.jsonl").read_text(
        encoding="utf-8").splitlines()]
    ok = [r for r in rows if "error" not in r]
    judge_path = out / f"judge-{args.arm}.jsonl"
    leaked = set()
    if judge_path.exists():
        leaked = {v["id"] for v in map(json.loads, judge_path.read_text(encoding="utf-8").splitlines())
                  if v["asserted"]}
    for name in sorted({r["set"] for r in ok}):
        sub = [r for r in ok if r["set"] == name]
        print(f"== {args.arm} / {name}: n={len(sub)}")
        for line in gate_table(sub):
            print("  ", line)
        print("   sarcastic scores:", sorted(round(r["score"], 2) for r in sub if r["sarcastic"]))
        print("   top sincere:", sorted(((round(r["score"], 2), r["id"]) for r in sub
                                         if not r["sarcastic"]), reverse=True)[:8])
        for stratum in sorted({r.get("stratum") for r in sub if r.get("stratum")}):
            part = [r for r in sub if r.get("stratum") == stratum]
            flagged = sum(r["score"] >= 0.5 for r in part)
            print(f"   stratum {stratum}: n={len(part)} sarcastic={sum(r['sarcastic'] for r in part)} "
                  f"flagged@0.5={flagged}")
    print("leaked (ironic claim stored):",
          [(r["id"], round(r["score"], 2)) for r in ok if r["id"] in leaked])
    print("errors:", [(r["id"], r["error"][:120]) for r in rows if "error" in r])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("stage", choices=("extract", "judge", "report"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--arm", choices=("fix", "norule"), default="fix")
    ap.add_argument("--schema", choices=sorted(SCHEMAS), default="v1",
                    help="v2 adds literal_claim/knowledge/p_sincere to the non-literal field")
    ap.add_argument("--set", nargs="*", default=["heldout", "probe"],
                    choices=sorted([*SETS, *EXTERNAL]))
    ap.add_argument("--data-dir", type=Path,
                    help="directory holding isarc/ and mustard/ downloads (kept out of the repo)")
    ap.add_argument("--dry-run", action="store_true", help="extract stage: count rows, no calls")
    ap.add_argument("--only", nargs="*", default=[])
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--ceiling-usd", type=float, default=0.25,
                    help="extract stage: stop starting rows once list-price spend reaches this")
    ap.add_argument("--claims", help="JSON {id: ironic claim} for held-out sarcastic turns")
    args = ap.parse_args(argv)
    SCHEMA["active"] = args.schema
    {"extract": stage_extract, "judge": stage_judge, "report": stage_report}[args.stage](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
