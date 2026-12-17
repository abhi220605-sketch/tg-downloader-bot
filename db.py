"""MongoDB helper. Works without MongoDB too (falls back to memory)."""
import os
import logging
from datetime import datetime, timezone

log = logging.getLogger("db")

_db = None
_mem = {"pending": {}, "users": {}, "downloads": 0}


def _now():
    return datetime.now(timezone.utc)


def init():
    """Connect to MongoDB Atlas using MONGO_URI env var."""
    global _db
    uri = os.getenv("MONGO_URI")
    if not uri:
        log.warning("MONGO_URI not set -> using in-memory storage")
        return
    try:
        from pymongo import MongoClient  # imported here so bot still runs without it

        client = MongoClient(uri, serverSelectionTimeoutMS=8000)
        client.admin.command("ping")
        _db = client[os.getenv("MONGO_DB", "tgbot")]
        # pending links auto-delete after 1 hour
        _db.pending.create_index("created", expireAfterSeconds=3600)
        log.info("MongoDB connected")
    except Exception as e:
        log.error("MongoDB connection failed (%s) -> using in-memory storage", e)
        _db = None


def set_pending(user_id, data):
    """Remember the link + available qualities of a user between button clicks."""
    _mem["pending"][user_id] = data
    if _db is None:
        return
    try:
        doc = dict(data)
        doc["_id"] = user_id
        doc["created"] = _now()
        _db.pending.replace_one({"_id": user_id}, doc, upsert=True)
    except Exception as e:
        log.error("set_pending failed: %s", e)


def get_pending(user_id):
    if _db is not None:
        try:
            doc = _db.pending.find_one({"_id": user_id})
            if doc:
                return doc
        except Exception as e:
            log.error("get_pending failed: %s", e)
    return _mem["pending"].get(user_id)


def save_user(user):
    _mem["users"][user.id] = True
    if _db is None:
        return
    try:
        _db.users.update_one(
            {"_id": user.id},
            {
                "$set": {
                    "name": user.full_name,
                    "username": user.username,
                    "last_seen": _now(),
                },
                "$setOnInsert": {"first_seen": _now(), "downloads": 0},
            },
            upsert=True,
        )
    except Exception as e:
        log.error("save_user failed: %s", e)


def log_download(user_id, url, kind, quality, title, size):
    _mem["downloads"] += 1
    if _db is None:
        return
    try:
        _db.downloads.insert_one(
            {
                "user_id": user_id,
                "url": url,
                "kind": kind,
                "quality": quality,
                "title": title,
                "size": size,
                "time": _now(),
            }
        )
        _db.users.update_one({"_id": user_id}, {"$inc": {"downloads": 1}})
    except Exception as e:
        log.error("log_download failed: %s", e)


def stats():
    if _db is not None:
        try:
            return {
                "users": _db.users.count_documents({}),
                "downloads": _db.downloads.count_documents({}),
                "backend": "MongoDB",
            }
        except Exception as e:
            log.error("stats failed: %s", e)
    return {
        "users": len(_mem["users"]),
        "downloads": _mem["downloads"],
        "backend": "memory",
    }
