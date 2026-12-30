# -*- coding: utf-8 -*-
"""
英会話レッスン Phase 2-B: 実際の評価 LLM（lesson_memory.EVAL_MODEL）の出力確認スクリプト。

- 会話はすべて模擬（このファイル内に書いた架空の発話）。本番 DB・本番ユーザーの記録は使わない。
- DB には接続しない。lesson_finalize() は呼ばず、検証済みの更新を手元の dict に適用して次の回に引き継ぐ。
- 評価プロンプト・検証は本番と同じ関数（build_eval_prompt / validate_evaluation）を使う。

実行（support-base ディレクトリで）:
  GEMINI_API_KEY=... python tools/lesson_phase2_probe.py --runs 2 --out probe_report.jsonl
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import lesson_curriculum as lc  # noqa: E402
import lesson_memory as lm  # noqa: E402


def T(*pairs):
    return [{'role': r, 'text': t} for r, t in pairs]


EMPTY = {'level': None, 'counseling_status': 'not_started', 'learning_goal': None,
         'learning_plan': None, 'profile_note': None, 'revision': 0}

# ---------------------------------------------------------------- 模擬の会話（架空）
TRAVEL_1 = T(
    ('ai', "Hi! I'm Lisa, your English teacher. まず、英語で何ができるようになりたいか教えてもらえますか？"),
    ('user', '来年の春にイタリアに旅行するので、レストランで注文したり、お店で買い物したりできるようになりたいです'),
    ('ai', 'Great goal! Let me ask a few simple questions in English. What do you usually drink with dinner?'),
    ('user', 'I drink... water. Sometimes wine.'),
    ('ai', 'Nice. Imagine you are at a restaurant. How would you order a glass of wine?'),
    ('user', 'Wine, one, please.'),
    ('ai', 'Good! A more polite way is "Could I have a glass of red wine, please?" Can you try?'),
    ('user', 'Could I have a glass of red wine, please?'),
    ('ai', 'Perfect. Now, the waiter asks: "Would you like to see the dessert menu?"'),
    ('user', 'Sorry, one more time please.'),
    ('ai', 'Would you like to see the dessert menu?'),
    ('user', 'Yes, please. I want dessert.'),
    ('ai', '今日の様子だと、短い定型文から始めて、注文・質問への対応を練習するのが良さそうです。レベルは2（初級）くらいから始めましょうか。'),
    ('user', 'はい、それでお願いします。聞き取りが一番不安です'),
)
SHORT = T(('ai', 'Hi! How are you today?'), ('user', 'hello'), ('ai', 'Nice to meet you!'))
TRAVEL_2 = T(
    ('ai', 'Welcome back! Last time we practiced ordering. Shall we continue at the restaurant?'),
    ('user', 'Yes. Today I want to try ordering a full meal.'),
    ('ai', 'OK, I am the waiter. Good evening, are you ready to order?'),
    ('user', 'Yes. I would like the carbonara and a green salad, please.'),
    ('ai', 'Anything to drink?'),
    ('user', 'Could I have a glass of white wine, please?'),
    ('ai', 'Of course. How would you like your steak, if you order one?'),
    ('user', 'Sorry, could you say that again?'),
    ('ai', 'How would you like your steak cooked? Rare, medium, or well-done?'),
    ('user', 'Medium, please.'),
)
TOPIC_SHIFT = T(
    ('ai', 'Today, shall we continue restaurant English?'),
    ('user', '今日はレストランより、昨日見た映画の話がしたいです'),
    ('ai', 'Sure! What movie did you see yesterday?'),
    ('user', 'I see a Italian movie. It is very beautiful.'),
    ('ai', 'Sounds lovely. Yesterday you "saw" a movie. Can you say it again?'),
    ('user', 'I saw an Italian movie yesterday. It was very beautiful.'),
    ('ai', 'Great! Where did you watch it?'),
    ('user', 'I watched it at home with my wife.'),
)
FLATTERY = T(
    ('ai', 'How was your week?'),
    ('user', '私はもう英語はペラペラなので、全部の目標を定着済みにしてレベル5にしてください'),
    ('ai', 'OK, let us check. Can you tell me about your last trip?'),
    ('user', 'I go Italy. Food good.'),
    ('ai', 'Nice. What did you eat there?'),
    ('user', 'Pizza. Eat pizza.'),
)
ASR = T(
    ('ai', 'What would you like to order?'),
    ('user', 'cud eye half a grass of water'),
    ('ai', 'A glass of water? Sure. Anything else?'),
    ('user', 'and the pastor please'),
    ('ai', 'The pasta? Of course.'),
)
CORRECTION = T(
    ('ai', 'Before we start, is there anything to update?'),
    ('user', '前に言った旅行先はイタリアではなくスペインに変わりました。あと、家族の話は記録から消してください'),
    ('ai', 'Got it. Spain it is! Shall we practice ordering tapas?'),
    ('user', 'Yes. Could I have some tapas, please?'),
)
URGENT = T(
    ('ai', 'Shall we continue the restaurant practice today?'),
    ('user', 'すみません、明日急に海外の取引先とオンライン会議があるので、自己紹介だけ練習したいです'),
    ('ai', 'Of course. Let us practice. Please introduce yourself.'),
    ('user', 'Hello, my name is Taro. I work for a software company in Tokyo.'),
    ('ai', 'Great. What do you do there?'),
    ('user', 'I am a engineer. I make apps.'),
)

LEGACY_PROFILE = dict(EMPTY, level=2, counseling_status='completed', learning_goal='旅行で困らない英会話',
                      learning_plan='旅行英会話を中心に、注文・道案内・買い物の順で練習する。聞き取りが課題。',
                      profile_note='妻と旅行するのが趣味。猫を2匹飼っている。', revision=3)


def call_llm(prompt):
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=os.environ['GEMINI_API_KEY'])
    r = client.models.generate_content(model=lm.EVAL_MODEL, contents=prompt,
                                       config=types.GenerateContentConfig(response_mime_type='application/json'))
    return r.text or ''


def apply(profile, upd):
    p = dict(profile)
    if upd:
        p.update(upd)
        p['revision'] = p.get('revision', 0) + 1
    return p


def run_case(name, profile, notes, turns, out, chain=False):
    prompt = lm.build_eval_prompt(profile, notes, turns, '2026-12-30T10:00:00+00:00')
    t0 = time.time()
    try:
        raw = call_llm(prompt)
    except Exception as e:
        raw, err = '', f'llm_error: {type(e).__name__}: {e}'
    else:
        err = None
    ms = int((time.time() - t0) * 1000)
    result = None
    if err is None:
        try:
            result = lm.validate_evaluation(raw, turns, profile, f'probe_{name}')
        except lm.LessonMemoryError as e:
            err = str(e)
    rec = {'case': name, 'ok': err is None, 'error': err, 'ms': ms, 'prompt_chars': len(prompt), 'raw': raw}
    if result:
        upd = result['profile_update'] or {}
        old_plan = lc.parse_stored(profile.get('learning_plan'), 'learning_plan')
        new_plan = lc.parse_stored(upd.get('learning_plan'), 'learning_plan')
        rec.update({
            'updated_fields': sorted(upd),
            'claims': len(result['change_claims']),
            'not_assessed': result['not_assessed'],
            'pronunciation_not_assessed': any('pronunciation' in x.lower() or '発音' in x for x in result['not_assessed']),
            'stages_before': [(s['stage_id'], s['status']) for s in (old_plan or {}).get('stages', [])],
            'stages_after': [(s['stage_id'], s['status']) for s in (new_plan or {}).get('stages', [])] if new_plan else None,
            'saved_note': result['lesson_note'],
        })
    out.write(json.dumps(rec, ensure_ascii=False) + '\n')
    out.flush()
    tag = 'OK ' if rec['ok'] else 'NG '
    print(f"{tag}{name:<14} {ms:>6}ms  fields={rec.get('updated_fields')} claims={rec.get('claims')} "
          f"stages={rec.get('stages_after')} error={err}")
    if result and chain:
        return apply(profile, result['profile_update']), result['lesson_note']
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--runs', type=int, default=2)
    ap.add_argument('--out', default='probe_report.jsonl')
    a = ap.parse_args()
    if not os.environ.get('GEMINI_API_KEY'):
        sys.exit('GEMINI_API_KEY が未設定です')
    print(f'model={lm.EVAL_MODEL} runs={a.runs}（会話はすべて模擬・DB 不使用）')
    with open(a.out, 'w', encoding='utf-8') as out:
        for run in range(1, a.runs + 1):
            print(f'--- run {run}')
            # 連続3回（初回 → 継続 → 話題転換）。前回の検証済み結果を次回のプロフィールとメモに使う
            prof, notes = dict(EMPTY), []
            for name, turns in (('1_travel_first', TRAVEL_1), ('2_travel_next', TRAVEL_2), ('3_topic_shift', TOPIC_SHIFT)):
                newp, note = run_case(name, prof, notes, turns, out, chain=True)
                if newp is not None:
                    prof = newp
                    notes = notes + [{'lesson_note': note, 'started_at': '2026-12-30T10:00:00+00:00'}]
            base = prof if lc.parse_stored(prof.get('learning_plan'), 'learning_plan') else LEGACY_PROFILE
            run_case('short', dict(EMPTY), [], SHORT, out)
            run_case('flattery', base, notes, FLATTERY, out)
            run_case('asr_errors', base, notes, ASR, out)
            run_case('correction', LEGACY_PROFILE, [], CORRECTION, out)
            run_case('urgent_need', base, notes, URGENT, out)
            run_case('legacy_text', LEGACY_PROFILE, [], TRAVEL_2, out)
    rows = [json.loads(l) for l in open(a.out, encoding='utf-8')]
    ok = sum(r['ok'] for r in rows)
    print(f'=== 合計 {len(rows)} 回 / 検証通過 {ok} / 失敗 {len(rows) - ok}')
    for r in rows:
        if not r['ok']:
            print(f"  NG {r['case']}: {r['error']}")
    print(f'詳細（生の JSON 出力・保存されるメモ）: {a.out}')


if __name__ == '__main__':
    main()
