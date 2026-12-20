# Power-critical plans (`bin/powercrit`, agent/powercrit.py)

On 2026-12-20 between 16:00 and 16:27 power use fell to 5 MW of 54 MW and 370 machines browned out.
The home coal patch had run dry, so all the coal came from the north-west outpost. Three small poles
of coal-nw-mine were lost and a 24-pole island with 12 coal drills went dark. Less coal made less
power, which is a death spiral. Three things failed together:

- the casualty breaker barred coal-nw-mine (workers had died there);
- the scheduler's builder split (`schedule.allocate`) rounded coal-nw-mine down to no builders,
  so the foreman never looked at it even though it headed the queue (8 free builders, about 20
  plans of weight 1.0);
- power2 printed "home coal 139,210 = 7.8 h": it summed every coal tile in a box, including the
  tiles no drill reaches.

## The rule

A plan is **power-critical** when it owns part of the chain that fuels or wires a standing
boiler. The chain is found from the plan files plus the game's own belts and poles (world.db),
not from a hand list:

- fuel: inserters that drop into a boiler → the belt (or boiler) they pick from → every belt
  upstream through undergrounds and splitters → the drills that drop onto it (on coal);
- wires: every electric drill and inserter of that chain → the poles from one that covers it to
  one that covers a steam engine. The path prefers standing poles, so a missing pole on it is a
  real break.

A **power-critical repair** is a plan that has stood (90 % or more) at least once and has lost a
critical entity. The list of plans that have stood is kept in the file, so a plan stays a repair
when an attack takes more than a tenth of it. A plant still being built, such as the north blocks,
is new work and is scheduled as usual.

| where | what happens |
|---|---|
| `schedule.assess` | repairs go first in `urgent`, ahead of attacked plans |
| `schedule.allocate(first=urgent)` | every urgent plan that got materials gets a builder before the rounding gives builders away |
| `casualty.barred` | a repair is not barred; its deaths still count |
| `director.foreman` → `powercrit.watch` | a repair not being built is logged and raised as `director/power-critical` (level error), with the reason |
| `powercrit.alarm` | **brownout**: if use is below 50 % of capacity while 20 % or more of the standing boilers have no fuel, `bin/status` shows `! BROWNOUT` and `director/brownout` (level alarm) names the broken link: missing critical entities, chain drills reporting no_power, or a dry patch |

The analysis takes about 2 s (no RCON). It runs inside `schedule.assess`, with results cached for
120 s, and is written to `runtime/power-critical.json`.

    bin/powercrit                 critical plans, roles, missing entities
    bin/powercrit chains          per boiler group: the plans it hangs on, what is missing, dark or dry
    bin/powercrit guard [--save]  bastions between nests within 200 tiles and the critical sites
                                  (defense3.fronts and bastion_plan; nests from threat-nests.json
                                  and explore-danger.json); --save writes plans/bastion-pc-N.json

Note: machine statuses in world.db can be stale for far strips. A "no power" in the alarm text
comes from world.db, so check it with `bin/doctor` before acting on it.
