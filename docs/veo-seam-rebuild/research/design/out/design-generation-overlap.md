## title
Turning-point anchoring, K=2 continuation outputs, and a texture handover at every seam (generation-first; the "overlap window" idea was tested and does not hold)

## summary
I tested the overlap idea on the clips we already have, and it does not hold. Job 44 has an anchor 51 frames before A's end and two B outputs from that same anchor. B does not follow A's motion even for a few frames. Measured in A's own per-frame pose steps, the gap between A[anchor+t] and B[t] is 1.6-1.9 at t=0, 5.1-6.6 at t=8 and 9-11 at t=16. The best switch point is at i=j=3, so there is no window in which both clips move together. Across 17 real direct seams, the direction B starts moving in has no relation to the direction A was moving (median cosine about 0.0). Natural turning points inside Veo clips have the same direction statistics (101 found, median cosine -0.01, 50% negative), while at random moving frames the median is 0.51 and only 15% are negative. So a seam looks natural when A is at a turning point, and the cut moment should be chosen there. Today's anchors are at 0.64-1.48x speed in 13 of 17 seams; 8 of those 13 carry motion flags, against 0 of 2 seams anchored at rest. The design has four parts: (1) put the anchor at A's latest natural turning point in its last 4 s (27/31 clips have one; median keep 171 instead of about 189); (2) generate K=2 Lite outputs per turn and pick B with a deterministic head score over its first 24 frames (AGY only vetoes); (3) at the one pose-continuous cut A[t]->B[1], render a texture handover: B's motion, with A's last-frame texture warped onto B and faded out over 6-12 frames, plus a seam-protected speed-up of B's slow head and no head trimming; (4) refresh identity by continuing from the Omni return's end frame instead of starting again from the original. Offline, the handover cut the seam step on 4/4 real direct seams from 1.9-2.8x to 0.69-0.96x of the neighbouring steps. Estimated cost for a 90 s source: about 140 credits all-Lite, about 230 with an Omni refresh every 3 clips, against about 78/150 today and about 290 for loop mode.

## design
## 0. What I measured (scripts and results in /tmp/claude-1000/s/281335608347/scratchpad/design/generation-overlap/)

**The overlap window does not exist with image-to-video** (`overlap.py`, `o44_01.json`)
- Test case: job 44, A = clip_01, anchor 140, so A has 51 frames after the anchor. B1 = clip_02 and B2 = clip_03, both generated from clip_01.next.png.
- A's frames were transformed exactly as `prepare_next` did; rebuilding next.png this way differs from the stored file by 0.000.
- Pose distance uses grey 180x320 frames blurred with sigma 3, in units of A's median pose step:

| t (frames after anchor) | A[a+t] vs B1[t] | A[a+t] vs B2[t] |
|---|---|---|
| 0 | 1.64 | 1.88 |
| 4 | 3.65 | 4.27 |
| 8 | 5.12 | 6.58 |
| 12 | 6.76 | 10.19 |
| 16 | 9.1 | 11.27 |
| 24 | 17.5 | 12.7 |

- For any B frame j≥6, the nearest A frame after the anchor is at least 4.1 steps away.
- Best windowed transition (±3 frames): i=j=3, cost 3.15 / 3.53. With j≥8 forced, the cost is 5.1 / 6.8.
- So B does not continue A, and there is nothing to choose inside an overlap.

**Direction across seams is random, exactly like a natural turning point** (`direction.py`, `turning.py`)
- Measure: cosine between DIS flow A[t-4→t] and B[0→4], over 17 direct seams in jobs 39 and 41-45.
- Values: median ≈ 0.0, range -0.69 to 0.51.
- Where A has frames after the anchor, A's own continuation scores 0.71 to 0.94 in 4 of 5 cases.
- Inside clips:
  - random frames: median 0.51, 15% negative
  - 101 turning points (local minimum of the 5-frame mean of p98 flow, at or below 0.6x median): median -0.01, 10th-90th percentile -0.41 to 0.47, 50% negative, valley width (frames below 0.7x) median 10 frames, interquartile range 6-19
- 12 Lite outputs from the identical input image (jobs 42-45): initial-direction pairwise cosine median 0.52, so direction is mostly set by the image. Head speed varies widely: frames to reach 0.7x range 0-20.

**Today's anchors are mostly mid-motion**
- A's speed into the anchor is 0.64-1.48x in 13 of 17 seams.
- Joined with the baseline flags: moving anchors carry JUMP/REVERSE/FREEZE/STALL in 8 of 13; rest anchors (44·2 at 0.14x, 41·1 at 0.26x) carry only SHARP.
- Example: 44·4 has A at 1.0x and cosine -0.6, and baseline flags it REVERSE.

**Turning points are available** (`rests.py`)
- 27 of 31 clips have one in frames [96, 186].
- The latest one is at median frame 171 (25th-75th percentile 165-178), against today's keep of 185-192.

**Texture handover works on direct seams, and head trimming hurts** (`handover.py`, `handover.jsonl`)
- Setup: graded A[..t] then B[1..]. For B frames 1..8, use blend(warp(A[t]→B[k]), B[k], smoothstep(k/9)).
- Seam step relative to the neighbouring median, hard cut → handover:

| Seam | Hard cut | Handover |
|---|---|---|
| 44 01→02 | 2.21 | 0.79 |
| 44 06→07 | 1.91 | 0.69 |
| 45 01→02 | 2.52 | 0.84 |
| 42 01→02 | 2.80 | 0.96 |

- High-pass and low-pass bands both drop below 1.
- Largest step in seam..+12: 1.01-1.57, and that maximum is B's own motion.
- Sharpness dips to 0.79-0.88 during the blend.
- Trimming 3 head frames: hard cut 3.2-4.4, handover 2.0-2.5. Never trim B's head at a direct seam.

**Hub seams are not near-invisible** (`hub.py`, `decomp.py`)
- Omni return end → any clip starting from the original:
  - residual 3.5-6.4 steps on full frames, 3.4-4.7 on the blurred low-pass, even though drift is 0.05
  - Omni→Lite sharpness ratio 1.56-1.72; Omni→Omni 1.06-1.13
- Direct seams: low-pass 1.7-2.2.
- Two renders of the same image (frame 0 vs frame 0): low-pass 0.9-1.2, high-pass 1.6-2.0. This is the floor for re-rendered texture.

**Omni return end frames keep identity** (`faces.py`)
- face_id against the original: Omni return last frames 0.62-0.68; Lite frame 0 started from the original 0.66-0.85; chain-clip ends 0.24-0.40.

## 1. Generation changes (where the cut moment is decided)

### 1.1 Anchor = latest natural turning point
This replaces `continuation.py:626` (18-frame window) and the cost at `:652-671`.
- Speed curve: `v(t)` = 5-frame centred mean of DIS-FAST p98 flow magnitude (180x320 grey), divided by the clip median. It is deterministic.
- A candidate t must satisfy all of:
  - t ∈ [max(96, n-96), n-6]
  - `v(t)` is the minimum over t±3
  - `v(t)` ≤ 0.6
  - approach: mean `v` over t-8..t-4 ≥ `v(t)` + 0.2, so A decelerates into t
  - at most 3 frames with `v` < 0.25 in t-12..t, so it is not a dead freeze
- The existing hard checks in `judge` still apply: face present, mouth ≤ `MOUTH_CLOSED`, drift, `peak_drift`/morph up to t, face floor.
- Rank by `(n-1-t)/24 + 2·v(t) + face term (FACE_STEP)`, lowest first. Ties go to the later t.
- keep = t+1. A's frames after t stay on disk. If every B candidate fails (§1.3), the next earlier turning point is a fallback anchor that needs no new A.
- Fallback when there is no turning point (4/31 clips): use today's stillest frame and mark the seam `hard`. The B selector then requires direction agreement (§1.3).

### 1.2 K outputs per continuation turn
- Change `veo_worker.py:672` from `outputs = 1 if chain` to `settings.get("chain_outputs", 2)`.
- `srcs[:outputs]` at `:822` already handles several outputs. Save them as clip_NN_k.mp4.
- Cost: Lite x2 = 10 credits per turn (seen in the logs). Up to x4 is possible.

### 1.3 Deterministic B selection; AGY is a veto only
For each candidate:
1. Run QA (`analyze` checks, then `review_clip` as a veto).
2. A defect at second s does not throw the candidate away. Its usable length becomes U = s, valid if s ≥ 4 s.
3. Compute the head features on B[0..24]:
   - f = frames until the 3-frame mean speed reaches 0.7
   - burst = maximum 3-frame mean speed in frames 0..16
   - inner = minimum cosine of flow(B[k-4→k]) against flow(B[k→k+4]) for k = 4..16 in steps of 2
   - dir = cosine of flow(A[t-4→t]) against flow(B[0→4])

Reject a candidate if an alternative exists and any of these hold:
- inner < -0.3: a reversal inside B; seen in 3 of 17 outputs, cannot be fixed at assembly
- f > 12: it needs more than 2x speed-up; 4-5 of 12 same-image outputs
- burst > 2.5

Score the remaining candidates, lowest first:

`0.15·max(0,f-6) + 0.8·max(0,burst-1.6) + max(0,-inner) + w_dir·max(0,0.2-dir) + 0.5·[no turning point in B[96..U]] + face_drop/0.03`

- `w_dir` = 0 when `v(t)` ≤ 0.45 (true turning point); 1 for `hard` seams.
- Ties go to the lower k.
- If everything is rejected, make one extra turn from A's next-earlier turning point; otherwise take the best score.
- The AGY anchor/seam rankers are removed. They chose option 1 in 100% of cases, and prompts do not set the direction.

### 1.4 Identity refresh without a hub seam
- Every `reset_every` (3) chain clips, generate an Omni Frames clip with start = the turning-point next.png and end = the original. This is the existing closing clip.
- The next Lite clip starts from `prepare_next(Omni[r])`. Here r is the earliest frame in the last 1.5 s within drift min+0.02 that is also a local speed minimum. The Omni tail at 0.15-0.35x is a natural rest.
- This removes the hub residual (3.4-4.7 steps) and restores face_id to 0.62-0.68.
- In `lite_only`: refresh with a Nano Banana regen of the anchor at a turning point (0 credits, layout ≤ `REGEN_LAYOUT_MAX` 0.06). The handover absorbs the residual.
- Loop mode stays as an option. Its seams are hub seams and use the same handover plus a 3-4 frame carry bridge.

### 1.5 Phase 2: Omni Extend probe (about 100 credits)
- The only route to a seam made while both sides are moving.
- Accept if:
  - cosine across the junction ≥ 0.4 (natural moving frames 0.51)
  - no slow start (f ≤ 3)
  - face holds over 3 Extends
- If it passes, Extend chains replace the clip-to-clip seams inside a segment, and turning-point anchoring is used only at segment boundaries.

## 2. The transition: how it is chosen and rendered

Because B[0] = `prepare_next(A[t])`, exactly one pose-continuous cut exists: A[..t] → B[1..]. No (m, n) search is done.
- No tail trim, no head trim, no bridge at chain seams. `_join_for` (`veo_worker.py:252-260`) returns 0.
- A' = graded A; its ramp already ends at next.png (`_ramps`). B' = B with the start ramp applied.

**Handover length L ∈ {6, 8, 10, 12}**
- Take the largest L with Σ_{k=1..L} sB(k) ≤ 5 normal steps, so the warp stays reliable.
- Reduce L while the flow round-trip error in the face, hands or product region is above 1.5 px median.

**Render, for B frames k = 1..L**
- `F_k = VPblend(warp(A'[t]→B'[k]), B'[k], w_k = smoothstep(k/(L+1)))`.
- `warp` = backward DIS-MEDIUM flow (B'[k]→A'[t]) at 360x640. This is the existing `carry` / `_handed` (`render.py:429-433`, `:542`).
- VPblend: blend the low-pass linearly. Blend the high-pass as (w_a·hp_A + w_b·hp_B)/sqrt(w_a²+w_b²), which removes the measured 12-21% sharpness dip.
- The visible motion is always B's. Only A's texture fades out.

**Head retime inside the seam zone**
- Target speed u(k) = min(1, v_A(t-k)), which mirrors A's deceleration into a symmetric turning point.
- Playback rate r(k) = clip(u(k)/sB(k), 1, 2). Only speed up, by at most 8 frames in total.
- Sample with nearest frame plus `nudge`.
- `pace_map` (`render.py:602-624`) and `stall_map` (`:662-696`) get a protect window [seam-12, seam+24] and act only outside it.

**Accept test on the rendered window, using the same metric as the final verify**
- largest step in [seam-2, seam+16] ≤ 1.6x pooled median (natural `jump_whole` p95 is 2.20)
- valley width (frames below 0.7x within ±18) ≤ 14
- sharpness minimum ≥ 0.9
- no inner reversal

If L=6 still fails: hard cut plus a 2-frame carry bridge, and the seam is logged.

Determinism: every choice is a pure function of decoded frames. DIS on CPU; `cv2.setNumThreads(1)` in the seam code; ties broken by index.

## 3. Data and structures
- Clip record: `candidates:[{file,k,qa,head:{f,burst,inner,dir},usable_frames}]`, `chosen`, `anchor:{t,v,approach,kind:"turning"|"fallback"}`.
- `output_info.seams[]`: `{at_out (post-retime), A, t, B, L, head_rate[], metrics{step_max, valley, sharp_min, inner}}`.

## 4. Files
- `veo_source/continuation.py`
  - add `speed_curve()` and `turning_points()`
  - `analyze`: window `:626-637`, cost `:652-671`, options `:666-671`; drop the `ask_anchor` ranking at `:707-722`, keep the face/mouth/drift `judge`
- `veo_worker.py`
  - `:672` outputs; `:818-840` store candidates
  - `review_clips` (`:462-598`): loop over candidates, call `choose_candidate`
  - replace `_cut_for_restart` (`:386-404`) and the restart path (`:765-769`) with the §1.4 refresh
  - `_join_for` → 0 for chain seams
  - `assemble_job` `:998-1017`: drop `tune_seams` / `seams.plan` / agent branches for chain seams
- New `veo_source/handover.py` (about 250 lines): `head_stats`, `choose_candidate`, `render_seam` (VPblend + retime), `seam_metrics`.
- `veo_source/render.py`
  - `_frames` (`:436-485`): call `render_seam` at chain seams; remove the `HANDOFF_GATE` check (`:411`) for them
  - `HANDOFF_FRAMES` 18 → adaptive L
  - add `protect` to `pace_map`
- No longer used for continuation: `render.tune_seams` and `_SeamMotion` (`:178-327`), `seams.plan` / `retry_output`, `seam_agent.ask`, `ask_anchor` ranking.

## expected_effect
Baseline in jobs 37-45: 14 of 25 seams visibly bad. Failures: jump 10, sharpness pop 10, stall 7, freeze 5, reversal 4.

**Jump (10)**
- On direct Lite→Lite seams the jump is mostly re-rendered texture: 2.2-2.8x a normal step.
- The handover measured 0.69-0.96x on 4 of 4 real seams, with every step up to +12 at or below 1.57x.
- The remaining jumps are bursts inside B: 6 of 17 outputs have burst > 2. The selector removes the worst (above 2.5) and penalises the rest; the seam-zone retime evens out the milder ones.
- Expected: 2-3 of 25.

**Reversal (4)**
- At a true turning point, the direction change B introduces matches what happens naturally at turning points: cosine median -0.01 both at the seams and at the 101 natural points.
- Reversals become bad only when A is moving. Today that is 13 of 17 anchors (0.64-1.48x); 8 of those 13 are flagged, against 0 of 2 rest anchors.
- Reversals inside B (3 of 17 outputs, about 18%) fall to about 3% with K=2.
- Expected: 0-1.

**Stall and freeze (12)**
- Today the valley is A's end-of-clip wind-down (last-12 speed 0.47-1.23x) plus B's slow start.
- The turning-point anchor replaces the wind-down with a natural deceleration, and A's frames after t are dropped.
- B heads with f > 12 are 4-5 of 12 single outputs, about 11-16% when choosing from 2.
- The seam-protected retime (up to 2x, at most 8 frames) brings B's head close to A's mirrored approach. The valley should then sit in the natural range (median 10 frames, 75th percentile 19) on at least 80% of seams.
- Expected: 2-3 combined.

**Sharpness pop (10)**
- The handover spreads the detail change over 6-12 frames. The variance-preserving blend avoids the measured 0.79-0.88 dip.
- Continuing from the Omni end frame removes the hub residual (3.4-4.7 steps).
- Lite and Omni still differ by about 2x per clip, so Lite→Omni seams become a 0.25-0.5 s fade rather than disappearing.
- Expected: 3-4.

**Overall forecast:** 4-6 of 25 visibly bad, against 14. The largest uncertainty is whether the head-gate pass rates generalise; they come from only 17+12 samples.

**Stability:** every cut is a deterministic function of the frames. There is one cut per seam, so no trade-offs from ties, no division by the bridge, no AGY ranking and no global pace pass rewriting the seams.

## offline_validation
Free, on existing clips:
1. **Rerun the falsification and support scripts:** `overlap.py`, `direction.py`, `turning.py`, `rests.py`, `hub.py`, `decomp.py`, `handover.py`, `heads_same.py`, `faces.py`. Each is wrapped in the 6 GB `systemd-run` scope. Run them twice to confirm the output is identical.
2. **Build the assembly half first** (handover with VPblend and adaptive L, seam-protected retime, no head trim, gate removed for chain seams) and re-assemble jobs 37-45.
   - Measure with `baseline/measure.py`, `aggregate.py` and `extra.py`.
   - Expect `jump_whole` and sharpness flags at direct seams to drop sharply and the B-head playback rate to be about 1.0.
   - Also check ghosting: face-crop sharpness and `face_id` at seam+4..+8.
   - Eye-check at 1x speed.
   - This part does not depend on new generations.
3. **Run `choose_candidate` on job 44's two natural pairs.**
   - 01→{02, 03}: 02 has the better head (f=2, burst 1.22, dir 0.41) but QA rejected it for a morph at 3.5 s. This tests the usable-length rule (U = 3.3 s).
   - 03→{04, 05}.
   - Also run it on the 12 same-image Lite outputs to confirm the rejection rates: f > 12 in 4-5 of 12; inner < -0.3 in 1 of 12.
4. **Run the turning-point detector on every clip in jobs 27-45.** Report coverage (27/31 so far), frames lost (median 18-20 per clip) and determinism.
5. **Replay the anchor choice:** for each past A, list where the new rule would have anchored. Confirm it avoids the moving anchors behind 44·4, 45·1, 45·3 and 39·2.

Cannot be shown offline:
- that B generated from a turning-point frame has the same head distribution as today's B (it is only image-dependent, so it should, but this is unproven)
- the real K=2 pass rates
- the Omni-end-frame refresh in practice
- Omni Extend
- perceptual acceptance

These need one credit-costing A/B job: the same image as jobs 41-45, a 30 s target, Lite K=2. That is about 50-70 credits, plus about 100 credits for the Extend probe if wanted.

## credit_cost
Prices from the logs: Lite 5 credits per output (the x2 turn logged as "10 tín dụng/lượt"); Omni 24 per output at x1. The Omni x2 price is not in the logs, and the memory note's "24 per clip with 2 outputs" is not verified.
- **Today, continuation `lite_only` x1:** about 11.5 kept clips per 90 s × 1.35 turns per kept clip × 5 ≈ 78 credits. The 1.35 comes from jobs 42-45: 23 turns for 17 kept clips.
- **Today with Omni returns every 3 clips:** about 150.
- **Proposed, Lite K=2, `lite_only` (regen refresh):** turning-point keeps lose about 18-20 frames per clip, so about 12.7 clips × about 1.1 turns × 10 ≈ 140. That is about +60 credits, or +80%.
- **Proposed with an Omni refresh every 3 clips (x1):** about 8.5 × 11 + 4.2 × 24 × 1.35 ≈ 230.
- **K=4 Lite:** about 12.7 × 1.03 × 20 ≈ 260. This raises the chance of a clean head from about 0.5 to about 0.75-0.8.
- **Loop mode, all Omni:** about 290 by the memory note, and up to about 580 if x2 costs 48.
- **One-off:** the validation job (about 50-70) and the Extend probe (about 100).

Expected payoff: about 14 visibly bad seams out of 25 down to about 4-6, for about 1.8x the credits of all-Lite today. That is still about half the cost of loop mode, and the original pose does not come back every 8 s.

## risks
- **No turning point:** 4 of 31 clips have none in the last 4 s. Those fall back to `hard` seams that need direction agreement. With K=2 the chance of agreement is only moderate, because outputs from the same image share a direction (pairwise cosine median 0.52).
- **More clips:** shorter keeps mean +11-13% clips and more generation time.
- **Small samples:** the head-gate thresholds come from 17 seams and 12 same-image outputs. Pass rates could be lower. If so, consider K=4 or a soft gate.
- **Warp artefacts:** they can appear when B moves fast in its first frames, especially on hands and the product label. The displacement cap and the round-trip-error check reduce this. The production `carry` (blurred grey, flow blurred at σ=6) differs from the DIS warp I tested, so it must be measured again.
- **Mixed models:** Lite and Omni still differ in detail by about 2x per clip. The handover turns this into a fade, not a match.
- **Identity refresh:** Omni end frames score face_id 0.62-0.68, slightly below the best fresh Lite starts (up to 0.85). The regen refresh in `lite_only` is unproven at turning points; regen seams were the worst group before, but those were at moving anchors with 6-frame morphs.
- **Flow handling:** x2 outputs make downloading and storing candidates more complex in `flow.py` and the worker. The path exists for other modes.
- **Hidden variable:** B's head might depend on how much motion blur or speed the anchor frame contains. I cannot test this without credits.
- **Extend:** it might be unavailable for this account or model, or behave differently than documented.

## effort
About 700-900 changed lines across 5 files:
- `continuation.py`: about 150
- `veo_worker.py`: about 250
- new `handover.py`: about 250
- `render.py`: about 100
- `seams.py` / `seam_agent.py`: removals

Time:
- About 1.5 days for the assembly half (handover, retime, protect windows), validated free on jobs 37-45.
- About 1.5 days for the generation half (turning-point anchor, K candidates, selector, refresh).
- About 1 day for tests and the benchmark harness.
- Then one credit-costing validation job (about 50-70 credits), plus an optional Extend probe (about 100 credits, about 1 hour of manual Flow work).

Total: about 4-5 days.