# ガード(`bin/lint` と `guards.runtime`)

設計と運転のまちがいを、配信で人が気づく前に規則で見つける。(2026-12-19、ゲーム内 3.6 時間目)

- **設計時**: `bin/lint`。配置図・設定・`runtime/world.db`・プロトタイプのキャッシュだけを読む。RCON なし、書き込みなし。
- **運転時**: `guards.runtime(state, status)`。director の 1 パートとして 30 秒ごとに回り、見つけたものを
  `runtime/attention.json`(source `guards`)に実行コマンドつきで出す。直れば自分で消す。RCON なし。
- **キューの門**: `guards.gate(names)`。新しい配置図をキューに入れる前に速い規則だけ通す(パッチは下)。

コードは `agent/guards.py`、テストは `tests/test_guards.py`(規則ごとに 1 つ以上、71 本)。

```sh
bin/lint                  # キューの配置図全部。1 件 1 行: 重さ 規則 配置図 位置 内容 => 直すコマンド
bin/lint PLAN ...         # その配置図だけ(キューと重ねて調べる。bin/oil check も走る)
bin/lint --all            # キューに無い配置図も全部
bin/lint --json           # JSON(errors, by_rule, findings)
bin/lint --rule ID,ID     # 規則を絞る      bin/lint --rules   # 規則の一覧
bin/lint --errors         # エラーだけ      bin/lint -v        # 畳まずに全部(既定は規則×配置図ごとに 2 件+件数)
```

エラー(`E`)が 1 件でもあれば終了コード 1。`W` は警告、`I` は知っておく程度。全部で約 7 秒(キュー 78 個)。

## 設計時の規則

「推定」と書いた規則は見積もり(下の「推定の中身」)。ほかは、ファイルと world.db に書いてあることについては正確。

| 規則 | 重さ | 調べること | 今日の事故 |
| --- | --- | --- | --- |
| `plan-file` | E | `plans/` の空ファイル・読めない JSON・`entities` が無い・中の名前が違う・キューにあるのにファイルが無い | 9 |
| `git-plans` | E | git が追跡している配置図が作業ツリーに無い(生成器が書き換え中)。`.tmp` があれば警告。**このとき `git add -A` しない** | 9 |
| `plan-sanity` | E | 座標が半タイル格子に乗っていない、大きさと合わない(奇数幅は .5、偶数幅は .0)、知らないアイテム・レシピ、向きの値、同じ場所に 2 個 | |
| `queue-graph` | W/I | キューにあるのに plan-graph.json に無い / plan-graph にあるのにファイルが無い / 研究済みなのにキューに入らない(I) | |
| `needs-order` | E/W | キューの配置図の `needs` が、建ってもいないし先にキューにも無い(= 材料が来ない物を建てる)。研究待ちのままキューにある(W) | 5 |
| `gate` | E | 建設要員が要るアイテムのうち、手作りできず、デポに足りず、どのインサーターもデポのチェストへ運ばないもの(= キューが詰まる) | 5, 6 |
| `overlap` | E | キューの 2 つの配置図が同じタイルに違う物を置く(同じベルトの向き違いも)。`replace` / `replaces` は除く | |
| `occupied` | E | 配置図の場所に別の物が建っている: どの配置図にも無い物(手置き)、キューに無い配置図の物、残骸・崖、水。木と岩は除く | 3 |
| `pole-island` | E | 配置図の電柱が、建っている電柱・キューの電柱をどう辿っても発電機のある網に届かない | 2 |
| `power-order` | W | キューで後ろの配置図が建つまで電気が来ない | 2 |
| `unpowered` | E | 電気を使う建物がどの電柱の給電範囲にも無い | |
| `standing-island` | W 推定 | 建っている電柱の集まりが、発電機のある網のどの電柱にも電線が届かない距離にある | 2 |
| `consumer` | E | 機械・炉・ボイラー・研究所に、材料(燃料・パック)を届ける物がどの配置図にも建物にも無い | 1 |
| `producer` | W | 製品を取り出すインサーターが無い機械・炉、物を載せたまま行き止まりのベルト | |
| `loose-end` | E | 取り先・置き先の無いインサーターや採掘機、出口の無い地下ベルト、2 通りの向きのベルト | |
| `empty-belt` | W | 何も載らないベルト、3 品目以上が混ざるベルト | 1 |
| `inserter-throughput` | W 推定 | 機械 1 台について、インサーターが運べる量 < レシピが全速で使う・作る量 | 7 |
| `row-feed` | W 推定 | つながったベルト 1 本について、供給元(インサーター・採掘機)が出せる量 < その上の機械が全速で取る量。上流から取るので下流が止まる | 7 |
| `belt-throughput` | W/I 推定 | 分配器の無いベルトに、レーンが運べる以上を求めている / 供給が運べる量を超える(I) | |
| `defence-inside` | W | 工場の輪郭(`agent/perimeter.py`)の内側にある砲塔(22 タイル超)とレーダー(8 タイル超)。建設済みも予定も | 8 |
| `integrate-*` | E/W/I | `bin/integrate check` の各節(links, lanes, fluids, chests, graph)を同じモデルで。`config/interfaces.json` の accept は効く | |
| `tidy-walk` `tidy-pocket` | E/W | `bin/tidy walk`: 建設要員が立てない建物、閉じた空き地 | 4 |
| `oil-check` | E | `bin/oil check PLAN`(`bin/lint PLAN` のときだけ。1 配置図 2.4 秒かかるので全体では回さない。重なり・電気・流体は上の規則が同じことを全体でやる) | |

入っていない既存の検査: `bin/build check --partial` と `bin/doctor`(RCON が要る)、`bin/ratio check`(合否でなく表を出す道具。
`inserter-throughput` が同じ式を全配置図に当てる)。`bin/perimeter` は輪郭の計算だけ借りている。

### 推定の中身

- **速さはどこにも書いていない。** インサーター = 60 × 回転速度 × 手の大きさ(`runtime/ratio-cache.json` の `inserters` と
  `force.inserter_stack`)、ベルト 1 レーン = 速度 × 60 × 4 個/タイル(4 だけはゲームの定数)、機械の速さとレシピの時間も
  キャッシュ(`bin/ratio fetch`、`runtime/prototypes.json`)から。キャッシュに無い物は調べない(当て推量をしない)。
- `inserter-throughput`: 入力は「その材料を運べるインサーターの合計」と「全入力インサーターの合計」、出力は取り出し側の合計を
  レシピの全速と比べる。95% 未満を出す。ベルトから取ると数 % 遅い分は見ていない。
- `row-feed`: ベルトのつながり(向きは無視)ごとに、供給 = 機械・炉から載せるインサーター(機械の生産速度が上限)+ 採掘機 +
  チェストから載せるインサーター。需要 = そこから取る機械と炉の全速(インサーターが上限)。デポのチェストへの取り分と研究所は
  需要に数えない。分配器の先の背圧は考えないので、バスの幹では「全部の列が全速なら足りない」という意味になる。
- `belt-throughput`: 分配器の無いベルトだけ。1 品目なら 2 レーン、2 品目なら 1 レーンと見る。
- `standing-island`: 届く距離の電柱はつながっているとみなす(電線そのものは world.db に無い)。発電機の給電範囲に触れる電柱の網が「本線」。
- `occupied` の崖は world.db の外接箱で見るので、斜めの崖の隣では誤検出がありうる(今日は 0 件)。

### 受け入れる所見

`config/lint-accept.json`(無くてよい)に `[{"rule": "producer", "match": "stone-north belt ends at (62, -209)", "why": "…"}]` と書くと、
`配置図名 + 内容` にその断片を含む所見は出なくなる。`integrate-*` には `config/interfaces.json` の `accept` もそのまま効く。

## 運転時の規則(`guards.runtime`)

1 回 0.1 秒弱(world.db と配置図を 1 回読む `schedule.load()` + ログの末尾 200 KB)。

| id | 条件 | 出すコマンド |
| --- | --- | --- |
| `repeat:名前` | 同じ作業者の同じエラーが 10 分に 5 回(「restarting the job」の繰り返し)。`status` があれば位置つき | `bin/look X Y; bin/tidy stuck` |
| `repeat:part:名前` | director の同じパートが 10 分に 5 回落ちた | `tail -50 runtime/logs/director.log` |
| `repeat:place:X,Y` | 同じ場所の `cannot place` が 10 分に 3 回 | `bin/integrate at X Y`、`bin/lint --rule occupied,overlap` |
| `idle` | 建てられる未完成の配置図があるのに 5 分だれも建設に出ていない(資材待ちの配置図と足りない物を添える) | `bin/schedule bottleneck` |
| `research` / `research-dry` | 研究が 1 分止まっている / 今の研究があと 5 分で終わるのに後ろが空 | `bin/techplan queue` |
| `gate:配置図:品目` | 配置図が払えない最初の品目(`bin/status` の gate と同じ計算)のデポの数が 15 分増えていない | `bin/lint --rule gate,consumer,row-feed` |
| `depot:品目` | デポのある建設用アイテムが 3 分 0 個で、未完成の配置図がそれを要る | `bin/doctor`、`bin/schedule bottleneck` |
| `turrets-dry` | 弾の無い砲塔が 5 分 | `bin/quartermaster status` |
| `power` | 消費が容量の 90% を超えた(直近 1 分の平均) | `bin/power status` |
| `world-db` | world.db が 3 分更新されていない / 読めない | `bin/world sync` |
| `lint` | 15 分ごとに `bin/lint --json --errors` を子プロセスで回し、エラー数と先頭 1 件(info) | `bin/lint --errors` |

しきい値は `agent/guards.py` の `REPEAT_N` などの定数。タイマーは `state["guards"]` に持つ。規則が 1 つ落ちてもほかは回る。

## 自分の持ち物でないファイルへのパッチ(未適用)

### `agent/director.py`(運転時ガードを 1 パートに)

```python
def guards_pass(status, state):
    """Run-time guards (agent/guards.py): repeated errors, idle builders, dry research, stuck gates."""
    from . import guards
    guards.runtime(state, status)
```

`main()` の `part("autopilot", autopilot_pass, status if ok else None, building)` の次の行に:

```python
        part("guards", guards_pass, status if ok else None, building)
```

`tests/test_director.py` のループのテストがあれば、`sandbox_autopilot` と同じく `guards.LOG` `guards.LINT_OUT` `guards.AUTO` を
一時ディレクトリへ向け、`guards.subprocess.Popen` を止めること(`tests/test_guards.py` の `Runtime.setUp` が見本)。

### `agent/autopilot.py`(lint を通らない配置図を新しくキューに入れない)

`schedule_pass` の `new = merge(order, pins, live, out, set(plans))` の直後に:

```python
        fresh = [n for n in new if n not in current and plans[n].share == 0]   # 建ち始めた物は直すために残す
        refused = {}
        if fresh:
            from . import guards
            refused = guards.gate(fresh)        # 0.3 秒。RCON なし、流れのモデルなし
            new = [n for n in new if n not in refused]
        for n, why in refused.items():
            attention.note("director", f"lint:{n}", f"{n} is not queued: {why[0]}"[:300], f"bin/lint {n}")
        for item in attention.items():
            if item["source"] == "director" and item["id"].startswith("lint:") and item["id"][5:] not in refused:
                attention.clear("director", item["id"])
```

`gate` が見るのは `plan-file` `plan-sanity` `overlap` `occupied` `pole-island` `unpowered` のエラーだけ(キュー + 新しい配置図を重ねて調べる)。
`consumer` や `gate` は流れのモデル(`offline()` がプロトタイプの読み方を差し替える)が要るので director の中では回さず、15 分ごとの子プロセスの
`lint` 項目で知らせる。`config/queue-pins.json` の `first` に書いた配置図も止まる点に注意(止めたくなければ `fresh` から pins を除く)。

### `agent/schedule.py`

変更は要らない。`needs-order` が出るのは pins や forced が `needs` の順を追い越したときなので、直すなら `autopilot.merge` の最後で
「`needs` が後ろにある配置図をその直後へ下げる」1 回の整列を足す(今日の例: east-iron-1 が #9、needs の east-iron-guard が #53)。

## 提案: レーダーを外周の輪の角へ

レーダーは範囲の中のどこに置いても見える範囲が同じ(常時 7×7 チャンク = 224 タイル四方、走査 29×29 チャンク)。
工場の中に置く理由が無い。`plans/radar-1.json` は生成器が無く(手書き)、6 基が工場の中に散っている。

生成器の変更(`agent/perimeter.py` に足す。`bin/perimeter ring` が `plans/radar-ring.json` も書く):

1. `radar_posts(d)`: 輪(`d["outline"]["rings"]`)ごとに外接箱を取り、角 4 点と、辺が 224 タイルを超えるごとに辺の途中の点を目標にする
   (224 = `(2 * atlas.RADAR_NEARBY + 1) * 32`。数は atlas の定数から)。小さい出城の輪(400 セル未満)は 1 基。
2. 目標ごとに、いちばん近い輪郭点から外向きに渦巻きで 3×3 + 周り 1 タイルの空きを探す(`Ground.plan._can`、鉱石の上は避ける、
   `depth(d, c) <= 8`)。輪の砲塔(同じ角の post)の射程 16 タイル以内に限る(砲塔が守る)。
3. `Plan.add("radar", x, y)`、隣に小電柱、`plan.wire(電柱, いちばん近い建っている/キューの電柱)`(`agent/defense.py` の `radar()` と同じ手順)。
4. `sector_plans` と同じ形で `radar-ring` を返し、`write_ring` が書く。名前が `radar-` で始まるので輪郭の計算には入らない(`NOT_FACTORY_PLANS`)。
5. 古いレーダー: `pickups(d)` の候補に `radar`(深さ 8 超、かつ同じチャンクを常時範囲に入れる輪のレーダーが建っている)を足し、
   `release` が `radar-1` / `defense-1-ne` / `defense-3-west` の配置図から抜く。孤児の (-58.5,-48.5) は `bin/tidy`(防衛は残す決まり)ではなく
   この回収で拾う。`config/plan-graph.json` に `"radar-ring": {"class": "defence", "gives": {"covers": []}}`、`radar-1` は消す。

今日の輪郭で 1〜2 を机上で回した結果(読むだけ。建てていない): 本拠の輪(キューの v2・east-iron まで含めて 576×356)で 9 基 ——
(-24.5,-204.5)、(-78.5,-114.5)、(-82.5,25.5)、(109.5,-274.5)、(97.5,81.5)、(255.5,-180.5)、(290.5,-13.5)、(439.5,-32.5)、(483.5,35.5)。
いちばん近い建っている電柱まで 10〜137 タイル(小電柱 2〜20 本)。遠い角は、その側の配置図が建ってから(`power-order` が教える)。

## 2026-12-19 に実物の配置図で回した結果

キュー 78 個、142 件(エラー 30)。`bin/lint` で今の数が出る。

| 規則 | 件数 | 例 |
| --- | --- | --- |
| occupied E | 13 | blue-labs: (-20.5,-131.5) のベルトの場所の隣に配置図に無い研究所 (-20.5,-132.5)。attention の「cannot place … (lab)」と同じ物を設計時に言えた |
| consumer E | 9 | mall-1 の 16 台に鉄板が来ない(入口のベルト 6 本に何も載らない)。v2-green / v2-red も同じ。red-science の 3 台 |
| gate E | 2 | mine-stone-1: 石炭があと 375 要る(デポ 25、石炭のデポが無い)。oil-west: エンジン 1 個(手作りできず、エンジンのデポも無い) |
| pole-island E | 2 | rocket-feed の電柱 19 本、defense-2-factory の 2 本 |
| tidy-walk E | 2 | east-iron-1 の 10 個、east-iron-2 の 14 個に立ち位置が無い |
| needs-order E | 1 | east-iron-1(#9)が needs の east-iron-guard(#53)より前 |
| integrate-fluids E | 1 | rocket-water の汲み上げポンプ (31.5,54.5) の水に行き先が無い |
| empty-belt W | 36 | mall-1 と v2-* の入口ベルト(上の consumer の原因) |
| inserter-throughput W | 24 | factory の歯車 6 台は 84%(取り出し 50/分、レシピ 60/分)、基板 10 台は 40%(銅線 72/分に対し 180/分) |
| row-feed W | 11 | mall-1 の歯車: 8 台が 576/分、供給はインサーター 3 本で 151/分 → 8 台中 6 台が止まる |
| defence-inside W | 9 | radar-1 の 4 基(41・39・16・11 タイル内側)、defense-1-ne の砲塔 4 基とレーダー、配置図に無い砲塔 2 基 |
| power-order W | 7 | v2-green / v2-labs / v2-labs-2 は v2-red(キューで後ろ)が建つまで電気が来ない |
| ほか | 25 | queue-graph 5W+6I、producer 5、belt-throughput 2W+2I、integrate-graph 2、(standing) の consumer 3I |

## 確かめていないこと

- ゲームの中では何も確かめていない(読むのも world.db だけ)。`occupied` の「手置き?」は「どの配置図にも無い」という意味で、
  `last_user` は見ていない(`bin/tidy survey` が見る)。
- 推定の規則の数字は、実際の列の止まり方(`bin/doctor row Y`)と突き合わせていない。
- director と autopilot のパッチは当てていないので、director の中で動かしたことは無い(`runtime(…, write=False)` を実データで 1 回、0.08 秒)。
- レーダーの提案は場所の計算だけ。`bin/build check` に通していない。
