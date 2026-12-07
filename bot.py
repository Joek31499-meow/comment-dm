#!/usr/bin/env python3
"""Comment DM: answers keyword comments on Instagram posts with a private DM.

Each run:
  1. reads the most recent posts and their new comments,
  2. for a comment containing a keyword from rules.json, sends that keyword's DM
     (Meta allows one private reply per comment) and posts a short public reply,
  3. records the comment ID in state.json so nobody is messaged twice.

Only comments made after the tool was first switched on are answered.
Logs contain counts and comment IDs only: no usernames, no comment text.

Environment: IG_TOKEN (required), IG_ID (optional), DRY_RUN=1 to send nothing.
"""
import datetime as dt
import json
import os
import random
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
API = os.environ.get("IG_API", "https://graph.facebook.com")
IG_ID = os.environ.get("IG_ID") or "17841400098135323"
TOKEN = os.environ.get("IG_TOKEN", "")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
MAX_ATTEMPTS = 3


def api(method, path, params=None, body=None):
    """Returns (ok, data). Never raises on an HTTP or network error."""
    url = f"{API}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return True, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read()).get("error", {})
            return False, {"code": err.get("code"), "message": err.get("message", "")[:200]}
        except Exception:
            return False, {"code": e.code, "message": "HTTP error"}
    except Exception as e:  # network trouble: try again next run
        return False, {"code": "network", "message": str(e)[:200]}


def load_json(name, default):
    path = os.path.join(HERE, name)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(name, data):
    with open(os.path.join(HERE, name), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
        f.write("\n")


def parse_time(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")


def match_rule(text, rules, post_url):
    """First rule whose keyword appears as a whole word. A rule limited to
    certain posts (its "posts" list) only applies on those posts."""
    for rule in rules:
        posts = rule.get("posts")
        if posts and not any(p.rstrip("/") in (post_url or "") for p in posts):
            continue
        for kw in rule["keywords"]:
            if re.search(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", text, re.IGNORECASE):
                return rule
    return None


def new_comments(media_id, since):
    """Comments on one post made after `since`, following pages while needed."""
    out, params = [], {"fields": "id,text,username,timestamp", "limit": 50}
    for _ in range(6):
        ok, res = api("GET", f"{media_id}/comments", params)
        if not ok:
            print(f"  could not read comments on a post: {res}")
            break
        rows = res.get("data", [])
        out += [c for c in rows if parse_time(c["timestamp"]) > since]
        after = res.get("paging", {}).get("cursors", {}).get("after")
        if not rows or not after or "next" not in res.get("paging", {}):
            break
        params["after"] = after
    return out


def main():
    if not TOKEN:
        sys.exit("IG_TOKEN is not set.")
    config = load_json("rules.json", None)
    if config is None:
        sys.exit("rules.json is missing.")
    state = load_json("state.json", {})
    now = dt.datetime.now(dt.timezone.utc)
    if "since" not in state:  # first run: start the clock, answer nothing older
        state.update({"since": now.strftime("%Y-%m-%dT%H:%M:%S%z"), "handled": {}})
        save_json("state.json", state)
        print("First run: switched on. Comments from now on will be answered.")
        return
    # Meta only allows a private reply within 7 days of the comment, so never look further back.
    since = max(parse_time(state["since"]), now - dt.timedelta(days=7))
    handled = state.setdefault("handled", {})
    cutoff = (now - dt.timedelta(days=10)).strftime("%Y-%m-%d")
    for cid in [k for k, v in handled.items() if v.get("day", "9999") < cutoff]:
        del handled[cid]  # keep the record small

    ok, me = api("GET", IG_ID, {"fields": "username"})
    if not ok:
        sys.exit(f"Token check failed: {me}")
    own = me.get("username", "")
    ok, media = api("GET", f"{IG_ID}/media",
                    {"fields": "id,permalink,timestamp", "limit": config.get("posts_to_watch", 15)})
    if not ok:
        sys.exit(f"Could not list posts: {media}")

    sent = failed = seen = 0
    budget = config.get("max_dms_per_run", 25)
    for m in media.get("data", []):
        for c in new_comments(m["id"], since):
            entry = handled.get(c["id"], {})
            day = c["timestamp"][:10]
            if entry.get("status") in ("sent", "skipped") or entry.get("attempts", 0) >= MAX_ATTEMPTS:
                continue
            seen += 1
            if c.get("username") == own:
                handled[c["id"]] = {"status": "skipped", "day": day}
                continue
            rule = match_rule(c.get("text", ""), config["rules"], m.get("permalink"))
            if not rule:
                handled[c["id"]] = {"status": "skipped", "day": day}
                continue
            if sent >= budget:
                continue  # left for the next run
            if DRY_RUN:
                print(f"  DRY RUN: would DM for comment {c['id']} (rule {rule['keywords'][0]})")
                continue
            ok, res = api("POST", f"{IG_ID}/messages",
                          body={"recipient": {"comment_id": c["id"]}, "message": {"text": rule["dm"]}})
            if ok:
                sent += 1
                handled[c["id"]] = {"status": "sent", "day": day, "rule": rule["keywords"][0],
                                    "at": now.strftime("%Y-%m-%dT%H:%M")}
                replies = rule.get("public_replies") or config.get("public_replies") or []
                if replies:
                    rok, rres = api("POST", f"{c['id']}/replies", {"message": random.choice(replies)})
                    if not rok:
                        print(f"  DM sent for {c['id']} but public reply failed: {rres}")
            else:
                failed += 1
                handled[c["id"]] = {"status": "failed", "day": day, "attempts": entry.get("attempts", 0) + 1,
                                    "error": res}
                print(f"  DM failed for comment {c['id']}: {res}")
            save_json("state.json", state)  # after every send, so a crash can't cause repeats

    save_json("state.json", state)
    print(f"Run finished: {seen} new comments checked, {sent} DMs sent, {failed} failed.")


if __name__ == "__main__":
    main()
