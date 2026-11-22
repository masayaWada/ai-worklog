# AI稼働表（ai-worklog）

Claude Code と Codex がローカルに保存しているセッションログを読み込み、**作業ディレクトリ（プロジェクト）ごとに色分けした週カレンダー**と、**どの開発にどれだけ時間を割いたかの集計**を表示するツールです。

![週表示](docs/screenshot-week.png)
![集計](docs/screenshot-summary.png)

※ 画像はダミーデータです。

## ダウンロードと起動（Windows）

1. [Releases](../../releases/latest) から `ai-worklog.exe` をダウンロード
2. ダブルクリック → ブラウザで `http://127.0.0.1:8765/` が開きます
   - 黒いウィンドウが開いている間はサーバーが動き、画面は1分ごとに自動更新されます
   - 終了するときはウィンドウを閉じます（すでに起動中のときは、その画面を開くだけです）

> 署名していない exe なので、初回は Windows SmartScreen の警告が出ることがあります。「詳細情報」→「実行」で起動できます。ダウンロードしたファイルは、同じReleaseにある `ai-worklog.exe.sha256` と照合できます。

## できること

- **週・日カレンダー**：セッションの稼働時間をプロジェクト別の色で表示します（斜線のブロックが Codex）。並行して動いていたセッションは横に並べます
- **集計（週／月／全期間）**
  - 配分時間：複数のプロジェクトが同時に動いていた時間は等分して振り分けます。合計が稼働時間と一致するので、時間の使い方の比較に向いています
  - 実時間：そのプロジェクトで何かしらのセッションが動いていた時間
  - 延べ：セッションごとの時間の合計（並列分は重複して数えます）。Claude／Codexの内訳つき
- **ブロックをクリック**：タイトル（最初の依頼文または要約）、ブランチ、フォルダ、再開コマンド（`claude --resume …` / `codex resume …`）を表示し、コピーできます
- **絞り込み**：ツール、プロジェクト、キーワード（タイトル・パス・ブランチ）
- キーボード：`←` `→` 前後に移動 / `T` 今日 / `W` 週 / `D` 日 / `S` 集計

## 読み込むログ

| ツール | 場所 |
|---|---|
| Claude Code | `~/.claude/projects/**/*.jsonl`（`CLAUDE_CONFIG_DIR` があればそちら） |
| Codex | `~/.codex/sessions/**/*.jsonl`、`~/.codex/archived_sessions/**/*.jsonl`（`CODEX_HOME` があればそちら） |

VS Code 拡張から使った分も同じ場所に保存されます。ログはローカルで読むだけで、どこにも送信しません。サーバーは `127.0.0.1` だけで待ち受けます。

- サブエージェントやセッションの再開分は、同じセッションとしてまとめます
- `<repo>/.claude/worktrees/…` や `~/.codex/worktrees/<id>/<repo>` の worktree は元のリポジトリにまとめます
- Windows のドライブ文字の大文字・小文字の違い（`C:\` と `c:\`）は同じフォルダとして扱います

## オプション

```
ai-worklog.exe [オプション]          （Python の場合: python ai_worklog.py [オプション]）

  --serve            ローカルサーバーで起動（exe をダブルクリックしたときはこれ）
  --port 8765        --serve のポート。使用中なら次の番号を使います
  --out PATH         サーバーを使わずに HTML ファイルを書き出す先（既定: ~/.ai-worklog/index.html）
  --no-open          ブラウザを開かない
  --gap 10           ログがこの分数以上途切れたら別のブロックにする
  --claude-dir DIR   Claude Code のディレクトリ（複数指定可）。WSL なら \\wsl$\Ubuntu\home\<user>\.claude など
  --codex-dir DIR    Codex のディレクトリ（複数指定可）
  --config PATH      設定ファイル（既定: ~/.ai-worklog/config.json）
  --rebuild          キャッシュを作り直す（削除済みログの履歴も消えます）
  --demo             ダミーデータで表示を試す
  --version          バージョンを表示
```

## 設定ファイル（`~/.ai-worklog/config.json`）

初回起動時にひな形を作ります。

```json
{
  "gap_minutes": 10,
  "projects": [
    { "match": "C:/Users/you/dev/my-app", "name": "My App", "color": "#5B8DEF" },
    { "match": "~/dev/monorepo", "name": "Monorepo" }
  ],
  "ignore": ["C:/Users/you/tmp"]
}
```

- `projects`：`match` はパスの前方一致です。配下のフォルダで起動したセッションも1つのプロジェクトにまとめ、名前と色を指定できます
- `ignore`：一致するパスのセッションを除外します
- 色は `~/.ai-worklog/colors.json` に保存され、毎回同じ色になります

## 履歴の保存について

Claude Code は既定で古いセッションログ（30日より前）を自動で削除します。このツールは読み込んだ結果を `~/.ai-worklog/cache.json` に残すため、定期的に起動していれば元のログが消えても履歴を表示できます。Claude Code 側で保存期間を延ばす場合は `~/.claude/settings.json` の `cleanupPeriodDays` を設定してください。

## 開発

Python 3.8 以上、標準ライブラリのみで動きます。

```bash
python ai_worklog.py --demo                 # ダミーデータで表示
python ai_worklog.py --serve                # 自分のログで起動
python -m unittest discover -s tests -v     # テスト
```

### exe を手元でビルド

```bash
python -m pip install "pyinstaller>=6,<7"
python build.py --version 0.1.0    # → dist/ai-worklog.exe と dist/ai-worklog.exe.sha256
```

`build.py` は `ai_worklog.py` 内の `__version__ = "dev"` を `build/` のコピー上で書き換えてからビルドします（リポジトリのファイルは変更しません）。

### リリース手順

次のどちらかで実行します。

- **タグを push する**
  ```bash
  git tag v0.1.0
  git push origin v0.1.0
  ```
- **Actions 画面から実行する**（スマホの GitHub アプリやブラウザからでも可）
  Actions → Release → Run workflow → `version` に `0.1.0` と入力。タグ `v0.1.0` は、実行したブランチの最新コミットに自動で作られます

GitHub Actions（`.github/workflows/release.yml`）が Windows 上で次を実行します。

1. テスト
2. PyInstaller で onefile の `ai-worklog.exe` をビルド（タグのバージョンを埋め込み）
3. exe を `--version` と `--demo` で起動して動作確認
4. GitHub Release を作成し、`ai-worklog.exe` と `ai-worklog.exe.sha256` を添付（リリースノートは自動生成。`v1.0.0-beta.1` のように `-` を含むタグはプレリリース）

`version` を空欄のまま手動実行した場合は Release を作らず、exe を Artifact として保存します（動作確認用）。`main` への push と Pull Request では `ci.yml` がテストを実行します（Windows / Ubuntu）。
