# History of smooth-join and cut-selection attempts (Veo source, 17 to 22 Dec)

**How I got this:** I read the 4 docs, the git log, the code comments that cite job numbers, and a copy of the DB (`/tmp/claude-1000/s/281335608347/scratchpad/history.db`).

**Git is little help for chronology.** Commit 579b50d (22/12, +6601 lines) squashes most of the work done between 19/12 and 22/12. The order below is rebuilt from the docs and from the job-number comments.

## 1. What was tried, in order

| # | When / commit | Approach | Meant to fix | What it showed afterwards | Still in code? |
|---|---|---|---|---|---|
| 1 | 18/12, 82883b9 | **Continuation from the last frame.** `analyze` picks the anchor in the last 24 frames, using MediaPipe wrist/nose speed, pixel step and a bonus for later frames. The next clip starts from that frame and the join is a straight cut (B's first frame is dropped). | Long video from one image | Jobs 8–11 (8 Lite hops): drift from original 0.19 → 0.43, shoulders +15%, saturation +2.5 per clip, ΔE 47, face became another person (`docs/veo-noi-tiep-video.md` §2) | Yes, core of `continuation.analyze` (`veo_source/continuation.py:569`) |
| 2 | 18/12, a0573f0 | Colour and position ramp per clip toward the original. Last clip Omni with end frame = clip 1 start, joined back by interpolation (`_with_seam`). Detail normalisation of the anchor removed. | Colour drift; loop seam | Detail normalisation had taken face sharpness 281 → 65 over 8 clips (`continuation.py:184`). Lite ignores the end frame (drift 0.37–0.42). | Ramps yes (`render.py:30`); normalisation removed |
| 3 | 18/12, 6185a17 | Mode "original": every clip starts from the original, cut at the frame most like the original after 5 s, then **12 interpolated frames** | Identity drift | Job 13: seam drift 0.11–0.18 and the face held, but the hands return to the original pose every 7.5 s and it looks repetitive. Job 17: 0.23 gap → interpolation made the hand a green blur, "like a morph" (`continuation.py:402`) | Yes (`JOIN_FRAMES=12`, `veo_worker.py:141`) |
| 4 | 19/12, doc | **Omni Extend** (model sees up to 10 s of prior motion) recommended as the root fix | Root cause: the model sees only one still frame | **Never tested.** Doc 21/12 §D still says "try first". | No |
| 5 | ~19/12 | **Pool** ("video texture"): jump between any clips at visually similar frames, up to `JUMP_MAX=12`× the normal step, bridged with ≤12 interpolated frames (`pool.py:19-21`) | Avoid return-to-pose repetition | Job 12: frames of different clips only match near clip starts (0.3–0.6×); elsewhere 4–20×. Jumps above ~3× blur the face. | Yes |
| 6 | ~19/12 | First `tune_seams`: pixel-step ratio above `SEAM_RATIO_MAX`, trim ≤3 tail frames, insert 3–6 interpolated frames | Job 19: 10/11 seams 1.6–2.4×, one 5.1× | DB jobs 28/31/32: "3.57→0.89, 3.03→0.76, 3.91→0.98", always via +3 interpolated frames. Part of that gain is arithmetic: the score divides the jump by `bridge+1` (`render.py:226`). | Yes, refactored |
| 7 | ~20/12, job 29 | `even_pace` (`pace_map`, removes Veo's 8-frame cadence) plus **stall cutting** (`stall_map`). Interpolation switched from `between` to `nudge`. | "Stop-then-go" at seams (job 29: still at 14.5–15.1 s, jerk at 16.0 s, still again at 16.3 s) | Strongest swing 6.5 → 3.2×. `between` had dropped face sharpness 152 → 117 (`render.py:557`). | Yes (`render.py:584-797`) |
| 8 | ~20/12, job 31 | Anchor picks closed mouth and best face match (`MOUTH_*`, `FACE_*`, face_id) | Open-mouth anchors made the face 11–16% longer at each hop | Mouth fixed. The face still decays every hop (see §2). | Yes (`continuation.py:503-509`, `:652`) |
| 9 | 21/12, job 37 study (`docs/veo-noi-muot.md`) | A1 never output a frame twice | Jerks | Duplicate frames 11 → 0 | Yes (`PACE_MIN_ADVANCE`) |
| | | A2 drop the agent's cut if it is worse than the local cut | Agent made seam 3 go 1.84 → 2.42 | Kept, as "agent may only choose among options already scored" | Yes |
| | | A3 cut stalls only around seams | | Mid-clip stalls stayed visible (lowest 0.5 s speed 0.58 → 0.45) | **Dropped** |
| | | B1–B2 score acceleration (direction plus speed) with `_SeamMotion` | Reversal not detected | Synthetic test 2.74 → 1.3×. But on job 37, seams 1 and 2 do not reverse at the cut (accel 1.44, 0.97): **the reversal is inside clip B, 3–4 frames after the seam** | Yes (`render.py:178-238`) |
| | | B3 prompt `PACE_LINE`: "finish each move, brief pause" | Slow start, reversal | Job 38 agent still reports "B starts slowly B1–B6 x0.2–0.5": **no effect** | Yes (`continuation.py:370`) |
| | | C motion-compensated cross-fade over 8–12 frames | Soften reversal | Steps went 4,4,3,3,2,1,1,1,3 instead of 4,4,2,2,2; peak acceleration not reduced | **Dropped** (`render.py:253`) |
| 10 | 21/12, after job 41 | Lite for chain clips, Omni for returns. AGY `ask_anchor` describes the in-progress motion and picks the anchor. AGY `ask` picks among ≤4 scored cuts. Face-floor reset to the original. | Reversal; bad agent cuts (job 41: 3/3 proposals worse) | Anchor agent was offered 1/1 or 1/2 candidates (jobs 42–43). Seam agent chose **option 1 in 10/10** cases on jobs 39–43 ("tied, lowest number"). | Yes |
| 11 | 21/12, job 42 | Face floor max(0.3, 0.6×clip 1). Duration stretch ≤6%. | Clip 2 face match 0.15–0.27 still passed | Duration 28.96 → 30.0 s | Yes |
| 12 | 21/12, job 43 | **Detail handoff** over 18 frames (`render.py:325-331`) plus sharpness equalisation (`detail_levels`). `RETURN_EARLY`. | Lite/Omni redraw mismatch; Omni return idled 3–4 s | Seam 4.6–7.9× → 1.3–1.8× | Yes |
| 13 | 21/12, job 44 | `SEAM_RATIO_MAX` lowered to 2.0. `STALL_SEAM_GUARD=12`. `review_clip` agent. | Seams at 2.24× and 2.27× left untouched; a stall cut exactly at a seam gave a 2.8× jump | DB job 44: both seams 2.24/2.27 stayed as they were | Yes (`render.py:49`, `:659`) |
| 14 | 21–22/12, job 45 | `agent_cuts` plus `lite_only`: AGY sets the cuts, with no `tune_seams` and no stall cutting | | Lite restart seam drift 0.178, seen as a ~0.5 s blurry morph | Yes, as an option (`veo_worker.py:1016`) |
| 15 | 22/12, 579b50d | **Loop mode**: every clip is Omni with start = end = original, joined with 4 frames | Seams | Omni end drift 0.048–0.05; end→start gap 0.036–0.039, below 6 frames of normal motion (0.044). **User has not tried it yet.** | Yes, UI default |
| 16 | 22/12, 5542851 | `seams.py`: build a preview of each candidate. Measure per region (face, hands, product), flow round-trip error and face_id across the join. AGY may reject all options. `verify` re-measures after encoding; `retry_output` re-renders with the backup option. | Predicted score hides morph | **Has never run on any job in the dev DB.** No job has `smart_seams`. Untested on real data. | Yes (`seams.py:180`, `veo_worker.py:931`) |

## 2. Recurring failure modes the user sees

- **Jerk / freeze**
  - Head of each Veo clip starts slowly: 5–8 frames at 0.4–0.5× (job 37). Still 0.2–0.5× over 6 frames on job 38 after the new prompt.
  - Clip tails decelerate, so seams read as stop-then-go (job 29).
  - Omni return clips idle 3–4 s (job 43).
  - 12 interpolated frames between near-identical poses become a 0.5 s freeze (`veo_worker.py:142`).
  - Stall cutting removes 53–78 frames in 9–13 runs per 30 s video on jobs 37–44 (7–10% of frames), and once broke a seam (job 44, 2.8×).
- **Motion reversal**
  - Job 37: 3/3 seams flip from "moving down" to "moving up" at frames +3..+5 inside clip B (`docs/veo-noi-muot.md` §2.1).
  - Seam scoring uses `SEAM_HORIZON=3` and tries at most `SEAM_HEAD_MAX=8` head cuts (`render.py:58-59`), so the window barely reaches where the flip happens.
  - There is no measurement after the ask_anchor motion-description fix.
- **Morph / blur from interpolation**
  - Gap 0.23 (job 17) and 0.178 (job 45) turn into visible blobs or morphs.
  - Pool jumps above 3× blur the face.
  - `between` cost 23% of face sharpness (job 29).
  - Old metrics divide the jump by `bridge+1`, so they reward adding frames (`render.py:226`). seams.py says so at `seams.py:97` and adds a raw/6 term (`seams.py:99`).
- **Face identity change**
  - face_id drops at every chain hop. Job 37 face_start: 0.86 → 0.62 → 0.64 → 0.42 → 0.27. Job 41 (Omni): 0.59 → 0.23. Job 21: 0.17.
  - The face is too small in frame (72–80 px) on jobs 42–44.
  - Open mouth lengthens the face by 11–16% (job 31).
- **Hand / product deformation**
  - Transient morphs inside clips: job 17 clip 6 reaches 0.49 drift, job 27 clip 2 shows 0.089 rise. The detector threshold is `MORPH_MAX=0.06` (`continuation.py:447`).
  - The product region is only estimated between the wrists, and the label is never checked (`seams.py:35`, doc ghep §0).
- **Colour / sharpness pop**
  - Omni is 5–7 chroma points paler than Lite; Lite gains +1–1.4 per clip (job 17, `docs/veo-can-bang-mau.md`).
  - Each encode added about +4 saturation (job 31).
  - Lite sharpness ~2300 vs Omni ~1100–1400.
  - Omni redraws the first frame: start diff 2.9–4.1 vs 1.4–1.9 for Lite.
  - The colour proposal "match the most saturated clip" was **never implemented**.
- **Pace stutter**
  - 0.5 s average speed ranges 0.58–2.2× (job 37), with 5.3% of time above 1.6×.
  - Veo has an 8-frame cadence (+35%).
  - even_pace shifts frames by up to 3.7–7.2 frames (DB `max_shift`).

## 3. Lessons a rebuild must respect

1. **In continuation mode the cut is decided at generation time, not at assembly.** B's frame 0 is A's anchor. Any tail trim m>0 at assembly (`tune_seams` m≤3, `seams._options` m≤24 at `seams.py:123`) creates a pose gap of m frames of motion that must then be bridged. Only n (head trim) and bridge length are real choices. Cut selection has to move into anchor choice, or the generation has to produce overlapping material (Extend, or a shared fixed pose as in loop mode).
2. **The anchor search space is tiny.** Candidates are only the last 18 frames (`continuation.py:626`), so 180–192 of 192 frames are kept and the choice is effectively fixed. Yet the pose at that point decides the next clip's direction and slow start.
3. **The worst discontinuities are inside clip B (+3..+8 frames), not at the cut frame.** Any selector must look at ≥8–12 frames of B's motion, not 3.
4. **Prompts did not fix slow starts or reversals** (B3, job 38). Do not rely on prompts for motion continuity.
5. **Interpolation only works for small residuals.** About ≤0.05 drift or ≤2–3× the normal step is invisible; 0.178 and 0.23 are visible morphs. Longer bridges turn a jerk into a drift-then-jerk (doc noi-muot §5). Cross-fading two different motions failed when measured.
6. **Score what is actually rendered, never a prediction divided by bridge length.** Then re-measure on the final encoded file at the *mapped* seam positions. `seams_at` was only mapped through retiming in 5542851 (`render.py:766`).
7. **Retiming runs after seam selection and can undo it.** Stall cutting removes 7–10% of frames and broke a seam (job 44). Either select seams on the retimed timeline, or keep retiming away from seams and verify afterwards.
8. **Keep one model per video, or treat model switches as hard seams.** Lite↔Omni differ in sharpness (2×), chroma (5–7 points) and redraw. The handoff only reduced the jump to 1.3–1.8×.
9. **Identity is the ceiling for chaining.** Two or three Lite hops push face_id below 0.3. Any design that chains still needs periodic returns to the original. Measured, the only invisible return is Omni start = end = original (0.036–0.039).
10. **AGY does not discriminate between ranked options** (10/10 "option 1"; anchor 1/1 or 1/2). Use it as a defect veto, for face, hands and product, not as the ranker.
11. **Every layer so far was validated on one job, then stacked on the next.** tune_seams, the AGY seam picker, handoff and seams.py now coexist on separate branches of `assemble_job`: smart → seams.plan, agent_cuts → none, else tune_seams (`veo_worker.py:1004-1017`). seams.py and loop mode have no real-job results yet. A rebuild needs a fixed benchmark (jobs 37–45 clips, which cost no credits to re-assemble) with the doc's acceptance metrics: 0 reversals while moving, seam speed 0.7–1.5×, 0 duplicate frames, 0.5 s speed 0.7–1.6×, face sharpness at the seam −10% at most. Then an eye check at 1× speed.
