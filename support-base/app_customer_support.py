
# -*- coding: utf-8 -*-
"""
汎用カスタマーサポートシステム (Gemini API版) - 改善版
モジュール分割版(3ファイル構成)

分割構成:
- api_integrations.py: 外部API連携
- support_core.py: ビジネスロジック・コアクラス
- app_customer_support.py: Webアプリケーション層(本ファイル)
"""
import os
import re
import json
import time
import base64
import logging
import threading
import asyncio
import queue
import requests
from datetime import datetime
from flask import Flask, request, jsonify, render_template
from flask_cors import CORS
from flask_socketio import SocketIO, emit
from google import genai
from google.genai import types
from google.cloud import texttospeech
from google.cloud import speech

# 新しいモジュールからインポート
from api_integrations import (
    enrich_shops_with_photos,
    extract_area_from_text,
    GOOGLE_PLACES_API_KEY
)
from support_core import (
    load_system_prompts,
    INITIAL_GREETINGS,
    SYSTEM_PROMPTS,
    SupportSession,
    SupportAssistant,
    gemini_client
)
from live_api_handler import LiveAPISession, build_system_instruction
from new_shop_recommendation.contracts import ConfigError as NewShopConfigError

# 新ショップ推薦エンジン（初回利用時に環境変数から構築。GEMINI_RECOMMEND_API_KEY 未設定なら設定エラー）
_new_shop_orchestrator = None
_new_shop_orchestrator_lock = threading.Lock()


def _get_new_shop_orchestrator():
    global _new_shop_orchestrator
    with _new_shop_orchestrator_lock:
        if _new_shop_orchestrator is None:
            from new_shop_recommendation.orchestrator import build_from_env
            _new_shop_orchestrator = build_from_env()
        return _new_shop_orchestrator


# M4 プレビュー専用: R2.0 の会話プロンプト（486dace の prompts/concierge_v11_{ja,en}.txt をそのまま同梱。GCS は変えない）
_concierge_v11_cache = None


def _concierge_v11():
    global _concierge_v11_cache
    if _concierge_v11_cache is None:
        out = {}
        for lang in ('ja', 'en'):
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'prompts', f'concierge_v11_{lang}.txt')
            try:
                with open(path, 'r', encoding='utf-8') as f:
                    out[lang] = f.read()
            except FileNotFoundError:
                logger.warning(f"[Prompt] concierge_v11 がありません: {path}")
        _concierge_v11_cache = out
    return _concierge_v11_cache


# M4 プレビュー専用: NEW_SHOP_FLOW=S10 のときだけ S10 フロー（既定は上の新エンジンのまま）
_new_shop_flow_s = None


def _get_new_shop_flow_s():
    global _new_shop_flow_s
    with _new_shop_orchestrator_lock:
        if _new_shop_flow_s is None:
            from new_shop_recommendation.flow_s import build_from_env as build_flow_s
            _new_shop_flow_s = build_flow_s()
        return _new_shop_flow_s

# ロギング設定
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)

# 長期記憶モジュールをインポート
try:
    from long_term_memory import LongTermMemory, PreferenceExtractor, extract_name_from_text
    LONG_TERM_MEMORY_ENABLED = True
except Exception as e:
    logger.warning(f"[LTM] 長期記憶モジュールのインポート失敗: {e}")
    LONG_TERM_MEMORY_ENABLED = False

# 英会話レッスン Phase 1: 専属AI講師の長期記憶（lesson 専用。設計: lesson_memory_DESIGN.md）
import lesson_memory


def _lesson_begin(session, user_info: dict) -> dict:
    """lesson の /api/session/start で、記憶の所有者確認と論理レッスンの開始を行う。
    結果は REST セッションに保持し、live_start で記憶の読み込みと発話の記録に使う。"""
    data = session.get_data()
    user_id = (user_info or {}).get('user_id')
    if not (LONG_TERM_MEMORY_ENABLED and lesson_memory.is_valid_id(user_id)):
        data['lesson'] = {'status': lesson_memory.STATUS_UNAVAILABLE}
        return {'memory_status': lesson_memory.STATUS_UNAVAILABLE}
    t0 = time.perf_counter()
    store = None
    try:
        store = lesson_memory.LessonStore()
        # 所有鍵の確認と論理レッスンの開始を DB 側の1回の呼び出しで行う（002_lesson_startup_rpc.sql）
        begun = lesson_memory.authorize_and_begin(store, user_id, (user_info or {}).get('lesson_key'),
                                                  (user_info or {}).get('lesson_id'))
        if begun['status'] == 'denied':
            logger.info(f"[StartupTiming] lesson_begin ms={(time.perf_counter() - t0) * 1000:.0f} "
                        f"db_calls={getattr(store, 'calls', '?')} denied")
            logger.warning(f"[LessonMemory] 所有鍵が一致しないため記憶を使わない: user_id={user_id}")
            data['lesson'] = {'status': lesson_memory.STATUS_DENIED}
            return {'memory_status': lesson_memory.STATUS_DENIED}
        logger.info(f"[StartupTiming] lesson_begin ms={(time.perf_counter() - t0) * 1000:.0f} "
                    f"db_calls={getattr(store, 'calls', '?')}")
        lesson_memory.finalize_in_background(begun['to_finalize'], user_id)
        data['lesson'] = {'status': 'authorized', 'user_id': user_id, 'lesson_id': begun['lesson_id'],
                          'pending': begun['to_finalize']}
        logger.info(f"[LessonMemory] レッスン開始: lesson_id={begun['lesson_id']} new={begun['is_new']} "
                    f"finalize_previous={len(begun['to_finalize'])}")
        out = {'memory_status': 'ok', 'lesson_id': begun['lesson_id']}
        if begun['issued_key']:
            out['lesson_key'] = begun['issued_key']
        return out
    except Exception as e:
        logger.info(f"[StartupTiming] lesson_begin ms={(time.perf_counter() - t0) * 1000:.0f} "
                    f"db_calls={getattr(store, 'calls', '?')} failed")
        logger.error(f"[LessonMemory] レッスン開始時の記憶処理に失敗: user_id={user_id} error={e}")
        data['lesson'] = {'status': lesson_memory.STATUS_ERROR}
        return {'memory_status': lesson_memory.STATUS_ERROR}


def _lesson_memory_context(lesson: dict, profile: dict):
    """live_start（lesson）で記憶を読み、(取得状況, {user_context} に入れる文章) を返す。"""
    status, context, _state = _lesson_memory_load(lesson, profile)
    return status, context


def _lesson_memory_load(lesson: dict, profile: dict):
    """_lesson_memory_context と同じ読み込みで、読んだ state も返す。
    state は画面の学習情報（lesson_ui_snapshot）にも使う（追加の DB 呼び出しはしない）。"""
    status = (lesson or {}).get('status')
    if status == 'authorized':
        t0 = time.perf_counter()
        store = None
        try:
            store = lesson_memory.LessonStore()
            state = lesson_memory.load_memory_state_rpc(store, lesson['user_id'],
                                                        lesson['lesson_id'], lesson.get('pending') or [])
        except Exception as e:
            logger.error(f"[LessonMemory] 記憶の読み込みに失敗: lesson_id={lesson.get('lesson_id')} error={e}")
            state = {'status': lesson_memory.STATUS_ERROR}
        logger.info(f"[StartupTiming] lesson_load_context ms={(time.perf_counter() - t0) * 1000:.0f} "
                    f"db_calls={getattr(store, 'calls', '?')} status={state['status']}")
    else:
        state = {'status': status or lesson_memory.STATUS_UNAVAILABLE}
    return state['status'], lesson_memory.build_lesson_memory_context(
        state, (profile or {}).get('preferred_name', '') or '', (profile or {}).get('name_honorific', '') or ''), state

# ========================================
# Audio2Expression Service 設定
# ========================================
AUDIO2EXP_SERVICE_URL = os.getenv("AUDIO2EXP_SERVICE_URL", "")
if AUDIO2EXP_SERVICE_URL:
    logger.info(f"[Audio2Exp] サービスURL設定済み: {AUDIO2EXP_SERVICE_URL}")
else:
    logger.info("[Audio2Exp] サービスURL未設定（リップシンク無効）")

app = Flask(__name__)
app.config["JSON_AS_ASCII"] = False  # UTF-8エンコーディングを有効化

# ========================================
# CORS & SocketIO 設定 (Claudeアドバイス適用版)
# ========================================

# 許可するオリジン(末尾のスラッシュなし)
allowed_origins = [
    "https://gourmet-sp-two.vercel.app",
    "https://gourmet-sp.vercel.app",
    "https://gourmet-sp3.vercel.app",
    "https://travel-sp.vercel.app",
    "https://travel-sp-git-preview-live38-mirais-projects-87257550.vercel.app",  # 検証用プレビュー専用（本番に merge しない）
    "http://localhost:4321"
]

# SocketIO初期化 (cors_allowed_originsを明示的に指定)
socketio = SocketIO(
    app,
    cors_allowed_origins=allowed_origins,
    async_mode='threading',
    logger=False,
    engineio_logger=False
)

# Flask-CORS初期化 (supports_credentials=True)
CORS(app, resources={
    r"/*": {
        "origins": allowed_origins,
        "methods": ["GET", "POST", "OPTIONS"],
        "allow_headers": ["Content-Type", "Authorization"],
        "supports_credentials": True
    }
})

# 【重要】全レスポンスに強制的にCORSヘッダーを注入するフック
@app.after_request
def after_request(response):
    origin = request.headers.get('Origin')
    if origin in allowed_origins:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    # UTF-8エンコーディングを明示
    if response.content_type and 'application/json' in response.content_type:
        response.headers['Content-Type'] = 'application/json; charset=utf-8'
    return response

# Google Cloud TTS/STT初期化
tts_client = texttospeech.TextToSpeechClient()
stt_client = speech.SpeechClient()

# プロンプト読み込み
SYSTEM_PROMPTS = load_system_prompts()


# ========================================
# Audio2Expression: 表情フレーム取得関数
# ========================================
def get_expression_frames(audio_base64: str, session_id: str, audio_format: str = 'mp3'):
    """
    Audio2Expression サービスに音声を送信して表情フレームを取得
    MP3をそのまま送信（audio2exp-serviceがpydubで変換対応済み）

    Returns: dict with {names, frames, frame_rate} or None
    """
    if not AUDIO2EXP_SERVICE_URL or not session_id:
        return None

    try:
        response = requests.post(
            f"{AUDIO2EXP_SERVICE_URL}/api/audio2expression",
            json={
                "audio_base64": audio_base64,
                "session_id": session_id,
                "is_start": True,
                "is_final": True,
                "audio_format": audio_format
            },
            timeout=10
        )
        if response.status_code == 200:
            result = response.json()
            frame_count = len(result.get('frames', []))
            logger.info(f"[Audio2Exp] 表情生成成功: {frame_count}フレーム, session={session_id}")
            return result
        else:
            logger.warning(f"[Audio2Exp] 送信失敗: status={response.status_code}")
            return None
    except Exception as e:
        logger.warning(f"[Audio2Exp] 送信エラー: {e}")
        return None


@app.route('/')
def index():
    """フロントエンド表示"""
    return render_template('support.html')


@app.route('/api/session/start', methods=['POST', 'OPTIONS'])
def start_session():
    """
    セッション開始 - モード対応

    【重要】改善されたフロー:
    1. セッション初期化(モード・言語設定)
    2. アシスタント作成(最新の状態で)
    3. 初回メッセージ生成
    4. 履歴に追加
    """
    if request.method == 'OPTIONS':
        return '', 204

    t_start = time.perf_counter()
    try:
        data = request.json or {}
        user_info = data.get('user_info', {})
        language = data.get('language', 'ja')
        mode = data.get('mode', 'chat')

        # 1. セッション初期化
        session = SupportSession()
        session.initialize(user_info, language=language, mode=mode)
        logger.info(f"[Start Session] 新規セッション作成: {session.session_id}")

        # 2. アシスタント作成(最新の状態で)
        assistant = SupportAssistant(session, SYSTEM_PROMPTS)

        # 3. 初回メッセージ生成
        initial_message = assistant.get_initial_message()

        # 4. 履歴に追加（roleは'model')
        session.add_message('model', initial_message, 'chat')

        logger.info(f"[API] セッション開始: {session.session_id}, 言語: {language}, モード: {mode}")

        # レスポンス作成
        response_data = {
            'session_id': session.session_id,
            'initial_message': initial_message
        }

        # 英会話レッスン: 記憶の所有者確認と論理レッスンの開始（lesson のみ）
        if mode == 'lesson':
            response_data['lesson'] = _lesson_begin(session, user_info)

        # コンシェルジュモードのみ、名前情報を返す
        if mode == 'concierge':
            session_data = session.get_data()
            profile = session_data.get('long_term_profile') if session_data else None
            if profile:
                response_data['user_profile'] = {
                    'preferred_name': profile.get('preferred_name'),
                    'name_honorific': profile.get('name_honorific')
                }
                logger.info(f"[API] user_profile を返却: {response_data['user_profile']}")

        logger.info(f"[StartupTiming] session_start mode={mode} ms={(time.perf_counter() - t_start) * 1000:.0f}")
        return jsonify(response_data)

    except Exception as e:
        logger.error(f"[API] セッション開始エラー: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/chat', methods=['POST', 'OPTIONS'])
def chat():
    """
    チャット処理 - 改善版

    【重要】改善されたフロー(順序を厳守):
    1. 状態確定 (State First): モード・言語を更新
    2. ユーザー入力を記録: メッセージを履歴に追加
    3. 知能生成 (Assistant作成): 最新の状態でアシスタントを作成
    4. 推論開始: Gemini APIを呼び出し
    5. アシスタント応答を記録: 履歴に追加
    """
    if request.method == 'OPTIONS':
        return '', 204

    try:
        data = request.json
        session_id = data.get('session_id')
        user_message = data.get('message')
        stage = data.get('stage', 'conversation')
        language = data.get('language', 'ja')
        mode = data.get('mode', 'chat')

        if not session_id or not user_message:
            return jsonify({'error': 'session_idとmessageが必要です'}), 400

        session = SupportSession(session_id)
        session_data = session.get_data()

        if not session_data:
            return jsonify({'error': 'セッションが見つかりません'}), 404

        logger.info(f"[Chat] セッション: {session_id}, モード: {mode}, 言語: {language}")

        # 1. 状態確定 (State First)
        session.update_language(language)
        session.update_mode(mode)

        # 2. ユーザー入力を記録
        session.add_message('user', user_message, 'chat')

        # 3. 知能生成 (Assistant作成)
        assistant = SupportAssistant(session, SYSTEM_PROMPTS)

        # 4. 推論開始
        result = assistant.process_user_message(user_message, stage)

        # 5. アシスタント応答を記録
        session.add_message('model', result['response'], 'chat')

        if result['summary']:
            session.add_message('model', result['summary'], 'summary')

        # ショップデータ処理
        shops = result.get('shops') or []  # None対策
        response_text = result['response']
        is_followup = result.get('is_followup', False)

        # 多言語メッセージ辞書
        shop_messages = {
            'ja': {
                'intro': lambda count: f"ご希望に合うお店を{count}件ご紹介します。\n\n",
                'not_found': "申し訳ございません。条件に合うお店が見つかりませんでした。別の条件でお探しいただけますか?"
            },
            'en': {
                'intro': lambda count: f"Here are {count} restaurant recommendations for you.\n\n",
                'not_found': "Sorry, we couldn't find any restaurants matching your criteria. Would you like to search with different conditions?"
            },
            'zh': {
                'intro': lambda count: f"为您推荐{count}家餐厅。\n\n",
                'not_found': "很抱歉,没有找到符合条件的餐厅。要用其他条件搜索吗?"
            },
            'ko': {
                'intro': lambda count: f"고객님께 {count}개의 식당을 추천합니다.\n\n",
                'not_found': "죄송합니다. 조건에 맞는 식당을 찾을 수 없었습니다. 다른 조건으로 찾으시겠습니까?"
            }
        }

        current_messages = shop_messages.get(language, shop_messages['ja'])

        if shops and not is_followup:
            original_count = len(shops)
            area = extract_area_from_text(user_message, language)
            logger.info(f"[Chat] 抽出エリア: '{area}' from '{user_message}'")

            # Places APIで写真を取得
            shops = enrich_shops_with_photos(shops, area, language) or []

            if shops:
                shop_list = []
                for i, shop in enumerate(shops, 1):
                    name = shop.get('name', '')
                    shop_area = shop.get('area', '')
                    description = shop.get('description', '')
                    if shop_area:
                        shop_list.append(f"{i}. **{name}**({shop_area}): {description}")
                    else:
                        shop_list.append(f"{i}. **{name}**: {description}")

                response_text = current_messages['intro'](len(shops)) + "\n\n".join(shop_list)
                logger.info(f"[Chat] {len(shops)}件のショップデータを返却(元: {original_count}件, 言語: {language})")
            else:
                response_text = current_messages['not_found']
                logger.warning(f"[Chat] 全店舗が除外されました(元: {original_count}件)")

        elif is_followup:
            logger.info(f"[Chat] 深掘り質問への回答: {response_text[:100]}...")

        # ========================================
        # 長期記憶: LLMからのaction処理（新設計版）
        # ========================================
        if LONG_TERM_MEMORY_ENABLED:
            try:
                # user_id をセッションデータから取得
                user_id = session_data.get('user_id')

                # ========================================
                # LLMからのaction指示を処理
                # ========================================
                # 初回訪問時の名前登録も、名前変更も、すべてLLMのactionで統一
                action = result.get('action')
                if action and action.get('type') == 'update_user_profile':
                    updates = action.get('updates', {})
                    if updates and user_id:
                        ltm = LongTermMemory()
                        # user_id をキーにしてプロファイルを更新（UPSERT動作）
                        success = ltm.update_profile(user_id, updates)
                        if success:
                            logger.info(f"[LTM] LLMからの指示でプロファイル更新成功: updates={updates}, user_id={user_id}")
                        else:
                            logger.error(f"[LTM] LLMからの指示でプロファイル更新失敗: updates={updates}, user_id={user_id}")
                    elif not user_id:
                        logger.warning(f"[LTM] user_id が空のためプロファイル更新をスキップ: action={action}")

                # ========================================
                # ショップカード提示時にサマリーを保存（マージ）
                # ========================================
                if shops and not is_followup and user_id and mode == 'concierge':
                    try:
                        # 提案した店舗名を取得
                        shop_names = [s.get('name', '不明') for s in shops]
                        timestamp = datetime.now().strftime('%Y-%m-%d %H:%M')

                        # サマリーを生成
                        shop_summary = f"[{timestamp}] 検索条件: {user_message[:100]}\n提案店舗: {', '.join(shop_names)}"

                        ltm = LongTermMemory()
                        if ltm.append_conversation_summary(user_id, shop_summary):
                            logger.info(f"[LTM] ショップ提案サマリー保存成功: {len(shops)}件")
                        else:
                            logger.warning(f"[LTM] ショップ提案サマリー保存失敗")
                    except Exception as e:
                        logger.error(f"[LTM] ショップサマリー保存エラー: {e}")

            except Exception as e:
                logger.error(f"[LTM] 処理エラー: {e}")

        # 【デバッグ】最終的なshopsの内容を確認
        logger.info(f"[Chat] 最終shops配列: {len(shops)}件")
        if shops:
            logger.info(f"[Chat] shops[0] keys: {list(shops[0].keys())}")
        return jsonify({
            'response': response_text,
            'summary': result['summary'],
            'shops': shops,
            'should_confirm': result['should_confirm'],
            'is_followup': is_followup
        })

    except Exception as e:
        logger.error(f"[API] チャットエラー: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/finalize', methods=['POST', 'OPTIONS'])
def finalize_session():
    """セッション完了"""
    if request.method == 'OPTIONS':
        return '', 204

    try:
        data = request.json
        session_id = data.get('session_id')

        if not session_id:
            return jsonify({'error': 'session_idが必要です'}), 400

        session = SupportSession(session_id)
        session_data = session.get_data()

        if not session_data:
            return jsonify({'error': 'セッションが見つかりません'}), 404

        assistant = SupportAssistant(session, SYSTEM_PROMPTS)
        final_summary = assistant.generate_final_summary()

        # ========================================
        # 長期記憶: セッション終了時にサマリーを追記（マージ）
        # ========================================
        if LONG_TERM_MEMORY_ENABLED and session_data.get('mode') == 'concierge':
            user_id = session_data.get('user_id')
            if user_id and final_summary:
                try:
                    ltm = LongTermMemory()
                    # 既存サマリーにマージ（過去セッションの記録を保持）
                    ltm.append_conversation_summary(user_id, final_summary)
                    logger.info(f"[LTM] セッション終了サマリー追記成功: user_id={user_id}")
                except Exception as e:
                    logger.error(f"[LTM] サマリー保存エラー: {e}")

        logger.info(f"[LTM] セッション終了: {session_id}")

        return jsonify({
            'summary': final_summary,
            'session_id': session_id
        })

    except Exception as e:
        logger.error(f"[API] 完了処理エラー: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/lesson/result', methods=['POST', 'OPTIONS'])
def lesson_result():
    """英会話レッスン: 終了操作の後だけ呼ぶ。本人の所有鍵と lesson_id の所有を確認し、その回の確定結果を返す。
    鍵は body で受け取り、URL・ログに出さない。"""
    if request.method == 'OPTIONS':
        return '', 204
    data = request.get_json(silent=True) or {}
    user_id, lesson_id, key = data.get('user_id'), data.get('lesson_id'), data.get('lesson_key')
    if not (lesson_memory.is_valid_id(user_id) and lesson_memory.is_valid_id(lesson_id)):
        return jsonify({'error': 'user_id と lesson_id が必要です'}), 400
    if not LONG_TERM_MEMORY_ENABLED:
        return jsonify({'error': 'lesson memory unavailable'}), 503
    try:
        store = lesson_memory.LessonStore()
        out = lesson_memory.get_lesson_result(store, user_id, key, lesson_id)
        logger.info(f"[LessonMemory] 終了結果の取得: lesson_id={lesson_id} status={out['status']} "
                    f"db_calls={store.calls}")
    except Exception as e:
        logger.error(f"[LessonMemory] 終了結果の取得に失敗: lesson_id={lesson_id} error={e}")
        return jsonify({'error': 'lesson memory error'}), 503
    if out['status'] == 'denied':
        return jsonify({'status': 'denied'}), 403
    if out['status'] == 'not_found':
        return jsonify({'status': 'not_found'}), 404
    out['lesson_id'] = lesson_id
    return jsonify(out), 200


@app.route('/api/lesson/end', methods=['POST', 'OPTIONS'])
def lesson_end():
    """英会話レッスンの終了（モード切替等）。所有者を確認し、メモ作成をバックグラウンドで行う。"""
    if request.method == 'OPTIONS':
        return '', 204
    data = request.get_json(silent=True) or {}
    user_id, lesson_id, key = data.get('user_id'), data.get('lesson_id'), data.get('lesson_key')
    if not (lesson_memory.is_valid_id(user_id) and lesson_memory.is_valid_id(lesson_id)):
        return jsonify({'error': 'user_id と lesson_id が必要です'}), 400
    if not LONG_TERM_MEMORY_ENABLED:
        return jsonify({'error': 'lesson memory unavailable'}), 503
    try:
        store = lesson_memory.LessonStore()
        if not lesson_memory.verify_owner(store, user_id, key):
            return jsonify({'error': 'forbidden'}), 403
        lesson = store.get_session(lesson_id)
        if not lesson or lesson.get('user_id') != user_id:
            return jsonify({'error': 'not found'}), 404
    except Exception as e:
        logger.error(f"[LessonMemory] レッスン終了の受付に失敗: lesson_id={lesson_id} error={e}")
        return jsonify({'error': 'lesson memory error'}), 503
    lesson_memory.finalize_in_background([lesson_id], user_id)
    return jsonify({'accepted': True, 'lesson_id': lesson_id}), 202


@app.route('/api/cancel', methods=['POST', 'OPTIONS'])
def cancel_processing():
    """処理中止"""
    if request.method == 'OPTIONS':
        return '', 204

    try:
        data = request.json
        session_id = data.get('session_id')

        if not session_id:
            return jsonify({'error': 'session_idが必要です'}), 400

        logger.info(f"[API] 処理中止リクエスト: {session_id}")

        # セッションのステータスを更新
        session = SupportSession(session_id)
        session_data = session.get_data()

        if session_data:
            session.update_status('cancelled')

        return jsonify({
            'success': True,
            'message': '処理を中止しました'
        })

    except Exception as e:
        logger.error(f"[API] 中止処理エラー: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/tts/synthesize', methods=['POST', 'OPTIONS'])
def synthesize_speech():
    """
    音声合成 - Audio2Expression対応版

    session_id が指定された場合、Audio2Expressionサービスにも音声を送信
    """
    if request.method == 'OPTIONS':
        return '', 204

    try:
        data = request.json
        text = data.get('text', '')
        language_code = data.get('language_code', 'ja-JP')
        voice_name = data.get('voice_name', 'ja-JP-Chirp3-HD-Leda')
        speaking_rate = data.get('speaking_rate', 1.0)
        pitch = data.get('pitch', 0.0)
        session_id = data.get('session_id', '')  # ★追加: リップシンク用セッションID

        if not text:
            return jsonify({'success': False, 'error': 'テキストが必要です'}), 400

        MAX_CHARS = 1000
        if len(text) > MAX_CHARS:
            logger.warning(f"[TTS] テキストが長すぎるため切り詰めます: {len(text)} → {MAX_CHARS} 文字")
            text = text[:MAX_CHARS] + '...'

        logger.info(f"[TTS] 合成開始: {len(text)} 文字, session_id={session_id}")

        synthesis_input = texttospeech.SynthesisInput(text=text)

        try:
            voice = texttospeech.VoiceSelectionParams(
                language_code=language_code,
                name=voice_name
            )
        except Exception as voice_error:
            logger.warning(f"[TTS] 指定音声が無効、デフォルトに変更: {voice_error}")
            voice = texttospeech.VoiceSelectionParams(
                language_code=language_code,
                name='ja-JP-Neural2-B'
            )

        # ★ MP3形式（フロントエンド再生用）
        audio_config_mp3 = texttospeech.AudioConfig(
            audio_encoding=texttospeech.AudioEncoding.MP3,
            speaking_rate=speaking_rate,
            pitch=pitch
        )

        response_mp3 = tts_client.synthesize_speech(
            input=synthesis_input,
            voice=voice,
            audio_config=audio_config_mp3
        )

        audio_base64 = base64.b64encode(response_mp3.audio_content).decode('utf-8')
        logger.info(f"[TTS] MP3合成成功: {len(audio_base64)} bytes (base64)")

        # ========================================
        # ★ 同期Expression生成: TTS応答にexpression同梱（遅延ゼロのリップシンク）
        #    min-instances=1でコールドスタート排除済み
        # ========================================
        expression_data = None
        if AUDIO2EXP_SERVICE_URL and session_id:
            try:
                exp_start = time.time()
                expression_data = get_expression_frames(audio_base64, session_id, 'mp3')
                exp_elapsed = time.time() - exp_start
                frame_count = len(expression_data.get('frames', [])) if expression_data else 0
                logger.info(f"[Audio2Exp] 同期生成完了: {exp_elapsed:.2f}秒, {frame_count}フレーム")
            except Exception as e:
                logger.warning(f"[Audio2Exp] 同期生成エラー: {e}")

        result = {
            'success': True,
            'audio': audio_base64
        }
        if expression_data:
            result['expression'] = expression_data

        return jsonify(result)

    except Exception as e:
        logger.error(f"[TTS] エラー: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/stt/transcribe', methods=['POST', 'OPTIONS'])
def transcribe_audio():
    """音声認識"""
    if request.method == 'OPTIONS':
        return '', 204

    try:
        data = request.json
        audio_base64 = data.get('audio', '')
        language_code = data.get('language_code', 'ja-JP')

        if not audio_base64:
            return jsonify({'success': False, 'error': '音声データが必要です'}), 400

        logger.info(f"[STT] 認識開始: {len(audio_base64)} bytes (base64)")

        audio_content = base64.b64decode(audio_base64)
        audio = speech.RecognitionAudio(content=audio_content)

        config = speech.RecognitionConfig(
            encoding=speech.RecognitionConfig.AudioEncoding.WEBM_OPUS,
            sample_rate_hertz=48000,
            language_code=language_code,
            enable_automatic_punctuation=True,
            model='default'
        )

        response = stt_client.recognize(config=config, audio=audio)

        transcript = ''
        if response.results:
            transcript = response.results[0].alternatives[0].transcript
            confidence = response.results[0].alternatives[0].confidence
            logger.info(f"[STT] 認識成功: '{transcript}' (信頼度: {confidence:.2f})")
        else:
            logger.warning("[STT] 音声が認識されませんでした")

        return jsonify({
            'success': True,
            'transcript': transcript
        })

    except Exception as e:
        logger.error(f"[STT] エラー: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/stt/stream', methods=['POST', 'OPTIONS'])
def transcribe_audio_streaming():
    """音声認識 (Streaming)"""
    if request.method == 'OPTIONS':
        return '', 204

    try:
        data = request.json
        audio_base64 = data.get('audio', '')
        language_code = data.get('language_code', 'ja-JP')

        if not audio_base64:
            return jsonify({'success': False, 'error': '音声データが必要です'}), 400

        logger.info(f"[STT Streaming] 認識開始: {len(audio_base64)} bytes (base64)")

        audio_content = base64.b64decode(audio_base64)

        recognition_config = speech.RecognitionConfig(
            encoding=speech.RecognitionConfig.AudioEncoding.WEBM_OPUS,
            sample_rate_hertz=48000,
            language_code=language_code,
            enable_automatic_punctuation=True,
            model='default'
        )

        streaming_config = speech.StreamingRecognitionConfig(
            config=recognition_config,
            interim_results=False,
            single_utterance=True
        )

        CHUNK_SIZE = 1024 * 16

        def audio_generator():
            for i in range(0, len(audio_content), CHUNK_SIZE):
                chunk = audio_content[i:i + CHUNK_SIZE]
                yield speech.StreamingRecognizeRequest(audio_content=chunk)

        responses = stt_client.streaming_recognize(streaming_config, audio_generator())

        transcript = ''
        confidence = 0.0

        for response in responses:
            if not response.results:
                continue

            for result in response.results:
                if result.is_final and result.alternatives:
                    transcript = result.alternatives[0].transcript
                    confidence = result.alternatives[0].confidence
                    logger.info(f"[STT Streaming] 認識成功: '{transcript}' (信頼度: {confidence:.2f})")
                    break

            if transcript:
                break

        if not transcript:
            logger.warning("[STT Streaming] 音声が認識されませんでした")

        return jsonify({
            'success': True,
            'transcript': transcript,
            'confidence': confidence
        })

    except Exception as e:
        logger.error(f"[STT Streaming] エラー: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/session/<session_id>', methods=['GET', 'OPTIONS'])
def get_session(session_id):
    """セッション情報取得"""
    if request.method == 'OPTIONS':
        return '', 204

    try:
        session = SupportSession(session_id)
        data = session.get_data()

        if not data:
            return jsonify({'error': 'セッションが見つかりません'}), 404

        return jsonify(data)

    except Exception as e:
        logger.error(f"[API] セッション取得エラー: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/m4/bench', methods=['POST'])
def m4_bench():
    """M4 T4 比較試験（プレビュー専用。NEW_SHOP_FLOW=S10 と M4_BENCH_TOKEN が両方設定されたリビジョンだけで有効）"""
    from new_shop_recommendation import m4_bench as mb
    if not mb.enabled():
        return jsonify({'error': 'not_found'}), 404
    if not mb.token_ok(request.headers.get('X-M4-Bench-Token')):
        return jsonify({'error': 'forbidden'}), 403
    data = request.get_json(silent=True) or {}
    q, method = data.get('query') or '', data.get('method')
    if not q or method not in ('33', 'S10', 'scope'):
        return jsonify({'error': 'bad_request'}), 400
    why = mb.acquire()                      # 呼び出し制限（同時 1 件・合計回数）
    if why:
        return jsonify({'error': why}), 429
    try:
        if method == '33':
            return jsonify(mb.run_33(q))
        try:
            flow = _get_new_shop_flow_s()
        except NewShopConfigError as e:
            return jsonify({'error': f'config:{e}'}), 500
        return jsonify(mb.run_scope(q, flow) if method == 'scope' else mb.run_s10(q, flow))
    finally:
        mb.release()


@app.route('/health', methods=['GET', 'OPTIONS'])
def health_check():
    """ヘルスチェック"""
    if request.method == 'OPTIONS':
        return '', 204

    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.now().isoformat(),
        'services': {
            'gemini': 'ok',
            'ram_session': 'ok',
            'tts': 'ok',
            'stt': 'ok',
            'places_api': 'ok' if GOOGLE_PLACES_API_KEY else 'not configured',
            'audio2exp': 'ok' if AUDIO2EXP_SERVICE_URL else 'not configured'
        }
    })


# ========================================
# LiveAPI セッション管理（仕様書02 セクション3.5）
# ========================================

active_live_sessions = {}  # {client_sid: LiveAPISession}
greeted_client_sids = set()  # 挨拶済みのclient_sid

@socketio.on('live_start')
def handle_live_start(data):
    """LiveAPIセッション開始"""
    t_start = time.perf_counter()
    client_sid = request.sid
    session_id = data.get('session_id')
    mode = data.get('mode', 'chat')
    language = data.get('language', 'ja')
    voice_model = data.get('voice_model', '')
    live_voice = data.get('live_voice', '')
    teacher_name = data.get('teacher_name', '')

    # 既存のLiveAPIセッションがあれば停止
    if client_sid in active_live_sessions:
        old_session = active_live_sessions[client_sid]
        old_session.stop()
        del active_live_sessions[client_sid]

    # プロンプト構築（03_prompt_modification_spec.md セクション7.1参照）
    # セッションからユーザープロファイル・user_idを取得
    user_profile = None
    user_id = None
    lesson_memory_status = lesson_memory.STATUS_UNAVAILABLE   # lesson のみ使用
    lesson_recording_id = None                                 # lesson のみ: 発話を記録する論理レッスン
    lesson_loaded_state = {'status': lesson_memory.STATUS_UNAVAILABLE}   # lesson のみ: 画面の学習情報に使う
    if session_id:
        try:
            session = SupportSession(session_id)
            session_data = session.get_data()
            if session_data:
                user_id = session_data.get('user_id')
                is_first_visit = session_data.get('is_first_visit', True)
                profile = session_data.get('long_term_profile') or {}
                user_profile = {
                    'is_first_visit': is_first_visit,
                    'preferred_name': profile.get('preferred_name', ''),
                    'name_honorific': profile.get('name_honorific', ''),
                }
                # ★ アバター毎の講師名（フロントエンドから受信）
                if teacher_name:
                    user_profile['lesson_teacher_name'] = teacher_name
                if mode == 'lesson':
                    lesson_state = session_data.get('lesson') or {}
                    lesson_memory_status, user_profile['lesson_memory_context'], lesson_loaded_state = \
                        _lesson_memory_load(lesson_state, profile)
                    if lesson_state.get('status') == 'authorized':
                        lesson_recording_id = lesson_state['lesson_id']
                logger.info(f"[LiveAPI] ユーザープロファイル取得: first_visit={is_first_visit}, name={profile.get('preferred_name', '')}, teacher={teacher_name}")
        except Exception as e:
            logger.warning(f"[LiveAPI] プロファイル取得エラー: {e}")

    if mode == 'lesson' and user_profile is None:
        # REST セッションが見つからない場合も、固定の挨拶台本ではなく「記憶を使えない」ことを伝える
        lesson_memory_status, _ctx, lesson_loaded_state = _lesson_memory_load({}, {})
        user_profile = {'lesson_memory_context': _ctx}
        if teacher_name:
            user_profile['lesson_teacher_name'] = teacher_name

    from new_shop_recommendation import flow_s as _flow_s_prompt
    if mode == 'concierge' and _flow_s_prompt.enabled() and language in _concierge_v11():
        # M4 プレビュー専用（NEW_SHOP_FLOW=S10）: R2.0 の会話（486dace の concierge_v11、イメージ内のファイル）を使う。GCS は変更しない
        system_prompt = build_system_instruction(mode, user_profile=user_profile,
                                                   system_prompts={'concierge': _concierge_v11()}, language=language)
        logger.info(f"[LiveAPI] concierge_v11（R2.0 の会話）を使用: lang={language}")
    else:
        system_prompt = build_system_instruction(mode, user_profile=user_profile,
                                                   system_prompts=SYSTEM_PROMPTS, language=language)

    # ショップ検索コールバック: 新ショップ推薦エンジンへのアダプター
    # （推薦・照合・再試行のロジックは持たない。旧 gemini-2.5-flash + Google 検索方式は使わない）
    def shop_search_callback(user_request, lang, search_mode):
        """LiveAPI の search_shops から呼ばれ、新エンジンの確定結果（カードと読み上げデータ）を返す"""
        from new_shop_recommendation import flow_s as _flow_s
        if _flow_s.enabled():
            # M4 S10: 先行カード・最終カード・説明の更新をこのクライアントへ段階送信し、最終確定（または 10 秒）で戻る
            try:
                flow = _get_new_shop_flow_s()
            except NewShopConfigError as e:
                logger.error(f"[NewShopRec][S10] 設定エラー: {e}")
                return {'request_id': None, 'status': 'ERROR', 'error_type': 'config_missing',
                        'shops': [], 'narration': [], 'response': ''}
            result = flow.run(user_request,
                              emit=lambda ev, payload: socketio.emit(ev, payload, room=client_sid))
            return {'request_id': result['request_id'], 'status': result['status'],
                    'error_type': result['error_type'], 'shops': result['cards'],
                    'narration': result['narration'], 'narration_mode': result['narration_mode'],
                    'request': result['request'], 'shortfall': result['shortfall'],
                    'geo_unverified': result.get('geo_unverified', False), 'response': ''}
        try:
            orchestrator = _get_new_shop_orchestrator()
        except NewShopConfigError as e:
            logger.error(f"[NewShopRec] 設定エラー: {e}")
            return {'request_id': None, 'status': 'ERROR', 'error_type': 'config_missing',
                    'shops': [], 'narration': [], 'response': ''}
        result = orchestrator.run(user_request, language_code=(lang or 'ja'), region_code='JP')
        return {'request_id': result['request_id'], 'status': result['status'],
                'error_type': result['error_type'], 'shops': result['cards'],
                'narration': result['narration'], 'response': ''}

    # LiveAPIセッション作成
    live_session = LiveAPISession(
        session_id=session_id,
        mode=mode,
        language=language,
        system_prompt=system_prompt,
        socketio=socketio,
        client_sid=client_sid,
        shop_search_callback=shop_search_callback,
        user_id=user_id,
        voice_model=voice_model,
        live_voice=live_voice
    )
    # ★ 挨拶ガード: 同一client_sidで既に挨拶済みなら session_count を1に設定
    #    → run() 内で session_count > 1 の分岐に入り、挨拶をスキップ
    if client_sid in greeted_client_sids:
        live_session.session_count = 1  # 初回扱いにしない
    else:
        greeted_client_sids.add(client_sid)

    # 英会話レッスン: 確定発話を論理レッスン単位で記録する（再接続用履歴の上限・再送は変更しない）
    if mode == 'lesson':
        if lesson_recording_id:
            _recorder = lesson_memory.get_recorder()
            live_session.history_listener = (
                lambda role, text, _lid=lesson_recording_id: _recorder.append(_lid, role, text))
        emit('lesson_memory_status', {'status': lesson_memory_status})
        # 画面上部の学習情報（保存済みの目標・達成度）。本人の room にだけ送る。鍵・行全体は含めない
        snap = lesson_memory.learner_snapshot(lesson_loaded_state)
        snap['lesson_id'] = lesson_recording_id
        snap['conn'] = live_session._lesson_ui_conn
        emit('lesson_ui_snapshot', snap)
        if lesson_recording_id:
            live_session.lesson_ui = {'lesson_id': lesson_recording_id,
                                      'stage_ids': [st['stage_id'] for st in
                                                    ((snap.get('learner') or {}).get('stages') or [])]}

    active_live_sessions[client_sid] = live_session

    # 別スレッドでasyncioイベントループを実行（セクション10.3参照）
    def start_live_session_thread(session):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(session.run())
        except Exception as e:
            logger.error(f"[LiveAPI] スレッドエラー: {e}")
        finally:
            loop.close()

    thread = threading.Thread(
        target=start_live_session_thread,
        args=(live_session,),
        daemon=True
    )
    thread.start()

    emit('live_ready', {'status': 'connected'})
    logger.info(f"[StartupTiming] live_start mode={mode} ms={(time.perf_counter() - t_start) * 1000:.0f}")

    # ★ 挨拶済みの場合、greeting_doneも即座にemit（§5.3 ソフトリロード対応）
    if client_sid in greeted_client_sids:
        emit('greeting_done', {})


@socketio.on('live_audio_in')
def handle_live_audio_in(data):
    """ブラウザ → LiveAPI 音声データ"""
    client_sid = request.sid
    live_session = active_live_sessions.get(client_sid)

    if not live_session or not live_session.is_running:
        return

    audio_b64 = data.get('data', '')
    if not audio_b64:
        return

    try:
        pcm_bytes = base64.b64decode(audio_b64)
        live_session.enqueue_audio(pcm_bytes)
    except Exception as e:
        logger.error(f"[LiveAPI] 音声デコードエラー: {e}")


@socketio.on('live_text_in')
def handle_live_text_in(data):
    """ブラウザ → LiveAPI キーボード入力のテキスト（R2.0 §8.2）。応答は音声とテキストの両方で Live から返る"""
    client_sid = request.sid
    live_session = active_live_sessions.get(client_sid)
    text = ((data or {}).get('text') or '').strip()
    if not text:
        return
    if not live_session or not live_session.is_running:
        logger.warning("[LiveAPI] Live が動いていないため、キーボード入力を送れない")
        emit('live_text_rejected', {'reason': 'not_running'})
        return
    if not live_session.enqueue_text(text):
        emit('live_text_rejected', {'reason': 'not_ready'})


@socketio.on('live_stop')
def handle_live_stop():
    """LiveAPIセッション終了"""
    client_sid = request.sid
    if client_sid in active_live_sessions:
        live_session = active_live_sessions[client_sid]
        live_session.stop()
        del active_live_sessions[client_sid]
    emit('live_stopped', {'status': 'disconnected'})


# ========================================
# WebSocket Streaming STT
# ========================================

active_streams = {}

@socketio.on('connect')
def handle_connect():
    logger.info(f"[WebSocket STT] クライアント接続: {request.sid}")
    emit('connected', {'status': 'ready'})

@socketio.on('disconnect')
def handle_disconnect():
    logger.info(f"[WebSocket STT] クライアント切断: {request.sid}")
    # LiveAPIセッションのクリーンアップ
    if request.sid in active_live_sessions:
        live_session = active_live_sessions[request.sid]
        live_session.stop()
        del active_live_sessions[request.sid]
        logger.info(f"[LiveAPI] クライアント切断によりセッション停止: {request.sid}")
    # 挨拶済みフラグのクリーンアップ
    greeted_client_sids.discard(request.sid)
    # STTストリームのクリーンアップ
    if request.sid in active_streams:
        stream_data = active_streams[request.sid]
        if 'stop_event' in stream_data:
            stream_data['stop_event'].set()
        del active_streams[request.sid]

@socketio.on('start_stream')
def handle_start_stream(data):
    language_code = data.get('language_code', 'ja-JP')
    sample_rate = data.get('sample_rate', 16000)  # フロントエンドから受け取る
    client_sid = request.sid
    logger.info(f"[WebSocket STT] ストリーム開始: {client_sid}, 言語: {language_code}, サンプルレート: {sample_rate}Hz")

    recognition_config = speech.RecognitionConfig(
        encoding=speech.RecognitionConfig.AudioEncoding.LINEAR16,
        sample_rate_hertz=sample_rate,  # 動的に設定
        language_code=language_code,
        enable_automatic_punctuation=True,
        model='latest_long'  # より高精度なモデルに変更
    )

    streaming_config = speech.StreamingRecognitionConfig(
        config=recognition_config,
        interim_results=True,
        single_utterance=False
    )

    audio_queue = queue.Queue()
    stop_event = threading.Event()

    active_streams[client_sid] = {
        'audio_queue': audio_queue,
        'stop_event': stop_event,
        'streaming_config': streaming_config
    }

    def audio_generator():
        while not stop_event.is_set():
            try:
                chunk = audio_queue.get(timeout=0.5)
                if chunk is None:
                    break
                yield speech.StreamingRecognizeRequest(audio_content=chunk)
            except queue.Empty:
                continue

    def recognition_thread():
        try:
            logger.info(f"[WebSocket STT] 認識スレッド開始: {client_sid}")
            responses = stt_client.streaming_recognize(streaming_config, audio_generator())

            for response in responses:
                if stop_event.is_set():
                    break

                if not response.results:
                    continue

                result = response.results[0]

                if result.alternatives:
                    transcript = result.alternatives[0].transcript
                    confidence = result.alternatives[0].confidence if result.is_final else 0.0

                    socketio.emit('transcript', {
                        'text': transcript,
                        'is_final': result.is_final,
                        'confidence': confidence
                    }, room=client_sid)

                    if result.is_final:
                        logger.info(f"[WebSocket STT] 最終認識: '{transcript}' (信頼度: {confidence:.2f})")
                    else:
                        logger.debug(f"[WebSocket STT] 途中認識: '{transcript}'")

        except Exception as e:
            logger.error(f"[WebSocket STT] 認識エラー: {e}", exc_info=True)
            socketio.emit('error', {'message': str(e)}, room=client_sid)

    thread = threading.Thread(target=recognition_thread, daemon=True)
    thread.start()

    emit('stream_started', {'status': 'streaming'})

@socketio.on('audio_chunk')
def handle_audio_chunk(data):
    if request.sid not in active_streams:
        logger.warning(f"[WebSocket STT] 未初期化のストリーム: {request.sid}")
        return

    try:
        chunk_base64 = data.get('chunk', '')
        if not chunk_base64:
            return

        # ★★★ sample_rateを取得(16kHzで受信) ★★★
        sample_rate = data.get('sample_rate', 16000)

        # ★★★ 統計情報を取得してログ出力(必ず出力) ★★★
        stats = data.get('stats')
        logger.info(f"[audio_chunk受信] sample_rate: {sample_rate}Hz, stats: {stats}")

        if stats:
            logger.info(f"[AudioWorklet統計] サンプルレート: {sample_rate}Hz, "
                       f"サンプル総数: {stats.get('totalSamples')}, "
                       f"送信チャンク数: {stats.get('chunksSent')}, "
                       f"空入力回数: {stats.get('emptyInputCount')}, "
                       f"process呼び出し回数: {stats.get('processCalls')}, "
                       f"オーバーフロー回数: {stats.get('overflowCount', 0)}")  # ★ オーバーフロー追加

        audio_chunk = base64.b64decode(chunk_base64)

        # ★★★ 16kHzそのままGoogle STTに送る ★★★
        stream_data = active_streams[request.sid]
        stream_data['audio_queue'].put(audio_chunk)

    except Exception as e:
        logger.error(f"[WebSocket STT] チャンク処理エラー: {e}", exc_info=True)

@socketio.on('stop_stream')
def handle_stop_stream():
    logger.info(f"[WebSocket STT] ストリーム停止: {request.sid}")

    if request.sid in active_streams:
        stream_data = active_streams[request.sid]
        stream_data['audio_queue'].put(None)
        stream_data['stop_event'].set()
        del active_streams[request.sid]

    emit('stream_stopped', {'status': 'stopped'})


if __name__ == '__main__':
    port = int(os.getenv('PORT', 8080))
    socketio.run(app, host='0.0.0.0', port=port, debug=False)
