"""Claude Code subprocess dispatch internals.

Handles invoking `claude -p` sub-agents, building prompts and schemas
for CC analysis, and writing debug files.

Used by orchestrator.py via invoke_cc_simple as a dispatch_fn callable.
Transport concerns (command building, envelope parsing) are delegated to
``core.llm.cc_adapter``.
"""

import copy
import json
import logging
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from core.json import dumps_artifact
from core.llm.budget_errors import LLMBudgetExceededError
from core.llm.cc_adapter import (
    CCDispatchConfig,
    extract_envelope_metadata,
    parse_cc_freeform,
    parse_cc_structured,
)
from core.llm.cc_agent import GUEST_AGENT, AgentSpend, run_cc_agent
from core.llm.cost import sanitize_cost, sanitize_iterations
from core.sandbox.errors import AgentVMExecutionError
from core.security.log_sanitisation import (
    escape_nonprintable,
    sanitise_for_terminal,
)
from core.security.redaction import redact_secrets
from packages.llm_analysis.dispatch import DispatchResult
from packages.llm_analysis.prompts.schemas import FINDING_RESULT_SCHEMA

logger = logging.getLogger(__name__)

CC_TIMEOUT = 300  # 5 minutes per finding
CC_BUDGET_PER_FINDING = "1.00"  # string — passed as CLI arg to --max-budget-usd


def _envelope_usage(stdout, stderr, ledger: AgentSpend) -> tuple[dict, float]:
    """Only the CLI envelope and host token ledger can supply usage."""
    try:
        metadata = parse_cc_freeform(stdout or "", stderr or "")
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        # A bad duration or error field must not discard a valid usage
        # record. Keep only the transport fields, never the nested reply.
        metadata = {"error": "invalid CLI envelope"}
        try:
            envelope = json.loads(stdout or "")
        except (ValueError, TypeError, OverflowError, RecursionError):
            envelope = None
        if isinstance(envelope, dict):
            extract_envelope_metadata({
                key: envelope.get(key) for key in ("total_cost_usd", "modelUsage", "usage")
            }, metadata)
    # These fields are saved outside the validated reply, including on
    # timeout. Preserve valid billing data independently of each field.
    # Bound each untrusted measurement before it can overflow a batch
    # total. Use the signed 64-bit range for seconds, dollars and tokens.
    # A guest can legitimately report more than its requested budget.
    # The independent dispatcher ledger is never capped here.
    for key in ("duration_seconds", "cost_usd"):
        value = sanitize_cost(metadata.get(key))
        metadata[key] = value if value < 2**63 else 0.0
    model = metadata.get("analysed_by")
    if isinstance(model, str) and not model.isprintable():
        metadata["analysed_by"] = "claude-code"
    count = sanitize_iterations(metadata.get("_tokens", 0))
    metadata["_tokens"] = count if count < 2**63 else 0
    return metadata, ledger.reconcile(metadata["cost_usd"])


def invoke_cc_simple(prompt, schema, repo_path, claude_bin, out_dir,
                     timeout=CC_TIMEOUT, system_prompt=None):
    """CC invocation with pre-built prompt. Returns DispatchResult.

    Used as a dispatch_fn callable by dispatch_task().

    The VM receives a read-only target snapshot. Only the parent writes
    debug and proxy evidence under ``out_dir``. The legacy ``claude_bin``
    argument cannot select a host executable.

    ``system_prompt`` routes through CCDispatchConfig.system_prompt
    (the ``--system-prompt-file`` channel) — never fold it into ``prompt``:
    concatenation sends operator instructions on the same channel as
    finding-derived user content, dropping the role separation CC's
    prompt-injection defences key off (see CCDispatchConfig).
    """
    # Per-invocation debug-file discriminator. The dispatch_fn calling
    # convention carries no finding id down to this layer, and a
    # constant name means parallel CC failures truncate-write the SAME
    # debug file (last-writer-wins) while every failed finding's
    # ``cc_debug_file`` points at it — an operator debugging finding A
    # then reads finding B's output. A short random token keeps each
    # failure's artifact (and the pointer stored on its result) unique.
    import uuid
    _debug_tag = uuid.uuid4().hex[:8]
    # Administrative transport kill switch — this lane is a billed
    # `claude -p` spawn per finding that does not pass
    # run_cc_streaming, so it honours the switch itself. Same graceful
    # error shape as the other per-finding failures: the dispatch loop
    # continues, nothing spawns, nothing spends.
    from core.llm.cc_adapter import cc_transport_disabled
    if cc_transport_disabled():
        return DispatchResult(result={
            "error": "claude CLI transport disabled "
                     "(RAPTOR_CC_TRANSPORT_DISABLED is set): "
                     "refusing live dispatch",
        })

    if os.environ.get("RAPTOR_NO_CLAUDE"):
        return DispatchResult(result={"error": "Claude Code disabled (RAPTOR_NO_CLAUDE)"})

    # Use the caller's schema. Pre-fix this was
    # `build_schema() if schema else None`, which IGNORED the
    # caller's argument and substituted FINDING_RESULT_SCHEMA
    # for every CC invocation. AnalysisTask happens to use a
    # subset of FINDING_RESULT_SCHEMA so analysis broadly worked,
    # but ConsensusTask, ExploitTask, PatchTask, JudgeTask,
    # GroupAnalysisTask, AggregationTask all pass DIFFERENT
    # schemas with different required-field sets. CC would be
    # asked (via `--json-schema`) to satisfy FINDING_RESULT_SCHEMA
    # while the caller's schema demanded different shapes. Then
    # `validate_structured_response(parsed, effective_schema)`
    # below would validate the response against the wrong schema
    # too — so the quality-score check passed for whatever shape
    # FINDING_RESULT_SCHEMA happened to require, irrespective of
    # what the caller actually wanted.
    effective_schema = schema  # None means freeform — preserved.
    if effective_schema is not None:
        # The task schemas are descriptive dicts ({"field": "type —
        # description"}). Native provider lanes convert them to real
        # JSON Schema before use; the `claude -p --json-schema` flag
        # needs the same conversion or the CLI receives a document a
        # JSON-Schema validator treats as annotation-only (type/enum/
        # required all unenforced) or rejects outright. Reuse the one
        # canonical converter so both lanes constrain identically; it
        # passes already-normalised schemas through unchanged.
        from core.llm.providers import _normalize_schema
        effective_schema = _normalize_schema(effective_schema)
    target = Path(repo_path).resolve()
    config = CCDispatchConfig(
        claude_bin=GUEST_AGENT,
        # Reviewers have neither write-capable tools nor a return-file grant.
        tools="Read,Grep,Glob",
        add_dirs=(str(target),),
        budget_usd=CC_BUDGET_PER_FINDING,
        timeout_s=timeout,
        json_schema=effective_schema,
        system_prompt=system_prompt,
    )

    ledger = AgentSpend()

    def outcome(**kwargs) -> DispatchResult:
        return DispatchResult(proxy_settlement=ledger.settlement, **kwargs)

    def interrupted(message: str, stdout: bytes | None) -> DispatchResult:
        # A complete envelope may have arrived before the terminal frame
        # was lost. Preserve its usage without treating the job as successful.
        metadata, cost = _envelope_usage(stdout, "", ledger)
        model = metadata.get("analysed_by")
        return outcome(result={"error": message}, cost=cost,
                       tokens=sanitize_iterations(metadata.get("_tokens", 0)),
                       model=model if isinstance(model, str) else "")

    try:
        from core.security.cc_trust import open_cc_trust_check
        with open_cc_trust_check(str(target)) as held:
            if held.refused:
                return DispatchResult(result={"error": "cc_trust blocked dispatch (untrusted target)"})
            proc = run_cc_agent(
                config, prompt=prompt, target=target, caller_label="claude-sub-agent",
                events_output=Path(out_dir).resolve(), recheck=held.recheck, ledger=ledger,
            )
    except subprocess.TimeoutExpired as e:
        return interrupted(f"timeout after {timeout}s", e.stdout)
    except AgentVMExecutionError as e:
        return interrupted(f"OS error invoking sandbox: {e}", e.stdout)
    except (FileNotFoundError, PermissionError) as e:
        return outcome(result={"error": f"sandbox-launch failure: {e!r}"},
                       cost=ledger.reconcile())
    except OSError as e:
        # Catch-all for low-level OS failures (resource exhaustion,
        # ENOENT on a sandbox-internal path) — these are recoverable
        # at the per-finding level even when persistent.
        return outcome(result={"error": f"OS error invoking sandbox: {e!r}"},
                       cost=ledger.reconcile())

    # Set the metered result before interpreting untrusted reply contents.
    # No parse, schema or debug-file failure can erase the confirmed charge.
    metadata, cost = _envelope_usage(proc.stdout, proc.stderr, ledger)
    model = metadata.get("analysed_by", "claude-code" if proc.returncode == 0 else "")
    response = outcome(
        result={"error": "CC response processing failed"}, cost=cost,
        tokens=sanitize_iterations(metadata.get("_tokens", 0)),
        model=model if isinstance(model, str) else "",
        duration=metadata.get("duration_seconds", 0),
    )
    try:
        result, quality = _process_response(
            proc, metadata, effective_schema, out_dir, _debug_tag,
        )
        # JSON accepts non-finite numbers and lone surrogates on input.
        # Reject an unsavable payload here, before it can suppress the
        # report for the whole batch, while retaining the metered error.
        dumps_artifact(result, indent=None).encode("utf-8")
        response.result, response.quality = result, quality
    except LLMBudgetExceededError:
        raise
    except Exception:
        # The exception can quote a private payload. Administrative stops
        # and budget errors remain terminal and pass through.
        logger.warning("CC response processing failed. Retaining usage.")
    return response


def _process_response(proc, metadata, effective_schema, out_dir, _debug_tag) -> tuple[dict, float]:
    if proc.returncode != 0:
        # Redact + defang stderr before embedding into the error
        # message — the CC child's env carries minted AWS session
        # credentials and SDK verbose output can echo bearer headers;
        # stderr can also carry ANSI / BIDI / control bytes that forge
        # log entries on operator TTYs. Same pattern as
        # parse_cc_structured in core.llm.cc_adapter. Redact BEFORE
        # truncating so a secret split at the cap can't survive as a
        # partial credential.
        stderr_excerpt = sanitise_for_terminal(
            redact_secrets(proc.stderr or ""), max_len=500,
        )
        result = {"error": f"exit code {proc.returncode}: {stderr_excerpt}"}
        write_debug(out_dir, f"dispatch_{_debug_tag}", proc.stdout,
                    proc.stderr, result)
        return result, 1.0

    # Parse with debug-on-failure. Pre-fix `parse_cc_structured` /
    # `parse_cc_freeform` exceptions (malformed JSON, missing
    # required envelope field, json.JSONDecodeError on `"...]"`
    # truncated mid-array) propagated up, crashing the dispatch
    # of THIS finding with no artifact saved — operators couldn't
    # see what the subprocess actually wrote, only the Python
    # traceback. write_debug here gives them the raw
    # stdout/stderr to diagnose.
    try:
        if effective_schema:
            parsed = parse_cc_structured(proc.stdout, proc.stderr, "unknown")
        else:
            parsed = parse_cc_freeform(proc.stdout, proc.stderr)
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError):
        result = {"error": "CC response parse failure"}
        write_debug(out_dir, f"dispatch_parse_{_debug_tag}", proc.stdout,
                    proc.stderr, result)
        return result, 1.0

    # Analysis fields cannot supply transport usage or model attribution.
    for key in ("cost_usd", "_tokens", "analysed_by", "duration_seconds",
                "proxy_settlement", "cost_is_lower_bound"):
        parsed.pop(key, None)
    if "error" in metadata:
        parsed = {"error": metadata["error"]}

    quality = 1.0
    if effective_schema and isinstance(parsed, dict) and "error" not in parsed:
        from core.llm.response_validation import (
            unknown_response_fields,
            validate_structured_response,
        )
        # Strict schema floor — same security property as
        # LLMClient.generate_structured: fields outside the requested
        # schema never reach downstream consumers. The CC subprocess
        # transport bypasses the client, so the check must run here
        # too — but unlike the client's structured path there is NO
        # retry/fallback loop at this level, so treating a benign
        # extra key as a whole-response failure silently dropped an
        # otherwise-valid analysis. Strip the unknown fields, keep
        # the valid subset, and record the event for diagnosis.
        # ``finding_id`` is transport-injected (parse_cc_structured
        # setdefaults it into every envelope), not model-smuggled —
        # exempt it for schemas that don't declare it.
        unknown = [
            k for k in unknown_response_fields(parsed, effective_schema)
            if k != "finding_id"
        ]
        if unknown:
            logger.warning(
                "CC response carried fields outside the requested "
                "schema (%s) — stripped; keeping the valid subset",
                unknown,
            )
            write_debug(
                out_dir, f"dispatch_schema_{_debug_tag}", proc.stdout,
                proc.stderr,
                {"warning": f"unknown fields stripped: {unknown}"},
            )
            for k in unknown:
                parsed.pop(k, None)
        validated = validate_structured_response(parsed, effective_schema)
        parsed = validated.data
        quality = validated.quality
        if validated.quality < 0.5:
            logger.warning("Low-quality CC response (q=%.2f), incomplete: %s",
                           validated.quality, validated.incomplete)

    return parsed, quality


_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]")
_SAFE_ID_MAX = 80


def _safe_id(finding_id: str) -> str:
    r"""Sanitise a finding_id for filesystem use.

    Pre-fix `Path(finding_id).name.replace("..", "_")` was the
    only sanitisation. Three failure modes:

    * NUL bytes: `Path("foo\x00bar").name` returned the
      original value on Linux, then `write_text` raised
      ValueError mid-write.
    * Long IDs: SARIF rule IDs can be 200+ chars (vendor-rule
      pack URIs); concatenated into `cc_<id>.txt` they
      exceeded ext4's 255-byte filename limit and
      `mkdir`/`write_text` failed with ENAMETOOLONG.
    * Path traversal via embedded slash: pre-fix the `.name`
      attribute of `"sub/dir/leaf"` is `"leaf"` — losing the
      sub/dir context but also opening the door to weird
      Windows-path interactions if `finding_id` contained
      backslashes (`Path("a\\b").name` is OS-dependent).

    Allowlist `[A-Za-z0-9._-]` (sub everything else with `_`)
    and cap at 80 chars (well under any FS limit, leaves room
    for the `cc_` prefix and `.txt` suffix). Empty / whitespace
    -> "unknown".
    """
    if not finding_id or not finding_id.strip():
        return "unknown"
    sanitised = _SAFE_ID_RE.sub("_", finding_id.strip())
    # Defence-in-depth: collapse multiple consecutive `..` runs
    # to one `_` so even after sanitisation no traversal token
    # remains (allowlist already excludes `/` so this is mostly
    # cosmetic, but keeps the filename predictable).
    sanitised = sanitised.replace("..", "_")
    if len(sanitised) > _SAFE_ID_MAX:
        # Pre-fix the truncation was a bare `sanitised[:_SAFE_ID_MAX]`,
        # which lost any disambiguation in the truncated tail.
        # Two finding_ids differing only in chars beyond position
        # 80 (vendor-rule URIs in SARIF often share a common
        # prefix and disambiguate by trailing rule/ID/SHA) then
        # sanitise to the SAME truncated string — second
        # finding's debug file CLOBBERS the first's, losing
        # debug evidence for the earlier finding. Operators
        # debugging "why didn't this CC dispatch produce
        # output?" looked at the file for finding A and saw
        # finding B's output instead.
        #
        # Append a short hash suffix derived from the FULL
        # finding_id so collisions are statistically unlikely
        # (8 hex chars from sha256 = 1 in ~4 billion). Trim the
        # prefix to leave room for the `_<hash>` suffix:
        #
        #   prefix(_SAFE_ID_MAX - 9) + "_" + 8-hex
        import hashlib as __hashlib
        _suffix = "_" + __hashlib.sha256(
            finding_id.encode("utf-8", errors="replace"),
        ).hexdigest()[:8]
        sanitised = sanitised[:_SAFE_ID_MAX - len(_suffix)] + _suffix
    return sanitised or "unknown"


def write_debug(
    out_dir: Path | str,
    finding_id: str,
    stdout: str,
    stderr: str,
    result: dict[str, Any],
) -> None:
    """Write CC output to a debug file on failure (secrets redacted).

    The dump persists to disk in the run's output directory, which
    operators share when reporting issues — the child's stderr can
    carry the minted AWS session credentials from its env (SDK
    verbose/error output echoes auth material), so both streams are
    redacted and control bytes defanged (newlines preserved for
    readability) before writing.
    """
    try:
        # Coerce: invoke_cc_simple's callers pass str out_dirs; a bare
        # `str / str` TypeError here would turn a debug-artifact write
        # into a dispatch crash.
        debug_dir = Path(out_dir) / "debug"
        debug_dir.mkdir(parents=True, exist_ok=True)
        safe_id = _safe_id(finding_id)
        debug_file = debug_dir / f"cc_{safe_id}.txt"
        safe_stdout = escape_nonprintable(
            redact_secrets(stdout or "(empty)"), preserve_newlines=True,
        )
        safe_stderr = escape_nonprintable(
            redact_secrets(stderr or "(empty)"), preserve_newlines=True,
        )
        debug_file.write_text(
            f"STDOUT:\n{safe_stdout}\n\nSTDERR:\n{safe_stderr}",
            encoding="utf-8",
        )
        result["cc_debug_file"] = f"debug/cc_{safe_id}.txt"
    except OSError:
        pass


def build_schema(no_exploits: bool = False, no_patches: bool = False) -> dict[str, Any]:
    """Build JSON Schema for CC output, excluding fields the user didn't ask for."""
    schema = copy.deepcopy(FINDING_RESULT_SCHEMA)
    if no_exploits:
        schema["properties"].pop("exploit_code", None)  # type: ignore[attr-defined]
    if no_patches:
        schema["properties"].pop("patch_code", None)  # type: ignore[attr-defined]
    return schema
