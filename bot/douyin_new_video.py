"""新视频下面的评论先回（2026-12-14 主人）。

互动列表每条评论右边都有视频封面。翻列表时顺手截一张图，按封面认出评论挂在哪条视频下。
陌生封面一小时内来了 ENOUGH 条评论，就当成刚发的新视频；新视频只认最近发的那一条。
任何一步出错都当成「不知道是哪条视频」，照原来的顺序回。
"""
from pathlib import Path
import json
import re
import subprocess
import threading
import time
import zlib

import numpy

HERE = Path(__file__).resolve().parent
ENOUGH = 5                 # 陌生封面一小时内至少这么多条评论，才算新视频
STILL_NEW = 7 * 86400      # 发了一周就不算新了
ALIKE = 14                 # 两张小图平均每个颜色差这么多以内，算同一个封面
ROW_COVER = {}             # 评论指纹 -> 封面编号，只放内存里
_lock = threading.Lock()
_reading = []
_warned = [0.0]


def _path():
    return HERE / 'video-covers.json'


def load():
    try:
        return json.loads(_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'covers': [], 'newest': None}


def _save(data):
    temporary = _path().with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temporary.replace(_path())


def newest(now=None):
    """现在的新视频的封面编号；没有、或者发了一周以上就是 None。"""
    data, now = load(), now or time.time()
    return next((cover['id'] for cover in data['covers']
                 if cover['id'] == data.get('newest') and now - cover['first'] < STILL_NEW), None)


def small(frame, box):
    """封面缩成 8×8 的颜色；还没加载出来的灰块返回 None。"""
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    part = frame[top + height // 10:bottom - height // 10, left + width // 10:right - width // 10, :3].astype(float)
    rows, columns = numpy.array_split(part, 8, axis=0), []
    for row in rows:
        columns.append([block.mean(axis=(0, 1)) for block in numpy.array_split(row, 8, axis=1)])
    look = numpy.array(columns)
    return None if look.std() < 8 else look.round().astype(int).ravel().tolist()


def decode(data):
    """screencap 的原始画面：宽、高、格式（新系统还多一个色彩空间），后面是 RGBA。"""
    raw = zlib.decompress(data, 31)
    width, height = int.from_bytes(raw[:4], 'little'), int.from_bytes(raw[4:8], 'little')
    size = width * height * 4
    if not 0 < size <= len(raw) - 12 or len(raw) - size > 16:
        raise ValueError('unexpected screenshot size')
    return numpy.frombuffer(raw[len(raw) - size:], dtype=numpy.uint8).reshape(height, width, 4)


def places(bot, root):
    """这一屏上 [(评论原文, 封面位置)]，只要封面完整露出来的。"""
    from douyin_events import bounds
    found = []
    for row in root.iter('node'):
        summary = (row.get('content-desc') or '').strip()
        if row.get('package') != bot.PKG or not re.search(r'评论了你|回复|提到', summary):
            continue
        boxes = []
        for node in row.iter('node'):
            box = bounds(node)
            if node is row or len(box) != 4 or not (node.get('class') or '').endswith('ImageView'):
                continue
            width, height = box[2] - box[0], box[3] - box[1]
            if box[0] >= 840 and 90 <= width <= 180 and 1.25 <= height / width <= 1.45 and box[1] >= 205:
                boxes.append(box)
        if len(boxes) == 1:
            found.append((summary, boxes[0]))
    return found


def note(seen, now=None):
    """记下 [(评论指纹, 小图)]，认出各是哪条视频，必要时换成新视频。"""
    now = now or time.time()
    with _lock:
        data = load()
        covers = data['covers']
        for key, look in seen:
            near = [(float(numpy.abs(numpy.array(cover['look']) - look).mean()), cover) for cover in covers]
            distance, cover = min(near, key=lambda pair: pair[0], default=(999, None))
            if distance > ALIKE:
                number = 1 + max((cover['id'] for cover in covers), default=0)
                cover = {'id': number, 'look': look, 'first': now, 'recent': {}, 'old': now < data.get('settling', 0)}
                covers.append(cover)
            cover['last'] = now
            if not cover.get('old') and cover['id'] != data.get('newest'):
                cover['recent'] = {other: at for other, at in cover['recent'].items() if now - at < 3600}
                cover['recent'].setdefault(key, now)
                if len(cover['recent']) >= ENOUGH:
                    current = next((other for other in covers if other['id'] == data.get('newest')), None)
                    if current is None or cover['first'] > current['first']:
                        data['newest'] = cover['id']
                        print(f"🆕 认出一条新视频（{cover['id']} 号封面），它下面的评论先回。", flush=True)
                    cover['recent'] = {}
            ROW_COVER.pop(key, None)
            ROW_COVER[key] = cover['id']
        for key in list(ROW_COVER)[:-1500]:
            ROW_COVER.pop(key, None)
        covers.sort(key=lambda cover: (cover['id'] == data.get('newest'), cover.get('last', 0)), reverse=True)
        del covers[60:]
        _save(data)


def _trouble(error):
    if time.time() - _warned[0] > 1800:
        _warned[0] = time.time()
        print(f'  没认出这一屏的视频封面（{type(error).__name__}），照常回。', flush=True)


def look(bot, root):
    """截下这一屏。等手机截好就返回，传回来和认封面放到后台做，不耽误翻页。"""
    try:
        spots = places(bot, root)
        if not spots:
            return
        command = [bot.ADB, *(['-s', bot.SERIAL] if bot.SERIAL else []), 'exec-out', 'screencap | gzip -1']
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        stop = threading.Timer(12, process.kill)
        stop.start()
        head = process.stdout.read(1)          # 有数据出来，说明画面已经截下
    except (OSError, ValueError) as error:
        _trouble(error)
        return

    def read():
        try:
            frame = decode(head + process.stdout.read())
            seen = [(bot.msg_key(summary), picture) for summary, box in spots if (picture := small(frame, box))]
            if seen:
                note(seen)
        except Exception as error:             # 认封面只是锦上添花，不能拖垮回评
            _trouble(error)
        finally:
            stop.cancel()
            process.stdout.close()
            process.wait()

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    _reading[:] = [thread for thread in _reading if thread.is_alive()] + [worker]


def settle(seconds=8):
    """等后台把最后几屏认完。"""
    deadline = time.monotonic() + seconds
    for thread in list(_reading):
        thread.join(max(0, deadline - time.monotonic()))


def cover_of(bot, item):
    row = item.get('row')
    return (ROW_COVER.get(bot.msg_key(row)) if row else None) or item.get('cover')


def on_new(bot, comments):
    """这些待回评论里，哪些挂在新视频下。comments 是 {编号: 评论}。"""
    number = newest()
    return frozenset(key for key, item in comments.items() if cover_of(bot, item) == number) if number else frozenset()
