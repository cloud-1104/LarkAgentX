"""防止 AI 之间互相无限回复的确定性熔断保护。

不仅仅依赖提示词, 在消息进入 Agent 之前按规则拦截:
1. 识别对方 AI 特征(常见数字分身/AI 署名标识、自定义标记、机器人标志)。
2. 简短客套/确认回声拦截(我方刚回复不久, 对方只回「好的/收到/谢谢/不客气」等)。
3. 单会话单发送者连续 AI 交互轮数上限(默认 5 分钟内超过 3 轮触发冷却)。
4. 无署名双 AI 高频乒乓检测(即使对方关闭了 AI 署名, 短时间高频互回也会熔断)。
5. 单群多 AI 风暴保护(同一会话时间窗内总自动回复数封顶)。
6. 本人手动发消息后自动重置该会话的计数与冷却状态。
"""
import re
import time
from collections import deque

_COURTESY_EXACT = {
    '好的', '好', '好哒', '好滴', '收到', '收到啦', '收到谢谢', '谢谢', '谢谢你', '感谢', '多谢',
    '不客气', '不用谢', '没事', '没问题', '明白', '明白了', '了解', '知道了', '辛苦了', '辛苦',
    'ok', 'okay', 'got it', 'thanks', 'thank you', 'thx', 'np', 'sure', 'copy', 'roger',
    '👍', '👌', '🙏', '🤝', '✅', '😊', '😄',
}
_STRIP_PUNCT = re.compile(r'[\s,.!?;:~，。！？；：、~～—\-_()（）\[\]【】"\'‘’“”]+')
_SHORT_ASCII_MARKER = re.compile(r'^[a-z0-9]{1,4}$')
_PREFIXED_SHORT_ASCII_MARKER = re.compile(r'^[-_/\s]+[a-z0-9]{1,4}$')
_SIG_SEP = re.compile(r'(?:——|--)')
_TAIL_AI_KW = re.compile(
    r'(?:分身|助理|助手|机器人|🤖|(?<![a-z0-9])(?:ai|bot)(?![a-z0-9]))',
    re.I,
)
_BOT_TAG_END = re.compile(
    r'(?:^|[\s\-—_/|·•\[\(（【])([^\s\-—_/|·•\[\(（【\]\)）】]{0,20})([bB][oO][tT])[\]\)）】\s]*$'
)
_NON_BOT_WORDS = frozenset({'robot', 'abbot', 'turbot', 'sabot', 'cabot', 'talbot'})
_SENTENCE_PUNCT = re.compile(r'[？?！!。，,；;]')


def _match_marker(marker: str, content_low: str) -> bool:
    if _SHORT_ASCII_MARKER.match(marker):
        return bool(re.search(rf'(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])', content_low))
    if _PREFIXED_SHORT_ASCII_MARKER.match(marker):
        return bool(re.search(rf'{re.escape(marker)}(?![a-z0-9])', content_low))
    return marker in content_low


def _has_bot_tag_end(text: str, *, allow_bare_bot: bool = False, allow_plain_ascii_prefix: bool = False) -> bool:
    m = _BOT_TAG_END.search(text)
    if not m:
        return False
    prefix, bot_word = m.group(1), m.group(2)
    if (prefix + bot_word).lower() in _NON_BOT_WORDS:
        return False
    if not prefix:
        return allow_bare_bot
    if not prefix.isascii():
        return True
    if bot_word == 'Bot' or (bot_word == 'BOT' and not prefix.isupper()):
        return True
    return allow_plain_ascii_prefix


class LoopGuard:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._pair_replies = {}     # (chat_id, sender_id) -> deque[float]
        self._chat_replies = {}     # chat_id -> deque[float]
        self._pair_cooldown = {}    # (chat_id, sender_id) -> (until_ts, reason)
        self._chat_cooldown = {}    # chat_id -> (until_ts, reason)

    def _markers(self) -> list:
        markers = [str(m).strip().lower() for m in (self.cfg.get('anti_loop_ai_markers') or []) if str(m).strip()]
        sig = (self.cfg.get('reply_signature') or '').strip().lower()
        if sig and sig not in markers:
            markers.append(sig)
        return markers

    def is_likely_ai(self, msg: dict) -> bool:
        if msg.get('is_bot') or msg.get('sender_type') == 'bot':
            return True
        content = (msg.get('content') or '').strip()
        if not content:
            return False
        low = content.lower()
        for m in self._markers():
            if _match_marker(m, low):
                return True
        # 常见末尾署名形态: "—— xxx" / "-- xxx" 且含机器人/分身/AI/Bot 词样(带边界避免误伤 bottom/robot 等词)
        tail = content[-80:]
        seps = list(_SIG_SEP.finditer(tail))
        if seps:
            after_sep = tail[seps[-1].end():].strip()
            if after_sep and (
                _TAIL_AI_KW.search(after_sep)
                or _has_bot_tag_end(after_sep, allow_bare_bot=True, allow_plain_ascii_prefix=True)
            ):
                return True
        # 无分隔符的末尾独立 Bot 署名行: 如 "某人Bot"、"xxxBot"、"xxx-bot"、"小助手 bot"
        lines = [ln.strip() for ln in content.splitlines() if ln.strip()]
        if lines:
            last_line = lines[-1]
            if len(last_line) <= 32 and not _SENTENCE_PUNCT.search(last_line):
                is_multiline_sig = len(lines) >= 2
                is_single_token = not re.search(r'\s', last_line.strip('[]【】()（）'))
                allow_bare = (
                    (is_multiline_sig and len(last_line) <= 24)
                    or bool(re.search(r'[\-_—\[\(（【]\s*bot[\]\)）】\s]*$', last_line, re.I))
                )
                if _has_bot_tag_end(
                    last_line,
                    allow_bare_bot=allow_bare,
                    allow_plain_ascii_prefix=(is_multiline_sig and is_single_token and len(last_line) <= 24),
                ):
                    return True
        return False

    def _strip_signature(self, text: str) -> str:
        t = (text or '').strip()
        for sep in ('\n\n——', '\n——', '\n\n--', '\n--'):
            if sep in t:
                t = t.split(sep, 1)[0].strip()
        return t

    def is_courtesy_echo(self, text: str) -> bool:
        core = self._strip_signature(text)
        if not core or len(core) > 24:
            return False
        norm = _STRIP_PUNCT.sub('', core).lower()
        if not norm:
            return False
        return norm in _COURTESY_EXACT

    def _prune(self, q: deque, window: int, now: float):
        cutoff = now - window
        while q and q[0] < cutoff:
            q.popleft()

    def check(self, msg: dict, now: float = None) -> tuple:
        """返回 (allowed: bool, reason: str)。"""
        if not self.cfg.get('anti_loop_enabled', True):
            return True, ''
        now = float(now if now is not None else time.time())
        chat_id = str(msg.get('chat_id') or '')
        sender_id = str(msg.get('from_id') or '')
        if not chat_id or not sender_id:
            return True, ''

        window = max(30, int(self.cfg.get('anti_loop_window_seconds') or 300))
        max_turns = max(1, int(self.cfg.get('anti_loop_max_turns') or 3))
        cooldown = max(30, int(self.cfg.get('anti_loop_cooldown_seconds') or 600))
        chat_cap = max(2, int(self.cfg.get('anti_loop_chat_max_replies') or 12))
        pair = (chat_id, sender_id)

        # 1. 已处于冷却中
        cd_chat = self._chat_cooldown.get(chat_id)
        if cd_chat and now < cd_chat[0]:
            rem = int(cd_chat[0] - now)
            return False, f'{cd_chat[1]}（剩余冷却 {rem}s）'
        cd_pair = self._pair_cooldown.get(pair)
        if cd_pair and now < cd_pair[0]:
            rem = int(cd_pair[0] - now)
            return False, f'{cd_pair[1]}（剩余冷却 {rem}s）'

        pair_q = self._pair_replies.get(pair)
        if pair_q is not None:
            self._prune(pair_q, window, now)
        chat_q = self._chat_replies.get(chat_id)
        if chat_q is not None:
            self._prune(chat_q, window, now)

        likely_ai = self.is_likely_ai(msg)
        content = msg.get('content') or ''

        # 2. 我方刚回复不久(90s 内), 对方回简短客套话且疑似 AI 或已有来回
        last_reply_ts = pair_q[-1] if pair_q else (chat_q[-1] if chat_q else 0)
        if last_reply_ts and (now - last_reply_ts) <= 90 and self.is_courtesy_echo(content):
            if likely_ai or (pair_q and len(pair_q) >= 1):
                return False, '防 AI 互聊：拦截简短客套/确认消息，避免无意义来回寒暄'

        # 3. 明确疑似 AI 且连续交互轮次到达上限
        if likely_ai and pair_q and len(pair_q) >= max_turns:
            reason = f'防 AI 互聊熔断：{window // 60} 分钟内已与疑似 AI 对话 {len(pair_q)} 轮'
            self._pair_cooldown[pair] = (now + cooldown, reason)
            return False, reason

        # 4. 无署名双 AI 高频乒乓检测: 即使没有 AI 署名, 短时间密集一来一回也触发保护
        pingpong_limit = max_turns + 2
        if pair_q and len(pair_q) >= pingpong_limit:
            recent = list(pair_q)[-pingpong_limit:]
            span = recent[-1] - recent[0]
            if span <= pingpong_limit * 45:
                reason = f'防高频互聊熔断：{int(span)} 秒内与同一对象连续回复 {len(recent)} 次'
                self._pair_cooldown[pair] = (now + cooldown, reason)
                return False, reason

        # 5. 单群多 AI 风暴保护
        if chat_q and len(chat_q) >= chat_cap:
            reason = f'防群聊风暴熔断：{window // 60} 分钟内本会话已自动回复 {len(chat_q)} 次'
            self._chat_cooldown[chat_id] = (now + cooldown, reason)
            return False, reason

        return True, ''

    def record_reply(self, chat_id: str, sender_id: str = '', now: float = None):
        """当 Agent 成功发出一条回复后调用, 更新滑动窗口计数。"""
        now = float(now if now is not None else time.time())
        chat_id = str(chat_id or '')
        sender_id = str(sender_id or '')
        if not chat_id:
            return
        window = max(30, int(self.cfg.get('anti_loop_window_seconds') or 300))
        cq = self._chat_replies.setdefault(chat_id, deque())
        self._prune(cq, window, now)
        cq.append(now)
        if sender_id:
            pq = self._pair_replies.setdefault((chat_id, sender_id), deque())
            self._prune(pq, window, now)
            pq.append(now)

    def reset_chat(self, chat_id: str):
        """本人手动发消息或手动解除熔断后, 清空该会话的防循环计数与冷却。"""
        chat_id = str(chat_id or '')
        self._chat_replies.pop(chat_id, None)
        self._chat_cooldown.pop(chat_id, None)
        for pair in [k for k in self._pair_replies if k[0] == chat_id]:
            self._pair_replies.pop(pair, None)
        for pair in [k for k in self._pair_cooldown if k[0] == chat_id]:
            self._pair_cooldown.pop(pair, None)

    def active_blocks(self, now: float = None) -> list:
        """返回当前仍在冷却中的熔断列表, 供控制台展示和一键解除。"""
        now = float(now if now is not None else time.time())
        out = []
        for chat_id, (until, reason) in list(self._chat_cooldown.items()):
            if until > now:
                out.append({'scope': 'chat', 'chat_id': chat_id, 'sender_id': '', 'until': int(until), 'remaining_sec': int(until - now), 'reason': reason})
            else:
                self._chat_cooldown.pop(chat_id, None)
        for (chat_id, sender_id), (until, reason) in list(self._pair_cooldown.items()):
            if until > now:
                out.append({'scope': 'pair', 'chat_id': chat_id, 'sender_id': sender_id, 'until': int(until), 'remaining_sec': int(until - now), 'reason': reason})
            else:
                self._pair_cooldown.pop((chat_id, sender_id), None)
        return out
