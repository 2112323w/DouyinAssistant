"""直接在视频的「评论管理」页里回评论（2026-12-14 主人）。

主页 → 最新作品 → 评论区左上角 → 评论管理，选「未回复」：只剩没回的，最新的在最上面，正文是全的。
比翻互动消息快得多，也不会漏掉列表里翻不到的老评论。

做法：进了这一页以后，把界面树改写成互动消息列表的样子（translate），
打字、语音、发图、安全拦截、合着写都用原来那一套，不另写一份。
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import re
import time
import xml.etree.ElementTree as ET

import douyin_events as events
import douyin_fun as fun

HERE = Path(__file__).resolve().parent
ENABLED = HERE / 'video-page.enabled'
WORKS = 3                  # 从最新的作品开始，最多看这么多条视频
A_DAY = 420                # 一天最多回这么多条（主人 2026-12-15 定的；据说抖音每天上限 400，12-14 发到约 460 条被限）
AN_HOUR = 20               # 白天一小时最多这么多条，匀着回，免得中午就用完（主人 2026-12-15 放宽到 20）
AT_NIGHT = 10              # 零点到早上七点每小时这么多
BEIJING = timezone(timedelta(hours=8))
REST = 3600                # 被限后先歇一小时，再试还不行就翻倍，最多四小时
SETTLE = 180               # 发出去这么久以后再核对。「未回复」的名单要过一两分钟才更新，看早了会误以为被限
ACTIVE = [None]            # 正开着的页
SHOWN = [None, 0.0]        # 手机上现在是第几新的视频、什么时候进去的
REOPEN = 600               # 隔这么久从主页重新进一次，免得刚发了新视频还守着旧的
DEEP = 45                  # 攒着挑的时候最多翻这么多屏（12-15 实测 109 条要翻 23 屏、不到两分钟）
AFRESH = 12 * 3600         # 隔这么久才从头到底重新翻一遍；平时翻到上回见过的就停（主人 2026-12-15：少翻）
OLDER = 3600               # 第二、第三新的视频没有攒着的好评论，就隔这么久才进去看一眼
KEEP_ROWS = 36 * 3600      # 攒着没回的，过了这么久就算了
ME = 'Gemini基米氖'
FILL = 2 * 5               # 名额还剩这么多以上，好评论不够五条就拿普通的凑满
MISSED = {}                # 挑中了却没找着的，几回了
WORDLESS = HERE / 'wordless-replies.enabled'
REAL_NAMES = {}            # 改写后的昵称 -> 原来的昵称（昵称里有冒号、逗号会把摘要拆错）


TOGETHER = 5               # 一次合着写这么多条（和 douyin.TOGETHER 一样）
ROUND = TOGETHER + 1       # 攒够这么多名额才开一轮：五条合着写，留一条给刚推送来的（主人 2026-12-15：额度烧太快）


class Limited(RuntimeError):
    """抖音说评论太快了，发出去也落不上。"""


# ---- 速度和休息 ---------------------------------------------------------------

def _pace_path():
    return HERE / 'send-pace.json'


def _pace():
    try:
        return json.loads(_pace_path().read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _keep(path, data):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


def _midnight(now):
    """明天零点零一分（北京时间），抖音的「每天」从这儿重新算。"""
    tomorrow = datetime.fromtimestamp(now, BEIJING) + timedelta(days=1)
    return tomorrow.replace(hour=0, minute=1, second=0, microsecond=0).timestamp()


def sent_today(pace, now):
    start = datetime.fromtimestamp(now, BEIJING).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return sum(start <= at <= now for at in pace.get('sent', []))


def count_one(now=None):
    """真要点发送了，记一笔。"""
    now, pace = now or time.time(), _pace()
    pace['sent'] = [at for at in pace.get('sent', []) if now - at < 86400] + [now]
    _keep(_pace_path(), pace)


def wait_seconds(now=None):
    """还要歇多久才能再发；0 就是现在能发。"""
    now, pace = now or time.time(), _pace()
    recent = sorted(at for at in pace.get('sent', []) if now - at < 3600)
    most = AT_NIGHT if datetime.fromtimestamp(now, BEIJING).hour < 7 else AN_HOUR
    full = recent[-most] + 3600 - now if len(recent) >= most else 0
    if sent_today(pace, now) >= A_DAY:
        full = _midnight(now) - now
    # 歇完来试的：发了一条就等核对结果，别接着发
    unsure = [item['sent'] for item in _book().values() if 'sent' in item] if pace.get('times') else []
    trial = max(unsure) + SETTLE - now if unsure else 0
    return max(0, pace.get('limited_until', 0) - now, full, trial)


def places_left(now=None):
    """这一小时、这一天还能再回几条。"""
    now, pace = now or time.time(), _pace()
    most = AT_NIGHT if datetime.fromtimestamp(now, BEIJING).hour < 7 else AN_HOUR
    return max(0, min(most - sum(now - at < 3600 for at in pace.get('sent', [])), A_DAY - sent_today(pace, now)))


def hold_seconds(now=None):
    """名额还没攒够一轮，再等多久。写一次草稿，一条和五条花的额度差不多，零零碎碎地回最费。"""
    now, pace = now or time.time(), _pace()
    if pace.get('times') or A_DAY - sent_today(pace, now) < ROUND:
        return 0                               # 歇完来试的、今天快回满了的，不用攒
    most = AT_NIGHT if datetime.fromtimestamp(now, BEIJING).hour < 7 else AN_HOUR
    recent = sorted(at for at in pace.get('sent', []) if now - at < 3600)
    extra = len(recent) - (most - ROUND)
    return max(0, recent[extra - 1] + 3600 - now) if extra > 0 else 0


def rest(now=None):
    now, pace = now or time.time(), _pace()
    pace['times'] = min(pace.get('times', 0) + 1, 3)
    # 今天已经回了很多条，多半是到了每天的上限，等零点；不然先歇一小时再试
    pace['limited_until'] = (_midnight(now) if sent_today(pace, now) >= A_DAY * .75
                             else now + REST * 2 ** (pace['times'] - 1))
    _keep(_pace_path(), pace)
    until = datetime.fromtimestamp(pace['limited_until'], BEIJING).strftime('%m-%d %H:%M')
    print(f'🛑 回复没落到评论区，是抖音限了。都先停下，{until} 再试一条。', flush=True)


def landed_fine():
    pace = _pace()
    if pace.get('times') or pace.get('limited_until'):
        pace.update(times=0, limited_until=0)
        _keep(_pace_path(), pace)
        print('🌤️ 回复又能落到评论区了，接着慢慢回。', flush=True)


# ---- 认界面 -------------------------------------------------------------------

def _nodes(root, bot):
    return [node for node in root.iter('node') if node.get('package') == bot.PKG]


def managing(root, bot):
    """现在是不是「评论管理」页。"""
    return any(node.get('text') == '评论管理' and events.bounds(node)[1] < 300 for node in _nodes(root, bot))


def _filter(root, bot):
    """左边那个筛选：(节点, 现在选的是什么)。"""
    for node in _nodes(root, bot):
        if node.get('text') in ('全部评论', '未回复', '包含问题', '可能打扰') and events.bounds(node)[0] < 345 \
                and 360 < events.bounds(node)[1] < 500:
            return node, node.get('text')
    return None, None


# 抖音每次更新都换混淆编号（41.6.0：fkl→fko、e3i→e3m、ezo→ezt、xl6→xkb）。认得的编号先用，认不得就按长相找。
ROW_IDS, WHEN_IDS, WHERE_IDS, REPLY_IDS = ('fkl', 'fko'), ('e3i', 'e3m'), ('ezo', 'ezt'), ('xl6', 'xkb')
_WHEN = re.compile(r'刚刚|\d+\s*(?:秒|分钟|小时|天|周)前|昨天|前天|\d{1,2}-\d{1,2}|\d{4}-\d{1,2}-\d{1,2}')


def _inside(row, name, looks=None):
    names = (name,) if isinstance(name, str) else name
    found = [node for node in row.iter('node') if events.rid(node) in names]
    if not found and looks:
        found = [node for node in row.iter('node') if node is not row and looks(node)]
    return found[0] if found else None


def _is_row(node):
    return events.rid(node) in ROW_IDS or bool(re.search(r'回复 按钮,?$', node.get('content-desc') or ''))


def _when(node):
    return node.get('class') == 'android.widget.TextView' and bool(_WHEN.fullmatch((node.get('text') or '').strip()))


def _reply_button(node):
    return (node.get('text') or '').strip() == '回复' and node.get('clickable') == 'true'


def _heard(row):
    """语音评论：抖音自己转出了文字就当他打字说的；没转出来的写成「[语音]3秒」。"""
    sound = next((found for node in row.iter('node')
                  if (found := re.fullmatch(r'语音(\d+)秒', node.get('content-desc') or ''))), None)
    if not sound:
        return ''
    for node in row.iter('node'):
        text = (node.get('text') or '').strip()
        if text and node.get('class') == 'android.widget.TextView' and node.get('clickable') != 'true' \
                and events.rid(node) not in ('title', 'e20') + WHEN_IDS + WHERE_IDS + REPLY_IDS and not _when(node) \
                and not re.fullmatch(r'[\d:]+["”″\']{1,2}|首评|作者赞过|作者回复过|·.*', text):
            return text
    return f'[语音]{sound[1]}秒'


def translate(root, bot):
    """把评论管理页改写成互动消息列表的样子。只改内存里的这份，不动手机。"""
    if not managing(root, bot):
        return root
    root.set('managed', '1')
    for parent in list(root.iter('node')):
        for node in list(parent):
            if node.get('class') == 'android.widget.EditText' and '搜索评论' in (node.get('text') or ''):
                parent.remove(node)            # 搜索框不是回复框
    for row in [node for node in _nodes(root, bot) if _is_row(node)]:
        spoken, title, body = row.get('content-desc') or '', _inside(row, 'title'), _inside(row, 'content')
        when, reply = _inside(row, WHEN_IDS, _when), _inside(row, REPLY_IDS, _reply_button)
        row.set('content-desc', '')
        box = events.bounds(row)
        if title is None or when is None or reply is None or len(box) != 4 or box[0] > 60:
            continue                           # 只露出半截的，滑一下再认
        name = title.get('text') or ''
        short = re.sub(r'[,，:：]', ' ', name).strip() or name
        REAL_NAMES[short] = name
        friend = ',互相关注' if spoken.startswith(f'{name},互相关注,') else ''
        said = re.sub(r'\s+', ' ', (body.get('text') if body is not None else '') or _heard(row)).replace('：', ':').strip()
        row.set('content-desc', f"{short}{friend},评论了你{': ' + said if said else ''} {when.get('text')}，,按钮")
        row.set('resource-id', f'{bot.PKG}:id/tlt')
        for node in row.iter('node'):
            if node is not row and node.get('content-desc') and re.search(r'评论了你|回复', node.get('content-desc')):
                node.set('content-desc', '')
        reply.set('text', '回复评论')
    for node in _nodes(root, bot):
        if node.get('text') == '评论管理':
            node.set('text', '互动消息')
            node.set('resource-id', f'{bot.PKG}:id/text1')
    return root


# ---- 进这一页 -----------------------------------------------------------------

def _raw(bot):
    active, ACTIVE[0] = ACTIVE[0], None
    try:
        return events.sticker_hierarchy(bot)
    finally:
        ACTIVE[0] = active


def _wait(bot, ready, seconds=7):
    """等界面变成想要的样子；返回 (界面, ready 的结果)。"""
    deadline = time.monotonic() + seconds
    while True:
        root = _raw(bot)
        if (found := ready(root)) or time.monotonic() >= deadline:
            return root, found
        time.sleep(.5)


def _tab(root, bot, name):
    return next((node for node in _nodes(root, bot)
                 if node.get('content-desc') == f'{name}，按钮' and events.bounds(node)[1] > 2000), None)


def works(root, bot):
    """主页作品格子，从新到老；置顶的不算新。"""
    cells = sorted((events.bounds(node) for node in _nodes(root, bot)
                    if re.match(r'播放数', node.get('content-desc') or '')), key=lambda box: (box[1], box[0]))
    pinned = [events.bounds(node) for node in _nodes(root, bot) if node.get('text') == '置顶']
    return [box for box in cells
            if not any(abs(box[0] - pin[0]) < 180 and 0 < box[1] - pin[1] < 480 for pin in pinned)]


def _manage_button(root, bot):
    """评论区标题栏最左边那个带齿轮的图标就是「评论管理」。
    抖音每次更新都会换混淆过的编号（41.6.0 起 el5 → ema），所以按位置找：在「评论 N」那排标签的左边、同一行。"""
    if found := events.labeled(root, ('el5', 'ema'), bot.PKG):
        return found
    tabs = [node for node in _nodes(root, bot) if node.get('class', '').endswith('ActionBar$Tab')]
    close = [node for node in _nodes(root, bot) if node.get('content-desc') == '关闭']
    row = tabs or close
    if not row:
        return []
    top, bottom = events.bounds(row[0])[1], events.bounds(row[0])[3]
    first = min(events.bounds(node)[0] for node in tabs) if tabs else 540
    return [node for node in _nodes(root, bot)
            if len(box := events.bounds(node)) == 4 and box[2] <= first and box[0] < 200
            and box[1] < bottom and box[3] > top and 60 <= box[2] - box[0] <= 200]


def _entry(root, bot):
    return (_manage_button(root, bot)
            or [node for node in _nodes(root, bot) if node.get('clickable') == 'true'
                and re.match(r'评论\s*[\d.万]*，按钮', node.get('content-desc') or '')])


def _my_works(bot, number):
    """到自己的主页，找到第 number 新的作品。"""
    for attempt in range(3):
        for _ in range(6):
            root = _raw(bot)
            if (me := _tab(root, bot, '我')) is not None:
                break
            bot.back()
            time.sleep(1.2)
        if me is None:
            raise RuntimeError('没找到主页入口')
        if attempt and (home := _tab(root, bot, '首页')) is not None:
            events.click(bot, home, '先切到首页再回来')      # 主页没刷出来，或者停在往下翻过的地方
            time.sleep(2)
        events.click(bot, me, '去自己的主页')
        time.sleep(1.5)
        root, found = _wait(bot, lambda root: works(root, bot), 7)
        if not found:
            bot.sh('input', 'swipe', '540', '1700', '540', '1300', '450')
            root, found = _wait(bot, lambda root: works(root, bot), 4)
        if len(found) > number:
            return found
    (HERE / '.video-page-lost.xml').write_text(ET.tostring(root, encoding='unicode'), encoding='utf-8')
    raise RuntimeError('主页上没看到这条作品')


def _enter(bot, number):
    """我的主页 → 第 number 新的作品 → 评论区 → 评论管理。"""
    found = _my_works(bot, number)
    left, top, right, _ = found[number]
    bot.tap((left + right) // 2, top - 150, '打开最新作品' if not number else f'打开第 {number + 1} 新的作品')
    time.sleep(1.5)
    root, entry = _wait(bot, lambda root: _entry(root, bot))
    if entry and re.match(r'评论\s*[\d.万]*，按钮', entry[0].get('content-desc') or ''):
        events.click(bot, entry[0], '打开评论区')
        time.sleep(1)
        root, entry = _wait(bot, lambda root: _manage_button(root, bot))
    if not entry:
        raise RuntimeError('没找到评论管理入口')
    events.click(bot, entry[0], '打开评论管理')
    time.sleep(1)
    _, ready = _wait(bot, lambda root: managing(root, bot) and _filter(root, bot)[0] is not None)
    if not ready:
        raise RuntimeError('评论管理没打开')
    time.sleep(1.5)                            # 页面滑进来的时候就点，会点穿到下面的视频上


def _choose(bot, wanted):
    """点开筛选选一项。菜单不在界面树里，只能按位置点，点完再核对选上没有。"""
    for _ in range(3):
        node, current = _filter(_raw(bot), bot)
        if node is None:
            raise RuntimeError('评论管理的筛选不见了')
        if current == wanted:
            return
        events.click(bot, node, f'筛选：只看{wanted}')
        time.sleep(.9)
        bot.sh('input', 'tap', '160' if wanted == '全部评论' else '413', '563')
        time.sleep(1.2)
    raise RuntimeError('没选上未回复')


def rows_here(bot):
    """眼前这屏的评论。手机不在评论管理页就报错：12-15 早上跳到了互动消息，把基米自己的话当成了观众评论。"""
    root = events.sticker_hierarchy(bot)
    if root.get('managed') != '1':
        raise RuntimeError('翻着翻着离开了评论管理页')
    return [row for row, _ in bot.list_interact(bot._parse_xml(ET.tostring(root, encoding='unicode')))]


def scroll_on(bot):
    """往下翻一屏。滑快了会惯性多滑一截，2026-12-15 实测 75 条里漏了 22 条。"""
    bot.sh('input', 'swipe', '540', '1840', '540', '690', '1000')
    time.sleep(.9)


def scroll_back(bot):
    bot.sh('input', 'swipe', '540', '900', '540', '1400', '900')
    time.sleep(.9)


def joined(bot, before, rows):
    """这一屏和上一屏有没有共同的评论；没有就是翻过头了，中间可能漏了人。"""
    return not before or not rows or bool({bot.msg_key(row) for row in before} & {bot.msg_key(row) for row in rows})


def screens(bot, limit):
    """从眼前这屏往下一屏屏翻，每屏给出摘要列表；保证两屏接得上，翻到底就停。"""
    before, stuck = [], 0
    page = 0
    while page < limit:
        rows = rows_here(bot)
        for _ in range(3):
            if joined(bot, before, rows):
                break
            scroll_back(bot)
            rows = rows_here(bot)
        if page and rows == before:
            if stuck >= 2:
                return
            stuck += 1                         # 下面的还在加载，不一定是到底了
            time.sleep(2)
        else:
            stuck, page = 0, page + 1
            yield rows
            if page >= limit:
                return
        before = rows
        scroll_on(bot)


def _book():
    try:
        return json.loads((HERE / 'video-page.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _pools():
    """每条视频翻到过哪些评论、哪些还没回。存在文件里，重启也不用重新翻。"""
    try:
        return json.loads((HERE / 'page-pool.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _keep_pool(number, pool):
    pools = _pools()
    pools[str(number)] = pool
    _keep(HERE / 'page-pool.json', pools)


def home_of(bot, row):
    """这张画是在哪条视频的评论区里接的单；不是从那儿接的返回 None。"""
    return _book().get(bot.msg_key(row), {}).get('drawing') if ENABLED.is_file() else None


class Page:
    """一条视频的未回复评论。"""

    def __init__(self, bot, number=0, talk_only=True):
        self.bot, self.number, self.talk_only = bot, number, talk_only
        self.rows = []
        self.picked = None                     # 挑好了只回这几条；None 是不挑
        self.limited = False
        self.hanging = set()                   # 翻的时候碰见的：早就发了，却还挂在「未回复」里
        self.loaded = 0.0

    def __enter__(self):
        ACTIVE[0] = self
        return self

    def __exit__(self, *_):
        ACTIVE[0] = None

    # 打开、刷新
    def open(self, start_at_top=False):
        if start_at_top:
            self.loaded = time.time()

        def typing(root):
            return managing(root, self.bot) and any(
                node.get('class') == 'android.widget.EditText' and '搜索评论' not in (node.get('text') or '')
                for node in _nodes(root, self.bot))
        root = _raw(self.bot)
        for _ in range(3):                     # 开着的回复框先关掉；等它真关上，别多按一下退出这一页
            if not typing(root):
                break
            self.bot.back()
            root, _ = _wait(self.bot, lambda root: not typing(root), 3)
        if not managing(root, self.bot) or SHOWN[0] != self.number:
            SHOWN[:] = None, 0.0
            _enter(self.bot, self.number)
            SHOWN[:] = self.number, time.time()
        elif start_at_top:
            try:
                _choose(self.bot, '全部评论')   # 换一下筛选就会重新读，也回到最上面
            except RuntimeError:
                pass
        try:
            _choose(self.bot, '未回复')
        except RuntimeError as error:          # 点歪了、页面没了：从主页重新进一次
            print(f'  {error}，重新进一次', flush=True)
            SHOWN[:] = None, 0.0
            _enter(self.bot, self.number)
            SHOWN[:] = self.number, time.time()
            _choose(self.bot, '未回复')

    def survey(self, pages=3):
        """翻几屏看看有谁没回，返回这些摘要；翻到底就提前停。"""
        if time.time() - (SHOWN[1] or 0) > REOPEN:
            SHOWN[0] = None
        self.open(start_at_top=True)
        self.rows = []
        for shown in screens(self.bot, pages):
            self.rows += [row for row in shown if row not in self.rows and not self.skip(row)]
        return len(self.rows)

    def gather(self):
        """攒着挑。第一次翻到底；以后翻到整屏都是见过的就停。顺路核对上回发的落上没有。返回 {msg_key: 摘要}，从新到老。"""
        now, pool = time.time(), _pools().get(str(self.number))
        known = set(pool['known']) if pool and now - pool['full'] < AFRESH else set()
        if now - (SHOWN[1] or 0) > REOPEN:
            SHOWN[0] = None
        self.open(start_at_top=True)
        found, met = [], False
        for shown in screens(self.bot, DEEP):
            found += [row for row in shown if row not in found]
            if known and shown and all(self.bot.msg_key(row) in known for row in shown):
                met = True
                break
        self.check_landed(found, not met)
        kept = pool['rows'] if met else {}
        rows = {self.bot.msg_key(row): [row, kept.get(self.bot.msg_key(row), [0, now])[1]] for row in reversed(found)}
        rows = {**dict(reversed(list(rows.items()))), **{key: item for key, item in kept.items() if key not in rows}}
        rows = {key: item for key, item in rows.items() if now - item[1] < KEEP_ROWS and not self.skip(item[0])}
        seen = [self.bot.msg_key(row) for row in found]
        _keep_pool(self.number, {'at': now, 'full': pool['full'] if met else now,
                                 'known': list(dict.fromkeys(seen + (pool['known'] if met else []))), 'rows': rows})
        return {key: item[0] for key, item in rows.items()}

    def pick(self, rows, scores, limit, good_only):
        """挑这一轮回谁：主人最先，再看分数，一样的先回新的。一个人一轮只挑一条。

        好评论回完了，剩下的照分数来，留几个位置给只喊名字、只说发语音的，别让他们一直轮不上。
        """
        order, people, best, spare = list(rows), set(), [], []
        for key in sorted(order, key=lambda key: (-scores.get(key, 0), order.index(key))):
            who = self.bot.parse_msg(rows[key])[0]
            if who in people or scores.get(key) == 0:
                continue                       # 0 分是看不出想说什么的，不回（主人 2026-12-18）
            if not good_only or scores.get(key, 0) >= fun.GOOD:
                people.add(who)
                best.append(key)
            elif scores.get(key, 0) >= 3:
                people.add(who)
                spare.append(key)
        if good_only and best and places_left() >= FILL:
            best += spare[:max(0, min(limit, TOGETHER) - len(best))]    # 名额还宽裕，凑满五条：反正都要翻一趟、写一次
        if not good_only:
            best = events.rank(sorted(best, key=lambda key: (-scores.get(key, 0), order.index(key))),
                               {key: 4 if scores.get(key) == 11 else 3 if scores.get(key, 0) > 2 else 2 for key in best}, limit)
        self.picked = set(best[:limit])
        self.rows = [rows[key] for key in order if key in self.picked]      # 从上往下翻一趟就回完
        return len(self.rows)

    def forget_missing(self):
        """挑中了却两回都没在列表里找着（删了，或者 主人 自己回了），别老惦记。"""
        if wait_seconds():
            return                             # 名额用完了才没轮到，不是没找着
        book, pool = _book(), _pools().get(str(self.number))
        for key in self.picked or ():
            if key not in book and pool:
                MISSED[key] = MISSED.get(key, 0) + 1
                if MISSED[key] >= 2:
                    pool['rows'].pop(key, None)
        if pool:
            _keep_pool(self.number, pool)

    def upcoming(self, who=None, body=None):
        place = next((i + 1 for i, row in enumerate(self.rows) if self.bot.parse_msg(row) == (who, body)), 0)
        return [row for row in self.rows[place:] if not self.skip(row)]

    # 哪些不用再看
    def mark(self, row, done, drawing=False):
        """done：这条有结果了（回了、拦了、排进画图了）；否则只是这次没成，三次不成就算了。"""
        book, key, now = _book(), self.bot.msg_key(row), time.time()
        book = {other: item for other, item in book.items() if now - item['at'] < 7 * 86400}
        tries = book.get(key, {}).get('tries', 0) + 1
        book[key] = {**book.get(key, {}), 'at': now, 'tries': tries, 'done': done or tries >= 3}
        if drawing:
            book[key]['drawing'] = self.number
        _keep(HERE / 'video-page.json', book)

    def skip(self, row):
        if self.bot.is_system_notice(row) or self.bot.parse_msg(row)[0].startswith(ME):
            return True
        key = self.bot.msg_key(row)
        item = _book().get(key)
        if item and self.picked is not None:
            self._came_across(key, item, row)
        if item and (item['done'] or time.time() - item['at'] < 600):
            return True
        if self.picked is not None:
            return self.bot.msg_key(row) not in self.picked
        return self.talk_only and events.worth(self.bot, row) < 2

    def crop(self, row):
        """这条评论里的图，直接从眼前裁，不用进原帖。"""
        for _ in range(2):
            found = events.interaction_row(self.bot, events.sticker_hierarchy(self.bot), row)
            picture = next((node for node in found.iter('node') if node.get('content-desc') == '图片表情'), None) \
                if found is not None else None
            if picture is not None and len(box := events.bounds(picture)) == 4 and box[3] - box[1] > 120:
                return events.sticker_crop(self.bot, box)
            time.sleep(1)
        return None

    # 落上去没有
    def sent_out(self, row, seen_at, said=None):
        """点过发送了，先记着，过几分钟再核对（audit）。said 是（对方原话，是不是语音，回的话），没落上时留着重发。"""
        age = self.bot.interaction_age_range(row) or (0, 0)
        book, key = _book(), self.bot.msg_key(row)
        # 页面开着时「刚刚」不会自己变，所以从刷新那会儿算起
        book[key] = {**book.get(key, {'tries': 0}), 'at': time.time(), 'done': True, 'sent': time.time(),
                     'video': self.number, 'posted': [min(self.loaded or seen_at, seen_at) - age[1], seen_at - age[0]],
                     'said': said}
        _keep(HERE / 'video-page.json', book)

    def _due(self):
        now = time.time()
        return {key: item for key, item in _book().items()
                if item.get('video') == self.number and 'sent' in item and now - item['sent'] >= SETTLE}

    @staticmethod
    def _same_time(item, age, now):
        """同一个人可能把同一句话发好几遍，时间也要对得上才是这一条。"""
        return bool(age) and now - age[1] <= item['posted'][1] + 20 and now - age[0] >= item['posted'][0] - 20

    def _came_across(self, key, item, row):
        """往下翻着找人的时候，顺眼看见早就发了的还挂着：碰见两条就是被限了，不用专门去翻。"""
        now = time.time()
        if ('sent' in item and item.get('video') == self.number and now - item['sent'] >= SETTLE
                and item['sent'] > _pace().get('ok_at', 0) and self._same_time(item, self.bot.interaction_age_range(row), now)):
            self.hanging.add(key)
            self.limited = len(self.hanging) >= 2

    def check_landed(self, rows, to_the_end):
        """就用刚翻过的这几屏核对，没翻到的下回再说；过了六小时还没碰上就算了。"""
        due, now = self._due(), time.time()
        if not due:
            return
        ages = [(self.bot.msg_key(row), age) for row in rows if (age := self.bot.interaction_age_range(row))]
        bottom = now - max((age[0] for _, age in ages), default=0)
        covered = {key: item for key, item in due.items() if to_the_end or item['posted'][0] > bottom}
        there = {key for key, age in ages if key in due and self._same_time(due[key], age, now)}
        covered.update({key: due[key] for key in there})
        if stale := [key for key in due if key not in covered and now - due[key]['sent'] > 6 * 3600]:
            book = _book()
            for key in stale:
                for name in ('sent', 'posted', 'video', 'said'):
                    book[key].pop(name, None)
            _keep(HERE / 'video-page.json', book)
        if covered:
            self._verdict(covered, there, len(covered) == len(due))

    def audit(self):
        """歇完试的那一条，专门翻到它那儿核对清楚。"""
        if due := self._due():
            self._verdict(due, self._still_there(due), True)

    def _verdict(self, due, there, whole):
        """抖音限速时面板照样收起，光看面板会被骗；还挂在「未回复」里的才是真没落上。"""
        book, now = _book(), time.time()
        gone = [item['sent'] for key, item in due.items() if key not in there]
        # 比它晚发的都落上了，那只是这一条的事，不是限速
        stuck = {key for key in there if not any(at > due[key]['sent'] for at in gone)}
        limited = len(stuck) >= 2 or bool(stuck) and whole and (bool(_pace().get('times')) or not gone and len(due) == 1
                                                                and now - due[next(iter(stuck))]['sent'] > 600)
        if limited:                            # 都被限了，还没核对到的那些多半也没落上：一起当没回，真落上了的列表里不会再出现
            lost = {key for key, item in book.items() if 'sent' in item} - (set(due) - there)
        else:
            lost = set()
        for key in set(due) | lost:
            if key in stuck and not limited:
                continue                       # 只有一条拿不准，下回再看
            item = book[key]
            for name in ('sent', 'posted', 'video'):
                item.pop(name, None)
            said = item.pop('said', None)
            if key in lost:
                item.update(done=False, at=0)
                if said:
                    self.bot.keep_unsent(key, *said)
        _keep(HERE / 'video-page.json', book)
        if limited:
            print(f'  ⚠️ {len(stuck)} 条发出去几分钟了，还挂在「未回复」里。', flush=True)
            self.limited = True
            rest()
            raise Limited('抖音限速')
        if gone:
            print(f'  ✅ 核对过，{len(gone)} 条都落到评论区了。', flush=True)
            pace = _pace()
            pace['ok_at'] = max(gone)
            _keep(_pace_path(), pace)
            landed_fine()

    def _still_there(self, due):
        """due 里哪些还挂在「未回复」。"""
        bot, there = self.bot, set()
        self.open(start_at_top=True)
        earliest = min(item['posted'][0] for item in due.values())
        for shown in screens(bot, DEEP):
            now, oldest = time.time(), 0
            for summary in shown:
                age = bot.interaction_age_range(summary)
                if not age:
                    continue
                oldest, key = max(oldest, age[0]), bot.msg_key(summary)
                if key in due and self._same_time(due[key], age, now):
                    there.add(key)
            if not oldest or now - oldest < earliest - 120:
                break
        return there


def _any_good(bot, pool):
    """上回翻到的里面，还有没有没回的好评论。只看记下来的分，不再问。"""
    marks, book = fun.known(), _book()
    return any(marks.get(key, [0])[0] >= fun.GOOD and not book.get(key, {}).get('done') for key in pool['rows'])


def reply_round(bot, hooks, limit=None):
    """先回有意思的，再从最新的视频开始回别的。返回回了几条。"""
    peak, bot.PEAK[0] = bot.PEAK[0], True      # 用高峰期那套：合着写、不进原帖
    try:
        for number in sorted({item['video'] for item in _book().values()
                              if 'sent' in item and time.time() - item['sent'] >= SETTLE}) if _pace().get('times') else ():
            with Page(bot, number) as page:
                page.audit()
        if wait_seconds():
            return 0
        if _pace().get('times'):
            limit = 1                          # 刚歇完，先试一条，核对落上了再照常回
        if limit is None:                      # 凑成五条一份，正好一次写完
            limit = min(2 * TOGETHER, max(1, places_left() - 1))
            limit = limit // TOGETHER * TOGETHER or limit
        limit = max(1, min(limit, places_left()))      # 只剩三个名额就只挑最好的三条，别让排在上面的占了
        def answer(page, most):
            replied = bot._auto_round(max_per_round=most, notice_posted=lambda who, body: 0.0,
                                      notice_complete=hooks.get('notice_complete'),
                                      upcoming=page.upcoming, page=page) or 0
            if page.limited and len(page.hanging) >= 2:
                page._verdict({key: item for key, item in page._due().items() if key in page.hanging}, page.hanging, False)
            return replied

        # 最新的视频先回完：有意思的、再普通的；回完了才轮到老视频（主人 2026-12-18：发了新视频，优先回新视频）
        for number in range(WORKS):
            for good_only in (True, False):
                pool = _pools().get(str(number))
                if number and good_only and pool and time.time() - pool['at'] < OLDER and not _any_good(bot, pool):
                    continue                   # 老视频刚翻过，没有好的，不用再进去
                with Page(bot, number) as page:
                    try:
                        rows = page.gather()
                    except Limited:
                        raise
                    except RuntimeError as error:
                        if not number:
                            raise
                        print(f'  第 {number + 1} 新的视频没进去（{error}），先不管它。', flush=True)
                        SHOWN[:] = None, 0.0
                        _keep_pool(number, {'at': time.time(), 'full': 0, 'known': [], 'rows': {}})
                        continue
                    scores = fun.score(bot, list(rows.values()))
                    if not page.pick(rows, scores, limit if good_only else min(limit, TOGETHER), good_only):
                        print(f'  第 {number + 1} 新的视频下面，{"没有特别有意思的" if good_only else "没有要回的"}了。', flush=True)
                        bot.back()
                        continue
                    print(f'🎬 第 {number + 1} 新的视频：{len(rows)} 条没回的，先回 {len(page.rows)} 条'
                          f'{"有意思的" if good_only else ""}。', flush=True)
                    for row in page.rows:
                        print(f'  🎯 {scores.get(bot.msg_key(row), 0)} 分：{bot.parse_msg(row)[1][:40]}', flush=True)
                    replied = answer(page, len(page.rows))
                    page.forget_missing()
                if replied:
                    return replied
        if not WORDLESS.is_file():             # 只发图、只发表情的看不出想说什么，不回（主人 2026-12-18）；要回就建这个文件
            return 0
        with Page(bot, 0, talk_only=False) as page:      # 表情和图最后，看图要花识图额度
            replied = answer(page, min(limit, 3)) if page.survey() else 0
        return replied
    finally:
        ACTIVE[0] = None
        bot.PEAK[0] = peak
