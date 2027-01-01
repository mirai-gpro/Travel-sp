# -*- coding: utf-8 -*-
"""
英会話レッスン Phase 2-A: 学習計画（learning_plan）・カルテ（profile_note）の形式検証と、
評価 LLM が示す根拠（evidence）の照合を行う純粋関数（DB・LLM にアクセスしない）。

- 教育上の判断（段階・状態・目標・見立て）はここでは行わない。形式と、根拠の実在だけを確認する。
- 保存先は既存の TEXT 列（lesson_profiles.learning_plan / profile_note）。schema_version 付きの JSON 文字列。
- 旧形式（自由記述・NULL・空文字）は「従来の記録」として扱い、変換・破棄しない。
"""
import json
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

SCHEMA_VERSION = 1
PLAN_STATUSES = ('not_started', 'in_progress', 'practical', 'retained')
# 新しい段階をこの状態で作る場合も、段階ごとの根拠が必要（習熟の認定）
MASTERY_STATUSES = ('practical', 'retained')
NOTE_SECTIONS = ('confirmed_facts', 'coach_observations', 'active_focus')
CLAIM_FIELDS = ('level', 'counseling_status', 'learning_goal', 'learning_plan', 'profile_note')
MAX_STAGE_ID_LEN = 64

STATUS_LABEL_JA = {'not_started': '未着手', 'in_progress': '挑戦中', 'practical': '実用圏', 'retained': '定着済み'}


class CurriculumError(ValueError):
    pass


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _text(v, name: str, allow_empty: bool = False) -> str:
    if not isinstance(v, str):
        raise CurriculumError(f'{name}_not_string')
    v = v.strip()
    if not v and not allow_empty:
        raise CurriculumError(f'{name}_empty')
    return v


# ============================================================
# 学習計画（learning_plan）
# ============================================================
def validate_plan(obj: Any) -> Dict[str, Any]:
    """評価 LLM が出した計画の形式を検証し、既知の項目だけの dict を返す。不正なら例外。
    空の計画（段階なし・目標の要約なし）は受け付けない（有効な既存計画を空で上書きしないため）。"""
    if not isinstance(obj, dict):
        raise CurriculumError('plan_not_object')
    if not _is_int(obj.get('schema_version')) or obj['schema_version'] != SCHEMA_VERSION:
        raise CurriculumError('plan_bad_schema_version')
    goal = _text(obj.get('goal_summary'), 'plan_goal_summary')
    stages_in = obj.get('stages')
    if not isinstance(stages_in, list) or not stages_in:
        raise CurriculumError('plan_stages_empty')
    stages, seen = [], set()
    for s in stages_in:
        if not isinstance(s, dict):
            raise CurriculumError('plan_stage_not_object')
        sid = _text(s.get('stage_id'), 'plan_stage_id')
        if len(sid) > MAX_STAGE_ID_LEN or not sid.isprintable():
            raise CurriculumError('plan_bad_stage_id')
        if sid in seen:
            raise CurriculumError(f'plan_duplicate_stage_id: {sid}')
        seen.add(sid)
        status = s.get('status')
        if status not in PLAN_STATUSES:
            raise CurriculumError(f'plan_bad_stage_status: {status!r}')
        stages.append({
            'stage_id': sid,
            'title': _text(s.get('title'), 'plan_stage_title'),
            'status': status,
            'focus_elements': _text(s.get('focus_elements', ''), 'plan_stage_focus', allow_empty=True),
            'coach_note': _text(s.get('coach_note', ''), 'plan_stage_coach_note', allow_empty=True),
        })
    intent_in = obj.get('next_session_intent')
    intent = None
    if intent_in is not None:
        if not isinstance(intent_in, dict):
            raise CurriculumError('plan_intent_not_object')
        target = intent_in.get('target_stage_id')
        if target is not None:
            target = _text(target, 'plan_intent_target')
            if target not in seen:
                raise CurriculumError(f'plan_intent_unknown_stage: {target}')
        intent = {
            'target_stage_id': target,
            'pedagogical_goal': _text(intent_in.get('pedagogical_goal', ''), 'plan_intent_goal', allow_empty=True),
            'flexibility_note': _text(intent_in.get('flexibility_note', ''), 'plan_intent_flex', allow_empty=True),
        }
    return {'schema_version': SCHEMA_VERSION, 'goal_summary': goal, 'stages': stages,
            'next_session_intent': intent}


# ============================================================
# カルテ（profile_note）
# ============================================================
def validate_profile_note(obj: Any) -> Dict[str, Any]:
    """3区分のカルテの形式を検証する。全区分が空のものは受け付けない（既存の記録を空で上書きしないため）。"""
    if not isinstance(obj, dict):
        raise CurriculumError('note_not_object')
    if not _is_int(obj.get('schema_version')) or obj['schema_version'] != SCHEMA_VERSION:
        raise CurriculumError('note_bad_schema_version')
    out: Dict[str, Any] = {'schema_version': SCHEMA_VERSION}
    for sec in NOTE_SECTIONS:
        items = obj.get(sec, [])
        if not isinstance(items, list):
            raise CurriculumError(f'note_{sec}_not_list')
        out[sec] = [_text(i, f'note_{sec}_item') for i in items]
    if not any(out[sec] for sec in NOTE_SECTIONS):
        raise CurriculumError('note_empty')
    return out


def serialize(obj: Dict[str, Any]) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'))


def parse_stored(text: Any, kind: str) -> Optional[Dict[str, Any]]:
    """DB の TEXT を読む。新形式（schema_version 1 で形式が正しい）なら dict、それ以外（旧自由記述・NULL・空・壊れた JSON）は None。"""
    if not isinstance(text, str) or not text.strip().startswith('{'):
        return None
    try:
        obj = json.loads(text)
        return validate_plan(obj) if kind == 'learning_plan' else validate_profile_note(obj)
    except (ValueError, TypeError):
        return None


# ============================================================
# 根拠（evidence）の照合
# ============================================================
_PUNCT_MAP = {'\u2018': "'", '\u2019': "'", '\u201b': "'", '\u2032': "'",
              '\u201c': '"', '\u201d': '"', '\u201f': '"', '\u2033': '"'}


def _normalize_with_map(text: str) -> Tuple[str, List[int]]:
    """意味を変えない最小限の正規化（NFKC・大文字小文字・引用符の字形・空白の連続）。
    正規化後の各文字が元の何文字目に由来するかも返す（保存する引用を原文から切り出すため）。"""
    out: List[str] = []
    idx: List[int] = []
    prev_space = True
    for i, ch in enumerate(text):
        for c in unicodedata.normalize('NFKC', ch).casefold():
            c = _PUNCT_MAP.get(c, c)
            if c.isspace():
                if prev_space:
                    continue
                out.append(' ')
                idx.append(i)
                prev_space = True
            else:
                out.append(c)
                idx.append(i)
                prev_space = False
    while out and out[-1] == ' ':
        out.pop()
        idx.pop()
    return ''.join(out), idx


def normalize(text: str) -> str:
    return _normalize_with_map(text)[0]


def _is_word_char(c: str) -> bool:
    # 単語の境界は英数字で判断する（英語の単語内部の部分一致を拒否）。日本語は分かち書きが無いので対象外。
    return c.isascii() and c.isalnum()


def match_quote(turn_text: str, quote: str) -> Optional[str]:
    """quote が turn_text の中に（正規化のうえで）そのまま含まれ、英単語の途中で切れていなければ、
    元の発話から該当箇所を切り出して返す。含まれなければ None。曖昧一致・類似度は使わない。"""
    nt, idx = _normalize_with_map(turn_text)
    nq = normalize(quote)
    if not nq:
        return None
    start = nt.find(nq)
    while start != -1:
        end = start + len(nq)
        ok_left = not (_is_word_char(nq[0]) and start > 0 and _is_word_char(nt[start - 1]))
        ok_right = not (_is_word_char(nq[-1]) and end < len(nt) and _is_word_char(nt[end]))
        if ok_left and ok_right:
            return turn_text[idx[start]: idx[end - 1] + 1]
        start = nt.find(nq, start + 1)
    return None


def validate_evidence(evidence: Any, turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """evidence: [{"turn_id": 1始まりの番号, "quote": "..."}]。今回のレッスンのユーザー発話に実在する引用だけを認める。
    戻り値は原文から切り出した引用。1件でも不正なら例外。"""
    if not isinstance(evidence, list) or not evidence:
        raise CurriculumError('evidence_missing')
    out = []
    for e in evidence:
        if not isinstance(e, dict):
            raise CurriculumError('evidence_not_object')
        tid = e.get('turn_id')
        if not _is_int(tid) or not 1 <= tid <= len(turns):
            raise CurriculumError(f'evidence_bad_turn_id: {tid!r}')
        turn = turns[tid - 1]
        if turn.get('role') != 'user':
            raise CurriculumError(f'evidence_not_user_turn: {tid}')
        quote = e.get('quote')
        if not isinstance(quote, str) or not quote.strip():
            raise CurriculumError(f'evidence_empty_quote: {tid}')
        original = match_quote(turn.get('text') or '', quote)
        if original is None:
            raise CurriculumError(f'evidence_quote_mismatch: {tid}')
        out.append({'turn_id': tid, 'quote': original})
    return out


# ============================================================
# 変更に必要な根拠の対応
# ============================================================
def stages_needing_claims(new_plan: Dict[str, Any], old_plan: Optional[Dict[str, Any]]) -> List[str]:
    """段階ごとの根拠が必要な stage_id（状態の変更・廃止、新しい段階を実用圏以上で作る場合）。"""
    old = {s['stage_id']: s for s in (old_plan or {}).get('stages', [])}
    new = {s['stage_id']: s for s in new_plan['stages']}
    need = []
    for sid, s in new.items():
        if sid in old:
            if old[sid]['status'] != s['status']:
                need.append(sid)
        elif s['status'] in MASTERY_STATUSES:
            need.append(sid)
    need.extend(sid for sid in old if sid not in new)
    return need


def validate_claims(claims: Any, raw_fields: List[str], changed: Dict[str, Any],
                    old_plan: Optional[Dict[str, Any]], turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """change_claims を検証する。
    - 各主張の field は profile_update に含まれた項目、stage_id は新旧いずれかの計画の段階。
    - 根拠は全件が今回のユーザー発話に実在すること（1件でも不正なら失敗）。
    - 実際に変わる項目ごと、段階ごとの根拠が必要な stage_id ごとに、主張が1件以上あること。
    戻り値: 検証済みの主張（実際に変わる項目のもの）。"""
    if claims is None:
        claims = []
    if not isinstance(claims, list):
        raise CurriculumError('claims_not_list')
    new_plan = changed.get('learning_plan_obj')
    stage_ids = {s['stage_id'] for s in (old_plan or {}).get('stages', [])} | \
                {s['stage_id'] for s in (new_plan or {}).get('stages', [])}
    out = []
    for c in claims:
        if not isinstance(c, dict):
            raise CurriculumError('claim_not_object')
        field = c.get('field')
        if field not in CLAIM_FIELDS or field not in raw_fields:
            raise CurriculumError(f'claim_bad_field: {field!r}')
        sid = c.get('stage_id')
        if sid is not None:
            if field != 'learning_plan' or not isinstance(sid, str) or sid not in stage_ids:
                raise CurriculumError(f'claim_bad_stage_id: {sid!r}')
        text = _text(c.get('claim'), 'claim_text')
        evidence = validate_evidence(c.get('evidence'), turns)
        if field in changed['fields']:
            out.append({'field': field, 'stage_id': sid, 'claim': text, 'evidence': evidence})
    for field in changed['fields']:
        if not any(c['field'] == field for c in out):
            raise CurriculumError(f'claim_missing_for_field: {field}')
    if new_plan is not None:
        for sid in stages_needing_claims(new_plan, old_plan):
            if not any(c['field'] == 'learning_plan' and c['stage_id'] == sid for c in out):
                raise CurriculumError(f'claim_missing_for_stage: {sid}')
    return out


def validate_not_assessed(v: Any) -> List[str]:
    if v is None:
        return []
    if not isinstance(v, list):
        raise CurriculumError('not_assessed_not_list')
    return [_text(i, 'not_assessed_item') for i in v]


def format_grounding_appendix(lesson_id: str, claims: List[Dict[str, Any]], not_assessed: List[str]) -> str:
    """検証済みの変更理由・根拠をレッスンメモに追記する短い文章（lesson_turns は保存後に消えるため）。"""
    if not claims and not not_assessed:
        return ''
    lines = [f'【記録の変更と根拠（システムで原文照合済み） lesson_id={lesson_id}】']
    for c in claims:
        target = c['field'] + (f" / {c['stage_id']}" if c['stage_id'] else '')
        quotes = ' '.join(f"[{e['turn_id']}]「{e['quote']}」" for e in c['evidence'])
        lines.append(f"- {target}: {c['claim']} 根拠: {quotes}")
    if not_assessed:
        lines.append(f"- 評価していない項目: {', '.join(not_assessed)}")
    return '\n'.join(lines)


# ============================================================
# 表示（Live の {user_context} 用。教育判断はしない）
# ============================================================
def render_plan(text: Any) -> str:
    plan = parse_stored(text, 'learning_plan')
    if plan is None:
        return f"（旧形式の自由記述）{text}" if isinstance(text, str) and text.strip() else '（未策定）'
    lines = [f"目標の要約: {plan['goal_summary']}"]
    for s in plan['stages']:
        extra = '／'.join(x for x in (s['focus_elements'], s['coach_note']) if x)
        lines.append(f"  - {s['stage_id']} [{STATUS_LABEL_JA[s['status']]}] {s['title']}" + (f"（{extra}）" if extra else ''))
    intent = plan.get('next_session_intent')
    if intent:
        lines.append(f"  次回の方針: 対象={intent['target_stage_id'] or '指定なし'} / {intent['pedagogical_goal']}"
                     + (f" / 柔軟性: {intent['flexibility_note']}" if intent['flexibility_note'] else ''))
    return '\n'.join(lines)


def render_profile_note(text: Any) -> str:
    note = parse_stored(text, 'profile_note')
    if note is None:
        return f"（旧形式の自由記述）{text}" if isinstance(text, str) and text.strip() else '（未記録）'
    labels = {'confirmed_facts': '本人が述べた事実', 'coach_observations': '講師の見立て（仮説を含む）',
              'active_focus': '重点的に扱うこと'}
    lines = []
    for sec in NOTE_SECTIONS:
        if note[sec]:
            lines.append(f"  {labels[sec]}:")
            lines.extend(f"    - {i}" for i in note[sec])
    return '\n'.join(lines)


# ============================================================
# 本人向けの表示用投影（達成度の計算。教育上の判断はしない）
# ============================================================
# 学習計画の stages を到達項目（Can-Do）として数える。practical / retained だけを到達に数える。
LEVEL_LABEL_JA = {1: '入門', 2: '初級', 3: '中級', 4: '中上級', 5: '上級'}
RESULT_SCHEMA_VERSION = 1
RESULT_BEGIN = '<<<LESSON_RESULT_V1>>>'
RESULT_END = '<<<END_LESSON_RESULT>>>'
MAX_SUMMARY_ITEMS = 2
MAX_SUMMARY_LEN = 200


def progress_of(plan: Optional[Dict[str, Any]]) -> Optional[Dict[str, int]]:
    """有効な計画の到達数・総数・百分率（四捨五入の整数）。計画が無い・段階が無い時は None（0% にしない）。"""
    if not plan or not plan.get('stages'):
        return None
    total = len(plan['stages'])
    achieved = sum(1 for s in plan['stages'] if s.get('status') in MASTERY_STATUSES)
    return {'achieved': achieved, 'total': total, 'percent': int(achieved * 100 / total + 0.5)}


def project_for_learner(profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """保存済みプロフィールから、本人に見せてよい項目だけを取り出す。
    カルテ（profile_note）、coach_note、所有鍵、行全体は含めない。旧形式・壊れた計画は「構造化された計画なし」。"""
    profile = profile or {}
    plan = parse_stored(profile.get('learning_plan'), 'learning_plan')
    level = profile.get('level')
    if not (_is_int(level) and 1 <= level <= 5):
        level = None
    goal = (profile.get('learning_goal') or '').strip() or (plan or {}).get('goal_summary') or None
    out: Dict[str, Any] = {
        'goal': goal,
        'level': level,
        'counseling_status': profile.get('counseling_status') or 'not_started',
        'has_plan': plan is not None,
        'progress': progress_of(plan),
        'stages': [],
        'next_intent': None,
    }
    if plan:
        out['stages'] = [{'stage_id': s['stage_id'], 'title': s['title'], 'status': s['status']}
                         for s in plan['stages']]
        nsi = plan.get('next_session_intent')
        if nsi:
            titles = {s['stage_id']: s['title'] for s in plan['stages']}
            out['next_intent'] = {'target_stage_id': nsi['target_stage_id'],
                                  'target_title': titles.get(nsi['target_stage_id'], ''),
                                  'text': nsi.get('pedagogical_goal') or ''}
    return out


def validate_learner_summary(v: Any) -> Dict[str, Any]:
    """評価 LLM の本人向け要約（任意項目）。無ければ空。型が不正なら例外。"""
    if v is None:
        return {'achievements': [], 'plan_change_reason': None}
    if not isinstance(v, dict):
        raise CurriculumError('summary_not_object')
    ach = v.get('achievements', [])
    if ach is None:
        ach = []
    if not isinstance(ach, list) or len(ach) > MAX_SUMMARY_ITEMS:
        raise CurriculumError('summary_bad_achievements')
    out_ach = []
    for a in ach:
        a = _text(a, 'summary_achievement')
        out_ach.append(a[:MAX_SUMMARY_LEN])
    reason = v.get('plan_change_reason')
    if reason is not None:
        reason = _text(reason, 'summary_plan_change_reason', allow_empty=True)[:MAX_SUMMARY_LEN] or None
    return {'achievements': out_ach, 'plan_change_reason': reason}


def build_lesson_result(lesson_id: str, old_profile: Dict[str, Any], clean_update: Optional[Dict[str, Any]],
                        summary: Dict[str, Any], stale: bool) -> Dict[str, Any]:
    """確定した終了結果（本人向け）。数値・項目名は検証済みの旧／新の計画から決め、LLM に数字を作らせない。
    stale: このレッスンの開始後にプロフィールが別の処理で更新されていた（開始時の表示と比較できない）。"""
    clean_update = clean_update or {}
    old_plan = parse_stored((old_profile or {}).get('learning_plan'), 'learning_plan')
    if 'learning_plan' in clean_update:
        new_plan = parse_stored(clean_update['learning_plan'], 'learning_plan')
    else:
        new_plan = old_plan
    old_goal = ((old_profile or {}).get('learning_goal') or '').strip()
    new_goal = clean_update.get('learning_goal', old_goal) or ''
    before, after = progress_of(old_plan), progress_of(new_plan)
    plan_changed = 'learning_plan' in clean_update or 'learning_goal' in clean_update

    def shape(p):
        return None if not p else [(s['stage_id'], s['title']) for s in p['stages']]

    same_items = (old_plan is not None and new_plan is not None and shape(old_plan) == shape(new_plan)
                  and old_plan['goal_summary'] == new_plan['goal_summary'] and old_goal == new_goal.strip())
    comparable = bool(before and after and same_items and not stale)
    newly = []
    if old_plan and new_plan and not stale:
        old_by_id = {s['stage_id']: s for s in old_plan['stages']}
        for s in new_plan['stages']:
            o = old_by_id.get(s['stage_id'])
            if (o and o['title'] == s['title'] and o['status'] not in MASTERY_STATUSES
                    and s['status'] in MASTERY_STATUSES):
                newly.append(s['title'])
    nsi = (new_plan or {}).get('next_session_intent')
    next_intent = None
    if nsi:
        titles = {s['stage_id']: s['title'] for s in new_plan['stages']}
        next_intent = nsi.get('pedagogical_goal') or titles.get(nsi['target_stage_id']) or None
    level = clean_update.get('level', (old_profile or {}).get('level'))
    return {
        'schema_version': RESULT_SCHEMA_VERSION,
        'lesson_id': lesson_id,
        'goal': new_goal.strip() or (new_plan or {}).get('goal_summary') or None,
        'level': level if _is_int(level) and 1 <= level <= 5 else None,
        'before': before if not stale else None,
        'after': after,
        'comparable': comparable,
        'delta_points': (after['percent'] - before['percent']) if comparable else None,
        'newly_achieved': newly,
        'achievements': summary.get('achievements') or [],
        'next_intent': next_intent,
        'plan_changed': plan_changed,
        'plan_change_reason': summary.get('plan_change_reason') if plan_changed else None,
        'baseline': before is None and after is not None,
        'stale': stale,
    }


def format_result_block(result: Dict[str, Any]) -> str:
    """lesson_note の末尾に付ける、版付きの構造化終了結果（1行の JSON を区切りで囲む）。"""
    return f"{RESULT_BEGIN}{json.dumps(result, ensure_ascii=False, separators=(',', ':'))}{RESULT_END}"


def split_result_block(note: Any) -> Tuple[str, Optional[Dict[str, Any]]]:
    """メモ本文と構造化終了結果を分ける。結果が無い・壊れている時は (本文, None)。
    LLM の入力・記憶の表示には本文だけを使う（構造化部分を混ぜない）。"""
    if not isinstance(note, str):
        return note, None
    i = note.rfind(RESULT_BEGIN)
    if i < 0 or not note.rstrip().endswith(RESULT_END):
        return note, None
    body = note[:i].rstrip()
    payload = note.rstrip()[i + len(RESULT_BEGIN):-len(RESULT_END)]
    try:
        obj = json.loads(payload)
    except ValueError:
        return body, None
    if not isinstance(obj, dict) or obj.get('schema_version') != RESULT_SCHEMA_VERSION:
        return body, None
    return body, obj


# ============================================================
# Live の update_lesson_ui の引数検証（画面表示用。プロフィールは更新しない）
# ============================================================
UI_PHASES = ('purpose', 'goal', 'assessment', 'result', 'review', 'review_practice', 'lesson', 'reflection')
MAX_UI_GOAL_LEN = 120
MAX_UI_PLAN_ITEMS = 15
MAX_UI_ITEM_LEN = 80


def validate_ui_update(args: Any, allowed_stage_ids: List[str]) -> Dict[str, Any]:
    """phase は必須。他は任意。不正な値は例外（呼び出し側は音声を止めず、画面は最後の有効な状態のまま）。"""
    if not isinstance(args, dict):
        raise CurriculumError('ui_not_object')
    phase = args.get('phase')
    if phase not in UI_PHASES:
        raise CurriculumError(f'ui_bad_phase: {phase!r}')
    out: Dict[str, Any] = {'phase': phase, 'display_goal': None, 'provisional_level': None,
                           'focus_stage_id': None, 'plan_items': None}
    goal = args.get('display_goal')
    if goal is not None:
        goal = _text(goal, 'ui_display_goal', allow_empty=True)
        out['display_goal'] = goal[:MAX_UI_GOAL_LEN] or None
    level = args.get('provisional_level')
    if level is not None:
        if isinstance(level, float) and level.is_integer():
            level = int(level)   # JSON の数値が float で届く場合
        if not _is_int(level) or not 1 <= level <= 5:
            raise CurriculumError(f'ui_bad_level: {level!r}')
        out['provisional_level'] = level
    sid = args.get('focus_stage_id')
    if sid is not None and sid != '':
        if sid not in allowed_stage_ids:
            raise CurriculumError('ui_unknown_stage_id')
        out['focus_stage_id'] = sid
    items = args.get('plan_items')
    if items is not None:
        if not isinstance(items, list) or len(items) > MAX_UI_PLAN_ITEMS:
            raise CurriculumError('ui_bad_plan_items')
        clean = [(_text(t, 'ui_plan_item'))[:MAX_UI_ITEM_LEN] for t in items]
        out['plan_items'] = clean or None
    return out
