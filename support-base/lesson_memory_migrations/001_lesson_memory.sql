-- 英会話レッスン Phase 1: 専属AI講師の長期記憶（lesson 専用。user_profiles・コンシェルジュの記憶は変更しない）
-- 設計: support-base/lesson_memory_DESIGN.md §3
-- 前提: バックエンドは service_role キーで接続する（anon / authenticated には権限を与えない）
-- まずテスト用の Supabase プロジェクトで実行すること。

begin;

-- 英会話プロフィール・学習計画・所有権（1ユーザー1行）
create table if not exists public.lesson_profiles (
    user_id            text primary key,
    level              smallint check (level is null or level between 1 and 5),
    counseling_status  text not null default 'not_started'
                       check (counseling_status in ('not_started', 'in_progress', 'completed')),
    profile_note       text,
    learning_goal      text,
    learning_plan      text,
    access_key_hash    text not null,
    revision           integer not null default 0,
    created_at         timestamptz not null default now(),
    updated_at         timestamptz not null default now()
);

-- 論理レッスン（1レッスン1行）
create table if not exists public.lesson_sessions (
    lesson_id     text primary key,
    user_id       text not null references public.lesson_profiles(user_id) on delete cascade,
    status        text not null default 'active'
                  check (status in ('active', 'finalizing', 'completed', 'empty', 'failed')),
    started_at    timestamptz not null default now(),
    last_turn_at  timestamptz,
    ended_at      timestamptz,
    attempts      integer not null default 0,
    last_error    text
);
create index if not exists lesson_sessions_user_status_idx on public.lesson_sessions (user_id, status);

-- レッスン中の確定発話（一時データ。メモ保存後に削除する）
create table if not exists public.lesson_turns (
    id          bigserial primary key,
    lesson_id   text not null references public.lesson_sessions(lesson_id) on delete cascade,
    role        text not null check (role in ('user', 'ai')),
    text        text not null,
    created_at  timestamptz not null default now()
);
create index if not exists lesson_turns_lesson_idx on public.lesson_turns (lesson_id, id);

-- 講師の引き継ぎメモ（1レッスン1行・追記のみ）
create table if not exists public.lesson_notes (
    id           bigserial primary key,
    lesson_id    text not null unique,
    user_id      text not null references public.lesson_profiles(user_id) on delete cascade,
    started_at   timestamptz,
    ended_at     timestamptz,
    lesson_note  text not null check (length(btrim(lesson_note)) > 0),
    created_at   timestamptz not null default now()
);
create index if not exists lesson_notes_user_created_idx on public.lesson_notes (user_id, created_at desc);

-- RLS: anon / authenticated からは一切アクセスさせない（service_role は RLS を経由しない）
alter table public.lesson_profiles enable row level security;
alter table public.lesson_sessions enable row level security;
alter table public.lesson_turns    enable row level security;
alter table public.lesson_notes    enable row level security;
revoke all on public.lesson_profiles, public.lesson_sessions, public.lesson_turns, public.lesson_notes
    from anon, authenticated;

-- 終了処理の一括保存: メモ追記・プロフィール更新・レッスン完了・一時発話の削除を1トランザクションで行う
-- p_profile_update: 変更する項目だけを持つ JSON（null なら更新しない）。キーが無い項目は変更しない。
create or replace function public.lesson_finalize(
    p_lesson_id         text,
    p_user_id           text,
    p_lesson_note       text,
    p_profile_update    jsonb,
    p_expected_revision integer
) returns jsonb
language plpgsql
security invoker
as $$
declare
    v_session public.lesson_sessions%rowtype;
    v_rows    integer;
begin
    select * into v_session from public.lesson_sessions
     where lesson_id = p_lesson_id and user_id = p_user_id
     for update;
    if not found then
        raise exception 'lesson_not_found';
    end if;
    if v_session.status <> 'finalizing' then
        raise exception 'lesson_not_finalizing: %', v_session.status;
    end if;

    insert into public.lesson_notes (lesson_id, user_id, started_at, ended_at, lesson_note)
    values (p_lesson_id, p_user_id, v_session.started_at,
            coalesce(v_session.last_turn_at, now()), p_lesson_note);

    if p_profile_update is not null and p_profile_update <> '{}'::jsonb then
        update public.lesson_profiles set
            level             = case when p_profile_update ? 'level'
                                     then (p_profile_update->>'level')::smallint else level end,
            counseling_status = case when p_profile_update ? 'counseling_status'
                                     then p_profile_update->>'counseling_status' else counseling_status end,
            profile_note      = case when p_profile_update ? 'profile_note'
                                     then p_profile_update->>'profile_note' else profile_note end,
            learning_goal     = case when p_profile_update ? 'learning_goal'
                                     then p_profile_update->>'learning_goal' else learning_goal end,
            learning_plan     = case when p_profile_update ? 'learning_plan'
                                     then p_profile_update->>'learning_plan' else learning_plan end,
            revision          = revision + 1,
            updated_at        = now()
         where user_id = p_user_id and revision = p_expected_revision;
        get diagnostics v_rows = row_count;
        if v_rows <> 1 then
            raise exception 'profile_revision_conflict';
        end if;
    end if;

    update public.lesson_sessions
       set status = 'completed', ended_at = now(), last_error = null
     where lesson_id = p_lesson_id;
    delete from public.lesson_turns where lesson_id = p_lesson_id;

    return jsonb_build_object('lesson_id', p_lesson_id, 'saved', true);
end;
$$;

revoke all on function public.lesson_finalize(text, text, text, jsonb, integer) from public, anon, authenticated;

commit;
