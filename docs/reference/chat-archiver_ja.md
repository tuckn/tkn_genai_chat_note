# tkn-genai-chat-archiverとの関係と設定

[tkn-genai-chat-archiver](https://github.com/tuckn/tkn_genai_chat_archiver)（以下archiver）は、生成AIアプリの会話ログを元の形のままバックアップするCLIである。このCLIは、そのバックアップ（アーカイブ）を読むだけで、書かない。この文書は、`actions link`・`ai-dailies build`・`ai-dreams build` が会話を読む `chat_sources` を扱う。`clone`・`pull`・`scheduled-run` などが使う `sources.<id>.raw_root` は、最後の節に書く。

## archiverは必要か

必須ではない。既定の `mode: app` は、アプリの保存場所（`~/.codex`・`~/.claude`）を直接読む。archiverのアーカイブは、アプリが消した会話を補い、根拠を後から確かめられるようにするために使う。

| `mode` | 読む場所 | archiverの定期実行 |
| --- | --- | --- |
| `app`（既定） | アプリの保存場所だけ | 要らない |
| `auto` | アプリの保存場所を先に読み、そこにない会話だけをアーカイブから補う | 勧める。止まっていても、日記は作れる |
| `archive` | アーカイブだけ | 要る。最後のバックアップより新しい会話は読めない |

`app` と比べた `auto` の利点は次のとおり。

- アプリが消した会話も、過去の日記の作り直しや、週の振り返りでの原文の確認に使える。
- 根拠IDは会話の内容のSHA-256を含む。会話に書き足しがあっても、バックアップした版があれば、元の内容を確かめられる。
- アプリの保存場所を読めないとき（停止中のWSLなど）、アーカイブから読める。

## 役割の分担

| 担当 | すること |
| --- | --- |
| archiverのコマンド | 会話ログをアーカイブに保存する |
| archiverのライブラリ（`tkn_genai_chat_archiver.view`） | アーカイブの形式を解釈し、ハッシュを照合して読む |
| `tkn-genai-chat-search` のライブラリ | アプリごとの会話ログの形式を解析する。どちらの場所から読んでも同じ |
| このCLI（`chat_sources.py`） | どちらの場所から読むかを選ぶ |

archiverのライブラリは、このCLIの依存ライブラリとして、`pyproject.toml` に書いたcommitの版が、このCLIの環境に入る。PCにインストールしたarchiverのコマンドは呼ばない。そのため、次の点に気を付ける。

- アーカイブを読むだけなら、PCにarchiverのコマンドがなくてもよい。
- PCのarchiverを更新しても、このCLIが使う版は変わらない。archiverがアーカイブの形式を変えたら、`pyproject.toml` のcommitも更新して、このCLIを入れ直す。
- `mode: app` でも、ライブラリとしての依存は残る。

## 設定

アーカイブの場所は、このCLIの設定（`~/.tkn/genai_chat_note/config.yaml`）に書く。archiverの設定は読まない。

```yaml
chat_sources:
  claude-code-my-pc:
    app: claude-code          # codex / claude-code
    source_id: my-pc-windows  # archiverの source_id と同じ値
    mode: auto
    root: ~/.claude           # 省略すると ~/.codex・~/.claude
    archive: C:/path/to/archives/ClaudeCode/my-pc-windows
```

archiverの設定（`~/.tkn/genai_chat_archiver/config.yaml`）の `targets.<名前>` と、次のように合わせる。

| archiver | このCLI | 合わないとき |
| --- | --- | --- |
| `archive_root` | `chat_sources.<名前>.archive` | 開けない、または別のアーカイブを読もうとする |
| `profile` | `app` | そのアーカイブを読まない |
| `source_id` | `source_id` | そのアーカイブを読まない |

archiverは、アーカイブの直下に `.tkn-genai-chat-archive.json` を置く。このCLIは、その `profile` と `sourceId` が設定と一致するときだけ読む。別のアプリやPCのアーカイブを誤って指定しても、会話は混ざらない。

archiverの設定を自動で読まないのは、2つのCLIの接点を、アーカイブの形式だけにとどめるためである。設定ファイルを共有すると、archiverの項目名の変更でこのCLIが動かなくなり、ほかのPCのアーカイブやarchiverのないPCも扱いにくくなる。代わりに、場所を2か所に書くので、直し忘れは下の警告で知らせる。

## 定期実行の順

archiverを先に動かす（例：archiverが02:00、`ai-dailies build` が04:00）。`auto` では、順番が入れ替わっても、アプリに残っている会話は読める。

## アーカイブを移すとき

1. archiverの `archive_root` を変え、アーカイブを移す。
2. このCLIの `chat_sources.<名前>.archive` を変える。
3. 同じアーカイブを `sources.<id>.raw_root` に書いていれば、それも変える。
4. `tkn-genai-chat-note actions link --dry-run` を実行し、`warnings` が空で、`sources` の各取得元の `read` に `archive` があることを確かめる。

## バックアップを開けないとき

フォルダがない、目印のファイルがない、`profile`・`sourceId` が違う、といった場合である。`auto` はアプリの保存場所だけで続け、次の形で知らせる。

| 知らせる場所 | 内容 |
| --- | --- |
| 最後の結果と `report.json` の `warnings` | 取得元の名前、理由、確かめる設定。`--quiet` でも残る |
| 標準エラー（実行の最後） | 同じ内容。`--quiet` では出ない |
| 新しく作るAIの日記の冒頭 | 1行の警告。影響のあるエージェントの日記だけ |

- `ai-dreams build` は、会話のファイルを読んだときだけアーカイブを確かめる。
- 既にある日記は、警告を足さず、作り直しもしない。復旧した後にその日を指定して作り直すと、日記の警告は消える。
- 警告だけでは、終了コードは変わらない。ただし、日記やMemoryの変更記録を次の実行に回したときは2になる。`memory_sources` を設定していて、Claude Codeのアーカイブを開けないときが、これに当たる。
- `mode: archive` では、その取得元の会話を読まない。

アーカイブを開けても、個々の会話のファイルを読めない・ハッシュが合わない場合は、`warnings` ではなく `unreadableFiles` に載る。

## Rawの処理（`sources.<id>.raw_root`）

`clone`・`pull`・`scheduled-run`・`review-notes` が使うCodexのRawの場所は、`chat_sources` とは別の設定である。`raw_root` に目印のファイルがあれば、archiverのアーカイブとして扱い、読むだけにする。ここには `mode` がなく、アプリの保存場所で補わない。詳細は[Data contract](data-contract.md#archive-managed-raw)を参照。
