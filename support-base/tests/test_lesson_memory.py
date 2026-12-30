# -*- coding: utf-8 -*-
"""英会話レッスン Phase 1（lesson_memory）の単体テスト。Supabase と評価 LLM は偽物を使う。"""
import itertools
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import lesson_memory as lm  # noqa: E402


# ---------------------------------------------------------------- 偽の Supabase
class _Res:
    def __init__(self, data, count=None):
        self.data, self.count = data, count


class _Query:
    def __init__(self, db, table):
        self.db, self.table, self.op, self.payload = db, table, 'select', None
        self.filters, self._order, self._desc, self._limit, self._count = [], None, False, None, None

    def select(self, cols='*', count=None):
        self.op, self._count = 'select', count
        return self

    def insert(self, row):
        self.op, self.payload = 'insert', dict(row)
        return self

    def update(self, row):
        self.op, self.payload = 'update', dict(row)
        return self

    def delete(self):
        self.op = 'delete'
        return self

    def eq(self, k, v):
        self.filters.append(lambda r: r.get(k) == v)
        return self

    def in_(self, k, vs):
        self.filters.append(lambda r: r.get(k) in vs)
        return self

    def order(self, k, desc=False):
        self._order, self._desc = k, desc
        return self

    def limit(self, n):
        self._limit = n
        return self

    def _match(self):
        return [r for r in self.db.tables[self.table] if all(f(r) for f in self.filters)]

    def execute(self):
        if self.db.fail:
            raise RuntimeError('db down')
        rows = self.db.tables[self.table]
        if self.op == 'insert':
            row = self.db.defaults(self.table, self.payload)
            pk = self.db.PK[self.table]
            if pk != 'id' and any(r[pk] == row[pk] for r in rows):
                raise RuntimeError('duplicate key')
            if self.table == 'lesson_notes' and any(r['lesson_id'] == row['lesson_id'] for r in rows):
                raise RuntimeError('duplicate lesson_id')
            rows.append(row)
            return _Res([dict(row)])
        if self.op == 'update':
            hit = self._match()
            for r in hit:
                r.update(self.payload)
            return _Res([dict(r) for r in hit])
        if self.op == 'delete':
            hit = self._match()
            self.db.tables[self.table] = [r for r in rows if r not in hit]
            return _Res([dict(r) for r in hit])
        hit = [dict(r) for r in self._match()]
        if self._order:
            hit.sort(key=lambda r: r[self._order], reverse=self._desc)
        count = len(hit) if self._count else None
        if self._limit is not None:
            hit = hit[:self._limit]
        return _Res(hit, count)


class _Rpc:
    def __init__(self, db, params):
        self.db, self.p = db, params

    def execute(self):
        """SQL 関数 lesson_finalize と同じ規則（1トランザクション）を再現する。"""
        db, p = self.db, self.p
        snapshot = {k: [dict(r) for r in v] for k, v in db.tables.items()}
        try:
            s = next((r for r in db.tables['lesson_sessions']
                      if r['lesson_id'] == p['p_lesson_id'] and r['user_id'] == p['p_user_id']), None)
            if not s:
                raise RuntimeError('lesson_not_found')
            if s['status'] != 'finalizing':
                raise RuntimeError('lesson_not_finalizing')
            _Query(db, 'lesson_notes').insert({'lesson_id': p['p_lesson_id'], 'user_id': p['p_user_id'],
                                               'started_at': s['started_at'], 'ended_at': s['last_turn_at'],
                                               'lesson_note': p['p_lesson_note']}).execute()
            upd = p['p_profile_update']
            if upd:
                prof = next(r for r in db.tables['lesson_profiles'] if r['user_id'] == p['p_user_id'])
                if prof['revision'] != p['p_expected_revision']:
                    raise RuntimeError('profile_revision_conflict')
                prof.update(upd)
                prof['revision'] += 1
            s['status'] = 'completed'
            db.tables['lesson_turns'] = [t for t in db.tables['lesson_turns'] if t['lesson_id'] != p['p_lesson_id']]
            return _Res({'saved': True})
        except Exception:
            db.tables = snapshot
            raise


class FakeDB:
    PK = {'lesson_profiles': 'user_id', 'lesson_sessions': 'lesson_id', 'lesson_turns': 'id', 'lesson_notes': 'id'}

    def __init__(self):
        self.tables = {k: [] for k in self.PK}
        self.ids = itertools.count(1)
        self.clock = datetime.now(timezone.utc)
        self.fail = False

    def defaults(self, table, row):
        now = self.clock.isoformat()
        self.clock += timedelta(seconds=1)
        if table == 'lesson_profiles':
            base = {'level': None, 'counseling_status': 'not_started', 'profile_note': None,
                    'learning_goal': None, 'learning_plan': None, 'revision': 0, 'created_at': now}
        elif table == 'lesson_sessions':
            base = {'status': 'active', 'started_at': now, 'last_turn_at': None, 'attempts': 0, 'last_error': None}
        else:
            base = {'id': next(self.ids), 'created_at': now}
        base.update(row)
        return base

    def table(self, name):
        return _Query(self, name)

    def rpc(self, name, params):
        assert name == 'lesson_finalize'
        return _Rpc(self, params)


@pytest.fixture
def db():
    return FakeDB()


@pytest.fixture
def store(db):
    return lm.LessonStore(client=db)


def _turns(store, lesson_id, pairs):
    for role, text in pairs:
        store.add_turn(lesson_id, role, text)


def _ok_eval(note='自己紹介を練習した。', update=None):
    return lambda prompt: json.dumps({'lesson_note': note, 'profile_update': update})


# ---------------------------------------------------------------- 認可
def test_first_lesson_issues_key_and_stores_only_hash(store, db):
    r = lm.authorize(store, 'user_a', None)
    assert r['status'] == 'new' and r['issued_key']
    row = db.tables['lesson_profiles'][0]
    assert row['access_key_hash'] == lm.hash_key(r['issued_key']) and r['issued_key'] not in row.values()


def test_key_required_for_existing_user(store):
    key = lm.authorize(store, 'user_a', None)['issued_key']
    assert lm.authorize(store, 'user_a', key)['status'] == 'ok'
    assert lm.authorize(store, 'user_a', None)['status'] == 'denied'          # user_id だけでは不可
    assert lm.authorize(store, 'user_a', 'wrong')['status'] == 'denied'
    assert lm.verify_owner(store, 'user_a', key) and not lm.verify_owner(store, 'user_a', 'wrong')
    assert not lm.verify_owner(store, 'user_b', key)                           # 鍵の使い回し不可


def test_db_failure_is_not_hidden(store, db):
    db.fail = True
    with pytest.raises(RuntimeError):
        lm.authorize(store, 'user_a', None)


# ---------------------------------------------------------------- 論理レッスン
def test_same_lesson_id_is_reused_across_soft_resets(store, db):
    lm.authorize(store, 'u', None)
    first = lm.begin_lesson(store, 'u', 'lesson_x', now=db.clock)
    again = lm.begin_lesson(store, 'u', 'lesson_x', now=db.clock + timedelta(minutes=5))
    assert first['is_new'] and not again['is_new'] and again['lesson_id'] == 'lesson_x'
    assert again['to_finalize'] == [] and len(db.tables['lesson_sessions']) == 1


def test_new_lesson_finalizes_previous_unfinished(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'lesson_1', now=db.clock)
    r = lm.begin_lesson(store, 'u', 'lesson_2', now=db.clock)
    assert r['lesson_id'] == 'lesson_2' and r['to_finalize'] == ['lesson_1']


def test_idle_lesson_becomes_new_lesson(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'lesson_1', now=db.clock)
    r = lm.begin_lesson(store, 'u', 'lesson_1', now=db.clock + lm.IDLE_NEW_LESSON + timedelta(minutes=1))
    assert r['lesson_id'] != 'lesson_1' and r['is_new'] and r['to_finalize'] == ['lesson_1']


def test_other_users_lesson_id_is_not_reused(store, db):
    lm.authorize(store, 'a', None)
    lm.authorize(store, 'b', None)
    lm.begin_lesson(store, 'a', 'lesson_a', now=db.clock)
    r = lm.begin_lesson(store, 'b', 'lesson_a', now=db.clock)
    assert r['lesson_id'] != 'lesson_a'
    assert next(s for s in db.tables['lesson_sessions'] if s['lesson_id'] == 'lesson_a')['user_id'] == 'a'


# ---------------------------------------------------------------- 終了処理
def test_finalize_saves_one_note_and_profile_update(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('ai', 'Hi!'), ('user', '半年後にイタリア旅行に行きます'), ('ai', 'Great!')])
    upd = {'level': 2, 'counseling_status': 'completed', 'learning_goal': 'イタリア旅行で会話を楽しむ'}
    ev = [{'turn_id': 2, 'quote': '半年後にイタリア旅行に行きます'}]
    claims = [{'field': f, 'claim': '本人の発言から', 'evidence': ev} for f in upd]   # Phase 2: 変更には根拠が必要
    raw = json.dumps({'lesson_note': '自己紹介を練習した。', 'profile_update': upd, 'change_claims': claims})
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: raw) == 'completed'
    assert [n['lesson_note'].split('\n')[0] for n in db.tables['lesson_notes']] == ['自己紹介を練習した。']
    prof = db.tables['lesson_profiles'][0]
    assert prof['level'] == 2 and prof['counseling_status'] == 'completed' and prof['revision'] == 1
    assert db.tables['lesson_turns'] == []                                     # 一時データは削除
    # 再実行・並行の終了通知でも二重保存しない
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=_ok_eval()) == 'skipped'
    assert len(db.tables['lesson_notes']) == 1


def test_finalize_without_update_keeps_profile(store, db):
    lm.authorize(store, 'u', None)
    db.tables['lesson_profiles'][0].update({'level': 3, 'learning_plan': '計画A'})
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('user', 'free talk please')])
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=_ok_eval()) == 'completed'
    prof = db.tables['lesson_profiles'][0]
    assert prof['level'] == 3 and prof['learning_plan'] == '計画A' and prof['revision'] == 0


def test_empty_lesson_creates_no_note(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('ai', 'Hi! How are you?')])                      # 講師の挨拶だけ
    called = []
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: called.append(p)) == 'empty'
    assert not called and db.tables['lesson_notes'] == []
    assert db.tables['lesson_sessions'][0]['status'] == 'empty'


@pytest.mark.parametrize('raw', [
    'not json',
    json.dumps({'lesson_note': '  '}),
    json.dumps({'lesson_note': 'x', 'profile_update': {'level': 7}}),
    json.dumps({'lesson_note': 'x', 'profile_update': {'level': True}}),
    json.dumps({'lesson_note': 'x', 'profile_update': {'counseling_status': 'done'}}),
    json.dumps({'lesson_note': 'x', 'profile_update': {'learning_plan': 3}}),
])
def test_invalid_evaluation_is_failure_and_keeps_records(store, db, raw):
    lm.authorize(store, 'u', None)
    db.tables['lesson_profiles'][0]['level'] = 2
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('user', 'hello')])
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: raw) == 'failed'
    s = db.tables['lesson_sessions'][0]
    assert s['status'] == 'failed' and s['attempts'] == 1 and s['last_error']
    assert db.tables['lesson_notes'] == [] and db.tables['lesson_profiles'][0]['level'] == 2
    assert len(db.tables['lesson_turns']) == 1                                 # 発話は残す（再試行用）


def test_failed_lesson_is_retried_with_same_id_until_limit(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('user', 'hello')])

    def boom(prompt):
        raise RuntimeError('llm down')
    for i in range(lm.MAX_FINALIZE_ATTEMPTS):
        assert 'l1' in lm.begin_lesson(store, 'u', f'next{i}', now=db.clock)['to_finalize']
        assert lm.finalize_lesson(store, 'l1', 'u', evaluator=boom) == 'failed'
    assert 'l1' not in lm.begin_lesson(store, 'u', 'next_final', now=db.clock)['to_finalize']
    assert db.tables['lesson_notes'] == []


def test_retry_after_failure_saves_once(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('user', 'hello')])
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: 'bad') == 'failed'
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=_ok_eval()) == 'completed'
    assert len(db.tables['lesson_notes']) == 1


def test_eval_prompt_contains_whole_long_lesson(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('user', '最初に話した目標: 半年後のイタリア旅行')] +
           [(r, f'turn {i}') for i in range(60) for r in ('ai', 'user')])
    seen = []
    lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: (seen.append(p), json.dumps({'lesson_note': 'n'}))[1])
    assert '最初に話した目標: 半年後のイタリア旅行' in seen[0] and 'turn 59' in seen[0]  # 20件の上限なし


# ---------------------------------------------------------------- Live へ渡す記憶
def test_context_first_lesson_says_no_record_and_has_no_script(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    state = lm.load_memory_state(store, 'u', 'l1', [])
    assert state['status'] == lm.STATUS_EMPTY
    text = lm.build_lesson_memory_context(state, 'たろう', 'さん')
    assert '英会話のレッスンは初めて' in text and '呼び方: たろうさん' in text
    assert 'Welcome back' not in text and 'Hi! I\'m' not in text              # 固定の挨拶台本は入れない


def test_context_returning_user_has_profile_and_recent_notes_in_order(store, db):
    lm.authorize(store, 'u', None)
    db.tables['lesson_profiles'][0].update({'level': 2, 'counseling_status': 'completed',
                                            'learning_goal': 'イタリア旅行', 'learning_plan': '自己紹介→注文'})
    for i in range(7):
        lm.begin_lesson(store, 'u', f'l{i}', now=db.clock)
        _turns(store, f'l{i}', [('user', 'x')])
        lm.finalize_lesson(store, f'l{i}', 'u', evaluator=_ok_eval(note=f'メモ{i}'))
    lm.begin_lesson(store, 'u', 'now', now=db.clock)
    state = lm.load_memory_state(store, 'u', 'now', [])
    text = lm.build_lesson_memory_context(state)
    assert state['status'] == lm.STATUS_LOADED and state['total_notes'] == 7
    assert 'メモ0' not in text and 'メモ1' not in text                           # 直近5回
    assert text.index('メモ2') < text.index('メモ6') and 'レベル: 2' in text and '全7回' in text


def test_context_after_soft_reset_includes_current_lesson(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    _turns(store, 'l1', [('ai', 'What is your goal?'), ('user', 'I want to travel to Italy')])
    text = lm.build_lesson_memory_context(lm.load_memory_state(store, 'u', 'l1', []))
    assert '新しいレッスンではありません' in text and 'I want to travel to Italy' in text


def test_context_includes_previous_lesson_while_note_is_pending(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'old', now=db.clock)
    _turns(store, 'old', [('user', 'レストランの注文を練習したい')])
    r = lm.begin_lesson(store, 'u', 'new', now=db.clock)
    text = lm.build_lesson_memory_context(lm.load_memory_state(store, 'u', 'new', r['to_finalize']))
    assert '記録を作成中' in text and 'レストランの注文を練習したい' in text


@pytest.mark.parametrize('status,phrase', [
    (lm.STATUS_ERROR, '初めてのユーザーとして扱わず'),
    (lm.STATUS_DENIED, 'アクセスできません'),
    (lm.STATUS_UNAVAILABLE, '保存されません'),
])
def test_context_does_not_pretend_on_error(status, phrase):
    text = lm.build_lesson_memory_context({'status': status})
    assert phrase in text and '英会話プロフィール' not in text


# ---------------------------------------------------------------- 発話の記録
def test_recorder_writes_in_background_and_skips_blank(db):
    store = lm.LessonStore(client=db)
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    rec = lm.TurnRecorder(lambda: store)
    rec.append('l1', 'user', 'hello')
    rec.append('l1', 'ai', '   ')
    rec.append('l1', 'system', 'x')
    assert rec.flush()
    assert [(t['role'], t['text']) for t in db.tables['lesson_turns']] == [('user', 'hello')]
    assert db.tables['lesson_sessions'][0]['last_turn_at']


# ---------------------------------------------------------------- 初回カウンセリングを最初に行う
def test_first_lesson_puts_counseling_first(store, db):
    lm.authorize(store, 'u', None)
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    text = lm.build_lesson_memory_context(lm.load_memory_state(store, 'u', 'l1', []))
    assert '今回のレッスンの最初に行うこと（最優先）' in text and 'まだ行っていません' in text
    assert '目的と、当面の目標' in text and '英語で短いやり取りをして、今の英語力を確かめる' in text
    assert '自己申告だけでレベルを決めない' in text and '暫定のレベル' in text


def test_counseling_in_progress_continues_without_repeating(store, db):
    lm.authorize(store, 'u', None)
    db.tables['lesson_profiles'][0].update({'counseling_status': 'in_progress', 'learning_goal': 'イタリア旅行'})
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    text = lm.build_lesson_memory_context(lm.load_memory_state(store, 'u', 'l1', []))
    assert '途中です' in text and '聞き直さず' in text and 'イタリア旅行' in text


def test_counseling_done_or_resumed_lesson_has_no_counseling_instruction(store, db):
    lm.authorize(store, 'u', None)
    db.tables['lesson_profiles'][0].update({'counseling_status': 'completed', 'level': 2})
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    assert '最優先' not in lm.build_lesson_memory_context(lm.load_memory_state(store, 'u', 'l1', []))
    db.tables['lesson_profiles'][0]['counseling_status'] = 'not_started'
    store.add_turn('l1', 'user', 'I want to travel')                    # 接続の作り直し（同じレッスンの途中）
    assert '最優先' not in lm.build_lesson_memory_context(lm.load_memory_state(store, 'u', 'l1', []))
