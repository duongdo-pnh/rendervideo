## title
One planner for every seam: search for overlapping moving stretches, pick all cut points together with retiming, and score what is actually rendered

## summary
Replace tune_seams, seams.plan, pool.plan, stall_map and the post-hoc even_pace with a single planner, built in the spirit of video textures and motion graphs. Each frame gets pose, hand, flow-speed and sharpness features. Each seam candidate is scored with a windowed, time-warped pose and velocity distance that also looks 12 frames into B. The transition is rendered as an aligned two-band crossfade of two sequences that are both still moving, not an interpolation between two stills. One exact dynamic program chooses every seam together with the retiming, under the exact frame budget. The top candidates are then rendered and re-scored with the same metric that later checks the final file. AGY can only veto a candidate. I measured this on the jobs 41-45 clips (same input image), at no credit cost. On loop/return seams (Omni clip back to the original, then a clip starting from it) pose is already at the measurement noise floor; the real defect is the motion valley. With the searched cut and the new crossfade, B's slowest stretch improves from 0.34-0.40 (below the natural 5th percentile of 0.51) to 0.50-0.78, and the largest jump is 1.4-2.2, inside the natural range. Searching cut points afterwards cannot fix direct continuation seams. They need A to keep 16-40 frames past the anchor so there is overlap to crossfade; in 3 of 4 real pairs A's own continuation and B agreed within noise for 8 frames or more, and the jump fell from 3.5-4.0 to 2.0-2.3. Lite restarts from an arbitrary chain clip stay mostly infeasible (best windowed cost median 4.9, only 20 of 65 pairs at 2.5 or below), so the planner should demand return clips rather than morph. The one open problem is ghosting when two different renders are crossfaded: face sharpness drops to 0.60 on chain-to-restart seams.

## design
## 0. Principles (each answers a measured failure)
- **One unit, one metric, one plan.** The same features score candidates, the rendered preview and the final verify. Nothing is divided by bridge+1 (render.py:226-233). Retiming is part of the plan, so it never undoes a seam afterwards (render.py:602-624, :688).
- **A transition is an overlap of two moving sequences.** Output frame k blends A[i+k] with B[j+ρk]. It is never a blend of two stills (Interpolator.between, render.py:525-540).
- **Look into B.** The cost includes a 12-frame look-ahead into B's speed and direction, because the defects sit at +2..+8 inside B.
- **Choose all seams together.** Every seam is chosen in one exact DP over the frame budget. The current greedy and order-dependent `spare` bookkeeping goes (seams.py:256, :266).

## 1. Generation changes (required for direct seams; nothing else changes)
**G1. Anchor with overlap.** In continuation.analyze, the candidate window becomes frames [N-40, N-16] instead of the last 18 (continuation.py:626). The cost at :659 changes:
- It no longer rewards the stillest frame. It prefers a speed of 0.5-1.2x the median and low acceleration (‖a‖ < p50).
- The mouth and face terms stay as they are.
- A keeps its frames after the anchor. These are the overlap material, so `keep` no longer cuts at the anchor; the planner decides the cut.

Cost: about +0.7-1.7 s of generation per seam, roughly +10-20% Lite clips.

**G2 (optional).** Two outputs per chain step (veo_worker.py:672, `outputs = 1 if chain`). The planner then picks the better B. Only worth it if G1 alone is not enough.

**G3.** Lite-only restarts (`_cut_for_restart`) are dropped as a seam type unless the planner finds a feasible transition (section 4). Otherwise a closing or return clip is requested, as loop mode does.

## 2. Features (new module `veo_source/motion_features.py`)
Computed per clip right after download, in a CPU thread while Flow generates the next clip. Cached as `clip_NN.feat.npz`, keyed by mp4 size + mtime + FEATURE_VERSION.

**Decoding.** Frames are decoded at 360x640 with INTER_AREA.

**Landmarks.** MediaPipe Holistic (model_complexity=1, video mode, CPU, deterministic):
- 19 body points (pose indices 0, 2, 5, 7, 8, 11-24) and 5 points per hand (0, 4, 8, 12, 20), with visibility.
- Body points with visibility < 0.5 are set to NaN.
- Raw coordinates are stored. At plan time the part's move matrix p[3] is applied, ramped exactly as `_grade` and `apply_move` do (render.py:30-46). Features therefore live in rendered-image coordinates.

Two pose views, both smoothed with a Savitzky-Golay filter (window 7, order 2), which also gives the derivative V:
- `P_abs`: render coordinates divided by the shoulder width of the original image's pose. This catches body translation and scale.
  - Needed: my test with per-frame normalisation hid a visible scale/position jump on 45/06 → 42/01 (strip in `strips/`).
- `P_shape`: centred on the shoulders and normalised by a smoothed per-frame shoulder width. This catches limb configuration.

**Per-frame signals:**
- Flow speed S_f: DIS-FAST at 180x320, p90 magnitude inside the person box.
- Mean flow vector per region: face, left hand, right hand, torso.
- Face-crop Laplacian variance (sharpness).
- 90x160 grey thumbnail.
- Lab mean of the person box.

**Natural scale per clip.** u = max(0.04 shoulder widths, p75 of the per-frame pose step).
- The floor is measured. Two B clips from the same start image (44/02 and 44/03, frames 0-5) differ by 0.02-0.04 shoulder widths: that is the landmark noise between renders.
- The median step (0.017) is mostly still frames, which is why p75 is used.

**Landmark weights W:** nose 1.5; eyes and ears 0.5; shoulders 1; elbows 1.5; wrists 2; pose hand points 0.5; hips 0.5; hand-model points 0.4 (only if visible in both frames).

## 3. Distance
- d(f,g) = ½·wrms(P_abs,A[f] − P_abs,B[g]) + ½·wrms(P_shape,A[f] − P_shape,B[g]). wrms is the weighted RMS over landmarks visible in both frames.
- dV(f,g;ρ) = wrms(V_A[f] − ρ·V_B[g]).
- Both are divided by u = (u_A + u_B)/2. **Unit: "moving frames of motion".** A true continuation A[f]→A[f+1] scores 0.4-0.9.

**Windowed cost, Schödl-style, with time warp:**
- C(i,j,ρ) = Σ_{k=-4..4} h_k · d(A[i+k], B[j+ρk]) / Σ h_k, with h = Hann(9).
- Only k where both frames exist are counted; at least 2.5 of weight must remain. B is linearly interpolated at fractional positions.
- This lets a cut at A's last frame be scored backward-only (pool.py cannot: `inf` on 4 of 10 real seams).

**Candidate cost:**
- J(i,j,ρ,L) = C + 0.5·dV(i,j;ρ) + 6·max(0, 0.5 − laB) + 3·max(0, 0.5 − laA) + 2·revB + 0.15·(ρ−1) + 0.01·j + 0.6·|log2(lapB(j)/lapA(i))| + 1.0·[model change]
- **laB:** min over the next 12ρ frames of ρ × the 5-frame mean of S_B, divided by B's median speed. This is the B look-ahead.
- **laA:** the same measure on A over [i−12, i]. This penalises exiting inside A's frozen tail.
- **revB:** 1 if, for any k in 2..12, the cosine between B's mean flow vectors over [j+k−3, j+k] and [j+k, j+k+3] is below −0.3 while both speeds are above 0.5× the median.

**Feasibility gate:** max over k in the crossfade of d(A[i+k], B[j+ρk]) ≤ 3.0. Above that the crossfade is a morph (lesson 5 in the history report), and the candidate is dropped.

## 4. Search ranges per seam type
| Seam type | i (exit on A) | j (entry on B) | ρ | L | Note |
|---|---|---|---|---|---|
| Direct continuation (B[0] = graded A[a]) | [a−4, min(N_A−1, a+40)] | 0..24 | {1, 1.25, 1.5, 2} | {0, 6, 8, 12, 16} | needs i+L/2 ≤ N_A−1 and j−ρL/2 ≥ 0. Without G1 the overlap is 0-7 frames, so L ≤ 2·(N−1−a). If no L ≥ 6 is feasible, fall back to the existing detail handoff `_handed` (render.py:429) on a straight cut, with j chosen by the look-ahead |
| Restart (B starts at the original, A arbitrary) | [N_A−96, N_A−1] | 0..48 | same | {8, 12, 16} | |
| Loop / return (A ends near the original) | [N_A−48, N_A−1] | 0..24 | same | {8, 12, 16} | |

**Size and pruning.**
- About 100×49×4 = 20k (i,j,ρ) cells per seam, vectorised (measured below).
- Non-maximum suppression at ±2 frames in (i,j).
- The top K = 48 per seam are kept for the DP. Within each, L is chosen as the longest feasible length up to 16.

## 5. Joint DP with retiming (new `veo_source/timeline.py`)
In continuation and loop mode the clip order is fixed (generation order), so the DP runs along the chain.

**Retime curve (folds in pace_map and stall_map).** Each source frame advances the output at rate r_f = clip((S*/max(S_f, ε))^0.5, 0.8, 2.0), box-smoothed over 9 frames.
- S* is the median speed of the moving frames across all clips.
- Prefix sums give the output length of any segment: ℓ_c(e,x) = Σ_{f=e..x} 1/r_f.
- Inside a transition the rate is fixed: 1 on A, ρ on B. After it, B's rate eases from ρ to r_f over 12 frames with a cosine.
- Stall compression inside segments is just r_f > 1. There is no ±12-frame seam guard any more (render.py:659, :688), because transitions are already chosen outside valleys. Only the L transition frames are protected.

**DP formulation.**
- State: (seam s, candidate c ∈ K_s, output frames T).
- Moving from candidate c' at seam s−1 to candidate c at seam s requires the segment on clip s, from e' = j' + ρ'L'/2 + 12 to x = i − L/2, to be at least 48 frames. The segment adds ℓ_s(e', x) frames and cost Σ seg_defect_s(e', x). That defect cost comes from prefix sums over the clip of within-clip stall, burst and reversal flags (the same detectors as laB and revB, applied mid-clip).
- Terminal state: choose α ∈ [0.97, 1.03] so that α·T = target exactly; add a penalty of 5·|log α|. Any shortfall goes to generation as "need more material". Nothing is stretched silently.

**Size and determinism.** At most 12 seams × 48 × 48 pairs, vectorised over T ≤ 2300 one-frame buckets, so about 64M adds in numpy, under 1 s. Ties break lexicographically on (rounded cost to 1e-6, i, j, ρ, L), so the same inputs give the same plan.

**Output plan, stored in output_info:**
- per output frame: (clip, t_src) or (clipA, tA, clipB, tB, α)
- per seam: (i, j, ρ, L, J, rendered score)

## 6. Transition rendering (replaces `_bridge_frame`/`_handed`/`between` at seams)
For k = 0..L−1:
- Frames: a = A[i − L/2 + k], graded and detail-adjusted; b = B at j + ρ(k − L/2). A fractional position uses `nudge` from the nearer frame (render.py:555).
- α_k = smoothstep((k+0.5)/L).
- Flows F_ab and F_ba come from DIS-MEDIUM on half-resolution grey blurred with σ=1.5; the flow itself is blurred with σ=4 (the `carry` recipe, render.py:542-553).
- Warp both frames to the meeting point: wa = remap(a, grid + α·F_ba), wb = remap(b, grid + (1−α)·F_ab).
- **Two-band blend:** low band = Gaussian σ=6 at 720p, blended with α. High band = (1−α)·H_a + α·H_b, then multiplied by g = clip(√(((1−α)E_a + αE_b) / E_blend), 1, 1.6), where E is the local high-band energy (σ=16 window).

Prototype: `m3b.py:blend2`. The residual is small by construction (C ≤ 3), so the warps are small and the motion keeps going on both sides.

## 7. Scoring the rendered result (new `veo_source/seam_metrics.py`, also used as the final verify)
For each seam, the top M = 4 DP candidates are re-ranked as follows.
1. Render the window [x−24, e+36] at 360x640, about 70 frames in memory.
2. Compute the metrics:
   - jump: max step of mean-abs grey at 90x160, divided by the natural median
   - slow: min of the 5-frame mean flow p90, divided by the natural median
   - burst
   - reversal: cosine of the mean flow vector, 3 frames before vs 3 after, gated on speed
   - sharp: min face Laplacian over 16 frames after, divided by the median over 16 before
   - face_id on the middle frame
3. Normalise each metric by that video's natural distribution, measured with the same code at 20 random in-clip positions. Calibration measured on 32 in-clip positions: jump p50 2.00, p95 3.35; slow p05 0.51; burst p95 3.37; sharp p05 0.95. My acceleration proxy was too noisy (p95 10) and is left out.
4. Seam score = max over metrics of value/threshold. A seam passes at ≤ 1.
5. Rerun the DP with the rendered scores in place of J for the rendered candidates. Two passes are enough.

The final verify uses the same function on the encoded file at the exact mapped positions; the plan knows the output index of every seam.

## 8. AGY: veto only
After planning, AGY gets for each seam a 12-frame full-resolution strip of the rendered transition plus the face crop. The question is "melting, ghost face/hand/product? yes/no + frame".
- A yes removes that candidate and the DP reruns.
- AGY never ranks options and never sets cuts. This matches the 100% "option 1" history.
- Answers are cached by a candidate hash, so re-assembly stays deterministic. Without AGY the plan is the same apart from vetoes.

## 9. Files
**New:**
- `veo_source/motion_features.py` (~220 lines)
- `veo_source/transitions.py`: candidates, J, gate, two-band renderer (~350)
- `veo_source/timeline.py`: retime curve, DP, output plan (~280)
- `veo_source/seam_metrics.py`: unified metrics, natural calibration, verify (~180)

**Changed:**
- `render.py`: `_frames` (436-485) becomes a timeline-driven frame source. Kept: `_grade` (30-46), detail_levels and adjust_detail (347-393), Interpolator (517-575), encoder and COLOR_ARGS.
- `veo_worker.assemble_job` (911-1075): one branch for continuation, loop and restart: parts → timeline.plan → render → verify. The smart, agent_cuts and tune_seams branches go.
- `continuation.analyze` (626, 659): G1 anchor window and cost.
- VeoJobsTab.tsx:80: remove the smart_seams checkbox.

**Deleted:**
- render.py: `_scan`, `_agent_views`, `_SeamMotion`, `tune_seams` (104-327); `_handoff` and `_bridge_frame` (399-427); pace_map, stall_map, even_pace (602-795), whose ideas move into timeline.
- seams.py: the whole module.
- pool.py: transitions, plan, _jump_table (63-186); keep `duplicates`.
- seam_agent.ask (ranking); replaced by a veto prompt.
- quality.check_source as an acceptance gate.

## expected_effect
Mapped against the baseline failure counts (jobs 37-45, 25 seams: jump 10, sharpness 10, stall 7, freeze 5, reversal 4; 14 of 25 visibly bad). All numbers are from my offline runs on raw (ungraded) jobs 41-45 clips at 360x640, in `m3_out.txt` and `m3b_out.txt`.

**Stall and freeze (12 flags): largest gain.** The search moves the exit before A's frozen tail and the entry past B's slow start (j = 2-6, sometimes i 20-40 frames earlier, e.g. 44/05 i=164 instead of 168, 44/04 i=144-145). Retiming is planned rather than guarded, so the seam valley is no longer protected (the ±12 guard goes).

Lowest 5-frame speed through the seam, against a natural 5th percentile of 0.51:

| Seam | Current 12-frame bridge | Searched cut + moving crossfade |
|---|---|---|
| 44/05 → 41/01 (Omni→Omni, emulates loop mode) | 0.34 | 0.74-0.78 |
| 42/03 → 41/01 (Omni→Omni) | 0.40 | 0.75 |
| 43/02 → 43/03 | 0.68 | 0.57 |
| 43/05 → 43/01 | 0.39 | 0.45-0.53 |
| direct 44/01 → 44/03 | 0.22 | 0.60-0.69 |
| direct 44/06 → 44/07 | 0.19 | 0.50 |

I expect most of the 12 stall and freeze flags on loop and return seams to go. On direct seams this only happens with G1, because with keep 185-192 there is no overlap.

**Jump (10 flags).** Largest step over the window, against a natural median of 2.0 and 95th percentile of 3.35:
- Loop and return seams with the two-band crossfade: 1.43-2.21 at L=12, against 7-9 for any straight cut on the ungraded clips.
- Direct seams with overlap: 1.95-2.33, against 3.46-4.02 for the current straight cut A[anchor]→B[1].

The direct-seam texture floor (about 3x, critique fact 2) is handed over across 12 moving frames instead of a single still warped over 18 frames. This only works with G1: overlap agreement within noise for 8 frames or more held in 3 of 4 real pairs (44/01→44/02 for 28 frames, 44/01→44/03 for 8 frames on the ρ=1 diagonal, 44/06→44/07 at 1.2-1.8 units). It failed on 43/01→43/02, where A was moving at 1.2-2.4x and the paths split within 3 frames. So G1's anchor cost must prefer a moderate speed.

**Reversal (4 flags).** The 12-frame look-ahead in B and the velocity term address it directly: no current scorer looks past +3 (SEAM_HORIZON). It is not proven offline, because too few seams have reversals and overlap.

**Bookkeeping and instability.** One metric is used end to end, nothing is divided by the bridge, and one deterministic DP replaces three algorithms, the UI switch and the AGY ranker. That removes the "not stable" sources listed in render-seam-path §9.

**Sharpness pop (10 flags): partial.** With L=12, a Lite↔Omni pop is spread over 0.5 s, but blending two different renders still lowers face sharpness:
- 0.79-0.91 on loop and return or overlap seams, against 0.82-0.97 for the current bridge
- 0.60 on chain→restart seams with different textures: ghosting

This is not solved by the search. The real fix is one model per video (loop mode is all Omni).

**Morph on Lite restarts.** For 65 chain-clip→start-clip pairs:
- The current cut (closest frame, enter B at 0) has median windowed cost 14.7. That is the visible 0.5 s morph.
- A free entry into B (median j = 26, about 1 s in) brings the median down to 4.9.
- Only 20 of 65 pairs reach 2.5 or below.

The planner would therefore usually declare these seams infeasible and ask for a return or closing clip instead of morphing.

**Return→start pairs** are already at the pose floor: median cost 1.87 at the current cut, 57 of 65 at 2.5 or below, and the search changes pose very little. The gain there is entirely the valley and the renderer.

**Overall estimate:** visibly bad seams go from about 14 of 25 to about 4-6 of 25. The remainder are mostly sharpness ghosting on mixed-model or chain→restart seams. That is an extrapolation from 11 rendered pairs, not a measurement.

## offline_validation
**Already done**, no credits, repo untouched. Scripts and outputs are in `/tmp/claude-1000/s/281335608347/scratchpad/design/transition-search/`:
- `features.py`: Holistic, flow and sharpness per clip. All 26 clips of jobs 41-45 are in `feat/`.
- `anchors.py`: where each `.end.png` sits in its clip. 44/01 is anchored at frame 140 and 44/06 at 133, so 51-58 overlap frames exist. These are the only natural G1-like cases.
- `m1_overlap.py`: does A's continuation agree with B on direct seams.
- `m2_restart.py` and `m2.json`: joint (i, j, ρ) search on 65 return→start and 65 chain→start pairs.
- `m3_render.py`, `m3_nat.py`, `m3b.py`, with `m3_out.txt` and `m3b_out.txt`: rendered comparisons of the current 12-frame bridge, a straight cut, the searched cut, and the moving and two-band crossfades, plus natural calibration on 32 in-clip positions.
- `strips/`: visual strips. 45/06→42/01 shows the scale mismatch that per-frame normalisation hid.

**Full validation once built**, still no credits:
1. Re-assemble jobs 37-45 (25 seams) with the new planner.
2. Score them with baseline-measure's independent `measure.py`, which aligns the output to the source frames and uses natural thresholds, comparing against the stored `source.mp4`. Pass if:
   - visibly bad seams (two or more flags, or one strong) ≤ 5 of 25
   - 0 reversals while moving
   - slow_min ≥ 0.5
   - face sharpness ratio ≥ 0.8 on same-model seams
   - duration equals the target within 1 frame
   - two runs give a byte-identical plan JSON
3. Emulated-seam benchmark from the same-image clips, rendered and scored with seam_metrics and measure.py:
   - 65 loop/return pairs, including 5 Omni→Omni with 41/01 as B to emulate loop mode
   - 65 Lite-restart pairs, to confirm the infeasibility gate
   - 3 direct overlap pairs
4. Ablations: window ±4 vs ±2; with and without the look-ahead; L in {8, 12, 16}; one-band vs two-band; P_abs vs P_shape.
5. Eye check at 1x of old vs new, side by side, for jobs 42-45.

**Cannot be proven offline:**
- G1's success rate (overlap agreeing for 8 frames or more). Only 4 natural pairs exist and 3 agree. About 8-10 new Lite chain clips with early anchors would settle it.
- Real loop-mode seams (Omni start = end = original). No loop job exists; the Omni→Omni pairs are only a proxy.
- The perceptual threshold for crossfade ghosting (sharpness 0.6-0.9).
- Whether 2-output chain steps (G2) are worth their cost.
- All my numbers are on ungraded raw clips. The real grade and move ramps will lower the straight-cut jumps, and they are also needed to compute P_abs correctly.

## credit_cost
Building and validating the planner on existing clips: 0 credits, since re-assembly is free.

Optional experiments:
- G1 overlap anchors: about 8-10 new Lite chain clips, the cheapest model.
- One real loop-mode job of about 30 s: about 4 Omni clips × 24 = about 96 credits.
- G2, if tried: double the Lite outputs on chain steps.

In production, G1 adds about 10-20% more Lite clip time, because about 0.7-1.7 s of each clip becomes crossfade overlap rather than unique content. Lite restarts that the planner gates as infeasible become Omni return or closing clips, about 24 credits each. Loop mode already pays that.

## risks
1. **Ghosting from crossfading two renders.** Face sharpness falls to 0.60 on chain→restart seams with different textures, and to 0.79-0.91 elsewhere. The high-band energy compensation only partly helps. Mitigation: prefer same-model seams, gate on rendered sharpness, possibly ramp per band (high band switching over the middle 4 frames). Unverified.
2. **Landmark noise.** Between renders it is 0.02-0.04 shoulder widths, and hand landmarks flicker. Hence the 0.04 floor, visibility masks and smoothing. Holistic is slow on a loaded CPU: about 60 s per clip per process at load 28. That is fine while hidden behind generation, but re-assembling an old job without cached features costs about 1 min per clip (4 in parallel, 4 GB cap each).
3. **Pose normalisation.** Per-frame shoulder normalisation hides body translation and scale (seen on 45/06→42/01). P_abs must be computed after applying the p[3] move ramps, or chain→restart matches will look better than they are.
4. **DP cost on material.** Entering B late (j up to 48) and exiting A early uses up material, so a job can come out short. The planner must report a shortfall to generation instead of stretching beyond 3%. This couples assembly and generation, which the current code does not do.
5. **G1 is a bet.** A's continuation and B agree only while both move slowly and in the same way (3 of 4 pairs). In 43/01→43/02, with A moving fast, they split within 3 frames. The anchor cost must target moderate speed, and the overlap may then be "slow", which brings back part of the valley. The search then trades that against j and ρ.
6. **Proxy metrics.** Flow speed reads texture shimmer as motion. Mean-abs jump is sensitive to colour and position offsets that grading removes. None of this is a perception test.
7. **Determinism.** Holistic results can change with mediapipe or OpenCV versions. Features are cached under FEATURE_VERSION, and the cache is invalidated on a library upgrade.
8. **Scope.** This replaces about 1,500 lines that several earlier fixes were stacked on (handoff, stall guard, pacing). Regressions in odd cases (agent_cuts jobs, pool mode, old jobs without prepared anchors) need the benchmark harness first.

## effort
About 1,100-1,300 new lines in 4 modules: motion_features, transitions, timeline and seam_metrics. About 1,500 lines deleted or replaced across render.py (tune_seams, handoff, pace and stall), seams.py, the pool.py plan and assemble_job branches. About 60 lines change in continuation.analyze (G1) and about 10 in the UI.

Rough schedule, about 6-8 days in total:
- 1 day: benchmark harness (reuse baseline `measure.py` plus the m2/m3 scripts)
- 2 days: features and candidate search
- 1.5 days: DP and retime timeline
- 1.5 days: renderer, rendered scoring and verify
- 1 day: wiring and deletions
- 1-2 days: tuning the weights on the 25 + 133 benchmark seams and the eye check

The G1 credit experiment runs in parallel.