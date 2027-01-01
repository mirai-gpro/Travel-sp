# -*- coding: utf-8 -*-
"""英会話レッスン Phase 2 改訂（レッスン体験・目標進捗表示）のサーバー側の検証。
- 達成度の計算（practical / retained だけを到達に数える。計画なしは未確定）
- 本人向けの投影（カルテ・講師メモ・鍵を出さない）
- 終了結果（検証済みの旧／新の計画から数値を決める。比較できない時は増分なし）
- update_lesson_ui（Live → 画面。検証・room 限定・順序番号・SILENT 応答）
- live_start の lesson_ui_snapshot（追加の DB 呼び出しなし）と /api/lesson/result の認可
Supabase・評価 LLM は偽物（模擬記録）。本番ユーザーの記録は使わない。"""
import asyncio
import json
import os
import sys
from datetime import timedelta
from types import SimpleNamespace as NS

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('GEMINI_API_KEY', 'dummy-for-tests')

import lesson_curriculum as lc  # noqa: E402
import lesson_memory as lm  # noqa: E402
from test_lesson_memory import FakeDB  # noqa: E402
from test_lesson_phase2 import TURNS, _claim, _lesson, _plan, _pnote, _profile, _stage  # noqa: E402


def _plan_n(n_done, n_total, done_status='practical'):
    stages = [_stage(f'stage_{i:02d}', done_status if i <= n_done else 'not_started', f'項目{i}')
              for i in range(1, n_total + 1)]
    return _plan(*stages)


# ---------------------------------------------------------------- 達成度の計算
@pytest.mark.parametrize('done, total, pct', [(4, 10, 40), (5, 10, 50), (0, 10, 0), (1, 3, 33), (2, 3, 67)])
def test_progress_counts_only_mastery_statuses(done, total, pct):
    assert lc.progress_of(_plan_n(done, total)) == {'achieved': done, 'total': total, 'percent': pct}


def test_progress_counts_retained_but_not_in_progress():
    p = _plan(_stage('a', 'retained'), _stage('b', 'in_progress'), _stage('c', 'practical'), _stage('d'))
    assert lc.progress_of(p) == {'achieved': 2, 'total': 4, 'percent': 50}


@pytest.mark.parametrize('plan', [None, {}, {'stages': []}])
def test_no_plan_is_undetermined_not_zero(plan):
    assert lc.progress_of(plan) is None


# ---------------------------------------------------------------- 本人向けの投影
def test_projection_hides_coach_data_and_key():
    plan = _plan(_stage('stage_01', 'practical', '注文できる'), _stage('stage_02', 'in_progress', '聞き返せる'),
                 target='stage_02')
    plan['stages'][0]['coach_note'] = '講師だけが見るメモ'
    prof = {'level': 2, 'learning_goal': '2か月後の旅行で英語で行動できる', 'counseling_status': 'completed',
            'learning_plan': lc.serialize(lc.validate_plan(plan)),
            'profile_note': lc.serialize(_pnote(obs=('講師の見立て',))), 'access_key_hash': 'h', 'revision': 3}
    out = lc.project_for_learner(prof)
    dumped = json.dumps(out, ensure_ascii=False)
    assert '講師だけが見るメモ' not in dumped and '講師の見立て' not in dumped and 'access_key_hash' not in dumped
    assert out['goal'] == '2か月後の旅行で英語で行動できる' and out['level'] == 2
    assert out['progress'] == {'achieved': 1, 'total': 2, 'percent': 50}
    assert out['stages'] == [{'stage_id': 'stage_01', 'title': '注文できる', 'status': 'practical'},
                             {'stage_id': 'stage_02', 'title': '聞き返せる', 'status': 'in_progress'}]
    assert out['next_intent']['target_title'] == '聞き返せる'


@pytest.mark.parametrize('legacy', [None, '', '旧形式の自由記述の計画', '{broken'])
def test_projection_of_legacy_plan_has_no_progress(legacy):
    out = lc.project_for_learner({'learning_plan': legacy, 'learning_goal': '旅行'})
    assert out['has_plan'] is False and out['progress'] is None and out['stages'] == [] and out['goal'] == '旅行'


# ---------------------------------------------------------------- 終了結果
def _prof(plan, goal='旅行で英語を使う', level=2):
    return {'learning_plan': lc.serialize(lc.validate_plan(plan)) if plan else None,
            'learning_goal': goal, 'level': level}


def test_result_comparable_delta_and_newly_achieved():
    old = _plan_n(4, 10)
    new = _plan_n(5, 10)
    r = lc.build_lesson_result('l1', _prof(old), {'learning_plan': lc.serialize(lc.validate_plan(new))},
                               {'achievements': ['項目5ができた'], 'plan_change_reason': None}, stale=False)
    assert r['before'] == {'achieved': 4, 'total': 10, 'percent': 40}
    assert r['after'] == {'achieved': 5, 'total': 10, 'percent': 50}
    assert r['comparable'] is True and r['delta_points'] == 10 and r['newly_achieved'] == ['項目5']
    assert r['plan_changed'] is True   # 計画 JSON の status が変わった（項目の母集団は同じなので比較可能）


def test_result_unchanged_plan_is_zero_delta():
    old = _plan_n(4, 10)
    r = lc.build_lesson_result('l1', _prof(old), None, {'achievements': [], 'plan_change_reason': None}, False)
    assert r['comparable'] is True and r['delta_points'] == 0 and r['newly_achieved'] == []
    assert r['plan_changed'] is False


@pytest.mark.parametrize('change', ['add_stage', 'remove_stage', 'rename_stage', 'goal_summary', 'learning_goal'])
def test_result_not_comparable_when_items_or_goal_change(change):
    old = _plan_n(4, 10)
    new = json.loads(json.dumps(old))
    upd = {}
    if change == 'add_stage':
        new['stages'].append(_stage('stage_11', title='項目11'))
    elif change == 'remove_stage':
        new['stages'].pop()
        new['next_session_intent']['target_stage_id'] = 'stage_01'
    elif change == 'rename_stage':
        new['stages'][9]['title'] = '別の項目'
    elif change == 'goal_summary':
        new['goal_summary'] = '仕事で英語を使う'
    else:
        upd['learning_goal'] = '仕事で英語を使う'
    if change != 'learning_goal':
        upd['learning_plan'] = lc.serialize(lc.validate_plan(new))
    r = lc.build_lesson_result('l1', _prof(old), upd, {'achievements': [], 'plan_change_reason': '目的が変わった'}, False)
    assert r['comparable'] is False and r['delta_points'] is None
    assert r['plan_changed'] is True and r['plan_change_reason'] == '目的が変わった'


def test_result_first_plan_is_baseline_not_increase():
    new = _plan_n(2, 8)
    r = lc.build_lesson_result('l1', _prof(None), {'learning_plan': lc.serialize(lc.validate_plan(new))},
                               {'achievements': [], 'plan_change_reason': None}, False)
    assert r['before'] is None and r['after']['percent'] == 25 and r['baseline'] is True
    assert r['comparable'] is False and r['delta_points'] is None


def test_result_stale_profile_gives_no_delta():
    r = lc.build_lesson_result('l1', _prof(_plan_n(4, 10)),
                               {'learning_plan': lc.serialize(lc.validate_plan(_plan_n(5, 10)))},
                               {'achievements': [], 'plan_change_reason': None}, stale=True)
    assert r['before'] is None and r['comparable'] is False and r['delta_points'] is None
    assert r['newly_achieved'] == []


def test_result_no_plan_at_all_is_null():
    r = lc.build_lesson_result('l1', _prof(None), None, {'achievements': [], 'plan_change_reason': None}, False)
    assert r['before'] is None and r['after'] is None and r['comparable'] is False and r['baseline'] is False


def test_result_block_roundtrip_and_body_is_kept():
    res = {'schema_version': 1, 'lesson_id': 'l1', 'after': None}
    note = f"本文\n\n{lc.format_result_block(res)}"
    body, got = lc.split_result_block(note)
    assert body == '本文' and got == res
    assert lc.split_result_block('本文だけ') == ('本文だけ', None)
    broken = f"本文\n\n{lc.RESULT_BEGIN}{{broken{lc.RESULT_END}"
    assert lc.split_result_block(broken) == ('本文', None)


@pytest.mark.parametrize('bad', [[], 'x', {'achievements': 'x'}, {'achievements': ['a', 'b', 'c']},
                                 {'achievements': ['']}, {'achievements': [], 'plan_change_reason': 3}])
def test_learner_summary_type_errors(bad):
    with pytest.raises(lc.CurriculumError):
        lc.validate_learner_summary(bad)


def test_learner_summary_missing_is_empty():
    assert lc.validate_learner_summary(None) == {'achievements': [], 'plan_change_reason': None}


# ---------------------------------------------------------------- finalize で保存され、LLM 入力には混ざらない
@pytest.fixture
def db():
    return FakeDB()


@pytest.fixture
def store(db):
    return lm.LessonStore(client=db)


def _seed_plan(db, plan, goal='来年イタリアに旅行する'):
    prof = _profile(db)
    prof['learning_plan'] = lc.serialize(lc.validate_plan(plan))
    prof['learning_goal'] = goal
    prof['counseling_status'] = 'completed'


def _eval_with_promotion(summary=None):
    plan = _plan(_stage('stage_01', 'practical', '料理や飲み物を注文できる'),
                 _stage('stage_02', title='想定外の質問に聞き返して対応できる'))
    obj = {'lesson_note': '注文を練習した。', 'profile_update': {'learning_plan': plan},
           'change_claims': [_claim('learning_plan', 4, 'Could I have a glass of water, please?',
                                    stage_id='stage_01')],
           'not_assessed': ['pronunciation']}
    if summary is not None:
        obj['learner_summary'] = summary
    return json.dumps(obj, ensure_ascii=False)


def _old_plan():
    return _plan(_stage('stage_01', 'in_progress', '料理や飲み物を注文できる'),
                 _stage('stage_02', title='想定外の質問に聞き返して対応できる'))


def test_finalize_saves_structured_result_with_verified_numbers(store, db):
    _lesson(store, db)
    _seed_plan(db, _old_plan())
    out = lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: _eval_with_promotion(
        {'achievements': ['水を注文できました'], 'plan_change_reason': None}))
    assert out == 'completed'
    note = db.tables['lesson_notes'][0]['lesson_note']
    body, res = lc.split_result_block(note)
    assert body.startswith('注文を練習した。') and '【記録の変更と根拠' in body
    assert res['lesson_id'] == 'l1' and res['before']['percent'] == 0 and res['after']['percent'] == 50
    assert res['comparable'] is True and res['delta_points'] == 50
    assert res['newly_achieved'] == ['料理や飲み物を注文できる'] and res['achievements'] == ['水を注文できました']
    assert res['next_intent'] == '聞き返しながら対応する'
    # 次の評価・Live の記憶には構造化部分を入れない
    assert lc.RESULT_BEGIN not in lm._format_notes(db.tables['lesson_notes'])


def test_finalize_marks_stale_when_profile_updated_after_lesson_start(store, db):
    _lesson(store, db)
    _seed_plan(db, _old_plan())
    started = lm._parse_ts(db.tables['lesson_sessions'][0]['started_at'])
    _profile(db)['updated_at'] = (started + timedelta(seconds=30)).isoformat()   # 別のレッスンの保存が途中で入った
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: _eval_with_promotion()) == 'completed'
    _, res = lc.split_result_block(db.tables['lesson_notes'][0]['lesson_note'])
    assert res['stale'] is True and res['before'] is None and res['delta_points'] is None
    assert res['newly_achieved'] == []


def test_finalize_rejects_bad_summary_and_keeps_records(store, db):
    _lesson(store, db)
    _seed_plan(db, _old_plan())
    before = dict(_profile(db))
    out = lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: _eval_with_promotion({'achievements': 'x'}))
    assert out == 'failed' and db.tables['lesson_notes'] == [] and _profile(db) == before
    assert db.tables['lesson_sessions'][0]['status'] == 'failed'


def test_eval_prompt_asks_summary_but_not_numbers():
    assert 'learner_summary' in lm.EVAL_PROMPT_JA and '達成度の数値・百分率は書かないでください' in lm.EVAL_PROMPT_JA


# ---------------------------------------------------------------- 終了結果の取得（本人だけ・対象回だけ）
def _key_and_lesson(store, db):
    auth = lm.authorize(store, 'u', None)
    key = auth['issued_key']
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    for role, text in TURNS:
        store.add_turn('l1', role, text)
    return key


def test_get_result_states_and_authorization(store, db):
    key = _key_and_lesson(store, db)
    _seed_plan(db, _old_plan())
    assert lm.get_lesson_result(store, 'u', 'wrong', 'l1') == {'status': 'denied'}
    assert lm.get_lesson_result(store, 'u', key, 'nope') == {'status': 'not_found'}
    assert lm.get_lesson_result(store, 'u', key, 'l1') == {'status': 'active'}
    lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: 'not json')
    assert lm.get_lesson_result(store, 'u', key, 'l1') == {'status': 'failed'}
    db.tables['lesson_sessions'][0]['attempts'] = lm.MAX_FINALIZE_ATTEMPTS
    assert lm.get_lesson_result(store, 'u', key, 'l1') == {'status': 'retry_exhausted'}
    db.tables['lesson_sessions'][0]['attempts'] = 1
    lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: _eval_with_promotion())
    got = lm.get_lesson_result(store, 'u', key, 'l1')
    assert got['status'] == 'completed' and got['result']['lesson_id'] == 'l1'
    assert got['result']['after'] == {'achieved': 1, 'total': 2, 'percent': 50}


def test_get_result_for_other_users_lesson_is_not_found(store, db):
    _key_and_lesson(store, db)
    other = lm.authorize(store, 'v', None)['issued_key']
    assert lm.get_lesson_result(store, 'v', other, 'l1') == {'status': 'not_found'}


def test_get_result_empty_lesson(store, db):
    key = lm.authorize(store, 'u', None)['issued_key']
    lm.begin_lesson(store, 'u', 'l1', now=db.clock)
    assert lm.finalize_lesson(store, 'l1', 'u', evaluator=lambda p: 1 / 0) == 'empty'
    assert lm.get_lesson_result(store, 'u', key, 'l1') == {'status': 'empty'}


def test_get_result_completed_note_without_block_has_null_result(store, db):
    """Phase 2 以前に保存された回（構造化結果なし）は結果なしとして返す（過去回の差分を再計算しない）。"""
    key = _key_and_lesson(store, db)
    db.tables['lesson_sessions'][0]['status'] = 'completed'
    db.tables['lesson_notes'].append({'id': 99, 'lesson_id': 'l1', 'user_id': 'u', 'lesson_note': '旧メモ',
                                      'started_at': None, 'created_at': None})
    assert lm.get_lesson_result(store, 'u', key, 'l1') == {'status': 'completed', 'result': None}


# ---------------------------------------------------------------- 起動時の投影
def test_snapshot_first_only_when_empty_and_not_resumed():
    assert lm.learner_snapshot({'status': 'empty', 'profile': {}, 'current_turns': []})['is_first'] is True
    assert lm.learner_snapshot({'status': 'empty', 'profile': {},
                                'current_turns': [{'role': 'user', 'text': 'x'}]})['is_first'] is False
    for st in ('error', 'denied', 'unavailable'):
        s = lm.learner_snapshot({'status': st})
        assert s['is_first'] is False and s['learner'] is None


def test_snapshot_uses_only_loaded_state():
    st = {'status': 'loaded', 'profile': {'learning_plan': lc.serialize(lc.validate_plan(_plan_n(4, 10))),
                                          'learning_goal': 'g', 'level': 2, 'profile_note': 'x'},
          'notes': [{'lesson_note': 'n'}], 'current_turns': [], 'pending': [[{'role': 'user', 'text': 'y'}]]}
    s = lm.learner_snapshot(st)
    assert s['learner']['progress']['percent'] == 40 and s['previous_pending'] is True
    assert 'profile_note' not in json.dumps(s)


# ---------------------------------------------------------------- Live の記憶: 継続時の復習提案
def _state(counseling='completed', notes=True, current=False, pending=False):
    return {'status': 'loaded', 'profile': {'counseling_status': counseling, 'level': 2},
            'notes': [{'lesson_note': '前回はホテルのチェックインを練習', 'started_at': None}] if notes else [],
            'total_notes': 1 if notes else 0,
            'current_turns': [{'role': 'user', 'text': 'x'}] if current else [],
            'pending': [[{'role': 'user', 'text': 'y'}]] if pending else []}


def test_returning_user_gets_review_proposal_but_not_on_resume():
    assert '復習してから進むか' in lm.build_lesson_memory_context(_state())
    assert '復習してから進むか' not in lm.build_lesson_memory_context(_state(current=True))
    assert '復習してから進むか' not in lm.build_lesson_memory_context(_state(counseling='in_progress'))
    assert '作成中の部分があります' in lm.build_lesson_memory_context(_state(pending=True))


def test_policy_allows_sharing_provisional_level_and_mentions_ui_tool():
    ctx = lm.build_lesson_memory_context(_state(counseling='not_started', notes=False))
    assert '口頭で発表する必要はありません' not in ctx
    assert '暫定のレベルと進め方を本人に伝えてください' in ctx and 'update_lesson_ui' in ctx


# ---------------------------------------------------------------- update_lesson_ui（Live → 画面）
def test_validate_ui_update():
    ok = lc.validate_ui_update({'phase': 'lesson', 'focus_stage_id': 's1', 'provisional_level': 2.0}, ['s1'])
    assert ok == {'phase': 'lesson', 'display_goal': None, 'provisional_level': 2, 'focus_stage_id': 's1',
                  'plan_items': None}
    for bad in [{'phase': 'x'}, {}, {'phase': 'goal', 'provisional_level': 6},
                {'phase': 'goal', 'provisional_level': True}, {'phase': 'goal', 'focus_stage_id': 'zz'},
                {'phase': 'result', 'plan_items': 'x'}, {'phase': 'result', 'plan_items': ['']}, 'x']:
        with pytest.raises(lc.CurriculumError):
            lc.validate_ui_update(bad, ['s1'])
    long = lc.validate_ui_update({'phase': 'goal', 'display_goal': 'あ' * 500}, [])
    assert len(long['display_goal']) == lc.MAX_UI_GOAL_LEN


def _live_session(lesson_ui):
    from google.cloud import speech, texttospeech
    texttospeech.TextToSpeechClient = lambda *a, **k: object()
    speech.SpeechClient = lambda *a, **k: object()
    import live_api_handler as lah
    from test_lesson_app_integration import _FakeLive, _FakeSocketIO
    s = lah.LiveAPISession.__new__(lah.LiveAPISession)
    s.mode, s.client_sid, s.socketio = 'lesson', 'sid-1', _FakeSocketIO()
    s.lesson_ui, s._lesson_ui_conn, s._lesson_ui_seq = lesson_ui, 'c0', 0
    return s, lah, _FakeLive


def _call(s, fake_live_cls, args):
    live = fake_live_cls()
    asyncio.run(s._handle_tool_call(NS(function_calls=[NS(name='update_lesson_ui', args=args, id='c1')]), live))
    return live


def test_update_lesson_ui_emits_to_room_with_order_and_silent_response():
    s, lah, FL = _live_session({'lesson_id': 'l1', 'stage_ids': ['stage_01']})
    live = _call(s, FL, {'phase': 'assessment'})
    live2 = _call(s, FL, {'phase': 'lesson', 'focus_stage_id': 'stage_01'})
    (ev1, d1, room1), (ev2, d2, room2) = s.socketio.events
    assert ev1 == ev2 == 'lesson_ui_update' and room1 == room2 == 'sid-1'
    assert (d1['lesson_id'], d1['conn'], d1['seq'], d1['phase']) == ('l1', 'c0', 1, 'assessment')
    assert (d2['seq'], d2['focus_stage_id']) == (2, 'stage_01')
    for lv in (live, live2):
        assert lv.responses[0].scheduling == lah.types.FunctionResponseScheduling.SILENT


def test_update_lesson_ui_invalid_or_unauthorized_does_not_emit_but_responds():
    s, lah, FL = _live_session({'lesson_id': 'l1', 'stage_ids': []})
    live = _call(s, FL, {'phase': 'lesson', 'focus_stage_id': 'not_in_plan'})
    assert s.socketio.events == [] and live.responses[0].response == {'result': '表示を更新できませんでした'}
    s2, _, FL2 = _live_session(None)       # 記憶を使えない（認可なし）レッスン
    live2 = _call(s2, FL2, {'phase': 'purpose'})
    assert s2.socketio.events == [] and len(live2.responses) == 1


def test_update_lesson_ui_ignored_outside_lesson():
    s, lah, FL = _live_session({'lesson_id': 'l1', 'stage_ids': []})
    s.mode = 'concierge'
    _call(s, FL, {'phase': 'purpose'})
    assert s.socketio.events == []
    c = lah.LiveAPISession.__new__(lah.LiveAPISession)
    c.system_prompt, c.conversation_history, c.language, c.voice_model, c.live_voice = 'x', [], 'ja', '', ''
    c.mode = 'concierge'
    assert 'update_lesson_ui' not in [d.name for d in c._build_config()['tools'][0].function_declarations]


# ---------------------------------------------------------------- 実 PostgreSQL: 既存 lesson_finalize() の updated_at で比較可否が決まる
PG_DSN = os.environ.get('LESSON_TEST_PG_DSN')


@pytest.mark.skipif(not PG_DSN, reason='LESSON_TEST_PG_DSN が未設定')
def test_pg_consecutive_lessons_comparable_and_concurrent_is_stale():
    psycopg = pytest.importorskip('psycopg')
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
    c = psycopg.connect(PG_DSN, autocommit=True, row_factory=dict_row)
    try:
        c.execute('drop schema if exists public cascade; create schema public;')
        for role in ('anon', 'authenticated'):
            c.execute(f"do $$ begin if not exists (select 1 from pg_roles where rolname = '{role}') "
                      f"then create role {role}; end if; end $$;")
        mig = os.path.join(HERE, 'lesson_memory_migrations')
        for f in ('001_lesson_memory.sql', '002_lesson_startup_rpc.sql'):
            c.execute(open(os.path.join(mig, f), encoding='utf-8').read())

        class S(lm.LessonStore):
            def __init__(self):
                self.client = None

            def claim_for_finalize(self, lid, uid):
                return c.execute("update lesson_sessions set status='finalizing' where lesson_id=%s and user_id=%s "
                                 "and status in ('active','failed') returning *", (lid, uid)).fetchone()

            def get_turns(self, lid):
                return c.execute('select role, text, created_at from lesson_turns where lesson_id=%s order by id',
                                 (lid,)).fetchall()

            def get_profile(self, uid):
                return c.execute('select * from lesson_profiles where user_id=%s', (uid,)).fetchone()

            def recent_notes(self, uid, limit=lm.NOTES_IN_CONTEXT):
                return []

            def mark_failed(self, lid, attempts, error):
                c.execute("update lesson_sessions set status='failed', attempts=%s, last_error=%s where lesson_id=%s",
                          (attempts, error[:500], lid))

            def finalize(self, lid, uid, note, upd, rev):
                c.execute('select lesson_finalize(%s,%s,%s,%s,%s)',
                          (lid, uid, note, Jsonb(upd) if upd else None, rev))

        def new_lesson(lid):
            c.execute("insert into lesson_sessions (lesson_id, user_id, status) values (%s,'u','active')", (lid,))
            for role, text in TURNS:
                c.execute('insert into lesson_turns (lesson_id, role, text) values (%s,%s,%s)', (lid, role, text))

        def result(lid):
            note = c.execute('select lesson_note from lesson_notes where lesson_id=%s', (lid,)).fetchone()
            return lc.split_result_block(note['lesson_note'])[1]

        c.execute("insert into lesson_profiles (user_id, access_key_hash, learning_plan, learning_goal) "
                  "values ('u','h',%s,'来年イタリアに旅行する')", (lc.serialize(lc.validate_plan(_old_plan())),))
        s = S()
        new_lesson('l1')
        new_lesson('l2')              # l1 の保存より前に始まった並行レッスン
        assert lm.finalize_lesson(s, 'l1', 'u', evaluator=lambda p: _eval_with_promotion()) == 'completed'
        r1 = result('l1')
        assert r1['comparable'] is True and r1['delta_points'] == 50 and r1['stale'] is False
        assert lm.finalize_lesson(s, 'l2', 'u', evaluator=lambda p: json.dumps(
            {'lesson_note': '復習した。', 'profile_update': None, 'change_claims': [], 'not_assessed': []})) == 'completed'
        r2 = result('l2')
        assert r2['stale'] is True and r2['before'] is None and r2['delta_points'] is None
        assert r2['after'] == {'achieved': 1, 'total': 2, 'percent': 50}
        new_lesson('l3')              # 保存の後に始まったレッスンは比較できる
        assert lm.finalize_lesson(s, 'l3', 'u', evaluator=lambda p: json.dumps(
            {'lesson_note': '会話した。', 'profile_update': None, 'change_claims': [], 'not_assessed': []})) == 'completed'
        r3 = result('l3')
        assert r3['stale'] is False and r3['comparable'] is True and r3['delta_points'] == 0
    finally:
        c.close()
