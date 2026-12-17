-- 英会話レッスン: 起動時の Supabase アクセス削減（起動高速化 C）
-- 001_lesson_memory.sql の適用後に実行する。テーブル・既存関数（lesson_finalize）は変更しない（関数の追加のみ）。
-- 前提: バックエンドは service_role キーで接続する（anon / authenticated / public には実行権限を与えない）
--
-- lesson_begin        : /api/session/start の「所有鍵の確認 + 論理レッスンの開始」を1回の呼び出しで行う
--                       （lesson_memory.authorize + begin_lesson と同じ判定）
-- lesson_load_context : live_start の「記憶の読み込み」を1回の呼び出しで行う
--                       （lesson_memory.load_memory_state が読むものと同じ。STABLE = 1つのスナップショットで読む）

begin;

create or replace function public.lesson_begin(
    p_user_id             text,
    p_key_hash            text,     -- クライアントが持つ鍵の sha256（無ければ null）
    p_new_key_hash        text,     -- プロフィールが無い場合に保存する、新しく発行した鍵の sha256
    p_requested_lesson_id text,     -- クライアントが持つ lesson_id（無効なら null）
    p_new_lesson_id       text,     -- 新しいレッスンにする場合に使う lesson_id
    p_idle_seconds        integer,  -- この秒数以上発話が無ければ新しいレッスン
    p_max_attempts        integer   -- この回数以上失敗した終了処理は再試行しない
) returns jsonb
language plpgsql
security invoker
as $$
declare
    v_auth        text;
    v_hash        text;
    v_inserted    integer;
    v_current     public.lesson_sessions%rowtype;
    v_has_current boolean := false;
    v_requested   text := p_requested_lesson_id;
    v_to_finalize text[];
    v_lesson_id   text;
    v_last        timestamptz;
begin
    -- ---- 所有鍵（lesson_memory.authorize と同じ）
    select access_key_hash into v_hash from public.lesson_profiles where user_id = p_user_id;
    if not found then
        insert into public.lesson_profiles (user_id, access_key_hash)
        values (p_user_id, p_new_key_hash)
        on conflict (user_id) do nothing;
        get diagnostics v_inserted = row_count;
        if v_inserted = 1 then
            v_auth := 'new';
        else
            -- 同時に作られた → 読み直して鍵で判定する
            select access_key_hash into v_hash from public.lesson_profiles where user_id = p_user_id;
            if not found then
                raise exception 'profile_insert_failed';
            end if;
        end if;
    end if;
    if v_auth is null then
        if p_key_hash is not null and p_key_hash <> '' and p_key_hash = coalesce(v_hash, '') then
            v_auth := 'ok';
        else
            return jsonb_build_object('status', 'denied');
        end if;
    end if;

    -- ---- 論理レッスン（lesson_memory.begin_lesson と同じ）
    if v_requested is not null then
        select * into v_current from public.lesson_sessions where lesson_id = v_requested;
        if found then
            if v_current.user_id = p_user_id then
                v_has_current := true;
            else
                v_requested := null;   -- 他人の lesson_id は使わない
            end if;
        end if;
    end if;

    select coalesce(array_agg(s.lesson_id order by s.started_at, s.lesson_id), '{}')
      into v_to_finalize
      from public.lesson_sessions s
     where s.user_id = p_user_id
       and s.status in ('active', 'failed')
       and (not v_has_current or s.lesson_id <> v_current.lesson_id)
       and not (s.status = 'failed' and s.attempts >= p_max_attempts);

    if v_has_current and v_current.status = 'active' then
        v_last := coalesce(v_current.last_turn_at, v_current.started_at);
        if v_last is not null and now() - v_last < make_interval(secs => p_idle_seconds) then
            return jsonb_build_object('status', v_auth, 'lesson_id', v_current.lesson_id,
                                      'is_new', false, 'to_finalize', to_jsonb(v_to_finalize));
        end if;
        v_to_finalize := v_to_finalize || v_current.lesson_id;
    end if;

    if v_requested is not null and not v_has_current then
        v_lesson_id := v_requested;
    else
        v_lesson_id := p_new_lesson_id;
    end if;
    insert into public.lesson_sessions (lesson_id, user_id, status)
    values (v_lesson_id, p_user_id, 'active');

    return jsonb_build_object('status', v_auth, 'lesson_id', v_lesson_id,
                              'is_new', true, 'to_finalize', to_jsonb(v_to_finalize));
end;
$$;

create or replace function public.lesson_load_context(
    p_user_id       text,
    p_lesson_id     text,
    p_pending_ids   text[],
    p_notes_limit   integer,
    p_pending_turns integer
) returns jsonb
language plpgsql
stable
security invoker
as $$
declare
    v_profile jsonb;
    v_notes   jsonb;
    v_total   integer;
    v_current jsonb;
    v_pending jsonb;
begin
    select to_jsonb(p) - 'access_key_hash' into v_profile
      from public.lesson_profiles p where p.user_id = p_user_id;

    -- 直近のメモ（古い順）
    select coalesce(jsonb_agg(jsonb_build_object(
               'lesson_id', n.lesson_id, 'lesson_note', n.lesson_note,
               'started_at', n.started_at, 'created_at', n.created_at)
             order by n.created_at, n.id), '[]'::jsonb)
      into v_notes
      from (select * from public.lesson_notes
             where user_id = p_user_id
             order by created_at desc, id desc
             limit p_notes_limit) n;

    select count(*) into v_total from public.lesson_notes where user_id = p_user_id;

    -- このレッスンの発話（本人のレッスンのみ）
    select coalesce(jsonb_agg(jsonb_build_object('role', t.role, 'text', t.text, 'created_at', t.created_at)
             order by t.id), '[]'::jsonb)
      into v_current
      from public.lesson_turns t
      join public.lesson_sessions s on s.lesson_id = t.lesson_id
     where t.lesson_id = p_lesson_id and s.user_id = p_user_id;

    -- 終了処理中の前回分: ユーザーの発話があるレッスンだけ、最後の p_pending_turns 件（p_pending_ids の順）
    select coalesce(jsonb_agg(x.turns order by x.ord), '[]'::jsonb)
      into v_pending
      from (
        select ids.ord,
               (select jsonb_agg(jsonb_build_object('role', l.role, 'text', l.text, 'created_at', l.created_at)
                          order by l.id)
                  from (select t.id, t.role, t.text, t.created_at
                          from public.lesson_turns t
                         where t.lesson_id = ids.lesson_id
                         order by t.id desc
                         limit p_pending_turns) l) as turns
          from unnest(coalesce(p_pending_ids, '{}'::text[])) with ordinality as ids(lesson_id, ord)
          join public.lesson_sessions s on s.lesson_id = ids.lesson_id and s.user_id = p_user_id
         where exists (select 1 from public.lesson_turns u
                        where u.lesson_id = ids.lesson_id and u.role = 'user')
      ) x;

    return jsonb_build_object('profile', v_profile, 'notes', v_notes, 'total_notes', v_total,
                              'current_turns', v_current, 'pending', v_pending);
end;
$$;

revoke all on function public.lesson_begin(text, text, text, text, text, integer, integer)
    from public, anon, authenticated;
revoke all on function public.lesson_load_context(text, text, text[], integer, integer)
    from public, anon, authenticated;

commit;
