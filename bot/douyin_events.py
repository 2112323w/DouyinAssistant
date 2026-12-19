"""Wake the dedicated handset when Douyin posts an actionable notification."""

from dataclasses import dataclass
from datetime import datetime
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET

import douyin_new_video as new_video


POLL_SECONDS = 3
BATCH_LIMITS = {'comment': 8, 'interaction': 1}
RECENT_COMMENT_MINUTES = 15
COMMENT_REVIEW_SECONDS = 300
COMMENT_REVIEW_MINUTES = 60
# 2026-12-13：评论扎堆时先回最新的，旧的会排到 60 分钟以外；服务停机时也一样。
# 每隔半小时（和每次启动后）往回看 6 小时，把从没回过的补上。
CATCH_UP_MINUTES = 360
CATCH_UP_SECONDS = 1800
_next_catch_up = [0.0]
_oldest_turn = [False]
# 高峰期（2026-12-13 主人：积压九百多条就别一直往下翻了，适当放弃一些没关系）
PEAK_BACKLOG = 30          # 排队超过这么多条算高峰
PEAK_CLEAR = 8             # 降到这么多条才算高峰过了；外面往往还堵着没数进来的
PEAK_KEEP = 40             # 高峰期只留这么多条，有话说的优先，同样的留新的
PEAK_MAX_AGE = 3600        # 高峰期超过一小时的不再回
PEAK_BATCH = 12
PEAK_SHARE = 4             # 每 4 个位置留 1 个给只喊名字、只说发语音的，别让他们一直轮不上
ONE_DAY_MS = 86_400_000
STATE_PATH = Path(__file__).with_name('notification-state.json')
COMMENT_PREFIX = re.compile(
    r'^(?:在评论中提到(?:了)?你|提到(?:了)?你|'
    r'评论了你(?:的(?:视频|作品|评论))?|回复了你(?:的评论)?|评论了|回复了)\s*[:：]\s*(.+)$'
)
COMMENT_WITHOUT_PREVIEW = re.compile(r'^(?:回复|回复了你(?:的评论)?|评论了你(?:的(?:视频|作品))?)$')
INTERACTION_TITLES = {'互动消息', '评论通知', '评论和提及'}
MEDIA = {'图片', '视频', '语音', '表情', '分享视频', '文件'}


def now_ms():
    return time.time_ns() // 1_000_000


def compact(value):
    return ''.join(char for char in unicodedata.normalize('NFKC', value).casefold()
                   if not char.isspace() and not unicodedata.category(char).startswith(('P', 'C')))


def digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def actor_key(name):
    name = re.sub(r'\s*\[[^\]]{0,7}关注[^\]]{0,5}\]\s*$', '', name.strip())
    normalized = compact(name)
    return digest(normalized) if normalized else ''


def preview_key(value):
    text = compact(value)
    return {str(length): digest(text[:length]) for length in {len(text), min(18, len(text))} if length}


def preview_matches(expected, value):
    normalized = compact(value)
    full = max(map(int, expected), default=0)
    if not full:
        return False
    if len(normalized) >= full:
        return digest(normalized[:full]) == expected[str(full)]
    # The app can truncate a long notification in its inbox or interaction list.
    for length, hashed in expected.items():
        if len(normalized) >= int(length) and digest(normalized[:int(length)]) == hashed:
            return True
    return False


def is_collapsed_notice(label):
    return label.strip().startswith("已收起可能打扰的评论")


def parse_notifications(raw, package):
    _, found, active = raw.partition('\n  Notification List:')
    if not found:
        raise RuntimeError('Android did not return its active notification list.')
    active = re.split(r'\n  \S', active, maxsplit=1)[0]
    for record in re.split(r'\n    (?=NotificationRecord\()', active):
        key = re.search(r'(?m)^\s+key=(\S+)$', record)
        posted = re.search(r'(?m)^\s+mUpdateTimeMs=(\d+)$', record)
        if not key or not posted or key[1].split('|')[1:2] != [package]:
            continue
        fields = dict(re.findall(r'(?m)^\s+android\.(title|text|bigText)=\w+ \((.*)\)\s*$', record))
        title = fields.get('title', '').strip()
        if is_collapsed_notice(title):
            continue
        descriptions = (fields.get('bigText', '').strip(), fields.get('text', '').strip())
        comment = next((m for value in descriptions if (m := COMMENT_PREFIX.match(value))), None)
        if (title in INTERACTION_TITLES
                or any(COMMENT_WITHOUT_PREVIEW.fullmatch(value) for value in descriptions)):
            kind, match = 'interaction', None
        elif comment:
            kind, match = 'comment', comment
        else:
            continue
        name = actor_key(title)
        preview = preview_key(match[1]) if match else {}
        if kind == 'interaction' or (name and preview):
            yield digest(f'{key[1]}:{posted[1]}'), {
                'kind': kind, 'actor': name, 'preview': preview, 'posted': int(posted[1]),
            }


def read_state(path, started):
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'started': started, 'pending': {}, 'done': {}}
    if not isinstance(state.get('started'), int) or not all(
            isinstance(state.get(key), dict) for key in ('pending', 'done')):
        raise RuntimeError('Notification state is malformed; refusing to replay messages.')
    state['pending'] = {key: item for key, item in state['pending'].items() if item.get('kind') in BATCH_LIMITS}
    return state


def save_state(state, path):
    stream = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.notification-state-', delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(state, stream, separators=(',', ':'))
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def ingest(state, records, now):
    cutoff = max(state['started'], now - ONE_DAY_MS)
    old_count = len(state['done'])
    state['done'] = {key: when for key, when in state['done'].items() if when >= cutoff}
    changed = len(state['done']) != old_count
    expired_comments = 0
    collapsed_actor = actor_key("已收起可能打扰的评论")
    for key, pending in list(state['pending'].items()):
        if pending.get('source') == 'review-retry' and pending['actor'] == collapsed_actor:
            del state['pending'][key]
            changed = True
            continue
        if pending['posted'] < cutoff:
            expired_comments += pending['kind'] == 'comment'
            del state['pending'][key]
            changed = True
    if expired_comments:
        print(f'⚠️ {expired_comments} 条待回评论已超过一天，仍未能完成回复。', flush=True)
    for key, notice in records:
        if notice['posted'] < cutoff or key in state['done'] or key in state['pending']:
            continue
        state['pending'][key] = {**notice, 'attempts': 0, 'due': now}
        changed = True
    return changed


def finish(state, keys, path):
    for key in keys:
        state['pending'].pop(key, None)
        state['done'][key] = now_ms()
    save_state(state, path)


# 2026-12-13：表情包/图片评论的推送写「表情」，互动消息列表却只写「某某,评论了你」，两边要能对上。
_MEDIA_PUSH = [preview_key(word) for word in ('表情', '表情包', '图片', '动图', '贴纸', '照片')]
_MEDIA_ROW = re.compile(r'^(?:互相关注|朋友|作者|粉丝)*(?:评论了你(?:的作品)?|回复了你(?:的评论)?|回复)$')


def is_media_row(who, body):
    """The list shows only 「某某,评论了你」 for a sticker or picture comment."""
    name, text = compact(who), compact(body)
    return bool(name) and text.startswith(name) and bool(_MEDIA_ROW.fullmatch(text[len(name):]))


def matches(events, who, body):
    name = actor_key(who)
    media = is_media_row(who, body)
    return {key for key, item in events.items()
            if item['actor'] == name and (preview_matches(item['preview'], body)
                                          or (media and item['preview'] in _MEDIA_PUSH))}


def pending_comments(state):
    return {key: item for key, item in state['pending'].items() if item.get('kind') == 'comment'}


def comment_retry_due(attempts, now):
    return now + min(1_800_000, 120_000 * 2 ** min(attempts - 1, 4))


def comment_retry_hooks(state, path):
    def complete(who, body, window=None):
        """Finish the answered push. window is when the answered comment itself was posted."""
        comments = pending_comments(state)
        keys = matches(comments, who, body)
        if window is not None:
            pushes = {key for key in keys if comments[key].get('source') != 'review-retry'}
            answered = {key for key in pushes
                        if window[0] - 150 <= comments[key]['posted'] / 1000 <= window[1] + 150}
            if answered:
                # 同一个人连发几张表情、几句一样的话：只销掉回过的那条，别的留着接着回
                for key in pushes - answered:
                    comments[key]['after'] = time.time()
                    print('  同一个人还有一条一样的评论没回，留着接着回。', flush=True)
                keys -= pushes - answered
        if keys:
            finish(state, keys, path)

    def proven(who, body):
        """(上次回复时间, 推送时间)：这条待回评论之前已证明没被回过；没有证据返回 None。"""
        comments = pending_comments(state)
        found = [(comments[key]['after'], 0.0 if comments[key].get('source') == 'review-retry'
                  else comments[key]['posted'] / 1000)
                 for key in matches(comments, who, body) if comments[key].get('after') is not None]
        return max(found, default=None)

    def deferred(who, body):
        comments = pending_comments(state)
        now = now_ms()
        return any(comments[key].get('generation_attempts', 0) and comments[key]['due'] > now
                   for key in matches(comments, who, body))

    def retry(who, body, after=None, window=None):
        if is_collapsed_notice(who):
            return
        now = now_ms()
        comments = pending_comments(state)
        keys = matches(comments, who, body)
        if not keys:
            actor, preview = actor_key(who), preview_key(body)
            if not actor or not preview:
                print('⚠️ 评论身份信息不足，留待下次扫描核对。', flush=True)
                return
            key = digest(f"review-retry:{actor}:{json.dumps(preview, sort_keys=True)}")
            state['pending'][key] = {'kind': 'comment', 'actor': actor, 'preview': preview,
                                     'posted': now, 'source': 'review-retry', 'attempts': 0, 'due': now}
            keys = {key}
        due = now
        for key in keys:
            pending = state['pending'][key]
            attempts = pending.get('generation_attempts', 0) + 1
            pending.update(attempts=0, generation_attempts=attempts, due=comment_retry_due(attempts, now))
            if after is not None:
                pending['after'] = after
            if window is not None:
                pending.setdefault('seen', window[0])
            due = max(due, pending['due'])
        save_state(state, path)
        print(f'↻ 回评已保留，{(due - now) // 60_000} 分钟后重试。', flush=True)

    return {'notice_complete': complete, 'notice_retry': retry, 'notice_deferred': deferred,
            'notice_proven': proven}


def retry_unfinished_notice(pending, now):
    """Back off on unverified comments without treating them as completed."""
    if pending['due'] > now:
        return False
    pending['attempts'] += 1
    if pending['kind'] == 'comment':
        attempts = pending['attempts']
        delay = min(1_800_000, 25_000 * 2 ** min(attempts - 1, 7))
        pending['due'] = now + delay
        if earlier_failures := pending.get('generation_attempts', 0):
            pending['due'] = max(pending['due'], comment_retry_due(earlier_failures, now))
        return False
    if pending['attempts'] >= 3:
        return True
    pending['due'] = now + 25_000 * pending['attempts']
    return False


def rid(node):
    return node.get('resource-id', '').rsplit('/', 1)[-1]


def labeled(root, resource, package):
    resources = (resource,) if isinstance(resource, str) else resource
    return [node for node in root.iter('node')
            if rid(node) in resources and node.get('package') == package]


def bounds(node):
    return tuple(map(int, re.findall(r'-?\d+', node.get('bounds', ''))))


def click(bot, node, label):
    x, y, right, bottom = bounds(node)
    bot.tap((x + right) // 2, (y + bottom) // 2, label)


def hierarchy(bot):
    for _ in range(3):
        if bot._dump_once():
            raw = bot.adb('exec-out', 'cat', '/sdcard/ui.xml')
            if match := re.search(r'<\?xml.*</hierarchy>', raw, re.S):
                try:
                    return ET.fromstring(match[0])
                except ET.ParseError:
                    pass
        time.sleep(.6)
    raise RuntimeError('The Douyin accessibility hierarchy is unavailable.')


def is_interaction_page(root, package):
    return any(node.get('text') == '互动消息' for node in labeled(root, 'text1', package))


def open_inbox(bot, accept_interactions=False, *, read_root=None):
    read_root = read_root or hierarchy
    tried_feed_tab = False
    for _ in range(5):
        try:
            root = read_root(bot)
        except RuntimeError:
            if tried_feed_tab or bot.PKG not in bot.current_pkg():
                raise
            tried_feed_tab = True
            # This handset's known Messages tab also works while the video feed is not idle.
            bot.tap(740, 2220, '抖音消息')
            time.sleep(2)
            continue
        thread_open = labeled(root, ('vwq', 'vwp'), bot.PKG) and labeled(root, ('v6j', 'v6i'), bot.PKG)
        interactions_open = is_interaction_page(root, bot.PKG)
        if interactions_open and accept_interactions:
            return root
        if thread_open or interactions_open or stranger_page(root, bot.PKG):
            bot.back()
            time.sleep(1.2)
            continue
        if inbox_view(root, bot.PKG):
            return root
        tabs = [node for node in labeled(root, ('0pv', '0pu'), bot.PKG) if node.get('text') == '消息']
        if tabs:
            _, top, _, bottom = bounds(tabs[0])
            if rid(tabs[0]) == '0pu' and bottom - top < 25:
                bot.tap(740, 2220, '抖音消息')
            else:
                click(bot, tabs[0], '抖音消息')
        else:
            bot.back()
        time.sleep(1.5)
    raise RuntimeError('The Douyin inbox did not open.')


def open_interactions(bot, *, start_at_top=False, read_root=None):
    read_root = read_root or hierarchy
    root = open_inbox(bot, accept_interactions=not start_at_top, read_root=read_root)
    if is_interaction_page(root, bot.PKG):
        return
    entries = [row for row in root.iter('node')
               if row.get('package') == bot.PKG
               and (rid(row) in ('zeo', 'zfe') or row.get('class') == 'android.widget.Button')
               and re.match(r'^互动消息(?:[,，]|$)', row.get('content-desc', ''))
               and row.get('clickable') == 'true' and row.get('enabled') != 'false']
    if len(entries) != 1:
        raise RuntimeError('The Douyin interaction entry could not be identified.')
    click(bot, entries[0], '打开互动消息')
    for _ in range(3):
        time.sleep(1)
        if is_interaction_page(read_root(bot), bot.PKG):
            return
    raise RuntimeError('The Douyin interaction page did not open.')


# 互动消息标题点开有筛选。点赞、收藏关不掉（通知设置只管弹不弹提醒），但看这两类就全隔开了。
# 每次重新进互动消息都会变回「全部消息」，所以打开后要重新选（2026-12-13 主人）
COMMENTS_VIEW, MENTIONS_VIEW = '收到的评论', '提及'
VIEWS = (COMMENTS_VIEW, MENTIONS_VIEW)


def view_of(summary):
    """这条消息在哪个筛选里；看不出来返回 None。"""
    if re.search(r'提到(?:了)?你', (summary or '').split(':')[0].split('：')[0]):
        return MENTIONS_VIEW
    if re.search(r'(?:评论了你|回复)', summary or ''):
        return COMMENTS_VIEW
    return None


def _view_options(root, package):
    """筛选菜单里的选项：名字 -> (节点, 是否选中)。"""
    options = {}
    for node in root.iter('node'):
        label = node.get('content-desc') or ''
        name = re.sub(r'^已选中[,，]\s*', '', label)
        if (node.get('package') == package and node.get('clickable') == 'true'
                and name in ('全部消息', '赞与收藏', *VIEWS)):
            options[name] = node, name != label
    return options if '全部消息' in options and all(view in options for view in VIEWS) else {}


def choose_view(bot, view):
    """在互动消息页只看某一类。没选成就留在原来的列表，照样能用。"""
    root = sticker_hierarchy(bot)
    options = _view_options(root, bot.PKG)
    for _ in range(2):
        if options:
            break
        titles = [node for node in labeled(root, 'text1', bot.PKG) if node.get('text') == '互动消息']
        if len(titles) != 1:
            return False
        click(bot, titles[0], '打开互动消息的筛选')
        time.sleep(1)
        root = sticker_hierarchy(bot)
        options = _view_options(root, bot.PKG)
    if not options:
        print('  ⚠️ 没看到筛选菜单，先用全部消息', flush=True)
        return False
    node, chosen = options[view]
    if chosen:
        bot.back()
    else:
        click(bot, node, f'只看「{view}」')
    for _ in range(4):
        time.sleep(.8)
        root = sticker_hierarchy(bot)
        if is_interaction_page(root, bot.PKG) and not _view_options(root, bot.PKG):
            return True
    bot.back()                                 # 菜单还开着就收起来
    time.sleep(.8)
    return False


def interaction_row(bot, root, summary):
    """Find the one interaction row for a summary, even after its relative time text moved on."""
    rows = labeled(root, ('tk=', 'tlt'), bot.PKG)
    exact = [row for row in rows if row.get('content-desc', '').strip() == summary.strip()]
    said = bool(bot.parse_msg(summary)[1]) and not bot.media_only_comment(*bot.parse_msg(summary))
    if exact:                                  # 同一个人把同一句话连发几遍，回最上面（最新）那条就行；表情图内容可能不同，仍要唯一
        return exact[0] if len(exact) == 1 or said else None
    wanted = bot.parse_msg(summary)
    same = [row for row in rows if row.get('content-desc', '').strip()
            and bot.parse_msg(row.get('content-desc', '')) == wanted]
    return same[0] if len(same) == 1 or same and said else None


def can_leap(ages, wanted):
    """一屏跨多久看得出来：离目标还有好多屏才连着翻。列表里没有点赞后一屏就十几分钟，按固定时间跳会跳过头。"""
    if not ages:
        return False
    newest, oldest = min(age[0] for age in ages), max(age[1] for age in ages)
    return wanted - oldest > max(900, 7 * (oldest - newest))


def steady_row(bot, summary, tries=6):
    """等列表停稳，确认这条评论还在屏幕上；滑过头了就往回找一点。"""
    last, lost = None, 0
    for _ in range(tries):
        root = sticker_hierarchy(bot)
        if not is_interaction_page(root, bot.PKG):
            return False
        row = interaction_row(bot, root, summary)
        box = bounds(row) if row is not None else None
        if box and box == last:
            return True
        if box is None:
            lost += 1
            if lost > 1:
                bot.sh('input', 'swipe', '540', '950', '540', '1470', '450')
        last = box
        time.sleep(.5)
    return False


def interaction_reply_button(bot, row):
    if row is None:
        return None
    buttons = {}
    for node in row.iter('node'):
        box = bounds(node)
        if (node.get('package') == bot.PKG and node.get('enabled') != 'false'
                and (node.get('text') or node.get('content-desc')) == '回复评论'
                and len(box) == 4 and box[2] > box[0] and box[3] > box[1]):
            buttons.setdefault(box, node)
    return next(iter(buttons.values())) if len(buttons) == 1 else None


VIDEO_CLIP_SECONDS = 25
VIDEO_CLIP_SIZE = '540x1170'
VIDEO_CLIP_BITRATE = 1_500_000
VIDEO_CLIP_MAX_BYTES = 12_000_000


@dataclass
class VideoClip:
    data: bytes
    seconds: int
    caption: str
    author: str
    frame: bytes = b''      # 录像前的一张原画质截图，小字（题目）靠它看清
    thread: bytes = b''     # 自家动画视频读不到结构时，评论串上方那块画面的截图
    has_audio: bool = False


def shows_comment(root, who, body):
    """The opened thread must visibly contain the same author and comment text."""
    name = compact(re.sub(r'\s*\[[^\]]{0,7}关注[^\]]{0,5}\]\s*$', '', who))
    want = compact(re.sub(r'(?:…|\.{3})\s*$', '', body))[:16]
    if not name or not want:
        return False
    texts = [compact(node.get('text') or '') for node in root.iter('node')]
    return name in texts and any(
        text == want or text.startswith(want) or (len(text) >= 6 and want.startswith(text))
        for text in texts if text)


def video_caption(root, package):
    for node in labeled(root, 'desc', package):
        text = (node.get('text') or node.get('content-desc') or '').strip()
        text = re.sub(r'\s*(?:\.{3}|…)?\s*展开\s*$', '…', text)
        if text:
            return text[:200]
    return ''


def in_video_detail(bot):
    resumed = bot.sh('dumpsys activity activities | grep -E "mResumedActivity|topResumedActivity"')
    return 'DetailActivity' in resumed


def return_to_interactions(bot, tries=4):
    """Leave the opened video thread. dumpsys is instant, while dumping a playing video waits for idle."""
    for _ in range(tries):
        if in_video_detail(bot):
            bot.back()
            time.sleep(1.2)
            continue
        try:
            if is_interaction_page(sticker_hierarchy(bot), bot.PKG):
                return True
        except RuntimeError:
            pass
        bot.back()
        time.sleep(1.2)
    try:
        return is_interaction_page(hierarchy(bot), bot.PKG)
    except RuntimeError:
        return False


def _without_follow_tag(name):
    return re.sub(r'\s*\[[^\]]{0,7}关注[^\]]{0,5}\]\s*$', '', name)


def _without_ellipsis(text):
    return re.sub(r'\s*(?:\.{2,}|…+)\s*$', '', text or '')


def comment_text_in_thread(root, who, body):
    """In an opened comment thread, the text right under the author's name that extends the preview."""
    name = compact(_without_follow_tag(who))
    want = compact(_without_ellipsis(body))
    if not name or not want:
        return None
    nodes = [node for node in root.iter('node') if (node.get('text') or '').strip()]
    best = None
    for index, node in enumerate(nodes):
        if compact(node.get('text')) != name:
            continue
        for candidate in nodes[index + 1:index + 5]:   # 作者名后面可能先跟「互相关注」「作者」这类标签
            if compact(candidate.get('text')).startswith(want):
                if best is None or len(candidate.get('text')) > len(best.get('text')):
                    best = candidate
                break
    return best


def thread_hierarchy(bot, tries=2):
    """Read a comment thread quickly; a thread over an always-animating video never goes idle.

    Do not tap the video to pause it here: a tap above the panel closes the comment thread.
    """
    for _ in range(tries):
        bot.sh('rm', '-f', '/sdcard/ui.xml')
        if 'dumped to' in bot.sh('uiautomator', 'dump', '/sdcard/ui.xml'):
            raw = bot.adb('exec-out', 'cat', '/sdcard/ui.xml')
            if match := re.search(r'<\?xml.*</hierarchy>', raw, re.S):
                try:
                    return ET.fromstring(match[0])
                except ET.ParseError:
                    pass
        time.sleep(.6)
    raise RuntimeError('The comment thread hierarchy is unavailable.')


def extends_preview(text, body):
    """True when text is the same comment as the truncated preview, only longer."""
    def plain(value):
        return compact(re.sub(r'\[[^\]]{1,8}\]', '', _without_ellipsis(value)))
    want, got = plain(body), plain(text)
    return bool(want) and len(got) > len(want) and got.startswith(want)


def screen_png(bot):
    device_path = f'/sdcard/douyin-thread-{os.getpid()}.png'
    handle, local_path = tempfile.mkstemp(prefix='douyin-thread-', suffix='.png')
    os.close(handle)
    try:
        bot.sh('screencap', '-p', device_path)
        bot.adb('pull', device_path, local_path, timeout=30)
        data = Path(local_path).read_bytes()
        return data if data.startswith(bytes.fromhex('89504e47')) else None
    finally:
        bot.sh('rm', '-f', device_path)
        Path(local_path).unlink(missing_ok=True)


def comment_thread_link(bot, summary):
    root = sticker_hierarchy(bot)
    if not is_interaction_page(root, bot.PKG):
        return None
    row = interaction_row(bot, root, summary)
    links = labeled(row, 'tk0', bot.PKG) if row is not None else []
    return links[0] if len(links) == 1 else None


def read_comment_conversation(bot, summary, *, read_visual=None):
    """Open the original comment and extract the verified conversation around it."""
    from douyin_thread_context import extract

    link = comment_thread_link(bot, summary)
    if link is None:
        return ()
    who, body = bot.parse_msg(summary)
    try:
        click(bot, link, '打开原评论读同一段对话')
        time.sleep(2.3)
        root = sticker_hierarchy(bot)
        result = extract(root, bot, who, body)
        if result.nested and len(result.turns) < 2 and result.anchor_top - result.viewport[1] < 210:
            left, top, right, bottom = result.viewport
            x = (left + right) // 2
            first = top + min(280, (bottom - top) // 3)
            last = min(first + 340, bottom - 55)
            if last > first:
                bot.sh('input', 'swipe', str(x), str(first), str(x), str(last), '450')
                time.sleep(.85)
                moved=sticker_hierarchy(bot)
                earlier = extract(moved, bot, who, body)
                root=moved
                if len(earlier.turns) > len(result.turns):
                    result = earlier
        if read_visual is not None:
            read_visual(root,result.turns)
        return result.turns
    finally:
        if not return_to_interactions(bot):
            print('  ⚠️ 核对完对话没回到互动消息页。', flush=True)


def read_full_comment(bot, summary, read_image=None, *, read_context=None):
    """Open the thread behind a truncated interaction row and return the complete comment text."""
    who, body = bot.parse_msg(summary)
    link = comment_thread_link(bot, summary)
    if link is None:
        print('  ⚠️ 互动消息里没唯一定位到这条评论，没法读完整评论。', flush=True)
        return None
    try:
        click(bot, link, '打开原评论读完整内容')
        time.sleep(3.5)
        try:
            root = sticker_hierarchy(bot)
            node = comment_text_in_thread(root, who, body)
            if node is None:
                bot.sh('input', 'swipe', '600', '1990', '600', '1400', '450')
                time.sleep(1.2)
                root = sticker_hierarchy(bot)
                node = comment_text_in_thread(root, who, body)
            if read_context is not None:
                read_context(root)
            if node is not None:
                text = node.get('text').strip()
                if text.endswith('展开'):
                    click(bot, node, '展开整条评论')
                    time.sleep(1.2)
                    root = sticker_hierarchy(bot)
                    if read_context is not None:
                        read_context(root)
                    node = comment_text_in_thread(root, who, body) or node
                    text = node.get('text').strip()
                if not re.search(r'(?:展开|\.{2,}|…)\s*$', text) and extends_preview(text, body):
                    return text
        except (RuntimeError, OSError, SystemExit):
            pass
        if read_image is not None:
            print('  ℹ️ 评论串没读到全文，改用截图读完整评论。', flush=True)
            image = screen_png(bot)
            text = read_image(image, who, body) if image else None
            if text and not re.search(r'(?:\.{2,}|…)\s*$', text) and extends_preview(text, body):
                return text
        return None
    finally:
        if not return_to_interactions(bot):
            print('  ⚠️ 读完评论没回到互动消息页。', flush=True)


THREAD_TIME = re.compile(r'^\s*(?:(刚刚)|(\d{1,2})\s*(秒|分钟|小时)前)')


def thread_time_range(text):
    """评论串里「12分钟前 · 广东」这种时间 → (最小, 最大) 秒；认不出返回 None。"""
    match = THREAD_TIME.match(text or '')
    if not match:
        return None
    if match[1]:
        return 0, 60
    unit = {'秒': 1, '分钟': 60, '小时': 3600}[match[3]]
    return int(match[2]) * unit, (int(match[2]) + 1) * unit


def _plain_comment(text):
    return compact(re.sub(r'\[[^\]]{1,8}\]', '', _without_ellipsis(text)))


def comment_age_in_thread(bot, summary):
    """Open the thread behind an interaction row and read the comment's own relative time.

    The interaction list's time is not the comment's: Douyin refreshes it when the thread or the
    author gets new activity. 2026-11-28 a comment posted 17:48 showed a fresh time at 17:55 and was
    answered twice. The thread shows the real time. Returns (min_age, max_age) seconds, or None.
    """
    who, body = bot.parse_msg(summary)
    name, want = compact(_without_follow_tag(who)), _plain_comment(body)[:12]
    media = bot.media_only_comment(who, body)
    root = hierarchy(bot)
    if not name or (not want and not media) or not is_interaction_page(root, bot.PKG):
        return None
    row = interaction_row(bot, root, summary)
    links = labeled(row, 'tk0', bot.PKG) if row is not None else []
    if len(links) != 1:
        return None
    try:
        click(bot, links[0], '打开原评论核对发布时间')
        time.sleep(3.5)
        try:
            root = sticker_hierarchy(bot) if media else thread_hierarchy(bot, tries=1)
        except RuntimeError:
            return None                 # 自家动画 MV 上读不到结构：当成没法证明
        if media:
            located = sticker_thread_controls(root, bot.PKG, who)
            return located[0] if located else None
        nodes = [node for node in root.iter('node') if (node.get('text') or '').strip()]
        for index, node in enumerate(nodes):
            if compact(node.get('text')) != name:
                continue
            following = nodes[index + 1:index + 8]
            if not any(_plain_comment(item.get('text')).startswith(want) for item in following[:4]):
                continue
            for item in following:
                if age := thread_time_range(item.get('text')):
                    return age
        return None
    finally:
        if not return_to_interactions(bot):
            print('  ⚠️ 核对完评论时间没回到互动消息页。', flush=True)


def sticker_hierarchy(bot):
    """Use the installed direct reader when the video under the comment panel is animating."""
    try:
        raw = bot.adb('exec-out', 'env',
                      'CLASSPATH=/data/local/tmp/kimi-ui-reader-v2.jar:/system/framework/uiautomator.jar',
                      'app_process', '/system/bin', 'KimiUiDump', timeout=9)
        if match := re.search(r'<\?xml.*</hierarchy>', raw, re.S):
            root = ET.fromstring(match[0])
            if root.find('node') is not None:
                return as_list(bot, root)
    except (RuntimeError, OSError, SystemExit, ET.ParseError):
        pass
    return as_list(bot, thread_hierarchy(bot, tries=1))


def as_list(bot, root):
    """正在视频的评论管理页里回评论时，把那一页看成互动消息列表。"""
    import douyin_video_page as video_page
    return video_page.translate(root, bot) if video_page.ACTIVE[0] else root


_STICKER_LABEL = re.compile(r'^(?:(?:点击)?查看(?:大图|图片)|(?:\[|【)?(?:表情包|表情图片|图片表情|动画表情|自定义表情|表情|图片|动图|贴纸)(?:\]|】)?)(?:$|[，,：:\s])')


def sticker_author_scopes(root, package, who):
    name = compact(_without_follow_tag(who))
    if not name:
        return
    authors = [node for node in root.iter('node') if node.get('package') == package
               and compact(_without_follow_tag(node.get('text') or node.get('content-desc') or '')) == name
               and len(bounds(node)) == 4]
    if len(authors) != 1:
        return
    author = authors[0]
    parents = {child: parent for parent in root.iter('node') for child in parent}
    scope = author
    for _ in range(5):
        scope = parents.get(scope)
        if scope is None:
            return
        scope_box = bounds(scope)
        if len(scope_box) != 4 or scope_box[3] - scope_box[1] > 650:
            return
        yield bounds(author), scope, scope_box


def comment_sticker_node(root, package, who):
    for (left, top, _, bottom), scope, _ in sticker_author_scopes(root, package, who):
        labeled_images, images = {}, {}
        for node in scope.iter('node'):
            box = bounds(node)
            if node.get('package') != package or len(box) != 4:
                continue
            x, y, right, floor = box
            if x < left - 24 or y < top + 10 or y > bottom + 130 or min(right - x, floor - y) < 52:
                continue
            if _STICKER_LABEL.match(node.get('content-desc') or node.get('text') or ''):
                labeled_images.setdefault(box, node)
            elif (node.get('class') or '').endswith('ImageView'):
                images.setdefault(box, node)
        candidates = labeled_images or images
        if candidates:
            return next(iter(candidates.values())) if len(candidates) == 1 else None
    return None


def sticker_row_box(root, package, who):
    """Narrow fallback for stickers rendered inline without a separate image node."""
    for (left, _, _, bottom), scope, row in sticker_author_scopes(root, package, who):
        if row[3] - row[1] > 420:
            break
        times = {box for node in scope.iter('node') if node.get('package') == package
                 and THREAD_TIME.match(node.get('text') or '') and len(box := bounds(node)) == 4
                 and abs(box[0] - left) <= 100 and bottom + 52 <= box[1] <= bottom + 380}
        if len(times) != 1:
            continue
        _, floor, _, _ = next(iter(times))
        height = floor - bottom
        right = min(row[2] - 84, left + min(520, height * 3))
        if right - left >= 52:
            return left, bottom, right, floor
    return None


def sticker_thread_controls(root, package, who):
    media = comment_sticker_node(root, package, who)
    if media is None:
        return None
    left, _, _, media_bottom = bounds(media)
    for _, scope, _ in sticker_author_scopes(root, package, who):
        if not any(node is media for node in scope.iter('node')):
            continue
        times, buttons = {}, {}
        for node in scope.iter('node'):
            box = bounds(node)
            if (node.get('package') != package or len(box) != 4
                    or not media_bottom <= box[1] <= media_bottom + 100):
                continue
            label = node.get('text') or node.get('content-desc') or ''
            if abs(box[0] - left) <= 100 and (age := thread_time_range(label)):
                times[box] = age
            if label == '回复' and node.get('enabled') != 'false' and box[2] > box[0]:
                buttons[box] = node
        if len(times) == 1:
            stamp, age = next(iter(times.items()))
            replies = [node for box, node in buttons.items() if box[0] >= stamp[2] and abs(box[1] - stamp[1]) <= 20]
            return age, replies[0] if len(replies) == 1 else None
    return None


def enlarged_sticker(png, box):
    from PIL import Image

    if not png or len(box) != 4:
        return None
    with Image.open(io.BytesIO(png)) as source:
        x, y, right, bottom = box
        left, top = max(x, 0), max(y, 0)
        right_edge, bottom_edge = min(right, source.width), min(bottom, source.height)
        width, height = right_edge - left, bottom_edge - top
        if (min(width, height) < 48 or width * height < 0.85 * (right - x) * (bottom - y)):
            return None
        image = source.crop((left, top, right_edge, bottom_edge)).convert('RGB')
        scale = 768 / max(image.size)
        image = image.resize(tuple(max(1, round(length * scale)) for length in image.size), getattr(Image, "Resampling", Image).LANCZOS)
        stream = io.BytesIO()
        image.save(stream, format='PNG', optimize=True)
        return stream.getvalue()


def sticker_crop(bot, box):
    """Capture a binary screenshot directly, with the handset-file route as a fallback."""
    command = [bot.ADB, *(['-s', bot.SERIAL] if bot.SERIAL else []), 'exec-out', 'screencap', '-p']
    try:
        frame = subprocess.run(command, capture_output=True, timeout=12, check=True).stdout
        if frame.startswith(bytes.fromhex('89504e470d0a1a0a')):
            if crop := enlarged_sticker(frame, box):
                return crop
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return enlarged_sticker(screen_png(bot), box)


def sticker_preview_box(root, package, thumbnail):
    labels = {'关闭图片', '退出图片预览', '图片预览', '大图预览', '关闭大图'}
    nodes = [node for node in root.iter('node') if node.get('package') == package]
    overlay = any(re.search(r'关闭(?:大图|图片|预览)|(?:退出|关闭)图片预览|大图预览|图片预览|双击(?:图片)?放大|(?:保存|下载)图片',node.get('content-desc') or node.get('text') or '') for node in nodes)
    if not overlay or labeled(root,'rj3',package):
        return None
    largest = max(thumbnail[2] - thumbnail[0], thumbnail[3] - thumbnail[1])
    pictures = {box for node in nodes if (node.get('class') or '').endswith('ImageView')
                and len(box := bounds(node)) == 4 and min(box[2] - box[0], box[3] - box[1]) >= largest * 1.5}
    return next(iter(pictures)) if len(pictures) == 1 else None


def capture_comment_thread(bot, summary, *, read_context=None):
    """Open the selected comment and return an enlarged image of its sticker only."""
    link = comment_thread_link(bot, summary)
    if link is None:
        print('  ⚠️ 互动消息里没唯一定位到这条表情评论。', flush=True)
        return None
    who, _ = bot.parse_msg(summary)
    try:
        click(bot, link, '打开原评论看表情包')
        time.sleep(2.1)
        crop = None
        for delay in (0, 1.0, 1.5):
            media, box = None, None
            if delay:
                time.sleep(delay)
            try:
                thread = sticker_hierarchy(bot)
                from douyin_vision import find_media
                media, box = find_media(thread, bot, who,bot.parse_msg(summary)[1])
                crop = sticker_crop(bot, box) if box else None
                if crop:
                    from PIL import Image,ImageStat
                    with Image.open(io.BytesIO(crop)) as img:
                        if max(ImageStat.Stat(img.resize((30,30))).stddev)<7:
                            crop=None
                if crop:
                    from douyin_vision import library_match
                    if library_match(crop):
                        if read_context is not None:
                            read_context(thread,media_box=box)
                        return crop
            except (RuntimeError, OSError, SystemExit, ValueError):
                continue
            if crop:
                if read_context is not None:
                    read_context(thread, media_box=box)
                break
        else:
            if not box:
                print('  ⚠️ 未定位到这条评论里的表情图。', flush=True)
                return None
        if media is not None and media.get('clickable') == 'true':
            try:
                click(bot, media, '查看该表情大图')
                time.sleep(1.2)
                preview=sticker_preview_box(sticker_hierarchy(bot),bot.PKG,box)
                if not preview:
                    time.sleep(.55)
                    preview=sticker_preview_box(sticker_hierarchy(bot),bot.PKG,box)
                if preview:
                    large = sticker_crop(bot, preview)
                    if large:
                        print('  已读取表情包的大图预览。', flush=True)
                        return large
            except (RuntimeError, OSError, SystemExit, ValueError):
                pass
        if crop:
            print('  已裁切并放大目标表情图。', flush=True)
        else:
            print('  ⚠️ 找到表情位置，但截图没有得到可用的裁图。', flush=True)
        return crop
    finally:
        if not return_to_interactions(bot):
            print('  ⚠️ 看完表情包没回到互动消息页。', flush=True)


def record_video_with_audio(bot, output, seconds):
    """Record the handset screen and internal playback audio, without using a microphone."""
    recorder = Path(__file__).with_name('.video-recorder') / 'scrcpy'
    if not recorder.is_file():
        return None
    command = [str(recorder), '--no-window', '--no-playback', '--no-control', '--require-audio',
               '--audio-source=output', '--audio-codec=aac', '--audio-bit-rate=64000',
               '--max-size=1170', f'--video-bit-rate={VIDEO_CLIP_BITRATE}',
               f'--time-limit={seconds}', f'--record={output}']
    if bot.SERIAL:
        command.append(f'--serial={bot.SERIAL}')
    try:
        subprocess.run(command, env={**os.environ, 'ADB': bot.ADB}, check=True,
                       capture_output=True, timeout=seconds + 18)
        if not 0 < Path(output).stat().st_size <= VIDEO_CLIP_MAX_BYTES:
            return None
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration:stream=codec_type',
             '-of', 'json', output], check=True, capture_output=True, timeout=5)
        metadata = json.loads(probe.stdout)
        tracks = {stream['codec_type'] for stream in metadata['streams']}
        duration = float(metadata['format']['duration'])
        if {'video', 'audio'} <= tracks and duration >= 3:
            return min(seconds, round(duration))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
        print(f'  无法录制视频原声（{type(error).__name__}），改用画面和字幕。', flush=True)
    return None


def capture_comment_video(bot, summary, seconds=VIDEO_CLIP_SECONDS, record=True):
    """Open the video attached to the interaction, record a clip and return to the notices.

    record=False only reads the caption and one screenshot (used to tell which video it is).
    Returns None whenever the thread or the video cannot be matched to this comment.
    """
    who, body = bot.parse_msg(summary)
    root = hierarchy(bot)
    if not is_interaction_page(root, bot.PKG):
        return None
    row = interaction_row(bot, root, summary)
    links = labeled(row, 'tk0', bot.PKG) if row is not None else []
    if len(links) != 1:
        print('  ⚠️ 互动消息里没唯一定位到这条评论，不读视频。', flush=True)
        return None
    device_path = f'/sdcard/douyin-clip-{os.getpid()}.mp4'
    handle, local_path = tempfile.mkstemp(prefix='douyin-clip-', suffix='.mp4')
    os.close(handle)
    try:
        click(bot, links[0], '打开原评论所在的视频')
        time.sleep(3.5)
        try:
            root = thread_hierarchy(bot)
        except RuntimeError:
            if record and not in_video_detail(bot):
                return None
            # 自家动画视频一直在动，uiautomator 等不到 idle，文案也常被挡住：只截图，靠画面认是哪条
            if not record:
                print('  ℹ️ 评论串读不到界面结构，改用截图认视频。', flush=True)
                thread = screen_png(bot) or b''
                bot.back()
                time.sleep(1.8)
                frame = (screen_png(bot) or b'') if in_video_detail(bot) else b''
                return VideoClip(b'', 0, '', '', frame, thread) if thread or frame else None
            # 点击的是已核对通知上的唯一链接。动画让评论串持续变化，只能通过视频详情页确认导航。
            bot.back()
        else:
            if not shows_comment(root, who, body):
                print('  ⚠️ 打开的评论串里没核对到原评论，不读视频。', flush=True)
                return None
            closers = [node for node in labeled(root, 'back_btn', bot.PKG)
                       if node.get('clickable') == 'true']
            if len(closers) == 1:
                click(bot, closers[0], '收起评论区')
            else:
                bot.back()
        time.sleep(1.5)
        try:
            root = thread_hierarchy(bot, tries=1) if record else hierarchy(bot)
        except RuntimeError:
            if not record or not in_video_detail(bot):
                return None
            caption = author = ''
        else:
            players = labeled(root, 'qa8', bot.PKG)
            if len(players) != 1:
                print('  ⚠️ 收起评论区后没找到视频画面，不读视频。', flush=True)
                return None
            if '播放' in players[0].get('content-desc', ''):
                click(bot, players[0], '继续播放视频')
                time.sleep(.8)
            caption = video_caption(root, bot.PKG)
            authors = [node.get('text', '').strip() for node in labeled(root, 'title', bot.PKG)]
            author = authors[0].lstrip('@') if len(authors) == 1 else ''
        try:
            frame = screen_png(bot) or b''
        except (RuntimeError, SystemExit, OSError) as error:
            print(f'  ⚠️ 截原画质画面失败（{type(error).__name__}），只用录像。', flush=True)
            frame = b''
        if not record:
            if not caption and not frame:
                print('  ⚠️ 原视频的文案和画面都没读到。', flush=True)
                return None
            print(f'  🎞️ 读到原视频文案：{caption or "（空）"}', flush=True)
            return VideoClip(b'', 0, caption, author, frame)
        recorded = record_video_with_audio(bot, local_path, seconds)
        has_audio = recorded is not None
        if not has_audio:
            Path(local_path).write_bytes(b'')
            started = time.monotonic()
            bot.adb('shell', 'screenrecord', '--time-limit', str(seconds), '--size', VIDEO_CLIP_SIZE,
                    '--bit-rate', str(VIDEO_CLIP_BITRATE), device_path, timeout=seconds + 25)
            recorded = min(seconds, round(time.monotonic() - started))
            bot.adb('pull', device_path, local_path, timeout=60)
        data = Path(local_path).read_bytes()
        if not data or len(data) > VIDEO_CLIP_MAX_BYTES or recorded < 3:
            print(f'  ⚠️ 视频片段不可用（{len(data)} 字节，{recorded} 秒）。', flush=True)
            return None
        audio_status = '有原声' if has_audio else '无声'
        print(f'  🎞️ 录到原视频约 {recorded} 秒（{len(data) // 1024} KB，{audio_status}）。', flush=True)
        return VideoClip(data, recorded, caption, author, frame, has_audio=has_audio)
    finally:
        bot.sh('rm', '-f', device_path)
        Path(local_path).unlink(missing_ok=True)
        if not return_to_interactions(bot):
            print('  ⚠️ 读完视频没回到互动消息页。', flush=True)


def stranger_page(root, package):
    return any(node.get('text') == '陌生人消息' for node in labeled(root, ('vvu', 'vvt'), package))


def inbox_view(root, package):
    return bool(labeled(root, 'zei', package)) or (
        bool(labeled(root, 'ze-', package)) and
        any(node.get('text') == '消息' for node in labeled(root, 'tv_title', package)))


FOLLOW_UP_SWEEPS = 2


def queue_missed(bot, state, path):
    """往回看几小时，把从没回过的评论记进待回队列。记下来就不会被新评论挤没了。"""
    now, added = now_ms(), []
    # 找到的都记在队列里了，之后每次只用看上次以来的
    minutes = CATCH_UP_MINUTES
    if state.get('caught_up'):
        minutes = min(minutes, max(60, int((time.time() - state['caught_up']) / 60) + 15))   # 只看评论后翻一小时很快
    if bot.PEAK[0]:                            # 高峰期只看上次以来新来的
        minutes = min(60, max(30, int((time.time() - state.get('caught_up', 0)) / 60) + 10))
    started = time.time()
    missed = bot.unanswered_comments(minutes)
    new_video.settle()
    for who, body, seen, row in missed:
        cover = new_video.ROW_COVER.get(bot.msg_key(row))
        actor, preview = actor_key(who), preview_key(body)
        if not actor or not preview:
            continue
        if queued := matches(pending_comments(state), who, body):
            for key in queued:
                state['pending'][key]['row'] = row
                if cover:
                    state['pending'][key]['cover'] = cover
            continue
        key = digest(f"review-retry:{actor}:{json.dumps(preview, sort_keys=True)}")
        state['pending'][key] = {'kind': 'comment', 'actor': actor, 'preview': preview, 'posted': now,
                                 'source': 'review-retry', 'attempts': 0, 'due': now, 'seen': seen, 'row': row}
        if cover:
            state['pending'][key]['cover'] = cover
        added.append(who)
    state['caught_up'] = started
    save_state(state, path)
    print(f'🧺 往回看 {minutes} 分钟，找到 {len(added)} 条没回的：{"、".join(added[:12])}', flush=True)
    if missed and (number := new_video.newest()):
        known = [new_video.ROW_COVER.get(bot.msg_key(row)) for *_, row in missed]
        print(f'  其中 {sum(map(bool, known))}/{len(known)} 条看清了封面，新视频下的 {known.count(number)} 条。', flush=True)


_TINY = re.compile(r'[a-z0-9]{1,3}|.', re.IGNORECASE)
_WORDS = re.compile(r'[a-z]{2,}', re.IGNORECASE)


def worth(bot, row):
    """高峰期先回谁（主人 2026-12-14：优先回优质评论，不是表情）。

    4 主人；3 有话说的：聊天、提问、点画、点了要听什么；2 只喊名字、只说发语音、一两个词；
    1 只有表情或图、听不见的语音条、喊朋友、乱码。看不到原文的算 2。
    """
    import douyin_voice as voice
    from douyin_comment_drawing import comment_identity, drawing_request
    from douyin_personas import mentions_us
    if not row:
        return 2
    if comment_identity(row)[1]:
        return 4
    who, body = bot.parse_msg(row)
    if (not body or bot.media_only_comment(who, body) or body.startswith('[语音]') or bot._GONE.fullmatch(body)
            or bot.tags_a_friend(body)):
        return 1
    if drawing_request(body):
        return 3
    words = voice.compact(body)
    if not words and re.match(r'@[^\s@]{4,}', body) and re.search(r'[我你吗呢呀吧]', body):
        words = voice.compact(body.lstrip('@'))          # 「@啥时候轮到我呀」是把话打在 @ 后面了
    said = re.sub(r'[^\w]|_', '', words)
    said = re.sub(r'gemini|[哈阿奶]?[基吉][米咪]氖?', '', said, flags=re.IGNORECASE)
    if not said:
        return 2 if mentions_us(body) else 1
    if voice.bare(said):
        return 2
    if _TINY.fullmatch(said):
        return 1
    chinese = len(re.findall(r'[\u4e00-\u9fff]', said))
    asks = bool(re.search(r'[?？吗呢]|什么|怎么|为啥|干嘛', body))
    if len(set(said)) >= 3 and (chinese >= 5 or asks and chinese >= 3 or len(_WORDS.findall(body)) >= 4):
        return 3
    return 2


def reach(bot, row=None):
    """互动消息列表现在能翻到多久以前（秒）。2026-12-14 高峰时「收到的评论」翻 30 分钟就「暂时没有更多了」。"""
    seen_at, depth = bot.LIST_END.get(view_of(row), (0, 0))
    return max(300, depth - 60) if time.time() - seen_at < 3600 else 30 * 86400


def rank(keys, grade, size, new=frozenset()):
    """从新到老的 keys 里挑 size 个：有话说的优先，留几个位置给点名要语音的，表情之类最后补空。

    new 是挂在新视频下的：除了表情之类，都排在老视频前面（主人 2026-12-14）。
    """
    if new:
        first = [key for key in keys if grade[key] == 4 or key in new and grade[key] > 1]
        chosen = rank(first, grade, size)
        rest = [key for key in keys if key not in first]
        rest.sort(key=lambda key: key not in new)
        return chosen + rank(rest, grade, size - len(chosen)) if len(chosen) < size else chosen
    talk = [key for key in keys if grade[key] >= 3]
    talk.sort(key=lambda key: grade[key], reverse=True)          # 主人在最前
    named = [key for key in keys if grade[key] == 2]
    share = min(len(named), max(size // PEAK_SHARE, size - len(talk)))
    chosen = talk[:size - share] + named[:share]
    return chosen + [key for key in keys if grade[key] == 1][:size - len(chosen)]


def ease_peak(bot, state, path=STATE_PATH):
    """排队太多时只留有话说的和新来的；返回现在是不是高峰。主人的评论不放。"""
    comments = pending_comments(state)
    peak = len(comments) > (PEAK_CLEAR if bot.PEAK[0] else PEAK_BACKLOG)
    if peak != bot.PEAK[0]:
        print('🌊 评论高峰：先回有话说的，表情和老的往后放。' if peak else '🌤️ 高峰过了，照常慢慢回。', flush=True)
    bot.PEAK[0] = peak
    gone = [key for key, item in comments.items()
            if time.time() - (item.get('seen') or item['posted'] / 1000) > reach(bot, item.get('row'))]
    if gone:                                   # 列表翻到底也没有了，留着只会白写草稿、白翻一趟
        for key in gone:
            state['pending'].pop(key, None)
            comments.pop(key, None)
        save_state(state, path)
        print(f'🌊 {len(gone)} 条太老，列表里已经翻不到了，不再找。', flush=True)
    if not peak:
        return False

    def asked(item):
        return item.get('seen') or item['posted'] / 1000
    grade = {key: worth(bot, item.get('row')) for key, item in comments.items()}
    oldest = time.time() - PEAK_MAX_AGE
    fresh = [key for key in sorted(comments, key=lambda key: asked(comments[key]), reverse=True)
             if asked(comments[key]) >= oldest]
    new = new_video.on_new(bot, comments)
    keep = set(rank(fresh, grade, PEAK_KEEP, new))
    let_go = [key for key in comments if key not in keep and grade[key] < 4]
    if let_go:
        for key in let_go:
            state['pending'].pop(key, None)
        state['caught_up'] = time.time()       # 放掉的不再翻回来找
        save_state(state, path)
        kept = [grade[key] for key in comments if key not in let_go]
        print(f'🌊 放掉 {len(let_go)} 条排不上的，留下 {len(kept)} 条：有话说的 {sum(g >= 3 for g in kept)}，'
              f'点名要语音的 {kept.count(2)}，表情之类 {kept.count(1)}。新视频下的 {len(new & keep)}。', flush=True)
    return True


def pick_ready(state, now, peak=False, bot=None):
    """这一批处理哪些。评论排队时，一批回最新的，一批回等得最久的，轮流来，免得旧的一直被挤掉。

    高峰期按 worth 挑，同一档先回新的。只剩表情之类时一次只回几条，并早点去列表里找新的。
    """
    def asked(item):
        return item[1].get('seen', item[1]['posted'] / 1000)
    ready = {}
    for kind, limit in BATCH_LIMITS.items():
        due = sorted(((key, event) for key, event in state['pending'].items()
                      if event['kind'] == kind and event['due'] <= now), key=asked, reverse=True)
        if kind == 'comment' and peak:
            grade = {key: worth(bot, event.get('row')) for key, event in due}
            better = sum(value > 1 for value in grade.values())
            limit = min(PEAK_BATCH, better) or 3
            events = dict(due)
            due = [(key, events[key]) for key in rank([key for key, _ in due], grade, limit, new_video.on_new(bot, events))]
            if not better and time.time() - state.get('caught_up', 0) > 600:
                _next_catch_up[0] = 0.0
        elif kind == 'comment' and len(due) > limit:
            new = new_video.on_new(bot, dict(due)) if bot else frozenset()
            first = [pair for pair in due if pair[0] in new][:limit]       # 新视频下的先回，老的填剩下的位置
            rest, room = [pair for pair in due if pair[0] not in new], limit - len(first)
            due = first + (rest[-room:] if _oldest_turn[0] else rest[:room]) if room else first
            _oldest_turn[0] = not _oldest_turn[0]
        ready.update(due[:limit])
    return ready


def upcoming_rows(bot, state, comments):
    """这批评论从新到老的顺序；给出某条之后还没回的那些行。"""
    rows = {key: item['row'] for key, item in comments.items() if item.get('row')}
    for msg in list(bot.ROW_TEXTS.values()):
        for key in matches(comments, *bot.parse_msg(msg)):
            rows[key] = msg
    order = sorted(comments, key=lambda key: comments[key].get('seen') or comments[key]['posted'] / 1000, reverse=True)

    def after(who=None, body=None):
        if who is None:
            return [rows[key] for key in order if key in rows and key in state['pending']]
        current = matches(comments, who, body)
        place = next((i for i, key in enumerate(order) if key in current), None)
        if place is None:
            return []
        return [rows[key] for key in order[place + 1:]
                if key in rows and key in state['pending'] and key not in current]
    return after


def deep_scan(comments):
    """哪些待回评论值得往深处翻：连着 4 次没找到的，之后每 4 次才深翻一回，别耽误后面的人。"""
    worth = [item for item in comments.values() if item.get('attempts', 0) < 4 or item['attempts'] % 4 == 0]
    return worth or [{'posted': now_ms() - COMMENT_REVIEW_MINUTES * 60_000}]


def follow_up_new_comments(bot, state, path):
    """回完评论后再下拉刷新互动消息：回复期间新进来的评论接着回，刷不出新的才收工。"""
    hooks = comment_retry_hooks(state, path)
    for _ in range(FOLLOW_UP_SWEEPS):
        print('🔄 回完了，下拉刷新看看有没有新评论。', flush=True)
        if not bot._auto_round(max_per_round=3, recent_notice_minutes=RECENT_COMMENT_MINUTES,
                               **hooks):
            break


FRESH_PUSHES = 1           # 回完一轮视频下面的，再回一条刚推送来的（接着聊的）。推送没法打分，别占太多名额


def fresh_pushes(state, now):
    """最近一刻钟推送来的评论，最新的几条。"""
    due = [(key, item) for key, item in pending_comments(state).items()
           if item.get('source') != 'review-retry' and item['due'] <= now and now - item['posted'] < 900_000]
    return dict(sorted(due, key=lambda pair: pair[1]['posted'], reverse=True)[:FRESH_PUSHES])


def page_batch(bot, state, path):
    """点进视频的评论管理页回一轮（主人 2026-12-14）。返回回了几条；手机忙返回 None。"""
    import douyin_video_page as video_page
    if not bot.acquire_phone_lock(wait=0, verbose=False):
        return None
    try:
        bot.wake_screen()
        if bot._keyguard_showing():
            return None
        bot.ensure_douyin()
        return video_page.reply_round(bot, comment_retry_hooks(state, path))
    except video_page.Limited:
        return 0
    finally:
        try:
            bot.restore_ime()
            bot.sh('input', 'keyevent', '3')
            bot.sh('input', 'keyevent', '223')
        finally:
            bot.release_phone_lock()


def process_batch(bot, state, ready, path, review_comments=False):
    if not bot.acquire_phone_lock(wait=0, verbose=False):
        return False
    used_phone = False
    replied = 0
    try:
        power = bot.sh('dumpsys', 'power') if not ready else ''
        if not ready and not any(f'mWakefulness={status}' in power for status in ('Asleep', 'Dozing')):
            return False
        used_phone = True
        bot.wake_screen()
        if bot._keyguard_showing():
            return False
        bot.ensure_douyin()
        comments = {key: item for key, item in ready.items() if item['kind'] == 'comment'}
        interactions = {key for key, item in ready.items() if item['kind'] == 'interaction'}
        if ready:
            print(f'📲 执行抖音回评：{len(comments)} 条。', flush=True)
        hooks = comment_retry_hooks(state, path)
        if comments:
            def posted(who, body):
                return max((0.0 if comments[key].get('source') == 'review-retry'
                            else comments[key]['posted'] / 1000
                            for key in matches(comments, who, body)), default=None)

            try:
                oldest = min(item.get('seen') or item['posted'] / 1000 - (3600 if item.get('source') == 'review-retry' else 0)
                             for item in deep_scan(comments))
                newest = max(item.get('seen') or item['posted'] / 1000 for item in comments.values())
                rows = [view_of(item.get('row')) for item in comments.values()]
                replied += bot._auto_round(max_per_round=len(comments), notice_posted=posted,
                                           views=VIEWS if None in rows else tuple(v for v in VIEWS if v in rows),
                                           oldest_seconds=time.time() - oldest,
                                           newest_seconds=time.time() - newest,
                                           upcoming=upcoming_rows(bot, state, comments), **hooks) or 0
            except (RuntimeError, SystemExit) as error:
                print(f'⚠️ 评论回评稍后重试（{type(error).__name__}: {error}）。', flush=True)
        if review_comments or interactions:
            try:
                if review_comments:
                    print('🔎 定期核对互动消息里的近期评论。', flush=True)
                else:
                    print('🔎 检查互动消息里的新评论。', flush=True)
                if review_comments and time.monotonic() >= _next_catch_up[0]:
                    queue_missed(bot, state, path)
                    _next_catch_up[0] = time.monotonic() + CATCH_UP_SECONDS
                backlog = sum(item['due'] <= now_ms() for item in pending_comments(state).values())
                if backlog > BATCH_LIMITS['comment']:
                    # 排队的人多：没回的都在队列里了，直接按队列连着回，不再从顶上一条条找
                    _next_catch_up[0] = min(_next_catch_up[0], time.monotonic() + 600)
                else:
                    replied += bot._auto_round(max_per_round=3 if review_comments else 1,
                                               recent_notice_minutes=COMMENT_REVIEW_MINUTES if review_comments
                                               else RECENT_COMMENT_MINUTES, **hooks) or 0
                if interactions:
                    finish(state, interactions, path)
            except (RuntimeError, SystemExit) as error:
                print(f'⚠️ 互动消息检查未完成（{type(error).__name__}: {error}）。', flush=True)
        waiting = any(item['due'] <= now_ms() and item.get('attempts', 0) < 4
                      for key, item in pending_comments(state).items() if key not in ready)
        import douyin_video_page as video_page
        if replied and not waiting and not video_page.ENABLED.is_file():            # 队列里还有人等着，就先回他们，不再追着刷新的
            try:
                follow_up_new_comments(bot, state, path)
            except (RuntimeError, SystemExit) as error:
                print(f'⚠️ 刷新后的新评论检查未完成（{type(error).__name__}）。', flush=True)
        return True
    finally:
        try:
            if used_phone:
                bot.restore_ime()
                bot.sh('rm', '-f', '/sdcard/ui.xml')
                bot.sh('input', 'keyevent', '3')  # Keep push delivery active.
                bot.sh('input', 'keyevent', '223')
                print('💤 处理结束，已发出熄屏指令。', flush=True)
        finally:
            bot.release_phone_lock()


def watch_notification_posts(bot, wake):
    command = [bot.ADB]
    if bot.SERIAL:
        command.extend(['-s', bot.SERIAL])
    command.extend(['logcat', '-b', 'events', '-v', 'raw', '-T', '1', '-s', 'notification_enqueue'])
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               text=True, encoding='utf-8', errors='replace')
    package_field = re.compile(r'(?:\[|,)\s*' + re.escape(bot.PKG) + r'\s*(?:,|\])')

    def read_events():
        with process.stdout as lines:
            for line in lines:
                if package_field.search(line):
                    wake.set()

    threading.Thread(target=read_events, daemon=True).start()
    return process


def collect_notification_snapshots(bot, requested, stopping, available, lock, buffered):
    """Read pushes without touching the phone UI or the persistent reply state."""
    previous = set()
    offline = False
    while not stopping.is_set():
        requested.clear()
        try:
            raw = bot.adb('shell', 'dumpsys', 'notification', '--noredact', '--package', bot.PKG, timeout=12)
            records = dict(parse_notifications(raw, bot.PKG))
            additions = records.keys() - previous
            previous = set(records)
            if additions:
                with lock:
                    buffered.update((key, records[key]) for key in additions)
                available.set()
            if offline:
                print('📱 已恢复抖音通知监听。', flush=True)
                offline = False
        except (OSError, RuntimeError):
            if not offline:
                print('📵 抖音通知暂不可读取，后台等待重连。', flush=True)
                offline = True
        if requested.wait(POLL_SECONDS):
            stopping.wait(.25)


def run(bot):
    bot.acquire_lock()
    previous_term = None
    previous_alarm = None
    wake = threading.Event()
    requested = threading.Event()
    stopping = threading.Event()
    snapshot_lock = threading.Lock()
    buffered = {}
    collector = None
    watcher = None
    next_watch_attempt = 0
    try:
        def stop(_signal, _frame):
            raise KeyboardInterrupt
        def batch_timeout(_signal, _frame):
            raise TimeoutError('The notification batch exceeded its time limit.')
        previous_term = signal.signal(signal.SIGTERM, stop)
        previous_alarm = signal.signal(signal.SIGALRM, batch_timeout)
        state = read_state(STATE_PATH, now_ms())
        if not STATE_PATH.exists():
            save_state(state, STATE_PATH)
        print('🕓 等待抖音评论推送，并定期核对近期评论。', flush=True)
        collector = threading.Thread(target=collect_notification_snapshots,
                                     args=(bot, requested, stopping, wake, snapshot_lock, buffered), daemon=True)
        collector.start()
        from douyin_comment_drawing import deliver, next_rendered_reply
        import douyin_video_page as video_page
        next_review = time.monotonic()
        next_drawing_check = 0
        next_page_round, page_busy, page_slips, told_resting, told_holding = 0.0, False, 0, False, False
        while True:
            try:
                if not bot.device_online():
                    raise RuntimeError('Android is offline.')
                if (watcher is None or watcher.poll() is not None) and time.monotonic() >= next_watch_attempt:
                    next_watch_attempt = time.monotonic() + 30
                    try:
                        watcher = watch_notification_posts(bot, requested)
                    except OSError:
                        watcher = None
            except (OSError, RuntimeError):
                wake.wait(12)
                wake.clear()
                continue
            now = now_ms()
            with snapshot_lock:
                records = list(buffered.items())
                buffered.clear()
                wake.clear()
            if ingest(state, records, now):
                save_state(state, STATE_PATH)
            if resting := video_page.wait_seconds():       # 抖音限速，或者这一小时回够了：什么都不发
                if not told_resting:
                    print(f"⏸️ 歇着，{time.strftime('%H:%M', time.localtime(time.time() + resting))} 再接着回。", flush=True)
                told_resting = True
                ease_peak(bot, state)
                stopping.wait(min(30, resting))
                continue
            told_resting = False
            if video_page.ENABLED.is_file() and (held := video_page.hold_seconds()):
                if not told_holding:
                    print(f"⏸️ 歇着，{time.strftime('%H:%M', time.localtime(time.time() + held))} 攒够名额再一起回。", flush=True)
                told_holding = True
                ease_peak(bot, state)
                stopping.wait(min(20, held))
                continue
            told_holding = False
            if time.monotonic() >= next_drawing_check:
                next_drawing_check = time.monotonic() + 15
                for _ in range(3):             # 画好的图连着送几张，别每回完一批评论才送一张
                    if not (key := next_rendered_reply(lambda row, age: video_page.home_of(bot, row) is not None or age < reach(bot, row))):
                        break
                    try:
                        signal.alarm(420)
                        status = deliver(key)
                        if not status.startswith('Phone busy'):
                            print(f'绘图交付 {key}: {status}', flush=True)
                    except (OSError, RuntimeError, SystemExit) as error:
                        print(f'⚠️ 本机发图稍后重试（{type(error).__name__}）。', flush=True)
                    finally:
                        signal.alarm(0)
                    if video_page.wait_seconds():
                        break
            if video_page.ENABLED.is_file() and not video_page.wait_seconds() and time.monotonic() >= next_page_round:
                replied = 0
                try:
                    signal.alarm(bot.ROUND_TIMEOUT)
                    replied = page_batch(bot, state, STATE_PATH)
                    page_slips = 0
                except (OSError, RuntimeError, SystemExit, TimeoutError) as error:
                    print(f'⚠️ 视频评论区这轮中断，稍后再进（{type(error).__name__}: {error}）。', flush=True)
                    page_slips += 1            # 偶尔没进去就过会儿再进，别转头去翻互动消息；连着三回才走老路
                finally:
                    signal.alarm(0)
                page_busy = bool(replied) or 0 < page_slips < 3
                next_page_round = time.monotonic() + (5 if replied or replied is None else 90 if page_slips else 240)
            if video_page.wait_seconds():
                continue
            peak = ease_peak(bot, state)
            if video_page.ENABLED.is_file() and page_busy:     # 视频下面还有人等着，互动消息就只回刚推送来的几条
                ready, review_comments = fresh_pushes(state, now_ms()), False
                if not ready:
                    wake.wait(POLL_SECONDS)
                    continue
            else:
                ready = pick_ready(state, now, peak, bot)
                review_comments = time.monotonic() >= next_review
            if ready or review_comments:
                try:
                    signal.alarm(bot.ROUND_TIMEOUT)
                    attempted = process_batch(bot, state, ready, STATE_PATH, review_comments=review_comments)
                except (RuntimeError, SystemExit, TimeoutError) as error:
                    print(f'⚠️ 本轮中断，将稍后重试（{type(error).__name__}）。', flush=True)
                    attempted = True
                finally:
                    signal.alarm(0)
                if review_comments:
                    next_review = time.monotonic() + (max(COMMENT_REVIEW_SECONDS, 3600 if video_page.ENABLED.is_file() else 0) if attempted else 30)
                if attempted and ready:
                    finished = []
                    for key in ready.keys() & state['pending'].keys():
                        pending = state['pending'][key]
                        if retry_unfinished_notice(pending, now_ms()):
                            finished.append(key)
                    if finished:
                        finish(state, finished, STATE_PATH)
                        print(f'⚠️ {len(finished)} 条推送未能核对回复目标，已停止重试。', flush=True)
                    else:
                        save_state(state, STATE_PATH)
            wake.wait(POLL_SECONDS)
    except KeyboardInterrupt:
        return 0
    finally:
        stopping.set()
        requested.set()
        if collector is not None:
            collector.join(timeout=2)
        if watcher is not None and watcher.poll() is None:
            watcher.terminate()
            try:
                watcher.wait(timeout=2)
            except subprocess.TimeoutExpired:
                watcher.kill()
                watcher.wait()
        if previous_alarm is not None:
            signal.signal(signal.SIGALRM, previous_alarm)
        if previous_term is not None:
            signal.signal(signal.SIGTERM, previous_term)
        bot.release_lock()
