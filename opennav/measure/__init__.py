"""Memory and CPU measurement for the tile design's gates (docs/national-tiles.md section 8, docs/measurement.md).

Standard library only, so it can run inside a memory-limited group without pulling numpy in.

* `Ledger` (ledger.py): in-process accounting of the design's budget lines, fed by the tile cache and the
  tile routers. A control/diagnostic number, never the qualifying one.
* `CgroupMeter` (cgroup.py): runs a workload in a Linux cgroup v2 with `memory.max`, `memory.swap.max=0`
  and a 2-CPU limit, and reads `memory.peak`, `memory.events` and `cpu.stat`. The only qualifying meter.
* `JobObjectMeter` (winjob.py): a **Windows proxy**, not a cgroup. A Job Object enforces a committed-memory
  limit and a 2-CPU affinity or rate cap and reports peak job commit; it does not charge file cache.
* `host_report` (host.py): commit, host, OS/kernel, CPU, RAM and disk class for every report.
"""
from .ledger import Ledger, active_ledger, activate, process_memory

__all__ = ["Ledger", "active_ledger", "activate", "process_memory"]
