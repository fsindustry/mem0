"""Trace retention date calculations for UTC timestamps."""

from calendar import monthrange


def retention_cutoff(now):
    """按六个自然月计算 Trace 保留期下界。

    Args:
        now: 作为计算基准的 UTC datetime。

    Returns:
        回退六个月后的 datetime，保留基准的时分秒。
    """
    return shift_months(now, -6)


def shift_months(value, months):
    """按自然月移动日期，目标月份天数不足时取月末。

    Args:
        value: 待移动的日期或时间对象。
        months: 移动月数，正数加月份，负数减月份。

    Returns:
        移动后的同类对象，日期超出目标月份时取该月最后一天。
    """
    year, offset = divmod(value.year * 12 + value.month - 1 + months, 12)
    month = offset + 1
    # 按自然月计算边界，遇短月时对齐到该月最后一天。
    return value.replace(year=year, month=month, day=min(value.day, monthrange(year, month)[1]))
