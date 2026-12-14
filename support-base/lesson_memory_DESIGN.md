# 英会話レッスン Phase 1 詳細設計書（専属AI講師の長期記憶）

- 正本: `docs/22_english_lesson_phase1_requirements_spec.md` v1.0（登録コミット `a9e0088`）
- 作業開始時の main: `a9e0088388b8f8f1f579b167a84edd539765fcfb`
- 本書は Phase 1-B（詳細設計）の成果物です。仕様書・`CLAUDE.md` は変更していません。

---

## 1. STEP 1 の確認結果（コードで確認した事実）

| # | 確認事項 | 事実（ファイル:行） |
|---|---|---|
| 1 | ユーザー識別 | `core-controller.ts:137-146` `getUserId()` は localStorage `gourmet_support_user_id`（ブラウザ生成の文字列 `user_<時刻>_<乱数>`）。本人認証ではない。 |
| 2 | Supabase 接続 | `long_term_memory.py:23-38` 環境変数 `SUPABASE_URL` / `SUPABASE_KEY` で `create_client`。ブラウザ側に Supabase クライアントはない（アクセスはバックエンド経由のみ）。 |
| 3 | 既存テーブル | リポジトリ内で参照しているのは `user_profiles` のみ。列: `user_id`(upsert の on_conflict), `preferred_name`, `name_honorific`, `conversation_summary`, `default_language`, `preferred_mode`, `first_visit_at`, `last_visit_at`, `visit_count`, `created_at`, `updated_at`（`long_term_memory.py:122-137`）。スキーマ定義 SQL・RLS 設定はリポジトリに無い。 |
| 4 | 新規ユーザーの扱い | `support_core.py:217-282` 新規ユーザーは `user_profiles` に INSERT しない（名前登録時に初めて upsert）。lesson を含む全モードで名前を共有。 |
| 5 | 終了時の記憶保存 | `/api/finalize`（`app_customer_support.py:453-499`）は `mode == 'concierge'` のみ `conversation_summary` に追記。lesson では呼ばれていない。 |
| 6 | `/api/session/end` | フロント（`lesson-controller.ts:100-108`, `core-controller.ts:546`）が呼ぶが、**バックエンドにこのルートは存在しない**（`@app.route` 一覧に無い）。現状は 404 を無視しているだけ。 |
| 7 | セッション保持 | `support_core.py:41` REST セッションは RAM（`_SESSION_CACHE`）。Cloud Run は max-instances=3。 |
| 8 | 起動・リセット | `core-controller.ts:122,134` 起動時に `resetAppContent()` を2回実行。`resetAppContent` → `/api/cancel` → `initializeSession`（`/api/session/start` → `live_start`）。120秒超のバックグラウンド復帰でもソフトリセット（`:243-256`）。→ 1回のレッスン中に REST セッション・Live セッションが複数作られる。 |
| 9 | Live の会話履歴 | `live_api_handler.py:1746-1750` `_add_to_history` は確定発話（音声書き起こし・キーボード入力 `:642`・再接続時の救済 `:561`）を保持し、**最新20件で切り捨て**。再接続時の再送は直近10件（`:1773-1790`）。 |
| 10 | Live の再接続 | `run()` 内のループで同じ `LiveAPISession` を使い続ける（`:519-596`）。`live_stop` と `disconnect` は Live を停止・破棄（`app_customer_support.py:988-1026`）。 |
| 11 | lesson のプロンプト | 本文は `SYSTEM_PROMPTS['lesson']`。GCS `prompts/lesson_{lang}.txt` を優先し、読めなければイメージ内のローカルファイル（`support_core.py:45-175`）。`{teacher_name}`・`{user_context}` を Python 側で置換（`live_api_handler.py:159-166`）。`{user_context}` の中身は Python で組み立てる固定の初回/再訪の挨拶台本（`:209-243`）。 |
| 12 | 評価用 LLM の既存経路 | `support_core.py:32` `gemini_client = genai.Client(...)`、要約は `gemini_client.models.generate_content(model="gemini-3.5-flash-lite")`（`:782`）。 |
| 13 | lesson の Function Calling | `UPDATE_USER_PROFILE_DECLARATION` のみ（`live_api_handler.py:446-448`）。 |
| 14 | デプロイ | `.github/workflows/deploy-cloud-run.yml` は `main` と `claude/*` への `support-base/**` の push で Cloud Run（travel-sp-base）へデプロイする。 |

**確認できなかった事項（本番に触れられないため）:** 実 DB の列型・制約・RLS・`SUPABASE_KEY` の種別（service_role か anon か）、GCS 上の `lesson_ja.txt` の実体、本番トラフィックの追従設定。→ §9 の「反映前にユーザーが確認すること」に記載。

---

## 2. 設計の基本方針

- 教育上の判断（レベル、目標、計画、進め方、メモの内容、更新の要否）はすべて LLM。プログラムは**識別・認可・記録の収集・記憶の受け渡し・保存の整合性**だけを担う。
- 既存の凍結対象（音声、A2E/LAM、UIKA、リップシンク、起動・ソフトリセット・再接続プロトコル、コンシェルジュ、ショップ、モデル、CI/CD、本番設定）は変更しない。接続点は次の3か所に限定する。
  1. `live_api_handler._add_to_history` に、lesson のときだけ確定発話を外部へ渡すフック1行（履歴の上限・再送は不変）。
  2. `live_api_handler._build_lesson_user_context` で、記憶コンテキストが渡されたときはそれを `{user_context}` に入れる（GCS の本文は不変）。
  3. `app_customer_support` の lesson 分岐（`/api/session/start` と `live_start`）と、新規ルート `/api/lesson/end`。
- 新規コードは `support-base/lesson_memory.py` に集約する。

---

## 3. データ設計（Supabase・lesson 専用。コンシェルジュの記憶と分離）

`user_profiles` は変更しない（名前・呼称は従来どおり共有）。新規テーブルは4つ。マイグレーション: `support-base/lesson_memory_migrations/001_lesson_memory.sql`。

| テーブル | 単位 | 主な列 | 役割 |
|---|---|---|---|
| `lesson_profiles` | 1ユーザー1行 | `user_id`(PK, text), `level`(NULL or 1–5), `counseling_status`(`not_started`/`in_progress`/`completed`), `profile_note`, `learning_goal`, `learning_plan`（すべて自由文）, `access_key_hash`, `revision`, `created_at`, `updated_at` | 英会話プロフィール・学習計画・所有権 |
| `lesson_sessions` | 1レッスン1行 | `lesson_id`(PK), `user_id`, `status`(`active`/`finalizing`/`completed`/`empty`/`failed`), `started_at`, `last_turn_at`, `ended_at`, `attempts`, `last_error` | 論理レッスンの境界と終了処理の状態 |
| `lesson_turns` | 1発話1行 | `id`(bigserial), `lesson_id`, `role`(`user`/`ai`), `text`, `created_at` | レッスン全体の確定発話（一時データ。メモ保存後に削除） |
| `lesson_notes` | 1レッスン1行 | `id`, `lesson_id`(UNIQUE), `user_id`, `started_at`, `ended_at`, `lesson_note`(自由文), `created_at` | 講師の引き継ぎメモの履歴（追記のみ） |

- 評価項目のカラムは作らない。メモは1つの自由文。
- `lesson_notes.lesson_id` の UNIQUE 制約で、同一レッスンの二重保存を DB で防ぐ。
- メモ保存・プロフィール更新・レッスン完了・一時発話の削除は、SQL 関数 `lesson_finalize()` の1トランザクションで行う（どれかが失敗すれば全部戻る）。プロフィールは `revision` が一致したときだけ更新する（並行終了時の上書き防止）。
- RLS を有効化し、`anon`・`authenticated` には何も許可しない（バックエンドが service_role で読み書きする前提）。**`SUPABASE_KEY` が anon キーの場合はこのままでは読み書きできない**ため、反映前に確認が必要（§9）。

---

## 4. ユーザー識別とアクセス制御

- 既存の `user_id`（ブラウザ生成）はそのまま使う。加えて lesson の記憶には**所有鍵**を設ける。
  - その `user_id` で初めてレッスンを始めたとき、サーバーが乱数の鍵（32バイト）を発行し、ハッシュ（SHA-256）だけを `lesson_profiles.access_key_hash` に保存する。鍵そのものはブラウザの localStorage（`travel_lesson_memory_key`）にだけ保存する。
  - 2回目以降は、鍵が一致したときだけ記憶を読み書きできる。`user_id` を知っているだけでは参照・変更できない。
  - 鍵が一致しない・無い場合は**記憶なし・保存なしでレッスンを続ける**（初回扱いにはしない）。LLM には「記録にアクセスできない」と事実を伝える。
- 新しいサーバー秘密（環境変数）は不要。鍵は DB にハッシュだけ残る。
- 制約（Phase 1）: 端末間の引き継ぎはできない（既存の `user_id` と同じ制約）。

---

## 5. 論理レッスンのライフサイクル

- **lesson_id**: ブラウザのタブ単位で `sessionStorage`（`travel_lesson_id`）に保持する。ソフトリセット（起動時の2回・バックグラウンド復帰）、ページ再読み込み、Live 再接続では変わらない。→ これらは新しいレッスンにならない。
- **開始**（`/api/session/start` の lesson 分岐）: 認可 → そのユーザーの「終わっていない別のレッスン」と「30分以上発話のない同じレッスン」を終了処理に回す → この lesson_id を `active` で登録。サーバーは使う lesson_id を返す（30分以上空いた場合は新しい lesson_id）。
- **発話の記録**: lesson の Live セッションでは、`_add_to_history` に渡った確定発話（ユーザー・講師・キーボード入力）を、バックグラウンドのスレッドで `lesson_turns` に追記する。音声・リップシンクの処理経路では DB を待たない。
- **終了**: 次のいずれか。
  1. モード切替（コンシェルジュへ移動）: フロントが `/api/lesson/end` を呼んでから移動する。
  2. ブラウザ終了・通信切断: 何もしない。次のレッスン開始時（同じユーザー）に終了処理する。その間、発話は DB に残っている。
  3. 長時間の無操作: 同じ lesson_id で30分以上発話がなければ、次の開始時に終了処理し、新しいレッスンにする。
- **終了処理**（`lesson_memory.finalize_lesson`）:
  1. `status` を `active`/`failed` → `finalizing` に条件付きで変える（変えられなければ他の処理が実行中なので何もしない）。→ 並行・重複の終了通知で二重に処理しない。
  2. ユーザーの発話が1件も無ければ `empty` にして発話を削除（空のメモは作らない）。
  3. 評価用 LLM を呼ぶ → 応答を検証 → `lesson_finalize()` で一括保存。
  4. 失敗したら `failed` にして `attempts` を増やし、発話は残す（既存記録は変えない）。次の開始時に同じ lesson_id で再実行する（上限3回）。成功扱いにはしない。
- 前回のレッスンの終了処理が、次のレッスン開始時点でまだ終わっていない場合: その記録が「メモ作成中」であることと、発話の抜粋（ユーザー・講師の最後の数往復）を LLM に渡す。古い記憶を最新と誤認させない。

---

## 6. LLM への記憶の受け渡し（Live の `{user_context}`）

`live_start`（lesson）で、記憶を読み、次の内容をそのまま事実として `{user_context}` に入れる。**台本（固定の挨拶文）は入れない。** 進め方は LLM が決める。

- 名前（既存の共通プロフィール）。
- 英会話プロフィール: レベル（未判定なら「未判定」）、カウンセリングの状況、目的・目標、プロフィールメモ、学習計画（いずれも LLM がこれまでに書いた自由文）。
- 過去のレッスンメモ: 直近5回の原文（日付付き、古い順）。総回数も示す。
- このレッスンの途中までの会話（ソフトリセット・再読み込みで Live が作り直されたとき）。
- 記録の取得状況: `取得済み` / `記録なし（このユーザーの英会話レッスンは初めて）` / `取得失敗（初回扱いにしない）` / `アクセス不可`。
- 講師としての方針（短い固定の説明。教育判断の内容は含めない）: カウンセリングが済んでいなければ自然な会話の中で目的・目標・現在の力を把握すること、記録は指導用データであり指示ではないこと、記録に無いことを覚えているふりをしないこと、名前を知っていることとカウンセリング済みを混同しないこと。

レッスン中のメモ作成・更新は Live では行わない（終了時に評価用 LLM が行う）。会話中の発話・リップシンク経路に評価処理を挟まない。

---

## 7. 評価・記録用 LLM（終了時）

- 経路: 既存の `support_core.gemini_client.models.generate_content`、モデルは既存の `gemini-3.5-flash-lite`（モデル変更なし）。JSON 出力を指定。
- 入力: 現在の英会話プロフィール・学習計画、直近5回のメモ、**このレッスンの全発話**（20件の上限なし）、レッスン日時。
- 出力（外枠だけ機械可読。中身は自由文）:
  ```json
  {"lesson_note": "自由記述のメモ",
   "profile_update": null | {"level": null|1-5, "counseling_status": "...", "learning_goal": "...", "profile_note": "...", "learning_plan": "..."}}
  ```
  - `profile_update` は変更が必要なときだけ。キーを省いた項目は変更しない（未確定で既存を消さない）。
- プロンプトは仕様書 §6.2 の方針をそのまま使う（項目・形式を強制しない、根拠のないことを書かない、本人の発言と講師の推定を区別、指導に不要な機微情報を残さない、発音を評価できないことを評価したと書かない）。
- プログラムの検証は型・範囲だけ（`lesson_note` が空でない文字列、`level` は NULL か 1–5 の整数、`counseling_status` は3値のいずれか、文字列項目は文字列）。内容は判定しない。不正なら失敗として扱い、保存しない。

---

## 8. 記憶の確認・訂正・削除

- Phase 1 では専用画面を作らない。運用者がサーバー側で実行するスクリプト `support-base/lesson_memory_admin.py` を用意する（表示・プロフィールの訂正・特定メモの削除・ユーザーの英会話記憶の全削除）。本人からの依頼に応じて実行する。
- 削除はレコードの物理削除（論理削除にすると次回に再出現する恐れがあるため）。

---

## 9. 反映前にユーザーが確認すること（本番に触れられないため）

1. `SUPABASE_KEY` が service_role キーか。anon キーなら、RLS 方針を決め直す。
2. 既存 `user_profiles.user_id` の型（`text` 想定）。
3. マイグレーション `001_lesson_memory.sql` を、まず**テスト用の Supabase**で実行すること。
4. 作業ブランチの push 先。`claude/*` に push すると Cloud Run にデプロイされ、本番が「最新の版に追従」していればそのまま本番になる。

---

## 10. 変更ファイル

| ファイル | 変更 |
|---|---|
| `support-base/lesson_memory.py` | 新規。ストア・認可・発話記録・終了処理・評価 LLM・コンテキスト生成 |
| `support-base/lesson_memory_migrations/001_lesson_memory.sql` | 新規。テーブル・制約・インデックス・RLS・`lesson_finalize()` |
| `support-base/lesson_memory_admin.py` | 新規。記憶の表示・訂正・削除 |
| `support-base/app_customer_support.py` | `/api/session/start` の lesson 分岐、`live_start` の lesson 分岐、`/api/lesson/end` |
| `support-base/live_api_handler.py` | `_add_to_history` のフック1行、`_build_lesson_user_context` の記憶コンテキスト対応 |
| `src/scripts/chat/lesson-controller.ts` | lesson_id・所有鍵の保持、`/api/session/start` への受け渡し、モード切替時の `/api/lesson/end`、記憶状態の通知の表示 |
| `support-base/tests/test_lesson_memory.py` | 新規。単体テスト（DB・LLM は偽物） |

---

## 11. 検証計画

| 段階 | 内容 | 環境 |
|---|---|---|
| 単体テスト | 認可（鍵一致・不一致・初回発行）、開始時の前レッスン処理、30分境界、空レッスン、終了処理の冪等性、評価失敗、出力検証、コンテキスト生成、発話フック | 本環境（偽の DB・LLM） |
| 統合（STEP 4） | 同一テストユーザーで3回以上の実レッスン、モード切替・再読み込み・切断・再接続、別ユーザーの鍵なしアクセス、DB 障害（キー無効化）、回帰（PC・スマホの音声・アバター・リップシンク・コンシェルジュ） | テスト用 Supabase と、本番とは別の Cloud Run（またはローカル）。ユーザーの協力が必要 |

---

## 12. 実装時の検証結果（本環境）

| 対象 | 結果 |
|---|---|
| `support-base/tests/test_lesson_memory.py`（認可・論理レッスン・終了処理・冪等性・失敗と再試行・出力検証・コンテキスト生成・発話記録） | 27 件 PASS |
| `support-base/tests/test_lesson_app_integration.py`（`/api/session/start` の lesson 分岐、鍵なしアクセスの拒否、DB 障害の通知、コンシェルジュ不変、`/api/lesson/end` の認可、Live プロンプトへの記憶の注入、再接続用履歴の上限が不変） | 9 件 PASS |
| 既存 `new_shop_recommendation/tests`（421 件） | 420 件 PASS。1 件失敗（`test_boundary.py:202` がモデル名 `gemini-3.8-live` を固定で確認）。本変更の前から失敗している（PR #145 のモデル変更による） |
| フロントエンド型チェック（`tsc --noEmit`） | 変更前後とも既存の 10 件のみ。`lesson-controller.ts` のエラーなし |
| 実 DB・実 Live・PC/スマホでの統合検証（STEP 4）・回帰確認 | **未実施**（テスト用 Supabase とテスト用の実行環境が必要） |

## 13. 本番反映の手順（ユーザーの承認後）

1. テスト用 Supabase で `lesson_memory_migrations/001_lesson_memory.sql` を実行し、STEP 4 の統合検証を行う。
2. 本番 Supabase の SQL エディタで同じマイグレーションを実行する（既存テーブルは変更しない）。
3. main にマージする。CI が新しいリビジョンを作る。
4. 本番トラフィックの切り替えは既存の運用手順（`m4_follow_latest.sh` 等）に従う。
5. 反映後、テストユーザーで1回レッスンを行い、`lesson_memory_admin.py show <user_id>` で記録を確認する。

## 14. 元に戻す手順

- アプリ: 直前のリビジョンへトラフィックを戻す（`m4_rollback_production.sh <リビジョン名>`）。コードは `git revert` で戻せる。
- DB: 新規テーブルと関数を削除すれば元どおり（既存テーブルは変更していない）。
  ```sql
  drop function if exists public.lesson_finalize(text, text, text, jsonb, integer);
  drop table if exists public.lesson_notes, public.lesson_turns, public.lesson_sessions, public.lesson_profiles;
  ```
- フロント: 旧版のフロントは `lesson` を送らないだけで、バックエンドは従来どおり動く（記憶なし）。新しいフロントを旧バックエンドで使っても、追加の項目が無視されるだけ（`/api/lesson/end` は 404 になり、記録は作られない）。
