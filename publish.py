"""Publishes approved reels from schedule.json through the official Instagram API.

Commands:
  check    - verify token/account (read-only)
  validate - verify schedule.json and local media (no network)
  claim    - pick ONE due post, write state "claimed" (workflow pushes it BEFORE publishing)
  publish  - publish the claimed post, write the result

At-most-once: a post left in "claimed"/"failed" is never retried automatically.
The token comes only from env IG_TOKEN and is never printed.
"""
import datetime as dt, hashlib, json, os, sys, time
import urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEDULE = os.path.join(HERE, "schedule.json")
STATE = os.path.join(HERE, "state.json")
API = os.environ.get("IG_API", "https://graph.facebook.com/v27.0")
EXPECTED_USER = "abood.pixel"
MAX_LATE = dt.timedelta(hours=6)
POLL = float(os.environ.get("IG_POLL_SECONDS", "60"))


def load(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def now():
    v = os.environ.get("IG_NOW")  # tests only
    return dt.datetime.fromisoformat(v) if v else dt.datetime.now(dt.timezone.utc)


def call(method, path, **params):
    token = os.environ.get("IG_TOKEN")
    if not token:
        sys.exit("IG_TOKEN secret is missing")
    data = urllib.parse.urlencode(params)
    url = f"{API}/{path}"
    body = None
    if method == "GET":
        url += "?" + data
    else:
        body = data.encode()
    req = urllib.request.Request(url, data=body, method=method, headers={"Authorization": "Bearer " + token})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e).get("error", {})
        except Exception:
            err = {}
        raise RuntimeError(f"API {e.code} on {path.split('/')[-1]}: code={err.get('code')} {err.get('message', '')}".replace(token, "***"))


def account():
    """Unified Login: the token belongs to a system user; find our account among the assigned ones."""
    rows = call("GET", "me/assigned_instagram_accounts", fields="id,username").get("data", [])
    mine = [r for r in rows if r.get("username") == EXPECTED_USER]
    if len(mine) != 1:
        raise RuntimeError(f"{EXPECTED_USER} is not among the {len(rows)} account(s) this token can reach")
    return mine[0]


def parse_time(p):
    t = dt.datetime.fromisoformat(p["publish_at"])
    if t.tzinfo is None:
        raise ValueError(f"{p['id']}: publish_at needs a timezone, e.g. +03:00")
    return t


def validate(cfg):
    ids = set()
    for p in cfg["posts"]:
        if p["id"] in ids:
            raise ValueError("duplicate id " + p["id"])
        ids.add(p["id"])
        parse_time(p)
        if len(p["caption"]) > 2200 or p["caption"].count("#") > 30:
            raise ValueError(p["id"] + ": caption too long or too many hashtags")
        for key in ("video", "cover"):
            path = os.path.join(HERE, "docs", p[key])
            with open(path, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() != p[key + "_sha256"]:
                    raise ValueError(f"{p['id']}: {key} is not the approved file")


def due(cfg, state):
    if cfg.get("paused") is True:
        return None
    for p in sorted(cfg["posts"], key=parse_time):
        late = now() - parse_time(p)
        if p.get("approved") is True and p["id"] not in state and dt.timedelta(0) <= late <= MAX_LATE:
            return p
    return None


def check_remote(url, sha):
    """Wait until hosting serves exactly the approved bytes (a fresh push takes a minute or so)."""
    last = "not available"
    for n in range(int(os.environ.get("IG_HOST_TRIES", "20"))):
        if n:
            time.sleep(float(os.environ.get("IG_HOST_WAIT", "20")))
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                if hashlib.sha256(r.read()).hexdigest() == sha:
                    return
            last = "differs from the approved one"
        except (urllib.error.URLError, TimeoutError) as e:
            last = str(e)
    raise RuntimeError(f"hosted file {last}: {url}")


def do_publish(cfg, state):
    claimed = [p for p in cfg["posts"] if state.get(p["id"], {}).get("status") == "claimed"
               and state[p["id"]].get("run") == os.environ.get("GITHUB_RUN_ID", "local")]
    if not claimed:
        return print("nothing claimed by this run")
    p = claimed[0]
    rec = state[p["id"]]
    try:
        base = cfg["base_url"].rstrip("/")
        video, cover = f"{base}/{p['video']}", f"{base}/{p['cover']}"
        check_remote(video, p["video_sha256"])
        check_remote(cover, p["cover_sha256"])
        uid = account()["id"]
        c = call("POST", f"{uid}/media", media_type="REELS", video_url=video, cover_url=cover,
                 caption=p["caption"], share_to_feed="true", is_ai_generated="true")
        rec["container"] = c["id"]
        for _ in range(10):
            s = call("GET", c["id"], fields="status_code,status").get("status_code")
            if s == "FINISHED":
                break
            if s in ("ERROR", "EXPIRED"):
                raise RuntimeError("container " + s)
            time.sleep(POLL)
        else:
            raise RuntimeError("container not ready in time")
        rec["status"] = "publish_sent"  # from here the outcome may be unknown
        m = call("POST", f"{uid}/media_publish", creation_id=c["id"])
        rec.update(status="published", media_id=m["id"], at=now().isoformat())
        print("published", p["id"], m["id"])
    except Exception as e:
        rec["status"] = "unknown_check_account" if rec["status"] == "publish_sent" else "failed"
        rec["error"] = str(e)
        save_state(state)
        sys.exit(f"{p['id']}: {rec['status']}: {e}")
    save_state(state)


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "validate"
    cfg, state = load(SCHEDULE, None), load(STATE, {})
    if cmd == "check":
        me = account()
        print("token OK for", me["username"])
        print(call("GET", f"{me['id']}/content_publishing_limit", fields="quota_usage,config"))
        return
    validate(cfg)
    if cmd == "validate":
        print("schedule OK,", len(cfg["posts"]), "post(s)")
    elif cmd == "claim":
        p = due(cfg, state)
        if p:
            state[p["id"]] = {"status": "claimed", "run": os.environ.get("GITHUB_RUN_ID", "local"), "claimed_at": now().isoformat()}
            save_state(state)
            print("claimed", p["id"])
        else:
            print("nothing due")
    elif cmd == "publish":
        do_publish(cfg, state)
    else:
        sys.exit("unknown command")


if __name__ == "__main__":
    main()
