# Fact-check of the Veo seam-pipeline reports

I checked the claims against the code and against a copy of the DB at `/tmp/claude-1000/s/281335608347/scratchpad/critic.db`. Nothing in the repo was changed.

## 1. Spot-check of the 8 most load-bearing claims

| # | Claim | Verdict |
|---|---|---|
| 1 | The tune_seams score divides both the pixel step and the cross-seam flow by bridge+1 (`veo_source/render.py:227`, `:233`) | **CONFIRMED.** The DB shows the arithmetic exactly. Every "+3 frames" fix has after = before/4: job 41 went 3.79→0.95 and 4.39→1.10, job 43 went 4.93→1.23, and job 42 went 2.01→0.51 (with m=1). These "fixes" are bookkeeping, not something measured. |
| 2 | The bridge set is only `{join}` when join is 6 or 12 (`render.py:278`) | **CONFIRMED.** `range(max(join,3),7)` is empty when join ≥ 7, and for join=6 the set is just {6}. |
| 3 | The search gate is motion>2 or ratio>2 (`render.py:276`). Options are de-duplicated on (m,n) only (`render.py:297`) | **CONFIRMED.** |
| 4 | Every stored job ran tune_seams, and the re-assemble UI silently switches to `plan` | **CONFIRMED.** `smart_seams` is None for jobs 37–45. `jobs.create` only stores the key when it is True (`veo_source/jobs.py:89-90`). `VeoJobsTab.tsx:80` uses `smart_seams !== false`. `assemble_job` branches at `veo_worker.py:930`, `:946` and `:1016`. |
| 5 | The anchor is A[keep-1], with keep = n−win+1+j. Candidates are the last 18 frames | **CONFIRMED** (`veo_source/continuation.py:626`, `:675`, `:726`). Missing from the reports: the cost at `continuation.py:659` adds wrist/nose speed and the mean pixel step over j-3..j, so it **picks the stillest frame** among the last 18. A's slowing tail is selected on purpose. Veo then starts B from a still image, and the two slow stretches together make the measured 0.5–1 s motion valley at every seam. |
| 6 | `pace_map` has no seam guard. `stall_map` guards ±12 frames | **CONFIRMED** (`render.py:602-624` has no `protect` argument; the guard is at `render.py:688`). The protected positions are the pre-pace `seams_at`, which is correct, because stall_map runs on the pre-pace timeline. |
| 7 | The handoff only runs when min(rest,gap) > 3·step+1, and never when join ≥ 12 | **CONFIRMED** (`render.py:411`, `:469`). In the DB only job 44 has `handoff: 1`. |
| 8 | In `plan`, `spare` is reduced by the maximum cost over all valid options, not by the chosen one | **CONFIRMED** (`veo_source/seams.py:256`, `:266`). `plan` also shrinks the target to ceil(target/1.06) for continuation, and it moves B's head by the *maximum* pending cut_head before scoring the next seam. Both make the result depend on seam order. |

**Further corrections**

- **render-seam-path, "B gives 1 of 6 `typical` samples":** there are 4 samples in total, 3 from A and 1 from B. With window 13, B's frames run from head to head+12 (`render.py:111`). The B centres at head+10 and head+12 need frames up to head+13 and head+15, so they are skipped (`render.py:194-197`).
- **render-seam-path, "`seams_at` wrong by up to 78 frames (job 43)":** 78 is job 43's total `cut_frames`, so it is only an upper bound. The largest offset baseline-measure actually measured is 39 frames (job 39).
- **history-and-docs:** the remapping of `seams_at` through pacing is at `render.py:747`, not `:766`.

## 2. Contradictions between reports, resolved from the code

- **Is the 6-frame regen bridge in the output?** (baseline-measure doubts it.) It is rendered. The stored `seams_at` equals the frames before the seam plus join/2 (`render.py:817`). Job 39 seam 1 is 193 = 190+3. Job 38 seam 2 is 395 = 389+12/2. The aligner most likely matched those interpolated frames to nearby real frames, and `nudge` warps in pacing could hide them further.
- **Stored ratios (≈0.4–2.3) vs reconstructed ones (≈4–5).** For seams with join>0, the stored `before` value has already been divided by join+1. Undoing that:
  - restart seams: 0.38×13 = 4.9 (job 43), 0.46×13 = 6.0 (job 42), 1.8×13 ≈ 23 (job 38)
  - regen seams in job 39: 2.0, 3.9 and 2.9
  - Only direct seams are undivided: 42/02 2.01, 44/03 2.24, 44/07 2.27.
- **AGY picks option 1 in 11/11 or 10/10 cases?** The stored DB rows show 9 of 9 (job 39: 3, job 41: 3, job 42: 2, job 43: 1). The higher counts probably include logs from re-assemblies. Either way it is 100%.
- **Job 44 seams at 2.24/2.27 left alone even though the gate is >2.0.** Job 44 was assembled before the threshold was lowered to 2.0; the comment at `render.py:49` cites it as the reason. Job 42/02 (2.01) was searched.
- **"Pool's choice is undone by seams.plan."** Only when `smart_seams` is set; otherwise `choose` returns the parts unchanged (`veo_worker.py:930-933`).
- **"40% of frames are synthetic" vs "alignment match ≥ 0.999".** These are compatible. A nudge frame is the nearer real frame warped by at most 0.5 of a frame (`render.py:768-779`).
- **Job 45.** Stall cutting was off (`cut_stalls=not agent_cuts`, `veo_worker.py:1036`), but `pace_map` still ran: max_shift 6.08 and 304 nudge frames.

## 3. Open questions for a rebuild, with answers from the code

1. **Where does B's first frame come from?**
   - Direct seam: `next.png` = `prepare_next(A[keep-1])`. It removes the watermark, applies `body_transform` toward the original, then `color_transfer` (`continuation.py:181-196`).
   - Optionally a Nano Banana regen (`.regen.png`). That marks the clip as regen, so join=6 (`veo_worker.py:252-260`).
   - Restart: the original image (`veo_worker.py:742`, `:769`).
   - Closing clip: start = `next.png`, end = original (`veo_worker.py:774`).
   - At assembly, `_ramps` recomputes the same transform from the same anchor (`veo_worker.py:883-895`) and applies it fully at A's last kept frame. Graded A_last therefore equals `next.png`, as long as B is marked `prepared`.
   - **Gap:** when m>0, the ramp is re-normalised and the anchor's transform is applied to A[keep-1-m], a frame it was not computed for.
2. **How much slack is there per seam?** Generation stops once `_covered` reaches the target, counting keep plus join, or −1 for a direct seam (`veo_worker.py:119-123`). So the total excess is less than one clip. From the DB, with the 30 s target reduced to 680 frames by the 1.06 stretch:
   - job 39: 774 frames → spare 94, about 31 per seam
   - job 43: 773 → 93
   - job 44: 744 → 64, about 16 per seam
   - `tune_seams` has no budget at all. The shortfall is absorbed by the stretch (up to 1.06) and by stall cutting.
   - On direct seams the slack is mostly unusable on A's side: every frame trimmed from A's tail opens a pose gap, because B starts at A[keep-1].
3. **Can re-timing shift seams?** It does, without control:
   - The seam's *content* is fixed, but `pace_map` shifts source time by up to ±8 frames around it, and stall cuts before it move its output position.
   - Measured: B's head plays at 1.2× the median rate, reaching 2.2×.
   - A rebuild can use this deliberately (speed up B's slow start inside a seam-aware pace map) instead of leaving it uncontrolled.
4. **Can A's cut change after B exists?** No. Both advisors return None once a later clip exists (`veo_worker.py:325`, `:441`).
5. **Is there ever more than one B to choose from?** No: `outputs = 1 if chain` (`veo_worker.py:672`). Asking Flow for 2 outputs per anchor (other modes already default to 2) is the only way to turn "which moment to cut" into a choice made after the fact for direct seams. It costs credits.
6. **How far can B's head be trimmed?** n ≤ 8 in `tune_seams` and ≤ 24 in `plan`. Measured slow starts last 6–11 frames at 0.25–0.8×. Trimming n opens a gap of n of B's own steps (for example n=7 at 0.5× ≈ 3.5 normal steps), so a bridge is needed anyway. Head trim and bridge length have to be chosen together, on the rendered result.
7. **The core trade-off the code never measures.** Picking a still anchor (current cost) avoids reversals but guarantees the stall-then-burst at each seam. Picking a moving anchor risks a reversal 3–8 frames into B (job 37). There is no job that tested a mid-motion anchor. This needs a credit-costing experiment, or a choice among two B outputs.
8. **Still unknown and not answerable from code:**
   - Whether loop mode (Omni, start = end = original) passes the baseline metrics: no loop job exists in the DB.
   - The perceptual threshold for the detail pop when Lite and Omni clips meet.
   - Whether `seams.plan`'s preview, which renders only 5 lead frames (`seams.py:79`), sees reversals at +3..+8. Probably not reliably.

Files: `/tmp/claude-1000/s/281335608347/scratchpad/critic.db` (DB copy used for the checks).