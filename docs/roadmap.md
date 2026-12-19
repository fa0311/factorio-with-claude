# Roadmap: from here to the rocket and the satellites

For the operator. Everything is built by queueing plans; nothing below asks you to design.
Written 2026-12-19 at game tick about 655,000 (3.0 h), with red and green science running,
steel-1 just finished and oil-east being built.

## How to run it

```sh
bin/integrate check          # do the plans connect? (offline, 1 s) Run it after ANY generator is rerun.
bin/schedule queue           # the order the scheduler proposes and why each plan waits (offline)
bin/schedule bottleneck      # the one thing that holds everything up now
bin/techplan queue           # top up the research queue (the director does it every minute)
bin/techplan status          # current research, what is left to the rocket
bin/doctor                   # what is broken or limiting in the game, worst first
bin/doctor row Y             # one band in detail (Y = a row inside the band, see the stages)
bin/build verify plans/X.json   # what of a plan is still missing
bin/build check plans/X.json --partial   # can it be placed? (read-only)
bin/rocket status            # the endgame: kit, silo, parts, launch
```

- The director rewrites `config/build-queue.json` from `agent/schedule.py`. To change the order,
  edit `config/queue-pins.json` (`first`, `after`, `hold`), never the queue.
- A plan is queued only when its recipes are researched and its `needs` (config/plan-graph.json)
  stand. `bin/schedule queue` lists every plan that waits and the research it waits for.
- Research is queued by `agent/techplan.py` (the director, every minute; `bin/techplan plan` shows
  the order). See "Research order" below. oil-processing was a trigger (first pumpjack).
- The ledger of who hands what to whom is `config/interfaces.json`. `bin/integrate links`
  prints every handover with its tile; `bin/integrate lanes` the supply and demand of each lane.
- Regenerating a generator (`bin/late all`, `bin/oil2 all`, `bin/links all`, ...) moves poles and
  belts of plans around it. Do not regenerate plans that stand or are half built
  (`oil-east`, `oil-water`, `mine-stone-1`, `east-iron-1` once started). After any regeneration:
  `bin/integrate check`, then `bin/oil check PLAN`.

## The order (from `bin/schedule queue`, with all research assumed)

```
mine-stone-1 > stone-link > stone-north > oil-east > oil-refinery > oil-chemistry > blue-pipe >
blue-cable > blue-engine > blue-labs > mine-copper-2 > blue-circuit > blue-pack > oil-advanced >
defense-g-oil-west > oil-west > oil-refinery-2 > oil2-coal > oil2-plastic > east-iron-guard >
coal-nw-1 > east-iron-1 > purple-circuits > steel-2 > purple-pack > purple-labs > yellow-lds >
yellow-chem > yellow-pack > (defence and power as needed: defense-2-factory, defense-5-*,
coal-nw-guard, coal-nw-2, power-4, power-5) > coal-2-iron > coal-2-copper > coal-2-rest >
coal-2-east > east-iron-2 > rocket-water > rocket-feed > rocket-smelt > rocket-oil >
rocket-crude > rocket-rows > rocket-kit > rocket-silo > rocket-satellite > rocket-pad >
late2-military > late2-labs
```

Plans of generators still being written (v2-*, mall-*, robots-*, power2-*, radar-2-*,
defense-ring-*) are not part of this chain; the ledger ignores them.

## Research order (agent/techplan.py `TIERS`, 2026-12-19 23:10)

One technology researches at a time, so the order is a priority list:

1. **survival**: physical-projectile-damage-3, weapon-shooting-speed-3, -4, -4, -5, -5, laser,
   laser-turret, laser-weapons-damage-1/2, laser-shooting-speed-1/2, military-3. They need military
   packs. A tech that no lab can feed stops all research, so each one waits until the military
   packs in stock (made minus used, from the production statistics) cover its whole military
   cost. Then it goes to the head of the queue; the interrupted tech keeps its progress. They are
   taken strictly in order. laser comes only together with laser-turret. stronger-explosives is
   left out: no turret uses explosives. `bin/techplan military` shows the stock, when each tech is
   due by the evolution forecast (0.4 = medium spitters, 0.5 = big biters; from bin/threat's
   history) and the packs/min that meets every deadline (about 6/min at 23:00).
2. **growth** (the user: growing the factory comes before research): mining-productivity-2,
   bulk-inserter, inserter-capacity-bonus-1/2 (-2 gives every inserter 2 items a swing; red and
   green only), advanced-material-processing-2, worker-robots-speed-2, worker-robots-storage-1,
   logistic-robotics.
3. **robots** and **mining** of the purple/yellow stage: worker-robots-speed-3/4, storage-2/3,
   logistic-system, mining-productivity-3.
4. **rocket**: the rest of the rocket-silo tree.
5. **later**: uranium-mining, uranium-processing, nuclear-power (power use is 13% of capacity). Move
   it up when the power forecast says steam cannot keep 2x headroom.

Big biter (375 hp, 8 flat and 10% physical armour) against a gun turret with piercing rounds,
damage per turret-second: about 41 now (damage-2, speed-2), 104 after the -3s, 202 after the -4s,
338 after the -5s.

Military packs are not made yet: see "Open" 2. Until they are, the survival tier simply waits.

## Stage 1: stone, bricks, steel (now)

| | |
| --- | --- |
| Queue | `mine-stone-1` (18 entities left), `stone-link`, `steel-2` when 48 steel and 80 bricks are in the depots |
| Research | none |
| What it does | `stone-link`: a splitter in the stone belt at (-78,15..16), belt to brick-1's first tile (-70,-42): brick-1 (4 furnaces, stands idle today) makes 75 bricks/min into bus lane x=44. One inserter at (-59,-25) takes coal off the iron furnace line to the coal belt of the stone mine's own brick furnaces (-70,17): no chest is refilled by hand any more |
| Verify | `bin/doctor row -39` (brick-1's furnaces working, coal on y=-41); bricks arriving in the depot chest (24,-46); `bin/doctor row 14` (mine-stone-1's furnaces have coal) |
| Risk | `mine-stone-1` stops at its coal chest (`put` 400 coal, the depots hold none). The chest is only a start-up buffer now: let the builder skip it (`--partial`), the belt behind it is fed by stone-link |
| Fallback | bricks short: the 4 furnaces at the stone mine fill the depot chest (-58,11) too |

## Stage 2: oil and blue science (30/min)

| | |
| --- | --- |
| Queue | `oil-east` (sets off oil-processing), `oil-refinery`, `oil-chemistry`, `blue-pipe`, `blue-cable`, `blue-engine`, `blue-labs`, `mine-copper-2`, `blue-circuit`, `blue-pack`; then `oil-advanced` |
| Research | oil-processing (trigger), sulfur-processing, plastics, advanced-circuit, chemical-science-pack; then advanced-oil-processing, lubricant. All automatic |
| Handovers | steel (41,-142) from steel-1 30/min = exactly the engines' 30; plastic (35,-140) 90/min; sulfur (38,-141); copper lane x=11 needs 300/min: `mine-copper-2` (+300) must stand before `blue-circuit` (the graph says so) |
| Verify | `bin/techplan status` shows oil-processing researched within a minute of the first pumpjack; `bin/doctor row -168` (engines), `-180` (red circuits), `-192` (blue packs); blue packs on the belt x=-21 going south; `bin/doctor` shows chemical packs in the labs at 25-30/min |
| Risk | crude: 40.8/s is 98% of what blue needs and falls 12% an hour. Steel: builders taking steel from the depot (24,-41) slow the engines one for one |
| Fallback | queue `oil-advanced` as soon as advanced-oil-processing is done (same refineries, twice the gas: the builder switches the recipes, the plan `replaces` oil-refinery and oil-chemistry; do not rebuild those two afterwards, `bin/build repair` knows); `steel-2` for steel |

`oil-advanced` is a later version of `oil-refinery` + `oil-chemistry`: queue it after them, never
instead of them before its research. Its sulfur inserter is a fast inserter (blue 0.25/s + acid 0.54/s).

## Stage 3: more of everything (while blue research runs)

| | |
| --- | --- |
| Queue | `defense-g-oil-west`, `oil-west`, `oil-refinery-2`, `oil2-coal`, `oil2-plastic`; `east-iron-guard`, `east-iron-1`; `coal-nw-guard`, `coal-nw-1` (power); `stone-north`; `coal-2-copper` early (see risk 1) |
| Research | fluid-handling (done), advanced-oil-processing; nothing else |
| What it does | oil-west: +81.7 crude/s through one pump at (-85,-155) (the trunk now runs along y=-128 and no longer passes under oil-advanced's water riser at (60,-129) or stands on a lab's inserter tile). oil-refinery-2: crude 40 -> 80/s. oil2-plastic: plastic 90 -> about 450/min. east-iron-1: 188 plates/min to the head of the second iron lane (59,-152) and 52 steel/min into lane 41 at (42,-66). stone-north: stone to (62,-210) |
| Verify | `bin/doctor` crude and gas flows; `bin/integrate at 59 -152`; iron plates standing on the belt at (59,-152) (they have no taker until purple-circuits is built: that is right); `bin/doctor row -122` (new plastic plants) |
| Risk | west nest (-250,-55) is 95 tiles from the west wells: `bin/assault` first or expect attacks on the pumpjacks. The oil-west pole line and coal-nw-1's line share poles: either can be built first |
| Fallback | without oil-west the refineries starve slowly; science goes on at the pace of the east field |

## Stage 4: purple and yellow science

| | |
| --- | --- |
| Queue | `purple-labs` (after production-science-pack), `purple-circuits`, `steel-2`, `purple-pack`, `yellow-lds`, `yellow-chem`, `yellow-pack`; `coal-2-east`, `east-iron-2` |
| Research | production-science-pack, low-density-structure, battery, electric-engine, robotics, processing-unit, utility-science-pack, modules, productivity-module (all in the tree, automatic) |
| Handovers | iron from lane x=59 (not lane 8, which red, green, blue and steel use up); copper lane 11; plastic 35; sulfur 38; steel 41; bricks 44 from (44,-143); stone 62 from (62,-210); lubricant from oil-advanced's tank through the pipe at (54,-147); water from (61,-150) |
| Verify | `bin/doctor row -216` (circuits), `-240` (purple), `-252` (LDS), `-264` (acid, batteries), `-276` (yellow); purple and yellow packs coming south on x=-70 / -72 and into all 16 labs' long inserters (`bin/doctor row -131`, `-119`) |
| Risk 1 | **Copper is the pace of the whole stage.** Lane 11 gets 525/min (630 with `coal-2-copper`: copper-1 has ore for 330 but furnaces for 225). Red, green and blue take 300. Purple and yellow at their design 19.3/min would take 1,332. What is left gives about 3 to 5 packs a minute of each: 1,600 purple and 1,000 yellow units are 5 to 8 hours. This is not designed away (see Open) |
| Risk 2 | Iron lane 59 carries 188/min (375 after `east-iron-2`) of the 595 the rows take at design; enough at the copper-bound pace. Steel 195 of 242 |
| Risk 3 | The ground north of y=-256 was not charted when the bands were planned and a nest stood at (-110..-97, -279..-265): `bin/threat`, clear it, `bin/build check --partial` each band before queueing |
| Fallback | Research mining-productivity-1/2 (queued automatically) for +10% each. If the labs starve of blue while purple waits for copper, that is expected: the lanes share the copper |

Labs: 24 stand; blue reaches 14 of the planned 16 lab spots by plan, purple and yellow all 16.
The labs are not the limit while copper is. `late2-labs` (32 labs, all seven packs) is the
planned growth and comes with the satellite stage.

## Stage 5: the rocket block (start as soon as advanced-material-processing-2 is done)

| | |
| --- | --- |
| Queue | `power-5`, `rocket-water`, `rocket-feed`, `rocket-smelt`, then `rocket-oil`, `rocket-crude`, `rocket-rows`, `rocket-kit`, `rocket-silo` |
| Research | advanced-material-processing-2, electric-energy-distribution-1 (done), advanced-oil-processing, processing-unit, low-density-structure, rocket-fuel, electric-engine, lubricant, concrete (done), rocket-silo. All automatic |
| What it does | `rocket-feed` (new): 15 drills on bands C and D of the east iron patch, ore along y=-22 to the inlet (108,-16), 450/min; a third coal inserter at (56,-27) and two off the east trunk at (101..102,-29), coal down x=100 to the inlet (110,47); 19 poles so that all of rocket-smelt has power without rocket-rows. The block makes everything else itself |
| Verify | `bin/rocket check`; `bin/doctor row -11` (iron furnaces get ore), `bin/doctor row 50` (plastic plants get coal), parts in the three chests beside the silo; `bin/rocket status` |
| The silo | `rocket-kit` makes the silo item from eight chests. They are filled by the endgame runners (`bin/rocket kit`, the director runs `rocket.tick` every minute) from the depots and the silo's buffer chests, then `bin/rocket silo` places it, `bin/rocket fit` puts in the modules, `bin/rocket launch` launches. `bin/rocket status` says which step is next |
| Risk | Power: the block draws about 30 MW; the scheduler puts coal-nw-1/2 and power-5 in front when the load nears the capacity: do not hold them. Ore 450/min is 66% of the rows' design: 100 parts take 78 min instead of 51 (two drill sites at (457,-3) and (460,-3) are left out because a tree stands on the ore and `bin/build check` refuses such a tile; after the patch to agent/build.py in Open, remove the `wild` line in `agent/links.py` `rocket_feed` and run `bin/links rocket-feed`), and parts pile up long before the silo research ends. The kit wants 1,200 steel from depots that hold 200: `bin/rocket kit` carries it over several trips |
| Fallback | `bin/rocket status` names what the kit lacks; anything in `config/depots.json` chests is carried automatically |

## Stage 6: satellites and space science

| | |
| --- | --- |
| Queue | `rocket-satellite`, `rocket-pad`, `late2-military`, `late2-labs` (the scheduler queues them once `rocket-silo` stands); `rocket-crack` by hand in `config/queue-pins.json` when the light oil tank stays full |
| Research | battery, electric-energy-accumulators, solar-energy (in the tree); military-science-pack (30 units, in techplan's list: late2-military does not build with its recipe locked); circuit-network for rocket-crack; productivity-module-3 for the silo |
| What it does | satellite built beside the silo and loaded by inserter; space science lands on the pad (106,-216), goes to (101,-209) and north on lane x=101 of `late2-military` to the 32 labs of `late2-labs` |
| Verify | `bin/rocket status`; space packs on lane 101; `bin/doctor row -302`, `-314` (new labs) |
| Risk | see Open 2 to 5 |

## Open (known, not closed today)

1. **Copper for purple and yellow** (risk 1 above). The only large source in reach is the east
   copper patch, which rocket-smelt mines (39 drills, 1,170/min) for the rocket rows, and those
   rows stand idle once their chests are full, hours before the silo research ends. The link to
   build: splitters at the west ends of rocket-smelt's plate belts (193,4) and (193,11), one belt
   north to y=-23, west beside rocket-feed's ore belt to the gate x=96, into the head of the
   copper plate belt (52,-24): up to 375/min more on lane 11 (belt limit 900). It needs
   rocket-smelt early and a change in `agent/rocket.py`, which its owner was editing.
2. **Military packs are not made.** `late2-military` (band -293, 36/min) waits for yellow-pack and
   rocket-pad in plan-graph, and that is not just a wrong edge: it takes its iron, steel and copper
   from lanes that the stage-1 plans lay north, coal from (92,-210), which nothing feeds, and it
   sends its packs only to the late2-labs. A 15/min block that puts packs on the free north lane of
   blue-pack's pack belt (y=-190, heading west to the labs) would feed all 32 old labs. It was
   tried at band -206 and does not fit there: the defence ring (defense-ring-nw turrets at
   (-14,-206), (-10,-206), (2,-206); defense-5-nw poles at y=-202 x=-31..-16; a power2 big pole at
   (-22,-205)) and robots-fab east of the bus (x 64..120, y -203..-189) hold that ground. Coal has
   no route north outside the bus columns. Open.
3. The sulfuric acid plant of the rocket block eats iron plates from a chest (146,48) loaded once
   with 400 (= 20,000 acid): enough for the first rocket and one satellite, then about 200 a launch.
4. Radars for the satellite (5 a launch) come from a chest (130,37) nothing fills.
5. `rocket-pad`'s two poles hang on a pole of the draft `v2-labs`; the pad's inserter has no power
   until that changes (wire from late2-military's poles in `rocket.pad()`).
6. Coal: the starting field holds about 96,000 for fuel. `coal-nw-1/2` (36 MW at the north-west
   field) and `coal-2-*` (steel furnaces) are the answer and are in the queue; watch
   `bin/outposts coal`.
7. A tree on ore: the placement test in `agent/build.py` (the Lua in `check`, the `skip` table)
   lists the ore under a tree as the thing in the way, so a drill or belt there is refused
   instead of the tree being cut. Add `resource = true` to that `skip` table, run `bin/test`,
   restart the director. Until then `rocket-feed` leaves two drill sites out (stage 5).

`bin/integrate check` prints these as accepted findings with the same reasons; anything it calls
open is new.
