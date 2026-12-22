## title
Perception-first seam rebuild: one deterministic join plan built on texture handoff, seam-zone arc-length retiming, a one-model-per-video rule and explicit give-up flags

## summary
Viewers notice five things at a seam: a texture or sharpness pop, a stop-then-go valley, a catch-up burst 8-24 frames into clip B, a reversal while moving, and a morph. Picking a different cut frame fixes almost none of these. I measured direct Lite->Lite seams as a texture re-render with almost no pose change (low-frequency diff 0.83-0.97 against high-frequency 2.9-3.2). A full-carry texture handoff (warp A_last onto B_j, blend over 8 source frames, then restore sharpness to an interpolated target) cut the seam step from 2.30-3.84x to 1.22-1.64x a normal step on 5 of the 6 direct seams. The per-frame sharpness pop fell from 0.15-0.19 to 0.04-0.06 (log2) with no sharpness dip. The valley and the burst are one Veo effect: B starts at 0.24-0.77x speed, then catches up at up to 4-10x. I re-parameterised each seam zone by motion arc length on the measured speeds of the jobs 37-45 clips (simulation only, nothing rendered). Seams below the natural slow_min p05 dropped from 11/25 to 2/25, every in-B burst fell below the natural p95, and the net duration change was about +5 frames over 25 seams. So the plan is: always-on handoff, a seam-zone retime that matches speed across the seam instead of guarding it, one model per video, one metric suite used for planning, verifying and benchmarking, and an explicit flag/retry when a seam still fails (reversals, large pose gaps). AGY becomes a cached yes/no defect veto. One finding contradicts the memory note that loop seams are invisible: joined straight, an Omni-return end -> Omni start-from-original is 4.1-5.8x the local step (low-frequency pose offset 1.4-2.2 after grading). Loop seams therefore need a short geometric bridge plus the handoff, and they must be tested before loop mode is trusted.

## design
## 0. What a viewer sees, ranked by measured prevalence (jobs 37-45, 25 seams), and the matching fix
| # | Visible failure (count) | Mechanism (measured) | Fix | Lever |
|---|---|---|---|---|
| 1 | Jump at the cut (10, part of it) | Veo re-renders detail from B frame 0. Direct seam step is 2.2-3.8x a normal step. Low-frequency diff A_last vs B0 is 0.83-0.97; high-frequency is 2.9-3.2. It is texture, not pose | **Always-on full-carry handoff with sharpness restore** (§3) | assembly, free |
| 2 | Sharpness pop (10) | Lite<->Omni about 2x sharpness (L>O 4/4 flagged). L>L B0 softer (0.91) | **One model per video** (§6) plus a sharpness target inside the handoff | generation policy |
| 3 | Stall (7) / freeze (5) | A tail 0.4-1.4x plus B head 0.24-0.77x for 8 frames. `stall_map` guards ±12 (render.py:659,688), so the valley always ships | **Seam-zone arc-length retime** (§4) replaces the guard | assembly, free |
| 4 | Jump/burst inside B, +2..+24 (the rest of the 10) | B catches up after its slow start: B_max5 up to 4.7-10.7x median (38/04, 38/02, 45/02, 44/05). `pace_map` re-times across the seam with no guard (render.py:602) | Same retime: slow the burst (≤2x) and speed the valley (≤3x) in one arc-length map | assembly, free |
| 5 | Reversal while moving (4) | B's direction is uncorrelated with A's (field_cos median -0.06). It shows +3..+8 inside B | Not fixable by retime or trimming. Keep the still "settle" anchor (a reversal after a full stop reads as a new gesture). Optional `outputs=2` for chain clips, pick B by measured metric. Otherwise flag | generation (cheap Lite credits) |
| 6 | Morph (restart 12-frame `between`) | 0.5 s cross-dissolve between different poses (render.py:520-537, JOIN_FRAMES 12) | Never dissolve between poses. Geometry-only carry bridge ≤3 frames plus handoff. Residual too big -> give up and flag/regenerate | assembly + policy |

## 1. What "which moment to cut" becomes
- **Direct (chain) seams:** the moment is the anchor, fixed at generation. Keep the stillest-frame preference in `continuation.analyze` (cost at continuation.py:659). Perceptually it is the right choice once the valley is compressed later, and it is the only protection against mid-motion reversals. Two changes:
  - Widen the candidate window from 18 to 36 frames (continuation.py:626).
  - Replace the late bias `(win-1-j)/24` with a *settle* term: prefer j where the 5-frame speed has reached a local minimum after deceleration (`v[j-3..j]` decreasing, `v[j]` ≤ 0.5·median). Frames lost to the earlier cut are counted in `_covered`.
- **Assembly never trims A on a direct seam** (m=0 always; every m>0 opens a pose gap). B head trim n ∈ {1 (dup frame), 2, 3} only. The retime does the rest.
- **Free seams (restart, loop, Omni return)** are the only ones where both sides can move:
  - Joint search over i ∈ A[keep-72 .. keep-1] and j ∈ B[0..23] on *graded* 180x320 frames.
  - cost(i,j) = 0.6·LF(i,j)/normal + 0.4·|v_A(i)−v_B(j)|/med + 0.5·dir(i,j) + 0.02·(keep−1−i) + 0.02·j
  - LF is the mean |Gauss σ3(A_i) − Gauss σ3(B_j)| (pose and light only, so texture does not bias the choice).
  - dir = max(0, −cos(flow_A, flow_B)), only when both speeds are ≥ 0.5·med.
  - Ties are broken by (i descending, j ascending), so the result is deterministic.
  - Bridge frames b = clamp(ceil(LF_residual/(1.0·normal)) − 1, 0, 3), rendered as *geometry-only* carry (`carry(A_i, B_j, ease(t))`, the existing render.py:542 path), then the handoff. If b would exceed 3 (LF > 4x normal: the job 45 Lite restart is about 13x), the seam is **given up** (§5).
  - Measured: for Omni-return pairs the best (i,j) improves on (end, 1) by only ≤0.25x (C table). The search matters for Lite restarts, not for Omni loops.

## 2. Pipeline (replaces the three branches at veo_worker.py:930-1017)
```
clips -> speeds (one DIS-FAST p98 pass per clip at 180x320, cached as clip_NN.speed.npy keyed by size+mtime)
      -> joins.plan(clips)                      # per seam: kind, b_choice, i, j, bridge, handoff K; deterministic
      -> retime.plan(speeds, seams, target)     # one global tau map (source position per output frame)
      -> render.render_plan(plan, tau)          # single decode/encode pass: grade -> handoff/bridge -> sample tau
      -> seam_metrics.verify(output, plan)      # same metric suite at mapped seam positions
      -> flags / retry B / AGY veto (cached)
```
- No second encode (today `render(intermediate=True)` is followed by `even_pace`).
- No re-pacing after verification. Seams are scored on the *rendered* frames, never on a model divided by bridge+1 (render.py:227,233).

## 3. Texture/detail handoff tuned for Veo frame-0 re-render
- For every seam (direct, regen, restart, loop) at B's first kept frame B_1 (source time, before retime):
  - `out_j = blend(carry(A_last, B_j), B_j, w_j)`, with w_j = smoothstep((j+1)/(K+1)), j < K.
  - Then `out_j = restore(out_j, L_j)`, where L_j = lap(A_last)^(1−w_j) · lap(B_j)^w_j and `restore` = the smallest unsharp-mask amount in [0,2] (8-step bisection, σ 1.2) that reaches Laplacian variance L_j. Deterministic.
- **K = 8 source frames**, so it sits inside B's slow head (B_first8 0.24-0.77x). After the retime compresses the head 1.5-3x, it still spans ≥4 output frames. Use K = 6 when B_first8 ≥ 1.0x.
- Remove the gate `min(rest,gap) > 3·step+1` (render.py:409-411) and the `HANDOFF_JOIN_MAX` exclusion (render.py:333, 469).
- The carry is the existing `Interpolator.carry` (blurred-grey DIS, flow σ6).
- Measured (out_D):

| seam | straight max step | full8+sharp | per-frame pop straight -> handoff | sharp_dip |
|---|---|---|---|---|
| 42/02 | 2.30 | 1.22 | 0.18 -> 0.06 | 1.00 |
| 44/03 | 2.40 | 1.25 at the seam (1.85 at +8 is B's own burst, handled by retime) | 0.15 -> 0.04 | 1.02 |
| 44/07 | 2.92 | 1.64 | 0.19 -> 0.06 | 1.00 |
| 45/02 | 2.30 | 1.23 | 0.18 -> 0.06 | 0.99 |
| 45/06 | 3.84 | 1.67 (K=10 without restore) | — | — |

- Without the restore, the blend softened frames to 0.82-0.85 and raised the pop to 0.23-0.29. The restore is required.
- A detail-only (high-pass) handoff failed: 1.64-3.05. Do not use it.
- Warp residual grows from 2.1x normal at j=0 to 3.4-4.2x at j=12, so keep K ≤ 10.

## 4. Seam-aware retiming: match speed across the seam instead of guarding it
- Speeds v (flow p98, x the clip-pair median `med`) on the joined source timeline. The seam step itself is taken as the mean of its neighbours, because cross-render flow is meaningless.
- **Seam zone** Z = [s−12, s+24] source frames. Arc length L(t) = Σv over Z.
  - va = median v over [s−60, s−12]; vb = median v over [s+24, s+72].
  - Output frames in the zone: n_out = clamp(round(L/((va+vb)/2)), 0.6·36, 1.4·36).
  - Output speed follows a linear ramp va->vb scaled to cover L.
  - tau = L⁻¹(Lout). Clamp dtau to [0.5, 3.0]: never slow more than 2x (interpolation stays a small intra-clip residual), never skip more than 3 frames. Re-solve with the clamps by iterating the ramp.
- **Natural beat preserved:** if A ends in a real hold (v < 0.3 for ≥6 frames), keep min(6, hold) output frames at ≥0.35x. A brief pause reads as natural (natural slow_min p50 0.57, p05 0.39).
- **Face guard:** compute speed also on the face box (MediaPipe box already computed in analyze). Cap dtau so that face-region speed ≤ 2.0x its clip median (blinks and mouth must not go chipmunk).
- **Outside the zones:** `pace_map` with shift_max reduced 8 -> 4 for the 8-frame Veo cadence. Interior `stall_map` stays, but the seam guard is removed because zones are handled explicitly. Synthetic frames (tau fractional part in 0.3-0.7) use `nudge` only within one clip, never across the seam index (enforce `floor(tau)` and `ceil(tau)` in the same clip).
- **Duration:** after the zones, distribute the remaining frame delta Δ = target − n over interior frames proportionally to `max(0, 1 − v/med)` (compress still parts or stretch them, at most 1.06 overall). Deterministic, closed form.
- **Measured** (simulation on cached speeds, out_E; natural over 132 interior windows: slow_min p05 0.39, burst p95 6.26, slow frames p95 7):
  - Seams with slow_min < 0.39: before 11/25, after 2/25. Both are job 38 seams with B_first8 0.24, which would need dtau > 5.
  - In-B bursts: before up to 10.65; after ≤ 3.33 on all 25.
  - frames_delta per seam −14..+14; sum +5 over 25 seams.
  - dtau range without clamps 0.16-5.5, which is why the clamps exist.

## 5. When to give up and flag (no hiding with long morphs)
Strong failure on the rendered seam (§7 thresholds):
- jump_whole > 3.3
- field_cos < −0.6 while both sides move
- face_id(seam±6) < min(clip medians) − 0.10
- LF residual > 4x normal
- AGY veto = yes

Actions in this order:
1. Use the other Flow output for B if `outputs=2`.
2. For free seams, take the next (i,j) candidate.
3. If generation is still running and B is the last clip, regenerate B once (credits).
4. Otherwise ship and record `output_info.seams[k] = {kind, i, j, bridge, K, metrics, flags}`, with a badge in VeoJobsTab.

**Never** use bridges > 3 frames between different poses (12 only survives as the loop/restart *bridge budget* for geometry carry, not for dissolve).

## 6. Generation policy (minimal)
- **One model per video.** Continuation = Lite chain with Lite restarts (`lite_only` behaviour becomes the only continuation path; drop `final_model=omni` for continuation). Loop = all Omni. Lite<->Omni seams were 4/4 flagged, and Lite-start/Omni-end texture gap measured 6.7 high-frequency vs 3.7-4.0 Omni<->Omni.
- Disable `regen_frames` by default (regen seams: 8 strong of 17).
- `outputs` for chain clips: 1 today (veo_worker.py:672); offer 2 as an option. Selection = lowest rendered seam cost (§7 metrics, deterministic order). AGY is only a veto.
- `_covered` (veo_worker.py:119-123) counts keep − head + bridge and adds 0 for retime (the measured net is about 0). Keep the existing one-clip overshoot as slack.
- Loop mode: keep start = end = original. Assembly uses a free-seam joint search, a ≤3-frame geometry bridge (replacing LOOP_JOIN_FRAMES=4 `between`, veo_worker.py:144) and handoff K=8. The frozen Omni tail (0.24-0.61x) is compressed by the zone retime.

## 7. One metric suite (`seam_metrics.py`) used by plan, verify and benchmark
Thresholds come from the natural (random-position) distribution in the baseline, summary.json J=0, unless noted.

| failure | metric | pass | strong |
|---|---|---|---|
| jump | jump_whole = max step over [s−3, s+12] / median of 12 steps each side (180x320 grey) | ≤ 2.20 (p95); target median ≤ 1.5 (natural p50 1.36) | > 3.3 |
| burst | max 5-frame mean flow speed in [s, s+24] / local median | ≤ natural p95 on the same video; abs(log2 speed ratio) ≤ 1.41 | > 1.5x p95 |
| stall | slow_min (min 5-frame mean speed in ±24) | ≥ 0.34 (p05); slow frames (<0.5) ≤ 7 | < 0.26 (p01) |
| freeze | freeze_n (steps < 0.25 med in ±24) | ≤ 1 | ≥ 3 |
| reversal | field_cos (3 steps before vs after, both sides ≥ 0.5 med) | ≥ −0.28 (p05) | < −0.6 |
| sharpness | abs(log2(face lap after/before)); per-frame max abs(Δlog2 lap) over [s−2, s+14] | ≤ 0.29; per-frame ≤ 0.10 (handoff measured 0.04-0.06, straight seams 0.11-0.19) | > 0.45 |
| morph | d12_face ≤ 1.80; bridge ≤ 3; face_id min over seam±6 ≥ clip-median min − 0.05 | — | — |
| global | visibly bad (≥2 flags or 1 strong) ≤ 2/25 (the natural chance rate is 6-8%); synthetic frames ≤ 15% (today about 40%); duration = target ±1 frame; byte-identical rerun | — | — |

## 8. Data structures
```python
@dataclass(frozen=True)
class Cut:  path: str; first: int; last: int; model: str; start: str  # 'chain'|'original'|'regen'
@dataclass(frozen=True)
class Seam: a: int; b: int; kind: str; i: int; j: int; bridge: int; handoff: int; output: int
            metrics: tuple; flags: tuple
@dataclass(frozen=True)
class Plan: cuts: tuple; seams: tuple; tau: np.ndarray; synthetic: np.ndarray; version: str
```
The plan is stored in `output_info.plan`, so re-assembly with the same clips reproduces it exactly. A version bump invalidates it.

## 9. Files
- **New** `veo_source/joins.py` (~300 lines): free-seam search, B-output choice, handoff/bridge frame generator.
- **New** `veo_source/retime.py` (~200 lines): speed cache, zone arc-length map, interior pace, duration fit.
- **New** `veo_source/seam_metrics.py` (~200 lines): the metric suite with natural thresholds and their provenance (port of baseline/measure.py).
- **render.py:**
  - Delete `tune_seams`, `_SeamMotion`, `_scan`, `_agent_views` (render.py:104-327), the `_handoff` gate (399-413) and `even_pace` / `stall_map` seam guard (659-795).
  - Add `render_plan` (single pass, tau sampling).
  - Keep `Interpolator.carry` / `nudge`, `adjust_detail`, `detail_levels`, `_grade`.
- **Delete** `veo_source/seams.py` (never ran on a real job).
- **seam_agent.py:** `ask` (414-449) -> `veto(strip)`. The strip is 1x final frames s−6..s+12. The yes/no answer is cached by sha1(strip). `ask_anchor` is removed (it picked option 1 every time).
- **veo_worker.py:**
  - `assemble_job` becomes one path.
  - Model policy in `_model_for` (226-233).
  - Optional `outputs=2` (672).
  - Remove the `smart_seams` / `agent_cuts` branches (930-1017, 1036).
- **continuation.py:** anchor window 36 plus the settle term (626, 659).
- **UI:** VeoJobsTab.tsx:80 no longer silently switches algorithm (there is only one). CreateVeoTab drops smart_seams / agent_cuts and adds a per-seam flag badge.
- **Tests:** `tests/test_veo_joins.py` (synthetic sequences: handoff monotonic, retime dtau bounds, determinism) and `tools/seam_bench.py`.

## expected_effect
The baseline has 14/25 seams visibly bad in jobs 37-45 (jump 10, sharpness 10, stall 7, freeze 5, reversal 4). Expected result per failure mode:
- **Jump at the cut (10 -> about 2).**
  - Handoff plus restore measured 2.30-3.84 -> 1.22-1.67 on the direct seams, below the natural p95 of 2.20 and near p50 1.36.
  - The remaining in-B jumps are the catch-up bursts, which the retime removes (B_max5 up to 10.65 -> ≤ 3.33 simulated).
  - Leftovers: regen/restart seams with real pose offset (job 38), which go to the geometry bridge or a flag.
- **Sharpness pop (10 -> about 1-2).**
  - The 4 L>O seams disappear by policy (no model mixing).
  - Handoff per-frame pop measured 0.15-0.19 -> 0.04-0.06 with sharp_dip 0.99-1.02, so the B0 softness is absorbed by the restore target.
  - Omni->Omni loop seams still carry about 1.4-2.2 low-frequency offset, so a residual risk stays there.
- **Stall (7) / freeze (5) -> about 2.** Simulated seams below the natural slow_min p05 go from 11/25 to 2/25. Both survivors (38/02, 38/04) need >3x speed-up; they stay flagged unless dtau_max is raised.
- **Reversal (4 -> 4 flagged without credits; about 1 with outputs=2).** Nothing at assembly fixes a reversal inside B. The design keeps still anchors (a reversal after a full stop reads as a new gesture) and flags the rest instead of hiding them. With 2 Lite outputs per chain clip, the chance that both reverse is about (4/25)² per seam.
- **Morph.** The 12-frame `between` dissolve is gone. Bridges are ≤ 3 geometry-only frames. Large gaps are flagged rather than morphed, which removes the 0.5 s blur class (job 45 seam 2) by construction.
- **Stability (the user's complaint).** There is one selector instead of three competing paths (tune_seams / seams.plan / agent_cuts) and no LLM ranking. The plan is stored and closed-form, with no bookkeeping divisions, so the same clips give the same cuts. The retime is planned once, on the same timeline that is verified.

Net expectation: 14/25 -> about 3-5/25 visibly bad without credits (mostly reversals and job-38-type deep valleys, all flagged), and about 2/25 (the natural chance rate) with outputs=2. This is an estimate: the handoff numbers are measured on 5 direct seams (6 tested), the retime numbers are simulated on measured speeds, and nothing is perception-tested yet.

## offline_validation
All of this costs no credits and runs on CPU under `systemd-run --user --scope -p MemoryMax=6G`, one job at a time.
1. **Benchmark harness** `tools/seam_bench.py`.
   - Re-assemble jobs 37-45 from the raw clips with the new pipeline (the old plans stay as the baseline).
   - Run the extended baseline `measure.py` at the *plan's* mapped seam positions. The plan gives exact positions, so the aligner is not needed.
   - Recompute the random-position distribution on the new outputs, so retime artefacts show up in the natural baseline too.
   - Pass: the §7 thresholds; visibly bad ≤ 2/25; synthetic frames ≤ 15%; duration = target ±1.
2. **Unit-level replays** (already prototyped in the scratch dir):
   - Handoff on the 6 direct seams: `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/exp.py` parts A and D; outputs in `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/out_A.txt` and `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/out_D.txt`.
   - Retime on all 25 seams: `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/retime.py`; output in `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/out_E.txt`; speed cache in `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/speeds.json`.
   - Free-seam pairs: `/tmp/claude-1000/s/281335608347/scratchpad/design/perception-first/out_C.txt`.
3. **Constructed same-image seams** (jobs 41-45 share input.jpg).
   - Omni-return ends (42/03, 43/02, 43/05, 44/04, 44/05) -> Omni start 41/01 approximate loop-mode seams (Omni->Omni).
   - The same ends -> Lite starts (42/04, 43/03, 44/06, 45/03, 45/05) are mixed-model controls, which should fail.
   - Lite clips re-cut with `loop_cut` -> another Lite start-from-original test Lite restart seams.
   - Use these to tune the geometric bridge b ∈ {0..3} until the seam step is ≤ 2.2.
4. **Determinism:** run twice and compare frame hashes; set `cv2.setNumThreads(1)` for planning if they differ. Perturb `keep_frames` by ±1 and check that only the affected seam's plan changes.
5. **Eye check at 1x:**
   - Blind A/B strips of 3 s (old vs new, random order, plus random non-seam strips as controls) from the bench outputs.
   - The user marks what they notice. The goal is that new seams are picked at about the same rate as controls.

**Cannot be proven offline:**
- Real loop-mode behaviour: only one Omni start-from-original clip exists (41/01), and no loop job exists.
- Whether `outputs=2` actually removes reversals.
- The true perceptual threshold for the residual texture pop on still frames.
- Whether the settle-anchor change alters what Veo generates next.
- Whether the AGY veto catches hand/product defects.

## credit_cost
Core rebuild (handoff, retime, metrics, single path, flags): **0 credits**, because it re-assembles existing clips. Validation jobs I would recommend after the offline bench passes:
- (a) One 30 s continuation Lite-only job with `outputs=2` for chain clips: about 4-5 clips x 2 Lite outputs. Lite is the cheap tier, roughly twice a normal Lite job.
- (b) One 30 s loop job: 4-5 Omni clips x 24 credits = about 96-120 credits (90 s ≈ 290).

Running with `outputs=2` permanently costs one extra Lite generation per chain clip (about 11 per 90 s video). It is optional and only buys fewer reversal flags.

## risks
- **Handoff warp artefacts on hands/product** when B moves during the K frames. The warp residual grows from 2.1x to 4.2x normal by j=12. Mitigation: K ≤ 10, K=6 when B starts fast, and a region check on the hand/product boxes in verify.
- **Sharpness restore** can amplify compression noise or halos. The amount is capped at 2.0 and matched to an interpolated Laplacian target, never above B's own.
- **Retime over-speeds micro-motion** (blinks, lips) on near-still frames: dtau up to 3, so it needs the face-region speed cap. It also slows bursts up to 2x with intra-clip `nudge` frames, and big-motion steps warped at t=0.5 can tear. dtau_min stays at 0.5 and nudge never crosses the seam.
- **Duration variance per job:** zone deltas are ±14 frames per seam. The net is about 0 on average, but a single job can be off by 40 frames. The interior fit plus the 1.06 stretch should absorb it; if not, `_covered` must reserve more slack.
- **Loop seams have a real pose offset.** Low-frequency diff after grading is 1.4-2.2 (Omni->Omni), and with handoff alone the seam step stayed at 1.6-3.6. The ≤3-frame geometric bridge is designed but not yet measured.
- **Conflict with memory and the current UI default.** The memory note says loop seams measured invisible (coarse `drift` metric 0.036). At pixel level a straight Omni->Omni join is 4.1-5.8x the local step. Do not ship loop as the default until the bench and an eye check confirm it.
- **Possible false confidence:** pixel-step metrics favour blur. That is why per-frame sharpness pop and face_id are part of the pass criteria, and why the final word is the 1x eye check.
- **Model policy limits Lite/Omni mixing.** Lite chains lose the Omni return-to-original path, so identity drift has to be handled by Lite restarts and the face floor. The Lite restart pose gap (about 13x in job 45) often hits the give-up rule, so expect more flags or regenerations in Lite-only continuation.
- **Determinism:** DIS / OpenCV threading may cause tiny float differences. Pin the thread count for planning. The AGY veto must be cached by content hash, or it breaks reproducibility.

## effort
About 7 files touched:
- 3 new modules, ~700 lines in total.
- render.py, roughly −450 / +150 lines.
- seams.py deleted, −374 lines.
- veo_worker.py, roughly −150 / +80 lines.
- continuation.py, about 40 lines.
- seam_agent.py, about 60 lines.
- 2 small UI edits.
- Tests and the bench script, ~300 lines.

About 4-6 working days: 1.5 days for handoff, render_plan and metrics; 1.5 days for retime and the duration fit; 1 day for the bench on jobs 37-45 and constructed pairs plus threshold tuning; 0.5 day for policy, UI and cleanup; 0.5-1 day for the eye check and fixes. The optional credit-costing validation jobs come after that.