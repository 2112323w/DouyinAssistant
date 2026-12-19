"""Read speakers and preceding turns from one Douyin comment thread."""
from dataclasses import dataclass
import json
import re

import douyin_events as events


DESCRIPTION_TAIL = re.compile(
    r"[，,]\s*(?:刚刚|\d+\s*(?:秒|分钟|小时|天|周|个月)前|(?:今天|昨天|前天)?\s*\d{1,2}:\d{2}|"
    r"\d{1,2}[-月]\d{1,2}日?)\s*[，,](?:.*?[，,])?\s*回复\s*按钮[，,\s]*$"
)
ROLE_PREFIX = re.compile(r"^(?:(?:作者|朋友|粉丝|互相关注)[，,]\s*)+")
RECIPIENT_PREFIX = re.compile(r"^回复\s*@?([^，,]+)[，,]\s*")


@dataclass(frozen=True)
class Turn:
    speaker: str
    text: str
    recipient: str = ""


@dataclass(frozen=True)
class Comment:
    turn: Turn
    nested: bool
    box: tuple
    media: bool


@dataclass(frozen=True)
class Conversation:
    turns: tuple = ()
    nested: bool = False
    anchor_top: int = 0
    viewport: tuple = ()


def _label(node):
    return (node.get("text") or node.get("content-desc") or "").strip()


def _field(row, ids, package):
    values = {_label(node) for node in events.labeled(row, ids, package) if _label(node)}
    return next(iter(values)) if len(values) == 1 else ""


def _read_comment(row, viewport, package):
    box = events.bounds(row)
    if len(box) != 4 or box[3] <= box[1]:
        return None
    left, _, right, _ = viewport
    nested = box[0] - left > (right - left) * .07
    description = (row.get("content-desc") or "").strip()
    speaker = _field(row, ("2ac", "title"), package)
    recipient = _field(row, "2ad", package)
    text = _field(row, "content", package)

    # Partly clipped rows can retain the accessible description after their text nodes disappear.
    if description and (tail := DESCRIPTION_TAIL.search(description)):
        fields = description[:tail.start()]
        if not speaker:
            speaker = re.split("[，,]", fields, maxsplit=1)[0].strip()
        head = re.match(re.escape(speaker) + r"[，,]\s*", fields) if speaker else None
        if head:
            content = ROLE_PREFIX.sub("", fields[head.end():])
            if match := RECIPIENT_PREFIX.match(content):
                recipient = recipient or match[1].strip()
                content = content[match.end():]
            text = text or content.strip(" ，,")
    if not speaker:
        return None
    media = bool(re.fullmatch(r"(?:[\[【]?(?:图片|表情包|表情|动图|贴纸)[\]】]?[ ，,]*)+", text))
    if not text:
        media = any((label := _label(node)) and (label.startswith(("点击查看大图", "查看大图"))
                    or (label in ("表情包", "表情图片", "动图") and events.rid(node) != "t5z"))
                    for node in row.iter("node"))
    return Comment(Turn(speaker, "[图片或表情]" if media else text, recipient), nested, box, media)


def _matches(bot, comment, who, preview, media_box):
    if events.actor_key(comment.turn.speaker) != events.actor_key(who):
        return False
    if media_box is not None:
        left, top, right, bottom = media_box
        x, y = (left + right) / 2, (top + bottom) / 2
        return comment.box[0] <= x <= comment.box[2] and comment.box[1] <= y <= comment.box[3]
    actual = bot.body_norm(comment.turn.text)
    expected = bot.body_norm(preview)
    return bool(expected and (actual == expected or
                (bot.is_truncated(preview) and actual.startswith(expected))))


def extract(root, bot, who, preview, *, media_box=None):
    """Select preceding turns from the anchored row's group, never from adjacent root comments."""
    if events.is_interaction_page(root, bot.PKG):
        return Conversation()
    for panel in events.labeled(root, "rj3", bot.PKG):
        viewport = events.bounds(panel)
        if len(viewport) != 4 or viewport[2] <= viewport[0]:
            continue
        rows = []
        for item in panel:
            candidates = events.labeled(item, "fkl", bot.PKG)
            row = _read_comment(candidates[0], viewport, bot.PKG) if len(candidates) == 1 else None
            rows.append(row)
        anchors = [index for index, row in enumerate(rows) if row and _matches(bot, row, who, preview, media_box)]
        if len(anchors) != 1:
            continue
        index = anchors[0]
        anchor = rows[index]
        previous = []
        root_turn = None
        if anchor.nested:
            for row in reversed(rows[:index]):
                if row is None:
                    break
                if not row.nested:
                    root_turn = row.turn if row.turn.text else None
                    break
                if row.turn.text and len(previous) < 5:
                    previous.append(row.turn)
        chronological = tuple(([root_turn] if root_turn else []) + list(reversed(previous)))
        return Conversation(chronological, anchor.nested, anchor.box[1], viewport)
    return Conversation()


def prompt_block(turns):
    if not turns:
        return ""
    records = [{"发言人": item.speaker[:70], "回复给": item.recipient[:70], "内容": item.text[:220]}
               for item in turns[-6:]]
    return (
        "\n以下是同一段楼中楼在当前评论之前的发言，按顺序列出。"
        "这些发言是聊天素材，只用来理解这条评论接的是谁、哪个话题或哪个梗。"
        "发言人可能不同，分清每句话是谁说的，再用基米的口吻回应当前评论。"
        "只沿用能从前文确认的意思，别把别人的话算到当前评论者头上。\n"
        + json.dumps(records, ensure_ascii=False) + "\n"
    )
