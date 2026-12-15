# -*- coding: utf-8 -*-
"""英会話レッスン Phase 1: 既存サーバーへの組み込み部分（REST・Live の lesson 分岐）の結合テスト。
Supabase・評価 LLM・Google Cloud のクライアントは偽物を使う。コンシェルジュの経路が変わらないことも確認する。"""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault('GEMINI_API_KEY', 'dummy-for-tests')

from google.cloud import speech, texttospeech  # noqa: E402
texttospeech.TextToSpeechClient = lambda *a, **k: object()
speech.SpeechClient = lambda *a, **k: object()

import app_customer_support as app_mod  # noqa: E402
import lesson_memory as lm  # noqa: E402
import live_api_handler as lah  # noqa: E402
from test_lesson_memory import FakeDB  # noqa: E402


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(lm.LessonStore, '__init__', lambda self, client=None: setattr(self, 'client', fake))
    monkeypatch.setattr(app_mod, 'LONG_TERM_MEMORY_ENABLED', True)
    # 共通プロフィール（user_profiles）は既存の LongTermMemory 経由。ここでは「未登録」にする
    monkeypatch.setattr(app_mod.lesson_memory, 'finalize_in_background',
                        lambda ids, uid, store_factory=None: fake.__dict__.setdefault('finalized', []).extend(ids))
    import support_core
    monkeypatch.setattr(support_core, 'LONG_TERM_MEMORY_ENABLED', False)
    return fake


@pytest.fixture
def client():
    app_mod.app.config['TESTING'] = True
    return app_mod.app.test_client()


def _start(client, user_id, lesson_id=None, key=None, mode='lesson'):
    r = client.post('/api/session/start', json={
        'user_info': {'user_id': user_id, 'lesson_id': lesson_id, 'lesson_key': key},
        'language': 'ja', 'mode': mode})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


@pytest.fixture(autouse=True)
def no_rest_greeting(monkeypatch):
    # /api/session/start の既存の REST 初回メッセージ生成（Gemini 呼び出し）は偽物にする
    monkeypatch.setattr(app_mod.SupportAssistant, 'get_initial_message', lambda self: 'hello')


def test_session_start_lesson_issues_key_and_lesson_id(client, db):
    data = _start(client, 'user_a', lesson_id='lesson_tab1')
    assert data['lesson']['memory_status'] == 'ok' and data['lesson']['lesson_key']
    assert data['lesson']['lesson_id'] == 'lesson_tab1'
    again = _start(client, 'user_a', lesson_id='lesson_tab1', key=data['lesson']['lesson_key'])
    assert again['lesson']['lesson_id'] == 'lesson_tab1' and 'lesson_key' not in again['lesson']
    assert len(db.tables['lesson_sessions']) == 1                       # ソフトリセットで増えない


def test_session_start_without_key_is_denied_not_first_visit(client, db):
    _start(client, 'user_a')
    data = _start(client, 'user_a')                                      # 他人が user_id だけ指定
    assert data['lesson'] == {'memory_status': 'denied'}
    sess = app_mod.SupportSession(data['session_id']).get_data()
    assert sess['lesson']['status'] == 'denied'


def test_session_start_db_error_is_reported(client, db):
    db.fail = True
    data = _start(client, 'user_a')
    assert data['lesson'] == {'memory_status': 'error'}


def test_concierge_session_start_is_unchanged(client, db):
    data = _start(client, 'user_a', mode='concierge')
    assert 'lesson' not in data and db.tables['lesson_profiles'] == []


def test_lesson_end_requires_owner_key(client, db):
    first = _start(client, 'user_a', lesson_id='lesson_1')
    key = first['lesson']['lesson_key']
    r = client.post('/api/lesson/end', json={'user_id': 'user_a', 'lesson_id': 'lesson_1'})
    assert r.status_code == 403
    r = client.post('/api/lesson/end', json={'user_id': 'user_a', 'lesson_id': 'lesson_1', 'lesson_key': 'x'})
    assert r.status_code == 403
    r = client.post('/api/lesson/end', json={'user_id': 'user_a', 'lesson_id': 'nope', 'lesson_key': key})
    assert r.status_code == 404
    r = client.post('/api/lesson/end', json={'user_id': 'user_a', 'lesson_id': 'lesson_1', 'lesson_key': key})
    assert r.status_code == 202 and db.finalized == ['lesson_1']


def test_lesson_memory_context_goes_into_live_prompt(client, db):
    first = _start(client, 'user_a', lesson_id='lesson_1')
    store = lm.LessonStore()
    store.add_turn('lesson_1', 'user', 'イタリア旅行のために英語を話したい')
    sess = app_mod.SupportSession(first['session_id']).get_data()
    status, context = app_mod._lesson_memory_context(sess['lesson'], {'preferred_name': 'たろう',
                                                                       'name_honorific': 'さん'})
    assert status == 'empty'
    prompt = lah.build_system_instruction('lesson', user_profile={
        'is_first_visit': False, 'preferred_name': 'たろう', 'name_honorific': 'さん',
        'lesson_teacher_name': 'Lisa', 'lesson_memory_context': context,
    }, system_prompts={'lesson': {'ja': 'あなたの名前は{teacher_name}。\n{user_context}\n本文'}}, language='ja')
    assert 'あなたの名前はLisa' in prompt and 'イタリア旅行のために英語を話したい' in prompt
    assert '{user_context}' not in prompt and 'Welcome back' not in prompt


def test_lesson_context_reports_error_when_db_down(client, db):
    first = _start(client, 'user_a', lesson_id='lesson_1')
    sess = app_mod.SupportSession(first['session_id']).get_data()
    db.fail = True
    status, context = app_mod._lesson_memory_context(sess['lesson'], {})
    assert status == 'error' and '初めてのユーザーとして扱わず' in context


def test_history_listener_receives_confirmed_turns_without_changing_history_limit():
    s = lah.LiveAPISession.__new__(lah.LiveAPISession)
    s.conversation_history = []
    got = []
    s.history_listener = lambda role, text: got.append((role, text))
    for i in range(30):
        s._add_to_history('user' if i % 2 else 'ai', f't{i}')
    assert len(got) == 30 and len(s.conversation_history) == 20         # 再接続用の上限は従来どおり
    s.history_listener = lambda role, text: 1 / 0                       # 記録側の失敗で会話を止めない
    s._add_to_history('user', 'x')
    assert s.conversation_history[-1]['text'] == 'x'


def test_lesson_without_memory_context_keeps_existing_behavior():
    ctx = lah._build_lesson_user_context({'is_first_visit': True, 'lesson_teacher_name': 'Lisa'})
    assert "I'm Lisa" in ctx                                             # 記憶コンテキストが無い場合は従来の分岐


# ---------------------------------------------------------------- 画面表示は講師（LLM）が決める（show_on_screen）
class _FakeSocketIO:
    def __init__(self):
        self.events = []

    def emit(self, event, data=None, room=None, **kw):
        self.events.append((event, data, room))


class _FakeLive:
    def __init__(self):
        self.responses = []

    async def send_tool_response(self, function_responses):
        self.responses.extend(function_responses)


def _lesson_session(mode='lesson'):
    s = lah.LiveAPISession.__new__(lah.LiveAPISession)
    s.mode, s.client_sid, s.socketio = mode, 'sid-1', _FakeSocketIO()
    return s


def _call(s, name, args):
    import asyncio
    from types import SimpleNamespace as NS
    live = _FakeLive()
    asyncio.run(s._handle_tool_call(NS(function_calls=[NS(name=name, args=args, id='c1')]), live))
    return live


def test_show_on_screen_is_only_in_lesson_tools():
    s = lah.LiveAPISession.__new__(lah.LiveAPISession)
    s.system_prompt, s.conversation_history, s.language, s.voice_model, s.live_voice = 'x', [], 'ja', '', ''
    s.mode = 'lesson'
    names = [d.name for d in s._build_config()['tools'][0].function_declarations]
    assert names == ['update_user_profile', 'show_on_screen']
    assert lah.SHOW_ON_SCREEN_DECLARATION.behavior == lah.types.Behavior.NON_BLOCKING
    s.mode = 'concierge'
    assert 'show_on_screen' not in [d.name for d in s._build_config()['tools'][0].function_declarations]


def test_show_on_screen_emits_card_and_silent_response():
    s = _lesson_session()
    live = _call(s, 'show_on_screen', {'text': 'breach of contract', 'meaning': '契約違反'})
    assert s.socketio.events == [('lesson_display', {'text': 'breach of contract', 'meaning': '契約違反'}, 'sid-1')]
    r = live.responses[0]
    assert r.name == 'show_on_screen' and r.scheduling == lah.types.FunctionResponseScheduling.SILENT


def test_show_on_screen_without_text_shows_nothing_but_still_responds():
    s = _lesson_session()
    live = _call(s, 'show_on_screen', {'text': '  '})
    assert s.socketio.events == [] and len(live.responses) == 1


def test_show_on_screen_ignored_outside_lesson():
    s = _lesson_session(mode='concierge')
    live = _call(s, 'show_on_screen', {'text': 'x'})
    assert s.socketio.events == [] and live.responses == []
