"""Persistent QQ drawing queue for the existing Codex worker and QQ sender."""

from contextlib import closing, contextmanager
from datetime import datetime, time as midnight, timedelta
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
from zoneinfo import ZoneInfo

import douyin_comment_drawing as drawing


BASE = Path(__file__).resolve().parent
DATABASE = BASE / '.qq-drawings.sqlite3'
IMAGES = BASE / '.qq-drawings'
DAILY_LIMIT = 30
LOCAL_DAY = ZoneInfo('America/New_York')


@contextmanager
def transaction():
    with closing(sqlite3.connect(DATABASE, timeout=5)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute('''CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, group_id TEXT NOT NULL, message_id TEXT NOT NULL,
            character TEXT NOT NULL, subject TEXT NOT NULL, created INTEGER NOT NULL,
            requested_day TEXT NOT NULL, state TEXT NOT NULL, due INTEGER NOT NULL,
            render_attempts INTEGER NOT NULL DEFAULT 0, send_attempts INTEGER NOT NULL DEFAULT 0,
            sending_day TEXT, has_image INTEGER NOT NULL DEFAULT 0
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS render_slots (
            day TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY (day, id)
        )''')
        conn.execute('BEGIN IMMEDIATE')
        yield conn


def local_date():
    return datetime.now(LOCAL_DAY).date()


def next_midnight():
    return int(datetime.combine(local_date() + timedelta(days=1), midnight.min, LOCAL_DAY).timestamp())


def enqueue(group, message, text):
    if not re.fullmatch(r'\d{1,18}', group) or not re.fullmatch(r'-?\d{1,20}', message):
        return None
    request = drawing.drawing_request(text) if len(text) <= 350 else None
    if not request:
        return None
    character, subject = request
    key = hashlib.sha256(f'qq:{group}:{message}'.encode()).hexdigest()[:16]
    now = int(time.time())
    day = local_date().isoformat()
    with transaction() as conn:
        if conn.execute('SELECT id FROM jobs WHERE id = ?', (key,)).fetchone():
            return 'duplicate'
        used = conn.execute("SELECT count(*) FROM jobs WHERE requested_day = ? AND state != 'limited'", (day,)).fetchone()[0]
        state = 'limited' if used >= DAILY_LIMIT else 'queued'
        conn.execute('''INSERT INTO jobs (id, group_id, message_id, character, subject, created, requested_day, state, due)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                     (key, group, message, character, subject, now, day, state, now))
        return state


def lookup(key):
    if not DATABASE.is_file() or not re.fullmatch(r'[a-f0-9]{16}', key):
        return None
    with transaction() as conn:
        return conn.execute('SELECT * FROM jobs WHERE id = ?', (key,)).fetchone()


def next_job():
    if not DATABASE.is_file():
        return None
    now = int(time.time())
    with transaction() as conn:
        return conn.execute("""SELECT id, created FROM jobs WHERE state IN ('queued', 'rendering') AND due <= ?
                            ORDER BY created, rowid LIMIT 1""", (now,)).fetchone()


def image_path(key):
    if not re.fullmatch(r'[a-f0-9]{16}', key):
        raise ValueError('Invalid QQ drawing ID')
    return IMAGES / (key + '.png')


def reserve(key):
    now = int(time.time())
    day = local_date().isoformat()
    with transaction() as conn:
        job = conn.execute('SELECT * FROM jobs WHERE id = ?', (key,)).fetchone()
        if not job or job['state'] not in ('queued', 'rendering') or job['due'] > now:
            return None
        if job['render_attempts'] >= 3:
            conn.execute("UPDATE jobs SET state = 'ready', has_image = 0, due = ? WHERE id = ?", (now, key))
            return None
        held = conn.execute('SELECT 1 FROM render_slots WHERE day = ? AND id = ?', (day, key)).fetchone()
        if not held and conn.execute('SELECT count(*) FROM render_slots WHERE day = ?', (day,)).fetchone()[0] >= DAILY_LIMIT:
            conn.execute("UPDATE jobs SET state = 'queued', due = ? WHERE id = ?", (next_midnight(), key))
            return None
        if not held:
            conn.execute('INSERT INTO render_slots (day, id) VALUES (?, ?)', (day, key))
        conn.execute("UPDATE jobs SET state = 'rendering', due = ?, render_attempts = render_attempts + 1 WHERE id = ?",
                     (now + 600, key))
        return {'character': job['character'], 'subject': job['subject']}


def retry(key):
    with transaction() as conn:
        conn.execute('''UPDATE jobs SET state = CASE WHEN render_attempts >= 3 THEN 'ready' ELSE 'queued' END,
                     due = ?, has_image = 0 WHERE id = ? AND state = 'rendering' ''', (int(time.time()) + 90, key))


def mark_ready(key):
    if not image_path(key).is_file():
        return
    with transaction() as conn:
        conn.execute('''UPDATE jobs SET state = 'ready', has_image = 1, due = ?
                     WHERE id = ? AND state = 'rendering' ''', (int(time.time()), key))


def claim(groups):
    if not DATABASE.is_file() or not groups:
        return None
    day = local_date().isoformat()
    now = int(time.time())
    placeholders = ','.join('?' for _ in groups)
    with transaction() as conn:
        conn.execute("UPDATE jobs SET state = 'unconfirmed' WHERE state = 'sending' AND due <= ?", (now,))
        available = conn.execute('SELECT count(*) FROM jobs WHERE sending_day = ? AND has_image = 1', (day,)).fetchone()[0] < DAILY_LIMIT
        job = conn.execute(f'''SELECT * FROM jobs WHERE state = 'ready' AND due <= ?
                            AND group_id IN ({placeholders}) AND (has_image = 0 OR ?)
                            ORDER BY created, rowid LIMIT 1''', (now, *groups, available)).fetchone()
        if job is None:
            return None
        conn.execute("UPDATE jobs SET state = 'sending', sending_day = ?, due = ?, send_attempts = send_attempts + 1 WHERE id = ?",
                     (day, now + 120, job['id']))
        return {'id': job['id'], 'group': job['group_id'], 'message': job['message_id'],
                'caption': drawing.drawing_caption(job['id'], job['character'], job['subject']),
                'path': str(image_path(job['id'])) if job['has_image'] else None}


def finish(key, result):
    if result not in ('sent', 'rejected', 'unconfirmed', 'deferred'):
        raise ValueError('Invalid QQ send result')
    with transaction() as conn:
        job = conn.execute("SELECT send_attempts FROM jobs WHERE id = ? AND state = 'sending'", (key,)).fetchone()
        if not job:
            return
        state = 'ready' if result == 'deferred' else result
        if result == 'rejected':
            state = 'ready' if job['send_attempts'] < 3 else 'failed'
        if state in ('ready', 'failed'):
            conn.execute('''UPDATE jobs SET state = ?, sending_day = NULL, due = ?,
                            send_attempts = send_attempts - ? WHERE id = ?''',
                         (state, int(time.time()) + 45, int(result == 'deferred'), key))
        else:
            conn.execute('UPDATE jobs SET state = ? WHERE id = ?', (state, key))
    if state in ('sent', 'failed'):
        image_path(key).unlink(missing_ok=True)


def main():
    action, *args = sys.argv[1:]
    if action == 'enqueue':
        print(json.dumps(enqueue(*args)))
    elif action == 'claim':
        print(json.dumps(claim(args), ensure_ascii=True))
    elif action == 'finish':
        finish(*args)
    else:
        raise SystemExit('Unknown QQ drawing action')


if __name__ == '__main__':
    main()
