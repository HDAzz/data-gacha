"""Shared annotation queries, paginated views and streaming serializers."""
import csv
import io
import json

from . import deck, indexer

VERDICTS = ("pass", "flag", "reject")
SELECT = """SELECT r.record_uid,r.display_id,r.source_id,s.name AS source_name,r.line_no,
    r.stratum,r.preview,a.verdict,a.tags_json,a.note,a.annotator,a.created_at,a.updated_at """
JOIN = """ FROM annotations a JOIN records r USING(record_uid)
           JOIN sources s ON s.id=r.source_id WHERE 1=1"""
DATASETS = {"pass_only": "a.verdict='pass'", "exclude_reject": "a.verdict IS NOT 'reject'",
            "flag_only": "a.verdict='flag'", "reject_only": "a.verdict='reject'"}


def query(params):
    sql = JOIN
    args = []
    if params.get("verdict"):
        if params["verdict"] not in VERDICTS:
            raise ValueError("未知结论")
        sql += " AND a.verdict=?"
        args.append(params["verdict"])
    if params.get("source_id"):
        sql += " AND r.source_id=?"
        args.append(deck.integer(params["source_id"]))
    if params.get("stratum"):
        sql += " AND r.stratum=?"
        args.append(params["stratum"])
    if params.get("tag"):
        sql += " AND EXISTS (SELECT 1 FROM json_each(a.tags_json) WHERE value=?)"
        args.append(params["tag"])
    if params.get("q"):
        fields = ("r.display_id", "r.preview", "a.note", "a.tags_json", "a.annotator", "s.name")
        sql += " AND (" + " OR ".join(f"instr(lower({key}),lower(?))" for key in fields) + ")"
        args.extend([params["q"]] * len(fields))
    order = ("r.source_id,r.line_no" if params.get("sort") in ("source", "line", "line_no")
             else "a.updated_at DESC,a.record_uid")
    return sql, args, " ORDER BY " + order


def item(row):
    result = dict(row)
    result["tags"] = json.loads(result.pop("tags_json"))
    return result


def listing(conn, params):
    page = deck.integer(params.get("page", 1), high=10**9)
    size = deck.integer(params.get("page_size", 20), high=200)
    sql, args, order = query(params)
    stats = dict.fromkeys(VERDICTS, 0)
    stats.update(conn.execute("SELECT verdict,count(*)" + sql + " GROUP BY verdict", args).fetchall())
    rows = conn.execute(SELECT + sql + order + " LIMIT ? OFFSET ?", [*args, size, (page-1)*size])
    return dict(items=list(map(item, rows)), stats=stats, total=sum(stats.values()),
                page=page, page_size=size)


def annotations(conn, params, fmt):
    sql, args, order = query(params)
    rows = conn.execute(SELECT + sql + order, args)
    if fmt == "csv":
        buffer = io.StringIO()
        fields = [col[0] for col in rows.description if col[0] != "tags_json"] + ["tags"]
        writer = csv.DictWriter(buffer, fieldnames=fields)
        writer.writeheader()
        yield buffer.getvalue()
        for row in rows:
            data = item(row)
            data["tags"] = json.dumps(data["tags"], ensure_ascii=False)
            buffer.seek(0)
            buffer.truncate()
            writer.writerow(data)
            yield buffer.getvalue()
    else:
        if fmt == "json":
            yield "["
        for i, row in enumerate(rows):
            if i and fmt == "json":
                yield ","
            yield json.dumps(item(row), ensure_ascii=False) + "\n"
        if fmt == "json":
            yield "]"


def dataset(conn, kind):
    # Validate participating files before sending the first response bytes.
    condition = DATASETS[kind]
    join = " FROM records r LEFT JOIN annotations a USING(record_uid) WHERE r.source_id=? AND "
    files = []
    for source in conn.execute("SELECT * FROM sources ORDER BY id"):
        if conn.execute("SELECT 1" + join + condition + " LIMIT 1", (source["id"],)).fetchone():
            indexer.open_source(source).close()
            files.append(source)
    needs_separator = False
    for source in files:
        with indexer.open_source(source) as stream:
            rows = conn.execute("SELECT byte_offset,byte_len,digest" + join + condition +
                                " ORDER BY r.line_no", (source["id"],))
            for row in rows:
                raw = indexer.read_bytes(stream, row)
                if needs_separator:
                    yield b"\n"
                yield raw
                needs_separator = not raw.endswith(b"\n")
