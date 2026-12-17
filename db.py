"""MongoDB helper. Everything also works without MongoDB (falls back to memory)."""
import os
import logging
from datetime import datetime, timezone

log = logging.getLogger("db")

_db = None
_mem = {
    "pending": {},
    "users": {},
    "downloads": [],
    "banned": set(),
    "cache": {},
    "feedback": [],
    "total_downloads": 0,
}


def _now():
    return datetime.now(timezone.utc)


def _today():
    return _now().replace(hour=0, minute=0, second=0, microsecond=0)


def backend():
    return "MongoDB" if _db is not None else "memory"


def init():
    """Connect to MongoDB Atlas using the MONGO_URI env var."""
    global _db
    uri = os.getenv("MONGO_URI")
    if not uri:
        log.warning("MONGO_URI not set -> using in-memory storage")
        return
    try:
        from pymongo import MongoClient  # imported here so the bot still runs without it

        client = MongoClient(uri, serverSelectionTimeoutMS=8000)
        client.admin.command("ping")
        _db = client[os.getenv("MONGO_DB", "tgbot")]
        _db.pending.create_index("created", expireAfterSeconds=3600)          # 1 hour
        _db.cache.create_index("created", expireAfterSeconds=30 * 86400)      # 30 days
        _db.downloads.create_index("time", expireAfterSeconds=90 * 86400)     # 90 days
        _db.downloads.create_index("user_id")
        log.info("MongoDB connected")
    except Exception as e:
        log.error("MongoDB connection failed (%s) -> using in-memory storage", e)
        _db = None


# ------------------------------------------------------------------ pending
def set_pending(user_id, data):
    """Remember link + qualities of a user between button clicks."""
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


# ------------------------------------------------------------------ users
def save_user(user):
    u = _mem["users"].setdefault(user.id, {"first_seen": _now(), "downloads": 0})
    u["name"] = user.full_name
    u["blocked"] = False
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
                    "blocked": False,
                },
                "$setOnInsert": {"first_seen": _now(), "downloads": 0, "auto": "off"},
            },
            upsert=True,
        )
    except Exception as e:
        log.error("save_user failed: %s", e)


def get_settings(user_id):
    if _db is not None:
        try:
            doc = _db.users.find_one({"_id": user_id}, {"auto": 1}) or {}
            return {"auto": doc.get("auto", "off")}
        except Exception as e:
            log.error("get_settings failed: %s", e)
    return {"auto": _mem["users"].get(user_id, {}).get("auto", "off")}


def set_setting(user_id, key, value):
    _mem["users"].setdefault(user_id, {"first_seen": _now(), "downloads": 0})[key] = value
    if _db is None:
        return
    try:
        _db.users.update_one({"_id": user_id}, {"$set": {key: value}}, upsert=True)
    except Exception as e:
        log.error("set_setting failed: %s", e)


def all_user_ids():
    """Users to broadcast to (skips users who blocked the bot)."""
    if _db is not None:
        try:
            return [d["_id"] for d in _db.users.find({"blocked": {"$ne": True}}, {"_id": 1})]
        except Exception as e:
            log.error("all_user_ids failed: %s", e)
    return [uid for uid, u in _mem["users"].items() if not u.get("blocked")]


def mark_blocked(user_id):
    if user_id in _mem["users"]:
        _mem["users"][user_id]["blocked"] = True
    if _db is None:
        return
    try:
        _db.users.update_one({"_id": user_id}, {"$set": {"blocked": True}})
    except Exception as e:
        log.error("mark_blocked failed: %s", e)


def delete_user(user_id):
    """Delete everything stored about a user (/deletedata)."""
    _mem["users"].pop(user_id, None)
    _mem["pending"].pop(user_id, None)
    _mem["downloads"] = [d for d in _mem["downloads"] if d["user_id"] != user_id]
    if _db is None:
        return
    try:
        _db.users.delete_one({"_id": user_id})
        _db.pending.delete_one({"_id": user_id})
        _db.downloads.delete_many({"user_id": user_id})
        _db.feedback.delete_many({"user_id": user_id})
    except Exception as e:
        log.error("delete_user failed: %s", e)


# ------------------------------------------------------------------ bans
def ban(user_id):
    _mem["banned"].add(user_id)
    if _db is None:
        return
    try:
        _db.banned.replace_one({"_id": user_id}, {"_id": user_id, "time": _now()}, upsert=True)
    except Exception as e:
        log.error("ban failed: %s", e)


def unban(user_id):
    _mem["banned"].discard(user_id)
    if _db is None:
        return
    try:
        _db.banned.delete_one({"_id": user_id})
    except Exception as e:
        log.error("unban failed: %s", e)


def banned_ids():
    if _db is not None:
        try:
            return {d["_id"] for d in _db.banned.find({}, {"_id": 1})}
        except Exception as e:
            log.error("banned_ids failed: %s", e)
    return set(_mem["banned"])


# ------------------------------------------------------------------ downloads
def log_download(user_id, url, kind, quality, title, size):
    _mem["total_downloads"] += 1
    _mem["downloads"].append(
        {"user_id": user_id, "url": url, "kind": kind, "quality": quality,
         "title": title, "size": size, "time": _now()}
    )
    _mem["downloads"] = _mem["downloads"][-2000:]
    if user_id in _mem["users"]:
        _mem["users"][user_id]["downloads"] = _mem["users"][user_id].get("downloads", 0) + 1
    if _db is None:
        return
    try:
        _db.downloads.insert_one(
            {"user_id": user_id, "url": url, "kind": kind, "quality": quality,
             "title": title, "size": size, "time": _now()}
        )
        _db.users.update_one({"_id": user_id}, {"$inc": {"downloads": 1}})
        _db.meta.update_one({"_id": "counters"}, {"$inc": {"downloads": 1}}, upsert=True)
    except Exception as e:
        log.error("log_download failed: %s", e)


def history(user_id, limit=10):
    if _db is not None:
        try:
            return list(_db.downloads.find({"user_id": user_id}).sort("time", -1).limit(limit))
        except Exception as e:
            log.error("history failed: %s", e)
    rows = [d for d in _mem["downloads"] if d["user_id"] == user_id]
    return list(reversed(rows))[:limit]


def count_today(user_id):
    if _db is not None:
        try:
            return _db.downloads.count_documents({"user_id": user_id, "time": {"$gte": _today()}})
        except Exception as e:
            log.error("count_today failed: %s", e)
    return sum(1 for d in _mem["downloads"] if d["user_id"] == user_id and d["time"] >= _today())


def user_stats(user_id):
    first_seen, total = None, 0
    if _db is not None:
        try:
            doc = _db.users.find_one({"_id": user_id}) or {}
            first_seen, total = doc.get("first_seen"), doc.get("downloads", 0)
        except Exception as e:
            log.error("user_stats failed: %s", e)
    else:
        u = _mem["users"].get(user_id, {})
        first_seen, total = u.get("first_seen"), u.get("downloads", 0)
    return {"first_seen": first_seen, "downloads": total, "today": count_today(user_id)}


def stats():
    if _db is not None:
        try:
            counters = _db.meta.find_one({"_id": "counters"}) or {}
            return {
                "users": _db.users.count_documents({}),
                "downloads": counters.get("downloads", 0),
                "today": _db.downloads.count_documents({"time": {"$gte": _today()}}),
                "banned": _db.banned.count_documents({}),
                "backend": "MongoDB",
            }
        except Exception as e:
            log.error("stats failed: %s", e)
    return {
        "users": len(_mem["users"]),
        "downloads": _mem["total_downloads"],
        "today": sum(1 for d in _mem["downloads"] if d["time"] >= _today()),
        "banned": len(_mem["banned"]),
        "backend": "memory",
    }


# ------------------------------------------------------------------ cache
def cache_get(key):
    if _db is not None:
        try:
            return _db.cache.find_one({"_id": key})
        except Exception as e:
            log.error("cache_get failed: %s", e)
    return _mem["cache"].get(key)


def cache_put(key, file_id, ftype, title):
    doc = {"file_id": file_id, "type": ftype, "title": title}
    _mem["cache"][key] = doc
    if len(_mem["cache"]) > 500:
        _mem["cache"].pop(next(iter(_mem["cache"])))
    if _db is None:
        return
    try:
        _db.cache.replace_one({"_id": key}, dict(doc, _id=key, created=_now()), upsert=True)
    except Exception as e:
        log.error("cache_put failed: %s", e)


# ------------------------------------------------------------------ feedback
def add_feedback(user_id, name, text):
    _mem["feedback"].append({"user_id": user_id, "text": text})
    if _db is None:
        return
    try:
        _db.feedback.insert_one({"user_id": user_id, "name": name, "text": text, "time": _now()})
    except Exception as e:
        log.error("add_feedback failed: %s", e)
