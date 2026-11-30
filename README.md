# lxc-freeze-thaw

Pause and resume Proxmox LXCs and QEMU VMs selected by an exact tag. Use long-running compute workloads as a controllable source of heat without shutting down guests or discarding their in-memory state.

**The default is CPU-only:** freeze/thaw LXC processes and pause/resume VM CPUs without discovering or changing GPUs. Opt into NVIDIA clock control with `--gpu`, or change only GPU clocks with `--gpu-only`. GPU throttling is not GPU suspension or CUDA checkpointing.

The historical `lxc-freeze-thaw.py` filename and Home Assistant on/off scripts are retained. Copy the runtime files directly into `/root/sh`; no installer or Python packages are required.

## Requirements

- Run as root on the local Proxmox node; Python 3.10+, Bash, Proxmox `pvesh`/`qm`, and cgroup v2.
- For optional GPU control: NVIDIA drivers and `nvidia-smi` wherever the GPU is controlled. VFIO-passthrough GPUs normally require QEMU Guest Agent and NVIDIA tools inside the VM.
- `flock` is required only by the optional installer; the runtime uses Python's `fcntl.flock`.

**Homelab software, not a safety-rated heating controller.** Automated tests use simulated hardware and Proxmox responses; real CUDA pause/resume safety and power reduction are not established.

## Compatibility

These paths remain unchanged:

- `/root/sh/homeassistant-heater-on.sh`: no arguments required; thaw/resume only, leaving GPU clocks unchanged, then create the existing marker.
- `/root/sh/homeassistant-heater-off.sh`: no arguments required; freeze/pause only, leaving GPU clocks unchanged, then remove the existing marker.
- `/root/sh/lxc-freeze-thaw.py`: existing `freeze/f`, `thaw/t/unfreeze/u`, numeric ID, `-g/--gpu-indices` and `-ng/--no-gpu` entry points remain available. Explicit IDs bypass tag selection for manual compatibility; heater wrappers reject explicit IDs.
- `/root/sh/homeassistant-heater-isrunning`: same existence-based interface. It reflects the last successfully completed requested mode, **not continuous monitoring of heat or workload state**.
- `/root/sh/homeassistant-heater-control.sh on|off`: retained for callers of the preceding revision.

New dependency: `heater_gpu.py` must stay beside the Python entry point. Configuration: `homeassistant-heater-defaults.json`. Shared lock: `homeassistant-heater.lock`. Diagnostic status and paused-VM GPU receipts: `homeassistant-heater-state.json`.

Configuration is optional. The default filename is `homeassistant-heater-defaults.json`; `--config PATH` still selects an explicit file. On upgrade, the installer copies existing `homeassistant-heater.json` settings to the new filename only if the new file is absent. The old file is left untouched for rollback but is no longer loaded automatically. An existing defaults file always takes precedence and is preserved. The distribution template remains `homeassistant-heater.example.json`.

## Select workloads using tags

Default exact tag: **`heater`**. Add it through the Proxmox UI to intended local LXCs and VMs, preserving their other tags. No existing IDs are silently enrolled, and copying/installing files does not change tags. Any local non-template guest with the selected tag is included; there is no hard-coded guest list.

Every call re-reads active configurations from the node-local `/etc/pve/lxc` and `/etc/pve/qemu-server` directories. Snapshot and pending sections are ignored. Repeated `lxc.*` options accept both Proxmox `:` and `=` assignments; colons within values are preserved. Matching is exact, not substring-based. Templates are excluded. No matching guests is an error, not successful heater-off. The final selection/configurations are checked again before marker updates.

Tagged guests must already be running or paused in CPU-only or CPU + GPU mode; stopped guests cause preflight failure. LXC state requires `populated 1` in `cgroup.events`; empty or missing-population cgroups cannot certify a running/frozen guest. This controller never boots, shuts down, resets, migrates, or suspends a VM to disk. Locked guests are rejected. It does not bypass Proxmox locks or coordinate with unrelated HA/backup/migration controllers. Avoid concurrent external guest changes during heater operations.

**Thaw workloads before removing/changing their tag or migrating them.** Retagging a paused workload removes it from subsequent tag discovery; the controller will not silently operate on an untagged guest. The legacy explicit-ID command remains a manual recovery route.

## Modes

| Mode | Off | On |
|---|---|---|
| `--gpu` (opt-in) | Freeze LXC / pause VM and throttle associated NVIDIA GPUs | Thaw LXC / resume VM and reset NVIDIA clocks |
| `--gpu-only` | Lock associated NVIDIA GPU clocks; leave CPU state alone | Reset associated NVIDIA clocks; leave CPU state alone |
| Default / `--no-gpu` (`-ng`) | Freeze LXC / pause VM only | Thaw LXC / resume VM only |

```bash
/root/sh/homeassistant-heater-off.sh
/root/sh/homeassistant-heater-on.sh
/root/sh/homeassistant-heater-off.sh --gpu-only
/root/sh/homeassistant-heater-on.sh --gpu-only
/root/sh/homeassistant-heater-off.sh --no-gpu
/root/sh/homeassistant-heater-on.sh --tag winter-compute
```

Use the **same mode and tag on both sides**. GPU-only mode never thaws a previously frozen LXC or resumes a paused VM. Before switching permanently from CPU + GPU mode to GPU-only, run `homeassistant-heater-on.sh --gpu` successfully first. GPU-only rejects paused/stopped VMs rather than temporarily resuming them. GPU-only can control an LXC's host-visible GPUs without a live cgroup (including a frozen/stopped LXC), and errors if the entire selected set has no supported NVIDIA GPUs.

To use GPU-only with unchanged no-argument Home Assistant commands, edit `/root/sh/homeassistant-heater-defaults.json`:

```json
{
  "tag": "heater",
  "gpu_only": true,
  "no_gpu": false,
  "memory_clock": 405,
  "graphics_clock": 210,
  "timeout": 15,
  "command_timeout": 45,
  "lock_timeout": 300,
  "vm_gpu_executables": {}
}
```

Built-in and shipped JSON defaults are `"gpu_only": false, "no_gpu": true`: guest CPU pause/resume only, with no GPU discovery, direct guest-agent GPU commands, or clock changes. Proxmox itself may use QEMU Guest Agent for time synchronization on VM resume if configured. Missing `no_gpu` in an older config also defaults to true. Explicit `--gpu` enables CPU + GPU control; `--gpu-only` enables only GPU control; `--no-gpu` forces CPU-only. Flags override configured modes. For compatibility, configured `gpu_only: true` takes precedence over `no_gpu` (including its built-in true default). Set both `gpu_only: false` and `no_gpu: true` for CPU-only defaults; set both false for CPU + GPU mode. Legacy explicit `-g` also opts into GPU control. Existing configs are preserved on installation, so any existing GPU-only opt-in remains active. These defaults do not undo old clock locks: if switching from CPU + GPU control, first run on with `--gpu` successfully to restore clocks. Unknown JSON keys, invalid values, conflicting flags, and malformed IDs fail closed. Clocks are positive integer MHz values, **not guaranteed hardware minimums**. Unsupported clock commands fail; nothing silently downgrades to CPU-only or success. Advanced settings `node`, `pve_root`, and `cgroup_root` default to local node detection, `/etc/pve`, and `/sys/fs/cgroup/lxc`; normally leave them unset.

Combined CPU + GPU mode is named `gpu` in dry-run output and the diagnostic status file. `--gpu` is a boolean mode switch, not an index argument. For manual explicit-LXC selection, use `-g 0,2` or `--gpu-indices 0,2`; `auto` is also accepted. The prior combined-mode flag is removed rather than retained as an alias.

## GPU discovery and VM passthrough

Only NVIDIA physical GPU clock control is implemented. Non-NVIDIA devices are not throttled. No reboot, driver rebinding, VFIO unbinding, or host PCI reset is attempted.

- LXC: parse `devN`, `mpN`, and legacy bind entries, including options, `path=` and `mpN`'s `volume=` (in any field order), aliases/symlinks and device-directory binds. NVIDIA device minors are joined to UUIDs, not assumed to equal NVIDIA-SMI indices. Automatic directory inspection is restricted to `/dev` directories and symlink equivalents, explicit `devN` assignments, or binds targeting the guest's `/dev` tree. **Ordinary data-bind directories are not traversed**, regardless of their size. Non-`/dev` custom GPU bundles require explicit `devN` paths or a device-targeted mount (for example `volume=/srv/gpu-bundle,mp=/dev/gpus`). Device-directory inspection is direct-only and bounded to 4,096 entries; deeply nested device aliases are not supported, and oversized device bundles fail rather than triggering an unbounded crawl. Prefer individual `devN` GPU entries.
- QEMU: parse `hostpciN`, multi-function PCI slots, semicolon device lists, and node-specific Proxmox PCI resource mappings. Host sysfs vendor/class identifies NVIDIA display/3D devices rather than associated audio functions. Mediated/vGPU assignments are rejected as unsupported.
- A host-visible GPU is controlled on the host by UUID. **A VFIO-owned GPU cannot normally be controlled by host `nvidia-smi`.** The controller uses `qm guest exec` through QEMU Guest Agent to enumerate and control GPUs inside the VM. Guest and host PCI addresses are not assumed equal. The guest physical-GPU count must match the configured NVIDIA assignments.
- QEMU Guest Agent must be enabled in Proxmox and installed/running in the VM, with guest-exec permitted. The NVIDIA driver and NVIDIA-SMI must be installed inside the guest, and the guest-agent account must be allowed to set clocks. Default executable is `/usr/bin/nvidia-smi`. Override per VM if needed, for example `"vm_gpu_executables": {"200": "C:\\Windows\\System32\\nvidia-smi.exe"}`; verify the actual Windows path first.
- Host and guest NVIDIA clock mutations include `--error-on-warning`, so a warning cannot silently count as success merely because NVIDIA-SMI otherwise exits zero. Unsupported commands/flags fail closed; failure messages retain stdout and stderr diagnostics. Guest-exec must report completed execution and exit code zero. A returned PID without completion is **unknown outcome**, never success. The script does not automatically retry a timed-out GPU mutation. Inspect the returned process/guest before manually retrying.
- Shared host GPUs are deduplicated within an invocation, but clock changes are device-wide and affect untagged workloads sharing those GPUs too. Do not share controlled GPUs with workloads that need independent power policy.

### Ordering and repeated operations

In CPU + GPU mode, LXC off: request freeze, poll both `cgroup.freeze` and completed `frozen` in `cgroup.events`, requiring `populated 1` throughout, then lock clocks. LXC on: reset clocks before thaw, then verify these cgroup fields.

VM state combines `/status/current` process-running/PID data with the authoritative monitor query `pvesh create /nodes/N/qemu/ID/monitor --command 'info status' --output-format json`. `/status/current`'s `qmpstatus` is **not trusted**: Proxmox may fall back to process status when the monitor fails. Only JSON strings whose stripped value is exactly `VM status: running` or `VM status: paused` are accepted; `ERROR: ...` strings (even with exit zero), malformed responses, and other/suffixed states fail closed. This same check gates every QGA command and works in CPU-only mode without NVIDIA calls. The caller needs permission to query the monitor.

In CPU + GPU mode, VM off: set and check successful guest GPU commands **before** `qm suspend ID --todisk 0`, then verify monitor state `paused`. VM on: `qm resume ID`, verify monitor state `running`, then perform guest GPU discovery/reset. QGA cannot run while vCPUs are paused, so this brief resume-before-reset window is unavoidable. A GPU discovery/reset failure after resume leaves the VM running and reports failure; the marker is not advanced.

Repeated CPU + GPU VM off may reuse a saved successful GPU-command receipt **only for QGA GPUs unreachable while paused**, when guest config, QEMU PID, host boot ID and clock settings match and the monitor still reports paused. Reachable host GPU plans are freshly discovered and their clock commands reapplied on every call, even if a paused-VM receipt exists; another invocation or shared LXC may have reset the host GPU. Otherwise an already-paused VFIO VM cannot be freshly inventoried; thaw it first, or deliberately choose `--no-gpu` to operate CPUs alone. A receipt is historical command evidence, **not live verification of clock locks**. After every real GPU command the UUID is re-enumerated where reachable. Instantaneous GPU MHz are not incorrectly treated as proof that a persistent lock/reset setting was accepted.

## Failure and marker semantics

- All current targets/GPU paths are preflighted before mutation where reachable. Paused-VM discovery on thaw must be deferred until resume. Once execution begins, failures are collected and remaining targets are attempted; successful changes are not rolled back automatically.
- A shared bounded lock serializes all helper/wrapper mutations and installation. Do not delete its file.
- The marker changes only after successful GPU commands, completed CPU state checks when applicable, a final target/configuration recheck, and all fallible status/receipt writes, including terminal workload status. Creation is an atomic replacement; removal is idempotent. Marker content/absence is read back, without a subsequent status write that could turn a successful marker commit into a false error.
- Workload or pre-marker status-write failures do not advance the marker; it can therefore be stale after partial changes. Error-status persistence is best effort, and a second disk/write error does not hide the original error. If marker mutation or read-back fails, the controller attempts to restore the previous marker bytes/absence and verifies restoration. It reports either confirmed restoration or **unknown marker state**, never unconditionally claims preservation. No workload rollback is attempted. **Always handle the command's nonzero exit status.**
- The JSON sidecar reports `in_progress`, `ok`, or `error`, mode, targets, and errors for executions that reached the controller. `ok` certifies completed workload checks and is saved **before** marker mutation: it does not prove marker commit success. A marker failure triggers best-effort persistence of `error`, including the restoration outcome; a secondary status-write failure does not hide the marker error. The sidecar can still say `ok` if storage fails or execution is interrupted before that error record. Parsing/discovery/lock or storage failures may leave an older sidecar. Stderr/exit status remain authoritative.
- Power loss or SIGKILL can leave `in_progress`, or `ok` with the old marker if interrupted between the two commits; treat interrupted operations as unknown. The sidecar and marker are separate files, not an atomic transaction. Neither is a substitute for a live hardware/CPU status check.
- Pausing processes or VM CPUs does not suspend a physical GPU or cancel kernels already submitted. CUDA workloads may stall, time out, or crash while their CPU-side processes are paused or after resume. Downclocking is not synchronization and is not a proven remedy. Occasional workload failures are an accepted risk for the intended homelab use; neither CPU-only nor combined mode guarantees CUDA safety.
- Frozen LXCs can stall backup jobs until thawed. Coordinate heater schedules with backups and other guest management.
- GPU-only leaves CPU heat and CPU-side workload progress unchanged. Off is not power-off and not a safety-rated thermostat.

## Install or update by copying files

Pause the upstream Home Assistant caller and wait for any current heater command to finish before replacing files. Direct copying is not transactional: keep automation paused if a copy fails. Back up existing files yourself if you need rollback. Copying files does not run heater actions or reset existing GPU clock locks.

Clone on your workstation, then copy the runtime files to your Proxmox host (replace `sammy` if needed):

```bash
git clone https://github.com/Jefferderp/lxc-freeze-thaw.git
cd lxc-freeze-thaw
ssh root@sammy 'mkdir -p /root/sh'
scp -p lxc-freeze-thaw.py heater_gpu.py homeassistant-heater-control.sh \
  homeassistant-heater-on.sh homeassistant-heater-off.sh root@sammy:/root/sh/
```

`-p` preserves executable permissions. Keep `heater_gpu.py` beside `lxc-freeze-thaw.py`, including in CPU-only mode: it also contains the VM status helper. No tests, build tools, or installer are needed on the Proxmox host.

Optionally copy the shipped CPU-only defaults. **This overwrites any existing customized defaults:**

```bash
scp -p homeassistant-heater.example.json \
  root@sammy:/root/sh/homeassistant-heater-defaults.json
```

The JSON is optional: without it, built-in defaults select tag `heater` and CPU-only mode. When upgrading by direct copy, an old `homeassistant-heater.json` is not automatically migrated or loaded; deliberately copy its settings to `homeassistant-heater-defaults.json` if you want to retain them. Explicit `gpu_only: true` still opts into GPU-only mode, so check old settings before reuse.

`install.sh` is an optional backup/migration helper for users who prefer it, not a runtime dependency. From a local checkout on the Proxmox host, `bash ./install.sh /root/sh` backs up scripts and preserves/migrates configuration without running heater actions. It is unnecessary for the direct-copy workflow above.

Add the intended Proxmox tag, then inspect without changing workload state:

```bash
/root/sh/lxc-freeze-thaw.py list
/root/sh/lxc-freeze-thaw.py detect-gpus
/root/sh/homeassistant-heater-off.sh --dry-run
```

`list` only reads guest configurations. Explicit `detect-gpus` and GPU-enabled dry-runs can execute read-only NVIDIA-SMI inside running VMs and fail on paused guests. A default CPU-only dry-run skips all GPU discovery and reports mode `cpu-only`. They do not change clocks, CPU state, marker or status sidecar (the shared lock file can be created). Review the enumerated guests and UUIDs before a supervised off/on cycle. Confirm actual power reduction separately on your hardware, then restore the Home Assistant caller.

Legacy/manual recovery examples:

```bash
/root/sh/lxc-freeze-thaw.py thaw 125 -ng
/root/sh/lxc-freeze-thaw.py thaw 200 --type qemu --no-gpu
/root/sh/lxc-freeze-thaw.py check-thawed
```

Direct helper commands do not change the Home Assistant marker; only on/off wrappers do.

### Rollback

For direct-copy deployments, restore your own saved script/configuration copies with automation paused. Keep the Python entry point and `heater_gpu.py` from the same version. File rollback does not reverse guest or GPU state changes.

If you used the optional installer, it prints `Backup: /root/sh/heater-backup.XXXXXX`. Pause Home Assistant and restore the previous script files from that exact directory. For each backed-up name, copy the original back using `cp -a --remove-destination`; a `<name>.absent` file means the name did not previously exist and can be removed from `/root/sh`. Do not copy `.absent` marker files as runtime scripts. Do not remove the live lock, marker, or state file. Rollback only restores files; if the old scripts lack VM or GPU-only support, first return all affected workloads to the desired running/default-clock state with this release.

## Verification

Run `python3 -B -m unittest discover -v` and `shellcheck *.sh` in the repository checkout. Unit tests cover parsers and failure handling. Integration tests install the real files into a temporary directory and run actual shell/CLI subprocesses with synthetic Proxmox, QGA, NVIDIA, sysfs and cgroup fixtures, including CPU + GPU and GPU-only cycles. No test invokes live Proxmox or NVIDIA controls. Generated test reports and archives are not committed. The optional `build_release.py` stages a temporary candidate on the destination filesystem, verifies its extracted member list/count and SHA-256 hashes, then reruns unittest and ShellCheck and requires the same test count before atomically replacing the published archive. Failed validation leaves the previous archive and published verification sidecars unchanged; sidecars and archive are separate replacements, not a multi-file atomic transaction. The review regression suite is included in the release. The regression suite checks the packager's publication ordering statically; run `python3 -B build_release.py` only if you want an archive (requires ShellCheck and a Python version with `tarfile` extraction-filter support).

## License

MIT, as declared in the original repository.
