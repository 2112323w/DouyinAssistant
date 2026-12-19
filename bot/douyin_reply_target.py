"""Locate the original comment and verify the recipient before opening its editor."""
from datetime import datetime, timedelta
import re
import time
from zoneinfo import ZoneInfo

import douyin_events as events


PHONE_ZONE = ZoneInfo("Asia/Shanghai")
TIME_LABEL = re.compile(
    r"(?:(刚刚)|(\d{1,3})\s*(秒|分钟|小时|天)前|(?:(昨天|前天|今天)\s*)?(\d{1,2}):(\d{2}))"
    r"[,，\s]*(?:按钮)?\s*$"
)


def row_age(summary, now):
    """Return the possible age in seconds of the timestamp shown on an activity row."""
    match = TIME_LABEL.search(summary)
    if not match:
        return None
    if match[1]:
        return 0, 60
    if match[2]:
        unit = {"秒": 1, "分钟": 60, "小时": 3600, "天": 86400}[match[3]]
        age = int(match[2]) * unit
        return age, age + unit
    local = datetime.fromtimestamp(now, PHONE_ZONE)
    date = local.date() - timedelta(days={"昨天": 1, "前天": 2}.get(match[4], 0))
    try:
        displayed = datetime(date.year, date.month, date.day, int(match[5]), int(match[6]), tzinfo=PHONE_ZONE)
    except ValueError:
        return None
    age = int(now - displayed.timestamp())
    return (age, age + 60) if age >= -60 else None


def _rows(root, bot):
    return [(node.get("content-desc", "").strip(), node)
            for node in events.labeled(root, ("tk=", "tlt"), bot.PKG)
            if node.get("content-desc") and len(box := events.bounds(node)) == 4 and box[3] - box[1] > 45]


def _same(bot, original, candidate):
    who, body = bot.parse_msg(original)
    current_who, current_body = bot.parse_msg(candidate)
    if not body or events.actor_key(who) != events.actor_key(current_who):
        return False
    return (body == current_body
            or (bot.is_truncated(body) and events.extends_preview(current_body, body))
            or (bot.is_truncated(current_body) and events.extends_preview(body, current_body)))


def _scroll(bot, *, center=None):
    top, bottom = ("490", "1840") if center is None else ("950", "1470")
    direction = (top, bottom) if center == "newer" else (bottom, top)
    bot.sh("input", "swipe", "540", direction[0], "540", direction[1], "450")
    time.sleep(.6)


def locate(bot, summary, captured_at, *, pages=12, seconds=37):
    """Find the row; if the fast scroll may have jumped over it, look once more without jumping."""
    leapt = []
    found = _search(bot, summary, captured_at, pages=pages, seconds=seconds, leapt=leapt)
    if found is None and leapt:
        found = _search(bot, summary, captured_at, pages=pages, seconds=seconds, leapt=None)
    return found


def _search(bot, summary, captured_at, *, pages, seconds, leapt):
    """Search actual rows from the top and keep the unique, time-consistent row visible."""
    bot.open_interact_page(start_at_top=True, view=events.view_of(summary))
    deadline = time.monotonic() + seconds
    recorded_age = row_age(summary, captured_at)
    if recorded_age:
        lower_post = captured_at - recorded_age[1] - 100
        upper_post = captured_at - recorded_age[0] + 100
    else:
        lower_post, upper_post = captured_at - 3600, captured_at + 120
    previous = ()
    too_old = 0
    for attempt in range(pages):
        now = time.time()
        root = events.sticker_hierarchy(bot)
        if not events.is_interaction_page(root, bot.PKG):
            return None
        rows = _rows(root, bot)
        matches = []
        for current, node in rows:
            if not _same(bot, summary, current):
                continue
            age = row_age(current, now)
            if age and now - age[0] >= lower_post and now - age[1] <= upper_post:
                matches.append((current, node))
        repeated = len(matches) > 1 and not bot.media_only_comment(*bot.parse_msg(summary))
        if len(matches) == 1 or repeated:      # 同一个人同一句话连发几遍，回最新那条
            current, node = matches[0]
            box = events.bounds(node)
            if (box[1] < 285 or box[3] > 1930) and events.interaction_reply_button(bot, node) is None:
                _scroll(bot, center="newer" if box[1] < 285 else "older")
                root = events.sticker_hierarchy(bot)
            return current if events.interaction_row(bot, root, current) is not None else None
        if len(matches) > 1:
            return None
        ages = [age for current, _ in rows
                if not bot.is_system_notice(current) and (age := row_age(current, now))]
        bot.note_list_end(root, ages)
        too_old = too_old + 1 if ages and min(age[0] for age in ages) > now - lower_post + 300 else 0
        if too_old >= 2:
            break                              # 连着两屏都比要找的评论老，不用再往下翻
        signature = tuple(bot.msg_key(current) for current, _ in rows)
        if (signature and signature == previous) or time.monotonic() >= deadline:
            if leapt and not too_old:          # 到底了或没时间了都还没翻到那么老，不是跳过了头，不用从头再找
                leapt.clear()
            break
        previous = signature
        if leapt is not None and events.can_leap(ages, now - upper_post):
            leapt.append(attempt)
            for _ in range(3):                 # 离原评论还早，先连着翻几屏再看
                bot.sh("input", "swipe", "540", "1840", "540", "490", "400")
                time.sleep(.35)
        if attempt + 1 < pages:
            _scroll(bot)
    return None


_NAMED = re.compile(r'^(?P<name>.+?)[，,]\s*(?:(?:互相关注|粉丝|已关注|朋友|作者)[，,]\s*)*'
                    r'(?:在评论中)?(?:提到(?:了)?你|评论了你(?:的(?:作品|视频|评论))?|回复了你(?:的评论)?|回复)(?=[\s:：，,]|$)')


def full_name(bot, summary):
    """昵称里带逗号的也要读全：「兔子套装，蛋仔,评论了你」是「兔子套装，蛋仔」，不是「兔子套装」。"""
    found = _NAMED.match(summary.strip())
    name = found['name'].strip() if found else bot.parse_msg(summary)[0]
    import douyin_video_page as video_page
    if video_page.ACTIVE[0]:
        return video_page.REAL_NAMES.get(name, name)
    return events._without_follow_tag(name)


def _inputs(root, bot):
    return [node for node in root.iter("node")
            if node.get("package") == bot.PKG and node.get("class") == "android.widget.EditText"]


def ready_editor(root, bot, summary):
    """回复框真的弹出来了。原评论页最底下那条灰的也写着「回复 @他」，那个不算。"""
    editor = reply_editor(root, bot, summary)
    if editor is not None and (editor.get("focused") == "true" or events.is_interaction_page(root, bot.PKG)):
        return editor
    return None


def close_stray(bot, root):
    """列表上还开着别人的回复框就先关掉，不然点下一个人时只会碰到它，后面一串都跟着失败。"""
    for _ in range(3):
        if not events.is_interaction_page(root, bot.PKG) or not _inputs(root, bot):
            break
        bot.back()
        for _ in range(3):                     # 等它真收起来再决定要不要再按，多按一下就退出这一页了
            time.sleep(1.1)
            root = events.sticker_hierarchy(bot)
            if not events.is_interaction_page(root, bot.PKG) or not _inputs(root, bot):
                break
    return root


def reply_editor(root, bot, summary):
    name = full_name(bot, summary)
    if not name:
        return None
    labels = {f"回复 @{name}", f"回复 @{name}：", f"回复 @{name}:"}
    candidates = [node for node in root.iter("node")
                  if node.get("package") == bot.PKG and node.get("class") == "android.widget.EditText"
                  and node.get("enabled") != "false"
                  and (node.get("text") in labels or node.get("content-desc") in labels)]
    if len(candidates) > 1:                    # 原评论页上下各有一个同名的框，光标在哪个就是哪个
        candidates = [node for node in candidates if node.get("focused") == "true"]
    return candidates[0] if len(candidates) == 1 else None


def _text_reply_button(root, bot, who, body):
    scopes = list(events.sticker_author_scopes(root, bot.PKG, who))
    content = events.comment_text_in_thread(root, who, body)
    if content is None:
        normalized = bot.body_norm(body)
        candidates = {box: node for _, scope, _ in scopes for node in scope.iter("node")
                      if normalized and node.get("text") and bot.body_norm(node.get("text")) == normalized
                      and len(box := events.bounds(node)) == 4}
        if len(candidates) != 1:
            return None
        content = next(iter(candidates.values()))
    if len(content_box := events.bounds(content)) != 4:
        return None
    for _, scope, _ in scopes:
        if not any(node is content for node in scope.iter("node")):
            continue
        buttons = {box: node for node in scope.iter("node")
                   if (node.get("text") or node.get("content-desc")) == "回复"
                   and node.get("package") == bot.PKG and node.get("enabled") != "false"
                   and len(box := events.bounds(node)) == 4 and box[2] > box[0]
                   and content_box[3] - 10 <= box[1] <= content_box[3] + 120}
        if len(buttons) == 1:
            return next(iter(buttons.values()))
    return None


def _opened(bot, summary, tries=4):
    """The editor can take a few seconds to appear; wait for it instead of looking once."""
    root = None
    for attempt in range(tries):
        time.sleep(1.2 if not attempt else .8)
        root = events.sticker_hierarchy(bot)
        if ready_editor(root, bot, summary) is not None:
            return root, True
    return root, False


def _button_in_view(bot, root, summary):
    """A row at the screen edge hides its own reply button, so bring it to the middle first."""
    for _ in range(3):
        row = events.interaction_row(bot, root, summary)
        button = events.interaction_reply_button(bot, row)
        if button is not None and events.bounds(button)[3] <= 2150:
            return root, row, button
        if row is None or len(box := events.bounds(row)) != 4 or 285 <= box[1] and box[3] <= 1930:
            return root, row, button
        _scroll(bot, center="newer" if box[1] < 285 else "older")
        moved = events.sticker_hierarchy(bot)
        if events.interaction_row(bot, moved, summary) is None:
            return moved, None, None
        root = moved
    return root, events.interaction_row(bot, root, summary), events.interaction_reply_button(
        bot, events.interaction_row(bot, root, summary))


def open_editor(bot, summary, *, media=False, leftover=None):
    """Open the exact row's editor. Fall back to the verified comment in its thread."""
    root = events.sticker_hierarchy(bot)
    if ready_editor(root, bot, summary) is not None:
        return root
    if not events.is_interaction_page(root, bot.PKG):
        return None
    root = close_stray(bot, root)
    root, row, button = _button_in_view(bot, root, summary)
    if row is None:
        return None
    if button is not None:
        events.click(bot, button, "打开已核对的评论回复框")
        root, ready = _opened(bot, summary)
        if ready:
            return root
        if leftover is not None and leftover(root):      # 是自己上次没发出去的草稿，清干净了再认一次人
            root, ready = _opened(bot, summary)
            if ready:
                return root
        if seen := _inputs(root, bot):
            print(f"  回复框没核对上，看到的是 {[node.get('text') or node.get('content-desc') for node in seen]}", flush=True)
            close_stray(bot, root)
            return None
        row = events.interaction_row(bot, root, summary) if events.is_interaction_page(root, bot.PKG) else None
    links = events.labeled(row, "tk0", bot.PKG) if row is not None else []
    if len(links) != 1:
        return None
    who, body = full_name(bot, summary), bot.parse_msg(summary)[1]
    events.click(bot, links[0], "打开原评论核对回复入口")
    time.sleep(2.1)
    thread = events.sticker_hierarchy(bot)
    if media:
        controls = events.sticker_thread_controls(thread, bot.PKG, who)
        button = controls[1] if controls else None
    else:
        button = _text_reply_button(thread, bot, who, body)
    if button is None:
        events.return_to_interactions(bot)
        return None
    events.click(bot, button, "打开原评论的回复框")
    root, ready = _opened(bot, summary)
    if ready:
        return root
    seen = [node.get("text") or node.get("content-desc") for node in root.iter("node")
            if node.get("class") == "android.widget.EditText"]
    print(f"  原评论里的回复框没核对上，看到的是 {seen}", flush=True)
    events.return_to_interactions(bot)          # 退回列表，别让这一批后面的人跟着断掉
    return None
