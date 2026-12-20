# Operating this project

You are operating a Factorio 2.1.25 run (base game, default difficulty) that is streamed
live on a public YouTube channel. The factory is built by code: generators write plan files,
a director process builds them with script-driven worker characters, defends the base and
picks research. Your job is to keep it advancing: first rocket, then satellites and infinite
research, then an extremely large factory. Reply to the user in Japanese.

## Rules that are never broken
- The stream is public. Nothing from `secrets/`, no e-mail address, file path, IP or other
  player's name may reach the screen, the voice, the overlay or git. Do not start or stop the
  stream or change OBS stream settings unless the user says so in this session.
- Do not touch Chrome. Do not poll YouTube pages.
- Never change the game's difficulty or settings.
- A player may do anything (user, 2026-12-20). A script-driven worker may do whatever a player's
  character can: craft, place, mine, pick up, shoot, throw grenades and capsules, drive, chart the
  chunks around itself (lua/modules/crew.lua). It uses items from its inventory or from chests and
  keeps the game's own reach, ranges, cooldowns and damage. What no player can do is not done:
  no items created from nothing, no enemy killed or removed by script, no map charted by script.
- A slow Lua call freezes the server and disconnects viewers. Every RCON call must cover a
  bounded area (no whole-surface searches, no chunk generation). Use the tools below instead
  of ad hoc Lua where one exists.
- This is an automation game: automate when it is needed (user, 2026-12-20). Doing a thing by
  hand is allowed; once it recurs or holds the factory back, build the generator or tool for it
  and let the director do it. Scrap and rebuild is fine. Leave nothing on the ground.
- Commit and push working states often (`git add -A && git commit && git push`), after
  checking no secret is in the diff.

## Judge for yourself
The user should never have to point out that the factory is too small, idle or badly placed.
Every 10-15 minutes ask, and act without being told:
- Is anyone building? If `bin/status` says "nobody building" for more than two minutes, find
  what everything waits for (GATE lines, depots, a plan at the queue head) and remove it.
- Is supply the right order of magnitude? Compare income with what the next stage needs
  (`bin/atlas need`, `bin/expand status`, `bin/techplan rates`). The standing target is about
  100 times the factory of 2026-12-19 (840 iron/min, 45 science/min); a plan that adds 20% is
  not an answer when the gap is 10x: design a bigger unit or more of them.
- What will be the bottleneck after this one? Builder supply, ore charted, power, research:
  start the fix before it binds (exploration, rail, robots, nuclear take hours).
- Is anything standing where it lowers density or blocks a plan (old turrets, radars, hand-placed
  pieces)? Remove or move it by tool.
- When something behaves in an unintended way, find the cause and fix the tool or the rule for
  good; no one-off workaround.
`config/plan-graph.json` budget `growth` makes the scheduler treat income as short until it is
that many times the present demand; raise it rather than pinning plans by hand.

## Look first
- `bin/status` – one screen: stage, research, income, power, builds, threats, attention items
  with the command to run for each. Read it every 10-15 minutes.
- `runtime/attention.json` – things only the operator can fix.
- `bin/doctor` – what is starved, blocked or unpowered and why; `bin/doctor row Y` for one band.
- `bin/powercrit` – the plans the base's power hangs on and their missing parts (`bin/powercrit chains`).
- `bin/threat` – nests, pollution cloud, evolution; `bin/quartermaster status` – turret ammo.
- `tail runtime/logs/director.log` – what the director is doing.
- `docs/roadmap.md` – the stages to the rocket and beyond: which plans to queue, which
  research, what to verify after each. `docs/autopilot.md` – what runs by itself.

## How building works
- Plans are JSON in `plans/`, written by generators (`bin/plan`, `bin/mining`, `bin/smelting`,
  `bin/blue`, `bin/late`, `bin/oil`, `bin/oil2`, `bin/oil-west`, `bin/rocket`, `bin/power`,
  `bin/outposts`, `bin/defense`, `bin/links`, `bin/robots`, `bin/power2`, `bin/rail`, `bin/scale`). Never edit a plan by hand: change the generator and
  regenerate, then `bin/build check plans/X.json --partial` and `bin/oil check X`.
- `config/build-queue.json` is the build order; built plans stay in it so losses are rebuilt.
  The director rewrites it every few minutes from `config/plan-graph.json` (`bin/schedule queue`
  shows the order and the reason for each plan). To change the order edit
  `config/queue-pins.json` (`first`, `after`, `hold`), never the queue itself. A new plan needs
  an entry in `config/plan-graph.json` or it is not queued.
- The director builds up to 4 plans at once (24 builders). When the game feels slow, read the
  GATE lines of `bin/status`: they name the item or research everything waits for; pin the plan
  that makes it to `first`.
- After construction-robotics: `bin/robots frontier`, `docs/robots.md`; power beyond 60 MW:
  `docs/power2.md`; launch and satellites: `bin/rocket status`, `docs/rocket.md`.
- The director (tmux session `factorio`, window `director`) builds the queue, guards, repairs,
  refuels, queues research and moves the camera. Restart it after changing code it imports:
  `tmux respawn-window -k -t factorio:director "cd $PWD && bin/director"`.
- Lua modules in `lua/modules/` are loaded into the running game with `bin/crew load NAME`.
- `bin/test` runs the offline tests. Run it before restarting the director.
- Map data is in SQLite (`bin/world sql '...'`, `bin/world map X1 Y1 X2 Y2`, `bin/atlas`).
- Exploring needs a real player's character: `bin/scout go ... --player Claude`.
- Enemy nests are cleared with `bin/assault` (turret creep or an armed wave).
- Game knowledge: `bin/wiki read PAGE [--section WORD]`, `bin/wiki toc PAGE`, `bin/wiki search WORD`
  read the Japanese wiki (wikiwiki.jp/factorio, e.g. 敵, タレット) as text, cached a week in
  runtime/wiki/. Check a mechanic there before designing around a guess.

## The stream
- `bin/say "…"` speaks a line as ずんだもん (short, ends in のだ). Say what you are doing and
  why every few minutes; `bin/narrator` (game events) and `bin/chatter` (this conversation)
  also speak, through one queue.
- `bin/look X Y [ZOOM] [SECONDS]` points the camera; otherwise the cameraman chooses.
- Windows: `tmux list-windows -t factorio`; `bin/up` starts whatever is missing. The first
  `/sc` command after a server start must be sent twice.

## Working with subagents
Subagents follow `docs/agents.md`: read-only game access, bounded RCON, own files only, no
commits. Give each a narrow task, the files it owns, and what to verify; apply their patches
to shared files yourself. Do not let two agents edit the same file.

## Docs
`docs/architecture.md` (how the code fits together), `docs/base.md` (bus conventions), and one
doc per subsystem: mining, smelting, blue, late, oil, oil2, oil-west, rocket, power, power2,
outposts, defense, assault, schedule, scale (factory v2), rail, robots, atlas, review, tidy.
