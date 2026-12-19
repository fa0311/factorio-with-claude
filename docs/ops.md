# 運用: 落ちたときに自動で戻す

コードは `agent/watchdog.py` にまとめてあり、入口は `bin/up`、`bin/watchdog`、`bin/server` です。

## 2026-12-19 22:05 の全停止(原因)

- 運営役の Claude セッションは T3 Code の子プロセスとして動いています。T3 はそのセッションに環境変数
  `T3CODE_CLAUDE_CLI`(目印)を付けます。Claude のプロセスが終わると、T3 は目印を持つプロセスを
  **すべて SIGKILL** します(T3 の `trackDescendants` / `killClaudeDescendant`)。
- 22:05:28 に実行中のツール呼び出しが中断され、T3 は Claude のプロセスを立て直しました
  (`CLAUDE_CODE_RESUME_REASON=user_resume`、新しいプロセスの起動は 22:05:31)。
- tmux、サーバー、OBS、表示 `:2` は運営役のシェルから起動していたので、全部が目印を受け継いでいました。
  そのため同時に消えました。
- 証拠:
  - サーバーのログ(`runtime/server/factorio-previous.log`)は 22:05:31 の行で途切れ、終了処理の行がありません。
  - OBS のログ(`~/.config/obs-studio/logs/2026-12-19 17-20-12.txt`)も 22:05:10 で途切れています。
    このとき OBS は 17:32 から配信中でした。
  - OOM ではありません。コンテナの `memory.events` は oom_kill 0、`/proc/vmstat` も oom_kill 0、
    memory.peak は 15.8 GB(上限 45 GB)です。コンテナ自体も 17:07 から動き続けています。

## 目印の決まり

- 常駐させるものは必ず `bin/up` か tmux のウィンドウで起動します。運営役のシェルから
  `nohup ... &` や `setsid` で起動したものは、目印を持ったまま次のセッション再起動で消えます。
- `bin/up` は目印を外し、tmux サーバーを `setsid` で作ります。tmux には
  `set-environment -g -u T3CODE_CLAUDE_CLI` を指示するので、新しいウィンドウにも目印が付きません。
- `bin/up check` の 1 行目と notes 列に、目印を持つものが出ます。

### 目印付きのスタックを入れ替える手順(運営者が判断して実行)

すでに動いている tmux サーバーが目印を持つ場合、外すには作り直すしかありません。
配信は 1 分ほど止まります。

```
bin/rcon '/server-save'        # 読み込み中のセーブ名に保存(これが最新のセーブになる)
bin/up down                    # セッションを止める(keeper は待機)
bin/up                         # 目印なしで全部起動し、keeper も起動
bin/up check                   # 全部 running、T3 marker が無いことを確かめる
bin/obs start                  # 画面を確かめてから、配信は運営者が再開する
```

`bin/up` が知らないウィンドウ(assault など)は、あとで手で起動し直します。

## 三層の見張り

| 層 | どこで動くか | 何をするか |
| --- | --- | --- |
| keeper (`bin/up keep`) | tmux の外。`setsid` で起動し、目印なし。1 つだけ(`runtime/keeper.lock`) | 30 秒ごとに確認します。tmux セッションが無いと `bin/up` を実行し、watchdog が無いか心拍が 3 分より古いと watchdog だけ起動します。30 分に 3 回までで、超えると attention に出します |
| watchdog (`bin/watchdog`) | tmux の `watchdog` ウィンドウ | 20 秒ごとに確認します。プロセスが 2 回続けて無いウィンドウを起動し直します(30 分に 3 回まで)。keeper がいなければ起動します |
| bin/server | server ウィンドウ | 完全な zip のうち一番新しいセーブを読み込みます |

- 起動し直すのは、プロセスが**無い**ときだけです。動いているサーバー、OBS、VOICEVOX、監督役
  (supervisor)には触りません。プロセスを止めて起動し直すのは、切断されたクライアントと、
  心拍が止まった director だけです(`SERVICES`)。
- サーバーが動いているのに RCON に答えないときは、attention に出すだけです。
- クライアントか OBS を起動したら、25〜30 秒後に `bin/obs refresh` でキャプチャを付け直します。
- **配信は自動では始めません。** watchdog は OBS のログ(`==== Streaming Start/Stop`)から
  「配信中だったか」を `runtime/watchdog-state.json` に覚えておきます。OBS が消えたときや、
  配信していない OBS が起動し直されたときは、attention の `stream`(alarm)に出します。
  再開は運営者が `bin/obs start` で行います。運営者が `bin/obs stop` で止めた配信は通知しません。
- supervisor(garrison, arsenal, explore, census)は、起動すると自分の状態ファイル
  (`runtime/<名前>.json`)から続きを始めます。止めたことが状態ファイルに残っているときは起動しません。
  該当するのは、arsenal と explore の `"stop": true`、garrison の `pid: null` です。
- 運営者が止めておきたいウィンドウには `bin/up hold NAME` を使い、戻すときは `bin/up release NAME` です。
  `bin/up down` のあとは、次の `bin/up` まで keeper も起動しません。
- tee でログを書くウィンドウ(server, client, obs など)は、起動の前に前回のログを `NAME.log.1` に移します。
  落ちる直前の行を消さないためです。

## bin/up check

```
window     state            pid starts/30m  log age  notes
server     running       255260          1      0 s
director   crash-loop        -          3    9 min
```

- state は次の 4 つです。
  - running: 動いている
  - missing: プロセスが無い
  - crash-loop: 30 分に 3 回以上起動した
  - held: hold 中か、止めた supervisor
- log age は、そのウィンドウのログが最後に書かれてからの時間です。

## セーブ

- ゲームの自動セーブは 5 分おき、10 スロットです(`config/server-settings.json`)。
  `_autosave1..10` で約 50 分ぶんになります。
- watchdog は 1 時間に 1 回、正しい最新のセーブを `runtime/server/saves/hourly/YYYYmmdd-HH.zip`
  に写し、48 個(2 日分)を残します。bin/server は `hourly/` を見ないので、勝手に古いものを読むことはありません。
  古いものを使うときは `SAVE=runtime/server/saves/hourly/X.zip bin/server` とします。
- セーブが正しいかどうかは、zip が開けること、全メンバーの CRC が合うこと、
  `level.dat0` と `level-init.dat` があることで判断します。
- `bin/up saves` で一覧、hourly の数、ディスクとメモリが見られます。
- ディスクの空きが 10 GB 未満なら warn、3 GB 未満なら alarm、使えるメモリが 3 GB 未満なら warn を
  attention に出します(10 分ごとに確認)。

## コンテナの再起動

コンテナでは systemd も cron も動いていません(PID 1 は kasm の起動スクリプト)。
xfce のセッションは起動するので、XDG autostart なら `bin/up` を起動時に実行できます。
これは提案で、まだ入れていません。入れる場合は
`~/.config/autostart/factorio-up.desktop` を次の内容で作ります。

```
[Desktop Entry]
Type=Application
Name=factorio bin/up
Exec=sh -c 'sleep 30; cd "$HOME/.t3/projects/factorio" && bin/up >> runtime/logs/keeper.log 2>&1'
X-GNOME-Autostart-enabled=true
```
