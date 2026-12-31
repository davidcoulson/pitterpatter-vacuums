"""The robot vacuums: asking each where it is, and handing that to PitterPatter to publish.

PitterPatter is reached through core(hass), at the moment of use: a reload of its code makes another one."""
import asyncio
import logging
import math
import time
from datetime import timedelta

from homeassistant.helpers import entity_registry as er

from . import core
from . import ecovacs as ecovacs_mod
from . import robots as robots_mod
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


# The settings, as PitterPatter's register_tuning takes them.
TUNING = [("Robots and mmWave", None, {
    # How often a robot vacuum that is out cleaning is asked where it is
    # (robots.py). Each ask makes the Roborock integration fetch and parse the
    # vacuum's map, which holds Home Assistant's event loop for a few hundred
    # milliseconds, so this is a trade between a smooth trail and a quiet
    # loop. A docked robot is never asked: it is at its dock.
    "robot_poll_secs": ((30.0, float, 10.0, 600.0), "Robot position every (s)", "how often a robot vacuum that is out is asked where it is; Roborock fetches its map and Ecovacs uses ecovacs.raw_get_positions"),
})]


# --- Robot vacuums (robots.py) ------------------------------------------------
#
# A robot is configured per vacuum entity in the layout's "robots" map:
# {"floor", "fit" (robots.fit, with the transform), "dock_map" (the dock in
# the robot's map, millimetres), "dock_plan" (where the user marked it)}. It
# is published as a thing of its own, vacuum.rocky -> "vacuum_rocky", with
# the same sensors and Live row as any other; its position is not solved but
# asked of the robot, and put through the fitted transform.

# How often every robot is looked at; one that is out is asked where it is only every robot_poll_secs.
ROBOT_TICK_SECS = 10

# The vacuum states in which a robot is somewhere other than its dock.
ROBOT_OUT_STATES = frozenset({"cleaning", "returning", "paused", "idle", "error"})
# vacuum entity -> {"inflight", "last_poll", "map" (x, y) mm, "at", "fails" (in a row),
# "reads_ok", "reads_failed" (since start), "last_error"}
_robot_state = {}
_robot_rows_pushed = []   # the robot rows as the timer last saw them
_robot_failed = set()   # vacuums whose last pass raised, so it is logged once
_layout_seen = {}   # {"of": what it was read of, "layout": the sections}
_robot_tick_busy = []   # the running robot pass's task, if any: a slow one is not stacked on, and unload cancels it
_robot_changes = set()   # the tasks at work on an Ecovacs robot's own change, for unload to cancel


class ReadFailed(Exception):
    """A vacuum did not say where it is; the text is what its integration said."""


def _layout(hass):
    """The robots and the floors as PitterPatter has them now, {} while it is away: read them, never change them.

    A copy is made only when the layout was saved: every state change in the house asks."""
    if (api := core(hass)) is None:
        return {}
    if _layout_seen.get("of") != (now := (api, api.layout_version())):
        _layout_seen.update(of=now, layout=api.sections("robots", "floor"))
    return _layout_seen["layout"]


def _placed(hass, thing):
    """The row of a robot that is shown now, or None."""
    return core(hass).placed(DOMAIN).get(thing)


def _new_robot_state():
    return {"inflight": False, "last_poll": 0.0, "map": None, "at": None, "fails": 0,
            "reads_ok": 0, "reads_failed": 0, "last_error": None,
            # How much of the robot's reported path has been drawn already, and
            # when: the path is the whole task so far, so a poll that reads it
            # again only draws what is new (see _record_robot_path). trail_frame
            # is the frame trail_d was built in, so a realignment can redraw it.
            "path_n": 0, "path_at": None, "trail_frame": None}


def robot_thing(vacuum_entity_id):
    """The thing a robot is published as: vacuum.rocky -> vacuum_rocky."""
    return str(vacuum_entity_id).replace(".", "_")


def _robots(layout):
    robots = layout.get("robots") if isinstance(layout, dict) else None
    return robots if isinstance(robots, dict) else {}


def robot_vacuums(layout):
    """(thing, vacuum entity id) of every robot that has been lined up with a floor."""
    return [(robot_thing(v), v) for v, cfg in _robots(layout).items()
            if isinstance(cfg, dict) and (cfg.get("fit") or {}).get("transform") and cfg.get("floor")]


def robot_things(layout):
    """The things of every robot that has been lined up with a floor."""
    return [t for t, _v in robot_vacuums(layout)]


def _vacuum_things(layout):
    """Every robot's thing, and whether it is lined up with a floor (PitterPatter's things hook)."""
    lined_up = set(robot_things(layout))
    return {thing: thing in lined_up for thing in map(robot_thing, _robots(layout))}


def _robot_map_select(hass, vac):
    """The Roborock integration's "selected map" select on this vacuum's device, or None."""
    reg = er.async_get(hass)
    device_id = getattr(reg.async_get(vac), "device_id", None)
    for e in er.async_entries_for_device(reg, device_id) if device_id else ():
        if (e.platform == "roborock" and e.entity_id.startswith("select.")
                and str(e.unique_id or "").startswith("selected_map_")):
            return e.entity_id
    return None


def _robot_other_map(hass, vac, cfg):
    """The map a Roborock has selected when it is not the one it was lined up
    on (robots.other_map), else None. Read from the Roborock integration's
    "selected map" select on the vacuum's device; a robot without one is
    placed as before."""
    try:
        select = core(hass).tap("reads", "registry.robot_map", _robot_map_select)(hass, vac)
        st = core(hass).state(select) if select else None
        return robots_mod.other_map(cfg, st.state, st.attributes.get("options")) if st is not None else None
    except Exception as e:  # noqa: BLE001 - not knowing the map must never stop the placing
        _LOGGER.debug("Robot %s: selected map not read: %s", vac, e)
        return None


async def _robot_cycle(hass, layout):
    """Place every lined-up robot: at its dock while docked, else where it last
    said it was, asking again every robot_poll_secs (in the background, so a
    slow map fetch never holds up the cycle)."""
    if not isinstance(layout, dict):
        return
    now = time.time()
    _robot_failed.intersection_update(_robots(layout))   # one added again is logged again
    for vac, cfg in _robots(layout).items():
        try:
            await _robot_pass(hass, layout, vac, cfg, now)
        except Exception:  # noqa: BLE001 - one robot must not stop the others
            if core(hass) is None:
                return   # PitterPatter went away meanwhile: the timer places them when it is back
            if vac not in _robot_failed:
                _robot_failed.add(vac)
                _LOGGER.warning("Robot %s: not placed", vac, exc_info=True)
        else:
            _robot_failed.discard(vac)


async def _robot_pass(hass, layout, vac, cfg, now):
    """One robot's share of _robot_cycle."""
    if isinstance(cfg, dict) and cfg.get("provider") == "ecovacs" and cfg.get("floor"):
        # Before the fit check: a robot saved without a fit realigns here.
        await _ecovacs_robot_cycle(hass, layout, vac, cfg)
    elif isinstance(cfg, dict) and (cfg.get("fit") or {}).get("transform") and cfg.get("floor"):
        st = core(hass).state(vac)
        vac_state = st.state if st is not None else None
        rs = _robot_state.setdefault(vac, _new_robot_state())
        rs["other_map"] = _robot_other_map(hass, vac, cfg)
        if rs["other_map"]:
            # Its millimetres, and its dock, are another floor's now: nothing
            # is placed, what was read before is not shown again on return, and
            # the row it had goes now instead of at the position timeout.
            rs.update(map=None, at=None)
            await core(hass).drop_thing(DOMAIN, robot_thing(vac))
            return
        if vac_state == "docked" and cfg.get("dock_map"):
            await _publish_robot(hass, vac, cfg, cfg["dock_map"], now, vac_state)
            return
        if vac_state not in ROBOT_OUT_STATES:
            return  # unavailable or unknown: publish nothing, and it goes quiet
        if not rs["inflight"] and now - rs["last_poll"] >= core(hass).tuning("robot_poll_secs"):
            rs["inflight"], rs["last_poll"] = True, now
            rs["task"] = hass.async_create_background_task(_robot_poll(hass, vac), f"pitterpatter robot poll {vac}")
        # A fix older than the position timeout is not published again as fresh.
        if rs["map"] is not None and rs["at"] is not None and now - rs["at"] <= core(hass).robot_timeout():
            await _publish_robot(hass, vac, cfg, rs["map"], rs["at"], vac_state)


async def _robot_once(hass):
    """One pass of the robot tick."""
    await _robot_cycle(hass, _layout(hass))


async def _ecovacs_robot_cycle(hass, layout, vac, cfg):
    """Align from geometry and publish the latest live Ecovacs position."""
    source = core(hass).state(cfg.get("map_entity"))
    if source is None or source.state in ("unknown", "unavailable"):
        return False
    data = ecovacs_mod.geometry(source.attributes)
    if data is None:
        return False
    charger = data["positions"].get("charger")
    map_changed = (
        cfg.get("map_id") != data["map_id"]
        or cfg.get("map_rotation") != data["rotation"]
        or cfg.get("dock_map") != (list(charger) if charger else None)
    )
    if map_changed or cfg.get("map_rooms") != data["rooms"]:
        aligned = []

        def realign(sections):
            current_cfg = (sections.get("robots") or {}).get(vac)
            if not isinstance(current_cfg, dict) or current_cfg.get("map_entity") != cfg.get("map_entity"):
                return
            floor = next((f for f in _layout(hass).get("floor", []) if f.get("name") == current_cfg.get("floor")), None)
            if floor is None:
                return
            current_cfg.update(ecovacs_mod.alignment(
                data, floor, current_cfg.get("dock_plan"),
                ecovacs_mod.scoped_overrides(current_cfg, data["map_id"]), ecovacs_mod.saved_overrides(current_cfg),
            ))
            aligned.append(True)

        await core(hass).edit_sections(DOMAIN, realign)
        layout = _layout(hass)
        cfg = _robots(layout).get(vac)
        if not aligned or not isinstance(cfg, dict):
            return False
    if not (cfg.get("fit") or {}).get("transform"):
        return False
    state_obj = core(hass).state(vac)
    state = state_obj.state if state_obj is not None else None
    if state != "docked" and state not in ROBOT_OUT_STATES:
        return False

    rs = _robot_state.setdefault(vac, _new_robot_state())
    rotation, map_id = data["rotation"], data["map_id"]
    position_context_changed = rs.get("map_id") != map_id or rs.get("map_rotation") != rotation
    poll_context_changed = rs.get("poll_map_id") != map_id or rs.get("poll_rotation") != rotation
    if position_context_changed and rs.get("map") is not None:
        rs.update(map=None, map_id=None, map_rotation=None, at=None)

    if state == "docked":
        if not rs.get("was_docked"):
            rs["epoch"] = rs.get("epoch", 0) + 1  # a read begun before docking must not land after it
        rs.update(last_poll=0.0, map=None, map_id=None, map_rotation=None, at=None, was_docked=True)
        dock_map = cfg.get("dock_map")
        if not isinstance(dock_map, (list, tuple)) or len(dock_map) != 2:
            return False
        map_xy = tuple(dock_map)
    else:
        if rs.pop("was_docked", False):
            rs.update(last_poll=0.0, map=None, map_id=None, map_rotation=None, at=None)
            rs["epoch"] = rs.get("epoch", 0) + 1
        now = time.time()
        if (not rs["inflight"]
                and (poll_context_changed
                     or now - rs["last_poll"] >= core(hass).tuning("robot_poll_secs"))):
            rs["inflight"], rs["last_poll"] = True, now
            rs.update(poll_map_id=map_id, poll_rotation=rotation)
            rs["task"] = hass.async_create_background_task(
                _ecovacs_robot_poll(hass, vac, map_id, rotation, rs.get("epoch", 0)),
                f"pitterpatter Ecovacs position poll {vac}",
            )
        if (rs.get("map") is None or rs.get("map_id") != map_id
                or rs.get("map_rotation") != rotation):
            return False
        map_xy = tuple(rs["map"])

    transform = cfg["fit"]["transform"]
    row_exists = _placed(hass, robot_thing(vac)) is not None
    if rs.get("publishing"):
        return False
    # When the robot was last heard: now at its dock, else when the last read came back.
    # A fix older than the position timeout is not shown again as if it were fresh.
    seen_at = time.time() if state == "docked" else rs.get("at")
    if not isinstance(seen_at, (int, float)) or time.time() - seen_at > core(hass).robot_timeout():
        return False
    layout_version = core(hass).layout_version()
    if (rs.get("published_map") == map_xy and rs.get("published_map_id") == map_id
            and rs.get("published_rotation") == rotation
            and rs.get("published_state") == state
            and rs.get("published_transform") == transform
            and rs.get("published_layout") == layout_version
            and rs.get("published_floor") == cfg["floor"] and row_exists):
        # Nothing moved, but the robot is still heard: keep it fresh so presence
        # and the stale-row sweep do not take a parked robot for gone.
        core(hass).touch_thing(DOMAIN, robot_thing(vac), seen_at)
        return False
    thing = robot_thing(vac)
    before = _placed(hass, thing)
    before_position = _robot_position_signature(before)
    rs["publishing"] = True
    try:
        await _publish_robot(hass, vac, cfg, map_xy, seen_at, state)
        after = _placed(hass, thing)
        rs.update(published_map=map_xy, published_map_id=map_id, published_rotation=rotation,
                  published_state=state, published_transform=transform,
                  published_layout=layout_version, published_floor=cfg["floor"])
        return before_position != _robot_position_signature(after)
    finally:
        rs["publishing"] = False


def _robot_position_signature(row):
    """Fields whose change should push a source-driven robot position update."""
    if row is None:
        return None
    fields = ("cords", "raw", "zone", "sub_zone", "floor", "robot_state")
    return tuple(row.get(key) for key in fields)


def _ecovacs_robots_of(layout, entity_id):
    """(vacuum, its settings) of each Ecovacs robot this entity is the vacuum or the map of."""
    if not isinstance(layout, dict):
        return
    for vac, cfg in _robots(layout).items():
        if isinstance(cfg, dict) and cfg.get("provider") == "ecovacs" and entity_id in (vac, cfg.get("map_entity")):
            yield vac, cfg


async def _ecovacs_source_changed(hass, event):
    # Every state change in the house comes here: only a robot's own is a push.
    entity_id = (event.data or {}).get("entity_id")
    if any(_ecovacs_robots_of(_layout(hass), entity_id)):
        _robot_changes.add(task := asyncio.current_task())
        try:
            await core(hass).tap("pushes", "ecovacs", _ecovacs_entity_changed)(hass, entity_id)
        except Exception:
            if core(hass) is not None:   # PitterPatter went away meanwhile, to be reloaded: the timer places it later
                raise
        finally:
            _robot_changes.discard(task)


async def _ecovacs_entity_changed(hass, entity_id):
    layout = _layout(hass)
    changed = False
    for vac, cfg in _ecovacs_robots_of(layout, entity_id):
        changed = await _ecovacs_robot_cycle(hass, layout, vac, cfg) or changed
    if changed:
        core(hass).push()


# These two answer (position, why it failed) rather than raise, so a failed read is recorded too.
async def _ecovacs_position(hass, vac, map_id, rotation):
    try:
        response = await hass.services.async_call(
            "ecovacs", "raw_get_positions", {"entity_id": vac},
            blocking=True, return_response=True,
        )
        return ecovacs_mod.raw_position(response, vac, map_id, rotation), None
    except Exception as e:  # noqa: BLE001 - the poll handles it
        return None, str(e)


async def _roborock_position(hass, vac):
    try:
        resp = await hass.services.async_call(
            "roborock", "get_vacuum_current_position", {"entity_id": vac},
            blocking=True, return_response=True,
        )
        return (resp or {}).get(vac) if isinstance(resp, dict) else None, None
    except Exception as e:  # noqa: BLE001 - the poll handles it
        return None, str(e)


async def _ecovacs_robot_poll(hass, vac, map_id, rotation, epoch=0):
    """Fetch one live position through Home Assistant's Ecovacs action."""
    rs = _robot_state.setdefault(vac, _new_robot_state())
    try:
        try:
            position, error = await core(hass).tap(
                "reads", "service.ecovacs.raw_get_positions", _ecovacs_position, default=(None, None))(hass, vac, map_id, rotation)
            if error is not None:
                raise ReadFailed(error)
            if rs.get("epoch", 0) != epoch:
                return  # the robot docked or undocked while this read was out
            if position is None:
                rs["reads_failed"] = rs.get("reads_failed", 0) + 1
                rs["last_error"] = "no valid Deebot position in the action response"
                return
            rs.update(map=position, map_id=map_id, map_rotation=rotation,
                      at=time.time(), fails=0, last_error=None)
            rs["reads_ok"] = rs.get("reads_ok", 0) + 1
        except Exception as e:  # noqa: BLE001 - a failed read keeps the last good fix
            rs["fails"] = rs.get("fails", 0) + 1
            rs["reads_failed"] = rs.get("reads_failed", 0) + 1
            rs["last_error"] = str(e)[:200]
            if rs["fails"] in (1, 10) or rs["fails"] % 100 == 0:
                _LOGGER.info("Ecovacs robot %s: position not read (%d in a row): %s", vac, rs["fails"], e)
            return
        # Publish the read now (inflight still holds off a new poll), not on the next timer pass: a short
        # position_timeout could have expired it by then.
        try:
            layout = _layout(hass)
            cfg = _robots(layout).get(vac)
            if isinstance(cfg, dict) and cfg.get("provider") == "ecovacs" and await _ecovacs_robot_cycle(hass, layout, vac, cfg):
                core(hass).push()
        except Exception as e:  # noqa: BLE001 - the timer retries it
            _LOGGER.debug("Ecovacs robot %s: read not published: %s", vac, e)
    finally:
        rs["inflight"] = False


def _robot_trail_duid(hass, vac):
    """The roborock DUID behind this vacuum entity, when the registries can say.

    The position read names an entity, not a map: two robots on one account
    report coordinates in their OWN map, so equal coordinates do not tell the
    two apart. The integration registers each robot's device with its DUID as
    the identifier, so the entity's device is what names the map this read
    came from. None when nothing can be resolved (no registries, a renamed or
    re-created entity), and the caller then falls back to the position.
    """
    try:
        from homeassistant.helpers import device_registry as dr  # noqa: PLC0415
        row = er.async_get(hass).async_get(vac)
        device_id = getattr(row, "device_id", None) if row is not None else None
        device = dr.async_get(hass).async_get(device_id) if device_id else None
        for domain, identifier in getattr(device, "identifiers", None) or ():
            if domain == "roborock" and identifier and not str(identifier).endswith("_dock"):
                return identifier
    except Exception as e:  # noqa: BLE001 - a trail is optional; placing is not
        _LOGGER.debug("Robot %s: device not resolved, trail matched by position: %s", vac, e)
    return None


def _robot_map_path(hass, vac, at_xy):
    """The trail the Roborock integration has already parsed, in map units.

    The map the position read has just refreshed carries the whole path drawn
    since the task began, so this costs no extra request. The library keeps
    that trail as ``map_data.path.path``, a list of subpaths, so the answer is
    a flat list of (x, y) with a None wherever the robot was not drawing (a
    new segment): the caller breaks the line there instead of joining two
    passes with a straight line. Returns that list or None.
    """
    return core(hass).tap("reads", "entries.roborock", _roborock_path)((hass, at_xy), vac)


# The position stands beside hass, not in the key: it is the position service's own answer, already recorded.
def _roborock_path(asked, vac):
    hass, at_xy = asked
    duid = _robot_trail_duid(hass, vac)
    best = None
    try:
        for entry in hass.config_entries.async_entries("roborock"):
            runtime = entry.runtime_data
            coordinators = (runtime.values() if hasattr(runtime, "values")
                            else list(getattr(runtime, "_coordinators", {}).values()))
            for coordinator in coordinators:
                # Once the entity names its robot, its map is the only one
                # this read can have come from: another robot's trail is not a
                # fallback, it is the wrong trail (and a map that has not drawn
                # anything yet simply means there is no trail to show).
                if duid is not None and getattr(coordinator, "duid", None) != duid:
                    continue
                map_data = getattr(getattr(getattr(coordinator, "properties_api", None), "map_content", None), "map_data", None)
                trail = getattr(map_data, "path", None)
                robot = getattr(map_data, "vacuum_position", None)
                if trail is None or robot is None:
                    continue
                # With the map named above, the distance only guards a stale
                # read; it is the whole match when nothing could be named.
                distance = abs(robot.x - at_xy[0]) + abs(robot.y - at_xy[1])
                if best is None or distance < best[0]:
                    best = (distance, trail)
    except Exception as e:  # noqa: BLE001 - a trail is optional; placing is not
        _LOGGER.debug("Robot trail not read: %s", e)
        return None
    if best is None or best[0] > 5000:      # another robot's map, or a stale one
        return None
    points = []
    for subpath in getattr(best[1], "path", None) or []:
        if points:
            points.append(None)             # the line breaks between two subpaths
        for point in subpath:
            x, y = getattr(point, "x", None), getattr(point, "y", None)
            if x is not None and y is not None:
                points.append((float(x), float(y)))
    return points or None


def _trail_frame(transform, floor, scale):
    """What trail_d depends on, as a value rather than a reference.

    The layout dict is mutated in place when a fit is re-run, so a stored
    reference to its transform would follow the change and look unchanged: the
    string would keep the old alignment. Snapshot the numbers apply() reads.
    """
    return (float(transform.get("scale") or 0.0), float(transform.get("theta") or 0.0),
            bool(transform.get("reflect")), float(transform.get("tx") or 0.0),
            float(transform.get("ty") or 0.0), floor, float(scale))


def _record_robot_path(hass, vac, path, at):
    """Draw the robot's real trail on the plan, from the path it reports.

    The path is the whole task so far, so only the points after the last one
    drawn are recorded: polling twice does not draw it twice, and a new task
    (a shorter path) starts over. The fresh points are spread over the time
    since the previous read - that is when they were drawn - so the scrubber
    can still walk the trail.
    """
    rs = _robot_state.setdefault(vac, _new_robot_state())
    if not path:
        return
    # A bad point becomes a break, or PitterPatter refuses the batch and it is offered again at every read.
    path = [p if p is None or all(map(math.isfinite, p)) else None for p in path]
    layout = _layout(hass)
    cfg = (layout.get("robots") or {}).get(vac) or {}
    transform = (cfg.get("fit") or {}).get("transform")
    floor = cfg.get("floor")
    scale = next((f.get("scale") for f in layout.get("floor", []) if f.get("name") == floor), None)
    if not transform or not floor or not isinstance(scale, (int, float)) or scale <= 0:
        return
    frame = _trail_frame(transform, floor, scale)
    start = rs.get("path_n", 0)
    # A new task is not only a shorter path: a robot that starts another clean
    # and has already drawn as much as the old one by the next read looks like
    # a continuation by length alone, while the task began somewhere else. What
    # a task keeps is where it starts, so compare the head as well.
    # With its breaks, and compared only where both have a point: a bad one must not shift the rest.
    head = tuple(path[:3])
    drawn_head = tuple(rs.get("path_head") or ())
    # Compare what both know: a task that has not drawn three points yet still
    # agrees on the one it did draw.
    restarted = len(path) < start or bool(start) and any(
        a is not None and b is not None and a != b for a, b in zip(head, drawn_head))
    if restarted:
        start = 0
    fresh = path[start:]
    # The watermark follows EVERY read, not only the ones that brought new
    # points: a batch is drawn over the time since the previous read, and a
    # read that brought nothing must not leave that mark behind - the next
    # batch would be stamped before the fixes already kept, which the history
    # reads as a clock stepping backwards and answers by clearing the track.
    first_read = rs.get("path_at") is None
    since = rs.get("path_at") or (at - 1.0)
    rs["path_at"], rs["path_head"] = at, head
    if fresh and not first_read:
        # A busy robot draws thousands of points per task; the ring is shared
        # with every other thing's trail, so keep the shape and drop the rest.
        # Sampling evenly keeps the corners (a stride of 2 halves the zigzag's
        # points without straightening it). The breaks are kept whatever the
        # stride.
        real = sum(1 for item in fresh if item is not None)
        stride = max(1, real // 400)
        thinned, seen = [], 0
        for item in fresh:
            if item is None:
                thinned.append(None)
                continue
            if seen % stride == 0:
                thinned.append(item)
            seen += 1
        fresh = thinned
        # PitterPatter spreads them over the time since that read, and names the room and the spot of each as a
        # placement does. A new task is not a continuation: the line is not joined to the previous task's.
        try:
            core(hass).record_path(DOMAIN, robot_thing(vac), floor,
                                   [None if item is None else robots_mod.apply(transform, item) for item in fresh],
                                   since, at, new=restarted)
        except Exception as e:  # noqa: BLE001 - the trail must never break placing
            _LOGGER.debug("Robot %s: trail not recorded: %s", vac, e)
            return
        rs["path_n"] = len(path)
    elif fresh:
        # The first read after a start (an HA restart, a reload of this file):
        # the restored history already holds this task, so take the length as a
        # baseline and draw from the next read on. Recording it again replays
        # the whole clean inside the second before this read.
        rs["path_n"] = len(path)
    elif not restarted and rs.get("trail_frame") == frame:
        return                              # nothing new, and nothing moved
    # The dashboard's floorplan (ha-floorplan) can only draw a CSS <path>, so
    # the whole trail goes out as path data in metres and the card applies the
    # metres -> SVG matrix itself. A break starts a new subpath: two passes are
    # never joined by a straight line. Rebuilt when the path grows AND when the
    # frame changed: a realignment moves every point, so an unchanged path is
    # still drawn in the wrong place by the old string.
    parts, started = [], False
    for item in path:
        if item is None:
            started = False
            continue
        x, y = robots_mod.apply(transform, item)
        parts.append(("M" if not started else "L") + f" {x / scale:.2f} {y / scale:.2f}")
        started = True
    rs["trail_d"], rs["trail_frame"] = " ".join(parts), frame


async def _robot_poll(hass, vac):
    """Ask one robot where it is (the Roborock integration's
    get_vacuum_current_position) and remember the answer."""
    rs = _robot_state.setdefault(vac, _new_robot_state())
    try:
        pos, error = await core(hass).tap(
            "reads", "service.roborock.get_vacuum_current_position", _roborock_position, default=(None, None))(hass, vac)
        if core(hass) is None:
            return  # PitterPatter is being reloaded: which map this is of cannot be asked, so it is not kept
        if error is not None:
            raise ReadFailed(error)
        if (isinstance(pos, dict) and isinstance(pos.get("x"), (int, float)) and isinstance(pos.get("y"), (int, float))
                and math.isfinite(pos["x"]) and math.isfinite(pos["y"])):
            if _robot_other_map(hass, vac, _robots(_layout(hass)).get(vac) or {}):
                return  # the map changed while this read was out: its millimetres and trail may be the other map's
            rs["map"], rs["at"], rs["fails"] = (float(pos["x"]), float(pos["y"])), time.time(), 0
            rs["reads_ok"] = rs.get("reads_ok", 0) + 1
            # The same map carries the path drawn since the task began: draw it
            # too, so the plan shows the robot's real trail and not only the
            # spot it was asked about. Its own errors stay here - an unexpected
            # map shape must not cost this good position fix its placement.
            try:
                _record_robot_path(hass, vac, _robot_map_path(hass, vac, rs["map"]), rs["at"])
            except Exception as e:  # noqa: BLE001 - the trail is optional; placing is not
                _LOGGER.debug("Robot %s: trail not drawn: %s", vac, e)

            # Published now, not on the next timer pass: a short position_timeout could have expired it by then.
            layout = _layout(hass)
            cfg = _robots(layout).get(vac)
            st = core(hass).state(vac)
            if (isinstance(cfg, dict) and (cfg.get("fit") or {}).get("transform") and cfg.get("floor")
                    and st is not None and st.state in ROBOT_OUT_STATES):
                try:
                    thing = robot_thing(vac)
                    before = _robot_position_signature(_placed(hass, thing))
                    await _publish_robot(hass, vac, cfg, rs["map"], rs["at"], st.state)
                    if before != _robot_position_signature(_placed(hass, thing)):
                        core(hass).push()
                except Exception as e:  # noqa: BLE001 - the read was good; the timer retries the publish
                    _LOGGER.debug("Robot %s: read not published: %s", vac, e)
        else:
            rs["reads_failed"] = rs.get("reads_failed", 0) + 1
            rs["last_error"] = "no position in the answer"
    except Exception as e:  # noqa: BLE001 - a failed map fetch keeps the last position
        rs["fails"] = rs.get("fails", 0) + 1
        rs["reads_failed"] = rs.get("reads_failed", 0) + 1
        rs["last_error"] = str(e)[:200]
        if rs["fails"] in (1, 10) or rs["fails"] % 100 == 0:
            _LOGGER.info("Robot %s: position not read (%d in a row): %s", vac, rs["fails"], e)
    finally:
        rs["inflight"] = False


async def _publish_robot(hass, vac, cfg, map_xy, at, state):
    """A robot's map position on the plan, published like any placed thing."""
    await core(hass).place_thing(
        DOMAIN, robot_thing(vac), cfg["floor"], *robots_mod.apply(cfg["fit"]["transform"], map_xy), at,
        estimator="robot", rms_m=(cfg.get("fit") or {}).get("rms_m"),
        # Which vacuum this is, and what it is doing: the Live page offers
        # "mark the dock" on a robot instead of "it's actually here".
        row={"robot": vac, "robot_state": state},
        # the robot's real trail, for a dashboard that can draw a <path>
        location={"vacuum_state": state, "trail_d": (_robot_state.get(vac) or {}).get("trail_d")})


def start(hass):
    """Listen to the vacuums and place them, until the returned function is called."""
    async def _on_robot_source_change(event):
        await _ecovacs_source_changed(hass, event)

    stop_source = hass.bus.async_listen("state_changed", _on_robot_source_change)

    # On its own clock: the positioning cycle sleeps with fewer than three Bluetooth readings,
    # and a vacuum is placed by asking it, not by those readings.
    from homeassistant.helpers.event import async_track_time_interval  # noqa: PLC0415

    async def _robot_tick(_now):
        if _robot_tick_busy or core(hass) is None:   # PitterPatter is being reloaded: the next pass finds it
            return
        _robot_tick_busy.append(asyncio.current_task())
        try:
            await core(hass).tap("tick", "robot", _robot_once)(hass)
            # Against what the last pass saw, so a row the positioning loop pruned in between is pushed too.
            rows = sorted((thing, _robot_position_signature(row)) for thing, row in core(hass).placed(DOMAIN).items())
            if rows != _robot_rows_pushed[:]:
                _robot_rows_pushed[:] = rows
                core(hass).push()
        except Exception as e:  # noqa: BLE001 - a vacuum must never stop anything else
            _LOGGER.debug("Robots not placed: %s", e)
        finally:
            _robot_tick_busy.clear()

    try:
        stop_timer = async_track_time_interval(hass, _robot_tick, timedelta(seconds=ROBOT_TICK_SECS))
    except Exception:
        stop_source()   # the setup that fails has nothing to stop it with
        raise

    def stop():
        stop_source()  # first: a source change must not publish while the reads are being cancelled
        stop_timer()
        for rs in _robot_state.values():  # reads still out must not publish after unload
            if (read := rs.pop("task", None)) is not None:
                read.cancel()
        for task in [*_robot_tick_busy, *_robot_changes]:
            if task is not None:
                task.cancel()  # a pass or a change mid-await must not publish after unload, nor read again
        # What was read before it stopped is not shown as fresh when it starts again, nor the trail drawn twice.
        _robot_state.clear()
        _robot_rows_pushed.clear()
        _robot_failed.clear()
        _layout_seen.clear()

    return stop
