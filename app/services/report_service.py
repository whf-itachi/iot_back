"""报表聚合查询服务 — 统计报表（加工统计 / OEE / 型号统计 / 告警Top10）

所有查询都强制走调用方传入的 `allowed_ids`（登录用户可访问的设备集合），
确保数据隔离铁律：用户只能看到自己/下级设备的报表数据。

合格标准：after_flatness <= 0.5（与 Dashboard / MEMORY 一致）。
OEE 口径：占用时长=加工结束时间-加工开始时间（含工序间隙，区别于净加工时长 total_duration）；
可用率=加工占用总时长/(有生产天数×计划工时)，性能率=理论节拍×片数/加工占用总时长，
质量率=合格片数/总片数，OEE=三者乘积。计划工时(默认8h/天)与理论节拍(默认平均占用时长)
均可由调用方传入覆盖（详见 query_oee_statistics）。
告警统计口径：仅统计非空 alarm_content 的告警记录（空内容=恢复，不计）。
告警字符串拆分：alarm_content 为多条故障单行字符串，以 ' - '（横杠两侧带空格）
连接；为兼容历史数据亦兼容裸 '-'，统一按「空白+横杠+空白」拆分。
"""
from datetime import datetime

from sqlalchemy import select, func, and_, case, literal, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.iot_event import IotProcessLog, IotAlarm
from ..models.device import IotDevice

# 合格率阈值（mm）
QUALIFY_THRESHOLD = 0.5

# OEE 可用率口径：有生产的天 × 每天计划工时（用户确认：单班 8h）
PLANNED_HOURS_PER_PRODUCTIVE_DAY = 8
MINUTES_PER_HOUR = 60


# ----------------------------------------------------------------------------
# 设备过滤解析
# ----------------------------------------------------------------------------

async def _resolve_device_ids(
    db: AsyncSession,
    product: str | None,
    allowed_ids: set[str] | None,
) -> set[str] | None:
    """解析设备过滤集合。

    返回：
      - None           ：不做设备过滤（allowed_ids 为 None 且未指定产品）
      - 空 set()       ：无任何设备命中（直接返回空结果）
      - 非空 set()     ：需过滤的设备 ID 集合（产品 ∩ 可访问设备）
    """
    if product:
        stmt = select(IotDevice.id).where(
            func.lower(IotDevice.product_name) == product.strip().lower()
        )
        if allowed_ids is not None:
            if not allowed_ids:
                return set()
            stmt = stmt.where(IotDevice.id.in_(allowed_ids))
        res = await db.execute(stmt)
        return {r[0] for r in res.all()}
    return allowed_ids


async def _device_ids_for_name(
    db: AsyncSession,
    device_name: str | None,
    base_ids: set[str] | None,
) -> set[str] | None:
    """根据设备名称解析其设备 ID，并与 base_ids（产品/可访问范围）取交集。

    用于告警表（仅存 device_id）按设备名称过滤。
    """
    if not device_name:
        return base_ids
    stmt = select(IotDevice.id).where(IotDevice.name == device_name)
    res = await db.execute(stmt)
    ids = {r[0] for r in res.all()}
    if base_ids is not None:
        ids = {i for i in ids if i in base_ids}
    return ids


# ----------------------------------------------------------------------------
# 通用取数与 SQL 聚合表达式
# ----------------------------------------------------------------------------

def _process_conds(
    dev_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
) -> list:
    """加工日志通用过滤条件（设备范围 + event_time 闭区间）。"""
    conds = []
    if dev_ids is not None:
        conds.append(IotProcessLog.device_id.in_(dev_ids))
    if start_ms is not None:
        conds.append(IotProcessLog.event_time >= start_ms)
    if end_ms is not None:
        conds.append(IotProcessLog.event_time <= end_ms)
    return conds


def _device_label_expr():
    """设备名称聚合键：与 Python `device_name or device_id or '未知设备'` 语义一致。

    使用 utf8mb4_bin 保证分组/排序区分大小写，与 Python 字符串分组一致。
    """
    return func.coalesce(
        func.nullif(IotProcessLog.device_name, ""),
        func.nullif(IotProcessLog.device_id, ""),
        "未知设备",
    ).collate("utf8mb4_bin")


def _qualified_sum_expr():
    """合格片数（after_flatness 非空且 <= 0.5mm）。"""
    return func.coalesce(func.sum(case((
        and_(
            IotProcessLog.after_flatness.isnot(None),
            IotProcessLog.after_flatness <= QUALIFY_THRESHOLD,
        ), 1), else_=0)), 0)


def _valid_sum_expr(col):
    """有效值（非 NULL 且非 0）之和。"""
    return func.coalesce(func.sum(case((and_(col.isnot(None), col != 0), col), else_=None)), 0)


def _valid_count_expr(col):
    """有效值（非 NULL 且非 0）条数。"""
    return func.coalesce(func.sum(case((and_(col.isnot(None), col != 0), 1), else_=0)), 0)


def _round4(v) -> float | None:
    return round(float(v), 4) if v is not None else None


async def _process_aggregates_by_device(
    db: AsyncSession,
    dev_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
):
    """一次扫描按设备名聚合加工日志（加工统计与 OEE 共用）。

    返回每设备：片数、合格数、有效值合计/计数（供计算均值）、
    加工占用时长合计（毫秒）与有效片数（供计算 OEE）。
    """
    conds = _process_conds(dev_ids, start_ms, end_ms)
    dev_label = _device_label_expr()
    valid_occ = and_(
        IotProcessLog.process_start_time.isnot(None),
        IotProcessLog.process_end_time.isnot(None),
        IotProcessLog.process_end_time > IotProcessLog.process_start_time,
    )
    total_expr = func.count(IotProcessLog.id)
    stmt = (
        select(
            dev_label.label("device_name"),
            total_expr.label("total"),
            _qualified_sum_expr().label("qualified"),
            _valid_sum_expr(IotProcessLog.after_flatness).label("sum_after"),
            _valid_count_expr(IotProcessLog.after_flatness).label("cnt_after"),
            _valid_sum_expr(IotProcessLog.total_duration).label("sum_duration"),
            _valid_count_expr(IotProcessLog.total_duration).label("cnt_duration"),
            func.coalesce(func.sum(case((
                valid_occ, IotProcessLog.process_end_time - IotProcessLog.process_start_time
            ), else_=0)), 0).label("dur_ms"),
            func.coalesce(func.sum(case((valid_occ, 1), else_=0)), 0).label("dur_cnt"),
        )
        .group_by(dev_label)
        .order_by(total_expr.desc(), dev_label.asc())
    )
    if conds:
        stmt = stmt.where(and_(*conds))
    return (await db.execute(stmt)).all()


def _processing_from_rows(rows) -> dict:
    """把 SQL 分设备聚合结果汇总为整体指标 + 分设备指标（不接触明细行）。"""
    total = 0
    qualified = 0
    sum_after = 0.0
    cnt_after = 0
    sum_duration = 0.0
    cnt_duration = 0
    per_device: list[dict] = []
    for r in rows:
        t = int(r.total or 0)
        q = int(r.qualified or 0)
        total += t
        qualified += q
        sum_after += float(r.sum_after or 0)
        cnt_after += int(r.cnt_after or 0)
        sum_duration += float(r.sum_duration or 0)
        cnt_duration += int(r.cnt_duration or 0)
        per_device.append({
            "device_name": r.device_name,
            "total": t,
            "qualified": q,
            "qualification_rate": round(q / t, 4) if t else None,
        })
    return {
        "total": total,
        "qualified": qualified,
        "qualification_rate": round(qualified / total, 4) if total else None,
        "avg_after": round(sum_after / cnt_after, 4) if cnt_after else None,
        "avg_duration": round(sum_duration / cnt_duration, 4) if cnt_duration else None,
        "per_device": per_device,
    }


async def _fetch_productive_days(
    db: AsyncSession,
    dev_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
) -> tuple[dict, int, int]:
    """一次扫描统计生产天数并带回设备数：返回 (分设备名天数, 整体生产天数, 设备数)。

    口径：
      - 生产天数：event_time 非空时按 (device_id, 本地日历日) 去重；
      - 分设备天数按设备名称分组计数；
      - 设备数：过滤范围内出现过的不同 device_id 数量（含 event_time 为空的行）。
    """
    conds = _process_conds(dev_ids, start_ms, end_ms)
    day_expr = func.date_format(
        func.from_unixtime(IotProcessLog.event_time / 1000), "%Y-%m-%d"
    )
    dev_label = _device_label_expr()
    stmt = (
        select(
            dev_label.label("device_name"),
            IotProcessLog.device_id.label("device_id"),
            day_expr.label("day"),
        )
        .distinct()
        .where(and_(*conds))
    )
    rows = (await db.execute(stmt)).all()
    pd_map: dict[str, int] = {}
    overall: set[tuple] = set()
    device_ids: set[str] = set()
    for r in rows:
        device_ids.add(r.device_id)
        if r.day is None:
            continue
        pd_map[r.device_name] = pd_map.get(r.device_name, 0) + 1
        overall.add((r.device_id, r.day))
    return pd_map, len(overall), len(device_ids)


async def _count_alarms(
    db: AsyncSession,
    dev_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
    count_nonempty: bool = True,
) -> int:
    """统计告警条数。count_nonempty=True 时仅统计非空 alarm_content（排除恢复）。"""
    stmt = select(func.count(IotAlarm.id))
    conds = []
    if dev_ids is not None:
        conds.append(IotAlarm.device_id.in_(dev_ids))
    if start_ms is not None:
        conds.append(IotAlarm.alarm_time >= start_ms)
    if end_ms is not None:
        conds.append(IotAlarm.alarm_time <= end_ms)

    if count_nonempty:
        conds.append(IotAlarm.alarm_content != "")
    if conds:
        stmt = stmt.where(and_(*conds))
    return (await db.execute(stmt)).scalar() or 0


# ----------------------------------------------------------------------------
# 1) 加工统计报表（合格率 + 告警统计 + OEE合格率维度）
# ----------------------------------------------------------------------------

async def query_processing_statistics(
    db: AsyncSession,
    allowed_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
    product: str | None = None,
    device_name: str | None = None,
) -> dict:
    dev_ids = await _resolve_device_ids(db, product, allowed_ids)
    # 把设备名解析为 device_id 并入 dev_ids，统一按 device_id 过滤（不再按 device_name 过滤）
    dev_ids = await _device_ids_for_name(db, device_name, dev_ids)
    if dev_ids is not None and not dev_ids:
        return _empty_processing()

    # 一次扫描按设备聚合（同时得到整体指标与分设备指标，不再分两条 SQL 各扫一遍）
    rows = await _process_aggregates_by_device(db, dev_ids, start_ms, end_ms)
    metrics = _processing_from_rows(rows)

    # 告警统计：与加工日志同一时间/设备范围，仅非空内容（dev_ids 已含设备名解析结果）
    alarm_count = await _count_alarms(db, dev_ids, start_ms, end_ms, count_nonempty=True)

    return {
        "total_blades": metrics["total"],
        "qualified": metrics["qualified"],
        "qualification_rate": metrics["qualification_rate"],
        "avg_after_flatness": metrics["avg_after"],
        "avg_total_duration": metrics["avg_duration"],
        "alarm_count": alarm_count,
        # OEE 本期仅合格率维度，可用率/性能率待采集
        "oee": {
            "availability": None,
            "performance": None,
            "qualification_rate": metrics["qualification_rate"],
            "oee": None,
            "note": "本期仅实现合格率维度，可用率与性能率待数据采集后补充",
        },
        "per_device": metrics["per_device"],
        "range": {"start": start_ms, "end": end_ms},
    }


def _empty_processing() -> dict:
    return {
        "total_blades": 0,
        "qualified": 0,
        "qualification_rate": None,
        "avg_after_flatness": None,
        "avg_total_duration": None,
        "alarm_count": 0,
        "oee": {"availability": None, "performance": None, "qualification_rate": None,
                "oee": None, "note": "无数据"},
        "per_device": [],
        "range": {"start": None, "end": None},
    }


# ----------------------------------------------------------------------------
# 2) 设备 OEE 报告（可用率 × 性能率 × 合格率 三维度）
# ----------------------------------------------------------------------------
# 计算口径（依据用户确认，风力发电叶片加工行业通用 OEE 定义简化实现）：
#   占用时长 = process_end_time − process_start_time（毫秒→分钟），含工序间隙；
#            区别于设备上报的净加工时长 total_duration（实测约小 13.6%）。
#   可用率 Availability = 加工占用总时长 ÷ (有生产天数 × 计划生产时长)
#                       （有生产天数 = 本机有加工记录的日期去重数；
#                        计划生产时长默认 8h/天，可由客户按行业/生产计划手动输入）
#   性能率 Performance = 理论节拍 × 加工片数 ÷ 加工占用总时长
#                      （理论节拍默认 = 样本平均占用时长，此时性能率恒为 100%；
#                        可由客户按生产计划手动输入标准节拍，使指标有区分度）
#   质量率 Quality     = 合格片数 ÷ 总加工片数（after_flatness ≤ 0.5mm）
#   OEE               = 可用率 × 性能率 × 质量率
# 说明：本地库无「排班/计划停机/开机状态」数据，可用率按"有生产日×计划工时"作为
#      计划生产时间；无预置「理论节拍」配置，默认取平均占用时长作为基准。
#      两个参数均为全局值，由调用方（页面筛选栏）传入，缺省时回退默认值。
# 所有比率钳制在 [0, 1]，避免出现 >100% 的异常值。
# ----------------------------------------------------------------------------

def _clamp_rate(v: float | None) -> float | None:
    if v is None:
        return None
    return round(min(1.0, max(0.0, v)), 4)


def _occupancy_minutes(r: IotProcessLog) -> float | None:
    """单片叶片的加工占用时长（分钟）= 加工结束时间 − 加工开始时间。

    process_start_time / process_end_time 均为毫秒时间戳，含工序间隙（换刀、
    装夹、等待测量等）；区别于设备上报的净加工时长 total_duration。
    起止时间缺失或结束不晚于开始时返回 None，视为无效记录。
    """
    s, e = r.process_start_time, r.process_end_time
    if s is None or e is None or e <= s:
        return None
    return (e - s) / 60000.0


def _productive_days(rows: list[IotProcessLog]) -> int:
    """有生产天数：按加工日志的 event_time 取本地日历日去重。

    一台设备在某天有加工记录即算一个生产日；多设备同一天各自计（设备·天），
    与"按真实 device_id 区分"的铁律一致。event_time 为毫秒时间戳。
    """
    days: set[tuple[str, object]] = set()
    for r in rows:
        if r.event_time is None:
            continue
        day = datetime.fromtimestamp(r.event_time / 1000).date()
        days.add((r.device_id, day))
    return len(days)


def _compute_oee_factors(
    durations: list[float],
    productive_days: int,
    qualified: int,
    total: int,
    planned_hours: float | None = None,
    ideal_cycle: float | None = None,
) -> dict:
    """根据一组加工占用时长计算 OEE 三维度。durations 单位为分钟。"""
    total_duration = sum(durations) if durations else 0
    return _compute_oee_factors_from_totals(
        total_duration, len(durations), productive_days,
        qualified, total, planned_hours, ideal_cycle,
    )


def _compute_oee_factors_from_totals(
    total_duration: float,
    valid_count: int,
    productive_days: int,
    qualified: int,
    total: int,
    planned_hours: float | None = None,
    ideal_cycle: float | None = None,
) -> dict:
    """根据 SQL 聚合出的占用总时长/有效条数计算 OEE 三维度（避免加载明细行）。

    planned_hours: 每天计划生产工时，缺省/非法时回退默认 8h。
    ideal_cycle:   理论节拍(分钟/片)，缺省/非法时取样本平均占用时长。
    """
    avg_cycle = total_duration / valid_count if valid_count else None  # 平均占用时长

    # 计划生产时长：客户输入优先，非法时回退默认 8h
    hours = planned_hours if (planned_hours is not None and planned_hours > 0) else PLANNED_HOURS_PER_PRODUCTIVE_DAY
    planned_minutes = productive_days * hours * MINUTES_PER_HOUR

    # 理论节拍：客户输入优先，否则用平均占用时长（此时性能率恒为 100%）
    ideal = ideal_cycle if (ideal_cycle is not None and ideal_cycle > 0) else avg_cycle

    availability = None
    if planned_minutes > 0 and total_duration > 0:
        availability = _clamp_rate(total_duration / planned_minutes)

    performance = None
    if ideal and total_duration > 0:
        performance = _clamp_rate((ideal * valid_count) / total_duration)

    quality = round(qualified / total, 4) if total else None
    availability = _clamp_rate(availability)
    performance = _clamp_rate(performance)
    oee = None
    if availability is not None and performance is not None and quality is not None:
        oee = round(availability * performance * quality, 4)

    return {
        "availability": availability,
        "performance": performance,
        "qualification_rate": quality,
        "oee": oee,
        "qualified": qualified,
        "total": total,
        "_total_duration": total_duration,
        "_ideal": ideal,
        "_avg_cycle": avg_cycle,
        "_planned_hours": hours,
        "_ideal_source": "custom" if (ideal_cycle is not None and ideal_cycle > 0) else "average",
        "_productive_days": productive_days,
        "_planned_minutes": planned_minutes,
    }


async def query_oee_statistics(
    db: AsyncSession,
    allowed_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
    product: str | None = None,
    device_name: str | None = None,
    planned_hours: float | None = None,
    ideal_cycle: float | None = None,
) -> dict:
    # 一次解析设备范围，避免重复解析；按需做 1 次分组聚合 + 1 次生产天数去重查询
    dev_ids = await _resolve_device_ids(db, product, allowed_ids)
    dev_ids = await _device_ids_for_name(db, device_name, dev_ids)
    empty_scope = dev_ids is not None and not dev_ids

    if empty_scope:
        rows = []
        pd_map: dict[str, int] = {}
        productive_days = 0
        device_count = 0
        range_obj = {"start": None, "end": None}
    else:
        rows = await _process_aggregates_by_device(db, dev_ids, start_ms, end_ms)
        pd_map, productive_days, device_count = await _fetch_productive_days(
            db, dev_ids, start_ms, end_ms
        )
        range_obj = {"start": start_ms, "end": end_ms}

    # 整体指标直接由 SQL 分组结果求和，不再重复聚合加工日志
    total_blades = sum(int(r.total or 0) for r in rows)
    qualified = sum(int(r.qualified or 0) for r in rows)
    groups = [
        {
            "device_name": r.device_name,
            "total": int(r.total or 0),
            "qualified": int(r.qualified or 0),
            "total_duration": float(r.dur_ms or 0) / 60000.0,
            "valid_count": int(r.dur_cnt or 0),
            "productive_days": pd_map.get(r.device_name, 0),
        }
        for r in rows
    ]

    total_duration = sum(g["total_duration"] for g in groups)
    valid_count = sum(g["valid_count"] for g in groups)
    overall = _compute_oee_factors_from_totals(
        total_duration, valid_count, productive_days,
        qualified, total_blades,
        planned_hours, ideal_cycle,
    )

    # 分设备结果（分组、计数、平均时长、生产天数均来自 SQL 聚合）
    per_device = []
    for g in groups:
        f = _compute_oee_factors_from_totals(
            g["total_duration"], g["valid_count"], g["productive_days"],
            g["qualified"], g["total"], planned_hours, ideal_cycle,
        )
        per_device.append({
            "device_name": g["device_name"],
            "total": f["total"],
            "qualified": f["qualified"],
            "availability": f["availability"],
            "performance": f["performance"],
            "qualification_rate": f["qualification_rate"],
            "oee": f["oee"],
        })

    hours = overall["_planned_hours"]
    ideal_src = overall["_ideal_source"]
    formula = {
        "availability": f"加工占用总时长 ÷ (有生产天数 × {hours:g}h)（占用时长 = 加工结束时间 − 加工开始时间；有生产天数 = 有加工记录的日期数，按设备分别计；计划工时默认8h可手动修改）",
        "performance": f"理论节拍 × 加工片数 ÷ 加工占用总时长（理论节拍{'取客户输入值' if ideal_src == 'custom' else '取样本平均占用时长（默认100%可手动修改）'}）",
        "quality": "合格片数 ÷ 总加工片数（平面度 ≤ 0.5mm）",
        "oee": "可用率 × 性能率 × 质量率",
    }
    return {
        "overall": {
            "availability": overall["availability"],
            "performance": overall["performance"],
            "qualification_rate": overall["qualification_rate"],
            "qualified": overall["qualified"],
            "total": overall["total"],
            "oee": overall["oee"],
        },
        "per_device": per_device,
        "range": range_obj,
        "formula": formula,
        "productive_days": productive_days,
        "planned_hours": hours,
        "planned_minutes": overall["_planned_minutes"],
        "device_count": device_count,
        "total_duration_minutes": round(overall["_total_duration"], 1),
        "ideal_cycle_minutes": round(overall["_ideal"], 1) if overall["_ideal"] is not None else None,
        "auto_cycle_minutes": round(overall["_avg_cycle"], 1) if overall["_avg_cycle"] is not None else None,
        "ideal_cycle_source": ideal_src,
        "note": f"占用时长=加工结束−加工开始(含工序间隙)；可用率=占用总时长÷(有生产天数×{hours:g}h)，性能率理论节拍={overall['_ideal']:.1f}分钟({ideal_src})，均来自本地加工日志"
               if overall["_ideal"] is not None else "所选范围内无有效加工时长数据",
    }


# ----------------------------------------------------------------------------
# 3) 型号统计报表（按 blade_id 前 3 位分组）
# ----------------------------------------------------------------------------

async def query_model_statistics(
    db: AsyncSession,
    allowed_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
    product: str | None = None,
    device_name: str | None = None,
) -> list[dict]:
    dev_ids = await _resolve_device_ids(db, product, allowed_ids)
    # 把设备名解析为 device_id 并入 dev_ids，统一按 device_id 过滤（不再按 device_name 过滤）
    dev_ids = await _device_ids_for_name(db, device_name, dev_ids)
    if dev_ids is not None and not dev_ids:
        return []

    conds = _process_conds(dev_ids, start_ms, end_ms)
    # 型号 = TRIM(blade_id) 前 3 位；空值归为「未知」。使用二进制排序规则避免大小写合并（如 99a / 99A）
    model_expr = func.coalesce(
        func.nullif(func.substring(func.trim(IotProcessLog.blade_id), 1, 3), ""),
        "未知",
    ).collate("utf8mb4_bin")
    total_expr = func.count(IotProcessLog.id)
    stmt = (
        select(
            model_expr.label("model"),
            total_expr.label("total"),
            _qualified_sum_expr().label("qualified"),
            func.avg(IotProcessLog.after_flatness).label("avg_after"),
        )
        .group_by(model_expr)
        .order_by(total_expr.desc(), model_expr.asc())
    )
    if conds:
        stmt = stmt.where(and_(*conds))
    rows = (await db.execute(stmt)).all()
    return [
        {
            "model": r.model,
            "total": int(r.total or 0),
            "qualified": int(r.qualified or 0),
            "qualification_rate": round(int(r.qualified or 0) / int(r.total), 4) if r.total else None,
            "avg_after_flatness": _round4(r.avg_after),
        }
        for r in rows
    ]


# ----------------------------------------------------------------------------
# 4) 告警频次 Top10 分析报告
# ----------------------------------------------------------------------------

async def query_alarm_top(
    db: AsyncSession,
    allowed_ids: set[str] | None,
    start_ms: int | None,
    end_ms: int | None,
    product: str | None = None,
    device_name: str | None = None,
    top: int = 10,
) -> dict:
    """告警频次 TopN：过滤、按内容分组、按 '-' 拆分故障项全部下推 SQL。

    口径：
      - 仅统计 TRIM(alarm_content) <> '' 的记录（空内容=告警恢复，不计）；
      - alarm_content 以 '-' 连接多条故障（兼容 ' - ' 与裸 '-'），逐段 TRIM 后计数，
        使用 utf8mb4_bin 保持大小写/精确字符分组，与 Python 计数口径一致；
      - 单条 SQL 返回「各故障项次数 + 非空告警总数」（结果行数为去重故障种数量级），
        不再把时间/设备范围内的全部告警读取到内存，也不重复执行递归拆分。
    """
    dev_ids = await _resolve_device_ids(db, product, allowed_ids)
    if dev_ids is not None and not dev_ids:
        return {"items": [], "total_records": 0, "distinct_faults": 0}

    alarm_dev_ids = await _device_ids_for_name(db, device_name, dev_ids)
    if alarm_dev_ids is not None and not alarm_dev_ids:
        return {"items": [], "total_records": 0, "distinct_faults": 0}

    conds = [func.trim(IotAlarm.alarm_content) != ""]
    if alarm_dev_ids is not None:
        conds.append(IotAlarm.device_id.in_(alarm_dev_ids))
    if start_ms is not None:
        conds.append(IotAlarm.alarm_time >= start_ms)
    if end_ms is not None:
        conds.append(IotAlarm.alarm_time <= end_ms)
    cond_expr = and_(*conds)

    # 一条 SQL 完成：按告警内容分组计数（CTE 只物化一次）→ 递归按 '-' 拆分故障项 →
    # 汇总各故障项次数 + 末尾 UNION ALL 带回非空告警总数；不再整表读入内存，也不再执行两遍递归。
    content_bin = IotAlarm.alarm_content.collate("utf8mb4_bin")
    grouped = (
        select(
            content_bin.label("content"),
            func.count(IotAlarm.id).label("cnt"),
        )
        .where(cond_expr)
        .group_by(content_bin)
        .cte("alarm_grouped")
    )

    # 递归 CTE 按 '-' 拆分每条告警内容（与 re.split(r"\s*-\s*") 等价），逐段 TRIM
    dash = "-"
    locate_base = func.locate(dash, grouped.c.content)
    base = select(
        grouped.c.content.label("content"),
        grouped.c.cnt.label("cnt"),
        func.trim(func.substring_index(grouped.c.content, dash, 1)).label("token"),
        case(
            (locate_base > 0, func.substring(grouped.c.content, locate_base + 1)),
            else_=None,
        ).label("rest"),
    ).cte("alarm_tokens", recursive=True)
    locate_rec = func.locate(dash, base.c.rest)
    recursive = select(
        base.c.content,
        base.c.cnt,
        func.trim(func.substring_index(base.c.rest, dash, 1)).label("token"),
        case(
            (locate_rec > 0, func.substring(base.c.rest, locate_rec + 1)),
            else_=None,
        ).label("rest"),
    ).where(base.c.rest.isnot(None))
    tokens = base.union_all(recursive)

    token_bin = tokens.c.token.collate("utf8mb4_bin")
    token_rows = (
        select(
            token_bin.label("fault"),
            func.sum(tokens.c.cnt).label("count"),
            literal(0).label("kind"),
        )
        .select_from(tokens)
        .where(tokens.c.token != "")
        .group_by(token_bin)
    )
    total_row = select(
        literal("").label("fault"),
        func.sum(grouped.c.cnt).label("count"),
        literal(1).label("kind"),
    ).select_from(grouped)
    rows = (await db.execute(union_all(token_rows, total_row))).all()

    total_records = 0
    token_counts: list[tuple[str, int]] = []
    for r in rows:
        if int(r.kind) == 1:
            total_records = int(r.count or 0)
        else:
            token_counts.append((r.fault, int(r.count or 0)))
    if not total_records:
        return {"items": [], "total_records": 0, "distinct_faults": 0}

    # 故障项按次数降序、故障文本二进制升序（与 utf8mb4_bin 一致），取 TopN
    token_counts.sort(key=lambda x: (-x[1], x[0]))
    lim = max(0, int(top))
    items = [
        {"fault": fault, "count": cnt}
        for fault, cnt in token_counts[:lim]
    ]
    return {
        "items": items,
        "total_records": total_records,
        "distinct_faults": len(token_counts),
    }
