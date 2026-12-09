"""Owner-scoped snapshots on a single service volume."""
import json
import sqlite3
import time
from contextlib import closing
from uuid import uuid4

PAGE_SIZE = 100
TTL = 86400


class Snapshots:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, owner TEXT NOT NULL, expires INTEGER NOT NULL, metadata TEXT NOT NULL, segments TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS snapshots_expiry ON snapshots(expires)")

    def purge(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM snapshots WHERE expires <= ?", (int(time.time()),))

    def save(self, owner, video_id, track):
        segments = [
            dict(number=i, start_seconds=s.start, duration_seconds=s.duration, text=s.text)
            for i, s in enumerate(track, 1)
        ]
        if not segments:
            raise ValueError("captions_unavailable")
        key = uuid4().hex
        metadata = dict(transcript_id=key, video_id=video_id, video_url=f"https://www.youtube.com/watch?v={video_id}",
                        language_code=track.language_code, is_generated=track.is_generated, segment_count=len(segments))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO snapshots VALUES (?, ?, ?, ?, ?)",
                       (key, owner, int(time.time()) + TTL, json.dumps(metadata), json.dumps(segments)))
        return self.page(metadata, segments, 0)

    @staticmethod
    def page(metadata, segments, offset):
        end = offset + PAGE_SIZE
        cursor = f"{metadata['transcript_id']}:{end}" if end < len(segments) else None
        return dict(**metadata, segments=segments[offset:end], next_cursor=cursor)

    def read(self, owner, key, cursor):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT metadata, segments FROM snapshots WHERE id=? AND owner=? AND expires>?",
                             (key, owner, int(time.time()))).fetchone()
        if row is None:
            raise ValueError("snapshot_unavailable")
        metadata, segments = map(json.loads, row)
        offset = 0
        if cursor is not None:
            prefix, sep, index = cursor.partition(":")
            if prefix != key or not sep or not index.isascii() or not index.isdecimal() or len(index)>10:
                raise ValueError("invalid_cursor")
            offset = int(index)
            if offset >= len(segments) or offset % PAGE_SIZE:
                raise ValueError("invalid_cursor")
        return self.page(metadata, segments, offset)
