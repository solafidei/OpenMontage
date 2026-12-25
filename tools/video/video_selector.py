"""Capability-level video selector that routes between generation and stock providers.

Provider discovery is automatic — any BaseTool with capability="video_generation"
is picked up from the registry.  Adding a new video provider requires only creating
the tool file in tools/video/; no changes to this selector are needed.
"""

from __future__ import annotations

import logging
import os

from tools.base_tool import (
    BaseTool,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolStatus,
    ToolTier,
)

logger = logging.getLogger(__name__)


class ProviderPinUnresolvedError(ValueError):
    """An ``allowed_providers`` pin matched no live video provider.

    Raised by :meth:`VideoSelector.estimate_cost` instead of returning $0.00.
    A zero estimate is exempt from BOTH cost_tracker approval guards
    (``estimated > single_action_approval_usd`` and
    ``require_approval_for_new_paid_tool and estimated > 0``), so a mistyped or
    unavailable pin used to seed an unguarded line item that only blew up later
    in ``execute()``.
    """


class VideoSelector(BaseTool):
    name = "video_selector"
    version = "0.4.0"
    tier = ToolTier.GENERATE
    capability = "video_generation"
    provider = "selector"
    stability = ToolStability.BETA
    runtime = ToolRuntime.HYBRID
    agent_skills = [
        "ai-video-gen",
        "create-video",
        "ltx2",
        "gemini-omni",
        "atlas-cloud",
    ]

    # Operations that REQUIRE motion: an image-only tool (image_selector) is not
    # an acceptable last-resort fallback for these, so fallback_tools_for() drops it.
    MOTION_REQUIRED_OPERATIONS = frozenset(
        {"image_to_video", "reference_to_video", "video_edit",
         "video_to_video_edit", "video_to_video_reference"}
    )
    # Default score gap for the preferred_provider override (see input_schema).
    PREFERRED_PROVIDER_GAP = 0.15
    # Smallest price difference between quote and execution worth a warning. The
    # ledger holds the quoted figure, so any real change to the money is worth
    # naming; this only absorbs float representation noise.
    PRICE_EPSILON_USD = 1e-6
    # Routing slice, provider and price of the most recent estimate_cost call on
    # this instance. Set by estimate_cost, read by execute to detect an
    # estimate/execute divergence. It is NOT consumed by an execute: one quote
    # legitimately answers for a whole batch (reel-batch prices one cutaway and
    # generates five), and clearing it on the first execute left clips 2..N of a
    # ~18x over-spend unwarned — five unpinned seedance clips ($7.60) against the
    # single audio-off cutaway quote ($0.42). A new estimate_cost supersedes it.
    _last_estimate: dict[str, object] | None = None

    capabilities = [
        "text_to_video",
        "image_to_video",
        "reference_to_video",
        "video_edit",
        "video_to_video_edit",
        "video_to_video_reference",
        "stock_video",
        "provider_selection",
        "search_video",
        "download_video",
    ]
    supports = {
        "user_preference_routing": True,
        "offline_fallback": True,
        "reference_image": True,
        "stock_fallback": True,
    }
    best_for = [
        "preflight routing",
        "user-facing recommendation flows",
        "switching between cloud, local, and stock video tools",
    ]

    input_schema = {
        "type": "object",
        "required": ["prompt"],
        "properties": {
            "preferred_tool": {
                "type": "string",
                "description": "Exact tool name; never falls back.",
            },
            "hosting_provider": {
                "type": "string",
                "description": "Required API host, e.g. fal.ai, atlascloud, replicate.",
            },
            "prompt": {"type": "string"},
            "preferred_provider": {
                "type": "string",
                "description": "Provider name or 'auto'. Valid values are discovered at runtime from the registry.",
                "default": "auto",
            },
            "preferred_provider_gap": {
                "type": "number",
                "minimum": 0,
                "maximum": 1,
                "default": 0.15,
                "description": (
                    "Max weighted-score gap (0-1) within which an explicit preferred_provider "
                    "overrides the top-ranked provider. If the preferred provider's best score "
                    "falls more than this far below the overall top, the preference is ignored "
                    "and the top-ranked provider wins. Default 0.15 — honors a preference unless "
                    "it would drag selection to a drastically worse provider."
                ),
            },
            "allowed_providers": {"type": "array", "items": {"type": "string"}},
            "operation": {
                "type": "string",
                "enum": [
                    "text_to_video",
                    "image_to_video",
                    "reference_to_video",
                    "video_edit",
                    "video_to_video_edit",
                    "video_to_video_reference",
                    "rank",
                ],
                "default": "text_to_video",
            },
            "target_operation": {
                "type": "string",
                "enum": [
                    "text_to_video",
                    "image_to_video",
                    "reference_to_video",
                    "video_edit",
                    "video_to_video_edit",
                    "video_to_video_reference",
                ],
                "description": "Operation to score when operation='rank'.",
                "default": "text_to_video",
            },
            "aspect_ratio": {
                "type": "string",
                "enum": ["16:9", "9:16", "1:1"],
                "default": "16:9",
                "description": "Video aspect ratio. Passed through to the selected provider.",
            },
            "duration": {
                "type": "string",
                "description": "Duration hint (e.g., '5', '10'). Passed through to the selected provider.",
            },
            "reference_image_path": {
                "type": "string",
                "description": "Local path to a reference image for image_to_video. Auto-uploaded if the provider requires a URL.",
            },
            "reference_image_url": {
                "type": "string",
                "description": "URL of a reference image for image_to_video.",
            },
            "reference_image_urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Reference image URLs for providers that support reference-conditioned video.",
            },
            "reference_image_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Local reference image paths for providers that support reference-conditioned video.",
            },
            "reference_video_url": {
                "type": "string",
                "description": "Reference video URL for providers that support video-conditioned generation.",
            },
            "reference_video_path": {
                "type": "string",
                "description": "Local reference video path. Providers that require URLs should reject this clearly.",
            },
            "reference_video_urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Reference video URLs for mixed-media generation.",
            },
            "reference_video_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Local reference video paths for mixed-media generation.",
            },
            "reference_audio_urls": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Reference audio URLs for mixed-media generation.",
            },
            "reference_audio_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Local reference audio paths for mixed-media generation.",
            },
            "last_image_url": {
                "type": "string",
                "description": "Optional final frame for first/last-frame generation.",
            },
            "last_image_path": {
                "type": "string",
                "description": "Optional local final frame.",
            },
            "video_url": {
                "type": "string",
                "description": "Source video URL for video editing.",
            },
            "video_path": {
                "type": "string",
                "description": "Local source video for video editing.",
            },
            "video_clips": {"type": "array", "items": {"type": "object"}},
            "refers": {"type": "array", "items": {"type": "object"}},
            "image_list": {
                "type": "array",
                "description": "Provider-specific list of image references, e.g. Kling Official Video Omni.",
            },
            "video_list": {
                "type": "array",
                "description": "Provider-specific list of video references, e.g. Kling Official Video Omni.",
            },
            "element_list": {
                "type": "array",
                "description": "Provider-specific element references, e.g. Kling Official element_id objects.",
            },
            "multi_shot": {
                "type": "boolean",
                "description": "Provider-specific multi-shot mode.",
            },
            "shot_type": {
                "type": "string",
                "description": "Provider-specific multi-shot type.",
            },
            "multi_prompt": {
                "type": "array",
                "description": "Structured multi-shot prompts; not inferred from prose.",
            },
            "image_url": {
                "type": "string",
                "description": "Alias for reference_image_url (used by some providers like Kling via fal.ai).",
            },
            "resolution": {
                "type": "string",
                "description": "Resolution hint for providers that support named output resolutions.",
            },
            "api_family": {
                "type": "string",
                "description": "Provider-specific API family hint passed through when supported, e.g. classic/turbo/omni.",
            },
            "model_name": {
                "type": "string",
                "description": "Provider-specific model name passed through when supported.",
            },
            "model": {
                "type": "string",
                "description": "Exact provider model id, e.g. an Atlas Cloud live model route.",
            },
            "model_variant": {
                "type": "string",
                "description": "Provider route variant, e.g. standard or developer.",
            },
            "mode": {
                "type": "string",
                "description": "Provider-specific quality mode passed through when supported.",
            },
            "sound": {
                "type": "string",
                "description": "Provider-specific native audio toggle passed through when supported.",
            },
            "watermark": {
                "type": "boolean",
                "description": "Provider-specific watermark toggle passed through when supported.",
            },
            "callback_url": {
                "type": "string",
                "description": "Provider-specific callback URL. Current OpenMontage providers still poll by default.",
            },
            "external_task_id": {
                "type": "string",
                "description": "Provider-specific idempotency/provenance task id.",
            },
            "workflow_json": {
                "type": "string",
                "description": (
                    "Optional full ComfyUI workflow JSON. Routes to a custom-workflow-capable "
                    "provider (e.g. comfyui_video) based on server availability, not bundled "
                    "model readiness. Requires output_node."
                ),
            },
            "workflow_path": {
                "type": "string",
                "description": (
                    "Optional path to a ComfyUI workflow JSON file. Routes to a custom-workflow-"
                    "capable provider based on server availability. Requires output_node."
                ),
            },
            "output_node": {
                "type": "string",
                "description": "ComfyUI output node ID for a custom workflow_json/workflow_path.",
            },
            "workflow_name": {
                "type": "string",
                "description": "Optional human-readable provenance label for a custom workflow.",
            },
            "workflow_model": {
                "type": "string",
                "description": "Optional model/provenance label for a custom workflow.",
            },
            "workflow_model_stack": {
                "type": "array",
                "items": {"type": "object"},
                "description": "Optional provenance metadata for custom workflow dependencies.",
            },
            "output_path": {"type": "string"},
        },
    }

    def _providers(self) -> list[BaseTool]:
        """Auto-discover video generation providers from the registry."""
        from tools.tool_registry import registry

        registry.ensure_discovered()
        return [
            t
            for t in registry.get_by_capability("video_generation")
            if t.name != self.name
        ]

    @property
    def fallback_tools(self) -> list[str]:
        """Static (input-agnostic) fallback list for external consumers / contracts.

        See :meth:`fallback_tools_for` for the input-aware form used during
        routing, which drops ``image_selector`` for motion-required briefs.
        """
        return [t.name for t in self._providers()] + ["image_selector"]

    #: one first-frame image and no operation means image_to_video; without this the
    #: call scored as text_to_video and an image-only provider was filtered out
    _FIRST_FRAME_KEYS = ("reference_image_path", "reference_image_url", "image_url")

    @classmethod
    def _with_operation(cls, inputs: dict[str, object]) -> dict[str, object]:
        if inputs.get("operation") or not any(inputs.get(k) for k in cls._FIRST_FRAME_KEYS):
            return inputs
        return {**inputs, "operation": "image_to_video"}

    def fallback_tools_for(self, inputs: dict[str, object]) -> list[str]:
        """Input-aware fallback list used during routing.

        ``image_selector`` is a legitimate degraded last-resort for a still-image
        brief (text_to_video with no motion requirement), but for motion-required
        operations (image_to_video / reference_to_video) an image-only fallback
        silently defeats the brief. Gate it here at the selector layer so a direct
        caller — with no director skill enforcing the prohibition — still cannot
        fall back to an image tool when motion was requested.
        """
        tools = [t.name for t in self._providers()]
        operation = self._with_operation(inputs).get("operation", "text_to_video")
        if operation in self.MOTION_REQUIRED_OPERATIONS:
            return tools
        return tools + ["image_selector"]

    @property
    def provider_matrix(self) -> dict[str, dict[str, str]]:
        """Built at runtime from each provider's best_for field."""
        matrix = {}
        for tool in self._providers():
            strength = ", ".join(tool.best_for) if tool.best_for else tool.name
            matrix[tool.provider] = {"tool": tool.name, "strength": strength}
        return matrix

    def get_status(self) -> ToolStatus:
        if any(tool.get_status() == ToolStatus.AVAILABLE for tool in self._providers()):
            return ToolStatus.AVAILABLE
        return ToolStatus.UNAVAILABLE

    def estimate_cost(self, inputs: dict[str, object]) -> float:
        """Price ONE call through the provider this brief would actually route to.

        Pass the SAME inputs dict to :meth:`execute`. The provider and price
        quoted here are remembered, and ``execute`` stamps ``estimate_divergence``
        on its result when it ends up on a different provider or at a different
        price — pricing with ``allowed_providers=["kling"]`` ($0.63 for a generic
        5 s v3/standard quote, which passes no ``generate_audio`` and so is billed
        audio-on) and then executing unpinned (seedance, $1.52) is a ~2.4x
        under-price, and it must not stay silent.

        The comparison is on the OUTCOME, not on the inputs, because the inputs
        arm is unfixable by enumeration: every field this selector forwards can
        reach a provider's own ``estimate_cost`` (measured across tools/video:
        duration, resolution, model_variant, model, operation, mode, api_family,
        sound, multi_prompt, reference_image_urls, reference_video_url(s), plus
        model_version / backend / generate_audio / quality / frames /
        model_family / provider_variant, which this schema does not even
        declare), and the ranking that picks the provider also reads the prompt.
        A whitelist of "routing fields" is therefore always one field short of
        the next silent reroute; the quoted provider and the quoted dollars are
        not.

        Raises :class:`ProviderPinUnresolvedError` when an ``allowed_providers``
        pin resolves to no live provider, rather than returning an unguardable $0.00.
        """
        inputs = self._with_operation(inputs)
        providers = self._providers()
        candidates = self._filter_candidates(inputs, providers)
        tool = None
        if candidates:
            tool, _ = self._select_best_tool(
                inputs, candidates, self._prepare_task_context(inputs)
            )
        if tool is None:
            # 'rank' is a free, read-only query — it priced at $0.00 before this
            # hardening and must keep doing so. The guard exists to stop an
            # unresolvable pin seeding an unguarded PAID line item; refusing a
            # ranking request would be a behaviour regression for callers that
            # only ever wanted the shortlist.
            if inputs.get("allowed_providers") and inputs.get("operation") != "rank":
                raise ProviderPinUnresolvedError(
                    f"allowed_providers={list(inputs['allowed_providers'])} matches no "
                    f"available video provider for operation "
                    f"{inputs.get('operation', 'text_to_video')!r} "
                    f"(live providers: {sorted({t.provider for t in providers})}). "
                    "Fix the pin — a $0.00 estimate would bypass both approval guards."
                )
            return 0.0
        cost = tool.estimate_cost(inputs)
        self._last_estimate = {
            "routing": self._routing_slice(inputs),
            "provider": tool.provider,
            "estimated_usd": cost,
            "executions": 0,
        }
        return cost

    @staticmethod
    def _routing_slice(inputs: dict[str, object]) -> dict[str, object]:
        """The declared inputs that steer routing or pricing — DIAGNOSTIC ONLY.

        Reported on both sides of a divergence so an operator can see which field
        moved the money; it is not what decides that a divergence happened (see
        :meth:`_estimate_divergence`), because no such list can be complete.

        ``allowed_providers`` is de-duplicated as well as sorted: ``["kling",
        "kling"]`` and ``["kling"]`` pin the same one provider at the same price,
        and reporting them as different routes made the guard cry wolf over a
        call that had routed and priced identically.

        Omitted on purpose: ``prompt`` (feeds the scorer, so it CAN change the
        provider, but it legitimately differs on every clip of a batch — its
        effect shows up as a different executed provider); ``target_operation``
        (only read in the free ``rank`` mode, which never bills).
        """
        return {
            "allowed_providers": sorted({str(p) for p in (inputs.get("allowed_providers") or [])}),
            "preferred_provider": str(inputs.get("preferred_provider", "auto")),
            # Decides whether the preference wins at all: quoting with gap=0.5
            # and executing with gap=0.0 reroutes kling -> seedance on inputs
            # that are otherwise byte-identical.
            "preferred_provider_gap": str(inputs.get("preferred_provider_gap", "")),
            "operation": str(inputs.get("operation", "text_to_video")),
            "model": str(inputs.get("model", "")),
            "duration": str(inputs.get("duration", "")),
            # Measured (ast scan of every estimate_cost under tools/video) to
            # change the price on at least one live provider.
            "model_variant": str(inputs.get("model_variant", "")),
            "resolution": str(inputs.get("resolution", "")),
            "mode": str(inputs.get("mode", "")),
            "api_family": str(inputs.get("api_family", "")),
            "sound": str(inputs.get("sound", "")),
            # Diverts routing to a custom-workflow provider; the graph itself is
            # too big to carry here, its presence is the routing fact.
            "custom_workflow": bool(inputs.get("workflow_json") or inputs.get("workflow_path")),
        }

    def _estimate_divergence(
        self, inputs: dict[str, object], tool: BaseTool, executed_usd: float | None
    ) -> dict[str, object] | None:
        """Compare what this execution ACTUALLY costs against what was quoted.

        Returns None when no estimate was taken on this selector, or when the
        execution landed on the quoted provider at the quoted price.

        Comparing the inputs instead was silent on a divergence the inputs
        cannot show: hand the same dict to both calls and let kling go
        UNAVAILABLE in between, and the money quietly moves to seedance at ~2.4x
        (a generic audio-on kling quote is $0.63 against seedance's $1.52).
        ``prior['provider']`` was already recorded for this and sat unused.

        The quote is NOT cleared here. One estimate can legitimately answer for a
        whole batch, and consuming it on the first execute meant five unpinned
        clips against one audio-off cutaway quote ($0.42) flagged
        [True, False, False, False, False].
        That also removes the reason to care whether the execute succeeded: a
        failed call no longer strands a baseline for an unrelated later one.
        """
        prior = self._last_estimate
        if not prior:
            return None
        prior["executions"] = int(prior.get("executions", 0)) + 1
        if tool.provider == prior["provider"] and not self._price_diverged(
            prior["estimated_usd"], executed_usd
        ):
            return None
        return {
            "estimated_routing": prior["routing"],
            "executed_routing": self._routing_slice(inputs),
            "estimated_provider": prior["provider"],
            "executed_provider": tool.provider,
            "estimated_usd": prior["estimated_usd"],
            "executed_estimate_usd": executed_usd,
            # Which call against this one quote this is: a director that priced
            # once and generated five sees 1..5 here, not five separate quotes.
            "executions_against_estimate": prior["executions"],
        }

    @classmethod
    def _price_diverged(cls, quoted: object, executed: object) -> bool:
        """Whether the executed price is a different figure from the quoted one."""
        if isinstance(quoted, (int, float)) and isinstance(executed, (int, float)):
            return abs(float(quoted) - float(executed)) > cls.PRICE_EPSILON_USD
        # One side declined to price (None): only equal figures are non-divergent.
        return quoted != executed

    @staticmethod
    def _format_usd(value: object) -> str:
        """Render a price for the warning, tolerating a provider that won't price.

        Interpolating a None through ``$%.4f`` raised TypeError inside logging,
        which swallowed the record — the warning channel this guard exists for
        went silent on exactly the call it was meant to shout about — and under
        a raising handler (pytest's caplog) it escaped ``execute()`` and turned
        an already-successful paid call into an exception.
        """
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return f"${value:.4f}"
        return f"${value} (provider declined to price)"

    @staticmethod
    def _safe_estimate(tool: BaseTool, inputs: dict[str, object]) -> float | None:
        """A provider's own price for these inputs, or None if it declines to price them."""
        try:
            return tool.estimate_cost(inputs)
        except Exception:
            return None

    def estimate_runtime(self, inputs: dict[str, object]) -> float:
        inputs = self._with_operation(inputs)
        candidates = self._providers()
        if not candidates:
            return 0.0
        tool, _ = self._select_best_tool(
            inputs, candidates, self._prepare_task_context(inputs)
        )
        return tool.estimate_runtime(inputs) if tool else 0.0

    def execute(self, inputs: dict[str, object]) -> ToolResult:
        from lib.scoring import rank_providers

        inputs = self._with_operation(inputs)
        candidates = self._providers()

        # Rank mode — return scored provider rankings without generating
        if inputs.get("operation") == "rank":
            rank_inputs = self._rank_inputs(inputs)
            task_context = self._prepare_task_context(rank_inputs)
            candidates = self._filter_candidates(rank_inputs, candidates)
            rankings = rank_providers(candidates, task_context)
            return ToolResult(
                success=True,
                data={
                    "rankings": self._serialize_rankings(candidates, rankings),
                    "explanation": "\n".join(r.explain() for r in rankings[:5]),
                    "normalized_task_context": task_context,
                },
            )

        # Normal generation — use scored selection
        task_context = self._prepare_task_context(inputs)
        tool, score = self._select_best_tool(inputs, candidates, task_context)
        if tool is None:
            pinned = list(inputs.get("allowed_providers") or [])
            detail = f" with allowed_providers={pinned}" if pinned else ""
            operation = inputs.get("operation", "text_to_video")
            return ToolResult(
                success=False,
                error=(
                    f"No video generation provider available for operation '{operation}'{detail}. "
                    "Pass operation explicitly (image_to_video needs reference_image_path)."
                ),
            )

        # Adapt input keys: stock tools use 'query' while generators use 'prompt'
        adapted = dict(inputs)
        if hasattr(tool, "input_schema"):
            required = tool.input_schema.get("properties", {})
            if "query" in required and "query" not in adapted:
                adapted["query"] = adapted.get("prompt", "")

        # Auto-resolve reference_image_path to a URL for providers that need it
        if adapted.get("operation") == "image_to_video" and adapted.get(
            "reference_image_path"
        ):
            tool_props = getattr(tool, "input_schema", {}).get("properties", {})
            # If the provider uses image_url (not reference_image_path), upload and convert
            if ("image_url" in tool_props and "image_url" not in adapted
                    and tool.name != "kling_o3_fal_video"):
                try:
                    from tools.video._shared import upload_image_fal

                    adapted["image_url"] = upload_image_fal(
                        adapted["reference_image_path"]
                    )
                except Exception as e:
                    return ToolResult(
                        success=False, error=f"Failed to upload reference image: {e}"
                    )

        result = tool.execute(adapted)
        if result.success:
            # Estimate integrity: record what this call actually priced at, and flag
            # it when that provider or that price is not what estimate_cost quoted
            # (a pinned gate + an unpinned execution is a silent under-price).
            executed_usd = self._safe_estimate(tool, inputs)
            result.data["executed_estimate_usd"] = executed_usd
            divergence = self._estimate_divergence(inputs, tool, executed_usd)
            if divergence:
                # Deliberately NOT written to cost_log.json, and that is a limit, not
                # an oversight. Ledger entries are minted by the stage director
                # (estimate -> reserve -> reconcile, skills/meta/checkpoint-protocol.md
                # -> Cost Ledger Governance); no entry id, project id or tracker handle
                # reaches a tool's execute(), and CostTracker exposes no mutator that
                # attaches a free-form field to an existing entry, so a tool cannot
                # write ONTO the entry that priced this call without a cost_tracker
                # schema change. Minting its own entry instead would be worse than
                # silence: nothing reconciles it, so it strands in
                # non_terminal_entries() and fails the compose gate's "every entry
                # terminal" criterion.
                # So it surfaces where a tool legitimately can: on the result, for the
                # director that holds BOTH the entry id and this payload and is the
                # only layer able to book it, and as a run-log warning — the channel
                # cost_tracker itself uses for a forced overwrite of a settled record,
                # so an operator reading the log sees the under-price even when nobody
                # inspects result.data. Operator: cost_log.json still carries the
                # QUOTED figure for this line; reconcile it against executed_provider /
                # executed_estimate_usd below, not the quote.
                logger.warning(
                    "video_selector estimate/execute divergence: priced %s at %s, "
                    "executed %s at %s (call %s against that quote). The cost ledger "
                    "holds the QUOTED figure — reconcile this line against the "
                    "executed route.",
                    divergence["estimated_provider"],
                    self._format_usd(divergence["estimated_usd"]),
                    divergence["executed_provider"],
                    self._format_usd(divergence["executed_estimate_usd"]),
                    divergence["executions_against_estimate"],
                )
                result.data["estimate_divergence"] = divergence
            result.data.setdefault("selected_tool", tool.name)
            result.data["selected_provider"] = tool.provider
            result.data["selection_reason"] = (
                score.explain() if score else f"Selected {tool.provider} ({tool.name})"
            )
            if score:
                result.data["provider_score"] = score.to_dict()
            result.data.update(self._tool_context_payload(tool))
            result.data["alternatives_considered"] = [
                t.name
                for t in candidates
                if t.name != tool.name and t.get_status().value == "available"
            ]
            # Input-aware fallback list (drops image_selector for motion-required briefs).
            result.data.setdefault("fallback_tools", self.fallback_tools_for(inputs))
        return result

    def _select_best_tool(
        self,
        inputs: dict[str, object],
        candidates: list[BaseTool],
        task_context: dict[str, object],
    ) -> tuple[BaseTool | None, object]:
        """Select the best provider using scored ranking.

        Respects preferred_provider and environment hints as tie-breakers,
        but the scoring engine drives the primary selection.
        """
        from lib.scoring import rank_providers

        preferred = inputs.get("preferred_provider", "auto")
        allowed = set(inputs.get("allowed_providers") or [])
        if allowed:
            candidates = [tool for tool in candidates if tool.provider in allowed]
        candidates = self._filter_candidates(inputs, candidates)

        env_hint = os.environ.get("VIDEO_GEN_LOCAL_MODEL", "").lower()
        env_map = {
            "wan2.2-ti2v-5b": "wan",
            "wan2.2-t2v-a14b": "wan",
            "wan2.2-i2v-a14b": "wan",
            "wan2.1-1.3b": "wan",
            "wan2.1-14b": "wan",
            "hunyuan-1.5": "hunyuan",
            "ltx2-local": "ltx",
            "cogvideo-5b": "cogvideo",
            "cogvideo-2b": "cogvideo",
        }
        if preferred == "auto" and env_hint in env_map:
            preferred = env_map[env_hint]

        rankings = rank_providers(candidates, task_context)

        # Selectable tools, keyed by NAME (not provider). Keying by provider
        # string shadowed one of two tools that legitimately share a provider —
        # e.g. seedance_video (fal) and seedance_replicate both have
        # provider="seedance", so only the first-registered was ever reachable.
        # Keying by name keeps every backend selectable; ranking picks the best.
        selectable_by_name: dict[str, BaseTool] = {
            tool.name: tool
            for tool in candidates
            if self._tool_selectable(tool, inputs)
        }

        def _tool_for(score: object) -> BaseTool | None:
            return selectable_by_name.get(getattr(score, "tool_name", None))

        # If a preferred provider is explicitly requested, honor it ONLY when its
        # best ranked tool is within a configurable score gap of the overall top.
        # The prior code returned the preferred provider on the first ranking
        # match regardless of how far below the top it scored (the comment
        # claimed "unless drastically worse" but no gate enforced it).
        if preferred != "auto" and rankings:
            try:
                gap = float(
                    inputs.get("preferred_provider_gap", self.PREFERRED_PROVIDER_GAP)
                )
            except (TypeError, ValueError):
                gap = self.PREFERRED_PROVIDER_GAP
            top_score = rankings[0].weighted_score
            preferred_score = next(
                (
                    s
                    for s in rankings
                    if s.provider == preferred and _tool_for(s) is not None
                ),
                None,
            )
            if (
                preferred_score is not None
                and preferred_score.weighted_score >= top_score - gap
            ):
                return _tool_for(preferred_score), preferred_score

        # Return the highest-scored selectable provider
        for score in rankings:
            tool = _tool_for(score)
            if tool is not None:
                return tool, score

        return None, None

    def _prepare_task_context(self, inputs: dict[str, object]) -> dict[str, object]:
        from lib.scoring import normalize_task_context

        return normalize_task_context(
            inputs.get("task_context", {}),
            prompt=str(inputs.get("prompt", "")),
            capability=self.capability,
            operation=str(inputs.get("operation", "text_to_video")),
        )

    @staticmethod
    def _rank_inputs(inputs: dict[str, object]) -> dict[str, object]:
        rank_inputs = dict(inputs)
        rank_inputs["operation"] = inputs.get("target_operation", "text_to_video")
        return rank_inputs

    @staticmethod
    def _tool_context_payload(tool: BaseTool) -> dict[str, object]:
        info = tool.get_info()
        return {
            "selected_tool_agent_skills": info.get("agent_skills", []),
            "required_agent_skills": info.get("agent_skills", []),
            "selected_tool_usage_location": info.get("usage_location"),
            "selected_tool_best_for": info.get("best_for", []),
        }

    def _serialize_rankings(
        self, candidates: list[BaseTool], rankings: list[object]
    ) -> list[dict[str, object]]:
        tool_by_name = {tool.name: tool for tool in candidates}
        serialized: list[dict[str, object]] = []
        for score in rankings:
            item = score.to_dict()
            tool = tool_by_name.get(score.tool_name)
            if tool:
                info = tool.get_info()
                item["agent_skills"] = info.get("agent_skills", [])
                item["usage_location"] = info.get("usage_location")
                item["best_for"] = info.get("best_for", [])
                item["supports"] = info.get("supports", {})
                item["status"] = str(tool.get_status())
            serialized.append(item)
        return serialized

    def _filter_candidates(
        self,
        inputs: dict[str, object],
        candidates: list[BaseTool],
    ) -> list[BaseTool]:
        from tools.provider_routing import filter_explicit_route

        candidates = filter_explicit_route(inputs, candidates)
        exact_model = inputs.get("model")
        if exact_model:
            model_matches = [
                tool
                for tool in candidates
                if exact_model
                in getattr(tool, "input_schema", {})
                .get("properties", {})
                .get("model", {})
                .get("enum", [])
                or exact_model in tool.get_info().get("model_catalog", {})
            ]
            candidates = model_matches

        # A caller-supplied custom workflow is provider-specific (ComfyUI graph
        # JSON). Route it only to custom-workflow-capable providers whose server
        # is reachable — bundled-model readiness is irrelevant in that case.
        if self._has_custom_workflow(inputs):
            return [t for t in candidates if self._custom_workflow_eligible(t, inputs)]

        operation = inputs.get("operation", "text_to_video")
        if operation == "rank":
            operation = inputs.get("target_operation", "text_to_video")

        filtered: list[BaseTool] = []
        matched_operation = False
        for tool in candidates:
            supports = getattr(tool, "supports", {})
            props = getattr(tool, "input_schema", {}).get("properties", {})

            if operation == "image_to_video":
                if (
                    supports.get("image_to_video")
                    or "image_url" in props
                    or "reference_image_url" in props
                ):
                    matched_operation = True
                    if self._operation_ready(tool, "image_to_video"):
                        filtered.append(tool)
                continue

            if operation == "reference_to_video":
                if (
                    supports.get("reference_to_video")
                    or "reference_image_urls" in props
                ):
                    matched_operation = True
                    filtered.append(tool)
                continue

            matched_operation = True
            if self._operation_ready(tool, str(operation)):
                filtered.append(tool)

        return filtered if matched_operation else candidates

    @staticmethod
    def _operation_ready(tool: BaseTool, operation: str) -> bool:
        checker = getattr(tool, "is_operation_available", None)
        if not callable(checker):
            return True
        return bool(checker(operation))

    @staticmethod
    def _has_custom_workflow(inputs: dict[str, object]) -> bool:
        return bool(inputs.get("workflow_json") or inputs.get("workflow_path"))

    def _custom_workflow_eligible(
        self, tool: BaseTool, inputs: dict[str, object]
    ) -> bool:
        """Whether a tool can run the caller-supplied custom workflow.

        Eligibility is based on server availability, not bundled-model readiness:
        a provider qualifies when it advertises ``custom_workflow`` support, an
        ``output_node`` is supplied, and its backend is reachable (status is not
        UNAVAILABLE).
        """
        if not self._has_custom_workflow(inputs):
            return False
        if not inputs.get("output_node"):
            return False
        supports = getattr(tool, "supports", {})
        if not supports.get("custom_workflow"):
            return False
        return tool.get_status() != ToolStatus.UNAVAILABLE

    def _tool_selectable(self, tool: BaseTool, inputs: dict[str, object]) -> bool:
        """A provider is selectable if it is AVAILABLE, or if it can serve a
        caller-supplied custom workflow even while bundled models report DEGRADED."""
        if tool.get_status() == ToolStatus.AVAILABLE:
            return True
        return self._custom_workflow_eligible(tool, inputs)
