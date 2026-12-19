# Rules for design subagents

You are one of about ten agents working in this repository at the same time. The game is live
on a public YouTube stream and a director process is building the factory while you work.

## Read first
- `README.md`, `docs/architecture.md`, `docs/base.md` (bus layout and conventions)
- `docs/plan.md` (tech order, pack totals), `docs/ratios.md`, `docs/oil.md`, `docs/defense.md`
- `agent/layout.py` (Plan, Bus, routers), `agent/base.py` (stages), `agent/oil.py` (a stage
  generator written outside base.py: a good model for yours), `agent/world.py` (SQLite map)

## Facts
- Factorio 2.1.25, base game only, default difficulty. Never change game settings.
- Recipe times differ from older versions: always read them from the game or `bin/world sql`
  (tables recipe, ingredient, product, tech, machine, stock, sample, entity, resource, water).
- Rows are limited by single inserters (about 50 items/min each), see `bin/doctor`.
- The bus runs north from (8,-24), lanes 3 tiles apart; next free lane x is 59 (35 plastic, 41 steel, 44 bricks, 47-56 blue science,
  38 sulfur are taken). Rows sit west of the bus in 12-tile bands; the last band's top is
  y=-197 (blue pack); the next band top is y=-209. Enemy nest at about (108,-148).
- Plans are JSON in `plans/`; `bin/build check plans/X.json --partial` asks the game whether
  everything can be placed (read-only). `bin/oil check PLAN...` checks overlaps, fluids, power.

## Hard rules
- Do not build, scrap, or change anything in the game. Read-only RCON only.
- Every RCON call must be cheap: bounded areas only (never search the whole surface, never
  an area above 4000 tiles a side), no chunk generation, no charting. A slow call freezes the
  stream; one already disconnected the viewers.
- Do not speak on the stream (`bin/say`), do not touch OBS, Chrome, `secrets/`, or
  `config/build-queue.json`, `config/roster.json`.
- Edit only the files your task names as yours. For any change you need in a file you do not
  own, put an exact patch in your final report instead.
- Do not commit or push. Others may commit your files; ignore that.
- Do not start long-running processes or more subagents.
- Check your plans against every other plan in `plans/` (reserved ground) and regenerate after
  `bin/world scan`-fresh data; other agents are adding plans while you work, so re-check at the end.

## Final report
What you made (files), the numbers behind the design, what you verified and how, what is
unverified, and the exact patches needed in files you do not own. Plain and short.
