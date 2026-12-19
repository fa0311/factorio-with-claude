<img src="assets/icon.svg" width="64" height="64" alt="">

# factorio

人間と Claude が一緒に Factorio を遊ぶためのセットアップです。

- **ヘッドレスサーバー**: 公式のヘッドレスサーバーをローカルで起動します。
- **RCON**: Claude は RCON 経由の Lua コマンドでマップを調べたり建設したりします。
- **画面**: 同じマシンのデスクトップでクライアントを起動してサーバーに参加します。
- **配信**: ffmpeg で Factorio のウィンドウを YouTube Live に流します。

Factorio 本体とセーブデータはこのリポジトリに含まれません(`server/` と `client/` は `.gitignore` 済み)。

## 使い方

1. [ヘッドレスサーバー](https://factorio.com/download)を `server/` に、製品版を `client/` に展開します。両方のバージョンと有効な MOD を揃えてください。
2. RCON のパスワードを `.rcon-password` に書きます。
3. マップを作ってサーバーを起動します。

   ```sh
   server/bin/x64/factorio --create server/saves/coop.zip
   ./start-server.sh
   ```

4. クライアントを起動して参加します(VirtualGL で GPU を使います)。

   ```sh
   ./start-client.sh
   ```

5. RCON でコマンドを送ります。

   ```sh
   ./rcon.py '/players online'
   ./rcon.py -l 'rcon.print(game.tick)'
   ./rcon.py -f script.lua
   ```

   Lua コマンドは初回だけ「実績が無効になります」という警告で止まるので、もう一度送ってください。

6. YouTube Live に配信します。ストリームキーは `.youtube-key` に書きます。

   ```sh
   ./stream.sh
   ```

## ポート

| 用途 | アドレス |
| --- | --- |
| ゲーム | UDP `0.0.0.0:34197` |
| RCON | TCP `127.0.0.1:27015` |
