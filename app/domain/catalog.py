"""不可变发布目录。

一次发布由固定的窗口快照、策略和校验和组成，发布成功后不再改变。
目录在首次被查询时构建一次：完成快照校验、JSON 解析和预计算，
之后所有查询共享同一份内存目录，保证同代查询看到完全一致的窗口、
顺序与数量。跨代发布则产生一个全新的目录对象，旧目录要么整体保留、
要么整体替换，绝不会把两代内容混用。

为支撑 3 万窗口下的低延迟检索，窗口字段在构建期就展开为并列的紧凑
数组，查询热路径只做下标访问和算术运算，避免逐行字典查找。
距离比较统一使用平方距离（与欧氏距离同序），只在生成最终条目时开方。
"""

from dataclasses import dataclass

from .availability import CATEGORIES, blackout_overlaps, valid_policy

# 稳定的品类内部编码；查询期再映射到该查询别名表中的优先级。
CATEGORY_CODE = {name: idx for idx, name in enumerate(sorted(CATEGORIES))}


@dataclass(frozen=True)
class LiveCatalog:
    generation: int
    revision: int
    checksum: str
    rows: tuple
    policy: dict
    blocked: bytearray       # blocked[i] 为真表示该窗口所在店铺处于闭店时段
    blocked_count: int       # 因闭店被隐藏的窗口总数，用于稳定输出 metadata
    live_index: tuple        # 未被闭店隐藏的窗口下标，查询期无需每次重新过滤
    ids: tuple
    id_rank: tuple           # 按 id 字典序的稳定秩，用于距离完全相等时的确定性决断
    shops: tuple
    categories: tuple
    category_codes: bytearray  # 稳定品类编码，查询期映射为别名优先级，-1 表示不命中
    xs: tuple
    ys: tuple
    starts: tuple
    ends: tuple
    remaining_units: tuple

    @classmethod
    def build(cls, release, records, policy):
        """records 为已经过校验和核对的 (id, sequence, body) 快照。"""
        valid_policy(policy)
        rows = tuple(body for _, _, body in records)
        ordered_ids = sorted(row["id"] for row in rows)
        id_ranks = {identity: rank for rank, identity in enumerate(ordered_ids)}
        blocked_flags, ids, ranks, shops, categories = [], [], [], [], []
        category_codes = bytearray()
        xs, ys, starts, ends, remaining_units = [], [], [], [], []
        for row in rows:
            blocked_flags.append(blackout_overlaps(policy, row["shop"], row["start"], row["end"]))
            ids.append(row["id"])
            ranks.append(id_ranks[row["id"]])
            shops.append(row["shop"])
            categories.append(row["category"])
            category_codes.append(CATEGORY_CODE[row["category"]])
            xs.append(row["x_km"])
            ys.append(row["y_km"])
            starts.append(row["start"])
            ends.append(row["end"])
            remaining_units.append(row["capacity"] - sum(b["quantity"] for b in row["bookings"]))
        blocked = bytearray(blocked_flags)
        live_index = tuple(idx for idx, flag in enumerate(blocked) if not flag)
        return cls(release["generation"], release["revision"], release["checksum"], rows, policy,
                   blocked, sum(blocked_flags), live_index, tuple(ids), tuple(ranks), tuple(shops),
                   tuple(categories), category_codes, tuple(xs), tuple(ys), tuple(starts),
                   tuple(ends), tuple(remaining_units))
