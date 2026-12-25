"""Remotion caption burn tool — **runtime-specific (Remotion-only)**.

Renders animated word-by-word captions onto a talking-head video using
the Remotion CaptionOverlay component. Falls back to FFmpeg subtitle
burning if Remotion is not available.

The tool:
1. Converts word-level transcript segments to Remotion WordCaption JSON
2. Writes a props file for the TalkingHead composition
3. Renders via ``npx remotion render``
4. Returns the captioned video path

Fallback: if Remotion is unavailable, burns subtitles at the bottom of
the frame using FFmpeg's ``subtitles`` filter with bold styling.

## Runtime scope

This tool is **Remotion-specific** and deliberately has no HyperFrames
counterpart in Phase 1. Word-level caption burn parity on the HyperFrames
runtime is explicitly deferred work (see ``skills/core/hyperframes.md`` →
"What stays Remotion-only in Phase 1").

If a brief requires word-level/karaoke captions, lock
``render_runtime="remotion"`` at proposal even if the rest of the
composition would otherwise be a good fit for HyperFrames. Do NOT attempt
to bolt this tool onto a HyperFrames workspace — the TalkingHead
composition ID and ``WordCaption`` prop shape it emits are tied to the
React scene stack in ``remotion-composer/``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import shutil
import time
import os
import tempfile
from pathlib import Path
from typing import Any

from lib.paths import REPO_ROOT
from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    ToolResult,
    ToolStability,
    ToolTier,
)


# ---------------------------------------------------------------------- #
#  Thai (scriptio continua) caption support
# ---------------------------------------------------------------------- #
#
# Thai is written without spaces between words. Whisper's word timestamps
# for Thai are byte-level BPE fragments — often a single consonant or a
# detached tone mark ("ร", "ู้", "ไ", "หม") — so passing them straight to
# CaptionOverlay renders "สู ง แล": broken syllables separated by spaces.
# For Thai we re-join the fragments of each segment, segment the text into
# real words (pythainlp newmm when installed), map every word back to the
# timing of the fragments it covers, and render with no word separator.

_THAI_CHAR = re.compile(r"[฀-๿]")
_LATIN_CHAR = re.compile(r"[A-Za-z]")
# A plain trailing " " inside an inline-block caption word collapses to zero
# width in headless Chromium; a non-breaking space survives.
_NBSP = " "


def _is_thai(text: str) -> bool:
    thai = len(_THAI_CHAR.findall(text))
    return thai > 0 and thai >= len(_LATIN_CHAR.findall(text))


def _thai_tokenize(text: str) -> list[str]:
    """Split Thai text into words; whitespace runs are kept as tokens."""
    try:
        from pythainlp.tokenize import word_tokenize
    except ImportError:  # fallback: keep only the spaces the text already has
        return [t for t in re.split(r"(\s+)", text) if t]
    return [t for t in word_tokenize(text, engine="newmm", keep_whitespace=True) if t]


def _apply_text_corrections(
    chars: list[str], times: list[tuple[float, float]], corr: dict[str, str]
) -> tuple[list[str], list[tuple[float, float]]]:
    """Case-insensitive substring corrections on a per-character timeline.

    Replacement characters inherit the time span of the text they replace,
    so the corrected word keeps its original timing even if its length
    changes. Matching uses ``re.IGNORECASE``, whose simple case folding
    keeps match offsets aligned with the original character timeline.
    """
    for wrong in sorted(corr, key=len, reverse=True):
        right = corr[wrong]
        if not wrong or wrong == right:
            continue
        pattern = re.compile(re.escape(wrong), re.IGNORECASE)
        text = "".join(chars)
        out_c: list[str] = []
        out_t: list[tuple[float, float]] = []
        pos = 0
        for m in pattern.finditer(text):
            i, j = m.start(), m.end()
            out_c.extend(chars[pos:i])
            out_t.extend(times[pos:i])
            span = (times[i][0], times[j - 1][1])
            out_c.extend(right)
            out_t.extend([span] * len(right))
            pos = j
        out_c.extend(chars[pos:])
        out_t.extend(times[pos:])
        chars, times = out_c, out_t
    return chars, times


def _thai_timeline_to_captions(
    chars: list[str], times: list[tuple[float, float]]
) -> list[dict]:
    """Tokenize a per-character timeline into caption words (seconds → ms)."""
    text = "".join(chars)
    words: list[dict] = []
    pos = 0
    for tok in _thai_tokenize(text):
        start, end = pos, pos + len(tok) - 1
        pos += len(tok)
        if not tok.strip():
            # Keep real spaces (e.g. around English words or between
            # phrases) visible by attaching them to the previous word.
            if words and not words[-1]["word"].endswith(_NBSP):
                words[-1]["word"] += _NBSP
            continue
        words.append({
            "word": tok,
            "startMs": int(times[start][0] * 1000),
            "endMs": int(times[end][1] * 1000),
        })
    if words:
        words[-1]["word"] = words[-1]["word"].rstrip(_NBSP)
        words[-1]["pageBreakAfter"] = True
    return words


def _even_timeline(text: str, start: float, end: float) -> tuple[list[str], list[tuple[float, float]]]:
    """Spread a phrase evenly over [start, end] one character at a time."""
    text = text.strip()
    n = max(len(text), 1)
    step = (end - start) / n
    return list(text), [(start + i * step, start + (i + 1) * step) for i in range(len(text))]


class RemotionCaptionBurn(BaseTool):
    name = "remotion_caption_burn"
    version = "0.1.0"
    tier = ToolTier.CORE
    capability = "subtitle"
    provider = "remotion"
    stability = ToolStability.EXPERIMENTAL
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.DETERMINISTIC

    dependencies = ["cmd:ffmpeg", "cmd:ffprobe"]
    install_instructions = (
        "Remotion (optional, preferred): npm install in remotion-composer/\n"
        "FFmpeg (required for fallback): https://ffmpeg.org/download.html"
    )
    agent_skills = ["remotion-best-practices", "ffmpeg"]

    capabilities = [
        "burn_remotion_captions",
        "burn_ffmpeg_captions_fallback",
    ]

    # Motion, separately from the typography and layout `preset` fuses into one
    # value. Declared above input_schema so the enum below is spelled from it
    # rather than restated — `PRESETS` and its schema enum are two literals that
    # have never been able to diverge observably, and this one is not going to
    # start that habit off.
    ANIMATION_PRESETS = ("none", "fade", "pop")

    input_schema = {
        "type": "object",
        "required": ["input_path", "output_path"],
        "properties": {
            "input_path": {
                "type": "string",
                "description": "Path to the input video (enhanced talking-head footage).",
            },
            "output_path": {
                "type": "string",
                "description": "Path for the output video with captions burned in.",
            },
            "segments": {
                "type": "array",
                "description": (
                    "Word-level transcript segments from transcriber tool. "
                    "Each segment has 'words' array with {word, start, end}."
                ),
            },
            "srt_path": {
                "type": "string",
                "description": (
                    "Path to an SRT file. Used as an alternative to segments. "
                    "If both provided, segments take priority."
                ),
            },
            "words_per_page": {
                "type": "integer",
                "default": 4,
                "description": (
                    "Words shown at once in the caption overlay. Defaults to 4 "
                    "(6 for Thai, whose captions are segmented into words and "
                    "rendered without spaces automatically)."
                ),
            },
            "font_size": {
                "type": "integer",
                "default": 52,
                "description": "Font size for captions.",
            },
            "highlight_color": {
                "type": "string",
                "default": "#22D3EE",
                "description": "Highlight color for the active word (hex).",
            },
            "preset": {
                "type": "string",
                "enum": ["default", "reel_pop"],
                "default": "default",
                "description": (
                    "Caption look. 'default' is the shipped one. 'reel_pop' is "
                    "the 9:16 short-form look: per-word scale pop, heavy stroke, "
                    "uppercase, no pill, and a proportional safe zone."
                ),
            },
            "animation_preset": {
                "type": "string",
                "enum": list(ANIMATION_PRESETS),
                "description": (
                    "Caption MOTION, independently of the typography and layout "
                    "'preset' fuses in with it. 'pop' is the per-word scale "
                    "impulse plus the page entrance; 'fade' is the entrance "
                    "alone; 'none' is neither. Deliberately has NO default: "
                    "absent means 'whatever preset implies' and emits no prop, "
                    "which is what keeps every existing render byte-identical. "
                    "Pass it to override — {'preset': 'reel_pop', "
                    "'animation_preset': 'none'} is reel_pop's type treatment "
                    "holding still, which no preset value can express. 'pop' is "
                    "a fixed 0.16 impulse and carries a 0.4 word-gap floor, so "
                    "the growing word cannot touch its neighbour at the peak."
                ),
            },
            "safe_zone": {
                "type": "object",
                "description": (
                    "Proportional keep-clear margins, overriding the preset's. "
                    "{'bottom': fraction of frame height, 'sides': fraction of "
                    "frame width}. A 9:16 reel wants bottom ~0.18 so captions "
                    "clear Instagram's own lower UI band."
                ),
            },
            "fps": {
                "type": "integer",
                "default": 30,
                "description": "Render frame rate. Must match the input video.",
            },
            "run_id": {
                "type": "string",
                "description": (
                    "Scopes staged media to one run. Without it every render "
                    "stages into the same shared public/talking-head/ dir, so a "
                    "batch of reels whose masters share a filename overwrite "
                    "each other. Staged media is deleted after the render "
                    "either way; run_id only groups it while it is live."
                ),
            },
            "caption_props": {"type": "object", "description": "Extra CaptionOverlay props passed through as captionProps."},
            "corrections": {
                "type": "object",
                "description": (
                    "Dictionary of word corrections for common misrecognitions. "
                    "Keys are the wrong word (case-insensitive), values are the "
                    "correct replacement. Example: {\"cloud\": \"Claude\"}."
                ),
            },
            "overlays": {
                "type": "array",
                "description": (
                    "Array of overlay objects to render on top of the video. "
                    "Each overlay has: type (text_card, stat_card, callout, "
                    "comparison, bar_chart, line_chart, pie_chart, kpi_grid, "
                    "hero_title, section_title, stat_reveal), in_seconds, "
                    "out_seconds, position (lower_third, upper_third, "
                    "left_panel, right_panel, full_overlay), and component-"
                    "specific props (text, stat, chartData, etc.). "
                    "See asset_manifest overlays from the asset-director."
                ),
            },
            "force_ffmpeg": {
                "type": "boolean",
                "default": False,
                "description": "Force FFmpeg fallback even if Remotion is available.",
            },
        },
    }

    resource_profile = ResourceProfile(cpu_cores=4, ram_mb=2048, vram_mb=0, disk_mb=500)
    idempotency_key_fields = [
        "input_path", "segments", "srt_path", "corrections", "words_per_page",
        "font_size", "highlight_color", "overlays", "force_ffmpeg", "caption_props",
        "preset", "animation_preset", "safe_zone", "fps",
    ]
    side_effects = ["writes captioned video to output_path"]
    user_visible_verification = [
        "Play the output video and verify captions appear at the bottom of the frame",
        "Check that the active word is highlighted in the specified color",
        "Verify face is not occluded by caption text",
    ]

    # ------------------------------------------------------------------ #
    #  Remotion detection
    # ------------------------------------------------------------------ #

    def _find_remotion_root(self) -> Path | None:
        """Find the remotion-composer directory relative to the repo."""
        p = REPO_ROOT / "remotion-composer"
        if (
            p.is_dir()
            and (p / "package.json").exists()
            and (p / "node_modules").is_dir()
        ):
            return p
        return None

    def _remotion_available(self) -> bool:
        return (
            shutil.which("npx") is not None
            and self._find_remotion_root() is not None
        )

    # ------------------------------------------------------------------ #
    #  Word caption conversion
    # ------------------------------------------------------------------ #

    @staticmethod
    def _segments_are_thai(segments: list[dict]) -> bool:
        """Caption mode for transcriber segments, judged on the source text."""
        return _is_thai(" ".join(
            seg.get("text") or "".join(w.get("word", "") for w in seg.get("words", []))
            for seg in segments
        ))

    def _segments_to_word_captions(
        self,
        segments: list[dict],
        corrections: dict[str, str] | None = None,
        thai: bool | None = None,
    ) -> list[dict]:
        """Convert transcriber segments to [{word, startMs, endMs}, ...].

        ``thai`` is the caption mode; ``None`` detects it from the source
        text. Rendering must use the same mode (see ``execute``).
        """
        captions: list[dict] = []
        corr = {k.lower(): v for k, v in (corrections or {}).items()}

        if thai is None:
            thai = self._segments_are_thai(segments)
        if thai:
            return self._thai_segments_to_word_captions(segments, corrections or {})

        for seg in segments:
            words = seg.get("words", [])
            if words:
                for w in words:
                    raw = w["word"].strip()
                    fixed = corr.get(raw.lower().strip(".,!?;:"), raw)
                    # Preserve trailing punctuation from original
                    trailing = ""
                    if raw and raw[-1] in ".,!?;:":
                        trailing = raw[-1]
                    if fixed != raw and not fixed.endswith(trailing):
                        fixed = fixed + trailing
                    caption = {
                        "word": fixed,
                        "startMs": int(w["start"] * 1000),
                        "endMs": int(w["end"] * 1000),
                    }
                    # transcriber emits per-word `probability`. Reel speech is
                    # transcribed off a mixed music track (no stem separation
                    # exists in this repo), so the caption stage needs the
                    # confidence to gate on rather than printing ASR guesses.
                    if w.get("probability") is not None:
                        caption["confidence"] = w["probability"]
                    captions.append(caption)
            elif "text" in seg:
                text_words = seg["text"].strip().split()
                dur = seg["end"] - seg["start"]
                per_word = dur / max(len(text_words), 1)
                for i, tw in enumerate(text_words):
                    fixed = corr.get(tw.lower().strip(".,!?;:"), tw)
                    captions.append({
                        "word": fixed,
                        "startMs": int((seg["start"] + i * per_word) * 1000),
                        "endMs": int((seg["start"] + (i + 1) * per_word) * 1000),
                    })
        return captions

    def _thai_segments_to_word_captions(
        self, segments: list[dict], corrections: dict[str, str]
    ) -> list[dict]:
        """Thai: merge Whisper fragments into words, one page per segment."""
        captions: list[dict] = []
        for seg in segments:
            chars: list[str] = []
            times: list[tuple[float, float]] = []
            words = seg.get("words") or []
            if words:
                for w in words:
                    frag = w.get("word", "")
                    chars.extend(frag)
                    times.extend([(w["start"], w["end"])] * len(frag))
                # Drop leading/trailing whitespace of the joined segment.
                while chars and not chars[0].strip():
                    chars.pop(0); times.pop(0)
                while chars and not chars[-1].strip():
                    chars.pop(); times.pop()
            elif seg.get("text"):
                chars, times = _even_timeline(seg["text"], seg["start"], seg["end"])
            if not chars:
                continue
            chars, times = _apply_text_corrections(chars, times, corrections)
            captions.extend(_thai_timeline_to_captions(chars, times))
        return captions

    @staticmethod
    def _caption_word_separator(thai: bool) -> str | None:
        """Separator CaptionOverlay should use for a caption mode.

        The mode comes from the source text, never from corrected captions:
        a correction can tip the Latin/Thai balance and must not change how
        captions that were already built are joined.
        """
        return "" if thai else None

    def _srt_to_word_captions(
        self,
        srt_path: str,
        corrections: dict[str, str] | None = None,
        thai: bool | None = None,
    ) -> list[dict]:
        """Parse SRT file into word captions (``thai=None`` detects the mode)."""
        content = Path(srt_path).read_text(encoding="utf-8")
        blocks = re.split(r"\n[ \t]*\n", content.strip())
        corr = {k.lower(): v for k, v in (corrections or {}).items()}
        captions: list[dict] = []
        if thai is None:
            thai = _is_thai(content)

        for block in blocks:
            lines = block.strip().split("\n")
            if len(lines) < 3:
                continue
            m = re.match(
                r"(\d{2}):(\d{2}):(\d{2}),(\d{3})\s*-->\s*"
                r"(\d{2}):(\d{2}):(\d{2}),(\d{3})",
                lines[1],
            )
            if not m:
                continue
            start_ms = (
                int(m.group(1)) * 3600000
                + int(m.group(2)) * 60000
                + int(m.group(3)) * 1000
                + int(m.group(4))
            )
            end_ms = (
                int(m.group(5)) * 3600000
                + int(m.group(6)) * 60000
                + int(m.group(7)) * 1000
                + int(m.group(8))
            )
            text = " ".join(lines[2:]).strip()
            if thai:
                chars, times = _even_timeline(text, start_ms / 1000, end_ms / 1000)
                chars, times = _apply_text_corrections(chars, times, corrections or {})
                captions.extend(_thai_timeline_to_captions(chars, times))
                continue
            words = text.split()
            per_word = (end_ms - start_ms) / max(len(words), 1)
            for i, w in enumerate(words):
                fixed = corr.get(w.lower().strip(".,!?;:"), w)
                captions.append({
                    "word": fixed,
                    "startMs": int(start_ms + i * per_word),
                    "endMs": int(start_ms + (i + 1) * per_word),
                })
        return captions

    # ------------------------------------------------------------------ #
    #  Remotion render
    # ------------------------------------------------------------------ #

    def _render_remotion(
        self,
        input_path: str,
        output_path: str,
        captions: list[dict],
        words_per_page: int,
        font_size: int,
        highlight_color: str,
        overlays: list[dict] | None = None,
        preset: str = "default",
        animation_preset: str | None = None,
        safe_zone: dict | None = None,
        fps: int = 30,
        run_id: str | None = None,
        thai: bool = False,
        caption_props: dict | None = None,
    ) -> ToolResult:
        root = self._find_remotion_root()
        if root is None:
            return ToolResult(success=False, error="Remotion root not found")

        # Get video duration in frames
        dur_cmd = [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "csv=p=0",
            input_path,
        ]
        dur_result = self.run_command(dur_cmd)
        dur_out = dur_result.stdout
        duration_s = float(dur_out.strip().split("\n")[0])
        total_frames = math.ceil(duration_s * fps)

        # Detect video dimensions
        dim_cmd = [
            "ffprobe", "-v", "error",
            "-select_streams", "v:0",
            "-show_entries", "stream=width,height",
            "-of", "csv=p=0:s=x",
            input_path,
        ]
        dim_result = self.run_command(dim_cmd)
        dim_parts = dim_result.stdout.strip().split("x")
        width = int(dim_parts[0])
        height = int(dim_parts[1])

        # Copy video to Remotion public folder. Without a run_id every render
        # shares one directory, so a batch of reels whose masters are all named
        # e.g. master.mp4 overwrite each other mid-flight. Two masters can also
        # collide *inside* one run when they share a stem, hence the per-source
        # segment.
        source_key = self._source_key(input_path)
        rel_dir = (
            f"talking-head/{run_id}/{source_key}" if run_id
            else f"talking-head/{source_key}"
        )
        pub_dir = root / "public" / rel_dir
        pub_dir.mkdir(parents=True, exist_ok=True)
        video_filename = Path(input_path).name
        dest_video = pub_dir / video_filename
        shutil.copy2(input_path, dest_video)

        # Build props JSON. staticFile() rejects a "public/" prefix outright
        # (TypeError, no render), so the path is relative to public/.
        props = {
            "videoSrc": f"{rel_dir}/{video_filename}",
            "captions": captions,
            "overlays": overlays or [],
            "wordsPerPage": words_per_page,
            "fontSize": font_size,
            "highlightColor": highlight_color,
            **({"captionProps": caption_props} if caption_props else {}),
        }
        if preset != "default":
            props["captionPreset"] = preset
        # Only an explicit request emits the key. An absent value must leave the
        # props JSON byte-identical to what talking-head and avatar-spokesperson
        # render today; TypeScript resolves it from the preset instead.
        if animation_preset is not None:
            props["captionAnimation"] = animation_preset
        if safe_zone:
            props["captionSafeZone"] = safe_zone
        separator = self._caption_word_separator(thai)
        if separator is not None:
            props["captionWordSeparator"] = separator
        props_dir = root / "public" / "demo-props"
        props_dir.mkdir(parents=True, exist_ok=True)
        props_file = props_dir / (
            f"caption-burn-{run_id}-{source_key}.json" if run_id
            else f"caption-burn-{source_key}.json"
        )
        props_file.write_text(json.dumps(props, indent=2), encoding="utf-8")

        # Render (use npx.cmd on Windows for subprocess compatibility)
        import sys
        npx_bin = "npx.cmd" if sys.platform == "win32" else "npx"
        render_cmd = [
            npx_bin, "remotion", "render",
            "TalkingHead",
            f"--props={props_file.relative_to(root)}",
            f"--width={width}", f"--height={height}", f"--fps={fps}",
            f"--frames=0-{total_frames - 1}",
            "--codec=h264", "--crf=18",
            f"--output={str(Path(output_path).resolve())}",
        ]
        try:
            self.run_command(render_cmd, cwd=str(root))
        finally:
            # pub_dir ends in source_key, whose digest is of *this* resolved
            # input path, so no other source can be staged inside it — this call
            # owns it and sweeps it whether the render succeeded or raised.
            # Un-scoped renders used to keep theirs, back when the leaf was the
            # bare stem: one dir per stem, overwritten on every rerun, so the
            # footprint stayed flat. Once the digest made the leaf per-source it
            # became one dir per distinct source path, kept forever, and a
            # pipeline that burns many files fills the disk with copies of them.
            #
            # Sweeping only our own leaf is the bounded rule that cannot delete
            # a directory a concurrent render still needs. An age or count cap
            # would evict *other* sources' dirs, and a slow neighbouring render
            # would lose its media mid-flight. The one caller that shares this
            # leaf is a second burn of the same source path under the same
            # run_id (or, un-scoped, of the same source at all) — and those two
            # already write the same props filename and clobber each other, so
            # they were never concurrency-safe here to begin with.
            shutil.rmtree(pub_dir, ignore_errors=True)
            if run_id:
                # The run dir above it is shared by every source in the batch,
                # so it goes only once it is empty — rmdir refuses while a
                # sibling burn of the same run is still staged there.
                try:
                    pub_dir.parent.rmdir()
                except OSError:
                    pass

        if not Path(output_path).exists():
            return ToolResult(success=False, error="Remotion render produced no output")

        return ToolResult(
            success=True,
            data={
                "method": "remotion",
                "output": output_path,
                "duration_seconds": round(duration_s, 2),
                "total_frames": total_frames,
                "caption_count": len(captions),
                "overlay_count": len(overlays or []),
                "words_per_page": words_per_page,
                "preset": preset,
                "fps": fps,
            },
            artifacts=[output_path],
        )

    # ------------------------------------------------------------------ #
    #  FFmpeg fallback
    # ------------------------------------------------------------------ #

    def _render_ffmpeg(
        self,
        input_path: str,
        output_path: str,
        captions: list[dict],
        thai: bool = False,
    ) -> ToolResult:
        """Fall back to FFmpeg subtitle burning at bottom of frame."""
        # Generate temporary SRT from word captions
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)

        srt_lines = []
        idx = 1
        # Group into pages of ~4 words
        page_size = 4
        separator = self._caption_word_separator(thai)
        joiner = " " if separator is None else separator
        pages: list[list[dict]] = []
        current: list[dict] = []
        for c in captions:
            current.append(c)
            if len(current) >= page_size or c.get("pageBreakAfter"):
                pages.append(current)
                current = []
        if current:
            pages.append(current)
        for page in pages:
            text = joiner.join(c["word"] for c in page).replace(_NBSP, " ")
            start = page[0]["startMs"]
            end = page[-1]["endMs"]
            srt_lines.append(str(idx))
            srt_lines.append(
                f"{self._ms_to_srt(start)} --> {self._ms_to_srt(end)}"
            )
            srt_lines.append(text)
            srt_lines.append("")
            idx += 1

        tmp_fd, tmp_name = tempfile.mkstemp(
            prefix="_tmp_captions_", suffix=".srt", dir=Path(output_path).parent
        )
        tmp_srt = Path(tmp_name)
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(srt_lines))
            # Escape path for FFmpeg subtitles filter (Windows colon issue)
            srt_escaped = str(tmp_srt).replace("\\", "/").replace(":", "\\:")

            cmd = [
                "ffmpeg", "-y",
                "-i", input_path,
                "-vf", (
                    f"subtitles='{srt_escaped}'"
                    ":force_style='FontName=Segoe UI,FontSize=24,Bold=1,"
                    "PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,"
                    "Outline=3,Shadow=2,Alignment=2,MarginV=100'"
                ),
                "-c:v", "libx264", "-preset", "fast", "-crf", "18",
                "-pix_fmt", "yuv420p",
                "-c:a", "copy",
                output_path,
            ]
            self.run_command(cmd)

        finally:
            try:
                tmp_srt.unlink()
            except OSError:
                pass

        if not Path(output_path).exists():
            return ToolResult(success=False, error="FFmpeg subtitle burn produced no output")

        return ToolResult(
            success=True,
            data={
                "method": "ffmpeg_fallback",
                "output": output_path,
                "caption_count": len(captions),
                "note": "Used FFmpeg fallback. Install Remotion for animated captions.",
            },
            artifacts=[output_path],
        )

    @staticmethod
    def _source_key(input_path: str) -> str:
        """Stem plus a short digest of the resolved source path.

        Two masters in one batch can share a stem in different folders
        (``a/clip.mp4`` and ``b/clip.mp4``). Keyed on the stem alone they stage
        to the same file under public/ and write the same props file, so the
        second overwrites the first and one reel renders the other's master.
        The digest is of the resolved path — not the clock, not a random value
        — so the same input always stages to the same directory and a dir left
        behind by a failed render can still be traced back to its source.
        """
        digest = hashlib.sha256(
            str(Path(input_path).resolve()).encode("utf-8")
        ).hexdigest()[:8]
        return f"{Path(input_path).stem}-{digest}"

    @staticmethod
    def _ms_to_srt(ms: int) -> str:
        h = ms // 3600000
        m = (ms % 3600000) // 60000
        s = (ms % 60000) // 1000
        rem = ms % 1000
        return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"

    # ------------------------------------------------------------------ #
    #  Look / staging input validation
    # ------------------------------------------------------------------ #

    PRESETS = ("default", "reel_pop")
    # run_id lands in a filesystem path under remotion-composer/public/, so it
    # is whitelisted rather than sanitised — a traversal here writes anywhere.
    # \Z, not $: $ also matches before a trailing newline, so "reel\n" passed
    # the whitelist and became a directory name with a newline in it.
    _RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
    _SAFE_ZONE_KEYS = ("bottom", "sides")

    @classmethod
    def _validate_look(cls, inputs: dict[str, Any]) -> str | None:
        """Return an error message for a bad look/staging input, else None."""
        preset = inputs.get("preset", "default")
        if preset not in cls.PRESETS:
            return f"Unknown preset {preset!r}. Expected one of {list(cls.PRESETS)}."

        # None is legal and is not a member: it means "resolve from preset", and
        # the resolution happens in TypeScript so the table exists once. Python
        # never guesses what an absent value renders as.
        animation_preset = inputs.get("animation_preset")
        if animation_preset is not None and animation_preset not in cls.ANIMATION_PRESETS:
            return (
                f"Unknown animation_preset {animation_preset!r}. "
                f"Expected one of {list(cls.ANIMATION_PRESETS)}."
            )

        fps = inputs.get("fps", 30)
        if not isinstance(fps, int) or isinstance(fps, bool) or fps <= 0:
            return f"fps must be a positive integer, got {fps!r}."

        run_id = inputs.get("run_id")
        if run_id is not None and not (
            isinstance(run_id, str) and cls._RUN_ID_RE.match(run_id)
        ):
            return (
                f"run_id must match {cls._RUN_ID_RE.pattern} "
                f"(letters, digits, dot, dash, underscore), got {run_id!r}."
            )

        safe_zone = inputs.get("safe_zone")
        if safe_zone is None:
            return None
        if not isinstance(safe_zone, dict):
            return f"safe_zone must be an object, got {type(safe_zone).__name__}."
        unknown = set(safe_zone) - set(cls._SAFE_ZONE_KEYS)
        if unknown:
            # Closed, because an unknown key on the TS side is silently ignored
            # and the caption then renders in the wrong place with no error.
            return (
                f"Unknown safe_zone keys: {sorted(unknown)}. "
                f"Expected {list(cls._SAFE_ZONE_KEYS)}."
            )
        if "bottom" not in safe_zone:
            return "safe_zone requires 'bottom'."
        for key in cls._SAFE_ZONE_KEYS:
            if key not in safe_zone:
                continue
            value = safe_zone[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return f"safe_zone.{key} must be a number, got {value!r}."
            # Fractions of the frame. Half the frame is already absurd; past it
            # the box has negative width or sits off the top.
            if not 0 <= value < 0.5:
                return f"safe_zone.{key} must be a fraction in [0, 0.5), got {value!r}."
        return None

    # ------------------------------------------------------------------ #
    #  Main execute
    # ------------------------------------------------------------------ #

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        input_path = inputs["input_path"]
        output_path = inputs["output_path"]
        corrections = inputs.get("corrections")
        force_ffmpeg = inputs.get("force_ffmpeg", False)
        words_per_page = inputs.get("words_per_page")
        font_size = inputs.get("font_size", 52)
        highlight_color = inputs.get("highlight_color", "#22D3EE")
        preset = inputs.get("preset", "default")
        # No default, deliberately (R3). None means "resolve from preset", and
        # that resolution lives only in TypeScript.
        animation_preset = inputs.get("animation_preset")
        safe_zone = inputs.get("safe_zone")
        fps = inputs.get("fps", 30)
        run_id = inputs.get("run_id")

        look_error = self._validate_look(inputs)
        if look_error:
            return ToolResult(success=False, error=look_error)

        if not Path(input_path).exists():
            return ToolResult(success=False, error=f"Input video not found: {input_path}")

        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        start = time.time()

        # Build word captions from segments or SRT
        segments = inputs.get("segments")
        srt_path = inputs.get("srt_path")

        # Decide the caption mode once, from the source text, and use it for
        # conversion, the word separator and the default page size alike.
        if segments:
            thai = self._segments_are_thai(segments)
            captions = self._segments_to_word_captions(segments, corrections, thai=thai)
        elif srt_path:
            thai = _is_thai(Path(srt_path).read_text(encoding="utf-8"))
            captions = self._srt_to_word_captions(srt_path, corrections, thai=thai)
        else:
            return ToolResult(
                success=False,
                error="Provide either 'segments' (from transcriber) or 'srt_path'.",
            )

        if words_per_page is None:
            # Thai words are short and pages also break at segment ends, so
            # a slightly larger page reads as a natural phrase.
            words_per_page = 6 if thai else 4

        if not captions:
            return ToolResult(success=False, error="No caption words extracted.")

        overlays = inputs.get("overlays")

        # Choose render method
        if not force_ffmpeg and self._remotion_available():
            result = self._render_remotion(
                input_path, output_path, captions,
                words_per_page, font_size, highlight_color,
                overlays=overlays,
                preset=preset, animation_preset=animation_preset,
                safe_zone=safe_zone, fps=fps, run_id=run_id,
                thai=thai, caption_props=inputs.get("caption_props"),
            )
            # What rendered is what was asked for. When nothing was asked for,
            # TypeScript resolved it from the preset and Python does not guess —
            # the value stays None and no key is written.
            rendered_animation = animation_preset
        else:
            result = self._render_ffmpeg(input_path, output_path, captions, thai=thai)
            # A static SRT burn animates nothing, whatever was requested.
            rendered_animation = "none" if animation_preset else None
            # The fallback burns static SRT: it cannot express the pop, the
            # safe zone, or a non-default fps. Saying so is the difference
            # between a downgrade and a silent lie — a caller that asked for
            # reel_pop and got plain subtitles must be able to tell.
            if result.success and result.data is not None:
                dropped = [
                    name
                    for name, value in (
                        ("preset", preset if preset and preset != "default" else None),
                        # Guarded on the RAW input, not the resolved one: a caller
                        # who asked for "none" and got "none" lost nothing, and a
                        # caller who asked for nothing lost the preset's implied
                        # motion — which "preset" above already reports. Resolving
                        # first would fire this row on every fallback render.
                        (
                            "animation_preset",
                            animation_preset
                            if animation_preset and animation_preset != "none"
                            else None,
                        ),
                        ("safe_zone", safe_zone),
                        ("caption_props", inputs.get("caption_props")),
                        # Mirrors the preset guard: a permanently-firing row makes
                        # the rest of the list illegible. Honest limit — an explicit
                        # 30 is indistinguishable from no request, and is told
                        # nothing was dropped.
                        ("fps", fps if fps != 30 else None),
                    )
                    if value
                ]
                result.data["preset"] = "default"
                result.data["requested_preset"] = preset
                # Beside requested_preset for the same reason: the echo says
                # what rendered ("none"), so what was asked for has to survive
                # somewhere or the loss is unattributable.
                if animation_preset is not None:
                    result.data["requested_animation_preset"] = animation_preset
                result.data["degraded"] = True
                result.data["unhonoured_inputs"] = dropped
                if dropped:
                    result.data["note"] = (
                        "Used FFmpeg fallback: static SRT burn-in. "
                        f"Ignored {', '.join(dropped)} — the fallback cannot express "
                        "per-word pop, motion, a safe zone, or a custom fps. Install "
                        "Remotion for animated captions."
                    )

        # Report the ASR confidence that came through so a caption stage can
        # gate on it. Reel speech is transcribed off a mixed music track, so a
        # low mean here means the burn is printing guesses.
        if result.success and result.data is not None:
            result.data.update(self._confidence_stats(captions))
            # Written here, not in _render_remotion: this is the one point both
            # render paths converge, so the echo cannot drift between them.
            if rendered_animation is not None:
                result.data["animation_preset"] = rendered_animation
            # Both paths must write the key. The fallback set it True above;
            # without this the Remotion path leaves it absent, and a caller
            # asking `burn.data["degraded"]` raises on every good render. The
            # alternative — every caller writing `.get("degraded", False)` —
            # hides the difference between "not degraded" and "the tool did not
            # say", which is the guess this tool exists not to make.
            result.data.setdefault("degraded", False)

        result.duration_seconds = round(time.time() - start, 2)
        return result

    # Below this a word is more likely wrong than right at reel speed.
    LOW_CONFIDENCE = 0.6

    @classmethod
    def _confidence_stats(cls, captions: list[dict]) -> dict[str, Any]:
        """Aggregate per-word ASR confidence. Empty when the source had none."""
        values = [c["confidence"] for c in captions if "confidence" in c]
        if not values:
            return {"word_confidence": None}
        return {
            "word_confidence": {
                "mean": round(sum(values) / len(values), 3),
                "min": round(min(values), 3),
                "counted": len(values),
                "low_confidence_words": sum(v < cls.LOW_CONFIDENCE for v in values),
            }
        }
