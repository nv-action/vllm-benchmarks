# L1 Global Checklist

Apply these project-specific constraints across domains. Cite the stable rule
ID and establish the impact in the changed path.

## Configuration

- `L1#no-new-env-vars` [Default: SHOULD-FIX]: User-facing switches must
  use typed additional config unless the value is required
  before config exists. For that bootstrap exception, check the justification,
  `VLLM_ASCEND_*` naming, registration in `vllm_ascend/envs.py` and
  documentation. Report switches that bypass additional config without need
  or lack the required registration, naming or documentation.
- `L1#no-raw-dict-config` [Default: SHOULD-FIX]: For a new user-facing
  additional config key, follow typed sub-config parsing in
  `vllm_ascend/ascend_config.py`, its consumer and the additional configuration
  table. Report keys that bypass typed parsing, lack documentation or
  unnecessarily tie the public name to one workload.

## NPU hot paths

- `L1#no-item-sync` [Default: MUST-FIX]: For an added scalar or list read
  from a device tensor, trace tensor residency, frequency, scheduling impact
  and available profiling. Account for existing synchronization and
  CPU-resident values. Report an avoidable or unjustified host wait introduced
  on a per-step NPU hot path, citing the actual synchronization point and its
  impact.
- `L1#no-cpu-transfer-hot-path` [Default: SHOULD-FIX]: For an added copy
  between host and device, verify source and destination residency, per-step
  frequency and whether the data can stay in place or on device. Report an
  avoidable transfer introduced in an active hot path.

## Shared state and architecture

- `L1#no-new-globals` [Default: SHOULD-FIX]: For added mutable process-wide
  state, trace who owns, mutates and resets it across requests or workers.
  Constants and immutable configuration are allowed. Report a new mutable
  global that lacks a necessary shared lifetime or isolation for its consumers.
- `L1#model-registry-pattern` [Default: MUST-FIX]: For an introduced or
  modified Ascend model adapter, trace registration through
  `vllm_ascend/models/__init__.py` and the inherited upstream model interface.
  Report an adapted model that cannot be selected or invoked through the
  supported registry and interface.
