"""quote_temp_pool.py — 按小时发言活跃度加权的临时语录池（v3.6.0）。

以每小时为统计区间，记录群内每位群友的发言频率（按 person_id 合并多 QQ 账号），
使用亚线性平滑权重（freq ** 0.75，防刷屏）作为基准，按 80% 活跃人物权重 + 20% 全库探索保底
从本群语录池中抽取语录组成临时语录池，使随机语录（/语录、/抽语录、戳一戳）更贴合当前群聊语境，
同时为 AI 语义召回提供有界软加权（不屏蔽任何人物）。
"""

from __future__ import annotations

import math
import random
import time

import quote_db
import quote_rating
from quote_core import (
    META,
    group_dir,
    list_image_files,
    load_settings,
    quote_subject_user_ids,
)
from quote_identity import IDENTITY

SMOOTH_EXPONENT = 0.75
MIN_CURRENT_HOUR_MSGS = 3
STALE_REFRESH_SECONDS = 300.0
STALE_MSG_DELTA = 8
AI_SOFT_BOOST_MAX = 0.06
PREVIEW_LIMIT = 40


def hour_bucket_for(ts: float | None = None) -> int:
    now = float(ts) if ts is not None else time.time()
    return int(now // 3600)


def window_label_for(bucket: int, using_prev: bool = False) -> str:
    start_ts = int(bucket) * 3600
    end_ts = start_ts + 3600
    st = time.localtime(start_ts)
    et = time.localtime(end_ts)
    label = f"{st.tm_hour:02d}:00–{et.tm_hour:02d}:00"
    if using_prev:
        label += "（承接上小时）"
    return label


def record_message(group_id: str, user_id: str, ts: float | None = None) -> int:
    """记录群内一条正常发言的小时计数（轻量 SQLite UPSERT）。"""
    return quote_db.record_hourly_activity(group_id, user_id, ts=ts, delta=1)


def _eligible_names(group_id: str, allow_restricted: bool) -> list[str]:
    if allow_restricted:
        try:
            return [str(item.get("name") or "") for item in list_image_files(group_id) if item.get("name")]
        except Exception:
            return []
    try:
        return [str(n) for n in quote_rating.public_names_sync(group_id) if n]
    except Exception:
        return []


def _select_activity_rows(group_id: str, now: float) -> tuple[int, bool, list[dict]]:
    """选择本小时活跃数据；整点刚过发言不足阈值时无缝承接上一小时。"""
    cur_bucket = hour_bucket_for(now)
    cur_rows = quote_db.load_hourly_activity(group_id, cur_bucket)
    cur_total = sum(int(r.get("msg_count") or 0) for r in cur_rows)
    if cur_total >= MIN_CURRENT_HOUR_MSGS:
        return cur_bucket, False, cur_rows
    prev_bucket = cur_bucket - 1
    prev_rows = quote_db.load_hourly_activity(group_id, prev_bucket)
    prev_total = sum(int(r.get("msg_count") or 0) for r in prev_rows)
    if prev_total > cur_total:
        return prev_bucket, True, prev_rows
    return cur_bucket, False, cur_rows


def _allocate_quotas(
    weights: list[dict], target_slots: int
) -> dict[str, int]:
    """最大余数法（Hamilton）按权重分配各活跃人物配额，受限于各自可用语录数并自动溢出重分配。"""
    quotas = {w["person_id"]: 0 for w in weights}
    if target_slots <= 0 or not weights:
        return quotas
    remaining = int(target_slots)
    caps = {w["person_id"]: int(w["eligible_quotes"]) for w in weights}
    active = [w for w in weights if caps[w["person_id"]] > 0]
    while remaining > 0 and active:
        w_sum = sum(float(w["raw_weight"]) for w in active)
        if w_sum <= 0:
            break
        round_budget = remaining
        remainders = []
        for w in active:
            pid = w["person_id"]
            share = round_budget * (float(w["raw_weight"]) / w_sum)
            cap_left = caps[pid] - quotas[pid]
            base = min(cap_left, int(math.floor(share)))
            quotas[pid] += base
            remaining -= base
            if quotas[pid] < caps[pid]:
                remainders.append((share - base, float(w["raw_weight"]), pid))
        if remaining > 0 and remainders:
            remainders.sort(key=lambda t: (-t[0], -t[1], t[2]))
            progress = 0
            for _rem, _rw, pid in remainders:
                if remaining <= 0:
                    break
                if quotas[pid] < caps[pid]:
                    quotas[pid] += 1
                    remaining -= 1
                    progress += 1
            if progress == 0:
                break
        elif remaining > 0:
            break
        active = [w for w in active if quotas[w["person_id"]] < caps[w["person_id"]]]
    return quotas


def build_pool_sync(
    group_id: str,
    *,
    now: float | None = None,
    persist: bool = True,
    rng: random.Random | None = None,
) -> dict:
    """按当前小时（或承接上一小时）的群友发言频率权重重建本群临时语录池。"""
    gid = str(group_id or "").strip()
    now_ts = float(now) if now is not None else time.time()
    cur_bucket = hour_bucket_for(now_ts)
    settings = load_settings(gid)
    enabled = bool(settings.get("temp_pool_enabled", True))
    pool_size = max(5, min(200, int(settings.get("temp_pool_size", 30) or 30)))
    active_ratio = max(0.0, min(1.0, float(settings.get("temp_pool_active_ratio", 0.8))))
    allow_restricted = bool(settings.get("allow_restricted", False))

    eligible = _eligible_names(gid, allow_restricted)
    eligible_set = set(eligible)
    effective_size = min(pool_size, len(eligible))

    try:
        meta_items = META.load(gid).get("items") or {}
    except Exception:
        meta_items = {}
    try:
        summaries = IDENTITY.summaries()
    except Exception:
        summaries = {}

    # 1. 建立 person_id -> 可用语录列表 索引（完整兼容多人归属语录）
    quotes_by_person: dict[str, list[str]] = {}
    person_info: dict[str, dict] = {}
    for uid, row in summaries.items():
        if not isinstance(row, dict):
            continue
        pid = str(row.get("person_id") or uid)
        if pid not in person_info:
            person_info[pid] = {
                "person_id": pid,
                "pid": str(row.get("pid") or ""),
                "display_name": str(row.get("display_name") or uid),
                "avatar_sha": str(row.get("avatar_sha") or ""),
            }
    for name in eligible:
        info = meta_items.get(name) if isinstance(meta_items, dict) else None
        uids = quote_subject_user_ids(info) if isinstance(info, dict) else []
        seen_pids: set[str] = set()
        for uid in uids:
            row = summaries.get(uid) or {}
            pid = str(row.get("person_id") or uid)
            if not pid or pid in seen_pids:
                continue
            seen_pids.add(pid)
            quotes_by_person.setdefault(pid, []).append(name)
            if pid not in person_info:
                person_info[pid] = {
                    "person_id": pid,
                    "pid": str(row.get("pid") or ""),
                    "display_name": str(row.get("display_name") or uid),
                    "avatar_sha": str(row.get("avatar_sha") or ""),
                }

    # 2. 按小时区间汇总发言频率（合并同一人的多个 QQ）
    source_bucket, using_prev, activity_rows = _select_activity_rows(gid, now_ts)
    total_messages = sum(int(r.get("msg_count") or 0) for r in activity_rows)
    person_msgs: dict[str, int] = {}
    for row in activity_rows:
        uid = str(row.get("user_id") or "")
        cnt = int(row.get("msg_count") or 0)
        if not uid or cnt <= 0:
            continue
        srow = summaries.get(uid) or {}
        pid = str(srow.get("person_id") or uid)
        person_msgs[pid] = person_msgs.get(pid, 0) + cnt
        if pid not in person_info:
            person_info[pid] = {
                "person_id": pid,
                "pid": str(srow.get("pid") or ""),
                "display_name": str(srow.get("display_name") or uid),
                "avatar_sha": str(srow.get("avatar_sha") or ""),
            }

    # 3. 计算亚线性平滑权重（防刷屏）并归一化到有语录的活跃人物
    weighted_people: list[dict] = []
    for pid, msg_cnt in person_msgs.items():
        p_quotes = quotes_by_person.get(pid) or []
        info = person_info.get(pid) or {"person_id": pid, "display_name": pid, "avatar_sha": ""}
        raw_w = float(msg_cnt) ** SMOOTH_EXPONENT if p_quotes else 0.0
        weighted_people.append(
            {
                "person_id": pid,
                "pid": str(info.get("pid") or ""),
                "display_name": str(info.get("display_name") or pid),
                "avatar_sha": str(info.get("avatar_sha") or ""),
                "msg_count": msg_cnt,
                "raw_share": round(msg_cnt / total_messages, 4) if total_messages > 0 else 0.0,
                "raw_weight": raw_w,
                "weight": 0.0,
                "eligible_quotes": len(p_quotes),
                "quota": 0,
            }
        )
    weighted_people.sort(key=lambda w: (-w["msg_count"], -w["eligible_quotes"], w["person_id"]))

    eligible_active = [w for w in weighted_people if w["eligible_quotes"] > 0]
    weight_sum = sum(w["raw_weight"] for w in eligible_active)
    for w in eligible_active:
        w["weight"] = round(w["raw_weight"] / weight_sum, 4) if weight_sum > 0 else 0.0

    # 4. 分配 80% 活跃配额 + 20% 全库探索保底
    rand = rng or random
    fallback = (not eligible_active) or total_messages <= 0 or effective_size <= 0
    picked_items: list[dict] = []
    picked_names: set[str] = set()

    if not fallback and active_ratio > 0:
        active_target = int(round(effective_size * active_ratio))
        if active_target <= 0 and effective_size > 0 and active_ratio > 0:
            active_target = 1
        quotas = _allocate_quotas(eligible_active, active_target)
        for w in eligible_active:
            pid = w["person_id"]
            q_need = int(quotas.get(pid, 0))
            w["quota"] = q_need
            if q_need <= 0:
                continue
            candidates = [n for n in (quotes_by_person.get(pid) or []) if n not in picked_names]
            if not candidates:
                w["quota"] = 0
                continue
            chosen = rand.sample(candidates, min(q_need, len(candidates)))
            w["quota"] = len(chosen)
            for name in chosen:
                picked_names.add(name)
                info = meta_items.get(name) if isinstance(meta_items, dict) else {}
                picked_items.append(
                    {
                        "name": name,
                        "source": "active",
                        "person_id": pid,
                        "display_name": w["display_name"],
                        "caption": str((info or {}).get("caption") or "")[:60],
                    }
                )

    # 探索保底：剩余名额从全库未选语录随机补齐
    active_slots = len(picked_items)
    explore_need = max(0, effective_size - active_slots)
    if explore_need > 0:
        leftover = [n for n in eligible if n not in picked_names]
        chosen_explore = rand.sample(leftover, min(explore_need, len(leftover)))
        for name in chosen_explore:
            picked_names.add(name)
            info = meta_items.get(name) if isinstance(meta_items, dict) else {}
            uids = quote_subject_user_ids(info) if isinstance(info, dict) else []
            first_pid = str((summaries.get(uids[0]) or {}).get("person_id") or "") if uids else ""
            first_name = (
                str((summaries.get(uids[0]) or {}).get("display_name") or "")
                if uids
                else str((info or {}).get("subject_name") or "")
            )
            picked_items.append(
                {
                    "name": name,
                    "source": "explore",
                    "person_id": first_pid,
                    "display_name": first_name,
                    "caption": str((info or {}).get("caption") or "")[:60],
                }
            )

    weights_out = [
        {k: v for k, v in w.items() if k != "raw_weight"}
        for w in weighted_people[:16]
    ]
    payload = {
        "group_id": gid,
        "enabled": enabled,
        "pool_size": pool_size,
        "active_ratio": active_ratio,
        "allow_restricted": allow_restricted,
        "hour_bucket": cur_bucket,
        "source_hour_bucket": source_bucket,
        "window_label": window_label_for(source_bucket, using_prev),
        "using_prev_hour": using_prev,
        "fallback": fallback,
        "built_at": now_ts,
        "total_messages": total_messages,
        "eligible_total": len(eligible_set),
        "active_slots": active_slots,
        "explore_slots": len(picked_items) - active_slots,
        "weights": weights_out,
        "items": picked_items,
    }
    if persist:
        try:
            quote_db.save_temp_pool(gid, cur_bucket, now_ts, payload)
        except Exception:
            pass
    return payload


def _is_snapshot_fresh(group_id: str, snap: dict | None, now_ts: float) -> bool:
    if not isinstance(snap, dict):
        return False
    cur_bucket = hour_bucket_for(now_ts)
    if int(snap.get("hour_bucket") or 0) != cur_bucket:
        return False
    settings = load_settings(group_id)
    if bool(snap.get("enabled", True)) != bool(settings.get("temp_pool_enabled", True)):
        return False
    if int(snap.get("pool_size") or 0) != int(settings.get("temp_pool_size", 30) or 30):
        return False
    if abs(float(snap.get("active_ratio") or 0.0) - float(settings.get("temp_pool_active_ratio", 0.8))) > 0.005:
        return False
    if bool(snap.get("allow_restricted", False)) != bool(settings.get("allow_restricted", False)):
        return False
    age = now_ts - float(snap.get("built_at") or 0.0)
    if age < 0:
        return False
    # 同小时内若新消息累计 >= STALE_MSG_DELTA 且距上次刷新 >= 5 分钟（或刚从承接上小时达到本小时门槛），则自动重建
    source_bucket, using_prev, rows = _select_activity_rows(group_id, now_ts)
    live_total = sum(int(r.get("msg_count") or 0) for r in rows)
    if int(snap.get("source_hour_bucket") or 0) != source_bucket:
        return False
    if bool(snap.get("using_prev_hour")) != bool(using_prev):
        return False
    if age >= STALE_REFRESH_SECONDS and (live_total - int(snap.get("total_messages") or 0)) >= STALE_MSG_DELTA:
        return False
    return True


def get_pool_sync(
    group_id: str, *, now: float | None = None, force: bool = False
) -> dict:
    """读取本群当前临时语录池（过期/跨小时/设置变更时自动重建）。"""
    gid = str(group_id or "").strip()
    now_ts = float(now) if now is not None else time.time()
    if not force:
        snap = quote_db.load_temp_pool(gid)
        if _is_snapshot_fresh(gid, snap, now_ts):
            return snap
    return build_pool_sync(gid, now=now_ts, persist=True)


def pick_quotes_sync(
    group_id: str,
    count: int = 1,
    *,
    exclude: set[str] | None = None,
    now: float | None = None,
) -> list[str]:
    """为 /语录、/抽语录、戳一戳抽取语录：开启时优先从临时语录池抽取，冷启动或不足时自动回退全库。"""
    gid = str(group_id or "").strip()
    need = max(1, min(10, int(count or 1)))
    settings = load_settings(gid)
    allow_restricted = bool(settings.get("allow_restricted", False))
    eligible = _eligible_names(gid, allow_restricted)
    if not eligible:
        return []
    eligible_set = set(eligible)
    skip = set(exclude or ())
    directory = group_dir(gid)

    def _valid(names: list[str]) -> list[str]:
        out = []
        seen = set()
        for n in names:
            if n in seen or n not in eligible_set:
                continue
            if not (directory / n).is_file():
                continue
            seen.add(n)
            out.append(n)
        return out

    picked: list[str] = []
    if bool(settings.get("temp_pool_enabled", True)):
        snap = get_pool_sync(gid, now=now)
        pool_names = _valid([str(it.get("name") or "") for it in (snap.get("items") or []) if isinstance(it, dict)])
        fresh = [n for n in pool_names if n not in skip]
        primary = fresh if len(fresh) >= need else pool_names
        if primary:
            picked.extend(random.sample(primary, min(need, len(primary))))

    if len(picked) < need:
        already = set(picked)
        rest_fresh = [n for n in eligible if n not in already and n not in skip and (directory / n).is_file()]
        rest_all = [n for n in eligible if n not in already and (directory / n).is_file()]
        source = rest_fresh if len(rest_fresh) >= (need - len(picked)) else rest_all
        if source:
            picked.extend(random.sample(source, min(need - len(picked), len(source))))
    return picked


def active_person_weights_sync(
    group_id: str, *, now: float | None = None
) -> dict[str, float]:
    """供 AI 语义召回使用：返回当前活跃人物的归一化权重 {person_id: weight}（关闭或冷启动返回空 dict）。"""
    gid = str(group_id or "").strip()
    if not gid:
        return {}
    settings = load_settings(gid)
    if not bool(settings.get("temp_pool_enabled", True)):
        return {}
    try:
        snap = get_pool_sync(gid, now=now)
    except Exception:
        return {}
    if snap.get("fallback"):
        return {}
    out: dict[str, float] = {}
    for row in snap.get("weights") or []:
        if not isinstance(row, dict):
            continue
        pid = str(row.get("person_id") or "")
        w = float(row.get("weight") or 0.0)
        if pid and w > 0:
            out[pid] = w
    return out
