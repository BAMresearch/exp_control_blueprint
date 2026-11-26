"""Topology-based commands for liquid handling, temperature control, and logging.

Build a SetupTopology with device handles before issuing hardware commands.
Volumes are expressed in mL, flow rates in mL/min, temperatures in degrees
Celsius, and rotation rates in rpm. Time arguments specify their own units.
Liquid transfers default to planning without hardware execution, but update
stored volumes unless update_volumes=False. Most direct device commands act
immediately. See each function for its execution and return-value contract.
"""


import threading
import time

if __package__:
    from .validation import finite_number
else:
    from validation import finite_number
from dataclasses import dataclass, field
from typing import Any
import math

if __package__:
    from . import exp_topology as exp_topology
else:
    import exp_topology as exp_topology
if __package__:
    from .data_logger import DataLogger
else:
    from data_logger import DataLogger


@dataclass(frozen=True)
class LiquidMovePlan:
    """Describe a liquid transfer as a route, ordered actions, and volume changes.

    Returned by move_liquid and reactor transfer helpers. Inspect as_dict() for
    the complete plan or as_path() for the node sequence. volume_ml is the requested
    transfer in mL; each volume_changes entry contains a node and signed delta_ml.
    The frozen dataclass prevents field reassignment, but nested dictionaries remain
    mutable. Constructing or inspecting a plan does not execute its actions.
    """
    source: str
    destination: str
    volume_ml: float
    route: exp_topology.Route
    actions: tuple[dict[str, Any], ...]
    volume_changes: tuple[dict[str, Any], ...]

    def as_dict(self) -> dict[str, Any]:
        """Return the route, action list, and signed volume changes as a dictionary.

        Nested action dictionaries are shared with this plan; this is not a deep copy.
        """
        return {
            "source": self.source,
            "destination": self.destination,
            "volume_ml": self.volume_ml,
            "route": self.route.as_dict(),
            "actions": list(self.actions),
            "volume_changes": list(self.volume_changes),
        }

    def as_path(self) -> str:
        """Return the ordered node names joined by arrows for display."""
        return self.route.as_path()

    def show_liquids(self) -> list:
        """Return a list of planned node volume changes in mL, not liquid compositions."""
        return list(self.volume_changes)

class CommandError(ValueError):
    """Report an invalid command argument, topology requirement, or device operation."""

class CommandAborted(RuntimeError):
    """Signal cooperative cancellation, optionally carrying an estimated transfer in mL."""

    def __init__(self, message: str, *, estimated_volume_ml: float | None = None) -> None:
        """Store an error message and an optional estimate of liquid already transferred."""
        super().__init__(message)
        self.estimated_volume_ml = estimated_volume_ml

@dataclass
class RunControl:
    """Share a cancellation event between command workers, recipe runners, and the GUI.

    Pass abort_event to interruptible commands; request_abort() signals cancellation
    and reset_abort() prepares the controller for a subsequent run.
    """
    abort_event: threading.Event = field(default_factory=threading.Event)

    def request_abort(self) -> None:
        """Signal cancellation to workers that check this controller's abort_event."""
        self.abort_event.set()

    def reset_abort(self) -> None:
        """Clear the cancellation request before starting a new operation."""
        self.abort_event.clear()

def _plan_liquid_move(
    *,
    setup: exp_topology.SetupTopology,
    route: exp_topology.Route,
    volume_ml: float,
    syringe_rate_ml_min: float,
    peristaltic_rate_ml_min: float | None,
    peristaltic_speed: int,
) -> LiquidMovePlan:
    """Build a LiquidMovePlan for a resolved route without calling device handles.

    Select the route's single pump and produce its valve/pump actions and endpoint
    volume deltas. Unsupported pump configurations raise CommandError.
    """
    pump_name = _single_pump_name(setup, route)
    pump = setup.nodes[pump_name]

    if pump.kind == "syringe_pump":
        actions = _plan_syringe_actions(
            route=route,
            pump_name=pump_name,
            volume_ml=volume_ml,
            rate_ml_min=syringe_rate_ml_min,
        )
    elif pump.kind == "peristaltic_pump":
        actions = _plan_peristaltic_actions(
            setup=setup,
            route=route,
            pump_name=pump_name,
            volume_ml=volume_ml,
            rate_ml_min=peristaltic_rate_ml_min,
            speed=peristaltic_speed,
        )
    else:
        raise CommandError(
            f"Pump {pump_name!r} has unsupported kind {pump.kind!r}. "
            "Use 'syringe_pump' or 'peristaltic_pump'."
        )

    return LiquidMovePlan(
        source=route.source,
        destination=route.destination,
        volume_ml=volume_ml,
        route=route,
        actions=tuple(actions),
        volume_changes=tuple(_volume_changes(route.source, route.destination, volume_ml)),
    )

def _plan_syringe_actions(
    *,
    route: exp_topology.Route,
    pump_name: str,
    volume_ml: float,
    rate_ml_min: float,
) -> list[dict[str, Any]]:
    """Return valve, withdrawal (WDR), and infusion (INF) actions for a syringe route.

    volume_ml is in mL and rate_ml_min in mL/min. At least two valve steps are
    required to select the source for loading and the destination for discharge.
    """
    rate_ml_min = _validate_positive_float(rate_ml_min, label="Syringe rate (mL/min)")
    valve_steps = route.valve_steps()
    if len(valve_steps) < 2:
        raise CommandError(
            "Syringe transfers need at least two valve steps: one leaf port to "
            f"load from and one leaf port to eject to. Route {route.as_path()!r} "
            f"only has valve steps: {valve_steps!r}. Put the destination on a "
            "valve port, or connect to a second valve through a valve leaf."
        )

    actions: list[dict[str, Any]] = []
    actions.extend(_valve_actions([valve_steps[0]]))
    actions.append(
        {
            "type": "run_pump",
            "pump": pump_name,
            "kind": "syringe_pump",
            "direction": "WDR",
            "volume_ml": volume_ml,
            "rate_ml_min": rate_ml_min,
            "phase": "load",
        }
    )
    actions.extend(_valve_actions(valve_steps[1:]))
    actions.append(
        {
            "type": "run_pump",
            "pump": pump_name,
            "kind": "syringe_pump",
            "direction": "INF",
            "volume_ml": volume_ml,
            "rate_ml_min": rate_ml_min,
            "phase": "eject",
        }
    )
    return actions

def _plan_peristaltic_actions(
    *,
    setup: exp_topology.SetupTopology,
    route: exp_topology.Route,
    pump_name: str,
    volume_ml: float,
    rate_ml_min: float | None,
    speed: int | None,
) -> list[dict[str, Any]]:
    """Return valve settings and one timed peristaltic action for a resolved route.

    Resolve direction and calibrated flow, then compute duration_sec from volume_ml
    and rate_ml_min. This function plans commands without moving hardware.
    """
    actions = _valve_actions(route.valve_steps())
    direction = _peristaltic_direction(setup, route, pump_name)
    resolved_speed, resolved_rate = _resolve_peristaltic_flow(
        setup,
        pump_name,
        direction=direction,
        rpm=speed,
        rate_ml_min=rate_ml_min,
    )
    cw = direction == "CW"
    pump_action: dict[str, Any] = {
        "type": "run_pump",
        "pump": pump_name,
        "kind": "peristaltic_pump",
        "direction": direction,
        "cw": cw,
        "volume_ml": volume_ml,
        "speed": resolved_speed,
        "rate_ml_min": resolved_rate,
    }
    pump_action["duration_sec"] = (volume_ml / resolved_rate) * 60.0
    actions.append(pump_action)
    return actions

def _valve_actions(valve_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert ordered route valve steps into executable set_valve action dictionaries."""
    return [
        {
            "type": "set_valve",
            "valve": step["valve"],
            "port": step["port"],
            "node": step["node"],
        }
        for step in valve_steps
    ]

def _single_pump_name(setup: exp_topology.SetupTopology, route: exp_topology.Route) -> str:
    """Return the single distinct pump name on a route; reject zero or multiple pumps."""
    pump_names = [
        name
        for name in route.nodes
        if setup.nodes[name].kind in {"syringe_pump", "peristaltic_pump"}
    ]
    unique_pumps = list(dict.fromkeys(pump_names))
    if not unique_pumps:
        raise CommandError(f"Route has no pump: {route.as_path()}")
    if len(unique_pumps) > 1:
        raise CommandError(
            f"Routes with multiple pumps are not supported yet: {route.as_path()}"
        )
    return unique_pumps[0]

def _peristaltic_direction(
    setup: exp_topology.SetupTopology,
    route: exp_topology.Route,
    pump_name: str,
) -> str:
    """Resolve CW or CCW for a route crossing a peristaltic pump.

    Prefer outgoing, then incoming connection pump_direction metadata. Otherwise
    use cw_from/cw_to, falling back to the stored neighbor order. Invalid crossings
    raise CommandError.
    """
    pump_index = route.nodes.index(pump_name)
    if pump_index == 0 or pump_index == len(route.nodes) - 1:
        raise CommandError(f"Pump {pump_name!r} is not between two route nodes")

    incoming_node = route.nodes[pump_index - 1]
    outgoing_node = route.nodes[pump_index + 1]
    incoming_connection = route.connections[pump_index - 1]
    outgoing_connection = route.connections[pump_index]

    outgoing_direction = _connection_pump_direction(
        outgoing_connection,
        from_node=pump_name,
        to_node=outgoing_node,
    )
    if outgoing_direction is not None:
        return outgoing_direction

    incoming_direction = _connection_pump_direction(
        incoming_connection,
        from_node=incoming_node,
        to_node=pump_name,
    )
    if incoming_direction is not None:
        return incoming_direction #_opposite_pump_direction(incoming_direction)

    pump_neighbors = [
        neighbor
        for neighbor, _connection in setup._neighbors[pump_name]
        if neighbor != pump_name
    ]
    if len(pump_neighbors) < 2:
        raise CommandError(
            f"Peristaltic pump {pump_name!r} needs two physical connections"
        )

    cw_from = setup.nodes[pump_name].metadata.get("cw_from", pump_neighbors[0])
    cw_to = setup.nodes[pump_name].metadata.get("cw_to", pump_neighbors[1])
    if incoming_node == cw_from and outgoing_node == cw_to:
        return "CW"
    if incoming_node == cw_to and outgoing_node == cw_from:
        return "CCW"

    raise CommandError(
        f"Route crosses {pump_name!r} through {incoming_node!r}->{outgoing_node!r}, "
        f"but its CW direction is configured as {cw_from!r}->{cw_to!r}"
    )

def _connection_pump_direction(
    connection: exp_topology.Connection,
    *,
    from_node: str,
    to_node: str,
) -> str | None:
    """Return connection pump_direction for the requested traversal, reversing it as needed.

    Return None if no direction is declared; reject a traversal outside this edge.
    """
    direction = connection.metadata.get("pump_direction")
    if direction is None:
        return None

    normalized_direction = _normalize_pump_direction(direction)
    if connection.a == from_node and connection.b == to_node:
        return normalized_direction
    if connection.a == to_node and connection.b == from_node:
        return _opposite_pump_direction(normalized_direction)

    raise CommandError(
        f"Connection {connection.a!r}->{connection.b!r} is not on "
        f"{from_node!r}->{to_node!r}"
    )

def _normalize_pump_direction(direction: Any) -> str:
    """Return uppercase CW or CCW; raise CommandError for any other direction."""
    normalized = str(direction).upper()
    if normalized not in {"CW", "CCW"}:
        raise CommandError(f"Pump direction must be 'CW' or 'CCW', got {direction!r}")
    return normalized

def _opposite_pump_direction(direction: str) -> str:
    """Reverse a previously validated CW or CCW direction."""
    return "CCW" if direction == "CW" else "CW"

def _volume_changes(source: str, destination: str, volume_ml: float) -> list[dict[str, Any]]:
    """Return source depletion and destination addition dictionaries for volume_ml in mL."""
    return [
        {"node": source, "delta_ml": -volume_ml},
        {"node": destination, "delta_ml": volume_ml},
    ]

def _validate_volume(ml: float) -> float:
    """Convert a volume to float and reject values less than or equal to zero."""
    volume_ml = finite_number(ml, label="Volume (mL)", error_type=CommandError)
    if volume_ml <= 0:
        raise CommandError("Volume must be greater than 0 mL")
    return volume_ml

def _validate_volume_changes(
    setup: exp_topology.SetupTopology,
    changes: tuple[dict[str, Any], ...],
) -> None:
    """Check proposed mL deltas against known volumes and capacities without mutation.

    Unknown source/endpoint inventories are permitted. Other withdrawals require
    a known volume; underflow or capacity overflow raises CommandError.
    """
    for change in changes:
        node = setup.nodes[change["node"]]
        current_volume = node.metadata.get("volume_ml")
        max_volume = node.metadata.get("max_volume_ml")
        new_volume = None
        if current_volume is not None:
            current_volume = finite_number(current_volume, label=f"{node.name} volume (mL)", error_type=CommandError)
        if max_volume is not None:
            max_volume = finite_number(max_volume, label=f"{node.name} capacity (mL)", error_type=CommandError)

        if current_volume is not None:
            new_volume = float(current_volume) + float(change["delta_ml"])
            if new_volume < 0:
                raise CommandError(
                    f"Not enough volume in {node.name!r}: "
                    f"{current_volume} mL available, {-change['delta_ml']} mL requested"
                )
        elif change["delta_ml"] < 0 and node.kind not in {"source", "endpoint"}:
            raise CommandError(f"Cannot withdraw from {node.name!r}; no volume is known")

        if max_volume is not None:
            if new_volume is None:
                new_volume = float(change["delta_ml"])
            if new_volume > float(max_volume):
                raise CommandError(
                    f"Moving liquid would exceed {node.name!r} capacity: "
                    f"{new_volume} mL > {max_volume} mL"
                )

def _apply_volume_changes(
    setup: exp_topology.SetupTopology,
    changes: tuple[dict[str, Any], ...],
    *,
    volume_status: str = "confirmed",
) -> None:
    """Apply signed mL deltas to node metadata and runtime state.

    Create a volume for an unknown receiving node and attach volume_status, normally
    confirmed or estimated. Unknown source inventories remain unspecified.
    """
    for change in changes:
        node = setup.nodes[change["node"]]
        new_volume: float | None = None
        if "volume_ml" in node.metadata:
            new_volume = (
                float(node.metadata["volume_ml"]) + float(change["delta_ml"])
            )
            node.metadata["volume_ml"] = new_volume
        elif change["delta_ml"] > 0:
            new_volume = float(change["delta_ml"])
            node.metadata["volume_ml"] = new_volume

        if new_volume is not None:
            _update_runtime_state(
                setup,
                change["node"],
                {
                    "volume_ml": float(new_volume),
                    "volume_status": volume_status,
                },
            )
            node.metadata["volume_status"] = volume_status

def _execute_actions(
    setup: exp_topology.SetupTopology,
    actions: tuple[dict[str, Any], ...],
    *,
    abort_event: threading.Event | None = None,
) -> None:
    """Execute ordered valve and pump action dictionaries and synchronize node state.

    Check abort_event between actions and during timed peristaltic transfers.
    Syringe cancellation is checked after the blocking driver call returns.
    """
    for action in actions:
        _check_abort(abort_event)
        if action["type"] == "set_valve":
            valve = _device_handle(setup, action["valve"])
            valve.move_to_position(action["port"])
            _update_runtime_state(
                setup,
                action["valve"],
                {
                    "current_port": int(action["port"]),
                    "current_port_name": action.get("node"),
                },
            )
        elif action["type"] == "run_pump":
            pump = _device_handle(setup, action["pump"])
            if action["kind"] == "syringe_pump":
                if hasattr(pump, "can_run"):
                    approved, message = pump.can_run(
                        action["volume_ml"],
                        action["rate_ml_min"],
                        action["direction"],
                    )
                    if not approved:
                        raise CommandError(message)
                _update_runtime_state(
                    setup,
                    action["pump"],
                    {
                        "running": True,
                        "direction": action["direction"],
                        "target_volume_ml": float(action["volume_ml"]),
                    },
                )
                result = pump.run(action["volume_ml"], action["rate_ml_min"], action["direction"])
                if result == 0:
                    raise CommandError(
                        f"Syringe pump {action['pump']!r} rejected "
                        f"{action['direction']} {action['volume_ml']} mL"
                    )
                _check_abort(abort_event)
                synced_values = _sync_syringe_values(setup, action["pump"], pump)
                current_volume_ml = synced_values.get(
                    "current_volume_ml",
                    setup.nodes[action["pump"]].state.get("current_volume_ml", 0.0),
                )
                _update_runtime_state(
                    setup,
                    action["pump"],
                    {
                        "running": False,
                        "current_volume_ml": float(current_volume_ml),
                        "last_volume_ml": float(action["volume_ml"]),
                        "last_rate_ml_min": float(action["rate_ml_min"]),
                        "last_direction": action["direction"],
                    },
                )
            elif action["kind"] == "peristaltic_pump":
                _update_runtime_state(
                    setup,
                    action["pump"],
                    {
                        "running": True,
                        "direction": action["direction"],
                        "target_rpm": int(action["speed"]),
                        "current_rpm": int(action["speed"]),
                    },
                )
                try:
                    _execute_peristaltic_action(pump, action, abort_event=abort_event)
                    _check_abort(abort_event)
                    _update_runtime_state(
                        setup,
                        action["pump"],
                        {
                            "running": False,
                            "current_rpm": 0,
                            "last_speed": int(action["speed"]),
                            "last_volume_ml": float(action["volume_ml"]),
                            "last_direction": action["direction"],
                            "last_duration_sec": float(action["duration_sec"]),
                            "last_transfer_estimated": False,
                        },
                    )
                except CommandAborted as exc:
                    _update_runtime_state(
                        setup,
                        action["pump"],
                        {
                            "running": False,
                            "current_rpm": 0,
                            "last_speed": int(action["speed"]),
                            "last_volume_ml": float(exc.estimated_volume_ml or 0.0),
                            "last_direction": action["direction"],
                            "last_duration_sec": float(action["duration_sec"]),
                            "last_transfer_estimated": True,
                        },
                    )
                    raise
            else:
                raise CommandError(f"Unknown pump action kind {action['kind']!r}")

def _execute_peristaltic_action(
    pump: Any,
    action: dict[str, Any],
    *,
    abort_event: threading.Event | None = None,
) -> None:
    """Run a timed peristaltic action and stop the pump when the wait exits.

    On cancellation, raise CommandAborted with a flow-times-elapsed-time estimate
    in mL. The action must provide duration_sec, speed, cw, volume_ml, and rate_ml_min.
    """
    if "duration_sec" not in action:
        raise CommandError(
            "Peristaltic execution needs peristaltic_rate_ml_min to compute duration"
        )
    duration_sec = _validate_positive_float(action["duration_sec"], label="Transfer duration (s)")
    pump.Set_speed(
        Duration="Keep",
        Speed=action["speed"],
        ON=True,
        CW=action["cw"],
    )
    started_at = time.time()
    try:
        _abortable_sleep(duration_sec, abort_event=abort_event)
    except CommandAborted:
        elapsed = max(0.0, time.time() - started_at)
        estimated_volume_ml = min(
            float(action["volume_ml"]),
            max(0.0, (float(action["rate_ml_min"]) / 60.0) * elapsed),
        )
        raise CommandAborted(
            "Command interrupted by stop request",
            estimated_volume_ml=estimated_volume_ml,
        )
    finally:
        if hasattr(pump, "Stop"):
            pump.Stop()

def _device_handle(setup: exp_topology.SetupTopology, name: str) -> Any:
    """Return a named node's device object; raise CommandError when its handle is absent."""
    handle = setup.nodes[name].handle
    if handle is None:
        raise CommandError(f"Node {name!r} has no hardware handle")
    return handle

def _setup(
    topology: exp_topology.SetupTopology | None,
) -> exp_topology.SetupTopology:
    """Return the supplied topology, or build a fresh example topology when omitted."""
    return topology or exp_topology.example_topology()

def _known_volume(setup: exp_topology.SetupTopology, node_name: str) -> float:
    """Return a node's positive stored volume in mL; reject missing or empty inventories."""
    return _validate_volume(_node_volume(setup, node_name))

def _max_volume(setup: exp_topology.SetupTopology, node_name: str) -> float:
    """Read a node's positive max_volume_ml; raise CommandError if unavailable."""
    if node_name not in setup.nodes:
        raise CommandError(f"Unknown topology node: {node_name!r}")

    volume = setup.nodes[node_name].metadata.get("max_volume_ml")
    if volume is None:
        raise CommandError(
            f"Cannot infer max_volume for {node_name!r}; "
            "add 'max_volume_ml' to the topology node."
        )
    return _validate_volume(volume)

def _node_volume(setup: exp_topology.SetupTopology, node_name: str) -> float:
    """Read volume_ml as a float, allowing zero; reject unknown nodes or missing volumes."""
    if node_name not in setup.nodes:
        raise CommandError(f"Unknown topology node: {node_name!r}")

    volume = setup.nodes[node_name].metadata.get("volume_ml")
    if volume is None:
        raise CommandError(
            f"Cannot infer volume for {node_name!r}; pass ml explicitly or add "
            "'volume_ml' to the topology node."
        )
    return finite_number(volume, label=f"{node_name} volume (mL)", error_type=CommandError)

def _valve_port_name(
    setup: exp_topology.SetupTopology,
    valve_name: str,
    port: int,
) -> str | None:
    """Find the configured label for a numbered valve port, or return None."""
    for _neighbor, connection in setup._neighbors.get(valve_name, []):
        if connection.metadata.get("valve") != valve_name:
            continue
        if connection.metadata.get("port") == port:
            port_name = connection.metadata.get("port_name")
            if port_name is not None:
                return str(port_name)
    return None

def _hotplate_handle(
    hotplate: str | Any,
    topology: exp_topology.SetupTopology,
) -> Any:
    """Resolve a validated hotplate node name, or return a directly supplied device handle."""
    if isinstance(hotplate, str):
        _validate_hotplate_node(topology, hotplate)
        return _device_handle(topology, hotplate)
    return hotplate

def _validate_hotplate_node(
    setup: exp_topology.SetupTopology,
    hotplate: str,
) -> None:
    """Require an existing stirrer, magnetic_stirrer, or hotplate node."""
    if hotplate not in setup.nodes:
        raise CommandError(f"Unknown topology node: {hotplate!r}")
    if setup.nodes[hotplate].kind not in {"stirrer", "magnetic_stirrer", "hotplate"}:
        raise CommandError(
            f"Node {hotplate!r} must be a stirrer/magnetic_stirrer/hotplate, "
            f"not {setup.nodes[hotplate].kind!r}"
        )

def _reactor_hotplate_name(
    setup: exp_topology.SetupTopology,
    reactor: str,
) -> str:
    """Return the reactor's sole adjacent hotplate name; reject missing or ambiguous links."""
    if reactor not in setup.nodes:
        raise CommandError(f"Unknown topology node: {reactor!r}")
    if setup.nodes[reactor].kind != "reactor":
        raise CommandError(
            f"Node {reactor!r} must be a 'reactor', not {setup.nodes[reactor].kind!r}"
        )

    hotplates = [
        neighbor
        for neighbor, _connection in setup._neighbors.get(reactor, [])
        if setup.nodes[neighbor].kind in {"stirrer", "magnetic_stirrer", "hotplate"}
    ]
    if not hotplates:
        raise CommandError(f"Reactor {reactor!r} has no attached stirrer/hotplate")
    if len(hotplates) > 1:
        raise CommandError(
            f"Reactor {reactor!r} has multiple attached stirrer/hotplates: "
            f"{', '.join(hotplates)}"
        )
    return hotplates[0]

def _circulation_pump_handle(
    pump: str | Any,
    topology: exp_topology.SetupTopology | None,
) -> Any:
    """Resolve a peristaltic node name or accept a directly supplied circulation pump."""
    if isinstance(pump, str):
        setup = _setup(topology)
        if pump not in setup.nodes:
            raise CommandError(f"Unknown topology node: {pump!r}")
        if setup.nodes[pump].kind != "peristaltic_pump":
            raise CommandError(
                f"Circulation pump {pump!r} must be a 'peristaltic_pump', "
                f"not {setup.nodes[pump].kind!r}"
            )
        return _device_handle(setup, pump)
    return pump

def _circulation_direction(direction: str | bool) -> bool:
    """Convert CW/CCW or a Boolean direction into the driver's clockwise flag."""
    if isinstance(direction, bool):
        return direction

    normalized = _normalize_pump_direction(direction)
    return normalized == "CW"

def _validate_serial_cable_node(
    setup: exp_topology.SetupTopology,
    cable: str,
) -> None:
    """Require an existing node whose kind is serial_cable."""
    if cable not in setup.nodes:
        raise CommandError(f"Unknown topology node: {cable!r}")
    if setup.nodes[cable].kind != "serial_cable":
        raise CommandError(
            f"Node {cable!r} must be a 'serial_cable', not {setup.nodes[cable].kind!r}"
        )

def _sync_serial_cable_values(
    setup: exp_topology.SetupTopology,
    cable: str,
    handle: Any,
) -> dict[str, Any]:
    """Read available RTS/CTS signals, store them on the cable node, and return them."""
    values = _collect_serial_cable_values(handle)
    _update_runtime_state(setup, cable, values)
    return values

def _collect_serial_cable_values(handle: Any) -> dict[str, Any]:
    """Read RTS/CTS from attributes or legacy accessor methods, omitting failed reads."""
    values: dict[str, Any] = {}
    try:
        values["rts"] = bool(getattr(handle, "rts"))
    except Exception:
        try:
            values["rts"] = bool(handle.getRTS())
        except Exception:
            pass
    try:
        values["cts"] = bool(getattr(handle, "cts"))
    except Exception:
        try:
            values["cts"] = bool(handle.getCTS())
        except Exception:
            pass
    return values

def _validate_temperature(temp):
    """Convert a temperature in degrees Celsius to float and reject negative values."""
    temp_C = finite_number(temp, label="Temperature (C)", error_type=CommandError)
    if temp_C < 0:
        raise CommandError("Temperature must be equal or greater than 0.0 degC")
    return temp_C

def _sync_hotplate_values(
    setup: exp_topology.SetupTopology,
    hotplate: str | Any,
    plate: Any,
) -> dict[str, Any]:
    """Read hotplate fields into node state and metadata, returning the collected values.

    Return an empty dictionary when a direct handle is not registered in the topology.
    """
    node_name = hotplate if isinstance(hotplate, str) else _find_handle_node_name(setup, plate)
    if node_name is None:
        return {}

    values = _collect_hotplate_values(plate)
    _update_runtime_state(setup, node_name, values)
    return values

def _collect_hotplate_values(plate: Any) -> dict[str, Any]:
    """Collect readable temperature, speed, and activation attributes; omit failed reads."""
    fields = {
        "target_temperature": "target_temperature",
        "probe_temperature": "probe_temperature",
        "hotplate_sensor_temperature": "hotplate_sensor_temperature",
        "target_stir_rate": "target_stir_rate",
        "stir_rate": "stir_rate",
        "heating": "heating",
        "stirring": "stirring",
    }
    values: dict[str, Any] = {}
    for metadata_key, attribute_name in fields.items():
        try:
            values[metadata_key] = getattr(plate, attribute_name)
        except Exception:
            continue
    return values

def _sync_syringe_values(
    setup: exp_topology.SetupTopology,
    pump: str,
    handle: Any,
) -> dict[str, Any]:
    """Copy available syringe volume and cumulative delivery values into the named node."""
    values = _collect_syringe_values(handle)
    if values:
        _update_runtime_state(setup, pump, values)
    return values

def _collect_syringe_values(handle: Any) -> dict[str, Any]:
    """Collect syringe inventory, capacity, and DIS counters from supported handle attributes.
    """
    fields = {
        "current_volume_ml": ("position", "volume"),
        "max_volume_ml": ("max_vol",),
        "total_infused_ml": ("total_infused_ml",),
        "total_withdrawn_ml": ("total_withdrawn_ml",),
        "last_dis_response": ("last_dis_response",),
    }
    values: dict[str, Any] = {}
    for metadata_key, attribute_names in fields.items():
        for attribute_name in attribute_names:
            try:
                value = getattr(handle, attribute_name)
            except Exception:
                continue
            if value is not None:
                values[metadata_key] = value
                break
    return values

def _find_handle_node_name(
    setup: exp_topology.SetupTopology,
    handle: Any,
) -> str | None:
    """Return the first node holding this exact device object, or None if unregistered."""
    for name, node in setup.nodes.items():
        if node.handle is handle:
            return name
    return None

def _hotplate_logger(
    hotplate: str | Any,
    setup: exp_topology.SetupTopology,
    *,
    create_if_missing: bool = False,
    log_interval_s: float = 1.0,
    hardware_refresh_s: float = 10.0,
    save_folder: str | None = None,
    verbose: bool = False,
) -> DataLogger:
    """Resolve an attached logger, optionally constructing and registering one.

    The hotplate must belong to the topology. New logger construction creates files;
    existing loggers retain their configured intervals and output directory.
    """
    node_name: str | None
    if isinstance(hotplate, str):
        node_name = hotplate
        if node_name not in setup.nodes:
            raise CommandError(f"Unknown topology node: {node_name!r}")
        plate = _hotplate_handle(node_name, setup)
        node = setup.nodes[node_name]
    else:
        plate = hotplate
        node_name = _find_handle_node_name(setup, hotplate)
        if node_name is None:
            raise CommandError("Hotplate handle is not attached to a topology node")
        node = setup.nodes[node_name]

    logger = node.metadata.get("data_logger")
    if logger is None and create_if_missing:
        logger = DataLogger(
            plate_obj=plate,
            plate_name=node_name,
            timer=log_interval_s,
            hardware_refresh_s=hardware_refresh_s,
            save_folder=save_folder,
            on_update=lambda values: _update_runtime_state(setup, node_name, values),
            verbose=verbose,
        )
        node.metadata["data_logger"] = logger
        _update_runtime_state(
            setup,
            node_name,
            {
                "logging_active": False,
                "logging_paused": False,
                "log_interval_s": float(log_interval_s),
                "hardware_refresh_s": float(hardware_refresh_s),
                "log_file": str(logger.file_name),
                "logging_verbose": bool(verbose),
            },
        )
    if logger is None:
        raise CommandError(
            f"No data logger exists for {node_name!r}; call start_data_logging(...) first"
        )
    return logger

def _update_runtime_state(
    setup: exp_topology.SetupTopology,
    node_name: str,
    values: dict[str, Any],
) -> dict[str, Any]:
    """Merge values into a node's runtime state and metadata, returning the updated state."""
    return setup.update_node_state(node_name, values, mirror_to_metadata=True)

def _sync_circulation_state(
    setup: exp_topology.SetupTopology,
    pump: str | Any,
    values: dict[str, Any],
) -> dict[str, Any] | None:
    """Store circulation state for a name or registered handle; return None if unregistered.
    """
    if not isinstance(pump, str):
        node_name = _find_handle_node_name(setup, pump)
        if node_name is None:
            return None
    else:
        node_name = pump
    return _update_runtime_state(setup, node_name, values)

def _check_abort(abort_event: threading.Event | None) -> None:
    """Raise CommandAborted if the optional cancellation event has been set."""
    if abort_event is not None and abort_event.is_set():
        raise CommandAborted("Command interrupted by stop request")

def _abortable_sleep(
    seconds: float,
    *,
    abort_event: threading.Event | None = None,
    poll_s: float = 0.1,
) -> None:
    """Wait for seconds while checking cancellation at intervals of poll_s seconds."""
    remaining = finite_number(seconds, label="Wait duration (s)", error_type=CommandError)
    poll_s = _validate_positive_float(poll_s, label="Wait polling interval (s)")
    while remaining > 0:
        _check_abort(abort_event)
        step = min(poll_s, remaining)
        time.sleep(step)
        remaining -= step

def _validate_pump_node(
    setup: exp_topology.SetupTopology,
    pump: str,
    *,
    expected_kind: str | None = None,
) -> None:
    """Require a named node and, when supplied, its expected pump kind."""
    if pump not in setup.nodes:
        raise CommandError(f"Unknown topology node: {pump!r}")
    if expected_kind is not None and setup.nodes[pump].kind != expected_kind:
        raise CommandError(
            f"Pump {pump!r} must be a {expected_kind!r}, not {setup.nodes[pump].kind!r}"
        )

def _normalize_manual_pump_direction(direction: str | bool) -> str:
    """Normalize CW/CCW or True/False into a CW/CCW string for manual pump commands."""
    if isinstance(direction, bool):
        return "CW" if direction else "CCW"
    return _normalize_pump_direction(direction)

def _normalize_syringe_direction(direction: str) -> str:
    """Normalize withdrawal WDR or infusion INF; reject other direction strings."""
    normalized = str(direction).upper()
    if normalized not in {"WDR", "INF"}:
        raise CommandError(
            f"Syringe pump direction must be 'WDR' or 'INF', got {direction!r}"
        )
    return normalized

def _validate_peristaltic_duration(duration: float | str) -> float | str:
    """Accept a positive duration in seconds or the continuous-operation sentinel Keep."""
    if isinstance(duration, str):
        if duration != "Keep":
            raise CommandError("Peristaltic pump duration must be a number or 'Keep'")
        return duration
    target_duration = finite_number(duration, label="Pump duration (s)", error_type=CommandError)
    if target_duration <= 0:
        raise CommandError("Peristaltic pump duration must be greater than 0")
    return target_duration

def _validate_positive_int(value: int, *, label: str) -> int:
    """Require a positive integer, using label to identify invalid input in CommandError."""
    if not isinstance(value, int) or value <= 0:
        raise CommandError(f"{label} must be a positive integer")
    return value

def _resolve_peristaltic_flow(
    setup: exp_topology.SetupTopology,
    pump_name: str,
    *,
    direction: str,
    rpm: int | None,
    rate_ml_min: float | None,
) -> tuple[int, float]:
    """Return rpm and mL/min from explicit inputs or direction-specific linear calibration.

    Calibration metadata is CW_flow or CCW_flow, containing (reference rpm, mL/min).
    If both inputs and calibration are absent, return the legacy defaults 999 rpm
    and 120 mL/min; these are assumptions, not measured calibration.
    """
    calibration = _peristaltic_calibration(setup, pump_name, direction)

    if rpm is not None and rate_ml_min is not None:
        return _validate_positive_int(rpm, label="Peristaltic pump rpm"), _validate_positive_float(
            rate_ml_min, label="Peristaltic pump rate_ml_min"
        )

    if calibration is not None:
        ref_rpm, ref_rate = calibration
        if rpm is not None:
            target_rpm = _validate_positive_int(rpm, label="Peristaltic pump rpm")
            target_rate = ref_rate * (target_rpm / ref_rpm)
            return target_rpm, float(target_rate)
        if rate_ml_min is not None:
            target_rate = _validate_positive_float(rate_ml_min, label="Peristaltic pump rate_ml_min")
            target_rpm = int(round(ref_rpm * (target_rate / ref_rate)))
            return _validate_positive_int(target_rpm, label="Peristaltic pump rpm"), target_rate
        return ref_rpm, ref_rate

    if rpm is None and rate_ml_min is None:
        return 999, 120.0
    if rpm is None:
        raise CommandError(
            f"Cannot infer rpm for {pump_name!r} in direction {direction!r}; "
            "pass rpm explicitly or add calibration like 'CW_flow': (rpm, ml_min)."
        )
    if rate_ml_min is None:
        raise CommandError(
            f"Cannot infer rate_ml_min for {pump_name!r} in direction {direction!r}; "
            "pass rate_ml_min explicitly or add calibration like 'CW_flow': (rpm, ml_min)."
        )
    raise CommandError("Could not resolve peristaltic flow settings")

def _peristaltic_calibration(
    setup: exp_topology.SetupTopology,
    pump_name: str,
    direction: str,
) -> tuple[int, float] | None:
    """Return a validated (rpm, mL/min) pair from CW_flow or CCW_flow, or None."""
    node = setup.nodes[pump_name]
    key = f"{direction}_flow"
    raw_value = node.metadata.get(key)
    if raw_value is None:
        return None
    if not isinstance(raw_value, (tuple, list)) or len(raw_value) != 2:
        raise CommandError(
            f"{pump_name!r} metadata {key!r} must be a 2-item tuple/list like (900, 100)"
        )

    ref_rpm = _validate_positive_int(int(finite_number(raw_value[0], label=f"{pump_name} calibration rpm", error_type=CommandError)), label=f"{pump_name} {key} rpm")
    ref_rate = _validate_positive_float(float(raw_value[1]), label=f"{pump_name} {key} rate_ml_min")
    return ref_rpm, ref_rate

def _validate_positive_float(value: float, *, label: str) -> float:
    """Convert to float and reject nonpositive values, naming label in the error."""
    target_value = finite_number(value, label=label, error_type=CommandError)
    if target_value <= 0:
        raise CommandError(f"{label} must be greater than 0")
    return target_value


##### reactor interaction #####
def fill_reactor(
    source: str,
    ml: float,
    *,
    reactor: str = "reactor",
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = False,
    update_volumes: bool = True,
    syringe_rate_ml_min: float = 100.0,
    peristaltic_rate_ml_min: float | None = None,
    peristaltic_speed: int | None = None,
    abort_event: threading.Event | None = None,
) -> LiquidMovePlan:
    """Plan or execute transfer of ml from a named source into the reactor.

    Return a LiquidMovePlan. Execution and inventory flags follow move_liquid:
    execute=False still updates stored volumes unless update_volumes=False.
    """

    setup = _setup(topology)
    return move_liquid(
        source,
        reactor,
        ml,
        topology=setup,
        execute=execute,
        update_volumes=update_volumes,
        syringe_rate_ml_min=syringe_rate_ml_min,
        peristaltic_rate_ml_min=peristaltic_rate_ml_min,
        peristaltic_speed=peristaltic_speed,
        abort_event=abort_event,
    )

def empty_reactor(
    *,
    reactor: str = "reactor",
    destination: str = "waste",
    ml: float | None = None,
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = False,
    update_volumes: bool = True,
    syringe_rate_ml_min: float = 100.0,
    peristaltic_rate_ml_min: float | None = None,
    peristaltic_speed: int | None = None,
    abort_event: threading.Event | None = None,
) -> LiquidMovePlan:
    """Plan or execute withdrawal from a reactor into a named destination.

    Use ml in mL, or omit it to withdraw the full known positive reactor inventory.
    Return a LiquidMovePlan; execution and volume updates follow move_liquid.
    """

    setup = _setup(topology)
    sample_volume = _known_volume(setup, reactor) if ml is None else _validate_volume(ml)
    return move_liquid(
        reactor,
        destination,
        sample_volume,
        topology=setup,
        execute=execute,
        update_volumes=update_volumes,
        syringe_rate_ml_min=syringe_rate_ml_min,
        peristaltic_rate_ml_min=peristaltic_rate_ml_min,
        peristaltic_speed=peristaltic_speed,
        abort_event=abort_event,
    )

def cleaning(
    reactor: str = "reactor",
    cycles: int = 1,
    *,
    topology: exp_topology.SetupTopology | None = None,
    water_source: str = "water",
    waste_destination: str = "waste",
    fill_volume_ml: float | None = None,
    fill_fraction: float = 0.5,
    wait_seconds: float = 30,
    execute: bool = False,
    update_volumes: bool = True,
    syringe_rate_ml_min: float = 100.0,
    peristaltic_rate_ml_min: float | None = None,
    peristaltic_speed: int | None = None,
    stir_rpm: int | None = 500,
    abort_event: threading.Event | None = None,
) -> list[LiquidMovePlan]:
    """Run repeated reactor draining, rinsing, waiting, and draining steps.

    Return the ordered LiquidMovePlan objects. Use fill_volume_ml explicitly or
    fill_fraction times reactor capacity. With execute=True, stir_rpm enables
    stirring for the procedure; None disables it. wait_seconds is applied even
    when execute=False. Stored volumes update by default and determine later
    draining steps, so disabling updates does not simulate an evolving inventory.
    Cancellation raises CommandAborted; stirring started here is stopped on exit.
    """

    if not isinstance(cycles, int) or cycles < 1:
        raise CommandError("Cleaning cycles must be an integer greater than 0")
    fill_fraction = _validate_positive_float(fill_fraction, label="Cleaning fill fraction")
    wait_seconds = finite_number(wait_seconds, label="Cleaning wait (s)", error_type=CommandError)
    if wait_seconds < 0:
        raise CommandError("Cleaning wait must be 0 seconds or greater")
    if fill_fraction <= 0:
        raise CommandError("fill_fraction must be greater than 0")

    setup = _setup(topology)
    rinse_volume = (
        _validate_volume(fill_volume_ml)
        if fill_volume_ml is not None
        else _max_volume(setup, reactor) * float(fill_fraction)
    )
    _validate_volume(rinse_volume)
    if stir_rpm is not None:
        _validate_positive_int(stir_rpm, label="Cleaning stir_rpm")

    plans: list[LiquidMovePlan] = []
    stirring_started = False
    try:
        if execute and stir_rpm is not None:
            stir_reactor(stir_rpm, reactor=reactor, topology=setup)
            stirring_started = True

        for _cycle in range(cycles):
            _check_abort(abort_event)
            if _node_volume(setup, reactor) > 0:
                plans.append(
                    empty_reactor(
                        reactor=reactor,
                        destination=waste_destination,
                        topology=setup,
                        execute=execute,
                        update_volumes=update_volumes,
                        syringe_rate_ml_min=syringe_rate_ml_min,
                        peristaltic_rate_ml_min=peristaltic_rate_ml_min,
                        peristaltic_speed=peristaltic_speed,
                        abort_event=abort_event,
                    )
                )

            _check_abort(abort_event)
            plans.append(
                fill_reactor(
                    water_source,
                    rinse_volume,
                    reactor=reactor,
                    topology=setup,
                    execute=execute,
                    update_volumes=update_volumes,
                    syringe_rate_ml_min=syringe_rate_ml_min,
                    peristaltic_rate_ml_min=peristaltic_rate_ml_min,
                    peristaltic_speed=peristaltic_speed,
                    abort_event=abort_event,
                )
            )
            if wait_seconds > 0:
                _abortable_sleep(wait_seconds, abort_event=abort_event)

            _check_abort(abort_event)
            plans.append(
                empty_reactor(
                    reactor=reactor,
                    destination=waste_destination,
                    topology=setup,
                    execute=execute,
                    update_volumes=update_volumes,
                    syringe_rate_ml_min=syringe_rate_ml_min,
                    peristaltic_rate_ml_min=peristaltic_rate_ml_min,
                    peristaltic_speed=peristaltic_speed,
                    abort_event=abort_event,
                )
            )
    finally:
        if stirring_started:
            stop_reactor_stirring(reactor=reactor, topology=setup)

    return plans

def heat_reactor(
    temp: float,
    *,
    reactor: str = "reactor",
    topology: exp_topology.SetupTopology | None = None,
    wait_for_temp: bool = False,
    tolerance: float = 1,
    wait_until_stable: bool = False,
    stable_timeout: float = 60,
) -> Any:
    """Start the sole hotplate attached to reactor at temp degrees Celsius.

    Resolve the hotplate through the topology and return its handle. Wait options
    and tolerance are forwarded to start_heating; this command acts immediately.
    """
    setup = _setup(topology)
    hotplate = _reactor_hotplate_name(setup, reactor)
    return start_heating(
        temp,
        hotplate=hotplate,
        topology=setup,
        wait_for_temp=wait_for_temp,
        tolerance=tolerance,
        wait_until_stable=wait_until_stable,
        stable_timeout=stable_timeout,
    )

def stop_reactor_heating(
    reactor: str = "reactor",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> Any:
    """Stop heating on the reactor's sole attached hotplate and return its handle."""
    setup = _setup(topology)
    hotplate = _reactor_hotplate_name(setup, reactor)
    return stop_heating(hotplate=hotplate, topology=setup)

def stir_reactor(
    rpm: int,
    *,
    reactor: str = "reactor",
    topology: exp_topology.SetupTopology | None = None,
    wait_for_rpm: bool = False,
    tolerance: int = 50,
) -> Any:
    """Start the reactor's attached stirrer at rpm and return its handle.

    Optionally wait for the measured speed within tolerance rpm, as in start_stirring.
    """
    setup = _setup(topology)
    hotplate = _reactor_hotplate_name(setup, reactor)
    return start_stirring(
        rpm,
        hotplate=hotplate,
        topology=setup,
        wait_for_rpm=wait_for_rpm,
        tolerance=tolerance,
    )

def stop_reactor_stirring(
    reactor: str = "reactor",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> Any:
    """Stop stirring on the reactor's sole attached hotplate and return its handle."""
    setup = _setup(topology)
    hotplate = _reactor_hotplate_name(setup, reactor)
    return stop_stirring(hotplate=hotplate, topology=setup)


##### peristaltic pump interaction #####
def move_liquid(
    source: str,
    destination: str,
    ml: float,
    *,
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = False,
    update_volumes: bool = True,
    syringe_rate_ml_min: float = 100.0,
    peristaltic_rate_ml_min: float | None = None,
    peristaltic_speed: int | None = None,
    abort_event: threading.Event | None = None,
) -> LiquidMovePlan:
    """Plan and optionally execute a transfer between named topology nodes.

    Args:
        source: Name of the source node.
        destination: Name of the receiving node.
        ml: Positive transfer volume in mL.
        topology: Setup containing connections, inventory metadata, and device
            handles. Omission creates a fresh example setup without hardware.
        execute: Call valve and pump handles when True; otherwise only plan.
        update_volumes: Apply inventory changes even when execute is False.
            Set False together with execute=False for an inspection-only plan.
        syringe_rate_ml_min: Requested syringe flow in mL/min; the driver may cap it.
        peristaltic_rate_ml_min: Flow in mL/min used to calculate transfer time.
        peristaltic_speed: Pump speed in rpm. Missing speed or flow is resolved
            from direction-specific calibration where available; see
            _resolve_peristaltic_flow for the legacy fallback.
        abort_event: Optional cooperative cancellation event.

    Returns:
        LiquidMovePlan containing the route, device actions, and inventory deltas.

    Raises:
        CommandError: Invalid volume, unsupported pump route, or inventory conflict.
        exp_topology.TopologyError: A node or valid physical route is unavailable.
        CommandAborted: Cancellation was requested. An interrupted peristaltic
            transfer may apply an estimated partial inventory change.

    Example:
        plan = move_liquid("water", "reactor", 5, topology=setup,
                           execute=False, update_volumes=False)
        print(plan.as_path())
    """

    setup = _setup(topology)
    volume_ml = _validate_volume(ml)
    route = setup.find_path(source, destination)
    plan = _plan_liquid_move(
        setup=setup,
        route=route,
        volume_ml=volume_ml,
        syringe_rate_ml_min=syringe_rate_ml_min,
        peristaltic_rate_ml_min=peristaltic_rate_ml_min,
        peristaltic_speed=peristaltic_speed,
    )

    _validate_volume_changes(setup, plan.volume_changes)
    active_transfer_id: int | None = None
    try:
        if execute:
            active_transfer_id = setup.begin_liquid_transfer(route, volume_ml)
            try:
                _execute_actions(setup, plan.actions, abort_event=abort_event)
            finally:
                setup.end_liquid_transfer(active_transfer_id)
        _check_abort(abort_event)
        if update_volumes:
            _apply_volume_changes(setup, plan.volume_changes, volume_status="confirmed")
    except CommandAborted as exc:
        estimated_volume_ml = getattr(exc, "estimated_volume_ml", None)
        if (
            update_volumes
            and estimated_volume_ml is not None
            and estimated_volume_ml > 0
        ):
            partial_changes = tuple(_volume_changes(route.source, route.destination, estimated_volume_ml))
            _apply_volume_changes(setup, partial_changes, volume_status="estimated")
        raise

    return plan

def start_circulation(
    *,
    pump: str | Any = "circulation_pump",
    topology: exp_topology.SetupTopology | None = None,
    direction: str | bool = "CW",
    duration_hours: float = 1 / 60,
    max_rpm: int = 700,
    min_rpm: int = 300,
    step_rpm: int = 200,
    plateau_time_s: float = 30,
    ramp_time_s: float = 10,
) -> Any:
    """Start a background speed cycle on a dedicated peristaltic pump and return its handle.

    Accept a topology name or direct handle. direction is CW/CCW or a clockwise
    Boolean; duration_hours is in hours, plateau_time_s and ramp_time_s in seconds,
    and speed limits/steps in rpm. Update registered pump state without changing
    endpoint inventories. Use pause_circulation, resume_circulation, and
    stop_circulation to control the worker.
    """
    setup = _setup(topology)
    circulation_pump = _circulation_pump_handle(pump, setup)
    direction_bool = _circulation_direction(direction)
    timer_hours = _validate_positive_float(duration_hours, label="Circulation duration (hours)")
    long_step = _validate_positive_float(plateau_time_s, label="Plateau duration (s)")
    short_step = _validate_positive_float(ramp_time_s, label="Ramp duration (s)")

    if timer_hours <= 0:
        raise CommandError("Circulation duration_hours must be greater than 0")
    max_rpm = _validate_positive_int(max_rpm, label="Maximum circulation rpm")
    min_rpm = _validate_positive_int(min_rpm, label="Minimum circulation rpm")
    step_rpm = _validate_positive_int(step_rpm, label="Circulation step rpm")
    if max_rpm <= 0 or min_rpm <= 0:
        raise CommandError("Circulation rpm values must be greater than 0")
    if min_rpm > max_rpm:
        raise CommandError("min_rpm cannot be greater than max_rpm")
    if step_rpm <= 0:
        raise CommandError("step_rpm must be greater than 0")
    if long_step <= 0 or short_step <= 0:
        raise CommandError("Circulation time steps must be greater than 0")

    circulation_pump.variable_rpm_thread(
        direction=direction_bool,
        timer=timer_hours,
        time_step_long=long_step,
        time_step_short=short_step,
        speed_max=max_rpm,
        speed_min=min_rpm,
        speed_step=step_rpm,
    )
    _sync_circulation_state(
        setup,
        pump,
        {
            "running": True,
            "paused": False,
            "direction": "CW" if direction_bool else "CCW",
            "min_rpm": int(min_rpm),
            "max_rpm": int(max_rpm),
            "target_rpm": int(max_rpm),
            "step_rpm": int(step_rpm),
            "plateau_time_s": long_step,
            "ramp_time_s": short_step,
            "duration_hours": timer_hours,
        },
    )
    return circulation_pump

def pause_circulation(
    pump: str | Any = "circulation_pump",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> Any:
    """Pause the pump's speed-cycle worker, synchronize its paused state, and return the handle.
    """
    setup = _setup(topology)
    circulation_pump = _circulation_pump_handle(pump, setup)
    circulation_pump.pause_variable_rpm()
    _sync_circulation_state(setup, pump, {"running": True, "paused": True})
    return circulation_pump

def resume_circulation(
    pump: str | Any = "circulation_pump",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> Any:
    """Resume a paused speed-cycle worker, synchronize state, and return the pump handle."""
    setup = _setup(topology)
    circulation_pump = _circulation_pump_handle(pump, setup)
    circulation_pump.resume_variable_rpm()
    _sync_circulation_state(setup, pump, {"running": True, "paused": False})
    return circulation_pump

def stop_circulation(
    pump: str | Any = "circulation_pump",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> Any:
    """Stop and join the speed-cycle worker, clear running state, and return the pump handle.
    """
    setup = _setup(topology)
    circulation_pump = _circulation_pump_handle(pump, setup)
    circulation_pump.stop_variable_rpm()
    _sync_circulation_state(
        setup,
        pump,
        {
            "running": False,
            "paused": False,
            "current_rpm": 0,
            "target_rpm": 0,
        },
    )
    return circulation_pump

def run_peristaltic_pump(
    *,
    pump: str = "pump1",
    rpm: int | None = None,
    rate_ml_min: float | None = None,
    direction: str | bool = "CW",
    duration: float | str = "Keep",
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = True,
) -> dict[str, Any]:
    """Issue a direct pump command and return its resolved settings and stored state.

    Use a topology pump name, rpm and/or calibrated rate_ml_min, and CW/CCW or a
    Boolean direction. duration is seconds or Keep for continuous operation.
    execute=False skips hardware but still updates state; endpoint inventories
    are not tracked. A finite duration may block in the driver.
    """
    setup = _setup(topology)
    _validate_pump_node(setup, pump, expected_kind="peristaltic_pump")
    pump_handle = _device_handle(setup, pump) if execute else None
    target_duration = _validate_peristaltic_duration(duration)
    normalized_direction = _normalize_manual_pump_direction(direction)
    calibration = _peristaltic_calibration(setup, pump, normalized_direction)
    if rpm is not None:
        target_rpm = _validate_positive_int(rpm, label="Peristaltic pump rpm")
        if rate_ml_min is not None:
            target_rate = _validate_positive_float(rate_ml_min, label="Peristaltic pump rate_ml_min")
        elif calibration is not None:
            ref_rpm, ref_rate = calibration
            target_rate = float(ref_rate * (target_rpm / ref_rpm))
        else:
            target_rate = None
    elif rate_ml_min is not None:
        target_rpm, target_rate = _resolve_peristaltic_flow(
            setup,
            pump,
            direction=normalized_direction,
            rpm=None,
            rate_ml_min=rate_ml_min,
        )
    else:
        target_rpm, target_rate = _resolve_peristaltic_flow(
            setup,
            pump,
            direction=normalized_direction,
            rpm=None,
            rate_ml_min=None,
        )

    if execute:
        pump_handle.Set_speed(
            Duration=target_duration,
            Speed=target_rpm,
            ON=True,
            CW=normalized_direction == "CW",
        )

    state_payload = {
        "running": True,
        "direction": normalized_direction,
        "current_rpm": target_rpm,
        "target_rpm": target_rpm,
        "last_duration": target_duration,
    }
    if target_rate is not None:
        state_payload["current_rate_ml_min"] = target_rate
        state_payload["target_rate_ml_min"] = target_rate
    state = _update_runtime_state(setup, pump, state_payload)
    return {
        "pump": pump,
        "kind": "peristaltic_pump",
        "rpm": target_rpm,
        "rate_ml_min": target_rate,
        "direction": normalized_direction,
        "duration": target_duration,
        "executed": execute,
        "state": state,
    }

def stop_peristaltic_pump(
    *,
    pump: str = "pump1",
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = True,
) -> dict[str, Any]:
    """Stop a named peristaltic pump and return its command summary and updated state.

    execute=False updates only stored running, speed, and flow fields.
    """
    setup = _setup(topology)
    _validate_pump_node(setup, pump, expected_kind="peristaltic_pump")
    pump_handle = _device_handle(setup, pump) if execute else None
    if execute:
        pump_handle.Stop()

    state = _update_runtime_state(
        setup,
        pump,
        {
            "running": False,
            "current_rpm": 0,
            "target_rpm": 0,
            "current_rate_ml_min": 0.0,
            "target_rate_ml_min": 0.0,
        },
    )
    return {
        "pump": pump,
        "kind": "peristaltic_pump",
        "executed": execute,
        "state": state,
    }


##### syringe pump interaction #####
def run_syringe_pump(
    *,
    pump: str = "pump1",
    volume_ml: float,
    rate_ml_min: float,
    direction: str = "WDR",
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = True,
) -> dict[str, Any]:
    """Withdraw (WDR) or infuse (INF) volume_ml at rate_ml_min on a named syringe pump.

    Return command settings and the resulting syringe state. execute=True calls
    the blocking driver and its capacity check when available. execute=False
    updates the modeled syringe inventory only; endpoint volumes are not updated.
    """
    setup = _setup(topology)
    _validate_pump_node(setup, pump, expected_kind="syringe_pump")
    pump_handle = _device_handle(setup, pump) if execute else None
    target_volume = _validate_volume(volume_ml)
    target_rate = _validate_positive_float(rate_ml_min, label="Syringe rate (mL/min)")
    if target_rate <= 0:
        raise CommandError("Syringe pump rate_ml_min must be greater than 0")
    normalized_direction = _normalize_syringe_direction(direction)

    if execute:
        if hasattr(pump_handle, "can_run"):
            approved, message = pump_handle.can_run(
                target_volume,
                target_rate,
                normalized_direction,
            )
            if not approved:
                raise CommandError(message)
        result = pump_handle.run(target_volume, target_rate, normalized_direction)
        if result == 0:
            raise CommandError(
                f"Syringe pump {pump!r} rejected "
                f"{normalized_direction} {target_volume} mL"
            )
        synced_values = _sync_syringe_values(setup, pump, pump_handle)
        current_volume = float(
            synced_values.get(
                "current_volume_ml",
                setup.nodes[pump].state.get("current_volume_ml", 0.0),
            )
        )
    else:
        current_volume = float(setup.nodes[pump].state.get("current_volume_ml", 0.0))
        if normalized_direction == "WDR":
            current_volume += target_volume
        else:
            current_volume = max(0.0, current_volume - target_volume)

    state = _update_runtime_state(
        setup,
        pump,
        {
            "running": False,
            "direction": normalized_direction,
            "current_volume_ml": current_volume,
            "target_volume_ml": target_volume,
            "last_rate_ml_min": target_rate,
            "last_direction": normalized_direction,
        },
    )
    return {
        "pump": pump,
        "kind": "syringe_pump",
        "volume_ml": target_volume,
        "rate_ml_min": target_rate,
        "direction": normalized_direction,
        "executed": execute,
        "state": state,
    }

def stop_syringe_pump(
    *,
    pump: str = "pump1",
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = True,
) -> dict[str, Any]:
    """Send a stop command to a named syringe pump and return its updated state summary.

    execute=False updates stored state only; this does not reconcile partial volumes.
    """
    setup = _setup(topology)
    _validate_pump_node(setup, pump, expected_kind="syringe_pump")
    pump_handle = _device_handle(setup, pump) if execute else None
    if execute:
        pump_handle.stop()

    state = _update_runtime_state(
        setup,
        pump,
        {
            "running": False,
            "target_volume_ml": 0.0,
        },
    )
    return {
        "pump": pump,
        "kind": "syringe_pump",
        "executed": execute,
        "state": state,
    }


##### hotplate interaction #####
def start_heating(
    temp: float,
    *,
    hotplate: str | Any = "stirring_plate",
    topology: exp_topology.SetupTopology | None = None,
    wait_for_temp: bool = False,
    tolerance: float = 1,
    wait_until_stable: bool = False,
    stable_timeout: float = 60,
) -> Any:
    """Start a named or directly supplied hotplate at temp degrees Celsius; return its handle.

    With wait_for_temp, block until within tolerance degrees of the target.
    wait_until_stable additionally calls the optional driver stability method with
    stable_timeout seconds. Unsupported methods raise CommandError. Refresh
    registered node values after the operation; heating remains enabled on return.
    """
    setup = _setup(topology)
    plate = _hotplate_handle(hotplate, setup)
    target_temp = _validate_temperature(temp)
    tolerance = finite_number(tolerance, label="Temperature tolerance", error_type=CommandError)
    stable_timeout = finite_number(stable_timeout, label="Stability timeout (s)", error_type=CommandError)
    if tolerance < 0 or stable_timeout < 0:
        raise CommandError("Temperature tolerance and stability timeout must be nonnegative")

    if wait_for_temp:
        if not hasattr(plate, "wait_for_temperature"):
            raise CommandError(
                f"Hotplate {hotplate!r} does not support wait_for_temperature"
            )
        plate.wait_for_temperature(target_temp, tolerance=tolerance)
    else:
        if not hasattr(plate, "start_heating"):
            raise CommandError(f"Hotplate {hotplate!r} does not support start_heating")
        plate.start_heating(target_temp)

    if wait_until_stable:
        if not hasattr(plate, "wait_until_temperature_stable"):
            raise CommandError(
                f"Hotplate {hotplate!r} does not support wait_until_temperature_stable"
            )
        plate.wait_until_temperature_stable(time_out=stable_timeout)

    _sync_hotplate_values(setup, hotplate, plate)
    return plate

def heat_for_time(
    temp: float,
    duration: float,
    *,
    hotplate: str | Any = "stirring_plate",
    topology: exp_topology.SetupTopology | None = None,
    wait_for_temp: bool = False,
    tolerance: float = 1,
    wait_until_stable: bool = False,
    stable_timeout: float = 60,
) -> Any:
    """Start heating, wait duration seconds, then stop and return the hotplate handle.

    The hold begins after start_heating and any requested target/stability wait.
    The hold is blocking. A finite, nonnegative duration is validated before
    heating starts. The finally-based shutdown covers the hold, not startup failures.
    """

    hold_time = finite_number(duration, label="Heating duration (s)", error_type=CommandError)
    if hold_time < 0:
        raise CommandError("Heating duration must be 0 seconds or greater")

    plate = start_heating(
        temp,
        hotplate=hotplate,
        topology=topology,
        wait_for_temp=wait_for_temp,
        tolerance=tolerance,
        wait_until_stable=wait_until_stable,
        stable_timeout=stable_timeout,
    )

    try:
        time.sleep(hold_time)
    finally:
        plate.stop_heating()
        _sync_hotplate_values(_setup(topology), hotplate, plate)

    return plate

def stop_heating(
    hotplate: str | Any = "stirring_plate",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> Any:
    """Stop heating on a node name or direct handle, refresh registered state, and return the handle.
    """
    setup = _setup(topology)
    plate = _hotplate_handle(hotplate, setup)
    if not hasattr(plate, "stop_heating"):
        raise CommandError(f"Hotplate {hotplate!r} does not support stop_heating")
    plate.stop_heating()
    _sync_hotplate_values(setup, hotplate, plate)
    return plate

def start_stirring(
    rpm: int,
    *,
    hotplate: str | Any = "stirring_plate",
    topology: exp_topology.SetupTopology | None = None,
    wait_for_rpm: bool = False,
    tolerance: int = 50,
) -> Any:
    """Start a named or directly supplied stirrer at a positive integer rpm.

    Optionally block until the measured rate is within tolerance rpm. Return the
    handle after refreshing registered node state; stirring remains enabled.
    """
    setup = _setup(topology)
    plate = _hotplate_handle(hotplate, setup)
    if not isinstance(rpm, int) or rpm <= 0:
        raise CommandError("Stirring rpm must be a positive integer")

    tolerance = finite_number(tolerance, label="Stirring tolerance (rpm)", error_type=CommandError)
    if tolerance < 0:
        raise CommandError("Stirring tolerance must be nonnegative")
    if wait_for_rpm:
        if not hasattr(plate, "wait_for_stir"):
            raise CommandError(f"Hotplate {hotplate!r} does not support wait_for_stir")
        plate.wait_for_stir(rpm, tolerance=tolerance)
    else:
        if not hasattr(plate, "start_stirring"):
            raise CommandError(f"Hotplate {hotplate!r} does not support start_stirring")
        plate.start_stirring(rpm)

    _sync_hotplate_values(setup, hotplate, plate)
    return plate

def stop_stirring(
    hotplate: str | Any = "stirring_plate",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> Any:
    """Stop stirring on a node name or direct handle, refresh registered state, and return the handle.
    """
    setup = _setup(topology)
    plate = _hotplate_handle(hotplate, setup)
    if not hasattr(plate, "stop_stirring"):
        raise CommandError(f"Hotplate {hotplate!r} does not support stop_stirring")
    plate.stop_stirring()
    _sync_hotplate_values(setup, hotplate, plate)
    return plate

def read_hotplate_values(
    hotplate: str | Any = "stirring_plate",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> dict[str, Any]:
    """Read supported hotplate attributes and return values synchronized into the topology.

    Temperatures are in degrees Celsius and speeds in rpm. Failed attributes are
    omitted; an unregistered direct handle yields an empty dictionary.
    """
    setup = _setup(topology)
    plate = _hotplate_handle(hotplate, setup)
    return _sync_hotplate_values(setup, hotplate, plate)


##### data logger interaction #####
def start_data_logging(
    *,
    hotplate: str | Any = "stirring_plate",
    topology: exp_topology.SetupTopology | None = None,
    log_interval_s: float = 1.0,
    hardware_refresh_s: float = 10.0,
    save_folder: str | None = None,
    verbose: bool = False,
) -> DataLogger:
    """Start or reuse the hotplate's background DataLogger and return it.

    The name or handle must be registered in topology. For a new logger, intervals
    are seconds and save_folder selects its output directory; file headers are
    created immediately. Existing loggers retain their original configuration.
    """
    setup = _setup(topology)
    node_name = hotplate if isinstance(hotplate, str) else _find_handle_node_name(setup, hotplate)
    logger = _hotplate_logger(
        hotplate,
        setup,
        create_if_missing=True,
        log_interval_s=log_interval_s,
        hardware_refresh_s=hardware_refresh_s,
        save_folder=save_folder,
        verbose=verbose,
    )
    logger.start()
    if node_name is not None:
        _update_runtime_state(
            setup,
            node_name,
            {"logging_active": True, "logging_paused": False},
        )
    return logger

def attach_data_logger(
    logger: DataLogger | None = None,
    *,
    hotplate: str | Any = "stirring_plate",
    topology: exp_topology.SetupTopology | None = None,
    log_interval_s: float = 1.0,
    hardware_refresh_s: float = 10.0,
    save_folder: str | None = None,
    verbose: bool = False,
) -> DataLogger:
    """Attach and return a DataLogger without starting a new logging worker.

    Accept a registered hotplate name or handle. If logger is omitted, construct
    one using the interval settings in seconds and save_folder, creating its files.
    For a supplied logger, replace on_update with topology-state synchronization
    and preserve the logger's existing active state and other configuration.
    """

    setup = _setup(topology)
    if isinstance(hotplate, str):
        node_name = hotplate
        if node_name not in setup.nodes:
            raise CommandError(f"Unknown topology node: {node_name!r}")
        plate = _hotplate_handle(node_name, setup)
    else:
        plate = hotplate
        node_name = _find_handle_node_name(setup, hotplate)
        if node_name is None:
            raise CommandError("Hotplate handle is not attached to a topology node")

    node = setup.nodes[node_name]
    if logger is None:
        logger = DataLogger(
            plate_obj=plate,
            plate_name=node_name,
            timer=log_interval_s,
            hardware_refresh_s=hardware_refresh_s,
            save_folder=save_folder,
            on_update=lambda values: _update_runtime_state(setup, node_name, values),
            verbose=verbose,
        )
    else:
        logger.on_update = lambda values: _update_runtime_state(setup, node_name, values)

    node.metadata["data_logger"] = logger
    _update_runtime_state(
        setup,
        node_name,
        {
            "logging_active": bool(logger.active),
            "logging_paused": bool(logger.paused),
            "log_interval_s": float(logger.timer),
            "hardware_refresh_s": float(logger.hardware_refresh_s),
            "log_file": str(logger.file_name),
            "logging_verbose": bool(getattr(logger, "verbose", False)),
        },
    )
    return logger

def pause_data_logging(
    hotplate: str | Any = "stirring_plate",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> DataLogger:
    """Pause an existing hotplate logger, update node logging state, and return the logger."""
    setup = _setup(topology)
    node_name = hotplate if isinstance(hotplate, str) else _find_handle_node_name(setup, hotplate)
    logger = _hotplate_logger(hotplate, setup)
    logger.pause()
    if node_name is not None:
        _update_runtime_state(
            setup,
            node_name,
            {"logging_active": True, "logging_paused": True},
        )
    return logger

def resume_data_logging(
    hotplate: str | Any = "stirring_plate",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> DataLogger:
    """Resume an existing hotplate logger, update node logging state, and return the logger.
    """
    setup = _setup(topology)
    node_name = hotplate if isinstance(hotplate, str) else _find_handle_node_name(setup, hotplate)
    logger = _hotplate_logger(hotplate, setup)
    logger.resume()
    if node_name is not None:
        _update_runtime_state(
            setup,
            node_name,
            {"logging_active": True, "logging_paused": False},
        )
    return logger

def stop_data_logging(
    hotplate: str | Any = "stirring_plate",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> DataLogger:
    """Stop and join an existing hotplate logger, update state, and return the logger.

    The logger normally writes a final refreshed measurement when it was active.
    """
    setup = _setup(topology)
    node_name = hotplate if isinstance(hotplate, str) else _find_handle_node_name(setup, hotplate)
    logger = _hotplate_logger(hotplate, setup)
    logger.stop()
    if node_name is not None:
        _update_runtime_state(
            setup,
            node_name,
            {"logging_active": False, "logging_paused": False},
        )
    return logger

def add_log_comment(
    comment: str,
    hotplate: str | Any = "stirring_plate",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> DataLogger:
    """Append timestamped comment text to an existing hotplate log and return its logger."""
    logger = _hotplate_logger(hotplate, _setup(topology))
    logger.add_comment(comment)
    return logger

##### valve interaction #####
def set_valve_position(
    port: int = 1,
    *,
    valve: str = "valveA",
    topology: exp_topology.SetupTopology | None = None,
    execute: bool = True,
) -> dict[str, Any]:
    """Select port 1 through 10 on a named valve and return the command/state summary.

    execute=False changes stored port information without sending a device command.
    """
    setup = _setup(topology)
    if valve not in setup.nodes:
        raise CommandError(f"Unknown topology node: {valve!r}")
    if setup.nodes[valve].kind != "valve":
        raise CommandError(
            f"Node {valve!r} must be a 'valve', not {setup.nodes[valve].kind!r}"
        )

    valve_port = int(port)
    if not 1 <= valve_port <= 10:
        raise CommandError("Valve port must be between 1 and 10")

    port_name = _valve_port_name(setup, valve, valve_port)
    if execute:
        valve_handle = _device_handle(setup, valve)
        valve_handle.move_to_position(valve_port)

    state = _update_runtime_state(
        setup,
        valve,
        {
            "current_port": valve_port,
            "current_port_name": port_name,
        },
    )
    return {
        "valve": valve,
        "port": valve_port,
        "port_name": port_name,
        "executed": execute,
        "state": state,
    }


##### misc. interaction #####
def emergency_stop(
    *,
    topology: exp_topology.SetupTopology | None = None,
    experiment_runners: dict[str, Any] | None = None,
    run_control: RunControl | None = None,
    stop_loggers: bool = True,
) -> dict[str, Any]:
    """Request cancellation and attempt to stop registered runners, devices, and loggers.

    Return lists of objects whose stop paths completed and the shared abort status.
    Exceptions are suppressed so other objects can still be processed; the result
    is a software operation report, not independent confirmation of physical state.
    stop_loggers=False leaves logging enabled.
    """
    setup = _setup(topology)
    stopped_devices: list[str] = []
    stopped_loggers: list[str] = []
    stopped_runners: list[str] = []

    if run_control is not None:
        run_control.request_abort()

    if experiment_runners is not None:
        for name, runner in experiment_runners.items():
            try:
                runner.stop()
                stopped_runners.append(str(name))
            except Exception:
                continue

    for node_name, node in setup.nodes.items():
        handle = node.handle
        try:
            if node.kind == "peristaltic_pump" and handle is not None:
                if hasattr(handle, "stop_variable_rpm"):
                    handle.stop_variable_rpm()
                elif hasattr(handle, "Stop"):
                    handle.Stop()
                _update_runtime_state(
                    setup,
                    node_name,
                    {"running": False, "paused": False, "current_rpm": 0, "target_rpm": 0},
                )
                stopped_devices.append(node_name)
            elif node.kind == "syringe_pump" and handle is not None:
                if hasattr(handle, "stop"):
                    handle.stop()
                _update_runtime_state(
                    setup,
                    node_name,
                    {"running": False, "target_volume_ml": 0.0},
                )
                stopped_devices.append(node_name)
            elif node.kind in {"stirrer", "magnetic_stirrer", "hotplate"} and handle is not None:
                if hasattr(handle, "stop_heating"):
                    handle.stop_heating()
                if hasattr(handle, "stop_stirring"):
                    handle.stop_stirring()
                _sync_hotplate_values(setup, node_name, handle)
                stopped_devices.append(node_name)
        except Exception:
            continue

        logger = node.metadata.get("data_logger")
        if stop_loggers and logger is not None:
            try:
                logger.stop(immediate=True)
                _update_runtime_state(
                    setup,
                    node_name,
                    {"logging_active": False, "logging_paused": False},
                )
                stopped_loggers.append(node_name)
            except Exception:
                continue

    return {
        "stopped_devices": stopped_devices,
        "stopped_loggers": stopped_loggers,
        "stopped_runners": stopped_runners,
        "abort_requested": bool(run_control is not None and run_control.abort_event.is_set()),
    }

def set_serial_rts(
    rts: bool,
    *,
    cable: str = "serial_cable",
    topology: exp_topology.SetupTopology | None = None,
) -> dict[str, Any]:
    """Set the named cable's RTS output and return available RTS/CTS values after synchronization.
    """
    setup = _setup(topology)
    _validate_serial_cable_node(setup, cable)
    handle = _device_handle(setup, cable)
    target_rts = bool(rts)

    if hasattr(handle, "rts"):
        setattr(handle, "rts", target_rts)
    elif hasattr(handle, "setRTS"):
        handle.setRTS(target_rts)
    else:
        raise CommandError(f"Serial cable {cable!r} handle cannot set RTS")

    return _sync_serial_cable_values(setup, cable, handle)

def read_serial_cable_values(
    cable: str = "serial_cable",
    *,
    topology: exp_topology.SetupTopology | None = None,
) -> dict[str, Any]:
    """Read available RTS/CTS signals from a named cable and synchronize its node state."""
    setup = _setup(topology)
    _validate_serial_cable_node(setup, cable)
    handle = _device_handle(setup, cable)
    return _sync_serial_cable_values(setup, cable, handle)


if __name__ == "__main__":
    topo = exp_topology.example_topology()
    move_plan = move_liquid("water", "waste", 20, topology=topo)
    print(move_plan.as_path())
    print(move_plan.show_liquids())
    print(topo.nodes["water"].metadata)
    print(topo.nodes["reactor"].metadata["volume_ml"])

    cleaning(wait_seconds=5, cycles=3)

    stir_reactor(500, reactor="reactor", topology=topo)
