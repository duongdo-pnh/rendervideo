"""Wan-Animate-2 graph and segment chaining (wan2/graph.py): the per-segment driver files must read exactly the
frames wan_animate2_test/run_chain.py read from the whole clip, and the prompt must be the validated one."""
import json
import os
import unittest
from pathlib import Path

from wan2 import graph as G

BLUEPRINT = Path("blueprints") / "Motion Transfer (Wan Animate 2 Distilled).json"


def run_chain_reads(total):
    """Driver frames each segment of run_chain.py's whole-file loop reads, and the driver frame of each kept output
    frame. WanAnimate2ToVideo seeks max(0, offset - 1) when continue_motion is given (nodes_wan.py)."""
    reads, kept, offset, done, seg, cont = [], [], 0, 0, 0, False
    while done < total:
        new = min(80 if cont else 81, total - done)
        length = new + (1 if cont else 0)
        length += (-(length - 1)) % 4
        seek = max(0, offset - 1) if cont else offset
        frames = list(range(seek, seek + length))
        reads.append(frames)
        kept += (frames[1:] if cont else frames)[:new]
        offset = offset + length if seg == 0 else offset - 1 + length
        done += new
        seg += 1
        cont = True
    return reads, kept


def comfy_dir():
    for d in (os.environ.get("WAN2_COMFY_DIR"),
              Path(__file__).resolve().parents[1] / "engines" / "Wan2" / "ComfyUI",
              Path.home() / ".local/share/byscom-render/engines/Wan2/ComfyUI"):
        if d and (Path(d) / BLUEPRINT).is_file():
            return Path(d)
    return None


class SegmentTests(unittest.TestCase):
    def test_lengths_match_run_chain(self):
        self.assertEqual([(s["new"], s["length"]) for s in G.segments(81)], [(81, 81)])
        self.assertEqual([(s["new"], s["length"]) for s in G.segments(300)], [(81, 81), (80, 81), (80, 81), (59, 61)])
        self.assertEqual([(s["new"], s["length"]) for s in G.segments(10)], [(10, 13)])
        self.assertEqual(len(G.segments(901)), 12)
        self.assertEqual(G.segments(0), [])

    def test_starts_offsets_and_cont(self):
        segs = G.segments(300)
        self.assertEqual([s["seg"] for s in segs], [0, 1, 2, 3])
        self.assertEqual([s["start"] for s in segs], [0, 80, 160, 240])
        self.assertEqual([s["offset"] for s in segs], [0, 1, 1, 1])
        self.assertEqual([s["cont"] for s in segs], [False, True, True, True])

    def test_per_segment_files_read_what_the_whole_file_run_read(self):
        for total in (1, 10, 80, 81, 82, 85, 161, 162, 300, 301, 901, 1800):
            reads, kept = run_chain_reads(total)
            segs = G.segments(total)
            self.assertEqual(len(segs), len(reads), total)
            out = []
            for s, whole in zip(segs, reads):
                file_frames = list(range(s["start"], s["start"] + s["length"]))
                seek = max(0, s["offset"] - 1) if s["cont"] else s["offset"]
                frames = file_frames[seek:seek + s["length"]]
                self.assertEqual(frames, whole, (total, s))
                out += (frames[1:] if s["cont"] else frames)[:s["new"]]
            self.assertEqual(out, kept)
            self.assertEqual(out, list(range(total)), total)  # every driver frame once, in order

    def test_lengths_are_4k_plus_1_and_count_matches(self):
        for total in range(1, 1000, 7):
            segs = G.segments(total)
            self.assertEqual(G.segment_count(total), len(segs), total)
            self.assertEqual(sum(s["new"] for s in segs), total)
            self.assertTrue(all((s["length"] - 1) % 4 == 0 for s in segs))
        self.assertEqual(G.segment_count(0), 0)

    def test_prefix_is_zero_padded_so_segments_sort(self):
        names = [G.segment_prefix("job_12", i) for i in range(12)]
        self.assertEqual(names[3], "job_12/s003")
        self.assertEqual(sorted(names), names)


class PromptTests(unittest.TestCase):
    def prompt(self, cont=None):
        return G.build_prompt("job_7/ref.png", "job_7/drive_s001.mp4", 688, 656, 81, 1 if cont else 0, cont,
                              seed=43, steps=6, prefix="job_7/s001")

    def test_first_segment_has_no_continue_motion(self):
        p = self.prompt()
        self.assertNotIn("cont", p)
        self.assertNotIn("continue_motion", p["614"]["inputs"])
        self.assertEqual(p["614"]["inputs"]["video_frame_offset"], 0)

    def test_continued_segment_gets_the_previous_last_frame(self):
        p = self.prompt(cont="job_7/last_000.png")
        self.assertEqual(p["cont"], {"class_type": "LoadImage", "inputs": {"image": "job_7/last_000.png"}})
        self.assertEqual(p["614"]["inputs"]["continue_motion"], ["cont", 0])
        self.assertEqual(p["614"]["inputs"]["video_frame_offset"], 1)

    def test_wiring(self):
        p = self.prompt()
        self.assertEqual(p["ref"]["inputs"]["image"], "job_7/ref.png")
        self.assertEqual(p["vid"]["inputs"]["file"], "job_7/drive_s001.mp4")
        self.assertEqual(p[G.SAMPLER_NODE]["inputs"]["noise_seed"], 43)
        self.assertEqual(p[G.SAMPLER_NODE]["class_type"], "SamplerCustom")
        self.assertEqual(p["618"]["inputs"]["steps"], 6)
        self.assertEqual(p[G.SAVE_NODE]["inputs"]["filename_prefix"], "job_7/s001")
        self.assertEqual(p["621"]["inputs"], {"model": ["606", 0], "device": "gpu", "dtype": "int4"})
        self.assertEqual(p["619"]["inputs"]["shift"], 5)
        self.assertEqual(p["620"]["inputs"]["sampler_name"], "lcm")
        self.assertEqual(p["618"]["inputs"]["scheduler"], "simple")
        self.assertEqual(p[G.SAMPLER_NODE]["inputs"]["cfg"], 1.0)
        for node in ("614", "617", "627"):
            ins = p[node]["inputs"]
            self.assertEqual((ins.get("width", ins.get("resize_type.width")),
                              ins.get("height", ins.get("resize_type.height"))), (688, 656))
        self.assertEqual(p["614"]["inputs"]["length"], 81)
        self.assertEqual(p["608"]["inputs"]["text"], G.NEGATIVE)
        self.assertEqual(G.build_prompt("r", "d", 64, 64, 5, 0, None, 1, 6, "x", cache_dtype="int8")["621"]
                         ["inputs"]["dtype"], "int8")

    def test_every_link_points_at_a_node_and_it_serialises(self):
        p = self.prompt(cont="c.png")
        for node in p.values():
            for v in node["inputs"].values():
                if isinstance(v, list):
                    self.assertIn(v[0], p)
        json.dumps(p)

    def test_models_match_the_adapters_required_files(self):
        from wan2 import adapter as wan2_adapter
        names = {f.parent.name: f.name for f in wan2_adapter.REQUIRED_FILES if f.parent.parent.name == "wan-animate-2"}
        if not names:
            self.skipTest("wan2_adapter does not list the Wan-Animate-2 models")
        self.assertEqual(names, G.MODEL_FILES)
        p = self.prompt()
        self.assertEqual((p["606"]["inputs"]["unet_name"], p["607"]["inputs"]["clip_name"],
                          p["610"]["inputs"]["clip_name"], p["611"]["inputs"]["vae_name"]),
                         (G.UNET, G.CLIP, G.CLIP_VISION, G.VAE))

    def test_presets(self):
        self.assertEqual(set(G.PRESET_STEPS), {"fast", "balanced", "natural", "natural_light"})
        self.assertEqual(set(G.PRESET_STEPS.values()), {6})


class BlueprintTests(unittest.TestCase):
    """Against the pinned ComfyUI checkout, when it is installed here."""

    def setUp(self):
        d = comfy_dir()
        if d is None:
            self.skipTest("ComfyUI checkout not installed")
        graph = json.loads((d / BLUEPRINT).read_text())["definitions"]["subgraphs"][0]
        self.nodes = {str(n["id"]): n for n in graph["nodes"]}

    def test_negative_prompt_is_the_blueprints(self):
        self.assertEqual(G.NEGATIVE, self.nodes["608"]["widgets_values"][0])

    def test_models_and_sampling_are_the_blueprints(self):
        w = {k: self.nodes[k]["widgets_values"] for k in ("606", "607", "610", "611", "619", "620", "618")}
        self.assertEqual(w["606"][0], G.UNET)
        self.assertEqual(w["607"][:2], [G.CLIP, "wan"])
        self.assertEqual(w["610"][0], G.CLIP_VISION)
        self.assertEqual(w["611"][0], G.VAE)
        self.assertEqual(w["619"][0], G.SHIFT)
        self.assertEqual(w["620"][0], G.SAMPLER)
        self.assertEqual(w["618"][0], G.SCHEDULER)
        p = G.build_prompt("r", "d", 64, 64, 5, 0, None, 1, 6, "x")
        for node_id, node in p.items():
            if node_id in self.nodes:
                self.assertEqual(node["class_type"], self.nodes[node_id]["type"], node_id)


if __name__ == "__main__":
    unittest.main()
