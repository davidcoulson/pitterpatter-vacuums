# Sextant: Vacuums

Shows your robot vacuums on the plan of
[Sextant](https://github.com/davidcoulson/sextant), which shows where people,
pets and things are in the house, in Home Assistant.

A vacuum is placed from its own map, so it needs no tag and no Bluetooth.

## What it needs

- Sextant 2026.12.28.2 or later, installed and set up. If it is missing or too
  old, Sextant: Vacuums waits and Repairs says what to do.
- Home Assistant 2026.10.0 or later.
- A Roborock with the Roborock integration, or an Ecovacs with the Ecovacs
  integration and Ecovacs Map Data. Sextant's page on
  [vacuums](https://github.com/davidcoulson/sextant/blob/main/docs/things.md)
  says which version and which sensor.

## Install

1. In the Home Assistant Marketplace, add
   `https://github.com/davidcoulson/sextant-vacuums` as a custom
   repository of the type Integration, and download it.
2. Restart Home Assistant.
3. Under Settings > Devices & services, add **Sextant: Vacuums**. There is
   nothing to fill in.
4. Refresh the browser.

It takes the vacuums over from Sextant as they are: those you lined up stay
lined up, and their sensors keep their names and history. The sensors stay
Sextant's own.

## Line a vacuum up

Open **Things** in Sextant and find **Robot vacuums**. Pick the floor and choose
**Line up**: rooms with the same name on both maps are matched, and the robot's
map is laid over the floor. Then select the robot on **Live** and use **Mark
dock**, which is needed if only two rooms match.

How often a vacuum that is out is asked where it is, is a setting on Sextant's
Tuning page.

## Load an update without a restart

An update comes out after a Sextant release that changed Sextant: Vacuums, and
has that release's version number.

After downloading an update, run this action (admins only), then refresh the
browser:

```yaml
action: sextant.reload_code
data:
  integration: sextant_vacuums
```

A restart works too, and is needed when an update changes the config flow.

## Disabling and removing

**Disabling it stops placing the vacuums** until you enable it again or remove
it. Sextant does not place them in its stead while it is only disabled. The
vacuums stay lined up, and their sensors stay.

To remove it:

1. Under Settings > Devices & services, delete the **Sextant: Vacuums** entry.
   Sextant then places the vacuums by itself again, as before the add-on. A
   later Sextant release will take its own part out; from then on, removing
   this add-on ends the placing of vacuums.
2. Only then remove the download in the Marketplace, and restart Home Assistant.

If it fails to start, or its files were deleted while its entry is still there,
Sextant says "Sextant: Vacuums is not running" in Repairs. The repair clears
itself when it runs again.

## Problems and source

Report problems at [Sextant's issues](https://github.com/davidcoulson/sextant/issues).
This repository is built from `addons/sextant_vacuums` in
[Sextant's](https://github.com/davidcoulson/sextant), so send changes there.
