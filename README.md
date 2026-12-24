# Tkn GenAI Chat Note — 会話ログからAIの日記・週の振り返り・記憶を作るCLI

`tkn-genai-chat-note` は、Codex・Claude Codeの会話ログ（各アプリの保存場所、または [tkn-genai-chat-archiver](https://github.com/tuckn/tkn_genai_chat_archiver) のアーカイブ）を読み、AIの日記、週の振り返りと、必要に応じて記憶のノートを作るCLIです。

> [!NOTE]
> 役割を作り替えている途中です（[設計案](docs/design/role-redesign_ja.md)）。AIの日記と週次の振り返りを生成できます。週の学びは記憶の仮置き場から確認できます。採否は、AIエージェント用の[Skill `review-ai-memories`](#38-記憶の採否を決めるskill-review-ai-memories)を使い、本人が会話で行います。

## 1. これは何か

生成AIとの会話には、本人の判断・依頼・作業の実施記録が多く残っています。一方で、作業ノートの進捗・方針・関係の更新は追いつきません。このCLIは、会話から「既存のノートのどこを、どう変えるか」の候補を少数だけ作り、本人が採否を決める形にします。候補の根拠は日記や会話に戻って確認できます。

- 根拠は、会話の内容（展開した後のSHA-256）と行で示します。本人の発言からの引用は、プログラムが文字どおり一致するかを確かめます。
- Action、指示書、各アプリのMemoryは読み取り専用です。
- 利用者ごとに違うもの（フォルダ、ファイル名、Frontmatterの項目、記録の行の形、生成AIの接続先）は設定で持ちます。

### 1.1. 段階と今できること

| 段階 | 内容 | 状態 |
| --- | --- | --- |
| 0. 準備 | 名前の変更、`scheduled-run` から期間レビューを外す、生成AIの接続を `genai_profiles` に移す、会話の要点、会話とActionの対応づけの試行 | 0.48.0で一部（下の注） |
| 1. Actionの照合 | 会話とActionの対応づけ | 始める前の準備（読む場所の `mode`、会話の要点のcache、根拠ID）だけ0.50.0で実装 |
| 2. AIの日記 | AIの側の記録を1日1ファイルで作る | 既定は段階2b（根拠を検証して5節に抽出）。`--no-ai` で段階2aの会話一覧と数え上げ |
| 3. dreams | AIの日記の1週間分を振り返り、残すべき学びの候補を出す | `ai-dreams build` で週次ノートと任意の記憶・仮置き場を生成 |
| 4. 片付け | 期間レビュー・Raw取得・旧profileを外す | 未実装 |

注：今できるのは、名前の変更、`scheduled-run` の変更、`genai_profiles`、会話の要点、会話とActionの対応づけの試行（`actions link --dry-run`、[3.1節](#31-会話とactionを対応づける試行)）、AIの日記（`ai-dailies build`、[3.2節](#32-aiの日記を作る)）、週次の振り返り（3.7節）です。

### 1.2. 前提

設定でほかの利用者・環境でも使えるようにしていますが、次を前提にします。

- 作業ノートの `Log`（2026-11-13より前のActionでは `Notes`）に、日付（日付の見出しか行の先頭）・種類・主体・根拠付きの記録の行を残す運用。この運用をしない場合、Actionの照合の価値は小さくなります。作業ノートそのものがなければ、`notes.actions.dir: null` と書きます。日記・週報・記憶は、Actionとの対応づけなしで作れます（[2.1節](#21-設定)）。
- Markdownのノートを置くフォルダは種類ごとに指定できます。Obsidianのアプリは要りません。
- ノート間のリンクはObsidianのWikiLink形式です。
- 既定ではアプリの保存場所（`~/.codex`・`~/.claude`）を読むので、`tkn-genai-chat-archiver` は要りません。アプリが消した古い会話まで読むには、archiverを使い、読む場所を `auto` にします（[3.1節](#31-会話とactionを対応づける試行)）。
- CodexとClaude Codeのログの内部形式に依存します。形式はアプリの版によって変わることがあります。
- 最初は日本語の既定値だけを同梱します。

### 1.3. 依存するライブラリ

| ライブラリ | 使うもの |
| --- | --- |
| [tkn_genai_chat_archiver](https://github.com/tuckn/tkn_genai_chat_archiver) | `ArchiveView`：アーカイブを読み取り専用で読む（確定したmanifestだけ、SHA-256の照合、zstdの展開） |
| [tkn_genai_chat_search](https://github.com/tuckn/tkn_genai_chat_search) | `library`：Codex・Claude Codeのログの読み取り（アプリの保存場所から読んだバイト列も、アーカイブから読んだバイト列も同じ関数で読む）。発言、ツール実行の組（`call_id`・`tool_use_id`）、発言の書き手（`turnOrigin`） |
| [tkn_genai_bridge](https://github.com/tuckn/tkn_genai_bridge) | 生成AIの呼び出し（期間レビュー。段階1からActionの照合でも使う） |

ログの形式の変化への対応は、読み取りを持つこれらのリポジトリで行います。

### 1.4. 段階4まで残す機能

| 機能 | コマンド | 扱い |
| --- | --- | --- |
| 週・月・年のReview Note | `review-notes build`・`due`・`validate` | 手動で実行するときだけ動きます。`scheduled-run` からは外しました。新しい機能は足しません。生成済みのノートは消しません。[Review Noteの仕様](docs/reference/review-note-format_ja.md) |
| Rawの取得・正規化 | `clone`・`pull`・`raw ingest` | Rawの保管はarchiverに移りました。archiverのアーカイブは読むだけです（[4.2節](#42-tkn-genai-chat-archiverのアーカイブを読む)） |
| 利用量レポート | `build-report` | 残します |

### 1.5. 日記・週報・記憶ができるまで

日記は `ai-dailies build`、週報と記憶は `ai-dreams build` が作ります。日記が週報と記憶の材料になるので、日記を先に作ります。2つのコマンドは、定期実行に登録するか、手で実行します（`scheduled-run` は、どちらも作りません）。

| 作るもの | コマンド | 主な材料 | 書く場所 |
| --- | --- | --- | --- |
| 日記（AIの日記） | `ai-dailies build` | 前日の会話 | `notes.ai_dailies` |
| 週報（週の振り返り、週のノート） | `ai-dreams build` | 終わった週の日記 | `notes.ai_dreams` |
| 記憶（Memory） | `ai-dreams build`（週報と同じ実行） | 週報の気づき、各アプリのMemoryの変更 | `notes.ai_memories`（設定したときだけ） |

ここでいう「記憶」は、このCLIが1件1ファイルで置くノートです。Claude CodeやCodexが自分で持つMemoryは「各アプリのMemory」と書き、このCLIは読むだけです。「記憶の仮置き場」は、このCLIが作る一覧のノート `AI Memory Staging.md` です。まだ採否の決まっていない候補・仮説と、観察中の傾向・事実だけを載せます。

図は、生成AIを使う本番の実行を表します。`--dry-run` ではノートを変更せず、プレビューを `processes.state_root` に書きます。

#### 日記

```mermaid
sequenceDiagram
    autonumber
    participant CLI as ai-dailies build
    participant Log as 会話ログ<br/>（アプリの保存場所・アーカイブ）
    participant Mem as 各アプリのMemory
    participant Tasks as Action
    participant Diary as AIの日記
    participant Staging as 記憶の仮置き場
    participant AI as 生成AI
    participant Data as data_root<br/>state_root

    opt memory_sources を設定したとき
        CLI->>Mem: ファイルの今の状態を読む
    end
    opt notes.actions.dir が null でないとき
        CLI->>Tasks: Actionを読む
    end
    CLI->>Log: 対象日の会話を読む
    Note over CLI: 会話の要点を作り、Actionと対応づける
    opt memory_sources を設定したとき
        CLI->>Data: 前回との差を、日付・AI別の変更記録に残す
    end

    loop 日付ごと（AI別の設定なら、さらにAIごと）
        alt 会話がない
            Note over CLI: 日記を作らずに次へ進む
        else 会話がある
            Note over CLI: 検索の繰り返し・読み込みの失敗などを数える
            CLI->>Diary: 既存の日記と前日分を読む
            opt 記憶の仮置き場があるとき
                CLI->>Staging: 候補と傾向の題を読む
            end
            CLI->>AI: 当日の会話と数え上げに、参考情報を添える
            AI-->>CLI: 5節の項目と根拠
            Note over CLI: 根拠と引用を元の会話と照合する
            opt 照合に通らない
                CLI->>AI: 理由を添えて1回だけ直させる
                AI-->>CLI: 直した項目
            end
            alt 直しても通らない
                CLI->>Data: 理由をreport.jsonに残す（日記は書かない）
            else 新しい日記、またはCLIが書いたまま
                CLI->>Diary: 日記を作る・作り直す
            else 本人が変えた日記
                CLI->>Diary: 載っていない会話だけを末尾に足す
            end
            CLI->>Data: 数え上げを残す（日記を書いたときは、その内容のハッシュも）
        end
    end
```

- 日記の主な材料は当日の会話です。前日の日記の持ち越しと未解決のつまずき、対応するAction、記憶の仮置き場から取った題は、合わせて最大3,000文字の参考情報です。各アプリのMemoryやその変更記録は、日記を書く生成AIには渡しません。
- 生成AIが書くのは「今日やったこと」「うまくいったこと」「うまくいかなかったこと」「本人から学んだこと」「持ち越し」の5節です。「記憶に残したこと」は、変更記録からCLIが書きます。
- 同じ入力の応答がキャッシュにあれば、生成AIを呼びません。キャッシュの応答も、使う前に照合します。
- 本人が消した・移した日記は、書き直しません。読めない会話があるときや、本人が変えてから30分以内のときは、既存の日記に触らず次の実行に回します。

詳しくは[3.2節](#32-aiの日記を作る)を参照してください。

#### 週報

```mermaid
sequenceDiagram
    autonumber
    participant CLI as ai-dreams build
    participant Tasks as Action
    participant Diary as AIの日記
    participant Weekly as 週報
    participant Store as 記憶と仮置き場
    participant Data as data_root<br/>state_root
    participant AI as 生成AI
    participant Log as 会話ログ

    opt Actionを使うとき
        CLI->>Tasks: 対応づけに使うActionを読む
    end
    CLI->>Diary: 対象の週の日記を読む
    CLI->>Weekly: 既存の週報を読む
    alt 日記がない、または本人が週報を変えた・消した
        Note over CLI: 週報を書かずに終える
    else 週報が30分以内に変わった
        Note over CLI: 何も書かず、次の実行に回す
    else 週報を作る・作り直す
        CLI->>Data: 今週と前週の数え上げ、前週の記録を読む
        opt 記憶を使うとき
            CLI->>Store: 既存の記憶と本人の採否を読む
        end
        CLI->>Log: つまずきの多い会話（5件まで）のツール実行の記録を読む
        CLI->>AI: 日記、数え上げ、前週からの引き継ぎ、<br/>ツール実行の記録、変更先の候補の一覧を渡す
        AI-->>CLI: つまずきの原因、本人についての推測、気づき、確かめたい会話
        Note over CLI: 根拠を日記と照合する
        opt 確かめたい会話がある
            CLI->>Log: その会話の原文を抜き出す
            CLI->>AI: 原文の抜粋を足して渡す
            AI-->>CLI: 確かめ直した結果
        end
        opt notes.ai_memories を設定したとき
            Note over CLI: 記憶を整理する（次の図）
        end
        alt 生成AIの呼び出しに失敗した、または直しても照合に通らない
            CLI->>Data: 理由をreport.jsonに残す（週報も記憶も書かない）
        else 日記・週報・記憶が、途中で変わっていた
            Note over CLI: 何も書かず、次の実行に回す
        else 途中で変わっていない
            opt 記憶を使うとき
                CLI->>Store: 記憶と仮置き場を書く
            end
            CLI->>Weekly: 週報を書く
            CLI->>Data: 週の記録を残す（翌週の材料）
        end
    end
```

- 変更先の候補の一覧は、Action・指示書・本人のノートのパスや題です。この段階では、本文は渡しません。
- 生成AIの呼び出しは、記憶の整理と修復を含めて、1週につき4回までです。修復は1週に1回です。
- 30分の待ちは、日記と違い、CLIが書いたままの週報にも当てはまります。
- 記憶を使わないときは、週報だけを書き、最後の節に短い気づきを載せます。

詳しくは[3.7節](#37-週次の振り返りを作る)を参照してください。

#### 記憶（Memory）

週報の図の「記憶を整理する」と、その後の採否です。

```mermaid
sequenceDiagram
    autonumber
    actor User as 本人（会話の中で）
    participant CLI as ai-dreams build
    participant Data as data_root
    participant Tasks as Action
    participant Ref as 指示書・Skill・本人のノート
    participant Mem as 各アプリのMemory
    participant AI as 生成AI
    participant Store as 記憶のフォルダ

    CLI->>Store: 既存の記憶と採否を読む
    opt memory_sources を設定したとき
        CLI->>Data: 1週間分の変更記録を読む
        CLI->>Mem: 変わったMemoryの今の本文を読む
    end
    opt Actionを使うとき
        CLI->>Tasks: 目標と作業の記録を参照する
    end
    CLI->>Ref: 見出しと本文を読む
    opt 呼び出しの回数に余裕があるとき
        CLI->>AI: 正本の目次と既存の記憶を渡す
        AI-->>CLI: 読みたい箇所
    end
    CLI->>AI: 週報の気づき、Memoryの変更、正本の抜粋、<br/>既存の記憶の要約、日記を渡す
    AI-->>CLI: Memoryの変更の区分と、記憶の追加・更新・統合などの案
    Note over CLI: 根拠、重複、件数の上限、採否済みかを確かめる
    CLI->>Store: 通った案を1件1ファイルで書き、仮置き場を作り直す
    Note over CLI,Store: ここまでが週報と同じ実行

    User->>Store: 候補・仮説と、その根拠を読む
    alt 採る
        User->>Ref: 認めた内容を書く
        User->>Store: adopted、書いた先、決めた理由を記録する
    else 却下する
        User->>Store: rejected と決めた理由を記録する
    else 保留する
        Note over User: 何も変えない（openのまま）
    end

    Note over CLI,Store: 次の週の実行
    CLI->>Store: 採否を読み、openの記憶だけを仮置き場に載せる
```

- 記憶の種類は4つです。`candidate`（正本を変える候補）と `hypothesis`（本人についての未確認の推測）は、本人の採否を待ちます。`tendency`（傾向）と `fact`（事実）は観察を続け、8週（既定）根拠が増えなければ仮置き場から外します。
- 各アプリのMemoryの変更は、区分が `share`・`conflict`・`action-gap` なら候補、`inference` なら仮説の材料になります。`already` と `app-only` は件数だけを週報に載せます。
- CLIは正本を書き換えません。採った内容は、本人か、本人と会話するAIが正本に書きます（[3.8節](#38-記憶の採否を決めるskill-review-ai-memories)のSkillが、その手順です）。採った・却下した記憶と同じ内容は、出し直しません。
- 本人が本文を変えた記憶には、根拠のリンクと更新日時だけを足します。

詳しくは[3.7節](#37-週次の振り返りを作る)と[Data contract](docs/reference/data-contract.md#weekly-reflections-and-memory-notes)を参照してください。

## 2. セットアップ

Python 3.11以上とuvを使います。生成AIのCLI（Codex・Claude Codeなど）は別にインストールしてログインしてください。

```shell
cd <repository>
uv tool install .
tkn-genai-chat-note --help
tkn-genai-chat-note config init
```

ソースやリソースを更新したら `uv tool install . --reinstall` でインストール済みCLIへ反映します。

### 2.1. 設定

設定ファイルは `~/.tkn/genai_chat_note/config.yaml` です。優先順位は、既定値 → ユーザー設定 → 作業ディレクトリの `.tkn/genai_chat_note/config.yaml` → `--config` → CLIオプションです。前の場所の `./.tkn/config.yaml` は読みません。ホームフォルダで実行すると、作業フォルダの設定はユーザー設定と同じファイルになるため、ユーザー設定として1回だけ読みます。`config init` は編集済みのファイルを守り、`--force` を付けたときだけバックアップして置き換えます。

```yaml
schema_version: "13.0.0"
sources:
  my-pc:
    enabled: true
    source_root: ~/.codex
    include_archived: true
    raw_root: C:/path/to/codex/raw
    data_root: C:/path/to/codex/data
    state_root: C:/path/to/codex/state
    reviews:
      language: ja
      utc_offset_minutes: 540
genai_profiles:
  codex-default:
    provider: codex
    model: null
    timeout_seconds: 1800
generation:
  genai_profile: codex-default
runtime_minutes: 230
model_timeout_seconds: 1800
```

source IDと、使っているRaw・data・stateの保存先は変えないでください。保存先を省略すると `~/.tkn/genai_chat_note/<kind>/codex/<source_id>` を使います。ほかの項目は[設定例](src/tkn_genai_chat_note/resources/config.example.yaml)を参照してください。

会話を読む場所は `chat_sources` に、ノートのフォルダ、ファイル名、Frontmatterの項目名、status、見出し、記録の行の形は `notes` に書きます。

- 各 `dir` には絶対パスか、ノートの基準フォルダ `notes.root` からの相対パスを指定します。使う場所をすべて絶対パスで書くなら、`notes.root` は省けます。指定した基準フォルダはあらかじめ作っておきます。
- Action（作業ノート）は `notes.actions.dir`（既定 `actions`）以下にある、Frontmatterに `status` のあるMarkdownです。このCLIはActionを読み取るだけです。
- Actionを使わないときは、`notes.actions.dir: null` と書きます。日記・週のノートには、Actionへのリンクと、Actionの事前読込・記録の数え上げが載りません。`actions link` は使えません。`null` でないのにフォルダがないときは、書き間違いでリンクが黙って消えないように、Actionを読むコマンドが止まります。

```yaml
chat_sources:
  codex-my-pc:
    app: codex                  # codex / claude-code
    source_id: my-pc-windows    # 根拠IDの一部。アーカイブも読むなら、その所有マーカーの sourceId
    mode: auto                  # app（既定）/ archive / auto
    root: ~/.codex              # アプリの保存場所。省略すると ~/.codex・~/.claude
    archive: C:/path/to/archives/Codex/my-pc-windows  # archive・auto のときだけ
  claude-code-my-pc:
    app: claude-code
    source_id: my-pc-windows
    mode: app
digests:
  cache: true                   # false：会話の要点を保存せず、毎回作る
utc_offset_minutes: 540
path_aliases:
  - ["D:/path/to/work", "C:/path/to/work"]  # 同じ場所を指す別の書き方。先頭が正
notes:
  root: C:/path/to/notes
  actions:
    dir: actions                # Actionを使わないなら null
    frontmatter:
      id: noteId
      repositories: repositories
  dailies:                      # 本人のDaily（1日1ファイル）。AIの日記からリンクするだけで、書き込まない
    dir: dailies/{date:%Y}
    filename: "{date:%Y%m%d}.md"
  ai_dailies:                   # AIの日記（ai-dailies build が作る）
    dir: ai-dailies/{date:%Y}
    filename: "{date:%Y%m%d} AI.md"
```

次の例では、Actionと本人のDaily、AIの日記、週報、記憶を別々の場所に置きます。上の例の `notes` 節を置き換えて使います。

```yaml
notes:
  actions:
    dir: D:/path/to/actions
  dailies:
    dir: "C:/path/to/dailies/{date:%Y}"
  ai_dailies:
    dir: "E:/path/to/journal/{date:%Y}"
  ai_dreams:
    dir: "//server/share/reports/{isoyear}"
  ai_memories:
    dir: D:/path/to/memories
```

- 本人のDailyにリンクしない場合は `notes.dailies.dir: null` と書きます。日記とActionをObsidianで別々の保管庫として開いている場合、`[[ファイル名]]` では相手のノートを開けません。
- `dir` にはホームを表す `~` や環境変数も使えます。出力先を絶対パスで指定する場合、最初の書式を含むフォルダより前の固定部分（例では `E:/path/to/journal`）の親まで作っておきます。ドライブや共有の直下を固定部分にはできません。
- Dailyと日記の `dir` と `filename` は、`{date:<strftimeの形>}` を使って日ごとに別のファイルになるようにします。日記では `{agent}` も使えます。週報では `{isoyear}` と `{isoweek:02d}` を使います。
- `notes.root` の外（省略時を含む）ではファイル名だけでリンクするため、`ai-dreams build` を使う場合は、日記の `filename` に日付が決まる書式（例 `{date:%Y%m%d}`）、週報の `filename` に `{isoyear}` と `{isoweek}`（例 `{isoyear}-W{isoweek:02d}`）を入れます。
- 日記と週報はファイル名が異なれば同じフォルダに置けます。別のノートのファイルやフォルダと同じパスには書き込めません。
- 記憶のフォルダ直下の Markdown はすべて記憶として読むため、日記・週報・本人の Daily はその直下に置けません。
- 日記・週報・記憶は Action、会話、各アプリの Memory、作業用フォルダの中に書き込めません。`processes.state_root` と会話の要点のcacheは、`processes.data_root` と重ねられません（`--dry-run` で `data_root` に書かないため）。

```shell
tkn-genai-chat-note config list
tkn-genai-chat-note config list --json
```

### 2.2. 生成AIの接続（genai_profiles）

呼び出すCLIやモデルは、この設定ファイルのルートの `genai_profiles` に書きます。[tkn_genai_bridge](https://github.com/tuckn/tkn_genai_bridge) はこのCLIの依存ライブラリ（commitで版を固定）として入ります。Bridge CLIの別途のインストールや、Bridgeの共通の設定ファイル（`~/.tkn/genai_bridge/config.yaml`）は読みません。

```yaml
genai_profiles:
  codex-high:
    provider: codex
    model: null  # null：そのCLIの既定のモデル。固定するときは、そのCLIで使えるモデル名
    reasoning_effort: high
    timeout_seconds: 1800
  claude-default:
    provider: claude-code
    model: null

generation:
  genai_profile: codex-high  # 期間レビューが使う接続。実行ごとに --profile <名前> で変えられます
```

- 各項目はBridgeのprofile（`provider`・`model`・`reasoning_effort`・`timeout_seconds`・`cli`・`ollama`・`azure`・`pricing` など）です。項目は[Bridgeの設定仕様](https://github.com/tuckn/tkn_genai_bridge/blob/main/docs/reference/configuration.md)を参照してください。
- `codex-default`・`claude-default`・`copilot-default`・`antigravity-default` は既定で使えます。
- CLI型（Codex・Claude Code・GitHub Copilot・Antigravity）は、そのCLIの既存のログインを使います。このCLI用の別のログインや、トークンの転記は要りません。
- API型（Azure OpenAI・Ollama）は、このCLIの予算 `limits`（呼び出し回数・費用・トークン）を同じ項目に書けます。APIキーは値を書かず、Bridgeの `api_key_env` で環境変数の名前だけを指定します。
- 利用量レポートの参考価格は、`usage_report.price_scenarios.<名前>` に `genai_profile` と `model` を書くと、その接続の `pricing` を使います。

## 3. 実行する

共通オプション（`--source`・`--config`・`--profile` など）は、コマンドの前にも後ろにも書けます。同じオプションを複数回書いた場合は後の値を使います。`--profile` と `--provider`、`--quiet` と `--verbose` は一緒に使えません。

### 3.1. 会話とActionを対応づける試行

```shell
tkn-genai-chat-note actions link --dry-run
tkn-genai-chat-note actions link --dry-run --days 14 --as-of 2026-11-05
```

設定の `chat_sources` の場所から直近の会話を読み、作業ノート（`notes.actions`）と対応づけて、結果を `processes.state_root/actions-link/<実行ID>/` に書きます（`report.md`・`report.json`・`links.jsonl`）。ノートは変更せず、生成AIも使いません。この版では `--dry-run` が必須です。

読む場所は、アプリと取得元ごとに `mode` で選びます。どの場所も読み取り専用で、何も書きません。

| `mode` | 読むもの | 向いている場面 |
| --- | --- | --- |
| `app`（既定） | 各アプリの保存場所（`root`。既定 `~/.codex`・`~/.claude`） | 下準備なしで始めたい。archiverを使っていない |
| `archive` | `tkn-genai-chat-archiver` のアーカイブ（`archive`）だけ | アプリの保存場所が別のPCにある・読めない |
| `auto` | アプリの保存場所を先に読み、そこにない会話（アプリが消した、圧縮・移動で名前が変わった）はアーカイブから読む。同じ会話が両方にあればアプリの保存場所の方（新しい追記を含むため） | archiverも使っていて、古い会話も確実に読みたい |

- アーカイブは、所有マーカーの `profile`・`sourceId` が設定の `app`・`source_id` と一致するときだけ読みます。確定したmanifestだけを読み、相対パスごとの最新の版を使い、保存ファイルと展開後の内容のSHA-256を照合します。
- `auto` で一方の場所が読めないときは、もう一方だけを読み、レポートに示します。バックアップ（`archive`）を開けなかったときは、最後の結果の `warnings` と標準エラーの警告で、取得元の名前・理由・確かめる設定項目を知らせます（`--quiet` では `warnings` だけ）。この警告だけでは終了コードは変わりません（読めなかったために日記やMemoryの変更記録を次の実行に回したときは、これまでどおり2）。AIの日記では、そのとき新しく作るノートの冒頭にも1行の警告（`> [!warning] 会話のバックアップを開けませんでした…`）を載せます（エージェント別の日記では、そのエージェントの分だけ。既にあるノートには足さず、バックアップを開けるようになってから作り直すと消えます）。週の振り返りは、会話のファイルを読んだときだけ確かめます。`app`・`archive` で場所が読めない取得元は飛ばします。
- `processes.data_root`・`processes.state_root` と会話の要点のcacheは、ノートの基準フォルダや各ノートのフォルダ、`chat_sources` に書いたすべての場所（modeで読まない場所や、無効にした取得元の場所も含む）と重ねられません。

使う手がかりは次の4つです。

| 手がかり | 強さ | 内容 |
| --- | --- | --- |
| A | 強 | 会話中にAIがActionのファイルを開いた・変えた（サブエージェントを含む）。コマンドの引数に出ただけ（A(実行)）は弱く、同じActionにほかの手がかりがあるときだけ使う |
| B | 強 | ActionのLog・Notesの記録の行の根拠に、その会話のセッションIDがある（`同上` は前の行の根拠） |
| C | 強 | 本人の発言にActionのWikiLink・ファイル名・title・`aliases` がある |
| D | 中 | 作業フォルダの最後のフォルダ名が、対象のActionの `repositories`（なければtitle）に1件だけ一致する |

- 対象のActionは、statusが作業中、期間内に更新日時が変わった、または期間内の会話が開いた・変えたもの（終了したものを除く）。A・B・Cは対象の外のActionにも対応づけ、そう表示します。
- Dが複数のActionに一致した会話は「曖昧」とし、段階1で生成AIに選ばせます。
- どれにも対応しない会話で、作業フォルダの名前が終了したActionの `repositories`（なければtitle。titleで比べるのは `_` か `-` を含む名前だけ）に一致したものは「続き」とします。段階1では、そのActionを再開せず、新しいActionの候補にします。
- A(実行)だけの手がかりは、レポートに「弱い」と示します。
- 会話ごとに「会話の要点」（本人の発言、各ターンの最後の回答、ツール実行、開いたノート、commitなどの事実）をJSONで作り、作り直せるcacheとして `<cache_root>/digests/` に置きます。会話の内容のSHA-256・設定・このCLIの版が変わったら作り直します。消してもかまいません。`digests.cache: false` なら保存せず、毎回作ります。
- 本人の発言の判定：Claude Codeは `turnOrigin` が `human` 以外の発言（別のセッションからの依頼など）、sidechain、引数のないスラッシュコマンド、アプリが書いた行を除きます。`turnOrigin` のない古い記録は確度を1段下げて含めます。Codexは、アプリが足すブロック（`<external_…>`・`<user_action>` など）だけの発言を除きます。貼り付け（`<pasted_content>`）は本人の発言に含めます。
- 根拠ID：`<アプリ>/<source_id>/<セッションID>@<展開した後の内容のSHA-256の先頭12桁>#L<行>`。Codexが `.jsonl` を `.jsonl.zst` に圧縮しても、アプリの保存場所から読んでもアーカイブから読んでも、同じ内容なら同じIDです。`app` だけで読む場合、アプリが後で会話を消したり書き足したりすると、古いIDの内容は確かめられなくなります。後から確かめたいなら `auto` にします。

### 3.2. AIの日記を作る

ノートの形は[生成するノートの仕様](docs/reference/generated-notes_ja.md#aiの日記aidaily)を参照してください。

```shell
tkn-genai-chat-note ai-dailies build --dry-run
tkn-genai-chat-note ai-dailies build
tkn-genai-chat-note ai-dailies build --date 2026-11-06 --days 7
```

`chat_sources` の会話から、生成AIの作業をAIの側から記録する日記（AIの日記）を、現地の日付ごと（`notes.ai_dailies` の `dir` や `filename` に `{agent}` を含めた場合は日付×生成AIエージェントごと。例：`{date:%Y%m%d} {agent}.md`）に `notes.ai_dailies` へ作ります。既定は前日の1日分です。`--date` は最後の日、`--days` はそこから遡る日数、`--agent` はエージェント別モードで対象を絞る指定です。主な読み手はAI（次の作業をするAIと、週の振り返り）で、本人のDailyとは分けます。

既定では、設定した生成AIに当日の会話を渡し、作業中のつまずき、訂正・拒否、本人の判断基準、持ち越しを抽出します。レビューなどのサブ呼び出しは、作業フォルダ・対応Action・時間帯から親作業にまとめます。生成AIが書く本文は固定5節・2,000文字以内です。各項目には当日会話の根拠を付け、本人の引用は元の発言と照合します。

`--days` は古い日から進み、前日分の持ち越しと未解決のつまずきを翌日の参考にします（エージェント別モードではエージェントごとに独立して連鎖します）。`notes.ai_memories.dir` を設定すると、記憶の仮置き場から、対象日より前に締まった週までの候補・傾向の題も使います。参考情報は合計3,000文字までです。対応Actionは、まず全件のtitle・status・`description` を並べ、残りに、次に行うこと（`nextStep`）、Goalの先頭6行（`description` のないActionを先に）、Log・Notesの最後の5行の順で入る分だけを足します。多い日は、全件が入るように `description` を短く切ります。前日のつまずきや記憶の題が長い日も、この全件分の場所を先に取ります（3分の2まで。titleとstatusはこれを超えても入れます）。`nextStep` は今の値しか残らないので、終了したActionと、Actionの更新日が日記の日付より後のときは使いません。

接続先はエージェント別設定 `processes.ai_dailies.agent_profiles.<agent>`、未設定時は `processes.ai_dailies.genai_profile`、省略時は `generation.genai_profile` です。`--profile`・`--model`・`--reasoning-effort` でその実行だけ変更できます（`--profile` は `agent_profiles` より優先します）。`--dry-run` も同じモデルを呼び出します。`--no-cache` は日記の生成キャッシュを無効にします。

`--no-ai` または `processes.ai_dailies.use_ai: false` を指定すると、段階2aの一覧と数え上げを作ります。

- 今日やったこと：その日の会話ごとに、時刻・アプリ・タイトル・作業フォルダ・本人の発言の数・対応づいたAction（[3.1節](#31-会話とactionを対応づける試行)の手がかりA〜D）・根拠（`<アプリ名> <セッションID>`）。手がかりDと「続き」は、その会話の日付の時点のActionから選びます。その会話より後に作られ、着手もされていない（`created` と `started` の早い方が会話の日より後の）Actionは選ばず、今は終了していても、`completed` が会話の日以後のActionは、その日は進行中だったとして選びます（`actions link` は今の状態で選びます）。
- うまくいかなかったこと：数え上げ。読む・探す・一覧の回数、読み込みの失敗（種類ごと）、同じ検索の繰り返し、3回以上読んだファイル、広すぎる走査（深さを限らない一覧・検索、とても大きな結果）、本人の拒否、本人の訂正らしい発言（語句で拾った候補）、Actionの規則（その日に始まり作業をした会話のうち、作業の前にActionを読んだ数と、ActionのLog・Notesにその会話を根拠にした行がある数）、数の多い会話（3件まで）。
- その日の本人のDaily（`notes.dailies`）があれば、リンクします。本人のDailyには書き込みません。

#### 記憶に残したこと

各AIの記憶の変更を日記に載せるには、設定の直下に次のように書きます（設定の版は `13.0.0`）。既定の `memory_sources: {}` では記憶を読みません。

```yaml
memory_sources:
  claude-projects:
    app: claude-code
    root: ~/.claude/projects/*/memory
    include: ["*.md"]
  codex:
    app: codex
    root: ~/.codex/memories
    exclude: [".git"]
  codex-v2:
    app: codex
    root: ~/.codex/memories_v2
```

取得元ごとに名前を付け、`app` と `root` を指定します。`root` は `~`、設定ファイルからの相対パス、フォルダ名のワイルドカードに対応します。各フォルダの下を再帰的に調べ、`include`（既定は `["*.md"]`）に合うファイル名を選びます。`exclude`（既定は `[".git"]`）に合うファイルやフォルダは除きます。配下のジャンクションやシンボリックリンクはたどりません。同じファイルを複数の取得元に含めず、出力先やcacheは記憶のフォルダと分けてください。

変更があるときだけ、「持ち越し」の後に `## 記憶に残したこと` を付けます。例えば `- 足した「テストの手順」［sample］：一時フォルダを使う（Claude Code <会話ID>）` のように、同じ日の同じファイルを1行にまとめます。会話の根拠があるものを優先し、10件を超えると「ほかN件」と表示します。個別の日記ではそのAIの分だけ、まとめた日記ではAI名を添えて載せます。`--no-ai` でも同じです。この節は本人が編集した後も本文の字数に含めません。記憶から読み取った情報は日記を生成するAIには渡しません。週の振り返りでは、この節と日別の変更記録を材料にできます。

初回は既存ファイルを追加扱いせず、過去の日はClaude Codeの会話で成功を確認できる編集だけを「変えた」とします。以後は前回との差を調べ、追加・変更は原則としてファイルの更新日、削除など日付が分からないものは原則として実行の前日に記録します。当日分は翌日以降に確定します。観測の間だけ存在したファイルなど、差が残らない変更は復元できません。

`processes.data_root/ai-dailies/memory/` に、本文を含まない前回の状態と日付・AI別の全件のJSONを保存します。実行が抜けた日や会話がない日も差を記録します。Claude Codeの会話を読み切れなかった場合は、Claude Codeの分だけ確定を保留し、復旧後の実行で再照合します。確定済みの日は再実行しても記録を変えません。`--dry-run` では実行ごとのstateの下にだけプレビューを作ります。

#### 書き方の決まり

- 書くのは、終わった日だけです（今日の分は `--dry-run` で見るだけ）。会話のない日は作りません。
- 新しいノートは作ります。このCLIが前に書いたままのノートは、作り直します（`noteId`・`created` は変えません）。本人が変えたノートは作り直さず、まだ書いていない会話だけを `## 追加（<日時>）` として末尾に足します（Frontmatterは `updated` の行だけを変え、BOMと改行コードは元のまま）。
- 本人が変えたノートで、最後の変更から30分以内のものは、次の実行に回します（終了コード2）。書く直前にもう一度読み、計画したときから変わっていれば計画し直します。ほかのプログラムが開いていて置き換えられないノートも、待って再試行せず、次の実行に回します。
- このCLIが書いたノートを本人が消した・移したときは、書き直しません。
- 読めない取得元・場所・会話のファイル・一覧できないフォルダがあった実行では、既存のノートを作り直さず（次の実行に回す）、既存の数え上げも置き換えません。作り直したノートから、前に書いた会話が消えないようにするためです。新しいノートの作成と「追加」は行います。
- その日にメッセージがなく、ツールの実行（サブエージェントを含む）だけがあった会話も、その日の会話に数えます。反対に、その日にスラッシュコマンド（`/model`・`/model opus` など）やアプリが書いた行しかなく、本人の依頼もAIの発言・ツールの実行もない会話は、その日の日記にも数え上げにも入れません（数え上げの `withoutAiWork` に会話のIDだけを残します）。時刻のない依頼・発言・ツールの実行がある会話は除きません。除いた結果、会話がなくなった日の既存の日記は消さず、`stale` と報告します。サブエージェントの親の会話のファイルが古くても、親を読みます。
- 同時に1つしか動きません（`processes.state_root/ai-dailies/.lock`）。
- 数え上げは `processes.data_root/ai-dailies/metrics/<西暦>/<日付>.json` に残します（週の振り返りの入力にします）。各ノートを最後に書いた内容は `processes.state_root/ai-dailies/notes.json` に記録し、作り直すか足すかの判断に使います。
- `--dry-run` は、ノートと `processes.data_root` に書かず、下書きと数え上げを `processes.state_root/ai-dailies/<実行ID>/` にだけ書きます。
- 生成の入力、応答、復元した根拠IDと検証結果は `processes.state_root/ai-dailies/<実行ID>/<日付>/`、呼び出しごとの利用量は `ai-dailies/usage/<実行ID>/` に記録します。日記の生成キャッシュは `<cache_root>/ai-dailies/` です。修復を1回試みても契約を満たせない日は終了コード2となり、理由を `report.json` で確認できます。
- Claude Codeの会話をforkや再開すると、前の会話の記録が新しい会話のファイルに写ります。写された記録（前の会話のセッションIDを持つ行）は、前の会話の分として数え、新しい会話には数えません（`actions link` も同じです）。
- タイトルなどに含まれるAPIキーやトークンらしい文字列は伏せます。

### 3.3. 定期実行

```shell
tkn-genai-chat-note scheduled-run --dry-run
tkn-genai-chat-note scheduled-run
```

0.48.0の `scheduled-run` は、各sourceのRawの取得（archiverのアーカイブなら読み取り）と正規化だけを行い、生成AIを呼びません。期間レビューは作りません。AIの日記（`ai-dailies build`）もまだ含めていません。段階1以降、ここに新しい処理を足します。

| Task Schedulerの項目 | 設定例 |
| --- | --- |
| プログラム | インストール済み `tkn-genai-chat-note.exe` の絶対パス |
| 引数 | `scheduled-run --config "C:/path/to/config.yaml"` |
| 開始場所 | 設定で意図した作業ディレクトリ |
| トリガー | 毎日1回（archiverの後。例：archiverが02:00なら04:00） |
| 実行ユーザー | 生成AIの認証を設定したユーザー |
| その他 | 未実行分をすぐ実行、多重実行しない |

[登録スクリプト例](scripts/register-scheduled-task.ps1)は `-WhatIf` で確認できます。CLIのインストールはタスクを登録しません。

### 3.4. 期間レビューを手動で作る

```shell
tkn-genai-chat-note pull
tkn-genai-chat-note review-notes due --dry-run --full-output
tkn-genai-chat-note review-notes due
tkn-genai-chat-note review-notes build --source my-pc --period weekly --date 2026-05-18
tkn-genai-chat-note review-notes validate "C:/path/to/data/reviews/weekly/2026/2026-W21.json"
```

`due` は保存済みの全履歴から締まった期間を探し、まだないレビューを作ります。`build` は指定した期間だけを作ります。どちらも保存済みcatalogを読むので、必要なら先に `pull` してください。上限・保護・再開の詳細は[Review Noteの仕様](docs/reference/review-note-format_ja.md)を参照してください。

### 3.5. 保存・正規化だけを実行する

```shell
tkn-genai-chat-note clone --dry-run
tkn-genai-chat-note clone
tkn-genai-chat-note pull
```

`clone` は初期化・保存・正規化、`pull` は初期化済みの領域の更新です。どちらも生成AIを呼びません。`raw ingest` はRawの保存だけで、archiverが保管している `raw_root` では止まります（取得はarchiverの `capture` で行います）。

### 3.6. 確認する

```shell
tkn-genai-chat-note status
tkn-genai-chat-note provenance validate
tkn-genai-chat-note build-report --no-open
```

`build-report` は保存済みの利用量からHTMLとJSONを作ります。生成AIや価格の検索は行いません。取得できないトークン数・費用は不明として扱います。

### 3.7. 週次の振り返りを作る

週のノートと記憶の形、採否の書き方は[生成するノートの仕様](docs/reference/generated-notes_ja.md#週のノートaidream)を参照してください。

```console
tkn-genai-chat-note ai-dreams build --week 2026-W48 --weeks 4 --dry-run
tkn-genai-chat-note ai-dreams build
```

週を省略すると、設定のタイムゾーンで直近の終了済みISO週が対象です。複数週は古い順に処理します。各エージェントの日記と統合版をまとめ、前週の仮説を当週の日記で検証して、週ごとに1枚のノートを書きます。日記がない週はスキップします。

週のノートには「繰り返したつまずきとその原因」「本人について分かったこと（推測）」「記憶に置いたこと」を残します。既定では週のノートだけを作り、最後の節に短い気づきを書きます。次の設定例は、記憶と仮置き場、各アプリのMemoryの棚卸しも有効にします。既存の設定の各節に項目を足してください。`notes.root` を省く場合は、`ai_memories.dir` と `self_notes` にも絶対パスを使います。

```yaml
schema_version: "13.0.0"
notes:
  ai_memories: {dir: ai-memories}
  dreams:
    self_notes: ["profile/**/*.md"]
    hypothesis_target: profile/me.md
    project_files: []
    reference_files: ["~/.codex/AGENTS.md", "~/.claude/CLAUDE.md", "~/.claude/skills/*/SKILL.md", "C:/path/to/docs/*.md"]
memory_sources:
  claude: {app: claude-code, root: "~/.claude/projects/*/memory"}
  codex: {app: codex, root: "~/.codex/memories"}
processes:
  ai_dreams:
    max_candidates: 5
    max_pending_proposals: 10
    retire_after_weeks: 8
    zero_adoption_weeks_alert: 4
```

- 毎日の `ai-dailies build` が残した変更記録を全件読み、変更されたMemoryの現本文、正本の目次・抜粋、既存の記憶を生成AIに渡します。送信してよいファイルだけを指定してください。`reference_files` と `self_notes` には、絶対パス、ホームからのパス、または `notes.root` からの相対パスでMarkdownのglobを書きます。`instruction_files` の対象は基準フォルダ内だけで、基準フォルダを省くと対象はありません。`memory_sources` を省くと棚卸しはありません。
- `notes.dreams.hypothesis_target` は、本人についての仮説を認めたときの置き場所です。仮説の記憶の `proposedTarget` にそのまま書きます。ノートの基準フォルダからの相対パスか、置き場所の呼び名を1行で書きます。既定は「本人についてのノート」です。
- `notes.dreams.project_files` の既定は空です。送信してよい場合だけ、例えば `["AGENTS.md", "CLAUDE.md", "README.md", "docs/**/*.md"]` を指定します。Claude Codeの会話記録から元の作業フォルダを一意に確認でき、今も存在するときだけ、その直下を起点に相対globで該当プロジェクトのMarkdownを探します。
- `AI Memory Staging.md` に、採否待ちの候補・仮説、観察中の傾向、事実が並びます。1件1ファイルで、配り先と採否を[Frontmatterに記録](docs/reference/data-contract.md#weekly-reflections-and-memory-notes)します。週のノートには変更へのリンク、短い説明、候補の配り先、区分別の件数を載せます。仮置き場が100行を超えたら全件を残して警告します。棚卸しから作った記憶の「根拠」には元のMemoryのエージェント・プロジェクト（不明なら取得元）・名前と、変更記録にある会話IDを載せます。採否を付けても以前の週の記録は変わりません。
- 新規候補は週5件、未決10件までです。未決候補があり、記憶を出力した直近4週に採用も却下もないときだけ警告します。8週根拠が増えなかった事実・傾向は仮置き場から外し、ファイルを残します。本人が本文を直した記憶には根拠リンクと更新日時だけを反映します。
- `--no-memories` と旧名 `--no-proposals` は週のノートだけを作ります。記憶を定期生成するときは、この引数を外します。`--no-raw-drilldown` は原文照会を省きます。生成は週4回までで、`--no-cache` は週次応答のcacheの読み書きを止めます。
- `--fresh` は1週ずつ（`--weeks` なし）使い、作り直す週がこれまでに追加した記憶のうち、処理が書いたまま本人が本文もFrontmatterも直しておらず、採否待ち（`open`）で、後の週が触れていないものを外してから、日記から記憶を作り直します。外した記憶は生成AIに見せず、重複の照合にも使わないので、作り直しの結果は前の記憶に吸収されません。dry-runでは外す予定を `report.json` の `wouldRemoveMemories` に、本番では外した記憶を `removedMemories` に載せます。本番では外した記憶のファイルを消し、控えを `processes.state_root/ai-dreams/removed/` に残します。採否を付けた記憶、本人が直した記憶、ほかの週の記憶は残ります。
- `--profile <名前>` は、その実行だけ `genai_profiles` の別のプロファイルで週の振り返りを作ります。`processes.ai_dreams.genai_profile` より優先します。モデルごとの違いを見るときは、`--fresh --dry-run` とプロファイルを替えて実行し、プレビューを比べます。
- `--dry-run` はノートを変えず、`processes.state_root/ai-dreams/<run-id>/notes/` に週と記憶と仮置き場のプレビューを出します。実行フォルダには `report.json`、週別の記録、検証結果も残ります。複数週のプレビューも前週の状態を引き継ぎます。

棚卸しは上から順に最初に当たる区分を採ります。別プロジェクト・取得元の同名・同内容のファイルと更新日時、元フォルダの有無（不明を含む）をCLIが調べます。同じ本文の写しは日時が違っても代表と同じ区分で1件ずつ記録し、記憶はまとめます。週の上限で見送っても週のJSONに理由が残ります。

1. `conflict` は現状や正本と違う手順・名前・状態、依存先の消滅や更新停止、別プロジェクトなどに同名で内容の異なる新版がある古い写しです。
2. `inference` は本人の性格・好み・考え方について、少ない事例からAIが一般化し、発言の引用も本人の確認もないものです。発言そのものや本人が決めた規則は除きます。
3. `already` は正本（指示書・Skill・共通規約・プロジェクト文書・本人についてのノート）どおりに行動すれば記憶と同じ判断や操作になるものです。例・コマンドの細部・経緯だけの差は問いません。Actionでの確認だけで足りるのは、特定の作業の決定・経過しか含まない場合です。
4. `action-gap` はその決定・経過だけの記憶で、対応するActionを確認しても記録が見つからないものです。確認できなければこの区分を避け、確認範囲を理由に残します。
5. `app-only` は役に立っても、そのAIアプリにしかないツール・拡張・公開や共有の機能・セッションや保存場所・一時障害の注意、記憶の索引や仕組みの説明です。1つのAIで観察したWindows・シェル・Git・エディター・外部サービスや共通のCLIの注意は除きます。
6. `share` は正本にない点で行動が変わる場合です。正本と照合してもなお決められない場合に限って共有側に寄せ、確認できた点、欠けている点や未確認の範囲、配り先案を残します。

旧Actionブロックや台帳は読み書きしません。未決のものは本人が根拠と変更案を記憶に転記し、重複がないことを確かめてから古いブロックを整理してください。

### 3.8. 記憶の採否を決める（Skill `review-ai-memories`）

[skills/review-ai-memories/](skills/review-ai-memories/) は、3.7節の週次の振り返りが作った記憶の採否を、AIエージェントとの会話で決めるためのSkillです。Claude CodeやCodexなど、Skillを読めるエージェントで使います。コマンドを自分で打つ必要はありません。

「記憶の採否をしたい」「この仮説は違う」のように頼むと、次のように進みます。

1. AIが、採否待ちの候補と仮説を一覧にします。
2. 1件ずつ、内容、根拠（日記や会話）が支えている所といない所、配り先の案を示します。
3. 本人が、採る・却下する・保留するを決めます。採るときは、書く先と文面を先に確かめます。
4. AIが、認められた文面を指示書やSkillなどに書き、採否・書いた先・決めた理由を記憶のノートに記録します。保留なら何も変えません。

次の `ai-dreams build` が採否を読み、採った・却下した記憶を仮置き場から外します。それまでは仮置き場に残って見えます。

- 扱うのは、このCLIが作る記憶だけです。ほかの道具が作業フォルダなどに置いた記憶には使いません。
- 記憶のフォルダは、設定の `notes.ai_memories.dir` から分かります。別の場所は、頼むときに伝えてください。仮説を採ったときに書く先は `notes.dreams.hypothesis_target` で変わります。指示書など、ほかの配り先の決まりは、エージェントの指示書に書いておくと、それに従います。
- 使い始めるには、`skills/review-ai-memories/` をエージェントのSkillの置き場所（Claude Codeは `~/.claude/skills/`、Codexは `~/.codex/skills/`）に写します。直下の `README.md` は写さなくてかまいません。採否の記録はPython 3.10以上の標準ライブラリだけで動きます。
- 写したSkillは自動では更新されません。CLIを新しくしたら、Skillも写し直してください。

手順は[SKILL.md](skills/review-ai-memories/SKILL.md)、決まりの理由と流れの図は[SkillのREADME](skills/review-ai-memories/README.md)にあります。

## 4. 仕様

- 期間レビューの `--dry-run` は推論・ネットワーク・出力・cache・state・ロックの作成を行いません。週次の `ai-dreams build --dry-run` は推論を行い、stateにプレビューと利用量を保存し、有効なら週次の生成応答をキャッシュします。また `actions link` と `ai-dailies build` の `--dry-run` は、レポート・下書き（`processes.state_root`）、会話の要点のcacheを書きます。`ai-dailies build --dry-run` は日記生成の推論・cache・利用量記録・ロックも使います。ノートとアプリの保存場所・アーカイブには書きません。
- 成功は終了コード0、失敗・保護で処理できない項目ありは1、引数の誤りや上限による未完了（AIの日記を次の実行に回したときを含む）は2、中断は130です。
- 期間レビューの `max_calls` と `runtime_minutes` は、sourceごとの1回の実行に適用します。

### 4.1. CLIの結果表示

すべてのコマンドが、最終結果を標準出力へ返します。通常は1行1項目の `key=value` 一覧、`--json` を付けると1つのJSONです。進捗・警告・診断は標準エラーです。`--full-output` は形式を変えずに、表示する詳細を増やします。機械で読む場合は必ず `--json` を付けてください。

```shell
tkn-genai-chat-note status --json
tkn-genai-chat-note review-notes due --dry-run --json --full-output
```

`--quiet` / `--verbose` は標準エラーのログの量だけを変えます。表示の形式は、TTY・パイプ・リダイレクトで自動では変わりません。詳細は[CLI出力契約](docs/reference/cli-output.md)を参照してください。

### 4.2. tkn-genai-chat-archiverのアーカイブを読む

AIの日記・週の振り返り・`actions link` は、設定の `chat_sources` に書いたアーカイブを読みます。archiverのコマンドや設定ファイルは使いません。`archive` には、archiverの `archive_root` と同じ場所を書いてください。役割の分担、`mode` の選び方、移すときの手順、開けないときの警告は、[archiverとの関係と設定](docs/reference/chat-archiver_ja.md)にまとめています。

次は、`clone`・`pull`・`scheduled-run` などが使うRawの場所（`sources.<id>.raw_root`）の扱いです。

`raw_root` に `.tkn-genai-chat-archive.json` があると、そのフォルダはarchiverが保管するRawのアーカイブとして扱い、このCLIは読むだけにします。

- アーカイブの所有マーカーの `profile` が `codex`、`sourceId` が設定のsource IDと一致しなければ、何も書かずに止まります。
- 確定したmanifest（`manifests/*.jsonl`）だけを読み、相対パスごとの最新の版を使います。使う前に、保存ファイルと展開後の内容のサイズ・SHA-256を照合します。
- Codexが圧縮した `.jsonl.zst` も読みます。同じ内容の `x.jsonl` と `x.jsonl.zst` は1つの会話として扱います。
- `raw_root` には何も書きません。取り込みの新しさは、アーカイブを最後に更新した時点までです。

詳細は[Data contract](docs/reference/data-contract.md#archive-managed-raw)を参照してください。

### 4.3. 文書の一覧

- [生成するノートの仕様](docs/reference/generated-notes_ja.md)：AIの日記・週のノート・記憶の形と、書き換え・採否の決まり
- [Skill `review-ai-memories`](skills/review-ai-memories/README.md)：記憶の採否を会話で決める手順と、その理由
- [tkn-genai-chat-archiverとの関係と設定](docs/reference/chat-archiver_ja.md)
- [設計案：役割の作り替え](docs/design/role-redesign_ja.md)
- [Review Note仕様（日本語）](docs/reference/review-note-format_ja.md)
- [Review Note contract（English）](docs/reference/review-note-format.md)
- [Data contract](docs/reference/data-contract.md)
- [変更履歴](CHANGELOG.md)

## 5. 開発・検証

```shell
uv sync --group dev
uv run python -m pytest
uv run python -m ruff check .
uv run python -m mypy src/tkn_genai_chat_note
uv build
```

テストは一時ディレクトリと合成データを使います。実データや実モデルでの品質の評価は別に行ってください。
