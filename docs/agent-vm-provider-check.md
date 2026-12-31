# Production guest acceptance

This is an **opt-in manual check** for a trusted operator. A production
run can send data to a provider and incur charges. Keep it out of CI.
The worksheet commands below run entirely offline. They only format
operator observations and cannot certify that a live run took place.

## Prepare two private worksheets

Use a new, private working directory outside the checkout, project and
run directories. Set `WORK` to its absolute path. From the trusted
checkout, create separate records for the two credential modes.

```sh
umask 077
.venv/bin/python -I -B vm/agent/provider_check.py --template proxy > "$WORK/proxy.json"
.venv/bin/python -I -B vm/agent/provider_check.py --template standalone > "$WORK/standalone.json"
```

All observations start as `unverified`. If a mode, route or platform is
unavailable, leave its unchecked fields that way. Never substitute a probe,
a mock provider, a host CLI or an earlier run.

## Stop before spending unless every prerequisite holds

- [ ] Obtain explicit approval for a dedicated test account, provider,
  model and a small **aggregate** spending cap. Enforce the cap on the
  provider or an approved gateway. Include retries and a separate
  interruption trial. Run one job at a time, check remaining funds
  before each start and stop on a refusal or uncertain charge. The
  reviewer requests a USD 1.00 budget and build advice requests USD 2.00.
  These per-call settings cannot enforce a shared account limit. Skip a
  case if the remaining approved budget cannot cover it.
- [ ] Use a disposable host with native KVM or HVF. Independently verify
  the full checkout SHA, confirm a clean tree and run the
  [native check](agent-vm.md#trusted-native-acceptance) on that revision.
  Follow the [installation steps](agent-vm.md#install) to build a separate
  production image with an approved standalone Linux executable. Record
  its verified distribution version as three decimal components and the
  full lowercase Git SHA. Use that exact image for the whole worksheet.
- [ ] Create an empty target outside the checkout. Add only a small
  C++ program that prints a greeting, with a header in an `include`
  subdirectory. Create a separate empty directory for outputs. Avoid
  real source, filenames from customer projects, VCS data and settings.
  Do not run anything returned by the guest.
- [ ] Isolate the test account from normal login profiles. Pin the approved
  primary model with `RAPTOR_CC_MODEL`. Clear unrelated providers, alternate
  model pins and fallback settings. Never put credential values on command
  lines or in worksheets. Set the four prerequisite booleans to true only
  after confirming each condition for that mode.

## Choose one credential mode per run

**Proxy** — Start a private RAPTOR dispatcher for the approved route.
Set `RAPTOR_CC_CREDENTIAL_MODE=proxy`. Run the private test driver inside
an authenticated worker of that dispatcher. For a new process, use
`core.llm.dispatcher.spawn_worker` with its default isolated environment
and wait for the worker to finish. The launcher supplies the worker route.
Setting `RAPTOR_LLM_SOCKET` alone or passing a socket readiness check
does not authenticate a worker. Never copy a token or descriptor number
into a command or worksheet. Leave proxy checks unverified if a worker
is unavailable.
Confirm the dispatcher selects the expected Anthropic or Bedrock route.
Bedrock proxy pins use the Mantle spelling. Verify that only the scoped
child route reaches the guest and the provider credential and management
socket stay on the host. Use the dispatcher's own administrative records
to verify revocation after success, failure and cancellation. Never copy
or replay a child credential.

**Standalone** — Use a separate clean session without a dispatcher and
set `RAPTOR_CC_CREDENTIAL_MODE=env` explicitly. Only proceed if guest
access to a short-lived, revocable test credential is approved.
**All guest processes can read it.** Use the approved first-party route
or select Bedrock with `CLAUDE_CODE_USE_BEDROCK`, a region and only the
dedicated temporary AWS credentials. Verify selection and permitted
egress independently for this session. Use provider-side usage records
and revoke the test access at its issuer on exit. Leave revocation
unverified if the issuer cannot confirm it. This mode has no dispatcher
child ledger. Never use it as a fallback after a proxy refusal.

## Exercise the three routes

Use a private test driver on the trusted host with the production
entry points below. Keep all launch, trust and lifecycle checks enabled.
Use the same synthetic target and a fresh output directory for each call.
For each check choose `passed`, `failed` or `unverified`. A skipped call
does not count as a successful dispatch.

| Worksheet check | Operator action and expected observation |
| --- | --- |
| `skill` | Use `core.orchestration.skill_dispatch.run_skill_dispatch` with the `Read` tool, no extra context and a positive approved pass budget. Have it identify the greeting. Verify `ran`, a completed lifecycle and the provider's corresponding request. |
| `review` | Use `packages.llm_analysis.cc_dispatch.invoke_cc_simple` with no schema for an independent read-only description of the greeting. Confirm a successful response with no error envelope and the expected usage. |
| `build_advice` | Give `core.build.build_detector.BuildDetector._cc_suggest_flags` one synthetic missing-header diagnostic for the program and language `cpp`. Verify the expected relative include directory in the parsed result. Discard all advice after inspection. |

## Check the evidence for that mode

- [ ] **credential_scope** — Check the selected mode and provider against
  the approved route using host policy and audit metadata. Inspect only
  names and decisions. Never log an environment or request body.
- [ ] **model_routing** — Compare each actual provider model with the
  approved pin, including any auxiliary requests. Record only the
  provider family (`anthropic` or `bedrock`) and the verdict.
- [ ] **cancellation** — Subject to the remaining cap, interrupt a separate
  active review once from the parent. Confirm that the VM stops, the
  cancelled result is discarded and no retry or queued call starts.
- [ ] **revocation** — Verify the appropriate revocation above in a cleanup
  step even on errors. Close the private dispatcher after settlement.
- [ ] **usage** — Privately compare provider charges, including interrupted
  work, with the host evidence. In proxy mode inspect the skill's
  `cc-proxy-spend.json`, reviewer cost and settlement, and dispatcher
  bookings for build advice. The reviewer uses the larger of its CLI and
  dispatcher amounts. Check for zero outstanding requests. Leave usage
  unverified for any lower bound, delayed bill or missing evidence.
  In standalone mode use issuer billing and available CLI usage. Do not
  add two representations of the same charge.
- [ ] **teardown** — Verify zero surviving guest processes or supervisors
  for these jobs, no remaining job listeners and no writable state in the
  next fresh guest. Destroy the private environment after recording results.

## Share only the summary

Run separately for each worksheet. Review the one-line output before
posting it. Keep private worksheets, paths, logs, prompts, responses,
images, account identifiers, tokens and billing details out of Git and
issue comments.

```sh
.venv/bin/python -I -B vm/agent/provider_check.py --summarize < "$WORK/proxy.json"
.venv/bin/python -I -B vm/agent/provider_check.py --summarize < "$WORK/standalone.json"
```

Exit 0 means every observation was reported as passed, 1 means a reported
failure, 2 rejects an invalid worksheet, and 3 means unverified. A failure
takes precedence over missing observations. A valid summary is labelled
`operator_report`. It applies only to that exact revision, version,
provider and mode.
