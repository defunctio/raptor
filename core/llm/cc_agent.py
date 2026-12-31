"""Claude Code policies shared by every tool-enabled Python delegation."""

from __future__ import annotations

import logging
import math
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path

from core.llm.cc_adapter import CCDispatchConfig
from core.llm.budget_errors import LLMBudgetExceededError
from core.llm.dispatcher import vm_settlement
from core.sandbox.agent_vm import credentials, records
from core.sandbox.agent_vm.cancellation import ReviewBatchCancelled
from core.sandbox.agent_vm.protocol import AGENT as GUEST_AGENT
from core.sandbox.agent_vm.protocol import PORT, PROMPT
from core.sandbox.agent_vm.protocol import RAPTOR as GUEST_RAPTOR
from core.sandbox.errors import SandboxSetupError
from core.security.credential_env import ANTHROPIC_FIRST_PARTY_AUTH_VARS

logger = logging.getLogger(__name__)
_CC_CREDENTIAL_MODE_ENV = "RAPTOR_CC_CREDENTIAL_MODE"
_ORIGIN = f"http://127.0.0.1:{PORT}"
_AUX_MODELS = (
    "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
)
_MODEL_VARS = (*_AUX_MODELS, "ANTHROPIC_MODEL", "RAPTOR_CC_MODEL", "RAPTOR_CC_FALLBACK_MODEL")
# A second, deliberately small allowlist after cc_subprocess_env. Never
# forward host path/configuration lookups, proxy passwords, session tokens
# or an entire provider prefix into a machine handling hostile inputs.
_SELECTION = frozenset({
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SKIP_MANTLE_AUTH", "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_BEDROCK_MANTLE_BASE_URL", "RAPTOR_CI",
})
_ANTHROPIC_AUTH = frozenset({
    *ANTHROPIC_FIRST_PARTY_AUTH_VARS, "ANTHROPIC_CUSTOM_HEADERS",
})
_BEDROCK_AUTH = frozenset({
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_BEARER_TOKEN_BEDROCK", "AWS_REGION", "AWS_DEFAULT_REGION",
})


def _cc_credential_mode() -> str:
    if credentials.required():
        return "proxy"
    default = "proxy" if os.environ.get("RAPTOR_LLM_SOCKET") else "env"
    mode = (os.environ.get(_CC_CREDENTIAL_MODE_ENV) or default).strip().lower()
    if mode not in ("env", "proxy"):
        raise SandboxSetupError(f"{_CC_CREDENTIAL_MODE_ENV} must be env or proxy")
    return mode


@dataclass(frozen=True)
class _CCProxyCredentials:
    token: str = field(repr=False)
    token_id: str
    child_socket: Path
    budget_usd: float
    job: str | None = None


class _CredentialConfigurationError(RuntimeError):
    """A safe operator message with no provider or socket response bytes."""


@dataclass
class AgentSpend:
    """One dispatch's host ledger, available even if the VM times out."""

    _report_floor: float = field(default=0.0, init=False, repr=False)
    _total_floor: float = field(default=0.0, init=False, repr=False)
    dispatcher_usd: float = 0.0
    settlement: str | None = None
    job: str | None = None
    vm_record: dict | None = field(default=None, repr=False)

    def reconcile(self, reported_usd: float = 0.0) -> float:
        from core.llm.cost import sanitize_cost
        from core.llm.dispatcher.client import reconcile_child_spend

        # Keep the highest sanitized report through a local write failure.
        # A retry with no new output must not acknowledge a lower amount.
        self._report_floor = reconcile_child_spend(self._report_floor, reported_usd)
        dispatcher_floor = sanitize_cost(self.dispatcher_usd)
        amount = max(dispatcher_floor, self._report_floor)
        if self.job:
            try:
                recorded, self.settlement = vm_settlement.reported(
                    self.job, self._report_floor, dispatcher_floor=dispatcher_floor,
                )
                amount = max(amount, recorded)
            except LLMBudgetExceededError:
                raise
            except (OSError, ValueError, RuntimeError):
                self.settlement = "unavailable"
                logger.warning("Could not retain the VM report floor for recovery")
        # Recovery can observe more usage than this dispatch originally saw.
        # Keep that charge through read failures without attributing it to the CLI.
        self._total_floor = max(self._total_floor, amount)
        return self._total_floor


def _guest_models(
    config: CCDispatchConfig, *, proxy: bool,
) -> tuple[CCDispatchConfig, dict[str, str], list[str] | None]:
    """Resolve the guest command, model environment and token scope together."""
    from core.llm.config import CLAUDECODE_SESSION_MODEL

    selection = {key: os.environ.get(key, "").strip() for key in _MODEL_VARS}
    primary = config.model or selection["RAPTOR_CC_MODEL"]
    if not primary or primary == CLAUDECODE_SESSION_MODEL:
        default = selection["ANTHROPIC_MODEL"]
        primary = "" if default == CLAUDECODE_SESSION_MODEL else default
    fallback = config.fallback_model or ""
    env = {key: selection[key] for key in _AUX_MODELS if selection[key]}
    if proxy and os.environ.get("CLAUDE_CODE_USE_BEDROCK"):
        from core.llm.bedrock_prefixes import mantle_model_id
        primary = mantle_model_id(primary) if primary else ""
        fallback = mantle_model_id(fallback) if fallback else ""
        env = {key: mantle_model_id(value) for key, value in env.items()}
    # There is no host session in the VM. Avoid pinning an unknown primary
    # to a fallback or a small utility model just because one was supplied.
    models = None
    if primary:
        env["ANTHROPIC_MODEL"] = primary
        models = list(dict.fromkeys(m for m in (primary, fallback, *env.values()) if m))
    return replace(config, model=primary or None, fallback_model=fallback or None), env, models


def _valid_guest_models(models: list[str] | None) -> bool:
    """Scope checks shared by static readiness and the dispatcher grant."""
    from core.llm.config import CLAUDECODE_SESSION_MODEL

    return bool(models) and all(
        name != CLAUDECODE_SESSION_MODEL and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,255}", name)
        for name in models
    )


def _cc_child_socket() -> Path:
    """Resolve the dispatcher child plane without contacting it or minting a token."""
    socket_path = os.environ.get("RAPTOR_LLM_SOCKET")
    if not socket_path:
        raise _CredentialConfigurationError("proxy mode requires the RAPTOR_LLM_SOCKET dispatcher route")
    # Never expose the worker socket, which also handles token management.
    child = Path(socket_path).with_name("llm-child.sock")
    if (not child.is_absolute() or Path(socket_path).name != "llm.sock"
            or child.is_symlink() or not child.is_socket()):
        raise _CredentialConfigurationError("missing dispatcher child-plane socket (llm-child.sock)")
    return child


def _setup_cc_proxy_credentials(
    budget_usd: str, timeout_s: int, caller_label: str, *, models: list[str] | None = None,
    mandatory: bool = False,
) -> _CCProxyCredentials:
    from core.llm.dispatcher.client import mint_child_token, revoke_child_token

    try:
        budget = float(budget_usd)
    except (TypeError, ValueError):
        raise _CredentialConfigurationError("invalid pass budget") from None
    if not math.isfinite(budget) or budget <= 0:
        raise _CredentialConfigurationError("invalid pass budget")
    child = _cc_child_socket()
    if mandatory:
        from core.sandbox.agent_vm.runner import check_child_socket
        check_child_socket(child)
        worker = child.with_name("llm.sock")
        if (worker.is_symlink() or not worker.is_socket() or worker.stat().st_uid != os.geteuid()
                or worker.stat().st_nlink != 1):
            raise _CredentialConfigurationError("missing private dispatcher worker socket")
        if not _valid_guest_models(models):
            raise _CredentialConfigurationError("dispatcher-only requires explicit guest model identifiers")
    minted = mint_child_token(
        budget_usd=budget, models=models, ttl_s=timeout_s + 600, label=caller_label,
    )
    if mandatory:
        # Require the dispatcher to acknowledge the scope it installed.
        # Older dispatchers cannot confirm that a restriction was applied.
        receipt = minted if isinstance(minted, dict) else {}
        token, identity = receipt.get("token"), receipt.get("token_id")
        expires = receipt.get("expires_at")
        valid_id = isinstance(identity, str) and re.fullmatch("[0-9a-f]{16}", identity)
        now = time.time()
        if not (
            valid_id and isinstance(token, str) and re.fullmatch("[A-Za-z0-9_-]{43}", token)
            and receipt.get("models") == models
            and type(receipt.get("budget_usd")) in (int, float) and receipt["budget_usd"] == budget
            and type(receipt.get("request_budget")) is int and receipt["request_budget"] > 0
            and isinstance(expires, (int, float)) and now < expires <= now + timeout_s + 600
        ):
            if valid_id and isinstance(identity, str):
                try:
                    revoke_child_token(identity)
                except LLMBudgetExceededError:
                    raise
                except (RuntimeError, OSError):
                    logger.warning("Could not revoke rejected dispatcher child grant")
            raise _CredentialConfigurationError("dispatcher did not confirm a valid scoped child token")
    if minted["token_id"] == minted["token"] or (
        "models" in minted and not re.fullmatch("[0-9a-f]{16}", minted["token_id"])
    ):
        raise _CredentialConfigurationError("invalid public child reference")
    return _CCProxyCredentials(minted["token"], minted["token_id"], child, budget)


def _settle_cc_proxy_credentials(
    creds: _CCProxyCredentials, run_dir: Path | None, log_label: str,
) -> AgentSpend:
    """Stop new admissions before waiting for the last usage booking."""
    from core.llm.dispatcher.client import (
        child_token_spend,
        revoke_child_token,
    )
    revoked = False
    try:
        receipt = revoke_child_token(creds.token_id)
        revoked = receipt.get("revoked") is True and (
            creds.job is None or receipt.get("token_id") == creds.token_id
        )
    except LLMBudgetExceededError:
        raise
    except (RuntimeError, OSError):
        logger.warning("%s could not revoke the child token", log_label)
    spend: dict = {}
    try:
        spend = child_token_spend(creds.token_id, wait_for_settlement=True)
        if creds.job is not None and spend.get("token_id") != creds.token_id:
            spend = {}
    except LLMBudgetExceededError:
        raise
    except (RuntimeError, OSError):
        logger.warning("%s could not read child-token spend", log_label)
    pending = spend.get("requests_in_flight")
    unpriced = spend.get("unpriced_requests")
    unscanned = spend.get("unscanned_requests")
    booked, settlement = vm_settlement.classify(spend, revoked)
    trace = records.current()
    if trace and trace.feed:
        trace.feed.account(spend.get("requests_made"), spend.get("spent_usd"))
    if settlement != "settled":
        logger.warning("%s child-token settlement %s, recorded cost is a lower bound",
                       log_label, settlement)
    logger.info(
        "%s: credential-proxy spend $%.4f of $%.2f budget "
        "(%s requests, token %s)",
        log_label, booked, creds.budget_usd,
        spend.get("requests_made", "?"), creds.token_id,
    )
    if run_dir is not None:
        try:
            from core.json import save_json
            save_json(run_dir / "cc-proxy-spend.json", {
                "token_id": creds.token_id,
                **({"vm_job": creds.job} if creds.job else {}),
                "budget_usd": creds.budget_usd,
                "dispatcher_spent_usd": booked,
                # Skills use plain output. Reviewers reconcile the envelope
                # separately and never share a per-run spend file.
                "reconciled_usd": booked,
                "requests_made": spend.get("requests_made", 0),
                "unpriced_requests": unpriced,
                "unscanned_requests": unscanned,
                "cost_is_lower_bound": settlement != "settled",
                "last_model": spend.get("last_model"),
                "status": spend.get("status"),
                "requests_in_flight": pending,
                "settlement": settlement,
            })
        except OSError:
            logger.warning("%s could not write the child spend ledger", log_label)
    return AgentSpend(booked, settlement)


def _guest_env(creds: _CCProxyCredentials | None, *, skill: bool) -> dict[str, str]:
    from core.llm.cc_adapter import cc_subprocess_env

    if creds:
        source = cc_subprocess_env(
            credential_mode="proxy", proxy_base_url=_ORIGIN, proxy_auth_token=creds.token,
        )
        env = {k: v for k, v in source.items() if k in _SELECTION}
        env["ANTHROPIC_AUTH_TOKEN"] = creds.token
    else:
        source = cc_subprocess_env(mint_aws_credentials=True)
        # Never give an alternate backend the operator's first-party key,
        # OAuth token or custom headers, even if the host has several logins.
        allowed = _SELECTION | {*_AUX_MODELS, "ANTHROPIC_MODEL"}
        if source.get("CLAUDE_CODE_USE_BEDROCK"):
            allowed |= _BEDROCK_AUTH
        elif not (source.get("CLAUDE_CODE_USE_VERTEX") or source.get("CLAUDE_CODE_USE_FOUNDRY")):
            allowed |= _ANTHROPIC_AUTH
        env = {k: v for k, v in source.items() if k in allowed}
        for key in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            env[key] = _ORIGIN
    if skill:
        env["RAPTOR_DIR"] = GUEST_RAPTOR
        for marker in ("_RAPTOR_TRUSTED", "CLAUDECODE"):
            if source.get(marker) == "1":
                env[marker] = "1"
    return env


def _mandatory_env(creds: _CCProxyCredentials, *, skill: bool) -> dict[str, str]:
    """Build from fixed loopback endpoints and literal flags. No provider environment copy."""
    env = {"ANTHROPIC_AUTH_TOKEN": creds.token}
    if os.environ.get("CLAUDE_CODE_USE_BEDROCK"):
        env.update({
            "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_USE_MANTLE": "1",
            "CLAUDE_CODE_SKIP_MANTLE_AUTH": "1", "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
            "ANTHROPIC_BEDROCK_BASE_URL": _ORIGIN + "/bedrock",
            "ANTHROPIC_BEDROCK_MANTLE_BASE_URL": _ORIGIN + "/bedrock/mantle",
        })
    else:
        if os.environ.get("CLAUDE_CODE_USE_VERTEX") or os.environ.get("CLAUDE_CODE_USE_FOUNDRY"):
            raise _CredentialConfigurationError("unsupported dispatcher backend")
        env["ANTHROPIC_BASE_URL"] = _ORIGIN + "/anthropic"
    if skill:
        env["RAPTOR_DIR"] = GUEST_RAPTOR
        for marker in ("_RAPTOR_TRUSTED", "CLAUDECODE"):
            if os.environ.get(marker) == "1":
                env[marker] = "1"
    if os.environ.get("RAPTOR_CI") == "1":
        env["RAPTOR_CI"] = "1"
    return env


@records.capture
def run_cc_agent(
    config: CCDispatchConfig, *, prompt: str, target: Path, caller_label: str,
    recheck: Callable[[], bool], output: Path | None = None,
    context_dirs: Sequence[Path] = (), events_output: Path | None = None,
    ledger: AgentSpend | None = None,
) -> subprocess.CompletedProcess[str]:
    """Keep host credentials, provider policy and the VM's lifetime together."""
    from core.llm.cc_adapter import build_cc_command, cc_transport_disabled
    from core.llm.cc_proxy_hosts import proxy_hosts_for_cc_dispatch
    from core.llm.litellm_migration import require_migrated
    from core.sandbox import run_agent_vm
    from core.sandbox.agent_vm.runner import require_supported_backend

    require_supported_backend()
    if config.claude_bin != GUEST_AGENT or not config.strict_mcp:
        raise SandboxSetupError("Delegations require the guest CLI and strict MCP configuration")
    if cc_transport_disabled() or os.environ.get("RAPTOR_NO_CLAUDE"):
        raise SandboxSetupError("Claude Code delegation is disabled")
    # Check again at the shared boundary, including direct calls and a
    # configuration change since the orchestrator selected its provider.
    require_migrated()
    mandatory = credentials.required()
    trace = records.current()
    if trace:
        trace.policy = "dispatcher-only" if mandatory else "allow-standalone"
    mode = "proxy" if mandatory else _cc_credential_mode()
    creds = None
    booking = None
    setup_refused = False
    recovery = ExitStack()
    try:
        try:
            config, model_env, models = _guest_models(config, proxy=mode == "proxy")
            require_supported_backend()
            if mandatory:
                creds = _setup_cc_proxy_credentials(
                    config.budget_usd, config.timeout_s, caller_label, models=models, mandatory=True,
                )
                env = _mandatory_env(creds, skill=output is not None)
            elif mode == "proxy":
                creds = _setup_cc_proxy_credentials(
                    config.budget_usd, config.timeout_s, caller_label, models=models,
                )
                env = _guest_env(creds, skill=output is not None)
            else:
                env = _guest_env(None, skill=output is not None)
            env.update(model_env)
            # Only the dispatcher's public correlation ID may go to disk.
            # Older integrations can return opaque IDs with no public format.
            if creds is not None and (mandatory or re.fullmatch("[0-9a-f]{16}", creds.token_id)):
                booking = recovery.enter_context(vm_settlement.begin(
                    creds.token_id, creds.child_socket,
                    expect_report=ledger is not None and (config.stream_json or config.capture_json_envelope),
                ))
                creds = replace(creds, job=booking.handle)
                if trace and trace.feed:
                    trace.feed.booking = booking.handle
                if ledger is not None:
                    ledger.job = booking.handle
        except LLMBudgetExceededError:
            raise
        except (RuntimeError, ValueError, OSError, KeyError, TypeError) as exc:
            # A dispatcher or cloud SDK error may echo a credential.
            detail = str(exc) if isinstance(exc, _CredentialConfigurationError) else type(exc).__name__
            raise SandboxSetupError(f"credential-{mode} setup failed ({detail})") from None
        # Keep the system role separate. Only the guest creates the prompt
        # file, in RAM. Neither prompt goes on the hypervisor command line.
        cmd = build_cc_command(config, system_prompt_file=PROMPT)
        child = creds.child_socket if creds else None
        if trace:
            trace.settlement = "unavailable" if child else "standalone"
        hosts = [] if mandatory else proxy_hosts_for_cc_dispatch(credential_mode=mode, guest=True)
        with credentials.admitted(child, env) if mandatory and child else nullcontext():
            return run_agent_vm(
                cmd, target=target, prompt=prompt, system_prompt=config.system_prompt,
                timeout=config.timeout_s, output=output, context_dirs=context_dirs,
                env=env, caller_label=caller_label, events_output=events_output,
                proxy_hosts=hosts, dispatcher=child, recheck=recheck,
            )
    except (SandboxSetupError, ReviewBatchCancelled):
        # Batch admission checks run before the grant. A running guest is
        # stopped via its channel and may still have produced a CLI report.
        setup_refused = True
        raise
    finally:
        if trace:
            trace.move("settling")
        with recovery:
            if creds is not None:
                try:
                    booked = _settle_cc_proxy_credentials(creds, output, caller_label)
                    if ledger is not None:
                        ledger.dispatcher_usd = booked.dispatcher_usd
                    settlement = booked.settlement
                    if booking is not None:
                        settlement = booking.finish(
                            booked.dispatcher_usd, settlement or "unavailable", setup_refused=setup_refused,
                        )
                    if ledger is not None:
                        ledger.settlement = settlement
                    if trace:
                        trace.settlement = settlement or "unavailable"
                except LLMBudgetExceededError:
                    if ledger is not None:
                        ledger.settlement = "unavailable"
                    raise
                except Exception:
                    if ledger is not None:
                        ledger.settlement = "unavailable"
                    logger.warning("%s: credential-proxy settlement failed", caller_label)
