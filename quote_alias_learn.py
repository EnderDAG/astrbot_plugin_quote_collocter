"""quote_alias_learn.py — 群友俗名/外号学习（v2.15.0 → v3.4.1 优化）。

被动收集群消息 → 按新增消息游标低频触发 LLM 抽取「谁被这样叫」→ 多层校验后写入待确认候选表；
只有管理页人工确认后才写入别名表（confirmed），不会自动污染身份数据。
"""

from __future__ import annotations

import ast
import json
import re
import threading
import time
import unicodedata
from collections import deque

import quote_db
from astrbot.api import logger
from quote_identity import IDENTITY, IdentityStore

BUFFER_MAX = 160

BUFFER_TTL = 4 * 3600.0

MIN_MESSAGES = 24

DEFAULT_EVERY = 40

MIN_INTERVAL = 900.0

MAX_PER_RUN = 6

MAX_LINES = 60

CONTEXT_OVERLAP = 10

ALIAS_MIN_LEN = 2

ALIAS_MAX_LEN = 16

# v3.3.0：俗名必须在最近消息里至少字面出现 2 次，且模型置信度 >= 0.8 才写入候选
MIN_OCCURRENCES = 2

MIN_CONFIDENCE = 0.8

SKIP_PREFIXES = (
    "/",
    "！",
    "!",
    "语录投稿",
    "投稿权限",
    "戳戳冷却",
    "语录排行",
    "语录统计",
    "语录帮助",
    "年度报告",
)

# 独立出现时属于泛称、亲属称谓、群头衔或通用角色/梗词，不作为个人专属俗名入队
# （精确匹配归一化词，不影响「药学姐」「牧守叔叔」「王老师」等带前缀的真实外号）
GENERIC_ALIAS_WORDS = frozenset(
    {
        "宝宝",
        "宝贝",
        "宝子",
        "宝儿",
        "妈妈",
        "爸爸",
        "爹爹",
        "老爸",
        "老妈",
        "哥哥",
        "姐姐",
        "弟弟",
        "妹妹",
        "大哥",
        "大姐",
        "小哥",
        "小姐",
        "小姐姐",
        "小哥哥",
        "小弟",
        "小妹",
        "老大",
        "老板",
        "大佬",
        "大神",
        "大爷",
        "叔叔",
        "阿姨",
        "爷爷",
        "奶奶",
        "儿子",
        "女儿",
        "老婆",
        "老公",
        "媳妇",
        "对象",
        "朋友",
        "同学",
        "兄弟",
        "姐妹",
        "哥们",
        "闺蜜",
        "老师",
        "学长",
        "学姐",
        "学弟",
        "学妹",
        "群主",
        "管理",
        "管理员",
        "群管",
        "头衔",
        "专属头衔",
        "男娘",
        "伪娘",
        "本人",
        "自己",
        "大家",
        "各位",
        "群友",
        "有人",
        "某人",
        "你们",
        "我们",
        "他们",
        "她们",
        "人家",
        "狗东西",
        "笨蛋",
        "傻瓜",
        "变态",
        "好人",
        "坏人",
    }
)

TITLE_ALIAS_RE = re.compile(r"^(?:lv\s*\d+|群主|管理员|群管|专属头衔|头衔)", re.I)

_lock = threading.RLock()

_buffers: dict = {}

_last_run: dict = {}

_last_learned_seq: dict = {}

_seq_counter = 0

SYSTEM_PROMPT = (
    "你是群聊里的“称呼观察员”。从最近的群消息里找出群友的**专属俗名、外号、简称、谐音**，"
    "用来建立“外号 → 真人”的对照表。\n"
    "规则：\n"
    "1. 只输出有明确指向证据的专属称呼：原句里能明确看出大家这样称呼某一位特定群友（如“阿零今天又…”、“叫老张的那个”），"
    "可结合每行括号里的 `(提及 QQ号)` 辅助判断在叫谁。\n"
    "2. 严禁输出 @ 提及出来的群名片/昵称本身，也不要把某人已经拥有的当前昵称原样当成俗名。\n"
    "3. 严禁输出泛称、亲属称谓、通用称呼、角色词、口头禅或头衔"
    "（如：宝宝、妈妈、爸爸、老大、老板、大佬、老师、学姐、兄弟、男娘、群主、管理员等）。\n"
    "4. 严禁重复输出「已知俗名」清单中已存在的俗名，更绝不可把已知俗名错配给别人。\n"
    "5. 称呼本身要精炼（2-16 个字），不带标点和 @ 符号。\n"
    "6. target 优先直接填写对应群友的 QQ 号（如消息行首 `[123456]` 或成员清单里的 QQ 号）；"
    "若不确定指向谁就不要输出。宁缺毋滥。\n"
    "7. confidence 只填 0.8 及以上；没有把握或仅偶发调侃一次的称呼直接不要输出。\n"
    "只输出 JSON，不要解释："
    '{"aliases":[{"alias":"俗名","target":"QQ号或昵称","confidence":0.85,"evidence":"原句片段"}]}'
    '\n没有符合条件的就输出 {"aliases":[]}。最多 6 条。'
)


def _norm_text(text: str) -> str:
    return " ".join(str(text or "").split())


def _norm_search(text: str) -> str:
    return unicodedata.normalize("NFKC", _norm_text(text)).casefold()


def is_generic_alias(alias: str) -> bool:
    """过滤泛称、亲属词、头衔词、纯数字或过短噪声词。"""
    text = _norm_text(alias).strip("“”\"' @＠")
    if not text:
        return True
    if TITLE_ALIAS_RE.match(text):
        return True
    key = IdentityStore.name_key(text)
    if not key or len(key) < ALIAS_MIN_LEN:
        return True
    if key.isdigit():
        return True
    if key in GENERIC_ALIAS_WORDS or text in GENERIC_ALIAS_WORDS:
        return True
    return False


def _count_message_occurrences(lines: list, alias: str) -> tuple[int, int]:
    """统计别名在最近消息里出现的条数与独立发言人数（大小写/全半角归一化）。"""
    needle = _norm_search(alias)
    if not needle:
        return 0, 0
    total = 0
    speakers: set = set()
    for item in lines or []:
        text = _norm_search(item.get("text") if isinstance(item, dict) else item)
        if needle in text:
            total += 1
            if isinstance(item, dict):
                uid = str(item.get("uid") or "").strip()
                if uid:
                    speakers.add(uid)
    return total, len(speakers)


def _same_as_display_name(alias: str, display_name: str) -> bool:
    """归一化比较别名与目标当前展示名是否等价。"""
    left = IdentityStore.name_key(str(alias or "").strip("“”\"' "))
    right = IdentityStore.name_key(str(display_name or "").strip("“”\"' "))
    return bool(left and right and left == right)


def _same_as_known_name(alias: str, user_id: str, display_name: str = "") -> bool:
    """别名与目标当前展示名或历史群名片/QQ 昵称归一化等价时跳过。"""
    if _same_as_display_name(alias, display_name):
        return True
    alias_key = IdentityStore.name_key(str(alias or "").strip("“”\"' "))
    if not alias_key or not user_id:
        return False
    try:
        user = IDENTITY.get_user(user_id) or {}
    except Exception:
        return False
    for entry in user.get("names") or []:
        if not isinstance(entry, dict):
            continue
        if IdentityStore.name_key(entry.get("name") or "") == alias_key:
            return True
    return False


def record_message(
    group_id: str,
    user_id: str,
    display_name: str,
    text: str,
    mention_uids=None,
) -> None:
    """记录一条群消息到内存缓冲区（命令、纯 @ 无正文、超长文本会被跳过）。"""
    global _seq_counter
    gid = str(group_id or "").strip()
    uid = str(user_id or "").strip()
    if not gid or not uid:
        return
    body = _norm_text(text)
    if not body or len(body) < 2 or len(body) > 200:
        return
    if body.startswith(SKIP_PREFIXES):
        return
    name = str(display_name or "").strip()[:32] or f"群友{uid[-4:]}"
    mentions = [
        str(m).strip()
        for m in (mention_uids or [])
        if str(m).strip().isdigit() and str(m).strip() != uid
    ][:2]
    now = time.time()
    with _lock:
        _seq_counter += 1
        seq = _seq_counter
        buf = _buffers.get(gid)
        if buf is None:
            buf = deque(maxlen=BUFFER_MAX)
            _buffers[gid] = buf
        buf.append(
            {
                "seq": seq,
                "uid": uid,
                "name": name,
                "text": body,
                "mentions": mentions,
                "ts": now,
            }
        )
        while buf and now - float(buf[0]["ts"]) > BUFFER_TTL:
            buf.popleft()


def pending_messages(group_id: str) -> int:
    gid = str(group_id or "").strip()
    with _lock:
        buf = _buffers.get(gid)
        if not buf:
            return 0
        last_seq = int(_last_learned_seq.get(gid) or 0)
        return sum(1 for item in buf if int(item.get("seq") or 0) > last_seq)


def take_lines(group_id: str, limit: int = MAX_LINES, *, only_new: bool = False) -> list:
    gid = str(group_id or "").strip()
    cap = max(4, int(limit))
    with _lock:
        buf = _buffers.get(gid)
        if not buf:
            return []
        all_items = list(buf)
        if not only_new:
            return [dict(item) for item in all_items[-cap:]]
        last_seq = int(_last_learned_seq.get(gid) or 0)
        first_new = next(
            (idx for idx, item in enumerate(all_items) if int(item.get("seq") or 0) > last_seq),
            len(all_items),
        )
        if first_new >= len(all_items):
            return []
        start = max(0, first_new - CONTEXT_OVERLAP)
        return [dict(item) for item in all_items[start:][-cap:]]


def should_run(group_id: str, every: int = DEFAULT_EVERY) -> bool:
    gid = str(group_id or "").strip()
    if not gid:
        return False
    threshold = max(MIN_MESSAGES, int(every or DEFAULT_EVERY))
    with _lock:
        buf = _buffers.get(gid)
        if not buf:
            return False
        last_seq = int(_last_learned_seq.get(gid) or 0)
        new_count = sum(1 for item in buf if int(item.get("seq") or 0) > last_seq)
        last = float(_last_run.get(gid) or 0.0)
    if new_count < threshold:
        return False
    return (time.time() - last) >= MIN_INTERVAL


def _mark_ran(group_id: str, max_seq: int = 0) -> None:
    gid = str(group_id or "").strip()
    with _lock:
        _last_run[gid] = time.time()
        if max_seq > int(_last_learned_seq.get(gid) or 0):
            _last_learned_seq[gid] = int(max_seq)


def _provider_id(provider) -> str:
    meta = getattr(provider, "meta", None)
    if callable(meta):
        try:
            value = getattr(meta(), "id", "")
            if value:
                return str(value)
        except Exception:
            pass
    config = getattr(provider, "provider_config", None)
    if isinstance(config, dict) and config.get("id"):
        return str(config["id"])
    return ""


async def _chat_provider_id(context, umo: str = "") -> str:
    provider = None
    getter = getattr(context, "get_using_provider_async", None)
    try:
        if callable(getter):
            provider = await getter(umo or None)
        else:
            getter = getattr(context, "get_using_provider", None)
            if callable(getter):
                provider = getter(umo or None)
                if hasattr(provider, "__await__"):
                    provider = await provider
    except Exception:
        provider = None
    if provider is None:
        return ""
    return _provider_id(provider)


def _known_members(group_id: str, limit: int = 30) -> list:
    """返回本群活跃成员清单：[{uid, display_name}]，便于 LLM 直接输出 QQ 号。"""
    try:
        payload = IDENTITY.list_people("", group_id, 1, limit) or {}
    except Exception:
        return []
    items = payload.get("items") if isinstance(payload, dict) else []
    rows = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        uids = item.get("user_ids") or []
        uid = str(uids[0] or "").strip() if uids else ""
        name = str(item.get("display_name") or "").strip()[:24]
        if uid and name:
            rows.append(f"[{uid}] {name}")
    return rows[:limit]


def _known_aliases(group_id: str, limit: int = 40) -> list:
    """返回本群已确认的俗名对照表，避免模型重复抽取或把已知俗名错配给别人。"""
    gid = str(group_id or "").strip()
    try:
        rows = IDENTITY.aliases_for() or []
    except Exception:
        return []
    seen = set()
    pairs = []
    for entry in rows:
        if not isinstance(entry, dict):
            continue
        if not entry.get("confirmed", True):
            continue
        if str(entry.get("source") or "") not in ("manual", "learned", "merge"):
            continue
        egid = str(entry.get("group_id") or "").strip()
        if gid and egid and egid != gid:
            continue
        name = str(entry.get("name") or "").strip()
        uid = str(entry.get("user_id") or "").strip()
        key = IdentityStore.name_key(name)
        if not name or not uid or not key or key in seen:
            continue
        seen.add(key)
        pairs.append(f"{name}→[{uid}]")
        if len(pairs) >= limit:
            break
    return pairs


def _build_user_prompt(
    lines: list,
    known_members: list,
    known_aliases: list | None = None,
) -> str:
    rows = []
    for index, item in enumerate(lines, start=1):
        text = str(item.get("text") or "")[:120]
        uid = str(item.get("uid") or "").strip()
        name = str(item.get("name") or "群友").strip()
        prefix = f"[{uid}] {name}" if uid else name
        mentions = item.get("mentions") or []
        if mentions:
            prefix += f" (提及 {','.join(mentions)})"
        rows.append(f"{index}. {prefix}: {text}")
    parts = ["最近的群消息：", "\n".join(rows)]
    if known_members:
        parts.append("")
        parts.append("已知群成员（target 优先直接写方括号里的 QQ 号）：")
        parts.append("、".join(known_members))
    if known_aliases:
        parts.append("")
        parts.append("本群已归档俗名（无需重复输出，也绝不可错配给其他人）：")
        parts.append("、".join(known_aliases))
    parts.append("")
    parts.append(
        "请找出这些消息里新出现的群友专属俗名/外号，按上面的 JSON 格式输出。"
    )
    return "\n".join(parts)


def _response_text(response) -> str:
    value = getattr(response, "completion_text", None) or getattr(response, "text", None)
    if value:
        return str(value)
    if isinstance(response, dict):
        return str(response.get("completion_text") or response.get("text") or "")
    return str(response or "")


def _parse_payload(text: str) -> list:
    raw = str(text or "").strip()
    if not raw:
        return []
    candidates = [raw]
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except ValueError:
            try:
                payload = ast.literal_eval(candidate)
            except (ValueError, SyntaxError):
                continue
        if not isinstance(payload, dict):
            continue
        items = payload.get("aliases")
        if not isinstance(items, list):
            continue
        cleaned = []
        seen_keys = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            alias = _norm_text(item.get("alias"))
            target = _norm_text(item.get("target"))
            evidence = _norm_text(item.get("evidence"))[:120]
            alias = re.sub(r"[，。,.!！?？:：;；\"'“”‘’@＠\[\]()（）]", "", alias).strip()
            if not alias or len(alias) < ALIAS_MIN_LEN or len(alias) > ALIAS_MAX_LEN:
                continue
            if not target:
                continue
            dedupe_key = (IdentityStore.name_key(alias), target.lower())
            if not dedupe_key[0] or dedupe_key in seen_keys:
                continue
            seen_keys.add(dedupe_key)
            try:
                confidence = float(item.get("confidence") or 0.5)
            except (TypeError, ValueError):
                confidence = 0.5
            confidence = max(0.1, min(1.0, confidence))
            cleaned.append(
                {
                    "alias": alias,
                    "target": target[:32],
                    "evidence": evidence,
                    "confidence": confidence,
                }
            )
        return cleaned[:MAX_PER_RUN]
    return []


def _resolve_target(target: str, group_id: str, lines: list | None = None) -> dict:
    text = str(target or "").strip()
    if not text:
        return {}
    try:
        summaries = IDENTITY.summaries() or {}
    except Exception:
        summaries = {}
    # 1. 优先精确匹配 QQ 号
    digits = re.search(r"(?<!\d)(\d{5,12})(?!\d)", text)
    if digits:
        uid = digits.group(1)
        info = summaries.get(uid)
        if isinstance(info, dict) and info.get("person_id"):
            return {
                "user_id": uid,
                "person_id": info.get("person_id"),
                "display_name": info.get("display_name") or "",
                "matched_name": text,
            }
    # 2. 优先在本次对话窗口发言人里精确匹配昵称（避免跨群同名误配）
    target_key = IdentityStore.name_key(text)
    if target_key and lines:
        matched_uids = set()
        for item in lines:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("uid") or "").strip()
            if uid and IdentityStore.name_key(item.get("name") or "") == target_key:
                matched_uids.add(uid)
        if len(matched_uids) == 1:
            uid = next(iter(matched_uids))
            info = summaries.get(uid) or {}
            return {
                "user_id": uid,
                "person_id": info.get("person_id") or f"p_{uid}",
                "display_name": info.get("display_name") or text,
                "matched_name": text,
            }
    # 3. 按身份库检索（若结果首条明显领先才采纳，避免模糊误配）
    try:
        rows = IDENTITY.resolve_text_people(text, group_id, limit=3) or []
    except Exception:
        rows = []
    if rows:
        return rows[0]
    try:
        alias = IDENTITY.alias_lookup(text, group_id) or {}
    except Exception:
        alias = {}
    uid = str(alias.get("user_id") or "").strip()
    if uid:
        info = summaries.get(uid) or {}
        return {
            "user_id": uid,
            "person_id": info.get("person_id") or f"p_{uid}",
            "display_name": info.get("display_name") or "",
            "matched_name": text,
        }
    return {}


async def learn(
    context,
    group_id: str,
    *,
    every: int = DEFAULT_EVERY,
    force: bool = False,
    lines=None,
) -> dict:
    """跑一次俗名学习：返回 {added, parsed, used, skipped, reason, dropped_*}。"""
    gid = str(group_id or "").strip()
    if not gid:
        return {"skipped": True, "reason": "no_group"}
    if not force and not should_run(gid, every):
        return {"skipped": True, "reason": "not_due"}
    picked = (
        lines
        if isinstance(lines, list)
        else take_lines(gid, MAX_LINES, only_new=not force)
    )
    if len(picked) < 6:
        _mark_ran(gid)
        return {"skipped": True, "reason": "too_few_messages", "used": len(picked)}
    max_seq = max((int(item.get("seq") or 0) for item in picked if isinstance(item, dict)), default=0)
    provider_id = await _chat_provider_id(context, f"default:GroupMessage:{gid}")
    if not provider_id:
        return {"skipped": True, "reason": "no_provider", "used": len(picked)}
    prompt = _build_user_prompt(picked, _known_members(gid), _known_aliases(gid))
    try:
        response = await context.llm_generate(
            chat_provider_id=provider_id,
            prompt=prompt,
            system_prompt=SYSTEM_PROMPT,
            temperature=0.2,
            max_tokens=800,
        )
    except Exception as exc:
        logger.warning(f"[quote] 俗名学习模型调用失败：{exc}")
        _mark_ran(gid)
        return {"skipped": True, "reason": f"llm_error:{exc}", "used": len(picked)}
    items = _parse_payload(_response_text(response))
    added = 0
    kept = []
    dropped_occurrence = 0
    dropped_confidence = 0
    dropped_name = 0
    dropped_generic = 0
    dropped_existing = 0
    for item in items:
        alias_text = str(item.get("alias") or "").strip()
        if is_generic_alias(alias_text):
            dropped_generic += 1
            continue
        resolved = _resolve_target(item.get("target"), gid, picked)
        if not resolved:
            continue
        user_id = str(resolved.get("user_id") or "").strip()
        if not user_id:
            continue
        occurrences, _unique_speakers = _count_message_occurrences(picked, alias_text)
        if occurrences < MIN_OCCURRENCES:
            dropped_occurrence += 1
            continue
        try:
            confidence = float(item.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < MIN_CONFIDENCE:
            dropped_confidence += 1
            continue
        if _same_as_known_name(alias_text, user_id, resolved.get("display_name") or ""):
            dropped_name += 1
            continue
        try:
            cid = IDENTITY.alias_candidate_add(
                alias_text,
                user_id,
                gid,
                evidence=item.get("evidence") or "",
                confidence=confidence,
                occurrences=occurrences,
            )
        except Exception as exc:
            logger.debug(f"[quote] 写入俗名候选失败：{exc}")
            continue
        if cid:
            added += 1
            kept.append(
                {
                    "id": cid,
                    "alias": alias_text,
                    "target": resolved.get("display_name") or item.get("target"),
                    "confidence": confidence,
                    "occurrences": occurrences,
                }
            )
        else:
            dropped_existing += 1
    _mark_ran(gid, max_seq=max_seq)
    return {
        "added": added,
        "parsed": len(items),
        "used": len(picked),
        "dropped_occurrence": dropped_occurrence,
        "dropped_confidence": dropped_confidence,
        "dropped_name": dropped_name,
        "dropped_generic": dropped_generic,
        "dropped_existing": dropped_existing,
        "items": kept,
    }
