# 監査(`bin/audit`)

各エージェントの報告や `bin/status` の行が、ゲームの実際と合っているかを外から確かめる。
(2026-12-19 から。きっかけ: 燃料の来ない出城、出城の修理を詰まらせたデポ距離の規則、17 MW 流れているのに 0.2 MW と出た状態行、
工場が 200 タイル幅になっても残った砲塔。)

```sh
bin/audit              # 1 回まわす: 表示し、runtime/audit.json と runtime/logs/audit.log(日本語 1 行)に書く
bin/audit run [分]      # 分ごと(既定 12)にまわす。tmux の自分の窓(factorio:audit)で
bin/audit show         # 最後の回を表示
bin/audit numbers      # agent/*.py のモジュール定数の数値を分類し、持ち主ごとに「比率にすべき物」を出す
```

読むだけ。RCON は範囲を区切った読み取りだけ(発電機の箱の中、研究所の箱の中、生産統計、`config/depots.json` のチェスト 1 個ずつ、
`game.tick` を 20 秒あけて 2 回)。書くのは `runtime/audit.json` と `runtime/logs/audit.log` だけ。ほかのエージェントのファイルは直さない。

## 調べること

| id | 比べる物 | 重さ |
| --- | --- | --- |
| `ups` | `game.tick` の 20 秒の差 | 55 未満は重大、58 未満は警告 |
| `power-used` / `power-capacity` | `bin/status` の POWER と、本線(発電機容量の最大の網)の消費 1 分平均 | 25% かつ 1 MW 以上ずれたら警告 |
| `power-short` | 発電量が容量の 9 割を超え、全部使われている | 重大 |
| `science-rate` / `labs` / `labs-idle` | SCIENCE 行と研究所の実数、パックの 10 分統計 | 警告 |
| `income-*` / `iron-deficit` | INCOME 行と鉄板・銅板の 10 分統計、使う量 > 作る量 × 1.25 | 警告 |
| `depot-*` | world.db のデポ在庫と、デポのチェストを 1 個ずつ読んだ実数 | 50% かつ 200 個以上ずれたら警告 |
| `drills-blocked` / `furnaces-nofuel` | `runtime/census.json`: 掘削機の 4 割超が詰まり、炉の 2 割超が燃料なし | 重大(生産が止まっている) |
| `census-stale` / `census-clear` | census が 10 分古い / census.json に無い census の注意項目が残っている | 警告 |
| `attention:*` | `runtime/attention.json` の 20 分より古い項目(配置図名から持ち主) | 警告 |
| `worker:*` | 何もしておらず列も空でエラーを持つ作業者が 60 秒以上(回をまたいで覚える) | 警告 |
| `idle` | 未完成の配置図があるのにだれも建てていない 2 分以上(15 分で重大) | 警告/重大 |
| `head:*` | キューの先頭の配置図が 10 分進まない。GATE・BLOCKED 行の理由を添える | 警告 |
| `director-beat` / `services` | director の心拍 3 分、止まったサービス | 重大 |
| `lint:*` | `bin/lint --json --errors` のエラー(配置図名から持ち主) | 警告 |
| `privacy:*` / `privacy-name:*` | オーバーレイ(hud.txt, thought.txt)と話した行(speech/narration/chatter の日本語の行)を `say.redact` に通すと変わる、または接続中のプレイヤー名(Claude 以外)が出ている。**本文は記録しない** | 重大 |

しきい値は `agent/audit.py` の先頭。どれも「2 つの読みのずれの割合」か、運営の決まり(CLAUDE.md の 2 分、課題の 10 分・20 分・60 秒・55 UPS)。

## 持ち主

ファイル名から: director/handin/build = 建設、expand = 東の鉄、defense/perimeter/quartermaster = 防衛、robots = ロボット、
schedule/autopilot = スケジューラ、power/power2 = 電力、mining = 本拠の鉱山、copper/smelting = 銅、steel = 鉄鋼、
late/rocket = 紫・ロケット、garrison/assault/arsenal/explore/scout = 軍事、gang = 入植者。配置図は名前の頭(`PLAN_OWNERS`)。

## runtime/audit.json

`findings`(id, level, what, evidence, owner, fix, first_seen, new)、`game`(読んだ実数)、`errors`(落ちた検査)、
`numbers`(固定数値の集計と持ち主ごとの「比率にすべき物」)、`numbers_rows`(全行)、`state`(回をまたぐタイマー)。
重大で新しい物は、監査を回している側(エージェント)が main に知らせる。ループ自身はだれにも話さない。

## 固定数値の分類(`bin/audit numbers`)

利用者の決まり: 距離・数・予算・しきい値に謎の固定数を置かず、工場の大きさや収入に比例させる(`agent/extent.py` の
`extent()` `frac()` `income()` `share()`)。`grep -nE "^[A-Z_]+ = [0-9]{2,}" agent/*.py` の行を次に分ける:

- `physics` ゲームの定数(射程、レシピ、スロット、チャンク、プロトタイプ)。そのままでよい
- `timing` 秒・周期。工場の大きさとは関係しない
- `protocol` RCON の大きさ、表示幅、UPS の下限など
- `layout` 生成器の座標・列(その設計の中の幾何)
- `should scale` 基地からの距離、人数、在庫の下限、予算。`WORST`(手で読んだ物)と名前の手がかりで判定
- `review` 判定できなかった物(手で見る)

## テスト

`tests/test_audit.py`: 判定関数ごとに手作りの例。runtime/・config/・plans/・RCON に触れない(秘密のフォルダと agent フォルダは一時ディレクトリ)。
