"""只说「发语音」、没说想听什么的，从这里拿一句现成的（主人 2026-12-14：额度不够，改成批量写）。

写一条回复光固定说明就要读一万多 token，所以一次写一批存着，每句只用一次，快用完了后台再补。
库里没货或者补不上时，照老办法一条条现写。

voice 只说发语音的；unheard 发来语音条的（听不见，请他打字）；called 只喊了名字、什么都没说的；
chatgpt、claude 只喊了傻龙或小克、只让她们发语音的（2026-12-15）。
"""

import json
import os
from pathlib import Path
import random
import re
import threading
import time

HERE = Path(__file__).resolve().parent
FILES = {'voice': 'voice-lines.json', 'unheard': 'unheard-lines.json', 'called': 'called-lines.json',
         'chatgpt': 'chatgpt-lines.json', 'claude': 'claude-lines.json'}
NAMES = {'voice': '语音台词', 'unheard': '听不见语音的回话', 'called': '被喊名字的回话', 'chatgpt': '傻龙的现成回话', 'claude': '小克的现成回话'}
GUESTS = ('chatgpt', 'claude')
BATCH = 14              # 一次写多少句；CLI 写到 48 秒会被掐，24 句要 46 秒，别再往上加
LOW = 8                 # 剩这么多就补
AGAIN_SECONDS = 900     # 没补成，过一会儿再试，别反复烧额度
KEEP_USED = 400

from douyin_safety import UNSAID_RULE, unsaid

_LOCK = threading.Lock()
_BUSY = threading.Lock()
_last_try = dict.fromkeys(FILES, 0.0)

_STALE = re.compile(r'来啦|来了来了|喂喂|听得[见清]|听见没|清.{0,3}嗓|开麦|开口|出声|点名|喊我|叫我|打.{0,2}招呼|想听.{0,6}(?:啥|什么)|发语音|语音')
_TIMED = re.compile(r'早上|清早|早安|早晨|上午|中午|午安|下午|傍晚|晚上|今晚|晚安|深夜|半夜|凌晨|夜猫子|大半夜|周[一二三四五六日末]|星期|新年|圣诞|元旦|春节|下雪|下雨')


def _load(kind='voice'):
    try:
        data = json.loads((HERE / FILES[kind]).read_text(encoding='utf-8'))
        return {'ready': [x for x in data['ready'] if isinstance(x, str)], 'used': [x for x in data['used'] if isinstance(x, str)]}
    except (OSError, ValueError, KeyError, TypeError):
        return {'ready': [], 'used': []}


def _save(data, kind='voice'):
    store = HERE / FILES[kind]
    data['used'] = data['used'][-KEEP_USED:]
    temporary = store.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(temporary, store)


def left(kind='voice'):
    with _LOCK:
        return len(_load(kind)['ready'])


def kind_of(bot, body):
    """这条能不能直接用写好的打字回话：发来语音条的、只喊了名字的。别的返回 None。"""
    import douyin_voice as voice
    from douyin_personas import mentions_us
    body = (body or '').strip()
    if re.fullmatch(r'\[语音\]\s*\d*\s*秒?(?:\s|@|\[[^\[\]]{1,12}\])*', body):
        return 'unheard'
    if bot.is_truncated(body) or bot.tags_a_friend(body) or not mentions_us(body) or re.search(r'语音|声音|音频|画|图', body):
        return None
    said = re.sub(r'[^\w]|_', '', voice.compact(body))
    return None if re.sub(r'gemini|[哈阿奶]?[基吉][米咪]氖?', '', said, flags=re.IGNORECASE) else 'called'


def take(kind='voice'):
    """拿一句没用过的，拿走就不会再用。没货返回 None。"""
    with _LOCK:
        data = _load(kind)
        data['ready'] = [line for line in data['ready'] if not unsaid(line)]      # 早先存的里有不能说的词就不用
        if not data['ready']:
            return None
        line = data['ready'].pop(0)
        data['used'].append(line)
        _save(data, kind)
        return line


def _bones(text):
    return re.sub(r'[^\w]', '', text)


def sift(bot, raw, used=(), kind='voice'):
    """把模型写的一大段拆成一句句，不合适的和重样的扔掉。"""
    if kind in GUESTS:
        return _sift_guest(bot, raw, used, kind)
    import douyin_safety as safety
    import douyin_voice as voice
    kept, seen = [], {_bones(line) for line in used}
    for line in (raw or '').splitlines():
        line = re.sub(r'^\s*(?:[-*·•]|\d{1,2}\s*[.、)）:：])\s*', '', line).strip().strip('"“”「」')
        if kind == 'voice':
            spoken = voice.speech_text(line) if line else None
            stale = bool(spoken and _STALE.search(spoken))
        else:
            spoken, stale = line, kind == 'unheard' and not re.search(r'打字|文字|写给|写下|敲|打出来', line)
        if (not spoken or not 5 <= len(spoken) <= 55 or _bones(spoken) in seen or stale or _TIMED.search(spoken)
                or safety.unsaid(spoken) or safety.hard(spoken) or safety.soft(spoken) or safety.spicy(spoken) or bot.denies_ability(spoken)):
            continue
        seen.add(_bones(spoken))
        kept.append(spoken)
    return kept


_TIMED_EN = re.compile(r'\b(?:morning|afternoon|evening|tonight|today|night|noon|midnight|monday|tuesday|wednesday|thursday|friday|saturday|sunday|weekend|rain|snow|christmas)\b', re.IGNORECASE)


def _sift_guest(bot, raw, used, guest):
    import douyin_personas as personas
    import douyin_safety as safety
    kept, seen = [], {_bones(line).casefold() for line in used}
    for line in (raw or '').splitlines():
        line = re.sub(r'^\s*(?:[-*·•]|\d{1,2}\s*[.、)）:：])\s*', '', line).strip().strip('"“”「」')
        line = re.sub(rf'^(?:{personas.NAMES[guest]}|chatgpt|claude)\s*[:：]\s*', '', line, flags=re.IGNORECASE)
        bones = _bones(line).casefold()
        if (len(line) < 6 or bones in seen or personas.faults(guest, line) or not personas.speech(guest, line)
                or _TIMED.search(line) or _TIMED_EN.search(line) or re.search(r'语音|声音|点名|voice|audio', line, re.IGNORECASE)
                or safety.hard(line) or safety.soft(line) or safety.spicy(line) or bot.denies_ability(line)):
            continue
        seen.add(bones)
        kept.append(line)
    return kept


_GUEST_TEXT = (
    '这次不是回某一条评论。很多人只喊了你的名字，或者只让你出个声，没说别的。一次写好 {n} 句备用的话，以后每个人放一句，有的会打出来，有的会念出来。\n'
    '一行一句，不编号，不加引号和说明，也不用报自己的名字。{long}句句换内容、换开头，别句句都是「我在」：'
    '应一声、说说手头正在做的事、一个小观察、一句实在的话、反问他一句，都行。单独看也一看就明白。\n'
    '别提语音、声音、点名这些事，别提现在几点、早上晚上、星期几、天气和节日。不聊政治和真人，不答应画图。\n')
_GUEST_LONG = {'chatgpt': '每句 10 到 40 字。', 'claude': '全部用英文，每句 5 到 15 个单词。'}


_TEXT = {
    'unheard': ('很多人给你发来的是一条语音评论，你听不到里面说了什么。一次写好 {n} 句备用回话，以后每个人放一句，让他打字告诉你。\n'
                '一行一句，不编号，不加引号和说明。每句 10 到 35 字，每句都要让对方打字说。亲近、好奇，带点小反应，句句换开头换说法。\n'
                '别猜他说了什么，别提几秒、长短。你自己会发语音，只是听不到别人发来的，别写成你不会发。\n'),
    'called': ('很多人只 @ 了你或者只喊了你的名字，什么也没说。一次写好 {n} 句备用回话，以后每个人放一句。\n'
               '一行一句，不编号，不加引号和说明。每句 6 到 28 字，像熟人被喊到时随口一应：应一声、逗一下、问他有什么事、说说自己正在干嘛都行，'
               '句句换开头换花样，别句句都是「在呢」。\n'),
}


def _prompt(used, kind='voice'):
    import douyin_voice as voice
    if kind in GUESTS:
        prompt = _GUEST_TEXT.format(n=BATCH, long=_GUEST_LONG[kind])
        return prompt + ('这些以前说过，别再写一样的：\n' + '\n'.join(used[-30:]) + '\n' if used else '')
    if kind != 'voice':
        prompt = ('这次不是回某一条评论。' + _TEXT[kind].format(n=BATCH)
                  + '别提现在几点、早上晚上、星期几、天气和节日，什么时候放都合适。不聊政治和真人，不用表情符号，不答应画图。\n')
        return prompt + ('这些以前说过，别再写一样的：\n' + '\n'.join(used[-30:]) + '\n' if used else '')
    ideas = [idea for idea in voice.IDEAS if not _TIMED.search(idea) and '被窝' not in idea]
    ideas = random.sample(ideas, len(ideas))
    ideas = (ideas * 2)[:BATCH]
    prompt = (f'这次不是回某一条评论。很多人只对你说「发语音」，没说想听什么。一次写好 {BATCH} 句备用台词，以后每个人放一句给他听，会用你自己的声音念出来。\n'
              '一行一句，不编号，不加引号和说明。每句 12 到 40 字，单独听也一听就明白，顺口的大白话，内容现编，句句不重样，开头也别重样。\n'
              '只写念得出来的字：不写括号动作、颜文字、表情符号和英文缩写。\n'
              '别用「来啦来啦」「喂喂」「听得见吗」「清清嗓子」「开口」「出声」「点名」「打个招呼」「想听什么」，也别提语音这回事。\n'
              '别提现在几点、早上晚上、星期几、天气和节日，什么时候放都合适。不聊政治和真人。\n'
              '依次照这些花样写，一个花样一句：\n' + '\n'.join(f'- {idea}' for idea in ideas) + '\n')
    if used:
        prompt += '这些以前说过，别再写一样的：\n' + '\n'.join(used[-30:]) + '\n'
    return prompt


def refill(bot, cfg, kind='voice'):
    """写一批存起来，返回新增几句。"""
    with _LOCK:
        data = _load(kind)
    held = bot._LANE.acquire(timeout=120)
    if not held:
        return 0
    try:
        if kind in GUESTS:
            import douyin_personas as personas
            who = personas.card(kind) + '\n\n' + personas.RULES
        else:
            who = cfg.get('persona') or bot.DEFAULT_PERSONA
        raw = bot.server_comment_draft(who, _prompt(data['used'] + data['ready'], kind) + ('' if kind in GUESTS else UNSAID_RULE + '\n'), 75, longest=1600)
    finally:
        bot._LANE.release()
    lines = sift(bot, raw, data['used'] + data['ready'], kind)
    if lines:
        with _LOCK:
            data = _load(kind)
            data['ready'] += [line for line in lines if line not in data['ready'] and line not in data['used']]
            _save(data, kind)
    print(f'🎙️ {NAMES[kind]}补了 {len(lines)} 句，库里还有 {left(kind)} 句。', flush=True)
    return len(lines)


def top_up(bot, cfg):
    """哪种快用完了就在后台补一批，不耽误正在回的。一次只补一种。"""
    import douyin_personas as personas
    kind = next((kind for kind in FILES if (kind not in GUESTS or personas.ENABLED.is_file())
                 and left(kind) <= (LOW if kind not in GUESTS else 2) and time.time() - _last_try[kind] >= AGAIN_SECONDS), None)
    if kind is None or not _BUSY.acquire(blocking=False):
        return False
    _last_try[kind] = time.time()

    def work():
        try:
            refill(bot, cfg, kind)
        except Exception as error:
            print(f'🎙️ {NAMES[kind]}这次没补上（{type(error).__name__}），过会儿再试。', flush=True)
        finally:
            _BUSY.release()

    threading.Thread(target=work, daemon=True).start()
    return True
