"""Run the local reviewer with python3 app.py --help."""
import argparse
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from flask import Flask, Response, g, jsonify, request

from reviewer import db, deck, exporter, indexer


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("请提交 JSON 对象")
    return data


def string(data, key, default=""):
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ValueError(f"{key} 需要字符串")
    return value


def update_annotation(conn, uid, data):
    row = conn.execute("""SELECT source_id,stratum,cycle_id,verdict FROM records
                          LEFT JOIN annotations USING(record_uid) WHERE record_uid=?""", (uid,)).fetchone()
    if not row:
        raise LookupError("样本不存在")
    old = row["verdict"]
    new = None
    result = None
    if data is None:
        conn.execute("DELETE FROM annotations WHERE record_uid=?", (uid,))
    else:
        new = data.get("verdict")
        if new not in exporter.VERDICTS:
            raise ValueError("结论应为 pass、flag 或 reject")
        tags = data.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise ValueError("标签必须是字符串数组")
        tags = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
        who = string(data, "annotator").strip() or "default"
        stamp = db.now()
        saved = conn.execute("""
            INSERT INTO annotations VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(record_uid) DO UPDATE SET verdict=excluded.verdict,
                tags_json=excluded.tags_json,note=excluded.note,annotator=excluded.annotator,
                updated_at=excluded.updated_at RETURNING *""",
            (uid, new, json.dumps(tags, ensure_ascii=False), string(data, "note"), who, stamp, stamp))
        result = indexer.annotation(saved.fetchone())
    if new != old:
        delta = int(bool(new)) - int(bool(old))
        counts = [int(new == v) - int(old == v) for v in exporter.VERDICTS]
        conn.execute("""UPDATE progress SET annotated=annotated+?, drawn_annotated=drawn_annotated+?,
                        pass=pass+?,flag=flag+?,reject=reject+? WHERE source_id=? AND stratum=?""",
                     (delta, delta if row["cycle_id"] else 0, *counts, row["source_id"], row["stratum"]))
    return dict(record_uid=uid, annotation=result)


def create_app(workspace_dir="./workspace", data_dir=None):
    app = Flask(__name__)
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    workspace = Path(workspace_dir).expanduser().resolve()
    uploads = workspace / "uploads"
    if uploads.is_symlink():
        raise ValueError("uploads 不能是符号链接")
    db.init(workspace)
    if data_dir:
        with closing(db.connect(workspace)) as conn, db.transaction(conn):
            indexer.scan(conn, data_dir, True, uploads)

    @app.before_request
    def connect():
        if request.path.startswith("/api/") and not request.path.startswith("/api/export/"):
            origin = request.headers.get("Origin")
            if request.method != "GET" and origin and urlsplit(origin).netloc != request.host:
                return jsonify(error="禁止跨站写入"), 403
            g.conn = db.connect(workspace)
            if request.method == "GET":
                g.conn.execute("BEGIN")

    @app.teardown_request
    def disconnect(error):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.errorhandler(ValueError)
    @app.errorhandler(LookupError)
    @app.errorhandler(indexer.StaleSource)
    @app.errorhandler(OSError)
    @app.errorhandler(sqlite3.Error)
    def problem(exc):
        status = 400
        if isinstance(exc, LookupError):
            status = 404
        if isinstance(exc, (indexer.StaleSource, sqlite3.Error)):
            status = 409
        return jsonify(error=str(exc)), status

    @app.get("/")
    def home():
        return app.send_static_file("index.html")

    @app.get("/api/overview")
    def overview():
        return deck.overview(g.conn)

    @app.get("/api/sources")
    def sources():
        return dict(sources=deck.overview(g.conn)["sources"])

    @app.post("/api/sources/scan-dir")
    def scan():
        data = body()
        directory = string(data, "dir_path").strip()
        if not directory:
            raise ValueError("请填写目录")
        with db.transaction(g.conn):
            return dict(sources=indexer.scan(g.conn, directory,
                                             deck.boolean(data.get("recursive", True)), uploads))

    @app.post("/api/sources/upload")
    def upload():
        files = [file for _, file in request.files.items(multi=True)]
        if not files:
            raise ValueError("请选择文件")
        copied = []
        results = []
        try:
            for file in files:
                name = Path((file.filename or "").replace("\\", "/")).name
                if Path(name).suffix.lower() != ".jsonl":
                    raise ValueError("只接受 .jsonl 文件")
                path = uploads / (uuid.uuid4().hex + ".jsonl")
                with path.open("xb") as stream:
                    copied.append((path, name))
                    file.save(stream)
            with db.transaction(g.conn):
                for path, name in copied:
                    results.append(indexer.index_file(g.conn, path, name, "upload"))
        except Exception:
            for path, _ in copied:
                path.unlink(missing_ok=True)
            raise
        return dict(sources=results)

    @app.route("/api/sources/<int:sid>", methods=["PATCH", "DELETE"])
    def change_source(sid):
        with db.transaction(g.conn):
            source = g.conn.execute("SELECT * FROM sources WHERE id=?", (deck.integer(sid),)).fetchone()
            if not source:
                raise LookupError("数据源不存在")
            if request.method == "PATCH":
                enabled = deck.boolean(body().get("enabled"))
                g.conn.execute("UPDATE sources SET enabled=? WHERE id=?", (enabled, sid))
                return dict(id=sid, enabled=enabled)
            g.conn.execute("DELETE FROM sources WHERE id=?", (sid,))
            if source["origin"] == "upload":
                path = Path(source["path"])
                if path.parent != uploads or uploads.is_symlink() or path.is_symlink():
                    raise ValueError("上传副本路径异常")
                path.unlink(missing_ok=True)
            return dict(ok=True)

    @app.post("/api/draw")
    def draw():
        with db.transaction(g.conn):
            return deck.draw(g.conn, body())

    @app.post("/api/deck/preview")
    def preview():
        with db.transaction(g.conn, write=False):
            return deck.pool(g.conn, body())

    @app.post("/api/deck/reshuffle")
    def reshuffle():
        with db.transaction(g.conn):
            return deck.reshuffle(g.conn)

    @app.get("/api/records/<uid>")
    def record(uid):
        return indexer.detail(g.conn, uid)

    @app.route("/api/annotations/<uid>", methods=["PUT", "DELETE"])
    def annotate(uid):
        with db.transaction(g.conn):
            return update_annotation(g.conn, uid, body() if request.method == "PUT" else None)

    @app.get("/api/annotations")
    def annotations():
        return exporter.listing(g.conn, request.args)

    @app.get("/api/export/<kind>")
    def export(kind):
        params = request.args.copy()
        fmt = params.get("format", "json")
        dataset = params.get("filter", "pass_only")
        if kind == "dataset":
            fmt = "jsonl"
            if dataset not in exporter.DATASETS:
                raise ValueError("未知数据集筛选")
        elif kind != "annotations" or fmt not in ("json", "jsonl", "csv"):
            raise ValueError("未知导出格式")
        mime = {"json": "application/json", "jsonl": "application/x-ndjson", "csv": "text/csv"}

        def stream():
            with closing(db.connect(workspace)) as conn, db.transaction(conn, write=False):
                if kind == "dataset":
                    yield from exporter.dataset(conn, dataset)
                else:
                    yield from exporter.annotations(conn, params, fmt)

        chunks = stream()
        first = next(chunks, b"")  # report a stale source before committing HTTP headers

        def response():
            yield first
            yield from chunks

        output = Response(response(), mimetype=mime[fmt],
                          headers={"Content-Disposition": f'attachment; filename="{kind}.{fmt}"'})
        output.call_on_close(chunks.close)
        return output

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="JSONL 数据抽卡质检台")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--data-dir")
    parser.add_argument("--workspace-dir", default="./workspace")
    args = parser.parse_args()
    create_app(args.workspace_dir, args.data_dir).run(host=args.host, port=args.port, threaded=True)
