# Autopilot (operator's guide)

The run keeps itself going. Your loop as operator: every 10-15 minutes run `bin/status`, act on
the `ATTENTION` list (each item gives the command), look at lines that start with `!`.
Nothing else is needed while that list is empty.

```sh
bin/status            # one screen: stage, gates, research, income, building, threats, attention
bin/status --json     # the same as data
tail -f runtime/logs/director.log     # what the director does (schedule:, heal, assault:, milestone:)
tail runtime/logs/watchdog.log        # restarts the watchdog made
```

## Who does what

| Process (tmux window) | Does | Code |
| --- | --- | --- |
| `director` | builds, researches, defends; and the autopilot parts below | `agent/director.py`, `agent/autopilot.py` |
| `watchdog` | restarts director / narrator / chatter / client when dead or hung | `agent/watchdog.py` |
| `bin/up` | starts every window that is missing (safe to run any time) | `bin/up` |

Files: `runtime/attention.json` (what needs you), `runtime/autopilot.json` (director state for
`bin/status`), `runtime/milestones.json` (launches), `runtime/budget.json`, `runtime/heal/`
(plan files as they were before a regeneration), `runtime/logs/heal.log`.

## The build queue is written by the director

Every 3 minutes, and at once when research changes, a plan is finished, a plan file changes or
the pins change, the director runs the scheduler (`agent/schedule.py`, see `docs/schedule.md`)
and rewrites `config/build-queue.json` and `runtime/budget.json`. **Do not edit
`build-queue.json`: your edit is gone at the next pass.** Edit `config/queue-pins.json`:

```json
{"first": ["power-link"],                       "built before everything, in this order"
 "after": {"steel-1": ["defense-ring-n"]},      "right behind the anchor plan"
 "hold":  ["rocket-water"],                     "never queued (wins over everything)"
 "manual": false,                               "true: the director stops writing the queue"
 "builder": "walk"}                             "robots: agent/robots.py ghosts where a network covers"
```

(The words on the right are explanations, not part of the file.) A pinned plan is queued even
when the scheduler would leave it out (research missing, `optional`). A file that does not
parse counts as `manual` and shows up under ATTENTION. `bin/schedule queue` prints the order
with reasons, pins applied. Plans that defence, power or the guard put first stay first until
they stand; plans defence takes out stay out. Remove a pin when the plan stands.

A new plan is queued by itself only when it is in `config/plan-graph.json` (or in a family
there, such as `defense-ring-`). Otherwise pin it.

## Building: several plans at once

The foreman runs up to 4 plans at a time, at most 8 builders on one plan and 24 in all
(`TEAMS`, `BUILDERS`, `CREW` in `agent/director.py`), one new team every 20 s. A team's depot
takes are reserved, so the next plan is planned on what is left; a plan that cannot pay for a
round of 10 holds the plans behind it back for 5 minutes. `bin/status` shows entities per
minute over the last 30 minutes (before the change: about 25/min at best).

## Self-healing

| Failure | What happens |
| --- | --- |
| `place: blocked at X,Y` and the plan's own inserter drops onto that spot (a dead turret's feeder) | a rescue worker (まもり/たすけ) unbuilds the feeder inserters, picks up the litter; the plan is retried a minute later and the builders place the entity before its inserters |
| `cannot place ... at X,Y (...)` or `blocked at` twice | fresh `world scan`, the plan's generator is run (table `GENERATORS` in `agent/autopilot.py`), the result is checked with the game; if it is no better the old files come back and you get an ATTENTION item |
| the same plan fails again within 2 hours, or has no generator (`defense-auto-*`, `defense-ring-*`, `radar-1`, `v2-*`, ...) | ATTENTION item with `bin/build check plans/NAME.json --partial` |
| builders fail 3 rounds in a row, research idle 5 minutes, a trigger technology that does not come | ATTENTION item |

## Assault

One `bin/assault campaign` at a time, as a child of the director. It starts when
`runtime/budget.json` allows an assault (no repairs pending, iron above the builders' reserve
+ 700) and a nest is within 2 chunks of the pollution cloud; a campaign started by hand is
adopted, not doubled. After a campaign the director waits 20 minutes (60 if nothing was
cleared, with an ATTENTION item). A campaign that only waits for the depot while repairs need
iron is stopped. To stop one yourself: `pkill -f 'bin/assault campaign'; bin/assault abort`.
To keep the director from starting any: there is no switch yet; hold iron back with
`config/plan-graph.json` `budget.assault_iron` (raise it).

## Watchdog

Every 20 s. Restarts (max 3 per 30 minutes each, then ATTENTION): a missing director,
narrator, chatter or client; a client that is disconnected (its log, or the server says the
player Claude is not connected); a director without a heartbeat for 2 minutes. A server that
does not answer RCON, or a tick that stands still, is only reported. **It never restarts the
game server, OBS or VOICEVOX and never touches stream settings; neither should you without the
user.** `bin/watchdog once` shows what it sees without acting.

## Milestones

| Milestone | State |
| --- | --- |
| trigger technologies (oil-processing after oil-east's first pumpjack runs) | checked every scheduler pass; ATTENTION if the plan works for 5 minutes and the technology has not come |
| first rocket | when the silo stands the director asks it every 30 s and launches the moment the rocket is ready. UNVERIFIED (no silo yet): an ATTENTION item tells you to watch and gives the manual launch command |
| later rockets | launched when a satellite is in the rocket; ready for 2 minutes without one: ATTENTION. Loading satellites and the rest of the endgame is `agent/rocket.py` `tick` (director part `endgame`, see docs/rocket.md). `bin/rocket hold` (file `runtime/rocket-hold`) stops both from launching |
| launches | recorded in `runtime/milestones.json`, shown by `bin/status` |

## When something is wrong

- `bin/status` says the director is DOWN or its beat is old: wait a minute (the watchdog), then `bin/up`.
- watchdog DOWN: `bin/up`.
- The queue looks wrong: `bin/schedule queue` for the reasons; pin or hold; last resort `"manual": true`.
- A regenerated plan is worse: the old file is in `runtime/heal/NAME.TIME.json`; copy it back to `plans/`.
- After editing `agent/director.py` or `agent/autopilot.py`: `bin/test`, then
  `tmux respawn-window -k -t factorio:director "cd $PWD && bin/director"`.
