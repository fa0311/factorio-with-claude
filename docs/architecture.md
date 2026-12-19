# 設計

## 全体像

```
人間の PC (Factorio) ──UDP 34197──┐
                                  ▼
                        ヘッドレスサーバー ◀──RCON 127.0.0.1:27015── agent/ (Claude)
                                  ▲
配信用クライアント (プレイヤー Claude) ──┘
        │ 画面と音
        ▼
   bin/stream (ffmpeg) ──RTMP──▶ YouTube Live
        ▲
   runtime/overlay/line*.txt ◀── bin/say
```

- ゲームの状態を持つのはヘッドレスサーバーだけです。
- Claude の操作はすべて RCON で送る Lua です。配信用クライアントは画面を映すためのものです。
- 字幕は ffmpeg がファイルを毎フレーム読み直して描きます。ゲームには手を入れません。

## 置き場所の決まり

| 場所 | 入れるもの | git |
| --- | --- | --- |
| `bin/` | 人や Claude が直接叩くコマンド。中身は薄くして、処理は `agent/` に置く | 管理する |
| `agent/` | Python パッケージ。RCON、字幕、今後の観測・計画・建設のモジュール | 管理する |
| `lua/` | RCON で送る Lua。`observe/` は読むだけ、状態を変えるものは別ディレクトリに分ける | 管理する |
| `config/` | 設定ファイル。秘密は書かない | 管理する |
| `docs/` | 設計メモ | 管理する |
| `secrets/` | パスワードとキー。1 ファイルに 1 つの値 | 管理しない |
| `runtime/` | ゲーム本体、セーブ、ログ、字幕ファイル。消しても作り直せるもの(セーブを除く) | 管理しない |

`bin/server` は起動時に `config/server-settings.json` へ `secrets/game-password` を合成し、
`runtime/server/server-settings.json` を作ります。`config/mod-list.json` も同じときにコピーします。

## 配信用クライアントが別名で入る理由

同じユーザー名は同時に 1 人しか参加できません。人間が自分のアカウント名で入れるように、
配信用クライアントは `Claude` という名前で入ります。そのためサーバーは
`require_user_verification` を無効にし、代わりにゲームパスワードで参加を制限します。
