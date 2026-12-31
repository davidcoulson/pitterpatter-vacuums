"""PitterPatter's robot commands, answered here. It has checked the caller (admins only) and the fields; a ValueError is a refusal."""
import math
import time

from homeassistant.helpers import entity_registry as er

from . import core, ecovacs, robots, vacuums
from .const import DOMAIN

ROBOT_INTEGRATION = "roborock"
ECOVACS_INTEGRATION = "ecovacs"
ECOVACS_MAP_INTEGRATION = "ecovacs_map_data"
_STOPPED = "PitterPatter or PitterPatter: Vacuums stopped meanwhile; try again when both run"


def _robot_vacuums(hass):
    """Every supported vacuum entity Home Assistant knows."""
    return sorted(e.entity_id for e in er.async_get(hass).entities.values()
                  if e.platform in (ROBOT_INTEGRATION, ECOVACS_INTEGRATION)
                  and e.entity_id.startswith("vacuum.") and not e.disabled_by)


def _robot_provider(hass, vac, cfg=None):
    if (cfg or {}).get("provider") == "ecovacs":
        return "ecovacs"
    entry = er.async_get(hass).async_get(vac)
    return "ecovacs" if entry and entry.platform == ECOVACS_INTEGRATION else "roborock"


def _ecovacs_map_sensors(hass):
    return sorted(
        (e for e in er.async_get(hass).entities.values()
         if e.platform == ECOVACS_MAP_INTEGRATION and e.entity_id.startswith("sensor.")
         and not e.disabled_by),
        key=lambda e: e.entity_id,
    )


def _default_ecovacs_map_sensor(hass, vac):
    vacuum = er.async_get(hass).async_get(vac)
    if not vacuum or not vacuum.device_id:
        return None
    return next((e.entity_id for e in _ecovacs_map_sensors(hass)
                 if e.device_id == vacuum.device_id), None)


def _robot_public(hass, vac, cfg):
    st = hass.states.get(vac)
    rs = vacuums._robot_state.get(vac) or {}
    cfg = cfg or {}
    provider = _robot_provider(hass, vac, cfg)
    return {
        "vacuum": vac,
        "provider": provider,
        "map_entity": cfg.get("map_entity") or (
            _default_ecovacs_map_sensor(hass, vac) if provider == "ecovacs" else None
        ),
        # Position reads since Home Assistant started: how often the robot's
        # map fetch fails, which decides whether robot_poll_secs is right.
        "reads": {"ok": rs.get("reads_ok", 0), "failed": rs.get("reads_failed", 0), "last_error": rs.get("last_error")},
        "thing": vacuums.robot_thing(vac),
        "name": (st.attributes.get("friendly_name") if st else None) or vac,
        "state": st.state if st else None,
        "floor": cfg.get("floor"),
        "fit": cfg.get("fit"),
        "dock_marked": bool(cfg.get("dock_plan")),
        "map_name": cfg.get("map_name"),
        # A Roborock with another of its maps selected is not placed (robots.other_map).
        "other_map": rs.get("other_map"),
        "map_id": cfg.get("map_id"),
        "rooms": [{"id": r.get("id"), "name": r.get("name")} for r in (cfg.get("map_rooms") or [])],
        "room_overrides": cfg.get("room_overrides") or {},
        "unmatched": cfg.get("unmatched"),
        "aligned_at": cfg.get("aligned_at"),
    }


def _config(hass, vac):
    return (core(hass).sections("robots").get("robots") or {}).get(vac) or {}


async def _list(hass, msg):
    """Supported robot vacuums and the geometry sensors available to them."""
    configs = core(hass).sections("robots").get("robots") or {}
    return {
        "robots": [_robot_public(hass, v, configs.get(v)) for v in sorted(set(_robot_vacuums(hass)) | set(configs))],
        "action_available": hass.services.has_service(ROBOT_INTEGRATION, "get_vacuum_map_rooms"),
        "geometry_sensors": [
            {"entity_id": e.entity_id,
             "name": ((hass.states.get(e.entity_id).attributes.get("friendly_name")
                       if hass.states.get(e.entity_id) else None) or e.entity_id)}
            for e in _ecovacs_map_sensors(hass)
        ],
    }


async def _save(hass, vac, floor_name, dock_plan, line_up):
    """Store the robot's settings as ``line_up(cfg, floor)`` leaves them, and return them."""
    api = core(hass)
    cfg = {}

    def change(sections):
        if DOMAIN not in hass.data:   # as below, while this waited for the layout's lock
            raise ValueError(_STOPPED)
        floor = next((f for f in api.sections("floor").get("floor", []) if f.get("name") == floor_name), None)
        if floor is None or not isinstance(floor.get("scale"), (int, float)) or floor["scale"] <= 0:
            raise ValueError(f"{floor_name} has no scale yet; set it on the Edit page first")
        table = sections.setdefault("robots", {})
        cfg.update(table.get(vac) or {})
        if cfg.get("floor") != floor_name:
            cfg.pop("dock_plan", None)  # a dock marked on another floor means nothing here
        if dock_plan is not None:
            cfg["dock_plan"] = [round(float(dock_plan[0]), 2), round(float(dock_plan[1]), 2)]
        line_up(cfg, floor)
        cfg.update({"floor": floor_name, "aligned_at": time.time()})
        table[vac] = cfg
        # A robot's thing is a robot vacuum unless the user has said otherwise.
        sections.setdefault("thing_classes", {}).setdefault(vacuums.robot_thing(vac), "robot")

    if api is None:   # the robot took its time to give its map
        raise ValueError(_STOPPED)
    await api.edit_sections(DOMAIN, change)
    return cfg


async def _ecovacs_robot_align(hass, vac, floor_name, map_entity, dock_plan, room_overrides, map_id):
    sensor = er.async_get(hass).async_get(map_entity) if isinstance(map_entity, str) else None
    if (not sensor or sensor.platform != ECOVACS_MAP_INTEGRATION
            or not sensor.entity_id.startswith("sensor.") or sensor.disabled_by):
        raise ValueError("Select an enabled Ecovacs Map Data geometry sensor")
    source = hass.states.get(map_entity)
    if source is None or source.state in ("unknown", "unavailable"):
        raise ValueError(f"{map_entity} has no available map geometry")
    data = ecovacs.geometry(source.attributes)
    if data is None:
        raise ValueError(f"{map_entity} has no active map geometry yet")

    def line_up(cfg, floor):
        if isinstance(room_overrides, dict):
            if map_id != data["map_id"]:
                raise ValueError("The robot's active map changed since this page loaded; reload and set the overrides again")
            robot_ids = {str(r.get("id")) for r in data["rooms"]}
            plan_names = {n for n, _a, _c in robots.plan_rooms(floor)}
            if any(k not in robot_ids or v not in plan_names for k, v in room_overrides.items()):
                raise ValueError("A room override names a room that is not on the active map or the floor")
            overrides = room_overrides
        else:
            overrides = ecovacs.scoped_overrides(cfg, data["map_id"])
        cfg.update(ecovacs.alignment(data, floor, cfg.get("dock_plan"), overrides, ecovacs.saved_overrides(cfg)))
        cfg["map_entity"] = map_entity

    return await _save(hass, vac, floor_name, dock_plan, line_up)


async def _robot_align(hass, vac, floor_name, dock_plan=None, map_entity=None, room_overrides=None, map_id=None):
    """Read the robot's map, match its rooms to the floor's, fit, store, and return the settings.
    ``dock_plan`` replaces the stored dock mark."""
    cfg = _config(hass, vac)
    if _robot_provider(hass, vac, cfg) == "ecovacs":
        sensor = map_entity or cfg.get("map_entity") or _default_ecovacs_map_sensor(hass, vac)
        if not sensor:
            raise ValueError("No Ecovacs Map Data geometry sensor was found; select one first")
        return await _ecovacs_robot_align(hass, vac, floor_name, sensor, dock_plan, room_overrides, map_id)
    try:
        resp = await hass.services.async_call(
            ROBOT_INTEGRATION, "get_vacuum_map_rooms", {"entity_id": vac},
            blocking=True, return_response=True,
        )
    except Exception as e:  # noqa: BLE001 - the integration's own message says what went wrong
        raise ValueError(f"{vac} did not give its map: {e}") from e
    data = (resp or {}).get(vac) if isinstance(resp, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("rooms"), list):
        raise ValueError(f"{vac} did not give its map")

    def line_up(cfg, floor):
        charger = data.get("charger")
        dock_map = [float(charger["x"]), float(charger["y"])] if isinstance(charger, dict) else None
        matches = robots.match_rooms(data["rooms"], floor)
        dock = (dock_map, cfg["dock_plan"]) if dock_map and cfg.get("dock_plan") else None
        matched, plan_matched = {m[0] for m in matches}, {m[1] for m in matches}
        cfg.update({
            "fit": robots.fit(matches, floor["scale"], dock),
            "dock_map": dock_map,
            "map_name": data.get("map_name"),
            "map_flag": data.get("map_flag"),  # names a map that has no name (robots.other_map)
            "unmatched": {
                "robot": [r.get("name") or f"segment {r.get('segment_id')}" for r in data["rooms"] if r.get("name") not in matched],
                "plan": [n for n, _a, _c in robots.plan_rooms(floor) if n not in plan_matched],
            },
        })

    return await _save(hass, vac, floor_name, dock_plan, line_up)


async def _align(hass, msg):
    """Line a vacuum's map up with a floor from the rooms both name (and the
    dock, once marked). Reads the map once through the Roborock integration's
    get_vacuum_map_rooms action."""
    vac = str(msg["vacuum"])
    if not vac.startswith("vacuum."):
        raise ValueError("vacuum must be a vacuum.* entity")
    if (_robot_provider(hass, vac, _config(hass, vac)) == "roborock"
            and not hass.services.has_service(ROBOT_INTEGRATION, "get_vacuum_map_rooms")):
        raise ValueError("The Roborock integration has no get_vacuum_map_rooms action; install the roborock override 2026.9.3.2 or later")
    cfg = await _robot_align(
        hass, vac, str(msg["floor"]), map_entity=msg.get("map_entity"),
        room_overrides=msg.get("room_overrides"), map_id=msg.get("map_id"),
    )
    return _robot_public(hass, vac, cfg)


async def _dock(hass, msg):
    """Where the vacuum's dock is on the plan: the fit's most trusted point.
    The robot reports its dock itself, so it need not be on it."""
    vac = str(msg["vacuum"])
    if not vac.startswith("vacuum."):
        raise ValueError("vacuum must be a vacuum.* entity")
    if not (math.isfinite(msg["x"]) and math.isfinite(msg["y"])):
        raise ValueError("x and y must be finite numbers")
    return _robot_public(hass, vac, await _robot_align(hass, vac, str(msg["floor"]), dock_plan=(msg["x"], msg["y"])))


async def _remove(hass, msg):
    """Stop placing a vacuum. Its sensors go with the next reconcile."""
    vac = str(msg["vacuum"])

    def change(sections):
        table = sections.get("robots") or {}
        table.pop(vac, None)
        if not table:
            sections.pop("robots", None)

    if vac in (core(hass).sections("robots").get("robots") or {}):
        await core(hass).edit_sections(DOMAIN, change)
    return {"vacuum": vac, "removed": True}


COMMANDS = {
    "pitterpatter/robot/list": _list, "pitterpatter/robot/align": _align,
    "pitterpatter/robot/dock": _dock, "pitterpatter/robot/remove": _remove,
}
