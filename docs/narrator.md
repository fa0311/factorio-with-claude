# ナレーター(narrator.py)

配信の声(ずんだもん)と HUD。ゲームの出来事を短い一言にして、音声キュー(agent/narrator_speech.py)へ
流します。tmux の `narrator` ウィンドウで `bin/narrator` が動きます。

```sh
bin/narrator              実況と HUD(通常運転)
bin/narrator --dry [SEC]  言うはずの行と HUD を表示するだけ(何も話さない、何も書かない)
bin/narrator hud          HUD だけ更新、話さない
bin/narrator once         いまの HUD と「何待ちか」を一回表示
bin/narrator test         イベント検出と言い回しのセルフテスト(ゲーム不要)
bin/test tests.test_narrator   ダイジェストとカメラヒントのテスト(ゲーム不要)
```

## 何を話すか
| 種類 | 出どころ | ファイル |
| --- | --- | --- |
| 出来事(研究完了、設計図の完成・増設・修理、襲撃、停電、初めて作った物、ロケット) | ゲームを 5 秒ごとに見る(lua/observe/narrator.lua)と director.log | narrator_events.py / narrator_words.py |
| 最初のロボポート | キューのプランにあるロボポートの位置を 1 点ずつ確認(見つかるまで) | narrator.py `_roboport` |
| 進み具合のダイジェスト(約 3 分ごと) | runtime/census, garrison, assault, explore, arsenal, narrator-facts | narrator_digest.py |

一言のあいだは最低 `MIN_GAP` 秒。ほかの人(bin/say、chatter、攻略部隊などの say)が話した直後は `YIELD`
秒黙ります。大事な順(`URGENT` → `MILESTONE` → … → `MINOR`)に話し、ダイジェストは `MINOR` なので
ほかの知らせが先です。

## ダイジェスト(narrator_digest.py)
`DIGEST_EVERY`(180 秒)に一度、次の話題からひとつ選んで話します。

| 話題 | 内容 | 元 |
| --- | --- | --- |
| mines | 動いている鉄の採掘機の数、鉱山の数、鉄鉱石/分 | census.json |
| mines_blocked | 行き先が詰まって止まっている採掘機(全体の `BLOCKED` 以上のときだけ) | census.json |
| plates / steel | 動いている炉、10 分平均の鉄板・銅板・鋼材/分 | census.json |
| garrison | 常備軍の人数(ゲームで見えている者だけ)、持ち場の数、倒した敵 | garrison.json summary |
| assault_cleared / assault_muster | つぶした巣の数と残り、攻略部隊の人数と方面 | assault.json |
| explore | 地図にのった鉱床の数(鉄・銅・石炭・石・ウラン・油田) | explore.json now.counts |
| arsenal | 弾薬係の人数と作った弾倉 | arsenal.json |
| science / power | サイエンスパック/分、電気の使用量と発電能力に対する割合 | narrator-facts.json |
| robots | 作った建設ロボットの数 | ゲームの生産統計 |

決まり:
- 数字は話す直前にファイルから読みます。`FRESH`(360 秒)より古いファイルは使いません(止まった係の古い数字は言わない)。
- 話題は、前に話したときの数字から `CHANGE`(1 割)以上動いたときだけまた話します。固定の閾値ではなく割合です。
- いちばん長く話していない話題から。同じ文は二度と言いません(最近 `TOLD_KEEP` 文を覚える)。
- 何も新しくなければ黙ります(`RETRY` 秒ごとに見直し)。
- 名前は日本語の地名・品名だけ。ファイル名、プラン ID、作業員の名前、座標は話しません。
- 覚えたことは runtime/narrator.json の `mem.digest` にあるので、再起動しても繰り返しません。

## カメラのヒント
カメラは cameraman(agent/cameraman.py)が決めます。ナレーターが手を出すのは次の 2 つだけで、
bin/look と同じ仕組み(runtime/camera.json の hold、`"by": "narrator"` 付き)で `HINT_SECONDS`(15 秒)向けます。

- 攻略部隊が巣をつぶした(assault.json の `cleared` が増えた): その場所。声は攻略部隊が自分で言います。
- 最初のロボポートが立った: その場所と、一言。

ヒントは、ほかの人の hold が有効なあいだ、拠点での戦闘が映っているあいだは出しません。`HINT_GAP` 秒に一回まで。
設計図の完成(narrator-facts.json の news → cameraman の flyover)と、襲われた前哨地(runtime/alerts.json →
cameraman)は cameraman が自分で映すので、ナレーターは重ねません。

## 割合で決めている閾値
- HUD の「停電中」: 機械の `OUTAGE_SHARE`(1/4)以上が無電力で、消費が発電能力の `OUTAGE_DRAW`(1%)未満。
- facts に載せる品目: 全品目の毎分合計の `FLOW_SHARE`(0.1%)以上。
- 場所の言い方(streamfacts.where): 工場の大きさ(agent/extent.py の中心と半径)に対して、半径の `MIDDLE`(1 割)以内は
  「拠点の真ん中」、`FAR`(4 割)より外は「〜の遠く」。工場が大きくなっても言葉が合います。
