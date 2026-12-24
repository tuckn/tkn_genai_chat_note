# review-ai-memories — 週の振り返りが作った記憶の採否を決め、採ったものを正本へ配る

`tkn-genai-chat-note` の週の振り返り（`ai-dreams build`）が置いた記憶（type `aiMemory`）のうち、採否待ちの候補と、本人についての仮説を、会話の中で本人と1件ずつ見るSkill。
採ったものは正本（指示書・Skill・本人についてのノート・作業の記録など）へ書き、記憶のFrontmatterに採否と配り先を記録する。

このファイルは、Skillを読む・直す人のための説明で、エージェントの置き場所へ写す必要はない。
AIが従う手順は [SKILL.md](SKILL.md) と `references/` にある。使い始め方は、[リポジトリのREADME](../../README.md#38-記憶の採否を決めるskill-review-ai-memories)にある。

## 決まりの理由

- 採否をCLIのコマンドにせず、Skillにしたのは、根拠を読む・文面を本人と決める・配り先の決まりに従うことが、決まった形の処理にならないため。決まった形の処理（一覧と、採否の記録）だけを `scripts/memory_notes.py` に分けた。
- 採否の記録をスクリプトで行うのは、変えてよいのがFrontmatterの5項目だけで、本文・`noteId`・`created`・ファイル名・根拠を変えないことを、AIの手作業に任せないため。同じファイルへ上書きするのは、同期フォルダで置き換えると、ファイルの作成日時が失われるため。
- 採ったときも、却下したときも、本人が決めた理由を `decisionReason` に残す。採否・理由・根拠を1つのノートで読めるように、別の台帳は作らない。
- 傾向（`tendency`）と事実（`fact`）は、CLIが観察を続け、古くなれば仮置き場から外すので、既定では対象にしない。
- 扱うのは、このCLIが作る記憶だけにする。Skillが前提にするノートの形と、それを書くCLIを、同じcommitで直せるようにするため。
- 記憶の形の正本は、[generated-notes_ja.md](../../docs/reference/generated-notes_ja.md) と [data-contract.md](../../docs/reference/data-contract.md) である。`references/memory-note.md` は、Skillが読む所と書く所だけを写したもの。形を変えたら、`references/memory-note.md` と `scripts/memory_notes.py` も同じ変更で直す。

## 流れ

図の枠は、推論するもの（AI）と、推論しないもの（スクリプト）と、データを分ける。

```mermaid
sequenceDiagram
    actor U as 本人
    box rgba(255, 88, 0, 0.12) 推論する
        participant A as AIエージェント
    end
    box rgba(0, 160, 80, 0.10) 推論しない
        participant S as scripts/memory_notes.py
    end
    box rgba(0, 120, 255, 0.10) データ
        participant M as 記憶のフォルダ
        participant D as 根拠（AIの日記・会話ログ・元のMemory）
        participant T as 正本（指示書・Skill・本人についてのノートなど）
    end
    U->>A: 記憶の採否をしたい
    A->>S: list
    S->>M: Frontmatterと仮置き場を読む
    S-->>A: openの候補・仮説、仮置き場とのずれ
    A-->>U: 件数と題の一覧
    loop 1件ずつ
        A->>M: 記憶の全文を読む
        A->>D: 根拠を確かめる
        A->>T: 配り先の今の記述を読む
        A-->>U: 内容・根拠・配り先の案
        alt 採る
            U-->>A: 採る（理由）
            A->>D: まだ確かめていない根拠を確かめる
            A-->>U: 書く先と文面の案
            U-->>A: 文面を認める
            A->>T: 認められた文面を書き、読み直す
            A->>S: decide --adopt --applied-to --reason（dry-run → --write）
            S->>M: Frontmatterの採否の項目だけを書き換える
        else 却下する
            U-->>A: 却下する（理由）
            A->>S: decide --reject --reason（dry-run → --write）
            S->>M: Frontmatterの採否の項目だけを書き換える
        else 保留する
            Note over A,M: 何も書かない（open のまま）
        end
    end
    A-->>U: 採否と書いた先（仮置き場は、CLIの次の実行で更新）
```

## 依存するもの

| 依存するもの | 種類・場所 | 使う処理 | ないとき |
| --- | --- | --- | --- |
| `uv` か `python`（3.10以上） | CLI | `scripts/memory_notes.py` を流す（標準ライブラリだけ） | `uv` がなければ `python` で流す。どちらもなければ、止めて伝える |
| CLIの設定 | `~/.tkn/genai_chat_note/config.yaml`。読める版は `SKILL.md` の `metadata` | 記憶・日記のフォルダを知る | 利用者の指示書の置き場所か、本人が言った場所を使う |
| 記憶のフォルダと仮置き場 | `notes.ai_memories.dir`。`ai-dreams build` が作る | 採否待ちの記憶の一覧、採否の記録 | フォルダがなければ、止めて伝える。仮置き場だけがないときは、ノートのFrontmatterから一覧を出す |
| AIの日記・会話ログ・元のMemory | 設定の各フォルダと、各AIのログ | 根拠を確かめる | 確かめられなかったことを本人に伝え、採るかは本人が決める |
| 配り先の指示書 | 配り先のフォルダの `AGENTS.md` など | 正本へ書く | 本人に確かめる。書けなければ、記憶は `open` のままにする |

CLI `tkn-genai-chat-note` そのものは呼ばない。記憶のフォルダを読めるPCなら、CLIを入れていなくても採否できる。

## 確かめ方

リポジトリの直下で `uv run python -m pytest tests/test_review_ai_memories.py` を流す。スクリプトの単体の動作に加え、`ai-dreams build` が書いた記憶をスクリプトで採る・却下し、次の `ai-dreams build` がその採否を読むことを確かめる。
