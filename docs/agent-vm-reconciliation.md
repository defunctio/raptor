# Recovering delayed VM charges

For jobs issued by the RAPTOR dispatcher, the host creates a private
accounting record before giving the guest a scoped grant. A worker holds
an exclusive lock through execution, revocation and the first settlement
attempt. The lock is released when the last copy of the descriptor closes.
A forked child can keep it open after the worker exits.
Recovery only revokes a grant and reads the dispatcher's accounting.
It never starts an agent, contacts a model, mints a token or repeats the job.

## Check outstanding work

Run this from the trusted checkout as the same operator. Listing history
requires no worker credential.

```sh
.venv/bin/python -I -B vm/agent/reconcile.py
```

Each record has a local `job` identifier. Skill dispatch also includes the
identifier as `vm_job` in its host-owned `cc-proxy-spend.json`. The initial
record is an unavailable lower bound of zero if the worker died before it
could save a charge. A running job also has an incomplete record. Leave
the running job alone.

From a RAPTOR worker attached to the **original dispatcher**, retry a single
inactive job by its identifier. The dispatcher must still retain the
booking and the worker must have its own authorized route. Use the normal
worker launch mechanism. Never copy a token or a descriptor number into
a command, issue, or shell profile.

```sh
.venv/bin/python -I -B vm/agent/reconcile.py --retry "$job"
```

An already running authenticated worker can instead call
`core.llm.dispatcher.vm_settlement.recover(job)` directly, including after
the worker has consumed its inherited token descriptor. A new process must
obtain its own worker route. Recovery checks the identity of the original
child socket before contacting the worker plane. A restarted worker can
recover a job from a surviving dispatcher. A new dispatcher cannot vouch
for the previous process's in-memory bookings.

| Exit | Meaning |
| --- | --- |
| 0 | Listed history or confirmed final accounting. |
| 1 | The charge is still a lower bound. Pending calls may finish later. Unpriced or unavailable records may require operator review. |
| 2 | Unknown job, unsafe store, unreadable or invalid record. |
| 3 | An active worker or another recovery owns the record. |
| 4 | A terminal budget stop occurred. Stop the run. |

## Read the audit history

For each job the host retains the initial dispatcher amount and status,
the latest dispatcher amount and status, and the highest cost reported by
the CLI if one was available. The two sources describe the same usage.
The reconciled amount is their maximum. A partial or malformed response
cannot reduce the amount or certify a final zero.

When calling `run_cc_agent` with an `AgentSpend` ledger and either JSON envelope
capture or streaming JSON enabled, process the CLI result and call
`ledger.reconcile(cost_usd)`.
Call `ledger.reconcile()` even when there is no reported cost. This acknowledges
the report after its amount has been saved durably. Plain-text jobs,
confirmed setup refusals and batch cancellations before the execution
grant have no envelope and only need dispatcher settlement.

While `report_pending` is true, a settled dispatcher shows `unavailable`
in both the ledger and history. Saving a CLI report retries brief lock
conflicts five times with a total of 310 ms of requested delays.
If the record remains busy or a save fails, the
caller receives the highest charge observed so far as a lower bound. If
the initial save failed, reconciliation preserves the dispatcher's known
minimum separately until the dispatcher confirms it. Retry
`reconcile()` on the same ledger to retain the original CLI amount.
The built-in reviewer returns the observed amount and discards the ledger
after this bounded attempt. In that case retain its result for manual
review if the report is still missing. A dispatcher retry can recover its
own charge but cannot acknowledge a missing
report. Keep unresolved entries for operator review. Earlier records lack
this marker and retain their original settlement interpretation.

Use **one** `reconciled_usd` value per `job`. A retry returns
`increase_usd` for the change observed in that transaction. A second retry
of a settled job returns zero increase without contacting the dispatcher.
Use the cumulative record to recover from a lost response. Do not add
successive snapshots together. Prior run summaries stay intact as the
evidence available at the time. Recovery never reopens a budget or
authorizes further execution.

## Storage and limits

Records live in `~/.config/raptor/vm-settlements`, outside the guest's input
and report grants. Use a private operator home on a local filesystem with
advisory locking, atomic rename and durable writes. The record directory
has mode 0700 and records and locks have mode 0600. Avoid symlinks and
shared writable parents. Each record holds the dispatcher's public child
ID, a digest of socket identity, a schema version, amounts and fixed status
labels. It contains no bearer, private path, prompt, source, response or
model name. Failure to create the required record blocks launch.

Keep incomplete records for follow-up. Archive or retire completed records
and their lock files together while workers are stopped, according to
your retention policy. A lost dispatcher, unscanned response or missing
price may make exact recovery impossible. Keep the lower bound visible.
Standalone provider calls and legacy integrations without RAPTOR's
16-character public child ID cannot be reconciled through this mechanism.
