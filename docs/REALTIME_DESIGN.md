# Real-time execution design

## Execution model

Start with a single RT execution context on one whole P-core, using an existing Zephyr x86-64 kernel. Use fixed-priority preemption, static priorities and a priority-ordered runnable queue. Leave the second hardware thread idle or outside the active RT workload under exclusive RT ownership. Admit periodic threads using a measured and analyzed execution budget, minimum interarrival time and deadline. Keep the IRQ top half bounded, timestamp it, acknowledge the device and defer bounded work to an RT thread. Use per-core queues and local timers. Add SMP only after the single-core case qualifies and interprocessor interrupts, shared locks and migration have explicit bounds. [Zephyr scheduling](https://docs.zephyrproject.org/latest/kernel/services/scheduling/index.html) · [Xenomai EVL design](https://v4.xenomai.org/core/index.html)

Use bounded-duration priority-inheritance mutexes for RT threads, with a declared lock order and limits on nesting and hold time. Start with one held mutex per task where possible and validate the selected kernel's actual inheritance behavior for every supported pattern. Semaphores and events have fixed capacities, explicit timeouts and deterministic wake-up rules. Interrupt code uses only IRQ-safe operations. Windows and housekeeping threads cannot own a lock on the RT path. [Zephyr mutex semantics](https://docs.zephyrproject.org/latest/kernel/services/synchronization/mutexes.html)

Static stacks, pools, queue storage, pre-faulted mappings and DMA buffers are provisioned before arming. After arming, the RT path performs no general heap allocation, page faults, filesystem I/O or synchronous logging. Preallocate RX/TX descriptors and bound the number of descriptors processed per release. Reserve the RAM and EPT mappings in advance, and avoid memory overcommit, ballooning and migration for the RT VM. The C ABI exposes opaque handles with documented RT-safe operations, explicit ownership and bounded timeouts. Usable C++ wrappers can enforce lifetimes without introducing runtime allocation or exceptions into the RT path.

## Clock and periodic release

Use invariant TSC as the candidate clock and the local APIC TSC-deadline timer for one-shot releases. Program absolute TSC targets derived from an epoch and cycle index, accounting for fractional conversion so period error does not accumulate. Calibrate or validate TSC rate, monotonicity and synchronization against a reference. Check that guest TSC offsets and scaling, masked interrupts, missed rearm and idle-state behavior match the design. CPUID support is an input. Zephyr's selected timer driver or backend needs measured release behavior and may require an x86 timer port. HPET or the ACPI PM timer can provide an independent clock check when usable. [Intel SDM on APIC, TSC and VMX](https://www.intel.com/content/www/us/en/developer/articles/technical/intel-sdm.html) · [Zephyr clock and timing model](https://docs.zephyrproject.org/latest/kernel/services/timing/clocks.html)

For cycle `k`, record target release `r[k]`, ISR arrival `i[k]`, task start `s[k]` and completion `f[k]`. Measure IRQ lateness `i[k]-r[k]`, signed release error `s[k]-r[k]`, completion response `f[k]-r[k]` and inter-start period error separately. Count early releases, skipped releases and completions later than `r[k]+D`. Count a missing cycle from its expected slot even if no interrupt or log entry arrives. Trace via a preallocated ring with overflow counters and sequence numbers. Use ordered TSC samples, measure instrumentation overhead and report clock uncertainty with each result. Keep Linux timerlat/hwlat as diagnostic baselines where available. [Linux timerlat measurements](https://docs.kernel.org/trace/timerlat-tracer.html) · [Hardware latency detector](https://kernel.org/doc/html/latest/trace/hwlat_detector.html)

For tasks with deadlines at most their periods, use single-core fixed-priority response-time analysis. Account for execution `C_i`, blocking `B_i`, higher-priority jobs and their release jitter, and a bounded platform/IRQ interference term. [Tindell, Burns and Wellings on response-time analysis](https://pure.york.ac.uk/portal/en/publications/an-extendible-approach-for-analyzing-fixed-priority-hard-real-tim/)

```text
W_i(n+1) = C_i + B_i + I_platform(W_i(n))
           + sum over higher-priority h of ceil((W_i(n) + J_h) / T_h) * C_h
J_i + W_i <= D_i
```

Here `W_i` bounds eligible-to-completion time, `J_i` is release delay from the nominal epoch to eligibility, and `I_platform` covers interference during the response that the task terms exclude. The accounting must avoid charging the same delay twice. Include the scheduler, VM exits, critical sections and driver processing in the appropriate terms. If the iteration exceeds the deadline, cost bounds cannot be justified, or an interference term is unbounded, the workload cannot be admitted for a hard real-time claim.

## Windows control and shared memory

Keep Windows configuration, telemetry and diagnostics asynchronous. Begin with a versioned user-mode TCP or other virtual-network transport for lab controls. At deployment, shared memory uses statically allocated pages with two single-producer/single-consumer rings and separate producer/consumer cache lines. Define fixed-width little-endian fields, layout version, payload type and length, sequence, epoch and timestamp using a documented time domain. Use release/acquire publication over memory mappings with validated caching attributes on both sides. Validate all fields at the partition boundary and copy a bounded message into owned storage before acting. Windows requests cannot control RT execution addresses or DMA buffers.

The RT consumer reads a bounded number of messages per cycle. Full input rings reject commands with a status. Telemetry can drop new records and increment a loss counter. Doorbells, if available, are hints processed outside time-critical work or under a bounded IRQ budget. Reset discards stale epochs and requires an explicit new handshake before control is rearmed. Windows stalls cannot prevent cycle completion. The SDK keeps the transport behind a stable C ABI and leaves Windows control outside the timing contract. [ACRN IVSHMEM transport](https://projectacrn.github.io/latest/tutorials/enable_ivshmem.html) · [Zephyr IVSHMEM interfaces](https://docs.zephyrproject.org/latest/services/virtualization/ivshmem.html)

## Ethernet and EtherCAT

Assign a physical PCIe NIC exclusively to the RT partition after the IOMMU/IRQ/reset gates. Keep its descriptor rings and DMA pools fixed. Begin with a single queue, a measured polling or interrupt budget, and no unrelated traffic. Evaluate moderation and offloads and cap receive work per cycle. Adapt SOEM's OS and link layers to bounded monotonic waits and raw Ethernet frames, and pin the reviewed SOEM version. The cyclic PDO exchange is a periodic task. Discovery, remapping, mailbox/SDO traffic and recovery are budgeted control-plane work. Validate frame timing, working counter, lost frames, distributed-clock offset and drift, and transitions out of operational state. Measure on a real EtherCAT segment before claiming physical bus performance. [SOEM upstream source](https://github.com/OpenEtherCATsociety/SOEM) · [ACRN device passthrough](https://projectacrn.github.io/latest/developer-guides/hld/hv-dev-passthrough.html)

## Deadline monitoring and watchdog

On a missed deadline, record the first violation and interested trace points. Apply a workload-specific safe output rule and mark any lost cycles before deciding when to rearm. Use a separate supervisor context or timer to enforce a heartbeat and detect a stalled RT loop, and test the timestamp and fault path with injected overruns and lost notifications. An in-CPU watchdog shares possible SMM, power and package stalls with the workload. A board watchdog or EtherCAT slave watchdog is useful only if it exists, is independently effective for the fault, and is tested with safe outputs. The initial lab does not control actuators.

## Timing acceptance

| Target | Period | Maximum absolute release jitter | Deadline condition |
| --- | --- | --- | --- |
| Initial | 1 ms | strictly below 10 us | Zero missed, duplicate or skipped releases and zero completions past the declared deadline, at most the period |
| Advanced | 100 us | strictly below 1 us | Same condition, with separately validated budgets and hardware configuration |

Capture boot, kernel and scenario versions, timer mode, pCPU mapping, microcode, power states, temperatures, assigned devices, interference workload, sample count, duration, timestamp uncertainty and trace-loss count. Run idle, cold/warm start, sustained Windows CPU/graphics/memory/storage/network load, thermal steady state and permitted interrupt bursts. For initial characterization, run each declared operating case for at least one hour after warmup, then run a 24-hour mixed-load soak at the candidate release period. One hour contains about 3.6 million cycles at 1 ms or 36 million at 100 us. Require zero trace loss for an acceptance run and preserve its maxima and outlier trace. Define sleep, firmware update, device reconfiguration, link failure and restart handling explicitly so availability and safe-state behavior are testable. Separately exercise shared-memory corruption, stalled peers, RX overload, IRQ starvation and watchdog recovery. QEMU validates logic and fault handling. Qualification of physical timing requires the target machine.
