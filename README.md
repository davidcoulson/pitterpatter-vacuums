# PitterPatter: Vacuums

Shows your robot vacuums on the plan of
[PitterPatter](https://github.com/davidcoulson/pitterpatter), which shows where people,
pets and things are in the house, in Home Assistant.

A vacuum is placed from its own map, so it needs no tag and no Bluetooth.

## What it needs

- PitterPatter 2026.12.28.2 or later, installed and set up. If it is missing or too
  old, PitterPatter: Vacuums waits and Repairs says what to do.
- Home Assistant 2026.10.0 or later.
- A Roborock with the Roborock integration and its
  `roborock.get_vacuum_map_rooms` and `roborock.get_vacuum_current_position`
  actions (see [Line a vacuum up](#line-a-vacuum-up)),
  or an Ecovacs with the Ecovacs integration and Ecovacs Map Data (see
  [Ecovacs Deebot](#ecovacs-deebot)).

## Install

1. In the Home Assistant Marketplace, add
   `https://github.com/davidcoulson/pitterpatter-vacuums` as a custom
   repository of the type Integration, and download it.
2. Restart Home Assistant.
3. Under Settings > Devices & services, add **PitterPatter: Vacuums**. There is
   nothing to fill in.
4. Refresh the browser.

Vacuums you lined up before, here or in a PitterPatter that still placed them
itself, stay lined up, and their sensors keep their names and history. The
sensors stay PitterPatter's own.

## Line a vacuum up

Roborock vacuums do not advertise over Bluetooth, but each knows exactly where
it is on its own map. Open **Settings → Household** in PitterPatter and find the **Robot vacuums**
card at the bottom of the page, which lines that map up with one of your
floors. The floor needs a scale, set on the Edit page. Lining up is for Home
Assistant administrators. To set a vacuum up:

1. Pick the floor the vacuum cleans and press **Line up**. PitterPatter reads
   the robot's map once, pairs the rooms both maps name - by room name, or
   by the Home Assistant area a room is linked to, so the robot's "Sam
   Bedroom" finds the room linked to `sam_bedroom` - and fits the robot's
   map onto the plan: turned, moved and (usually) mirrored, never stretched,
   because the robot's millimetres are real ones. The card shows how well
   the rooms agree (a few tenths of a metre is good) and any room left out
   because the two maps disagree about it; a Foyer that is the front hall on
   one map and the whole open ground floor on the other is typical. The
   fit's numbers, read counts and unmatched rooms are under **Details**.
2. Once two rooms match (Live can only mark the dock of a robot it already
   shows), on Live, select the robot and use **Mark dock**
   (<ha-icon icon="mdi:home-import-outline"></ha-icon>), then tap where
   its dock is. The robot reports its dock itself, so it need not be on it.
   The dock counts for three rooms, and it is the only way to settle a map
   with just two matching rooms, which cannot tell a mirrored map from a
   turned one.

After that the robot is a thing like any other - `sensor.vacuum_<name>_pitterpatter_room`,
`_floor`, `_spot`, `_location` (with the vacuum's own state in
`vacuum_state`), a trail on Live and a history. While docked it is at its
dock and is not polled; while out it is asked where it is every
`robot_poll_secs` (30 s). Roborock reads fetch and parse its map; Ecovacs uses
Home Assistant's `ecovacs.raw_get_positions` action. A failed read keeps the
last position; Ecovacs positions are accepted only when the response reports
`invalid: 0`. Once the last position is older than `position_timeout` (five
minutes by default), the vacuum is no longer shown until a read succeeds.

A Roborock that keeps a map per floor is placed only while the map it was
lined up on is the one it has selected. Carried to another floor, it reports
positions on that floor's map, so PitterPatter stops placing it and the card says
which map it is on, until it is back.

A Roborock needs the `roborock.get_vacuum_map_rooms` action, which Home Assistant's
built-in Roborock integration does not have yet; the
[roborock override](https://github.com/davidcoulson/ha-roborock-override)
2026.9.3.2 or later adds it. It also needs `roborock.get_vacuum_current_position`,
to follow the robot while it is out.

To stop placing a vacuum, press the bin button (**Stop placing**) on its card.

## Ecovacs Deebot

Install the official Ecovacs Home Assistant integration and the
[Ecovacs Map Data companion integration](https://github.com/ju1ced/ecovacs-map-data).
The companion exposes room polygons, the active map's rotation, and separate
`deebot` and `charger` positions through a `sensor.*_map_geometry` entity; it
uses the existing Home Assistant connection and makes no additional cloud
requests.

In the **Robot vacuums** card, choose the Deebot's map geometry sensor (PitterPatter
will suggest one on the same device), select the floor, and press **Line up**.
Rooms match by name or linked area; use **Room-name overrides** when an
Ecovacs room name needs an explicit plan-room match. PitterPatter fits the sensor's
room geometry and charger to the floor, then uses Home Assistant's
`ecovacs.raw_get_positions` action to follow the robot while it is away from
the dock. Polling uses the shared `robot_poll_secs` interval; the selected
geometry sensor is still needed for room alignment, map rotation and dock
position. The first time, match at least two rooms, with overrides if needed;
then mark the dock on Live if the room matches alone cannot settle the fit. The companion sensor must have an active map and usable room
geometry before alignment. If the action read fails, has an invalid position,
or reports a different map, PitterPatter keeps the last good position.

## Settings

In PitterPatter's **Settings**, switch on **Expert**, then open **Expert tools → Tuning → Robots and mmWave**:

| Setting | Default | What it does |
|---|---|---|
| `robot_poll_secs` (Robot position every) | 30 s (10 to 600) | how often a robot vacuum that is out is asked where it is; docked robots are not polled. Roborock fetches and parses its map; Ecovacs uses Home Assistant's `ecovacs.raw_get_positions` action while the geometry sensor continues to provide alignment data. |

## Sensors

A lined-up vacuum's `sensor.vacuum_<name>_pitterpatter_room`, `_floor`, `_spot` and
`_location` are PitterPatter's own sensors. PitterPatter: Vacuums supplies the position
and `vacuum_state`. A vacuum never counts towards a room's occupancy.

## Load an update without a restart

An update comes out after a PitterPatter release that changed PitterPatter: Vacuums, and
has that release's version number.

After downloading an update, run this action (admins only), then refresh the
browser:

```yaml
action: pitterpatter.reload_code
data:
  integration: pitterpatter_vacuums
```

A restart works too, and is needed when an update changes the config flow.

## Known limits

- A vacuum that is `unavailable` or `unknown` is not placed.

## Disabling and removing

**Disabling or removing it stops placing the vacuums** until it is back:
PitterPatter does not place them itself. The vacuums stay lined up, and their
sensors stay.

To remove it:

1. Under Settings > Devices & services, delete the **PitterPatter: Vacuums** entry.
   An older PitterPatter, which still has its own part for vacuums, then places
   them by itself again.
2. Only then remove the download in the Marketplace, and restart Home Assistant.

If it fails to start, or its files were deleted while its entry is still there,
PitterPatter says "PitterPatter: Vacuums is not running" in Repairs. The repair clears
itself when it runs again.

## Problems and source

Report problems at [PitterPatter's issues](https://github.com/davidcoulson/pitterpatter/issues).
This repository is built from `addons/pitterpatter_vacuums` in
[PitterPatter's](https://github.com/davidcoulson/pitterpatter), so send changes there.
