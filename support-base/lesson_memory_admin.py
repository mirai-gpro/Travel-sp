# -*- coding: utf-8 -*-
"""
英会話レッスンの学習記憶の確認・訂正・削除（運用者用。本人からの依頼に応じて実行する）

環境変数 SUPABASE_URL / SUPABASE_KEY（バックエンドと同じ service_role キー）が必要です。

  python lesson_memory_admin.py show <user_id>
  python lesson_memory_admin.py set <user_id> <field> <value>     field: level|counseling_status|learning_goal|profile_note|learning_plan
                                                                    （level と learning_* を消すときは value に - を指定）
  python lesson_memory_admin.py delete-note <user_id> <note_id>
  python lesson_memory_admin.py delete-all <user_id>              英会話の学習記憶をすべて削除（名前などの共通プロフィールは残る）

削除は物理削除です（次回のレッスンに再出現しません）。コンシェルジュの記憶（user_profiles）は変更しません。
"""
import json
import sys

from lesson_memory import COUNSELING_STATUSES, PROFILE_TEXT_FIELDS, LessonStore


def _client():
    return LessonStore().client


def show(user_id):
    c = _client()
    profile = c.table('lesson_profiles').select(
        'user_id, level, counseling_status, profile_note, learning_goal, learning_plan, revision, created_at, updated_at'
    ).eq('user_id', user_id).execute().data
    notes = c.table('lesson_notes').select('id, lesson_id, started_at, lesson_note, created_at') \
        .eq('user_id', user_id).order('created_at').execute().data
    sessions = c.table('lesson_sessions').select('lesson_id, status, started_at, last_turn_at, attempts, last_error') \
        .eq('user_id', user_id).order('started_at').execute().data
    print(json.dumps({'profile': profile, 'notes': notes, 'sessions': sessions}, ensure_ascii=False, indent=2))


def set_field(user_id, field, value):
    if field == 'level':
        v = None if value == '-' else int(value)
        if v is not None and not 1 <= v <= 5:
            sys.exit('level は 1〜5 または -')
    elif field == 'counseling_status':
        if value not in COUNSELING_STATUSES:
            sys.exit(f'counseling_status は {COUNSELING_STATUSES} のいずれか')
        v = value
    elif field in PROFILE_TEXT_FIELDS:
        v = None if value == '-' else value
    else:
        sys.exit(f'未知の項目: {field}')
    c = _client()
    row = c.table('lesson_profiles').select('revision').eq('user_id', user_id).execute().data
    if not row:
        sys.exit('この user_id の英会話プロフィールはありません')
    res = c.table('lesson_profiles').update({field: v, 'revision': row[0]['revision'] + 1}) \
        .eq('user_id', user_id).eq('revision', row[0]['revision']).execute()
    if not res.data:
        sys.exit('更新できませんでした（同時に更新された可能性があります。もう一度実行してください）')
    print(f'更新しました: {field}')


def delete_note(user_id, note_id):
    res = _client().table('lesson_notes').delete().eq('user_id', user_id).eq('id', int(note_id)).execute()
    print('削除しました' if res.data else '該当するメモはありません')


def delete_all(user_id):
    # lesson_sessions・lesson_turns・lesson_notes は外部キーの ON DELETE CASCADE で一緒に削除される
    res = _client().table('lesson_profiles').delete().eq('user_id', user_id).execute()
    print('英会話の学習記憶を削除しました' if res.data else 'この user_id の英会話の記憶はありません')


if __name__ == '__main__':
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == 'show':
        show(args[1])
    elif len(args) == 4 and args[0] == 'set':
        set_field(args[1], args[2], args[3])
    elif len(args) == 3 and args[0] == 'delete-note':
        delete_note(args[1], args[2])
    elif len(args) == 2 and args[0] == 'delete-all':
        delete_all(args[1])
    else:
        sys.exit(__doc__)
