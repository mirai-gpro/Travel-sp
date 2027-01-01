# -*- coding: utf-8 -*-
"""英会話レッスン Phase 2 改訂: REST（/api/lesson/result）と live_start の学習情報の結合テスト（偽の Supabase）。"""
import json
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_lesson_app_integration import _start, app_mod, client, db, lm, no_rest_greeting  # noqa: F401,E402
from test_lesson_progress_ui import _eval_with_promotion, _old_plan, _seed_plan  # noqa: E402
from test_lesson_phase2 import TURNS  # noqa: E402


def _result(client, **body):
    return client.post('/api/lesson/result', json=body)


def test_result_endpoint_requires_owner_and_returns_only_that_lesson(client, db):
    first = _start(client, 'user_a', lesson_id='lesson_1')
    key = first['lesson']['lesson_key']
    assert _result(client, user_id='user_a', lesson_id='lesson_1', lesson_key='bad').status_code == 403
    assert _result(client, user_id='user_a', lesson_id='lesson_1').status_code == 403
    assert _result(client, user_id='user_a', lesson_id='other', lesson_key=key).status_code == 404
    assert _result(client, user_id='', lesson_id='lesson_1', lesson_key=key).status_code == 400
    r = _result(client, user_id='user_a', lesson_id='lesson_1', lesson_key=key)
    assert r.status_code == 200 and r.get_json() == {'status': 'active', 'lesson_id': 'lesson_1'}

    store = lm.LessonStore()
    for role, text in TURNS:
        store.add_turn('lesson_1', role, text)
    _seed_plan(db, _old_plan())
    assert lm.finalize_lesson(lm.LessonStore(), 'lesson_1', 'user_a',
                              evaluator=lambda p: _eval_with_promotion()) == 'completed'
    got = _result(client, user_id='user_a', lesson_id='lesson_1', lesson_key=key).get_json()
    assert got['status'] == 'completed' and got['result']['after']['percent'] == 50
    assert 'lesson_key' not in json.dumps(got) and key not in json.dumps(got)

    # 別ユーザーは、正しい自分の鍵を持っていても他人の回を取れない
    other = _start(client, 'user_b', lesson_id='lesson_b')['lesson']['lesson_key']
    assert _result(client, user_id='user_b', lesson_id='lesson_1', lesson_key=other).status_code == 404


def test_result_endpoint_db_error_is_503_and_key_not_logged(client, db, caplog):
    caplog.set_level(logging.INFO)
    first = _start(client, 'user_a', lesson_id='lesson_1')
    key = first['lesson']['lesson_key']
    _result(client, user_id='user_a', lesson_id='lesson_1', lesson_key=key)
    assert all(key not in r.getMessage() for r in caplog.records)
    db.fail = True
    orig = db.table
    db.table = lambda name: (_ for _ in ()).throw(RuntimeError('db down'))
    assert _result(client, user_id='user_a', lesson_id='lesson_1', lesson_key=key).status_code == 503
    db.table = orig


def test_live_start_snapshot_reuses_loaded_state_with_one_db_call(client, db, caplog):
    caplog.set_level(logging.INFO)
    first = _start(client, 'user_a', lesson_id='lesson_1')
    sess = app_mod.SupportSession(first['session_id']).get_data()
    caplog.clear()
    status, ctx, state = app_mod._lesson_memory_load(sess['lesson'], {})
    loads = [r.getMessage() for r in caplog.records if '[StartupTiming] lesson_load_context' in r.getMessage()]
    assert len(loads) == 1 and 'db_calls=1' in loads[0]
    snap = lm.learner_snapshot(state)      # 追加の DB 呼び出しはしない（純粋関数）
    assert status == 'empty' and snap['is_first'] is True and snap['learner']['progress'] is None


def test_live_start_handler_emits_snapshot_to_own_room(client, db, monkeypatch):
    """live_start の lesson 分岐: lesson_memory_status に続いて lesson_ui_snapshot を本人へ送り、
    Live セッションに lesson_id と計画の stage_id を渡す（Live 接続そのものは起動しない）。"""
    first = _start(client, 'user_a', lesson_id='lesson_1')
    emitted = []
    monkeypatch.setattr(app_mod, 'emit', lambda ev, data=None, **kw: emitted.append((ev, data)))
    created = {}

    class _NoThread:
        def __init__(self, target=None, args=(), daemon=None, **kw):
            created['session'] = args[0] if args else None

        def start(self):
            pass
    monkeypatch.setattr(app_mod.threading, 'Thread', _NoThread)
    monkeypatch.setattr(app_mod, 'request', type('R', (), {'sid': 'sid-x'})())
    app_mod.handle_live_start({'session_id': first['session_id'], 'mode': 'lesson', 'language': 'ja'})
    names = [e for e, _ in emitted]
    assert names.index('lesson_memory_status') < names.index('lesson_ui_snapshot')
    snap = dict(emitted)['lesson_ui_snapshot']
    assert snap['lesson_id'] == 'lesson_1' and snap['is_first'] is True and 'lesson_key' not in json.dumps(snap)
    live = app_mod.active_live_sessions.pop('sid-x')
    assert live.lesson_ui == {'lesson_id': 'lesson_1', 'stage_ids': []} and snap['conn'] == live._lesson_ui_conn
