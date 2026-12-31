# Measure VM startup and virtio-serial throughput

Run on a trusted, disposable machine with the [VM build dependencies](agent-vm.md#install)
and a clean checkout of a reviewed commit. No target, user image, production
CLI, account or model service is needed. The builder may need access to its
usual package repositories. The jobs exchange only generated data with a
private echo socket on the host.

```sh
umask 077
revision=$(git rev-parse HEAD)
.venv/bin/python -I -B vm/agent/benchmark.py --trusted-commit "$revision" \
  --repetitions 3 > /absolute/private/native.json
.venv/bin/python -I -B vm/agent/benchmark.py --trusted-commit "$revision" \
  --repetitions 3 --emulated > /absolute/private/emulation.json
```

Choose an unused output file **outside the checkout**. The command builds
one full probe image, checks its revision, CPU and protocol, and boots a
fresh guest for each sample. Native mode uses KVM on Linux or HVF on macOS.
The separate emulation command uses TCG. Only that command accepts
`--tcg-qemu` for an operator-selected test executable. No automatic
fallback is allowed. Never combine results from different accelerators.

Exit 0 means every job and integrity check passed. Exit 1 means a build
or measurement failed, 2 indicates an unavailable prerequisite and 3
means admission failed. The command writes progress to standard error.
Only complete runs produce timing profiles on standard output. A failed
run supplies no timings or cleanup claim. The phase names the failed
check or the last completed handshake step. Use the final progress
line to identify the layout, stream count and repetition.

## Workload

Each repetition includes six boots. For each of two layouts (1,024 files
of 1 KiB each and one 16 MiB file), run 1, 8 and 32 simultaneous streams.
The last count follows the protocol limit. The guest checks every staged
byte and the read-only grant. Each stream receives a distinct 4 KiB
packet in each of 16 synchronized rounds. A single host echo peer sends
all requests before collecting the replies with a selector. The guest verifies all packets
and writes 32 KiB each to stdout and stderr before echoing the packets.
The host compares every reply, both 512 KiB output streams and the 4 MiB
returned report. It checks supervisor exit and the absence of the guest
process group after each job.

## Read the JSON

All timings use the host's monotonic performance clock. A cold boot here
means a new process and kernel. Host caches may already be warm. File
generation, image assembly and final integrity comparisons are excluded
from the overall call time.

| Metric | Interval or scope |
| --- | --- |
| `cold_boot_ms` | Supervisor spawn through protocol greeting |
| `time_to_ready_ms` | Entry to the host runner through guest preparation acknowledgement, including staging |
| `stage_ms` and `stage_mib_s` | Greeting through acknowledgement, including job framing, snapshot checks and file transfer |
| `relay_ms` and `relay_mib_s` | First request through last echo, counting both directions of stream payload only. Both pipes compete for the port. |
| `round_trip_ms` | One host send through its complete echo, including guest synchronization and pipe writes |
| `report_ms` and `report_mib_s` | First file header through the terminal frame, before host publication |
| `teardown_ms` | Terminal frame through supervisor reap |
| `total_ms` | Entire runner call, including report publication |
| `host_cpu_s` and `child_cpu_s` | Process CPU including the echo peer, and waited child user plus system CPU during the runner call |
| `host_peak_rss_mib`, `child_peak_rss_mib` | Process and waited-child high-water marks over the command. The pre-trial child peak includes the builder. These values are neither additive nor per-boot deltas. |

Profiles give the median and nearest-rank 95th percentile. Latency pools
all per-stream round trips within one layout and stream count. Other
metrics use one observation per boot. With three repetitions the tail is
the slowest boot. Use more repetitions (up to 30) on an idle runner before
making a performance decision. Input and report rates exclude frame
overhead. The relay measures a synchronized request and reply
workload. Its rate is sensitive to guest scheduling and pipe backpressure.

Compare virtio-vsock only if the native profiles show sustained transfer
or tail latency limiting real work. Keep the same host, CPU, image,
payloads, repetitions, guest isolation and fixed dispatcher destination.
Measure both transports under equal load and repeat the integrity,
cancellation and teardown checks before considering a change.
