"""Binary JSONL indexing. Only metadata and a short preview live in SQLite."""
import hashlib
import json
import os
from pathlib import Path

from . import db


class StaleSource(Exception):
    """Reading the recorded range from the current file would be unsafe."""


def parse(raw):
    def invalid(value):
        raise ValueError(value)
    return json.loads(raw.decode("utf-8-sig"), parse_constant=invalid)


def metadata(value, name, line):
    obj = value if isinstance(value, dict) else {}
    meta = obj.get("meta")
    source = meta.get("sourceId") if isinstance(meta, dict) else None

    def first(*items):
        return next(str(x) for x in items if isinstance(x, (str, int, float)) and str(x).strip())

    display = first(obj.get("id"), obj.get("uid"), source, f"{name}#L{line}")
    stratum = first(*(obj.get(k) for k in ("corpus", "category", "split", "model")), name)
    messages = obj.get("messages")
    count = len(messages) if isinstance(messages, list) else 0
    images = tools = False
    reasoning = bool(obj.get("reasoning"))
    length = 0
    preview = ""

    def visit(item):
        nonlocal images, tools, reasoning, length, preview
        if isinstance(item, dict):
            images |= bool(item.get("image_url") or item.get("image") or
                           item.get("type") in ("image", "image_url"))
            tools |= bool(item.get("tool_calls") or item.get("role") == "tool")
            reasoning |= bool(item.get("reasoning_content"))
            for key, child in item.items():
                if key not in ("role", "type", "image_url", "image"):
                    visit(child)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif item is not None:
            text = str(item)
            if "data:image/" in text:
                images = True
                if text.startswith("data:image/"):
                    return
            reasoning |= "<think>" in text
            length += len(text)
            if len(preview) < 240:
                preview = (preview + " " + text[:240]).strip()[:240]

    visit(messages if count else value)
    if count:
        for key in ("reasoning", "reasoning_content", "tool_calls", "image_url", "image"):
            if obj.get(key):
                visit({key: obj[key]})
    return (display, stratum, length, max(1, length // 4), count,
            int(images), int(tools), int(reasoning), preview.replace("\n", " "))


INSERT = """
    INSERT INTO records(source_id,line_no,byte_offset,byte_len,record_uid,display_id,
        stratum,char_len,est_tokens,msg_count,has_images,has_tools,has_reasoning,
        preview,deck_rank,digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
"""


def index_file(conn, path, name, origin):
    path = Path(path).resolve()
    stat = path.stat()
    old = conn.execute("SELECT * FROM sources WHERE path=?", (str(path),)).fetchone()
    if old and (old["file_size"], old["mtime_ns"]) == (stat.st_size, stat.st_mtime_ns):
        return dict(id=old["id"], name=old["name"], line_count=old["line_count"], skipped=True)
    if old:
        sid, name = old["id"], old["name"]
    else:
        sid = conn.execute("INSERT INTO sources(name,path,origin) VALUES (?,?,?)",
                           (name, str(path), origin)).lastrowid
    seed = db.state(conn, "shuffle_seed")
    line = valid = invalid = 0
    batch = []
    with path.open("rb") as stream:
        while True:
            offset = stream.tell()
            raw = stream.readline()
            if not raw:
                break
            line += 1
            digest = hashlib.blake2b(raw, digest_size=16).digest()
            if old:
                # Preserve history only for byte-identical rows at the same line.
                previous = conn.execute("SELECT digest FROM records WHERE source_id=? AND line_no=?",
                                        (sid, line)).fetchone()
                if previous and previous[0] == digest:
                    conn.execute("UPDATE records SET byte_offset=? WHERE source_id=? AND line_no=?",
                                 (offset, sid, line))
                    valid += 1
                    continue
                if previous:
                    conn.execute("DELETE FROM records WHERE source_id=? AND line_no=?", (sid, line))
            if not raw.strip():
                continue
            try:
                fields = metadata(parse(raw), name, line)
            except (ValueError, RecursionError):
                invalid += 1
                continue
            uid = f"{sid}:{line}"
            batch.append((sid, line, offset, len(raw), uid, *fields, db.rank(seed, uid), digest))
            valid += 1
            if len(batch) >= 1000:
                conn.executemany(INSERT, batch)
                batch.clear()
    conn.executemany(INSERT, batch)
    if old:
        conn.execute("DELETE FROM records WHERE source_id=? AND line_no>?", (sid, line))
    check_stat(path.stat(), dict(file_size=stat.st_size, mtime_ns=stat.st_mtime_ns, name=name))
    conn.execute("UPDATE sources SET file_size=?,mtime_ns=?,line_count=?,indexed_at=? WHERE id=?",
                 (stat.st_size, stat.st_mtime_ns, valid, db.now(), sid))
    db.rebuild_progress(conn, sid)
    return dict(id=sid, name=name, line_count=valid, invalid=invalid, skipped=False)


def scan(conn, directory, recursive, uploads):
    root = Path(directory).expanduser().resolve()
    if not root.is_dir():
        raise ValueError("目录不存在或无法访问")
    if root.is_relative_to(uploads):
        raise ValueError("上传目录由工作区管理")
    files = []
    for path in sorted(root.rglob("*") if recursive else root.iterdir()):
        if path.suffix.lower() != ".jsonl" or path.is_symlink() or not path.is_file():
            continue
        if not path.resolve().is_relative_to(uploads):
            files.append(index_file(conn, path, str(path.relative_to(root)), "directory"))
    db.set_state(conn, active_data_dir=root)
    return files


def check_stat(stat, row):
    if (stat.st_size, stat.st_mtime_ns) != (row["file_size"], row["mtime_ns"]):
        raise StaleSource(f"{row['name']} 已变化，请重新扫描")


def open_source(row):
    try:
        stream = open(row["path"], "rb")
    except OSError as exc:
        raise StaleSource(f"{row['name']} 无法读取，请检查文件") from exc
    try:
        check_stat(os.fstat(stream.fileno()), row)
    except Exception:
        stream.close()
        raise
    return stream


def read_bytes(stream, row):
    if stream.tell() != row["byte_offset"]:
        stream.seek(row["byte_offset"])
    raw = stream.read(row["byte_len"])
    if hashlib.blake2b(raw, digest_size=16).digest() != row["digest"]:
        raise StaleSource("行内容已变化，请重新扫描")
    return raw


def annotation(row):
    if row["verdict"] is None:
        return None
    return dict(verdict=row["verdict"], tags=json.loads(row["tags_json"]), note=row["note"],
                annotator=row["annotator"], created_at=row["created_at"], updated_at=row["updated_at"])


def detail(conn, uid):
    row = conn.execute("""
        SELECT r.*,s.path,s.name,s.file_size,s.mtime_ns,a.verdict,a.tags_json,
               a.note,a.annotator,a.created_at,a.updated_at
        FROM records r JOIN sources s ON r.source_id=s.id
        LEFT JOIN annotations a USING(record_uid) WHERE r.record_uid=?""", (uid,)).fetchone()
    if not row:
        raise LookupError("样本不存在")
    with open_source(row) as stream:
        data = parse(read_bytes(stream, row))
    info = {k: row[k] for k in ("source_id", "record_uid", "line_no", "display_id", "stratum",
                                "char_len", "est_tokens", "msg_count", "has_images", "has_tools",
                                "has_reasoning", "preview", "draw_count", "cycle_id", "last_drawn_at")}
    return dict(info, source_name=row["name"], data=data, annotation=annotation(row))
