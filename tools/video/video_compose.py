"""Video composition tool — FFmpeg + Remotion + HyperFrames (runtime-aware).

Pipeline-facing orchestration surface for composition. Takes `edit_decisions`,
`asset_manifest`, and audio, and delegates to the technical runtime chosen
at proposal stage.

Routing is driven by `edit_decisions.render_runtime` (locked at proposal):

- `remotion`   → React-based frame-accurate render via `npx remotion render`.
                 Handles the existing scene-component stack, word-level captions,
                 TalkingHead/CinematicRenderer. Current default.
- `hyperframes` → HTML/CSS/GSAP render via `hyperframes_compose`.
                 Handles kinetic typography, product promos, website-to-video,
                 registry blocks. Added in the parallel-runtime initiative.
- `ffmpeg`     → FFmpeg concat/trim. Used only for simple video cuts without
                 composition, or when the approved path explicitly names FFmpeg.

Authoring mode is orthogonal to runtime. Setting
`edit_decisions.composition_mode = "atelier"` (or `renderer_family="bespoke"`)
means the composition is hand-authored rather than assembled from stock scene
components. Runtime still wins first: HyperFrames atelier routes through
`hyperframes_compose`, FFmpeg stays FFmpeg-only, and only Remotion atelier uses
`_render_via_atelier` for a project-local Remotion entry that bypasses the
cut-schema and stock scene-type registry.

Silent runtime swaps are forbidden by governance. If the chosen runtime is
unavailable or fails, this tool surfaces a structured blocker and waits for
the agent to re-ask the user rather than substituting a different engine.
"""

from __future__ import annotations

import contextlib
import json
import hashlib
import logging
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

from lib import polish_filters
from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    RetryPolicy,
    ResumeSupport,
    ToolResult,
    ToolStability,
    ToolTier,
)


# Integrated-loudness floor for delivery. Well below any broadcast target
# (-16..-23 LUFS) so it only trips on genuinely under-level programme audio.
LUFS_DELIVERY_FLOOR = -40.0

# Digital-silence floor. Below this the mix provably carries no audible
# programme audio; between this and the -40 dB narration heuristic, volume
# alone cannot distinguish quiet narration from a bed — indeterminate.
SILENCE_FLOOR_DB = -60.0


# The producing tool corroborates a cut's declared `provenance`. `footage_library`
# is the only ingest that stamps `ClipRecord.identity_locked=True` (the operator's
# own pool); `cutaway_gen` is the only producer of generated frames, and stamps
# `provenance: "ai_generated"` on what it returns. Anything else — stock, a
# hand-placed file — declares its own provenance with nothing to check it against,
# which is why this map is consulted rather than required.
PROVENANCE_BY_SOURCE_TOOL = {
    "footage_library": "operator_footage",
    "cutaway_gen": "ai_generated",
}


class VideoCompose(BaseTool):
    name = "video_compose"
    version = "0.1.0"
    tier = ToolTier.CORE
    capability = "video_post"
    provider = "ffmpeg"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.DETERMINISTIC

    dependencies = ["cmd:ffmpeg"]
    install_instructions = "Install FFmpeg: https://ffmpeg.org/download.html"
    agent_skills = ["remotion-best-practices", "remotion", "ffmpeg"]

    capabilities = [
        "compose_cuts",
        "burn_subtitles",
        "overlay_assets",
        "encode_profile",
        "remotion_render",
    ]

    input_schema = {
        "type": "object",
        "required": ["operation"],
        "properties": {
            "operation": {
                "type": "string",
                "enum": ["compose", "render", "remotion_render", "burn_subtitles", "overlay", "encode"],
                "description": (
                    "compose: low-level concat cuts + audio + subtitles. "
                    "render: high-level — resolves asset IDs, auto-routes to Remotion "
                    "for images/animations or FFmpeg for video-only. Preferred for compose-director. "
                    "remotion_render: render via Remotion (Node.js). "
                    "burn_subtitles: burn subtitle file into existing video. "
                    "overlay: composite overlays onto base video. "
                    "encode: re-encode to a target profile/codec."
                ),
            },
            "input_path": {"type": "string"},
            "output_path": {"type": "string"},
            "edit_decisions": {
                "type": "object",
                "description": "Full edit_decisions artifact (required for compose/render)",
            },
            "asset_manifest": {
                "type": "object",
                "description": (
                    "Full asset_manifest artifact (required for render). "
                    "Used to resolve asset IDs in cuts[].source to file paths."
                ),
            },
            "proposal_packet": {
                "type": "object",
                "description": (
                    "Full proposal_packet artifact. Optional but STRONGLY "
                    "recommended — when present, final_review compares "
                    "proposal_packet.production_plan.render_runtime against "
                    "edit_decisions.render_runtime and flags runtime_swap_detected. "
                    "Without it, runtime-swap detection falls back to checking "
                    "edit_decisions.metadata.proposal_render_runtime."
                ),
            },
            "scene_plan": {
                "type": ["array", "object"],
                "description": (
                    "Optional scene_plan artifact (or its scenes list). The "
                    "render pre-compose gate scores slideshow risk from these "
                    "scenes; without it the score is estimated from the cuts, "
                    "which carry no shot metadata."
                ),
            },
            "narration_transcript_path": {
                "type": "string",
                "description": (
                    "Path to a word-level transcript JSON (from `transcriber` "
                    "tool output). Optional but STRONGLY recommended: when "
                    "combined with script_path/script_text, final_review "
                    "runs transcript_comparison and catches TTS failures "
                    "like 'Chirp3-HD reads ... as the word dot'. Without "
                    "it, content-level audio bugs ship silently."
                ),
            },
            "script_path": {
                "type": "string",
                "description": (
                    "Path to the source narration script (plain text). "
                    "Used by transcript_comparison to diff against the "
                    "transcribed audio. Provide this OR script_text."
                ),
            },
            "script_text": {
                "type": "string",
                "description": (
                    "Inline source narration script. Used by "
                    "transcript_comparison when a file path is unavailable."
                ),
            },
            "subtitle_path": {"type": "string"},
            "subtitle_style": {
                "type": "object",
                "description": "ASS subtitle styling. Also extracted from edit_decisions.subtitles if not provided.",
                "properties": {
                    "font": {"type": "string", "default": "Arial"},
                    "font_size": {"type": "integer", "default": 24},
                    "primary_color": {"type": "string", "default": "&HFFFFFF"},
                    "outline_color": {"type": "string", "default": "&H000000"},
                    "outline_width": {"type": "number", "default": 2},
                    "margin_v": {"type": "integer", "default": 40},
                    "alignment": {"type": "integer", "default": 2},
                },
            },
            "overlays": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "asset_path": {"type": "string"},
                        "x": {"type": "number"},
                        "y": {"type": "number"},
                        "width": {"type": "number"},
                        "height": {"type": "number"},
                        "start_seconds": {"type": "number"},
                        "end_seconds": {"type": "number"},
                        "opacity": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                },
            },
            "audio_path": {"type": "string", "description": "Mixed audio to mux into output"},
            "audio_start_seconds": {
                "type": "number",
                "description": (
                    "In-point into audio_path, seconds. The bed is muxed from here "
                    "rather than from t=0 — a batch that cuts each reel to its own "
                    "window of one long track needs the bed to start at that window."
                ),
            },
            "profile": {
                "type": "string",
                "description": (
                    "Media profile name from media_profiles.py "
                    "(e.g. youtube_landscape, tiktok, instagram_reels). "
                    "Applied in render and encode operations."
                ),
            },
            "options": {
                "type": "object",
                "description": "Render options (used by the render operation)",
                "properties": {
                    "subtitle_burn": {"type": "boolean", "default": True},
                    "two_pass_encode": {"type": "boolean", "default": False},
                },
            },
            "batch_look": {
                "type": "object",
                "description": (
                    "Batch-wide picture look applied in the per-cut encode. One "
                    "setting shared by every reel of a sitting so they grade "
                    "identically. Names resolve against face_enhance.PRESETS and "
                    "color_grade.PROFILES; an operator_footage cut accepts "
                    "face_enhance presets only. OVERRIDE ONLY: the batch spine "
                    "carries the look (edit_decisions.batch_look, or "
                    "edit_decisions.metadata.batch_look) per spec §4.2, and that "
                    "is the copy the board and the audit trail can see. Pass it "
                    "here only for a one-off re-render at a different grade."
                ),
                "properties": {
                    "grade": {"type": "string"},
                    "grain": {"type": "integer", "minimum": 0},
                    "sharpen": {"type": "string"},
                },
            },
            "codec": {"type": "string", "default": "libx264"},
            "crf": {"type": "integer", "default": 23},
            "preset": {"type": "string", "default": "medium"},
            "remotion_timeout_ms": {
                "type": "integer",
                "description": (
                    "Remotion render timeout in milliseconds, passed through as "
                    "`--timeout` (governs headless-browser setup and delayRender). "
                    "Raise this when the browser is slow to start (e.g. restricted "
                    "networks). The subprocess timeout is widened to match."
                ),
            },
            "remotion_browser_executable": {
                "type": "string",
                "description": (
                    "Optional absolute path to a browser executable for Remotion "
                    "renders, passed through as `--browser-executable=<path>`. "
                    "Use when running on machines without bundled Chromium or "
                    "when a pinned enterprise browser binary is required."
                ),
            },
            "remotion_concurrency": {
                "type": "integer",
                "minimum": 1,
                "description": (
                    "Number of parallel browser tabs Remotion renders with, passed "
                    "through as `--concurrency`. Lower it (1-2) on low-memory "
                    "machines where the headless browser crashes mid-render."
                ),
            },
        },
    }

    resource_profile = ResourceProfile(
        cpu_cores=4, ram_mb=2048, vram_mb=0, disk_mb=5000, network_required=False
    )

    # Remotion scene types that trigger React-based rendering
    _REMOTION_COMPONENTS = [
        "text_card", "stat_card", "callout", "comparison",
        "progress", "chart", "bar_chart", "line_chart", "pie_chart", "kpi_grid",
    ]

    best_for = [
        "Final render for explainer and animation pipelines",
        "Image-to-video with spring animations (Remotion)",
        "Animated text cards, stat cards, charts (Remotion)",
        "Complex transitions between scenes (Remotion)",
        "Pure video concat and trim (FFmpeg)",
    ]
    retry_policy = RetryPolicy(max_retries=1, retryable_errors=["Conversion failed"])
    resume_support = ResumeSupport.FROM_START
    # Every top-level input execute() reads, declared or not: each one changes
    # the video, the cached result data, or whether a gate (strict,
    # skip_contrast) runs. output_path and remotion_timeout_ms do neither.
    idempotency_key_fields = [
        "operation", "input_path", "edit_decisions", "composition_data",
        "asset_manifest", "audio_path", "subtitle_path", "subtitle_style",
        "overlays", "codec", "crf", "preset", "profile", "output_profile",
        "options", "proposal_packet", "script_path", "script_text",
        "narration_transcript_path", "playbook", "playbook_name", "scene_plan",
        "quality", "fps", "workspace_path", "public_dir", "strict",
        "strict_check", "skip_contrast", "snapshots",
        "remotion_browser_executable", "remotion_concurrency",
        "batch_look", "audio_start_seconds",
    ]
    side_effects = ["writes video file to output_path"]
    user_visible_verification = [
        "Play the composed output and verify cuts, subtitles, and overlays",
    ]

    def _remotion_available(self) -> bool:
        """Check if Remotion rendering is available (requires npx + composer project + node_modules)."""
        import shutil as _shutil

        if not _shutil.which("npx"):
            return False
        composer_dir = Path(__file__).resolve().parent.parent.parent / "remotion-composer"
        if not composer_dir.exists() or not (composer_dir / "package.json").exists():
            return False
        # Check that node_modules are actually installed — without this,
        # npx remotion render will fail even though the project exists.
        if not (composer_dir / "node_modules").exists():
            return False
        return True

    def _ffmpeg_available(self) -> bool:
        """Check if the ffmpeg binary is actually resolvable on PATH."""
        import shutil as _shutil

        return bool(_shutil.which("ffmpeg"))

    def _hyperframes_available(self) -> bool:
        """Check if HyperFrames rendering is available.

        Delegates to the dedicated tool so the availability check stays in
        one place (node 22 floor, ffmpeg + npx on PATH).
        """
        try:
            from tools.video.hyperframes_compose import HyperFramesCompose
            return bool(HyperFramesCompose()._runtime_check()["runtime_available"])
        except Exception:
            return False

    def get_info(self) -> dict[str, Any]:
        """Extend base get_info to surface all available render runtimes.

        Preflight reports each runtime's availability separately so the agent
        can choose an appropriate `render_runtime` at proposal stage. Silent
        fallback between runtimes is forbidden.
        """
        info = super().get_info()
        ffmpeg_ok = self._ffmpeg_available()
        remotion_ok = self._remotion_available()
        hyperframes_ok = self._hyperframes_available()
        info["render_engines"] = {
            "ffmpeg": ffmpeg_ok,
            "remotion": remotion_ok,
            "hyperframes": hyperframes_ok,
        }
        # Backwards-compat alias — some proposal skills inspect this name.
        info["render_runtimes"] = info["render_engines"]

        if remotion_ok:
            info["remotion_components"] = self._REMOTION_COMPONENTS
            info["remotion_note"] = (
                "Remotion is available for React-based rendering. Use it for "
                "image-to-video with spring animations, animated text/stat cards, "
                "charts, callouts, comparisons, and word-level caption burn. "
                "Prefer Remotion over Ken Burns pan-and-zoom for explainer "
                "and motion-graphics pipelines that already use the scene-component stack."
            )
        else:
            composer_dir = Path(__file__).resolve().parent.parent.parent / "remotion-composer"
            if composer_dir.exists() and (composer_dir / "package.json").exists() and not (composer_dir / "node_modules").exists():
                info["remotion_note"] = (
                    "Remotion project exists but node_modules are NOT installed. "
                    "Run 'cd remotion-composer && npm install' to enable Remotion rendering."
                )
            else:
                info["remotion_note"] = (
                    "Remotion is NOT available (needs Node.js/npx + remotion-composer + node_modules)."
                )

        if hyperframes_ok:
            info["hyperframes_note"] = (
                "HyperFrames is available for HTML/CSS/GSAP composition. Use it "
                "for kinetic typography, product promos, launch reels, "
                "website-to-video, and registry-block-driven scenes. Consumed via "
                "'npx hyperframes' (npm package: 'hyperframes'). "
                "Before locking render_runtime='hyperframes' at the proposal stage, "
                "verify the runtime with `hyperframes_compose` operation='doctor' "
                "or `make hyperframes-doctor`. An 'available' flag from the runtime "
                "check means node + ffmpeg + the npm package all resolve; it does "
                "not guarantee a render will succeed on the first specific "
                "composition."
            )
        else:
            info["hyperframes_note"] = (
                "HyperFrames is NOT available. Requires Node.js >= 22, FFmpeg, "
                "npx on PATH, and the 'hyperframes' npm package to be resolvable. "
                "Run `make hyperframes-doctor` to see the specific missing piece, "
                "or call `hyperframes_compose` operation='doctor' directly."
            )

        # Governance note — agents and reviewers consume this.
        info["runtime_governance"] = (
            "render_runtime is locked at proposal stage and carried unchanged "
            "through edit_decisions. Silent swaps are forbidden. If the "
            "chosen runtime fails, surface a structured blocker and wait for "
            "user approval before switching."
        )
        return info

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        operation = inputs["operation"]
        start = time.time()

        try:
            if operation == "compose":
                # The identity gate's SECOND door. `_pre_compose_validation`
                # is reached from `_render` only, so the same artifact that
                # `render` refused — a relabelled operator clip, an unsafe look
                # on a locked face, a polish block under a non-ffmpeg runtime —
                # rendered here with no gate and no warning.
                #
                # Asked HERE and not inside `_compose`, because `_render`
                # reaches `_compose` (directly and via `_render_via_ffmpeg`)
                # having already validated: putting it there would ask the same
                # question twice on every render. One door, one gate, each.
                edit_decisions = inputs.get("edit_decisions")
                if edit_decisions:
                    gate = self._identity_blocks(
                        edit_decisions,
                        asset_manifest=inputs.get("asset_manifest"),
                        batch_look=self._resolve_batch_look(inputs, edit_decisions),
                    )
                    if gate:
                        return self._validation_failure(gate)
                result = self._compose(inputs)
            elif operation == "render":
                result = self._render(inputs)
            elif operation == "remotion_render":
                result = self._remotion_render(inputs)
            elif operation == "burn_subtitles":
                result = self._burn_subtitles(inputs)
            elif operation == "overlay":
                result = self._overlay(inputs)
            elif operation == "encode":
                result = self._encode(inputs)
            else:
                return ToolResult(success=False, error=f"Unknown operation: {operation}")
        except Exception as e:
            return ToolResult(success=False, error=str(e))

        result.duration_seconds = round(time.time() - start, 2)
        return result

    _IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".tif", ".webp"}

    @staticmethod
    def _is_image(path: Path) -> bool:
        """Check if a file is a still image (routes to Remotion, not FFmpeg)."""
        return path.suffix.lower() in VideoCompose._IMAGE_EXTENSIONS

    @staticmethod
    def _probe_source(path: Path) -> tuple[bool, tuple[int, int] | None]:
        """Both questions the per-cut encode asks of a source, in ONE ffprobe.

        1. Is there an audio stream? Many stock clips (especially from Pexels)
           ship with none; telling ffmpeg to transcode 0:a on such a file
           errors out, so the segment builder synthesizes silence instead and
           the concat segment layout stays consistent.
        2. What is the video's DISPLAY size? `polish_filters.scale_headroom`
           must never build a canvas bigger than the source can fill. This used
           to be unavailable, so the headroom was applied blind and a source
           smaller than headroom x target paid for an interpolated intermediate
           it could not fill.

        Display, not coded, size: a phone clip carries `rotation: -90` and a
        coded 3840x2160 arrives at the filter graph as 2160x3840 (ffmpeg
        autorotates). Capping on the coded size would cap a portrait reel on
        the wrong ratio.

        Returns `(False, None)` on any probe failure — the caller then behaves
        exactly as it did before this existed: synthesize silence, and keep the
        punch-in's own headroom.
        """
        # The `stream_side_data` section is the newer of the two selectors; an
        # ffprobe that rejects it must still answer the audio question, because
        # getting THAT wrong makes ffmpeg fail the encode outright while a
        # missing source size only costs the headroom cap.
        streams: list[dict] = []
        for entries in (
            "stream=codec_type,width,height:stream_side_data=rotation",
            "stream=codec_type,width,height",
        ):
            try:
                out = subprocess.check_output(
                    ["ffprobe", "-v", "error",
                     "-show_entries", entries, "-of", "json", str(path)],
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                streams = json.loads(out).get("streams", [])
                break
            except Exception:
                continue
        if not streams:
            return False, None

        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        dimensions: tuple[int, int] | None = None
        for stream in streams:
            if stream.get("codec_type") != "video":
                continue
            width, height = stream.get("width"), stream.get("height")
            if not width or not height:
                continue
            rotation = 0.0
            for side_data in stream.get("side_data_list") or []:
                if side_data.get("rotation") is not None:
                    rotation = float(side_data["rotation"])
            if round(abs(rotation)) % 180 == 90:
                width, height = height, width
            dimensions = (int(width), int(height))
            break
        return has_audio, dimensions

    def _mux_external_audio(self, video_path: Path, audio_path: str | Path) -> ToolResult:
        """Atomically replace a rendered video's audio with the approved mix."""

        audio = Path(audio_path).resolve()
        if not audio.is_file():
            return ToolResult(success=False, error=f"Mixed audio not found: {audio}")

        temp_output = video_path.with_name(
            f".{video_path.stem}.audio-mux-{time.time_ns()}{video_path.suffix}"
        )
        try:
            self.run_command([
                "ffmpeg", "-y",
                "-i", str(video_path),
                "-i", str(audio),
                "-map", "0:v:0",
                "-map", "1:a:0",
                "-c:v", "copy",
                "-c:a", "aac",
                "-b:a", "192k",
                "-af", "apad",
                "-shortest",
                "-movflags", "+faststart",
                str(temp_output),
            ])
            if not temp_output.is_file():
                return ToolResult(
                    success=False,
                    error=f"Audio mux completed but output file is missing: {temp_output}",
                )
            temp_output.replace(video_path)
        except Exception as exc:
            return ToolResult(success=False, error=f"Could not mux mixed audio: {exc}")
        finally:
            if temp_output.exists():
                temp_output.unlink()

        return ToolResult(
            success=True,
            data={"output": str(video_path), "has_mixed_audio": True},
            artifacts=[str(video_path)],
        )

    def _compose(self, inputs: dict[str, Any]) -> ToolResult:
        """FFmpeg composition: concat video cuts, add audio, burn subtitles.

        Handles video sources only. Still images and animated scene types
        are routed to Remotion via the render operation — call compose
        directly only for pure video pipelines (e.g. talking-head).
        """
        edit_decisions = inputs.get("edit_decisions")
        if not edit_decisions:
            return ToolResult(success=False, error="edit_decisions required for compose")

        output_path = Path(inputs.get("output_path", "composed_output.mp4"))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        audio_path = inputs.get("audio_path")
        subtitle_path = inputs.get("subtitle_path")
        codec = inputs.get("codec", "libx264")
        crf = inputs.get("crf", 23)
        preset = inputs.get("preset", "medium")
        profile_name = inputs.get("profile")
        # One look for the whole sitting, read off the batch spine (spec §4.2)
        # with the tool input as an explicit override. The look arrived as a
        # tool input only, which means it was never in the artifact: the board
        # and the audit trail could not see what grade a batch was rendered
        # with. The spine is where compose-director already materialises the
        # shared vocabulary from, so that is where it is read.
        batch_look = self._resolve_batch_look(inputs, edit_decisions)

        # Resolve target resolution + fit mode. Priority: explicit `profile`
        # arg > edit_decisions.metadata.compose_target > default (landscape HD).
        # compose_target = {"width": W, "height": H, "fit": "pad"|"cover"} lets a
        # caller request vertical (9:16) or any aspect without a named profile.
        # fit="pad" letterboxes (no content loss, the historical default);
        # fit="cover" scales-to-fill and centre-crops (better for vertical social).
        resolution = "1920x1080"
        fit_mode = "pad"
        fit_was_explicit = False
        compose_target = (edit_decisions.get("metadata") or {}).get("compose_target")
        if isinstance(compose_target, dict):
            try:
                resolution = f"{int(compose_target['width'])}x{int(compose_target['height'])}"
            except (KeyError, ValueError, TypeError):
                pass
            if compose_target.get("fit") in ("pad", "cover"):
                fit_mode = compose_target["fit"]
                fit_was_explicit = True
        if profile_name:
            try:
                from lib.media_profiles import get_profile
                p = get_profile(profile_name)
                resolution = f"{p.width}x{p.height}"
                # A portrait profile (reels/shorts/tiktok) means social vertical:
                # fill the frame. Keeping the `pad` default here letterboxed
                # landscape source into a black-bar sandwich — never what a
                # 9:16 target wants. An explicit compose_target.fit still wins.
                if not fit_was_explicit and p.height > p.width:
                    fit_mode = "cover"
            except (ImportError, ValueError):
                pass
        try:
            target_w, target_h = (int(v) for v in resolution.split("x"))
        except ValueError:
            target_w, target_h = 1920, 1080

        cuts = edit_decisions.get("cuts", [])
        if not cuts:
            return ToolResult(success=False, error="No cuts in edit_decisions")

        # Resolve subtitle style using the layered priority resolver
        # (explicit > edit_decisions > playbook > defaults)
        playbook_data = inputs.get("playbook")
        resolved_sub_style = self._resolve_subtitle_style(
            inputs.get("subtitle_style"),
            edit_decisions,
            playbook_data,
        )
        inputs = dict(inputs)
        inputs["subtitle_style"] = resolved_sub_style

        ed_subs = edit_decisions.get("subtitles", {})
        if ed_subs.get("source") and not subtitle_path:
            subtitle_path = ed_subs["source"]

        temp_dir = output_path.parent / ".compose_tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        temp_segments: list[Path] = []
        concat_path: Path | None = None
        concat_out: Path | None = None

        try:
            for i, cut in enumerate(cuts):
                source = Path(cut["source"])
                if not source.exists():
                    return ToolResult(success=False, error=f"Cut source not found: {source}")

                seg_path = temp_dir / f"seg_{i:04d}.mp4"
                in_s = cut["in_seconds"]
                out_s = cut["out_seconds"]
                duration = out_s - in_s
                speed = cut.get("speed", 1.0)

                if self._is_image(source):
                    return ToolResult(
                        success=False,
                        error=(
                            f"Still image '{source.name}' in cuts. "
                            "Use operation='render' (auto-routes to Remotion) "
                            "or operation='remotion_render' for compositions "
                            "with images, animations, or component scenes."
                        ),
                    )
                else:
                    # Video source: trim to segment.
                    #
                    # Semantics:
                    #   -ss BEFORE -i   → fast input-level seek to in_s
                    #   -t  AFTER  -i   → "play for `duration` seconds"
                    #                     (unambiguous regardless of seek mode)
                    #
                    # We MUST re-encode here — `-c copy` cannot do frame-accurate
                    # cuts because it snaps to keyframes. With sparse GOPs (common
                    # in Pexels / AI-generated clips), stream-copy can produce
                    # segments significantly longer than `duration`, breaking the
                    # target timeline. Re-encoding with libx264/AAC is slower but
                    # gives exact cut boundaries. Same resolution in → same
                    # resolution out, so same-res inputs concat cleanly.
                    cmd = [
                        "ffmpeg", "-y",
                        "-ss", str(in_s),
                        "-t", str(duration),
                        "-i", str(source),
                    ]

                    # Normalize every segment to a consistent container so the
                    # concat-copy step is always safe. The concat demuxer with
                    # `-c copy` requires identical codec / resolution / fps /
                    # pix_fmt / sar across ALL segments — otherwise it throws
                    # "Non-monotonous DTS" or silently produces corrupt output.
                    #
                    # One probe per cut, hoisted above the filter build. It
                    # answers the audio-stream question the encode has always
                    # asked AND the source-size question the headroom needs;
                    # asking it here rather than twice keeps the per-cut probe
                    # count at the one it has always been.
                    has_audio, source_dimensions = self._probe_source(source)

                    # Target is target_w x target_h @ 30fps, yuv420p, sar=1
                    # (default 1920x1080; overridable via `profile` or
                    # edit_decisions.metadata.compose_target — see above).
                    # fit="pad" letterboxes to preserve all content; fit="cover"
                    # scales-to-fill then centre-crops (no bars, for vertical social).
                    #
                    # The geometry stage builds to the cut's punch-in HEADROOM,
                    # not to the output size. `punch_in`'s zoompan crops a
                    # region of its input and blows it back up to the output
                    # size; downscaled to 1080x1920 first, that crop magnifies
                    # detail thrown away one filter earlier and every punch-in —
                    # which lands on a beat hit, where the eye is — comes out
                    # soft. Both fit branches scale to the same canvas, and
                    # zoompan (which keeps s=<output size>) lands it back on
                    # target. A cut with no punch-in gets headroom 1.0 and
                    # renders byte-identically.
                    #
                    # The source's display size is passed in so the headroom is
                    # capped by what the source can actually fill — it comes
                    # from the ffprobe this loop already ran for audio-stream
                    # presence, so it costs no extra probe.
                    #
                    # The headroom costs wall clock — the comment that used to
                    # sit here claimed "1.82s -> 1.81s", i.e. free, and that
                    # was false. Re-measured interleaved and paired through
                    # this function (one discarded warm-up sweep, then 11
                    # rounds of {headroom forced to 1.0, real headroom} back to
                    # back), 2s z=1.6 cut of
                    # projects/gym-footage/raw/IMG_1384.MOV at 1080x1920/cover:
                    # median 1.730s -> 1.812s (1.05x, all 11 pairs slower) for
                    # Laplacian variance of the final frame 74.3 -> 113.4
                    # (1.53x). Zero extra ffprobe calls either way.
                    #
                    # Even dimensions are not cosmetic: libx264 + yuv420p
                    # refuses an odd width or height outright.
                    headroom = polish_filters.scale_headroom(
                        cut,
                        target=(target_w, target_h),
                        source=source_dimensions,
                        fit=fit_mode,
                    )
                    geom_w = int(round(target_w * headroom)) // 2 * 2
                    geom_h = int(round(target_h * headroom)) // 2 * 2
                    if fit_mode == "cover":
                        geom = [
                            f"scale={geom_w}:{geom_h}:force_original_aspect_ratio=increase",
                            f"crop={geom_w}:{geom_h}",
                        ]
                    else:
                        geom = [
                            f"scale={geom_w}:{geom_h}:force_original_aspect_ratio=decrease",
                            f"pad={geom_w}:{geom_h}:(ow-iw)/2:(oh-ih)/2:color=black",
                        ]
                    vf_parts: list[str] = [*geom, "setsar=1", "fps=30"]
                    af_parts: list[str] = []
                    # Picture-plane polish (reel-batch R6) splices in HERE, in the
                    # per-cut encode — there is no single graph to hang it on.
                    # polish_filters owns the whole video tail of the chain,
                    # including the speed filter, because zoompan has to precede
                    # setpts (it re-times its own output). Audio stays here:
                    # a continuous ramp is not expressible in atempo, so it gets
                    # the ramp's effective average and the segment's audio comes
                    # out exactly as long as its picture for the concat-copy step.
                    vf_parts.extend(
                        polish_filters.cut_filters(
                            cut, duration, target_w, target_h, look=batch_look
                        )
                    )
                    ramp_to = (cut.get("polish") or {}).get("speed_ramp")
                    # Same question `cut_filters` asked of the picture — a delta
                    # that rounds away at the emitted precision is not a ramp.
                    # Asking it differently here would put audio on the ramp
                    # path while the picture took the constant one.
                    if ramp_to is not None and polish_filters.is_ramp(speed, float(ramp_to)):
                        af_parts.append(
                            self._build_atempo(
                                polish_filters.ramp_average_speed(speed, float(ramp_to))
                            )
                        )
                    elif speed != 1.0:
                        af_parts.append(self._build_atempo(speed))

                    cmd.extend(["-filter:v", ",".join(vf_parts)])
                    if af_parts:
                        cmd.extend(["-filter:a", ",".join(af_parts)])

                    cmd.extend([
                        "-c:v", codec,
                        "-crf", str(crf),
                        "-preset", preset,
                        "-pix_fmt", "yuv420p",
                        "-r", "30",
                    ])

                    # Audio handling: some source clips have no audio stream
                    # (Pexels stock often ships silent). If we unconditionally
                    # ask ffmpeg to copy/encode the 0:a stream it errors out.
                    # `_probe_source` above already answered this — if present,
                    # transcode to AAC; if absent, synthesize a silent stereo
                    # track so concat segments have a consistent stream layout.
                    if has_audio:
                        cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
                    else:
                        # Inject silent audio via lavfi before the output.
                        # We have to rebuild cmd to add the lavfi input
                        # before the output path and map streams explicitly.
                        cmd = [
                            "ffmpeg", "-y",
                            "-ss", str(in_s),
                            "-t", str(duration),
                            "-i", str(source),
                            "-f", "lavfi",
                            "-t", str(duration),
                            "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                            "-filter:v", ",".join(vf_parts),
                        ]
                        if af_parts:
                            cmd.extend(["-filter:a", ",".join(af_parts)])
                        cmd.extend([
                            "-map", "0:v:0",
                            "-map", "1:a:0",
                            "-c:v", codec,
                            "-crf", str(crf),
                            "-preset", preset,
                            "-pix_fmt", "yuv420p",
                            "-r", "30",
                            "-c:a", "aac",
                            "-b:a", "192k",
                            "-ar", "48000",
                            "-ac", "2",
                        ])

                    cmd.append(str(seg_path))
                    self.run_command(cmd)

                temp_segments.append(seg_path)

            # Step 2: Concat segments
            concat_path = temp_dir / "concat_list.txt"
            with open(concat_path, "w", encoding="utf-8") as f:
                for seg in temp_segments:
                    safe = str(seg.resolve()).replace("\\", "/")
                    f.write(f"file '{safe}'\n")

            concat_out = temp_dir / "concat.mp4"
            cmd = [
                "ffmpeg", "-y",
                "-f", "concat", "-safe", "0",
                "-i", str(concat_path),
                "-c", "copy",
                str(concat_out),
            ]
            self.run_command(cmd)

            # Step 3: Apply subtitles and/or replace audio
            final_input = concat_out
            vfilters = []

            if subtitle_path and Path(subtitle_path).exists():
                style = inputs.get("subtitle_style", {})
                ass_style = self._build_subtitle_style(style)
                sub_escaped = str(Path(subtitle_path).resolve()).replace("\\", "/").replace(":", "\\:")
                vfilters.append(f"subtitles='{sub_escaped}':force_style='{ass_style}'")

            cmd = ["ffmpeg", "-y", "-i", str(final_input)]

            if audio_path and Path(audio_path).exists():
                # -ss BEFORE -i seeks the input, so the bed starts at the reel's
                # window instead of at t=0. Without it, every reel cut from one
                # long track gets the same opening seconds of audio.
                audio_start = float(inputs.get("audio_start_seconds") or 0.0)
                if audio_start > 0:
                    cmd.extend(["-ss", f"{audio_start:.3f}"])
                cmd.extend(["-i", audio_path])

            # Determine if profile requires re-encoding (resize/fps change)
            # This must be checked BEFORE choosing copy vs encode, because
            # -s and -r are incompatible with -c:v copy.
            profile_flags: list[str] = []
            if profile_name:
                try:
                    from lib.media_profiles import get_profile
                    p = get_profile(profile_name)
                    profile_flags = ["-s", f"{p.width}x{p.height}", "-r", str(p.fps)]
                except (ImportError, ValueError):
                    pass

            needs_reencode = bool(vfilters) or bool(profile_flags)

            if needs_reencode:
                if vfilters:
                    cmd.extend(["-vf", ",".join(vfilters)])
                cmd.extend(["-c:v", codec, "-crf", str(crf), "-preset", preset])
                cmd.extend(profile_flags)
            else:
                cmd.extend(["-c:v", "copy"])

            if audio_path and Path(audio_path).exists():
                # Use type-based selectors (0:v, 1:a) instead of index-based
                # (0:v:0) because source videos may have audio as stream 0
                # and video as stream 1 (e.g. Kling-generated clips).
                cmd.extend(["-map", "0:v", "-map", "1:a", "-c:a", "aac", "-shortest"])
            else:
                cmd.extend(["-c:a", "copy"])

            cmd.append(str(output_path))
            self.run_command(cmd)

            return ToolResult(
                success=True,
                data={
                    "operation": "compose",
                    "cut_count": len(cuts),
                    "has_subtitles": subtitle_path is not None,
                    "has_mixed_audio": audio_path is not None,
                    "profile": profile_name,
                    "output": str(output_path),
                },
                artifacts=[str(output_path)],
            )
        finally:
            # Cleanup temp files
            for f in temp_segments:
                if f.exists():
                    f.unlink()
            for f in [concat_path, concat_out]:
                if f is not None and f.exists():
                    f.unlink()
            if temp_dir.exists():
                try:
                    temp_dir.rmdir()
                except OSError:
                    pass

    _REMOTION_SCENE_TYPES = {
        "text_card", "stat_card", "callout", "comparison", "progress", "chart",
    }

    # Maps renderer_family (set at proposal stage) to Remotion composition ID.
    # Each family MUST map to a distinct composition — collapsing defeats visual grammar.
    # Maps renderer_family → Remotion composition ID.
    # Only compositions registered in remotion-composer/src/Root.tsx are valid.
    # Current compositions: Explainer, CinematicRenderer, TalkingHead
    RENDERER_FAMILY_MAP = {
        "explainer-data": "Explainer",
        "explainer-teacher": "Explainer",
        "cinematic-trailer": "CinematicRenderer",
        "documentary-montage": "CinematicRenderer",
        "product-reveal": "Explainer",
        "screen-demo": "Explainer",
        "presenter": "TalkingHead",
        "animation-first": "Explainer",
    }

    @classmethod
    def _get_composition_id(cls, renderer_family: str) -> str:
        """Resolve renderer_family to Remotion composition ID.

        Raises ValueError if renderer_family is not recognized — the caller
        must set it at proposal stage.
        """
        comp = cls.RENDERER_FAMILY_MAP.get(renderer_family)
        if comp is None:
            raise ValueError(
                f"Unknown renderer_family {renderer_family!r}. "
                f"Valid families: {sorted(cls.RENDERER_FAMILY_MAP)}. "
                f"Set renderer_family at proposal stage."
            )
        return comp

    @staticmethod
    def _cuts_to_cinematic_scenes(cuts: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Adapt canonical sequential cuts to CinematicRenderer's scene contract."""

        scenes: list[dict[str, Any]] = []
        timeline_cursor = 0.0
        hard_transitions = {"cut", "none"}
        title_types = {"hero_title", "text_card", "title"}

        for index, cut in enumerate(cuts):
            try:
                source_in = float(cut.get("in_seconds", 0))
                source_out = float(cut.get("out_seconds", source_in))
                speed = max(float(cut.get("speed", 1.0)), 0.1)
            except (TypeError, ValueError):
                continue
            duration = max(0.0, (source_out - source_in) / speed)
            if duration <= 0:
                continue

            scene_id = str(cut.get("id") or f"cut-{index + 1}")
            source = str(cut.get("source") or "")
            cut_type = str(cut.get("type") or "").lower()
            common = {
                "id": scene_id,
                "startSeconds": timeline_cursor,
                "durationSeconds": duration,
            }

            if cut_type in title_types or not source:
                scene: dict[str, Any] = {
                    **common,
                    "kind": "title",
                    "text": str(
                        cut.get("text")
                        or cut.get("title")
                        or cut.get("reason")
                        or scene_id
                    ),
                }
                if source:
                    scene["backgroundSrc"] = source
                    scene["backgroundTrimBeforeSeconds"] = source_in
                    scene["backgroundTrimAfterSeconds"] = source_out
            else:
                scene = {
                    **common,
                    "kind": "video",
                    "src": source,
                    "trimBeforeSeconds": source_in,
                    "trimAfterSeconds": source_out,
                    "playbackRate": speed,
                }
                if str(cut.get("transition_in") or "").lower() in hard_transitions:
                    scene["fadeInFrames"] = 0
                if str(cut.get("transition_out") or "").lower() in hard_transitions:
                    scene["fadeOutFrames"] = 0
                # Per-cut grade overrides. Without them CinematicRenderer applies
                # its default filter and cold tone, which darken every clip.
                for key in ("tone", "filter"):
                    if cut.get(key):
                        scene[key] = str(cut[key])

            scenes.append(scene)
            timeline_cursor += duration

        return scenes

    @staticmethod
    def _file_uri_to_raw_path(uri: str) -> str:
        """Convert a ``file:`` URI to a raw filesystem path string.

        Handles the forms agents and tooling actually produce:

        - POSIX:                  ``file:///Users/me/voice.mp3``
        - Windows RFC:            ``file:///C:/Users/me/voice.mp3``
        - Windows drive authority:``file://C:/Users/me/voice.mp3``
        - Windows naive concat:   ``file://C:\\Users\\me\\voice.mp3``

        The naive form is what a bare ``f"file://{path}"`` produces on Windows.
        It has no ``/`` after the scheme, so urlsplit puts the *entire* drive
        path in ``netloc`` and leaves ``path`` empty — treating that as a UNC
        authority (``//C:\\Users\\...``) yields a path that never resolves, so
        the asset is silently skipped.
        """
        parsed = urlsplit(uri)
        decoded_path = unquote(parsed.path)
        netloc = unquote(parsed.netloc)
        # Both "C:" (drive as authority) and "C:\Users\..." (naive concat)
        # start with "<letter>:" — neither is a real network authority.
        if len(netloc) >= 2 and netloc[0].isalpha() and netloc[1] == ":":
            raw_path = f"{netloc}{decoded_path}"
        elif netloc and netloc.lower() != "localhost":
            raw_path = f"//{netloc}{decoded_path}"
        else:
            raw_path = decoded_path
        # Standard Windows file URIs use file:///C:/...; pathlib on
        # Windows needs the drive path without the URI's leading slash.
        if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
            raw_path = raw_path[1:]
        return raw_path

    @staticmethod
    def _mirror_public_dir(source_root: Path, staging_root: Path) -> None:
        """Link the real ``public/`` tree into a render-scoped ``--public-dir``.

        ``--public-dir`` REPLACES Remotion's default public dir for the render.
        Assets that earlier pipeline stages already staged into
        ``remotion-composer/public/`` — ``anime_scene.images[]``,
        ``screenshot_scene.backgroundImage``, demo-props fixtures, all
        documented as public/-relative ``staticFile()`` paths — would therefore
        404 as soon as we point the render at our own dir. Symlink each
        top-level entry in (read-only; nothing is written back to
        *source_root*), falling back to a copy where symlinks aren't permitted
        (e.g. Windows without developer mode).
        """
        if not source_root.is_dir():
            return
        staging_root.mkdir(parents=True, exist_ok=True)
        for entry in source_root.iterdir():
            link = staging_root / entry.name
            if link.exists() or link.is_symlink():
                continue
            try:
                link.symlink_to(entry, target_is_directory=entry.is_dir())
            except OSError:
                with contextlib.suppress(OSError):
                    (shutil.copytree if entry.is_dir() else shutil.copy2)(entry, link)

    @staticmethod
    def _stage_remotion_media(value: Any, public_dir: Path) -> int:
        """Copy local media references into a Remotion public dir in-place.

        OffthreadVideo's compositor rejects ``file://`` sources. Rewriting
        staged files to relative ``staticFile()`` paths works for video and
        image components on every platform.
        """

        staged_by_source: dict[Path, str] = {}
        media_keys = {"source", "src", "backgroundSrc", "backgroundImage", "backgroundVideo", "images"}

        def visit(node: Any, parent_key: str | None = None) -> Any:
            if isinstance(node, dict):
                for key, child in list(node.items()):
                    node[key] = visit(child, key)
                return node
            if isinstance(node, list):
                for index, child in enumerate(node):
                    node[index] = visit(child, parent_key)
                return node
            if not isinstance(node, str) or parent_key not in media_keys:
                return node
            if node.startswith(("http://", "https://", "data:")):
                return node

            if node.lower().startswith("file://"):
                raw_path = VideoCompose._file_uri_to_raw_path(node)
            else:
                raw_path = node
            source = Path(raw_path).resolve()
            if not source.is_file():
                return node
            if source not in staged_by_source:
                digest = hashlib.sha256(str(source).encode("utf-8")).hexdigest()[:12]
                name = f"{digest}-{source.name}"
                public_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, public_dir / name)
                staged_by_source[source] = name
            return staged_by_source[source]

        visit(value)
        return len(staged_by_source)

    @staticmethod
    def _append_remotion_browser_executable(
        cmd: list[str], inputs: dict[str, Any]
    ) -> str | None:
        """Validate and append a job-scoped Remotion browser executable."""
        requested = inputs.get("remotion_browser_executable")
        if requested is None:
            return None
        browser = Path(str(requested)).expanduser().resolve()
        if not browser.is_file():
            raise ValueError(
                "remotion_browser_executable does not exist or is not a file: "
                f"{browser}"
            )
        cmd.append(f"--browser-executable={browser}")
        return str(browser)

    def _render_via_atelier(
        self,
        inputs: dict[str, Any],
        edit_decisions: dict[str, Any],
    ) -> ToolResult:
        """Render a hand-authored, project-local Remotion composition ("atelier" mode).

        Unlike the cut-schema path, atelier mode does NOT route through the
        stock Explainer/CinematicRenderer compositions, the cut.type scene
        registry, or RENDERER_FAMILY_MAP. The agent hand-authors a bespoke
        composition — its own scenes, theme, and motion — and points this
        renderer at the project-local entry. This is the deliberate
        "hand-stitched every time" path: zero reusable creative components,
        a fresh visual language per video.

        Contract — edit_decisions["bespoke"] = {
            "entry":          <path to the project-local Remotion entry .tsx;
                               MUST live under remotion-composer/ so the
                               Remotion bundler can resolve node_modules.
                               Convention: remotion-composer/projects/<slug>/index.tsx>,
            "composition_id": <id registered in that entry's Root>,
            "props_path":     <optional absolute path to a props JSON (--props)>,
            "public_dir":     <optional path to a SMALL per-project public dir,
                               avoids copying the bloated shared public/>,
            "scale":          <optional float, e.g. 0.5 for a fast draft>,
            "crf":            <optional int, e.g. 18 for a crisp final>,
            "concurrency":    <optional int>,
        }
        """
        bespoke = edit_decisions.get("bespoke") or {}
        entry = bespoke.get("entry")
        comp_id = bespoke.get("composition_id")
        if not entry or not comp_id:
            return ToolResult(
                success=False,
                error=(
                    "atelier mode requires edit_decisions.bespoke.entry (path to the "
                    "project-local Remotion entry .tsx) and edit_decisions.bespoke."
                    "composition_id (the id registered in that entry's Root)."
                ),
            )

        composer_dir = Path(__file__).resolve().parent.parent.parent / "remotion-composer"
        if not composer_dir.exists() or not (composer_dir / "node_modules").exists():
            return ToolResult(
                success=False,
                error=(
                    f"remotion-composer or its node_modules is missing at {composer_dir}. "
                    f"Run `cd remotion-composer && npm install` first."
                ),
            )

        entry_path = Path(entry)
        if not entry_path.is_absolute():
            # Resolve relative to repo root first, then to the composer dir.
            repo_root = composer_dir.parent
            cand = (repo_root / entry).resolve()
            entry_path = cand if cand.exists() else (composer_dir / entry).resolve()
        entry_path = entry_path.resolve()
        if not entry_path.exists():
            return ToolResult(success=False, error=f"atelier entry not found: {entry_path}")

        # Remotion's bundler resolves `remotion` and friends by walking up from the
        # entry file to find node_modules — so the entry must live under
        # remotion-composer/ at render time. But OpenMontage's project convention is
        # repo-root projects/<slug>/, where artifacts/assets/renders/ already live.
        # Resolution: keep the source of truth under projects/<slug>/ and auto-stage
        # a directory junction (Windows) / symlink (Unix) at
        # remotion-composer/projects/<slug>/ → projects/<slug>/ so the bundler sees
        # the entry inside the composer tree without us copying files. Junctions are
        # weightless, idempotent across renders, and need no admin/dev-mode on Windows.
        try:
            entry_path.relative_to(composer_dir)
            effective_entry = entry_path
        except ValueError:
            try:
                effective_entry = self._stage_atelier_project(entry_path, composer_dir)
            except Exception as e:
                return ToolResult(
                    success=False,
                    error=(
                        f"atelier auto-stage failed for entry {entry_path}: {e}. "
                        f"Either place the entry under {composer_dir}/projects/<slug>/ "
                        f"directly, or fix the staging permission issue."
                    ),
                )

        output_path = Path(inputs.get("output_path", "renders/output.mp4")).resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)

        cmd = ["npx", "remotion", "render", str(effective_entry), str(comp_id), str(output_path)]
        try:
            self._append_remotion_browser_executable(cmd, inputs)
        except ValueError as e:
            return ToolResult(success=False, error=str(e))

        props_path = bespoke.get("props_path")
        if props_path:
            pp = Path(props_path).resolve()
            if not pp.exists():
                return ToolResult(success=False, error=f"atelier props_path not found: {pp}")
            # Equals form is required for cross-platform path parsing (see _remotion_render).
            cmd.append(f"--props={pp}")

        public_dir = bespoke.get("public_dir")
        if public_dir:
            pd = Path(public_dir).resolve()
            if pd.exists():
                cmd.append(f"--public-dir={pd}")

        if bespoke.get("scale"):
            cmd.append(f"--scale={bespoke['scale']}")
        if bespoke.get("crf") is not None:
            cmd.append(f"--crf={bespoke['crf']}")
        if bespoke.get("concurrency"):
            cmd.append(f"--concurrency={bespoke['concurrency']}")

        try:
            # Run from inside the composer dir so npx resolves the local
            # remotion binary (mirrors _remotion_render).
            self.run_command(cmd, timeout=1800, cwd=composer_dir)
        except Exception as e:
            return ToolResult(success=False, error=f"Atelier (bespoke) Remotion render failed: {e}")

        if not output_path.exists():
            return ToolResult(
                success=False,
                error=f"Atelier render completed but output file missing: {output_path}",
            )

        if inputs.get("audio_path"):
            mux_result = self._mux_external_audio(output_path, inputs["audio_path"])
            if not mux_result.success:
                return mux_result

        # --- Atelier post-render review -------------------------------------
        # The cut-schema paths run _run_final_review (technical/visual/audio
        # probes + transcript-vs-script). Atelier MUST do the same so hero
        # renders aren't shipped without the safety net — and additionally
        # enforce the bespoke doctrine: no stock-registry imports, an
        # art-direction declaration must exist. The distinctness review
        # ("could this be any other product's video?") stays human; what we
        # automate here is the *doctrine bypass*, not the taste call.
        final_review = self._run_final_review(
            output_path=output_path,
            edit_decisions=edit_decisions,
            proposal_packet=inputs.get("proposal_packet"),
            narration_transcript_path=inputs.get("narration_transcript_path"),
            script_text=inputs.get("script_text"),
        )

        atelier_checks = self._run_atelier_checks(entry_path, bespoke)
        final_review.setdefault("checks", {})["atelier"] = atelier_checks
        final_review["issues_found"] = list(final_review.get("issues_found", [])) + atelier_checks.get("issues", [])

        # Escalate atelier-critical issues (stock reuse) to the overall status.
        # Missing art-direction is a warning, not a fail — it shows in issues_found.
        if atelier_checks.get("stock_reuse_detected"):
            final_review["status"] = "fail"
            final_review["recommended_action"] = "re_author"

        data: dict[str, Any] = {
            "operation": "render",
            "composition_mode": "atelier",
            "entry": str(entry_path),
            "effective_entry": str(effective_entry) if effective_entry != entry_path else None,
            "composition_id": comp_id,
            "output": str(output_path),
            "final_review": final_review,
            "final_review_status": final_review.get("status"),
        }

        if final_review.get("status") == "fail":
            return ToolResult(
                success=False,
                error=(
                    "Atelier render produced an invalid output:\n"
                    + "\n".join(f"  • {i}" for i in final_review.get("issues_found", []))
                ),
                data=data,
                artifacts=[str(output_path)],
            )

        return ToolResult(success=True, data=data, artifacts=[str(output_path)])

    # Source-file extensions that get staged into the composer tree at render time.
    # Anything not in this set lives only under the real project dir (assets, renders,
    # artifacts) and is referenced via --public-dir or absolute paths.
    _ATELIER_STAGE_EXTS = {".tsx", ".ts", ".jsx", ".js", ".css"}

    def _stage_atelier_project(self, entry_path: Path, composer_dir: Path) -> Path:
        """Auto-stage a bespoke project under remotion-composer/projects/<slug>/.

        The source of truth lives under the repo-root `projects/<slug>/` (where
        artifacts/, assets/, renders/ already are). Remotion's webpack bundler,
        however, resolves modules (`remotion`, `@remotion/*`) by walking up from
        the entry's REAL location — so a directory junction/symlink would
        dereference and webpack would fail to find node_modules. We copy the
        source files into a sibling dir inside the composer tree instead.

        mtime-skip semantics make repeat renders cheap (typical project is a
        handful of small .tsx files). Non-source files (assets, renders, props
        JSON) stay only in the real project dir and are referenced via
        --public-dir or absolute paths in props.

        Resolves the slug as the first path segment under a `projects/` ancestor;
        falls back to the entry's parent directory name. Returns the staged entry
        path.
        """
        import shutil

        real_project_dir = entry_path.parent.resolve()

        # Derive a stable slug. Prefer the first segment under a `projects/` ancestor.
        slug = real_project_dir.name
        try:
            parts = real_project_dir.parts
            if "projects" in parts:
                i = parts.index("projects")
                if i + 1 < len(parts):
                    slug = parts[i + 1]
        except Exception:
            pass

        staging_root = composer_dir / "projects"
        staging_root.mkdir(parents=True, exist_ok=True)
        staging_dir = staging_root / slug

        # If a stale junction/symlink is in the way from an earlier (failed) attempt,
        # remove it before creating a real staging directory.
        if staging_dir.is_symlink() or (staging_dir.exists() and staging_dir.is_dir()
                                        and staging_dir.resolve() != staging_dir):
            try:
                staging_dir.unlink()
            except (OSError, PermissionError):
                # Some Windows junctions need rmdir
                import subprocess as _sp
                _sp.run(["cmd", "/c", "rmdir", str(staging_dir)], check=True)

        staging_dir.mkdir(parents=True, exist_ok=True)

        # mtime-skip copy of source files only. Mirrors directory structure so
        # relative imports work identically.
        for src in real_project_dir.rglob("*"):
            if not src.is_file():
                continue
            if src.suffix.lower() not in self._ATELIER_STAGE_EXTS:
                continue
            rel = src.relative_to(real_project_dir)
            dst = staging_dir / rel
            try:
                if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
                    continue
            except OSError:
                pass
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

        return staging_dir / entry_path.name

    # Stock-registry import patterns that violate the atelier doctrine.
    # Any of these inside a bespoke project tree means a creative component
    # was reused instead of hand-stitched. Engine knowledge (the `remotion`
    # package, `@remotion/*`, project-local files) is fine.
    _ATELIER_STOCK_IMPORT_RE = (
        r"""from\s+["']("""
        # parent-traversed paths into the stock src/
        r"""(?:\.\./)+src/(?:components|Explainer|CinematicRenderer|"""
        r"""TitledVideo|TalkingHead|CollageBurst|LyricOverlay|cinematic|crucix|phantom)"""
        # or absolute-ish paths into the same
        r"""|remotion-composer/src/(?:components|Explainer|CinematicRenderer|"""
        r"""TitledVideo|TalkingHead|CollageBurst|LyricOverlay|cinematic|crucix|phantom)"""
        r""")"""
    )

    def _run_atelier_checks(self, entry_path: Path, bespoke: dict[str, Any]) -> dict[str, Any]:
        """Doctrine-enforcement checks specific to atelier mode.

        Returns a dict with two checks:
          - stock_reuse_detected (bool) + offending_imports (list) — CRITICAL,
            fails the render. Catches `import X from "../../src/components/..."`
            and similar reuse of stock creative components.
          - art_direction_declared (bool) + art_direction (str|None) — WARNING.
            Forces step 1 of the bespoke-composition skill (commit to a fresh
            art direction per video) to be written down rather than skipped.
        """
        import re as _re

        issues: list[str] = []
        offending: list[dict[str, str]] = []
        project_dir = entry_path.parent
        pat = _re.compile(self._ATELIER_STOCK_IMPORT_RE)

        try:
            for f in project_dir.rglob("*"):
                if not f.is_file() or f.suffix.lower() not in {".tsx", ".ts", ".jsx", ".js"}:
                    continue
                try:
                    txt = f.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                for m in pat.finditer(txt):
                    offending.append({"file": str(f.relative_to(project_dir)), "import": m.group(1)})
        except Exception as e:  # pragma: no cover — never let the check itself break a render
            issues.append(f"atelier stock-reuse scan errored: {e}")

        stock_reuse_detected = bool(offending)
        if stock_reuse_detected:
            issues.append(
                "atelier doctrine violation: bespoke project imports from the stock "
                "creative registry. Hand-author the scene instead — the registry is "
                "a mechanics codex, not a parts bin. Offending imports: "
                + ", ".join(f"{o['file']} → {o['import']}" for o in offending[:5])
                + ("…" if len(offending) > 5 else "")
            )

        art_direction = bespoke.get("art_direction") or bespoke.get("art_direction_note")
        art_direction_declared = bool(art_direction and str(art_direction).strip())
        if not art_direction_declared:
            issues.append(
                "atelier warning: no bespoke.art_direction declared. Per "
                "skills/meta/bespoke-composition.md step 1, every atelier piece must "
                "commit to a fresh art direction (palette, type, motion, signature "
                "device) before authoring. Pass edit_decisions.bespoke.art_direction "
                "as a short note or a path to art-direction.md."
            )

        return {
            "stock_reuse_detected": stock_reuse_detected,
            "offending_imports": offending,
            "art_direction_declared": art_direction_declared,
            "art_direction": str(art_direction) if art_direction else None,
            "issues": issues,
        }

    @staticmethod
    def _build_theme_from_playbook(
        playbook_name: str | None,
        composition_data: dict | None,
    ) -> dict[str, Any] | None:
        """Derive a Remotion ThemeConfig from a playbook's actual color values.

        Instead of passing a playbook name and hoping Remotion has a matching
        preset, we read the playbook YAML and extract concrete colors/fonts.
        This means custom playbooks, overridden palettes, and per-project
        styles all flow through to Remotion automatically.

        Falls back to extracting colors from edit_decisions metadata if
        no playbook is loadable.
        """
        theme: dict[str, Any] = {}

        # Try to load the playbook YAML
        playbook: dict[str, Any] = {}
        if playbook_name:
            try:
                from styles.playbook_loader import load_playbook
                playbook = load_playbook(playbook_name)
            except Exception as exc:
                logging.getLogger(__name__).warning(
                    "Could not load style playbook %r for Remotion theme: %s",
                    playbook_name,
                    exc,
                )

        if playbook:
            vl = playbook.get("visual_language", {})
            palette = vl.get("color_palette", {})
            typo = playbook.get("typography", {})

            # Extract primary/accent — may be a list (gradient stops) or string
            primary_raw = palette.get("primary", ["#2563EB"])
            accent_raw = palette.get("accent", ["#F59E0B"])
            primary = primary_raw[0] if isinstance(primary_raw, list) else primary_raw
            accent = accent_raw[0] if isinstance(accent_raw, list) else accent_raw

            bg = palette.get("background", "#FFFFFF")
            text = palette.get("text", "#1F2937")
            surface = palette.get("surface", bg)
            muted = palette.get("muted", "#6B7280")

            # Build chart colors from all palette entries
            # A playbook's own chart_palette wins (under color_palette first, as
            # validate_palette reads it, then top level); otherwise derive from the palette.
            own_chart = palette.get("chart_palette") or playbook.get("chart_palette") or []
            chart_colors = [c for c in own_chart if isinstance(c, str)]
            if len(chart_colors) < 3:
                chart_colors = []
                for key in ["primary", "accent", "secondary", "success", "warning", "info"]:
                    val = palette.get(key)
                    if val:
                        chart_colors.append(val[0] if isinstance(val, list) else val)
            if len(chart_colors) < 3:
                chart_colors = [primary, accent, "#10B981", "#8B5CF6", "#EC4899", "#06B6D4"]

            theme = {
                "primaryColor": primary,
                "accentColor": accent,
                "backgroundColor": bg,
                "surfaceColor": surface,
                "textColor": text,
                "mutedTextColor": muted,
                "headingFont": typo.get("headings", {}).get("font", "Inter"),
                "bodyFont": typo.get("body", {}).get("font", "Inter"),
                "monoFont": typo.get("code", {}).get("font", "JetBrains Mono"),
                "chartColors": chart_colors[:6],
                "springConfig": {"damping": 20, "stiffness": 120, "mass": 1},
                "transitionDuration": 0.4,
            }

            # Derive caption colors from the palette
            theme["captionHighlightColor"] = primary
            # Caption background: semi-transparent version of the bg color
            theme["captionBackgroundColor"] = (
                f"rgba(255, 255, 255, 0.85)" if bg.upper() in ("#FFFFFF", "#FAFAFA", "#F9FAFB")
                else f"rgba(15, 23, 42, 0.75)"
            )

            # Motion style from playbook. `pace` is an identity field in the
            # playbook schema; motion carries pacing_rules, not a pace enum.
            pace = playbook.get("identity", {}).get("pace", "moderate")
            if pace == "fast":
                theme["springConfig"] = {"damping": 12, "stiffness": 80, "mass": 1}
                theme["transitionDuration"] = 0.3
            elif pace == "slow":
                theme["springConfig"] = {"damping": 25, "stiffness": 150, "mass": 1}
                theme["transitionDuration"] = 0.6

        # Fallback: try to extract from edit_decisions metadata
        if not theme and composition_data:
            meta = composition_data.get("metadata", {})
            if meta.get("primary_color"):
                theme = {
                    "primaryColor": meta["primary_color"],
                    "accentColor": meta.get("accent_color", "#F59E0B"),
                    "backgroundColor": meta.get("background_color", "#FFFFFF"),
                    "surfaceColor": meta.get("surface_color", "#F9FAFB"),
                    "textColor": meta.get("text_color", "#1F2937"),
                    "mutedTextColor": "#6B7280",
                    "headingFont": meta.get("heading_font", "Inter"),
                    "bodyFont": meta.get("body_font", "Inter"),
                    "monoFont": "JetBrains Mono",
                    "chartColors": meta.get("chart_colors", ["#2563EB", "#F59E0B", "#10B981"]),
                    "springConfig": {"damping": 20, "stiffness": 120, "mass": 1},
                    "transitionDuration": 0.4,
                    "captionHighlightColor": meta["primary_color"],
                    "captionBackgroundColor": "rgba(255, 255, 255, 0.85)",
                }

        return theme if theme else None

    @staticmethod
    def _resolve_batch_look(
        inputs: dict[str, Any], edit_decisions: dict[str, Any]
    ) -> dict[str, Any] | None:
        """The batch look, tool input over batch spine (spec §4.2).

        Precedence is `inputs["batch_look"]` > `edit_decisions.batch_look` >
        `edit_decisions.metadata.batch_look`. The spine is the spec's home for
        the shared grade and effect vocabulary and the only one of the three
        that ends up in the artifact, so it is the default; the tool input
        stays as the explicit per-call override — a one-off re-render at a
        different grade without rewriting the batch's edit_decisions.

        Two spellings on the spine, deliberately. The root `batch_look` is the
        spec's, and the schema declares it (its root is
        `additionalProperties: false`, so nothing else would validate).
        `metadata.batch_look` is the older spelling, kept because it is where
        the other compose knob already lives (`metadata.compose_target`) and
        `tests/lib/test_reel_plan.py` materialises it per reel.

        A look in any other shape is REFUSED, not skipped. This used to filter
        with `isinstance(candidate, dict)`, so `batch_look: "bright_clean"` or
        `[{"grade": "bright_clean"}]` on the spine resolved to None and the
        batch rendered ungraded — and, worse, the operator_footage identity
        gate runs *against* the resolved look, so dropping it silently skipped
        the identity check with it. That is the silent-drop harm the polish
        gate exists to prevent, arriving through the spine.
        """
        for source, candidate in (
            ("batch_look tool input", inputs.get("batch_look")),
            ("edit_decisions.batch_look", edit_decisions.get("batch_look")),
            ("edit_decisions.metadata.batch_look",
             (edit_decisions.get("metadata") or {}).get("batch_look")),
        ):
            if candidate is None:
                continue
            if not isinstance(candidate, dict):
                raise polish_filters.PolishError(
                    f"{source} must be a mapping of "
                    f"{{grade, grain, sharpen}}, got {candidate!r}. A look in "
                    f"another shape is refused rather than dropped: dropping it "
                    f"would also skip the operator_footage identity gate, which "
                    f"is asked against the resolved look."
                )
            return candidate
        return None

    def _needs_remotion(self, cuts: list[dict]) -> bool:
        """Determine whether Remotion should handle this composition.

        Remotion is the DEFAULT composition engine when available.  It handles
        video clips (via <OffthreadVideo>), still images, animated scene types,
        component types, transitions, and mixed content — all in a single
        React-based render pass.

        Returns False (i.e. use FFmpeg) only when Remotion is not
        available. For `operation="render"` the governance default is
        Remotion-first: the renderer family was chosen earlier, and the
        tool should preserve that decision instead of silently
        downgrading to FFmpeg.

        This "Remotion-first" policy means mixed content (video clips +
        animated stills + text cards) is always composed in Remotion, which
        can embed <OffthreadVideo> alongside React components natively.
        """
        # If Remotion isn't installed, fall back to FFmpeg
        if not self._remotion_available():
            return False

        # Any rich content → Remotion (fast path, catches the obvious cases)
        for cut in cuts:
            source = cut.get("source", "")
            if source and Path(source).suffix.lower() in self._IMAGE_EXTENSIONS:
                return True
            if cut.get("type") in self._REMOTION_SCENE_TYPES:
                return True
            if cut.get("animation") or cut.get("transition_in") or cut.get("transition_out"):
                return True
            transform = cut.get("transform", {})
            if transform and transform.get("animation"):
                return True

        # Even for pure-video cuts, default to Remotion — it handles video
        # clips natively via <OffthreadVideo> and gives us transitions,
        # overlays, and profile scaling for free.
        return True

    @staticmethod
    def _asset_ref_lookup(asset_manifest: dict[str, Any] | None) -> dict[str, dict]:
        """Resolve a cut's `source` (an asset id OR a path) to its manifest row.

        THE shared helper: `_identity_blocks` (the gate) and `_render` (which
        picks the file ffmpeg actually encodes) must both resolve a cut's
        asset through this one function, or they can silently pick different
        rows for a duplicate id — the gate clears one, `_render` encodes the
        other (spec W3.1). Calling this from both places makes that
        divergence structurally impossible: whichever row wins here is the
        row every caller sees.

        Keyed by BOTH id and path, because `_render` resolves a cut's
        `source` either way (`if source_id in lookup` — else it is opened as
        a path). `setdefault` so the first row wins: a duplicate id appended
        later must not shadow the original.
        """
        lookup: dict[str, dict] = {}
        for asset in (asset_manifest or {}).get("assets", []):
            for key in (asset.get("id"), asset.get("path")):
                if key:
                    lookup.setdefault(key, asset)
        return lookup

    def _identity_blocks(
        self,
        edit_decisions: dict[str, Any],
        *,
        asset_manifest: dict[str, Any] | None = None,
        batch_look: dict[str, Any] | None = None,
    ) -> list[str]:
        """The identity and runtime half of the pre-compose gate.

        Split out of `_pre_compose_validation` because that function is called
        from `_render` and from nowhere else, while `operation='compose'` is a
        second, documented door into the same FFmpeg encode. The same artifact
        that `render` refused for an identity violation composed happily
        through `compose`: no gate, no warning, and checks 4 and 5 — the
        operator-footage cross-check and the unsafe-look refusal — simply did
        not run. These three checks are the ones that must hold wherever the
        pixels are made. Checks 1-3 (delivery promise, slideshow risk,
        renderer_family) are about the PLAN `render` is handed and stay with
        it: `compose` is documented as the direct trim/concat entry and is
        called with cut lists that were never a proposal.

        Returns the blocking reasons, empty when there are none.
        """
        blocks: list[str] = []

        # --- 4. Identity: declared provenance vs the tool that made the pixels ---
        # `provenance` is a declaration, never inferred from the pixels (R5). The
        # one corroborating signal that travels in-band is the producing tool:
        # `footage_library` is the sole ingest that stamps identity_locked=True on
        # a corpus row, and `cutaway_gen` is the sole producer of AI frames. A cut
        # whose declaration contradicts its producer is the failure this gate
        # exists for — an operator clip relabelled `ai_generated` is an operator
        # clip with its identity protection switched off.
        assets_by_ref = self._asset_ref_lookup(asset_manifest)

        for cut in edit_decisions.get("cuts") or []:
            asset = assets_by_ref.get(cut.get("source"))
            if not asset:
                continue
            expected = PROVENANCE_BY_SOURCE_TOOL.get(asset.get("source_tool"))
            declared = cut.get("provenance")
            if expected and declared and declared != expected:
                blocks.append(
                    f"Identity violation on cut {cut.get('id')!r}: declared "
                    f"provenance {declared!r} but its asset {asset.get('id')!r} was "
                    f"produced by {asset.get('source_tool')!r}, which only makes "
                    f"{expected!r}. provenance is declared at ingest and carried "
                    f"forward — a disagreement here means it was rewritten "
                    f"downstream (spec R5)."
                )

        # --- 5. Identity: the look applied to an operator_footage cut ---
        # `look_filters` is the authority on what is identity-safe; calling it
        # here asks the same question the ffmpeg encode would ask, early enough
        # that the answer holds for every runtime.
        if batch_look:
            from lib.polish_filters import PolishError, look_filters

            # One look for the whole batch, so it is one verdict per distinct
            # provenance — not one line per cut. A hundred-cut batch used to
            # emit a hundred identical lines.
            #
            # Unlocked first, which separates the two reasons `look_filters`
            # raises: a name it cannot resolve is a typo in the look, and
            # calling that an "identity violation" sent whoever hit it looking
            # for a provenance bug that was not there.
            try:
                look_filters(batch_look, None)
            except PolishError as e:
                blocks.append(f"Invalid batch_look: {e}")
            else:
                by_provenance: dict[str | None, list[str]] = {}
                for cut in edit_decisions.get("cuts") or []:
                    # A cut that omits `provenance` falls back to what its OWN
                    # asset row implies, resolved inline rather than through a
                    # dict keyed on cut id — two cuts sharing an id used to let
                    # the later one's implied provenance overwrite the
                    # earlier's in that shared map, disarming this guard for
                    # the first cut (spec W3.2).
                    asset = assets_by_ref.get(cut.get("source"))
                    implied = (
                        PROVENANCE_BY_SOURCE_TOOL.get(asset.get("source_tool"))
                        if asset else None
                    )
                    provenance = cut.get("provenance") or implied
                    by_provenance.setdefault(provenance, []).append(cut.get("id"))

                for provenance, cut_ids in by_provenance.items():
                    try:
                        look_filters(batch_look, provenance)
                    except PolishError as e:
                        shown = ", ".join(repr(c) for c in cut_ids[:3])
                        more = f" (+{len(cut_ids) - 3} more)" if len(cut_ids) > 3 else ""
                        blocks.append(
                            f"Identity violation on {len(cut_ids)} "
                            f"{provenance!r} cut(s) — {shown}{more}: {e}"
                        )

        # --- 6. Polish is FFmpeg's, and no other runtime reads it ---
        # `polish` and the batch look are consumed in `_compose`'s per-cut
        # encode and NOWHERE else (spec R6: the picture plane belongs to
        # FFmpeg). Routed to Remotion or HyperFrames, a cut's punch-in, ramp,
        # flash, whip and grade are simply not read — the render succeeds and
        # the reel is quietly missing every accent it was cut for. Refuse
        # rather than re-route: the runtime was locked at proposal and this
        # repo does not silently downgrade, so the caller decides whether to
        # drop the polish or to re-lock render_runtime='ffmpeg'.
        #
        # Check 5 gates the look on every route as defence in depth; this
        # check is what stops a gated look from then being dropped on the
        # floor. The rule, restated: `batch_look` and `polish` are read in
        # `_compose` and nowhere else in this file, so on any other runtime
        # "reaches the renderer" means "reaches it as nothing".
        runtime = (edit_decisions.get("render_runtime") or "").strip().lower()
        if runtime and runtime != "ffmpeg":
            polished = [
                c.get("id") for c in edit_decisions.get("cuts") or [] if c.get("polish")
            ]
            if polished or batch_look:
                carried = []
                if polished:
                    shown = ", ".join(repr(c) for c in polished[:3])
                    more = f" (+{len(polished) - 3} more)" if len(polished) > 3 else ""
                    carried.append(f"a polish block on {len(polished)} cut(s) — {shown}{more}")
                if batch_look:
                    carried.append("a batch_look")
                blocks.append(
                    f"render_runtime={runtime!r} cannot render "
                    + " and ".join(carried)
                    + ". The picture plane (punch_in, speed_ramp, transition_out, "
                    "grade/grain/sharpen) is applied only in the FFmpeg per-cut "
                    "encode (spec R6); this runtime would drop it silently. "
                    "Either remove the polish, or lock render_runtime='ffmpeg' "
                    "at proposal — the tool will not swap runtimes for you."
                )

        return blocks

    def _pre_compose_validation(
        self,
        edit_decisions: dict[str, Any],
        resolved_cuts: list[dict],
        scene_plan: list[dict] | dict | None = None,
        *,
        asset_manifest: dict[str, Any] | None = None,
        batch_look: dict[str, Any] | None = None,
    ) -> ToolResult | None:
        """Pre-compose quality gate — blocks render on critical violations.

        Checks:
        1. Delivery promise violation: motion-required brief with >70% still cuts → BLOCK
        2. Slideshow risk score "fail" (average ≥ 4.0) → BLOCK
        3. Missing renderer_family → WARN (log only, don't block)
        4. Identity: a cut's declared `provenance` disagrees with the tool that
           produced its asset → BLOCK (spec R5)
        5. Identity: an `operator_footage` cut carries a look outside the
           identity-safe set → BLOCK (spec R5)

        Checks 4 and 5 live HERE rather than in the ffmpeg per-segment encode
        because this is the one place every render runtime passes through. The
        `look_filters` raise still guards `_compose` called directly; on the
        atelier and HyperFrames routes it is never reached, so without this the
        identity guarantee held on one runtime out of three.

        Returns a failed ToolResult if render should be blocked, None if OK to proceed.
        """
        log = logging.getLogger("video_compose")
        warnings: list[str] = []
        blocks: list[str] = []

        # --- 1. Delivery promise check ---
        delivery_data = edit_decisions.get("metadata", {}).get("delivery_promise")
        if not delivery_data:
            # Also check top-level (proposal_packet nests it at top level)
            delivery_data = edit_decisions.get("delivery_promise")

        if delivery_data:
            try:
                from lib.delivery_promise import DeliveryPromise
                promise = DeliveryPromise.from_dict(delivery_data)
                result = promise.validate_cuts(resolved_cuts)
                if not result["valid"]:
                    for v in result["violations"]:
                        blocks.append(f"Delivery promise violation: {v}")
            except Exception as e:
                log.warning("Could not validate delivery promise: %s", e)
        else:
            warnings.append("No delivery_promise in edit_decisions — skipping promise validation")

        # --- 2. Slideshow risk check ---
        renderer_family = edit_decisions.get("renderer_family")
        if isinstance(scene_plan, dict):  # the artifact, not just its scenes
            scene_plan = scene_plan.get("scenes")
        scenes = scene_plan or []

        # If no scene_plan passed, try to extract scene info from cuts
        if not scenes and resolved_cuts:
            scenes = [
                {
                    "type": c.get("type", ""),
                    "description": c.get("reason", ""),
                    "shot_language": c.get("shot_language", {}),
                    "shot_intent": c.get("shot_intent"),
                    "narrative_role": c.get("narrative_role"),
                    "information_role": c.get("information_role"),
                    "hero_moment": c.get("hero_moment", False),
                }
                for c in resolved_cuts
            ]

        if scenes:
            try:
                from lib.slideshow_risk import score_slideshow_risk
                render_runtime = edit_decisions.get("render_runtime")
                risk = score_slideshow_risk(
                    scenes, edit_decisions, renderer_family, render_runtime
                )
                if risk["verdict"] == "fail":
                    blocks.append(
                        f"Slideshow risk score {risk['average']:.1f}/5.0 (verdict: fail). "
                        f"Video plan looks like a slideshow — revise scene plan before rendering."
                    )
                elif risk["verdict"] == "revise":
                    warnings.append(
                        f"Slideshow risk score {risk['average']:.1f}/5.0 (verdict: revise). "
                        f"Consider improving scene variety before final render."
                    )
            except Exception as e:
                log.warning("Could not compute slideshow risk: %s", e)

        # --- 3. Missing renderer_family (BLOCK — must be set at proposal) ---
        if not renderer_family:
            blocks.append(
                "No renderer_family in edit_decisions. "
                "renderer_family must be set at proposal stage and locked before compose. "
                "Re-run the proposal stage with a renderer_family selection."
            )

        # Checks 4-6 are the identity/runtime half of this gate, and they are
        # asked at BOTH doors into the FFmpeg encode — see
        # `_identity_blocks` and the `operation == "compose"` branch of
        # `execute`.
        blocks.extend(
            self._identity_blocks(
                edit_decisions,
                asset_manifest=asset_manifest,
                batch_look=batch_look,
            )
        )


        # Log warnings
        for w in warnings:
            log.warning("[pre-compose] %s", w)

        # Block on critical violations
        if blocks:
            return self._validation_failure(blocks, warnings)

        return None

    @staticmethod
    def _validation_failure(
        blocks: list[str], warnings: list[str] | None = None
    ) -> ToolResult:
        """The one wording for a blocked compose, whichever door asked.

        Shared so the `operation='compose'` gate reports a violation in the
        exact words `operation='render'` reports it — a caller that learned to
        read one of them can read the other.
        """
        return ToolResult(
            success=False,
            error=(
                "Pre-compose validation failed — render blocked.\n"
                + "\n".join(f"  • {b}" for b in blocks)
                + ("\n\nWarnings:\n" + "\n".join(f"  • {w}" for w in warnings) if warnings else "")
            ),
        )

    def _render(self, inputs: dict[str, Any]) -> ToolResult:
        """High-level render: assemble edit decisions + asset manifest into final video.

        This is the primary entry point for the compose-director skill.
        It resolves asset IDs and routes to the composition engine:

        - **Remotion (default):** Used for all compositions when available —
          video clips, images, animated scenes, component types, mixed content.
          Remotion embeds video via <OffthreadVideo> and handles transitions,
          overlays, and profile scaling natively.
        - **FFmpeg (fallback):** Used only when Remotion is unavailable, or
          when the agent explicitly calls operation='compose' for simple
          trim/concat operations.

        The agent should pass edit_decisions, asset_manifest, and optionally
        profile, subtitle_path, audio_path, and options.
        """
        edit_decisions = inputs.get("edit_decisions")
        asset_manifest = inputs.get("asset_manifest")
        if not edit_decisions:
            return ToolResult(success=False, error="edit_decisions required for render")

        # --- Runtime routing: honor render_runtime locked at proposal ---
        # Silent swaps are forbidden by governance. Resolve this before any
        # composition-mode branching so `composition_mode="atelier"` cannot
        # accidentally force the Remotion atelier path when HyperFrames or
        # FFmpeg was approved.
        render_runtime = (edit_decisions.get("render_runtime") or "").strip().lower()

        if not render_runtime:
            return ToolResult(
                success=False,
                error=(
                    "render_runtime is not set in edit_decisions. Per governance, "
                    "it MUST be locked at proposal stage (proposal_packet."
                    "production_plan.render_runtime) and carried forward through "
                    "edit_decisions.render_runtime. Valid values: 'remotion', "
                    "'hyperframes', 'ffmpeg'. Re-run the proposal stage with an "
                    "explicit runtime choice — do NOT default this field."
                ),
            )

        if render_runtime not in {"remotion", "hyperframes", "ffmpeg"}:
            return ToolResult(
                success=False,
                error=(
                    f"Unknown render_runtime {render_runtime!r}. "
                    f"Valid values: remotion, hyperframes, ffmpeg. "
                    f"render_runtime must be set at proposal stage."
                ),
            )

        # --- Pre-compose validation gate -------------------------------
        # Hoisted ABOVE the atelier and HyperFrames early returns. Placed
        # further down (after the templated flow's asset resolution) it
        # silently never ran for either of those runtimes — the gate looked
        # present but only policed one of three paths.
        # Same helper the identity gate uses (spec W3.1) — the gate and the
        # row that actually gets encoded must never be able to diverge.
        asset_lookup = self._asset_ref_lookup(asset_manifest)
        resolved_cuts = []
        for cut in edit_decisions.get("cuts") or []:
            resolved_cut = dict(cut)
            source_id = cut.get("source", "")
            if source_id in asset_lookup:
                resolved_cut["source"] = asset_lookup[source_id]["path"]
            resolved_cuts.append(resolved_cut)

        validation_block = self._pre_compose_validation(
            edit_decisions,
            resolved_cuts,
            inputs.get("scene_plan"),
            asset_manifest=asset_manifest,
            batch_look=self._resolve_batch_look(inputs, edit_decisions),
        )
        if validation_block is not None:
            return validation_block

        # --- Atelier (bespoke) mode -------------------------------------
        # Hand-authored, project-local Remotion composition. Deliberately
        # bypasses the cut-schema, the stock scene-type registry, and the
        # RENDERER_FAMILY_MAP. This is the "hand-stitched every time" path:
        # the agent writes a fresh composition (its own scenes, theme, motion)
        # under remotion-composer/projects/<slug>/ and points this renderer at
        # it. No reusable creative components; a new visual language per video.
        # Triggered by composition_mode="atelier" (or renderer_family="bespoke").
        remotion_atelier_requested = (
            edit_decisions.get("composition_mode") == "atelier"
            or edit_decisions.get("renderer_family") == "bespoke"
        )
        if render_runtime == "remotion" and remotion_atelier_requested:
            return self._render_via_atelier(inputs, edit_decisions)

        # HyperFrames is HTML-first and therefore atelier by default for hero
        # work. When a project-local authored workspace already exists, route
        # before the stock cut/asset requirements so hyperframes_compose can
        # validate and render it without overwriting index.html.
        hyperframes_atelier_requested = (
            render_runtime == "hyperframes"
            and (
                edit_decisions.get("composition_mode") == "atelier"
                or edit_decisions.get("renderer_family") == "bespoke"
                or bool(edit_decisions.get("bespoke", {}).get("entry"))
            )
        )
        if hyperframes_atelier_requested:
            output_path = Path(inputs.get("output_path", "renders/output.mp4"))
            output_path.parent.mkdir(parents=True, exist_ok=True)
            profile = inputs.get("profile") or inputs.get("output_profile")
            return self._render_via_hyperframes(
                inputs=inputs,
                edit_decisions=edit_decisions,
                asset_manifest=asset_manifest or {"version": "1.0", "assets": []},
                resolved_cuts=list(edit_decisions.get("cuts") or []),
                output_path=output_path,
                profile=profile,
            )

        if not asset_manifest:
            return ToolResult(success=False, error="asset_manifest required for render")

        output_path = Path(inputs.get("output_path", "renders/output.mp4"))
        output_path.parent.mkdir(parents=True, exist_ok=True)

        if not resolved_cuts:
            return ToolResult(success=False, error="No cuts in edit_decisions")

        # Also accept profile as "output_profile" (skill convention) or "profile"
        profile = inputs.get("profile") or inputs.get("output_profile")

        if render_runtime == "hyperframes":
            return self._render_via_hyperframes(
                inputs=inputs,
                edit_decisions=edit_decisions,
                asset_manifest=asset_manifest,
                resolved_cuts=resolved_cuts,
                output_path=output_path,
                profile=profile,
            )
        if render_runtime == "ffmpeg":
            # Caller explicitly asked for FFmpeg — don't auto-upgrade to Remotion.
            return self._render_via_ffmpeg(
                inputs=inputs,
                edit_decisions=edit_decisions,
                resolved_cuts=resolved_cuts,
                output_path=output_path,
                profile=profile,
            )
        # --- Explicit Remotion path (render_runtime == 'remotion') ---
        if self._needs_remotion(resolved_cuts):
            remotion_inputs: dict[str, Any] = {
                "edit_decisions": dict(edit_decisions, cuts=resolved_cuts),
                "output_path": str(output_path),
            }
            if profile:
                remotion_inputs["profile"] = profile
            # Forward the creator-facing render timeout through the high-level
            # render path (execute(operation="render") -> _render), otherwise it
            # would only take effect on a direct _remotion_render() call.
            if inputs.get("remotion_timeout_ms") is not None:
                remotion_inputs["remotion_timeout_ms"] = inputs["remotion_timeout_ms"]
            if inputs.get("remotion_browser_executable") is not None:
                remotion_inputs["remotion_browser_executable"] = inputs["remotion_browser_executable"]
            if inputs.get("remotion_concurrency") is not None:
                remotion_inputs["remotion_concurrency"] = inputs["remotion_concurrency"]
            if inputs.get("public_dir") is not None:
                remotion_inputs["public_dir"] = inputs["public_dir"]
            render_result = self._remotion_render(remotion_inputs)

            # Governance: NEVER silently fall back to FFmpeg when Remotion fails.
            # The agent must decide the fallback path, not the tool.
            if not render_result.success:
                renderer_family = edit_decisions.get("renderer_family", "unknown")
                return ToolResult(
                    success=False,
                    error=(
                        f"Remotion render failed for renderer_family={renderer_family!r}. "
                        f"Underlying error: {render_result.error}\n\n"
                        f"This composition requires Remotion (images, text cards, animations). "
                        f"Options:\n"
                        f"  1. Fix Remotion setup (cd remotion-composer && npm install)\n"
                        f"  2. Re-run with operation='compose' for FFmpeg-only (video cuts only)\n"
                        f"  3. Approve a degraded FFmpeg render (still images → Ken Burns)\n\n"
                        f"Per governance: renderer downgrade requires user approval."
                    ),
                )
            if inputs.get("audio_path"):
                mux_result = self._mux_external_audio(output_path, inputs["audio_path"])
                if not mux_result.success:
                    return mux_result
                render_result.data["has_mixed_audio"] = True
        else:
            # --- FFmpeg fallback: only when Remotion is unavailable ---
            options = inputs.get("options", {})
            subtitle_burn = options.get("subtitle_burn", True)

            # Resolve subtitle_path from edit_decisions if not provided
            subtitle_path = inputs.get("subtitle_path")
            if subtitle_burn and not subtitle_path:
                ed_subs = edit_decisions.get("subtitles", {})
                if ed_subs.get("enabled") and ed_subs.get("source"):
                    subtitle_path = ed_subs["source"]

            # Build compose inputs
            compose_inputs = dict(inputs)
            compose_inputs["edit_decisions"] = dict(edit_decisions, cuts=resolved_cuts)
            compose_inputs["output_path"] = str(output_path)
            if subtitle_path:
                compose_inputs["subtitle_path"] = subtitle_path
            if profile:
                compose_inputs["profile"] = profile

            render_result = self._compose(compose_inputs)

        # --- Post-render: mandatory final self-review ---
        if render_result.success and output_path.exists():
            final_review = self._run_final_review(
                output_path,
                edit_decisions,
                inputs.get("proposal_packet"),
                narration_transcript_path=inputs.get("narration_transcript_path"),
                script_text=inputs.get("script_text") or self._read_text_file(
                    inputs.get("script_path")
                ),
            )

            # Attach final_review to the ToolResult data so the compose-director
            # skill can include it in the checkpoint alongside the render_report.
            if render_result.data is None:
                render_result.data = {}
            render_result.data["final_review"] = final_review
            render_result.data["final_review_status"] = final_review["status"]

            # If the self-review says fail, downgrade the ToolResult
            if final_review["status"] == "fail":
                return ToolResult(
                    success=False,
                    error=(
                        "Post-render self-review FAILED. The output is not presentable.\n"
                        + "\n".join(f"  • {i}" for i in final_review.get("issues_found", []))
                    ),
                    data=render_result.data,
                )

        return render_result

    def _render_via_hyperframes(
        self,
        *,
        inputs: dict[str, Any],
        edit_decisions: dict[str, Any],
        asset_manifest: dict[str, Any],
        resolved_cuts: list[dict],
        output_path: Path,
        profile: Optional[str],
    ) -> ToolResult:
        """Delegate to hyperframes_compose and run the mandatory final self-review.

        Governance: if HyperFrames is unavailable or fails, return a structured
        blocker — do NOT silently route to Remotion or FFmpeg. The agent must
        surface the blocker and get user approval before any runtime swap.
        """
        if not self._hyperframes_available():
            return ToolResult(
                success=False,
                error=(
                    "render_runtime='hyperframes' was locked at proposal, but "
                    "the HyperFrames runtime is not available on this machine. "
                    "Per governance this is a BLOCKER — surface it to the user "
                    "per AGENT_GUIDE.md > 'Escalate Blockers Explicitly' and wait "
                    "for approval before switching runtime. Requirements: "
                    "Node.js >= 22, FFmpeg, and npx on PATH. See "
                    "tools/video/hyperframes_compose.py for the specific missing piece."
                ),
            )

        try:
            from tools.video.hyperframes_compose import HyperFramesCompose
        except Exception as e:
            return ToolResult(
                success=False,
                error=f"Could not import hyperframes_compose: {e}",
            )

        workspace_path = (
            inputs.get("workspace_path")
            or str(output_path.parent.parent / "hyperframes")
        )

        # Pass the playbook through so the style bridge can emit CSS vars.
        playbook_data = inputs.get("playbook")
        if not playbook_data:
            playbook_name = (
                inputs.get("playbook_name")
                or (edit_decisions.get("metadata") or {}).get("playbook")
            )
            if playbook_name:
                try:
                    from styles.playbook_loader import load_playbook  # type: ignore
                    playbook_data = load_playbook(playbook_name)
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "Could not load style playbook %r for HyperFrames bridge: %s",
                        playbook_name,
                        exc,
                    )
                    playbook_data = None

        authored_workspace = (
            edit_decisions.get("composition_mode") == "atelier"
            or edit_decisions.get("renderer_family") == "bespoke"
            or bool(edit_decisions.get("bespoke", {}).get("entry"))
        )
        hf_inputs: dict[str, Any] = {
            "operation": "render_existing" if authored_workspace else "render",
            "workspace_path": workspace_path,
            "output_path": str(output_path),
            "edit_decisions": dict(edit_decisions, cuts=resolved_cuts),
            "asset_manifest": asset_manifest,
        }
        if playbook_data:
            hf_inputs["playbook"] = playbook_data
        if profile:
            hf_inputs["profile"] = profile
        if "quality" in inputs:
            hf_inputs["quality"] = inputs["quality"]
        if "fps" in inputs:
            hf_inputs["fps"] = inputs["fps"]
        if "strict" in inputs:
            hf_inputs["strict"] = inputs["strict"]
        if "skip_contrast" in inputs:
            hf_inputs["skip_contrast"] = inputs["skip_contrast"]
        if "strict_check" in inputs:
            hf_inputs["strict_check"] = inputs["strict_check"]
        if "snapshots" in inputs:
            hf_inputs["snapshots"] = inputs["snapshots"]

        render_result = HyperFramesCompose().execute(hf_inputs)

        if not render_result.success:
            return ToolResult(
                success=False,
                error=(
                    f"HyperFrames render failed: {render_result.error}. "
                    "Per governance: do NOT silently fall back to Remotion or "
                    "FFmpeg. Surface the failure to the user along with the "
                    "hyperframes_compose step log before proposing a swap."
                ),
                data=render_result.data,
            )

        # Post-render: mandatory final self-review (identical contract to the Remotion path).
        if output_path.exists():
            final_review = self._run_final_review(
                output_path,
                edit_decisions,
                inputs.get("proposal_packet"),
                narration_transcript_path=inputs.get("narration_transcript_path"),
                script_text=inputs.get("script_text") or self._read_text_file(
                    inputs.get("script_path")
                ),
            )
            if render_result.data is None:
                render_result.data = {}
            render_result.data["final_review"] = final_review
            render_result.data["final_review_status"] = final_review["status"]
            if final_review["status"] == "fail":
                return ToolResult(
                    success=False,
                    error=(
                        "Post-render self-review FAILED (HyperFrames). The output is not presentable.\n"
                        + "\n".join(f"  • {i}" for i in final_review.get("issues_found", []))
                    ),
                    data=render_result.data,
                )

        return render_result

    def _render_via_ffmpeg(
        self,
        *,
        inputs: dict[str, Any],
        edit_decisions: dict[str, Any],
        resolved_cuts: list[dict],
        output_path: Path,
        profile: Optional[str],
    ) -> ToolResult:
        """Explicit FFmpeg-only render path.

        Use when the proposal locked `render_runtime="ffmpeg"` — e.g. simple
        source-footage concat/trim jobs that don't benefit from composition.
        Still runs the mandatory final self-review.
        """
        options = inputs.get("options", {})
        subtitle_burn = options.get("subtitle_burn", True)

        subtitle_path = inputs.get("subtitle_path")
        if subtitle_burn and not subtitle_path:
            ed_subs = edit_decisions.get("subtitles", {})
            if ed_subs.get("enabled") and ed_subs.get("source"):
                subtitle_path = ed_subs["source"]

        compose_inputs = dict(inputs)
        compose_inputs["edit_decisions"] = dict(edit_decisions, cuts=resolved_cuts)
        compose_inputs["output_path"] = str(output_path)
        if subtitle_path:
            compose_inputs["subtitle_path"] = subtitle_path
        if profile:
            compose_inputs["profile"] = profile

        render_result = self._compose(compose_inputs)

        if render_result.success and output_path.exists():
            final_review = self._run_final_review(
                output_path,
                edit_decisions,
                inputs.get("proposal_packet"),
                narration_transcript_path=inputs.get("narration_transcript_path"),
                script_text=inputs.get("script_text") or self._read_text_file(
                    inputs.get("script_path")
                ),
            )
            if render_result.data is None:
                render_result.data = {}
            render_result.data["final_review"] = final_review
            render_result.data["final_review_status"] = final_review["status"]
            if final_review["status"] == "fail":
                return ToolResult(
                    success=False,
                    error=(
                        "Post-render self-review FAILED (FFmpeg). The output is not presentable.\n"
                        + "\n".join(f"  • {i}" for i in final_review.get("issues_found", []))
                    ),
                    data=render_result.data,
                )

        return render_result

    def _remotion_render(self, inputs: dict[str, Any]) -> ToolResult:
        """Render via Remotion (requires Node.js + npx).

        Handles compositions with still images, animated scenes, component
        types, and transitions using React-based frame-accurate rendering.
        Accepts edit_decisions (with resolved file paths) or raw composition_data.
        """
        composition_data = inputs.get("edit_decisions") or inputs.get("composition_data")
        if not composition_data:
            return ToolResult(
                success=False,
                error="edit_decisions or composition_data required for remotion_render",
            )

        renderer_family = composition_data.get("renderer_family", "explainer-data")
        composition_id = self._get_composition_id(renderer_family)
        if composition_id == "CinematicRenderer" and composition_data.get("overlays"):
            return ToolResult(
                success=False,
                error=(
                    "CinematicRenderer does not support non-empty overlays; remove overlays "
                    "or use a composition that supports them."
                ),
            )

        if not shutil.which("npx"):
            return ToolResult(
                success=False,
                error="npx not found. Install Node.js to use Remotion rendering.",
            )

        output_path = Path(inputs.get("output_path", "renders/remotion_output.mp4"))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        # Absolutise so the CLI can resolve the output regardless of cwd.
        output_path = output_path.resolve()

        # Deep-copy props so we don't mutate the original
        props = json.loads(json.dumps(composition_data))

        # Build a custom themeConfig from the playbook's actual colors.
        # This ensures every video gets a unique visual identity derived
        # from its production decisions — not picked from a preset menu.
        if "themeConfig" not in props:
            playbook_name = (
                props.get("playbook")
                or props.get("theme")
                or props.get("metadata", {}).get("playbook")
            )
            theme_config = self._build_theme_from_playbook(playbook_name, composition_data)
            if theme_config:
                props["themeConfig"] = theme_config

        # remotion-composer lives at project root
        composer_dir = Path(__file__).resolve().parent.parent.parent / "remotion-composer"
        if not composer_dir.exists():
            return ToolResult(
                success=False,
                error=f"Remotion composer project not found at {composer_dir}",
            )

        # Caption look: CaptionOverlay props from edit_decisions, passed through as-is.
        if isinstance((composition_data.get("subtitles") or {}).get("caption_props"), dict):
            props["captionProps"] = composition_data["subtitles"]["caption_props"]

        if composition_id == "CinematicRenderer":
            if not props.get("scenes") and props.get("cuts"):
                props["scenes"] = self._cuts_to_cinematic_scenes(props["cuts"])
            props.pop("cuts", None)
            if not props.get("scenes"):
                return ToolResult(
                    success=False,
                    error="CinematicRenderer received cuts but none could be adapted into scenes.",
                )

        requested_public_dir = inputs.get("public_dir")
        cleanup_public_dir = False
        public_dir: Path | None = None
        if requested_public_dir:
            public_dir = Path(requested_public_dir).resolve()
            if not public_dir.is_dir():
                return ToolResult(
                    success=False,
                    error=f"Remotion public_dir does not exist or is not a directory: {public_dir}",
                )
        else:
            # Unique per render. A name derived only from the output stem is
            # shared by every render of that output: concurrent renders
            # overwrite each other's staged media and the first to finish
            # deletes the other's inputs, and cleanup would also erase a
            # pre-existing directory that happened to match. The random suffix
            # means the dir we delete is always one this invocation created.
            public_dir = output_path.parent / f".remotion-public-{output_path.stem}-{secrets.token_hex(4)}"
            cleanup_public_dir = True

        # Everything from staging onward is guarded, so a failure during props
        # writing or command setup — not just during the render — still removes
        # the staged user media instead of leaving it on disk.
        props_path: Path | None = None
        staged_count = 0
        profile_name = inputs.get("profile")
        try:
            staged_count = self._stage_remotion_media(props, public_dir)
            if not staged_count and cleanup_public_dir:
                public_dir = None
            elif cleanup_public_dir:
                # We are about to override Remotion's public dir with our own, so
                # mirror the real one in — otherwise assets already staged into
                # remotion-composer/public/ by earlier pipeline stages 404.
                # Only for the dir we created and will delete; a caller-supplied
                # public_dir is their contract to populate, so leave it untouched.
                self._mirror_public_dir(composer_dir / "public", public_dir)

            # Each CLI must be able to reopen its own props until its render finishes.
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=output_path.parent,
                prefix=".remotion-props-", suffix=".json", delete=False,
            ) as f:
                props_path = Path(f.name)
                json.dump(props, f)

            cmd = [
                "npx", "remotion", "render",
                str(composer_dir / "src" / "index.tsx"),
                composition_id,
                str(output_path),
                # Use the `--props=<path>` equals form rather than two separate
                # args. On Windows, passing `--props` and the path separately makes
                # Remotion mis-parse the value (quote escaping differs), failing
                # with "neither valid JSON nor a file path". The equals form is the
                # API Remotion recommends for file paths and is cross-platform safe.
                f"--props={props_path}",
            ]
            if public_dir is not None:
                cmd.append(f"--public-dir={public_dir}")

            try:
                self._append_remotion_browser_executable(cmd, inputs)
            except ValueError as e:
                return ToolResult(success=False, error=str(e))

            # Apply media profile dimensions
            if profile_name:
                try:
                    from lib.media_profiles import get_profile
                    p = get_profile(profile_name)
                    cmd.extend(["--width", str(p.width), "--height", str(p.height)])
                except (ImportError, ValueError):
                    pass

            # Optional creator-facing render timeout. Remotion's `--timeout` (ms)
            # governs headless-browser setup and delayRender(); on slow machines or
            # restricted networks the default 30s browser setup times out with an
            # opaque failure. Pass it through and give the subprocess enough headroom
            # so run_command() does not kill Remotion before its own timeout fires.
            if inputs.get("remotion_concurrency"):
                try:
                    cmd.append(f"--concurrency={int(inputs['remotion_concurrency'])}")
                except (TypeError, ValueError):
                    pass

            remotion_timeout_ms = inputs.get("remotion_timeout_ms")
            scene_count = len(props.get("scenes") or props.get("cuts") or [])
            subprocess_timeout = max(600, scene_count * 15)
            if remotion_timeout_ms:
                try:
                    ms = int(remotion_timeout_ms)
                    cmd.append(f"--timeout={ms}")
                    subprocess_timeout = max(subprocess_timeout, ms // 1000 + 60)
                except (TypeError, ValueError):
                    pass

            # Invoke from inside the composer dir so npx can resolve the
            # local remotion binary via node_modules/.bin. Without this,
            # Windows npx cannot locate the CLI and returns "could not
            # determine executable to run".
            self.run_command(cmd, timeout=subprocess_timeout, cwd=composer_dir)
        except subprocess.CalledProcessError as e:
            # run_command uses check=True + capture_output, so the useful
            # Remotion diagnostics live in stderr/stdout — surface the tail
            # instead of the bare "returned non-zero exit status 1".
            detail = (e.stderr or e.stdout or "").strip()
            tail = "\n".join(detail.splitlines()[-25:]) if detail else "(no output captured)"
            return ToolResult(
                success=False,
                error=f"Remotion render failed (exit {e.returncode}):\n{tail}",
            )
        except subprocess.TimeoutExpired as e:
            return ToolResult(
                success=False,
                error=(
                    f"Remotion render timed out after {e.timeout}s. If the headless "
                    "browser is slow to start, raise remotion_timeout_ms (ms)."
                ),
            )
        except Exception as e:
            return ToolResult(success=False, error=f"Remotion render failed: {e}")
        finally:
            if props_path is not None:
                props_path.unlink(missing_ok=True)
            if cleanup_public_dir and public_dir is not None and public_dir.exists():
                shutil.rmtree(public_dir, ignore_errors=True)

        if not output_path.exists():
            return ToolResult(
                success=False,
                error=f"Remotion render completed but output file missing: {output_path}",
            )

        return ToolResult(
            success=True,
            data={
                "operation": "remotion_render",
                "output": str(output_path),
                "profile": profile_name,
                "staged_media_count": staged_count,
            },
            artifacts=[str(output_path)],
        )

    # ------------------------------------------------------------------
    # Final self-review — mandatory post-render inspection
    # ------------------------------------------------------------------

    # Punctuation/SSML-leak words that should NEVER appear in rendered audio.
    # When a TTS engine reads a literal "..." as the word "dot", or a "—" as
    # "hyphen", those leak into the transcript. Catching these in the final
    # review is the difference between catching a bad voice render in-tool
    # vs. shipping a video that says "dot dot dot" twelve times. CRITICAL.
    _TTS_PUNCTUATION_LEAK_WORDS = {
        "dot", "dots", "ellipsis", "period", "periods",
        "comma", "commas", "semicolon", "colon",
        "dash", "hyphen", "emdash", "endash",
        "parenthesis", "bracket", "brace",
        "asterisk", "slash", "backslash",
        "exclamation", "question mark",
    }

    @staticmethod
    def _read_text_file(path: str | Path | None) -> str | None:
        """Read a small text file if given a path; None-safe and exception-safe."""
        if not path:
            return None
        try:
            return Path(path).read_text(encoding="utf-8")
        except Exception:
            return None

    @classmethod
    def _tokenize(cls, text: str) -> list[str]:
        """Split text into comparable word tokens (lowercased, punctuation
        stripped, numeric-word-aware). Empty tokens dropped."""
        import re

        # Strip Hebrew niqqud/cantillation so pointed and unpointed text match;
        # maqaf acts as a hyphen and geresh as an apostrophe.
        text = re.sub(r"[\u0591-\u05BD\u05BF\u05C1\u05C2\u05C4\u05C5\u05C7]", "", text)
        text = text.replace("\u05BE", "-").replace("\u05F3", "'")
        # Preserve hyphenated words as single tokens ("many-worlds" -> "many-worlds").
        # Drop everything except letters/digits of any script, hyphens, apostrophes.
        cleaned = re.sub(r"[^\w\-' ]+|_", " ", text.lower())
        return [t for t in cleaned.split() if t and t != "-"]

    @classmethod
    def _compare_transcript_to_script(
        cls,
        transcript_path: Path,
        script_text: str,
    ) -> dict[str, Any]:
        """Compare a word-level transcript against the source script.

        Purpose: catch TTS failures that look fine on audio-volume/duration
        checks but produce garbage content. The canonical example is
        Chirp3-HD reading ellipses ("...") literally as the word "dot" — our
        volume check says "narration present, not clipped" and the video
        ships. This check diffs the actual transcribed audio against what
        was supposed to be said, and flags:

        - Spurious punctuation-leak words ("dot", "comma", "hyphen", etc.)
          that appear in audio but not script → CRITICAL
        - Overall word-accuracy ratio against script → SUGGESTION if < 0.9

        Returns the transcript_comparison section of final_review, or a
        placeholder with an issue describing why the check couldn't run
        (missing transcript, missing script) so the review never goes
        silently quiet on this contract.
        """
        result: dict[str, Any] = {
            "transcript_matches_script": False,
            "word_accuracy": None,
            "script_word_count": 0,
            "transcript_word_count": 0,
            "spurious_punctuation_words": [],
            "issues": [],
        }

        if not transcript_path or not Path(transcript_path).is_file():
            result["issues"].append(
                "transcript_comparison skipped: narration_transcript not provided"
            )
            return result
        if not script_text:
            result["issues"].append(
                "transcript_comparison skipped: script_text not provided"
            )
            return result

        try:
            transcript_data = json.loads(Path(transcript_path).read_text(encoding="utf-8"))
        except Exception as e:
            result["issues"].append(f"transcript_comparison could not parse transcript: {e}")
            return result

        transcript_words = [
            w.get("word", "").strip() for w in transcript_data.get("word_timestamps", [])
        ]
        transcript_tokens = cls._tokenize(" ".join(transcript_words))
        script_tokens = cls._tokenize(script_text)

        result["script_word_count"] = len(script_tokens)
        result["transcript_word_count"] = len(transcript_tokens)

        if not script_tokens or not transcript_tokens:
            result["issues"].append(
                f"transcript_comparison: empty token set "
                f"(script={len(script_tokens)}, transcript={len(transcript_tokens)})"
            )
            return result

        # --- Punctuation-leak detection (TTS reading literal punctuation) ---
        script_set = set(script_tokens)
        leak_occurrences: dict[str, int] = {}
        for token in transcript_tokens:
            if token in cls._TTS_PUNCTUATION_LEAK_WORDS and token not in script_set:
                leak_occurrences[token] = leak_occurrences.get(token, 0) + 1

        if leak_occurrences:
            formatted = ", ".join(
                f"{w!r}×{n}" for w, n in sorted(leak_occurrences.items(), key=lambda x: -x[1])
            )
            result["spurious_punctuation_words"] = [
                {"word": w, "count": n} for w, n in leak_occurrences.items()
            ]
            result["issues"].append(
                f"TTS punctuation leak: transcript contains {formatted} — "
                f"these words are NOT in the script, which means the voice "
                f"engine is reading literal punctuation aloud. Rewrite the "
                f"script to eliminate the corresponding characters (ellipses, "
                f"em-dashes, etc.) and regenerate narration."
            )

        # --- Word accuracy via set overlap (cheap & ordering-insensitive) ---
        # We don't penalize small word-order differences or minor TTS
        # hallucinations; we just want to know "did 90%+ of the script's
        # content make it into the audio." Using set overlap on the script
        # side is robust to transcription noise.
        matched = sum(1 for t in script_tokens if t in set(transcript_tokens))
        accuracy = matched / max(1, len(script_tokens))
        result["word_accuracy"] = round(accuracy, 3)
        result["transcript_matches_script"] = accuracy >= 0.9 and not leak_occurrences

        if accuracy < 0.9:
            result["issues"].append(
                f"Low transcript-to-script match: only {accuracy:.0%} of script "
                f"words appear in the transcribed audio ({matched}/"
                f"{len(script_tokens)}). Narration may be truncated, mispronounced, "
                f"or the wrong script was used."
            )

        return result

    def _run_final_review(
        self,
        output_path: Path,
        edit_decisions: dict[str, Any] | None = None,
        proposal_packet: dict[str, Any] | None = None,
        narration_transcript_path: str | Path | None = None,
        script_text: str | None = None,
    ) -> dict[str, Any]:
        """Run post-render self-review and produce a final_review artifact.

        This is the governance contract: the compose runtime MUST inspect
        the actual rendered output before marking the stage complete.
        Never claim a video is ready without a real probe + frame sample.

        When `proposal_packet` is provided, its
        `production_plan.render_runtime` is compared against
        `edit_decisions.render_runtime` so `runtime_swap_detected` can
        actually flip. Without it, we fall back to
        `edit_decisions.metadata.proposal_render_runtime` (which the edit
        director can set explicitly to opt into swap detection).

        Returns a dict conforming to final_review.schema.json.
        """
        log = logging.getLogger("video_compose.final_review")
        issues: list[str] = []

        # --- 1. Technical probe via ffprobe ---
        technical_probe: dict[str, Any] = {
            "valid_container": False,
            "issues": [],
        }
        try:
            cmd = [
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(output_path),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if proc.returncode == 0:
                probe_data = json.loads(proc.stdout)
                fmt = probe_data.get("format", {})
                streams = probe_data.get("streams", [])
                video_stream = next(
                    (s for s in streams if s.get("codec_type") == "video"), {}
                )
                audio_stream = next(
                    (s for s in streams if s.get("codec_type") == "audio"), {}
                )

                duration = float(fmt.get("duration", 0))
                width = int(video_stream.get("width", 0))
                height = int(video_stream.get("height", 0))
                fps_str = video_stream.get("r_frame_rate", "0/1")
                fps = self._parse_probe_fps(fps_str)

                technical_probe = {
                    "valid_container": bool(video_stream),
                    "duration_seconds": round(duration, 2),
                    "resolution": f"{width}x{height}",
                    "fps": fps,
                    "has_audio": bool(audio_stream),
                    "codec": video_stream.get("codec_name", "unknown"),
                    "file_size_bytes": int(fmt.get("size", 0)),
                    "issues": [],
                }

                # Sanity checks
                if duration < 1.0:
                    technical_probe["issues"].append(
                        f"Output is only {duration:.1f}s — suspiciously short"
                    )

                # Check target duration from edit_decisions
                target_dur = None
                if edit_decisions:
                    target_dur = (
                        edit_decisions.get("total_duration_seconds")
                        or edit_decisions.get("metadata", {}).get("target_duration_seconds")
                    )
                if target_dur and target_dur > 0:
                    drift_pct = abs(duration - target_dur) / target_dur
                    if drift_pct > 0.25:
                        technical_probe["issues"].append(
                            f"Duration drift: rendered {duration:.1f}s vs target {target_dur}s "
                            f"({drift_pct:.0%} off). Review pacing or trim."
                        )
                    technical_probe["target_duration"] = target_dur
                    technical_probe["duration_drift_pct"] = round(drift_pct * 100, 1)
                if width < 320 or height < 240:
                    technical_probe["issues"].append(
                        f"Resolution {width}x{height} is very low"
                    )
                if not audio_stream:
                    technical_probe["issues"].append("No audio stream in output")
            else:
                technical_probe["issues"].append(
                    f"ffprobe failed with exit code {proc.returncode}"
                )
        except FileNotFoundError:
            technical_probe["issues"].append("ffprobe not found — cannot validate output")
        except Exception as e:
            technical_probe["issues"].append(f"ffprobe error: {e}")

        issues.extend(technical_probe.get("issues", []))

        # --- 2. Visual spotcheck: sample 4 frames ---
        visual_spotcheck: dict[str, Any] = {
            "frames_sampled": 0,
            "frame_paths": [],
            "black_frames_detected": False,
            "broken_overlays": False,
            "missing_assets": False,
            "unreadable_text": False,
            "issues": [],
        }
        duration = technical_probe.get("duration_seconds", 0)
        if duration > 0 and technical_probe.get("valid_container"):
            try:
                frame_dir = output_path.parent / ".final_review_frames"
                frame_dir.mkdir(parents=True, exist_ok=True)
                # Sample at 10%, 35%, 65%, 90% of duration
                sample_points = [0.10, 0.35, 0.65, 0.90]
                frame_paths = []
                for i, pct in enumerate(sample_points):
                    ts = round(duration * pct, 2)
                    frame_path = frame_dir / f"review_frame_{i}.png"
                    cmd = [
                        "ffmpeg", "-y", "-ss", str(ts),
                        "-i", str(output_path),
                        "-frames:v", "1", "-q:v", "2",
                        str(frame_path),
                    ]
                    subprocess.run(cmd, capture_output=True, timeout=15)
                    if frame_path.exists():
                        frame_paths.append(str(frame_path))

                        # Check for black frames (file size heuristic:
                        # a 1920x1080 PNG of pure black is ~5KB)
                        if frame_path.stat().st_size < 2000:
                            visual_spotcheck["black_frames_detected"] = True

                visual_spotcheck["frames_sampled"] = len(frame_paths)
                visual_spotcheck["frame_paths"] = frame_paths

                if len(frame_paths) < 4:
                    visual_spotcheck["issues"].append(
                        f"Only {len(frame_paths)}/4 frames extracted — some timestamps may be out of range"
                    )
                if visual_spotcheck["black_frames_detected"]:
                    visual_spotcheck["issues"].append(
                        "Black frame detected — possible missing asset or failed render segment"
                    )
            except Exception as e:
                visual_spotcheck["issues"].append(f"Frame sampling error: {e}")

        issues.extend(visual_spotcheck.get("issues", []))

        # --- 3. Audio spotcheck ---
        audio_spotcheck: dict[str, Any] = {
            "narration_present": False,
            "music_present": False,
            "unexpected_silence": False,
            "clipping_detected": False,
            "mix_intelligible": True,
            "mean_volume_db": None,
            "issues": [],
        }
        if technical_probe.get("has_audio") and duration > 0:
            try:
                # Use ffmpeg volumedetect to check audio levels
                cmd = [
                    "ffmpeg", "-i", str(output_path),
                    "-vn", "-af", "volumedetect", "-f", "null", "-",
                ]
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=60
                )
                stderr = proc.stderr or ""
                # Parse mean_volume and max_volume
                mean_vol = None
                max_vol = None
                for line in stderr.split("\n"):
                    if "mean_volume:" in line:
                        try:
                            mean_vol = float(line.split("mean_volume:")[1].strip().split()[0])
                        except (ValueError, IndexError):
                            pass
                    if "max_volume:" in line:
                        try:
                            max_vol = float(line.split("max_volume:")[1].strip().split()[0])
                        except (ValueError, IndexError):
                            pass

                audio_spotcheck["mean_volume_db"] = mean_vol  # None => not measured

                if mean_vol is not None:
                    if mean_vol < SILENCE_FLOOR_DB:
                        audio_spotcheck["unexpected_silence"] = True
                        audio_spotcheck["issues"].append(
                            f"Mean volume {mean_vol:.1f} dB — effectively silent"
                        )
                    # Assume narration present if mean volume is reasonable
                    if mean_vol > -40:
                        audio_spotcheck["narration_present"] = True
                    # Assume music present if audio exists (conservative)
                    if mean_vol > -50:
                        audio_spotcheck["music_present"] = True

                if max_vol is not None and max_vol > -0.5:
                    audio_spotcheck["clipping_detected"] = True
                    audio_spotcheck["issues"].append(
                        f"Max volume {max_vol:.1f} dB — possible clipping"
                    )

            except Exception as e:
                audio_spotcheck["issues"].append(f"Audio analysis error: {e}")

            try:
                # mean_volume is an RMS average a loud music bed satisfies on
                # its own. Integrated LUFS is the programme-level figure
                # delivery actually cares about. Negative-only gate.
                # Its own try: a volumedetect failure must not silently skip
                # the LUFS probe, nor the reverse.
                lufs_proc = subprocess.run(
                    ["ffmpeg", "-i", str(output_path), "-vn", "-af", "ebur128",
                     "-f", "null", "-"],
                    capture_output=True, text=True, timeout=120,
                )
                for line in (lufs_proc.stderr or "").split("\n"):
                    if line.strip().startswith("I:") and "LUFS" in line:
                        try:
                            audio_spotcheck["integrated_lufs"] = float(
                                line.split("I:")[1].strip().split()[0]
                            )
                        except (ValueError, IndexError):
                            pass
                lufs = audio_spotcheck.get("integrated_lufs")
                if lufs is not None and lufs < LUFS_DELIVERY_FLOOR:
                    audio_spotcheck["issues"].append(
                        f"Integrated loudness {lufs:.1f} LUFS is below the "
                        f"{LUFS_DELIVERY_FLOOR} LUFS floor — programme audio too quiet"
                    )
            except Exception as e:
                audio_spotcheck["issues"].append(f"Loudness analysis error: {e}")
        elif technical_probe.get("valid_container") and not technical_probe.get("has_audio"):
            # Total audio loss is worse than a quiet mix, not exempt from
            # review because there was no audio for the probes above to
            # measure (spec W4.2).
            audio_spotcheck["issues"].append(
                "Output has no audio stream — total audio loss"
            )

        # A gate that did not run must say so. Never a silent skip. Outside
        # the has_audio branch above so total audio loss gets this bookkeeping
        # too, not just a quiet-but-measured mix (spec W4.2).
        if "integrated_lufs" not in audio_spotcheck:
            audio_spotcheck["loudness_verdict"] = (
                "indeterminate — integrated loudness not measured; "
                "LUFS floor gate did not run"
            )
            audio_spotcheck["issues"].append(
                "Integrated loudness could not be measured — LUFS floor "
                "gate skipped, loudness indeterminate"
            )
        else:
            audio_spotcheck["loudness_verdict"] = (
                f"measured — {audio_spotcheck['integrated_lufs']:.1f} LUFS"
            )

        # Narration was promised. Volume alone cannot PROVE narration, but a
        # measured silence disproves it — so this gate may only fire on a
        # measurement that actually happened. Analysis failure or a quiet-but-
        # nonsilent mix is INDETERMINATE, mirroring the subtitle burn-in
        # treatment: never assert a verdict nothing measured.
        if edit_decisions:
            narration_expected = bool(
                ((edit_decisions.get("audio") or {}).get("narration") or {})
                .get("segments")
            )
            if narration_expected:
                mv = audio_spotcheck.get("mean_volume_db")
                if audio_spotcheck["narration_present"]:
                    audio_spotcheck["narration_verdict"] = (
                        f"measured — narration-level audio present "
                        f"(mean {mv:.1f} dB)"
                    )
                elif (technical_probe.get("valid_container")
                        and not technical_probe.get("has_audio")):
                    # ffprobe measured: no audio stream exists at all.
                    audio_spotcheck["narration_verdict"] = (
                        "measured — output has no audio stream"
                    )
                    audio_spotcheck["issues"].append(
                        "Narration expected in edit_decisions but not detected "
                        "in the output — narration missing"
                    )
                elif mv is None:
                    audio_spotcheck["narration_verdict"] = (
                        "indeterminate — audio was not measured "
                        "(volumedetect failed, timed out, or did not run)"
                    )
                    audio_spotcheck["issues"].append(
                        "Narration expected but audio analysis did not "
                        "complete — narration presence indeterminate, "
                        "not verified"
                    )
                elif mv < SILENCE_FLOOR_DB:
                    # Strictly below, exactly as the `unexpected_silence`
                    # check above and the constant's own definition ("BELOW
                    # this the mix provably carries no audible programme
                    # audio"). At exactly SILENCE_FLOOR_DB the silence
                    # detector says "not silent", so this gate must not
                    # claim a proof it does not have — it falls through to
                    # indeterminate.
                    audio_spotcheck["narration_verdict"] = (
                        f"measured — no audible programme audio "
                        f"(mean {mv:.1f} dB)"
                    )
                    audio_spotcheck["issues"].append(
                        "Narration expected in edit_decisions but not detected "
                        "in the output — narration missing"
                    )
                else:
                    audio_spotcheck["narration_verdict"] = (
                        f"indeterminate — mix level {mv:.1f} dB is too low to "
                        "distinguish narration from a bed; presence neither "
                        "proven nor disproven (transcript comparison is the "
                        "authoritative narration check)"
                    )
                    audio_spotcheck["issues"].append(
                        f"Narration expected but mean level {mv:.1f} dB cannot "
                        "confirm or refute it — narration presence "
                        "indeterminate"
                    )

        issues.extend(audio_spotcheck.get("issues", []))

        # --- 4. Promise preservation ---
        promise_preservation: dict[str, Any] = {
            "delivery_promise_honored": True,
            "silent_downgrade_detected": False,
            "runtime_swap_detected": False,
            "issues": [],
        }
        if edit_decisions:
            renderer_family = edit_decisions.get("renderer_family", "")
            promise_preservation["renderer_family_used"] = renderer_family

            # Runtime governance — record what actually ran and flag a swap.
            # Three sources of truth, in priority order:
            #   1. proposal_packet.production_plan.render_runtime (authoritative)
            #   2. edit_decisions.metadata.proposal_render_runtime (if edit stage
            #      explicitly copied it to opt into in-tool swap detection)
            #   3. edit_decisions.render_runtime itself (cannot detect a swap in
            #      this case — reviewer does cross-artifact comparison instead)
            render_runtime_edit = (edit_decisions.get("render_runtime") or "").strip().lower()
            if render_runtime_edit:
                promise_preservation["render_runtime_used"] = render_runtime_edit

                proposal_runtime: str | None = None
                runtime_source: str | None = None
                if proposal_packet:
                    pp_runtime = (
                        (proposal_packet.get("production_plan") or {}).get("render_runtime")
                        or ""
                    ).strip().lower()
                    if pp_runtime:
                        proposal_runtime = pp_runtime
                        runtime_source = "proposal_packet.production_plan.render_runtime"
                if proposal_runtime is None:
                    md_runtime = (
                        (edit_decisions.get("metadata") or {}).get("proposal_render_runtime")
                        or ""
                    ).strip().lower()
                    if md_runtime:
                        proposal_runtime = md_runtime
                        runtime_source = "edit_decisions.metadata.proposal_render_runtime"

                if proposal_runtime is None:
                    promise_preservation["runtime_swap_check"] = (
                        "skipped — no proposal_packet or proposal_render_runtime "
                        "metadata provided. Reviewer skill does cross-artifact "
                        "comparison separately."
                    )
                elif proposal_runtime != render_runtime_edit:
                    promise_preservation["runtime_swap_detected"] = True
                    promise_preservation["runtime_swap_check"] = (
                        f"detected — source: {runtime_source}"
                    )
                    promise_preservation["issues"].append(
                        f"render_runtime changed between proposal ({proposal_runtime}) "
                        f"and compose ({render_runtime_edit}) — this is a contract "
                        f"violation unless a render_runtime_selection decision was logged."
                    )
                else:
                    promise_preservation["runtime_swap_check"] = (
                        f"ok — proposal and edit agree ({runtime_source})"
                    )

            delivery_data = (
                edit_decisions.get("metadata", {}).get("delivery_promise")
                or edit_decisions.get("delivery_promise")
            )
            if delivery_data:
                try:
                    from lib.delivery_promise import DeliveryPromise
                    promise = DeliveryPromise.from_dict(delivery_data)
                    cuts = edit_decisions.get("cuts", [])
                    result = promise.validate_cuts(cuts)
                    motion_ratio = result.get("motion_ratio", 0)
                    promise_preservation["motion_ratio_actual"] = round(motion_ratio, 3)

                    if not result["valid"]:
                        promise_preservation["delivery_promise_honored"] = False
                        for v in result["violations"]:
                            promise_preservation["issues"].append(v)

                    # Detect silent downgrade: motion-led promise but <50% motion
                    if (delivery_data.get("type") == "motion_led"
                            and motion_ratio < 0.5):
                        promise_preservation["silent_downgrade_detected"] = True
                        promise_preservation["issues"].append(
                            f"Motion-led promise but only {motion_ratio:.0%} motion — "
                            f"silent downgrade to still-led"
                        )
                except Exception as e:
                    promise_preservation["issues"].append(
                        f"Could not validate delivery promise: {e}"
                    )

        issues.extend(promise_preservation.get("issues", []))

        # --- 5. Subtitle check ---
        subtitle_check: dict[str, Any] = {
            "subtitles_expected": False,
            "subtitles_present": False,
            "issues": [],
        }
        if edit_decisions:
            ed_subs = edit_decisions.get("subtitles", {})
            subtitle_check["subtitles_expected"] = bool(ed_subs.get("enabled"))

            # Check if output has subtitle stream
            if technical_probe.get("valid_container"):
                try:
                    cmd = [
                        "ffprobe", "-v", "quiet", "-print_format", "json",
                        "-show_streams", "-select_streams", "s",
                        str(output_path),
                    ]
                    proc = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=15
                    )
                    if proc.returncode == 0:
                        sub_data = json.loads(proc.stdout)
                        sub_streams = sub_data.get("streams", [])
                        subtitle_check["subtitles_present"] = len(sub_streams) > 0

                    # If subtitles were expected but not found as a stream,
                    # they may be burned in (which is fine — not a failure)
                    if (subtitle_check["subtitles_expected"]
                            and not subtitle_check["subtitles_present"]):
                        # Check if subtitle_path was used (burned in)
                        sub_source = ed_subs.get("source")
                        if sub_source and Path(sub_source).exists():
                            # Burn-in leaves no subtitle stream, and we never
                            # inspected the pixels — so presence is UNKNOWN.
                            # Do not assert it: a fabricated pass here hides a
                            # failed burn-in behind a clean review.
                            subtitle_check["inspected"] = False
                            subtitle_check["verdict"] = (
                                "indeterminate — burned-in, not inspected"
                            )
                        else:
                            subtitle_check["issues"].append(
                                "Subtitles expected but not found in output and "
                                "no subtitle source file exists for burn-in"
                            )
                except Exception as e:
                    subtitle_check["issues"].append(f"Subtitle check error: {e}")

        issues.extend(subtitle_check.get("issues", []))

        # --- 6. Transcript-vs-script comparison ---
        # Catches content-level TTS failures (the classic "Chirp reads `...`
        # as the word 'dot'" trap) that volume-based audio checks miss.
        # Only runs when caller provides both the transcript and script; when
        # skipped, issues list records that so the silence is visible.
        transcript_comparison = self._compare_transcript_to_script(
            Path(narration_transcript_path) if narration_transcript_path else None,
            script_text,
        )
        issues.extend(transcript_comparison.get("issues", []))

        # --- 7. Determine overall status ---
        critical_issues = [
            i for i in issues
            if any(kw in i.lower() for kw in [
                "silent downgrade",
                "effectively silent", "ffprobe failed", "suspiciously short",
                "tts punctuation leak",  # reading literal punctuation aloud
                "narration missing",       # promised narration absent
                "programme audio too quiet",
            ])
        ]

        # Issues recording a measurement that did NOT happen. Nothing was
        # disproven, so these are not critical — but nothing was verified
        # either, so they must not read as a clean pass. Matched by marker
        # phrase, the same keyword technique the critical list uses; both
        # markers are tails of the indeterminate issues written above and
        # appear in no critical or benign issue.
        indeterminate_issues = [
            i for i in issues
            if any(kw in i.lower() for kw in [
                "presence indeterminate",  # narration never measured
                "loudness indeterminate",  # LUFS floor gate never ran
            ])
        ]

        # Branch on the booleans these checks already computed, not on
        # scanning `issues` for prose that nothing emits. No emitter ever
        # wrote the literal string "delivery promise violation" here — that
        # phrase belongs to `_pre_compose_validation`, a different gate
        # entirely — so a real promise violation or runtime swap used to
        # read as a clean pass (spec W4.1). Total audio loss got the same
        # treatment: only a *quiet* mix was in the keyword list above, so a
        # render that lost its whole audio stream was not critical either
        # (spec W4.2).
        promise_broken = (
            promise_preservation.get("delivery_promise_honored") is False
            or promise_preservation.get("runtime_swap_detected")
        )
        total_audio_loss = bool(
            technical_probe.get("valid_container")
            and not technical_probe.get("has_audio")
        )

        if critical_issues or promise_broken or total_audio_loss:
            status = "revise"
            recommended_action = "re_render"
        elif indeterminate_issues:
            # A gate could not measure what it checks. A human must look;
            # this render is unverified, not finished.
            status = "needs_verification"
            recommended_action = "human_review"
        elif issues:
            status = "pass"
            recommended_action = "present_to_user"
        else:
            status = "pass"
            recommended_action = "present_to_user"

        if not technical_probe.get("valid_container"):
            status = "fail"
            recommended_action = "re_render"

        final_review = {
            "version": "1.0",
            "output_path": str(output_path),
            "status": status,
            "checks": {
                "technical_probe": technical_probe,
                "visual_spotcheck": visual_spotcheck,
                "audio_spotcheck": audio_spotcheck,
                "promise_preservation": promise_preservation,
                "subtitle_check": subtitle_check,
                "transcript_comparison": transcript_comparison,
            },
            "issues_found": issues,
            "recommended_action": recommended_action,
        }

        log.info(
            "Final review: status=%s, issues=%d, action=%s",
            status, len(issues), recommended_action,
        )

        return final_review

    @staticmethod
    def _parse_probe_fps(fps_str: str) -> float:
        """Parse ffprobe fps string like '30/1' or '24000/1001'."""
        try:
            if "/" in fps_str:
                num, den = fps_str.split("/")
                return round(int(num) / max(int(den), 1), 2)
            return float(fps_str)
        except (ValueError, ZeroDivisionError):
            return 0.0

    def _burn_subtitles(self, inputs: dict[str, Any]) -> ToolResult:
        """Burn subtitle file into video."""
        input_path = Path(inputs["input_path"])
        subtitle_path = Path(inputs["subtitle_path"])
        output_path = Path(inputs.get("output_path", str(input_path.with_stem(f"{input_path.stem}_subtitled"))))

        if not input_path.exists():
            return ToolResult(success=False, error=f"Input not found: {input_path}")
        if not subtitle_path.exists():
            return ToolResult(success=False, error=f"Subtitle file not found: {subtitle_path}")

        style = inputs.get("subtitle_style", {})
        ass_style = self._build_subtitle_style(style)
        sub_escaped = str(subtitle_path.resolve()).replace("\\", "/").replace(":", "\\:")
        codec = inputs.get("codec", "libx264")
        crf = inputs.get("crf", 23)

        cmd = [
            "ffmpeg", "-y",
            "-i", str(input_path),
            "-vf", f"subtitles='{sub_escaped}':force_style='{ass_style}'",
            "-c:v", codec, "-crf", str(crf),
            "-c:a", "copy",
            str(output_path),
        ]

        self.run_command(cmd)

        return ToolResult(
            success=True,
            data={
                "operation": "burn_subtitles",
                "output": str(output_path),
            },
            artifacts=[str(output_path)],
        )

    def _overlay(self, inputs: dict[str, Any]) -> ToolResult:
        """Composite overlay images/videos on top of base video."""
        input_path = Path(inputs["input_path"])
        overlays = inputs.get("overlays", [])
        output_path = Path(inputs.get("output_path", str(input_path.with_stem(f"{input_path.stem}_overlay"))))
        codec = inputs.get("codec", "libx264")
        crf = inputs.get("crf", 23)

        if not input_path.exists():
            return ToolResult(success=False, error=f"Input not found: {input_path}")
        if not overlays:
            return ToolResult(success=False, error="No overlays provided")

        # Build complex filter for each overlay
        input_args = ["-i", str(input_path)]
        filter_parts = []
        prev_label = "0:v"

        for i, ov in enumerate(overlays):
            asset_path = Path(ov["asset_path"])
            if not asset_path.exists():
                return ToolResult(success=False, error=f"Overlay asset not found: {asset_path}")

            input_args.extend(["-i", str(asset_path)])

            x = int(ov.get("x", 0))
            y = int(ov.get("y", 0))
            start = ov.get("start_seconds", 0)
            end = ov.get("end_seconds")
            opacity = ov.get("opacity", 1.0)

            overlay_input = f"{i + 1}:v"

            # Scale overlay if dimensions specified
            if "width" in ov and "height" in ov:
                w = int(ov["width"])
                h = int(ov["height"])
                filter_parts.append(f"[{overlay_input}]scale={w}:{h}[ov_scaled_{i}]")
                overlay_input = f"ov_scaled_{i}"

            # Build enable expression for timed overlays
            enable = f"between(t,{start},{end})" if end else f"gte(t,{start})"
            out_label = f"v{i}"

            filter_parts.append(
                f"[{prev_label}][{overlay_input}]overlay={x}:{y}:enable='{enable}'[{out_label}]"
            )
            prev_label = out_label

        filter_complex = ";".join(filter_parts)

        cmd = ["ffmpeg", "-y"]
        cmd.extend(input_args)
        cmd.extend(["-filter_complex", filter_complex])
        cmd.extend(["-map", f"[{prev_label}]", "-map", "0:a?"])
        cmd.extend(["-c:v", codec, "-crf", str(crf), "-c:a", "copy"])
        cmd.append(str(output_path))

        self.run_command(cmd)

        return ToolResult(
            success=True,
            data={
                "operation": "overlay",
                "overlay_count": len(overlays),
                "output": str(output_path),
            },
            artifacts=[str(output_path)],
        )

    def _encode(self, inputs: dict[str, Any]) -> ToolResult:
        """Re-encode video with a specific profile/codec settings."""
        input_path = Path(inputs["input_path"])
        output_path = Path(inputs.get("output_path", str(input_path.with_stem(f"{input_path.stem}_encoded"))))
        codec = inputs.get("codec", "libx264")
        crf = inputs.get("crf", 23)
        preset = inputs.get("preset", "medium")
        profile_name = inputs.get("profile")

        if not input_path.exists():
            return ToolResult(success=False, error=f"Input not found: {input_path}")

        cmd = [
            "ffmpeg", "-y",
            "-i", str(input_path),
            "-c:v", codec, "-crf", str(crf), "-preset", preset,
            "-c:a", "aac", "-b:a", "192k",
        ]

        # Apply media profile if specified
        if profile_name:
            try:
                from lib.media_profiles import get_profile
                profile = get_profile(profile_name)
                # Fit the source display aspect, including SAR, to square pixels.
                cmd.extend([
                    "-vf",
                    f"scale=w='max(2,round(min({profile.width},{profile.height}*dar)/2)*2)':"
                    f"h='max(2,round(min({profile.height},{profile.width}/dar)/2)*2)',setsar=1,"
                    f"pad={profile.width}:{profile.height}:(ow-iw)/2:(oh-ih)/2",
                ])
                cmd.extend(["-r", str(profile.fps)])
            except (ImportError, ValueError):
                pass  # proceed without profile

        cmd.append(str(output_path))
        self.run_command(cmd)

        return ToolResult(
            success=True,
            data={
                "operation": "encode",
                "codec": codec,
                "crf": crf,
                "profile": profile_name,
                "output": str(output_path),
            },
            artifacts=[str(output_path)],
        )

    @staticmethod
    def _resolve_subtitle_style(
        explicit_style: dict | None,
        edit_decisions: dict | None,
        playbook: dict | None,
    ) -> dict:
        """Resolve subtitle style with layered priority.

        Priority: explicit_style > edit_decisions.subtitles.style > playbook > defaults.
        This prevents every video from looking identical (Arial bold white).
        """
        # Start with minimal fallback defaults
        resolved = {
            "font": "Inter",
            "font_size": 28,
            "bold": True,
            "outline_width": 2,
            "shadow": 0,
            "margin_v": 40,
            "alignment": 2,
        }

        # Layer 1: Playbook-derived style
        if playbook:
            typo = playbook.get("typography", {})
            colors = playbook.get("visual_language", {}).get("color_palette", {})
            if typo.get("body", {}).get("family"):
                resolved["font"] = typo["body"]["family"]
            if colors.get("text"):
                resolved["primary_color"] = colors["text"]
            if colors.get("background"):
                resolved["outline_color"] = colors["background"]
                # Semi-transparent background for readability
                bg = colors["background"]
                resolved["back_color"] = bg

        # Layer 2: edit_decisions subtitle style
        if edit_decisions:
            ed_style = (edit_decisions.get("subtitles") or {}).get("style")
            # The schema types `style` as a STRING — the display mode, one of
            # sentence / word-by-word / karaoke. A dict is the older in-tree
            # convention: a bag of ASS overrides merged key by key. Both are in
            # the wild, so accept both; calling .items() on the schema-valid
            # form raised AttributeError and failed the whole render.
            if isinstance(ed_style, str):
                resolved["style"] = ed_style
            elif isinstance(ed_style, dict):
                for k, v in ed_style.items():
                    if v is not None:
                        resolved[k] = v

        # Layer 3: Explicit override (highest priority)
        if explicit_style:
            for k, v in explicit_style.items():
                if v is not None:
                    resolved[k] = v

        return resolved

    @staticmethod
    def _build_subtitle_style(style: dict) -> str:
        """Build ASS force_style string from style dict."""

        def _safe(val: Any) -> str:
            # Every value below ends up inside -vf "...force_style='...'". Drop the
            # characters that let a value close the quoted literal or start a new filter.
            return "".join(c for c in str(val) if c not in "'\\:,;[]=")

        parts = []
        parts.append(f"FontName={_safe(style.get('font', 'Inter'))}")
        parts.append(f"FontSize={_safe(style.get('font_size', 28))}")
        parts.append(f"Bold={1 if style.get('bold', True) else 0}")
        if style.get("primary_color"):
            parts.append(f"PrimaryColour={_safe(style['primary_color'])}")
        if style.get("outline_color"):
            parts.append(f"OutlineColour={_safe(style['outline_color'])}")
        if style.get("back_color"):
            parts.append(f"BackColour={_safe(style['back_color'])}")
        border_style = style.get("border_style", 1)
        parts.append(f"BorderStyle={_safe(border_style)}")
        parts.append(f"Outline={_safe(style.get('outline_width', 2))}")
        parts.append(f"Shadow={_safe(style.get('shadow', 0))}")
        parts.append(f"MarginV={_safe(style.get('margin_v', 40))}")
        parts.append(f"Alignment={_safe(style.get('alignment', 2))}")
        return ",".join(parts)

    @staticmethod
    def _build_atempo(factor: float) -> str:
        """Build atempo filter chain for audio speed adjustment."""
        filters = []
        remaining = factor
        while remaining > 100.0:
            filters.append("atempo=100.0")
            remaining /= 100.0
        while remaining < 0.5:
            filters.append("atempo=0.5")
            remaining /= 0.5
        filters.append(f"atempo={remaining:.4f}")
        return ",".join(filters)
