# -*- coding: utf-8 -*-
"""周期与时间纯函数工具 + 实例惰性生成与调度循环（严格对齐规格书 §1、§5、§6、§8.1、§11、R10~R27、R47~R49）。"""
from __future__ import annotations

import asyncio
import calendar
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Lock, Timer
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple, Union

from .channels.zdxlz import SendResult
from .config import SHANGHAI_TZ, NowFn, canonical_part, default_now, format_dt, get_branding, parse_dt, resolve_logs_dir
from .h5log import cleanup_old_h5_logs
from .kb.ocr_store import cleanup_expired_ocr_jobs
from .kb.qalog import cleanup_old_kb_qa_logs
from .notice_media import MEDIA_DELIVERY, cleanup_inbox_assets
from .state import (  # calc_resubmit_deadline 在此处 re-export：旧用例与文档都从 scheduler 导入
    NO_DEADLINE_SENTINEL,
    StateStore,
    BizError,
    calc_resubmit_deadline,
    effective_instance_deadline,
    is_no_deadline,
    is_valid_hhmm,
)
from .variable_notice import config_for as variable_notice_config
# 2026-11-13 冲刺模块二：受控并发投递（8 线程 + 令牌桶 + 熔断）
from concurrent.futures import ThreadPoolExecutor  # noqa: E402
from .throttle import (  # noqa: E402
    CircuitBreaker,
    TokenBucket,
    breaker_threshold,
    delivery_qps,
    delivery_threads,
)

logger = logging.getLogger(__name__)

_INTERRUPTED_REMINDER_PREFIX = "INTERRUPTED_NO_RETRY:"
_NON_RETRYABLE_PREFIX = "NON_RETRYABLE:"
_TIMEOUT_UNKNOWN_PREFIX = "SEND_TIMEOUT_UNKNOWN:"
_NO_RETRY_ERROR_PREFIXES = (
    "NO_SESSION_500:",
    _INTERRUPTED_REMINDER_PREFIX,
    _NON_RETRYABLE_PREFIX,
    _TIMEOUT_UNKNOWN_PREFIX,
    "MEDIA_LINK_FALLBACK:" + _TIMEOUT_UNKNOWN_PREFIX,
)


def fail_interrupted_reminders(state: StateStore) -> int:
    """启动调度器前收口旧进程的占位，避免重发可能已送达的消息。"""
    with state.lock, state.conn:
        pending = state.conn.execute(
            "SELECT id FROM reminder_log WHERE result = 'pending' FOR UPDATE"
        ).fetchall()
        if not pending:
            return 0
        count = state.conn.execute(
            "UPDATE reminder_log SET result = 'failed', error = ? WHERE result = 'pending'",
            (_INTERRUPTED_REMINDER_PREFIX + "服务重启前投递中断",),
        ).rowcount
    logger.warning("已收口 %d 条重启前中断的提醒投递，禁止自动重发", count)
    return count


DateLike = Union[datetime, date, str]
PERIOD_DISPLAY_MAP = {"day": "今日", "week": "本周", "month": "本月"}


def _retention_days(name: str, default: int) -> int:
    try:
        days = int(os.getenv(name, str(default)))
        if days >= 0:
            return days
    except ValueError:
        pass
    logger.warning("%s 无效，使用默认保留天数 %d", name, default)
    return default


def _remove_old_files(paths, cutoff: float) -> int:
    removed = 0
    for path in paths:
        try:
            if not path.is_symlink() and path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("清理过期归档文件失败")
    return removed


def _inbox_archive_files(root: Path):
    if root.is_symlink():
        return
    for source in root.glob("*"):
        if source.is_symlink() or not source.is_dir():
            continue
        for name in ("processed", "failed"):
            archive = source / name
            if archive.is_symlink():
                continue
            for folder, _, files in os.walk(archive, followlinks=False):
                for filename in files:
                    yield Path(folder) / filename


def cleanup_retained_data(state: StateStore) -> dict[str, int]:
    """执行每日保留治理。单项失败后仍继续下一项。"""
    now = state.now()
    data_dir = state.data_dir
    dashboards = data_dir / "dashboards"
    jobs = (
        ("admin_session", "IMT_RETAIN_EXPIRED_SESSIONS_DAYS", 7, state.cleanup_expired_admin_sessions),
        ("portal_event", "IMT_RETAIN_PORTAL_EVENTS_DAYS", 30, state.cleanup_old_portal_events),
        ("dashboards", "IMT_RETAIN_DASHBOARDS_DAYS", 30, lambda days: _remove_old_files(
            () if dashboards.is_symlink() else dashboards.glob("*.png"), (now - timedelta(days=days)).timestamp(),
        )),
        ("inbox_archive", "IMT_RETAIN_INBOX_ARCHIVE_DAYS", 30, lambda days: _remove_old_files(
            _inbox_archive_files(data_dir / "data_inbox"), (now - timedelta(days=days)).timestamp(),
        )),
        ("h5_access_logs", "IMT_RETAIN_H5_LOG_DAYS", 30, lambda days: cleanup_old_h5_logs(resolve_logs_dir(data_dir), days)),
        ("kb_qa_logs", "IMT_RETAIN_H5_LOG_DAYS", 30, lambda days: cleanup_old_kb_qa_logs(resolve_logs_dir(data_dir), days)),
        ("kb_ocr_jobs", "IMT_RETAIN_OCR_TMP_DAYS", 7, lambda days: cleanup_expired_ocr_jobs(state, days)),
    )
    counts = {}
    for name, env, default, cleanup in jobs:
        try:
            counts[name] = cleanup(_retention_days(env, default))
        except Exception:
            logger.exception("每日保留治理失败，类别=%s", name)
    logger.info("每日保留治理完成，移除计数=%s", counts)
    return counts


async def run_upload_cleanup_loop(state: StateStore, stop_event: asyncio.Event) -> None:
    """每天上海时间 03:00 执行，独立于派发扫描。"""
    async def clean_replaced() -> None:
        try:
            removed = await asyncio.to_thread(state.cleanup_replaced_uploads, state.data_dir / 'uploads')
            if removed:
                logger.info('替换附件清理完成，移除 %d 条', removed)
        except Exception:
            logger.exception('替换附件清理失败')

    if not stop_event.is_set():
        await clean_replaced()
    while not stop_event.is_set():
        now = datetime.now(SHANGHAI_TZ)
        next_run = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if next_run < now:
            next_run += timedelta(days=1)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=(next_run - now).total_seconds())
            return
        except asyncio.TimeoutError:
            pass
        if stop_event.is_set():
            return
        await asyncio.to_thread(cleanup_retained_data, state)
        await clean_replaced()
        try:
            removed = await asyncio.to_thread(state.cleanup_orphan_uploads)
            logger.info("孤儿上传清理完成，移除 %d 条", removed)
        except Exception:
            logger.exception("孤儿上传清理失败")
        try:
            await asyncio.to_thread(cleanup_inbox_assets, state)
        except Exception:
            logger.exception("动态图文附件清理失败")
        try:
            from .data_inbox_notice import cleanup_media_batches
            await asyncio.to_thread(cleanup_media_batches, state)
        except Exception:
            logger.exception("动态媒体历史批次清理失败")
        try:
            from .kb.storage import KnowledgeBotStore

            kb_store = KnowledgeBotStore(state)
            removed = await asyncio.to_thread(kb_store.cleanup_replays)
            if removed:
                logger.info("知识库去重记录清理完成，移除 %d 条", removed)
            removed_snap = await asyncio.to_thread(kb_store.cleanup_answer_snapshots)
            if removed_snap:
                logger.info("知识库完整回答快照清理完成，移除 %d 条", removed_snap)
        except Exception:
            logger.exception("知识库去重/快照记录清理失败")


def _to_date(value: DateLike) -> date:
    if isinstance(value, datetime):
        return (value.astimezone(SHANGHAI_TZ) if value.tzinfo is not None else value).date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        s = value.strip()
        return datetime.strptime(s, "%Y-%m-%d").date() if len(s) == 10 else parse_dt(s).date()
    raise TypeError(f"不支持的日期类型: {type(value)!r}")


def _parse_hhmm(hhmm: str) -> Tuple[int, int]:
    s = (hhmm or "").strip()
    if not is_valid_hhmm(s):
        raise ValueError(f"非法的 HH:MM 时间格式: {hhmm!r}")
    h_str, m_str = s.split(":", 1)
    return int(h_str), int(m_str)


def period_key(period_or_dt: Union[str, DateLike], dt_or_period: Optional[Union[DateLike, str]] = None) -> str:
    """§1 计算周期归属键 period_key（day->YYYY-MM-DD, week->%04d-W%02d ISO 周, month->YYYY-MM）。"""
    if isinstance(period_or_dt, str) and period_or_dt.strip() in ("day", "week", "month"):
        period = period_or_dt.strip()
        target_dt = _to_date(dt_or_period if dt_or_period is not None else default_now())
    else:
        if not isinstance(dt_or_period, str):
            raise ValueError("必须指定 period ('day' | 'week' | 'month')")
        period = dt_or_period.strip()
        target_dt = _to_date(period_or_dt)

    if period == "day":
        return target_dt.strftime("%Y-%m-%d")
    if period == "week":
        iso_year, iso_week, _ = target_dt.isocalendar()
        return f"{iso_year:04d}-W{iso_week:02d}"
    if period == "month":
        return f"{target_dt.year:04d}-{target_dt.month:02d}"
    raise ValueError(f"未知周期类型: {period!r}")


calc_period_key = period_key


def batch_period_key(canonical: str, dt: datetime) -> str:
    """2026-11-19 需求一：重推批次键 = `{canonical}#{YYYYMMDDHHMMSS}`。

    长度上限 29（日键 10 + '#' + 14 = 25）< VARCHAR(64)；`#` 不参与 LIKE 通配，
    因此批次统计与主批次天然互不串味（日期分支已在 admin._instance_filter_sql 显式处理）。
    """
    return f"{str(canonical).strip()}#{dt.strftime('%Y%m%d%H%M%S')}"


# ── 2026-11-20 切期改造：归属周期键解析（实现在 config.canonical_part，
# 供 state / scheduler / portal 三方共用；此处 re-export 保持既有导入路径兼容）──


def _parse_int_list(raw: Any, lo: int, hi: int) -> Optional[List[int]]:
    """JSON 列表字段 → 严格过滤到 [lo, hi] 的整数列表；未配置/不可解析 → None。"""
    if isinstance(raw, list):
        return [int(x) for x in raw if str(x).strip().isdigit() and lo <= int(x) <= hi]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [int(x) for x in parsed if str(x).strip().isdigit() and lo <= int(x) <= hi]
        except Exception:
            return None
    return None


def template_exec_days(template: Dict[str, Any]) -> Tuple[Optional[List[int]], Optional[List[int]]]:
    """模板执行日配置 → (.exec_weekdays 解析值, exec_dom_days 解析值)；None = 该模式未配置。

    2026-11-20 切期改造：从 is_template_anchor_day 抽出（行为逐字节一致），
    供「执行日判定」与「归属周期判定」共用同一份解析，禁止两处漂移。
    """
    if (template.get("period") or "") != "day":
        return None, None
    return _parse_int_list(template.get("exec_weekdays"), 1, 7), _parse_int_list(template.get("exec_dom_days"), 1, 31)


# ── 2026-11-20 切期改造：业务归属周期（canonical period）三件套 ──────────
# 用户拍板口径：单次任务的归属周期严格按「截止配置 + 执行日数量」判定，
# 所有跨期一律按北京时间 00:00:00 自然切换：
#   · 日周期（YYYY-MM-DD）：每天 00:00 切新期 —— 每天/工作日/多执行日+当天截止；
#   · 周周期（YYYY-Www）：自然周（周一 00:00 ~ 周日 23:59:59）—— 本周日截止，
#     或每周仅勾选 1 个执行日；
#   · 月周期（YYYY-MM）：自然月 —— 月底截止，或每月仅勾选 1 个执行日；
#   · 一次任务（once）：归属周期 = 模板本身。
def canonical_period_kind(template: Dict[str, Any]) -> str:
    """归属周期分类 → 'day' | 'week' | 'month' | 'once'。

    判定优先级（period='day' 的 2026-11-02 起新形态模板）：
      1) is_manual → once；
      2) 截止 month_end → month / 截止 weekend → week（截止容器优先于执行日数量）；
      3) 月度执行日恰 1 天 → month / 每周执行日恰 1 天 → week；
      4) 其余（每天 / 工作日 / 多执行日 + 当天截止或无截止）→ day。
    存量 period='week'/'month' 单锚点模板：天然映射 week/month（行为不变）。
    通知类（kind=notice）维持按天的回执/实例模型，一律 day（本改造不动通知链）。
    """
    if template.get("is_manual"):
        return "once"
    period = (template.get("period") or "day").strip()
    if period in ("week", "month"):
        return period
    # period == "day" 家族
    if (template.get("kind") or "") == "notice":
        return "day"
    if template.get("has_deadline") is not None and not int(template.get("has_deadline")):
        deadline_type = None  # 无截止 → 只看执行日数量
    else:
        deadline_type = str(template.get("deadline_type") or "").strip()
    if deadline_type == "month_end":
        return "month"
    if deadline_type == "weekend":
        return "week"
    _weekdays, dom_days = template_exec_days(template)
    if dom_days:
        return "month" if len(dom_days) == 1 else "day"
    if _weekdays:
        return "week" if len(_weekdays) == 1 else "day"
    return "day"


def canonical_period_key(template: Dict[str, Any], dt: DateLike) -> str:
    """模板在 dt 时刻的归属周期键（once / YYYY-MM-DD / YYYY-Www / YYYY-MM）。"""
    kind = canonical_period_kind(template)
    if kind == "once":
        return "once"
    return period_key(kind, dt)


def canonical_period_deadline(template: Dict[str, Any], kind: str, dt: DateLike) -> str:
    """按「归属周期」计算实例截止时刻。

    · once / day / 存量 week&month 模板 → 直接沿用 calc_instance_deadline（行为不变）；
    · day 家族升级为周/月容器时，截止锁定到**容器锚点**而非当前推送时刻：
      - 周：本周日（weekend）或唯一执行日（same_day）当天 + deadline_time；
      - 月：本月最后一天（month_end）或唯一执行日（same_day）+ deadline_time；
      周三 18:00 截止的任务周四手动重推时，新归属实例的截止仍是本周三 18:00
      （已过 → 周期闭口），而不是「周四 + 18:00」的错误顺延。
    """
    if template.get("is_manual") or kind in ("day",) or str(template.get("period") or "") in ("week", "month"):
        return calc_instance_deadline(template, dt)
    if template.get("has_deadline") is not None and not int(template.get("has_deadline")):
        return calc_instance_deadline(template, dt)  # 无截止哨兵
    hhmm = str(template.get("deadline_time") or template.get("deadline") or "").strip()
    if not is_valid_hhmm(hhmm):
        raise ValueError(f"模板截止时刻非法: {hhmm!r}")
    d = _to_date(dt)
    hour, minute = _parse_hhmm(hhmm)
    deadline_type = str(template.get("deadline_type") or "").strip()
    if kind == "week":
        if deadline_type == "weekend":
            due = d + timedelta(days=7 - d.isoweekday())  # 本周日（isoweekday: 周日=7）
        else:
            weekdays, _doms = template_exec_days(template)
            wd = int(weekdays[0]) if weekdays else d.isoweekday()  # 唯一执行日；异常兜底当天
            monday = d - timedelta(days=d.isoweekday() - 1)
            due = monday + timedelta(days=wd - 1)
    elif kind == "month":
        if deadline_type == "month_end":
            due = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        else:
            _wds, doms = template_exec_days(template)
            anchor_dom = int(doms[0]) if doms else d.day
            due = date(d.year, d.month, effective_month_dom(d.year, d.month, anchor_dom))
    else:
        return calc_instance_deadline(template, dt)
    if hour == 0 and minute == 0:
        due = due + timedelta(days=1)  # 00:00 = 基准日 24 点 = 次日 0 点（与 calc_instance_deadline 同口径）
    return datetime.combine(due, time(hour=hour, minute=minute, second=0)).strftime("%Y-%m-%d %H:%M:%S")


def effective_month_dom(year: int, month: int, anchor_dom: int) -> int:
    """R48：计算月度任务在指定年月的实际触发日（1~31，当月无此日取月末）。"""
    if not (1 <= int(anchor_dom) <= 31):
        raise ValueError(f"anchor_dom 必须在 1~31 之间: {anchor_dom!r}")
    return min(int(anchor_dom), calendar.monthrange(int(year), int(month))[1])


def is_anchor_day(
    period: str, dt: DateLike, anchor_weekday: Optional[int] = None, anchor_dom: Optional[int] = None
) -> bool:
    """R47~R48：判断给定日期 dt 是否命中周期锚点日。"""
    p = (period or "").strip()
    d = _to_date(dt)
    if p == "day":
        return True
    if p == "week":
        aw = 1 if anchor_weekday is None else int(anchor_weekday)
        if not (1 <= aw <= 7):
            raise ValueError(f"anchor_weekday 必须在 1~7 之间: {anchor_weekday!r}")
        return d.isoweekday() == aw
    if p == "month":
        ad = 1 if anchor_dom is None else int(anchor_dom)
        return d.day == effective_month_dom(d.year, d.month, ad)
    raise ValueError(f"未知周期类型: {period!r}")


def is_template_anchor_day(template: Dict[str, Any], dt: DateLike) -> bool:
    """模板「今天是否需要执行」。

    2026-10-29 执行日：period=="day" 时按 exec_weekdays（1=周一…7=周日）判断；
    未配置 / 解析失败 / 空数组 → **全周执行**（fail-open：宁可多催一天，⛔ 不许业务静默失联）。
    2026-11-10 月度执行日：exec_dom_days 非空时**优先**按每月几号判定（1~31 多选）；
    选中 31 = 当月最后一天也执行（自动适配 2 月 28/29、小月 30、大月 31）。
    ⛔ 这是唯一的执行日判定点：run_once 循环顶部已调用，非执行日 continue 后
    实例生成、发送、missed、逾期流转全部天然跳过，禁止在别处再开第二个判定。
    """
    if (template.get("period") or "") == "day":
        # ── 月度模式（优先）──
        weekdays_cfg, dom_days = template_exec_days(template)
        if dom_days:
            today = _to_date(dt)
            dom_set = set(dom_days)
            if today.day in dom_set:
                return True
            # 月底适配：31 在列表且今天恰为当月最后一天（next 月 1 号 - 1 天）
            if 31 in dom_set:
                last_day = (today.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
                if today == last_day:
                    return True
            return False
        # ── 每周模式（既有）──
        if weekdays_cfg:
            return _to_date(dt).isoweekday() in set(weekdays_cfg)
        return True
    return is_anchor_day(template["period"], dt, template.get("anchor_weekday"), template.get("anchor_dom"))


def calc_deadline_at(anchor_dt: DateLike, deadline_hhmm: str, deadline_offset: int = 0, period: Optional[str] = None) -> str:
    """R47~R49：计算实例截止时间 YYYY-MM-DD HH:MM:SS（截止 = 锚点日 + deadline_offset 天的 deadline）。

    2026-11-12 下午（用户拍板，图三报错修复）：截止时刻 **00:00 = 当天 24 点**
    （即次日 0 点）——当天 0 点就是当天的 24 点，任何提醒时刻都早于它，应可正常创建。
    """
    anchor_date = _to_date(anchor_dt)
    hour, minute = _parse_hhmm(deadline_hhmm)
    offset = 0 if period == "day" else int(deadline_offset or 0)
    if not (0 <= offset <= 6):
        raise ValueError(f"deadline_offset 必须在 0~6 天之间: {deadline_offset!r}")
    due_date = anchor_date + timedelta(days=offset)
    if hour == 0 and minute == 0:
        due_date = due_date + timedelta(days=1)  # 00:00 = 当天 24 点 = 次日 0 点
    return datetime.combine(due_date, time(hour=hour, minute=minute, second=0)).strftime("%Y-%m-%d %H:%M:%S")


def calc_instance_deadline(template: Dict[str, Any], anchor_dt: DateLike) -> str:
    """2026-11-12 任务E1：按模板截止配置计算实例截止时间（用户拍板口径）。

    · has_deadline=0（无截止）→ 哨兵 9999-12-31 23:59:59（NOT NULL 列不动，字符串比较天然
      永不过期；展示层统一特判「不限」）；
    · deadline_type=same_day → 锚点日 + deadline_time；
    · deadline_type=weekend  → 锚点日所在 ISO 周的周日 + deadline_time；
    · deadline_type=month_end→ 锚点日所在月最后一天 + deadline_time；
    · deadline_type 为空（旧模板）→ 回落旧算法 calc_deadline_at(deadline + deadline_offset)。

    2026-11-12 下午（用户拍板，图三报错修复）：三种类型的截止时刻 **00:00 都按
    「该基准日的 24 点」**（= 次日 0 点）计算——当天 0 点就是当天的 24 点，
    应允许创建并在次日 0 点才过期（与 calc_deadline_at 旧口径同步）。
    """
    # has_deadline 显式为 0/False → 无截止；None/缺键（旧调用方、raw dict）→ 按有截止处理
    if template.get("is_manual"):
        return template.get("manual_deadline_at") or NO_DEADLINE_SENTINEL
    _hd = template.get("has_deadline")
    if _hd is not None and not int(_hd):
        return NO_DEADLINE_SENTINEL
    deadline_type = str(template.get("deadline_type") or "").strip()
    if deadline_type:
        hhmm = str(template.get("deadline_time") or template.get("deadline") or "").strip()
        if not is_valid_hhmm(hhmm):
            raise ValueError(f"模板截止时刻非法: {hhmm!r}")
        anchor = _to_date(anchor_dt)
        if deadline_type == "weekend":
            due_date = anchor + timedelta(days=7 - anchor.isoweekday())  # isoweekday: 周日=7
        elif deadline_type == "month_end":
            due_date = date(anchor.year, anchor.month, calendar.monthrange(anchor.year, anchor.month)[1])
        elif deadline_type == "same_day":
            due_date = anchor
        else:
            raise ValueError(f"未知 deadline_type: {deadline_type!r}")
        hour, minute = _parse_hhmm(hhmm)
        if hour == 0 and minute == 0:
            due_date = due_date + timedelta(days=1)  # 00:00 = 基准日 24 点 = 次日 0 点
        return datetime.combine(due_date, time(hour=hour, minute=minute, second=0)).strftime("%Y-%m-%d %H:%M:%S")
    # 旧模板兼容：沿用 R47~R49 算法（deadline + deadline_offset，行为与历史完全一致）
    return calc_deadline_at(
        anchor_dt,
        str(template.get("deadline") or "").strip(),
        int(template.get("deadline_offset") or 0),
        template.get("period"),
    )


def format_deadline_display(deadline_at: str, ref_dt: Optional[DateLike] = None) -> str:
    """§11：{截止时间} 统一显示为具体日期「11月30日 18:00」。

    2026-11-12 任务E1：无截止哨兵统一显示「不限」（消息文案/H5/后台同口径）。
    2026-11-13 用户拍板：连当天也统一 `M月D日 HH:MM`（废除「今天 18:00」措辞），
    与 state.format_deadline_rule / 前端徽章三端一字不差。
    """
    del ref_dt  # 2026-11-13：不再需要「当天」特判，参数保留兼容旧调用方
    if is_no_deadline(deadline_at):
        return "不限"
    dt = parse_dt(deadline_at)
    return f"{dt.month}月{dt.day}日 {dt.strftime('%H:%M')}"


def render_text_tpl(
    text_tpl: str,
    *,
    member_name: str,
    member_dept: Optional[str],
    template_name: str,
    deadline_at: Optional[str] = None,
    period: str = "day",
    ref_dt: Optional[DateLike] = None,
    extra_vars: Optional[Dict[str, str]] = None,
) -> str:
    """§11 渲染提醒文案变量（未知变量原样保留）：{姓名} / {部门} / {任务名} / {截止时间} / {周期}。
    2026-10-27 春促：extra_vars 注入业务数据变量（占位符 {key}，如 {completion_rate}），
    同样遵循未知变量原样保留，缺失数据不会把推送变乱码。"""
    deadline_disp = format_deadline_display(deadline_at, ref_dt=ref_dt) if deadline_at else ""
    replacements = {
        "{姓名}": member_name or "",
        "{部门}": member_dept or "",
        "{任务名}": template_name or "",
        "{截止时间}": deadline_disp,
        "{周期}": PERIOD_DISPLAY_MAP.get(period, "今日"),
    }
    for k, v in (extra_vars or {}).items():
        replacements["{%s}" % k] = str(v)
    rendered = text_tpl or ""
    for k, v in replacements.items():
        rendered = rendered.replace(k, v)
    # 2026-10-28：从 JSON / 文档粘贴的文案常把换行写成字面量 "\n"，密信会原样显示成「\n1、…」。
    # 统一在渲染出口还原成真换行。
    rendered = rendered.replace("\r\n", "\n").replace("\\n", "\n")
    return rendered


def make_idem_key(template_id: str, phone: str, period_key_val: str, kind: str, seq: int = 1, planned_str: str = "") -> str:
    """§6.2 幂等键：sha1(f"{template_id}|{phone}|{period_key}|{kind}|{seq}|{planned_at}")。

    ⚠️ 2026-10-28 修复：原键**不含计划时刻**，于是同一天内只要某个时刻被记为 missed
    （最常见场景：服务重启时已超过 30 分钟补偿窗口，`COMPENSATION_WINDOW_EXCEEDED`），
    管理员随后把发送时间改到稍后，也会被这条 missed 永久挡住 —— 表现就是「改了时间不发」。
    加入 planned_str 后：每个计划时刻各自独立幂等；同一时刻的重试仍复用同一个键。
    """
    raw = f"{template_id}|{phone}|{period_key_val}|{kind}|{int(seq)}"
    if planned_str:
        raw += f"|{planned_str}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


class NotifierProtocol(Protocol):
    """2026-11-10 方案A：receive_type 标识 receive_id 的体系（user=IM userId / union_id=通讯录键）。
    企微通道忽略该参数；zdxlz 通道仅对 union_id 显式传 receive_type="union_id"。"""

    def send_text(self, receive_id: str, text: str, idem_key: str, receive_type: str = "user") -> SendResult: ...


class ImageSenderProtocol(Protocol):
    """看板图片投递依赖（上传一次 + 按人发送）。"""

    def prepare_image(self, file_path: str) -> Dict[str, Any]: ...

    def send_image_prepared(self, receive_id: str, prepared: Dict[str, Any], idem_key: str) -> SendResult: ...


class ZdxlzImageSender:
    """基于 ZdxlzChannel 的图片发送实现：upload_media 三步上传 + send_image 推送。"""

    def __init__(self, channel) -> None:
        self.channel = channel

    @staticmethod
    def _flatten_to_jpeg(src_path: str) -> Optional[str]:
        """把任意图片转成「RGB baseline JPEG」（压平 alpha、丢掉 ICC/EXIF/gamma 等 chunk）。

        2026-10-29：附图多是 Pillow 生成的 **RGBA PNG**，PC 端浏览器能正常显示，
        但手机端量子密信里是「看得到缩略图、点不开大图」。移动端解码器/缩略图管线
        对 alpha 通道和异常 chunk 更严格，统一转 JPEG 是最稳的公共分母。
        失败（无 Pillow / 源文件损坏）返回 None，调用方回退成原图上传。
        """
        try:
            from PIL import Image  # noqa: PLC0415

            with Image.open(src_path) as im:
                im.load()
                if im.mode in ("RGBA", "LA", "P"):
                    src = im.convert("RGBA")
                    canvas = Image.new("RGB", src.size, (255, 255, 255))
                    canvas.paste(src, mask=src.split()[-1])
                    out_img = canvas
                else:
                    out_img = im.convert("RGB")
                fd, tmp_path = tempfile.mkstemp(suffix=".jpg", prefix="imtask_img_")
                os.close(fd)
                out_img.save(tmp_path, format="JPEG", quality=88, optimize=True, progressive=False)
            return tmp_path
        except Exception as exc:  # noqa: BLE001
            logger.warning("附流转 JPEG 失败，回退原图上传: %s (%s)", src_path, exc)
            return None

    def prepare_image(self, file_path: str) -> Dict[str, Any]:
        upload_path = self._flatten_to_jpeg(file_path)
        mime_type = "image/jpeg"
        try:
            path_to_use = upload_path or file_path
            if not upload_path:
                mime_type = "image/png" if str(file_path).lower().endswith(".png") else "image/jpeg"
            file_key = self.channel.upload_media(path_to_use, category=1)
            width, height = self.channel._read_image_size(path_to_use)
            file_size = os.path.getsize(path_to_use)
        finally:
            if upload_path:
                try:
                    os.unlink(upload_path)
                except OSError:
                    pass
        if not width or not height:
            from .channels.zdxlz import ChannelError

            raise ChannelError(f"读取图片宽高失败: {file_path}")
        # 2026-10-29 D/E/F 实测修复：name/size/ext 必须随 image 消息 content 一起发，
        # 客户端凭它们识别图片（缺省时手机点击转圈、PC 走文件下载）。
        # name 用原文件名主名 + 实际上传格式后缀，保证可读且扩展名与真实文件一致。
        file_ext = "jpg" if upload_path else (Path(file_path).suffix.lstrip(".").lower() or "png")
        file_name = f"{Path(file_path).stem or '数据看板'}.{file_ext}"
        return {
            "file_key": file_key,
            "width": int(width),
            "height": int(height),
            "mime_type": mime_type,
            "file_name": file_name,
            "file_size": int(file_size),
            "file_ext": file_ext,
        }

    def send_image_prepared(self, receive_id: str, prepared: Dict[str, Any], idem_key: str) -> SendResult:
        return self.channel.send_image(
            receive_id,
            prepared["file_key"],
            width=prepared["width"],
            height=prepared["height"],
            mime_type=prepared.get("mime_type") or "png",
            alt_text="数据看板",
            push_content="你收到一条数据看板",
            idem_key=idem_key,
            file_name=prepared.get("file_name"),
            file_size=prepared.get("file_size"),
            file_ext=prepared.get("file_ext"),
        )


@dataclass
class SentMessageRecord:
    receive_id: str
    text: str
    idem_key: str
    sent_at: str
    receive_type: str = "user"  # 2026-11-10 方案A：记录该消息按哪个 id 体系发出


class FakeNotifier:
    """内存替身发送器（代替真实网络发送，记录全部发送明细供单测断言）。"""

    def __init__(self, now_fn: NowFn = default_now) -> None:
        self._now_fn = now_fn
        self.sent_messages: List[SentMessageRecord] = []
        self.fail_receive_ids: set[str] = set()
        self.no_session_receive_ids: set[str] = set()

    def send_text(self, receive_id: str, text: str, idem_key: str, receive_type: str = "user") -> SendResult:
        rec_id = str(receive_id)
        rt = (receive_type or "user").strip().lower() or "user"
        if rec_id in self.no_session_receive_ids:
            return SendResult(False, "failed", 500, need_activate=True, retryable=False, error="NO_SESSION_500: simulated no session")
        if rec_id in self.fail_receive_ids:
            return SendResult(False, "failed", 400, need_activate=False, retryable=True, error="SIMULATED_SEND_ERROR")
        self.sent_messages.append(SentMessageRecord(rec_id, text, idem_key, format_dt(self._now_fn()), rt))
        return SendResult(True, "sent", 200, need_activate=False, retryable=False, error=None)


class Scheduler:
    """§6 定时调度核心（惰性生成实例 + 真实 H5 令牌签发 + 提醒/逾期/驳回投递 + 退避重试 + 状态推进）。"""

    COMPENSATION_WINDOW_SECONDS = 30 * 60
    MAX_RETRIES = 3
    RETRY_DELAYS = (30, 120, 300)
    HTTP_500_MAX_RETRIES = 2
    MANUAL_HTTP_500_RETRY_DELAYS = RETRY_DELAYS[:HTTP_500_MAX_RETRIES]

    def __init__(
        self,
        state: StateStore,
        public_base_url: str,
        notifier: Optional[NotifierProtocol] = None,
        now_fn: Optional[NowFn] = None,
        image_sender: Optional[ImageSenderProtocol] = None,
        notifiers: Optional[Dict[str, NotifierProtocol]] = None,
    ) -> None:
        if not public_base_url or not str(public_base_url).strip():
            raise ValueError("public_base_url 必须从 Config 传入，不得为空")
        self.state = state
        self.running = False
        self.last_tick_at: Optional[float] = None
        self.cleanup_task: Optional[asyncio.Task] = None
        self.public_base_url = str(public_base_url).strip().rstrip("/")
        self._now_fn = now_fn or state.now
        self.notifier: NotifierProtocol = notifier or FakeNotifier(now_fn=self._now_fn)
        # 2026-11-02 多通道并行：platform -> notifier。为空时退回旧单通道逻辑（测试兼容）。
        self.notifiers: Dict[str, NotifierProtocol] = dict(notifiers or {})
        self._delivery_bucket = TokenBucket(rate_per_sec=delivery_qps())
        self._delivery_breaker = CircuitBreaker(fail_threshold=breaker_threshold())
        self._broadcast_push_locks = {}
        self.image_sender = image_sender  # None 时跳过图片投递（文本照发，不阻塞主链路）

    def _targets_for(self, phone: str, only_platform: Optional[str] = None) -> List[Tuple[str, Optional[str], str, NotifierProtocol]]:
        """该成员可用的投递目标 [(platform, external_id, external_type, notifier)]。

        · 2026-11-03 用户口径（取代 11-02 的「双绑定双发」）：任务属于哪个办公软件，就只往那个
          办公软件发 ——密信的任务不再串到企微，企微的任务也不串到密信；
          · only_platform 传任务归属平台：只查该平台绑定；
          · only_platform 为 None（任务平台判断不出来）时 fail-open 查全部启用通道。
        · 单通道/测试（notifiers 为空）：退回旧逻辑（当前 store.platform + self.notifier）。
        · 2026-11-10 方案A：external_type 取绑定的 external_type（user/union_id），
          发送时交给 notifier 决定 receive_type；空值一律按 user（向后兼容历史行）。
        """
        if not self.notifiers:
            t = self.state.get_delivery_target(phone)
            ext_type = str((t or {}).get("external_type") or "user").strip().lower() or "user"
            return [("", (t or {}).get("external_id"), ext_type, self.notifier)]
        want = (only_platform or "").strip().lower()
        out: List[Tuple[str, Optional[str], str, NotifierProtocol]] = []
        for platform, nt in self.notifiers.items():
            if want and platform != want:
                continue
            t = self.state.get_delivery_target(phone, platform=platform)
            ext_type = str((t or {}).get("external_type") or "user").strip().lower() or "user"
            out.append((platform, (t or {}).get("external_id"), ext_type, nt))
        return out

    def _template_platform(self, tpl: Dict[str, Any]) -> Optional[str]:
        """任务归属平台 = 模板所选角色的平台（角色已按办公软件隔离，创建时禁止混选）。

        角色缺失或跨平台混选（理论上不会发生）→ None = 不过滤，fail-open 全通道。
        """
        if tpl.get("portal_task"):
            return tpl["platform"]
        plats = self.state.role_platforms(list(tpl.get("role_ids") or []))
        if len(plats) == 1:
            return plats.pop()
        return None

    @staticmethod
    def _idem_for(base: str, platform: str) -> str:
        """幂等键加通道维度：zdxlz 保持旧格式（历史记录继续命中，不重发）。"""
        return base if not platform or platform == "zdxlz" else f"{base}|{platform}"

    def now(self) -> datetime:
        return self._now_fn()

    def build_h5_submit_url(self, *, phone: str, template_id: str, period_key_val: str, instance_id: int) -> Tuple[str, str]:
        """按实例当前截止或重交窗口签发填报链接。"""
        raw_token = self.state.issue_h5_token(
            phone=phone, template_id=template_id, period_key=period_key_val, instance_id=int(instance_id),
            purpose="submit",
        )
        return f"{self.public_base_url}/h5/task#t={raw_token}", raw_token

    def ensure_instances_for_template(self, template: Dict[str, Any], now_dt: Optional[datetime] = None) -> List[Dict[str, Any]]:
        # 2026-10-28 方案A：notice 也生成实例（pending → sent），与上传类统一在「任务实例」页展示。
        if not template.get("enabled") or template.get("deleted") or template.get("is_manual"):
            return []
        cur_dt = now_dt or self.now()
        if not is_template_anchor_day(template, cur_dt):
            return []
        # 2026-11-20 切期改造：实例挂在「归属周期」键上（周/月容器任务的整周期唯一批次）。
        if template.get("kind") == "notice":
            p_key = period_key(template["period"], cur_dt)
            deadline_at = calc_instance_deadline(template, cur_dt)
        else:
            kind = canonical_period_kind(template)
            p_key = canonical_period_key(template, cur_dt)
            deadline_at = canonical_period_deadline(template, kind, cur_dt)
        return self.state.ensure_template_instances(template["template_id"], p_key, deadline_at)

    def _build_planned_dt(self, ref_dt: datetime, hhmm: str) -> datetime:
        h, m = _parse_hhmm(hhmm)
        return datetime(ref_dt.year, ref_dt.month, ref_dt.day, h, m, 0, tzinfo=ref_dt.tzinfo or SHANGHAI_TZ)

    def _resolve_retry_slot(self, idem_key: str, cur_dt: Optional[datetime] = None) -> Optional[int]:
        """幂等与退避门控：
        - 已 sent/missed/skipped/pending、不可补发的中断或无会话失败、超重试上限 -> 返回 None
        - 通用 HTTP_500 至多补发两次；其他失败沿用 MAX_RETRIES 和 RETRY_DELAYS。

        2026-11-16 方案B：去掉冗余的 has_sent_reminder 预查（sent ⊂ 循环判定集，一次
        list_reminder_attempts 全覆盖）——MySQL 下 2665 人批量投递少 2665 次往返。
        """
        attempts = self.state.list_reminder_attempts(idem_key)
        if not attempts:
            return 0
        max_retries = self.MAX_RETRIES
        for row in attempts:
            if row["result"] in ("sent", "missed", "skipped", "pending", "invalid_user", "unlicensed"):
                return None
            error = str(row.get("error") or "")
            if error.startswith(_NO_RETRY_ERROR_PREFIXES):
                return None
            if row["result"] == "failed" and error.startswith("HTTP_500:"):
                max_retries = min(max_retries, self.HTTP_500_MAX_RETRIES)

        latest_row = max(attempts, key=lambda r: (int(r["retry"]), int(r["id"])))
        next_retry = int(latest_row["retry"]) + 1
        if next_retry > max_retries:
            return None

        last_ts_str = latest_row.get("attempted_at") or latest_row.get("sent_at") or latest_row.get("planned_at")
        if last_ts_str:
            now_dt = cur_dt or self.now()
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=SHANGHAI_TZ)
            elapsed = (now_dt - parse_dt(str(last_ts_str))).total_seconds()
            required_delay = self.RETRY_DELAYS[next_retry - 1]
            if elapsed < required_delay:
                return None

        return next_retry

    def _publish_image_link(self, src_path: str, image_name: Optional[str] = None) -> Optional[str]:
        """把附图复制成公网可直链访问的副本，返回 URL（失败返回 None）。

        2026-10-29 起因：平台媒体下载接口给出的是 **application/octet-stream** 的预签名
        S3 链接，且 32KB 的图要 5s+ 才下载完 —— 手机端图片消息一直转圈点不开（PC 端有缓存才正常）。
        这条链路完全在我们自己服务器上（同域、秒开、Content-Type 正确），作为移动端兜底。
        文件名用 uuid4 hex，不可枚举；目录只放附图副本，不含任何业务数据。

        2026-10-29 下午 H5 图文页：同时写一个 ``{name}.title`` 文本文件存图片名称，
        /h5/img/{name} 渲染 HTML 页时读它做标题（与图片同生同死，随 30 天清理一起删）。
        """
        try:
            src = Path(src_path)
            if not src.is_file():
                return None
            data_dir = Path(self.state.data_dir)
            pub_dir = data_dir / "public_img"
            pub_dir.mkdir(parents=True, exist_ok=True)
            suffix = src.suffix.lower()
            if suffix not in (".jpg", ".jpeg", ".png", ".webp"):
                suffix = ".jpg"
            name = f"{uuid.uuid4().hex}{suffix}"
            shutil.copyfile(src, pub_dir / name)
            # 图片名称写入同名 .title 文件（h5 页面标题用；旧直链无此文件时页面回退默认标题）
            img_title = (image_name or "").strip()
            if img_title:
                try:
                    (pub_dir / f"{name}.title").write_text(img_title, encoding="utf-8")
                except OSError:  # noqa: BLE001
                    pass
            # 顺手清理 30 天前的副本，避免目录无界增长（清不动也不影响本次发布）
            try:
                cutoff = time.time() - 30 * 86400
                for old in pub_dir.iterdir():
                    if old.is_file() and old.stat().st_mtime < cutoff:
                        old.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
            base = (self.public_base_url or "").rstrip("/")
            if not base:
                return None
            return f"{base}/h5/img/{name}"
        except Exception as exc:  # noqa: BLE001
            logger.warning("附图公网副本发布失败 %s: %s", src_path, exc)
            return None

    @staticmethod
    def _link_idem(base_idem: str) -> str:
        """附图直链文本的幂等键：由基础 idem 派生，发送侧与门控侧必须用同一份。"""
        return hashlib.sha1(f"{base_idem}|link".encode("utf-8")).hexdigest()

    @staticmethod
    def _can_fallback_notice_media(result):
        err = str((result.error if result is not None else "") or "")
        return bool(result is not None and not result.ok and result.result == "failed"
                    and not result.retryable and not result.need_activate
                    and result.status_code != 401
                    and not err.startswith(("EXC:", _TIMEOUT_UNKNOWN_PREFIX)))

    @staticmethod
    def _notice_media_link_text(name, action, url):
        return f"{(name or '').strip() or '数据图片'}（{action}）：\n{url}"

    def _prepare_delivery(
        self,
        *,
        template_id: str,
        instance_id: Optional[int],
        phone: str,
        external_id: Optional[str],
        kind: str,
        planned_str: str,
        delay_sec: float,
        idem_key: str,
        msg_text_fn,
        cur_dt: datetime,
        now_s: str,
        stats: Dict[str, int],
        claim: bool = False,
        once: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """主线程 DB 预处理（幂等占位 + 前置记账），返回「待网络发送任务」或 None（已记账/已跳过）。

        2026-11-13 冲刺模块二：从 _deliver_with_log 拆出前半（纯 DB 部分）——
        多线程并发投递时 **worker 只做网络 IO**，查重占位与记账全部留在主线程串行完成，
        规避 sqlite 单连接跨线程 + 保证「查重→发送→记录」的原子互斥（幂等红线）。
        """
        retry_no = 0 if once else self._resolve_retry_slot(idem_key, cur_dt=cur_dt)
        if retry_no is None:
            return None
        if retry_no == 0 and delay_sec > self.COMPENSATION_WINDOW_SECONDS:
            self.state.record_reminder_log(
                template_id=template_id, instance_id=instance_id, phone=phone, kind=kind,
                planned_at=planned_str, attempted_at=now_s, sent_at=None, result="missed", retry=0,
                error="COMPENSATION_WINDOW_EXCEEDED", idem_key=idem_key,
            )
            stats["missed"] += 1
            return None
        if not external_id:
            self.state.record_reminder_log(
                template_id=template_id, instance_id=instance_id, phone=phone, kind=kind,
                planned_at=planned_str, attempted_at=now_s, sent_at=None, result="skipped", retry=retry_no,
                error="UNACTIVATED", idem_key=idem_key,
            )
            stats["skipped"] += 1
            return None
        claim_id = None
        if claim:
            claim_id = self.state.record_reminder_log(
                template_id=template_id, instance_id=instance_id, phone=phone, kind=kind,
                planned_at=planned_str, attempted_at=now_s, sent_at=None, result="pending", error=None,
                retry=retry_no, idem_key=idem_key,
            )
            if claim_id is None:
                return None
        return {
            "template_id": template_id, "instance_id": instance_id, "phone": phone,
            "external_id": external_id, "kind": kind, "planned_str": planned_str,
            "idem_key": idem_key, "retry_no": retry_no, "msg_text": msg_text_fn(),
            "claim_id": claim_id,
        }

    def _instance_still_deliverable(self, instance_id: int, kind: str) -> bool:
        instance = self.state.get_instance(instance_id)
        if not instance:
            return False
        statuses = {
            "notice": ("pending", "sent"),
            "notice_receipt": ("pending", "sent"),
            "remind": ("pending",),
            "manual_push": ("pending", "overdue", "rejected", "submitted", "approved"),
        }
        if instance["status"] not in statuses[kind]:
            return False
        template = self.state.get_template(instance["template_id"])
        if template and (template.get("is_manual") or variable_notice_config(template)):
            if effective_instance_deadline(instance) <= format_dt(self.now()):
                return False
            if not self.state._template_owner_enabled(template["owner_id"]) or not self.state._template_platform_allowed(template):
                return False
        return bool(template and not template.get("is_adhoc")
                    and self.state.instance_close_reason(instance, template) is None)

    def _record_delivery(self, task: Dict[str, Any], send_res: Optional[SendResult],
                         completed_at: str, stats: Dict[str, int]) -> bool:
        """主线程串行记账。返回是否真的发出。"""
        ok = bool(send_res is not None and send_res.ok)
        error = send_res.error if send_res else "CIRCUIT_OPEN"
        if task.get("allow_media_fallback") and self._can_fallback_notice_media(send_res):
            error = f"MEDIA_LINK_FALLBACK:{error or 'SEND_FAILED'}"
        elif (send_res is not None and not send_res.ok and send_res.result == "failed"
              and not send_res.retryable
              and not str(error or "").startswith(_NO_RETRY_ERROR_PREFIXES)):
            error = f"{_NON_RETRYABLE_PREFIX}{error or 'FAILED'}"
        outcome = {"attempted_at": completed_at, "sent_at": completed_at if ok else None,
                   "result": send_res.result if send_res else "failed",
                   "error": error[:255] if error else None}
        if task.get("claim_id") is not None:
            with self.state.conn:
                self.state.complete_claimed_reminder(task["claim_id"], **outcome)
                if ok and task.get("receipt_prompt"):
                    self.state.mark_receipt_prompt_sent(task["instance_id"], completed_at)
        else:
            self.state.record_reminder_log(
                template_id=task["template_id"], instance_id=task["instance_id"], phone=task["phone"],
                kind=task["kind"], planned_at=task["planned_str"],
                retry=task["retry_no"], idem_key=task["idem_key"], **outcome,
            )
        if send_res is not None and send_res.result == "skipped":
            stats["skipped"] += 1
        elif ok:
            stats["sent"] += 1
        else:
            stats["failed"] += 1
            if send_res is not None and send_res.need_activate and not task.get("preserve_delivery_target"):
                self.state.mark_delivery_target_unusable(task["phone"], platform=task.get("delivery_platform"))
        return ok

    def _deliver_batch_concurrent(
        self, tasks: List[Dict[str, Any]], stats: Dict[str, int], *,
        http500_failures: Optional[List[Dict[str, Any]]] = None,
        retry_breaker: Optional[CircuitBreaker] = None,
        outcomes: Optional[List[Optional[SendResult]]] = None,
    ) -> List[bool]:
        """2026-11-13 冲刺模块二：**受控并发投递引擎**（定时链与一键推送共用）。

        · 8 工作线程（IMT_DELIVERY_THREADS，规范 8~10）：worker 复核资格、发送并记录完成时间；
        · 全局令牌桶 25 QPS（IMT_DELIVERY_QPS）：2665 人总投递 ≤ ~107s（< 120s 闸门），流量平滑不触发 429；
        · 连续失败熔断（IMT_DELIVERY_BREAKER_N，默认 10）：下游通道连续超时/不可用时短路剩余批次
          （剩余任务记 failed/CIRCUIT_OPEN，防慢连接耗尽线程拖垮后台与 H5）；
        · 幂等红线：retry slot 在主线程预处理阶段已占定（每任务唯一），记录在主线程串行完成——
          任何情况下（含连跑多周期/中途重启）同周期同成员绝不重复收到两条。
        """
        if not tasks:
            return []
        bucket = getattr(self, "_delivery_bucket", None)
        breaker = getattr(self, "_delivery_breaker", None)
        if bucket is None or breaker is None:
            bucket = TokenBucket(rate_per_sec=delivery_qps())
            breaker = CircuitBreaker(fail_threshold=breaker_threshold())
            self._delivery_bucket, self._delivery_breaker = bucket, breaker
        breaker = retry_breaker or breaker

        def _send_worker(task: Dict[str, Any]) -> Tuple[Optional[SendResult], str]:
            try:
                # 熔断开启时短路，主线程按 CIRCUIT_OPEN 记账。
                if breaker.is_open():
                    return None, format_dt(self.now())
                bucket.acquire()
                if task.get("retry_no", 0) and task.get("manual_retry_target"):
                    if not self._manual_500_retry_eligible(task):
                        res = SendResult(ok=False, result="skipped", error="MANUAL_RETRY_NO_LONGER_ELIGIBLE")
                        return res, format_dt(self.now())
                elif task.get("eligible") is not None and not task["eligible"]():
                    return SendResult(ok=False, result="skipped", error="TASK_CLOSED"), format_dt(self.now())
                elif (task.get("instance_id") is not None
                        and task.get("eligible") is None
                        and task["kind"] in ("notice", "notice_receipt", "remind", "manual_push")
                        and not self._instance_still_deliverable(int(task["instance_id"]), task["kind"])):
                    return SendResult(ok=False, result="skipped", error="TASK_CLOSED"), format_dt(self.now())
                res = task["send_fn"](task["external_id"], task["msg_text"], task["idem_key"])
                if res.status_code == 429:
                    bucket.backoff(2.0)
                    logger.warning("投递通道返回 HTTP 429，暂停放行 2 秒")
            except Exception as exc:  # noqa: BLE001 - 发送或前置检查失败时继续处理同批其他任务
                completed_at = format_dt(self.now())
                logger.warning("delivery worker exception idem=%s: %s", task["idem_key"], exc)
                return SendResult(ok=False, result="failed", error=f"EXC:{exc}"[:120]), completed_at
            completed_at = format_dt(self.now())
            return res, completed_at

        chunk_size = 100
        ok_flags: List[bool] = []
        with ThreadPoolExecutor(max_workers=delivery_threads()) as pool:
            for start in range(0, len(tasks), chunk_size):
                chunk = tasks[start:start + chunk_size] if len(tasks) > chunk_size else tasks
                futures = [pool.submit(_send_worker, task) for task in chunk]
                results: List[Tuple[Optional[SendResult], str]] = []
                for task, future in zip(chunk, futures):
                    res, completed_at = future.result()
                    if res is not None and res.ok:
                        breaker.record_success()
                    elif res is None and breaker.is_open():
                        breaker.record_failure()
                    elif (res is not None and not res.ok and res.status_code != 429 and res.result != "skipped"
                          and (res.status_code == 401
                               or ((res.retryable or str(res.error or "").startswith(_TIMEOUT_UNKNOWN_PREFIX))
                                   and not (task.get("allow_media_fallback") and self._can_fallback_notice_media(res))))):
                        breaker.record_failure()
                    if outcomes is not None:
                        outcomes.append(res)
                    results.append((res, completed_at))

                # 提交当前分片的结果后再启动下一片，限制已发送但尚未记账的范围。
                with self.state.lock, self.state.conn:
                    for task, (res, completed_at) in zip(chunk, results):
                        ok_flags.append(self._record_delivery(task, res, completed_at, stats))
                        if (http500_failures is not None and task.get("manual_retry_target") and res is not None
                                and not res.ok and res.status_code == 500 and res.retryable and not res.need_activate):
                            http500_failures.append(task)
        return ok_flags

    def _manual_500_retry_eligible(self, task: Dict[str, Any]) -> bool:
        instance = self.state.get_instance(task["instance_id"])
        if (not instance or instance["first_sent_at"] is not None or instance["status"] != "pending"
                or effective_instance_deadline(instance) <= format_dt(self.now())):
            return False
        template = self.state.get_template(task["template_id"])
        if (not template or self.state.instance_close_reason(instance, template)
                or not self.state._template_owner_enabled(template["owner_id"])
                or not self.state._template_platform_allowed(template)):
            return False
        platform, receive_type = task["manual_retry_target"]
        target = self.state.get_delivery_target(task["phone"], platform=platform)
        if (not target or target["external_id"] != task["external_id"]
                or (target.get("external_type") or "user") != receive_type):
            return False
        period_where, period_params = self.state._completion_period_where(
            task["template_id"], instance["period_key"], template=template,
        )
        return self.state.conn.execute(
            f"SELECT 1 FROM task_instance WHERE template_id=? AND phone=? AND {period_where} "
            "AND first_sent_at IS NOT NULL LIMIT 1",
            (task["template_id"], task["phone"], *period_params),
        ).fetchone() is None

    def _schedule_manual_500_retry(self, failed: List[Dict[str, Any]], retry: int = 1) -> None:
        if not failed or retry > len(self.MANUAL_HTTP_500_RETRY_DELAYS):
            return
        timer = Timer(self.MANUAL_HTTP_500_RETRY_DELAYS[retry - 1], self._run_manual_500_retry, (failed, retry))
        timer.daemon = True
        timer.start()

    def _run_manual_500_retry(self, failed: List[Dict[str, Any]], retry: int) -> None:
        try:
            now_s = format_dt(self.now())
            batch = []
            with self.state.conn:
                for task in failed:
                    if not self._manual_500_retry_eligible(task):
                        continue
                    # 原正文、H5 链接和通道幂等键保持原样。数据库按 (idem_key, retry) 防止重复占位。
                    claim = self.state.record_reminder_log(
                        template_id=task["template_id"], instance_id=task["instance_id"], phone=task["phone"],
                        kind=task["kind"], planned_at=task["planned_str"], attempted_at=now_s, sent_at=None,
                        result="pending", error=None, retry=retry, idem_key=task["idem_key"],
                    )
                    if claim is not None:
                        batch.append({**task, "claim_id": claim, "retry_no": retry})
            still_failed = []
            self._deliver_batch_concurrent(
                batch, {"sent": 0, "skipped": 0, "failed": 0}, http500_failures=still_failed,
                retry_breaker=CircuitBreaker(fail_threshold=breaker_threshold()),
            )
            self._schedule_manual_500_retry(still_failed, retry + 1)
        except Exception:
            logger.exception("手动推送 HTTP 500 补发失败 retry=%s", retry)

    def _deliver_with_log(
        self,
        *,
        template_id: str,
        instance_id: Optional[int],
        phone: str,
        external_id: Optional[str],
        kind: str,
        planned_str: str,
        delay_sec: float,
        idem_key: str,
        msg_text_fn,
        cur_dt: datetime,
        now_s: str,
        stats: Dict[str, int],
        send_fn: Optional[Callable[[str, str, str], SendResult]] = None,
    ) -> bool:
        """发一条并记账；返回是否**真的发出去了**（True=result 为 sent）。

        2026-10-28 方案A：notice 实例需要据此把状态从 pending 改成 sent。
        2026-11-13 冲刺模块二：实现重构为「主线程预处理 → 单任务直发 → 主线程记账」，
        与 _deliver_batch_concurrent 共用同一套幂等/记账语义。
        """
        task = self._prepare_delivery(
            template_id=template_id, instance_id=instance_id, phone=phone, external_id=external_id,
            kind=kind, planned_str=planned_str, delay_sec=delay_sec, idem_key=idem_key,
            msg_text_fn=msg_text_fn, cur_dt=cur_dt, now_s=now_s, stats=stats,
        )
        if task is None:
            return False
        active_send = send_fn or self.notifier.send_text
        send_res = active_send(task["external_id"], task["msg_text"], task["idem_key"])
        return self._record_delivery(task, send_res, format_dt(self.now()), stats)

    def push_now(self, template_id: str, actor: str = "system", now_dt: Optional[datetime] = None) -> Dict[str, int]:
        """2026-11-12 任务D：上传任务**一键推送**（创建者分级管理员专属测试按钮）。

        用户拍板语义（原话）：手动推送一条 + 当期定时提醒一条**内容一模一样的双发**
        ——测试场景用，管理员自行判断。实现刻意分链防重，两互不干扰、各自幂等：
          · 定时链 run_once：kind='remind'，planned_str=当天 remind_at 执行时刻
          · 手动链 push_now：kind='manual_push'，幂等键含「推送时刻 + 手机号序号」
        守卫：
          · 仅上传类模板（form/image/file）；notice 按 notice_times 自动发，拒绝手动推
          · 绕过锚点日/「推送时刻 < 提醒时刻」门：非锚点日也允许补建当期实例（软护栏另设）
          · 2026-11-20 切期改造：手动重推**全员照推不再跳过已完成**——
            已完成/已过截止成员照样收到消息，但链接打开即闭口（只读回看）；
            cancelled（资格取消）与成员停用仍不发送
          · 同一次调用内每 (phone,seq) 只发一次（_deliver_with_log 首试 retry=0）；
            发送失败留给 reminder_log 退避机制，不在本轮重试
          · 同模板冷却护栏在 state.check_manual_push_cooldown（API 层调用），本方法不重复判

        2026-11-13 修复一（2600 人推送防卡死）：拆成 prepare（校验+当期实例生成）+
        deliver（实际投递）两段；本方法 = 两段顺序执行，行为与历史完全一致（调度层直调、
        既有用例零改动）。API 层改为「请求内 prepare + 后台线程 deliver」——25QPS 下
        2600 人投递约 108 秒，绝不放进事件循环（否则 H5 白屏、网关 60s 超时）。
        """
        prep = self.push_now_prepare(template_id, actor=actor, now_dt=now_dt)
        return self.push_now_deliver(template_id, prep, actor=actor)

    def push_now_prepare(self, template_id: str, actor: str = "system",  # noqa: ARG002
                         now_dt: Optional[datetime] = None,
                         reprocess: bool = False,
                         skip_completed: bool = False,
                         reserve_variable_push: bool = False) -> Dict[str, Any]:
        """2026-11-13 修复一：一键推送·准备段（校验 + 当期实例生成，**不发送任何消息**）。

        返回 {template_id, pushed_at, period_key, deadline_at, instance_count}：
          · pushed_at = 时间基线，也是幂等键种子——deliver 必须用它保持时间一致；
          · 幂等键语义不变：同一个 prep 重放只会命中既有幂等记录，绝不二次发送。
        本段只做毫秒~秒级 DB 操作，供 API 请求内安全执行（asyncio.to_thread）。

        2026-11-19 需求一（同日多次推送）：reprocess=True 走批次键
        `{canonical}#YYYYMMDDHHMMSS`（同秒碰撞追加 -2/-3）。

        2026-11-20 切期改造（用户拍板，语义全面升级）：
          · 归属周期键 = canonical_period_key（周/月容器任务整周期一个键）；
          · reprocess 且 canonical 主批次仍存活 → 另起新批次；主批次已整批取消
            （成员变动/历史停用）→ 直接复活 canonical 键（对当前成员重新开放）；
          · **不再取消旧批次**：同周期多批次并存，防刷屏改由「H5 待办按归属周期
            去重 + 逾期流转」承担；
          · 生成后立即做两件收口：①已完成/已回执成员的副本同步为完成态
            （sync_batch_completion）；②已过截止的实例统一闭口（advance 流转）。
        """
        cur_dt = now_dt or self.now()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=SHANGHAI_TZ)
        now_s = format_dt(cur_dt)
        tpl = self.state.get_template(template_id, include_deleted=False)
        if not tpl or not tpl.get("enabled") or tpl.get("deleted"):
            raise BizError(404, "NOT_FOUND", "任务模板不存在或未启用")
        from .data_inbox_notice import config_for as media_config, prepare_push as prepare_media_push
        if media_config(tpl):
            return prepare_media_push(self, template_id, cur_dt, actor=actor, skip_completed=skip_completed)
        manual = tpl.get("is_manual", False)
        if tpl["kind"] == "notice" and not manual:
            raise BizError(400, "VALIDATION_FAILED", "通知类模板按通知时刻自动发送，不支持手动推送")
        # 2026-11-12 晚 · 不定期任务（菜单自选）：Pull 模式，与定时调度物理隔离——
        # 绝不主动推送催报，成员只能通过私聊【菜单】自主获取填报链接。
        if tpl.get("is_adhoc"):
            raise BizError(400, "VALIDATION_FAILED", "自主上报不支持推送，请在个人工作台发起上报")
        if variable_notice_config(tpl) or reserve_variable_push:
            return self._prepare_variable_notice(template_id, cur_dt, actor, reprocess,
                                                 skip_completed, reserve_variable_push)
        kind = canonical_period_kind(tpl)
        p_key = canonical_period_key(tpl, cur_dt)
        filter_delivered = skip_completed and not self.state.supports_push_completion_filter(tpl)
        variable_history = bool(manual and tpl["kind"] == "notice" and self.state.conn.execute(
            "SELECT 1 FROM task_instance i JOIN notice_receipt_view v ON v.instance_id=i.id "
            "WHERE i.template_id=? AND i.period_key=? "
            "AND JSON_EXTRACT(v.content_json, '$.variable_platform') IS NOT NULL LIMIT 1",
            (template_id, p_key),
        ).fetchone())
        if reprocess and (filter_delivered or variable_history or self.state.period_has_alive_instances(template_id, p_key)):
            # 确认补发或全员重推时，新批次与旧批次独立计幂等。
            p_key = self._next_batch_period_key(template_id, p_key, cur_dt)
        deadline_at = (tpl.get("manual_deadline_at") or NO_DEADLINE_SENTINEL) if manual else canonical_period_deadline(tpl, kind, cur_dt)
        if tpl["kind"] == "notice":
            deadline_at = format_dt(cur_dt + timedelta(hours=24))
        if manual and deadline_at <= now_s:
            raise BizError(400, "INVALID_DEADLINE", "任务已到截止时间，无法推送")
        if variable_history and not reprocess:
            # 旧的变量批次继续使用原快照，当前角色名单只用于新建批次。
            return {
                "template_id": template_id, "pushed_at": now_s, "period_key": p_key,
                "deadline_at": deadline_at, "instance_count": len(self.state.list_instances_for_period(template_id, p_key)),
                "new_batch": False, "synced_completed": 0, "skip_completed": skip_completed, "variable_notice": True,
            }
        # 2026-11-21 需求二：勾选「过滤本周期已完成/已回执成员」→ 只给未完成者建实例并推送；
        # 全员已完成时直接明确拒绝（不建空批次、不发消息）。
        unfinished: Optional[set] = None
        if skip_completed:
            completed = self.state.push_excluded_phones(tpl, p_key)
            deliverable = self.state.template_deliverable_members(tpl)
            unfinished = {str(m["phone"]) for m in deliverable} - completed
            if not unfinished:
                if filter_delivered:
                    if not deliverable:
                        raise BizError(400, "NO_DELIVERABLE_MEMBERS", "当前分组没有可投递成员")
                    raise BizError(400, "ALL_SENT", "当前可投递成员均已收到本通知，无需补发")
                raise BizError(400, "ALL_COMPLETED", "本周期全员已完成，无需推送")
        # 非锚点日也补建当期缺的实例（绕过 is_template_anchor_day / planned_dt 时间门）
        # 2026-11-20：canonical 主批次曾被整批取消时，先复活当前成员的已取消行
        # （INSERT OR IGNORE 撞唯一键会被静默吞掉，必须显式 UPDATE）。
        if reprocess and not filter_delivered:
            self.state.revive_cancelled_batch_rows(tpl["template_id"], p_key, deadline_at)
        instances = self.state.ensure_template_instances(
            tpl["template_id"], p_key, deadline_at, now_str=now_s, trigger_at=now_s,
            only_phones=unfinished,
        )
        # ① 同周期已完成/已回执成员的副本直接同步为完成态（闭口展示原提交内容）
        synced = self.state.sync_batch_completion(tpl["template_id"], p_key)
        # ② 已过截止的待办实例统一流转（pending → overdue，闭口显示「任务已截止」）
        self.state.advance_instance_statuses(cur_dt)
        refreshed = self.state.list_instances_for_period(tpl["template_id"], p_key)
        # instance_count 只数「当轮在册」的实例：随角色变动被取消（cancelled）的
        # 历史行不算本轮推送对象（放空模板 = 0，2026-11-17 口径回归）。
        alive = [i for i in (refreshed or instances)
                 if str(i.get("status") or "") not in ("cancelled", "expired")
                 and (not filter_delivered or i["phone"] in unfinished)]
        return {
            "template_id": tpl["template_id"], "pushed_at": now_s, "period_key": p_key,
            "deadline_at": deadline_at, "instance_count": len(alive),
            "new_batch": bool(reprocess), "synced_completed": int(synced),
            "skip_completed": bool(skip_completed), "unfinished_count": len(unfinished or ()),
        }

    def _prepare_variable_notice(self, template_id, now, actor, reprocess, skip_completed, reserve):
        from .variable_notice import validate

        now_s = format_dt(now)
        deadline = format_dt(now + timedelta(hours=24))
        state = self.state
        with state.lock, state.conn:
            row = state.conn.execute(
                "SELECT * FROM task_template WHERE template_id=? AND deleted=0 FOR UPDATE", (template_id,)
            ).fetchone()
            if not row or not row["enabled"]:
                raise BizError(404, "NOT_FOUND", "任务模板不存在或未启用")
            tpl = state._deserialize_template_row(row)
            config = variable_notice_config(tpl)
            if not config or tpl["kind"] != "notice" or not tpl["is_manual"]:
                raise BizError(409, "VARIABLE_NOTICE_CHANGED", "模板的变量表格配置已变更，请刷新后重试")
            _, members = validate(state, tpl["owner_id"], tpl["text_tpl"], config, lock=True)
            platform = config["platform"]
            if platform not in (self.notifiers or {state.platform: self.notifier}):
                raise BizError(503, "PUSH_UNAVAILABLE", "当前办公软件平台的投递通道未就绪")
            p_key = self._next_batch_period_key(template_id, "once", now) if reprocess else "once"
            prior = state.list_instances_for_period(template_id, p_key)
            if reserve:
                state.check_manual_push_cooldown(template_id, actor=actor, now_dt=now)
                if prior:
                    raise BizError(409, "VARIABLE_NOTICE_ALREADY_PUSHED", "该模板已受理推送，请刷新后确认重推")
            if skip_completed:
                completed = state.push_excluded_phones(tpl, p_key)
                members = [member for member in members if member["phone"] not in completed]
                if not members:
                    if not state.supports_push_completion_filter(tpl):
                        raise BizError(400, "ALL_SENT", "当前可投递成员均已收到本通知，无需补发")
                    raise BizError(400, "ALL_COMPLETED", "本周期全员已完成，无需推送")
            if not prior:
                prior = self._save_variable_notice_batch(tpl, p_key, now_s, deadline, platform, members)
            synced = state.sync_batch_completion(template_id, p_key) if reprocess else 0
        return {
            "template_id": template_id, "period_key": p_key, "pushed_at": now_s, "deadline_at": deadline,
            "instance_count": len(prior), "new_batch": reprocess, "synced_completed": synced,
            "skip_completed": skip_completed, "variable_notice": True,
        }

    def _save_variable_notice_batch(self, tpl, period, now_s, deadline, platform, members):
        from .notice_media import notice_receipt_config

        state, template_id = self.state, tpl["template_id"]
        mode, phrase = notice_receipt_config(tpl)
        receipt = (tpl["spec_json"] or {}).get("notice_receipt") or {}
        media = self._notice_snapshot_media(tpl, period, 1, now_s, {}, capture_keys=True)
        if media is None:
            raise BizError(400, "NOTICE_MEDIA_UNAVAILABLE", "通知附件不可用，请重新上传")
        state.conn.executemany(
            "INSERT INTO task_instance(template_id, phone, name_snap, dept_snap, period_key, status, "
            "deadline_at, created_at, owner_id, receipt_phrase, receipt_platform, receipt_mode) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)",
            [(template_id, m["phone"], m["name"], (m["dept_path"] or m["dept"] or "")[:200] or None, period,
              deadline, now_s, tpl["owner_id"], phrase, platform, mode) for m in members],
        )
        by_phone = {member["phone"]: member for member in members}
        instances = state.list_instances_for_period(template_id, period)
        snapshots = []
        for inst in instances:
            member = by_phone[inst["phone"]]
            snapshots.append((inst["id"], json.dumps({
                "title": tpl["name"], "body": member["body"],
                "published_at": now_s, "media": media, "variable_platform": platform,
                "receipt_guide_text": receipt.get("receipt_guide_text"),
                "external_id": member["external_id"], "external_type": member["external_type"],
            }, ensure_ascii=False)))
        state.conn.executemany(
            "INSERT INTO notice_receipt_view(instance_id, content_json) VALUES (?, ?)", snapshots,
        )
        return instances

    def _load_variable_notice_batch(self, template_id, period):
        rows = self.state.conn.execute(
            "SELECT v.instance_id, v.content_json FROM notice_receipt_view v "
            "JOIN task_instance i ON i.id=v.instance_id WHERE i.template_id=? AND i.period_key=?",
            (template_id, period),
        ).fetchall()
        views = {row["instance_id"]: json.loads(row["content_json"]) for row in rows}
        return [{**inst, "notice_view": view} for inst in self.state.list_instances_for_period(template_id, period)
                if (view := views.get(inst["id"])) and view.get("variable_platform")]

    def _next_batch_period_key(self, template_id: str, canonical: str, cur_dt: datetime) -> str:
        """批次键同秒碰撞兜底：`…#HHMMSS` 已存在实例则追加 -2 / -3（while 该键已有实例）。"""
        base = batch_period_key(canonical, cur_dt)
        candidate, seq = base, 1
        while self.state.list_instances_for_period(template_id, candidate):
            seq += 1
            candidate = f"{base}-{seq}"
        return candidate

    def push_now_deliver(self, template_id: str, prep: Dict[str, Any],
                         actor: str = "system") -> Dict[str, int]:  # noqa: ARG002
        """2026-11-13 修复一：一键推送·投递段（后台线程执行，绝不占用事件循环）。

        prep 来自 push_now_prepare；p_key/pushed_at 固定（重放同 prep → 幂等 0 新增）。
        上传任务整批准备后交给 _deliver_batch_concurrent，复用线程上限、令牌桶和熔断。
        """
        if prep.get("media_planned_at"):
            from .data_inbox_notice import execute_push as execute_media_push
            return execute_media_push(self, template_id, prep, self.now())
        cur_dt = parse_dt(str(prep.get("pushed_at") or ""))
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=SHANGHAI_TZ)
        now_s = format_dt(cur_dt)
        p_key = str(prep.get("period_key") or "")
        tpl = self.state.get_template(template_id, include_deleted=False)
        if not tpl or not tpl.get("enabled") or tpl.get("deleted"):
            raise BizError(404, "NOT_FOUND", "任务模板不存在或未启用")
        manual = tpl.get("is_manual", False)
        if tpl["kind"] == "notice" and not manual:
            raise BizError(400, "VALIDATION_FAILED", "通知类模板按通知时刻自动发送，不支持手动推送")
        # 2026-11-19 需求一：手动模板的 period_key 除 'once' 外还允许重推批次键 once#…
        if (manual and p_key != "once" and not p_key.startswith("once#")) or tpl.get("is_adhoc"):
            raise BizError(400, "VALIDATION_FAILED", "任务的推送配置已变更")
        instances = (self._load_variable_notice_batch(template_id, p_key) if prep.get("variable_notice")
                     else self.state.list_instances_for_period(template_id, p_key))

        # 2026-11-21 需求二：勾选过滤时，已完成/已回执成员本轮不推送（只向未完成人员发）。
        skip_completed = bool(prep.get("skip_completed"))
        push_note = prep.get("push_note", "")

        if tpl["kind"] == "notice":
            if not self.state.supports_push_completion_filter(tpl):
                # 同一纯通知的批次按投递顺序复核，避免前一批投递中时，补发又向同一人发送。
                with self._broadcast_push_locks.setdefault(tpl["template_id"], Lock()):
                    if skip_completed:
                        sent = self.state.push_excluded_phones(tpl, p_key)
                        instances = [inst for inst in instances if inst["phone"] not in sent]
                    return self._push_manual_notice(tpl, instances, cur_dt, p_key, push_note=push_note)
            return self._push_manual_notice(tpl, instances, cur_dt, p_key,
                                            skip_completed=skip_completed, push_note=push_note)

        completed_phones = (self.state.period_completed_phones(template_id, p_key) if skip_completed else set())
        stats = {"sent": 0, "skipped": 0, "failed": 0, "pushed_instances": 0}
        heading = f"【任务提醒】{tpl['name']}\n"
        if push_note:
            heading += f"【补充提醒】{push_note}\n"
        push_seq: Dict[str, int] = {}
        batch: List[Dict[str, Any]] = []
        target_platform = self._template_platform(tpl)
        for inst in instances:
            inst_status = str(inst["status"] or "")
            # 2026-11-20 切期改造（用户拍板，方案B「全员照推 + 通道智能闭口」）：
            # pending / overdue / rejected / submitted / approved 均照发（不去重已完成）；
            # cancelled（资格取消）/ expired（过期归档）不打扰。
            if inst_status not in ("pending", "overdue", "rejected", "submitted", "approved"):
                continue
            # 2026-11-21 需求二：跳过已完成/已回执成员（只向未完成人员推送）
            if skip_completed and str(inst["phone"]) in completed_phones:
                continue
            # 闭口判定（先于消息渲染，与 H5 服务端口径一致）：
            #   · 已完成（submitted/approved）→ 只读回看本周期原提交内容；
            #   · 已过截止（rejected 按重交窗口）→ 闭口显示「任务已截止」；
            #   · 其余（未完成且未过截止）→ 正常开放提交通道。
            readonly_reason: Optional[str] = None
            if inst_status in ("submitted", "approved"):
                readonly_reason = "completed"
            else:
                # rejected 以「驳回 + 24h」重交窗口为有效截止；无截止哨兵天然恒开
                eff_dl = (calc_resubmit_deadline(str(inst["deadline_at"] or ""), inst.get("reviewed_at"))
                          if inst_status == "rejected" else str(inst["deadline_at"] or ""))
                if eff_dl <= now_s:
                    readonly_reason = "closed"
            # 成员账号被停用/移出 → 不推送（四-5 口径）
            if not self.state.is_member_active_for_roles(str(inst["phone"]), tpl.get("role_ids") or []):
                continue
            phone = str(inst["phone"])
            seq = push_seq.get(phone, 0) + 1
            push_seq[phone] = seq

            def _make_push_msg(instance=inst, template=tpl, ro=readonly_reason) -> str:
                rendered = render_text_tpl(
                    template["text_tpl"], member_name=instance["name_snap"], member_dept=instance["dept_snap"],
                    template_name=template["name"], deadline_at=instance["deadline_at"], period=template["period"], ref_dt=cur_dt,
                )
                h5_url, _ = self.build_h5_submit_url(
                    phone=instance["phone"], template_id=template["template_id"],
                    period_key_val=instance["period_key"], instance_id=int(instance["id"]),
                )
                dl_disp = format_deadline_display(instance["deadline_at"], ref_dt=cur_dt)
                # 与 run_once 定时提醒同版式（同名内容双发是用户拍板的特批场景）；
                # 闭口链接打开后由 H5 服务端窗口判定兜底（已提交→只读回看；已截止→无法提交）。
                if ro == "completed":
                    done_disp = (format_deadline_display(str(instance.get("submitted_at") or ""), ref_dt=cur_dt)
                                 if instance.get("submitted_at") else "")
                    edit_guidance = (
                        "如需修改提交内容，请前往「个人任务工作台 → 提交记录」修改提交。\n"
                        if effective_instance_deadline(instance) > now_s else ""
                    )
                    return (
                        f"{heading}{rendered.rstrip()}\n\n"
                        f"截止时间：{dl_disp}\n"
                        + (f"你已在本周期完成该任务（{done_disp}）。\n" if done_disp else "你已在本周期完成该任务。\n")
                        + f"{edit_guidance}点击链接可查看已提交内容：\n{h5_url}"
                    )
                if ro == "closed":
                    return (
                        f"{heading}{rendered.rstrip()}\n\n"
                        f"任务已截止（截止时间：{dl_disp}），无法提交。\n"
                        f"点击链接可查看任务详情：\n{h5_url}"
                    )
                return (
                    f"{heading}{rendered.rstrip()}\n\n"
                    f"截止时间：{dl_disp}\n"
                    f"提交入口（点击链接打开上传任务）：\n{h5_url}"
                )

            # 先提交幂等占位和 H5 令牌，再交给工作线程投递。
            with self.state.conn:
                for platform, ext_id, ext_type, nt in self._targets_for(phone, only_platform=target_platform):
                    # 幂等键带推送时刻 + 同号序号：同一次推送内不同实例不撞键；
                    # 同一批次的重复调用仍抢占 retry=0，补发单独占位。
                    base_idem = make_idem_key(tpl["template_id"], phone, p_key, "manual_push", seq,
                                              "" if manual else f"{now_s}|push|{seq}")
                    idem = self._idem_for(base_idem, platform)
                    task = self._prepare_delivery(
                        template_id=tpl["template_id"], instance_id=int(inst["id"]), phone=inst["phone"],
                        external_id=ext_id, kind="manual_push", planned_str=now_s, delay_sec=0,
                        idem_key=idem, msg_text_fn=_make_push_msg, cur_dt=cur_dt, now_s=now_s, stats=stats,
                        claim=True, once=True,
                    )
                    if task is None:
                        continue
                    task["send_fn"] = functools.partial(nt.send_text, receive_type=ext_type)
                    if (platform or self.state.platform) == "zdxlz" and inst["first_sent_at"] is None:
                        task["manual_retry_target"] = (platform or self.state.platform, ext_type)
                    batch.append(task)
        http500_failures = []
        results = self._deliver_batch_concurrent(batch, stats, http500_failures=http500_failures)
        self._schedule_manual_500_retry(http500_failures)
        stats["pushed_instances"] = len({task["instance_id"] for task, ok in zip(batch, results) if ok})
        return stats

    @staticmethod
    def _notice_body(template, instance, now, values):
        if view := instance.get("notice_view"):
            return view["body"]
        return render_text_tpl(
            template["text_tpl"], member_name=instance["name_snap"], member_dept=instance.get("dept_snap"),
            template_name=template["name"], deadline_at=None, period=template["period"], ref_dt=now, extra_vars=values,
        ).strip()

    def _notice_images(self, tpl, period, seq, now_s, values, *, require_available=False):
        """优先使用通知条目中的所有上传图片，再兼容旧字段和旧数据看板。"""
        from .notice_media import asset_path, get_asset
        from .state import resolve_notice_image

        primary = str(tpl.get("attach_image_path") or "").strip()
        spec = tpl.get("spec_json")
        items = spec.get("notice_items") if isinstance(spec, dict) else None
        images = {}
        emitted = set()
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("format") == "image" and item.get("asset_id"):
                    asset_id = item["asset_id"]
                    asset = get_asset(self.state, asset_id)
                    path = asset_path(self.state, asset) if asset and asset["owner_id"] == tpl["owner_id"] else None
                    if asset_id not in emitted:
                        emitted.add(asset_id)
                        yield str(path) if path else None, asset["file_name"] if asset else None, asset_id, False
                if isinstance(item, dict) and item.get("format") in ("file", "image") and item.get("image_path"):
                    rel = str(item["image_path"]).strip()
                    if resolve_notice_image(self.state.data_dir, rel) is not None:
                        images.setdefault(rel, item.get("file_caption") or item.get("file_name"))
        if not images and primary:
            images[primary] = tpl.get("attach_image_name")
        if images or emitted:
            for rel, title in images.items():
                target = resolve_notice_image(self.state.data_dir, rel)
                if target is not None and target.is_file():
                    yield str(target), title, rel, rel == primary
                elif require_available:
                    yield None, title, rel, rel == primary
            return

        data_keys = tpl.get("data_keys") or []
        if not tpl.get("attach_image") or not any(str(values.get(dk["key"]) or "").strip() for dk in data_keys):
            return
        try:
            from .dashboard import render_snapshot_dashboard

            target = Path(self.state.data_dir).resolve() / "dashboards" / f"{tpl['template_id']}_{period}_{seq}.png"
            render_snapshot_dashboard(title=f"{tpl['name']} · 数据看板", subtitle=f"{period} · {get_branding()['brand_name']}",
                                      data_keys=data_keys, values=values, out_path=str(target),
                                      note=f"数据截至 {now_s} · 数据来源：人工填报")
        except Exception as exc:
            logger.warning("通知看板生成失败 template=%s: %s", tpl["template_id"], exc)
            if require_available:
                yield None, tpl.get("attach_image_name"), "dashboard", True
            return
        yield str(target), tpl.get("attach_image_name"), "dashboard", True

    def _notice_asset_url(self, instance, asset_id: str) -> str:
        if not self.public_base_url:
            return ""
        token = self.state.issue_h5_token(instance["phone"], instance["template_id"], asset_id, int(instance["id"]),
                                          purpose="notice_asset")
        return f"{self.public_base_url}/h5/notice-media?token={token}"

    @staticmethod
    def _prepare_notice_native(prepare, source, asset):
        try:
            return prepare(source, asset)
        except Exception as exc:  # noqa: BLE001
            status_code = getattr(exc, "status_code", None)
            return SendResult(
                False, "failed",
                status_code=status_code if isinstance(status_code, int) else None,
                retryable=False,
                error=f"UPLOAD_FAILED:{exc}"[:255],
            )

    @staticmethod
    def _native_notice_sender(notifier, source, asset, external_id, external_type, idem, prepared, channel):
        kind = asset["kind"]
        prepare = getattr(notifier, "prepare_notice_attachment", None)
        if callable(prepare):
            def send_prepared():
                fields = prepared[channel]
                if isinstance(fields, SendResult):
                    return fields
                return notifier.send_prepared_notice(external_id, kind, fields, idem, external_type)

            return send_prepared
        if kind == "image" and channel != "zdxlz" and callable(getattr(notifier, "send_image", None)):
            return functools.partial(notifier.send_image, external_id, source, idem)
        send = getattr(notifier, "send_notice_attachment", None)
        return functools.partial(send, external_id, source, asset, idem, external_type) if callable(send) else None

    def _notice_media_parts(self, tpl, period, seq, now_s, values, *, require_available=False):
        from .notice_media import asset_path, get_asset

        for source, title, key, legacy in self._notice_images(
            tpl, period, seq, now_s, values, require_available=require_available,
        ):
            yield source, {"kind": "image", "file_name": title or "数据图片"}, key, legacy

        items = (tpl.get("spec_json") or {}).get("notice_items") or []
        for kind in ("file", "video"):
            for item in items:
                if item.get("format") != kind or not item.get("asset_id"):
                    continue
                key = item["asset_id"]
                asset = get_asset(self.state, key)
                source = asset_path(self.state, asset) if asset and asset["owner_id"] == tpl["owner_id"] else None
                yield str(source) if source else None, asset or {"kind": kind}, key, False

    def _deliver_notice_media_part(self, tpl, targets, period, seq, planned_str, now_s, stats, once,
                                   source, asset, key, legacy):
        delivered = set()
        if not source:
            logger.warning("通知附件不可用 template=%s asset=%s", tpl["template_id"], key)
            targets.clear()
            return delivered

        template_id = tpl["template_id"]
        media_kind, link_kind, action = MEDIA_DELIVERY[asset["kind"]]
        plan = f"{'once' if once else planned_str}|{key}"
        cur_dt = parse_dt(now_s)
        prepared, prepare_by_channel = {}, {}
        media_batch, media_targets, fallback_targets = [], [], []
        pending = list(targets.items())

        def claim(target, kind, idem):
            inst, external_id, _, _ = targets[target]
            task = self._prepare_delivery(
                template_id=template_id, instance_id=target[0], phone=inst["phone"],
                external_id=external_id, kind=kind, planned_str=planned_str, delay_sec=0,
                idem_key=idem, msg_text_fn=lambda: "", cur_dt=cur_dt, now_s=now_s,
                stats=stats, claim=True, once=once,
            )
            if task:
                task["eligible"] = functools.partial(self._instance_still_deliverable, target[0], "notice")
                task["preserve_delivery_target"] = True
            return task

        def send_native(_id, _text, _idem, *, send):
            return send()

        for offset in range(0, len(pending), 400):
            with self.state.lock, self.state.conn:
                for target, (inst, external_id, external_type, notifier) in pending[offset:offset + 400]:
                    _, channel = target

                    def idem_for(part, when):
                        return self._idem_for(make_idem_key(template_id, inst["phone"], period,
                                                            part, seq, when), channel)

                    media_idem = idem_for(media_kind, plan)
                    link_idem = self._link_idem(idem_for(link_kind, plan) if asset["kind"] == "image" else media_idem)
                    known_sent = self.state.has_sent_reminder
                    if known_sent(media_idem) or known_sent(link_idem):
                        continue
                    if legacy and not once and (known_sent(idem_for(media_kind, planned_str))
                                                or known_sent(self._link_idem(idem_for(link_kind, planned_str)))):
                        continue

                    previous = self.state.get_reminder_by_idem_key(media_idem, sent_only=False)
                    error = (previous or {}).get("error") or ""
                    if error.startswith((_TIMEOUT_UNKNOWN_PREFIX, "MEDIA_LINK_FALLBACK:" + _TIMEOUT_UNKNOWN_PREFIX)):
                        targets.pop(target, None)
                        continue
                    native = self._native_notice_sender(
                        notifier, source, asset, external_id, external_type, media_idem, prepared, channel,
                    )
                    if not native or error.startswith(("IMAGE_LINK_FALLBACK:", "MEDIA_LINK_FALLBACK:")):
                        fallback_targets.append((target, link_idem))
                        continue
                    task = claim(target, media_kind, media_idem)
                    if not task:
                        if not (known_sent(media_idem) or known_sent(link_idem)):
                            targets.pop(target, None)
                        continue
                    prepare = getattr(notifier, "prepare_notice_attachment", None)
                    if callable(prepare):
                        prepare_by_channel.setdefault(channel, prepare)
                    task["send_fn"] = functools.partial(send_native, send=native)
                    task["allow_media_fallback"] = True
                    media_batch.append(task)
                    media_targets.append((target, link_idem))

        # 附件上传只做一次，工作线程启动后共用准备结果。
        for channel, prepare in prepare_by_channel.items():
            prepared[channel] = self._prepare_notice_native(prepare, source, asset)
        phase_stats = {"sent": 0, "skipped": 0, "failed": 0}
        outcomes = []
        successes = self._deliver_batch_concurrent(media_batch, phase_stats, outcomes=outcomes)
        for (target, link_idem), sent, result in zip(media_targets, successes, outcomes):
            if sent:
                delivered.add(target[0])
            elif self._can_fallback_notice_media(result):
                stats["failed"] += 1
                fallback_targets.append((target, link_idem))
            else:
                targets.pop(target, None)

        # 兜底有独立的幂等占位，原生明确失败后才允许生成链接并发给成员。
        link_batch, link_targets = [], []
        legacy_url = None
        asset_key = bool(re.fullmatch(r"[0-9a-f]{32}", key))

        def send_link(external_id, text, idem, *, send, receive_type):
            if not text:
                return SendResult(False, "failed", error="NOTICE_MEDIA_UNAVAILABLE")
            return send(external_id, text, idem, receive_type=receive_type)

        for offset in range(0, len(fallback_targets), 400):
            with self.state.lock, self.state.conn:
                for target, link_idem in fallback_targets[offset:offset + 400]:
                    inst, _, external_type, notifier = targets[target]
                    task = claim(target, link_kind, link_idem)
                    if not task:
                        if not self.state.has_sent_reminder(link_idem):
                            targets.pop(target, None)
                        continue
                    try:
                        if asset_key:
                            url = self._notice_asset_url(inst, key)
                        else:
                            if legacy_url is None:
                                legacy_url = self._publish_image_link(source, asset["file_name"]) or ""
                            url = legacy_url
                    except Exception as exc:  # noqa: BLE001
                        self.state.complete_claimed_reminder(
                            task["claim_id"], sent_at=None, result="failed", error=f"EXC:{exc}"[:120],
                        )
                        stats["failed"] += 1
                        targets.pop(target, None)
                        continue
                    if url:
                        task["msg_text"] = self._notice_media_link_text(asset["file_name"], action, url)
                    task["send_fn"] = functools.partial(send_link, send=notifier.send_text, receive_type=external_type)
                    link_batch.append(task)
                    link_targets.append(target)

        link_stats = {"sent": 0, "skipped": 0, "failed": 0}
        for target, sent in zip(link_targets, self._deliver_batch_concurrent(link_batch, link_stats)):
            if sent:
                delivered.add(target[0])
            else:
                targets.pop(target, None)
        stats["failed"] += link_stats["failed"]
        if once:
            stats["sent"] += phase_stats["sent"] + link_stats["sent"]
        return delivered

    def _deliver_notice_text_part(self, tpl, targets, period, seq, planned_str, now, stats, *,
                                  values, once, receipt=False, link_message=None, push_note=""):
        batch, batch_targets = [], []
        now_s = format_dt(now)
        kind = "notice_receipt" if receipt else "notice"
        pending = list(targets.items())
        for offset in range(0, len(pending), 400):
            with self.state.conn:
                for target, (inst, external_id, external_type, notifier) in pending[offset:offset + 400]:
                    instance_id, channel = target
                    if receipt:
                        phrase = inst.get("receipt_phrase")
                        prior_prompt = inst.get("receipt_prompt_at")
                        if not phrase or (prior_prompt and (once or prior_prompt >= planned_str)):
                            continue
                        title = (inst.get("notice_view") or {}).get("title") or tpl["name"]
                        message = (f"【{get_branding()['bot_name']}】以上为《{title}》通知内容，"
                                   f"查收后请直接回复「{phrase}」即可完成确认登记。")
                    else:
                        message = self._notice_body(tpl, inst, now, values)
                        if push_note:
                            if message.startswith("【通知提醒】"):
                                title, _, message = message.partition("\n")
                            else:
                                name = (inst.get("notice_view") or {}).get("title") or tpl["name"]
                                title = f"【通知提醒】{name}"
                            message = f"{title}\n【补充提醒】{push_note}" + (f"\n{message}" if message else "")
                        if not message:
                            continue
                    # 一次性通知正文沿用旧键，已发出的历史通知保持去重。
                    base = (make_idem_key(tpl["template_id"], inst["phone"], period, kind)
                            if once else make_idem_key(tpl["template_id"], inst["phone"], period, kind, seq, planned_str))
                    idem = self._idem_for(base, channel)
                    task = self._prepare_delivery(
                        template_id=tpl["template_id"], instance_id=instance_id, phone=inst["phone"],
                        external_id=external_id, kind=kind, planned_str=planned_str, delay_sec=0,
                        idem_key=idem,
                        msg_text_fn=functools.partial(link_message, inst) if link_message else lambda: message,
                        cur_dt=now, now_s=now_s,
                        stats=stats, claim=True, once=once,
                    )
                    if task:
                        if not task["msg_text"]:
                            self.state.complete_claimed_reminder(
                                task["claim_id"], sent_at=None, result="failed", error="NOTICE_VIEW_UNAVAILABLE",
                            )
                            stats["failed"] += 1
                            targets.pop(target)
                            continue
                        task["send_fn"] = functools.partial(notifier.send_text, receive_type=external_type)
                        task["receipt_prompt"] = receipt
                        batch.append(task)
                        batch_targets.append(target)
                    elif not self.state.has_sent_reminder(idem):
                        targets.pop(target)
        delivered = set()
        for target, sent in zip(batch_targets, self._deliver_batch_concurrent(batch, stats)):
            if sent:
                delivered.add(target[0])
            else:
                targets.pop(target)
        return delivered

    def supports_inbox_notice(self, platform):
        notifier = (self.notifiers or {self.state.platform: self.notifier}).get(platform)
        return callable(getattr(notifier, "send_text", None))

    def _inbox_recipient_eligible(self, job, instance_id, platform, external_id, external_type):
        tpl = self.state.get_template(job["template_id"])
        inst = self.state.get_instance(instance_id)
        if (not tpl or not inst or inst["status"] not in ("pending", "sent")
                or (tpl["spec_json"] or {}).get("data_source_key") != job["source_key"]
                or variable_notice_config(tpl) or tpl["owner_id"] != inst["owner_id"]
                or not self.state._template_owner_enabled(tpl["owner_id"])
                or platform not in self.state._owner_allowed_platforms(tpl["owner_id"])
                or self._template_platform(tpl) != platform or self.state.instance_close_reason(inst, tpl)):
            return False
        target = self.state.get_delivery_target(inst["phone"], platform=platform)
        return bool(target and (target["external_id"], target.get("external_type") or "user")
                    == (external_id, external_type))

    def deliver_inbox_notice(self, job, items, now, stats, *, push_note=""):
        """逐项投递导语和附件，每阶段复用并发引擎与发前占位。"""
        from .notice_media import store_asset
        from .data_inbox_notice import media_filename

        tpl = self.state.get_template(job["template_id"])
        if (not tpl or not tpl["enabled"] or not tpl["role_ids"]
                or (tpl["spec_json"] or {}).get("data_source_key") != job["source_key"]
                or variable_notice_config(tpl)):
            return 0
        platform = self._template_platform(tpl)
        if (not self.state._template_owner_enabled(tpl["owner_id"])
                or platform not in self.state._owner_allowed_platforms(tpl["owner_id"])
                or not self.supports_inbox_notice(platform)):
            return 0
        notifier = (self.notifiers or {self.state.platform: self.notifier})[platform]
        recipients = []
        for inst in self.state.list_instances_for_period(tpl["template_id"], job["batch_key"]):
            target = self.state.get_delivery_target(inst["phone"], platform=platform)
            if target and target["external_id"]:
                recipients.append((inst, target["external_id"], target.get("external_type") or "user"))

        now_s = format_dt(now)
        def send_phase(targets_in, sequence, kind, message_for, *, media=None, falling_back=False):
            tasks, targets = [], []
            for offset in range(0, len(targets_in), 400):
                with self.state.lock, self.state.conn:
                    for inst, external_id, external_type in targets_in[offset:offset + 400]:
                        idem = self._idem_for(make_idem_key(tpl["template_id"], inst["phone"],
                                                           job["batch_key"], kind, sequence, job["planned_at"]), platform)
                        if falling_back:
                            idem = self._link_idem(idem)
                        task = self._prepare_delivery(
                            template_id=tpl["template_id"], instance_id=inst["id"], phone=inst["phone"],
                            external_id=external_id, kind=kind, planned_str=job["planned_at"][:19],
                            delay_sec=0, idem_key=idem, msg_text_fn=functools.partial(message_for, inst),
                            cur_dt=now, now_s=now_s,
                            stats=stats, claim=True, once=True,
                        )
                        if not task:
                            continue
                        task["eligible"] = functools.partial(self._inbox_recipient_eligible, job, inst["id"],
                                                             platform, external_id, external_type)
                        task["delivery_platform"] = platform
                        if media is None:
                            task["send_fn"] = functools.partial(notifier.send_text, receive_type=external_type)
                        else:
                            source, asset, prepared = media
                            native = self._native_notice_sender(notifier, source, asset, external_id,
                                                                external_type, idem, prepared, platform)
                            task["send_fn"] = lambda _id, _text, _idem, send=native: (
                                send() if send else SendResult(False, "failed", error="NATIVE_MEDIA_UNAVAILABLE"))
                            task["allow_media_fallback"] = bool(self.public_base_url)
                        tasks.append(task)
                        targets.append((inst, external_id, external_type))
            outcomes = []
            successes = self._deliver_batch_concurrent(tasks, stats, outcomes=outcomes)
            delivered = [target for target, ok in zip(targets, successes) if ok]
            failed = [target for target, res in zip(targets, outcomes) if self._can_fallback_notice_media(res)]
            return delivered, failed

        if push_note:
            recipients, _ = send_phase(recipients, 0, "notice", lambda _: f"【补充提醒】{push_note}")
        for sequence, item in enumerate(items, 1):
            if item["caption"].strip():
                recipients, _ = send_phase(recipients, sequence, "notice", lambda _: item["caption"])
            if not recipients:
                break
            source = item["path"]
            name = media_filename(item, Path(source))
            asset = {"kind": item["kind"], "file_name": name, "mime": item["mime"], "size": item["size"]}
            prepare = getattr(notifier, "prepare_notice_attachment", None)
            prepared = {platform: self._prepare_notice_native(prepare, source, asset)} if callable(prepare) else {}
            native_kind, link_kind, action = MEDIA_DELIVERY[item["kind"]]
            if sequence == len(items):
                native_kind, link_kind = "inbox_media_end", "inbox_link_end"
            recipients, failed = send_phase(recipients, sequence, native_kind, lambda _: "",
                                            media=(source, asset, prepared))
            if failed and self.public_base_url:
                with Path(source).open("rb") as stream:
                    stored = store_asset(self.state, tpl["owner_id"], item["kind"], name, stream, item["size"],
                                         inbox=True)
                def link_for(inst):
                    url = self._notice_asset_url(inst, stored["asset_id"])
                    return self._notice_media_link_text(name, action, url)

                fallback_delivered, _ = send_phase(failed, sequence, link_kind, link_for, falling_back=True)
                recipients.extend(fallback_delivered)
            if not recipients:
                break
        with self.state.lock, self.state.conn:
            for inst, _, _ in recipients:
                self.state.update_instance_status(inst["id"], "sent")
        return len(recipients)

    def _notice_snapshot_media(self, tpl, period, seq, now_s, values, *, capture_keys=False):
        from mimetypes import guess_type
        from .notice_receipts import media_path

        root = Path(self.state.data_dir).resolve()
        media = []
        for source, asset, key, legacy in self._notice_media_parts(
            tpl, period, seq, now_s, values, require_available=True,
        ):
            if not source or not Path(source).is_relative_to(root):
                return None
            relative = Path(source).relative_to(root).as_posix()
            path = media_path(self.state, relative)
            if path is None:
                return None
            try:
                size = asset.get("size") or path.stat().st_size
            except OSError:
                return None
            item = {
                "kind": asset["kind"], "name": asset["file_name"], "relative": relative,
                "size": int(size), "mime": asset.get("mime") or guess_type(path.name)[0] or "application/octet-stream",
            }
            if capture_keys:
                item.update(key=key, legacy=legacy)
            media.append(item)
        return media

    def _notice_link_message(self, tpl, period, seq, planned_str, now, values):
        from .notice_receipts import issue_link, load_view, save_view

        media = None

        def message(inst):
            nonlocal media
            if not self.public_base_url:
                return ""
            view = inst.get("notice_view") or load_view(self.state, inst["id"])
            if view is None:
                if media is None:
                    media = self._notice_snapshot_media(tpl, period, seq, format_dt(now), values)
                    if media is None:
                        return ""
                view = save_view(self.state, inst["id"], {
                    "title": tpl["name"], "body": self._notice_body(tpl, inst, now, values),
                    "published_at": planned_str, "media": media,
                })
            if not view:
                return ""
            # 2026-11-20：link 模式收尾只发「引导语 + 确认链接」。正文已在上一步完整投递，
            # 再拼 100 字摘要会在聊天里重复一大段内容（用户反馈的「尾部重复正文摘要」）。
            # 2026-11-20 需求 A：spec.notice_receipt.receipt_guide_text（选填）可自定义第二行
            # 引导语；留空回退默认「请打开链接阅读完整通知，点击「{短语}」确认。」
            spec = tpl.get("spec_json") if isinstance(tpl.get("spec_json"), dict) else {}
            guide = str(((spec.get("notice_receipt") or {}) if isinstance(spec.get("notice_receipt"), dict) else {})
                        .get("receipt_guide_text") or "").strip()
            if view.get("variable_platform"):
                guide = view.get("receipt_guide_text") or ""
            second_line = guide or f"请打开链接阅读完整通知，点击「{inst['receipt_phrase']}」确认。"
            link = self.public_base_url.rstrip("/") + issue_link(self.state, inst)
            return (f"【{get_branding()['bot_name']}】您收到《{view['title']}》通知。\n"
                    f"{second_line}\n{link}")

        return message

    def _deliver_notice(self, tpl, instances, period, seq, planned_str, now, values, stats, *,
                        once=False, push_note="", completed=None):
        """通知投递主链：正文 → 媒体 → 收尾（文本回执短语 / H5 确认链接）。

        2026-11-19 需求四（link 模式完整投递）：**所有接收人（含 receipt_mode='link'）
        都先收正文与全部附件**，最后才按模式分流收尾：
          · text 模式 → 追加「回复短语即可确认」提示（原逻辑）；
          · link 模式 → 追加 1 条 H5 确认链接（正文摘要 + 完整通知入口）。
        与后台预览（NoticePhonePreview）的渲染顺序一一对应，做到所见即所得。
        """
        snapshot = (instances[0].get("notice_view") or {}) if instances else {}
        platform = snapshot.get("variable_platform") or self._template_platform(tpl)
        if snapshot and platform not in (self.notifiers or {self.state.platform: self.notifier}):
            return 0
        targets = {
            (int(inst["id"]), channel): (inst, external_id, external_type, notifier)
            for inst in instances
            for channel, external_id, external_type, notifier in self._targets_for(inst["phone"], only_platform=platform)
            if external_id
            and (not snapshot or (external_id, external_type) ==
                 (inst["notice_view"]["external_id"], inst["notice_view"]["external_type"]))
        }
        delivered = set()
        # ① 正文：发给全部 targets（正文为空时 _deliver_notice_text_part 内自然跳过）
        delivered.update(self._deliver_notice_text_part(
            tpl, targets, period, seq, planned_str, now, stats, values=values, once=once, push_note=push_note,
        ))
        # ② 媒体：图片 → 文件 → 视频（原生优先 + H5 链接兜底，顺序不动）
        now_s = format_dt(now)
        if targets:
            if snapshot:
                from .notice_receipts import media_path

                parts = [
                    (str(path) if (path := media_path(self.state, item["relative"])) else None,
                     {**item, "file_name": item["name"]}, item["key"], item["legacy"])
                    for item in snapshot["media"]
                ]
            else:
                parts = self._notice_media_parts(tpl, period, seq, now_s, values)
            for part in parts:
                delivered.update(self._deliver_notice_media_part(
                    tpl, targets, period, seq, planned_str, now_s, stats, once, *part,
                ))
                if not targets:
                    break
        # ③ 收尾分流（互斥）：link 模式单独一条 H5 确认链接，text 模式回执短语提示
        if targets:
            link_targets = {key: val for key, val in targets.items()
                            if val[0].get("receipt_mode") == "link"}
            text_targets = {key: val for key, val in targets.items() if key not in link_targets}
            if link_targets:
                delivered.update(self._deliver_notice_text_part(
                    tpl, link_targets, period, seq, planned_str, now, stats, values=values,
                    once=once, receipt=True,
                    link_message=self._notice_link_message(tpl, period, seq, planned_str, now, values),
                ))
            if text_targets:
                delivered.update(self._deliver_notice_text_part(
                    tpl, text_targets, period, seq, planned_str, now, stats, values=values,
                    once=once, receipt=True,
                ))
            if completed is not None:
                completed.update(instance_id for instance_id, _ in (*link_targets, *text_targets))
        for instance_id in delivered:
            self.state.update_instance_status(instance_id, "sent")
        return len(delivered)

    def _push_manual_notice(self, tpl, instances, now, period: str = "once",
                            skip_completed: bool = False, push_note: str = ""):
        stats = {"sent": 0, "skipped": 0, "failed": 0, "pushed_instances": 0}
        instances = [inst for inst in instances if inst["status"] in ("pending", "sent")
                     and self.state.instance_close_reason(inst, tpl) is None
                     # 2026-11-21 需求二：过滤本周期已回执成员（不重复打扰）
                     and not (skip_completed and inst.get("receipt_at"))]
        values = self.state.get_data_snapshot_values(tpl["template_id"], period_key(tpl["period"], now)) if tpl.get("data_keys") else {}
        stats["pushed_instances"] = self._deliver_notice(
            tpl, instances, period, 1, format_dt(now), now, values, stats, once=True, push_note=push_note,
        )
        return stats

    def run_once(self, now_dt: Optional[datetime] = None) -> Dict[str, int]:
        """执行定时派发和任务状态流转，返回本轮统计计数。"""
        cur_dt = now_dt or self.now()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=SHANGHAI_TZ)
        now_s = format_dt(cur_dt)
        stats = {"generated_instances": 0, "sent": 0, "skipped": 0, "missed": 0, "failed": 0, "to_overdue": 0, "to_expired": 0}

        from .portal import run_portal_tasks
        run_portal_tasks(self, cur_dt)
        from .data_inbox_dispatch import dispatch, recover
        from .data_inbox_notice import config_for as media_config, dispatch_queued as recover_media, dispatch_scheduled as dispatch_media
        recover(self, cur_dt)
        recover_media(self, cur_dt, stats)

        for tpl in self.state.list_active_templates(include_notice=True):
            if not is_template_anchor_day(tpl, cur_dt):
                continue
            spec = tpl.get("spec_json")
            if tpl["kind"] == "notice" and isinstance(spec, dict) and spec.get("data_source_key"):
                if variable_notice_config(tpl):
                    dispatch(self, tpl, cur_dt, stats)
                    continue
                if media_config(tpl):
                    dispatch_media(self, tpl, cur_dt, stats)
                    continue
            if not tpl["role_ids"]:
                continue

            if tpl["kind"] == "notice":
                p_key = period_key(tpl["period"], cur_dt)
                members = self.state.get_dedup_enabled_members_for_roles(tpl["role_ids"])
                data_keys = tpl.get("data_keys") or []
                snap_values: Dict[str, str] = {}
                if data_keys:
                    snap_values = self.state.get_data_snapshot_values(tpl["template_id"], p_key)

                # 2026-10-28 方案A（按业务方新要求调整）：通知类**当天一进来就按人生成实例**（pending），
                # 到点发出后置 sent。这样「任务实例」页能看到今天所有通知归了谁，
                # 不会只剩已完成的那几条。deadline 用当天 23:59 占位，不参与 overdue 流转；
                # 到当天结束仍未发出的，由 advance_instance_statuses 标成 expired（未送达）。
                notice_deadline = calc_deadline_at(cur_dt, "23:59", 0, "day")
                before_cnt = len(self.state.list_instances_for_period(tpl["template_id"], p_key))
                instances = self.state.ensure_template_instances(tpl["template_id"], p_key, notice_deadline)
                stats["generated_instances"] += max(0, len(instances) - before_cnt)
                enabled_phones = {member["phone"] for member in members}
                # 2026-11-21：回执通知的定时推送同样遵循「只催未完成」——成员在本归属
                # 周期内已回执（receipt_at 非空，同周期各批次由 sync_family_completion
                # 同步）后，到点的定时推送**直接跳过**，不再重复打扰（与上传类方案 A 对齐）。
                instances = [inst for inst in instances if inst["phone"] in enabled_phones
                             and inst["status"] in ("pending", "sent")
                             and not inst.get("receipt_at")]

                for seq_idx, nt_hhmm in enumerate(tpl.get("notice_times") or [], start=1):
                    planned_dt = self._build_planned_dt(cur_dt, nt_hhmm)
                    if cur_dt < planned_dt:
                        continue
                    planned_str = format_dt(planned_dt)
                    delay_sec = (cur_dt - planned_dt).total_seconds()

                    # 整跳已超出补偿窗口：按原语义记 missed（实例已在上面按天建好，
                    # 到当天结束由 advance_instance_statuses 置 expired=未送达）。
                    # 2026-10-29 P1-4：这里每 30s 会被重扫一次，必须按 idem_key 去重，
                    # 否则同一时点会反复写 missed，日志与 stats["missed"] 一路膨胀。
                    if delay_sec > self.COMPENSATION_WINDOW_SECONDS:
                        for m in members:
                            idem = make_idem_key(tpl["template_id"], m["phone"], p_key, "notice", seq_idx, planned_str)
                            if self.state.list_reminder_attempts(idem):
                                continue  # 该时点已记过（无论 missed/sent/failed），不重复记
                            self.state.record_reminder_log(
                                template_id=tpl["template_id"], instance_id=None, phone=m["phone"], kind="notice",
                                planned_at=planned_str, attempted_at=now_s, sent_at=None, result="missed", retry=0,
                                error="COMPENSATION_WINDOW_EXCEEDED", idem_key=idem,
                            )
                            stats["missed"] += 1
                        continue

                    self._deliver_notice(tpl, instances, p_key, seq_idx, planned_str, cur_dt, snap_values, stats)
                continue

            planned_dt = self._build_planned_dt(cur_dt, tpl["remind_at"])
            # 2026-11-20 切期改造：定时提醒链挂「归属周期」键——周/月容器内多执行日共享
            # 同一批实例；同周期第二/三个执行日发送时 planned_str 不同（幂等键天然放行），
            # 而 _pending 过滤把已完成成员天然跳过 → 方案A「只催未完成，不打扰已完成」。
            p_key = canonical_period_key(tpl, cur_dt)

            # 2026-10-29：上传任务也改成「当天一进来就按人生成实例」，
            # 不再等到提醒时刻才建行——否则后台「任务实例与审核」里看不到还没到点的任务
            # （用户反馈：缺陷/上传类模板只有触发后才出现，通知类却是提前就有）。
            before_cnt = len(self.state.list_instances_for_period(tpl["template_id"], p_key))
            instances = self.ensure_instances_for_template(tpl, cur_dt)
            stats["generated_instances"] += max(0, len(instances) - before_cnt)

            if cur_dt < planned_dt:
                continue

            planned_str = format_dt(planned_dt)
            delay_sec = (cur_dt - planned_dt).total_seconds()

            # 2026-11-13 冲刺模块二：定时提醒主链改走受控并发引擎（8 线程 + 25QPS 桶 + 熔断）。
            # 消息渲染（含 H5 链接签发）与幂等占位在主线程完成，worker 只做网络发送。
            # 2026-11-16 方案B：prepare 段改**分片事务**（每 400 实例一批）——逐条借还/逐实例
            # commit 在 MySQL 下每 commit ~6ms fsync，2665 人曾把 prepare 段拖到 23s；
            # 每片提交占位和 H5 令牌后，再交给网络投递线程。
            remind_batch: List[Dict[str, Any]] = []
            _pending = [i for i in instances if i["status"] == "pending"]
            for _c0 in range(0, len(_pending), 400):
                with self.state.lock, self.state.conn:
                    for inst in _pending[_c0:_c0 + 400]:

                        def _make_remind_msg(instance=inst, template=tpl) -> str:
                            rendered = render_text_tpl(
                                template["text_tpl"], member_name=instance["name_snap"], member_dept=instance["dept_snap"],
                                template_name=template["name"], deadline_at=instance["deadline_at"], period=template["period"], ref_dt=cur_dt,
                            )
                            h5_url, _ = self.build_h5_submit_url(
                                phone=instance["phone"], template_id=template["template_id"],
                                period_key_val=instance["period_key"], instance_id=int(instance["id"]),
                            )
                            # 2026-10-28：密信不支持文本超链接，链接单独占一行并提示点击打开；
                            # 版式与后台「实时预览」严格一致（预览为纯文本，不再有模块徽章/卡片）。
                            dl_disp = format_deadline_display(instance["deadline_at"], ref_dt=cur_dt)
                            return (
                                f"【任务提醒】{template['name']}\n{rendered.rstrip()}\n\n"
                                f"截止时间：{dl_disp}\n"
                                f"提交入口（点击链接打开上传任务）：\n{h5_url}"
                            )

                        # 多通道：任务属于哪个办公软件就只发哪个（2026-11-03 口径），各通道独立幂等。
                        for platform, ext_id, ext_type, nt in self._targets_for(inst["phone"], only_platform=self._template_platform(tpl)):
                            idem = self._idem_for(
                                make_idem_key(tpl["template_id"], inst["phone"], p_key, "remind", 1, planned_str),
                                platform,
                            )
                            task = self._prepare_delivery(
                                template_id=tpl["template_id"], instance_id=int(inst["id"]), phone=inst["phone"], external_id=ext_id,
                                kind="remind", planned_str=planned_str, delay_sec=delay_sec, idem_key=idem,
                                msg_text_fn=_make_remind_msg, cur_dt=cur_dt, now_s=now_s, stats=stats, claim=True,
                            )
                            if task is None:
                                continue
                            task["send_fn"] = functools.partial(nt.send_text, receive_type=ext_type)
                            remind_batch.append(task)
            self._deliver_batch_concurrent(remind_batch, stats)

        adv = self.state.advance_instance_statuses(cur_dt)
        stats["to_overdue"] = adv["to_overdue"]
        stats["to_expired"] = adv["to_expired"]

        return stats

    tick = run_once
