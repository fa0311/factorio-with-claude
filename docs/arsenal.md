# 兵器庫 (bin/arsenal)

銃や弾が一時的に大量に要るとき、手作業の作業員 (人海戦術) がデポの板から手でクラフトし、
兵器庫のチェストに貯める。工場の機械は使わない。コードは `agent/arsenal.py`、設定は
`config/arsenal.json`、状態は `runtime/arsenal.json`、ログは `runtime/logs/arsenal.log`。

## 他のツールから使う (assault, garrison)

```
bin/arsenal where submachine-gun        # 1 行 1 チェスト: x y 個数
bin/arsenal where firearm-magazine
bin/arsenal where piercing-rounds-magazine
bin/arsenal where gun-turret
bin/arsenal where repair-pack
```

出力の x y にそのまま crew の `take {x, y, item, count}` を送ればよい。チェストの前
(北列は y-1、南列は y+1) に立てば届く。個数は監督の最後の観測 (数秒前) の値なので、
`take` は足りない分を黙って少なく取る前提で使う。Python からは
`agent.arsenal.load_state()["chests"]` (item, x, y, placed, contents) を読んでもよい。
置き場 `spare` は作業員の余り物入れで、在庫には数えない。

## コマンド

- `bin/arsenal run` 監督 (tmux ウィンドウ `arsenal`)。`runtime/arsenal.json` から再開する。
- `bin/arsenal status` 注文ごとの在庫・目標・ETA と律速 (板か手か)、デポの空き、作業員数、UPS。
- `bin/arsenal order ITEM N` 目標を変える (0 で閉じる)。監督は毎回設定を読み直す。
- `bin/arsenal where ITEM` 上記。
- `bin/arsenal site` 兵器庫の区画が空き地か確かめる。
- `bin/arsenal plan [--write]` 区画を plans/arsenal.json として書く (lint/tidy に知らせる用)。
- `bin/arsenal stop` 全員を帰して監督を終える。

## 仕組み

- 注文 (初期値): submachine-gun 600, firearm-magazine 60,000, piercing-rounds-magazine 10,000
  (鋼の床を残せる分だけ), gun-turret 400, repair-pack 2,000。100 人規模の部隊を複数同時に
  出す前提の量。研究されていないレシピは飛ばす (名前で引くだけの軽い読み取り)。
- 材料は `config/depots.json` のデポチェストと `sources` に書いたチェストからだけ取る。
  バスのレーンや研究所の列からは取らない。品目ごとの床 (`floors`、鉄 3,000、銅 400、鋼 300)
  は全デポの合計で守り、建設員の分を食わない。
- 1 回の往復: デポで板を取る → 兵器庫の立ち位置へ歩きながらクラフト (歯車などの中間品は
  ゲームが自動で挟む) → 品目のチェストに入れる。チェストは作業員自身が鉄板から作って置く。
- 区画は基地のデポ近くの空き地 (`block`、今は -7,4 から 46 x 20)。どの plan の足跡にも
  world.db の建物にも水にも鉱床にも重ならない場所を `site` が選ぶ。
- 人数: `crew.start` (50) から、払える仕事が人手を上回る間は 1 分ごとに倍、`crew.max` (320) まで。
  板がなくなるか在庫が揃えば、作業員は手ぶらになって `leave` で帰る (人数は 0 へ)。
- サーバー保護: UPS = game.tick の差 / 実時間 (20 秒以上の窓) が 57 未満なら新しい作業員を
  出さない。20 秒続けば上限を半分にする。RCON の往復が 0.3 秒を超えても同じ。
- チェストの場所 (区画の 80 か所) は使い回す。どの注文 (研究で出る suit の注文も含む) も要らなく
  なった場所は `free` になり、次にチェストの足りない注文が取る (立っている空のチェストが先)。中身の
  あるチェストと、作業員が向かっているチェストは外さない。置けなかった場所は、エラーが名指しした
  1 か所だけを 2 回目で `bad` にし、30 分後 (`BAD_RETRY`) にもう一度試す (2026-12-20: 1 か所の失敗で
  同じ便の 12 か所が全部 bad になり、80 か所のうち 54 か所が古い注文と失敗で埋まって、
  modular-armor・盾・太陽光の注文がチェストを 1 つも持てなかった)。
- 入荷量 (ETA の `+N/min`) は観測ごとの増分だけを足す。建設員が取って帯が満たし直すデポ
  (coal-depot は 400 で頭打ち) は差し引きでは 0 に見えるので、それでは「none comes in」と誤る。
- 名前は日本語の名前だけ (うめきち など)。他のツールの名前と roster は避ける。
- provide 注文 (2026-12-20): ロボットはロジスティックチェストからしか取らないので、兵器庫の
  在庫を作業員が近くのストレージチェスト (またはパッシブプロバイダ) へ運ぶ。`provide.items`
  (例 gun-turret 20, repair-pack 200) はネットワークに置いておく量。足りない分 − 運搬中/最後の
  読み取り以降に出した分を、兵器庫の在庫と 1 人の荷の範囲で 1 品目 1 便ずつ出す。行き先は区画の
  中心から `provide.radius` (40) 以内で空きのある一番近いチェスト (今は 26.5,-11.5 と -19.5,41.5、
  network 2)。ネットワークは `provide.every` (60 s) ごとに読む。1 時間に出すのは目標の
  `provide.per_hour` (3) 倍まで: 持ち主のないゴースト (bin/robots stray) が吸い込んでも兵器庫は
  空にならない。兵器庫の在庫が減れば通常の注文がまた作る。`bin/arsenal status` に 1 行出る。

## 限界

板の供給が律速。デポの鉄は建設員が使い切ることが多く、床 3,000 を超えた分しか取らないので、
大量生産には兵器庫専用の板の出口 (精錬列からチェストへ) を作り、そのチェストを
`config/arsenal.json` の `sources` に足すのが本筋。`bin/arsenal status` の ETA 欄が
`iron-plate (none comes in)` のときはこれが原因。
