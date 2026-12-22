"""Time limit for rendering ONE video, per engine and per GPU card.

limit = FACTOR x (average render seconds per second of video) x the video's length,
kept within [MIN_SECONDS, MAX_SECONDS].

The average is learned on this machine: the last HISTORY successful renders of the same engine
on the same GPU model (database.render_rates). Until MIN_SAMPLES exist, DEFAULT_RATE is used:
measured on an RTX 3090 (24 GB), doubled on cards under LOW_VRAM_GIB, which run the low-VRAM paths.
"""
from dataclasses import dataclass

FACTOR = 3.0                 # a video may take up to 3x the average before it counts as stuck
MIN_SECONDS = 30 * 60        # short videos: room for server start, avatar cache, FireRed (~8.5 min)
MAX_SECONDS = 6 * 3600
FALLBACK_SECONDS = 2 * 3600  # the video's length could not be read
HISTORY = 30
MIN_SAMPLES = 5

# Render seconds per second of video, RTX 3090. Measured averages: MuseTalk ~5, TBDub ~6.5,
# LatentSync ~25, wan2 ~10-12 min per 10 s of video (docs/WAN2_INTEGRATION_PLAN.md).
DEFAULT_RATE = {"musetalk": 6.0, "tbdub": 8.0, "latentsync": 30.0, "wan2": 75.0}
UNKNOWN_ENGINE_RATE = 30.0
LOW_VRAM_GIB = 20
LOW_VRAM_SLOWDOWN = 2.0  # RTX 3080 / 3080 Ti: TBDub up to ~2x slower, LatentSync with VAE slicing


@dataclass(frozen=True)
class RenderLimit:
    seconds: int
    rate: float      # render seconds per video second the limit was built from
    source: str      # where the rate came from, for the worker log

    def describe(self, media_seconds):
        return (f"max {self.seconds // 60}min = {FACTOR:g} x {self.rate:.1f}s/s x {media_seconds:.0f}s "
                f"video ({self.source})")


def default_rate(engine, vram_gib):
    rate = DEFAULT_RATE.get(engine, UNKNOWN_ENGINE_RATE)
    if 0 < vram_gib < LOW_VRAM_GIB:
        rate *= LOW_VRAM_SLOWDOWN
    return rate


def compute(engine, media_seconds, gpu_name, vram_gib, history_rates):
    """history_rates: render seconds per video second of recent successful renders, same engine and GPU."""
    if not media_seconds or media_seconds <= 0:
        return RenderLimit(FALLBACK_SECONDS, 0.0, "không đọc được độ dài video")
    rates = [r for r in history_rates if r and r > 0]
    if len(rates) >= MIN_SAMPLES:
        rate = sum(rates) / len(rates)
        source = f"TB {len(rates)} video {engine} trên {gpu_name or 'GPU này'}"
    else:
        rate = default_rate(engine, vram_gib)
        source = (f"mặc định {engine}, {gpu_name or 'GPU ?'} {vram_gib:.0f} GB "
                  f"(mới có {len(rates)}/{MIN_SAMPLES} video đo)")
    seconds = int(min(MAX_SECONDS, max(MIN_SECONDS, FACTOR * rate * media_seconds)))
    return RenderLimit(seconds, rate, source)
