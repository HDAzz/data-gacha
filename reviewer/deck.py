"""All non-random decks share a cycle. Zero denotes a card left in the deck."""
import secrets
from collections import deque

from . import db, indexer

MODES = ("coverage_deck", "stratified_deck", "shortest", "longest", "random",
         "unannotated_priority")
BUCKETS = {"short": "est_tokens<512", "medium": "est_tokens BETWEEN 512 AND 2047",
           "long": "est_tokens>=2048", "very_long": "est_tokens>=8192"}
COUNTERS = ("total", "drawn", "annotated", "pass", "flag", "reject")


def integer(value, low=1, high=2**63 - 1):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdigit():
        raise ValueError("需要正整数")
    n = int(value)
    if not low <= n <= high:
        raise ValueError(f"数字需在 {low} 至 {high} 之间")
    return n


def boolean(value):
    if not isinstance(value, bool):
        raise ValueError("需要布尔值")
    return value


def filters(options):
    where = ["source_id IN (SELECT id FROM sources WHERE enabled=1)"]
    args = []
    ids = options.get("source_ids", [])
    if not isinstance(ids, list):
        raise ValueError("source_ids 需为数组")
    if ids:
        where.append("source_id IN (" + ",".join("?" * len(ids)) + ")")
        args.extend(integer(i) for i in ids)
    if options.get("stratum"):
        where.append("stratum=?")
        args.append(str(options["stratum"]))
    simple = len(where)
    modality = options.get("modality", "all")
    if modality in ("image", "images", "multimodal", "text", "text_only"):
        where.append("has_images=?")
        args.append(int(modality not in ("text", "text_only")))
    elif modality not in (None, "", "all"):
        raise ValueError("未知模态")
    for key in ("has_tools", "has_reasoning"):
        if options.get(key) not in (None, "", "all"):
            where.append(key + "=?")
            args.append(boolean(options[key]))
    bucket = options.get("len_bucket")
    if bucket not in (None, "", "all"):
        if not isinstance(bucket, str) or bucket not in BUCKETS:
            raise ValueError("未知长度区间")
        where.append(BUCKETS[bucket])
    if options.get("keyword"):
        where.append("(instr(lower(preview),lower(?)) OR instr(lower(display_id),lower(?)))")
        args.extend([str(options["keyword"])] * 2)
    use_progress = len(where) == simple
    exclude = boolean(options.get("exclude_annotated", True)) or options.get("mode") == "unannotated_priority"
    return " AND ".join(where), args, use_progress, exclude


def unannotated(exclude):
    return (" AND NOT EXISTS (SELECT 1 FROM annotations a WHERE a.record_uid=r.record_uid)"
            if exclude else "")


def pool(conn, options):
    where, args, simple, exclude = filters(options)
    if simple:
        sums = "sum(total-annotated),sum(drawn-drawn_annotated)" if exclude else "sum(total),sum(drawn)"
        row = conn.execute(f"SELECT {sums} FROM progress WHERE {where}", args).fetchone()
    else:
        where += unannotated(exclude)
        row = conn.execute(f"SELECT count(*),sum(cycle_id>0) FROM records r WHERE {where}", args).fetchone()
    total, drawn = (n or 0 for n in row)
    return dict(total=total, drawn=drawn, remaining=total-drawn,
                coverage_rate=drawn / total if total else 0, current_cycle=int(db.state(conn, "current_cycle")))


def stratified(conn, query, args, count):
    last = db.state(conn, "last_stratum")
    strata = conn.execute("""
        SELECT DISTINCT stratum FROM progress JOIN sources ON sources.id=source_id
        WHERE enabled AND total>drawn ORDER BY stratum<=?,stratum""", (last,))
    queue = deque()
    picked = []
    # Lazily open the next bucket. Each cursor advances in rank order.
    for row in strata:
        cursor = conn.execute(query + " AND stratum=? ORDER BY deck_rank LIMIT ?",
                              [*args, row[0], count])
        card = cursor.fetchone()
        if card:
            picked.append(card)
            queue.append(cursor)
            if len(picked) == count:
                break
    while queue and len(picked) < count:
        cursor = queue.popleft()
        card = cursor.fetchone()
        if card:
            picked.append(card)
            queue.append(cursor)
    if picked:
        db.set_state(conn, last_stratum=picked[-1]["stratum"])
    return picked


def draw(conn, options):
    count = integer(options.get("count", 1), high=100)
    mode = options.get("mode", MODES[0])
    if mode not in MODES:
        raise ValueError("未知抽卡模式")
    where, args, _, exclude = filters(options)
    where += unannotated(exclude)
    query = f"SELECT record_uid,source_id,stratum,cycle_id FROM records r WHERE {where}"
    if mode not in ("random", "unannotated_priority"):
        query += " AND cycle_id=0"
    if mode == "stratified_deck":
        picked = stratified(conn, query, args, count)
    else:
        order = {"shortest": "est_tokens,deck_rank", "longest": "est_tokens DESC,deck_rank",
                 "random": "random()", "unannotated_priority": "cycle_id,deck_rank"}.get(mode, "deck_rank")
        picked = conn.execute(f"{query} ORDER BY {order} LIMIT ?", [*args, count]).fetchall()
    cycle = int(db.state(conn, "current_cycle"))
    timestamp = db.now()
    cards = []
    for row in picked:
        uid = row["record_uid"]
        if row["cycle_id"] == 0:
            conn.execute("""
                UPDATE progress SET drawn=drawn+1,
                drawn_annotated=drawn_annotated+EXISTS(SELECT 1 FROM annotations WHERE record_uid=?)
                WHERE source_id=? AND stratum=?""", (uid, row["source_id"], row["stratum"]))
        conn.execute("""UPDATE records SET cycle_id=?,draw_count=draw_count+1,last_drawn_at=?
                        WHERE record_uid=?""", (cycle, timestamp, uid))
        cards.append(indexer.detail(conn, uid))
    progress = pool(conn, options)
    completed = progress["remaining"] == 0
    message = ""
    if not progress["total"]:
        message = "没有匹配的未标注样本" if exclude else "没有匹配的样本"
    elif completed:
        message = "本轮已 100% 覆盖全部匹配样本，可开启新一轮洗牌。"
    return dict(cards=cards, progress=progress, cycle_completed=completed, message=message)


def reshuffle(conn):
    cycle = int(db.state(conn, "current_cycle")) + 1
    seed = secrets.token_hex(16)
    db.set_state(conn, current_cycle=cycle, shuffle_seed=seed, last_stratum="")
    conn.execute("UPDATE records SET cycle_id=0, deck_rank=deck_rank(?,record_uid)", (seed,))
    conn.execute("UPDATE progress SET drawn=0,drawn_annotated=0")
    return dict(current_cycle=cycle)


def rates(group):
    total, labeled = group["total"], group["annotated"]
    return dict(group, remaining=total-group["drawn"],
                coverage_rate=group["drawn"] / total if total else 0,
                annotation_rate=labeled / total if total else 0,
                pass_rate=group["pass"] / labeled if labeled else 0)


def overview(conn):
    sources = {r["id"]: dict(r, **dict.fromkeys(COUNTERS, 0))
               for r in conn.execute("SELECT * FROM sources ORDER BY id")}
    strata = {}
    totals = dict.fromkeys(COUNTERS, 0)
    for row in conn.execute("SELECT * FROM progress ORDER BY stratum"):
        name = row["stratum"]
        if name not in strata:
            strata[name] = dict(stratum=name, **dict.fromkeys(COUNTERS, 0))
        for group in (sources[row["source_id"]], strata[name], totals):
            for k in COUNTERS:
                group[k] += row[k]
    tags = conn.execute("""SELECT value,count(*) AS n FROM annotations,json_each(tags_json)
                           GROUP BY value ORDER BY n DESC,value""")
    return dict(rates(totals), source_count=len(sources), sources=list(map(rates, sources.values())),
                strata=list(map(rates, strata.values())), tags=dict(tags.fetchall()),
                active_data_dir=db.state(conn, "active_data_dir"),
                current_cycle=int(db.state(conn, "current_cycle")))
