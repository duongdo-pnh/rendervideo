# Seam rebuild: final synthesis

The base is **perception-first** (22). It takes these grafts from the other designs:
- **generation-overlap:** turning-point anchor, K candidates, the usable-length rule, adaptive handoff length, "never trim B's head", continuing from the Omni end frame.
- **simplify-robust:** the frozen benchmark and its gates, `frame_map`, drop-only retime with a step guard, a pose-only box-smoothed free-seam cut, perturbation stability tests.
- **transition-search:** look-ahead into B (inner reversal), re-scoring the rendered window with the verify metric, an infeasibility gate instead of morphs.

The judges' fatal flaws are fixed as follows (§2):
- Retime slow-downs below 0.5 are removed. The retime is speed-up only, uses real frames and guards every step.
- No motion terms in any argmin.
- No hysteresis or history dependence.
- No `R/(b+1)` bookkeeping anywhere.
- Every credit-spending change sits behind a setting and needs approval.
- Each component is an independently gated step.

---

## 1. Diagnosis

Cut choice is unstable today for three reasons.

**1. The decision is made in the wrong place.** On direct continuation seams, B is generated from A[keep-1], so the cut is fixed before B exists (`continuation.py:626,675`; advisors return None at `veo_worker.py:325,444`). Assembly then searches (m, n, bridge) that cannot fix it:
- m>0 opens a pose gap.
- Head trims measured worse (hard cut 3.2-4.4).
- The texture step stays (2.2-2.6 vs 0.4-0.95 neighbouring steps) for every (m, n), because B's frame 0 is re-rendered.

**2. The scorers reward the wrong things and disagree with each other.**
- `tune_seams` divides the step by bridge+1, so every "+3 frames" fix is exactly before/4 (41: 3.79→0.95).
- 75-99 of 252 options tie at exactly 0.
- Motion terms move the argmin by 1.9 frames on average (max 18) under tiny perturbations, against 0.11 for pose-only.
- seven different motion measures with different thresholds.
- AGY picked option 1 in 9/9 stored cases.
- Re-assembling from the UI silently switches algorithm (`VeoJobsTab.tsx:80`).

**3. What ships is not what was scored.**
- `pace_map` re-times across seams with no guard; 294-332 of about 720 frames are nudge warps.
- `stall_map` guards ±12 frames, so the 0.5-1 s valley (A's tail at 0.5-0.9x plus B's head at 0.25-0.8x) always ships.
- The +2..+8 burst-then-stall inside B (14/40 peaks at +2/+3) is created by pacing B's slow head.
- The handoff that targets texture fires on almost no seam (gate `render.py:411`; only job 44).

**Result:** 14/25 seams in jobs 37-45 are visibly bad (jump 10, sharpness 10, stall 7, freeze 5, reversal 4). The anchor itself is usually mid-motion: 13/17 anchors run at 0.64-1.48x, because the last 18 frames rarely contain a rest. Mid-motion anchors carry 8/13 motion flags, against 0/2 at rest. That sample is small.

---

## 2. The new design

Organising rule: **"which moment" is decided once, at the only place it can be decided, by a pure function of decoded frames.**
- **Direct seams:** at generation (the anchor).
- **Free seams** (loop/restart): at assembly, by pose only.
- Everything else (texture, valley, burst) is handled by rendering and retiming, never by moving the cut.

### (a) Generation-time changes

| ID | Change | Replaces | Credit impact | Approval |
|---|---|---|---|---|
| G0 | Every continuation seam becomes **direct**: each clip starts from `prepare_next(A[t])`, including after an Omni refresh (G3). `_join_for` returns 0 for chain, closing and Omni-repaint seams. | Restart and repaint seam types in continuation | 0 | no |
| G1 | **Turning-point anchor** (rule below). The window widens from the last 18 frames to [n-48, n-6]. | `continuation.py:626-671` window and cost; `ask_anchor` ranking `:707-722` | Keeps shrink by a median of about 18-20 frames, so about +10% clips: roughly +8 credits per 90 s Lite | **YES** (small) |
| G2 | **K=2 Lite outputs per chain turn**, stored as candidates of the *same* clip index, chosen by the rendered seam score (below). Setting `chain_outputs`, default 1. | `outputs = 1 if chain` (`veo_worker.py:672`); `srcs[:outputs]` at `:822` must be restructured, because today each output becomes the next chain clip | +5 credits per turn, about +60-70 per 90 s (about +80% of Lite spend) | **YES** |
| G3 | **Identity refresh by continuation.** Every `reset_every` (3) chain clips, an Omni closing clip runs with start = turning-point `next.png` and end = original (today's closing clip). The next Lite clip starts from `prepare_next(Omni[r])`, where r is the anchor rule restricted to the last 1.5 s with drift ≤ min+0.02 (Omni tail at 0.15-0.35x is a natural rest). face_id 0.62-0.68, against 0.24-0.40 for chain ends. | `_cut_for_restart` (`veo_worker.py:386-404`) and the Lite restart path (`:765-769`) | Against today's UI default `lite_only` (Lite restarts): +19 credits per refresh, about +75 per 90 s. Against `final_model=omni` continuation: about 0 | **YES** (open decision 1) |
| G4 | `regen_frames` stays off by default. If enabled, the seam is direct (handoff plus geometry carry ≤3 frames). | regen join=6 | 0 | no |
| G5 | `_covered` reserves 8 frames per seam for the retime drops | `veo_worker.py:119-123` | Occasionally one extra clip | no (tiny) |

**G1 anchor rule**, used for A in continuation and for Omni returns. Computed on raw A frames; result stored in `qa.anchor`.
- **Speed signal:** `v(k)` = p98 magnitude of DIS-FAST flow (180x320 grey, INTER_AREA, `cv2.setNumThreads(1)`) from k to k+1, divided by the clip median. `v5` = centred 5-frame mean.
- **Candidates:** t ∈ W = [max(96, n-48), n-6]. Use [n-96, n-6] if W has no frame passing the hard gates.
- **Hard gates:** only the existing `judge` checks: face present, mouth ≤ `MOUTH_CLOSED`, drift, peak_drift/morph up to t, face floor. No new hard thresholds, which avoids the cliff-edge flips the stability judge raised.
- **Continuous cost:**
  `c(t) = 2·v5(t) + 2·max(0, v5(t) + 0.2 − appr(t)) + 1.5·max(0, frz(t) − 3)/3 + (n−1−t)/48 + face_term(t)`
  - appr(t) = mean v5 over [t−8, t−4], so A must decelerate into t.
  - frz(t) = number of frames with v < 0.25 in [t−12, t], to avoid dead freezes.
  - face_term = (best_face − face)/FACE_STEP, as today.
- **Selection:** `c̃ = uniform_filter1d(c, 3, mode='nearest')`, t* = argmin c̃. Ties (|Δ| < 1e-6) go to the larger t.
- **Label:** `kind = "turning"` if v5(t*) ≤ 0.6 and appr ≥ v5+0.2, otherwise `"fallback"`.
- **Keep and fallback:** keep = t*+1. A's frames after t* stay on disk. If every B candidate fails, the next-best local minimum of c̃ that is at least 6 frames earlier becomes the fallback anchor; no new A is needed.
- **Rationale:** at natural turning points the direction statistics match seams (median cosine −0.01, 50% negative; seams median ≈0.0), so B's random start direction reads as a new gesture. At moving frames the natural median is 0.51.

**G2 candidate selection.** Deterministic. AGY is a veto only.

For each candidate k:
1. Run QA (`analyze` checks), then `review_clip` as a veto.
2. **Usable-length rule:** a defect at second s truncates the candidate to U = s if s ≥ 4 s, instead of discarding it.
3. Render the seam preview exactly as assembly will: handoff (§c) plus zone retime (§d), window [s−24, s+48].
4. Score it with `seam_metrics.severity` (§4), the same function as verify.
5. Reject the candidate if `inner_rev` is strong (a reversal inside B cannot be fixed at assembly).
6. Choose the minimum severity. Ties within 0.05 go to the lower k.
7. If every candidate is rejected and the setting allows it, make one extra turn from the fallback anchor. Otherwise take the minimum and flag the seam.

Head features (f, burst, inner, dir) are logged as diagnostics only. They do not enter the argmin.

### (b) Cut/transition selection algorithm

**Shared primitives** (new `veo_source/seam_metrics.py`, a port of `baseline/measure.py`):
- **Thumbnails** `T[k]`: graded frame → grey 180x320 INTER_AREA, float32.
- **Step** `d(a,b) = mean|T[a] − T[b]|`. `med` = median step of the clip pair over [s−60, s−12] ∪ [s+24, s+72].
- **Speed** `v(k)`: DIS-FAST p98 as above, on the *rendered* source timeline. At the seam index, v is set to the mean of its neighbours, because flow across two renders is meaningless.
- **Low-frequency pose image** `Z[k]` = z-scored (per-frame mean/std) `GaussianBlur(T[k], σ=3)` at 90x160. It is insensitive to grade, detail_levels and texture.

**Direct seams** (all continuation seams after G0): **no search.** There is exactly one pose-continuous cut, A[..t*] → B[1..] (B[0] = `next.png` is the dropped duplicate, `_head=1`).
- m = 0 always.
- n = 0 beyond the duplicate.
- No bridge.

Nothing at assembly can flip this decision.

**Free seams** (loop mode; `lite_only` restarts if the user keeps them; legacy original/pool parts): pose-only joint search.
- **Ranges:**
  - loop / Omni return: i ∈ [N_A−48, N_A−1], j ∈ [0, 23]
  - restart (A arbitrary): i ∈ [N_A−96, N_A−1], j ∈ [0, 47]
- **Distance:** `D(i,j) = mean|Z_A[i] − Z_B[j]| / sqrt(sA·sB)`, where s = the clip's median of `mean|Z[k+1]−Z[k]|`.
- **Selection:** `S = uniform_filter(D, size=5, mode='nearest')`; (i*, j*) = argmin S. Ties go to the larger i, then the smaller j.
- **No speed or direction terms.** They moved the argmin 1.4-1.9 frames on average (up to 24). The motion valley is handled by §d; direction is only checked, not optimised.
- **Residual:** `R = D(i*, j*)`, undivided, in normal low-frequency steps.
- **Bridge:** `b = clamp(ceil(R/1.2) − 1, 0, 3)`.
- **Give-up:** if R > 4.0, or if the rendered seam fails §c's accept test with b=3, the seam is **infeasible**:
  - loop mode: skip that pairing (use the next clip in generation order) and log it;
  - restart: ship it flagged. It is never morphed with more than 3 frames.
- **Expected outcome:** loop seams land at A's last 1-4 and B's first 1-3 frames (measured on 5 proxies; low-frequency residual 1.4-2.2 graded). Restarts are 4.6-13x and will mostly be flagged. That is honest, and it is why G3 exists.

**No hysteresis and no stored-plan dependence.** The same clip bytes and settings always give the same plan. A stored plan is a cache keyed by (clip sha1s, keeps, settings, PLAN_VERSION), not an input.

### (c) Transition rendering

**Texture handoff on every seam** (direct, regen, free). It starts at B's first shown frame, before any retime. Source frames k = 1..K of B:
- `out_k = blend(carry(A_x → B_k), B_k, w_k)`, with `w_k = smoothstep(k/(K+1))`.
  - A_x is A's last shown frame (direct: graded A[t*], which equals `next.png`), or the last geometry-bridge frame (free seams).
  - `carry` is the existing `Interpolator.carry` (blurred-grey DIS-MEDIUM at half resolution, flow σ=6, `render.py:542-553`).
- `out_k = restore(out_k, L_k)`, with `L_k = lap(A_x)^(1−w_k) · lap(B_k)^(w_k)`.
  - `restore` = the smallest unsharp amount in [0, 2] (σ 1.2) that reaches Laplacian variance L_k, found by 8-step bisection.
  - Deterministic, never above B's own sharpness.
  - Without the restore, the blend dips to 0.79-0.88 and the pop rises to 0.23-0.29. VPblend (variance-preserving high-pass) is kept as a benchmark ablation only, because it is unmeasured.
- **Adaptive K ∈ {6, 8, 10}:** the largest K with Σ_{k≤K} d(B_k−1, B_k)/med ≤ 5 (warp reliability) and median flow round-trip error ≤ 1.5 px in the face and hand boxes. K ≤ 10 always (warp residual 2.1x at j=0, 3.4-4.2x by j=12).
- **Removed:** `HANDOFF_GATE` (`render.py:409-411`) and the `HANDOFF_JOIN_MAX` exclusion (`:333,:469`). `HANDOFF_FRAMES=18` is replaced by adaptive K.
- **Free-seam geometry bridge** (b ≤ 3 frames): `carry(A_i*, B_j*, ease(t))`, t = (q+1)/(b+1). This is geometry only (A warped toward B's pose), followed by the handoff. It replaces the 12- and 4-frame `between` dissolves (`JOIN_FRAMES`, `LOOP_JOIN_FRAMES`).
- **Accept test on the rendered seam** (same functions as verify, §4):
  - jump_whole ≤ 2.20
  - per-frame sharpness pop ≤ 0.10
  - face_id at seam+4..+8 ≥ min(clip medians) − 0.05 (ghost check)
  - If it fails: direct seams ship and are flagged; free seams try the next b (up to 3) and are then infeasible.
- Measured so far:
  - direct seams 2.30-3.84 → 1.22-1.67 (45/06 at 2.2)
  - pop 0.15-0.19 → 0.04-0.06
  - sharp_dip 0.99-1.02
  - Omni→Omni loop proxies with handoff only: 1.59-3.55, hence the bridge.

### (d) Retiming integrated with seams: drop-only, guarded, planned once

This replaces `pace_map`, `stall_map`, `even_pace`, `nudge` and the ±12 guard. All planning runs on the thumbnails of the rendered source timeline (graded, handoff, bridge frames) from a low-resolution pass 1. Pass 2 renders full resolution from `frame_map` with **one encode**.

1. **Seam zone** Z_s = [s−24, s+24] source frames.
2. **Drop primitive:** removing a run of r ∈ {1, 2} consecutive frames between kept frames p and q is legal iff:
   - `d(p, q) ≤ 1.2·med` (measured on rendered thumbnails, so a drop can never create a jump);
   - neither frame is a geometry-bridge frame;
   - p and q are not on opposite sides of a free seam's bridge.

   The speed-up cap is therefore 3x, which reaches 0.25x heads (0.25×3 = 0.75). Handoff frames may be dropped, because they carry B's real motion.
3. **Zone loop** (deterministic):
   - Compute the output 5-frame mean speed `u5` over the zone.
   - While `min u5 < 0.45` **or** valley width (output frames with u5 < 0.7 within ±18 of s) > 12: drop the legal run at the slowest output position. Ties go to nearest the seam, then to the lower index.
   - Stop when no legal run is left.
   - The targets mirror the natural distribution: slow_min p05 0.34-0.39 and p50 0.57; natural turning-point valley median 10 frames. A short natural beat survives by design.
4. **No slow-down anywhere** in the first release: no synthetic frames outside b ≤ 3 bridge frames.
   - In-B catch-up bursts are handled by not pacing B's head (the main cause today), by the G2 selector, and by the burst metric.
   - Interior slow-down through intra-clip interpolation is a later, separately gated option. It is only allowed if the burst flag rate is not below baseline after step 4.
5. **Duration**, exact, never touching a seam zone. Let E = total − target frames.
   - E > 0: first trim the last clip's tail (keep ≥ its anchor-free minimum). Then apply interior drops outside all zones, slowest-first, with the same legality rule (this is the old interior stall cut, done safely).
   - E < 0: extend the last clip's tail from its on-disk frames up to 192. If still short, report "short by X frames" (as today). The 1.06 stretch is removed.
   - G5's margin should make the short case rare.
6. **Output:** `frame_map[k] = (clip, src) | ('bridge', seam, q)`, plus each seam's exact output index. Verify needs no aligner (recorded positions were off by up to 39 frames).

### (e) AGY role

- **Keep** `review_clip` as a clip-level veto. Its verdict is cached in `clip.qa.review`, so planning never calls AGY. Vetoes are capped at 2 per job.
- **Optional seam veto** after planning:
  - Input: a 1x strip of final frames s−6..s+12 plus the face crop.
  - Question: "melting or ghost face, hand or product? yes/no".
  - Effect: drop a K-candidate (G2) or skip a pairing (loop) only.
  - Cached by sha1 of the strip.
  - A plan with AGY disabled is identical apart from vetoes.
- **Delete** `ask`, `seam_sheet`, `seam_facts`, `ask_anchor` and `anchor_sheet` (`seam_agent.py:289-372, 414-488`). The `next_prompt` motion description is dropped too, since prompts were measured to have no effect (B3).

### (f) What gets deleted

- `render.py`:
  - `_scan`, `_agent_views`, `_SeamMotion`, `tune_seams`, the `SEAM_*` constants (`:47-65, :104-327`);
  - the `_handoff` gate and `_bridge_frame`'s `between` path at seams (`:399-427`);
  - `pace_map`, `stall_map`, `even_pace`, `flow_motion` and the nudge frames (`:591-795`);
  - the intermediate encode.
- **Kept:** `_grade`, `_ramps`/`_start_ramp`, `detail_levels`/`adjust_detail`, `Interpolator.carry`, `clean_green`, the encoder.
- `veo_source/seams.py` (whole module) and its test.
- `veo_worker.py`:
  - `choose`/smart_seams branch (`:930-951`), the tune_seams/advisor/even_pace block (`:998-1044`);
  - `_agent_cuts`, `_agent_clip`, `_agent_restart`, `_anchor_advisor`;
  - `_cut_for_restart` once G3 is approved.
  - `assemble_job` becomes one path: parts → `joins.plan` → `retime.plan` → `render_plan` → `verify`.
- pool's bridging policy (`JUMP_MAX`, `ceil(1.5·cost)` up to 12 frames). Pool and original modes are hidden in the UI; their parts go through the same pipeline as free seams, so old jobs still re-assemble. `pool.duplicates` is kept.
- UI: the smart_seams checkbox and silent switch (`VeoJobsTab.tsx:80`), the agent_cuts toggle (`CreateVeoTab`). A per-seam flag badge is added.
- `quality.check_source` as an acceptance gate (it cannot see morphs). Verify replaces it.

---

## 3. Implementation plan (ordered; each step must pass its offline check before the next)

**Rules for every heavy run:**
- Wrap it in `systemd-run --user --scope -p MemoryMax=6G -p MemorySwapMax=0`, one job at a time, CPU only.
- Write to `work/bench`, never to job dirs or the DB.
- The harness is `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/` (`measure.py`, `aggregate.py`, `extra.py`, `summary.json`).

**Step 0: frozen benchmark (no production code change)**
- **Files:**
  - `tools/seam_bench.py`, wrapping `measure.py` and adding plan-mapped positions when a `frame_map` exists;
  - `tests/veo_bench/manifest.json`: jobs 37-45 clip lists, keeps, settings and targets from the DB copy, plus these pair sets:
    - **D**, direct: 42/02, 44/03, 44/07, 45/02, 45/06, 32/04, and 44/01→{02, 03}
    - **M**, mixed Lite→Omni: 43·3, 44·2
    - **L1**, loop proxies: Omni returns 42/03, 43/02, 43/05, 44/04, 44/05 → 41/01
    - **L2**, mixed controls: the same ends → Lite starts 42/04, 43/03, 44/06, 45/03, 45/05
    - **R**, 65 chain→start restart pairs from jobs 41-45
  - `tests/veo_bench/baseline.json`.
- **Check:** the harness on the stored `source.mp4` reproduces 14/25 visibly bad, flags jump 10 / sharpness 10 / stall 7 / freeze 5 / reversal 4 (±1), and two runs give byte-identical JSON.

**Step 1: `veo_source/seam_metrics.py`**
- Metrics: step, speed, sharpness, field_cos, plus the new `inner_rev` (minimum over k ∈ [s+2, s+24] of the cosine of mean flow over [k−3, k] vs [k, k+3], both speeds ≥ 0.5·med) and per-frame sharpness pop. Natural calibration uses 20 random positions per video, with the same windowed statistic.
- **Check:**
  - On the stored outputs at the aligner positions, metrics equal `measure.py` to 1e-6.
  - Recomputed natural thresholds equal `summary.json` (2.20 / −0.28 / 0.34 / 1 / 0.29 / 1.80).
  - `inner_rev` natural p05 is recorded as its threshold.

**Step 2: Plan scaffolding and single-pass `render_plan` (null plan)**
- `Plan`/`Seam`/`Cut` frozen dataclasses, `frame_map`, PLAN_VERSION, stored in `output_info.plan`.
- A null plan reproduces today's joins without tune_seams, pacing or handoff.
- **Check:**
  - output frames match the current `_frames` for the same parts (frame hash);
  - `frame_map` seam indices agree with the aligner (match ≥ 0.999);
  - two runs are byte-identical;
  - `tests/test_veo_joins.py` scaffolding passes.

**Step 3: always-on handoff with Laplacian restore and adaptive K at direct seams** (`veo_source/joins.py: render_seam`; `render.py` gate removed)
- **Check on set D:**
  - jump_whole ≤ 1.7 on ≥ 5/6 seams;
  - per-frame pop ≤ 0.10;
  - sharp_dip ≥ 0.95;
  - face_id at +4..+8 ≥ clip-median − 0.05 (ghosting).
- **Check on set M:** |log2 sharp| ≤ 0.29 on both seams.
- **Check on jobs 37-45 re-assembled** (step 2 plus 3, no retime): jump flags ≤ 5/25 and sharpness flags ≤ 6/25.
- **Ablations:** VPblend vs restore; K fixed at 8 vs adaptive.
- **Eye check:** 1x strip of all direct seams.

**Step 4: `veo_source/retime.py`** (zone drop-only retime plus duration fit); pace_map, stall_map and even_pace removed from the path
- **Check on jobs 37-45:**
  - stall flags ≤ 2/25 and freeze ≤ 2/25;
  - assert that no output step exceeds 1.2·med because of a drop;
  - synthetic frames ≤ 2% (bridges only);
  - duration equals target exactly where material allows;
  - burst and `inner_rev` flags not worse than baseline;
  - 0.5 s speed range within the natural range (the cadence check that replaces pace_map). If cadence regresses, add an interior drop-only cadence pass; never reintroduce nudge.
- **Perturbation:** keep_A ±1 on one seam changes only that seam's window and the last-clip tail.

**Step 5: free seams in `joins.py`** (pose-only search, geometry bridge ≤ 3, handoff, give-up)
- **Check:**
  - L1: jump ≤ 2.2 and slow_min ≥ 0.40 on ≥ 4/5;
  - L2: all flagged by the sharpness or jump rules (controls must fail);
  - R: no seam rendered with more than 3 bridge frames, and R > 4 flagged;
  - stability: under 4 perturbations (72x128 thumbnails, B blur σ0.8, A gamma 0.9, noise σ1.5), the cut moves ≤ 2 frames on ≥ 98% of L1+R pairs and b is unchanged on ≥ 95%.

**Step 6: wire `assemble_job` to one path; delete the dead code (§f); remove the UI switch**
- **Check:**
  - full bench on jobs 37-45 meets the pass criteria in §4;
  - two runs byte-identical (plan JSON and frame hashes);
  - existing test suite green after removing `test_veo_seams.py`;
  - re-assembly of a pool-free old job (27-32) completes.

**Step 7: AGY veto** (cached) and deletion of the rankers
- **Check:**
  - plan with AGY off is identical to plan with AGY on and a cache hit;
  - no ranking calls in the logs;
  - at most 2 vetoes per job.

**Step 8: G1 turning-point anchor** in `continuation.analyze`, plus the Omni-return r rule (generation code, behind a setting until approved)
- **Offline replay on every clip in jobs 27-45:**
  - coverage: kind = "turning" on ≥ 85% of clips;
  - median keep loss ≤ 24 frames;
  - perturbation stability: anchor moves ≤ 2 frames on ≥ 95% of clips (this answers the multiple-nearby-turning-points concern; if it fails, widen the box filter to 5);
  - determinism;
  - the replay moves the mid-motion anchors behind 44·4, 45·3 and 39·2 to v5 ≤ 0.6;
  - the r rule on the 5 Omni returns lands in the frozen tail with drift ≤ min+0.02.

**Step 9: G2 K-candidate plumbing and selector** (`veo_worker.py:672, :818-840`, `review_clips`; setting `chain_outputs` default 1)
- **Check:**
  - a unit test with a fake Flow returning 2 outputs: both stored as `candidates[]` of clip N, and only the chosen one advances the chain;
  - selector on 44/01→{02, 03}: deterministic, the usable-length rule applies to 02 (morph at 3.5 s → U = 3.3 s, which is below 4 s, so 02 is rejected and 03 chosen);
  - head diagnostics on the 12 same-image Lite outputs reproduce f > 12 in 4-5/12 and inner < −0.3 in 1/12.

**Step 10: G3 Omni-end continuation** (setting, default per open decision 1)
- **Check offline:** the Lite→Omni closing seams (set M) pass step 3's accept test, and the r replay from step 8.
- The Omni→Lite-from-Omni[r] seam cannot be built offline (§5).

---

## 4. Benchmark spec

**Corpus:** the 25 seams of jobs 37-45 (re-assembled from raw clips; the stored outputs are the baseline), plus sets D, M, L1, L2 and R. Free; no credits.

**Metrics** (all from `seam_metrics`, at plan-mapped seam positions s, with J = bridge frames):

| Failure | Metric | Pass threshold (natural, J=0) | Strong (×1.5 past) |
|---|---|---|---|
| jump | `jump_whole` = max step over [s−3−J, s+3+J] / median of 12 steps each side (180x320 grey) | ≤ 2.20 (p95) | > 3.30 |
| sharpness | abs(log2 face-Laplacian after/before) | ≤ 0.29 | > 0.44 |
| sharpness, per frame | max abs Δlog2 face Laplacian over [s−2, s+14] | ≤ 0.10 (handoff measured 0.04-0.06; straight seams 0.11-0.19) | > 0.15 |
| stall | `slow_min` (lowest 5-step mean speed within ±(12+J)) | ≥ 0.34 (p05) | < 0.23 |
| freeze | `freeze_n` (steps < 0.25 med within ±(12+J)) | ≤ 1 | ≥ 3 |
| reversal at the cut | `field_cos` | ≥ −0.28 (p05) | < −0.6 |
| reversal inside B | `inner_rev` over [s+2, s+24] | ≥ natural p05 of the same windowed statistic (computed in step 1) | 1.5x past |
| speed | abs(log2 speed ratio) | ≤ 1.41 | > 2.1 |
| morph | `d12_face` | ≤ 1.80 | > 2.7 |
| ghost | face_id min over s+4..+8 − min(clip medians) | ≥ −0.05 | < −0.10 |

- **Visibly bad** = 2 or more flags, or 1 strong flag (fires at 6-8% of random positions, so about 2/25 is the chance floor).
- **Global metrics:**
  - synthetic frames share (today about 40%; target ≤ 2%, bridges only);
  - B-head playback rate (baseline median 1.2, up to 2.2; target 1.0-1.6 inside zones, 1.0 elsewhere);
  - duration error;
  - byte-identical rerun;
  - perturbation stability (step 5/8 gates).

**Pass criteria for the assembly rebuild** (jobs 37-45, before any generation change), against baseline 14/25:
- visibly bad ≤ 6/25 (target ≤ 4)
- jump flags ≤ 3 (baseline 10)
- sharpness ≤ 4 (baseline 10; the remainder are expected mixed-model seams)
- stall ≤ 2 (baseline 7)
- freeze ≤ 2 (baseline 5)
- reversal ≤ 4, not worse than baseline. Assembly cannot fix it; these seams must carry a flag.
- no individual seam's worst metric more than 10% worse than baseline
- synthetic ≤ 2%
- duration = target (or "short" reported only where material is physically missing)
- two runs byte-identical
- **plus** a blind 1x eye check: 3 s strips of old vs new seams and random non-seam controls in random order. New seams are picked at no more than 1.5x the control rate.

**Forecast** (estimate; the handoff is measured on 5-6 seams, the retime partly simulated):
- jump 10 → 2-3, sharpness 10 → 3-4, stall+freeze 12 → 2-4 (38/02 and 38/04 need more than 3x), reversal 4 → 4 flagged;
- visibly bad about 5-7/25 from assembly alone;
- about 3-5/25 if G1 and G2 deliver.

**Baseline update rule:** `baseline.json` may only be rewritten together with a generated `seams_contact.mp4` (each seam ±1 s, labelled) that the user has eye-checked.

---

## 5. What cannot be validated offline, and the minimal paid experiment

**Cannot be shown offline:**
1. Whether B generated from a turning-point anchor has the same or a better head distribution (slow start, burst, inner reversal) than from today's anchors. This is the "hidden variable" of anchor motion blur and speed.
2. Real K=2 pass rates and the reversal reduction.
3. The Omni[r] → Lite seam (G3) and its identity hold over 2+ cycles.
4. A real loop job (Omni start = end = original). Pixel measurements contradict the memory note: a straight Omni→Omni join is 4.1-5.8x the local step, so loop seams need the bridge plus handoff.
5. Perceptual acceptance of the handoff texture fade on mixed seams.

**Experiment A: continuation, about 85 credits.** Same input image as jobs 41-45, 30 s target, Lite, `reset_every` 3.
- Each chain turn requests **2 outputs from the G1 anchor** (10 credits) and **1 output from the legacy stillest-in-last-18 anchor** (5 credits) for a within-image A/B.
- About 4 turns × 15 = 60 credits, plus 1 Omni closing clip (24) and the continuation from its end, which counts as one of the turns.
- **Measures:** head distribution by anchor type, K=2 selection pass rate, G3 seam and face_id, full bench.
- **Accept G1 if:** turning-point heads have no worse `inner_rev` and slow-head rate, and the bench seam severity median is lower.
- **Accept G2 if:** the selector changes the choice on ≥ 30% of turns and lowers flagged seams.

**Experiment B: loop, about 96 credits** (4 Omni clips at 24 per output x1; about 48 if the unverified "24 credits for 2 outputs" holds). 30 s, then the full bench plus eye check. This is the gate for keeping loop as the UI default.

**Not needed for this rebuild:** the Omni Extend probe (about 100 credits). It is the only route to seams made while both sides move, and can be a later phase.

**Total:** about 180 credits, or about 135 with the cheaper Omni x2 price. A alone is enough to decide G1, G2 and G3.

---

## 6. Open decisions for the user

1. **How to refresh identity in continuation.**
   - **Recommended:** an Omni closing clip every 3 Lite clips, with the next Lite clip continuing from its end frame (G3). Every seam becomes direct, and face_id returns to 0.62-0.68.
   - Cost: about +75 credits per 90 s compared with today's UI default `lite_only`; about 0 compared with `final_model=omni`.
   - Alternative: keep `lite_only` Lite restarts (0 extra credits). Expect most restart seams to be flagged infeasible (residual 4.6-13x) rather than fixed.
2. **Approve the generation spend.**
   - **Recommended:** G1 turning-point anchor on (about +10% Lite clips, about +8 credits per 90 s).
   - G2 K=2 outputs (+5 credits per turn, about +80% of Lite spend) stays off until Experiment A shows a benefit.
   - Experiment A itself costs about 85 credits.
3. **Loop mode as the UI default.**
   - **Recommended:** switch the default back to continuation until Experiment B (about 96 credits) passes the bench and an eye check.
   - Loop is currently the UI default, but it is untested. It is about 290 credits per 90 s, and the straight joins measure 4.1-5.8x the local step.

**Scratch evidence referenced:**
- `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/out_D.txt` (handoff)
- `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/out_E.txt` (unclamped retime simulation, which is why §d is drop-only and capped at 3x)
- `/tmp/claude-1000/s/281335608347/scratchpad/design/generation-overlap/handover.jsonl`
- `/tmp/claude-1000/s/281335608347/scratchpad/design/generation-overlap/rests.jsonl`
- `/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/stab2.json`
- `/tmp/claude-1000/s/281335608347/scratchpad/design/simplify-robust/retime.json`
- `/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search/m3b_out.txt`
- `/tmp/claude-1000/s/281335608347/scratchpad/understand/baseline/summary.json`