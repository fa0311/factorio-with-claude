# サーバーの速さ(perf)

工場が 10〜100 倍になり、スクリプトの作業者が数百〜数千人動くので、サーバーの UPS(1 秒あたりの tick 数、
目標 60)を測り、どこに時間を使っているかを知り、ほかの監督が「まだ増やしてよいか」を聞ける仕組みです。
入口は `bin/perf`(`agent/perf.py`)です。

## コマンド

| コマンド | 内容 |
| --- | --- |
| `bin/perf` | 1 回測る: UPS(20 秒、1 秒に 4 回 tick を読む)、止まった瞬間、RCON 往復、作業者の役割別の人数、経路探索 |
| `bin/perf stalls [秒]` | tick を 1 秒に 4 回読み、3 tick 以上止まった瞬間とその長さを並べる |
| `bin/perf profile [TICKS] [--parts]` | 各 Lua モジュールの on_tick とイベント処理が 1 tick に使う時間。`--parts` で crew の中身も |
| `bin/perf run` | 記録係(tmux の `perf` ウィンドウ)。毎分 1 回測り、10 回に 1 回 profile。`runtime/perf.json` に書く |
| `bin/perf show` | `runtime/perf.json` の最新と、ガバナーの答え |
| `bin/perf check [MODULE]` | `lua/modules/MODULE.lua` がゲームの Lua でコンパイルできるか(実行はしない) |
| `bin/perf unwrap` | 計測の殻が残ったモジュールから殻を外す(profile の途中で落ちたとき。`run` は起動時に自動で行う) |

起動: `tmux new-window -d -t factorio -n perf "cd $PWD && bin/perf run"`

## 測り方

- **UPS**: `game.tick` の増え方を壁時計で割る。1 秒に 4 回読むので、平均だけでなく「止まった瞬間」も見える。
  RCON のコマンドは tick の合間に実行されるので、重いコマンドはそのまま画面の停止になる。
- **モジュールの時間**: 2.1 の Lua には時計がなく、`helpers.create_profiler()` の LuaProfiler だけが使える。
  値は数値として読めず、`rcon.print` の文字列(`Duration: 1.23ms`)でしか出せない。
  `profile` は `storage.claude_source` の各モジュールを「計測の殻」で包んでコミットし直す(元のソースは殻の中にそのまま)。
  殻は on_tick と各イベント処理の前後で `reset()` / `stop()` し、合計に `add()` する。決められた tick 数のあと合計を読み、
  元のソースをコミットし直す。殻の間にほかの人がそのモジュールを読み込み直した場合、新しいソースには殻がないので触らない。
  プロファイラは使うときに作る(途中で参加したクライアントは on_load で殻をコンパイルするため)。
  ゲームの状態は変えないので同期は崩れない。
- **crew の中身**(`--parts`): crew 自身が chart / defend / flee / 命令の種類ごとに時間を測る。計測そのものの
  費用が crew 本体と同じくらいかかるので、空の区間 `overhead` を測って各区間から差し引いて表示する。
  `--parts` の profile の crew 合計は、ほかの profile とは比べない。

## 2026-12-19 の測定

UPS 59.4、作業者 175 人(守備隊 102、突撃 44、建設 22)のとき、Lua は 1 tick に 2.0 ms(tick の 12%)。

| モジュール | ms/tick |
| --- | --- |
| crew.on_tick | 1.77〜1.96(作業者 1 人あたり約 12 µs) |
| endgame.on_tick | 0.17〜0.30(全作業者を毎 tick 回る) |
| rail.on_tick | 0.055 |
| camera / assault / 経路探索イベント | 0.01 未満 |

単発の測定(読むだけの /sc):

| 処理 | 時間 |
| --- | --- |
| 逃げる先の砲塔探し(半径 150) | 1 回 0.6 ms |
| find_nearest_enemy(半径 18) | 1 回 4 µs |
| `walking_state` を書く / 読む | 6.5 µs / 1.2 µs |
| `prototype.mineable_properties` | 7 µs(表を丸ごと作る) |
| `crew status`(275 人、全項目) | 13〜17 ms(大半は `spent` と持ち物の JSON) |
| 実況の重い観察(narrator.lua heavy) | **210〜590 ms**(地図全体の発電機・機械検索) |
| 実況の軽い観察 | 24〜86 ms(発電機 8 台を地図全体から探す) |
| world.py の sync_live(15 秒ごと) | 往復 340 ms |

**UPS が 60 を割る原因の大半は Lua の定常負荷ではなく、RCON の重いコマンドによる「止まり」です。**
20 秒で 2.2 秒止まっていたとき UPS は 54。crew と各モジュールの Lua は tick の 15〜25% でした。

## 直したところ

### crew.lua(読み込み済み、挙動は同じ)

| 変更 | 前 → 後 |
| --- | --- |
| defend(10 tick ごと)と flee(20 tick ごと)を全員同じ tick ではなく、unit_number で tick をずらす | 全員の検索が 1 tick に集中 → 均等 |
| flee は安い判定(周期・逃走中・brave)を先に、`e.player` などの API は後に | 毎 tick 全員の API 呼び出しが減る |
| 逃げる先の砲塔は半径 25 → 75 → 150 の順に探す(近い輪で見つかればそれが最寄り) | 0.6 ms → 砲塔が近ければ数十 µs |
| 地図の書き込み(chart)は 3 秒ごとの順番で、前回と同じチャンクにいるなら 30 秒(10 周期)に 1 回だけ | 立っている守備隊が毎分数百回同じチャンクを chart していた |
| 採掘・伐採・撤去の所要 tick を命令に覚える(`mineable_properties` を毎 tick 読まない) | fell 116 → 10〜15 µs/回 |
| 歩く向きが変わったときだけ `walking_state` を書く(スクリプトのキャラクターは止めるまで歩き続けることを確認: 65 tick で 7.7 タイル) | walk 12 → 8.3 µs/回 |
| 歩く処理で位置を 1 回だけ読む | 位置を読むたびに表が作られていた |
| `status_of(json)`: 名前と項目を選べる status(従来の `status` はそのまま) | 全員全項目 17 ms → 4 項目 4.4 ms、2 人 0.17 ms |
| 経路探索の数え上げ `path_stats`(asked / path / busy / none) | 何割が「道なし」か分かる |

経路探索の同時数の上限は入れていません。ゲームの経路探索は 1 tick に使う量を自分で制限しており(混んでいれば
`try_again_later` が返る)、測った限り `busy` はほとんどなく(13206 件中 27)、同時に飛んでいる要求も 0〜数件でした。
一方「道なし」が 43% あり(主に突撃隊)、これはゲーム側の探索を一番長く使う答えです。

### lua/observe/narrator.lua

発電機と電柱を地図全体から探すのをやめ、呼び出し側が world.db から渡す発電機の位置(`ARG.gens`)と電柱 1 本
(`ARG.pole`)のまわりだけを見ます。機械の状態と発電能力は world.db と `runtime/power-protos.json` から
呼び出し側が数えます。210〜590 ms → 0.8〜1.0 ms。`agent/narrator.py` が `gens` を渡すまでは古い検索
(LEGACY の印)が残ります。渡すようになったら LEGACY の 2 か所を消します。

## ガバナー(ほかの監督が使う)

数値はすべて割合です。

| 関数 | 返すもの |
| --- | --- |
| `perf.ups_share()` | 測った UPS / 60。記録係が止まっていれば None |
| `perf.ups_ok()` | `ups_share() >= UPS_OK`(57/60)。新しいデータがなければ True(記録係が止まっても誰も止まらない) |
| `perf.headroom()` | tick の空き 0〜1。「UPS が UPS_OK から 60 までのどこにいるか」と「スクリプトに許す tick の割合 SCRIPT_SHARE(0.5)のうち測った Lua が使っていない割合」の小さい方 |
| `perf.allow(役割, 今の人数)` | その役割が持ってよい人数。今の人数 + 空き(headroom × SCRIPT_SHARE)に入る作業者数 × 役割の取り分(`SHARES`: 守備隊 0.3、探検 0.3、建設 0.2、工廠 0.1、残りは予備)。UPS が UPS_OK を割っていれば、足りない割合だけ減らす |

1 人あたりの費用は、最新の profile の crew + endgame + rail の on_tick を作業者数で割ったもの(`--parts` の profile は使わない)。
