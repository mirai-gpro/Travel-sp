# Travel-sp 起動高速化 A・C — 設計と実装状況

基準コミット: `f0c3fa3`（main、本番 `travel-sp-base-00106-2nm`）／作業ブランチ: `feature/startup-ac`（未 commit・未 push）

## 1. A: アバター ZIP の永続キャッシュ

### 1.1 方式の決定（事実確認の結果）
- renderer（`gaussian-splat-renderer-for-lam` 0.0.9-alpha.1）の `getInstance` は、受け取った URL の
  pathname に `/xxx.zip` が無いと "character model is not found" で止まる。
  同梱の url-parse で確認した結果:
  - `blob:https://travel-sp.vercel.app/<uuid>` と `…#/meruru.zip` はどちらも不一致。
  - `/avatar/meruru.zip?v=…` は一致。
- 結論: `90a9b13` の Blob URL 方式は現行パッケージで使えない。
- 採用した方式: renderer に渡す URL（`/avatar/xxx.zip`）は変えず、同じ URL への要求を Service Worker が
  Cache Storage から返す。
- `modelUrl` に `?v=` を付ける方式は採らない。`modelUrl` は localStorage（`selectedAvatarUrl_<mode>`）に
  保存されるため、古い版の URL が残り続け、古いキャッシュを返し続ける恐れがある。

### 1.2 実装
- `src/pwa/avatar-zip-cache-integration.mjs`（ビルド時）
  - `dist/avatar/*.zip` の sha256・サイズから manifest を作る。
  - manifest を埋め込んだ `dist/avatar-zip-cache-sw.js` を出力する。
- `astro.config.mjs`
  - 上記 integration を追加する。
  - workbox に `importScripts: ['avatar-zip-cache-sw.js']` を追加する。
  - ZIP は precache しない（globPatterns は変更なし）。
  - SW 用スクリプト自体は precache に入る。manifest が変わると sw.js の revision が変わり、SW が更新される。
- `src/pwa/avatar-zip-cache-sw.template.js`（SW 内）。対象は manifest にある `/avatar/*.zip` の GET だけ。
  クエリ付き・Range 付きの要求は従来どおりネットワークへ流す。
  - キャッシュ命中時: ネットワークに問い合わせない。返す前にサイズと sha256 を検証する。
    - 検証時間は実測 6ms（headless Chromium、PC）。
  - 検証不一致（破損）時: エントリを削除してネットワークから取り直す。結果を `cache_corrupt` と報告し、
    成功扱いにしない。
  - キャッシュに無い場合: ネットワークから取得する。サイズと sha256 が manifest と一致したときだけ保存する。
    - 一致しない場合（デプロイ途中など）は保存しない（`hash_mismatch`）。応答はネットワークのものを返す。
  - 同時取得の扱い: 同じ ZIP への同時要求は 1 回の取得を共有する（二重取得・二重保存なし）。
  - 版と件数の管理:
    - キーは `/avatar/x.zip?sha256=<hash>`。同じパスの古い版は保存時に削除する。
    - 最大 3 件。超えた分は古い順に削除する。
  - 容量超過など保存の失敗は `stored: failed:<名前>` として報告する。
  - Blob URL は使わないため、revoke の問題は発生しない。
- 計測ログ（動作は変えない）:
  - `LAMAvatar.astro`: `[AvatarZipCache]`（SW からの報告）と `[StartupTiming] avatar_init`
    （init 時間、ZIP の取得時間と転送バイト数、SW の制御有無）。
  - `lesson-controller.ts`: `[StartupTiming] session_start` と `[StartupTiming] live_ready`。

### 1.3 検証済み（ローカル: `astro build` + `astro preview` + headless Chromium）
| 確認項目 | 結果 |
|---|---|
| 1回目（SW 未制御） | ネットワークから取得（従来どおり） |
| 2回目（SW 制御下） | ネットワークから取得 → 検証 → 保存（`stored: ok`） |
| 3回目以降 | `source: cache`。cache_read 12〜13ms + verify 6ms、total 約20ms。ネットワークアクセスなし |
| 破損を注入 | `cache_corrupt` を報告 → 削除 → 再取得・再保存 |
| 同時 2 要求 | 取得 1 回を共有（`shared: true`）、両方に正しい 4,093,593 bytes |
| 4 種類のアバターを要求 | 残るのは最新 3 件 |
| `?x=1` 付き / Range 付き | SW を通らない（Range は 206） |
| 実アバター | キャッシュからの ZIP で `モデルロード完了` と `3Dアバター初期化完了` |
| 回帰 | precache 対象・既存 SW 登録・renderer・初期化順序は変更なし |

- 手元の数値は loopback で取った参考値であり、実ネットワークの効果は測れていない。
  - 現状、本番の ZIP は `max-age=0, must-revalidate`。HTTP キャッシュが残っていれば 304 の往復のみで、
    サンドボックスからは約 0.18s。HTTP キャッシュが消えていれば約 4MB の再ダウンロードになる。
  - A で省けるのはこの往復またはダウンロード。PC と実機での測定が必要。
- 保存の持続性（PC・iPhone・Android）は実機で確認する必要がある。
  - Cache Storage はブラウザが容量不足時に削除しうる。
  - Safari には、サイトを使わない期間が続くとスクリプトから書き込んだデータを削除する仕組みがある。
  - 「翌日」の再起動は実機で確認する。

## 2. C: 起動時の Supabase アクセス削減

### 2.1 RPC（`support-base/lesson_memory_migrations/002_lesson_startup_rpc.sql`、関数追加のみ）
- `lesson_begin(p_user_id, p_key_hash, p_new_key_hash, p_requested_lesson_id, p_new_lesson_id, p_idle_seconds, p_max_attempts)`
  - `authorize` + `begin_lesson` と同じ判定を 1 回で行う:
    - 所有鍵の確認。初回は鍵を発行する。同時作成には `on conflict` と読み直しで対応する。
    - 他人の lesson_id は使わない。
    - 30 分以上発話が無ければ新しいレッスンにする。
    - 未完了の前回分を終了処理の対象に入れる。ただし失敗 3 回以上は除く。
  - 鍵が一致しなければ `denied` を返す。DB には何も書かない。
- `lesson_load_context(p_user_id, p_lesson_id, p_pending_ids, p_notes_limit, p_pending_turns)`
  - `load_memory_state` と同じものを 1 回で読む:
    - プロフィール（鍵のハッシュは返さない）
    - 直近 5 件のメモ（古い順）と総件数
    - このレッスンの発話
    - 前回分の最後の 6 発話（ユーザー発話があるものだけ）
  - 発話は本人のレッスンのものだけを返す。
  - `STABLE`: 1 つのスナップショットで読む。終了処理と同時に走っても、保存済みメモと前回分の発話が
    混ざらない。
- 両関数とも `SECURITY INVOKER`。public・anon・authenticated から実行権限を revoke する。
- `lesson_finalize` は変更しない。

### 2.2 Python
- `lesson_memory.py`
  - `authorize_and_begin`・`load_memory_state_rpc` を追加。従来関数は残す（終了処理・テストで使用）。
  - Supabase 呼び出し回数を数える `_CountingClient` を追加（計測ログ用）。
- `app_customer_support.py`
  - `_lesson_begin` と `_lesson_memory_context` を新関数に切り替え。
  - `[StartupTiming]` ログを追加: session_start、lesson_begin、lesson_load_context（ms と db_calls）、
    live_start。
- 障害時の扱いは従来どおり（error・denied・unavailable を区別し、初回扱いにしない）。

### 2.3 呼び出し回数（lesson の記憶処理部分、ソフトリセット 1 回あたり）
| 処理 | 従来 | C |
|---|---|---|
| /api/session/start の lesson 部分 | 3〜5回（既存ユーザーで再利用 3、30 分経過 4、初回 4〜5） | 1回 |
| live_start の記憶読み込み | 3〜4回 + 前回分 k 件（実測ケース: 前回分 3 件で 7 回） | 1回 |

- 対象外（変更していない）: 共通プロフィールの `get_profile_basic` と `increment_visit_count`。
  - どちらも `long_term_memory.py` 経由で、このファイルは変更禁止ファイルのため。

### 2.4 検証済み
- `tests/test_lesson_startup_rpc_pg.py`（19 件）。ローカルの空の PostgreSQL 16 で 001+002 を適用し、
  同じ初期状態から旧経路と新経路を実行して比較した。
  - 比較対象: 戻り値、DB の最終状態、Live に渡す文章（`build_lesson_memory_context`）の完全一致。
  - 対象ケース:
    - 初回
    - 鍵の不一致・鍵なし（何も書かない）
    - 再利用・30 分経過・他人の lesson_id・終了処理中の lesson_id・未知の lesson_id・不正な lesson_id
    - 失敗 3 回以上の除外
    - DB 障害を例外のまま返すこと
    - メモ 7 件のうち直近 5 件
    - 前回分の抽出
    - 他人の発話を読まないこと
    - finalize 後にメモと発話が混ざらないこと
    - 権限（anon・authenticated・public から実行不可、SECURITY INVOKER）
  - SQL に 4 種類の誤りを入れると、それぞれ失敗することも確認した。
- 既存テスト:
  - lesson 単体・結合テストを含め、backend 全体で 475 件 passed。
  - `new_shop_recommendation/tests/test_boundary.py` は除外した。モデル名 assert の既知の不一致
    （`gemini-3.8-live`）で、別件として承認待ち。
  - 結合テストで「session_start も live_start も記憶処理は Supabase 1 回」を確認した。

## 3. 進捗
- 本番 DB: `002_precheck.sql` で構成を確認したうえで `002` を適用済み。適用後の確認結果は期待どおり
  （3 関数、`security_definer=false`、`acl={postgres, service_role}`、行数は変化なし）。
- commit・push: `feature/startup-ac`（計測ログ `cc01b9f` / C `54ecb7d` / A `498b457`）。
- プレビュー（本番に merge しない）:
  - Vercel `preview-st-b0`（BASE）、`preview-st-bc`（C）、`preview-st-a0`（A）、`preview-st-ac`（A+C）。
    計測パネル付き。
  - Cloud Run タグ `stbase`（`preview-st-backend-base`）と `stc`（`preview-st-backend-c`）。トラフィック 0%。
- 未実施: 実機での BASE / A / C / A+C の比較（結果はこの文書に追記する）。

## 4. 本番反映とロールバック（案）
- 反映の順序:
  1. `002_precheck.sql` で構成を確認する。
  2. 002 を適用する。旧 backend は新関数を呼ばないため、影響はない。
  3. backend を反映する。
  4. frontend を反映する（main → Vercel）。
- ロールバック:
  - backend: `bash ~/m4_rollback_production.sh travel-sp-base-00106-2nm`
  - frontend: Vercel で直前のデプロイに戻す。SW は autoUpdate で旧版に戻る。
    残った `travel-avatar-zip-v1` は旧 SW からは使われない。
  - DB:
    `drop function public.lesson_begin(text,text,text,text,text,integer,integer); drop function public.lesson_load_context(text,text,text[],integer,integer);`
    （backend を戻した後に実行する）
