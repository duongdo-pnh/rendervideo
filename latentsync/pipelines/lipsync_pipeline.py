# Adapted from https://github.com/guoyww/AnimateDiff/blob/main/animatediff/pipelines/pipeline_animation.py

import inspect
import math
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, List, Optional, Union
import subprocess

import numpy as np
import torch
import torchvision
from torchvision import transforms

from packaging import version

from diffusers.configuration_utils import FrozenDict
from diffusers.models import AutoencoderKL
from diffusers.pipelines import DiffusionPipeline
from diffusers.schedulers import (
    DDIMScheduler,
    DPMSolverMultistepScheduler,
    EulerAncestralDiscreteScheduler,
    EulerDiscreteScheduler,
    LMSDiscreteScheduler,
    PNDMScheduler,
)
from diffusers.utils import deprecate, logging

from einops import rearrange
import cv2

from ..models.unet import UNet3DConditionModel
from ..utils.util import (
    read_video,
    read_audio,
    write_video,
    check_ffmpeg_installed,
    normalize_video_25fps,
    count_video_frames,
    read_video_chunks,
)
from ..utils.image_processor import ImageProcessor, load_fixed_mask
from ..utils.runtime import CANCEL, LatentSyncCancelled
from ..whisper.audio2feature import Audio2Feature
import tqdm
import soundfile as sf

from core.gpu_info import LOW_VRAM_THRESHOLD_GIB


def apply_low_vram_mode(pipeline) -> bool:
    """Enable VRAM savings on cards under LOW_VRAM_THRESHOLD_GIB; no-op on bigger cards.
    Call after the pipeline is on CUDA. Returns True when the low-VRAM path was applied."""
    if not torch.cuda.is_available():
        return False
    total_gib = torch.cuda.get_device_properties(0).total_memory / 2**30
    if total_gib >= LOW_VRAM_THRESHOLD_GIB:
        print(f"VRAM {total_gib:.1f} GiB: full-speed mode (batched VAE, no cap)")
        return False
    # Encode/decode the 16-frame chunk one frame at a time: batched VAE decode at 512px
    # needs ~2 GiB on top of the UNet.
    pipeline.enable_vae_slicing()
    # Hard cap on this process's PyTorch VRAM (fraction of total). Hitting it raises a normal
    # OOM, which the split-CFG fallback in _unet_forward absorbs, instead of overflowing the card.
    vram_fraction = float(os.environ.get("LATENTSYNC_VRAM_FRACTION", "0.85"))
    if 0 < vram_fraction < 1:
        torch.cuda.set_per_process_memory_fraction(vram_fraction)
    print(f"VRAM {total_gib:.1f} GiB: low-VRAM mode (VAE slicing, cap "
          f"{vram_fraction:.2f} = {vram_fraction * total_gib:.1f} GiB)")
    return True

logger = logging.get_logger(__name__)  # pylint: disable=invalid-name


class LipsyncPipeline(DiffusionPipeline):
    _optional_components = []

    def __init__(
        self,
        vae: AutoencoderKL,
        audio_encoder: Audio2Feature,
        unet: UNet3DConditionModel,
        scheduler: Union[
            DDIMScheduler,
            PNDMScheduler,
            LMSDiscreteScheduler,
            EulerDiscreteScheduler,
            EulerAncestralDiscreteScheduler,
            DPMSolverMultistepScheduler,
        ],
    ):
        super().__init__()

        if hasattr(scheduler.config, "steps_offset") and scheduler.config.steps_offset != 1:
            deprecation_message = (
                f"The configuration file of this scheduler: {scheduler} is outdated. `steps_offset`"
                f" should be set to 1 instead of {scheduler.config.steps_offset}. Please make sure "
                "to update the config accordingly as leaving `steps_offset` might led to incorrect results"
                " in future versions. If you have downloaded this checkpoint from the Hugging Face Hub,"
                " it would be very nice if you could open a Pull request for the `scheduler/scheduler_config.json`"
                " file"
            )
            deprecate("steps_offset!=1", "1.0.0", deprecation_message, standard_warn=False)
            new_config = dict(scheduler.config)
            new_config["steps_offset"] = 1
            scheduler._internal_dict = FrozenDict(new_config)

        if hasattr(scheduler.config, "clip_sample") and scheduler.config.clip_sample is True:
            deprecation_message = (
                f"The configuration file of this scheduler: {scheduler} has not set the configuration `clip_sample`."
                " `clip_sample` should be set to False in the configuration file. Please make sure to update the"
                " config accordingly as not setting `clip_sample` in the config might lead to incorrect results in"
                " future versions. If you have downloaded this checkpoint from the Hugging Face Hub, it would be very"
                " nice if you could open a Pull request for the `scheduler/scheduler_config.json` file"
            )
            deprecate("clip_sample not set", "1.0.0", deprecation_message, standard_warn=False)
            new_config = dict(scheduler.config)
            new_config["clip_sample"] = False
            scheduler._internal_dict = FrozenDict(new_config)

        is_unet_version_less_0_9_0 = hasattr(unet.config, "_diffusers_version") and version.parse(
            version.parse(unet.config._diffusers_version).base_version
        ) < version.parse("0.9.0.dev0")
        is_unet_sample_size_less_64 = hasattr(unet.config, "sample_size") and unet.config.sample_size < 64
        if is_unet_version_less_0_9_0 and is_unet_sample_size_less_64:
            deprecation_message = (
                "The configuration file of the unet has set the default `sample_size` to smaller than"
                " 64 which seems highly unlikely. If your checkpoint is a fine-tuned version of any of the"
                " following: \n- CompVis/stable-diffusion-v1-4 \n- CompVis/stable-diffusion-v1-3 \n-"
                " CompVis/stable-diffusion-v1-2 \n- CompVis/stable-diffusion-v1-1 \n- runwayml/stable-diffusion-v1-5"
                " \n- runwayml/stable-diffusion-inpainting \n you should change 'sample_size' to 64 in the"
                " configuration file. Please make sure to update the config accordingly as leaving `sample_size=32`"
                " in the config might lead to incorrect results in future versions. If you have downloaded this"
                " checkpoint from the Hugging Face Hub, it would be very nice if you could open a Pull request for"
                " the `unet/config.json` file"
            )
            deprecate("sample_size<64", "1.0.0", deprecation_message, standard_warn=False)
            new_config = dict(unet.config)
            new_config["sample_size"] = 64
            unet._internal_dict = FrozenDict(new_config)

        self.register_modules(
            vae=vae,
            audio_encoder=audio_encoder,
            unet=unet,
            scheduler=scheduler,
        )

        self.vae_scale_factor = 2 ** (len(self.vae.config.block_out_channels) - 1)

        self.set_progress_bar_config(desc="Steps")

    def enable_vae_slicing(self):
        self.vae.enable_slicing()

    def disable_vae_slicing(self):
        self.vae.disable_slicing()

    @property
    def _execution_device(self):
        if self.device != torch.device("meta") or not hasattr(self.unet, "_hf_hook"):
            return self.device
        for module in self.unet.modules():
            if (
                hasattr(module, "_hf_hook")
                and hasattr(module._hf_hook, "execution_device")
                and module._hf_hook.execution_device is not None
            ):
                return torch.device(module._hf_hook.execution_device)
        return self.device

    def _unet_forward(self, unet_input, t, audio_embeds, do_classifier_free_guidance):
        # Batched CFG (uncond+cond in one pass) is fastest but peaks near the 12 GB limit at 512px.
        # On OOM fall back to one CFG half per pass, and stay there for the rest of the render.
        if do_classifier_free_guidance and not getattr(self, "_split_cfg", False):
            try:
                return self.unet(unet_input, t, encoder_hidden_states=audio_embeds).sample
            except torch.cuda.OutOfMemoryError:
                torch.cuda.empty_cache()
                self._split_cfg = True
                # DeepCache keeps one cached feature per block, so split passes would feed the
                # cond half's features to the uncond half on skip steps. Turn it off.
                helper = getattr(self, "deepcache_helper", None)
                if helper is not None:
                    helper.disable()
                    self.deepcache_helper = None
                print("[lipsync] CUDA OOM in batched CFG -> split CFG passes, DeepCache off", flush=True)
        if not do_classifier_free_guidance:
            return self.unet(unet_input, t, encoder_hidden_states=audio_embeds).sample
        embeds = audio_embeds.chunk(2) if audio_embeds is not None else (None, None)
        halves = [
            self.unet(x, t, encoder_hidden_states=e).sample
            for x, e in zip(unet_input.chunk(2), embeds)
        ]
        return torch.cat(halves)

    def decode_latents(self, latents):
        latents = latents / self.vae.config.scaling_factor + self.vae.config.shift_factor
        latents = rearrange(latents, "b c f h w -> (b f) c h w")
        decoded_latents = self.vae.decode(latents).sample
        return decoded_latents

    def prepare_extra_step_kwargs(self, generator, eta):
        # prepare extra kwargs for the scheduler step, since not all schedulers have the same signature
        # eta (η) is only used with the DDIMScheduler, it will be ignored for other schedulers.
        # eta corresponds to η in DDIM paper: https://arxiv.org/abs/2010.02502
        # and should be between [0, 1]

        accepts_eta = "eta" in set(inspect.signature(self.scheduler.step).parameters.keys())
        extra_step_kwargs = {}
        if accepts_eta:
            extra_step_kwargs["eta"] = eta

        # check if the scheduler accepts generator
        accepts_generator = "generator" in set(inspect.signature(self.scheduler.step).parameters.keys())
        if accepts_generator:
            extra_step_kwargs["generator"] = generator
        return extra_step_kwargs

    def check_inputs(self, height, width, callback_steps):
        assert height == width, "Height and width must be equal"

        if height % 8 != 0 or width % 8 != 0:
            raise ValueError(f"`height` and `width` have to be divisible by 8 but are {height} and {width}.")

        if (callback_steps is None) or (
            callback_steps is not None and (not isinstance(callback_steps, int) or callback_steps <= 0)
        ):
            raise ValueError(
                f"`callback_steps` has to be a positive integer but is {callback_steps} of type"
                f" {type(callback_steps)}."
            )

    def prepare_latents(self, num_frames, num_channels_latents, height, width, dtype, device, generator):
        shape = (
            1,
            num_channels_latents,
            1,
            height // self.vae_scale_factor,
            width // self.vae_scale_factor,
        )  # (b, c, f, h, w)
        rand_device = "cpu" if device.type == "mps" else device
        latents = torch.randn(shape, generator=generator, device=rand_device, dtype=dtype).to(device)
        latents = latents.repeat(1, 1, num_frames, 1, 1)

        # scale the initial noise by the standard deviation required by the scheduler
        latents = latents * self.scheduler.init_noise_sigma
        return latents

    def prepare_mask_latents(
        self, mask, masked_image, height, width, dtype, device, generator, do_classifier_free_guidance
    ):
        # resize the mask to latents shape as we concatenate the mask to the latents
        # we do that before converting to dtype to avoid breaking in case we're using cpu_offload
        # and half precision
        mask = torch.nn.functional.interpolate(
            mask, size=(height // self.vae_scale_factor, width // self.vae_scale_factor)
        )
        masked_image = masked_image.to(device=device, dtype=dtype)

        # encode the mask image into latents space so we can concatenate it to the latents
        masked_image_latents = self.vae.encode(masked_image).latent_dist.sample(generator=generator)
        masked_image_latents = (masked_image_latents - self.vae.config.shift_factor) * self.vae.config.scaling_factor

        # aligning device to prevent device errors when concating it with the latent model input
        masked_image_latents = masked_image_latents.to(device=device, dtype=dtype)
        mask = mask.to(device=device, dtype=dtype)

        # assume batch size = 1
        mask = rearrange(mask, "f c h w -> 1 c f h w")
        masked_image_latents = rearrange(masked_image_latents, "f c h w -> 1 c f h w")

        mask = torch.cat([mask] * 2) if do_classifier_free_guidance else mask
        masked_image_latents = (
            torch.cat([masked_image_latents] * 2) if do_classifier_free_guidance else masked_image_latents
        )
        return mask, masked_image_latents

    def prepare_image_latents(self, images, device, dtype, generator, do_classifier_free_guidance):
        images = images.to(device=device, dtype=dtype)
        image_latents = self.vae.encode(images).latent_dist.sample(generator=generator)
        image_latents = (image_latents - self.vae.config.shift_factor) * self.vae.config.scaling_factor
        image_latents = rearrange(image_latents, "f c h w -> 1 c f h w")
        image_latents = torch.cat([image_latents] * 2) if do_classifier_free_guidance else image_latents

        return image_latents

    def set_progress_bar_config(self, **kwargs):
        if not hasattr(self, "_progress_bar_config"):
            self._progress_bar_config = {}
        self._progress_bar_config.update(kwargs)

    @staticmethod
    def paste_surrounding_pixels_back(decoded_latents, pixel_values, masks, device, weight_dtype):
        # Paste the surrounding pixels back, because we only want to change the mouth region
        pixel_values = pixel_values.to(device=device, dtype=weight_dtype)
        masks = masks.to(device=device, dtype=weight_dtype)
        combined_pixel_values = decoded_latents * masks + pixel_values * (1 - masks)
        return combined_pixel_values

    @staticmethod
    def pixel_values_to_images(pixel_values: torch.Tensor):
        pixel_values = rearrange(pixel_values, "f c h w -> f h w c")
        pixel_values = (pixel_values / 2 + 0.5).clamp(0, 1)
        images = (pixel_values * 255).to(torch.uint8)
        images = images.cpu().numpy()
        return images

    def affine_transform_video(self, video_frames: np.ndarray):
        faces = []
        boxes = []
        affine_matrices = []
        print(f"Affine transforming {len(video_frames)} faces...")
        for frame in tqdm.tqdm(video_frames):
            face, box, affine_matrix = self.image_processor.affine_transform(frame)
            faces.append(face)
            boxes.append(box)
            affine_matrices.append(affine_matrix)

        faces = torch.stack(faces)
        return faces, boxes, affine_matrices

    def restore_video(self, faces: torch.Tensor, video_frames: np.ndarray, boxes: list, affine_matrices: list):
        video_frames = video_frames[: len(faces)]
        out_frames = []
        print(f"Restoring {len(faces)} faces...")
        for index, face in enumerate(tqdm.tqdm(faces)):
            x1, y1, x2, y2 = boxes[index]
            height = int(y2 - y1)
            width = int(x2 - x1)
            face = torchvision.transforms.functional.resize(
                face, size=(height, width), interpolation=transforms.InterpolationMode.BICUBIC, antialias=True
            )
            out_frame = self.image_processor.restorer.restore_img(video_frames[index], face, affine_matrices[index])
            out_frames.append(out_frame)
        return np.stack(out_frames, axis=0)

    def loop_video(self, whisper_chunks: list, video_frames: np.ndarray,
                   faces=None, boxes=None, affine_matrices=None):
        # `faces`/`boxes`/`affine_matrices` may be supplied from an avatar precompute cache
        # (precompute_avatar.py) to SKIP the per-frame insightface detect+align here. When they
        # are None we fall back to computing them (original behaviour). They cover the full avatar
        # video 1:1; the loop/trim below applies identically to cached or freshly-computed data.
        precomputed = faces is not None
        # If the audio is longer than the video, we need to loop the video
        if len(whisper_chunks) > len(video_frames):
            if not precomputed:
                faces, boxes, affine_matrices = self.affine_transform_video(video_frames)
            num_loops = math.ceil(len(whisper_chunks) / len(video_frames))
            loop_video_frames = []
            loop_faces = []
            loop_boxes = []
            loop_affine_matrices = []
            # Forward-only loop (never reverse — reversed playback looks unnatural for a
            # talking head). Normally unreached: gradio pre-extends the video smoothly so the
            # else-branch is taken; this is a safety net if preprocessing is skipped.
            for i in range(num_loops):
                loop_video_frames.append(video_frames)
                loop_faces.append(faces)
                loop_boxes += boxes
                loop_affine_matrices += affine_matrices

            video_frames = np.concatenate(loop_video_frames, axis=0)[: len(whisper_chunks)]
            faces = torch.cat(loop_faces, dim=0)[: len(whisper_chunks)]
            boxes = loop_boxes[: len(whisper_chunks)]
            affine_matrices = loop_affine_matrices[: len(whisper_chunks)]
        else:
            video_frames = video_frames[: len(whisper_chunks)]
            if not precomputed:
                faces, boxes, affine_matrices = self.affine_transform_video(video_frames)
            else:
                faces = faces[: len(whisper_chunks)]
                boxes = boxes[: len(whisper_chunks)]
                affine_matrices = affine_matrices[: len(whisper_chunks)]

        return video_frames, faces, boxes, affine_matrices

    @staticmethod
    def count_whisper_chunks(feature_len: int, fps: int) -> int:
        """Number of output frames the audio drives, WITHOUT materializing the chunk list.
        Mirrors Audio2Feature.feature2chunks exactly (append-then-break => +1 boundary)."""
        multiplier = 50.0 / fps
        i = 0
        n = 0
        while True:
            start_idx = int(i * multiplier)
            n += 1
            i += 1
            if start_idx > feature_len:
                break
        return n

    @torch.inference_mode()
    def __call__(
        self,
        video_path: str,
        audio_path: str,
        video_out_path: str,
        num_frames: int = 16,
        video_fps: int = 25,
        audio_sample_rate: int = 16000,
        height: Optional[int] = None,
        width: Optional[int] = None,
        num_inference_steps: int = 20,
        guidance_scale: float = 1.5,
        weight_dtype: Optional[torch.dtype] = torch.float16,
        eta: float = 0.0,
        mask_image_path: str = "latentsync/utils/mask.png",
        temp_dir: str = "temp",
        generator: Optional[Union[torch.Generator, List[torch.Generator]]] = None,
        callback: Optional[Callable[[int, int, torch.FloatTensor], None]] = None,
        callback_steps: Optional[int] = 1,
        precomputed_faces=None,
        precomputed_boxes=None,
        precomputed_affine_matrices=None,
        chunk_overlap: int = 4,
        **kwargs,
    ):
        is_train = self.unet.training
        self.unet.eval()

        check_ffmpeg_installed()

        # 0. Define call parameters
        device = self._execution_device
        mask_image = load_fixed_mask(height, mask_image_path)
        # ONE ImageProcessor for the whole run: affine_transform's smoothing (align_warp_face
        # smooth=True) carries a sequential EMA state (p_bias). Detecting faces chunk-by-chunk in
        # global frame order through THIS instance reproduces the all-at-once result bit-for-bit;
        # re-instantiating or going out of order would diverge.
        self.image_processor = ImageProcessor(height, device="cuda", mask_image=mask_image)
        self.set_progress_bar_config(desc=f"Sample frames: {num_frames}")

        # 1. Default height and width to unet
        height = height or self.unet.config.sample_size * self.vae_scale_factor
        width = width or self.unet.config.sample_size * self.vae_scale_factor

        # 2. Check inputs
        self.check_inputs(height, width, callback_steps)

        # here `guidance_scale` is defined analog to the guidance weight `w` of equation (2)
        # of the Imagen paper: https://arxiv.org/pdf/2205.11487.pdf . `guidance_scale = 1`
        # corresponds to doing no classifier free guidance.
        do_classifier_free_guidance = guidance_scale > 1.0

        # 3. set timesteps
        self.scheduler.set_timesteps(num_inference_steps, device=device)

        # 4. Prepare extra step kwargs.
        extra_step_kwargs = self.prepare_extra_step_kwargs(generator, eta)

        whisper_feature = self.audio_encoder.audio2feat(audio_path)
        # Number of output frames (audio-driven). We DON'T materialize whisper_chunks (a list with
        # one entry per frame would be ~20GB for a 3h clip); each chunk's features are sliced on
        # demand below via get_sliced_feature — bit-identical to feature2chunks.
        num_audio_frames = self.count_whisper_chunks(len(whisper_feature), video_fps)

        audio_samples = read_audio(audio_path)

        num_channels_latents = self.vae.config.latent_channels

        # STREAMING latents (constraint #2): the original prepare_latents draws ONE frame of noise
        # and repeats it across all frames, so every chunk slice is the same noise. Draw it once
        # here (seeded generator, before the loop so generator-consumption order matches), then
        # rebuild each chunk's latents by repeating to the chunk length and scaling by init_sigma.
        noise_shape = (1, num_channels_latents, 1, height // self.vae_scale_factor, width // self.vae_scale_factor)
        rand_device = "cpu" if device.type == "mps" else device
        base_noise = torch.randn(noise_shape, generator=generator, device=rand_device, dtype=weight_dtype).to(device)
        init_noise_sigma = self.scheduler.init_noise_sigma

        chunk_overlap = max(0, min(int(chunk_overlap), num_frames // 2))
        chunk_stride = num_frames - chunk_overlap
        chunk_starts = list(range(0, num_audio_frames, chunk_stride))
        print(f"Temporal chunks: {num_frames} frames, overlap={chunk_overlap}, stride={chunk_stride}")

        # --- decide TRIM vs LOOP, and set up the per-chunk frame/face source ---------------------
        # The original frames (for restore) always come from the 25fps-normalized input. Written to
        # a STABLE dir (temp_in/) distinct from the output temp_dir so it survives the whole loop.
        precomputed = precomputed_faces is not None
        normalized_path = normalize_video_25fps(video_path)
        video_len = count_video_frames(normalized_path)
        loop_mode = num_audio_frames > video_len

        loop_base = None  # filled for LOOP mode: (frames, faces, boxes, affines) over the short base
        if loop_mode:
            # Audio longer than video. The base video is SHORTER than the audio, so detecting/holding
            # its faces once is bounded; we then forward-loop (g % video_len) exactly like loop_video.
            base_frames = read_video(normalized_path, use_decord=False)
            if precomputed:
                base_faces = precomputed_faces
                base_boxes = list(precomputed_boxes)
                base_affines = list(precomputed_affine_matrices)
            else:
                base_faces, base_boxes, base_affines = self.affine_transform_video(base_frames)
            loop_base = (base_frames, base_faces, base_boxes, base_affines)

        # streaming frame reader for TRIM mode (sequential, constant RAM). precomputed faces cover
        # the video 1:1 (avatar cache, bounded) and are sliced per chunk below.
        chunk_reader = None
        cache_frames = None
        cache_faces = None
        cache_boxes = []
        cache_affines = []
        cache_start = 0
        if not loop_mode:
            chunk_reader = read_video_chunks(normalized_path, chunk_size=num_frames)

        def _trim_source_window(global_start, chunk_len):
            """Return a sequential source window while retaining only the overlap in RAM."""
            nonlocal cache_frames, cache_faces, cache_boxes, cache_affines, cache_start
            wanted_end = global_start + chunk_len
            while cache_start + (0 if cache_frames is None else len(cache_frames)) < wanted_end:
                new_frames = next(chunk_reader)
                if precomputed:
                    new_start = cache_start + (0 if cache_frames is None else len(cache_frames))
                    new_end = new_start + len(new_frames)
                    new_faces = precomputed_faces[new_start:new_end]
                    new_boxes = list(precomputed_boxes[new_start:new_end])
                    new_affines = list(precomputed_affine_matrices[new_start:new_end])
                else:
                    fl, new_boxes, new_affines = [], [], []
                    for frame in new_frames:
                        face, box, affine = self.image_processor.affine_transform(frame)
                        fl.append(face); new_boxes.append(box); new_affines.append(affine)
                    new_faces = torch.stack(fl)
                cache_frames = new_frames if cache_frames is None else np.concatenate([cache_frames, new_frames])
                cache_faces = new_faces if cache_faces is None else torch.cat([cache_faces, new_faces])
                cache_boxes.extend(new_boxes); cache_affines.extend(new_affines)
            off = global_start - cache_start
            end = off + chunk_len
            result = (cache_frames[off:end], cache_faces[off:end],
                      cache_boxes[off:end], cache_affines[off:end])
            # Frames before this window can never be requested again.
            if off > 0:
                cache_frames = cache_frames[off:]
                cache_faces = cache_faces[off:]
                cache_boxes = cache_boxes[off:]
                cache_affines = cache_affines[off:]
                cache_start = global_start
            return result

        def _run_chunk(faces_chunk, frames_chunk, boxes_chunk, affines_chunk, global_start, chunk_len):
            """Run diffusion + restore on one chunk; return restored RGB frames (np, chunk_len)."""
            if self.unet.add_audio_layer:
                feats = [
                    self.audio_encoder.get_sliced_feature(whisper_feature, vid_idx=g, fps=video_fps)[0]
                    for g in range(global_start, global_start + chunk_len)
                ]
                audio_embeds = torch.stack(feats).to(device, dtype=weight_dtype)
                if do_classifier_free_guidance:
                    null_audio_embeds = torch.zeros_like(audio_embeds)
                    audio_embeds = torch.cat([null_audio_embeds, audio_embeds])
            else:
                audio_embeds = None

            latents = base_noise.repeat(1, 1, chunk_len, 1, 1) * init_noise_sigma

            ref_pixel_values, masked_pixel_values, masks = self.image_processor.prepare_masks_and_masked_images(
                faces_chunk, affine_transform=False
            )
            mask_latents, masked_image_latents = self.prepare_mask_latents(
                masks, masked_pixel_values, height, width, weight_dtype, device, generator, do_classifier_free_guidance
            )
            ref_latents = self.prepare_image_latents(
                ref_pixel_values, device, weight_dtype, generator, do_classifier_free_guidance
            )

            # Reset scheduler state for each chunk — stateful schedulers (e.g. DPMSolverMultistep
            # track step_index/model_outputs) break on the 2nd chunk otherwise; idempotent for DDIM.
            self.scheduler.set_timesteps(num_inference_steps, device=device)
            timesteps = self.scheduler.timesteps

            num_warmup_steps = len(timesteps) - num_inference_steps * self.scheduler.order
            with self.progress_bar(total=num_inference_steps) as progress_bar:
                for j, t in enumerate(timesteps):
                    unet_input = torch.cat([latents] * 2) if do_classifier_free_guidance else latents
                    unet_input = self.scheduler.scale_model_input(unet_input, t)
                    unet_input = torch.cat([unet_input, mask_latents, masked_image_latents, ref_latents], dim=1)
                    noise_pred = self._unet_forward(unet_input, t, audio_embeds, do_classifier_free_guidance)
                    if do_classifier_free_guidance:
                        noise_pred_uncond, noise_pred_audio = noise_pred.chunk(2)
                        noise_pred = noise_pred_uncond + guidance_scale * (noise_pred_audio - noise_pred_uncond)
                    latents = self.scheduler.step(noise_pred, t, latents, **extra_step_kwargs).prev_sample
                    if j == len(timesteps) - 1 or ((j + 1) > num_warmup_steps and (j + 1) % self.scheduler.order == 0):
                        progress_bar.update()
                        if callback is not None and j % callback_steps == 0:
                            callback(j, t, latents)

            decoded_latents = self.decode_latents(latents)
            decoded_latents = self.paste_surrounding_pixels_back(
                decoded_latents, ref_pixel_values, 1 - masks, device, weight_dtype
            )
            # chunk-local restore: index 0 == this chunk's first frame
            restored = self.restore_video(decoded_latents, frames_chunk, boxes_chunk, affines_chunk)
            del audio_embeds, latents, mask_latents, masked_image_latents, ref_latents, decoded_latents
            del ref_pixel_values, masked_pixel_values, masks
            return restored

        # --- streaming output writer (constraint #4: distinct path from normalized input) --------
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir)
        os.makedirs(temp_dir, exist_ok=True)
        synced_path = os.path.join(temp_dir, "synced.mp4")
        import imageio

        writer = imageio.get_writer(
            synced_path, fps=video_fps, codec="libx264", macro_block_size=None,
            ffmpeg_params=["-crf", "13"], ffmpeg_log_level="error",
        )

        total_written = 0
        pending = None

        def _prep_chunk(global_start, chunk_len):
            if loop_mode:
                base_frames, base_faces, base_boxes, base_affines = loop_base
                idxs = [(global_start + k) % video_len for k in range(chunk_len)]
                return (base_frames[idxs], base_faces[idxs],
                        [base_boxes[j] for j in idxs], [base_affines[j] for j in idxs])
            return _trim_source_window(global_start, chunk_len)

        try:
            with ThreadPoolExecutor(max_workers=1) as prefetcher:
                if chunk_starts:
                    current_start = chunk_starts[0]
                    current_len = min(num_frames, num_audio_frames - current_start)
                    current_future = prefetcher.submit(_prep_chunk, current_start, current_len)
                    next_index = 1

                    while True:
                        if CANCEL.is_set():
                            raise LatentSyncCancelled("cancelled by user")
                        frames_chunk, faces_chunk, boxes_chunk, affines_chunk = current_future.result()

                        # Start preparing N+1 before GPU inference for N. Frame decoding,
                        # cache slicing and (without an avatar cache) face alignment now
                        # overlap the current UNet pass without changing temporal order.
                        next_future = None
                        next_start = None
                        next_len = None
                        if next_index < len(chunk_starts):
                            next_start = chunk_starts[next_index]
                            next_len = min(num_frames, num_audio_frames - next_start)
                            next_future = prefetcher.submit(_prep_chunk, next_start, next_len)

                        restored = _run_chunk(faces_chunk, frames_chunk, boxes_chunk, affines_chunk, current_start, current_len)

                        if pending is None:
                            pending = restored
                        else:
                            ov = min(chunk_overlap, len(pending), len(restored))
                            if ov:
                                for frame in pending[:-ov]:
                                    writer.append_data(frame)
                                total_written += len(pending) - ov
                                # Cosine crossfade hides the independent diffusion-window boundary.
                                phase = np.arange(1, ov + 1, dtype=np.float32) / (ov + 1)
                                w = (0.5 - 0.5 * np.cos(np.pi * phase))[:, None, None, None]
                                blended = np.clip(pending[-ov:] * (1.0 - w) + restored[:ov] * w, 0, 255).astype(np.uint8)
                                pending = np.concatenate([blended, restored[ov:]], axis=0)
                            else:
                                for frame in pending:
                                    writer.append_data(frame)
                                total_written += len(pending)
                                pending = restored

                        del restored, faces_chunk, frames_chunk

                        if next_future is None:
                            break
                        current_start = next_start
                        current_len = next_len
                        current_future = next_future
                        next_index += 1

                if pending is not None:
                    for frame in pending:
                        writer.append_data(frame)
                    total_written += len(pending)
        except Exception:
            writer.close()
            if os.path.exists(synced_path):
                os.remove(synced_path)
            raise

        writer.close()

        # trim audio to the total number of written frames (constraint #6)
        audio_samples_remain_length = int(total_written / video_fps * audio_sample_rate)
        audio_samples = audio_samples[:audio_samples_remain_length].cpu().numpy()

        if is_train:
            self.unet.train()

        sf.write(os.path.join(temp_dir, "audio.wav"), audio_samples, audio_sample_rate)

        # Targeted average bitrate instead of CRF (see musetalk_render_server.py for why):
        # -b:v ~2.9Mbps average, -maxrate/-bufsize cap peaks at 3.2Mbps, staying in 2.5-3Mbps.
        command = (
            f"ffmpeg -y -loglevel error -nostdin -i {synced_path} -i {os.path.join(temp_dir, 'audio.wav')} "
            f"-c:v libx264 -b:v 2900k -maxrate 3200k -bufsize 3200k -c:a aac -q:a 0 {video_out_path}"
        )
        subprocess.run(command, shell=True)
