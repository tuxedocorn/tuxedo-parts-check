"""Thin Smartsheet REST wrapper: read sheets by column title, write rows, fetch photos."""
import time

import requests

API = "https://api.smartsheet.com/2.0"


def text(v):
    """Cell value as clean text. Smartsheet returns numeric-looking text as floats
    (41372 -> 41372.0), which would break part-number matching."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


class Row:
    def __init__(self, row_id, cells):
        self.id = row_id
        self.cells = cells  # title -> value

    def __getitem__(self, title):
        return self.cells.get(title)

    def t(self, title):
        return text(self.cells.get(title))


class Sheet:
    def __init__(self, data):
        self.id = data["id"]
        self.name = data["name"]
        self.col_ids = {c["title"]: c["id"] for c in data["columns"]}
        names = {c["id"]: c["title"] for c in data["columns"]}
        self.rows = [
            Row(r["id"], {names[c["columnId"]]: c.get("value") for c in r.get("cells", [])
                          if c["columnId"] in names})
            for r in data.get("rows", [])
        ]

    def has(self, title):
        return title in self.col_ids

    def cells(self, values):
        """{title: value} -> Smartsheet cell list, skipping columns the sheet doesn't have."""
        return [{"columnId": self.col_ids[k], "value": v}
                for k, v in values.items() if k in self.col_ids]


class Client:
    def __init__(self, token, dry_run=False):
        self.dry_run = dry_run
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def _req(self, method, path, **kw):
        for attempt in range(5):
            r = self.s.request(method, API + path, timeout=60, **kw)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt * 2)
                continue
            if not r.ok:
                raise RuntimeError(f"Smartsheet {method} {path}: {r.status_code} {r.text[:500]}")
            return r.json()
        r.raise_for_status()

    def sheet(self, sheet_id):
        return Sheet(self._req("GET", f"/sheets/{sheet_id}"))

    def ensure_column(self, sheet, title, col_type):
        """Add a column if it's missing (appended at the end)."""
        if sheet.has(title):
            return
        if self.dry_run:
            print(f"[dry run] would add column '{title}' to {sheet.name}")
            return
        res = self._req("POST", f"/sheets/{sheet.id}/columns",
                        json=[{"title": title, "type": col_type, "index": len(sheet.col_ids)}])
        sheet.col_ids[title] = res["result"][0]["id"]
        print(f"Added column '{title}' to {sheet.name}")

    def update_rows(self, sheet, updates):
        """updates: {row_id: {title: value}}"""
        rows = [{"id": rid, "cells": sheet.cells(v)} for rid, v in updates.items()]
        rows = [r for r in rows if r["cells"]]
        if not rows:
            return
        if self.dry_run:
            for r in rows:
                print(f"[dry run] {sheet.name} row {r['id']}: "
                      f"{ {k: v for k, v in updates[r['id']].items()} }")
            return
        for i in range(0, len(rows), 100):
            self._req("PUT", f"/sheets/{sheet.id}/rows", json=rows[i:i + 100])

    def add_rows(self, sheet, new_rows):
        """new_rows: list of {title: value}"""
        if not new_rows:
            return
        if self.dry_run:
            for v in new_rows:
                print(f"[dry run] add to {sheet.name}: {v}")
            return
        rows = [{"toBottom": True, "cells": sheet.cells(v)} for v in new_rows]
        for i in range(0, len(rows), 100):
            self._req("POST", f"/sheets/{sheet.id}/rows", json=rows[i:i + 100])

    def row_images(self, sheet, row_id, limit=3, max_bytes=4_500_000):
        """Download image attachments on a row -> [(bytes, media_type)]."""
        out = []
        atts = self._req("GET", f"/sheets/{sheet.id}/rows/{row_id}/attachments").get("data", [])
        for a in atts:
            mt = (a.get("mimeType") or "").lower()
            if a.get("attachmentType") != "FILE" or mt not in (
                    "image/jpeg", "image/png", "image/gif", "image/webp"):
                continue
            info = self._req("GET", f"/sheets/{sheet.id}/attachments/{a['id']}")
            r = requests.get(info["url"], timeout=60)  # pre-signed URL, no auth header
            if r.ok and len(r.content) <= max_bytes:
                out.append((r.content, mt))
            if len(out) >= limit:
                break
        return out
