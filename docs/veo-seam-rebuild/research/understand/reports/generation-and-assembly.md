# Generation and assembly slice: how clips are made, cut and joined

## 1. Short answer to the key question

- **The anchor and the cut point are the same frame, and it is fixed before clip B exists.** In continuation mode, `analyze()` picks frame index `keep-1` of clip A and saves it as `clip_A.end.png` (`veo_source/continuation.py:675,726`). `prepare_next` then removes the watermark, moves the body back to its original position (`body_transform`) and corrects the colour (`color_transfer`). The result is `clip_A.next.png` (`continuation.py:181-196`), which is sent to Flow as B's start frame (`veo_worker.py:745-746,807`). At assembly, A is kept up to exactly `qa.keep_frames` and is graded so that its last frame matches `next.png`. I measured that difference as 0.00–0.01 on 6 direct seams. B's frame 0 is dropped as a duplicate (`render.py:17-22`, `_head=1`).
- **Where the cut can fall.** In `analyze`, only the last 18 frames are candidates (`continuation.py:626`). Earlier frames, back to 72 frames from the end, are considered only when the mouth is open in all 18 (`:637`). There is also a late bias of `(win-1-j)/24` (`:659`). Result in the DB: 21 of the 25 used Lite/Omni clips in jobs 38–45 have keep between 185 and 192 of 192 frames. With `agent_cuts` (job 45), the agent cut at 7.96 s, the last frame, in 4 of 4 clips, because the prompt says "prefer later frames" (`seam_agent.py:126`). The agent only sees one frame every 8 (`REVIEW_STEP=8`, 1/3 s).
- **Once B exists, A's cut is locked.** `_anchor_advisor` and `_clip_review` return None when `clips[i+1:]` is non-empty (`veo_worker.py:325,444`).
- **What freedom is left at assembly.** Assembly can only choose m (frames dropped from A's tail), n (frames dropped from B's head) and the number of bridge frames. `tune_seams` allows m≤3, n≤8, bridge 3–6 (`render.py:50-58,278-286`). `seams.plan` allows m,n≤24, a bridge in {0,1,2,3,join}, and caps m+n at about `spare/remaining_seams` (`seams.py:121-131,256`). With 4 Lite clips and a 30 s target, spare ≈ 757−680 = 77 frames, so about 25 per seam.
  - B[0] is A[keep-1]. So any m>0 opens a pose gap the size of A's last m steps (A's tail moves at 0.5–0.9× the clip's median per-frame step).
  - Extending A past keep would make B jump backwards.
  - The only cheap knob is n inside B's slow start (about 0–7 frames, see §3), plus the bridge.
  - **The "which moment to cut" choice is effectively made at generation time, not at assembly.**
- **Exception: restart seams** (Lite-only "start again from the original", and Omni return → restart). There, B does not depend on A. A's cut is truly free, and the code picks the frame closest to the original: `loop_cut`/`return_cut` for the earliest frame within +0.02 of the best drift in the last 3 s (`continuation.py:414-431,846-876`), or the agent's `closest` (`veo_worker.py:398-399`). The join is then a 12-frame bridge (`JOIN_FRAMES`, `veo_worker.py:252-261`).

## 2. Data flow: from "generate clip i" to the final `source.mp4` (continuation)

1. `generate_clips` loop (`veo_worker.py:732`). `_cycle` and `_last_clip` decide whether the next clip is a *restart* (cycle position 0 → start image = original + `restart_hint`) or a *closing* clip (`reset_every`, face problem, or agent `restart_next`) (`:735-763`).
2. Start image for a non-restart clip: `_previous` → `next.png` of the last used clip, rebuilt from `.end.png` if missing (`:151-163`). It is optionally replaced by a Nano Banana regen (`_regen_start`, `:166-217`). The face checks (`start_face_problem`, `_face_drifted`) can turn this clip into a closing clip (`:747-763`).
3. With `lite_only`, a closing clip does not happen. Instead `_cut_for_restart` re-cuts the previous clip at the frame closest to the original and marks it `restart_cut`; the new clip becomes a restart from the original (`:765-769,386-404`).
4. The prompt gets `PACE_LINE` or `RETURN_LINE`, plus `FACE_LINE` (`:772-777`). The end frame is the original only for closing clips (`:774`). The model is picked by `_model_for` (Omni for closing unless `lite_only`) (`:226-233`).
5. `s.generate(text, image, end_image_path=end)` (`:807`). The download is saved as `clip_NN.mp4`, and the clip record stores `start`, `returns`, `restart`, `regen`, `prepared=True` (`:818-840`).
6. `review_clips`, continuation branch (`:515-598`):
   - **agent_cuts:** `_agent_clip` → `review_clip` sheet. keep = `cut`, or `closest` for a return clip. Then `restore_anchor(path, keep)` (`:348-371`). No MediaPipe checks.
   - **otherwise:**
     - `review_clip` may cap the analysis window (`until`, `:534-539`).
     - Lite-only face cut: `_face_cut` (`:546-556`).
     - `analyze()`: start-frame check, candidate ranking, optional `ask_anchor`, writes `.end.png` (`continuation.py:569-740`).
     - Return clip: re-cut by `return_cut`, rejected if drift >0.12 (`veo_worker.py:576-588`).
     - Face-floor rejection (`:589-593`).
7. Repeat until `_covered` ≥ target (`:690-697`; per clip `keep_frames + join`).
8. `assemble_job` (`:911`) builds one part per clip: `(path, keep, end ramp (colour), end move (position), start ramp, join)` (`:991-995`).
   - `_ramps` = color/body transform of A's anchor toward the original (`:883-895`). It is identical to what `prepare_next` applied, so graded A_last equals `next.png`.
   - `_start_ramp` = colour of B's frame 0 → its start image (`:898-908`).
   - `_join_for` = 0 for a direct seam, 12 for a restart, 6 for regen or Omni-repainted (`:252-260`).
9. `smart_seams` → `seams.plan` (CPU preview plus AGY `ask`) (`:998`). Otherwise `render.tune_seams` with the AGY advisor, unless `agent_cuts`, which skips seam tuning entirely (`:1016-1017`).
10. `render.render(intermediate=True)` (`:1028`). `_frames` grades every frame with a linear `t=i/(keep-1)` ramp (`render.py:30-46`), inserts the bridge frames, does the detail handover if gated (`render.py:466-481`), and adjusts detail per clip.
11. `even_pace` cuts stalls (not with `agent_cuts`) and retimes (max shift 8 frames) to reach the target, stretching up to 1.06 if needed (`veo_worker.py:1033-1038`, `render.py:699`).
12. With `smart_seams`: `seams.verify`, and `retry_output` with a backup option (`:1063-1069`). Then `quality.check_source`, then the DB update (`:1101-1117`).

## 3. What Veo does at the start of B, measured

I measured 33 clips from jobs 29, 32, 39, 41–45 on 180×320 grey frames. Steps are given relative to the clip's median per-frame step.

| | Lite, from the original image | Lite, from `next.png` | Omni |
|---|---|---|---|
| First 6–8 steps | 0.25–0.45× for 6–11 frames (39/01, 42/01, 45/01, 45/05, 32/01, 44/06) | 0.5–0.8× for about 7 frames, then a jump at index 7 (1.0–1.55×; an 8-frame rhythm) | spikes every 4 frames (indices 3, 7, 11: 1.3–1.6×) |
| Frame 0 vs input image (mean abs grey) | 3.2–3.5 | 2.8–3.0 | 2.8–5.0 |
| Frame 0 sharpness (Laplacian variance) vs input | 2600–2840 vs 1350 (about 2×) | +8–14% (e.g. 2974→3316) | sharp at frame 0, then −20–30% by frame 12 (41/01: 1796→1264). Across chained Omni clips: 1350→1078→663→405 at the seams |
| Frame 0 colour, ΔL*a*b* | L −1.7…−2.2 on every Lite clip; then L rises +0.3…+1.3 over the first second | same | L +0.5…+1.1, a −1.0…−1.5; then L −0.4…−1.3 over 1 s |
| A's tail (last 12 steps) | 0.5–0.9× | 0.5–0.9× | Omni return tail 0.15–0.35× (frozen) |

**The main fact about direct Lite→Lite seams, as assembled with the real grade** (script at `/tmp/claude-1000/s/281335608347/scratchpad/understand/scripts/graded_seams.py`):
- Graded A_last vs `next.png` = 0.00. B0 (colour-corrected) vs `next.png` = 1.92–2.11.
- The seam step A_last→B1 = 2.16–2.59, while the neighbouring steps are 0.4–0.95. So the seam is about 3× a normal step on all 6 seams (42/02, 44/03, 44/07, 45/02, 45/06, 32/04).
- This jump is **re-rendered detail and texture, not pose.** Veo does not reproduce the input frame pixel-exactly.
- No choice of m or n removes it, because every frame of B is from a different render than every frame of A.
- The code's own ratio agrees: direct seams scored 2.01–2.27 (`output_info.seams.before` for 42/02, 44/03, 44/07), right at `SEAM_RATIO_MAX=2.0`.
- The detail handover that exists for this case does not fire on Lite→Lite seams. Its gate is `rest > 3·step+1` (`render.py:334,409`); with step ≈0.75 that means about 3.25, above the measured 2.2 (my estimate; the gate uses its own half-resolution BGR diff). Only job 44 logged `handoff: 1`.

**Seam valley.** A's slowing tail (about 0.7×) plus B's slow start (about 0.6× for about 7 frames) leaves a 0.5–1.1 s low-motion stretch at every seam:
- Job 39: seams at 8.04, 16.17 and 24.42 s sit inside the even_pace stalls [7.58–8.58], [15.88–16.33] and [24.25–25.38].
- Job 41: 7.92, 16.08 and 24.08 s sit inside [7.67–8.46], [15.92–16.33] and [23.75–24.5].
- Job 42 shows the same pattern, and so does job 43 (16.0 s inside [14.92–16.67]).

`stall_map` forces cost=1 within ±12 frames of each seam (`STALL_SEAM_GUARD`, `render.py:659,688-689`). So the stall exactly at the seam is never shortened; only `pace_map`, with its 8-frame limit, smooths it.

**How the code compensates today:**
- `_start_ramp` removes the frame-0 colour offset and then blends linearly over the whole clip, so the first-second L rebound of about 0.6 is not followed.
- `detail_levels`/`adjust_detail` even out sharpness per clip, but not the frame-0→12 decay inside a clip.
- `PACE_LINE` asks Veo not to slow down at the start; B's heads are still 0.5–0.8×.
- `tune_seams` drops up to 8 head frames (SEAM_HEAD_MAX) when acceleration exceeds 2×.
- On restart seams, B's static start (0.32–0.42× for 7 frames in 45/05) sits right after the 12-frame bridge, so the seam reads as a freeze followed by a morph. Restart drift: 45/02 0.178; return drifts 0.048–0.07.

## 4. seam_agent: what it sees and what it decides

**`review_clip`** (`seam_agent.py:516-578`)
- Input: one sheet with a frame every 8 frames (1/3 s, cropped to the moving area, 160 px wide), plus face rows every 12 frames showing a REF crop and each face's `face_id` score.
- Returns `good_until`, `cut`, `closest` (seconds, converted to frame = round(s·24)+1), `motion`, `problem`, `restart`.
- Used for: the cut in `agent_cuts` mode; the `until` cap otherwise; clip rejection when `good_until` < 4 s (`REVIEW_MIN_SECONDS`); restart decisions.

**`ask_anchor`** (`:452-488`)
- Only when not in agent_cuts mode and there is no review.
- Input: context frames from 24 frames before the earliest candidate to the end of the clip (at most 24 frames shown), plus up to 4 candidates (spaced ≥4 frames apart, cost within 1.0 of the best, `continuation.py:357-361,666-671`), plus a face strip.
- Returns the chosen candidate and a Vietnamese description of the motion, which becomes `next_prompt`. The choice is re-checked with `judge`; if it fails, the code falls back to C1 (`continuation.py:713-722`).

**`ask`** (`:414-449`)
- Input, per seam: up to 4 option rows (`SEAM_TAIL`=4 frames of A, the middle bridge frame, `SEAM_HEAD`=4 frames of B), each with jump and acceleration values. The default option is the CPU choice.
- Returns an option, or 0 to reject all.
- In `tune_seams` it is asked only when the seam needs fixing. History: in jobs 39, 41, 42 and 43, the agent picked option 1 in 11 of 11 cases.

## 5. Settings in the UI (`CreateVeoTab.tsx`) and their defaults

| UI field | UI default | Backend Form default (`backend/veo.py:243-262`) |
|---|---|---|
| mode | **loop** (`:73`) | continuation |
| model | lite (forced to omni in loop mode) | lite |
| final_model | omni | "" → omni (`jobs.py:106-107`) |
| reset_every | 3 | 0 |
| lite_only | true | false |
| agent_cuts | true (continuation only) | false |
| regen_frames | false | false |
| smart_seams | true | True on the endpoint, False in `jobs.create` |
| seam_agent | true | true |
| clean_logo | false | false |
| aspect / target | 9:16 / 90 s | — |

**Not exposed or dead for these modes:**
- `keep_seconds`, `blend_frames` and `turn_min_seconds` are only used by the old ping-pong `else` branch (`veo_worker.py:1046-1058`) and the `_covered` fallback (`:130-132`). The reassemble API accepts them, but they do nothing in continuation, loop or pool.
- `interpolate` is forced to False (`jobs.py:87`, `backend/veo.py:357`).
- Jobs 27–45 all have `smart_seams` = None, so none of the existing outputs went through `seams.plan`.

## 6. What this means for a rebuild

- In continuation, every direct seam has a floor of about 3× a normal step, caused by the frame-0 re-render, plus a 0.5–1 s motion valley. Cut-point search at assembly cannot remove either. Only generation-time choices matter (which frame becomes the anchor, and how B starts), or post-processing designed for render mismatch (a detail handover with a lower gate, or cross-render blending over 12–18 frames).
- Restart and loop seams are the only places where a free choice of cut frame on both sides exists. They are also the only seams where a joint search over (frame of A, frame of B) is meaningful.

Scratch files: `/tmp/claude-1000/s/281335608347/scratchpad/understand/heads.jsonl`, `/tmp/claude-1000/s/281335608347/scratchpad/understand/graded.txt`, `/tmp/claude-1000/s/281335608347/scratchpad/understand/scripts/measure_heads.py`, `/tmp/claude-1000/s/281335608347/scratchpad/understand/scripts/graded_seams.py`. DB copy: `/tmp/claude-1000/s/281335608347/scratchpad/gen_slice.db`.