import csv
import io
import json
import math
import tempfile
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from app import create_app
from reviewer import db


def line(value, end="\n"):
    return (json.dumps(value, ensure_ascii=False) + end).encode()


class ReviewerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = self.root / "workspace"
        self.directory = self.root / "data"
        self.directory.mkdir()
        self.file = self.directory / "训练.jsonl"
        self.app = create_app(workspace_dir=self.workspace)
        self.app.testing = True
        self.client = self.app.test_client()

    def request(self, method, path, **kwargs):
        response = self.client.open("/api/" + path, method=method, **kwargs)
        with response:
            self.assertEqual(response.status_code, 200, response.status)
            return response.json if response.is_json else response.data

    def get(self, path, **params):
        return self.request("GET", path, query_string=params)

    def scan(self, recursive=True):
        return self.request("POST", "sources/scan-dir",
                            json=dict(dir_path=str(self.directory), recursive=recursive))["sources"]

    def populate(self, n=25, groups=3):
        self.file.write_bytes(b"".join(line(dict(id=i, corpus=str(i % groups), text="文" * (8*i)))
                                      for i in range(n)))
        self.scan()

    def draw(self, count=1, mode="coverage_deck", **options):
        return self.request("POST", "draw", json=dict(mode=mode, count=count, **options))

    def mark(self, uid, verdict, **attrs):
        return self.request("PUT", "annotations/" + uid, json=dict(verdict=verdict, **attrs))["annotation"]

    def test_static_and_startup(self):
        self.file.write_bytes(line({"hello": "world"}))
        client = create_app(self.workspace, self.directory).test_client()
        for path in ("/", "/static/style.css", "/static/app.js"):
            with client.get(path) as response:
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.data)
        self.assertEqual(self.get("overview")["total"], 1)

    def test_binary_offsets_and_metadata(self):
        messages = [{"role": "user", "content": [{"type": "text", "text": "这是哪儿？"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A"*1000000}}]},
                    {"role": "assistant", "reasoning_content": "分析", "tool_calls": [{"id": "1"}]},
                    {"role": "tool", "content": "长输出" * 10000}]
        raw = [line({"id": 0, "text": "🙂中文"}, "\r\n"), b"\r\n", b"{bad}\n",
               line({"meta": {"sourceId": "甲"}, "model": "m", "messages": messages}, "\r\n"),
               line({"uid": "B", "messages": [{"content": "<think>思考</think>结果"}]}, "")]
        self.file.write_bytes(b"".join(raw))
        result = self.scan()[0]
        self.assertEqual((result["line_count"], result["invalid"]), (3, 1))
        with closing(db.connect(self.workspace)) as conn:
            rows = conn.execute("SELECT * FROM records ORDER BY line_no").fetchall()
            for row, i in zip(rows, [0, 3, 4]):
                self.assertEqual(row["line_no"], i+1)
                self.assertEqual(row["byte_offset"], len(b"".join(raw[:i])))
                self.assertEqual(row["byte_len"], len(raw[i]))
                self.assertEqual(row["est_tokens"], max(1, row["char_len"]//4))
        record = self.get("records/1:4")
        self.assertEqual(record["data"]["messages"], messages)
        self.assertEqual(record["display_id"], "甲")
        self.assertLessEqual(len(record["preview"]), 240)
        self.assertEqual(self.get("records/1:1")["display_id"], "0")
        self.assertEqual(self.get("records/1:5")["has_reasoning"], 1)
        cards = self.draw(5, modality="multimodal", has_tools=True, has_reasoning=True,
                          stratum="m", keyword="甲", source_ids=[1], len_bucket="long")["cards"]
        self.assertEqual([c["record_uid"] for c in cards], ["1:4"])
        self.assertEqual(record["msg_count"], 3)
        self.assertEqual(len(self.draw(5, modality="text", has_tools=False)["cards"]), 2)

    def verify_coverage(self, n, k, mode):
        seen = set()
        batches = []
        for i in range(math.ceil(n/k)):
            result = self.draw(k, mode)
            batch = result["cards"]
            batches.append(batch)
            self.assertEqual(len(batch), min(k, n-i*k))
            for card in batch:
                self.assertNotIn(card["record_uid"], seen)
                seen.add(card["record_uid"])
            self.assertEqual(result["cycle_completed"], len(seen) == n)
            self.assertEqual(result["progress"]["drawn"], len(seen))
        self.assertEqual(seen, {f"1:{i+1}" for i in range(n)})
        self.assertEqual(self.get("overview")["coverage_rate"], 1)
        self.assertEqual(self.draw(k, mode)["cards"], [])
        return batches

    def test_coverage_deck_25_by_4_and_new_cycle(self):
        self.populate()
        batches = self.verify_coverage(25, 4, "coverage_deck")
        self.assertEqual(len(batches), 7)
        ranks = lambda conn: list(map(tuple, conn.execute("SELECT record_uid,deck_rank FROM records ORDER BY id")))
        with closing(db.connect(self.workspace)) as conn:
            old = ranks(conn)
            self.assertEqual(self.request("POST", "deck/reshuffle")["current_cycle"], 2)
            self.assertNotEqual(old, ranks(conn))
        self.assertEqual(self.get("overview")["drawn"], 0)
        self.assertEqual(self.draw()["cards"][0]["draw_count"], 2)

    def test_stratified_round_robin(self):
        self.populate()
        batches = self.verify_coverage(25, 4, "stratified_deck")
        sequence = [card["stratum"] for batch in batches for card in batch]
        self.assertEqual(sequence, [str(i % 3) for i in range(25)])
        self.request("POST", "deck/reshuffle")
        self.assertEqual(len({self.draw(1, "stratified_deck")["cards"][0]["stratum"] for _ in range(3)}), 3)

    def test_stratified_uneven_and_exact_final_batch(self):
        self.file.write_bytes(b"".join(line({"split": s}) for s in "abbbcccccccc"))
        self.scan()
        batches = self.verify_coverage(12, 4, "stratified_deck")
        self.assertEqual(set(Counter(c["stratum"] for c in batches[0])), set("abc"))

    def test_concurrent_draws_do_not_overlap(self):
        self.populate()
        def draw_batch(_):
            with self.app.test_client() as client:
                return client.post("/api/draw", json={"count": 4}).json["cards"]
        with ThreadPoolExecutor(max_workers=5) as workers:
            cards = [c for batch in workers.map(draw_batch, range(7)) for c in batch]
        self.assertEqual(len(cards), 25)
        self.assertEqual(len({c["record_uid"] for c in cards}), 25)

    def test_filtered_preview_and_shared_cycle(self):
        self.populate(25)
        self.mark("1:1", "reject")
        options = {"source_ids": [1], "stratum": "0"}
        def preview():
            return self.request("POST", "deck/preview", json=options)

        self.assertEqual(preview()["remaining"], 8)
        batches = [self.draw(3, mode, **options) for mode in
                   ("coverage_deck", "stratified_deck", "coverage_deck")]
        self.assertEqual([b["cycle_completed"] for b in batches], [False, False, True])
        self.assertEqual({c["data"]["id"] for b in batches for c in b["cards"]}, set(range(3, 25, 3)))
        self.assertEqual(preview()["remaining"], 0)
        self.request("DELETE", "annotations/1:1")
        self.assertEqual(preview()["remaining"], 1)
        self.assertEqual(self.draw(3, **options)["cards"][0]["record_uid"], "1:1")
        self.mark("1:1", "pass")
        self.assertEqual(preview()["drawn"], 8)
        self.request("POST", "deck/reshuffle")
        self.assertEqual(preview()["drawn"], 0)
        self.assertEqual(preview()["remaining"], 8)

    def test_filters_modes_and_disabled_source(self):
        self.populate(6)
        self.mark("1:1", "pass")
        self.assertEqual(self.draw(mode="shortest")["cards"][0]["display_id"], "1")
        self.assertEqual(self.draw(mode="longest")["cards"][0]["display_id"], "5")
        self.assertEqual(len(self.draw(8, "stratified_deck", stratum="0")["cards"]), 1)
        self.assertEqual(len(self.draw(8)["cards"]), 2)
        self.assertEqual(len(self.draw(8, "unannotated_priority")["cards"]), 5)
        self.assertEqual(self.draw(exclude_annotated=False)["cards"][0]["display_id"], "0")
        self.assertEqual(len(self.draw(20, "random")["cards"]), 5)
        self.assertEqual(self.get("overview")["drawn"], 6)
        self.request("PATCH", "sources/1", json={"enabled": False})
        self.assertEqual(self.draw(1, "random")["cards"], [])
        self.assertEqual(self.get("annotations")["total"], 1)

    def test_scan_idempotency_stale_and_removal(self):
        child = self.directory / "sub"
        child.mkdir()
        (child / "sample.jsonl").write_bytes(line([1, 2]))
        self.file.write_bytes(line({"a": 1}) + line({"b": 2}))
        self.assertEqual(len(self.scan(False)), 1)
        self.assertEqual(len(self.scan()), 2)
        self.assertTrue(all(s["skipped"] for s in self.scan()))
        self.mark("1:1", "flag")
        self.mark("1:2", "pass")
        self.file.write_bytes(line({"a": "changed"}) + line({"b": 2}))
        self.assertEqual(self.client.post("/api/draw", json={"exclude_annotated": False, "count": 3}).status_code, 409)
        self.assertEqual(self.get("overview")["drawn"], 0)
        self.assertEqual(self.client.get("/api/export/dataset").status_code, 409)
        self.scan()
        self.assertIsNone(self.get("records/1:1")["annotation"])
        self.assertEqual(self.get("records/1:2")["data"], {"b": 2})
        self.assertEqual(self.get("overview")["pass"], 1)
        self.request("DELETE", "sources/1")
        self.assertTrue(self.file.exists())
        self.assertEqual(self.get("annotations")["total"], 0)
        self.assertEqual(self.get("records/2:1")["data"], [1, 2])

    def test_upload_multi_and_cleanup(self):
        self.request("POST", "sources/upload", data={"files": [
            (io.BytesIO(line({"a": 1}, "")), "../../a.jsonl"), (io.BytesIO(line(7)), "a.jsonl")]})
        sources = self.get("sources")["sources"]
        self.assertEqual(len(sources), 2)
        for source in sources:
            path = Path(source["path"])
            self.assertEqual(path.parent, self.workspace / "uploads")
            self.assertTrue(path.exists())
            self.assertEqual(source["origin"], "upload")
        self.assertEqual(self.get("export/dataset", filter="exclude_reject"), line({"a": 1}) + line(7))
        self.request("DELETE", "sources/1")
        self.assertFalse(Path(sources[0]["path"]).exists())
        self.assertTrue(Path(sources[1]["path"]).exists())

    def test_annotation_crud_stats_pagination_and_restart(self):
        self.populate()
        card = self.draw()["cards"][0]
        uid = card["record_uid"]
        first = self.mark(uid, "reject", tags=["A", "A"])
        self.assertEqual(first["tags"], ["A"])
        self.assertEqual(self.draw()["progress"]["drawn"], 1)
        edited = self.mark(uid, "pass", tags=["事实错误", "A"], note="Hello", annotator="张")
        self.assertEqual(edited["created_at"], first["created_at"])
        self.assertEqual(self.get("records/" + uid)["annotation"], edited)
        second = "1:2" if uid != "1:2" else "1:1"
        self.mark(second, "flag", tags=["AA"])
        self.client = create_app(self.workspace).test_client()
        page = self.get("annotations", page_size=1, page=2)
        self.assertEqual(page["items"][0]["record_uid"], uid)
        self.assertEqual(page["stats"], {"pass": 1, "flag": 1, "reject": 0})
        self.assertEqual(self.get("annotations", tag="A")["total"], 1)
        self.assertEqual(self.get("annotations", q="hello", source_id=1, verdict="pass",
                                  stratum=card["stratum"], tag="事实错误")["total"], 1)
        o = self.get("overview")
        self.assertEqual(o["tags"], {"A": 1, "事实错误": 1, "AA": 1})
        self.assertEqual(o["sources"][0]["pass_rate"], 0.5)
        self.request("DELETE", "annotations/" + uid)
        self.assertEqual(self.get("overview")["annotated"], 1)
        self.assertIsNone(self.get("records/" + uid)["annotation"])

    def test_all_export_formats_and_byte_fidelity(self):
        raw = [b' { "id" : 1, "x": 1.000 }\r\n', line({"text": "🙂中文"}), line(False), line("末行", "")]
        self.file.write_bytes(b"".join(raw))
        self.scan()
        for i, verdict in enumerate(["pass", "reject", "flag"], 1):
            self.mark(f"1:{i}", verdict, tags=[verdict], note='中文,"引号"\n换行')
        for fmt in ("json", "jsonl", "csv"):
            data = self.get("export/annotations", format=fmt, source_id=1, tag="pass", verdict="pass")
            if fmt == "csv":
                data = list(csv.DictReader(io.StringIO(data.decode())))
            if fmt == "jsonl":
                data = [json.loads(row) for row in data.splitlines()]
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["note"], '中文,"引号"\n换行')
        for kind, expected in [("pass_only", raw[0]), ("exclude_reject", raw[0]+raw[2]+raw[3]),
                               ("flag_only", raw[2]), ("reject_only", raw[1])]:
            self.assertEqual(self.get("export/dataset", filter=kind), expected)

    def test_invalid_inputs(self):
        self.populate(1)
        for body in ({"count": 0}, {"mode": "bad"}, {"source_ids": "1"}, {"has_tools": "false"}):
            self.assertEqual(self.client.post("/api/draw", json=body).status_code, 400)
        self.assertEqual(self.client.put("/api/annotations/1:1", json={"verdict": "bad"}).status_code, 400)
        self.assertEqual(self.client.get("/api/records/9:1").status_code, 404)
        self.assertEqual(self.client.get("/api/annotations?page=0").status_code, 400)
        self.assertEqual(self.client.post("/api/sources/upload", data={"file": (io.BytesIO(b"x"), "x.txt")}).status_code, 400)
        self.assertEqual(self.get("overview")["drawn"], 0)


if __name__ == "__main__":
    unittest.main()
