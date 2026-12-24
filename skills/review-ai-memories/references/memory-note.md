# 記憶のノートの形と、採否の書き方

記憶（type `aiMemory`）のうち、このSkillが読む所と書く所をまとめる。

形の正本は、リポジトリ [tkn_genai_chat_note](https://github.com/tuckn/tkn_genai_chat_note) の `docs/reference/generated-notes_ja.md`（記憶と仮置き場の節）と `docs/reference/data-contract.md`（節「Weekly reflections and memory notes」）である。この資料と食い違いを見つけたら、正本に従い、本人に伝える。ノートのフォルダに独自の決まりがあれば、それも守る。

## 置き場所と仮置き場

- 記憶は、1つのフォルダ（設定 `notes.ai_memories.dir`）の直下に、1件1ファイルで置かれる。年や種類のフォルダはない。
- ファイル名は `yyyyMMddTHHmmss+0900_<題>.md`（時差は設定のタイムゾーン）。作るときに一度だけ決まり、後から変わらない。
- 仮置き場は、同じフォルダの `AI Memory Staging.md`（type `aiMemoryStaging`）。正本に入れる前の記憶の一覧で、すべての記憶の索引ではない。CLIが実行のたびに本文を作り直し、`open` の記憶だけを、候補・仮説・傾向・事実の順に、1件1行（`- [[ファイル名|題]] 説明（週）`）で載せる。手で直しても、次の実行で消える。

## 種類と状態

| `memoryKind` | 置くもの | このSkill |
| --- | --- | --- |
| `candidate` | 正本（指示書・Skill・本人についてのノート・作業の記録など）を変える案。`proposedTarget` に配り先の案、本文に `## 変える案` がある | 採否の対象 |
| `hypothesis` | 本人についてのAIの未確認の推測。`proposedTarget` は、設定 `notes.dreams.hypothesis_target` の値。本人が認めるまで事実として扱わない | 採否の対象 |
| `tendency` | 繰り返し見える傾向（観察中）。同じファイルのまま候補に変わることがある | 本人が名指ししたときだけ |
| `fact` | プロジェクトをまたいで使う事実 | 本人が名指ししたときだけ |

| `memoryStatus` | 意味 | 書く者 |
| --- | --- | --- |
| `open` | 有効・観察中・採否待ち。仮置き場に載る | CLI |
| `adopted` | 本人が採り、正本へ配った | このSkill（か本人） |
| `rejected` | 本人が却下した。CLIは同じ内容を出し直さない | このSkill（か本人） |
| `retired` | 古い・解消した・反証された。仮置き場から外しただけで、本体は残る | CLIか本人。このSkillは書かない |

## Frontmatter

項目はこの順に並ぶ。「読む」は示す・確かめるために読む項目、「書く」は採否のときにスクリプトが書き換える項目である。ほかは変えない。

| 項目 | 例 | このSkill |
| --- | --- | --- |
| `type` | `aiMemory` | 読む（違えば扱わない） |
| `schemaVersion` | `"1.0.0"` | |
| `title` | `"Lookup order"` | 読む |
| `description` | `"Two catalogs use the same filename."` | 読む |
| `tags` | `[]` | |
| `memoryKind` | `candidate` | 読む |
| `memoryStatus` | `open` | 読む・書く |
| `agents` | `["Claude Code"]` | 読む |
| `aiDailies` | `["[[20261207 Claude Code]]"]` | 読む（根拠の日記） |
| `aiDreams` | `["[[2026-W50 AI]]"]` | 読む（出た週のノート） |
| `chatLogs` | `["Claude Code <会話のID>"]` | 読む（根拠の会話） |
| `proposedTarget` | `"AGENTS.md"` | 読む（配り先の案。候補と仮説にだけ値がある） |
| `appliedTo` | `[]` | 書く（採ったとき） |
| `decidedAt` | （空） | 書く |
| `decisionReason` | （空） | 書く（採ったとき・却下したとき） |
| `generator` | `"tkn-genai-chat-note (<モデル>)"` | |
| `reviewStatus` | `unreviewed` | 変えない（内容の確認の印で、採否と別に扱う） |
| `created` | `"2026-12-14T06:00:00+09:00"` | 変えない |
| `updated` | `"2026-12-14T06:00:00+09:00"` | 書く |
| `noteId` | `"c8225a62-…"` | 変えない |

## 本文

結論を先に書き、次の順に並ぶ。中身のない節は置かれない（`## 結論` と `## 根拠` は必ずある）。

- `## 結論`：記憶の中身。候補は何をどこにどう変えるか、仮説は「未確認の推測。」と断った推測、傾向・事実は観察・事実。
- `## 背景`：どんな場面の話か、今の正本や運用に何があり何がないか。
- `## 課題`：今のままだと何が起き、なぜ起きるか。
- `## 論点`：採否の前に確かめること（未確認の点、根拠が支えていない所、配り先が今もあるか）。本人に示すときは、ここから確かめる。
- `## 変える案`：候補にだけある。`<配り先の案> — <変える内容と狙い>`。
- `## 根拠`：結論を支える説明と、元の日記へのリンク、会話（`<アプリ名> <会話のID>`）、元のMemoryの行（`Memory <日付> <AI> / <プロジェクト> / <名前>`）。

2026-12-15までに作られた記憶は、`## 内容`（今の `## 結論` に当たる）・`## 根拠`・`## 変える案` の形のままである。CLIが本文を書き直すまで、その形で読む。

本文は変えない。本人やSkillが本文を変えた記憶を、CLIは直さなくなる。

### 根拠のたどり方

| 根拠の書き方 | どこにあるか |
| --- | --- |
| `[[20261207 Claude Code]]`（日記） | 設定 `notes.ai_dailies` の `dir`・`filename` が決める場所の、リンクの名前のファイル（`dir` には年などの置き換えが入ることがある） |
| `[[2026-W50 AI]]`（週のノート） | 設定 `notes.ai_dreams` の `dir`・`filename` が決める場所の、リンクの名前のファイル |
| `Claude Code <会話のID>`・`Codex <会話のID>`（会話） | 過去の会話を検索するSkillがあれば、IDで引く。なければ、各AIの会話ログ（Claude Codeは `~/.claude/projects/<プロジェクト>/<ID>.jsonl`、Codexは `~/.codex/sessions/<年>/<月>/<日>/rollout-<日時>-<ID>.jsonl`） |
| `Memory <日付> <AI> / <プロジェクト> / <名前>`（各AIのMemory） | 設定の `memory_sources` にある場所（Claude Codeは `~/.claude/projects/<プロジェクト>/memory/<名前>.md`、Codexは `~/.codex/memories/`）。その後に消されたMemoryは、残っていない |

読めなかった根拠は、読めなかったと本人に伝える。記憶や要約から補わない。

## 採否の書き方

採ったとき（正本へ書いた後）：

```yaml
memoryStatus: adopted
appliedTo: ["example-repo docs/development.md「テスト」"]
decidedAt: "2026-12-15T09:00:00+09:00"
decisionReason: "どのPCの作業でも、同じ間違いが起きるため。"
updated: "2026-12-15T09:00:00+09:00"
```

却下したとき：

```yaml
memoryStatus: rejected
appliedTo: []
decidedAt: "2026-12-15T09:00:00+09:00"
decisionReason: "1台のPCだけの事情で、共通の決まりにしない。"
updated: "2026-12-15T09:00:00+09:00"
```

- `decidedAt` は、本人が決めた日時。時差付きのISO 8601を、二重引用符で囲む。
- `updated` は、ノートを書き換えた日時。
- `decisionReason` は、本人がそう決めた理由（1行、200字まで）。採ったときも、却下したときも書く。
- 採否の台帳は、ほかに持たない。CLIは実行のたびに、このフォルダのノートから採否を読む。
- 保留は、何も書かない（`open` のまま）。

### `appliedTo` の書き方

実際に書いた先を、配り先ごとに1つの文字列で書く。案（`proposedTarget`）を写さず、書いた結果を書く。

- 形：`<置き場の名前> <その中の相対パス>「<節の見出し>」`。節がなければ、見出しを省く。
- 置き場の名前は、リポジトリかフォルダの名前。そのフォルダの指示書やREADMEが名乗る名前があれば、それを使う。
- 絶対パスは書かない（スクリプトが止める）。
- 例：
  - `example-repo AGENTS.md「テスト」`
  - `example-skills skills/draw-figures/SKILL.md「素材と照合する」`
  - `notes profile/me.md「AIとの進め方」`

## CLIとの分担

- CLI（`ai-dreams build`）は、記憶を作り、`open` の記憶だけを直す。`adopted`・`rejected` の記憶は、同じ内容を出し直さないために読むだけである。
- CLIは、指示書・Skill・仕様・作業の記録・本人についてのノートを書き換えない。配るのは、このSkillの会話の中だけである。
- 週のノート（type `aiDream`）は、その週の記録で、採否が決まっても書き換えない。
