# lxc-freeze-thaw

Pause and resume **Proxmox LXCs and QEMU VMs**, selected by an exact tag or an explicit guest ID, without shutting them down or discarding their in-memory state.

**CPU-only by default.** GPU discovery and NVIDIA clock changes require explicit opt-in. `--gpu` combines CPU pause/resume with GPU clock control; `--gpu-only` changes clocks without pausing or resuming guest CPUs. Throttling a GPU is not CUDA suspension or checkpointing.

## Install

Runtime requires only **`lxc-freeze-thaw.py`**. GPU discovery, clock control, and VM status verification are bundled in the script. There are no third-party Python dependencies, shell wrappers, or JSON configuration files. All settings are command-line options.

Requirements:

- Root on the local Proxmox node, Python 3.10+, cgroup v2, and Proxmox `pvesh`/`qm`.
- For optional GPU control: NVIDIA drivers and `nvidia-smi` where the GPU is controlled. VFIO-passthrough GPUs normally require QEMU Guest Agent and NVIDIA tools inside the VM.
- A writable directory for the shared lock and diagnostic/GPU receipt state; defaults to the script directory. Use the same `--state-dir` for every invocation controlling overlapping guests or GPUs.

Clone on your workstation and copy the script to your Proxmox host (replace `proxmox-host`):

```bash
git clone https://github.com/Jefferderp/lxc-freeze-thaw.git
cd lxc-freeze-thaw
ssh root@proxmox-host 'mkdir -p /root/sh'
scp -p lxc-freeze-thaw.py root@proxmox-host:/root/sh/
```

The old separate GPU helper is no longer needed. Before replacing the script, stop external callers and wait for active commands to finish. Direct copying is not transactional; keep callers stopped if a copy fails. Back up old files if rollback is needed. Copying or reverting files does not change guest state or reset GPU clocks.

## Quick start

Add the exact tag `heater` to the intended local guests in Proxmox, preserving their other tags. Use `--tag NAME` for a different tag.

```bash
# Inspect selection and the default CPU-only plan.
/root/sh/lxc-freeze-thaw.py list
/root/sh/lxc-freeze-thaw.py freeze --dry-run

# Freeze LXCs and pause QEMU VMs; GPUs remain untouched.
/root/sh/lxc-freeze-thaw.py freeze
/root/sh/lxc-freeze-thaw.py thaw

# Explicit GPU opt-in: pause + throttle, then resume + reset clocks.
/root/sh/lxc-freeze-thaw.py freeze --tag batch --gpu
/root/sh/lxc-freeze-thaw.py thaw --tag batch --gpu

# GPU clocks only; no cgroup freeze/thaw or VM pause/resume.
/root/sh/lxc-freeze-thaw.py freeze --gpu-only
/root/sh/lxc-freeze-thaw.py thaw --gpu-only

# Individual guest / manual recovery, bypassing tag selection.
/root/sh/lxc-freeze-thaw.py thaw 125
/root/sh/lxc-freeze-thaw.py thaw 200 --type qemu
```

Use the **same selection and mode for both directions**. GPU-only never resumes a guest paused by another mode. Before switching away from combined CPU/GPU control, run `thaw --gpu` successfully to restore both CPU execution and default clock behavior. CPU-only thaw deliberately leaves existing GPU clock locks unchanged.

## CLI reference

```text
lxc-freeze-thaw.py ACTION [GUEST_ID] [OPTIONS]
```

### Actions

| Action | Meaning |
|---|---|
| `freeze`, `f`, `off` | Pause selected guests and/or lock GPU clocks, according to mode |
| `thaw`, `t`, `unfreeze`, `u`, `on` | Resume selected guests and/or reset GPU clock locks |
| `list` | List matching local guests without GPU discovery |
| `detect-gpus` | Read-only GPU discovery; opt-in is implicit unless `--no-gpu` is given |
| `check-frozen` | Verify completed CPU pause/freeze for non-stopped targets |
| `check-thawed` | Verify completed CPU resume/thaw for non-stopped targets |

`check-frozen` and `check-thawed` always inspect CPU state, not GPU clock settings. `--dry-run` on a freeze/thaw action reads live state and lists targets, stopped skips, and GPU plans without changing guest state or writing diagnostic status. Read-only operations can create/acquire the lock file. A dry-run is not a completed transition or a guarantee that a later mutation will succeed.

### Selection and modes

| Option | Behavior |
|---|---|
| `--tag NAME` | Exact local Proxmox tag; default `heater` |
| `GUEST_ID` | Explicit numeric ID instead of tag selection |
| `--type lxc\|qemu` | Restrict an explicit ID to one guest type |
| No mode flag, or `--no-gpu` / `-ng` | CPU pause/resume only; no GPU discovery or direct GPU guest-agent calls |
| `--gpu` | CPU pause/resume **and** NVIDIA clock control |
| `--gpu-only` | NVIDIA clock control only; leave CPU state unchanged |
| `-g INDICES`, `--gpu-indices INDICES` | Explicit LXC only: comma-separated host NVIDIA-SMI indices or `auto`; also opts into GPU control |
| `--dry-run` | Inspect plans without guest or GPU mutation |

The three explicit mode flags are mutually exclusive. `--gpu` is a boolean switch, not a GPU index argument. `-g` cannot be combined with `--no-gpu`. Explicit guest IDs and explicit tags cannot be combined. Tag selection includes both guest types.

### Operational settings

| Option | Default | Purpose |
|---|---|---|
| `--memory-clock MHZ` | `405` | Memory clock lock during GPU freeze |
| `--graphics-clock MHZ` | `210` | Graphics clock lock during GPU freeze |
| `--timeout SECONDS` | `15` | Completed CPU transition polling deadline |
| `--command-timeout SECONDS` | `45` | Timeout for each external command |
| `--lock-timeout SECONDS` | `300` | Maximum wait for another invocation |
| `--vm-gpu-executable VMID=PATH` | `/usr/bin/nvidia-smi` in each VM | Repeatable per-VM guest executable override |
| `--node NAME` | Detected from `/etc/pve/local` | Local Proxmox node name, not a remote-node selector |
| `--pve-root PATH` | `/etc/pve` | Local Proxmox configuration root |
| `--cgroup-root PATH` | `/sys/fs/cgroup/lxc` | LXC cgroup root |
| `--state-dir PATH` | Beside the script | Existing writable shared lock/receipt directory |

Clock values must be positive integer MHz, **not assumed hardware minimums**. Unsupported clock commands fail; nothing silently falls back to CPU-only. Timeouts must be finite and positive. A status command can itself consume its command timeout; the CPU polling deadline is not a hard whole-operation deadline. No JSON defaults are loaded, even if an older configuration file remains beside the script.

Example Windows guest executable override (verify the actual path in your VM):

```bash
/root/sh/lxc-freeze-thaw.py freeze --gpu \
  --vm-gpu-executable '200=C:\Windows\System32\nvidia-smi.exe'
```

## Guest selection and CPU behavior

- Each call reads active configurations from node-local `/etc/pve/lxc` and `/etc/pve/qemu-server`. Snapshot and pending sections are ignored. Tag matching is exact, not substring-based. Templates are excluded; no targets is an error.
- Final selection and configuration fingerprints are rechecked before reporting success. **Thaw guests before removing their tag or migrating them.** Untagged guests are no longer selected; use an explicit ID for manual recovery.
- Confirmed **stopped guests are skipped**, for both tag and explicit-ID selection, in CPU-only, combined GPU, and GPU-only modes. The script never boots, shuts down, resets, migrates, or suspends a VM to disk. Proxmox-locked guests still cause preflight failure.
- A missing or empty LXC cgroup is **not** assumed stopped: the local Proxmox `status/current` API must explicitly confirm `stopped`, and any remaining cgroup must not contradict it. Stopped VMs are confirmed through the same API without querying an unavailable monitor. Failed commands, malformed/unknown statuses, contradictory state, and permission errors remain errors—not skips.
- Success JSON keeps every selected guest in `targets` and identifies excluded guests in `skipped`, with `kind`, `id`, `name`, and `reason: "stopped"`. Dry runs and `detect-gpus` also include each target's live `state`; `check-frozen`/`check-thawed` skip stopped targets explicitly rather than claiming they are paused/running.
- An entirely stopped selection succeeds as a **no-op**, including GPU-only mode; a selection matching no guests remains an error. No GPU discovery or clock commands are issued on behalf of skipped guests. A GPU shared with an active selected guest can still be affected by that guest's GPU operation.
- Before mutations, all targets are classified. Skipped guests are checked again before success; a detected start during the operation is an error. Active guests that stop mid-operation are errors, not silently converted into skips. External changes after a check remain possible; coordinate other controllers.
- LXC freeze/thaw checks both `cgroup.freeze` and completed `frozen` in `cgroup.events`, requiring `populated 1`. Requested freeze alone is not accepted as completion.
- QEMU pause uses `qm suspend ID --todisk 0`; resume uses `qm resume ID`. State is checked using process/PID data and the authoritative monitor response to `info status`. The potentially fallback-derived `qmpstatus` field alone is not trusted. Monitor errors, even with exit code zero, and unexpected states fail closed.
- Repeating the same completed CPU action is safe. Proxmox may use QEMU Guest Agent for time synchronization on resume if configured, even in CPU-only mode; the script does not issue GPU-related QGA calls in that mode.

## GPU discovery and control

Only NVIDIA physical GPU clock control is implemented. Non-NVIDIA devices are not throttled. No driver rebinding, VFIO unbinding, host PCI reset, or reboot is attempted.

### LXCs

Discovery supports `devN`, `mpN`, and legacy `lxc.mount.entry` binds, including options, `path=`, `volume=`, aliases/symlinks and device-directory binds. Repeated `lxc.*` assignments accept both `:` and `=`. NVIDIA device minors are mapped to UUIDs rather than assumed to equal NVIDIA-SMI indices.

Directory inspection is limited to `/dev` directories and symlink equivalents, explicit `devN` assignments, or binds targeting the guest's `/dev` tree. Ordinary data directories are not scanned. Custom GPU bundles outside `/dev` need explicit device entries or a device-targeted bind such as `volume=/srv/gpu-bundle,mp=/dev/gpus`. Inspection is direct-only and bounded to 4,096 entries; deeply nested aliases are unsupported. Individual device entries are preferred.

### QEMU VMs

Discovery supports `hostpciN`, multi-function PCI slots, semicolon device lists, and node-specific Proxmox PCI mappings. Host sysfs vendor/class identifies NVIDIA display/3D devices separately from their audio functions. Mediated/vGPU assignments are rejected.

Host-visible GPUs are controlled by UUID on the host. VFIO-owned GPUs generally cannot be controlled by host `nvidia-smi`; the script uses `qm guest exec` through QEMU Guest Agent inside the VM. QGA must be enabled, installed, running, and permitted to execute commands. The guest needs working NVIDIA tools and permission to set clocks. Guest and host PCI addresses are not assumed equal; the guest physical-GPU count must match configured NVIDIA assignments.

GPU-only mode skips confirmed-stopped LXCs and VMs and rejects paused VMs instead of temporarily resuming them. For LXCs, it can operate host-visible GPUs of running or frozen containers, reading CPU state without changing it. If any non-stopped guests remain but none have supported NVIDIA GPUs, GPU-only fails; an all-stopped selection is a successful no-op.

### Ordering and verification

In combined mode:

- **LXC freeze:** complete CPU freeze, then lock GPU clocks.
- **LXC thaw:** reset clocks, then thaw and verify CPU state.
- **VM freeze:** complete GPU commands while QGA is reachable, then pause and verify the VM.
- **VM thaw:** resume and verify the VM, then discover GPUs and reset clocks. A later GPU failure leaves the VM resumed and returns an error.

Host and guest mutations use NVIDIA-SMI `--error-on-warning`. Exit-zero warnings cannot silently count as success. Guest execution must report completion and exit code zero; a PID without completion is an unknown outcome, not success. Timed-out GPU mutations are not automatically retried. Inspect the guest/process before retrying manually.

GPUs shared between targets are deduplicated within an invocation. Clock changes are device-wide and affect unselected workloads using the same GPU. After commands, UUIDs are re-enumerated where reachable; instantaneous MHz are not treated as proof of persistent clock locks.

A repeated combined freeze of a paused VM may reuse a successful command receipt **only for guest-controlled GPUs unreachable while paused**, and only when configuration, QEMU PID, host boot ID, and clock settings match. Reachable host GPUs are rediscovered and re-throttled. Without a valid receipt, an already-paused VFIO VM may need a thaw first, or deliberate CPU-only control. Receipts are historical command evidence, not live clock verification.

## Errors, runtime state, and limitations

- Exit code `0` means the requested operation completed; `1` means an operational/validation failure; `2` means a command-line parsing error. Success output is JSON; errors go to stderr.
- Reachable targets are preflighted before mutation. Paused-VM GPU discovery during thaw must wait for resume. After execution starts, failures are collected while remaining targets are attempted. **Partial changes are not rolled back.** Handle nonzero status and inspect/retry deliberately.
- `lxc-freeze-thaw.lock` serializes invocations sharing the state directory. Never delete an active lock file. Separate state directories or old script versions do not share that lock; avoid simultaneous controllers.
- `lxc-freeze-thaw-state.json` is generated diagnostic state and paused-VM GPU receipts, **not configuration**. It records `in_progress`, `ok`, or `error`, mode, targets, stopped skips, and errors. Old GPU receipts for stopped guests are discarded. State persistence failures return an error; secondary error-write failures do not hide the original failure. Parsing/discovery/lock failures may leave an older record. Power loss or SIGKILL may leave incomplete state. Always treat exit status and live guest checks as authoritative, not an old state file.
- Coordinate with Proxmox HA, backups, migration, and other controllers; the script does not bypass locks or coordinate with external managers. Frozen LXCs can stall backups.
- Pausing CPU processes or vCPUs **does not suspend a physical GPU or cancel submitted kernels**. CUDA jobs may stall, time out, or crash during a pause or after resume. Downclocking is not synchronization and is not a proven remedy. Neither CPU-only nor combined mode guarantees CUDA safety.
- GPU-only leaves CPU execution and CPU heat unchanged. Pause is not power-off. Hardware compatibility and power reduction require testing on your equipment.

## License

MIT, as declared in the original repository.
