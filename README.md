<img src="assets/icon.svg" width="64" height="64" alt="">

# factorio-with-claude

人間と Claude が一緒に Factorio を遊び、その様子を YouTube Live で配信するためのプロジェクトです。

- **ヘッドレスサーバー**: 公式のヘッドレスサーバーを立て、人間は自分の Factorio から参加します。
- **RCON**: Claude は RCON 経由の Lua でマップを調べ、建設します。
- **画面**: サーバーと同じマシンでクライアントをプレイヤー `Claude` として起動します。これが配信画面です。
- **配信**: OBS で画面を 1080p60 にして YouTube Live へ送ります。Claude の考えを字幕パネルで重ねます。

## ディレクトリ構成

```
bin/        実行するコマンド(server / client / display / up / obs / voice / crew / rcon / say / body / bake-scenario / techplan / world / plan / build / director)
agent/      Claude 側の Python パッケージ(標準ライブラリのみ)
lua/        RCON で送る Lua スクリプト。observe/ は読み取り専用の調査
scenario/   セーブに組み込むスクリプト(実行中に差し替えできるモジュールの土台)
plans/      配置図(bin/plan が生成し、bin/build が建てる)
config/     サーバー設定・MOD 一覧・管理者一覧(秘密は含めない)
docs/       設計とネットワークのメモ
assets/     画像
secrets/    パスワードとストリームキー(git 管理外)
runtime/    ゲーム本体・セーブ・ログ・字幕ファイル(git 管理外)
```

詳しくは [docs/architecture.md](docs/architecture.md) を見てください。

## セットアップ

1. [ヘッドレスサーバー](https://factorio.com/download)を `runtime/server/` に、製品版を `runtime/client/` に展開します。バージョンは揃えます。
2. `secrets/` に次のファイルを作ります。

   | ファイル | 内容 |
   | --- | --- |
   | `rcon-password` | RCON のパスワード |
   | `game-password` | サーバーに参加するときのパスワード |
   | `youtube-key` | YouTube Live のストリームキー |

3. マップを作ります。

   ```sh
   runtime/server/bin/x64/factorio --create runtime/server/saves/coop.zip
   ```

## 使い方

```sh
bin/up                              # サーバー・音声・OBS・クライアントを tmux でまとめて起動
tmux attach -t factorio             # 各サービスの画面を見る
bin/server                          # サーバーだけ起動
bin/client                          # 配信用クライアントを専用の仮想画面で起動して参加
bin/rcon '/players online'          # コンソールコマンド
bin/rcon -l 'rcon.print(game.tick)' # Lua を実行
bin/rcon -f lua/observe/resources.lua
bin/voice start                     # 音声合成エンジン(VOICEVOX)を起動
bin/say 鉄鉱石の採掘ラインを作るのだ  # 字幕・ずんだもんの声・ゲーム内チャットに出す
bin/crew load                       # 作業者モジュールをゲームに読み込む
bin/crew spawn こはる 0 0            # 作業者を追加
bin/crew order こはる '[{"type":"walk","x":10,"y":5}]'
bin/crew status                     # 作業者の位置・持ち物・作業中の命令
bin/world scan                      # マップを runtime/world.db に写す
bin/world map -70 -30 -20 10        # 範囲を文字の地図で見る
bin/plan factory                    # 段階の配置図を生成して絵と必要資材を出す(一覧は bin/plan)
bin/build check plans/factory.json 6 --partial  # 何人でどこまで建てられるか
bin/build run plans/factory.json 6 --partial    # 6 人で、在庫で払える所まで建てる
bin/build verify plans/factory.json # 配置図のうち、まだ建っていないもの
bin/build scrap -45 -30 -20 5       # 範囲内の、配置図に無い建物を撤去
bin/build sweep                     # 地面のアイテムを拾う
bin/director                        # 作業者の補充・建設キュー・研究キューを回し続ける
bin/techplan status                 # 研究の進み具合(計画は docs/plan.md)
bin/techplan queue                  # 研究キューを計画順に補充(毎分呼んでよい)
bin/obs setup                       # OBS のシーンと配信設定を作る(OBS 起動後に 1 回)
bin/obs start                       # YouTube Live に配信開始
bin/obs status                      # 配信の状態
bin/obs stop                        # 配信停止
```

Lua コマンドはセーブごとに初回だけ「実績が無効になります」という警告で止まるので、もう一度送ります。

音声は [VOICEVOX](https://voicevox.hiroshiba.jp/) のずんだもんです。エンジンは `runtime/voicevox/` に展開します。
配信や動画には「VOICEVOX:ずんだもん」のクレジット表記が必要です。

外から参加する方法とポートは [docs/networking.md](docs/networking.md) にあります。
