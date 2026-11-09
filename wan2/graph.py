"""The Wan-Animate-2 Distilled graph sent to ComfyUI, and how a clip is cut into chained segments.

Ported from wan_animate2_test/run_chain.py, which was validated by eye on the batch.sh cases. The graph is ComfyUI's
blueprint "Motion Transfer (Wan Animate 2 Distilled)" (pinned checkout 1332fab) written out in API form, without its
context-window branch: the official continue_motion chaining is used instead. A segment renders 81 frames; each later
one is given the previous segment's last frame as continue_motion, so its first output frame repeats that frame
(dropped) and it adds 80 new ones.

Each segment reads its own short driver file instead of the whole clip: GetVideoComponents decodes the full file into
float32 on every prompt (a 60 s 688x656 driver is ~9.7 GB per decode). segments() gives which driver frames that
file must hold so the result equals run_chain's whole-file run.

Stdlib only: the server (Wan2 venv) and the tests (app venv) both import it.
"""

SEGMENT = 81   # frames of the first segment (Wan's 4k+1 window)
NEXT = 80      # new frames of each continued segment (81 minus the repeated continue_motion frame)
CONTINUE = 1   # WanAnimate2ToVideo.CONTINUE_MOTION_FRAMES

# Node 608 of the blueprint, embedded so a ComfyUI update cannot change it silently (tests compare when it exists).
NEGATIVE = ("色调艳丽，过曝，静态，细节模糊不清，字幕，风格，作品，画作，画面，静止，整体发灰，最差质量，低质量，JPEG压缩残留，"
            "丑陋的，残缺的，多余的手指，画得不好的手部，画得不好的脸部，畸形的，毁容的，形态畸形的肢体，手指融合，"
            "静止不动的画面，杂乱的背景，三条腿，背景人很多，倒着走")

# Only 6 steps (with the int4 pose cache) was validated; every old preset key stays accepted and maps here.
PRESET_STEPS = {"fast": 6, "balanced": 6, "natural": 6, "natural_light": 6}

UNET = "wan_animate_2_distill_int8_convrot.safetensors"
CLIP = "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
CLIP_VISION = "clip_vision_h.safetensors"
VAE = "Wan2_1_VAE_bf16.safetensors"
MODEL_FILES = {"diffusion_models": UNET, "text_encoders": CLIP, "clip_vision": CLIP_VISION, "vae": VAE}

CACHE_DTYPE = "int4"  # WanAnimate2Cache on the GPU, as batch.sh ran it (run_chain's default was int8)
SHIFT = 5
SAMPLER = "lcm"
SCHEDULER = "simple"

SAMPLER_NODE = "624"  # the node whose 'progress' events count sampling steps
SAVE_NODE = "save"


def segments(total):
    """Chained segments covering `total` driver frames (run_chain.py's loop), each a dict:
    seg     index
    new     frames this segment adds to the output
    length  frames it renders: new (+1 repeated continue_motion frame), padded up to 4k+1; the padding is dropped
    cont    True when it continues the previous segment (give it that segment's last kept frame)
    start   first driver frame its own driver file must hold; write frames [start, start + length)
    offset  video_frame_offset to pass with that file: the node seeks max(0, offset - 1) when continuing, i.e. 0

    run_chain passed offsets 0, 81, 161, ... into the whole file and the node read from offset - 1 when continuing,
    so `start` is that seek position and the per-segment file reads the same frames."""
    out, done, seq, whole = [], 0, 0, 0
    while done < total:
        cont = seq > 0
        new = min(NEXT if cont else SEGMENT, total - done)
        length = new + (CONTINUE if cont else 0)
        length += (-(length - 1)) % 4
        start = max(0, whole - CONTINUE) if cont else whole
        out.append({"seg": seq, "new": new, "length": length, "cont": cont, "start": start,
                    "offset": CONTINUE if cont else 0})
        whole = start + length  # the node's video_frame_offset output, fed to the next segment
        done += new
        seq += 1
    return out


def segment_count(total):
    """Number of segments for `total` frames, without building them."""
    if total <= 0:
        return 0
    return 1 if total <= SEGMENT else 1 + -(-(total - SEGMENT) // NEXT)


def segment_prefix(tag, seg):
    """SaveImage prefix of a segment: zero-padded so s010 sorts after s009."""
    return f"{tag}/s{seg:03d}"


def build_prompt(ref_image, drive_video, W, H, length, offset, cont_image, seed, steps, prefix,
                 cache_dtype=CACHE_DTYPE):
    """API-form prompt of one segment (run_chain.prompt()). File names are relative to ComfyUI's input directory;
    `cont_image` None for the first segment; `seed` is the segment's own noise seed; frames are saved as
    `prefix`_00001_.png ... in ComfyUI's output directory."""
    def resize(src):
        return {"class_type": "ResizeImageMaskNode", "inputs": {
            "input": src, "resize_type": "scale dimensions", "resize_type.width": W, "resize_type.height": H,
            "resize_type.crop": "center", "scale_method": "area"}}

    p = {
        "ref": {"class_type": "LoadImage", "inputs": {"image": ref_image}},
        "vid": {"class_type": "LoadVideo", "inputs": {"file": drive_video}},
        "606": {"class_type": "UNETLoader", "inputs": {"unet_name": UNET, "weight_dtype": "default"}},
        "607": {"class_type": "CLIPLoader", "inputs": {"clip_name": CLIP, "type": "wan", "device": "default"}},
        "608": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["607", 0], "text": NEGATIVE}},
        "609": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["607", 0], "text": ""}},
        "612": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["607", 0], "text": ""}},
        "610": {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": CLIP_VISION}},
        "611": {"class_type": "VAELoader", "inputs": {"vae_name": VAE}},
        "621": {"class_type": "WanAnimate2Cache", "inputs": {"model": ["606", 0], "device": "gpu",
                                                              "dtype": cache_dtype}},
        "622": {"class_type": "GetVideoComponents", "inputs": {"video": ["vid", 0]}},
        "627": resize(["622", 0]),
        "617": resize(["ref", 0]),
        "616": {"class_type": "CLIPVisionEncode", "inputs": {"clip_vision": ["610", 0], "image": ["617", 0],
                                                             "crop": "none"}},
        "626": {"class_type": "ImageFromBatch", "inputs": {"image": ["627", 0], "batch_index": 0, "length": 1}},
        "625": {"class_type": "CLIPVisionEncode", "inputs": {"clip_vision": ["610", 0], "image": ["626", 0],
                                                             "crop": "none"}},
        "614": {"class_type": "WanAnimate2ToVideo", "inputs": {
            "positive": ["609", 0], "negative": ["608", 0], "vae": ["611", 0], "reference_image": ["617", 0],
            "pose_video": ["627", 0], "clip_vision_output": ["616", 0], "positive_pose": ["612", 0],
            "clip_vision_output_pose": ["625", 0], "width": W, "height": H, "length": length, "batch_size": 1,
            "video_frame_offset": offset, "pose_strength": 1.0, "pose_start_percent": 0.0, "pose_end_percent": 1.0,
            "reference_image_strength": 1.0}},
        "619": {"class_type": "ModelSamplingSD3", "inputs": {"model": ["621", 0], "shift": SHIFT}},
        "618": {"class_type": "BasicScheduler", "inputs": {"model": ["621", 0], "scheduler": SCHEDULER,
                                                           "steps": steps, "denoise": 1.0}},
        "620": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": SAMPLER}},
        SAMPLER_NODE: {"class_type": "SamplerCustom", "inputs": {
            "model": ["619", 0], "positive": ["614", 0], "negative": ["614", 1], "sampler": ["620", 0],
            "sigmas": ["618", 0], "latent_image": ["614", 2], "add_noise": True, "noise_seed": seed, "cfg": 1.0}},
        "629": {"class_type": "TrimVideoLatent", "inputs": {"samples": [SAMPLER_NODE, 0], "trim_amount": ["614", 3]}},
        "628": {"class_type": "VAEDecode", "inputs": {"samples": ["629", 0], "vae": ["611", 0]}},
        SAVE_NODE: {"class_type": "SaveImage", "inputs": {"images": ["628", 0], "filename_prefix": prefix}},
    }
    if cont_image:
        p["cont"] = {"class_type": "LoadImage", "inputs": {"image": cont_image}}
        p["614"]["inputs"]["continue_motion"] = ["cont", 0]
    return p
