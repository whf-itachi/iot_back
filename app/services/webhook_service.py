"""Webhook 事件处理服务 — 按事件类型写入对应表"""
import asyncio
import json
import re
from datetime import date, datetime, timedelta
from sqlalchemy import select, desc, and_, func, case, distinct
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from ..models.iot_event import IotWebhookLog, IotProcessLog, IotFlatnessData, IotAlarm
from ..models.device import IotDevice
from ..models.operation_log import SysOperationLog
from ..utils.logger import logger

# 审计日志中统一使用的操作账号（超管）
AUDIT_ACCOUNT = "admin"

# 首页合格判定阈值（与 report_service.QUALIFY_THRESHOLD 保持一致）
QUALIFY_THRESHOLD_FOR_DASHBOARD = 0.5


async def save_event(
    db: AsyncSession,
    device_id: str,
    device_name: str,
    event_type: str,
    timestamp: int,
    data: dict,
    raw_body: str = "",
    client_ip: str = "0.0.0.0",
):
    """根据事件类型保存到对应的表中，同时记录推送日志。

    对 MySQL 连接丢失等瞬时错误自动重试（最多 3 次，指数退避），
    重试时会重新创建整个事务（webhook 日志 + 业务数据 + 操作日志）。
    """
    blade_id = data.get("blade_id", "")
    logger.info(f"[save_event] 开始处理 event_type={event_type}, device_id={device_id}, blade_id={blade_id}, client_ip={client_ip}")

    max_retries = 3
    base_delay = 0.5  # 基础等待秒数

    for attempt in range(max_retries):
        # 每次尝试都重新添加 webhook 日志（因为 rollback 后会清除）
        save_webhook_log(db, device_id, device_name, event_type, timestamp, raw_body)
        logger.debug(f"[save_event] webhook 推送日志已加入会话 (attempt {attempt+1}/{max_retries})")

        try:
            if event_type == "process_log_report":
                result = await _save_process_log(db, device_id, device_name, timestamp, data, client_ip=client_ip)
            elif event_type == "flatness_data":
                result = await _save_flatness_data(db, device_id, device_name, timestamp, data, client_ip=client_ip)
            else:
                # 未知类型只记日志，不写入业务表
                logger.warning(f"[save_event] 未知事件类型: {event_type}，仅记录推送日志")
                await db.commit()
                return None

            if result is None:
                # 数据被守卫逻辑跳过（device_id / blade_id 为空），不视为失败
                logger.warning(f"[save_event] 数据无效被跳过 event_type={event_type}, device_id={device_id}")
                return None

            logger.info(f"[save_event] 写入成功 event_type={event_type}, id={result.id}")
            return result

        except OperationalError as e:
            await db.rollback()
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)  # 0.5s → 1.0s → 2.0s
                logger.warning(
                    f"[save_event] 写入失败 (attempt {attempt+1}/{max_retries}), "
                    f"event_type={event_type}, blade_id={blade_id}: "
                    f"{e._message() if hasattr(e, '_message') else e}"
                    f" — {delay}s 后重试..."
                )
                await asyncio.sleep(delay)
            else:
                logger.error(f"[save_event] 写入数据库失败（已重试 {max_retries} 次） "
                             f"event_type={event_type}, device_id={device_id}: {e}", exc_info=True)
                raise

        except Exception as e:
            logger.error(f"[save_event] 写入数据库失败 event_type={event_type}, device_id={device_id}: {e}", exc_info=True)
            raise


def save_webhook_log(db: AsyncSession, device_id: str, device_name: str, event_type: str, timestamp: int, raw_body: str):
    log = IotWebhookLog(
        device_id=device_id,
        device_name=device_name or "",
        event_type=event_type,
        event_time=timestamp,
        raw_body=raw_body,
    )
    db.add(log)


# ============================ 设备状态 ============================

async def upsert_device_state(
    db: AsyncSession,
    device_id: str,
    device_name: str,
    state_value: str | None,
    state_text: str | None,
    timestamp: int,
    raw_text: str = "",
):
    """将 JetLinks 推送的设备在线状态写回本地 iot_device 表。

    - 设备已存在：更新 state / sync_time（名称空缺时顺带补全）。
    - 设备不存在：创建占位记录（仅含 id 与状态），待后续手动同步补全名称/产品等信息。
    - 对 MySQL 连接丢失等瞬时错误自动重试（最多 3 次，指数退避）。
    """

    max_retries = 3
    base_delay = 0.5  # 基础等待秒数

    for attempt in range(max_retries):
        # 每次尝试都重新加入推送日志（rollback 后会清除）
        save_webhook_log(db, device_id, device_name, "device_state", timestamp, raw_text)
        try:
            result = await _upsert_device_state_once(
                db, device_id, device_name, state_value, state_text
            )
            logger.info(
                f"[upsert_device_state] 设备状态已更新 device_id={device_id}, state={state_value} (attempt {attempt+1}/{max_retries})"
            )
            return result
        except OperationalError as e:
            await db.rollback()
            if attempt < max_retries - 1:
                delay = base_delay * (2 ** attempt)  # 0.5s → 1.0s → 2.0s
                logger.warning(
                    f"[upsert_device_state] 写入失败 (attempt {attempt+1}/{max_retries}), "
                    f"device_id={device_id}: {e._message() if hasattr(e, '_message') else e} — {delay}s 后重试..."
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    f"[upsert_device_state] 写入数据库失败（已重试 {max_retries} 次） "
                    f"device_id={device_id}: {e}", exc_info=True
                )
                raise


async def _upsert_device_state_once(
    db: AsyncSession,
    device_id: str,
    device_name: str,
    state_value: str | None,
    state_text: str | None,
):
    """单条设备状态 upsert。

    使用 MySQL INSERT ... ON DUPLICATE KEY UPDATE（与本项目其它 webhook 写入一致）：
      - sync_time 始终刷新为本次接收时间；
      - name 仅在本地为空时用推送值补全，避免覆盖手动同步得到的真实名称；
      - state_value/state_text 仅当本次能确定状态时才写入，未知状态不覆盖已有值。
    单语句完成、天然幂等，省去先 SELECT 再判断的开销。
    """
    now = datetime.now()
    values = dict(
        id=device_id,
        name=device_name or "",
        state_value=state_value or "",
        state_text=state_text or "",
        tenant_id=0,
        sync_time=now,
    )
    # 未知状态时不写入 state 列，保留设备已有状态（不覆盖为 NULL/空）
    if state_value is None:
        values.pop("state_value", None)
        values.pop("state_text", None)

    stmt = mysql_insert(IotDevice).values(**values)
    upd = dict(
        sync_time=stmt.inserted.sync_time,
        name=func.coalesce(IotDevice.name, stmt.inserted.name),
    )
    if state_value is not None:
        upd["state_value"] = stmt.inserted.state_value
        upd["state_text"] = stmt.inserted.state_text
    stmt = stmt.on_duplicate_key_update(**upd)

    await db.execute(stmt)
    await db.commit()
    return {"device_id": device_id, "state": state_value}


# ============================ 工具函数 ============================

# 匹配日期时间字符串："2026-05-13 00:18:07" / "2026-05-13T00:18:07" / "2026-05-13 09:44"（无秒）
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?")


def _parse_datetime_to_ms(v: str) -> int:
    """将多种日期时间字符串转为毫秒时间戳，失败返回 0。

    支持格式：
      - "2026-05-13 00:18:07" / "2026-05-13T00:18:07"（精确到秒）
      - "2026-05-13 09:44" / "2026-05-13T09:44"       （精确到分钟）
    """
    try:
        v = v.replace("T", " ").strip()
        # 根据长度选择合适的格式
        if len(v) >= 19:
            dt = datetime.strptime(v[:19], "%Y-%m-%d %H:%M:%S")
        elif len(v) >= 16:
            dt = datetime.strptime(v[:16], "%Y-%m-%d %H:%M")
        else:
            return 0
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError):
        return 0


def _int(d: dict, key: str) -> int | None:
    v = d.get(key)
    if v is None:
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return None
        # 尝试直接转整数（纯数字字符串）
        try:
            return int(v)
        except ValueError:
            pass
        # 尝试日期时间字符串 → 毫秒时间戳
        if _DATETIME_RE.match(v):
            return _parse_datetime_to_ms(v)
        # 尝试 float 字符串
        try:
            return int(float(v))
        except ValueError:
            logger.warning(f"[_int] 无法转换字段 '{key}' 的值: {v!r}")
            return None
    return None


def _float(d: dict, key: str) -> float | None:
    v = d.get(key)
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        v = v.strip()
        if not v:
            return None
        try:
            return float(v)
        except ValueError:
            logger.warning(f"[_float] 无法转换字段 '{key}' 的值: {v!r}")
            return None
    return None


def _str(d: dict, key: str) -> str | None:
    v = d.get(key)
    if v is None:
        return None
    return str(v) if v else None


async def _save_process_log(db: AsyncSession, device_id: str, device_name: str, timestamp: int, data: dict, client_ip: str = "0.0.0.0"):
    blade_id = _str(data, "blade_id")

    # 守卫：设备ID / 叶片ID 必须有值才写入，缺失则跳过（不写 NULL）
    if not device_id or not blade_id:
        logger.warning(f"[_save_process_log] 跳过：device_id 或 blade_id 为空 (device={device_id}, blade={blade_id})")
        return None

    logger.info(f"[_save_process_log] 准备写入: blade_id={blade_id}, device={device_name}")

    # 写入前判断 新增 / 修改（用于审计日志），并保留修改前的快照
    old = await db.scalar(
        select(IotProcessLog).where(
            IotProcessLog.device_id == device_id,
            IotProcessLog.blade_id == blade_id,
        )
    )
    exists = old is not None
    old_dict = _process_log_to_dict(old) if old else None

    values = dict(
        blade_id=blade_id,
        device_id=device_id,
        device_name=device_name or "",
        event_time=timestamp,
        operator=_str(data, "operator"),
        process_start_time=_int(data, "process_start_time"),
        process_end_time=_int(data, "process_end_time"),
        total_duration=_int(data, "total_duration"),
        factory=_str(data, "factory"),
        device_type_code=_str(data, "device_type_code"),
        scan_result=_str(data, "scan_result"),
        bolt_sleeve_max=_float(data, "bolt_sleeve_max"),
        bolt_sleeve_min=_float(data, "bolt_sleeve_min"),
        pitch_angle=_float(data, "pitch_angle"),
        yaw_angle=_float(data, "yaw_angle"),
        bcd_estimate=_int(data, "bcd_estimate"),
        before_flatness=_float(data, "before_flatness"),
        mill_depth=_float(data, "mill_depth"),
        mill_cycles=_int(data, "mill_cycles"),
        mill_result=_str(data, "mill_result"),
        after_flatness=_float(data, "after_flatness"),
        adjust_leg_time=_int(data, "adjust_leg_time"),
        laser_adjust_time=_int(data, "laser_adjust_time"),
        rough_scan_time=_int(data, "rough_scan_time"),
        fine_scan_time=_int(data, "fine_scan_time"),
        mill_time=_int(data, "mill_time"),
        scan_report_time=_int(data, "scan_report_time"),
        upper_avg_power=_int(data, "upper_avg_power"),
        upper_max_power=_int(data, "upper_max_power"),
        lower_avg_power=_int(data, "lower_avg_power"),
        lower_max_power=_int(data, "lower_max_power"),
    )

    stmt = mysql_insert(IotProcessLog).values(**values)
    # (device_id, blade_id) 命中唯一约束时，更新其他字段
    stmt = stmt.on_duplicate_key_update(
        device_id=stmt.inserted.device_id,
        device_name=stmt.inserted.device_name,
        event_time=stmt.inserted.event_time,
        operator=stmt.inserted.operator,
        process_start_time=stmt.inserted.process_start_time,
        process_end_time=stmt.inserted.process_end_time,
        total_duration=stmt.inserted.total_duration,
        factory=stmt.inserted.factory,
        device_type_code=stmt.inserted.device_type_code,
        scan_result=stmt.inserted.scan_result,
        bolt_sleeve_max=stmt.inserted.bolt_sleeve_max,
        bolt_sleeve_min=stmt.inserted.bolt_sleeve_min,
        pitch_angle=stmt.inserted.pitch_angle,
        yaw_angle=stmt.inserted.yaw_angle,
        bcd_estimate=stmt.inserted.bcd_estimate,
        before_flatness=stmt.inserted.before_flatness,
        mill_depth=stmt.inserted.mill_depth,
        mill_cycles=stmt.inserted.mill_cycles,
        mill_result=stmt.inserted.mill_result,
        after_flatness=stmt.inserted.after_flatness,
        adjust_leg_time=stmt.inserted.adjust_leg_time,
        laser_adjust_time=stmt.inserted.laser_adjust_time,
        rough_scan_time=stmt.inserted.rough_scan_time,
        fine_scan_time=stmt.inserted.fine_scan_time,
        mill_time=stmt.inserted.mill_time,
        scan_report_time=stmt.inserted.scan_report_time,
        upper_avg_power=stmt.inserted.upper_avg_power,
        upper_max_power=stmt.inserted.upper_max_power,
        lower_avg_power=stmt.inserted.lower_avg_power,
        lower_max_power=stmt.inserted.lower_max_power,
    )

    logger.debug(f"[_save_process_log] 执行 upsert")
    await db.execute(stmt)

    # 操作审计日志：与业务数据同事务提交，确保原子性
    operation_type = "修改叶片加工日志" if exists else "新增叶片加工日志"
    detail = _build_op_detail("修改" if exists else "新增", "叶片加工日志", device_id, blade_id, values, old_dict)
    db.add(SysOperationLog(
        account=AUDIT_ACCOUNT,
        operation_type=operation_type,
        detail=detail,
        ip_address=client_ip,
    ))

    await db.commit()

    # 查询回记录以获取 id
    log = await db.scalar(
        select(IotProcessLog).where(
            IotProcessLog.device_id == device_id,
            IotProcessLog.blade_id == blade_id,
        )
    )
    logger.info(f"[_save_process_log] upsert 成功: id={log.id}, blade_id={blade_id}, op={operation_type}")
    await db.refresh(log)
    return log


async def _save_flatness_data(db: AsyncSession, device_id: str, device_name: str, timestamp: int, data: dict, client_ip: str = "0.0.0.0"):
    blade_id = _str(data, "blade_id")

    # 守卫：设备ID / 叶片ID 必须有值才写入，缺失则跳过（不写 NULL）
    if not device_id or not blade_id:
        logger.warning(f"[_save_flatness_data] 跳过：device_id 或 blade_id 为空 (device={device_id}, blade={blade_id})")
        return None

    process_stage = _str(data, "process_stage") or "before"
    measure_time = _int(data, "measure_time")
    logger.info(f"[_save_flatness_data] 准备写入: blade_id={blade_id}, stage={process_stage}, device={device_name}")

    # 写入前判断 新增 / 修改（用于审计日志），并保留修改前的快照
    old = await db.scalar(
        select(IotFlatnessData).where(
            IotFlatnessData.device_id == device_id,
            IotFlatnessData.blade_id == blade_id,
            IotFlatnessData.process_stage == process_stage,
        )
    )
    exists = old is not None
    old_dict = _flatness_to_dict(old) if old else None

    values = dict(
        blade_id=blade_id,
        process_stage=process_stage,
        device_id=device_id,
        device_name=device_name or "",
        event_time=timestamp,
        measure_time=measure_time,
        max_value=_float(data, "max_value"),
        min_value=_float(data, "min_value"),
        pv_value=_float(data, "pv_value"),
        rms=_float(data, "rms"),
        hole_angle=data.get("hole_angle"),
        hole_value=data.get("hole_value"),
    )

    stmt = mysql_insert(IotFlatnessData).values(**values)
    # (device_id, blade_id, process_stage) 命中唯一约束时，更新其他字段
    stmt = stmt.on_duplicate_key_update(
        device_id=stmt.inserted.device_id,
        device_name=stmt.inserted.device_name,
        event_time=stmt.inserted.event_time,
        measure_time=stmt.inserted.measure_time,
        max_value=stmt.inserted.max_value,
        min_value=stmt.inserted.min_value,
        pv_value=stmt.inserted.pv_value,
        rms=stmt.inserted.rms,
        hole_angle=stmt.inserted.hole_angle,
        hole_value=stmt.inserted.hole_value,
    )

    logger.debug(f"[_save_flatness_data] 执行 upsert")
    await db.execute(stmt)

    # 操作审计日志：与业务数据同事务提交，确保原子性
    operation_type = "修改平面度测量数据" if exists else "新增平面度测量数据"
    detail = _build_op_detail("修改" if exists else "新增", "平面度测量数据", device_id, blade_id, values, old_dict)
    db.add(SysOperationLog(
        account=AUDIT_ACCOUNT,
        operation_type=operation_type,
        detail=detail,
        ip_address=client_ip,
    ))

    await db.commit()

    # 查询回记录以获取 id
    rec = await db.scalar(
        select(IotFlatnessData).where(
            IotFlatnessData.device_id == device_id,
            IotFlatnessData.blade_id == blade_id,
            IotFlatnessData.process_stage == process_stage,
        )
    )
    logger.info(f"[_save_flatness_data] upsert 成功: id={rec.id}, blade_id={blade_id}, stage={process_stage}, op={operation_type}")
    await db.refresh(rec)
    return rec


async def save_alarm(
    db: AsyncSession,
    body: dict,
    raw_body: str = ""
) -> "IotAlarm | None":
    """解析并存储一条设备告警（独立于 save_event，告警字段明确，不写操作审计日志）。

    与加工日志/平面度不同：告警是显式字段的简单事件，不共享 save_event 的嵌套业务解析与审计日志逻辑。
    字段（显式，不做多种字段名猜测）：
      - device_id：设备ID（兼容 deviceId / sourceId / device_id / source_id）
      - alarm_content：报警内容（固定取 alarm_content，位于 data 内或顶层）
      - alarm_time：报警时间(毫秒)；优先 body.timestamp / scene.timestamp / data.alarm_time，缺失则取当前时间
    守卫：device_id 为空 / 非纯数字则跳过（返回 None）。alarm_content 允许为空（未提供存为空字符串）。
    同时记录原始推送日志到 iot_webhook_log 便于追溯（告警无 device_name，留空）。
    """
    # 设备ID（显式取值，兼容多种键名）
    device_id = str(body.get("device_id")).strip()

    # 报警内容：固定字段，显式取值（兼容 data 内或顶层），不做多种猜测
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    _ac = body.get("alarm_content")
    if _ac is None and isinstance(data, dict):
        _ac = data.get("alarm_content")
    alarm_content = str(_ac) if _ac is not None else ""

    if not device_id:
        logger.warning("[save_alarm] 跳过：device_id 为空")
        return None
    if not device_id.isdigit():
        logger.warning(f"[save_alarm] 跳过：device_id 非纯数字 (device={device_id})")
        return None
    # 注意：alarm_content 允许为空（未提供时存为空字符串），不做跳过校验

    # 报警时间：优先推送时间戳，其次 data.alarm_time，最后用当前时间
    timestamp = int(body.get("timestamp") or 0)
    if not timestamp and isinstance(body.get("scene"), dict):
        timestamp = int(body["scene"].get("timestamp") or 0)
    alarm_time = timestamp or int(data.get("alarm_time") or datetime.now().timestamp() * 1000)

    # 记录原始推送日志（追溯用，告警无 device_name，留空）
    save_webhook_log(db, device_id, "", "alarm_report", alarm_time, raw_body)

    alarm = IotAlarm(device_id=device_id, alarm_content=alarm_content, alarm_time=alarm_time)
    db.add(alarm)
    await db.commit()
    await db.refresh(alarm)
    logger.info(f"[save_alarm] 写入成功: id={alarm.id}, device={device_id}, alarm_time={alarm_time}")
    return alarm


def _build_op_detail(op_label: str, entity_label: str, device_id: str, blade_id: str, values: dict, old_dict: dict | None) -> str:
    """构造操作日志 detail：记录写入/修改的完整数据；修改时附带修改前快照。"""
    parts = [
        f"{op_label}{entity_label}",
        f"设备ID: {device_id}",
        f"叶片ID: {blade_id}",
    ]
    if old_dict is not None:
        parts.append("修改前: " + json.dumps(old_dict, ensure_ascii=False, default=str))
    parts.append(("修改后: " if old_dict is not None else "数据: ") + json.dumps(values, ensure_ascii=False, default=str))
    return "\n".join(parts)


# ============================ 查询 ============================

def _base_dict(r) -> dict:
    """Common fields present in both process log and flatness dicts."""
    return {
        "_deviceId": r.device_id,
        "_deviceName": r.device_name,
        "_timestamp": r.event_time,
        "_logId": str(r.id),
        "device_id": r.device_id,
        "device_name": r.device_name,
        "event_time": r.event_time,
        "blade_id": r.blade_id,
    }


def _process_log_to_dict(r: IotProcessLog) -> dict:
    return {
        **_base_dict(r),
        "operator": r.operator,
        "process_start_time": r.process_start_time,
        "process_end_time": r.process_end_time,
        "total_duration": r.total_duration,
        "factory": r.factory,
        "device_type_code": r.device_type_code,
        "scan_result": r.scan_result,
        "bolt_sleeve_max": r.bolt_sleeve_max,
        "bolt_sleeve_min": r.bolt_sleeve_min,
        "pitch_angle": r.pitch_angle,
        "yaw_angle": r.yaw_angle,
        "bcd_estimate": r.bcd_estimate,
        "before_flatness": r.before_flatness,
        "mill_depth": r.mill_depth,
        "mill_cycles": r.mill_cycles,
        "mill_result": r.mill_result,
        "after_flatness": r.after_flatness,
        "adjust_leg_time": r.adjust_leg_time,
        "laser_adjust_time": r.laser_adjust_time,
        "rough_scan_time": r.rough_scan_time,
        "fine_scan_time": r.fine_scan_time,
        "mill_time": r.mill_time,
        "scan_report_time": r.scan_report_time,
        "upper_avg_power": r.upper_avg_power,
        "upper_max_power": r.upper_max_power,
        "lower_avg_power": r.lower_avg_power,
        "lower_max_power": r.lower_max_power,
    }


async def query_blade_list(
    db: AsyncSession,
    device_filter: set[str] | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询叶片及其加工前/后平面度数据（按设备ID集合过滤）。

    返回 {"items": [...], "total": int}，total 为匹配到的 distinct(设备,叶片) 总数，
    供前端分页组件使用。列表只返回摘要 + before/after 各自的主键 id，
    完整明细由前端按 id 调 /iot/flatness/detail/{id} 获取。

    分页在 SQL 层按 (device_id, blade_id) 聚合后执行：每个叶片取加工前/后主键 id、
    最新事件时间；仅保留前/后记录都齐全的叶片，COUNT + ORDER BY + LIMIT/OFFSET
    全部下推数据库，不再按原始行偏移后在 Python 补页。
    """
    page = max(1, page)
    page_size = max(1, page_size)
    base_where = []
    if device_filter is not None:
        if not device_filter:
            return {"items": [], "total": 0}
        base_where.append(IotFlatnessData.device_id.in_(device_filter))

    stage = func.lower(func.coalesce(IotFlatnessData.process_stage, ""))
    before_id_expr = func.max(
        case((stage == "before", IotFlatnessData.id), else_=None)
    ).label("before_id")
    after_id_expr = func.max(
        case((stage == "after", IotFlatnessData.id), else_=None)
    ).label("after_id")
    sort_time_expr = func.max(IotFlatnessData.event_time).label("sort_time")
    max_id_expr = func.max(IotFlatnessData.id).label("max_id")
    measure_time_expr = func.max(IotFlatnessData.measure_time).label("measure_time")
    device_name_expr = func.max(IotFlatnessData.device_name).label("device_name")

    grouped_stmt = (
        select(
            IotFlatnessData.device_id.label("device_id"),
            IotFlatnessData.blade_id.label("blade_id"),
            before_id_expr,
            after_id_expr,
            sort_time_expr,
            max_id_expr,
            measure_time_expr,
            device_name_expr,
        )
        .group_by(IotFlatnessData.device_id, IotFlatnessData.blade_id)
    )
    if base_where:
        grouped_stmt = grouped_stmt.where(*base_where)
    grouped = grouped_stmt.subquery()

    # 完整叶片：加工前 + 加工后记录均存在。
    # 用窗口函数在同一次分组结果上带回匹配总数，避免每页重复执行两次 GROUP BY；
    # 仅当请求页越界（返回 0 行）时再补一次 COUNT 取得真实总数。
    base = grouped_stmt.subquery()
    valid_where = [base.c.before_id.isnot(None), base.c.after_id.isnot(None)]
    total_window = func.count().over().label("total_count")
    page_stmt = (
        select(base, total_window)
        .where(*valid_where)
        .order_by(desc(base.c.sort_time), desc(base.c.max_id))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(page_stmt)).all()
    if rows:
        total = int(rows[0].total_count or 0)
    else:
        total = (
            await db.execute(select(func.count()).select_from(base).where(*valid_where))
        ).scalar() or 0

    items = [
        {
            "id": r.max_id,
            "blade_id": r.blade_id,
            "device_name": r.device_name,
            "_deviceId": r.device_id,
            "_sort_time": r.sort_time or 0,
            "measure_time": r.measure_time,
            "before_id": r.before_id,
            "after_id": r.after_id,
        }
        for r in rows
    ]
    return {"items": items, "total": int(total)}


async def query_flatness_by_id(
    db: AsyncSession, flatness_id: int
) -> dict | None:
    """按 IotFlatnessData 主键 id 获取单条平面度测量详情（完整字段，含 hole_angle/hole_value）。

    设备隔离由调用方通过 _filter_by_devices 用 allowed 集合兜底，
    本方法只负责按 id 取数。
    """
    stmt = select(IotFlatnessData).where(IotFlatnessData.id == flatness_id)
    res = await db.execute(stmt)
    r = res.scalar_one_or_none()
    return _flatness_to_dict(r) if r else None


async def query_process_log_blades(
    db: AsyncSession,
    device_filter: set[str] | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询叶片加工日志（按设备ID集合过滤）。

    返回 {"items": [...], "total": int}，total 为匹配总数，供前端分页组件使用。
    IotProcessLog 在 (device_id, blade_id) 上有唯一键，每个 (设备, 叶片) 恒为 1 行，
    无需读取端去重。按 event_time 倒序，第 1 页即"最新一页"。
    """
    page = max(1, page)
    page_size = max(1, page_size)
    base_where = []
    if device_filter is not None:
        if not device_filter:
            return {"items": [], "total": 0}
        base_where.append(IotProcessLog.device_id.in_(device_filter))

    # 总数
    count_stmt = select(func.count()).select_from(IotProcessLog)
    if base_where:
        count_stmt = count_stmt.where(*base_where)
    total = (await db.execute(count_stmt)).scalar() or 0

    # 分页（按时间倒序，最新在前面）
    stmt = (
        select(IotProcessLog)
        .order_by(desc(IotProcessLog.event_time), desc(IotProcessLog.id))
    )
    if base_where:
        stmt = stmt.where(*base_where)
    stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    result = await db.execute(stmt)
    rows = result.scalars().all()

    items = []
    for r in rows:
        bid = r.blade_id or f"unknown_{r.id}"
        items.append({
            "id": r.id,
            "blade_id": bid,
            "device_name": r.device_name,
            "_deviceId": r.device_id,
            "operator": r.operator,
            "mill_result": r.mill_result,
            "process_start_time": r.process_start_time,
            "event_time": r.event_time,
        })
    return {"items": items, "total": total}


async def query_process_log_by_id(
    db: AsyncSession, log_id: int
) -> dict | None:
    """按 IotProcessLog 主键 id 获取单条加工日志详情（完整字段）。

    设备隔离由调用方通过 _filter_by_devices 用 allowed 集合兜底，
    本方法只负责按 id 取数。
    """
    stmt = select(IotProcessLog).where(IotProcessLog.id == log_id)
    res = await db.execute(stmt)
    r = res.scalar_one_or_none()
    return _process_log_to_dict(r) if r else None


def _flatness_to_dict(r: IotFlatnessData) -> dict:
    return {
        **_base_dict(r),
        "measure_time": r.measure_time,
        "max_value": r.max_value,
        "min_value": r.min_value,
        "pv_value": r.pv_value,
        "rms": r.rms,
        "hole_angle": r.hole_angle,
        "hole_value": r.hole_value,
        "process_stage": r.process_stage,
    }


async def query_flatness_exact(
    db: AsyncSession,
    blade_id: str,
    process_stage: str | None = None,
    device_ids: set[str] | None = None,
) -> list[IotFlatnessData]:
    """Exact-match query for single blade flatness by blade_id + optional stage.

    device_ids 为设备ID集合（下推到 SQL 的 device_id IN (...)）；None 表示不按设备过滤
    （由调用方已完成的设备隔离/全量语义决定）。
    """
    stmt = select(IotFlatnessData).where(IotFlatnessData.blade_id == blade_id)
    if process_stage:
        stmt = stmt.where(IotFlatnessData.process_stage == process_stage)
    if device_ids is not None:
        stmt = stmt.where(IotFlatnessData.device_id.in_(device_ids))
    stmt = stmt.order_by(desc(IotFlatnessData.event_time), desc(IotFlatnessData.id)).limit(2)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def query_process_logs_exact(
    db: AsyncSession,
    blade_id: str,
    device_ids: set[str] | None = None,
) -> list[IotProcessLog]:
    """Exact-match query for single blade process log by blade_id.

    device_ids 为设备ID集合（下推到 SQL 的 device_id IN (...)）；None 表示不按设备过滤
    （由调用方已完成的设备隔离/全量语义决定）。
    """
    stmt = (
        select(IotProcessLog)
        .where(IotProcessLog.blade_id == blade_id)
    )
    if device_ids is not None:
        stmt = stmt.where(IotProcessLog.device_id.in_(device_ids))
    stmt = stmt.order_by(desc(IotProcessLog.event_time), desc(IotProcessLog.id)).limit(1)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def query_process_logs_for_download(
    db: AsyncSession,
    device_filter: set[str] | None = None,
    start_time_ms: int | None = None,
    end_time_ms: int | None = None,
    blade_name: str | None = None,
) -> list[IotProcessLog]:
    """查询加工日志用于批量下载，支持按设备ID集合、时间范围和叶片名称模糊过滤。

    时间范围（start_time_ms / end_time_ms）为必填 —— 不允许无边界拉取全表数据。
    时间过滤使用 event_time（毫秒时间戳；写入链路保证至少为 0、不会为空），按闭区间范围过滤。
    blade_name 为叶片编号模糊查询，留空不过滤。
    device_filter 为设备ID集合：None 表示不按设备过滤；空集表示无可用设备直接返回空。
    单次最多返回 DOWNLOAD_MAX_ROWS 行（防御性上限）。
    """

    # 下载必须带时间范围，禁止无边界拉取
    if start_time_ms is None or end_time_ms is None:
        return []

    stmt = (
        select(IotProcessLog)
        .order_by(desc(IotProcessLog.event_time), desc(IotProcessLog.id))
        .limit(DOWNLOAD_MAX_ROWS)
    )

    conditions = []
    if device_filter is not None:
        if not device_filter:
            return []
        conditions.append(IotProcessLog.device_id.in_(device_filter))
    if blade_name:
        conditions.append(IotProcessLog.blade_id.like(f"%{blade_name}%"))
    conditions.append(IotProcessLog.event_time >= start_time_ms)
    conditions.append(IotProcessLog.event_time <= end_time_ms)

    if conditions:
        stmt = stmt.where(and_(*conditions))

    result = await db.execute(stmt)
    return list(result.scalars().all())


async def query_flatness_for_download(
    db: AsyncSession,
    device_filter: set[str] | None = None,
    start_time_ms: int | None = None,
    end_time_ms: int | None = None,
    blade_name: str | None = None,
) -> list[IotFlatnessData]:
    """查询平面度数据用于批量下载，支持按设备ID集合、时间范围和叶片名称模糊过滤。

    时间范围（start_time_ms / end_time_ms）为必填 —— 不允许无边界拉取全表数据。
    时间过滤使用 event_time（毫秒时间戳；写入链路保证至少为 0、不会为空），按闭区间范围过滤。
    blade_name 为叶片编号模糊查询，留空不过滤。
    device_filter 为设备ID集合：None 表示不按设备过滤；空集表示无可用设备直接返回空。
    单次最多返回 DOWNLOAD_MAX_ROWS 行（防御性上限）。
    """

    # 下载必须带时间范围，禁止无边界拉取
    if start_time_ms is None or end_time_ms is None:
        return []

    stmt = (
        select(IotFlatnessData)
        .order_by(desc(IotFlatnessData.event_time), desc(IotFlatnessData.id))
        .limit(DOWNLOAD_MAX_ROWS)
    )

    conditions = []
    if device_filter is not None:
        if not device_filter:
            return []
        conditions.append(IotFlatnessData.device_id.in_(device_filter))
    if blade_name:
        conditions.append(IotFlatnessData.blade_id.like(f"%{blade_name}%"))
    conditions.append(IotFlatnessData.event_time >= start_time_ms)
    conditions.append(IotFlatnessData.event_time <= end_time_ms)

    if conditions:
        stmt = stmt.where(and_(*conditions))

    result = await db.execute(stmt)
    return list(result.scalars().all())


# 下载接口单次最大导出行数（防御性上限：即便时间范围很大也不至于 OOM）
DOWNLOAD_MAX_ROWS = 200_000


def _flatness_log_conditions(
    device_filter: set[str] | None,
    blade_name: str | None,
) -> list | None:
    """平面度统计/摘要共用过滤条件；device_filter 为空集时返回 None（无可用设备）。"""
    conditions = []
    if device_filter is not None:
        if not device_filter:
            return None
        conditions.append(IotProcessLog.device_id.in_(device_filter))
    if blade_name:
        conditions.append(IotProcessLog.blade_id.like(f"%{blade_name}%"))
    return conditions


async def query_flatness_statistics(
    db: AsyncSession,
    device_filter: set[str] | None = None,
    blade_name: str | None = None,
    offset: int = 0,
    limit: int = 20,
) -> dict:
    """查询叶片的加工前后平面度对比统计（SQL 层计数 + 分页，不再返回全量记录）。

    返回 {"items": [...], "total": int}。
    写入侧已对 (device_id, blade_id) 做 upsert，每个 (device, blade) 恒为 1 行。
    过滤条件：
      - device_filter：设备ID集合（按登录用户可访问设备隔离），None 表示不按设备过滤；
        空集表示「无可用设备」直接返回空。
      - blade_name：叶片编号（叶片名称）模糊查询，可选。
    """
    conditions = _flatness_log_conditions(device_filter, blade_name)
    if conditions is None:
        return {"items": [], "total": 0}

    count_stmt = select(func.count()).select_from(IotProcessLog)
    if conditions:
        count_stmt = count_stmt.where(and_(*conditions))
    total = int((await db.execute(count_stmt)).scalar() or 0)
    if total == 0:
        return {"items": [], "total": 0}

    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 200))
    stmt = (
        select(
            IotProcessLog.blade_id,
            IotProcessLog.device_name,
            IotProcessLog.device_id,
            IotProcessLog.before_flatness,
            IotProcessLog.after_flatness,
            IotProcessLog.mill_result,
            IotProcessLog.operator,
            IotProcessLog.process_start_time,
            IotProcessLog.event_time,
            IotProcessLog.mill_depth,
            IotProcessLog.total_duration,
        )
        .order_by(desc(IotProcessLog.event_time), desc(IotProcessLog.id))
        .offset(offset)
        .limit(limit)
    )
    if conditions:
        stmt = stmt.where(and_(*conditions))
    rows = (await db.execute(stmt)).all()

    stats = []
    for r in rows:
        before_val = r.before_flatness
        after_val = r.after_flatness
        # 计算改善量：正值表示平面度变好
        improvement = None
        if before_val is not None and after_val is not None:
            improvement = round(before_val - after_val, 4)
        stats.append({
            "blade_id": r.blade_id,
            "device_name": r.device_name,
            "_deviceId": r.device_id,
            "before_flatness": before_val,
            "after_flatness": after_val,
            "improvement": improvement,
            "mill_result": r.mill_result,
            "operator": r.operator,
            "process_start_time": r.process_start_time,
            "event_time": r.event_time,
            "mill_depth": r.mill_depth,
            "total_duration": r.total_duration,
        })
    return {"items": stats, "total": total}


def _build_flatness_trend(daily: dict[str, int]) -> dict:
    """按日汇总表构造首页 14 天 / 12 周 / 12 月趋势分桶（标签与前端原口径一致）。"""
    daily_by_date = {}
    for ds, count in daily.items():
        try:
            daily_by_date[date.fromisoformat(ds)] = int(count)
        except (TypeError, ValueError):
            continue

    today = datetime.now().date()

    day_list = []
    for i in range(13, -1, -1):
        d = today - timedelta(days=i)
        day_list.append({
            "label": d.strftime("%m-%d"),
            "count": daily_by_date.get(d, 0),
        })

    dow = today.weekday()  # 周一=0，与前端 (getDay()+6)%7 一致
    this_week_start = today - timedelta(days=dow)
    week_list = []
    for i in range(11, -1, -1):
        s = this_week_start - timedelta(days=i * 7)
        e = s + timedelta(days=7)
        count = sum(v for d, v in daily_by_date.items() if s <= d < e)
        week_list.append({"label": s.strftime("%m-%d"), "count": count})

    month_list = []
    for i in range(11, -1, -1):
        y = today.year
        m = today.month - i
        while m <= 0:
            m += 12
            y -= 1
        s = date(y, m, 1)
        if m == 12:
            e = date(y + 1, 1, 1)
        else:
            e = date(y, m + 1, 1)
        count = sum(v for d, v in daily_by_date.items() if s <= d < e)
        month_list.append({"label": f"{y}-{m:02d}", "count": count})

    return {"day": day_list, "week": week_list, "month": month_list}


async def query_flatness_summary(
    db: AsyncSession,
    device_filter: set[str] | None = None,
    blade_name: str | None = None,
) -> dict:
    """首页平面度/叶片摘要——全部指标用一条 SQL 分组聚合完成。

    按「本地日期」分桶（无法解析时间为 NULL 桶），同一次扫描内用条件聚合计算：
    总片数、今日片数、加工时长的 SUM/COUNT、合格数、判定数；
    Python 侧只对「日期桶数量级」的结果行求和并构造 14 天 / 12 周 / 12 月趋势，
    不再为了摘要扫描两遍加工日志，也不返回明细行。
    """
    conditions = _flatness_log_conditions(device_filter, blade_name)
    if conditions is None:
        return {
            "total": 0,
            "today_count": 0,
            "avg_duration": 0,
            "duration_count": 0,
            "qualified_count": 0,
            "judged_count": 0,
            "trend": _build_flatness_trend({}),
        }

    now = datetime.now()
    today_start = datetime(now.year, now.month, now.day)
    today_start_ms = int(today_start.timestamp() * 1000)
    tomorrow_start_ms = int((today_start + timedelta(days=1)).timestamp() * 1000)
    ts_expr = func.coalesce(
        func.nullif(IotProcessLog.event_time, 0),
        IotProcessLog.process_start_time,
        0,
    )
    # ts_expr <= 0 / NULL 的脏数据归入 NULL 桶：计入总量，但不进趋势日期桶
    day_bucket = case(
        (ts_expr > 0, func.date_format(func.from_unixtime(ts_expr / 1000), "%Y-%m-%d")),
        else_=None,
    )

    stmt = select(
        day_bucket.label("day"),
        func.count(IotProcessLog.id).label("cnt"),
        func.coalesce(func.sum(case((
            and_(ts_expr >= today_start_ms, ts_expr < tomorrow_start_ms), 1
        ), else_=0)), 0).label("today_count"),
        func.coalesce(func.sum(IotProcessLog.total_duration), 0).label("duration_sum"),
        func.count(IotProcessLog.total_duration).label("duration_count"),
        func.coalesce(func.sum(case((
            and_(
                IotProcessLog.after_flatness.isnot(None),
                IotProcessLog.after_flatness <= QUALIFY_THRESHOLD_FOR_DASHBOARD,
            ), 1
        ), else_=0)), 0).label("qualified_count"),
        func.coalesce(func.sum(case((
            IotProcessLog.after_flatness.isnot(None), 1
        ), else_=0)), 0).label("judged_count"),
    ).group_by(day_bucket)
    if conditions:
        stmt = stmt.where(and_(*conditions))

    rows = (await db.execute(stmt)).all()
    total = 0
    today_count = 0
    duration_sum = 0.0
    duration_count = 0
    qualified_count = 0
    judged_count = 0
    daily: dict[str, int] = {}
    for row in rows:
        cnt = int(row.cnt or 0)
        total += cnt
        today_count += int(row.today_count or 0)
        duration_sum += float(row.duration_sum or 0)
        duration_count += int(row.duration_count or 0)
        qualified_count += int(row.qualified_count or 0)
        judged_count += int(row.judged_count or 0)
        if row.day is not None:
            daily[str(row.day)] = daily.get(str(row.day), 0) + cnt

    return {
        "total": total,
        "today_count": today_count,
        "avg_duration": round(duration_sum / duration_count, 4) if duration_count else 0,
        "duration_count": duration_count,
        "qualified_count": qualified_count,
        "judged_count": judged_count,
        "trend": _build_flatness_trend(daily),
    }


async def query_device_process_statistics(
    db: AsyncSession,
    device_id: str,
    start_time_ms: int | None = None,
    end_time_ms: int | None = None,
    blade_keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """查询某台设备的叶片加工信息统计（用于设备详情页），SQL 分页 + SQL 聚合。

    过滤条件：
      - device_id：必填，按设备 ID 精确匹配。
      - start_time_ms / end_time_ms：event_time（毫秒）闭区间过滤，均为可选。
      - blade_keyword：叶片编号（叶片名称）模糊查询，可选（留空表示全部）。
      - page / page_size：明细分页（后端下发 LIMIT/OFFSET）；汇总统计基于全部过滤结果。

    统计规则：每台叶片因写入侧 upsert 恒为 1 行（即「最后加工」结果），无需读取时去重；
    若某叶片某字段为空或 0，则该字段不参与对应平均值计算。

    返回：{"records": [...], "statistics": {...}, "total": int, "page": int, "page_size": int}
    """
    page = max(1, page)
    page_size = max(1, page_size)
    conditions = [IotProcessLog.device_id == device_id]
    if start_time_ms is not None:
        conditions.append(IotProcessLog.event_time >= start_time_ms)
    if end_time_ms is not None:
        conditions.append(IotProcessLog.event_time <= end_time_ms)
    if blade_keyword:
        conditions.append(IotProcessLog.blade_id.like(f"%{blade_keyword}%"))
    cond_expr = and_(*conditions)

    # 总数与各字段有效值均值全部在 SQL 聚合（过滤 NULL 和 0 后 AVG，保持原口径）
    def _avg_valid(col):
        return func.avg(case((and_(col.isnot(None), col != 0), col), else_=None))

    agg = (
        await db.execute(
            select(
                func.count(IotProcessLog.id).label("total"),
                _avg_valid(IotProcessLog.before_flatness).label("avg_before"),
                _avg_valid(IotProcessLog.after_flatness).label("avg_after"),
                _avg_valid(IotProcessLog.mill_depth).label("avg_depth"),
                _avg_valid(IotProcessLog.total_duration).label("avg_duration"),
            ).where(cond_expr)
        )
    ).one()
    total = int(agg.total or 0)

    def _round4(v):
        return round(float(v), 4) if v is not None else None

    statistics = {
        "blade_count": total,
        "avg_before_flatness": _round4(agg.avg_before),
        "avg_after_flatness": _round4(agg.avg_after),
        "avg_mill_depth": _round4(agg.avg_depth),
        "avg_total_duration": _round4(agg.avg_duration),
    }

    # 当前页明细：按时间倒序取一页，不把全部叶片读入内存
    stmt = (
        select(IotProcessLog)
        .where(cond_expr)
        .order_by(desc(IotProcessLog.event_time), desc(IotProcessLog.id))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    rows = (await db.execute(stmt)).scalars().all()

    records = []
    for r in rows:
        bid = r.blade_id or f"unknown_{r.id}"
        records.append({
            "blade_id": bid,
            "device_id": r.device_id,
            "device_name": r.device_name,
            "operator": r.operator,
            "mill_result": r.mill_result,
            "before_flatness": r.before_flatness,
            "after_flatness": r.after_flatness,
            "mill_depth": r.mill_depth,
            "total_duration": r.total_duration,
            "process_start_time": r.process_start_time,
            "process_end_time": r.process_end_time,
            "event_time": r.event_time,
        })

    return {"records": records, "statistics": statistics, "total": total, "page": page, "page_size": page_size}


async def query_device_names(
    db: AsyncSession,
    allowed_ids: set[str] | None = None,
    product: str | None = None,
) -> list[str]:
    """返回去重后的设备名称列表（可选按可访问设备 ID / 产品 过滤），用于前端过滤下拉框。"""

    # 按产品筛选时，先取该产品下（且在可访问范围内）的设备 ID，再取这些设备有加工日志的名称
    if product:
        dev_stmt = select(IotDevice.id).where(
            func.lower(IotDevice.product_name) == product.strip().lower()
        )
        if allowed_ids is not None:
            if not allowed_ids:
                return []
            dev_stmt = dev_stmt.where(IotDevice.id.in_(allowed_ids))
        dev_res = await db.execute(dev_stmt)
        dev_ids = {r[0] for r in dev_res.all()}
        if not dev_ids:
            return []
        stmt = select(IotProcessLog.device_name).distinct().where(
            IotProcessLog.device_id.in_(dev_ids)
        )
    else:
        stmt = select(IotProcessLog.device_name).distinct()
        if allowed_ids is not None:
            if not allowed_ids:
                return []
            stmt = stmt.where(IotProcessLog.device_id.in_(allowed_ids))

    result = await db.execute(stmt)
    names = [n for n in result.scalars().all() if n]
    return sorted(names)


# ============================ 告警查询 ============================

async def query_alarms(
    db: AsyncSession,
    device_id: str | None = None,
    start_time: int | None = None,
    end_time: int | None = None,
    limit: int = 100,
    allowed_ids: set[str] | None = None,
) -> list[dict]:
    """查询已存储的告警记录（按报警时间倒序，最新在前）

    start_time / end_time：报警时间范围过滤（毫秒时间戳，闭区间，均可选）。
    allowed_ids：仅返回这些设备 ID 的告警（用于按登录用户所属设备隔离数据）；为空集合时返回空列表。
    配合 device_id 使用时命中复合索引 (device_id, alarm_time)，性能友好。
    """
    stmt = select(IotAlarm).order_by(desc(IotAlarm.alarm_time), desc(IotAlarm.id))
    if device_id:
        stmt = stmt.where(IotAlarm.device_id == device_id)
    if allowed_ids is not None:
        if not allowed_ids:
            return []
        stmt = stmt.where(IotAlarm.device_id.in_(allowed_ids))
    if start_time is not None:
        stmt = stmt.where(IotAlarm.alarm_time >= start_time)
    if end_time is not None:
        stmt = stmt.where(IotAlarm.alarm_time <= end_time)
    stmt = stmt.limit(limit)
    result = await db.execute(stmt)
    return [_alarm_to_dict(r) for r in result.scalars().all()]


def _alarm_to_dict(r: IotAlarm) -> dict:
    return {
        "id": r.id,
        "device_id": r.device_id,
        "alarm_content": r.alarm_content,
        "alarm_time": r.alarm_time,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


async def query_device_alarms(
    db: AsyncSession,
    allowed_ids: set[str] | None = None,
    device_name: str | None = None,
    blade_name: str | None = None,
    alarm_keyword: str | None = None,
    start_time: int | None = None,
    end_time: int | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """查询用户名下设备的告警信息（联合 iot_device 返回设备名），支持分页。

    查询条件：
      - device_name：设备名称模糊过滤（可选，留空表示全部所属设备）。
      - alarm_keyword：告警内容关键词模糊过滤（可选，包含即命中，留空表示不按内容筛选）。
          在 SQL 层与设备隔离条件一起过滤，保证 count 与分页数据口径一致；
          autoescape=True 把用户输入中的 % / _ / 转义符当字面量，避免通配符误匹配。
      - start_time / end_time：告警时间范围（毫秒时间戳，闭区间，均可选；留空表示不限制该侧）。
          与叶片名筛选带来的加工时间区间叠加时取交集（AND）。
      - blade_name：叶片名称（叶片编号）精确匹配（可选，需输入完整叶片编号）。
          若该条件提供，会先在候选设备的 iot_process_log 中核验该叶片是否存在：
            - 不存在 → 返回 error（"叶片「xxx」不在所选设备的加工记录中"），alarms 为空；
            - 存在   → 告警时间需落在该叶片的加工时段 [process_start_time, process_end_time] 内，
                       并回显 blade_range（加工时间起止）。
      - page / page_size：分页参数（均从 1 / 正数开始），避免一次性返回大量告警。

    返回：{"alarms": [...], "blade_range": {...}|None, "error": str|None,
           "total": int, "page": int, "page_size": int}
      alarms 每项：device_name / device_id / alarm_content / alarm_time
    """
    if allowed_ids is not None and not allowed_ids:
        return {"alarms": [], "blade_range": None, "error": None, "total": 0, "page": page, "page_size": page_size}

    # 1) 候选设备 id -> name（按可选 device_name 过滤）
    # allowed_ids 为 None 表示无设备范围限制（如超管），此时不加 device_id 过滤
    dev_stmt = select(IotDevice.id, IotDevice.name)
    if allowed_ids is not None:
        dev_stmt = dev_stmt.where(IotDevice.id.in_(allowed_ids))
    if device_name:
        dev_stmt = dev_stmt.where(IotDevice.name.like(f"%{device_name}%"))
    dev_rows = (await db.execute(dev_stmt)).all()
    id_to_name = {d_id: (d_name or d_id) for d_id, d_name in dev_rows}
    candidate_ids = set(id_to_name.keys())

    if not candidate_ids:
        msg = f"未找到名称为「{device_name}」的设备" if device_name else "无可用设备"
        return {"alarms": [], "blade_range": None, "error": msg, "total": 0, "page": page, "page_size": page_size}

    blade_range = None
    blade_val = blade_name.strip() if blade_name else ""

    # 2) 叶片名称特殊处理：先核验候选设备的加工记录中是否存在该叶片（精确匹配完整叶片编号）
    if blade_val:
        bl_stmt = (
            select(
                func.count(IotProcessLog.id).label("cnt"),
                func.min(IotProcessLog.process_start_time).label("min_start"),
                func.max(IotProcessLog.process_end_time).label("max_end"),
            )
            .where(IotProcessLog.device_id.in_(candidate_ids))
            .where(IotProcessLog.blade_id == blade_val)
        )
        bl = (await db.execute(bl_stmt)).first()
        if not bl or not bl.cnt:
            return {
                "alarms": [],
                "blade_range": None,
                "error": f"叶片「{blade_val}」不在所选设备的加工记录中（请填写完整叶片编号）",
                "total": 0,
                "page": page,
                "page_size": page_size,
            }
        blade_range = {
            "blade_name": blade_val,
            "start_time": bl.min_start,
            "end_time": bl.max_end,
        }

    # 3) 告警查询（按报警时间倒序）+ 分页
    page = max(1, page)
    page_size = max(1, page_size)
    offset_val = (page - 1) * page_size

    # 基础过滤条件（候选设备 + 时间范围 + 可选叶片加工时间区间 + 可选告警内容关键词）
    filter_conds = [IotAlarm.device_id.in_(candidate_ids)]
    if start_time is not None:
        filter_conds.append(IotAlarm.alarm_time >= start_time)
    if end_time is not None:
        filter_conds.append(IotAlarm.alarm_time <= end_time)
    if blade_val:
        # 告警时间需落在该叶片实际加工时段内（同设备）
        filter_conds.append(
            select(1)
            .where(
                IotProcessLog.device_id == IotAlarm.device_id,
                IotProcessLog.blade_id == blade_val,
                IotProcessLog.process_start_time.isnot(None),
                IotProcessLog.process_end_time.isnot(None),
                IotAlarm.alarm_time.isnot(None),
                IotAlarm.alarm_time >= IotProcessLog.process_start_time,
                IotAlarm.alarm_time <= IotProcessLog.process_end_time,
            )
            .exists()
        )
    if alarm_keyword and alarm_keyword.strip():
        filter_conds.append(
            IotAlarm.alarm_content.contains(alarm_keyword.strip(), autoescape=True)
        )

    # 总数（用于分页）
    count_stmt = select(func.count(IotAlarm.id)).where(and_(*filter_conds))
    total = (await db.execute(count_stmt)).scalar() or 0

    # 当前页数据
    data_stmt = (
        select(IotAlarm)
        .where(and_(*filter_conds))
        .order_by(desc(IotAlarm.alarm_time), desc(IotAlarm.id))
        .offset(offset_val)
        .limit(page_size)
    )
    rows = (await db.execute(data_stmt)).scalars().all()

    alarms = [
        {
            "device_name": id_to_name.get(r.device_id, r.device_id),
            "device_id": r.device_id,
            "alarm_content": r.alarm_content,
            "alarm_time": r.alarm_time,
        }
        for r in rows
    ]

    return {
        "alarms": alarms,
        "blade_range": blade_range,
        "error": None,
        "total": total,
        "page": page,
        "page_size": page_size,
    }
