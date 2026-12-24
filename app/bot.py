"""Telegram Bot 入口：按 chat_id 隔离对话历史，调用 Agent 无状态接口"""

import os
import re
import asyncio
import logging
import time
from weakref import WeakValueDictionary
from urllib.parse import urlparse, unquote

from cachetools import TTLCache
from telegram import Update, BotCommand
from telegram.error import BadRequest, RetryAfter
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    Defaults,
    MessageHandler,
    ContextTypes,
    filters,
)

from agent import memory, run_turn
from agent.config import load_config
from agent.context import model_history_item, user_history_item
from app import access_token_service
from common import model_settings
from common.db import init_db_pool, close_db_pool, get_conn, put_conn
from common.script_env import load_env

load_env()

logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(message)s",
    level=logging.INFO,
)
# At INFO, httpx writes the address of every request, which holds the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

SESSION_CACHE_MAX_CHATS = max(1, int(os.getenv("BOT_SESSION_MAX_CHATS", "5000")))
SESSION_CACHE_TTL_SEC = max(60, int(os.getenv("BOT_SESSION_TTL_SEC", "86400")))
RATE_TRACK_MAX_CHATS = max(100, int(os.getenv("BOT_RATE_TRACK_MAX_CHATS", str(SESSION_CACHE_MAX_CHATS))))

history_by_chat: TTLCache[int, list[dict]] = TTLCache(
    maxsize=SESSION_CACHE_MAX_CHATS,
    ttl=SESSION_CACHE_TTL_SEC,
)
history_limit_by_chat: TTLCache[int, int] = TTLCache(
    maxsize=SESSION_CACHE_MAX_CHATS,
    ttl=SESSION_CACHE_TTL_SEC,
)
request_times_by_chat: TTLCache[int, list[float]] = TTLCache(
    maxsize=RATE_TRACK_MAX_CHATS,
    ttl=SESSION_CACHE_TTL_SEC,
)

MAX_HISTORY_TURNS = 20  # Keep only recent turns to cap context growth.

# Turns of different chats run at once, those of one chat one after another.
turn_slots = asyncio.Semaphore(4)
turn_lock_by_chat: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


def _trim_history(history: list[dict], max_turns: int | None = None) -> list[dict]:
    """Trim history by max turns (default: MAX_HISTORY_TURNS)."""
    # 每轮 = user + model 各一条，共2条
    turns = max_turns if max_turns is not None else MAX_HISTORY_TURNS
    max_messages = max(1, turns) * 2
    if len(history) > max_messages:
        return history[-max_messages:]
    return history


def _rate_limit_window_sec() -> int:
    try:
        return max(1, int(os.getenv("BOT_RATE_WINDOW_SEC", "10")))
    except Exception:
        return 10


def _rate_limit_max_requests() -> int:
    try:
        return max(1, int(os.getenv("BOT_RATE_LIMIT", "3")))
    except Exception:
        return 3


def _auto_delete_seconds() -> int:
    try:
        return max(0, int(os.getenv("BOT_AUTO_DELETE_SEC", "30")))
    except Exception:
        return 30


def _send_retry_attempts() -> int:
    try:
        return max(0, min(5, int(os.getenv("BOT_SEND_RETRY_ATTEMPTS", "2"))))
    except Exception:
        return 2


def _send_retry_base_delay_sec() -> float:
    try:
        return max(0.1, float(os.getenv("BOT_SEND_RETRY_BASE_SEC", "0.8")))
    except Exception:
        return 0.8


def _consume_chat_rate_token(chat_id: int) -> tuple[bool, int]:
    """Return (allowed, retry_after_seconds)."""
    now = time.time()
    window = _rate_limit_window_sec()
    maximum = _rate_limit_max_requests()
    request_times = [t for t in request_times_by_chat.get(chat_id, []) if now - t < window]
    if len(request_times) >= maximum:
        retry_after = max(1, int(window - (now - request_times[0])) + 1)
        request_times_by_chat[chat_id] = request_times
        return False, retry_after
    request_times.append(now)
    request_times_by_chat[chat_id] = request_times
    return True, 0


def _parse_admin_ids() -> set[int]:
    admin_ids: set[int] = set()
    for part in re.split(r"[,\s]+", os.getenv("TELEGRAM_ADMIN_IDS", "")):
        try:
            admin_ids.add(int(part))
        except ValueError:
            continue
    return admin_ids


def _is_admin(update: Update) -> bool:
    user = update.effective_user
    if user is None:
        return False
    admin_ids = _parse_admin_ids()
    if not admin_ids:
        return False
    return int(user.id) in admin_ids


def _is_private_chat(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type == "private")


async def _require_admin(update: Update, command_name: str, private_only: bool = False) -> bool:
    if private_only and not _is_private_chat(update):
        await update.message.reply_text(f"{command_name} 仅支持私聊机器人使用。")
        return False
    if _is_admin(update):
        return True
    await update.message.reply_text(
        f"{command_name} 仅管理员可用。\n"
        "请在环境变量 TELEGRAM_ADMIN_IDS 中配置允许的 Telegram user_id。"
    )
    return False


def _schedule_delete_messages(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_ids: list[int], delay_sec: int):
    if delay_sec <= 0 or not message_ids:
        return

    async def _job():
        await asyncio.sleep(delay_sec)
        for message_id in message_ids:
            try:
                await context.bot.delete_message(chat_id=chat_id, message_id=message_id)
            except Exception:
                pass

    asyncio.create_task(_job())


import html as html_mod


_LINK_PATTERN = re.compile(r"\[([^\]]+)\]\((https?://[^\s<>\]\)\}`]+)\)|(https?://[^\s<>\]\)\}`]+)")


def _fallback_title_from_url(url: str) -> str:
    """A title made from the URL's last path segment, or its host when the path has none."""
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower().removeprefix("www.")
        last_segment = unquote(parsed.path.strip("/").split("/")[-1]).strip()
        title = re.sub(r"\.(html?|php)$", "", last_segment, flags=re.IGNORECASE)
        title = re.sub(r"[-_]+", " ", title).strip()
        if not title:
            return host or url
        return title if len(title) <= 80 else title[:77] + "..."
    except Exception:
        return url


def _render_anchor(url: str, text: str) -> str:
    return f'<a href="{html_mod.escape(url, quote=True)}">{html_mod.escape(text)}</a>'


def _render_link(match: re.Match[str], title_by_url: dict[str, str]) -> str:
    """The anchor for a markdown link or a bare URL; punctuation that ends a bare URL stays outside the anchor."""
    if match.group(1) is not None:
        return _render_anchor(match.group(2), match.group(1).strip())
    matched = match.group(3)
    url = matched.rstrip(".,;:!?")
    title = (title_by_url.get(url) or "").strip() or _fallback_title_from_url(url)
    return _render_anchor(url, title) + html_mod.escape(matched[len(url):])


def _escape_and_linkify(text: str, title_by_url: dict[str, str]) -> str:
    html_parts: list[str] = []
    cursor = 0
    for match in _LINK_PATTERN.finditer(text):
        html_parts.append(html_mod.escape(text[cursor:match.start()]))
        html_parts.append(_render_link(match, title_by_url))
        cursor = match.end()
    html_parts.append(html_mod.escape(text[cursor:]))
    return "".join(html_parts)


def _linkify_numeric_citations_html(html_text: str, url_by_citation: dict[str, str]) -> str:
    if not html_text or not url_by_citation:
        return html_text

    def link(match: re.Match[str]) -> str:
        url = url_by_citation.get(match.group(1))
        return _render_anchor(url, match.group(0)) if url else match.group(0)

    # With a capturing group, re.split puts the tags at the odd indexes.
    parts = re.split(r"(<[^>]+>)", html_text)
    for index in range(0, len(parts), 2):
        parts[index] = re.sub(r"\[(\d{1,3})\]", link, parts[index])
    return "".join(parts)


def _render_body_line(line: str, title_by_url: dict[str, str]) -> str:
    """Keep bold only for short segment-summary labels, plain text otherwise.

    Supported bold patterns:
    - **Summary**
    - **Summary**: detail
    - **Summary**：detail
    """
    # Telegram renders asterisk lists unreliably, so every markdown bullet becomes "-".
    line = re.sub(r"^(\s*)[\*\u2022]\s+", r"\1- ", line)

    label_match = re.match(r"^(\s*)\*\*(.+?)\*\*\s*$", line)
    if label_match:
        indent, label = label_match.groups()
        return f"{html_mod.escape(indent)}<b>{html_mod.escape(label)}</b>"

    prefix_match = re.match(r"^(\s*)\*\*(.+?)\*\*\s*([:：])\s*(.*)$", line)
    if prefix_match:
        indent, label, colon, detail = prefix_match.groups()
        prefix = f"{html_mod.escape(indent)}<b>{html_mod.escape(label)}</b>{html_mod.escape(colon)}"
        return f"{prefix} {_escape_and_linkify(detail, title_by_url)}" if detail else prefix

    plain = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
    plain = re.sub(r"`(https?://[^`]+)`", r"\1", plain)
    return _escape_and_linkify(plain, title_by_url)


def _render_line(line: str, title_by_url: dict[str, str]) -> str | None:
    """One answer line as HTML whose citations are not linked yet; None for a heading without text."""
    stripped = line.strip()
    if stripped.startswith("#"):
        title = re.sub(r"\*\*(.+?)\*\*", r"\1", stripped.lstrip("#").strip())
        return f"<b>{html_mod.escape(title)}</b>" if title else None
    return _render_body_line(line, title_by_url)


def _chunk_by_lines(text: str, max_len: int = 4096) -> list[str]:
    """Split text at line ends into chunks of at most max_len characters, so that no HTML tag is cut.

    A longer line is cut into pieces that are chunks of their own.
    """
    chunks: list[str] = []
    can_extend_last = False
    for line in text.split("\n"):
        if len(line) > max_len:
            chunks += [line[start:start + max_len] for start in range(0, len(line), max_len)]
            can_extend_last = False
        elif can_extend_last and len(chunks[-1]) + 1 + len(line) <= max_len:
            chunks[-1] += "\n" + line
        else:
            chunks.append(line)
            can_extend_last = True
    return chunks


def _format_for_telegram(text: str, sources=()) -> str:
    """Convert the answer's markdown to Telegram HTML.

    - # / ## / ### headings become <b>bold</b> lines
    - **bold** in the body loses its asterisks, except for segment-summary labels
    - each [n] links to its source, and the source lines follow the text
    - everything else is HTML-escaped, so that Telegram can parse it
    """
    url_by_citation = {str(s.n): s.url for s in sources}
    title_by_url = {s.url: s.title for s in sources}
    html_lines = []
    for line in text.split("\n"):
        html_line = _render_line(line, title_by_url)
        if html_line is not None:
            html_lines.append(_linkify_numeric_citations_html(html_line, url_by_citation))
    if sources:
        html_lines += ["", "<b>来源</b>"]
        html_lines += [f"- [{s.n}] {_render_anchor(s.url, s.title)}" for s in sources]
    return "\n".join(html_lines)


async def _reply_text_with_retry(message, text: str, parse_mode: str | None = None):
    """Reply with text, retrying a failed send with exponential backoff; the last failure propagates."""
    retries = _send_retry_attempts()
    base_delay = _send_retry_base_delay_sec()
    send_options = {"disable_web_page_preview": True}
    if parse_mode:
        send_options["parse_mode"] = parse_mode
    for attempt in range(retries):
        try:
            return await message.reply_text(text, **send_options)
        except BadRequest:
            # Telegram turned the message itself down, as it does markup it cannot parse; resending changes nothing.
            raise
        except Exception as e:
            wait_sec = min(e.retry_after, 60) if isinstance(e, RetryAfter) else base_delay * (2 ** attempt)
            logger.warning(
                f"Message send failed (attempt {attempt + 1}/{retries + 1}), retry in {wait_sec:.1f}s: {e}"
            )
            await asyncio.sleep(wait_sec)
    return await message.reply_text(text, **send_options)


async def _send_reply(message, answer):
    """Send agent output as Telegram-friendly HTML."""
    formatted = _format_for_telegram(answer.text, answer.sources)
    chunks = _chunk_by_lines(formatted, 4096)
    for chunk in chunks:
        try:
            await _reply_text_with_retry(message, chunk, parse_mode="HTML")
        except Exception:
            # HTML 解析失败时回退纯文本（去除标签）
            plain = re.sub(r"<[^>]+>", "", chunk)
            plain = html_mod.unescape(plain)
            await _reply_text_with_retry(message, plain, parse_mode=None)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    history_by_chat[chat_id] = []
    await update.message.reply_text(
        "你好！我是 TechNews 智能分析助手。\n"
        "发送任意问题开始对话。\n"
        "输入 /menu 查看可用命令。"
    )


async def clear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    history_by_chat[chat_id] = []
    await update.message.reply_text("对话历史已清空，可以重新开始。")


def _extract_command_arg(text: str) -> str:
    if not text:
        return ""
    parts = text.strip().split(maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "可用命令：\n"
        "/start - 开始并重置当前会话\n"
        "/menu - 查看命令菜单\n"
        "/whoami - 查看当前 Telegram 身份\n"
        "/status - 查看机器人状态（管理员）\n"
        "/settings - 查看或修改当前设置（管理员）\n"
        "/quota <token> - 查询 API Token 配额（管理员）\n"
        "/follow <检索词> - 添加关注项\n"
        "/unfollow <序号> - 删除关注项\n"
        "/follows - 查看关注项\n"
        "/clear - 清空对话历史\n"
        "/help - 查看帮助"
    )


def _user_key(update: Update) -> str:
    return "tg:" + str(update.effective_chat.id)


def _render_follow_list(follows: list[memory.Follow]) -> str:
    if not follows:
        return "还没有关注项。用 /follow <检索词> 添加。"
    lines = ["关注项："]
    lines.extend(f"{i}. {follow.query}" for i, follow in enumerate(follows, 1))
    return "\n".join(lines)


async def follow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = _extract_command_arg(update.message.text or "")
    if not query:
        await update.message.reply_text("用法：/follow <检索词>")
        return
    try:
        follow = await asyncio.to_thread(memory.add_follow, _user_key(update), query)
    except memory.FollowLimitError:
        await update.message.reply_text(f"关注项已达上限 {memory.MAX_FOLLOWS} 个，请先用 /unfollow 删除。")
        return
    except ValueError:
        await update.message.reply_text("关注项过长，请控制在 200 字以内。")
        return
    except Exception as e:
        logger.error(f"添加关注项失败: {e}")
        await update.message.reply_text("添加关注项失败，请稍后重试。")
        return
    await update.message.reply_text(f"已关注：{follow.query}")


async def unfollow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    arg = _extract_command_arg(update.message.text or "")
    try:
        index = int(arg)
    except ValueError:
        await update.message.reply_text("用法：/unfollow <序号>，序号见 /follows")
        return
    user_key = _user_key(update)
    try:
        follows = await asyncio.to_thread(memory.list_follows, user_key, memory.MAX_FOLLOWS)
    except Exception as e:
        logger.error(f"读取关注项失败: {e}")
        await update.message.reply_text("读取关注项失败，请稍后重试。")
        return
    if not 1 <= index <= len(follows):
        await update.message.reply_text("序号不存在。\n" + _render_follow_list(follows))
        return
    follow = follows[index - 1]
    try:
        await asyncio.to_thread(memory.remove_follow, user_key, follow.follow_id)
    except Exception as e:
        logger.error(f"删除关注项失败: {e}")
        await update.message.reply_text("删除关注项失败，请稍后重试。")
        return
    await update.message.reply_text(f"已取消关注：{follow.query}")


async def follows_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        follows = await asyncio.to_thread(memory.list_follows, _user_key(update), memory.MAX_FOLLOWS)
    except Exception as e:
        logger.error(f"读取关注项失败: {e}")
        await update.message.reply_text("读取关注项失败，请稍后重试。")
        return
    await update.message.reply_text(_render_follow_list(follows))


async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat = update.effective_chat
    user_id = user.id if user else 0
    username = f"@{user.username}" if (user and user.username) else "(none)"
    chat_type = chat.type if chat else "(unknown)"
    admin_text = "yes" if _is_admin(update) else "no"
    await update.message.reply_text(
        "身份信息：\n"
        f"- user_id: {user_id}\n"
        f"- username: {username}\n"
        f"- chat_type: {chat_type}\n"
        f"- is_admin: {admin_text}"
    )


def _format_model(use: str) -> str:
    spec = model_settings.get(use)
    temperature = "默认" if spec.temperature is None else spec.temperature
    return f"{spec.provider} / {spec.model}，temperature {temperature}"


_SETTINGS_USAGE = (
    "用法：\n"
    "/settings                    查看当前设置\n"
    "/settings history <1-100>    设置历史轮数上限"
)


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update, "/settings", private_only=True):
        return
    chat_id = update.effective_chat.id
    arg = _extract_command_arg(update.message.text or "")
    if not arg:
        history_limit = history_limit_by_chat.get(chat_id, MAX_HISTORY_TURNS)
        await update.message.reply_text(
            "当前设置：\n"
            f"- 运行时: Custom LangGraph Agent\n"
            f"- 取证步数上限: {load_config().max_steps}\n"
            f"- 取证模型: {_format_model('gather')}\n"
            f"- 综合模型: {_format_model('final')}\n"
            f"- 当前 chat 历史轮数上限: {history_limit}\n"
            f"- 默认历史轮数上限: {MAX_HISTORY_TURNS}\n"
            "- 消息格式: HTML（仅标题/分段综述加粗）\n\n"
            + _SETTINGS_USAGE
        )
        return

    name, *values = arg.split()
    if name.lower() == "history":
        await _history_setting_cmd(update, chat_id, values)
        return
    await update.message.reply_text("不支持的设置项。\n" + _SETTINGS_USAGE)


async def _history_setting_cmd(update: Update, chat_id: int, values: list[str]) -> None:
    if not values:
        await update.message.reply_text("参数错误。\n" + _SETTINGS_USAGE)
        return
    try:
        requested_turns = int(values[0])
    except Exception:
        await update.message.reply_text("history 需为整数。\n" + _SETTINGS_USAGE)
        return
    max_turns = max(1, min(100, requested_turns))
    history_limit_by_chat[chat_id] = max_turns
    history_by_chat[chat_id] = _trim_history(history_by_chat.get(chat_id, []), max_turns=max_turns)
    await update.message.reply_text(f"已更新：当前 chat history = {max_turns}")


async def quota_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update, "/quota", private_only=True):
        return
    chat_id = update.effective_chat.id
    token = _extract_command_arg(update.message.text or "")
    if not token:
        msg = await update.message.reply_text(
            "用法：/quota <token>\n"
            "示例：/quota abcdef123456"
        )
        _schedule_delete_messages(
            context,
            chat_id,
            [update.message.message_id, msg.message_id],
            _auto_delete_seconds(),
        )
        return

    try:
        info = access_token_service.find_quota(token)
        if info is None:
            msg = await update.message.reply_text("未找到该 token，请检查后重试。")
            _schedule_delete_messages(
                context,
                chat_id,
                [update.message.message_id, msg.message_id],
                _auto_delete_seconds(),
            )
            return

        msg = await update.message.reply_text(
            "配额信息：\n"
            f"- 总配额: {info.quota}\n"
            f"- 已使用: {info.used}\n"
            f"- 剩余: {info.remaining}\n"
            f"- 状态: {info.status}"
        )
        _schedule_delete_messages(
            context,
            chat_id,
            [update.message.message_id, msg.message_id],
            _auto_delete_seconds(),
        )
    except Exception as e:
        logger.error(f"查询配额失败: {e}")
        msg = await update.message.reply_text("查询配额失败，请稍后重试。")
        _schedule_delete_messages(
            context,
            chat_id,
            [update.message.message_id, msg.message_id],
            _auto_delete_seconds(),
        )


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await _require_admin(update, "/status", private_only=True):
        return

    active_sessions = sum(1 for h in history_by_chat.values() if h)
    total_sessions = len(history_by_chat)
    override_count = len(history_limit_by_chat)
    window = _rate_limit_window_sec()
    limit = _rate_limit_max_requests()

    db_ok = False
    db_err = ""
    conn = None
    try:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()
        db_ok = True
    except Exception as e:
        db_err = str(e)
    finally:
        if conn is not None:
            put_conn(conn)

    lines = [
        "系统状态：",
        "- runtime: Custom LangGraph Agent",
        f"- max_steps: {load_config().max_steps}",
        f"- gather_model: {_format_model('gather')}",
        f"- final_model: {_format_model('final')}",
        f"- db: {'ok' if db_ok else 'error'}",
        f"- sessions(active/total): {active_sessions}/{total_sessions}",
        f"- chat_history_overrides: {override_count}",
        f"- rate_limit: {limit} req / {window}s",
    ]
    if db_err:
        lines.append(f"- db_error: {db_err[:120]}")
    await update.message.reply_text("\n".join(lines))


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await menu(update, context)


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user_text = (update.message.text or "").strip()
    if not user_text:
        return

    is_allowed, retry_after = _consume_chat_rate_token(chat_id)
    if not is_allowed:
        await _reply_text_with_retry(update.message, f"请求过于频繁，请在 {retry_after} 秒后重试。")
        return

    if chat_id not in history_by_chat:
        history_by_chat[chat_id] = []
    placeholder = await _reply_text_with_retry(update.message, "正在分析，请稍后")
    lock = turn_lock_by_chat.setdefault(chat_id, asyncio.Lock())
    try:
        async with lock, turn_slots:
            await _answer_in_place_of(placeholder, update, user_text)
    except Exception as e:
        logger.error(f"[chat_id={chat_id}] message handling error: {e}")
        await _replace_placeholder(placeholder, update.message, "抱歉，系统暂时不可用，请稍后重试。")


async def _answer_in_place_of(placeholder, update: Update, user_text: str) -> None:
    """Run the turn, keep it in the chat's history and send the answer in place of the placeholder."""
    chat_id = update.effective_chat.id
    history = history_by_chat[chat_id]
    answer = await asyncio.to_thread(run_turn, user_text, history, channel="telegram", user_key=_user_key(update))
    if answer.status == "error":
        await _replace_placeholder(placeholder, update.message, answer.text)
        return

    await _send_reply(update.message, answer)
    # /clear and /start put a new list in place while the turn runs.
    if history_by_chat.get(chat_id) is history:
        history.append(user_history_item(user_text))
        history.append(model_history_item(answer))
        history_limit = history_limit_by_chat.get(chat_id, MAX_HISTORY_TURNS)
        history_by_chat[chat_id] = _trim_history(history, max_turns=history_limit)
    try:
        await placeholder.delete()
    except Exception:
        pass
    if answer.status == "answered":
        await asyncio.to_thread(memory.record_turn, _user_key(update), answer)


async def _replace_placeholder(placeholder, message, text: str) -> None:
    """Edit the placeholder to text, or reply with text when the edit fails."""
    try:
        await placeholder.edit_text(text)
    except Exception:
        await _reply_text_with_retry(message, text)


async def _post_shutdown(app) -> None:
    """ApplicationBuilder post_shutdown 回调，优雅关闭数据库连接池。"""
    close_db_pool()
    logger.info("数据库连接池已关闭")


async def _post_init(app) -> None:
    """Initialize Telegram slash-command menu."""
    commands = [
        BotCommand("start", "开始并重置会话"),
        BotCommand("menu", "查看命令菜单"),
        BotCommand("whoami", "查看当前身份"),
        BotCommand("status", "查看系统状态(管理员)"),
        BotCommand("settings", "查看或修改当前设置"),
        BotCommand("quota", "查询 token 配额(管理员)"),
        BotCommand("follow", "添加关注项"),
        BotCommand("unfollow", "删除关注项"),
        BotCommand("follows", "查看关注项"),
        BotCommand("clear", "清空对话历史"),
        BotCommand("help", "帮助"),
    ]
    try:
        await app.bot.set_my_commands(commands)
    except Exception as e:
        logger.warning(f"设置 Telegram 命令菜单失败: {e}")


def main():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN 环境变量未设置")

    init_db_pool()
    logger.info("数据库连接池已初始化")

    app = (
        ApplicationBuilder()
        .token(token)
        # A question deleted before its answer must not make the answer fail.
        .defaults(Defaults(allow_sending_without_reply=True))
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(CommandHandler("quota", quota_cmd))
    app.add_handler(CommandHandler("follow", follow_cmd, block=False))
    app.add_handler(CommandHandler("unfollow", unfollow_cmd))
    app.add_handler(CommandHandler("follows", follows_cmd))
    app.add_handler(CommandHandler("clear", clear))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message, block=False))

    logger.info("启动中")
    app.run_polling()


if __name__ == "__main__":
    main()
