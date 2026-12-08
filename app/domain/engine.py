import heapq
import math

from .availability import minute_for, CATEGORIES, amount, blackout_overlaps, distance, number, remaining, span, valid_policy
from .catalog import CATEGORY_CODE, LiveCatalog


def _parse_query(query):
    text = query.get("text", "")
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 40:
        raise ValueError("text must name a pickup category")
    term = text.strip().casefold()
    x = number(query.get("x_km"), -50, 50, "x_km")
    y = number(query.get("y_km"), -50, 50, "y_km")
    radius = number(query.get("radius_km", 3), .1, 30, "radius_km")
    start, end = span(query.get("start"), query.get("end"))
    quantity = amount(query.get("quantity", 1))
    limit = query.get("limit", 8)
    if type(limit) is not int or not 1 <= limit <= 25:
        raise ValueError("limit must be a 1–25 integer")
    return term, x, y, radius, start, end, quantity, limit


def _evaluate_indexed(catalog, query, context):
    term, x, y, radius, start, end, quantity, limit = _parse_query(query)
    now = minute_for(query, context)
    aliases, per_channel = valid_policy(catalog.policy)
    categories = [term] if term in CATEGORIES else aliases.get(term, [])
    # 只含 3 个品类的小查找表：把本次查询的别名优先级映射到稳定品类编码。
    rank_by_code = [-1, -1, -1]
    for rank, name in enumerate(categories):
        rank_by_code[CATEGORY_CODE[name]] = rank
    category_codes = catalog.category_codes

    ids, id_rank = catalog.ids, catalog.id_rank
    xs, ys, starts, ends, units = catalog.xs, catalog.ys, catalog.starts, catalog.ends, catalog.remaining_units
    # 在线窗口下标在目录构建期固定，闭店改动要等下一发布才会改变这份目录。
    live = catalog.live_index
    r2 = radius * radius
    lower_start = start if start > now else now

    # 三个有界堆只保留各自通道的前 per_channel 个候选。填满后走廉价拒绝路径，
    # 仅当候选严格更优时才构造元组并替换堆顶；距离统一用平方距离，与欧氏距离同序。
    category_heap, nearby_heap, time_heap = [], [], []
    cat_full = near_full = time_full = False
    for idx in live:
        dx = x - xs[idx]
        dy = y - ys[idx]
        d2 = dx * dx + dy * dy
        cat = rank_by_code[category_codes[idx]]
        if cat >= 0:
            if not cat_full:
                heapq.heappush(category_heap, (-cat, -d2, -id_rank[idx], idx))
                cat_full = len(category_heap) >= per_channel
            else:
                root = category_heap[0]
                if -cat > root[0] or (-cat == root[0] and (-d2 > root[1] or
                       (-d2 == root[1] and -id_rank[idx] > root[2]))):
                    heapq.heapreplace(category_heap, (-cat, -d2, -id_rank[idx], idx))
        if d2 <= r2:
            near_key = (-d2, -id_rank[idx])
            if not near_full:
                heapq.heappush(nearby_heap, (*near_key, idx))
                near_full = len(nearby_heap) >= per_channel
            elif near_key > nearby_heap[0][:-1]:
                heapq.heapreplace(nearby_heap, (*near_key, idx))
        window_end = ends[idx]
        window_start = starts[idx]
        overlap_end = end if end < window_end else window_end
        overlap_start = lower_start if lower_start > window_start else window_start
        overlap = overlap_end - overlap_start
        if overlap > 0:
            time_key = (overlap, -d2, -id_rank[idx])
            if not time_full:
                heapq.heappush(time_heap, (*time_key, idx))
                time_full = len(time_heap) >= per_channel
            elif time_key > time_heap[0][:-1]:
                heapq.heapreplace(time_heap, (*time_key, idx))

    cat_flag = bytearray(len(ids))
    near_flag = bytearray(len(ids))
    time_flag = bytearray(len(ids))
    for entry in category_heap:
        cat_flag[entry[-1]] = 1
    for entry in nearby_heap:
        near_flag[entry[-1]] = 1
    for entry in time_heap:
        time_flag[entry[-1]] = 1

    # 最终候选必须被至少一路召回看到、品类命中、在半径内、时段重叠且余量充足。
    ranked = []
    for idx in live:
        if not (cat_flag[idx] or near_flag[idx] or time_flag[idx]):
            continue
        cat = rank_by_code[category_codes[idx]]
        if cat < 0 or units[idx] < quantity:
            continue
        dx = x - xs[idx]
        dy = y - ys[idx]
        d2 = dx * dx + dy * dy
        if d2 > r2:
            continue
        window_end = ends[idx]
        window_start = starts[idx]
        overlap_end = end if end < window_end else window_end
        overlap_start = lower_start if lower_start > window_start else window_start
        if overlap_end <= overlap_start:
            continue
        distance_value = math.sqrt(d2)
        channels = []
        if cat_flag[idx]:
            channels.append("category")
        if near_flag[idx]:
            channels.append("nearby")
        if time_flag[idx]:
            channels.append("time")
        item = {"id": ids[idx], "shop": catalog.shops[idx], "category": catalog.categories[idx],
                "pickup_from": overlap_start, "pickup_until": overlap_end,
                # 公里保留 6 位小数（0.000001 km = 1 毫米），同时给出米，几十厘米的差异不再被抹平。
                "distance_km": round(distance_value, 6),
                "distance_m": round(distance_value * 1000, 2),
                "pickup_units": units[idx], "recall_channels": channels}
        ranked.append((cat, d2, id_rank[idx], item))

    # 排序只认真实距离：开门时间不参与，几十厘米的差距不会被排期顶掉；
    # 距离完全相等时才用稳定的 id 秩决断，结果对同一快照始终确定。
    ranked.sort()
    items = [entry[3] for entry in ranked[:limit]]
    return {"items": items,
            "metadata": {"blocked_windows": catalog.blocked_count,
                         "recall_sizes": {"category": min(len(category_heap), per_channel),
                                          "nearby": min(len(nearby_heap), per_channel),
                                          "time": min(len(time_heap), per_channel)}}}


def evaluate(query, records, policy, context):
    """小样本/预检路径的纯函数检索，行为与索引路径保持一致。"""
    term, x, y, radius, start, end, quantity, limit = _parse_query(query)
    now = minute_for(query, context)
    aliases, per_channel = valid_policy(policy)
    categories = [term] if term in CATEGORIES else aliases.get(term, [])
    rows = [row for row in records if not blackout_overlaps(policy, row["shop"], row["start"], row["end"])]
    locations = {row["id"]: distance(x, y, row) for row in rows}
    timing = {row["id"]: max(0, min(end, row["end"]) - max(start, now, row["start"])) for row in rows}
    channels = {
        "category": sorted((row for row in rows if row["category"] in categories),
                           key=lambda row: (categories.index(row["category"]), locations[row["id"]], row["id"])),
        "nearby": sorted((row for row in rows if locations[row["id"]] <= radius),
                         key=lambda row: (locations[row["id"]], row["id"])),
        "time": sorted((row for row in rows if timing[row["id"]] > 0),
                       key=lambda row: (-timing[row["id"]], locations[row["id"]], row["id"])),
    }
    traced = {}
    for channel, selected in channels.items():
        for row in selected[:per_channel]:
            traced.setdefault(row["id"], []).append(channel)
    ranked = []
    for row in rows:
        identity = row["id"]
        if (identity not in traced or row["category"] not in categories or locations[identity] > radius
                or timing[identity] <= 0 or remaining(row) < quantity):
            continue
        ranked.append({"id": identity, "shop": row["shop"], "category": row["category"],
                       "pickup_from": max(start, now, row["start"]), "pickup_until": min(end, row["end"]),
                       "distance_km": round(locations[identity], 6),
                       "distance_m": round(locations[identity] * 1000, 2),
                       "pickup_units": remaining(row), "recall_channels": traced[identity]})
    # 用完整精度距离排序，避免四舍五入后并列；开门时间不参与，距离完全相等才按 id 决断。
    ranked.sort(key=lambda row: (categories.index(row["category"]), locations[row["id"]], row["id"]))
    return {"items": ranked[:limit], "metadata": {"blocked_windows": len(records) - len(rows),
            "recall_sizes": {name: min(len(results), per_channel) for name, results in channels.items()}}}


def search_catalog(catalog, query, context):
    if not isinstance(catalog, LiveCatalog):
        raise TypeError("search_catalog requires a LiveCatalog")
    return _evaluate_indexed(catalog, query, context)
