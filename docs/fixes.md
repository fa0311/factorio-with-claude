# 小さな修繕プラン(fixes.py)

ほかの生成器のプランどうしの「すき間」を埋める小さなプランを `agent/fixes.py` が生成します。
手置きはしません。修繕もプランとして生成し、ほかのプランと同じ検査を通してからキューに入れます。

```sh
bin/fixes                 # 一覧
bin/fixes all -q          # plans/fix-*.json を生成
bin/fixes depots          # チェストに要る config/depots.json の行を表示(書き込みはしない)
bin/build check plans/fix-engine-depot.json --partial && bin/oil check fix-engine-depot && bin/lint fix-engine-depot
```

## fix-engine-depot(エンジンユニットの資材チェスト)

- **原因**: エンジンユニットは手作りできず(advanced-crafting)、`config/depots.json` に置き場がなかったので、
  ポンプを含むプラン(oil-west: ポンプ 1)が `bin/lint` の gate エラーで止まっていた。
- **内容**: エンジンの行の製品ベルトが北へ曲がる角 (53,-166) の東にインサータ (54,-166)、チェスト (55,-166、
  `bar` 1 = 50 個で止まる)、電柱 (54,-167)。3 個。blue-engine は建っているので、すぐ建てられる。
- **depots.json に足す行**: `{"item": "engine-unit", "chest": [55.5, -165.5], "stand": [55.5, -164.5]}`
- **plan-graph**: `"fix-engine-depot": {"class": "supply", "needs": ["blue-engine"], "gives": {}, "note": "engine-unit depot for the builders"}`、
  `oil-west` の needs に `fix-engine-depot` を足す。
- 50 個たまるまでは青パックの行よりチェストが先に取る(エンジン 31.5/分 なので 2 分弱)。

## 修繕を足すとき

`FIXES` に (生成関数, depots の行を返す関数) を足す。生成関数は `Plan("fix-...")` を返し、置けないときは
`p.problems` に理由を入れる(ファイルは書かれない)。テストは `tests/test_fixes.py`(Sandbox、ゲームに触らない)。
