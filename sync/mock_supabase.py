"""mock_supabase.py — سيرفر PostgREST وهمي لاختبار سحب Camp محليًا.

بيسجّل كل صف بيتكتب (heroes / hok_feed / sync_runs) في /tmp/mock_db/*.json
عشان نتأكد إن الاسكريبت بيبني الصفوف صح قبل ما نكتب في السوبابيز الحقيقي.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse

OUT = "/tmp/mock_db"
os.makedirs(OUT, exist_ok=True)


def load(name):
    path = os.path.join(OUT, name + ".json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return []


def save(name, rows):
    with open(os.path.join(OUT, name + ".json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False)


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body):
        payload = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlparse(self.path).path
        table = path.rsplit("/", 1)[-1]
        rows = load(table)
        self._send(200, rows)

    def do_POST(self):
        path = urlparse(self.path).path
        table = path.rsplit("/", 1)[-1]
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"[]")
        rows = body if isinstance(body, list) else [body]
        existing = load(table)
        by_id = {str(r.get("id")): r for r in existing}
        for row in rows:
            by_id[str(row.get("id"))] = row
        save(table, list(by_id.values()))
        print(f"[mock] upsert {table}: {len(rows)} rows (total {len(by_id)})", flush=True)
        self._send(201, [])

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", 8799), Handler).serve_forever()
