# S1 coverage follow-up

Reviewed commit `f68a3e6d79de84408a5a7201241fc4a48cb1ce87`. The existing reachability and wiring reviews are preserved. Each new verdict addresses the specific check described in the record. Current means the reviewed inputs match. A failed check can be current. Older findings remain open unless separately resolved.

## Evidence limits

This is a targeted source and test review. It does not certify production data, prove absence of races or clear release issue #1106. Registry exclusions are unchanged. Prior verdicts with different governing records were superseded separately to preserve history.

The first 82-module run passed 1,821 cases and deselected 68. The additional 138-module run passed 4,064 cases, failed one, skipped seven and deselected 66. Both used Python 3.12 on Windows and excluded online and live markers. The additional run shortened pytest IDs above 32,000 characters without changing inputs. The startup warning in the first run is tracked by #1901.

The failing deep glob fixture returned Git exit 128 during setup. The same node passed with a shorter temporary root. This is a failed portability check even though the assertion passed on retry. Skipped nodes receive no pass credit.

[CI run 52876089805](https://github.com/Archolith/menhir/actions/runs/52876089805) ran on 3a6b7ed5b53c9a8bee8995dc186089f4fdcecc70. There is no source, test, script, workflow, project configuration or lockfile diff to the reviewed commit. CI references below identify passing test names observed in individual job logs. A passing named case does not establish that every parameter variant ran.

## Review controls

The queue-health probe used 24 then 25 groups of two retryable failures plus a single terminal failure. The warning and manual count disappeared in the second case. The self-link check used separate recording stores for the repository and its supplied executor. Only the base store received a write. The CI marker refusal covers a different ordering. The prior transfer, timeout and age counterexamples are retained against the unchanged implementations.

## Results by unit


### S1.1.3 · Secret scrubbing, scanning and blocking

[Record 3818ac19](../audit/records/3818ac19-91cf-4097-a5ab-c47a091d7a3b.json) covers A02, A03, A11, A13.

[Record 42ac1775](../audit/records/42ac1775-9149-48a8-9004-0353135b0dc7.json) covers A06, A07, A15.

[Record 43d3f29f](../audit/records/43d3f29f-348f-4e58-8d9c-3299095c6636.json) covers A04, A05, A08, A10, A12, A14, X01, X02, X03.


### S1.1.7 · Scoped preferences

[Record fd5bdc0d](../audit/records/fd5bdc0d-5229-4eb2-ae47-c4338b9ab1f1.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.1.8 · HTTP, CLI and MCP entry points

[Record 54437297](../audit/records/54437297-bee0-48e9-845a-8b3338717455.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.1.9 · Admission, validation and limits

[Record eda997ab](../audit/records/eda997ab-9647-4e42-86c3-c1ac0f4eade0.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.1.10 · Queue, pending writes and temporal storage

[Record f474f840](../audit/records/f474f840-52ab-4c74-9ca5-7f4ba0389199.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.2.3 · Failure classification, retry and budgets

[Record 9b2bb68c](../audit/records/9b2bb68c-9983-4f82-bf56-a1f61b2aab1a.json) covers A03, A04, A06, A07, A08, A10, A12, A13, A14, A15, X01, X02, X03.

[Record ba8325cd](../audit/records/ba8325cd-2571-4a56-a4d7-16a11585c0b7.json) covers A02, A05, A11.

- **A11 failed.** The ordinary backlog fixtures miss a rare terminal group outside the top 25.
- **A03 failed.** The last terminal group disappears from manual-review counts behind 25 more frequent groups.
- **A06 failed.** Class totals derive from truncated signatures and can disagree with total failed.
- **A07 failed.** The warning includes the top error with only newline replacement.
- **A13 failed.** The parked-backlog warning promise is broader than its capped query.
- **A14 failed.** A permanently parked episode can be omitted from intervention reporting.
- **A15 failed.** Adding the 26th group suppresses the only terminal warning.
- **X01 failed.** fetch_failed_error_signatures reads processing_error without erasure predicates.
- **X02 failed.** A global error grouping can send unscoped error text to a shared log.

### S1.2.5 · Edge invalidation guard

[Record 192f91b3](../audit/records/192f91b3-1d53-4577-b5f9-4bf59742a5c9.json) covers A02, A03, A11, A14.

[Record 878969e1](../audit/records/878969e1-aea5-4fb2-b369-75c55cbf8f8d.json) covers A04, A05, A06, A07, A08, A10, A12, A13, A15, X01, X02, X03.

- **A07 failed.** The unfenced conflict MERGE copies kept_fact and cause_fact from the response without a new suppression read. No live disclosure was tested.
- **A12 failed.** The guard owner field is supplied but has no demonstrated consumer.
- **X01 failed.** The unfenced callback at graphiti_client_add_episode.py:305 calls the standalone conflict writer. Its MERGE lacks a marker or epoch check even though later erasure can remove conflicts.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_erasure_r2_scrub_online.py::test_cf331_conflict_caused_by_the_erased_episode_is_deleted_and_counted`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_erasure_r2_scrub_online.py::test_cf331_conflict_on_a_scrubbed_live_edge_is_deleted`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_edge_invalidation_statement_order_online.py::test_stored_time_in_another_group_is_not_read`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116996) for `tests/test_edge_invalidation_guard_online.py::test_guard_through_real_temporal_invalidation`.

### S1.2.6 · Canonical self binding

[Record 0c4e3104](../audit/records/0c4e3104-643d-4210-b8f0-9c9eadf96165.json) covers A04, A05, A06, A07, A08, A10, A12, A13, A14, A15, X01, X03.

[Record 39d9c860](../audit/records/39d9c860-875d-412a-9d70-0607dc282c04.json) covers A02, A03, A11, X02.

- **A11 failed.** The two-store probe found an ignored executor outside the ordinary binding assertions.
- **A04 failed.** link_self_tiers writes through the base store outside the supplied transaction on the Neo4j path. The marker-before-write CI case covers a different ordering.
- **A08 failed.** The repository accepts executor but does not use it in the query.
- **A12 failed.** The facade forwards a parameter the underlying method silently drops.
- **A13 failed.** The fenced helper promises transaction-local execution that the self link does not honor.
- **X01 failed.** A separate base call defeats the transaction binding of the fenced self link, issue 1902.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_erasure_r2_post_publish_online.py::test_cf337_self_tier_link_is_fenced`.

### S1.2.7 · Protocol-2 publish fence

[Record 5efddc69](../audit/records/5efddc69-6dc1-4a9f-9310-7ea995ead0dd.json) covers A03, A05, A11.

[Record 68432044](../audit/records/68432044-fa3a-407a-a718-e833f1049ded.json) covers A02, A04, A06, A07, A08, A10, A12, A13, A14, A15, X01, X02, X03.

- **A12 failed.** The unused attempt argument invites callers to rely on a nonexistent control.
- **A13 failed.** run_fenced_call documents one write transaction. The native branch instead holds a namespace lock across a separate recheck and executor call.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_menhir_publish_fence_online.py::test_a_late_failure_rolls_back_twin_link_and_context`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_menhir_publish_fence_online.py::test_run_fenced_writes_when_the_claim_holds`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_menhir_publish_fence_online.py::test_run_fenced_raises_fence_lost_on_a_marker_and_writes_nothing`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_menhir_publish_fence_online.py::test_run_fenced_epoch_and_erasing_ops_apply_only_with_a_gate`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_menhir_publish_fence_online.py::test_requeue_fenced_refunds_the_attempt`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_menhir_publish_fence_online.py::test_requeue_fenced_is_silent_with_a_marker`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/infrastructure/test_publish_fence_namespace_binding.py::test_run_fenced_namespace_mismatch`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/infrastructure/test_publish_fence_namespace_binding.py::test_run_fenced_blank_namespace_claim`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/infrastructure/test_publish_fence_namespace_binding.py::test_requeue_fenced_refuses_marker_and_wrong_namespace_but_not_erasing_ops`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/infrastructure/test_publish_fence_namespace_binding.py::test_requeue_fenced_proceeds_while_its_own_namespace_is_erasing`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/infrastructure/test_publish_fence_namespace_binding.py::test_requeue_fenced_isolated_from_other_namespace_erasing_ops`.

### S1.2.8 · Identity match scoring and mention surfaces

[Record a08c36b6](../audit/records/a08c36b6-5582-492d-8b4c-ad3a6a4b6c6b.json) covers A02, A06, A11, A14.

[Record d5c1d1de](../audit/records/d5c1d1de-1a21-4489-ace0-43fdbe2ca66d.json) covers A03, A04, A05, A07, A08, A10, A12, A13, A15, X01, X02, X03.


### S1.2.9 · Policy, clients and endpoints

[Record b4370ce0](../audit/records/b4370ce0-f39c-4172-ac81-32cef94640df.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_erasure_r0_online.py::test_held_erasing_op_requeues_before_extraction_with_growing_backoff`.

### S1.2.10 · Prompts, payload and repair

[Record 0cceed0d](../audit/records/0cceed0d-e734-4828-a8e0-e2dbe3ce01c2.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_menhir_publish_fence_online.py::test_happy_path_links_and_records_read_context`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693117142) for `tests/infrastructure/test_evidence_linkage_online.py::test_preceding_context_refused_while_fence_held`.

### S1.3.6 · Erase retry, re-send and damaged requests

[Record 1b538f22](../audit/records/1b538f22-14d8-4514-bb82-bff771d6a75a.json) covers A02, A04, A05, A11.

[Record c571bbf4](../audit/records/c571bbf4-7cab-4322-a024-8bc135990212.json) covers A03, A06, A07, A08, A10, A12, A13, A14, A15, X01, X02, X03.

- **A11 failed.** Two-claimant assertions cover duplicate dispatch, but the registered API boundary test needs a short parameter ID to run on Windows, issue 1901.

### S1.3.7 · Refusing writes of erased text and retry keys

[Record 7cb35e1d](../audit/records/7cb35e1d-db8a-414f-a6a5-3bd2aba64dac.json) covers A02, A03, A08, A10, A11, X02.

[Record e40be26b](../audit/records/e40be26b-adaf-4a05-8f30-db7e8e88d411.json) covers A04, A05, A06, A07, A12, A13, A14, A15, X01, X03.

- **A11 failed.** The erased key walk checks the cap. The shared API suite needs a shortened Windows parameter ID, issue 1901.

### S1.3.8 · Erase attempts, checked deletes and namespace member list

[Record 177b71d8](../audit/records/177b71d8-9864-4300-89df-1a0e3d67645d.json) covers A02, A03, A04, A05, A11.

[Record e13be6eb](../audit/records/e13be6eb-1d0b-4cf6-a39d-e62a94cd052d.json) covers A06, A07, A08, A10, A12, A13, A14, A15, X01, X02, X03.


### S1.3.9 · Erase result record and erase status

[Record ddd99207](../audit/records/ddd99207-1f9e-4542-a9d6-5cc31d7dc3bd.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.3.11 · Failure text

[Record b0f8018f](../audit/records/b0f8018f-027a-4308-9c1c-0ed2519a6528.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.3.12 · History and undo

[Record 48cb98ef](../audit/records/48cb98ef-2150-4283-834c-865f800f61cc.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A11 failed.** Task creation failure leaves an unawaited coroutine warning in the passing test, issue 1901.
- **A12 failed.** The three startup helpers duplicate the unscheduled coroutine cleanup gap.

### S1.4.1 · Capture, role and evidence

[Record 0744245f](../audit/records/0744245f-cfaa-4a00-a3ed-39952fdd0471.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A13 failed.** The manifest says every qualifying projection uses user but agent_quoted remains distinct, issue 1901.

### S1.4.2 · Graph writes and repositories

[Record 19ce57cc](../audit/records/19ce57cc-1c82-4d42-b6e2-e923beea8ae3.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.5.1 · Selection and bundling

[Record bf58f107](../audit/records/bf58f107-98dd-4172-9143-c6e2f817d9dd.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A11 failed.** The deep glob fixture exceeds the default Windows Git path limit. A short temporary root passed.

### S1.5.2 · Records and protocol

[Record 9be98c4f](../audit/records/9be98c4f-a01b-4dcf-8e83-62dc3b238416.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A11 failed.** The registered deep glob test fails while adding its Windows Git fixture before reaching the assertion. A short temporary root passed. Hostile archive tests read back actual entries.

### S1.5.3 · CLI and transfer

[Record 20832229](../audit/records/20832229-2917-4925-8ec3-b847f7ccf0d6.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A02 failed.** CLI stat failures escape before the upload error handler, issue 1901.
- **A05 failed.** A broken progress stream skips abort and leaves the upload receiving.
- **A08 failed.** Progress can raise a transport-external exception that bypasses the expected abort path.
- **A10 failed.** Two broken transfers can reserve both slots for the principal until expiry.
- **A11 failed.** The registered deep glob test fails while adding its Windows Git fixture before reaching the assertion. A short temporary root passed. The progress fault probe exposed a cleanup path missed by the normal transfer controls.
- **A12 failed.** Stat, file read and progress errors have three different cleanup paths.
- **A15 failed.** Broken output interrupts the normal status response and leaves no abort confirmation.

### S1.5.4 · Mode, staging and envelope

[Record f921a441](../audit/records/f921a441-e493-444e-86a5-b6c4e6a866eb.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.5.5 · Receipt and storage

[Record 7f3d7ae6](../audit/records/7f3d7ae6-a911-4d95-b604-9db4267daebb.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.5.6 · Extraction and leases

[Record aba41b35](../audit/records/aba41b35-302d-4dfa-8e50-76cc0c849392.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.5.7 · Promotion, shadow and views

[Record 0041a95b](../audit/records/0041a95b-3d1b-4b38-b15d-6e80c6249c87.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A13 failed.** The header orders completion before verification but the implementation verifies before complete_root.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_promotion_publishes_the_root_it_built`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_second_promotion_keeps_the_first_as_previous`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_failed_write_publishes_nothing_and_leaves_the_root_unreferenced`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_an_interrupted_write_propagates_and_leaves_the_root_unfinished`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_view_that_moved_during_the_build_supersedes_the_promotion`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_reused_root_is_verified_before_the_flip`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_an_already_current_retry_still_runs_post_flip_verification`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_an_already_current_retry_never_compensates_another_publishers_root`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_an_interrupted_post_flip_verification_still_compensates`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_verification_before_the_flip_costs_nothing_when_it_fails`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_root_abandoned_before_the_flip_can_never_be_published`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_write_that_outlives_its_lease_publishes_nothing`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_renewing_during_a_long_write_keeps_the_promotion_alive`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_promotion_that_fails_verification_is_rolled_back_to_previous`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_failed_compensation_degrades_the_view_and_says_so`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_degraded_view_refuses_the_next_promotion_entirely`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_retry_after_a_successful_publish_does_not_republish`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_retry_adopts_a_root_an_earlier_attempt_finished`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_retry_does_not_adopt_a_root_that_is_still_being_written`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_file_removed_from_the_project_leaves_the_graph_without_any_prune`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_the_root_left_behind_by_a_failed_promotion_is_reclaimable`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/snapshot/test_promotion_online.py::test_a_completed_but_unpublished_root_is_not_mistaken_for_a_live_one`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693117142) for `tests/snapshot/test_canonical_view_online.py::test_a_promotion_built_against_a_stale_generation_is_refused`.

### S1.6.1 · Queue and worker

[Record b5412715](../audit/records/b5412715-a8d5-4522-a458-c0b85aa27704.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.6.2 · Claims and lifecycle

[Record 0784bdc1](../audit/records/0784bdc1-4f8b-46b1-9565-11d31a6a8b57.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.6.3 · Maintenance and pending state

[Record 87095b81](../audit/records/87095b81-5bf0-44bb-9195-061b3f39453b.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A12 failed.** The raw capture supersession wrapper has no observed production consumer, leaving a second maintenance surface.

### S1.6.4 · Receipts and skip status

[Record 60045ae5](../audit/records/60045ae5-3028-4bd7-ae81-f34bcbcf3489.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.6.5 · Operator tools and output

[Record 8d69a015](../audit/records/8d69a015-284b-4034-a161-9c2c9208f6ae.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A02 failed.** The watch can report a late READY as on time, issue 1895.
- **A03 failed.** A polling interval larger than the budget defeats the advertised deadline.
- **A04 failed.** A transition after timeout can be observed before the expiry check.
- **A08 failed.** The watch interval can exceed the enclosing wrapper timeout.
- **A10 failed.** A two-second virtual budget took sixty seconds with a sixty-second interval.
- **A11 failed.** The late-ready synthetic control exposes a missing timeout assertion.
- **A12 failed.** Deadline enforcement is split across polling and the wrapper.
- **A13 failed.** Observed waits exceed the requested timeout.
- **A15 failed.** Late completion is indistinguishable from on-time readiness.

### S1.6.6 · Publication and receipts

[Record 1f4f41d9](../audit/records/1f4f41d9-a9ba-4db1-992d-111b77c4daa6.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A11 failed.** The registered suite omits the activation and retry-policy tests, issue 1901.

### S1.6.7 · Context and extraction

[Record 8190a8c5](../audit/records/8190a8c5-ca5e-4a4d-90e0-88ea589efb6a.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.6.8 · Failure, finalization and repair

[Record 402532f5](../audit/records/402532f5-1a73-4110-97bb-8d7e6fb4b1ef.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A04 failed.** Self-tier stamping supplies an executor ignored by the downstream link writer, issue 1902.
- **A13 failed.** The shared transaction guarantee breaks at the linked self writer.
- **X01 failed.** The structural link does not use the executor supplied by the fence.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_erasure_r2_post_publish_online.py::test_cf337_self_tier_link_is_fenced`.

### S1.7.1 · Decay rules and queries

[Record b1e2ad39](../audit/records/b1e2ad39-b79b-4bfb-be93-4ec9ad685bde.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A02 failed.** The age probe maps ISO and absent time to thirty days but native time to 120, issue 1896.
- **A08 failed.** Equivalent native and ISO instants yield different selection outcomes.
- **A11 failed.** The timestamp representation counterexample was missing from ordinary eligibility checks.
- **A12 failed.** Age interpretation differs between native and text input.
- **A13 failed.** The type-policy age threshold is not applied consistently to ISO dates.
- **A14 failed.** A qualifying older memory can retain the wrong compression priority.
- **A15 failed.** A fallback age silently explains a skipped eligible candidate.
- **X03 failed.** The same instant produced inconsistent eligibility across representations.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_erasure_r2_lifecycle_online.py::test_cf338_compress_from_a_pre_erase_read_is_refused`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_erasure_r2_lifecycle_online.py::test_cf338_compress_epoch_check_alone_refuses_a_stale_summary`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_erasure_r2_lifecycle_online.py::test_cf338_decay_sweep_carries_the_epoch_and_skips_scrubbed_nodes`.

### S1.7.2 · Actions, lifecycle and archive

[Record db890bcd](../audit/records/db890bcd-26e0-4864-b3c2-e5983bd22f85.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A10 failed.** Eligible deletion rows still incur work before the disarm, existing issue 851.
- **A12 failed.** The inert deletion branch still has candidate selection and mode handling.
- **A13 failed.** The apparent deletion modes overstate active behavior, existing issue 851.
- **A15 failed.** Candidate work can appear active despite the disabled delete operation.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_erasure_r2_lifecycle_online.py::test_cf338_rehydration_of_a_scrubbed_node_is_refused`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116720) for `tests/test_erasure_r2_lifecycle_online.py::test_cf338_rehydration_merging_an_erased_episode_is_refused`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116773) for `tests/test_decay_rehydrate_online.py::test_an_erased_node_is_not_restored_through_the_service`.

### S1.7.3 · Scope, visibility and policy

[Record 67a86774](../audit/records/67a86774-cb7d-4f49-9ee5-d984b751b6ac.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.7.4 · Actions and storage

[Record 54db893f](../audit/records/54db893f-7531-4c0c-9773-2a6fc93a295f.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.8.1 · Requests and dispatch

[Record 0e38772c](../audit/records/0e38772c-0c6c-47df-9f3e-20ca9ef4b93f.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.8.2 · Claims, twins, locks and receipts

[Record 4f86e567](../audit/records/4f86e567-0a23-49a0-87fe-1694836139e4.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.8.3 · Evidence purge

[Record 49587dad](../audit/records/49587dad-01ea-4a9a-88c3-b5f72f7bdd72.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A12 failed.** Three standalone helpers in _correlation_and_episodes_cypher.py have no confirmed consumer, complicating native-path ownership.

### S1.8.4 · Erasure queries

[Record 07234482](../audit/records/07234482-019e-473d-bba4-e13bcc85296f.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.8.5 · Rebuild, cleanup and compensation

[Record 5b1af7e6](../audit/records/5b1af7e6-1a11-42e0-b1ae-23f2ab145d9a.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.8.6 · Coordinator

[Record 49974d48](../audit/records/49974d48-bd40-406e-8dd8-0f3841d63218.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A13 failed.** The registered execution and replay ranges point to unrelated code, issue 1901.

### S1.9.1 · Read veto and fence

[Record b04c091a](../audit/records/b04c091a-4f1a-4f89-98c6-9ac3ceae4f8f.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A13 failed.** The manifest has obsolete seal and release references, issue 1901.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116773) for `tests/test_withheld_receipts_online.py::test_conflict_listing_drops_a_fenced_group_without_group_id`.

### S1.9.2 · Text and subjects

[Record 85bf8f73](../audit/records/85bf8f73-0842-4f3d-aceb-3802e2038f36.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.

- **A11 failed.** The registered selection omits the direct withheld-export tests, issue 1901.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693117142) for `tests/test_withheld_reads_online.py::test_export_refuses_while_a_fence_is_active_and_leaves_no_output`.

### S1.9.3 · Fence registry and release

[Record 2b0fbd9b](../audit/records/2b0fbd9b-f619-4cc2-ad3e-6e1770450fca.json) covers A02, A03, A04, A05, A06, A07, A08, A10, A11, A12, A13, A14, A15, X01, X02, X03.


### S1.9.4 · Provenance and reads

[Record 3d91ff41](../audit/records/3d91ff41-674d-40e0-99c7-49cd734ce86b.json) covers A05, A06, A07, A14, X01, X02, X03.

- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_sealed_cited_source_fences_the_job_and_sends_nothing_to_the_llm`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_namespace_erase_in_flight_fences_the_job_and_sends_nothing_to_the_llm`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_seal_between_load_and_apply_refuses_the_apply_without_spending_an_attempt`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_fact_citing_a_foreign_silo_episode_never_sends_its_text_to_the_llm`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_fact_with_only_sealed_sources_is_not_deleted`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_item_outside_the_repair_namespace_is_marked_obsolete`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/test_rederive_source_loading.py::test_source_times_aligned_valid_at_then_created_at_then_none`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/test_rederive_source_loading.py::test_blocked_episodes_beyond_the_limit_still_fence_the_item`.

### S1.9.5 · Reconstruction

[Record 3ad3031d](../audit/records/3ad3031d-ea2d-4e08-8226-baaef6f81cf9.json) covers A05, A06, A07, A14, X01, X02, X03.

- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_sealed_cited_source_fences_the_job_and_sends_nothing_to_the_llm`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_namespace_erase_in_flight_fences_the_job_and_sends_nothing_to_the_llm`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_seal_between_load_and_apply_refuses_the_apply_without_spending_an_attempt`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_fact_citing_a_foreign_silo_episode_never_sends_its_text_to_the_llm`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_fact_with_only_sealed_sources_is_not_deleted`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_rederive_fence_online.py::test_item_outside_the_repair_namespace_is_marked_obsolete`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116704) for `tests/test_derived_rederive_1005_live.py::test_reembed_refuses_a_reflagged_fact_and_obsolete_applies`.
- [CI evidence](https://github.com/Archolith/menhir/actions/runs/52876089805/job/163693116938) for `tests/test_rederive_source_loading.py::test_source_times_aligned_valid_at_then_created_at_then_none`.

## Test selection

The two lists reproduce the file selections. Use the repository environment and run from its root. The temporary short_id plugin implements pytest_make_parametrize_id for strings longer than 32,000 characters. It returns the argument name, a dash, the string length and the suffix -chars. Other values use the default representation.

~~~text
tests/infrastructure/test_derived_erasure_dialect.py
tests/infrastructure/test_falkor_erasure_fence.py
tests/services/test_cf180_subject_export.py
tests/services/test_content_operation_redaction.py
tests/snapshot/test_extract_worker.py
tests/snapshot/test_snapshot_protocol.py
tests/snapshot/test_snapshot_receive.py
tests/snapshot/test_sync_cli.py
tests/snapshot/test_upload_client_offline.py
tests/test_905_906_878_publish_ready.py
tests/test_cf165_turn_evidence_direct.py
tests/test_cf261_verbatim_skip_reporters.py
tests/test_claim_reread_block_reply.py
tests/test_claim_reread_block_retirement.py
tests/test_claim_reread_block_scan.py
tests/test_combined_extraction_shape_483.py
tests/test_decay_logic.py
tests/test_decay_rehydrate_base.py
tests/test_delete_memories_batch.py
tests/test_derived_rederive_1005.py
tests/test_derived_rederive_874.py
tests/test_derived_rederive_unit.py
tests/test_edge_invalidation_guard.py
tests/test_episode_lifecycle.py
tests/test_erase_status_tool.py
tests/test_erase_target_validation.py
tests/test_erasure_backfill.py
tests/test_erasure_compensation.py
tests/test_erasure_coordinator.py
tests/test_erasure_derived_cleanup.py
tests/test_erasure_entity_timing.py
tests/test_erasure_inflight_race.py
tests/test_erasure_inflight_tombstone.py
tests/test_erasure_late_locks.py
tests/test_erasure_p4_lifecycle_gates.py
tests/test_erasure_r0_offline.py
tests/test_erasure_result_coordinator.py
tests/test_erasure_saved_queries_reply.py
tests/test_erasure_subjects.py
tests/test_erasure_suppression_contract.py
tests/test_erasure_text_writer_lint.py
tests/test_evidence_projection.py
tests/test_evidence_publication_intents.py
tests/test_fence_lock_off_event_loop.py
tests/test_heartbeat_lease_renewal.py
tests/test_high_wave1_remediation.py
tests/test_hook_capture_install.py
tests/test_identity_match_filter.py
tests/test_ingest_document_tool.py
tests/test_ingest_gate.py
tests/test_intake_status_880_879.py
tests/test_issue_1048_retire_judge_stale_window.py
tests/test_issue_876_preflight_budget.py
tests/test_keep_self_entity_lift.py
tests/test_keep_self_entity_retry.py
tests/test_keep_self_entity_runtime.py
tests/test_keep_self_entity_startup.py
tests/test_mcp_server.py
tests/test_memory_retire_census.py
tests/test_mention_surfaces.py
tests/test_namespace_erase_subordinates.py
tests/test_namespace_rebuild_erase_refusal.py
tests/test_preference_ingest.py
tests/test_preference_recall.py
tests/test_regression_state_machines.py
tests/test_retire_judge.py
tests/test_s1_enrichment_steps_retry_policy.py
tests/test_s1_extraction_policy_lane.py
tests/test_self_binding.py
tests/test_services_pipeline.py
tests/test_structural_anchoring.py
tests/test_turn_capture.py
tests/test_turn_role_extraction_policy.py
tests/test_unmatched_history_clear_startup.py
tests/test_unmatched_history_clear.py
tests/test_verbatim_skip_status.py
tests/test_verbatim_skip_worker.py
tests/test_view_erase_blank.py
tests/test_view_erase_cleanup.py
tests/test_withheld_export.py
tests/test_withheld_memory.py
tests/test_withheld_receipts.py
~~~

~~~text
tests/domain/test_identity_match.py
tests/domain/test_relation_said.py
tests/infrastructure/test_candidate_recall_backend_parity.py
tests/infrastructure/test_edge_containment.py
tests/infrastructure/test_edge_containment_polarity.py
tests/infrastructure/test_edge_containment_subject.py
tests/infrastructure/test_fact_ended_by_backend_parity.py
tests/infrastructure/test_falkor.py
tests/infrastructure/test_falkor_native_publication.py
tests/infrastructure/test_falkor_publish.py
tests/infrastructure/test_falkor_tier1.py
tests/infrastructure/test_falkor_tier3.py
tests/infrastructure/test_provider_402_billing.py
tests/infrastructure/test_provider_402_transient.py
tests/infrastructure/test_provider_quota_exhaustion.py
tests/infrastructure/test_turn_evidence_write_erasure_fence.py
tests/services/test_ingest_intake_validation.py
tests/services/test_lifecycle_skip_guard.py
tests/snapshot/test_extraction_lease.py
tests/snapshot/test_extraction_writer.py
tests/snapshot/test_hostile_corpus.py
tests/snapshot/test_hostile_manifest.py
tests/snapshot/test_limit_boundaries.py
tests/snapshot/test_receiver_and_bundler_guards.py
tests/snapshot/test_secret_filter_814.py
tests/snapshot/test_shadow_scan.py
tests/snapshot/test_snapshot_bundler.py
tests/snapshot/test_snapshot_provenance.py
tests/snapshot/test_upload_security.py
tests/snapshot/test_worker_memory_ceiling.py
tests/test_1007_retry_parking_recheck.py
tests/test_925_failed_retry_parking.py
tests/test_agent_quoted_evidence.py
tests/test_agent_quoted_repeat_evidence.py
tests/test_api_response_scrub.py
tests/test_api_routes.py
tests/test_api_tier_enforcement.py
tests/test_artifact_source_reconciliation_io.py
tests/test_backend_record_turn_evidence.py
tests/test_backend_scrub.py
tests/test_backfill_legacy_retention.py
tests/test_belief_commit_capture.py
tests/test_bootstrap_scope.py
tests/test_budget_refusal_disposition.py
tests/test_canonical_self_automatic_memory.py
tests/test_cf238_bootstrap_receipt_identity.py
tests/test_cf251_session_budget_refusal_is_retryable.py
tests/test_cf307_wrapped_rate_limit_retryable.py
tests/test_cf53_bootstrap_pin_requires_flagged.py
tests/test_codex_turn_evidence.py
tests/test_cypher_helper_rendering_stable.py
tests/test_decay_delete_census.py
tests/test_decay_delete_saga.py
tests/test_edge_invalidation_statement_order.py
tests/test_edge_invalidation_statement_order_records.py
tests/test_enrichment_failures.py
tests/test_erased_artifact_writes.py
tests/test_erased_candidate_writes.py
tests/test_erased_ingest_callers.py
tests/test_erased_key_records.py
tests/test_erased_mcp_refusals.py
tests/test_erased_memory_retry.py
tests/test_erased_todo_writes.py
tests/test_erased_turn_retry.py
tests/test_erased_work_artifact_writes.py
tests/test_erasure_attempt_guard.py
tests/test_erasure_attempt_replay.py
tests/test_erasure_attempt_wiring.py
tests/test_erasure_damaged_replay.py
tests/test_erasure_damaged_scope.py
tests/test_erasure_departed.py
tests/test_erasure_ended_mark.py
tests/test_erasure_explicit_scope.py
tests/test_erasure_fence_attempts.py
tests/test_erasure_gaps_survive_crash.py
tests/test_erasure_graph_step_record.py
tests/test_erasure_lost_inventory.py
tests/test_erasure_merge_journal.py
tests/test_erasure_merge_undo.py
tests/test_erasure_named_finish.py
tests/test_erasure_namespace_block.py
tests/test_erasure_operator_finish.py
tests/test_erasure_repair_row_fence.py
tests/test_erasure_reporting.py
tests/test_erasure_request.py
tests/test_erasure_resend.py
tests/test_erasure_reset_mode.py
tests/test_erasure_result_record.py
tests/test_erasure_retry_job.py
tests/test_erasure_status.py
tests/test_erasure_undecodable_request.py
tests/test_fact_ended_by.py
tests/test_failure_text.py
tests/test_graph_step_record_utf8.py
tests/test_graphiti_combined_extraction_closure.py
tests/test_graphiti_combined_extraction_patch.py
tests/test_high_wave4_pin_scope.py
tests/test_hook_secret_scrub.py
tests/test_identity_match_same_memory.py
tests/test_inferred_self_tier.py
tests/test_ingest_document_idempotency.py
tests/test_ingest_intake_event_loop.py
tests/test_issue674_pin_priority.py
tests/test_lifecycle_service.py
tests/test_llm_compression.py
tests/test_memory_admission_hook.py
tests/test_memory_retired_reads.py
tests/test_memory_type_policy.py
tests/test_merge_retention_rule1.py
tests/test_migrate_flagged_bootstrap_scope.py
tests/test_namespace_erase_members.py
tests/test_opencode_turn_evidence.py
tests/test_payload_scrub.py
tests/test_preference_scopes.py
tests/test_queue_health_surfacing.py
tests/test_recall_secret_guard.py
tests/test_relation_conflicts.py
tests/test_relation_said.py
tests/test_relation_said_recorder.py
tests/test_saga_complete_erasure.py
tests/test_saga_complete_erasure_named.py
tests/test_secret_scan.py
tests/test_secret_scrub_writers.py
tests/test_self_binding_corpus.py
tests/test_self_endpoint_collision.py
tests/test_self_identity_producer_census.py
tests/test_self_resolver_bypass.py
tests/test_sidecar_inventory_coverage.py
tests/test_split_unmerge_guard.py
tests/test_store_only_ingest.py
tests/test_temporal_repository.py
tests/test_turn_evidence.py
tests/test_turn_role_ingest.py
tests/test_turn_role_resolution.py
tests/test_turn_role_wiring.py
tests/test_turn_stash.py
tests/test_unattributed_undo_reply.py
tests/test_write_admission.py
~~~
