-- 002_lesson_startup_rpc.sql を適用する前に、実 DB の構成を確かめる（読み取り専用。何も変更しない）
-- Supabase の SQL Editor で実行し、結果（1つの表）を確認してから 002 を適用する。
select * from (
  -- 1) lesson_* テーブルの列（001 と同じ構成か）
  select 1 as sec, 'column' as kind, table_name::text as obj,
         column_name || ' ' || data_type || ' null=' || is_nullable || ' default=' || coalesce(column_default, '-') as detail,
         ordinal_position as ord
    from information_schema.columns
   where table_schema = 'public'
     and table_name in ('lesson_profiles', 'lesson_sessions', 'lesson_turns', 'lesson_notes')
  union all
  -- 2) 主キー・一意制約・外部キー・CHECK 制約
  select 2, 'constraint:' || contype::text, conrelid::regclass::text, conname || ' ' || pg_get_constraintdef(oid), 0
    from pg_constraint
   where conrelid in ('public.lesson_profiles'::regclass, 'public.lesson_sessions'::regclass,
                      'public.lesson_turns'::regclass, 'public.lesson_notes'::regclass)
  union all
  -- 3) lesson_* 関数（lesson_finalize だけがあるはず）と、その権限・SECURITY 種別
  select 3, 'function', p.oid::regprocedure::text,
         'security_definer=' || p.prosecdef || ' volatile=' || p.provolatile::text || ' acl=' || coalesce(p.proacl::text, '(default)'), 0
    from pg_proc p join pg_namespace n on n.oid = p.pronamespace
   where n.nspname = 'public' and p.proname like 'lesson\_%'
  union all
  -- 4) public スキーマで新しく作る関数に自動で付く権限（既定権限）
  select 4, 'default_acl:' || d.defaclobjtype::text, pg_get_userbyid(d.defaclrole) || ' / ' || coalesce(n.nspname, '(all schemas)'),
         d.defaclacl::text, 0
    from pg_default_acl d left join pg_namespace n on n.oid = d.defaclnamespace
   where d.defaclobjtype = 'f' and (n.nspname = 'public' or d.defaclnamespace = 0)
  union all
  -- 5) RLS が有効なままであること
  select 5, 'rls', relname::text, 'rowsecurity=' || relrowsecurity, 0
    from pg_class
   where oid in ('public.lesson_profiles'::regclass, 'public.lesson_sessions'::regclass,
                 'public.lesson_turns'::regclass, 'public.lesson_notes'::regclass)
  union all
  -- 6) 件数（適用前後で変わらないことの確認用。中身は読まない）
  select 6, 'rows', 'lesson_profiles', count(*)::text, 0 from public.lesson_profiles
  union all select 6, 'rows', 'lesson_sessions', count(*)::text, 0 from public.lesson_sessions
  union all select 6, 'rows', 'lesson_turns', count(*)::text, 0 from public.lesson_turns
  union all select 6, 'rows', 'lesson_notes', count(*)::text, 0 from public.lesson_notes
) t
order by sec, obj, ord, detail;
