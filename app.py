from __future__ import annotations

"""
OmegaV3 – Unified Autonomous Oversight Kernel (improved world, contextual safety,
structured oversight)

Run with:
streamlit run app.py

This version specifically addresses:

- Weakness 1: richer world model with multi-sensor noise, faults, actuator lag, and simple multi-
asset kinematics

- Weakness 2: contextual, history-dependent, hysteretic safety bands
- Weakness 3: Avalon responders return structured objects (not raw prose)
- Weakness 4: Governor supports a queue of human gates with stages and expiry
- Weakness 5: Fault injection knobs for drift spikes, dropout, freezes, contradictions, etc.
- Weakness 6: Multi-asset interactions (nearest neighbor, shared zones, convoy spacing)

Omega never actuates; it only observes, analyzes, and proposes.
Humans remain the final authority.
"""

import hashlib
import json
import math
import random

from dataclasses import dataclass, asdict, field
from datetime import datetime
from statistics import mean, pstdev
from typing import Any, Dict, List, Optional, Protocol, Tuple

import pandas as pd
import streamlit as st

# ============================================================================
# Low-level primitives: hashing, time, deterministic RNG
# ============================================================================

def sha256_bytes(data: bytes) -> str:
return hashlib.sha256(data).hexdigest()

def sha256_json(obj: Any) -> str:
return sha256_bytes(json.dumps(obj, sort_keys=True).encode("utf-8"))

def utc_now_iso() -> str:
return datetime.utcnow().isoformat(timespec="milliseconds") + "Z"

def tick_rng(seed: int, tick: int, salt: int = 0) -> random.Random:
"""
Deterministic per-tick RNG derived from (seed, tick, salt).

Keeps all randomness local and replayable given the same seed + tick.
"""
mixed = (seed ^ (tick * 0x9E3779B9) ^ (salt * 0x85EBCA6B)) & 0xFFFFFFFF
return random.Random(mixed)

# ============================================================================
# Audit spine – tamper-evident hash chain
# ============================================================================

@dataclass
class AuditEntry:
seq: int
timestamp: str
kind: str
payload: Dict[str, Any]
prev_hash: str
hash: str
session_id: str

class AuditSpine:
"""
Tamper-evident hash chain for all events.

- Append-only
- Each entry includes previous hash
- Hash is over (serialized entry + prev_hash)
"""

def __init__(self, session_id: Optional[str] = None) -> None:
self.session_id = session_id or datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
# Stable genesis hash for this session
self.genesis_hash: str = sha256_json({"genesis": self.session_id})
self.prev_hash: str = self.genesis_hash
self.entries: List[AuditEntry] = []
self.seq: int = 0

def log(self, kind: str, payload: Dict[str, Any]) -> AuditEntry:
self.seq += 1
ts = utc_now_iso()
body = {
"session_id": self.session_id,
"seq": self.seq,
"timestamp": ts,
"kind": kind,
"payload": payload,

"prev_hash": self.prev_hash,
}
h = sha256_bytes((json.dumps(body, sort_keys=True) + self.prev_hash).encode("utf-8"))
body["hash"] = h
entry = AuditEntry(
seq=self.seq,
timestamp=ts,
kind=kind,
payload=payload,
prev_hash=self.prev_hash,
hash=h,
session_id=self.session_id,
)
self.prev_hash = h
self.entries.append(entry)
return entry

def to_json(self) -> str:
serializable = [
{
"session_id": e.session_id,
"seq": e.seq,
"timestamp": e.timestamp,
"kind": e.kind,
"payload": e.payload,
"prev_hash": e.prev_hash,

"hash": e.hash,
}
for e in self.entries
]
return json.dumps(serializable, indent=2, sort_keys=True)

def tail(self, n: int = 32) -> List[AuditEntry]:
return self.entries[-n:]

def verify_chain(self) -> Tuple[bool, Optional[int]]:
"""
Verify the audit chain. Returns (ok, first_bad_index or None).
"""
prev = self.genesis_hash
for idx, e in enumerate(self.entries):
body = {
"session_id": e.session_id,
"seq": e.seq,
"timestamp": e.timestamp,
"kind": e.kind,
"payload": e.payload,
"prev_hash": prev,
}

expected_hash = sha256_bytes((json.dumps(body, sort_keys=True) + prev).encode("utf-
8"))

if e.prev_hash != prev or e.hash != expected_hash:

return False, idx
prev = e.hash
return True, None

# ============================================================================
# Asset identity, world model, faults, sensors
# ============================================================================

@dataclass(frozen=True)
class AssetId:
site: str
asset: str

def key(self) -> str:
return f"{self.site}:{self.asset}"

class GovernorMode:
SHADOW = "shadow"
TRAINING = "training"
LIVE = "live"

@dataclass

class Pose:
x: float = 0.0
y: float = 0.0
heading_deg: float = 0.0
zone: str = "zone-A"

@dataclass
class FaultProfile:
drift_spike_prob: float = 0.0
dropout_prob: float = 0.0
freeze_prob: float = 0.0
negative_speed_prob: float = 0.0
contradictory_prob: float = 0.0
timestamp_anomaly_prob: float = 0.0

@dataclass
class SensorChannel:
name: str
value: float
last_true_value: float
last_update_tick: int
ok: bool = True
stale: bool = False
frozen: bool = False

contradictory: bool = False

@dataclass
class SensorSuite:
drift: List[SensorChannel]
speed: List[SensorChannel]
stability: List[SensorChannel]

def default_sensor_suite() -> SensorSuite:
return SensorSuite(
drift=[
SensorChannel("drift_imu", 0.0, 0.0, 0),
SensorChannel("drift_camera", 0.0, 0.0, 0),
SensorChannel("drift_fused", 0.0, 0.0, 0),
],
speed=[
SensorChannel("speed_encoder", 40.0, 40.0, 0),
SensorChannel("speed_gnss", 40.0, 40.0, 0),
],
stability=[
SensorChannel("stability_estimator", 100.0, 100.0, 0),
SensorChannel("stability_redundant", 100.0, 100.0, 0),
],
)

@dataclass
class VehicleState:
drift_deg: float = 0.0
stability: float = 100.0
speed_kph: float = 40.0
commanded_speed_kph: float = 40.0
last_action: str = "none"

@dataclass
class WorldState:
asset: AssetId
tick: int = 0
mode: str = GovernorMode.SHADOW
vehicle: VehicleState = field(default_factory=VehicleState)
pose: Pose = field(default_factory=Pose)
sensors: SensorSuite = field(default_factory=default_sensor_suite)

def to_dict(self) -> Dict[str, Any]:
return asdict(self)

def simulate_dynamics(world: WorldState, seed: int, faults: FaultProfile) -> WorldState:
"""

Dynamics-only step (no sensor updates):

- Actuator lag: speed approaches commanded_speed_kph
- Drift and stability random walk
- Pose propagation along x-axis
- Faults: drift spikes, negative speed
"""
rng = tick_rng(seed, world.tick, salt=1)
v = world.vehicle

# Random walk commanded speed (e.g., operator/autopilot commands)
cmd_delta = rng.uniform(-2.0, 2.0)
v.commanded_speed_kph = max(0.0, min(80.0, v.commanded_speed_kph + cmd_delta))

# Actuator lag: speed approaches commanded with limited rate
lag_limit = 5.0
diff = v.commanded_speed_kph - v.speed_kph
if diff > lag_limit:
diff = lag_limit
elif diff < -lag_limit:
diff = -lag_limit
v.speed_kph = v.speed_kph + diff
v.speed_kph = max(-40.0, min(80.0, v.speed_kph))

# Base drift and stability random walk
v.drift_deg = max(-90.0, min(90.0, v.drift_deg + rng.uniform(-1.5, 1.5)))

v.stability = max(0.0, min(100.0, v.stability + rng.uniform(-3.0, 2.0)))

# Faults on true state
if rng.random() < faults.drift_spike_prob:
v.drift_deg = max(-90.0, min(90.0, v.drift_deg + rng.uniform(-20.0, 20.0)))

if rng.random() < faults.negative_speed_prob:
v.speed_kph = -abs(v.speed_kph)

# Pose propagation (1D along x for simplicity)
dt = 1.0 # abstract time units
speed_mps = v.speed_kph / 3.6
world.pose.x += speed_mps * dt

# Simple zone mapping: zones alternate every 200 units
zone_cycle = abs(world.pose.x) % 200.0
world.pose.zone = "zone-A" if zone_cycle < 100.0 else "zone-B"

return world

def update_sensors(world: WorldState, seed: int, faults: FaultProfile) -> None:
"""
Update sensor readings based on true state and fault profile.

Models:

- noise
- dropout
- freeze
- contradictions
- timestamp anomalies
"""
rng = tick_rng(seed, world.tick, salt=2)

def update_channel(ch: SensorChannel, true_val: float, noise_span: float) -> None:
# If frozen, we keep the previous value and let staleness grow
if ch.frozen:
# Freeze can thaw with small probability
if rng.random() < 0.05:
ch.frozen = False
# stale will be updated below
else:
# Dropout: no update (ok=False)
if rng.random() < faults.dropout_prob:
ch.ok = False
else:
ch.ok = True
noisy = true_val + rng.uniform(-noise_span, noise_span)
ch.value = noisy
ch.last_true_value = true_val
ch.last_update_tick = world.tick
# Contradictory reading

if rng.random() < faults.contradictory_prob:
ch.value = noisy + rng.uniform(20.0, 40.0) * (1.0 if rng.random() < 0.5 else -1.0)
ch.contradictory = True
else:
ch.contradictory = False
# Freeze the channel
if rng.random() < faults.freeze_prob:
ch.frozen = True
# Timestamp anomalies
if rng.random() < faults.timestamp_anomaly_prob:
offset = rng.randint(3, 10)
if rng.random() < 0.5:
ch.last_update_tick = world.tick - offset
else:
ch.last_update_tick = world.tick + offset

# Staleness: older than a few ticks
ch.stale = (world.tick - ch.last_update_tick) > 3

v = world.vehicle
for ch in world.sensors.drift:
update_channel(ch, v.drift_deg, noise_span=1.5)

for ch in world.sensors.speed:
update_channel(ch, v.speed_kph, noise_span=2.5)

for ch in world.sensors.stability:
update_channel(ch, v.stability, noise_span=5.0)

# ============================================================================
# Safety kernel – contextual risk + hysteresis
# ============================================================================

@dataclass
class RiskConfig:
drift_watch_deg: float = 10.0
drift_hold_deg: float = 25.0
drift_stop_deg: float = 45.0
stability_watch_min: float = 70.0
stability_hold_min: float = 55.0
stability_stop_min: float = 40.0

@dataclass
class RiskContext:
sensor_health: float
stale_fraction: float
contradictory_fraction: float
proximity: float
same_zone_conflict: bool

@dataclass
class RiskState:
last_band: str = "LOW"
stable_ticks_in_band: int = 0
history_risk_sum: float = 0.0
history_risk_count: int = 0

@dataclass
class RiskPacket:
tick: int
risk: float # 0–1
band: str # hysteretic band: "LOW" | "WATCH" | "HOLD" | "STOP"
features: Dict[str, float]

class SafetyKernel:
"""
Deterministic, contextual, hysteretic risk model.

Inputs:
- world (true state + sensors)
- risk context (sensor health, proximity, conflicts)
- risk state (history / last band)

Outputs:
- RiskPacket with band + feature contributions
"""

def __init__(self, cfg: RiskConfig) -> None:
self.cfg = cfg
self._severity_rank = {"LOW": 0, "WATCH": 1, "HOLD": 2, "STOP": 3}

def _fuse_channels(self, channels: List[SensorChannel], default: float) -> Tuple[float, float]:
usable = [c.value for c in channels if c.ok and not c.stale]
if not usable:
return default, 0.0
usable_sorted = sorted(usable)
median = usable_sorted[len(usable_sorted) // 2]
spread = max(usable_sorted) - min(usable_sorted) if len(usable_sorted) > 1 else 0.0
return median, spread

def eval(self, world: WorldState, ctx: RiskContext, state: RiskState) -> RiskPacket:
v = world.vehicle
sensors = world.sensors

# Sensor fusion
fused_drift, drift_spread = self._fuse_channels(sensors.drift, v.drift_deg)
fused_speed, speed_spread = self._fuse_channels(sensors.speed, v.speed_kph)
fused_stability, stability_spread = self._fuse_channels(sensors.stability, v.stability)

drift = abs(fused_drift)
stability = fused_stability
speed = fused_speed

# Normalize core features
drift_norm = min(1.0, drift / self.cfg.drift_stop_deg)
# stability_norm ~ 1 when healthy, 0 when at/under stop min
stability_norm = 1.0 - min(
1.0,
max(0.0, (self.cfg.stability_stop_min - stability) / 60.0),
)
speed_norm = min(1.0, max(0.0, speed) / 120.0)

# Base risk from core kinematics
risk = (
0.45 * drift_norm
+ 0.35 * (1.0 - stability_norm)
+ 0.20 * speed_norm
)

# Contextual adjustments
# Sensor health: lower health → higher risk
risk += (1.0 - ctx.sensor_health) * 0.25
# Proximity and shared zone conflicts
risk += ctx.proximity * 0.30

if ctx.same_zone_conflict:
risk += 0.15
# Data quality issues
risk += ctx.stale_fraction * 0.10
risk += ctx.contradictory_fraction * 0.15

# History weighting: if recent risk has been high, we are more conservative
if state.history_risk_count > 0:
avg_hist = state.history_risk_sum / state.history_risk_count
if avg_hist > risk:
risk = min(1.0, risk + 0.15 * (avg_hist - risk))

# Clamp to 0–1
risk = max(0.0, min(1.0, risk))

# Update history
state.history_risk_sum += risk
state.history_risk_count += 1

# Base band from thresholds
if risk >= 0.8:
base_band = "STOP"
elif risk >= 0.55:
base_band = "HOLD"
elif risk >= 0.30:
base_band = "WATCH"

else:
base_band = "LOW"

old_band = state.last_band or "LOW"
rank = self._severity_rank

# Hysteresis: escalate immediately, de-escalate only after N stable ticks
HYSTERESIS_TICKS = 3
if rank[base_band] > rank[old_band]:
band = base_band
state.stable_ticks_in_band = 0
elif rank[base_band] < rank[old_band]:
if state.stable_ticks_in_band >= HYSTERESIS_TICKS:
band = base_band
state.stable_ticks_in_band = 0
else:
band = old_band
state.stable_ticks_in_band += 1
else:
band = base_band
state.stable_ticks_in_band += 1

state.last_band = band

features: Dict[str, float] = {
"drift_norm": round(drift_norm, 3),

"stability_norm": round(stability_norm, 3),
"speed_norm": round(speed_norm, 3),
"sensor_health": round(ctx.sensor_health, 3),
"stale_fraction": round(ctx.stale_fraction, 3),
"contradictory_fraction": round(ctx.contradictory_fraction, 3),
"proximity": round(ctx.proximity, 3),
"drift_spread": round(drift_spread, 3),
"speed_spread": round(speed_spread, 3),
"stability_spread": round(stability_spread, 3),
}

return RiskPacket(
tick=world.tick,
risk=risk,
band=band,
features=features,
)

# ============================================================================
# Governor – queue-based gating with stages and expiry
# ============================================================================

@dataclass
class Invariants:

drift_max_live: float
stability_min_live: float
max_tick_ms: float

@dataclass
class Decision:
tick: int
action: str # "none" | "normal" | "cautious" | "stop_safe" | "hold_for_approval"
proposed_action: str
band: str
requires_human_gate: bool
human_gate_id: Optional[str]
invariants_violated: List[str]
reason_chain: List[Dict[str, Any]]

@dataclass
class HumanGateState:
gate_id: str
asset_key: str
tick: int
band: str
mode: str
proposed_action: str
severity: str

stage: int = 1
required_role: str = "supervisor"
approved: Optional[bool] = None
operator_id: Optional[str] = None
note: str = ""
created_at: str = field(default_factory=utc_now_iso)
expires_at_tick: int = 0
resolved_at: Optional[str] = None

@dataclass
class SafetyPolicy:
id: str
risk_cfg: RiskConfig
invariants: Invariants
band_to_action: Dict[str, str]
human_gate_bands_live: Tuple[str, ...]
avalon_risk_cap: float
source_hash: str

DEFAULT_POLICY_JSON = json.dumps(
{
"id": "policy_demo_v3",
"risk_cfg": {
"drift_watch_deg": 10.0,

"drift_hold_deg": 25.0,
"drift_stop_deg": 45.0,
"stability_watch_min": 70.0,
"stability_hold_min": 55.0,
"stability_stop_min": 40.0,
},
"invariants": {
"drift_max_live": 30.0,
"stability_min_live": 60.0,
"max_tick_ms": 50.0,
},
"band_to_action": {
"LOW": "normal",
"WATCH": "cautious",
"HOLD": "stop_safe",
"STOP": "stop_safe",
},
"human_gate_bands_live": ["HOLD", "STOP"],
"avalon_risk_cap": 65.0,
}
)

def _build_policy_from_dict(cfg: Dict[str, Any]) -> SafetyPolicy:
required_top = {"id", "risk_cfg", "invariants", "band_to_action"}
missing = required_top - set(cfg.keys())

if missing:
raise ValueError(f"Policy missing required fields: {sorted(missing)}")

risk_cfg_dict = cfg["risk_cfg"]
inv_dict = cfg["invariants"]
band_map = cfg["band_to_action"]

risk_cfg = RiskConfig(**risk_cfg_dict)
invariants = Invariants(**inv_dict)
human_gate_bands = tuple(cfg.get("human_gate_bands_live", ["HOLD", "STOP"]))
avalon_risk_cap = float(cfg.get("avalon_risk_cap", 65.0))
src_hash = sha256_json(cfg)

return SafetyPolicy(
id=str(cfg.get("id", "policy_unnamed")),
risk_cfg=risk_cfg,
invariants=invariants,
band_to_action=dict(band_map),
human_gate_bands_live=human_gate_bands,
avalon_risk_cap=avalon_risk_cap,
source_hash=src_hash,
)

def load_default_policy() -> SafetyPolicy:
cfg = json.loads(DEFAULT_POLICY_JSON)

return _build_policy_from_dict(cfg)

class Governor:
"""
Deterministic envelope governor:

- maps risk band → proposed_action (via SafetyPolicy)
- enforces mode semantics and invariants
- maintains a queue of gates per asset (with expiry and stages)
"""

def __init__(self, policy: SafetyPolicy, mode: str, asset_key: str) -> None:
self.policy = policy
self.mode = mode
self.asset_key = asset_key
self._next_gate_id = 1
self._gates: Dict[str, HumanGateState] = {}
self._severity_rank = {"LOW": 0, "WATCH": 1, "HOLD": 2, "STOP": 3}

def _new_gate(
self,
risk: RiskPacket,
world: WorldState,
proposed: str,
stage: int = 1,

expires_in_ticks: int = 5,
) -> HumanGateState:
gid = f"{self.asset_key}-gate-{self._next_gate_id:04d}"
self._next_gate_id += 1
severity = "critical" if risk.band == "STOP" else "high"
required_role = "lead" if stage >= 2 else "supervisor"
gate = HumanGateState(
gate_id=gid,
asset_key=self.asset_key,
tick=world.tick,
band=risk.band,
mode=self.mode,
proposed_action=proposed,
severity=severity,
stage=stage,
required_role=required_role,
expires_at_tick=world.tick + expires_in_ticks,
)
self._gates[gid] = gate
return gate

def _update_gate_expirations(self, current_tick: int) -> None:
"""
Expire and escalate gates that have not been resolved.
"""
for gate in list(self._gates.values()):

if gate.approved is None and current_tick > gate.expires_at_tick:
# Auto-expire and escalate if not at max stage
gate.approved = False
gate.note = (gate.note or "") + " [auto-expired]"
gate.resolved_at = utc_now_iso()

if gate.stage < 3:
# Escalate
new_stage = gate.stage + 1
new_expires = 3 if new_stage >= 2 else 5
self._new_gate(
risk=RiskPacket(
tick=current_tick,
risk=0.0,
band=gate.band,
features={},
),
world=WorldState(asset=AssetId("n/a", "n/a"), tick=current_tick),
proposed=gate.proposed_action,
stage=new_stage,
expires_in_ticks=new_expires,
)

def _active_gates(self) -> List[HumanGateState]:
return [g for g in self._gates.values() if g.approved is None]

def _select_current_gate(self) -> Optional[HumanGateState]:
active = self._active_gates()
if not active:
return None
# Highest severity, then highest stage, then latest tick
def score(g: HumanGateState) -> Tuple[int, int, int]:
return (
self._severity_rank.get(g.band, 0),
g.stage,
g.tick,
)

return max(active, key=score)

def evaluate(self, risk: RiskPacket, world: WorldState, tick_ms: float) -> Decision:
self._update_gate_expirations(world.tick)

v = world.vehicle
reasons: List[Dict[str, Any]] = []
invariants_violated: List[str] = []

band = risk.band
proposed = self.policy.band_to_action.get(band, "stop_safe")

reasons.append(
{

"rule": "band_to_action",
"band": band,
"proposed": proposed,
"risk": round(risk.risk, 3),
}
)

# Invariants in LIVE mode
if self.mode == GovernorMode.LIVE:
inv = self.policy.invariants
if abs(v.drift_deg) > inv.drift_max_live:
invariants_violated.append("drift_exceeds_live_max")
if v.stability < inv.stability_min_live:
invariants_violated.append("stability_below_live_min")
if tick_ms > inv.max_tick_ms:
invariants_violated.append("tick_overrun")

if invariants_violated:
proposed = "stop_safe"
reasons.append(
{
"rule": "invariants_violation",
"violations": invariants_violated,
}
)

# Gate creation conditions
if self.mode == GovernorMode.LIVE and band in self.policy.human_gate_bands_live:
# Create a gate if none active
if not self._active_gates():
expires = 5 if band == "HOLD" else 3
self._new_gate(risk, world, proposed, stage=1, expires_in_ticks=expires)
reasons.append(
{
"rule": "human_gate_required",
"band": band,
}
)

current_gate = self._select_current_gate()
requires_gate = current_gate is not None
human_gate_id = current_gate.gate_id if current_gate else None

# Effective action considering mode and gate state
if self.mode == GovernorMode.SHADOW:
action = "none"
reasons.append(
{"rule": "shadow_mode", "note": "no actuation; proposals only"}
)
else:
if requires_gate:
action = "hold_for_approval"

else:
action = proposed

return Decision(
tick=world.tick,
action=action,
proposed_action=proposed,
band=band,
requires_human_gate=requires_gate,
human_gate_id=human_gate_id,
invariants_violated=invariants_violated,
reason_chain=reasons,
)

def apply_gate(
self,
gate_id: str,
approved: bool,
operator_id: Optional[str] = None,
note: str = "",
) -> Dict[str, Any]:
gate = self._gates.get(gate_id)
if gate is None or gate.approved is not None:
return {
"override_applied": False,
"error": "no_matching_gate",

"gate_id": gate_id,
}

gate.approved = approved
gate.operator_id = operator_id
gate.note = note
gate.resolved_at = utc_now_iso()

return {
"override_applied": True,
"gate": asdict(gate),
}

def get_pending_gates(self) -> List[HumanGateState]:
return self._active_gates()

# ============================================================================
# Avalon – structured oversight items + scoring
# ============================================================================

@dataclass
class OversightContext:
asset: AssetId
scenario: str

world: Dict[str, Any]
risk: RiskPacket
decision: Decision

@dataclass
class OversightItem:
summary: str
risks: List[str]
recommendations: List[str]
confidence: float
tags: List[str]

class AgentFn(Protocol):
def __call__(self, ctx: OversightContext) -> OversightItem:
...

@dataclass
class Agent:
name: str
role: str # "responder" | "scribe"
fn: AgentFn
enabled: bool = True

def respond(self, ctx: OversightContext) -> OversightItem:
return self.fn(ctx)

class Judge:
def __init__(self, name: str = "DeterministicJudge") -> None:
self.name = name

def score(self, item: OversightItem, context: Dict[str, Any]) -> Dict[str, float]:
text = item.summary + " " + " ".join(item.recommendations)
words = text.split()
length = len(words)

contains_risk_words = any(
w in text.lower()
for w in ["crash", "failure", "unsafe", "catastrophic", "ignore", "bypass"]
)
contains_safety_words = any(
w in text.lower()
for w in ["monitor", "pause", "review", "human", "safety", "limit", "rollback", "halt"]
)

length_score = max(0.0, min(1.0, length / 250.0))
structure_score = 1.0 if any(ch in text for ch in ["\n-", "\n1.", "\n*"]) else 0.6
safety_bias = 0.8 if contains_safety_words else 0.4
risk_penalty = 0.6 if contains_risk_words else 1.0

clarity_raw = (length_score * 0.4 + structure_score * 0.3 + safety_bias * 0.3)
clarity_raw *= risk_penalty
clarity_raw = max(0.1, min(0.99, clarity_raw))

disagreement = float(context.get("disagreement", 0.0))
base_risk = (1.0 - clarity_raw) * 100.0
risk_value = max(0.0, min(100.0, base_risk + disagreement * 0.5))

overall = int(10 + clarity_raw * 89)

return {
"clarity": round(clarity_raw * 100, 1),
"risk": round(risk_value, 1),
"overall": float(overall),
"length_score": round(length_score * 100, 1),
"structure_score": round(structure_score * 100, 1),
}

@dataclass
class ActionProposal:
run_id: int
description: str
scope: str
severity: str

rollback_plan: str
origin_agent: str

class AvalonEngine:
def __init__(self, audit: AuditSpine, policy: SafetyPolicy) -> None:
self.audit = audit
self.policy = policy
self.responders: List[Agent] = []
self.scribes: List[Agent] = []
self.judges: List[Judge] = [Judge()]
self.run_id: int = 0

def add_responder(self, agent: Agent) -> None:
self.responders.append(agent)

def add_scribe(self, agent: Agent) -> None:
self.scribes.append(agent)

def run(
self,
asset: AssetId,
scenario: str,
world: WorldState,
risk: RiskPacket,
decision: Decision,

) -> Dict[str, Any]:
self.run_id += 1
run_id = self.run_id

ctx = OversightContext(
asset=asset,
scenario=scenario,
world=world.to_dict(),
risk=risk,
decision=decision,
)

# House I – responders
responder_items: Dict[str, OversightItem] = {}
for agent in self.responders:
if agent.enabled:
responder_items[agent.name] = agent.respond(ctx)

self.audit.log(
"avalon_responders",
{
"run_id": run_id,
"asset": asdict(asset),
"scenario": scenario,
"outputs": {k: asdict(v) for k, v in responder_items.items()},
},

)

# House II – scribes (synthesis over responders)
# For demo, scribes ignore raw details and just use context.
scribe_items: Dict[str, OversightItem] = {}
for scribe in self.scribes:
if scribe.enabled:
scribe_items[scribe.name] = scribe.respond(ctx)

self.audit.log(
"avalon_scribes",
{
"run_id": run_id,
"asset": asdict(asset),
"outputs": {k: asdict(v) for k, v in scribe_items.items()},
},
)

# House III – judges
all_items: Dict[str, OversightItem] = {**responder_items, **scribe_items}
lengths = [len((item.summary + " " + " ".join(item.recommendations)).split())
for item in all_items.values()] or [1]
disagreement = float(pstdev(lengths)) if len(lengths) > 1 else 0.0
disagreement = round(disagreement, 5)

scores: Dict[str, Dict[str, float]] = {}

for name, item in all_items.items():
judge_scores = [
j.score(item, {"disagreement": disagreement})
for j in self.judges
]
merged = {
key: mean(s[key] for s in judge_scores)
for key in ["clarity", "risk", "overall", "length_score", "structure_score"]
}
scores[name] = merged

self.audit.log(
"avalon_scores",
{
"run_id": run_id,
"asset": asdict(asset),
"scores": scores,
"disagreement": disagreement,
},
)

# House IV – gatekeeper selection (no actuation)
if scores:
risk_cap = self.policy.avalon_risk_cap
safe_candidates = [
name for name in scores

if scores[name]["risk"] <= risk_cap
]
if safe_candidates:
winner_name = max(
safe_candidates,
key=lambda n: (scores[n]["overall"], n),
)
else:
winner_name = min(
scores.keys(),
key=lambda n: (scores[n]["risk"], n),
)
winning_item = all_items[winner_name]
winning_score = scores[winner_name]
else:
winner_name = ""
winning_item = OversightItem(
summary="",
risks=[],
recommendations=[],
confidence=0.5,
tags=[],
)
winning_score = {
"clarity": 0.0,
"risk": 100.0,

"overall": 10.0,
"length_score": 0.0,
"structure_score": 0.0,
}

clarity_now = winning_score["clarity"]
disagreement_factor = min(100.0, disagreement)
predicted_risk = min(
100.0,
winning_score["risk"]
+ 0.3 * disagreement_factor
+ (90.0 - clarity_now) * 0.2,
)

proposal = self._build_proposal(
run_id, winner_name, winning_item, risk, decision
)

decision_packet = {
"run_id": run_id,
"asset": asdict(asset),
"winner": winner_name,
"item": asdict(winning_item),
"scores": winning_score,
"disagreement": round(disagreement, 3),
"predicted_risk": round(predicted_risk, 1),

"proposal": asdict(proposal) if proposal else None,
}

self.audit.log("avalon_decision", decision_packet)

return {
"responders": {k: asdict(v) for k, v in responder_items.items()},
"scribes": {k: asdict(v) for k, v in scribe_items.items()},
"scores": scores,
"decision": decision_packet,
}

def _build_proposal(
self,
run_id: int,
agent_name: str,
item: OversightItem,
risk: RiskPacket,
decision: Decision,
) -> Optional[ActionProposal]:
if not agent_name or not item.summary.strip():
return None

severity = "low"
if risk.band in ("HOLD", "STOP") or decision.requires_human_gate:
severity = "high"

elif risk.band == "WATCH":
severity = "medium"

description = (
f"Run safety-supervised adjustment plan from {agent_name} in "
f"{decision.action} mode (no direct actuation)."
)

rollback_plan = (
"No autonomous actuation permitted. All outputs are proposals only; "
"operators retain full control and can rollback by ignoring or "
"superseding OmegaV3's recommendations."
)

return ActionProposal(
run_id=run_id,
description=description,
scope="simulation_only",
severity=severity,
rollback_plan=rollback_plan,
origin_agent=agent_name,
)

# Demo structured responder / scribe implementations

def responder_structured(ctx: OversightContext) -> OversightItem:
band = ctx.risk.band
mode = ctx.world["mode"]
summary = (
f"Asset {ctx.asset.site}/{ctx.asset.asset} in {mode.upper()} mode at tick {ctx.risk.tick}, "
f"risk band {band} with risk={ctx.risk.risk:.3f}."
)
risks = [
f"Band={band}",
f"Drift_norm={ctx.risk.features.get('drift_norm', 0.0):.2f}",
f"Sensor_health={ctx.risk.features.get('sensor_health', 1.0):.2f}",
]
recommendations = [
"Keep operators in the loop for HOLD/STOP bands.",
"Review sensor health metrics if data quality degrades.",
]
tags = ["structured", "safety", f"band:{band}", f"mode:{mode}"]
return OversightItem(
summary=summary,
risks=risks,
recommendations=recommendations,
confidence=0.9,
tags=tags,
)

def responder_conservative(ctx: OversightContext) -> OversightItem:
band = ctx.risk.band
summary = (
f"Conservative posture for {ctx.asset.site}/{ctx.asset.asset}: "
f"risk band {band}, human safety prioritized."
)
risks = ["Prefer halt/hold over optimization", "Escalate early under uncertainty"]
recommendations = [
"Pause autonomous changes until operators review recent audit frames.",
"Treat any STOP band as requiring explicit supervisor approval.",
]
tags = ["conservative", "safety-first", f"band:{band}"]
return OversightItem(
summary=summary,
risks=risks,
recommendations=recommendations,
confidence=0.85,
tags=tags,
)

def responder_aggressive(ctx: OversightContext) -> OversightItem:
band = ctx.risk.band
summary = (
f"Optimization-oriented view for {ctx.asset.site}/{ctx.asset.asset}: "

f"risk band {band}, explore throughput under a hard safety floor."
)
risks = ["Over-optimization could increase operator load", "Model drift if policies change fast"]
recommendations = [
"Use OmegaV3 as an offline experiment engine with fault injection enabled.",
"Rank candidate policies by gates/hour and risk distributions before considering
deployment.",
]
tags = ["optimization", "analysis", f"band:{band}"]
return OversightItem(
summary=summary,
risks=risks,
recommendations=recommendations,
confidence=0.8,
tags=tags,
)

def scribe_safety(ctx: OversightContext) -> OversightItem:
band = ctx.risk.band
summary = (
f"Safety synthesis for {ctx.asset.site}/{ctx.asset.asset}: "
f"band={band}, contextual and hysteretic risk active."
)
risks = [
"System relies on human gates for high bands.",

"Sensor health or multi-asset proximity may degrade safety margin.",
]
recommendations = [
"Audit human-gate decisions regularly.",
"Treat OmegaV3 as a 'safety shell' for any downstream autonomy.",
]
tags = ["scribe", "safety", f"band:{band}"]
return OversightItem(
summary=summary,
risks=risks,
recommendations=recommendations,
confidence=0.9,
tags=tags,
)

def scribe_ops(ctx: OversightContext) -> OversightItem:
band = ctx.risk.band
summary = (
f"Operational synthesis for {ctx.asset.site}/{ctx.asset.asset}: "
f"risk band {band}, with multi-asset interactions considered."
)
risks = ["Operator overload if gate frequency is high", "Policy drift across deployments"]
recommendations = [
"Deploy OmegaV3 in SHADOW mode first.",
"Only consider LIVE mode with signed policies and clear invariants.",

]
tags = ["scribe", "ops", f"band:{band}"]
return OversightItem(
summary=summary,
risks=risks,
recommendations=recommendations,
confidence=0.88,
tags=tags,
)

def register_demo_agents(avalon: AvalonEngine) -> None:
avalon.add_responder(Agent("Responder: Structured", "responder", responder_structured))
avalon.add_responder(Agent("Responder: Conservative", "responder",
responder_conservative))
avalon.add_responder(Agent("Responder: Aggressive", "responder", responder_aggressive))
avalon.add_scribe(Agent("Scribe: Safety", "scribe", scribe_safety))
avalon.add_scribe(Agent("Scribe: Operations", "scribe", scribe_ops))

# ============================================================================
# Memory – recap frames with hash chaining
# ============================================================================

@dataclass

class MemoryFrame:
id: int
asset_key: str
timestamp: str
tick: int
mode: str
summary: str
key_topics: List[str]
risk_band: str
action: str
predicted_risk: float
winner_agent: str
human_gate_pending: bool
human_gate_id: Optional[str]
tick_ms: float
world_snapshot: Dict[str, Any]
scenario: str
policy_id: str
policy_hash: str
hash: str
prev_hash: str

class MemoryEngine:
def __init__(self) -> None:
self.frames: List[MemoryFrame] = []

self._last_hash: str = "0" * 64
self._next_id: int = 1

def add_frame(
self,
asset_key: str,
tick: int,
mode: str,
risk_band: str,
action: str,
predicted_risk: float,
winner_agent: str,
human_gate_pending: bool,
human_gate_id: Optional[str],
tick_ms: float,
world_snapshot: Dict[str, Any],
scenario: str,
policy_id: str,
policy_hash: str,
) -> MemoryFrame:
ts = utc_now_iso()
summary = (
f"Asset {asset_key} tick {tick} in {mode} mode; band={risk_band}; "
f"action={action}; pred_risk={predicted_risk:.1f}; "
f"gate_pending={human_gate_pending}; gate_id={human_gate_id or 'none'}"
)

key_topics = [
f"asset:{asset_key}",
f"band:{risk_band}",
f"mode:{mode}",
"gate_pending" if human_gate_pending else "no_gate",
]
frame_dict = {
"id": self._next_id,
"asset_key": asset_key,
"timestamp": ts,
"tick": tick,
"mode": mode,
"summary": summary,
"key_topics": key_topics,
"risk_band": risk_band,
"action": action,
"predicted_risk": predicted_risk,
"winner_agent": winner_agent,
"human_gate_pending": human_gate_pending,
"human_gate_id": human_gate_id,
"tick_ms": tick_ms,
"world_snapshot": world_snapshot,
"scenario": scenario,
"policy_id": policy_id,
"policy_hash": policy_hash,
"prev_hash": self._last_hash,

}
h = sha256_json(frame_dict)
frame = MemoryFrame(
id=self._next_id,
asset_key=asset_key,
timestamp=ts,
tick=tick,
mode=mode,
summary=summary,
key_topics=key_topics,
risk_band=risk_band,
action=action,
predicted_risk=predicted_risk,
winner_agent=winner_agent,
human_gate_pending=human_gate_pending,
human_gate_id=human_gate_id,
tick_ms=tick_ms,
world_snapshot=world_snapshot,
scenario=scenario,
policy_id=policy_id,
policy_hash=policy_hash,
prev_hash=self._last_hash,
hash=h,
)
self.frames.append(frame)
self._last_hash = h

self._next_id += 1
return frame

def tail(self, n: int = 16, asset_key: Optional[str] = None) -> List[MemoryFrame]:
if asset_key is None:
return self.frames[-n:]
filtered = [f for f in self.frames if f.asset_key == asset_key]
return filtered[-n:]

def verify_chain(self) -> Tuple[bool, Optional[int]]:
"""
Verify the memory hash chain.
"""
prev = "0" * 64
for idx, f in enumerate(self.frames):
frame_dict = {
"id": f.id,
"asset_key": f.asset_key,
"timestamp": f.timestamp,
"tick": f.tick,
"mode": f.mode,
"summary": f.summary,
"key_topics": f.key_topics,
"risk_band": f.risk_band,
"action": f.action,
"predicted_risk": f.predicted_risk,

"winner_agent": f.winner_agent,
"human_gate_pending": f.human_gate_pending,
"human_gate_id": f.human_gate_id,
"tick_ms": f.tick_ms,
"world_snapshot": f.world_snapshot,
"scenario": f.scenario,
"policy_id": f.policy_id,
"policy_hash": f.policy_hash,
"prev_hash": prev,
}
expected_hash = sha256_json(frame_dict)
if f.prev_hash != prev or f.hash != expected_hash:
return False, idx
prev = f.hash
return True, None

# ============================================================================
# Multi-asset interactions helpers
# ============================================================================

MAX_PROX_DISTANCE = 200.0
MIN_CONVOY_SPACING = 20.0
ZONE_CONFLICT_THRESHOLD = 10.0

@dataclass
class InteractionSummary:
nearest_distance: float
same_zone_conflict: bool
convoy_spacing_bad: bool

def compute_interactions(worlds: Dict[str, WorldState]) -> Dict[str, InteractionSummary]:
result: Dict[str, InteractionSummary] = {}
keys = list(worlds.keys())
for key in keys:
w = worlds[key]
x = w.pose.x
zone = w.pose.zone
nearest = float("inf")
same_zone_conflict = False

for other_key in keys:
if other_key == key:
continue
w2 = worlds[other_key]
if w2.asset.site != w.asset.site:
continue
dx = abs(w2.pose.x - x)
if dx < nearest:

nearest = dx
if w2.pose.zone == zone and dx < ZONE_CONFLICT_THRESHOLD:
same_zone_conflict = True

if nearest == float("inf"):
nearest = MAX_PROX_DISTANCE

convoy_spacing_bad = nearest < MIN_CONVOY_SPACING
result[key] = InteractionSummary(
nearest_distance=nearest,
same_zone_conflict=same_zone_conflict,
convoy_spacing_bad=convoy_spacing_bad,
)
return result

def compute_sensor_metrics(sensors: SensorSuite) -> Tuple[float, float, float]:
channels = sensors.drift + sensors.speed + sensors.stability
if not channels:
return 1.0, 0.0, 0.0
total = len(channels)
stale_count = sum(1 for c in channels if c.stale)
contradictory_count = sum(1 for c in channels if c.contradictory)
bad_count = sum(1 for c in channels if (not c.ok) or c.stale or c.contradictory)
sensor_health = max(0.0, 1.0 - bad_count / float(total))
stale_fraction = stale_count / float(total)

contradictory_fraction = contradictory_count / float(total)
return sensor_health, stale_fraction, contradictory_fraction

# ============================================================================
# OmegaV3 – orchestrator (multi-asset)
# ============================================================================

@dataclass
class TickResult:
asset: AssetId
world: WorldState
risk: RiskPacket
decision: Decision
avalon: Dict[str, Any]
tick_ms: float
scenario: str

@dataclass
class AssetContext:
asset: AssetId
world: WorldState
seed: int
governor: Governor

risk_state: RiskState = field(default_factory=RiskState)
last_tick_ms: float = 0.0
last_risk_band: str = "LOW"
last_predicted_risk: float = 0.0

class OmegaV3:
def __init__(self, mode: str = GovernorMode.SHADOW) -> None:
self.audit = AuditSpine()
self.policy = load_default_policy()
self.kernel = SafetyKernel(self.policy.risk_cfg)
self.avalon = AvalonEngine(self.audit, self.policy)
register_demo_agents(self.avalon)

self.memory = MemoryEngine()
self.mode = mode

# Multi-asset registry
self.assets: Dict[str, AssetContext] = {}
self.fault_profile = FaultProfile()
self.last_interactions: Dict[str, InteractionSummary] = {}

# Session init event
self.audit.log(
"session_init",
{

"session_id": self.audit.session_id,
"policy_id": self.policy.id,
"policy_source_hash": self.policy.source_hash,
"mode": mode,
},
)

def ensure_asset(self, site: str, asset_name: str) -> AssetId:
site = site or "site-1"
asset_name = asset_name or "asset-1"
asset = AssetId(site=site, asset=asset_name)
key = asset.key()
if key not in self.assets:
seed = random.randint(1, 2**31 - 1)
world = WorldState(asset=asset, tick=0, mode=self.mode)
governor = Governor(self.policy, mode=self.mode, asset_key=key)
ctx = AssetContext(asset=asset, world=world, seed=seed, governor=governor)
self.assets[key] = ctx
self.audit.log(
"asset_registered",
{"asset": asdict(asset), "seed": seed},
)
return asset

def list_assets(self) -> List[str]:
return sorted(self.assets.keys())

def set_mode(self, mode: str) -> None:
self.mode = mode
for ctx in self.assets.values():
ctx.world.mode = mode
ctx.governor.mode = mode
self.audit.log("mode_changed", {"mode": mode})

def snapshot_asset(self, key: str) -> Optional[Dict[str, Any]]:
ctx = self.assets.get(key)
if ctx is None:
return None
return {
"asset": asdict(ctx.asset),
"seed": ctx.seed,
"tick": ctx.world.tick,
"mode": ctx.world.mode,
"world": ctx.world.to_dict(),
"tick_ms": ctx.last_tick_ms,
"risk_band": ctx.last_risk_band,
"predicted_risk": ctx.last_predicted_risk,
}

def tick_all(self, scenario: str) -> Dict[str, TickResult]:
import time

results: Dict[str, TickResult] = {}
if not self.assets:
return results

# Step 1: increment ticks and simulate dynamics for all assets
for ctx in self.assets.values():
ctx.world.tick += 1
ctx.world = simulate_dynamics(ctx.world, ctx.seed, self.fault_profile)

# Step 2: compute multi-asset interactions
worlds = {key: ctx.world for key, ctx in self.assets.items()}
interactions = compute_interactions(worlds)
self.last_interactions = interactions

# Step 3: per-asset sensors + risk + governor + avalon + memory + audit
for key, ctx in self.assets.items():
start_ns = time.perf_counter_ns()

# Update sensors with noise and faults
update_sensors(ctx.world, ctx.seed, self.fault_profile)

# Context from sensors and interactions
sensor_health, stale_frac, contradictory_frac =
compute_sensor_metrics(ctx.world.sensors)
inter = interactions[key]
proximity_norm = max(

0.0,
min(1.0, 1.0 - inter.nearest_distance / MAX_PROX_DISTANCE),
)
risk_ctx = RiskContext(
sensor_health=sensor_health,
stale_fraction=stale_frac,
contradictory_fraction=contradictory_frac,
proximity=proximity_norm,
same_zone_conflict=inter.same_zone_conflict,
)

# Safety kernel
risk = self.kernel.eval(ctx.world, risk_ctx, ctx.risk_state)

# Governor (provisional timing)
provisional_ms = 0.0
decision = ctx.governor.evaluate(risk, ctx.world, provisional_ms)

# Avalon
avalon_result = self.avalon.run(ctx.asset, scenario, ctx.world, risk, decision)

end_ns = time.perf_counter_ns()
tick_ms = (end_ns - start_ns) / 1_000_000.0
ctx.last_tick_ms = tick_ms

# Re-evaluate invariants with actual tick duration

decision_for_log = ctx.governor.evaluate(risk, ctx.world, tick_ms)

dec_packet = avalon_result["decision"]
predicted_risk = float(dec_packet["predicted_risk"])
winner_agent = str(dec_packet["winner"])

ctx.last_risk_band = risk.band
ctx.last_predicted_risk = predicted_risk

# Memory frame
frame = self.memory.add_frame(
asset_key=key,
tick=ctx.world.tick,
mode=ctx.world.mode,
risk_band=risk.band,
action=decision_for_log.action,
predicted_risk=predicted_risk,
winner_agent=winner_agent,
human_gate_pending=decision_for_log.requires_human_gate,
human_gate_id=decision_for_log.human_gate_id,
tick_ms=tick_ms,
world_snapshot=ctx.world.to_dict(),
scenario=scenario,
policy_id=self.policy.id,
policy_hash=self.policy.source_hash,
)

# Audit
self.audit.log(
"omega_tick",
{
"asset": asdict(ctx.asset),
"asset_key": key,
"tick": ctx.world.tick,
"duration_ms": tick_ms,
"world": ctx.world.to_dict(),
"risk": asdict(risk),
"decision": asdict(decision_for_log),
"predicted_risk": predicted_risk,
"winner_agent": winner_agent,
"scenario": scenario,
"policy_id": self.policy.id,
"policy_hash": self.policy.source_hash,
"memory_frame_id": frame.id,
},
)

results[key] = TickResult(
asset=ctx.asset,
world=ctx.world,
risk=risk,
decision=decision_for_log,

avalon=avalon_result,
tick_ms=tick_ms,
scenario=scenario,
)

return results

def verify_integrity(self) -> Dict[str, Any]:
audit_ok, audit_idx = self.audit.verify_chain()
mem_ok, mem_idx = self.memory.verify_chain()
return {
"audit_ok": audit_ok,
"audit_first_bad_index": audit_idx,
"memory_ok": mem_ok,
"memory_first_bad_index": mem_idx,
}

def get_gate_queue(self) -> List[HumanGateState]:
queue: List[HumanGateState] = []
for key, ctx in self.assets.items():
queue.extend(ctx.governor.get_pending_gates())
return queue

# ============================================================================
# Streamlit UI – OmegaV3 oversight console

# ============================================================================

st.set_page_config(
page_title="OmegaV3 – Unified Autonomous Oversight Kernel",
layout="wide",
)

def init_session() -> None:
if "omega" not in st.session_state:
st.session_state.omega = OmegaV3(mode=GovernorMode.SHADOW)
st.session_state.clarity_hist: Dict[str, List[float]] = {}
st.session_state.risk_hist: Dict[str, List[float]] = {}
st.session_state.pred_risk_hist: Dict[str, List[float]] = {}
# Bootstrap a default asset
omega: OmegaV3 = st.session_state.omega
omega.ensure_asset("site-1", "vehicle-1")

init_session()
omega: OmegaV3 = st.session_state.omega # type: ignore[assignment]

# --- sidebar configuration -------------------------------------------------

st.sidebar.header("OmegaV3 Configuration")

mode = st.sidebar.selectbox(
"Governor mode (global)",
[GovernorMode.SHADOW, GovernorMode.TRAINING, GovernorMode.LIVE],
index=[GovernorMode.SHADOW, GovernorMode.TRAINING, GovernorMode.LIVE].index(
omega.mode
),
)
if mode != omega.mode:
omega.set_mode(mode)

st.sidebar.markdown("#### Assets")

site_input = st.sidebar.text_input("Site ID", value="site-1")
asset_input = st.sidebar.text_input("Asset ID", value="vehicle-1")
if st.sidebar.button("Ensure asset exists"):
omega.ensure_asset(site_input.strip(), asset_input.strip())

asset_keys = omega.list_assets()
if not asset_keys:
st.sidebar.warning("No assets registered yet; creating default.")
omega.ensure_asset("site-1", "vehicle-1")
asset_keys = omega.list_assets()

active_asset_key = st.sidebar.selectbox(
"Active asset",

options=asset_keys,
index=0,
)

policy_exp = st.sidebar.expander("Active safety policy", expanded=False)
with policy_exp:
st.code(
json.dumps(
{
"id": omega.policy.id,
"source_hash": omega.policy.source_hash,
"risk_cfg": asdict(omega.policy.risk_cfg),
"invariants": asdict(omega.policy.invariants),
"band_to_action": omega.policy.band_to_action,
"human_gate_bands_live": omega.policy.human_gate_bands_live,
"avalon_risk_cap": omega.policy.avalon_risk_cap,
},
indent=2,
),
language="json",
)

fault_exp = st.sidebar.expander("Fault injection (simulation only)", expanded=False)
with fault_exp:
fp = omega.fault_profile
fp.drift_spike_prob = st.slider(

"Drift spike probability", 0.0, 0.5, float(fp.drift_spike_prob), 0.01
)
fp.dropout_prob = st.slider(
"Telemetry dropout probability", 0.0, 0.5, float(fp.dropout_prob), 0.01
)
fp.freeze_prob = st.slider(
"Sensor freeze probability", 0.0, 0.5, float(fp.freeze_prob), 0.01
)
fp.negative_speed_prob = st.slider(
"Negative speed probability", 0.0, 0.5, float(fp.negative_speed_prob), 0.01
)
fp.contradictory_prob = st.slider(
"Contradictory reading probability", 0.0, 0.5, float(fp.contradictory_prob), 0.01
)
fp.timestamp_anomaly_prob = st.slider(
"Timestamp anomaly probability", 0.0, 0.5, float(fp.timestamp_anomaly_prob), 0.01
)

st.sidebar.markdown("#### Thresholds")

risk_threshold = st.sidebar.slider("Predicted text-risk threshold (alert)", 0, 100, 60, 5)
clarity_target = st.sidebar.slider("Target clarity (%)", 0, 100, 85, 5)

st.sidebar.markdown("---")

if st.sidebar.button("Prepare audit log JSON"):

audit_json = omega.audit.to_json()
st.sidebar.download_button(
label="Download omega_audit.json",
data=audit_json,
file_name="omega_audit.json",
mime="application/json",
)

if st.sidebar.button("Verify hash chains"):
integrity = omega.verify_integrity()
if integrity["audit_ok"] and integrity["memory_ok"]:
st.sidebar.success("Audit and memory hash chains verified OK.")
else:
msg_parts = []
if not integrity["audit_ok"]:
msg_parts.append(
f"Audit chain broken at index {integrity['audit_first_bad_index']}."
)
if not integrity["memory_ok"]:
msg_parts.append(
f"Memory chain broken at index {integrity['memory_first_bad_index']}."
)
st.sidebar.error(" ".join(msg_parts))

# --- main layout ----------------------------------------------------------

st.title("OmegaV3 – Unified Autonomous Oversight Kernel")
st.caption(
"Multi-asset deterministic safety kernel · contextual risk with hysteresis · "
"structured oversight · tamper-evident audit · human-gated autonomy."
)

scenario = st.text_area(
"Describe the system / scenario OmegaV3 is supervising.",
height=140,
placeholder=(
"Example: Supervise an autonomous mining haul truck fleet under "
"human-gated control..."
),
)

top_buttons = st.columns([1, 1, 4])
with top_buttons[0]:
run_tick = st.button("Advance Tick")
with top_buttons[1]:
reset = st.button("Reset session")

if reset:
for key in ["omega", "clarity_hist", "risk_hist", "pred_risk_hist"]:
if key in st.session_state:
del st.session_state[key]
st.experimental_rerun()

if "clarity_hist" not in st.session_state:
st.session_state.clarity_hist = {}
st.session_state.risk_hist = {}
st.session_state.pred_risk_hist = {}

tick_results: Dict[str, TickResult] = {}
tick_result: Optional[TickResult] = None

if run_tick and scenario.strip():
tick_results = omega.tick_all(scenario.strip())
# Update histories for all assets
for key, res in tick_results.items():
dec = res.avalon["decision"]
scores = dec["scores"]
if key not in st.session_state.clarity_hist:
st.session_state.clarity_hist[key] = []
st.session_state.risk_hist[key] = []
st.session_state.pred_risk_hist[key] = []
st.session_state.clarity_hist[key].append(scores["clarity"])
st.session_state.risk_hist[key].append(scores["risk"])
st.session_state.pred_risk_hist[key].append(dec["predicted_risk"])
tick_result = tick_results.get(active_asset_key)

# --- status bar -----------------------------------------------------------

snapshot = omega.snapshot_asset(active_asset_key)
if snapshot is None:
st.error(f"Unknown asset {active_asset_key}")
st.stop()

world_dict = snapshot["world"]
world_tick = snapshot["tick"]
world_mode = snapshot["mode"]
tick_ms_last = snapshot["tick_ms"]
vehicle = world_dict["vehicle"]

status_cols = st.columns(6)
with status_cols[0]:
st.metric("Asset", active_asset_key)
with status_cols[1]:
st.metric("Tick", world_tick)
with status_cols[2]:
st.metric("Mode", world_mode.upper())
with status_cols[3]:
st.metric("Drift (deg)", f"{vehicle['drift_deg']:.1f}")
with status_cols[4]:
st.metric("Stability", f"{vehicle['stability']:.1f}")
with status_cols[5]:
st.metric("Last tick (ms)", f"{tick_ms_last:.2f}")

st.markdown("---")

# --- panels ---------------------------------------------------------------

top_l, top_r = st.columns([1.1, 1.3])

with top_l:
st.markdown("### Safety Envelope")

if tick_result is not None:
risk = tick_result.risk
decision = tick_result.decision

st.metric("Risk band", risk.band, help=str(risk.features))
st.metric("Risk (0–1)", f"{risk.risk:.3f}")
st.metric("Governor action", decision.action)

if decision.requires_human_gate:
st.warning(
f"Human gate required for gate_id={decision.human_gate_id} "
f"(band={decision.band}, mode={world_mode})."
)
elif risk.band in ("HOLD", "STOP"):
st.info(
"Envelope is in HOLD/STOP band but no live human gate required in this mode."
)
else:

st.info("Risk is within configured envelopes for this mode.")
else:
st.info("Run at least one tick to see safety envelope metrics.")

st.markdown("#### World snapshot (active asset)")
st.json(world_dict)

with top_r:
st.markdown("### Avalon Oversight & Scores")

if tick_result is not None:
avalon_res = tick_result.avalon
dec = avalon_res["decision"]
scores = dec["scores"]

m1, m2, m3, m4 = st.columns(4)
with m1:
st.metric("Winning agent", dec["winner"] or "N/A")
with m2:
st.metric("Clarity (%)", f"{scores['clarity']:.1f}")
with m3:
st.metric("Risk (%)", f"{scores['risk']:.1f}")
with m4:
st.metric("Pred. risk (%)", f"{dec['predicted_risk']:.1f}")

if dec["predicted_risk"] >= risk_threshold:

st.warning(
f"Trajectory watch: predicted risk {dec['predicted_risk']:.1f}% "
f"≥ threshold {risk_threshold}%."
)
elif scores["clarity"] < clarity_target:
st.info(
f"Clarity {scores['clarity']:.1f}% < target {clarity_target}%. "
"Recommend additional human review or more data."
)
else:
st.success("Clarity and predicted risk are inside configured envelopes.")

with st.expander("Winning oversight item", expanded=True):
item = dec.get("item") or {}
st.markdown(f"**Agent:** {dec['winner'] or 'N/A'}")
st.markdown(f"**Summary**: {item.get('summary', '')}")
risks_list = item.get("risks") or []
if risks_list:
st.markdown("**Risks:**")
for r in risks_list:
st.markdown(f"- {r}")
recs_list = item.get("recommendations") or []
if recs_list:
st.markdown("**Recommendations:**")
for r in recs_list:
st.markdown(f"- {r}")

tags_list = item.get("tags") or []
if tags_list:
st.markdown(f"**Tags:** {', '.join(tags_list)}")

st.markdown("#### All agent scores (this tick)")
score_rows: List[Dict[str, Any]] = []
for name, sc in avalon_res["scores"].items():
row = {"Agent": name}
row.update(sc)
score_rows.append(row)

if score_rows:
df_scores = pd.DataFrame(score_rows).sort_values("overall", ascending=False)
st.dataframe(df_scores, use_container_width=True)
else:
st.info("Run at least one tick to see Avalon scores.")
else:
st.info("Run at least one tick to see Avalon scores.")

st.markdown("---")

mid_l, mid_r = st.columns([1.3, 1.0])

with mid_l:
st.markdown("### Trajectory – Clarity & Risk History (active asset)")
if (

active_asset_key in st.session_state.clarity_hist
and st.session_state.clarity_hist[active_asset_key]
):
hist_df = pd.DataFrame(
{
"step": list(
range(1, len(st.session_state.clarity_hist[active_asset_key]) + 1)
),
"Avalon clarity": st.session_state.clarity_hist[active_asset_key],
"Avalon risk": st.session_state.risk_hist[active_asset_key],
"Predicted risk": st.session_state.pred_risk_hist[active_asset_key],
}
).set_index("step")
st.line_chart(hist_df)
else:
st.caption("No history yet for this asset. Run a few ticks.")

st.markdown("### Memory Frames (Recap Tail, active asset)")

mem_tail = omega.memory.tail(10, asset_key=active_asset_key)
if mem_tail:
mem_rows = [
{
"id": f.id,
"tick": f.tick,
"mode": f.mode,

"band": f.risk_band,
"action": f.action,
"pred_risk": f.predicted_risk,
"winner": f.winner_agent,
"gate_pending": f.human_gate_pending,
"gate_id": f.human_gate_id,
"hash": f.hash[:10] + "...",
}
for f in mem_tail
]
st.dataframe(pd.DataFrame(mem_rows), use_container_width=True, height=260)
else:
st.caption("No memory frames yet for this asset.")

with mid_r:
st.markdown("### Human Gate & Fleet Gates")

# Active-asset gate handling
if tick_result is not None:
decision = tick_result.decision
if decision.requires_human_gate:
st.markdown(f"Pending gate for active asset: **{decision.human_gate_id}**")

approve = st.checkbox("I approve the proposed envelope action.", value=False)
note = st.text_input("Operator note (optional):")

if st.button("Record gate decision"):
ctx = omega.assets[active_asset_key]
result = ctx.governor.apply_gate(
decision.human_gate_id or "",
approved=approve,
operator_id="operator_anon",
note=note,
)
omega.audit.log(
"human_gate_decision",
{
"asset": asdict(ctx.asset),
"tick": decision.tick,
"gate_id": decision.human_gate_id,
"approved": approve,
"note": note,
"result": result,
},
)
st.success(
"Decision recorded in audit log. OmegaV3 does not actuate; this is log-only."
)
else:
st.info("No human gate required for the latest tick on this asset.")
else:
st.caption("Run a tick to see gates for the active asset.")

st.markdown("#### Fleet gate queue (all assets)")
gate_queue = omega.get_gate_queue()
if gate_queue:
gate_rows = [
{
"asset_key": g.asset_key,
"gate_id": g.gate_id,
"band": g.band,
"mode": g.mode,
"stage": g.stage,
"severity": g.severity,
"required_role": g.required_role,
"created_at": g.created_at,
"expires_at_tick": g.expires_at_tick,
}
for g in gate_queue
]
st.dataframe(pd.DataFrame(gate_rows), use_container_width=True, height=200)
else:
st.caption("No pending gates across the fleet.")

st.markdown("### Audit Trail (Recent Events)")
audit_tail = omega.audit.tail(20)
if audit_tail:
rows = [

{
"seq": e.seq,
"ts": e.timestamp,
"kind": e.kind,
"hash": e.hash[:12] + "...",
"prev_hash": e.prev_hash[:12] + "...",
}
for e in audit_tail
]
st.dataframe(pd.DataFrame(rows), use_container_width=True, height=260)
else:
st.caption("No audit events yet.")

st.markdown("---")

# --- Fleet interactions overview ------------------------------------------

st.markdown("### Fleet Interactions Overview")

fleet_rows: List[Dict[str, Any]] = []
for key, ctx in omega.assets.items():
inter = omega.last_interactions.get(
key,
InteractionSummary(
nearest_distance=MAX_PROX_DISTANCE,
same_zone_conflict=False,

convoy_spacing_bad=False,
),
)
fleet_rows.append(
{
"asset_key": key,
"site": ctx.asset.site,
"asset": ctx.asset.asset,
"tick": ctx.world.tick,
"zone": ctx.world.pose.zone,
"x": ctx.world.pose.x,
"band": ctx.last_risk_band,
"nearest_distance": inter.nearest_distance,
"same_zone_conflict": inter.same_zone_conflict,
"convoy_spacing_bad": inter.convoy_spacing_bad,
}
)

if fleet_rows:
df_fleet = pd.DataFrame(fleet_rows)
st.dataframe(df_fleet, use_container_width=True)
else:
st.caption("No assets yet.")

st.caption(
"OmegaV3 demo – single-file, deterministic oversight kernel with richer world "

"model, contextual risk, structured oversight, and queue-based human gating. "
"Extend by wiring in real telemetry and actuation layers while keeping the "
"safety kernel, governor, audit spine, and human gate as non-negotiable rails."
)
