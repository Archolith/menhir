# Section 1 audit migration

On 2026-12-30 the [section map](../work-sections.md) expanded to nine subsections and 50 independently tracked units. Each new unit starts without inherited verdicts. Historical records keep the IDs used at review time. The registry stores successor links in [history.json](history.json).

| Retired ID | Previous scope | Active units |
| --- | --- | --- |
| S1.1.1 | Episode and document write intake with size bounds | [S1.1.8](units/S1.1.8.json), [S1.1.9](units/S1.1.9.json), [S1.1.10](units/S1.1.10.json) |
| S1.1.2 | TurnEvidence capture and episode admission | [S1.4.1](units/S1.4.1.json), [S1.4.2](units/S1.4.2.json) |
| S1.1.4 | Snapshot sync client | [S1.5.1](units/S1.5.1.json), [S1.5.2](units/S1.5.2.json), [S1.5.3](units/S1.5.3.json) |
| S1.1.5 | Snapshot receive and staging | [S1.5.4](units/S1.5.4.json), [S1.5.5](units/S1.5.5.json) |
| S1.1.6 | Snapshot extraction and promotion | [S1.5.6](units/S1.5.6.json), [S1.5.7](units/S1.5.7.json) |
| S1.2.1 | Enrichment queue, claims, leases and operator tools | [S1.6.1](units/S1.6.1.json), [S1.6.2](units/S1.6.2.json), [S1.6.3](units/S1.6.3.json), [S1.6.4](units/S1.6.4.json), [S1.6.5](units/S1.6.5.json) |
| S1.2.2 | Enrichment pipeline steps | [S1.6.6](units/S1.6.6.json), [S1.6.7](units/S1.6.7.json), [S1.6.8](units/S1.6.8.json) |
| S1.2.4 | Graphiti combined-extraction policy | [S1.2.9](units/S1.2.9.json), [S1.2.10](units/S1.2.10.json) |
| S1.3.1 | Decay, compression & rehydration | [S1.7.1](units/S1.7.1.json), [S1.7.2](units/S1.7.2.json) |
| S1.3.2 | Retention flags, bootstrap pins & retire/restore | [S1.7.3](units/S1.7.3.json), [S1.7.4](units/S1.7.4.json) |
| S1.3.3 | Erasure coordination & namespace erase | [S1.8.1](units/S1.8.1.json), [S1.8.2](units/S1.8.2.json), [S1.8.3](units/S1.8.3.json), [S1.8.4](units/S1.8.4.json), [S1.8.5](units/S1.8.5.json), [S1.8.6](units/S1.8.6.json) |
| S1.3.4 | Erasure fences, subjects & read veto | [S1.9.1](units/S1.9.1.json), [S1.9.2](units/S1.9.2.json), [S1.9.3](units/S1.9.3.json) |
| S1.3.5 | Derived memory reconstruction | [S1.9.4](units/S1.9.4.json), [S1.9.5](units/S1.9.5.json) |
| S1.3.10 | Clearing failure text and unmatched history | [S1.3.11](units/S1.3.11.json), [S1.3.12](units/S1.3.12.json) |

The 11 other units retain their IDs. The two review passes for `erasure_coordinator.py` share S1.8.6 because the registry requires a single owner for each file. Review execution before `check_name` and replay from `check_name` onward together before filing its verdict.
