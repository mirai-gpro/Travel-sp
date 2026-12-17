# -*- coding: utf-8 -*-
"""
起動高速化 C: lesson_begin / lesson_load_context（002_lesson_startup_rpc.sql）が、
従来の逐次処理（authorize + begin_lesson / load_memory_state）と同じ結果になることを、
実 PostgreSQL 上で確かめる。

実行には空の PostgreSQL が必要（本番・テスト用 Supabase には接続しない）:
    LESSON_TEST_PG_DSN=postgresql://postgres@/postgres?host=/path/to/socket&port=55432 pytest tests/test_lesson_startup_rpc_pg.py
未設定ならスキップする。
"""
import os
import sys
from datetime import timedelta

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import lesson_memory as lm  # noqa: E402

DSN = os.environ.get('LESSON_TEST_PG_DSN')
psycopg = pytest.importorskip('psycopg') if DSN else None
pytestmark = pytest.mark.skipif(not DSN, reason='LESSON_TEST_PG_DSN が未設定')

MIG = os.path.join(HERE, 'lesson_memory_migrations')


@pytest.fixture()
def conn():
    from psycopg.rows import dict_row
    c = psycopg.connect(DSN, autocommit=True, row_factory=dict_row)
    c.execute('drop schema if exists public cascade; create schema public;')
    for role in ('anon', 'authenticated'):
        c.execute(f"do $$ begin if not exists (select 1 from pg_roles where rolname = '{role}') "
                  f"then create role {role}; end if; end $$;")
    for f in ('001_lesson_memory.sql', '002_lesson_startup_rpc.sql'):
        c.execute(open(os.path.join(MIG, f), encoding='utf-8').read())
    yield c
    c.close()


class PgStore(lm.LessonStore):
    """LessonStore の各メソッドを同じ意味の SQL で実装（従来経路）+ RPC（新経路）。"""

    def __init__(self, c):
        self.c = c
        self.n = 0

    def _q(self, sql, *args):
        self.n += 1
        return self.c.execute(sql, args)

    def get_profile(self, user_id):
        return self._q('select * from lesson_profiles where user_id=%s', user_id).fetchone()

    def create_profile(self, user_id, key_hash):
        return self._q('insert into lesson_profiles (user_id, access_key_hash) values (%s,%s) returning *',
                       user_id, key_hash).fetchone()

    def get_session(self, lesson_id):
        return self._q('select * from lesson_sessions where lesson_id=%s', lesson_id).fetchone()

    def create_session(self, lesson_id, user_id):
        return self._q("insert into lesson_sessions (lesson_id, user_id, status) values (%s,%s,'active') "
                       "returning *", lesson_id, user_id).fetchone()

    def list_unfinished(self, user_id):
        return self._q("select * from lesson_sessions where user_id=%s and status in ('active','failed')",
                       user_id).fetchall()

    def get_turns(self, lesson_id):
        return self._q('select role, text, created_at from lesson_turns where lesson_id=%s order by id',
                       lesson_id).fetchall()

    def recent_notes(self, user_id, limit=lm.NOTES_IN_CONTEXT):
        rows = self._q('select lesson_id, lesson_note, started_at, created_at from lesson_notes '
                       'where user_id=%s order by created_at desc limit %s', user_id, limit).fetchall()
        return list(reversed(rows))

    def count_notes(self, user_id):
        return self._q('select count(*) as n from lesson_notes where user_id=%s', user_id).fetchone()['n']

    def begin_rpc(self, user_id, key_hash, new_key_hash, requested_lesson_id, new_lesson_id_):
        return self._q('select lesson_begin(%s,%s,%s,%s,%s,%s,%s) as r', user_id, key_hash, new_key_hash,
                       requested_lesson_id, new_lesson_id_, int(lm.IDLE_NEW_LESSON.total_seconds()),
                       lm.MAX_FINALIZE_ATTEMPTS).fetchone()['r']

    def load_context_rpc(self, user_id, lesson_id, pending_lesson_ids):
        return self._q('select lesson_load_context(%s,%s,%s,%s,%s) as r', user_id, lesson_id,
                       list(pending_lesson_ids), lm.NOTES_IN_CONTEXT, lm.PENDING_EXCERPT_TURNS).fetchone()['r']


def _snapshot(c):
    out = {}
    for t, order in (('lesson_profiles', 'user_id'), ('lesson_sessions', 'lesson_id'),
                     ('lesson_turns', 'id'), ('lesson_notes', 'id')):
        out[t] = c.execute(f'select * from {t} order by {order}').fetchall()
    return out


def _restore(c, snap):
    c.execute('truncate lesson_notes, lesson_turns, lesson_sessions, lesson_profiles restart identity')
    for t in ('lesson_profiles', 'lesson_sessions', 'lesson_turns', 'lesson_notes'):
        for row in snap[t]:
            cols = list(row)
            c.execute(f"insert into {t} ({','.join(cols)}) overriding system value values "
                      f"({','.join(['%s'] * len(cols))})", [row[k] for k in cols])
    for t in ('lesson_turns', 'lesson_notes'):
        c.execute(f"select setval(pg_get_serial_sequence('{t}','id'), coalesce((select max(id) from {t}),0)+1, false)")


def _old_begin(store, user_id, key, requested, monkeypatch):
    monkeypatch.setattr(lm.secrets, 'token_urlsafe', lambda n=32: 'ISSUED')
    auth = lm.authorize(store, user_id, key)
    if auth['status'] == 'denied':
        return {'status': 'denied', 'issued_key': None}
    b = lm.begin_lesson(store, user_id, requested)
    return {'status': auth['status'], 'issued_key': auth['issued_key'], 'lesson_id': b['lesson_id'],
            'is_new': b['is_new'], 'to_finalize': b['to_finalize']}


def _compare_begin(conn, monkeypatch, user_id, key, requested):
    """同じ初期状態から旧経路と新経路を実行し、戻り値と DB の結果を比べる。"""
    before = _snapshot(conn)
    ids = iter(['lesson_NEW'] * 10)
    monkeypatch.setattr(lm, 'new_lesson_id', lambda: next(ids))
    s_old = PgStore(conn)
    old = _old_begin(s_old, user_id, key, requested, monkeypatch)
    after_old = _snapshot(conn)

    _restore(conn, before)
    ids2 = iter(['lesson_NEW'] * 10)
    monkeypatch.setattr(lm, 'new_lesson_id', lambda: next(ids2))
    s_new = PgStore(conn)
    new = lm.authorize_and_begin(s_new, user_id, key, requested)
    after_new = _snapshot(conn)

    if old['status'] != 'denied':
        old['to_finalize'] = sorted(old['to_finalize'])
        new['to_finalize'] = sorted(new['to_finalize'])
    assert new == old

    def strip(snap):   # 時刻（now()）・生成鍵の違いを除いて比べる
        s = {k: [dict(r) for r in v] for k, v in snap.items()}
        for r in s['lesson_profiles']:
            r.pop('created_at'); r.pop('updated_at')
            if r['access_key_hash'] not in {lm.hash_key('KEY')}:
                r['access_key_hash'] = '<issued>'
        for r in s['lesson_sessions']:
            if r['lesson_id'] == 'lesson_NEW' or r['lesson_id'] == requested:
                r.pop('started_at')
        return s
    assert strip(after_new) == strip(after_old)
    assert s_new.n == 1
    return old, new, s_old.n


def _profile(conn, uid, key='KEY', **kw):
    conn.execute('insert into lesson_profiles (user_id, access_key_hash, level, counseling_status, learning_goal) '
                 'values (%s,%s,%s,%s,%s)', (uid, lm.hash_key(key), kw.get('level'),
                                             kw.get('counseling', 'not_started'), kw.get('goal')))


def _session(conn, lid, uid, status='active', ago_min=1, attempts=0, last_turn_ago=None):
    conn.execute("insert into lesson_sessions (lesson_id, user_id, status, started_at, last_turn_at, attempts) "
                 "values (%s,%s,%s, now() - make_interval(mins => %s), "
                 "case when %s::int is null then null else now() - make_interval(mins => %s::int) end, %s)",
                 (lid, uid, status, ago_min, last_turn_ago, last_turn_ago, attempts))


def _turn(conn, lid, role, text):
    conn.execute('insert into lesson_turns (lesson_id, role, text) values (%s,%s,%s)', (lid, role, text))


def _note(conn, lid, uid, text, days_ago):
    conn.execute("insert into lesson_notes (lesson_id, user_id, started_at, lesson_note, created_at) values "
                 "(%s,%s, now() - make_interval(days => %s), %s, now() - make_interval(days => %s))",
                 (lid, uid, days_ago, text, days_ago))


# ---------------------------------------------------------------- lesson_begin
def test_new_user_gets_key_and_new_lesson(conn, monkeypatch):
    old, new, _ = _compare_begin(conn, monkeypatch, 'u1', None, None)
    assert new['status'] == 'new' and new['issued_key'] and new['is_new'] and new['lesson_id'] == 'lesson_NEW'
    row = conn.execute("select access_key_hash from lesson_profiles where user_id='u1'").fetchone()
    assert row['access_key_hash'] == lm.hash_key(new['issued_key'])


def test_new_user_uses_requested_lesson_id(conn, monkeypatch):
    _, new, _ = _compare_begin(conn, monkeypatch, 'u1', None, 'lesson_req')
    assert new['lesson_id'] == 'lesson_req'


@pytest.mark.parametrize('key', [None, '', 'WRONG'])
def test_denied_writes_nothing(conn, monkeypatch, key):
    _profile(conn, 'u1')
    _session(conn, 'lesson_a', 'u1')
    before = _snapshot(conn)
    _, new, _ = _compare_begin(conn, monkeypatch, 'u1', key, 'lesson_a')
    assert new == {'status': 'denied', 'issued_key': None}
    assert _snapshot(conn) == before


def test_reuse_recent_lesson_and_collect_unfinished(conn, monkeypatch):
    _profile(conn, 'u1')
    _session(conn, 'lesson_cur', 'u1', last_turn_ago=5)
    _session(conn, 'lesson_old_active', 'u1', ago_min=600)
    _session(conn, 'lesson_failed_retry', 'u1', status='failed', attempts=2, ago_min=900)
    _session(conn, 'lesson_failed_give_up', 'u1', status='failed', attempts=3, ago_min=1000)
    _session(conn, 'lesson_done', 'u1', status='completed', ago_min=2000)
    _profile(conn, 'u2')
    _session(conn, 'lesson_other_user_active', 'u2', ago_min=10)
    old, new, old_calls = _compare_begin(conn, monkeypatch, 'u1', 'KEY', 'lesson_cur')
    assert new['lesson_id'] == 'lesson_cur' and new['is_new'] is False and new['status'] == 'ok'
    assert new['to_finalize'] == ['lesson_failed_retry', 'lesson_old_active']
    assert old_calls == 3


def test_reuse_uses_started_at_when_no_turns(conn, monkeypatch):
    _profile(conn, 'u1')
    _session(conn, 'lesson_cur', 'u1', ago_min=10)
    _, new, _ = _compare_begin(conn, monkeypatch, 'u1', 'KEY', 'lesson_cur')
    assert new['lesson_id'] == 'lesson_cur' and not new['is_new']


def test_idle_lesson_is_finalized_and_new_one_started(conn, monkeypatch):
    _profile(conn, 'u1')
    _session(conn, 'lesson_cur', 'u1', ago_min=120, last_turn_ago=31)
    _, new, old_calls = _compare_begin(conn, monkeypatch, 'u1', 'KEY', 'lesson_cur')
    assert new['lesson_id'] == 'lesson_NEW' and new['is_new'] and new['to_finalize'] == ['lesson_cur']
    assert old_calls == 4


def test_other_users_lesson_id_is_not_used(conn, monkeypatch):
    _profile(conn, 'u1')
    _profile(conn, 'u2')
    _session(conn, 'lesson_u2', 'u2', last_turn_ago=1)
    _, new, _ = _compare_begin(conn, monkeypatch, 'u1', 'KEY', 'lesson_u2')
    assert new['lesson_id'] == 'lesson_NEW' and new['to_finalize'] == []


def test_completed_or_finalizing_lesson_gets_new_id(conn, monkeypatch):
    _profile(conn, 'u1')
    _session(conn, 'lesson_fin', 'u1', status='finalizing', last_turn_ago=1)
    _, new, _ = _compare_begin(conn, monkeypatch, 'u1', 'KEY', 'lesson_fin')
    assert new['lesson_id'] == 'lesson_NEW' and new['to_finalize'] == []


def test_unknown_requested_id_is_used(conn, monkeypatch):
    _profile(conn, 'u1')
    _, new, _ = _compare_begin(conn, monkeypatch, 'u1', 'KEY', 'lesson_client_made')
    assert new['lesson_id'] == 'lesson_client_made'


def test_invalid_requested_id_is_ignored(conn, monkeypatch):
    _profile(conn, 'u1')
    _, new, _ = _compare_begin(conn, monkeypatch, 'u1', 'KEY', 'x' * 200)
    assert new['lesson_id'] == 'lesson_NEW'


def test_db_error_is_raised_not_hidden(conn):
    _profile(conn, 'u1')
    _session(conn, 'lesson_NEW', 'u1', status='completed')
    store = PgStore(conn)
    import lesson_memory
    orig = lesson_memory.new_lesson_id
    lesson_memory.new_lesson_id = lambda: 'lesson_NEW'   # 主キー重複 → 例外のまま返る
    try:
        with pytest.raises(Exception):
            lm.authorize_and_begin(store, 'u1', 'KEY', None)
    finally:
        lesson_memory.new_lesson_id = orig


# ---------------------------------------------------------------- lesson_load_context
def _compare_context(conn, user_id, lesson_id, pending):
    s_old, s_new = PgStore(conn), PgStore(conn)
    old = lm.load_memory_state(s_old, user_id, lesson_id, pending)
    new = lm.load_memory_state_rpc(s_new, user_id, lesson_id, pending)
    assert new['status'] == old['status']
    assert new['total_notes'] == old['total_notes']
    assert [n['lesson_note'] for n in new['notes']] == [n['lesson_note'] for n in old['notes']]
    assert [[(t['role'], t['text']) for t in p] for p in new['pending']] == \
           [[(t['role'], t['text']) for t in p] for p in old['pending']]
    assert [(t['role'], t['text']) for t in new['current_turns']] == \
           [(t['role'], t['text']) for t in old['current_turns']]
    assert lm.build_lesson_memory_context(new, 'たろう', 'さん') == \
           lm.build_lesson_memory_context(old, 'たろう', 'さん')
    assert 'access_key_hash' not in (new['profile'] or {})
    assert s_new.n == 1
    return old, new, s_old.n


def test_context_first_time_is_empty(conn):
    _profile(conn, 'u1')
    _session(conn, 'lesson_cur', 'u1')
    old, new, _ = _compare_context(conn, 'u1', 'lesson_cur', [])
    assert new['status'] == lm.STATUS_EMPTY and new['total_notes'] == 0


def test_context_notes_pending_and_current(conn):
    _profile(conn, 'u1', level=3, counseling='completed', goal='旅行で話したい')
    for i in range(7):
        _note(conn, f'lesson_n{i}', 'u1', f'note {i}', days_ago=10 - i)
    _session(conn, 'lesson_cur', 'u1')
    _turn(conn, 'lesson_cur', 'ai', 'Hello again')
    _turn(conn, 'lesson_cur', 'user', 'Hi')
    _session(conn, 'lesson_p1', 'u1', ago_min=100)
    for i in range(9):
        _turn(conn, 'lesson_p1', 'user' if i % 2 else 'ai', f'p1-{i}')
    _session(conn, 'lesson_p2', 'u1', ago_min=200)          # ユーザー発話なし → 含めない
    _turn(conn, 'lesson_p2', 'ai', 'only ai')
    _session(conn, 'lesson_p3', 'u1', ago_min=300)          # 発話なし → 含めない
    old, new, old_calls = _compare_context(conn, 'u1', 'lesson_cur', ['lesson_p1', 'lesson_p2', 'lesson_p3'])
    assert new['status'] == lm.STATUS_LOADED and new['total_notes'] == 7
    assert [n['lesson_note'] for n in new['notes']] == ['note 2', 'note 3', 'note 4', 'note 5', 'note 6']
    assert [t['text'] for t in new['pending'][0]] == [f'p1-{i}' for i in range(3, 9)]
    assert len(new['pending']) == 1
    assert old_calls == 7


def test_context_profile_only_counts_as_loaded(conn):
    _profile(conn, 'u1', counseling='in_progress')
    _session(conn, 'lesson_cur', 'u1')
    _, new, _ = _compare_context(conn, 'u1', 'lesson_cur', [])
    assert new['status'] == lm.STATUS_LOADED


def test_context_does_not_read_other_users_turns(conn):
    _profile(conn, 'u1')
    _profile(conn, 'u2')
    _session(conn, 'lesson_u2', 'u2')
    _turn(conn, 'lesson_u2', 'user', 'secret of u2')
    res = PgStore(conn).load_context_rpc('u1', 'lesson_u2', ['lesson_u2'])
    assert res['current_turns'] == [] and res['pending'] == []


def test_context_after_finalize_has_note_not_turns(conn):
    """終了処理（lesson_finalize）が終わった後は、メモだけが見え、前回分の発話は見えない（混ざらない）。"""
    _profile(conn, 'u1')
    _session(conn, 'lesson_cur', 'u1')
    _session(conn, 'lesson_p1', 'u1', status='finalizing', ago_min=100)
    _turn(conn, 'lesson_p1', 'user', 'old talk')
    conn.execute("select lesson_finalize('lesson_p1','u1','memo p1', null, 0)")
    res = PgStore(conn).load_context_rpc('u1', 'lesson_cur', ['lesson_p1'])
    assert [n['lesson_note'] for n in res['notes']] == ['memo p1'] and res['pending'] == []


def test_functions_not_executable_by_public_roles(conn):
    for fn in ('lesson_begin(text,text,text,text,text,integer,integer)',
               'lesson_load_context(text,text,text[],integer,integer)'):
        for role in ('anon', 'authenticated', 'public'):
            ok = conn.execute(f"select has_function_privilege('{role}', 'public.{fn}', 'execute') as ok"
                              if role != 'public' else
                              f"select exists (select 1 from pg_proc p, aclexplode(coalesce(p.proacl, "
                              f"acldefault('f', p.proowner))) a where p.oid = 'public.{fn}'::regprocedure "
                              f"and a.grantee = 0 and a.privilege_type = 'EXECUTE') as ok").fetchone()['ok']
            assert ok is False, (fn, role)
        row = conn.execute(f"select prosecdef from pg_proc where oid = 'public.{fn}'::regprocedure").fetchone()
        assert row['prosecdef'] is False   # SECURITY INVOKER
