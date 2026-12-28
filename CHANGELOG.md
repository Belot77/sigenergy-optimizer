# Changelog

## 2.3.117-haos128

Automated Morning Dump can recover once after an isolated untrusted sun observation. Recovery requires confirmed closure and self-consumption, fresh reports showing 30 seconds of settled grid flow and a new eligible decision using the same verified forecast. A second interruption or failed check leaves Dump off for that window. Added Decision Trace recovery status and simulated HA regression coverage.

## 2.3.116-haos127

Shortened the wait for fresh Home Assistant readings when Automated Evening Boost ends with export blocked during a confirmed Demand Window. If the early check lacks evidence, the normal recheck remains scheduled. Import blocking, battery restrictions and manual controls are unchanged. Brief grid draw is still possible.

## 2.3.115-haos126

When Home Assistant keeps reporting the same old export limit after accepting an increase during Automated battery discharge, the optimizer can now wait for a fresh report for up to six seconds from the original request. The extra observation releases the operator lock and never resends the increase. A changed policy, contradictory report or timeout triggers the existing safety checks. Manual, Force and Block can take over during observation. No settings changes are needed.

## 2.3.114-haos125

Fixed repeated opening and closing of the ordinary solar export limit when household load moved Evening Boost in and out of qualification around sunset. The limit stays closed when solar is weak, the battery is below the usual export floor and it is supplying the shortfall. The hold ends as soon as PV covers the load or reaches the productive solar threshold. Boost still requires 120 seconds of qualifying reports.

## 2.3.113-haos124

- Move battery time estimates and import and export status messages into `app/control_status.py`, preserving the displayed wording and the order in which reasons take priority.

## 2.3.112-haos123

- Move Solcast detailed forecast validation, local-day coverage checks, and energy totals into the forecast utility module with the existing results and control decisions.

## 2.3.111-haos122

- Show the Morning forecast cutoff on Overview using the latest completed decision. The card shows each policy's target solar date, trusted forecast and cutoff result, with states for missing evidence, Manual/Force and a disabled cutoff. The result describes one eligibility check and expires in the browser if status updates stop.

## 2.3.110-haos121

- Explain in the Overview card when Solar Bypass needs the remaining forecast for the house and battery or is waiting for the recovered forecast budget to hold. The detailed diagnostics and Decision Trace retain both reason codes.

## 2.3.109-haos120

- Add **Morning Minimum PV Forecast (kWh)** for new or renewed Morning Dump and Morning Slow activity. The setting defaults to 0 (off). A positive setting requires a trusted full-day forecast at or above the minimum for the target solar day. Already-applied activity continues under its existing guards.

## 2.3.108-haos119

- Replace **Copy Trace JSON** in Logs with **Download Recent Trace**, which saves the selected recent decisions as a JSON file.
- Move the morning refill timing calculation into the shared solar budget module while preserving its results and the optimizer's control behavior.

## 2.3.107-haos118

- Move the PV curtailment and possible hidden-PV calculations into their own module while preserving thresholds, Decision Trace output and controls, and actuator behavior.

## 2.3.106-haos117

- Keep normal PV and battery discharge capability available to serve the house when Demand Window blocks grid import, subject to existing independent limits. When the final import check rejects a previously approved import request, it also withholds the stale negative-price caps.

## 2.3.105-haos116

- Keep qualified, positive Solar Bypass export selected when a competing Solar Override resolves to a closed target.

## 2.3.104-haos115

- Recheck Demand Window immediately before a positive automatic grid-import limit write. If current OFF cannot be verified, request the existing restrictive close where authority permits and leave the original import decision uncommitted.
- Withhold permissive first-cycle fallback recovery writes when the final Home Assistant read reaches the existing 15-second settlement deadline. Keep restrictive actions available under their existing authority checks.
- Identify positive Medium-tier battery export in the Control Summary instead of displaying the generic export-blocked message.

## 2.3.103-haos114

- Open a compact Decision Trace preview with the latest Solcast verification status and up to 20 recent decisions.
- Fetch full JSON when requested for copying and show a recoverable timeout if the preview or copy request stalls.

## 2.3.102-haos113

- Verify Solcast restart handoff using a read of the integration's local cache and the exact saved forecast, with no fixed version list.
- Retain the original forecast expiry and expose the handoff results in the Home Assistant add-on log.

## 2.3.100-haos111

- Log the outcome of each one-time Solcast forecast handoff stage across a clean add-on restart.

## 2.3.99-haos110

- Move the existing Solar Bypass aggregate energy and detailed timing calculations into their own module while preserving their eligibility boundaries and diagnostic output.

## 2.3.98-haos109

- Move the existing Solar Bypass charge calculation into a standalone module while preserving its targets, decision reasons, and actuator behavior.

## 2.3.97-haos108

- Support the native Solcast `4.6.3` identity reported by the upstream v4.6.3 and v4.6.4 releases when revalidating a forecast after a clean add-on restart.

## 2.3.96-haos107

- Revalidate a verified Solcast forecast after a clean optimizer restart while its original deadline and native Home Assistant sensor evidence remain current.

## 2.3.95-haos106

- Show “Export target closed” when Solar Override was selected and the final export target is closed. Keep measured power in Power Status.

## 2.3.94-haos105

- Recheck authorization under the control lock before applying a queued mode change.
- Keep accepted dashboard ESS limits with their current Prevent Import & Export selection. A verified new entry uses current preset defaults.

## 2.3.93-haos104

- Confirm the Home Assistant SigEnergy Mode before each direct ESS write. Stop sending further commands when the mode changes or becomes unverified, and report the fields already accepted.

## 2.3.92-haos103

- Mark settings supplied by Home Assistant's `extra_env` as managed and reject dashboard edits to those fields. Restart after removing an override to edit that field from the dashboard.

## 2.3.91-haos102

- Save settings atomically during dashboard updates and add-on startup. An interruption before replacement leaves the previous complete settings file available.

## 2.3.90-haos101

- Explain Evening Boost's use of Export Limit Low, protected overnight reserve behavior, and the existing export priorities. Describe an overnight reserve requirement above full battery capacity in the export summary.

## 2.3.89-haos100

- Settings saves send only edited fields. Blank numeric inputs are rejected, explicit zero values are retained, and unsaved edits survive reloads and failed saves.

## 2.3.88-haos99

- Apply ESS Controls sends only edited fields. Untouched fields keep refreshing while an edit is in progress. If a request stops partway through, the dashboard lists the service calls Home Assistant accepted and refreshes status.

## 2.3.87-haos98

- Show the export closure and Maximum Self Consumption confirmation message in the dashboard and decision trace while an accepted fallback is pending.

## 2.3.86-haos97

- Evening Boost still closes if Home Assistant reports the sun below the horizon before updating the next sunset. Once the two reports confirm the same rollover and the restrictive controls are confirmed, Boost can keep the qualification time earned since its last reset. The rollover itself cannot reopen export, and the existing 120-second qualification still applies.

## 2.3.85-haos96

- Export settings explain where the High export limit applies. The dashboard distinguishes advisory Value Gate from the actual import-cost guard.

## 2.3.84-haos95

- The dashboard identifies Spike from the selected export policy and reports when export closure and Maximum Self Consumption are awaiting confirmation. The decision trace uses the same pending message when the decision holds export closed.

## 2.3.83-haos94

- Dashboard Thresholds and Settings pricing forms save edited fields and share saved values while preserving unsaved edits. An import-only edit no longer overwrites an export setting.

## 2.3.82-haos93

- Evening Boost can retain an already admitted and successfully applied automatic session through one verified natural sunset. Initial admission, readmission after interruption, and existing safety and settlement checks are unchanged.

## 2.3.81-haos92 published on 9 November 2026

Published on 9 November 2026 at 15:02:13 AEDT (2026-11-09T04:02:13Z) from `04eeaf153a2eb2b5fb22751664e33f807e0130a1`. Metadata PR #86 merged at `f2f4c6082dbb065809b7feeab3656d6fc1483987` with the tagged tree `f4af62f494c5acebe31a76765a82865da4194a5e`. Both platform images were verified against that source. [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.81-haos92) [Publication receipt](docs/HAOS92_RELEASE_CANDIDATE.md)

- Apply ESS Controls preserves an explicit PV Max of 0 kW. Blank, nonnumeric,
  nonfinite and negative PV Max entries show a form error before submission.
- Mode and ESS controls acknowledge successful API requests and refresh the
  dashboard. Hardware settlement still requires verified readback.
- The dashboard separates grid and ESS charge targets, Home Assistant limit
  reports, and measured power. Snapshot age and evidence labels identify
  stale, missing, or unverified readings.
- WebSocket status can report unavailable power evidence before the first
  optimizer snapshot.

## Prior published release 2.3.80-haos91 (9 November 2026)

Published at 07:29:56 AEDT (2026-11-08T20:29:56Z) from `6144d027496b2a1822219324eb37512d44b002c1`. Metadata PR #80 merged normally at `25c9c585f6a34614983584f4e937f0710f221ee5` and the merge tree matches the tag. Both platform images and tagged source were verified. The latest confirmed installation is .90. [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.80-haos91) [Publication receipt](docs/HAOS91_RELEASE_CANDIDATE.md)

- Includes PR #79's passive `o4_sunset_provenance` from the existing pre-application HA batch. It records report timing, sun horizons and observed control roles around sunset.
- Release validation passed 309 tests and 299 subtests. O4 sunset continuation and live acceptance remain open. [Control contract](docs/CONTROL_CONTRACT.md#passive-o4-sunset-report-provenance)

## Previous published release: 2.3.79-haos90 - 5 November 2026

Published at 2026-11-05T01:52:52Z (12:52:52 AEDT): [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.79-haos90). Tag source `00b837b34e5c26639dd8d2f0d4d448dbf4e452b7`, tree `6970c5ed6468ee272e4880bae685247af73ab967`, annotated tag object `801de298f8c834188aada2e0d7d2b4ed2dcab197`. Metadata PR #77 merged normally at `545a4bd6f80d8fb602a53e85a75b3eea68a4e0d1` (01:49:47Z); merge tree equals the tagged tree.

Build [41950610118](https://github.com/Belot77/sigenergy-optimizer/actions/runs/41950610118) succeeded at 01:47:10Z. Version/latest OCI index `sha256:f15fe33002420affaece797353fa53a191b1fa5a9ab2a7d7f7de48db78b2823e`; amd64 `sha256:11e5dc3a6e6c7812a8ec79dff67dc5570d110ab49353ac84f9bdf796d08776eb`; arm64 `sha256:e438157e4db05cf1bdecbd93397dbdeb81b9ff028f70f42490f49a23cabaae09`. Source fingerprint `sha256:da7274c7f7ae841163dee06028364d3ca0b07837b680c3a7bfc4c44092738ee5` uses SHA-256(sorted absolute image path + NUL + file bytes + NUL). All 11 compressed layers/diff IDs and 15 selected source files/modes per platform were verified using default TLS, without extraction or container execution. Independent helper/source-expectation, registry metadata/config and completed-proof consistency reviews are GO; independent reviewers did not redownload layer bodies. The offline verifier passed 73 cases. Prior immutable .89 index `sha256:1d9e0ed00453cb57698d04d3ca0ef972cf1e672a4bd87a369029334b647961b5` is unchanged. Post-publication tag/source/normal-merge/release/index checks passed.

This release carries PR #76's floor-stop admission retirement: after an already-applied automatic Morning Dump reaches its configured floor under trusted automatic application, further same-window Dump admission stops. No timer or floor change. Later same-window refill cannot restore Dump admission; restart forgets the process-local latch and current checks must pass again. Closure still needs its own proof, and the Dump floor is not a whole-system SoC minimum.

Pre-bump source validation passed 1,737 tests / 1,758 subtests; release checks passed 123 tests / 156 subtests. Independent reviews are GO. At publication, the latest confirmed installation was `2.3.78-haos89` / `352b61303e7b18da4a46b40ba57546e0c8baa1e7` from 5 November 08:02:25 AEDT. The operator-supplied startup at 13:01:03 AEDT on 5 November confirms `2.3.79-haos90` / `00b837b34e5c26639dd8d2f0d4d448dbf4e452b7`. Physical acceptance remains open. Auto update was confirmed off on 5 November. No agent-performed HA action occurred.

O4 Boost qualification/stability, O5 reserve/load/price policy, O6 broader handoff/depletion and O9 ownership/status work remain open. Relevant live proof, including .90 floor retirement and .89 changing deliberate-export targets, remains outstanding. Legacy O11 and O20 remain parked; provisional-tariff switching has no timer change. See [the .90 publication receipt](docs/HAOS90_RELEASE_CANDIDATE.md).

## Historical local release-preparation checkpoint: 2.3.79-haos90

PR [#76](https://github.com/Belot77/sigenergy-optimizer/pull/76) merged reviewed source `b06cf9edaa0279ef5ad36f404f2267628a6f1a60` normally at `52705dba6d90590a9cc292903dda76c6b810f769`; merge tree `845357ff62c9cbf56217e790dc1a47bb8465a4b5` matches the tested source. Five version markers and release/status docs now prepare `.90` locally. No release commit, tag, image build/publication or installation is included. `.89` remains latest published and confirmed installed.

After a genuinely completed automatic Dump, retire further same-window Dump admission when a trusted SoC reading reaches the configured floor during actual automatic application. Retain that stop through pending, failed or cancelled closure and reject stale permissive Dump decisions. Record a distinct floor-stop reason; physical settlement still requires its existing proof. Preserve independent owners, Manual/Force targets, controls and the configured floor. No timer or floor change. A later same-window battery refill cannot restart Dump; the latch is process-local and a restart forgets it. This correction is not in installed `.89`; rollback is withholding this preparation or a reviewed scoped revert. The pre-bump source passed 1,737 tests / 1,758 subtests; see [the .90 release record](docs/HAOS90_RELEASE_CANDIDATE.md) for release checks and physical-proof limits.

## Published release: 2.3.78-haos89 — 4 November 2026

Published at 2026-11-04T08:01:17Z (19:01:17 AEDT): [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.78-haos89). Annotated tag object `e29d5beddadf3e76b287d647ef354e55612857b1` resolves to source `352b61303e7b18da4a46b40ba57546e0c8baa1e7`, tree `0d4ce6a64772dd58136ed45483559b1ecb413104`. Metadata PR #74 merged normally at `2ce58a8e89b849c8588b960869610f3df703879d` at 07:58:50Z; merge tree equals the tagged tree.

Build [41795353716](https://github.com/Belot77/sigenergy-optimizer/actions/runs/41795353716) succeeded at 07:55:15Z. Version/latest OCI index: `sha256:1d9e0ed00453cb57698d04d3ca0ef972cf1e672a4bd87a369029334b647961b5`; amd64 manifest: `sha256:1834ef0c11a004b278cfcec9da8beca4a823989cba7ca9506477723c9349414c`; arm64 manifest: `sha256:6f9350b4b99dec2dc70b0940fe5dc7886b7eb5e9449098fbf41750143a50a3a2`. Source fingerprint `sha256:7cfbfe4221fcb49b979fa14e26deb028a87bf6e792aecf018cf12dad8cae3abe` is SHA-256(sorted absolute image path + NUL + file bytes + NUL). All 11 compressed layers/diff IDs and 15 source files/modes per platform were verified using default TLS, without extraction or container execution. Independent helper/source-expectation/registry metadata-config review and completed-proof consistency review are GO; the independent reviewer did not redownload compressed layer bodies. The offline verifier passed 73 cases. Previous immutable .88 index `sha256:cc6759bf5deb23e659083699840237288f744248ec053226acabe46722b7bb39` is unchanged.

Source tests passed 1,722 tests / 1,740 subtests. Disjoint release checks passed 16 static tests and 107 runtime tests / 128 subtests; no full suite was rerun for metadata/docs. These are software/publication checks, not physical acceptance. Auto-update was last confirmed off on 4 November. The operator-supplied 5 November 08:02:25 AEDT startup confirms installed runtime `2.3.78-haos89` and container source `352b61303e7b18da4a46b40ba57546e0c8baa1e7`. Installation identity is verified; physical acceptance remains partial.

### Historical local release-preparation checkpoint

PR #73 merged the shared `deliberate_export_target_correction_required` check. When the bounded deliberate-export target differs from the current observed export limit by more than 0.011 kW, both export-write and pre-discharge checks send that target through existing `exact=True` dispatch even when ordinary deadband would suppress the write. The existing setting-observation wait remains at most three seconds, followed by the unchanged final joint exact post-request guard before positive ESS discharge. Proof tolerance (0.011 kW) and request-identity tolerance (0.001 kW) are unchanged. PV-only behavior, valid same-target debounce, fallback on genuine settlement failure, and all qualification, timing, and policy thresholds remain unchanged.

PR #73 merged the correction from source `8c366db87ee955b06ba2d8d07f9808291c7e59da` at `eef008b6ba86e9efcdfd1f37795f374029215d88`; the merge tree is the tested tree `dfced95cb2064fe67177de2e8b5ee34d5b934f11`. The tests-first baseline had 16 failed checks and five passed checks (including subtests), reproducing the 24.00 kW wrapper error. After correction, the new module passed six tests / 15 subtests; the focused run passed 107 tests / 128 subtests in 97.45 seconds. The guarded full suite passed 1,722 tests / 1,740 subtests, zero failures (four warnings, 288.12 seconds). Guards allowed 75 memory and 2,208 isolated temporary StateStore/SQLite accesses plus 2,391 exact internal asyncio socket pairs, with no rejected external access. Protected database size/mtime metadata was unchanged and contents were not read; dotenv and settings environment-file access were disabled. Independent safety and documentation/scope reviews are GO. Static release checks passed 16 tests in 9.73 seconds; the separate runtime release check passed 107 tests / 128 subtests in 97.96 seconds. The fix may cause an additional target write. Publication was subsequently completed as recorded above; `.89` installation and live acceptance remain unverified. Withholding the candidate before publication or using a reviewed scoped revert before a future release were the rollback options.

## Historical published release: 2.3.77-haos88 - 31 October 2026 (superseded by .89)

Version 2.3.77-haos88 was published at 2026-10-30T23:42:25Z (31 October 10:42:25 AEDT): [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.77-haos88). The source is `41a2a93d27e3bd88146b68c77639f28193b3a565` (tree `e3c7f5b1f31c30ef54902937baf0f9cf59969c60`); annotated tag object `f7b5fd4f204a26c3b6c915c9417ddf54f5085a11`. Metadata PR #71 merged normally at `9579a3dbd7d7efd36367922809d118395f0eafee` at 23:41:50Z, with parents `2f0725602e339288efd1dbf5be07c229fa575c47` and the release source; merge tree `e3c7f5b1f31c30ef54902937baf0f9cf59969c60` matches the tagged tree.

Build [41145559636](https://github.com/Belot77/sigenergy-optimizer/actions/runs/41145559636) succeeded at 23:39:25Z. Version/latest OCI index: `sha256:cc6759bf5deb23e659083699840237288f744248ec053226acabe46722b7bb39`; amd64 manifest `sha256:116bd5668a8232f734096acde551c2774a662233afc94c839ae18358f7a73447`; arm64 manifest `sha256:0f91b913adde97bd49ab9c78ba05ccc4e4b70b03ebc13a6cc4f6eddf2ebaa4d7`. Source fingerprint: `sha256:7bd45c684e98c79b60b20bb6b671b01d8a7191f3deb91304b5606119a2d066fd`. Both platforms passed 11 compressed-layer/diff-ID checks and 15 source byte/mode checks. Independent metadata/source-expectation review is GO; it did not redownload all compressed layer bodies. The offline verifier passed 73 synthetic cases. Post-publication tag/source/merge/version/latest and prior-image checks passed; the immutable .87 index `sha256:b0e703483652a3b5ead7a1eb968f10dee2571c9d613f6d72e29a210c01d790f6` is unchanged. See [the detailed .88 publication receipt](docs/HAOS88_RELEASE_CANDIDATE.md).

The release includes the three narrowly scoped PR #70 changes: same-morning process-local Morning Dump retirement after a completed automatic export loses trusted timed refill feasibility (the independent 15% floor is unchanged); provider recovery only from unchanged, fully revalidated evidence for the same source/session before its retained deadline; and one additional MSC origin only when an accepted primary request misses exact proof after the existing 3-second wait and an accepted restrictive fallback also lacks proof. The MSC recovery uses the existing nonextendable 15-second budget; ordinary-close retry remains a subtype. These changes do not claim general resolution of historical MSC errors.

Retained source validation passed 1,716 tests / 1,725 subtests. Release checks passed 211 tests / 272 subtests, zero failures (202 warnings, 25.62 seconds); guards recorded 393 isolated temporary stores, no memory stores and no rejected paths. Protected database metadata was unchanged; dotenv/settings environment-file access was disabled. Independent source/safety, tests, release metadata and documentation/scope reviews are GO. These checks establish software/publication evidence, not live physical acceptance.

The operator confirmed .88 installed at 31 October 10:54:15 AEDT, runtime `2.3.77-haos88`, source `41a2a93d27e3bd88146b68c77639f28193b3a565`. The 2–4 November trace contains 38,710 unique records in the same session from 2 November 18:24:40 through 4 November 17:10:58 AEDT, with no sequence gaps. It records 16 failed application outcomes (13 on 2 November and three on 3 November); all 16 have an approximately 0.1 kW difference between desired and current export limits. The runtime deadband is not present in the trace; this correlation does not establish Home Assistant service-call rejection or prove live causality. The 4 November trace contains zero failed applications through 17:10:58 AEDT; it ends before the Evening Boost window.

Physical acceptance remains partial. On both observed days SoC was 99.9% at the refill deadline and reached 100% about two minutes later. On both observed mornings, Morning Dump ran and then closed at the 15% floor, with no re-entry during the sampled window; the previously seen floor-flapping concern remains open. Evening Boost closed at 79.9% on 3 November at 20:01:46 AEDT. O5 reserve-estimate instability remains open. The archive's older tail has been filled; the new uncovered interval is 6 minutes 56 seconds and is not established as a permanent gap. Remaining O4/O5/O6/O9 decisions, O11 legacy investigation, O20 parked redesign, historical O8 gap, deferred Demand Window question, and other live proof requirements remain as tracked below. Publication does not establish `.89` installation or authorize a further HA action.

## Historical .88 release-preparation checkpoint - before 31 October publication

Branch `release/2.3.77-haos88` is local release preparation based on `main` `2f0725602e339288efd1dbf5be07c229fa575c47`. PR #70 has already merged the combined 12-file change; the merged corrections are not in the published or installed `.87` image. The installed runtime/source remains `2.3.76-haos87` / `6a43077be1a59512bf44b1bb1c41aed410992c37`. Morning Dump keeps the independent 15% floor and adds process-local same-morning retirement after a completed automatic export loses trusted timed refill feasibility; restart loses the latch and all current gates must pass again. Provider recovery can reuse only unchanged, fully revalidated prior evidence from the same source/session before its retained deadline. MSC adds only `accepted_primary_msc_opening_unobserved` when the accepted primary request misses exact proof during the unchanged 3-second opening wait and the subsequent accepted restrictive fallback also lacks proof; any recovery uses the existing nonextendable 15-second budget. Ordinary-close retry remains a subtype, not a generic origin.

The merged full suite passed 1,716 tests / 1,725 subtests (206 warnings, 283.08 seconds); guards allowed 75 memory / 2,190 temporary stores and rejected zero paths. Independent receipt review is GO for the exact 12-file PR #70 scope. Release checks passed 16 modules with 211 tests / 272 subtests, zero failures (202 warnings, 25.62 seconds); guards recorded 393 isolated temporary stores, zero memory stores and zero rejected paths. Protected DB metadata stayed unchanged, and dotenv/settings environment-file access was disabled. Independent release-preparation source/scope and documentation reviews are GO. At that preparation checkpoint, no additional control changes, release commit, tag, publication, HA action or live setting change was included. Physical acceptance remains partial; see `docs/HAOS88_RELEASE_CANDIDATE.md` for release gates and evidence limits.

## Historical pre-merge integration checkpoint - combined dawn recovery - 31 October 2026

The approved 12-file local integration combined the Morning Dump refill-retirement, provider-trust recovery and narrowly qualified primary MSC opening-recovery changes. Its guarded full suite passed 1,716 tests / 1,725 subtests, zero failures. It later merged normally through [PR #70](https://github.com/Belot77/sigenergy-optimizer/pull/70); the current .88 release-preparation status and remaining release checks are recorded above and in docs/HAOS88_RELEASE_CANDIDATE.md.

## Historical published release: 2.3.76-haos87 - 30 October 2026 (superseded by .88)

Published at 2026-10-29T22:49:07Z (30 October 09:49:07 AEDT): [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.76-haos87). Metadata [PR #68](https://github.com/Belot77/sigenergy-optimizer/pull/68) merged normally at `77be45d70b665283a49ce249111f1fa6c6732c69` at 22:48:37Z, with parents `4ebdb82daf8a3c41efbab1f12366f413e382fbb2` and `6a43077be1a59512bf44b1bb1c41aed410992c37`; merge tree `de893cf6a0bae925025d22eb0099b5b6beb00b8f`. Annotated tag object `9a3ff193b8a79791a3eb333f75463365e939a9ba` resolves `v2.3.76-haos87` to source `6a43077be1a59512bf44b1bb1c41aed410992c37` and that tree.

Build [40968005213](https://github.com/Belot77/sigenergy-optimizer/actions/runs/40968005213) succeeded for the exact source. Version/latest OCI index: `sha256:b0e703483652a3b5ead7a1eb968f10dee2571c9d613f6d72e29a210c01d790f6`. The amd64 manifest is `sha256:9fb2e71617d7e943fd64aff45dbe011fb18c1642022dd8e25dbb539aa6e11051`; arm64 is `sha256:2e36eabf2820d78eabeff254fcdcd61ae8e680375c8b55a3adb041aa4e7d95fa`. Each platform passed 11 layer/diff-ID checks and 15 expected source byte/mode checks. Source fingerprint: `sha256:a80c8d7e425ec222b03ff731f0e9c50f810440f43776b96aa22131b163b999f2`. The author verified layer bodies; the independent verifier confirmed registry metadata and expected source, but did not redownload all compressed layer bodies. Offline OCI verification passed 73 synthetic cases. Post-publication tag, source, normal-merge, version/latest and previous-index checks are GO. Previous immutable .86 index `sha256:68ae9242488169b25525c53ef106eae92197a3f398aa3210344a43c6601b9359` remains unchanged.

The source includes PR #66 provider-payload/daylight separation and PR #67 bounded recovery for the two accepted restrictive-settlement origins. Retained source validation: guarded full suite 1,676 tests / 1,672 subtests, zero failures; focused five-module run 86 / 136; independent safety run 11 / 28. Release version/source-pinning checks passed 16 tests, six runtime modules passed 96 / 141, and the offline verifier passed 73 cases.

Subsequent supplied evidence for .87: the 30 October 12:54:06 AEDT startup identified runtime `2.3.76-haos87` and source `6a43077be1a59512bf44b1bb1c41aed410992c37`; the 31 October trace continued to identify it through 08:39:26 AEDT. Auto-update was last confirmed off on 29 October. PR #70 was not in published .87 and was later released in .88. This historical identity does not establish a .88 installation or physical acceptance.

The supplied startup/trace establishes only the `.87` installed identity. No `.88` startup/source proof or physical acceptance is supplied. Outstanding live evidence remains provider recovery after the next scheduled update, the Morning-to-Solar charge/export handoff and deadline behavior, request-correlated MSC/close recovery, and Boost qualification on an eligible forecast day under its unchanged 120-second rule. At each publication, report shipped changes, remaining engineering/policy work, missing live proof and the next authorized action.

## Historical pre-merge checkpoint - Solar provider daylight validation - merged by PR #66 - 2026-10-30

- Separate forecast payload validity from Solar daylight ownership: a valid provider payload below the horizon can maintain provider freshness, while the independent trusted daylight/sunset gate still prevents Solar ownership or dispatch. Provider source, generation, same-day coverage, high-water, reconnect and deadline checks remain unchanged. Targeted tests passed 10 tests / 5 subtests after the fix (tests-first: 6 failures, 4 passes); combined focused validation passed 117 tests / 145 subtests including this module. The guarded full suite passed 1,653 tests / 1,635 subtests, zero failures; the final cached-payload sunrise refinement passed the ten-test module again. Independent source/test and docs/scope reviews are GO. Local only, uncommitted, unpublished and uninstalled. Safest rollback is withholding the candidate or a reviewed scoped revert. Validate first with a non-live preview; supervised startup/provider-poll/sunrise checks require separate approval. No monitor-only mode is claimed.

- Post-merge receipt: PR #66 merged normally at `0e0fa8a5e2779d318390124a34ff9e1b8cabd4ed` (parents `5f32ec510c6314aed91587c5efb957442fdd0046` and `beff7112b7f18e0bfe016458e3f095eabdf25651`; tree `cb513e17aa9756d9e1a133b514d4d962f9f478bd`). The fix is merged in source but not included in published .86; release/version markers and installed .86 identity remain unchanged. The merge does not establish physical acceptance or prove the sole live provider-poll cause.

## Historical published release: 2.3.75-haos86 - 2026-10-29

- [Published](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.75-haos86) at 2026-10-28T22:53:02Z (29 October 09:53:02 AEDT). Metadata PR #64 merged normally at `3f94c6a86b0f7163d6f7762cddf123a509644be2`; annotated tag object `901b75918082666f2ade9027c222d14ffc709819` resolves to source `74f21875e9a30e561d78644c4a5b0791becccc83` and reviewed tree `711fe705180524edf12bbc45d790541ae120a724`.
- Merged PR #63 repairs the identity-bound failed-close recovery deadlock: retry an unaccepted restrictive close and require later close/MSC proof without weakening authority or independent restrictions. The separate dashboard snapshot policy is unchanged. Release metadata adds only five version substitutions and scoped docs.
- Build 40782770509 succeeded. Both platforms passed 22 total layer/diff-ID checks and 15 source byte/mode checks each. Version/latest index: `sha256:68ae9242488169b25525c53ef106eae92197a3f398aa3210344a43c6601b9359`; fingerprint `sha256:d362aad0e623fdd6a63134cdee0803bdcd8d23a6d9228690149ec40ffec05bba`. Independent registry metadata/source expectations GO; full layer bodies were verified by the author only. Offline verifier: 73 cases passed. Immutable .85 index unchanged. Post-publication tag/source/normal-merge/index checks passed.
- Retained source full suite: 1,643 tests / 1,630 subtests. Disjoint release runs: 16 static tests and 42 runtime tests / 61 subtests, zero failures. Independent reviews GO. At publication (29 October 09:53 AEDT), auto update was confirmed off and latest supplied installed identity was .85 (07:25:16). A supplied 09:55:23 AEDT startup later confirms runtime 2.3.75-haos86 and source 74f21875e9a30e561d78644c4a5b0791becccc83; this establishes process identity at that time, not physical recovery or ongoing acceptance. See docs/HAOS86_RELEASE_CANDIDATE.md.

## Historical pre-merge recovery checkpoint - merged by PR #63 - 2026-10-29

- Supplied recent trace summary: 500 rows from 07:46:40 to 08:25:03 AEDT; 113 succeeded, one failed, 386 pending. HA commands failed at 07:55-07:56; fallback export-close acceptance was false. Later exact-MSC/current-export-close reports were fresh and accepted, but the close epoch remained unaccepted and pending recovery retried MSC only.
- Local recovery implementation: for an actual identity-bound pending epoch with an existing close boundary and close_accepted=False, renew the restrictive close even if current state reads closed. Retire the retained MSC phase, require a later closing report, then dispatch MSC and require a later exact-MSC report. Readback alone does not establish acceptance. A successful fallback close can be accepted for this sequence without converting the overall application to success.
- Preserve legacy identity-None/non-live behavior, trusted-closed startup with no close boundary, accepted-close omission, Manual/Force, authority and independent restrictions. Separate UI stale-snapshot behavior during pending is out of scope. Tests-first primary regressions both failed before the repair; afterward 11 new tests / 24 subtests and 166 existing tests / 171 subtests passed. Final guarded full suite: 1,643 tests / 1,630 subtests, zero failures (206 warnings, 278.26 seconds; 75 memory / 2,047 isolated temporary stores). Independent source/test review GO; independent docs/scope review GO. No commit, push, version bump, publication or HA action. Safest rollback is withholding this local candidate or a reviewed scoped revert.

## 2.3.74-haos85 - published release - 2026-10-28

- Published at 2026-10-28T06:39:02Z: [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.74-haos85). Metadata PR #61 merged normally at `ca569f1b8b44e892f2eec471cae573c175f36ad5`; annotated tag object `8fc43ef082498766561acb15157175e48906adb3` points to source `72bd1fdfdc824b019a5eba43f991e3ef0ee5bbe1`, tree `3ed6e5a677f1af72cfac503be91fe725375ea15b`. Build 40644593573 succeeded.
- Version/latest index: `sha256:68a15730cd18592d153a27f29e4e801c5581c28680e86c299cdd9f478c120329`; amd64 and arm64 manifests passed 11 layer/diff-ID checks and 15 expected source byte/mode checks each. Source fingerprint: `sha256:ad811c36d2a1f6708cbc9e5a6badfd53f4bdea73221e7df205f438db8e44d4be`. Independent registry metadata/source expectations are GO; full layer bodies were checked by the author verifier and not redownloaded by the independent reviewer. Previous .84 index remains unchanged. The offline synthetic verifier passed 73 cases.
- The release contains the merged PR #60 Solar fill-progress allowance and retain-only completed-total rebase, narrow Solar Dip helper currentness, bounded MSC pending request timing/waiting classification and passive reserve-capacity explanations. Source full validation passed 1,632 tests / 1,606 subtests. The two disjoint guarded release runs passed 16 tests and 72 tests / 175 subtests; no full-suite rerun was done for version literals/docs.
- Automatic updates were confirmed off on 28 October. The supplied 29 October 07:25:16 app log confirms runtime signature 2.3.74-haos85 and source commit 72bd1fdfdc824b019a5eba43f991e3ef0ee5bbe1; physical acceptance remains unverified. A charging allowance may reduce immediate export and cannot guarantee absorption, full SoC or physical stability. See docs/HAOS85_RELEASE_CANDIDATE.md.

## Historical pre-publication source candidate - merged by PR #60 - 2026-10-28

- Prioritize present Solar fill progress: protected remaining fill energy divided by time to the existing deadline, retaining higher urgent charging need, trusted normal capability and upward 0.01 kW precision. This may reduce immediate export; it cannot guarantee charging or a full battery.
- Retain only a genuinely completed total through pure time/SoC floor movement in the same trusted context. Preserve downward feedback, retry penalties, command epochs, final proof and all ownership/safety restrictions; proposed, pending, failed or invalidated targets cannot grant retained permission.
- Correct only the persistent `input_select.*` Automated helper upper-age test for Solar Dip. Finite nonfuture current-read provenance remains mandatory; device, Remote EMS and flow age limits stay unchanged.
- Preserve accepted unchanged pending close/MSC request boundaries only within the same actual-reader/source/control epoch and existing report horizon. Expiry, contradiction, replacement or invalidation requires a new dispatch/latest boundary. Pending stays uncommitted; scheduler/startup report intentional waiting without ERROR stack traces. Genuine failures remain errors. Bounded passive observations grant no permission.
- Add passive reserve-energy/full-capacity-shortfall explanations while preserving raw reserve floors, export-surplus calculations, the 100% HA-helper bound and all actuator targets. No new load model or reserve/price policy.
- Combine lifecycle and interaction regressions with guarded temporary/memory storage. Integrated source/test independent review GO; 365 affected tests / 495 subtests and 8 new interaction tests / 16 subtests passed. Final guarded full suite passed 1,632 tests / 1,606 subtests, zero failures (206 warnings, 274.24 seconds; 75 memory / 2,018 isolated temporary stores). Independent documentation/scope review GO; standalone results remain evidence for their original stages only. At this pre-publication checkpoint there was no release/version bump, commit, push or live action. Rollback was withholding the candidate or a later reviewed scoped revert. See docs/CURRENT_STATE.md.

## 2.3.73-haos84 - previous published release - 2026-10-28

- [Published at 03:51:01 UTC](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.73-haos84). Tag/container source `bc1439120ab6c68d5983768ffd678bb62fedefb8`, tree `8ae40a1ef597ce3e07578e1fddb2483910337d35`. Metadata PR #58 merged normally at `f7025eac808534428035d8dd7d842661da1ae18e` with the exact tagged tree. Build 40628165315 passed; all 22 layer/diff-ID checks and 15 source byte/mode checks per platform passed. Independent proof GO; previous immutable .83 remains unchanged. See docs/HAOS84_RELEASE_CANDIDATE.md.
- Include merged PR #55 charge-readback report metadata and PR #56 Evening Boost helper currentness: unchanged currently read trusted mode helpers no longer need a new value/report timestamp every 120 seconds; device freshness and advancing load qualification remain enforced.
- Retain an already-proven pending MSC request before PV-only reopening instead of resetting its proof with an identical command. Fresh exact MSC, request-correlated export closure, epoch identity/boundaries and current authority remain mandatory; consume only after successful automatic completion.
- Qualify repeated maintenance only for an unchanged already-open bounded `MSC_SURPLUS_CEILING`, using later real-reader/joint proof after the original MSC and export-opening requests. Completed commands and baseline booleans alone grant no permission. Preserve target/request identity, continuity generation, owner checks and restrictive fallback. A one-time same-setting startup anchor requires a final live exact-target check and later post-write report; it never reopens a reduced ceiling.
- Add bounded passive request/report evidence and error codes to application traces, with existing reads only, scalar allowlists and recorder failure isolation. Pending retry/latest-request rules, three-second waits, independent protections and Manual/Force remain unchanged. Historical errors and physical behavior still require evidence.
- Validation: final focused 56 tests / 41 subtests and full guarded suite 1,574 tests / 1,520 subtests passed, zero failures (206 warnings). Release checks passed 93 tests / 104 subtests. Independent source/safety, docs and image-proof reviews GO. Installation/settings and physical acceptance remain separate. Rollback is a reviewed scoped revert; live rollback needs a verified backup/reinstall path.

## Historical local candidate — Evening Boost helper currentness — 2026-10-28

- A current, trusted persistent mode `input_select` can have valid current chronology despite an old `last_reported` (or `last_updated` fallback); the duplicate Boost re-entry upper-age cap could still reject it and reset qualification. This candidate skips only that upper-age cap for the current-read trusted mode observation. Availability, freshness, expected value, finite non-boolean timestamp, and non-future chronology remain required (`0 <= age`; even one second in the future is rejected).
- Remote EMS and device age limits, trusted load/sunrise evidence, 120-second advancing load-report span and monotonic qualification, 60-second report-gap reset, Manual/Force ownership, dispatch authority, current limits, reserve/price and MSC protections, and immediate failure closures remain unchanged. No separate safety hold or Boost redesign is added.
- Validation: four reported tests-first failures reproduced; the seven new methods then passed with 25 subtests. Applicable checks passed 247 tests / 190 subtests; full suite passed 1,535 tests / 1,481 subtests (206 warnings, 260.16 seconds), zero failures. Dotenv disabled; full-suite database guards allowed only 75 memory / 1,854 isolated temporary constructions. Independent safety and documentation reviews GO. The supplied 3,955 closed live decision records are consistent with this helper-age gate, but raw rejected timestamps are absent from the supplied evidence, so no live cause is established. SolarDip helper-age follow-up and recurring MSC failures remain separate open issues. Local only: no release, installation, or live change. Rollback is a scoped revert of the helper-age exception.

## Historical pre-merge charge readback candidate — merged in PR #55 — 2026-10-28

This candidate later merged normally in [PR #55](https://github.com/Belot77/sigenergy-optimizer/pull/55), source head `f6eb5ef1080b10e07aa40d2e5f07850f1ecd54a2`, merge `223ac22356fcb0fc3e8f21aaa639b2fc013165c1`. The following entry records its pre-merge context.

- Add `cfg.ess_max_charging_limit` to `_read_state` report entity IDs so unchanged charge-limit observations can use HA's `last_reported` timestamp when establishing freshness. Exact-state / `last_updated` correlation remains. Missing or malformed metadata may use the existing `last_updated` fallback; stale metadata remains subject to existing freshness checks. Conflicting state / `last_updated` metadata sets `_actuator_metadata_conflict` and rejects the observation timestamp. Existing age, post-command, matching, and coherent-flow rules are unchanged.
- No timestamps are synthesized. An HA metadata batch failure can reduce readback availability, and this cannot compensate for an integration that does not report the entity.
- Validation: initial two regressions reproduced; final applicable run passed 221 tests / 172 subtests (202 warnings). Independent source/test review GO. An existing deadline timing test initially woke 9.441 ms early; isolated baseline/candidate checks and the complete applicable rerun passed. No assertion was weakened. The supplied 448-row `.83` trace has every readback `fresh=false` and the same report time (`06:04:53.712060` AEDT); the supplied Morning partial-qualification export was not seen (maximum `3.557 kW` versus `14.5 kW`). This candidate is not live-validated. Supplied startup evidence identifies `.83` at 07:42:15 AEDT on 28 October (`2.3.72-haos83`, source `51d370a559397e52e2b5f5012733b87fab7a8096`); physical acceptance remains unestablished.
- Boost’s 3,955 selected decision records on 27 October and recurring MSC failures remain separate open issues; this change does not address them. Rollback, if later committed, is a scoped revert of the report-entity query addition.

## 2.3.72-haos83 - published release - 2026-10-27

- [Published at 04:13:16 UTC](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.72-haos83).
  Tag/container source `51d370a559397e52e2b5f5012733b87fab7a8096`, tree
  `d0c370d71c1ac965c59de02901b6541b3e15fc96`. Metadata PR #53 merged normally at
  `ba3642cf66019614da0265e0b62426c124d910a7` with exactly the tag tree.
- Include source PR #52: bounded Morning physical charging relief replaces full
  normal-cap jumps. Completed commands, distinct matching ESS reports and later
  coherent flows gate increases; forecast refill and other priorities stay independent.
  Current authority, failure/reset rules, MSC protections and independent limits remain.
- Retain source validation: 1,525 tests / 1,450 subtests passed; release checks:
  37 tests / 11 subtests passed, zero failures. Across both platforms, all 22
  layer/diff-ID checks passed, plus fourteen final source-file byte/mode checks per platform.
  Independent metadata/source proof comparison passed; previous .82 remains unchanged.
- Five version markers and release/status documentation changed during preparation;
  the final receipt is documentation only. No HA installation or live settings change.
  Hundredth-kW device precision and physical stability remain unproven. Solar feedback
  allocation and recurring MSC diagnosis remain open. See docs/HAOS83_RELEASE_CANDIDATE.md.

## 2.3.71-haos82 - published release - 2026-10-27

- Published at 00:24:22 UTC: [GitHub release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.71-haos82).
  Tag/container source af174d2745f283e3f2e297d57e72d58fada62cb2, tree
  f858b292fd4e6d8b9b67c044bb314cbb9f9455de. Metadata PR #50 merged normally at
  4c3a2116d112f3eda97a950eb4893d32a0d77adf with the same tree.
  Build 40425641785 passed. Version/latest index:
  sha256:b286d224ee01bb54b5144cb6b3c642374d4e1c557df9c7074501f05179e51cb3.
  Immutable .81 remains unchanged. See docs/HAOS82_RELEASE_CANDIDATE.md.
- Include source PR #49: unknown/unpriced import history warns rather than
  vetoing otherwise-qualified battery export; available finite actual import
  prices retain their floor. Accounting coverage and retries remain unchanged.
- Recheck current Demand before fallback import recovery (O19). Trusted OFF may
  permit bounded recovery; ON/unknown/conflicting reports request the existing close.
- Restore bounded MSC house-serving ESS discharge after fresh authority and
  export-closure/MSC proof (O21), without requiring the old positive export
  target. Ordinary export checks remain; primary failure stays failed.
- Retained guarded source suite: 1,504 tests / 1,439 subtests passed, zero failures,
  206 warnings. Release checks passed 55 tests / 30 subtests, zero failures,
  202 warnings. Both platforms passed all 22 layer/diff-ID checks and fourteen
  target byte/mode checks each; independent proof review is GO.
- Solar allocation, recurring MSC errors and physical acceptance remain open.
  No HA installation or live settings change is included.

## Historical premerge O21 checkpoint - 2026-10-27

- Restore bounded MSC house-serving ESS discharge after a failed battery-export
  attempt only after current authority and fresh export-close/MSC proof.
  Ordinary deliberate export still requires its intended target.
- Preserve independent decision limits and normal configured/entity/hardware
  capability bounds. Decision-time snapshot semantics remain unchanged.
  The primary application stays failed; fallback succeeds only when its own
  proof and service requests succeed.
- Final guarded validation: 1,504 tests / 1,439 subtests passed, zero failures,
  206 warnings. Focused checks passed 24 / 30. Independent local review is GO.
  No commit, release, installation or physical acceptance is included.


## Historical premerge cost-policy checkpoint - 2026-10-27

- Record the approved cost-policy boundary: incomplete or unpriced import
  history alone is advisory and does not veto otherwise-qualified automatic
  battery-backed export. Any finite recorded highest actual import price
  available in the existing shared summary remains the cost floor even while
  history is incomplete; zero and negative prices are valid, and the floor
  is not a weighted average. Ledger coverage, sticky
  unknown-day flags, retained interval payloads and exact retries remain
  unchanged. The local integration candidate also includes the reviewed O19
  fallback Demand Window correction; both original worktrees remain preserved.
  No version or UI setting changes. Local validation and review are recorded
  in `docs/CURRENT_STATE.md`; this does not claim release, installation or
  physical acceptance.

## Historical premerge O19 checkpoint - 2026-10-26

- Recheck current Demand Window in the same final authority/settlement read
  before fallback can reopen grid import. ON or untrusted, malformed or
  conflicting evidence requests the existing restrictive 0.01 kW close, with
  current operator authority checked again.
- Three separate scripted cases exercise current Demand ON, unknown, and trusted OFF.
  In each, positive BATTERY_EXPORT fails, post-request EXPORT closes at 0.01 kW,
  and exact MSC proof is present. ON/unknown keep import closed; trusted OFF permits
  the fixture's 13.25 kW import recovery. The normal Automated ESS discharge
  capability restore is independently rejected: original GRID-EXPORT target (25 kW
  in this fixture) mismatches current EXPORT 0.01 kW. Both application statuses are
  false with `normal Automated ESS discharge capability returned failure`; ESS
  discharge capability remains 0.01 kW. Fixture values are not site or physical
  proof. This records the historical integration baseline; see the local O21 correction for current status.
- Preserve initial Demand/Standby/Morning Dump import blocks, request-specific
  MSC/export settlement, ordinary import policy and independently permitted
  ESS/PV recovery. Retain the existing 360-second freshness boundary and
  metadata-failure fallback; add no timer, threshold, setting or version bump.
- This correction is included in the local combined cost/fallback integration
  candidate. The combined offline suite passed 1,499 tests / 1,429 subtests, zero failures. Independent source/test review was GO for this local integration and characterization only; O21 was unfixed in that integration baseline; see the local correction for current status. No release or live action is included. See `docs/CONTROL_LIFECYCLE_REVIEW.md`.

## 2.3.70-haos81 - published release - 2026-10-26

- Published at 07:24:39 UTC (18:24:39 Sydney): [GitHub Release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.70-haos81). Tag/container source `247095a4f9905932c3f5716f3d1be6cee7b3c7f8`, tree `8a49610bcaee9fc41390c96580710136831a3ffe`. Metadata PR #47 normally merged at `f2a2d9a4b77ba6ce8e8ef40d419a6abe56f7d55f` with exactly that tree, after source PR #46. Preparation changed five version markers and six documents only.
- [Build 40284898464](https://github.com/Belot77/sigenergy-optimizer/actions/runs/40284898464) succeeded at the exact source. Version/latest index: `sha256:e3f58087681c0c08ab53b0b8263387e8388d0916796aea326fdf9344ba821526`. Both architectures passed all 22 compressed-layer and diff-ID checks, with fourteen target files each matching the tag. Independent helper/proof review is GO; 68 offline verifier cases independently passed. Immutable .80 is unchanged.
- Retained source validation passed 204 tests / 196 subtests, zero failures, 202 warnings, in 42.15 seconds. All 54 release/source-pinning/evidence/logging tests / 12 subtests passed in 13.86 seconds. No full suite was repeated for metadata or the final six-document receipt. No HA installation, exact installed .81 identity or physical acceptance is claimed. See [the publication receipt](docs/HAOS81_RELEASE_CANDIDATE.md).

- Add trace evidence for the pre-application ESS charge-limit readback and its
  provenance, the five measured flow observations, signed aggregate balance and
  Solar feedback command boundaries. Preserve missing/stale data as such; do not
  infer actual charging from a request or helper success.
- Preserve all control decisions, flow rejection, settlement, fallback, Manual/
  Force ownership and configuration. No allocation fix, archive backfill or
  live-system change is included.

## 2.3.69-haos80 - published release - 2026-10-26

- Published 25 October 2026 at 23:20:09 UTC (26 October 10:20:09 Sydney): [GitHub Release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.69-haos80). Tag/source `acb576747e808e927bdd7d12346c507da9b188b6`, tree `14103ec71d3b41ad6a85e2d8a149e3db705606bf`; metadata PR #44 normally merged at `77bde899da35b2f933304192a9c7226d9e5e9ef3` with the exact tag tree. Build [40243683190](https://github.com/Belot77/sigenergy-optimizer/actions/runs/40243683190) succeeded at that exact source.
- Version/latest OCI index: `sha256:91120b1039eec3915a37c6ff1a1210cf1cf5e79d97e3e1d9de31207206301a5a`. For amd64 and arm64, all 22 layer hashes, sizes and diff IDs were verified, and fourteen target files per architecture match the tag. Fingerprint `sha256:386444cfc2defee474052cc86cb473059d8f1551d67ad49832e4e352fd382cf4`. Immutable .79 index remains unchanged at `sha256:cbaa5f68e4830737abba90666e486b9db848b3a853d1c9138c33a93f3b02bdad`.
- Independent helper and complete publication-proof reviews were GO; 68 synthetic verifier cases passed. Retained source validation passed 122 tests / 10 subtests, zero failures, 202 existing warnings, in 68.94 seconds; independent logging verification passed all 30 cases. All 46 release/source-pinning/logging checks passed in 10.69 seconds, with 202 warnings and zero failures. No full-suite repeat was run.
- Auto-update was last confirmed off on 26 October before .79 publication; no new HA query was made. No installed .79/.80 identity or physical acceptance is claimed. The 65 failed application outcomes and 59 unsuccessful fallbacks remain unexplained. See [the .80 publication receipt](docs/HAOS80_RELEASE_CANDIDATE.md).

- Keep recognized successful 2xx `httpx` INFO request messages out of the built-in UI log buffer. Non-2xx responses, unknown formats, other loggers and warning/error messages retain their existing behavior. The filter is attached only to the UI handler; console logging and global logger levels are unchanged.
- Preserve the newest-first 500-record in-memory limit and existing log endpoints. This reduces diagnostic eviction by routine polls; it neither guarantees permanent error retention nor recovers evicted records or history lost on restart. Apart from the five release markers, no control, actuator retry, settlement, trace/accounting, configuration-value or workflow change is included. The immutable .79 image remains unchanged.

- Retained source validation passed 122 tests / 10 subtests, zero failures, 202 existing warnings, in 68.94 seconds; independent logging verification passed all 30 cases. Independent source/test/documentation review is GO. All 46 release/source-pinning/logging checks passed in 10.69 seconds, with 202 existing warnings and zero failures. Normalized comparison confirms exactly five marker substitutions plus six documents. This is not a full-suite or physical-acceptance claim.

## 2.3.68-haos79 - published release - 2026-10-26

- Published 25 October 2026 at 21:08:21 UTC (26 October 08:08:21 Sydney): [GitHub Release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.68-haos79). Tag/source `ea516ef6cabd9918dbea675694a9de3aa207c8af`, tree `8e7e6cf6cdcbb6196383352c2a351f055aed5912`; metadata PR #41 normally merged at `44419af295a47be24d5f06af3ed7cba83b2f27bb`. Actions run `40233491965` succeeded at the exact tag source.
- Version/latest OCI index: `sha256:cbaa5f68e4830737abba90666e486b9db848b3a853d1c9138c33a93f3b02bdad`. Both amd64/arm64 images were checked; all 22 layer hashes, sizes and diff IDs were verified, and fourteen target files per platform match the tag; verification fingerprint `sha256:a5a6945fc54c5a872a97b717d377cb88b57c6c0e7d8a9704174bc33324f2e3f8`. Immutable .78 version index remains `sha256:35292feb279a4b33e4c86f5482d690a9704c91d7178038b115c3bc434ead991a`.
- After a final Solar owner fails its strict aggregate energy budget, close immediately and require fresh qualifying PV/load reports before Solar re-entry. Initial activation and independent export-policy priorities retain their existing behavior.
- After completed automatic Morning Slow operation has released its artificial cap to the normal safe bound, qualify only subsequent Solar charge-restriction acquisition. Solar may keep independently valid MSC export permission while charging uses the existing bounded normal request. Genuine slow charging is not given a new normal-charge spike.
- Both guards require each PV/load source to span 30 seconds and local monotonic time to span 30 seconds, with 60-second per-source age/advancement-gap bounds. Cached evidence cannot mature qualification. Failed gates invalidate proof without losing a pending reacquisition obligation; generation and dispatch checks reject stale acquisitions. No runtime configuration, minimum-charge rule or live setting changes. See [scope and implementation](docs/SOLAR_REENTRY_STABILITY.md).
- Full offline validation passed 1,415 tests / 1,380 subtests, zero failures, 206 existing warnings, in 241.93 seconds. Focused validation passed 165 / 184 in 14.97 seconds. Independent peer review is GO after corrected flow-qualification and late-dispatch findings. All 16 release checks passed in 9.83 seconds; independent publication proof review is GO. Auto-update was confirmed off by the operator on 26 October. No HA installation or physical acceptance is claimed; O18 fill strategy, O5/O9 review, broader O6 depletion/floor questions and parked O11 remain open. See [the .79 publication receipt](docs/HAOS79_RELEASE_CANDIDATE.md).

## 2.3.67-haos78 - published release - 2026-10-24

- Isolate runtime SQLite work on one bounded worker while retaining event-loop-owned import-ledger observations, immutable retries, exact acknowledgements and current-generation cost evidence. Busy, failed or unconfirmed storage retains existing unknown-cost safeguards; API responses distinguish rejected admission from an accepted mutation whose outcome is unconfirmed.
- Require the actual Supervisor transport peer plus `X-Ingress-Path` for the existing HA ingress API-key exemption, and disable Uvicorn proxy-header rewriting in both supported launchers. Normal HA login, API-key flags, public read/status policy, Manual/Force priority and O14/O16 protections retain their documented boundaries.
- Combined on-disk verification passed 1,355 tests / 1,305 subtests, zero failures, 206 existing warnings, 232.02 seconds. Focused checks passed 126 / 8 (202 warnings, 13.54 seconds). Independent source/test/documentation review is GO, with no High/Medium blocker. Standalone component and earlier limited in-memory checks remain separately attributed in the component records.
- Published at 07:57:03 UTC (18:57:03 Sydney): [GitHub Release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.67-haos78). Tag/source `3ccf99cc69a4586715aadcbdd2f1282aeea77bf0`; metadata PR #38 normally merged at `5b84d7f976e9d9db07fbeefd98aa90089a2f40be` with exact tree `2542e3600ef3280f1dd166953804f708f8b1137d`. Source PR #37 remains the tested O15/O17 integration.
- Version/latest OCI index: `sha256:35292feb279a4b33e4c86f5482d690a9704c91d7178038b115c3bc434ead991a`. Both architecture images, labels, all 22 compressed/uncompressed layer hashes and thirteen source/launcher files per platform match the tag. Immutable .77 index remains unchanged.
- All 16 release/source-pinning checks passed in 9.58 seconds; normalized comparison proved five single-marker substitutions only. Independent metadata and corrected image-helper reviews were GO. No full source-suite repeat was run for release metadata. Installation, physical acceptance, ordinary runtime Logs availability and historical HDD/MSC causation remain unverified. See [the .78 receipt](docs/HAOS78_RELEASE_CANDIDATE.md).

## 2.3.66-haos77 - published release - 2026-10-24

Published **2.3.66-haos77** on 24 October 2026 at 01:54:00 UTC (12:54:00 Sydney): [GitHub Release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.66-haos77). Tag/source `7aa712f72ca2c0467e6740e3cb0f2191ba8d077e`, tree `33d9b94399f87d27baf787a59403861988182ce9`. Source PR #34 merged at `b4377de9f38d1c305c23a0b1dca9cb509afc1a9f`; metadata PR #35 merged at `81c2752c4e031bb9786ec0d00f1dca4e22c59de9` with exactly the tagged tree. Version and `latest` OCI index: `sha256:0a743b4f32c0df7cd87d387f8870435d71ee5330f11c77999305cd665dd9e883`. Both amd64 and arm64 images, version/revision labels, all 22 compressed layer digests and uncompressed diff IDs, `/app/.source_commit` and eight application files match the exact tag. Nine-file verification fingerprint (source pin plus eight files, sorted relative path + NUL + bytes + NUL): `sha256:19c830fb53506bca02a342882b6da90f5d14e9097f519c0a815dfc9892427774`. The immutable .76 version index remains `sha256:b7df9f21fce7ef14e7b4f602235486e17b35b710907656dd0b43e796889a6e9a`.

- Combine O14 configuration activation under one authority/control transaction with O16 import-ledger integrity: preserve captured tariff/trust evidence through exact retries, atomically persist intervals/checkpoints/coverage, and fail closed when history remains unknown. Existing Manual/Force and independently qualified PV-only semantics remain separate.
- Repair O10 trace clock recovery: corroborate re-anchoring with two fixed HTTPS time sources through a worker-only, hard-bounded subprocess (including DNS); preserve old trace segments and prior status in an immutable atomic snapshot before allowing normal active 24-hour pruning. No optimizer control rule changes. If the snapshot cannot complete within the disk budget, retain the old evidence and keep the clock guard closed; do not delete it automatically.
- Tests-first characterization reproduced the long-stale/new-boot clock deadlock, short-new-boot false clear, and configuration/direct-control accounting gaps. The reviewed corrections and final combined validation are complete; tests do not establish physical behavior.
- Version `2.3.66-haos77`, its exact tag, both architecture images and GitHub Release are published and verified. Installation remains the operator action. See [the .77 receipt and operator notes](docs/HAOS77_RELEASE_CANDIDATE.md), [ledger boundaries](docs/IMPORT_LEDGER_INTEGRITY.md), [clock recovery](docs/TRACE_CLOCK_RECOVERY.md) and [current evidence](docs/CURRENT_STATE.md).

- Final combined validation: 1,275 tests / 1,305 subtests passed, zero failures, 206 existing warnings, 226.40 seconds. Independent review was GO; no HA or physical acceptance is claimed.

## 2.3.65-haos76 - published release - 2026-10-23

Published 22 October 2026 at 22:12:46 UTC (23 October 09:12:46 Sydney): [GitHub Release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.65-haos76). Tag/source `e70d9ff016a546615367b6d69f4ac4602da7b23c`, tree `42439dff8ee6e02bc503b5e36e05fc965996fc31`; PR #32 normally merged at `c226c98703263e3a0c5cd5ca811a2d39554ea315`, with the same tree. Actions run `39862508030` succeeded at the exact tag source; the multi-architecture build job completed in 2m25s.

- Preserve independent Standby Holdoff and active Morning Dump grid-import blocking during actuator fallback. Previously, with Demand Window observed OFF, fallback omitted their import close while settlement was unresolved and restored normal import permission after settlement. This includes active Morning Dump in its blocked-export MSC branch. The local correction requests the 0.01 kW close before settlement waits and withholds normal import recovery while either owner remains active. Ordinary economic-zero fallback recovery and existing Demand Window, authority, PV and ESS protections retain their behavior.
- Clarify two settings surfaces: Low positive-FiT permission remains PV-surplus-only, with independently qualified battery-export policies kept separate; the retained `poll_interval_seconds` key describes summary-notification timing and status/health stale-data thresholds. No configuration values or control cadence change.
- OCI index and `latest`: `sha256:b7df9f21fce7ef14e7b4f602235486e17b35b710907656dd0b43e796889a6e9a`; amd64 manifest `sha256:153257933183c42fa99afdd21a8ab0d48837eb64623e136d7d0a07b3db17269e`; arm64 manifest `sha256:8288d84e1bd41858d022caff8b91d11adab998b21f99ee7d1a92985c9be4b161`. Platform labels identify the expected version/revision; the embedded source commit and application files were checked against exact tag content. Compressed layers were verified against content-addressed manifests/configs. The five-file verification digest covers the source pin and four application files: `sha256:9e17b439b6a2dfc56fb238c9118d844d35fcb102e79e841678fdc2b07fd762a1`.
- The immutable `.75` version-specific OCI index remains `sha256:ed2a984b457bfddb2b74050d437f98337944076e9144a8d1a19f577d8e82d898`; `latest` now resolves to `.76`. The latest supplied installed startup/source proof remains `.75` on 21 October at source `413e1691bb58e0b942098ab43f44e873df157a2b`. No `.76` installation, settings change, Boost enablement, physical acceptance or verified rollback is claimed. O13 code is published but physical behavior remains unverified; O4, O5, O10 and O11 gates remain open. Archive/MSC follow-up stays parked and HDD causation remains unproven.
- Retained control validation: 1,149 tests / 1,287 subtests passed; all 16 release-consistency/source-pinning checks passed in 9.43 seconds. No full-suite repeat was run for release metadata. See `docs/CURRENT_STATE.md` for evidence boundaries and remaining gates.

## Historical .75 publication and installed status - 2026-10-21 (superseded as latest by .76)

The latest published release is **2.3.64-haos75**, published 21 October 2026 at 02:24:59 UTC (13:24:59 Sydney): [GitHub Release](https://github.com/Belot77/sigenergy-optimizer/releases/tag/v2.3.64-haos75). Tag/source `413e1691bb58e0b942098ab43f44e873df157a2b`; PR #29 merged at `b88ac1f36811a253fc8602a781103a255ec932fd`, tree `07b2ab78766358c6838377796cce352a2f3ca69e` exactly matching the tag. Actions run `39532351637` succeeded. OCI index/latest `sha256:ed2a984b457bfddb2b74050d437f98337944076e9144a8d1a19f577d8e82d898`; amd64 manifest `sha256:a242af5c9a0b40bdbdf62bc9b44e3d13c44e080d85ed11ad9661cf404835ef07`, arm64 manifest `sha256:38e22d54b4356f613c4ab75f80b5f7fa44e8f17c5b6de7b75c515870ed271a72`. Both labels and embedded source/application bytes match the tag; the `.74` OCI index remains unchanged at `sha256:3f3d46ce2cef41a8246cc63db2ef794c0e1907cf2a2518acf751cdc2646399ee`.

The operator reported `.74` installed, Evening Boost off, and add-on auto-update off. Startup evidence at 13:28:25 Sydney identifies runtime `2.3.64-haos75` and source `413e1691bb58e0b942098ab43f44e873df157a2b`, matching the release tag. Pending-close then pending-MSC states appeared through 13:28:29; HTTP 200 service/reads continued through 13:28:50. This supports installed identity but does not prove physical settlement or later recovery. It is the latest supplied full startup/source proof; `.73` evidence is historical. Rollback method remains unprovided.

### Published .75 verification and remaining gates - 21 October 2026

PR #28 merged the approved code fix `3494cb2d15585107721a63871a2d3f78ebeaa81d` to main at `2ea64b4aaa4da1cb61627e74e53761662df41e5e`. The combined source passed 1,142 tests / 1,287 subtests (zero failures, 206 warnings, 209.04 seconds); focused validation passed 90 / 103 (202 warnings, 4.73 seconds). Release-specific checks passed 16 tests in 9.89 seconds, and normalized verification confirmed exactly five marker replacements. Publication verification confirms the tag, PR #29 merge tree, both architecture images and embedded source identity. O12 reserve-trust correction and O4 re-entry qualification are published; O4 supervised stability/settlement remains unverified and O5 reserve policy remains open. Operator-supplied startup evidence identifies the exact .75 runtime/source, with pending-close then pending-MSC states and subsequent HTTP 200 reads; this does not prove physical settlement or later recovery. Keep Boost off through initial verification of runtime identity, effective settings, report cadence and reserve/limit assumptions; then enable only within the already-authorized supervised acceptance trial. Switch off and retain manual ownership immediately on safety failure, unexpected ownership, failed settlement or renewed flapping. Unattended use follows only after successful acceptance. Rollback method remains unprovided, and Browser/Node launcher attempts fail while enumerating `Z:\` (Windows error 1326), blocking direct tool access. See [the publication receipt and acceptance plan](docs/HAOS75_RELEASE_CANDIDATE.md).

### Historical local O12 and combined-source validation checkpoints

The local `fix/evening-boost-reserve-trust` candidate addressed newly reproduced O12 with a narrow fail-closed gate: Evening Boost requires both existing `load_power_trusted` and `sunrise_observation_trusted` evidence, and its reserve calculation uses both observations. A valid tests-only red run reproduced the defect with expected failures in 12 assertions (10 subcases and two top-level checks); four tests and two subtests also passed. After the correction, the initial focused run passed 41 tests / 55 subtests in 2.07 seconds, with 202 warnings. Baseline fake-HA read-and-decide observations at synthetic 80% SoC, 30 kWh and 15¢ FiT included 6.6 kW when load was missing, stale or unavailable and 4.4 kW when sunrise observation was missing. The full suite passed 1,112 tests / 1,247 subtests, zero failures, 206 warnings, in 208.46 seconds; independent safety review found no blockers. After a test-only recovery-assertion refinement, the final focused run passed 41 tests / 55 subtests, with 202 warnings, in 2.12 seconds; production code was unchanged during that refinement. No second full-suite result is claimed. The reserve-input scenarios exercise state reading and decisions only; no live actuation or physical proof is claimed. The correction is included in published .75; the last supplied live proof remains .73.

The local `fix/evening-boost-reentry-stability` implementation carries the reviewed O12 correction and the approved re-entry qualification. Final focused combined validation passed 90 tests / 103 subtests (202 warnings, 4.73 seconds); the full suite passed 1,142 tests / 1,287 subtests, zero failures, 206 warnings, in 209.04 seconds. Coverage includes fake-HA decisions, awaited-settlement races and simulated verified-MSC-pending outcomes; these do not prove physical operation or settlement. Independent review was GO for this local candidate with no High/Medium blocker; this is not live GO. Reviewed production SHA `bd4a7a8debae41e134cb9082e3240a3dedbd742ea119a64626bc9f45e4303ce0` remained unchanged since review. Qualification requires fresh qualifying load-report timestamps spanning at least 120 seconds and at least 120 seconds of local monotonic elapsed time; both are minimums, not a promised admission time. Load-report timestamps must advance monotonically, with no gap over 60 seconds. A gap over 60 seconds or local elapsed time since the last advancing report resets qualification. Heartbeat cadence and report latency may therefore delay qualification indefinitely until observations arrive frequently enough. Sunrise remains subject to its existing trusted-future-horizon check and does not need to advance. Cached load reports cannot mature qualification; clock rollback or any failed gate resets qualification and Boost context, while existing failure closures remain immediate. Closed, Qualifying and Admitted states distinguish admission permission from physical operation or settlement. Qualification is retained only after successful automatic application completion or verified MSC-pending state; generic no-op success is insufficient. Higher-priority owners and their permissions are unaffected. No separate safety hold or 5.5 kW / 50% SoC / 20% reserve redesign or reserve-price change is authorized; O5 policy remains open. The 27 September proposal is superseded. On 21 October 2026, the user authorized completing this update through commit/push, normal PR/merge and release publication, followed by installation and supervised checks, subject to verified HA access, rollback readiness and other operational gates. As of this pre-commit checkpoint, the candidate remains uncommitted and .74 remains latest published; no future action is claimed complete. Publication may proceed independently of HA access, but installation readiness is unverified. Keep Boost disabled until release, installation and supervised acceptance are complete. Start with monitor-only/dry-run evidence; stop on failed evidence, uncertainty or renewed flapping and retain manual ownership. Before commit the safe rollback was to withhold the branch; after commit, use only a separately reviewed scoped revert, preserving other work.

## Historical 2026-10-20 - HAOS .74 release-preparation snapshot (before publication)

- Prepared from merged PR #26, main `550c8eeee8239dfb3515d3a6c4b174f35e58f139`, containing the reviewed Solar stability change below. This release-preparation delta changes five version markers and documentation only; it adds no control behavior.
- The 15-second measured-proof hold preserves existing MSC permission through brief dips. Expiry, trust/authority/flow failure and independently reduced export limits retain their conservative protections. The original physical PV-collapse cause remains unproven.
- Latest published and operator-reported installed baseline remains `.73` / `2.3.62-haos73`, source `46d36358d38137231dff081176a372c3aa1f4cee`. Preparation creates no `.74` tag, publication, image build or deployment. See [release candidate and live-proof plan](docs/HAOS74_RELEASE_CANDIDATE.md).
- Candidate checks passed 16 release-marker/source-pinning tests in 9.05 seconds. Exact scope verification confirms five version replacements plus release documentation only; independent release review found no blockers. The full control-suite result below is retained, not rerun for version markers. Docker is unavailable locally, so no container build is claimed.

## 2026-10-20 - Solar low-surplus continuation (unreleased local candidate)

- Preserve existing Solar MSC export permission strictly before 15 seconds after the older fresh, coherent PV/load report proving more than 0.5 kW measured surplus, following successful final Solar application. Both source timestamps must advance to renew proof; held/cached evidence, 0.2–0.5 kW continuation and forecasts cannot renew it.
- Trust, coherent-flow, authority or application failure invalidates proof immediately. Expiry requests conservative closure under current control authority; failed applications retain deadline re-evaluation with three-second bounded retries. Existing manual/unknown authority, independent limits, tariffs, forecast guards and physical settlement requirements remain in force.
- In sanitized deterministic tests, baseline produced seven 25-to-zero kW closures and the candidate retained permission through those short dips with new strong measured reports. This is not a full trace replay or physical inverter proof; the initial PV collapse remains unexplained. Candidate is unreleased, undeployed and not live-verified.
- Final offline validation: 1,106 tests / 1,235 subtests passed, zero failures, 206 warnings in 206.22 seconds. Focused checks passed 115 tests / 191 subtests. Independent targeted safety review found no remaining blockers. This development checkpoint does not publish a release or change the live installation.

## Historical 2026-10-20 - HAOS .73 publication and live-evidence checkpoint

- Published release `2.3.62-haos73` on 19 October 2026 at 07:02 UTC (GitHub Release, not draft), targeting source `46d36358d38137231dff081176a372c3aa1f4cee`; PR #24 merged as `d8d7832`. This was the current release at that checkpoint. The `.73` version-preparation commit changes version markers and documentation relative to its PR #23 parent; the full `.73` release includes source pinning and has no optimizer-control delta over `.72`.
- Supplied Home Assistant runtime evidence at 20 October 06:53:25 Australia/Sydney reports `.73` at the exact release source above. Supervisor records the local build and final start at 06:53:23. See [HAOS .73 status and live proof](docs/HAOS73_STATUS_AND_LIVE_PROOF.md) for evidence details and boundaries.
- The supplied 371-row live sample spans 08:25–09:01: 356 application outcomes succeeded, 8 failed, and 7 remained pending. The seven failed applications had fallback/pending outcomes followed by later success 9–10 seconds afterward. This supports current-generation application behavior during the sampled interval; it does not establish behavior outside that interval or close the historical 13-second observation gap. Stale 24-hour archives and the MSC investigations are parked because their cause is unproven.
- The week’s published optimizer fixes are in `.71` (Stage B authority/actuator safety and narrow Medium-over-Evening Boost priority) and `.72` (four bounded Solar Override, Morning Dump, decision-trace and FiT-reason changes). `.73` adds no optimizer-control delta over `.72`.



## 2.3.61-haos72 - published release - 2026-10-19; superseded as latest by .73 the same day

Published from merged source commit `3afefcd113d2c6f3eadd5aadd52fbda1a8b35f28`. Tag-triggered workflow run `39167632752` succeeded on attempt 1. The multi-architecture OCI index is `sha256:0c4d2340f1ca0b6ba80a7c7655fbd0e2aabc135a70b6b60fbeddd881c2738312`; amd64 and arm64 configs report the same source and `.72` version. `.72` was the latest published release until `.73` was published later on 19 October. No Home Assistant installation or live acceptance was claimed for `.72` at its publication checkpoint. The historical integrated control and diagnostics review remains below.

- Solar Override respects the selected battery-export tier floor and independent protected SoC floor, while separately qualified PV-only MSC remains subject to trusted-flow and authority evidence.
- Morning Dump selects discharge EMS only for qualified `BATTERY_EXPORT` intent with a bounded target above 0.01 kW. When active Dump blocks export it explicitly selects MSC, preventing lower-priority negative-price grid charging; qualified Dump retains priority, while inactive-Dump charging remains independent.
- Decision traces record application outcomes, pending transitions, ordinary application exceptions and fallback status with recorder-failure isolation. A helper's reported success is not physical settlement.
- Positive FIT below 1¢ is described as below-minimum with added precision near 1¢; tariff gates and zero/negative-price priority are unchanged.

## Integrated control and diagnostics review - historical pre-release checkpoint - 2026-10-18

- Approved Morning Dump correction: active Dump explicitly uses MSC when deliberate export is blocked, preventing negative-price grid-charge EMS with import/export limits both zero. Qualified Dump, including the 1-cent boundary and negative import prices, retains discharge priority; inactive-Dump grid charging remains permitted. Focused checks passed 11 tests / 26 subtests; independent protections passed 13 tests / 15 subtests; focused safety/test review reported GO for this delta. Final combined offline validation passed **1,073 tests / 1,134 subtests, zero failures**, with 206 warnings in 170.97 seconds. See `docs/MORNING_DUMP_CORRECTION_REVIEW_2026-10-18.md`.

- Combine four bounded changes on `test/local-fix-integration`: Solar Override now honors selected/protected export SoC floors while preserving qualified PV-only MSC; Morning Dump discharge EMS requires a qualified `BATTERY_EXPORT` intent and positive bounded target; application outcomes/ordinary exceptions are recorded without altering control outcomes; positive FIT below 1¢ is described as below-minimum with precision near 1¢. Existing thresholds, settings, authority, priority, settlement and other policies are preserved.
- The new fallback deliberately suppresses lower-priority EMS selection only while active Dump already blocks import. Qualified Dump keeps discharge priority; inactive-Dump behavior and authority/settlement remain unchanged. If this additional change regresses, revert only its early-Dump fallback delta, preserving the other reviewed fixes and all original worktrees. Original integration risks remain Solar floor closure, discharge intent gating, diagnostic retention/interpretation and reason wording. Beyond the four approved corrections, the merged code changes no settings, entities or API behavior. Local release preparation changes only the five established version markers and documentation; no HA state or inverter controls changed.
- The earlier 1,070-test / 1,124-subtest combined pass predates the reproduced defect and is historical. After the approved correction, focused decision/floor checks passed 11 tests / 26 subtests (202 warnings, 1.16 seconds); independent Demand Window, Manual/Force, settlement and fallback checks passed 13 tests / 15 subtests (202 warnings, 4.79 seconds). Final combined offline validation passed **1,073 tests / 1,134 subtests, zero failures**, with 206 warnings in 170.97 seconds. Current `compileall app tests` passed using an isolated temporary cache. Pytest used `-q -p no:cacheprovider --disable-warnings --tb=short` with `PYTHONDONTWRITEBYTECODE=1` and `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`. These are offline results, not installation or physical-settlement proof.

## 2.3.59-haos70 - locally prepared only - 2026-10-13

- Published hotfix source: `67fae5db2451fbf3e706b10cf4e2dbad07b38bd9`; published documentation and verified clean pre-preparation HEAD: `a562fd269d4dea651afc39b535745a866f656295`. Independent GitHub code audit reported **GO for the bounded hotfix**. Any future release-preparation commit will contain this local metadata/documentation patch and have its own SHA; it is not assigned or claimed here.
- Candidate **2.3.59-haos70 is locally prepared only**, with all five established version markers aligned. It is not committed, pushed, tagged, built, released, installed or live-accepted. Production differences from the published hotfix are limited to the FastAPI version and `_RUNTIME_SIGNATURE`; tests, control behavior, contract, Dockerfile and build workflow are unchanged.
- Original `2.3.58-haos69` remains operator-reported live at `b90fdeafce5e40e206ffd17dce5e1a8c810519e6`, without fresh HA verification. Known-good rollback remains `2.3.54-haos65` at `9965e79133f38d5b9943dcf5a9b04ed6fdab1239`. Phase 1/2, four-tier and Demand Window hotfix live-acceptance gaps remain open, including the unproven 13-second observation gap.
- Verified preparation context reports proposed tag `v2.3.59-haos70` absent from remote Git tags and `gh release list` returning no GitHub releases. These are supplied checks, not refreshed here. GHCR image namespace conflict checking remains outstanding; recheck publication identities/conflicts before separately authorized publication. The tag-triggered workflow publishes version, major/minor and `latest` image tags and passes `SOURCE_REF=${{ github.sha }}`; no build or workflow change is performed.
- Release-preparation validation is recorded in `docs/CURRENT_STATE.md`. Next approval: stage and create the local ten-file metadata/documentation checkpoint commit only; publication and live actions require separate authorization.

## 2026-10-13 - Demand Window hotfix local commit reconciliation (historical; superseded above)

- The operator completed and verified local code-bearing checkpoint `67fae5db2451fbf3e706b10cf4e2dbad07b38bd9`, `Fix Demand Window exact-full PV-only export under MSC`, containing exactly seven files: `CHANGELOG.md`, `app/optimizer.py`, `docs/AI_HANDOVER.md`, `docs/CHANGELOG.md`, `docs/CURRENT_STATE.md`, `docs/ROADMAP.md` and `tests/test_msc_baseline_overlay_contract.py`. Preflight for this documentation-only follow-up verified that HEAD on `fix/demand-window-exact-full-pv-only` with a clean worktree. A subsequent documentation-only commit may advance branch HEAD; the completed code-bearing checkpoint stays identified by this SHA. Earlier uncommitted entries below remain historical.
- Retain targeted red before production editing/green afterward; independent protections **466 tests / 611 subtests passed**; final full suite run once **946 tests / 1,079 subtests passed**, zero failures, **206 warnings**; compileall and diff check passed. Missing local Adelaide timezone data/UTC fallback remains a test-environment limitation. No tests or compileall are rerun for this follow-up; production/tests are untouched.
- Original `2.3.58-haos69` remains operator-reported live at `b90fdeafce5e40e206ffd17dce5e1a8c810519e6`, without fresh HA verification. Known-good rollback remains `.65 / 2.3.54-haos65`, source `9965e79133f38d5b9943dcf5a9b04ed6fdab1239`. No GitHub publication, independent committed-SHA GitHub audit, merge, release, deployment or hotfix live acceptance yet. Phase 1/2 and four-tier live-acceptance gaps, including the 13-second observation gap, remain open.
- Next: review this five-file documentation correction -> obtain separate approval for its local documentation-only commit -> only afterward consider separately authorised GitHub push and independent committed-source review. Explicit release/deployment and live-acceptance gates remain. No staging, commit or push is performed by this follow-up.

## 2026-10-13 - Demand Window exact-full PV-only hotfix (historical pre-commit checkpoint)

- Remove the single unintended Demand Window exclusion: qualified exact-full cheap-FiT export now retains the configured, capability-bounded MSC surplus ceiling when ON, while ON/untrusted continue blocking import. OFF/untrusted export outcomes and exact-full, trusted-flow, ownership and settlement safeguards remain unchanged; no battery-export owner or discharge EMS is introduced.
- Add the unchanged characterization test: targeted red before production editing, green afterward for ON/OFF/untrusted. Independent protections: **466 tests / 611 subtests passed**; final full suite run once: **946 tests / 1,079 subtests passed**, zero failures, **206 warnings**. Compileall and diff check passed. Local missing Adelaide timezone data/UTC fallback limits test-environment proof; this documentation-only checkpoint reruns neither tests nor compileall.
- Original .69 (`2.3.58-haos69`) is operator-reported live at `b90fdeafce5e40e206ffd17dce5e1a8c810519e6`, without fresh HA verification; known-good rollback remains .65 (`2.3.54-haos65`) at `9965e79133f38d5b9943dcf5a9b04ed6fdab1239`. No hotfix commit, push, release, deployment or live acceptance; Phase 1/2 evidence gaps remain open. Next: **review the seven-file checkpoint and seek separate commit approval**. No release metadata changes.

## 2.3.56-haos67 - locally prepared, unreleased candidate - 2026-10-07

- Target Solar battery fill at trusted same-day sunset minus 60 minutes by default; zero preserves sunset timing. Keep forecast safety at 1.20, release restrictive charging at the deadline, and preserve later full-battery surplus export.
- Add Solar-only physical-export saturation relief bounded by the normal safe charge request. The explicitly approved probe increment is 0.4 kW after two fresh coherent post-command observations; export-driven backoff is faster and requires three observations before retry. Keep MSC, normal PV MAX/export permission and no battery-export intent.
- Correct timestamp-regression handling before the pre-command waiting return: active relief fails closed to the current Solar baseline and dependent feedback state resets. Recovery requires baseline reapplication and fresh confirmations; legitimate monotonic pre-command waiting remains distinct.
- Keep `grid_connection_export_limit_kw=0.0` as the disabled software default. There is no universal 15 kW default, and the confirmed live site setting remains unwritten. Provider freshness, Manual/Force, Morning Slow and Demand Window ownership remain unchanged.
- Source checkpoint: `e2eba5431ee1fcfd36f9632c21f10e53f81c592d`; independent review: `ACCEPT FOR CHECKPOINT COMMIT`. Recorded validation: physical relief 35 passed / 20 subtests; affected Solar/controller 140 / 221; independent protections 250 / 266; full suite 907 passed / 872 subtests with exactly two frozen Phase 2 failures. Compileall passed. This metadata-only preparation does not rerun the full suite or change controller behavior.

Release metadata is locally prepared but uncommitted, unpushed and unbuilt. Future tag: `v2.3.56-haos67`; future image: `ghcr.io/belot77/sigenergy-optimizer:2.3.56-haos67`. No .67 tag, build, publication, deployment or live acceptance has occurred. Current live remains `.66 / 2.3.55-haos66` at `d01db472019ad19d721e400e61ae8d5238fe6856`; known-good rollback remains `.65 / 2.3.54-haos65` at `9965e79133f38d5b9943dcf5a9b04ed6fdab1239`. Release/deployment and .67 live acceptance require separate authorization. Phase 2 remains frozen, with the separate Evening Boost dependency retained.

## 2.3.55-haos66 - 2026-10-06

- Dynamic Solar ESS charge-ceiling freshness for Solcast v4.6.1 uses successful API Last Polled advances and retained scheduled deadlines instead of expiring solely on Forecast Today's shared 600-second HA observation age. Startup, reconnect and source discontinuities fail closed and require a baseline followed by a successful advance; later advertised schedules and early manual refreshes cannot extend an outstanding deadline. Provider expiry restores the otherwise applicable normal charging request.
- Added sticky source epochs, deadline/midnight reevaluation through the existing event loop, charge-write authority rechecks and compact provider Decision Trace evidence. Existing ownership, strict forecast/control safeguards and actuator settlement semantics remain unchanged.
- Added configurable `solcast_api_last_polled_sensor` and exposed **Forecast observation maximum age (seconds)** under Forecast Safety. The existing key and 600-second default remain compatible; invalid runtime ages are rejected. This setting cannot extend dynamic Solar provider authority.
- The shared age setting remains in use for Remaining Today, Power Now, Forecast Today/Standby Holdoff, age-based Forecast Tomorrow and selected import-price freshness. Ordinary Solar export ownership, MSC, PV MAX, import/export permission, battery-export ownership, Manual/Force, Morning Slow/Dump, Evening Boost and Phase 2 settlement behavior remain unchanged.
- Regression hardening covers day rollover independently of deadline expiry and immediate next-cycle restoration after post-charge continuity loss. Release preparation itself changes only version identities and documentation, preserving behavior from source checkpoint `f203387a445fcf9e4ea569861ca3d35703b1b7b9`.

The operator confirms .66 is now live at `d01db472019ad19d721e400e61ae8d5238fe6856`. Known-good rollback remains `.65 / 2.3.54-haos65`, source `9965e79133f38d5b9943dcf5a9b04ed6fdab1239`. The .66 preparation and validation above are historical; .67 live acceptance remains pending.
