# ロケット区画

勝利条件はロケット 1 回の打ち上げ(衛星なし)。そのための独立した区画です。
作るのは `agent/rocket.py`、使い方は `bin/rocket`。数値はゲーム(2.1.25、Space Age なし)から読みました。

```
bin/rocket            # 計画の一覧
bin/rocket all -q     # 全部作り直す(段階 1 + 配管 + 段階 2)
bin/rocket stage1     # 段階 1 だけ
bin/rocket stage2     # 段階 2 だけ(段階 1 のファイルが要る)
bin/rocket check      # 重なり・液体・電力(bin/oil check)とベルトの流れ
bin/rocket numbers    # この文書の数値の部分
bin/rocket status     # 打ち上げまでの今の段階(下の「打ち上げまでの手順」)
```

## ゲームから読んだ値

| もの | 値 |
|---|---|
| rocket-part | 処理ユニット 10 + 低密度構造体 10 + ロケット燃料 10、3 秒 |
| 打ち上げ 1 回 | rocket-part 100 個(`rocket_parts_required = 100`) |
| サイロ | 9x9、稼働 3990 kW、モジュール 4 枠、生産性モジュール可 |
| rocket-silo(アイテム) | 鋼材 1000、処理ユニット 200、電動機 200、パイプ 100、コンクリート 1000、30 秒 |
| 衛星 | 処理ユニット 100、低密度 100、ロケット燃料 50、ソーラー 100、蓄電池 100、レーダー 5。打ち上げで宇宙サイエンス 1000 |
| cargo-landing-pad | 8x8、電力なし。鋼材 25、処理ユニット 10、コンクリート 200 |

宇宙サイエンスの届き先は **着陸パッド**(サイロではない)。根拠はゲームのデータ:

- サイロのインベントリは `crafter_input`、`crafter_modules`、`rocket_silo_rocket`(積荷 1 枠)、`rocket_silo_trash` だけで、結果を受ける枠が無い。
- 着陸パッドの説明文(base.cfg): "After a rocket is launched any products from launched items will land here."
- サイロの画面の文言(core.cfg): "No cargo landing pad to collect the launch results nor space platform in orbit to send this cargo to."
  つまり **着陸パッドが無いと衛星は打ち上げられない**(と読める)。`bin/rocket launch` も着陸パッドが無ければ衛星つきを断る。
- 着陸パッドは地表に 1 つだけ(core.cfg: too-many-cargo-landing-pads)。80 枠。インサータで取り出せる。
- 着陸パッドは 2 タイルの格子にしか置けない(`build_grid_size = 2`)。テスト地でゴーストを置いて確かめた:
  中心 (-82,73) を頼むと (-82,74) に置かれる。前の rocket-pad は中心 (110,-209) で 1 タイルずれるはずだったので、
  左上を偶数の (106,-216) に直した(中心 (110,-212))。

実際の打ち上げでは未確認(サイロがまだ無い)。

## 場所

基地の東、x 108..250、y -16..75。理由:

- 東の油田(x 167..180、y -24..-16)と東の銅鉱(x 225..247、y -7..20、117 万)の間。原油と銅がすぐ横にある。
- バス(x 8..80)と帯の北への伸び(y -300 まで)から離れていて、ぶつからない。
- ここにある他の計画は oil-east だけ(電柱 y = -24.5、配管 y ≤ -15.5)。区画は y ≥ -16 から。
- 鉄鉱はこの辺りに無い。鉄鉱石はベルトで運び込む(下の「入口」)。

## 作るもの(段階 1)

| 計画 | 中身 | 電力(全力) |
|---|---|---|
| rocket-smelt | 銅の採掘機 39、電気炉 72(銅 4 列、鉄 2 列、鋼 1 列) | 16.5 MW |
| rocket-oil | 精製所 4、化学プラント 11(プラスチック 2、硫黄、硫酸、重油分解、固形燃料 5)、タンク 2 | 3.8 MW |
| rocket-rows | 電子回路 2 列、発展回路、低密度 8、処理ユニット 6、ロケット燃料 8、行の間のベルト全部 | 8.3 MW |
| rocket-kit | サイロ 1 基分の材料: 歯車 → エンジン → 電動機(潤滑油)、コンクリート、rocket-silo の組立機 | 1.1 MW |
| rocket-silo | サイロ、3 本のベルト → チェスト → サイロ | 待機 0.25、稼働 4.0 MW |
| rocket-water | 湖(31,54)の汲み上げポンプから水の配管 | - |
| rocket-crude | 東油田の配管から原油を分ける | - |

合計で約 30 MW。サイロが動くのは全体の 15% ほど。

機械の数(段階 1): 組立機 2 が 61、化学プラント 11、電気炉 72、採掘機 39、精製所 4、
インサータ 192 + 高速 67 + ロング 46、中型電柱 139、ベルト 約 1560、パイプ 262、地下パイプ 72。

## 速さ

- 行は rocket-part 0.04 個/秒(100 個で 42 分)に合わせた。
- 実際の上限は銅。採掘機 39 台 = 銅 19.5/秒 → 0.0325 個/秒。**100 個で約 51 分、生産性モジュール 1 を 4 枚で 87 個 = 約 44 分。**
- ただし部品の技術はサイロの技術より 50 分以上前に終わる。その間に部品がチェスト(鋼チェスト 3)とベルトに溜まるので、
  サイロを置いてからの待ちは短くなる。サイロ自体は 100 個を 5 分で作る。
- rocket-part 1 個あたり: 銅 600、鉄 341、プラスチック 90、硫酸 50、軽油 1100、原油 約 1750。
- 0.033 個/秒で: 銅 20/秒、鉄 11.4/秒、石炭 1.5/秒、原油 約 59/秒、水 約 57/秒。

## 原料(段階 1 の合計)

| | 鉄鉱 | 銅鉱 | 石 | 石炭 | 原油 |
|---|---|---|---|---|---|
| サイロ 1 基 | 12,220 | 8,600 | 1,000 | 0 | 12,000 |
| rocket-part 100 | 34,100 | 60,000 | 0 | 4,500 | 175,000 |

## モジュールとビーコン

- ビーコン: **使わない**。サイロは 15% しか動いていないので、速くしても意味がない。
- 段階 1: 生産性モジュール 1 を 4 枚(紫パックの列から取る)。100 個が 87 個で済む。入れる価値あり。
- 生産性モジュール 3 は 1 回の打ち上げには作らない(得と損がほぼ同じ)。段階 2 では 4 枚入れる(100 → 72 個)。

## 入口(区画の外から要るもの)

| もの | どこへ | 量 | 誰が |
|---|---|---|---|
| 鉄鉱石 | ベルトを (108,-16) へ、東向き | 最大 15/秒(段階 1 は 11.4) | 採掘の計画(未設計) |
| 石炭 | ベルトを (110,47) へ、東向き | 約 2/秒 | 採掘の計画(未設計) |
| 原油 | rocket-crude(東油田の配管) | 約 59/秒 | 東油田は 40.8/秒で減っていく。全力には西油田の分も要る |
| 水 | rocket-water | 約 57/秒 | 自前 |
| 電力 | 鋼の列の電柱が oil-east の電柱 (170.5,-17.5) に届く | 約 30 MW | 発電の計画 |
| 石レンガ 500、鉄鉱石 100、他 | rocket-kit のチェストへ手で | 下の表 | ビルダー |

rocket-kit のチェストに手で入れる量: 鉄板 400 + 500、鋼材 200 + 1000、電子回路 400、処理ユニット 200、石レンガ 500、鉄鉱石 100。
硫酸プラントの鉄板チェストに 400。

区画の中で作るもの: 銅板、鉄板、鋼材、回路全部、プラスチック、硫黄、硫酸、固形燃料、潤滑油。バスからは何も取らない。

## 油の釣り合い

段階 1 はほぼ釣り合う(ガスがわずかに足りず、軽油が 3% 余る。タンク 2 つで受ける)。軽油分解は置かない。

## 建てる前の詰まり(2026-12-19 23:10)

- rocket-smelt の電気炉 72 台は発展基板 360 個が要る。ビルダーが持てるのは purple-circuits の発展基板チェスト(docs/late.md)からだけ。
  だから rocket-smelt は purple-circuits が動いてから。
- rocket-rows は `bin/build check` が「no free spot to stand near fast-inserter at 157.5,13.5」で止まる。build.py の立ち位置探しが
  ±6 タイルまでしか見ず、REACH は 7.5 のため。探す範囲を ±REACH にすれば置ける(試した)。build.py の担当への修正案。
- rocket-water、rocket-feed は今すぐ置ける(bin/build check で確かめた)。
- 軽油分解のしきい値 `CRACK_ABOVE` はタンク容量の割合(`CRACK_SHARE` = 0.8)になった。

## 建てる順番

1. rocket-water(今すぐ置ける)
2. rocket-smelt(今すぐ置ける。鉄鉱石のベルトが要る)
3. rocket-oil → rocket-crude(原油を分けてよくなったら)
4. rocket-rows
5. rocket-kit → rocket-silo
6. 段階 2: rocket-satellite、rocket-pad

要る研究: oil-processing、fluid-handling、advanced-oil-processing、plastics、sulfur-processing、
advanced-circuit、processing-unit、low-density-structure、rocket-fuel、lubricant、electric-engine、concrete、
advanced-material-processing-2(電気炉)、electric-energy-distribution-1(中型電柱)、fast-inserter、rocket-silo。
段階 2 で: battery、electric-energy-accumulators、solar-energy、productivity-module-3。

## 段階 2: 衛星つきの打ち上げをくり返す

段階 1 の計画は変えない。足すのは 2 つ。

| 計画 | 中身 |
|---|---|
| rocket-satellite | 電池プラント 2 + 蓄電池の組立機 1、ソーラーの組立機 2、衛星の組立機 1(サイロのチェストの横)。銅・回路・鋼材はスプリッタで分ける。レーダーは手でチェストへ(1 回 5 個)。+1.0 MW |
| rocket-crack | 軽油分解 1 台(タンクの東 (193,52))。軽油タンク (187,52) と赤い線でつないだポンプが、タンクが 20,000 を超えた時だけ軽油を送る。線と条件は `bin/rocket fit rocket-crack` が置く(研究 circuit-network が要る) |
| rocket-pad | 着陸パッド (106..113,-216..-209) と (101,-209) までのベルト。そこから late2-military のレーン x = 101 が北のラボへ運ぶ |

速さの決め方:

- 衛星つき 1 回 = rocket-part 72 個(モジュール 3 を 4 枚)+ 衛星。処理ユニット 820、低密度 820、ロケット燃料 770、
  ソーラー 100、蓄電池 100(電池 500、硫酸 10,000)、レーダー 5。
- 行の能力では 1 回 約 34 分 = 宇宙サイエンス 29/分。基地のサイエンスの列(30/分)と同じ。だから行は増やさない。
- 今の銅(採掘機 39 台)だと 1 回 約 45 分 = 22/分。29/分にするには銅板をあと 4.5/秒。
- 1 回の原料: 銅 約 52,500、鉄 約 32,900、原油 約 155,000(軽油分解を制御した場合。なしで 173,000)。
- 東の銅鉱 117 万は約 22 回分。鉄のベルトは 15/秒で上限になる。
- 電力: サイロはモジュール 3 を 4 枚で稼働中 16.8 MW(動くのは 4 分の 1 ほど)。区画全体でピーク 約 44 MW。
- 油: 電池の硫酸でガスが足りなくなる。rocket-crack の軽油分解 1 台(軽油 15/秒 → ガス 10/秒)が、軽油タンクが 20,000 を
  超えている間だけ動く。回路なしの案(ポンプで区切って溢れた分だけ流す)は調べたが、2.x の液体は区画ごとに一様に
  満ちるので「タンクが 8 割を超えたら」を回路なしで作れない。分解機を直結すると軽油の 4 割を常に取ってロケット燃料が
  減る。だから回路にした。線 1 本と条件 1 つだけ。
- 硫酸プラントの鉄板チェストは 1 時間に約 475 枚減る。鋼チェストにして時々足す。

## 打ち上げまでの手順(オペレーター用)

読むだけのコマンドは `bin/rocket status`。まずこれを打つ。1 行目の `stage:` が今の段階、最後の行が「打ち上げてよいか」。
どのコマンドもゲームを読んでから動き、できない時は理由を言って何もしない。`--dry` を付けると何をするかだけ言う。
動くのはロケット係の作業者 `すばる`(と `ほくと`)。建設要員ではないので、現場監督は待たない。終わると director が帰らせる。

### 段階と、その時に打つコマンド

| `stage:` | 意味 | すること |
|---|---|---|
| `research` | rocket-silo が未研究 | 待つ。その間に rocket-water → rocket-smelt → rocket-oil → rocket-crude → rocket-rows が建つ(キューは director が書く。入らない時は `config/queue-pins.json` の `first` に足す) |
| `kit-build` | 研究は済んだ。rocket-kit の機械がそろっていない | 待つ(現場監督が plans/rocket-kit.json を建てる)。5 分動かなければ `bin/build check plans/rocket-kit.json --partial` |
| `kit` | キットがサイロの材料を作っている | `bin/rocket kit`(足りない分だけ運ぶ。何度打ってもよい) |
| `place` | サイロのアイテムができた | `bin/rocket silo`(キットのチェストから取って (114,33) に置く) |
| `parts` | サイロが rocket-part を作っている(n / 100) | `bin/rocket fit`(生産性モジュール 4 枚を入れる。無ければ理由を言う。入れなくても打ち上がる) |
| `rising` | 100 個できてロケットを立てている(約 30 秒) | 待つ |
| `ready` | **ロケットが立った** | `bin/rocket launch` |
| `launching` | 上昇中 | 待つ(約 30 秒で `rockets launched: 1`) |
| `won` | 1 回以上打ち上げた | 段階 2(下) |

director が `rocket.tick(state)` を 1 分ごとに呼んでいれば(下のパッチ。director.log に `rocket: ` の行が出る)、
`kit`、`silo`、`fit`、`launch` は自動で行われる。入っていなくても、打ち上げだけは agent/autopilot.py の `rocket` が 30 秒ごとに行う
(同じ `launch_rocket()`。二重に呼んでも 2 回目は「準備ができていない」で終わる)。

```python
# agent/director.py
def endgame(state):
    """Every minute: the rocket's last steps (agent/rocket.py): kit, silo, modules, satellite, launch."""
    now = time.time()
    if now < state.get("endgame_next", 0):
        return
    state["endgame_next"] = now + 60
    from . import rocket
    for line in rocket.tick(state):
        log("rocket: " + line)
# main(), after part("autopilot", ...):
        part("endgame", endgame, building)
```

自動の打ち上げを止めたい時(配信で合図してから打ちたい時)は `bin/rocket hold`、戻すのは `bin/rocket release`
(`runtime/rocket-hold` というファイル。**autopilot の打ち上げはこのファイルをまだ見ない**ので、止めるにはそちらにもパッチが要る)。
手で同じ 1 回分を回すのは `bin/rocket tick`。

### 「準備ができた」の見え方

```
stage: ready - the rocket stands ready: launch
silo: rocket_ready, ... parts, ...
READY TO LAUNCH: bin/rocket launch
```

`status` が `rocket_ready` なら部品の数は見なくてよい(0 に戻るのか 100 のままかは未確認)。`bin/rocket launch` は
`launch: ordered` のあと 2 分まで待って `launch: the game counts 1 rocket(s) launched; the game is finished (victory)` と言う。

打ち上げに使う呼び出しは **`LuaEntity.launch_rocket()`(引数なし)** だけ。サイロの `rocket_silo_status` が `rocket_ready` の時だけ呼ぶ
(lua/modules/endgame.lua の `launch`)。これはサイロの画面の発射ボタンと同じ動作で、成功すると `on_rocket_launch_ordered` が起きる。
部品を足したり状態を書き換えたりはしない。勝利はゲーム付属の silo-script が `on_rocket_launched` で決める(積荷は見ない)。

### キットの数え方

`bin/rocket status` の `kit still needs:` が、サイロ 1 基にあと運ぶ量。上から引き算している: サイロ 1 基 → 電動機 200・パイプ 100・
コンクリート 1000 → エンジン → 歯車。キットの中に既にある中間品(機械の中、作りかけも)はその分だけ原料を減らす。
原料は機械ごと(鉄板は歯車用とパイプ用で別のチェスト)に、チェストと機械の中の分を引く。全部で鉄板 900、鋼材 1200、
電子回路 400、処理ユニット 200、石レンガ 500、鉄鉱石 100。
運ぶ元は資材チェスト(config/depots.json)。処理ユニットはサイロ前の鋼チェスト (124.5,40.5) からも取る。
1 回に持てる分(持ち物の枠 - 5)だけ運び、残りは次の回。`still short of ...` は「どのチェストにも無い」という意味。

### 失敗した時

| 見えるもの | 原因 | すること |
|---|---|---|
| `kit: ... still short of N steel-plate (not in the depots)` | 資材チェストに無い | 待つ。その品が資材チェスト(config/depots.json のどれか)に入れば、次の `bin/rocket kit` が運ぶ |
| `runner すばる: ... ERROR put: too far` など | 作業者が途中で止まった | 何もしなくてよい(director が帰らせる)。もう一度同じコマンドを打つ。director が動いていない時は `bin/rocket home` |
| `ERROR take: not enough rocket-silo` | サイロのアイテムを誰かが先に取った | `bin/rocket status`。`silo:` が placed でなければ資材チェストを探し、あれば `bin/build run plans/rocket-silo.json --partial` |
| `silo: cannot place rocket-silo at ... (...)` | 予定地に何かある | かっこの中の名前を見て `bin/build scrap 113 32 124 43 --dry` → 良ければ `--dry` を外す |
| `fit: ... short of 4 productivity-module` | モジュールが資材チェストに無い | 無しで進める(100 個で打ち上がる。87 個で済むだけの差) |
| `ERROR endgame: ...` | endgame.lua が断った。理由がそのまま書いてある(`too far`、`no productivity-module`、`circuit-network is not researched` など) | 理由を直して同じコマンド |
| `ERROR endgame: modules timed out` | 600 tick 待っても終わらなかった | 同じコマンドをもう一度 |
| `silo: some readings FAILED` | サイロの読み取りの一部がゲームに無かった(サイロが無い時に書いたコード) | その行を報告する。他の値は使える。打ち上げは `bin/rocket launch` がそのまま試す |
| `stage: parts` のまま数が増えない | 部品が来ていない | `parts stock` の行で 0 の品を見る → `bin/doctor`。`silo: ... machine no_power` なら電力 |
| `launch: the rocket is not ready (...)` | まだ立っていない | 待つ。`rising` は 30 秒ほど |
| `launch: the silo answered 'refused'` や `'error: ...'` | launch_rocket() が断った(初めての打ち上げまで未確認の所) | 配信の画面でサイロを開いて発射ボタンを押す(人の手)。または `bin/rocket auto` のあと衛星を入れる |
| `launch: ordered, but not counted yet` | 2 分で数が増えなかった | `bin/rocket status`。`launching` なら待つ |
| 勝利の画面が出て止まる | 勝利のダイアログ | 配信用クライアントで「続ける」を押す(サーバーは動き続ける設定 `can_continue`) |
| `endgame module: not loaded` | まだ読み込んでいない | 何もしなくてよい(使う時に自分で読み込む)。手でやるなら `bin/rocket load` |

### 段階 2(1 回目の後。衛星)

1. `plans/rocket-pad.json` を先に建てる(着陸パッドが無いと衛星は打ち上がらない)。次に rocket-satellite、rocket-crack。
2. `bin/rocket fit rocket-crack`(赤い線とポンプの条件。circuit-network が未研究なら理由を言う。先に研究に入れる)。
3. `bin/rocket auto`(サイロの「自動で軌道へ送る」を入れる)。衛星はチェストからインサータでサイロに入り、入ると自分で打ち上がる。
4. ロケットが立って 3 分たっても空なら `bin/rocket satellite`(作業者がチェスト (124.5,37.5) の衛星を 1 個ロケットに入れる)。
   director のパッチが入っていれば 3 と 4 は自動。
5. 空のまま打ち上げたい時だけ `bin/rocket launch --empty`。着陸パッドなしで衛星を打つのは `--force`(サイエンスは失われるはず)。
6. レーダー 5 個/回は衛星の組立機の東のチェストへ手で(`bin/crew`)。まだコマンドは無い。

## 確かめたこと、確かめていないこと

ゲームの中で確かめた(2026-12-19、テスト地 x -85..-79、y 70..78、終わって片付けた):

- endgame.lua を読み込んで動かした。作業者の `wait` に乗せた行動が 1 回だけ行われて次へ進むこと、断った時に作業者が
  `endgame: 理由` で止まること(5 通り: 対象なし、モジュールでない、モジュールを持っていない、circuit-network 未研究、サイロなし)。
- 採掘機(モジュール 3 枠)を置いて `modules` を当てた: 対象を探す、届くか、枠を読む、モジュールの効果と機械の許可を比べる、
  までは本物の API で通った。この時に 1 つ直した(採掘機に `get_recipe()` を呼ぶと例外になる)。
- **モジュールを実際に枠へ入れる所は未確認**(モジュールがまだ 1 枚も無い。研究前)。
- `bin/rocket status / kit --dry / silo --dry / fit --dry / launch --dry / satellite --dry / tick`: 今のゲームに対して動く。
  `silo --dry` でサイロ(9x9)が (114,33) に置けること、立つ場所 (113,37.5) を確かめた。
- `launch`、`auto` はサイロが無いので `no silo` と答える所まで。
- 着陸パッドの 2 タイル格子(上)。ポンプは向いている側が出口(プロトタイプの flow_direction)。
- `bin/build check --partial`: rocket-pad(8 個)、rocket-silo(12 個)、rocket-crack(30 個、レシピを外した写し)は置ける(材料待ち)。

テストだけで確かめた(`bin/test tests.test_rocket`、32 個):

- 段階の移り変わり(research → kit-build → kit → place → parts → rising → ready → launching → won)、サイロの 15 の状態すべて。
- キットの引き算(何も無い時は上の合計と同じ、途中まで作った時、作りかけ、サイロができたら 0)。運ぶ命令(資材チェスト → 予備 → 持てる分まで)。
- 打ち上げの条件(立っていなければ断る、1 回目は空でよい、2 回目からは衛星、衛星には着陸パッド、hold で自動は止まる)。
- director の 1 分ごとの動き(何も無い所から勝利まで、同じ行動を続けて出さない、1 つ失敗しても続く)。
- `sites()` の座標が plans/ のファイルと同じこと。

サイロが立つまで分からない:

- `launch_rocket()` が積荷なしで true を返すか(API の説明は「準備ができていなければ false」だけ)。
- `rocket_ready` の時の部品数、状態の順番、打ち上げにかかる秒数、勝利の画面がサーバーを止めないか。
- 衛星: インサータが積荷の枠に入れるか、`rocket_silo_rocket` に `insert` できるか、着陸パッドなしで本当に断られるか、
  1000 個が着陸パッドに届くか。
- サイロの読み取り(`rocket_parts`、`send_to_orbit_automatically` など)は API の文書の名前どおりに書いたが、呼んだことは無い。
  1 つずつ守ってあるので、違っていても他は読める。
- 生産性モジュールをサイロに入れた時の実際の個数(計算では 100 → 87)。
- 回路: `connect_to`、`circuit_condition` の書き込み(circuit-network 未研究)。

前から確かめていないまま:

- ゲームの中でのベルトのレーンと流量。計算と流れの検査だけ。
- 鉄鉱石と石炭を入口まで運ぶベルト(rocket-feed は別の担当)。着陸パッドの周りの防衛。

2026-12-19 の最後に `bin/rocket all -q` で全部作り直し、`bin/rocket check` は 10 計画 2814 個で ok
(途中で防衛の計画 defense-ring-out-p12-m9 のタレットが電気炉 (157,-11) に重なっていたが、防衛の側が直した)。
