from app.domain.contracts import DEMOS
from app.domain.engine import evaluate, search_catalog
from app.errors import BusinessError, Missing
from app.jsoncodec import dump, object_value
from app.policies import get
from app.postings import lookup
from app.releases import active, checked_snapshot


def context_for(actor, current, query):
    context = {"actor": actor.name, "role": actor.role,
               "revision": current["revision"], "generation": current["generation"]}
    if "minute" in query:
        context["minute"] = query["minute"]
    return context


def execute(query, rows, policy, context):
    query = object_value(query, "query")
    if sum(len(str(key)) for key in query) > 1500 or len(dump(query).encode("utf-8")) > 16000:
        raise BusinessError("Query exceeds its size limit")
    try:
        result = object_value(evaluate(query, rows, policy, context), "result")
        items = result.get("items")
        if not isinstance(items, list) or any(not isinstance(item, dict) or
             not isinstance(item.get("id"), str) or not item["id"] for item in items):
            raise BusinessError("Invalid item list returned by search")
        dump(result)
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise BusinessError(str(error)[:300]) from error
    return result


def _lexical(db, current, query):
    label = query.get("text", "") or ""
    return lookup(db, current["generation"], label) if isinstance(label, str) else None


def live_search(db, query, actor, cache=None, executor=None):
    query = object_value(query, "query")
    current = active(db)
    if current is None:
        raise Missing("Publish a catalog before searching")
    if executor is not None:
        # 主进程在同一读事务里锁定唯一 generation，执行器（含进程池）只使用该代
        # 不可变目录，单次查询完整落在改动前或改动后的一版。
        context = context_for(actor, current, query)
        context["lexical_ids"] = _lexical(db, current, query)
        result, current = executor.run(db, query, context)
    elif cache is not None:
        # 整次查询只使用这一个不可变目录：窗口集合、顺序与数量同属一代，
        # 事务期间即使有闭店/预约改动并发发布，也不会读到半新半旧的结果。
        catalog = cache.get(db, current)
        context = context_for(actor, current, query)
        context["lexical_ids"] = _lexical(db, current, query)
        result = search_catalog(catalog, query, context)
    else:
        rows = checked_snapshot(db, current)
        policy = get(db, current["revision"])
        context = context_for(actor, current, query)
        context["lexical_ids"] = _lexical(db, current, query)
        result = execute(query, [body for _, _, body in rows], policy, context)
    return {**result, "generation": current["generation"], "revision": current["revision"],
            "snapshot": current["checksum"]}


def validate_examples(rows, policy, actor, examples=None, current=None):
    current = current or {"revision": 0, "generation": 0}
    cases = examples if examples is not None else DEMOS
    if not isinstance(cases, (list, tuple)) or not 1 <= len(cases) <= 100:
        raise BusinessError("Supply 1–100 query examples")
    output = []
    for case in cases:
        if not isinstance(case, (list, tuple)) or len(case) != 2:
            raise BusinessError("Each example is [query, expected_top_id]")
        query, expected = case
        query = object_value(query, "example query")
        if expected is not None and not isinstance(expected, str):
            raise BusinessError("Expected item ID must be a string or null")
        result = execute(query, rows, policy, context_for(actor, current, query))
        actual = result["items"][0]["id"] if result["items"] else None
        output.append({"expected": expected, "actual": actual, "pass": actual == expected})
    return {"matched": sum(row["pass"] for row in output), "total": len(output), "cases": output}
