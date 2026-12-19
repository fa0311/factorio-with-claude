# Retiring plans (`agent/retire.py`)

A plan that is superseded or is debt (it makes weak items, starves the rows behind it, feeds
nothing that is kept) is retired, then what it built is scrapped by workers. Retiring is the
only way to edit `config/plan-graph.json` and `config/queue-pins.json` for a removal: never
delete an entry by hand.

```sh
python3 -m agent.retire --dry NAME...                 # what would change
python3 -m agent.retire NAME... --why="reason"        # do it
python3 -m agent.retire list                          # runtime/retired/ with the reasons
python3 -m agent.retire check [--fix]                 # a retired plan whose file came back
python3 -m agent.retire --stage=a|b [--dry]           # the named stages in STAGES
```

What it does:
- moves `plans/X.json` to `runtime/retired/X.json` (the director stops queueing and
  rebuilding it; `bin/build scrap` may then take its entities down);
- drops X from plan-graph `plans`, every `gives.covers`, `budget.builder_supply`, and from
  queue-pins `first`, `hold`, `after` (anchor and members);
- a need on X is not just cut: it becomes the kept plan that `replaces` X (oil-advanced for
  oil-refinery and oil-chemistry; that plan also takes over X's needs, tech and the gives it
  lacked), or else X's own needs, so no dependency is lost;
- appends one line per plan to `runtime/retired/log.jsonl`.
- refuses power, defence, the builders' chain and the east switch-over (KEEP_PREFIXES) unless
  `--force` is given on the operator's word.

## Deciding keep or retire

1. Who takes from it? `bin/integrate graph`, `bin/integrate at X Y`, and the Model's `feeds()`
   (belt and inserter handovers between plans), depot chests in `config/depots.json` that its
   inserters fill, and power: poles of it that carry power to a kept plan.
2. Is it delivering? `bin/doctor --all` (ROWS), `runtime/census.json`.
3. A plan that feeds a kept plan stays until that consumer has another source ("stays
   because"). A plan whose output is a weak tier (yellow belt, plain inserter,
   assembling-machine-1, stone furnace, small pole, firearm magazine, wooden chest) when a
   better tier is researched goes even if it works, unless defence or the builders hang on it.
4. Write the list with one reason a line (runtime/demolition.md is the 2026-12-20 example).

## Scrapping after retiring

`bin/build scrap X1 Y1 X2 Y2 N` takes down what stands on no plan's spot. After retiring, that
includes the retired plan's entities, but also every standing piece nobody planned (hand-built
joins, bus stretches that kept plans take from). So scrap only the retired plan's own
entities, minus what is load-bearing:

- the list: world entities on a retired plan's spot, not on a kept plan's spot, not a depot
  chest, not a KEEP kind (turrets, walls, radars, big/medium poles, substations);
- minus belts upstream of a kept plan (follow the belts back from every kept inserter's pick-up
  tile and every kept belt's feeder until a kept tile);
- minus small poles without which a kept consumer loses power (compare powered consumers with
  and without the doomed poles; spare the fewest that restore them);
- then `build.scrap(x1, y1, x2, y2, workers, only=[(name, x, y), ...])` per box of at most
  64x64, after a `dry=True` look. Where a roboport network covers the box the robots take the
  entities down (items go to the network's storage chests), else helpers do and hand in at the
  return chests.
- `bin/build sweep X1 Y1 X2 Y2` afterwards; count the box before and after.

## Known gap

The director's self-healing (`agent/autopilot.py` GENERATORS) reruns a whole generator, e.g.
`bin/blue all`, when one of its plans cannot be placed; that writes the retired siblings
(blue-pack, blue-labs) back into `plans/`. They are not queued (no plan-graph entry) but they
would protect their spots from a scrap. `python3 -m agent.retire check --fix` removes them;
the lasting fix is in autopilot.heal: after the generator ran, delete `plans/X.json` for every
X in `runtime/retired/` (patch in the 2026-12-20 report).
