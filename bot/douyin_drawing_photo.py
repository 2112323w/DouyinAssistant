"""Attach the verified photo to a reply in the existing Douyin notification UI."""

from contextlib import contextmanager
import io
from pathlib import Path
import re
import time
import uuid

from PIL import Image, ImageChops, ImageOps, ImageStat

import douyin_events as events
import douyin_video_page as video_page
from douyin_reply_target import open_editor, ready_editor, reply_editor


def control(root, bot, label, kind=None):
    matches = [node for node in root.iter('node') if node.get('package') == bot.PKG
               and label in (node.get('text'), node.get('content-desc'))
               and (kind is None or node.get('class') == kind)
               and node.get('enabled') != 'false']
    return matches[0] if len(matches) == 1 else None


def wait_for(bot, find):
    for _ in range(3):
        root = events.sticker_hierarchy(bot)
        if (result := find(root)) is not None:
            return result
        time.sleep(.7)
    raise RuntimeError('Expected Douyin screen control is unavailable')


def fitted_sample(image, size):
    fitted = ImageOps.fit(image.convert('RGB'), size, method=getattr(Image, 'Resampling', Image).LANCZOS)
    width, height = fitted.size
    return fitted.crop((width // 5, height // 5, width * 4 // 5, height * 4 // 5)).resize((32, 32))


def photo_difference(screen, expected, node):
    left, top, right, bottom = events.bounds(node)
    size = right - left, bottom - top
    tile = screen.crop((left, top, right, bottom))
    difference = ImageChops.difference(fitted_sample(tile, size), fitted_sample(expected, size))
    return sum(ImageStat.Stat(difference).mean) / 3


def matching_thumbnail(bot, root, source):
    shot = events.screen_png(bot)
    if not shot:
        raise RuntimeError('Cannot verify the photo gallery visually')
    with Image.open(io.BytesIO(shot)) as screen, Image.open(source) as expected:
        candidates = []
        for node in events.labeled(root, 'root_view', bot.PKG):
            left, top, right, bottom = events.bounds(node)
            width, height = right - left, bottom - top
            if node.get('clickable') != 'true' or width < 80 or abs(width - height) > 5:
                continue
            candidates.append((photo_difference(screen, expected, node), node))
    candidates.sort(key=lambda item: item[0])
    if not candidates or candidates[0][0] > 22:
        raise RuntimeError('The generated photo is not visible in the gallery')
    if len(candidates) > 1 and candidates[1][0] - candidates[0][0] < 10:
        raise RuntimeError('The generated photo could not be identified uniquely')
    return candidates[0][1]


@contextmanager
def phone_photo(bot, source):
    name = f'douyin-drawing-{uuid.uuid4().hex}.png'
    path = f'/storage/emulated/0/Pictures/{name}'
    try:
        result = bot.adb('push', str(Path(source)), path, timeout=25)
        if '1 file pushed' not in result:
            raise RuntimeError('Could not copy the drawing to the phone')
        result = bot.sh('content', 'call', '--uri', 'content://media', '--method', 'scan_file', '--arg', path)
        if not re.search(r'content://media/[^/]+/images/media/\d+', result):
            # Android 13 prints the returned URI as an unread Supplier, so confirm the row itself.
            rows = bot.sh('content', 'query', '--uri', 'content://media/external/images/media',
                          '--projection', '_id', '--where', f'"_data=\'{path}\'"')
            if not re.search(r'Row: 0 _id=\d+', rows):
                raise RuntimeError('Android did not index the copied drawing')
        yield
    finally:
        bot.sh('rm', '-f', path)
        bot.sh('content', 'call', '--uri', 'content://media', '--method', 'scan_file', '--arg', path)


def caption_editor(root, bot, caption):
    return control(root, bot, caption, 'android.widget.EditText') if caption else None


def open_picture_reply(bot, summary, caption, *, sticker_comment=False):
    root = events.sticker_hierarchy(bot)
    if caption_editor(root, bot, caption) is not None:
        return root
    leftover = (lambda root: clear_draft(bot, caption, root)) if caption else None
    if (opened := open_editor(bot, summary, media=sticker_comment, leftover=leftover)) is not None:
        return opened
    raise RuntimeError('The original comment reply editor could not be verified')


def clear_draft(bot, caption, root=None):
    """上次没发成，框里还留着这句图名和图：都清掉。框里是别的话就不碰，返回 False。"""
    root = events.sticker_hierarchy(bot) if root is None else root
    if caption_editor(root, bot, caption) is None:
        return False
    for _ in range(3):
        remove = control(root, bot, '关闭', 'android.widget.ImageView')
        if remove is None or not events.labeled(root, 'ey6', bot.PKG):
            break
        events.click(bot, remove, '拿掉上次没发出去的图')
        time.sleep(1)
        root = events.sticker_hierarchy(bot)
    bot.clear_input(len(caption) + 6)
    return True


def attach_photo(bot, summary, source, caption='', *, sticker_comment=False):
    root = open_picture_reply(bot, summary, caption, sticker_comment=sticker_comment)
    if caption:
        if caption_editor(root, bot, caption) is None:
            bot.input_text(caption)

    def insert(root):
        editor = caption_editor(root, bot, caption) if caption else reply_editor(root, bot, summary)
        if editor is not None:
            return control(root, bot, '插入图片', 'android.widget.ImageView')
        return None

    events.click(bot, wait_for(bot, insert), '打开评论图片相册')
    gallery = wait_for(bot, lambda root: root if control(root, bot, '所有照片') is not None else None)
    events.click(bot, matching_thumbnail(bot, gallery, source), '选择核对过的生成图')


def picture_draft(root, bot, summary, caption=''):
    editor = caption_editor(root, bot, caption) if caption else reply_editor(root, bot, summary)
    # 评论管理那一页的图上没有「预览」两个字（2026-12-15 真机）；图对不对，后面还会截图比
    if editor is None or control(root, bot, '预览') is None and not video_page.ACTIVE[0]:
        return None
    photos = events.labeled(root, 'ey6', bot.PKG)
    remove = control(root, bot, '关闭', 'android.widget.ImageView')
    send = control(root, bot, '发送', 'android.widget.TextView')
    if len(photos) == 1 and remove is not None and send is not None:
        return photos[0], remove, send
    return None


def send_photo(bot, summary, source, before_send, dry=False, *, caption='', sticker_comment=False):
    bot.ensure_adb_ime()
    bot.open_interact_page(force_refresh=False)
    root = events.sticker_hierarchy(bot)
    if any(node.get('class') == 'android.widget.EditText' for node in root.iter('node')):
        bot.back()
        bot.open_interact_page(force_refresh=False)
    with phone_photo(bot, source):
        try:
            attach_photo(bot, summary, source, caption, sticker_comment=sticker_comment)
            photo, remove, send = wait_for(bot, lambda root: picture_draft(root, bot, summary, caption))
            shot = events.screen_png(bot)
            if not shot:
                raise RuntimeError('Cannot verify the picture attached to the reply')
            with Image.open(io.BytesIO(shot)) as screen, Image.open(source) as expected:
                if photo_difference(screen, expected, photo) > 22:
                    raise RuntimeError('Attached picture does not match the Codex output')
        except RuntimeError:
            if caption and not dry:            # 别把半截草稿留在框里，下次会对不上
                try:
                    clear_draft(bot, caption)
                except (OSError, RuntimeError):
                    pass
            raise
        if dry:
            if caption:
                bot.clear_input(len(caption) + 4)
                _, remove, _ = wait_for(bot, lambda root: picture_draft(root, bot, summary))
            events.click(bot, remove, '清除测试草稿里的图片')
            if caption:
                print('Verified the exact caption and photo in the same draft; both were cleared.', flush=True)
            bot.back()
            return True
        if not before_send():
            raise RuntimeError('The drawing was already attempted')
        events.click(bot, send, '发送原评论的图片回复')
        def reply_closed(root):
            if ready_editor(root, bot, summary) is not None or caption_editor(root, bot, caption) is not None:
                return None
            if events.is_interaction_page(root, bot.PKG):
                return True
            if caption and any(node.get('text') == caption and node.get('class') != 'android.widget.EditText'
                               and node.get('package') == bot.PKG for node in root.iter('node')):
                return True
            if sticker_comment:
                who, _ = bot.parse_msg(summary)
                if events.sticker_thread_controls(root, bot.PKG, who):
                    return True
            return None

        try:
            wait_for(bot, reply_closed)
        except RuntimeError:
            return False
        return True


def send_limit_notice(bot, summary, message, before_send):
    bot.ensure_adb_ime()
    bot.open_interact_page(force_refresh=False)
    if open_editor(bot, summary) is None:
        raise RuntimeError('The original comment reply editor could not be verified')
    if not before_send():
        raise RuntimeError('The limit notice was already attempted')
    return bot.do_send(message, '回复成功', require_full_text=True, read_nodes=bot.comment_ui_nodes)
