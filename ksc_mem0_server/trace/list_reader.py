"""SQL pagination for time-window Trace lists."""


from .catalog import selected_values


def _visible(alias):
    """构造排除正在清理节点的 SQL 条件。

    Args:
        alias: 当前查询中 trace_node 的表别名。

    Returns:
        读取 detail_json 中清理标识的 SQL 表达式。
    """
    return f"COALESCE({alias}.detail_json->>'purging', 'false') <> 'true'"


def _abnormal(alias):
    """构造与查询层一致的异常节点筛选条件。

    Args:
        alias: 使用该条件的节点表别名。

    Returns:
        含快照时间占位符的 SQL 条件，包括失败、超时和重试。
    """
    data = f"{alias}.detail_json"
    return (
        f"({alias}.status='FAILED' "
        f"OR jsonb_array_length({data}->'abnormal'->'reasons') > 0 "
        f"OR {data}->'error'->>'type'='timeout' "
        f"OR {data}->>'failure_category' "
        "IN ('observability_timeout','observability_unavailable') "
        f"OR ({alias}.status IN ('WAITING','PROCESSING') AND "
        f"({alias}.expected_end_at <= %s "
        f"OR {data}->'execution'->>'retrying' IN ('true','1'))))"
    )


def window_page(reader, request, start, end, cutoff, page, size, *, spans=False, now=None):
    """在同一读快照中获取时间窗口内的列表页及进度。

    Args:
        reader: 绑定产品与读事务游标的查询对象。
        request: 列表筛选、排序及异常筛选选项。
        start: 窗口起点，含该时间。
        end: 窗口上界。
        cutoff: 保留期起点。
        page: 从 1 开始的页号。None 取供聚合 Token 排序的字段。
        size: 每页最大记录数。
        spans: 为真时按 Span 读取，否则按 Trace 入口读取。
        now: 读快照时间，用于判断节点是否超时。

    Returns:
        四元组 (结果行, 总数, 最新更新时间, 最早待整理事件时间)。
    """
    root_from = f" FROM {reader.node_table} AS r"
    nodes_from = root_from + f" JOIN {reader.node_table} AS n ON n.product_id=r.product_id AND n.trace_id=r.trace_id"
    window = (
        "r.product_id=%s AND r.node_type='ROOT' AND r.registered_at >= %s AND r.registered_at < %s "
        f"AND {_visible('r')}"
    )
    window_args = [reader.product_id, max(start, cutoff), end]
    # Trace 列表以入口为单位。Span 列表同时展开 Worker，并检查其业务入口的保留状态。
    if spans:
        window += (
            " AND (r.origin_trace_id IS NULL OR EXISTS ("
            f"SELECT 1 FROM {reader.node_table} AS o WHERE o.product_id=r.product_id AND o.trace_id=r.origin_trace_id "
            f"AND o.node_type='ROOT' AND o.registered_at >= %s AND {_visible('o')}))"
        )
        window_args.append(cutoff)
    else:
        window += (
            " AND r.origin_trace_id IS NULL "
            "AND COALESCE(r.detail_json->>'trace_kind', 'ENTRY') <> 'WORKER'"
        )
    where = window
    args = window_args.copy()
    filters = request.filters
    operations = selected_values(filters.operation)
    if operations:
        where += f" AND r.operation IN ({', '.join(['%s'] * len(operations))})"
        args.extend(operations)
    statuses = selected_values(filters.status)
    if statuses:
        # PROCESSING 包含所有非终态；选中它时，只需排除未选中的终态。
        comparison = "IN"
        if "PROCESSING" in statuses:
            comparison = "NOT IN"
            statuses = tuple(status for status in ("SUCCEEDED", "FAILED") if status not in statuses)
        if statuses:
            where += f" AND r.status {comparison} ({', '.join(['%s'] * len(statuses))})"
            args.extend(statuses)

    cursor = reader.cursor
    only_errors = filters.only_errors
    separate_latest = spans or only_errors
    latest = None
    if only_errors:
        # 异常列表的更新时间取所选 Trace 中所有节点的最大值，覆盖错误状态的变化。
        cursor.execute(
            f"SELECT MAX(n.updated_at) AS latest{nodes_from} WHERE {where} AND n.registered_at >= %s",
            [*args, cutoff],
        )
        latest = cursor.fetchone()["latest"]
    elif spans:
        cursor.execute("SELECT MAX(r.updated_at) AS latest" + root_from + " WHERE " + where, args)
        latest = cursor.fetchone()["latest"]

    selection = root_from
    alias = "r"
    if spans:
        alias = "n"
        selection = nodes_from
        where += " AND n.node_type IN ('ROOT','SPAN') AND n.registered_at >= %s"
        args.append(cutoff)
        for column, value in (("n.status", filters.span_status),
                              ("COALESCE(NULLIF(NULLIF(n.detail_json->>'span_type', 'null'), ''), 'internal')", filters.span_type)):
            values = selected_values(value)
            if values:
                where += f" AND {column} IN ({', '.join(['%s'] * len(values))})"
                args.extend(values)
        if only_errors:
            where += " AND " + _abnormal("n")
            args.append(now)
    elif only_errors:
        # 根节点、同一 Trace 的 Span 或关联 Worker 出现异常时，入口作为一条结果返回。
        where += (
            f" AND ({_abnormal('r')}"
            f" OR EXISTS (SELECT 1 FROM {reader.node_table} AS s "
            "WHERE s.product_id=r.product_id AND s.trace_id=r.trace_id "
            f"AND s.node_type='SPAN' AND s.registered_at >= %s AND {_abnormal('s')})"
            f" OR EXISTS (SELECT 1 FROM {reader.node_table} AS w "
            "WHERE w.product_id=r.product_id AND w.origin_trace_id=r.trace_id "
            f"AND w.node_type='ROOT' AND w.registered_at >= %s AND {_visible('w')} "
            f"AND ({_abnormal('w')} OR EXISTS (SELECT 1 FROM {reader.node_table} AS ws "
            "WHERE ws.product_id=w.product_id AND ws.trace_id=w.trace_id "
            f"AND ws.node_type='SPAN' AND ws.registered_at >= %s AND {_abnormal('ws')}))))"
        )
        args.extend((now, cutoff, now, cutoff, now, cutoff, now))

    rows = []
    if page is None and spans:
        # 根 Span 的聚合用量需在查询层计算。普通 Span 只读取可能进入当前页的前 size 条。
        cursor.execute(f"SELECT COUNT(*) AS total{selection} WHERE {where}", args)
        total = cursor.fetchone()["total"]
        order = "DESC" if request.sort_order == "desc" else "ASC"
        cursor.execute(
            f"SELECT n.*{selection} WHERE {where} AND n.node_type='SPAN' "
            f"ORDER BY n.total_tokens IS NULL, n.total_tokens {order}, n.trace_id, n.node_key LIMIT %s",
            [*args, size],
        )
        rows = list(cursor.fetchall())
        cursor.execute(
            "SELECT n.trace_id, n.node_key, n.node_type, n.total_tokens, n.origin_trace_id, n.registered_at, "
            "jsonb_build_object('relations', n.detail_json->'relations', "
            "'trace_kind', n.detail_json->'trace_kind') AS detail_json "
            f"{selection} WHERE {where} AND n.node_type='ROOT'", args,
        )
        rows.extend(cursor.fetchall())
    elif page is None:
        # Token 排序先取根节点索引和关联记录，由查询层汇入 Worker 用量后再分页。
        cursor.execute(
            "SELECT r.trace_id, r.registered_at, r.updated_at, r.total_tokens, "
            "jsonb_build_object('relations', r.detail_json->'relations') AS detail_json "
            f"{selection} WHERE {where}",
            args,
        )
        rows = list(cursor.fetchall())
        total = len(rows)
        if not separate_latest:
            # 事件整理事务同时更新变更节点和根节点时间，可直接从已读根节点计算列表更新时间。
            latest = max((row["updated_at"] for row in rows), default=None)
    else:
        summary = "COUNT(*) AS total"
        if not separate_latest:
            summary += ", MAX(r.updated_at) AS latest"
        cursor.execute(f"SELECT {summary}{selection} WHERE {where}", args)
        metrics = cursor.fetchone()
        total = metrics["total"]
        latest = metrics.get("latest", latest)
        offset = (page - 1) * size
        if offset < total:
            sort = {"start_at": "start_at", "duration_ms": "duration_ms", "total_tokens": "total_tokens"}[request.sort_by]
            order = "DESC" if request.sort_order == "desc" else "ASC"
            # 相同排序值按 Trace ID 和节点键固定顺序，保证同一读快照内分页稳定。
            tie_breaker = f"{alias}.trace_id" + (", n.node_key" if spans else "")
            cursor.execute(
                f"SELECT {alias}.*{selection} WHERE {where} "
                f"ORDER BY {alias}.{sort} IS NULL, {alias}.{sort} {order}, {tie_breaker} LIMIT %s OFFSET %s",
                [*args, size, offset],
            )
            rows = list(cursor.fetchall())

    # 用窗口内最早的待整理事件衡量列表延迟，范围沿用根节点查询条件。
    cursor.execute(
        f"SELECT MIN(e.received_at) AS oldest_at FROM {reader.event_table} AS e "
        "WHERE e.product_id=%s AND e.processed_at IS NULL AND EXISTS (SELECT 1 "
        + root_from + " WHERE r.trace_id=e.trace_id AND " + window + ")",
        [reader.product_id, *window_args],
    )
    return rows, total, latest, cursor.fetchone()["oldest_at"]
