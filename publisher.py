#!/usr/bin/env python3
"""Small Instagram scheduler: official API, standard library only.

Commands (run inside the page's repo):
  init DIR            copy the repo template and this script into DIR
  list                show every post and its state
  validate            check every unpublished post
  approve ID [ID..]   record the owner's yes for exactly this content
  unapprove ID [..]   take approval back
  check               confirm the token belongs to the configured account
  wait --hours H [--git-sync]   hold until the next approved post is due
  publish-due [--dry-run] [--git-sync]
  insights            save per-post numbers to insights.json

The token is read only from the IG_ACCESS_TOKEN environment variable.
Instagram's AI label is always sent; there is deliberately no switch for it.
"""
import argparse, hashlib, json, os, re, shutil, struct, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

API = "https://graph.facebook.com/v26.0"   # Unified login, the setup new Meta apps get
AD_LABEL = "Ad | Affiliate links"
AI_TEXT = "AI-generated creator"
HASHED = ("id", "type", "caption", "media", "cover", "publish_at", "affiliate", "trial")
DONE = ("published", "missed", "needs_review")
POLL_SECONDS, POLL_TRIES = 15, 40
WAIT_STEP = 300
ROOT = Path(".")


class PublishError(Exception):
    """The API refused, or the request never took effect."""


class Uncertain(Exception):
    """No clear answer from the API, so the request may have worked."""


def load(name, default):
    p = ROOT / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(name, data):
    tmp = ROOT / (name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(ROOT / name)


def now():
    return datetime.now(timezone.utc)


def when(post):
    t = datetime.fromisoformat(post["publish_at"])
    if t.tzinfo is None:
        raise ValueError("publish_at needs a UTC offset, e.g. 2026-12-21T19:00:00+05:30")
    return t


def files_of(post):
    return list(post.get("media", [])) + ([post["cover"]] if post.get("cover") else [])


def local(path):
    base = (ROOT / "media").resolve()
    p = (ROOT / path).resolve()
    if base not in p.parents:
        raise ValueError(f"{path}: files must be inside media/")
    return p


def fingerprint(post, config):
    h = hashlib.sha256()
    h.update(json.dumps([config["username"], {k: post.get(k) for k in HASHED}],
                        sort_keys=True, ensure_ascii=False).encode())
    for f in files_of(post):
        h.update(hashlib.sha256(local(f).read_bytes()).digest())
    return h.hexdigest()


def jpeg_size(path):
    b = path.read_bytes()
    if b[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(b):
        if b[i] != 0xFF:
            return None
        m = b[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            hgt, wid = struct.unpack(">HH", b[i + 5:i + 9])
            return wid, hgt
        i += 2 + struct.unpack(">H", b[i + 2:i + 4])[0]
    return None


def duration(path):
    if not shutil.which("ffprobe"):
        return None
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "csv=p=0", str(path)], capture_output=True, text=True)
    try:
        return float(r.stdout)
    except ValueError:
        return 0.0


def problems(post):
    out = []
    if not re.fullmatch(r"[A-Za-z0-9_-]+", str(post.get("id", ""))):
        out.append("id must use only letters, digits, - and _")
    kind, media = post.get("type"), post.get("media") or []
    if kind not in ("reel", "image", "carousel"):
        out.append("type must be reel, image or carousel")
    if kind in ("reel", "image") and len(media) != 1:
        out.append(f"{kind} needs exactly one media file")
    if kind == "carousel" and not 2 <= len(media) <= 10:
        out.append("carousel needs 2 to 10 images")
    if post.get("trial") and kind != "reel":
        out.append("only reels can be trial reels")
    try:
        when(post)
    except (KeyError, ValueError, TypeError) as e:
        out.append(f"publish_at: {e}")
    cap = post.get("caption") or ""
    if not isinstance(post.get("affiliate"), bool):
        out.append("affiliate must be true or false")
    if post.get("affiliate") and not cap.startswith(AD_LABEL):
        out.append(f'caption must start with "{AD_LABEL}"')
    if AI_TEXT.lower() not in cap.lower():
        out.append(f'caption must include "{AI_TEXT}"')
    if len(cap) > 2200:
        out.append("caption is over 2,200 characters")
    if len(re.findall(r"#\w+", cap)) > 5:
        out.append("use at most 5 hashtags")
    for f in files_of(post):
        try:
            p = local(f)
        except ValueError as e:
            out.append(str(e))
            continue
        if not p.is_file():
            out.append(f"{f}: file not found")
            continue
        mb = p.stat().st_size / 1e6
        if kind == "reel" and f != post.get("cover"):
            if p.suffix.lower() not in (".mp4", ".mov"):
                out.append(f"{f}: reel must be MP4 or MOV")
            if mb > 95:
                out.append(f"{f}: {mb:.0f} MB; keep it under 95 MB for GitHub")
            d = duration(p)
            if d is not None and not 3 <= d <= 900:
                out.append(f"{f}: length {d:.1f}s; needs 3 seconds to 15 minutes")
        else:
            size = jpeg_size(p)
            if not size:
                out.append(f"{f}: must be a real JPEG")
            elif f != post.get("cover") and not 0.795 <= size[0] / size[1] <= 1.92:
                out.append(f"{f}: {size[0]}x{size[1]}; shape must be 4:5 to 1.91:1")
            if mb > 8:
                out.append(f"{f}: image is over 8 MB")
    return out


def queue():
    posts = load("queue.json", {"posts": []})["posts"]
    ids = [p.get("id") for p in posts]
    dup = {i for i in ids if ids.count(i) > 1}
    if dup:
        sys.exit(f"Duplicate post ids: {', '.join(map(str, dup))}")
    return posts


def status_of(post, config, approvals, state):
    s = state.get(post["id"], {}).get("status")
    if s:
        return s
    a = approvals.get(post["id"])
    if not a:
        return "not approved"
    try:
        same = a["fingerprint"] == fingerprint(post, config)
    except (OSError, ValueError):
        same = False
    return "approved" if same else "changed since approval"


# ---------- Instagram API ----------

def api(method, path, **params):
    token = os.environ.get("IG_ACCESS_TOKEN", "").strip()
    if not token:
        raise PublishError("IG_ACCESS_TOKEN is not set")
    data = urllib.parse.urlencode(params)
    url = f"{API}/{path}"
    if method == "GET" and data:
        url += "?" + data
    req = urllib.request.Request(url, method=method,
                                 data=data.encode() if method == "POST" else None,
                                 headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            err = json.load(e).get("error", {})
            msg = f"{err.get('message', 'unknown error')} (code {err.get('code')})"
        except (ValueError, AttributeError):
            msg = "unreadable error"
        msg = f"HTTP {e.code}: {msg}".replace(token, "[token]")
        raise (Uncertain if e.code >= 500 else PublishError)(msg) from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Uncertain(f"no clear reply: {type(e).__name__}") from None


def account(config):
    # The token belongs to a system user, so look the page up among its accounts.
    rows = api("GET", "me/assigned_instagram_accounts", fields="id,username", limit=100).get("data", [])
    for r in rows:
        if r.get("username", "").lower() == config["username"].lower():
            return r["id"]
    found = ", ".join("@" + r.get("username", "?") for r in rows) or "no Instagram account"
    raise PublishError(f"token gives access to {found}, not @{config['username']}; nothing posted")


def media_url(config, path):
    return config["media_base_url"].rstrip("/") + "/" + urllib.parse.quote(path)


def online(config, post):
    """True once every file is public and the same size as the approved one."""
    for f in files_of(post):
        req = urllib.request.Request(media_url(config, f), method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if int(r.headers.get("Content-Length") or -1) != local(f).stat().st_size:
                    return False
        except (urllib.error.URLError, OSError, ValueError):
            return False
    return True


def wait_ready(cid):
    for _ in range(POLL_TRIES):
        code = api("GET", cid, fields="status_code").get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise PublishError(f"Instagram could not process the media ({code})")
        time.sleep(POLL_SECONDS)
    raise PublishError("Instagram took too long to process the media")


def make_container(uid, config, post):
    urls = [media_url(config, f) for f in post["media"]]
    common = {"caption": post["caption"], "is_ai_generated": "true"}
    if post["type"] == "reel":
        p = {"media_type": "REELS", "video_url": urls[0], **common}
        if post.get("cover"):
            p["cover_url"] = media_url(config, post["cover"])
        if post.get("trial"):
            p["trial_params"] = json.dumps({"graduation_strategy": "MANUAL"})
        else:
            p["share_to_feed"] = "true"
    elif post["type"] == "image":
        p = {"image_url": urls[0], **common}
    else:
        kids = [api("POST", f"{uid}/media", image_url=u, is_carousel_item="true")["id"] for u in urls]
        for k in kids:
            wait_ready(k)
        p = {"media_type": "CAROUSEL", "children": ",".join(kids), **common}
    cid = api("POST", f"{uid}/media", **p)["id"]
    wait_ready(cid)
    return cid


def git_sync(message):
    def git(*a, check=True):
        return subprocess.run(["git", "-C", str(ROOT), *a], check=check, capture_output=True, text=True)
    git("add", "state.json")
    if git("diff", "--cached", "--quiet", check=False).returncode == 0:
        return
    git("commit", "-m", message)
    for _ in range(3):
        if git("push", check=False).returncode == 0:
            return
        git("pull", "--rebase")
    raise RuntimeError("could not save state to GitHub")


def publish_due(dry_run=False, sync=False):
    config, approvals, state = load("config.json", {}), load("approvals.json", {}), load("state.json", {})
    posts, t, failed = queue(), now(), False

    def record(pid, **values):
        state[pid] = {**state.get(pid, {}), **values, "updated": now().isoformat(timespec="seconds")}
        save("state.json", state)
        if sync:
            git_sync(f"{pid}: {values.get('status')}")

    # A post left in "publishing" means an earlier run stopped midway. Ask Instagram
    # what happened. Never publish it a second time from here.
    stuck = [p for p in posts if state.get(p["id"], {}).get("status") == "publishing"]
    due = []
    for p in posts:
        if status_of(p, config, approvals, state) != "approved":
            continue
        bad = problems(p)
        if bad:
            print(f"{p['id']}: skipped, {'; '.join(bad)}")
            failed = True
        elif when(p) <= t:
            due.append(p)
    due.sort(key=when)
    if dry_run:
        for p in due:
            print(f"{p['id']}: would publish ({p['type']}) to @{config['username']}")
        if not due:
            print("Nothing due.")
        return 0
    late = timedelta(hours=config.get("max_hours_late", 6))
    for p in [p for p in due if t - when(p) > late]:
        record(p["id"], status="missed", note="Too late to post automatically. Give it a new time and approval.")
        print(f"{p['id']}: missed its slot, not posted")
        due.remove(p)
        failed = True
    if not stuck and not due:
        print("Nothing due.")
        return int(failed)

    uid = account(config)
    for p in stuck:
        try:
            code = api("GET", state[p["id"]]["container"], fields="status_code").get("status_code")
        except Uncertain as e:
            print(f"{p['id']}: still checking, {e}")
            failed = True
            continue
        except PublishError as e:
            code = str(e)
        if code == "PUBLISHED":
            record(p["id"], status="published", note="Confirmed after an interrupted run")
            print(f"{p['id']}: confirmed published")
        else:
            record(p["id"], status="needs_review", note=f"Interrupted; Instagram says {code}. Check the page.")
            print(f"{p['id']}: needs review")
            failed = True

    day_ago = t - timedelta(days=1)
    recent = sum(1 for s in state.values() if s.get("status") == "published"
                 and datetime.fromisoformat(s["updated"]) > day_ago)
    for p in due:
        if recent >= config.get("max_posts_per_day", 3):
            print(f"{p['id']}: waiting, daily limit reached")
            continue
        if not online(config, p):
            print(f"{p['id']}: waiting, media is not online yet")
            continue
        try:
            cid = make_container(uid, config, p)
        except (PublishError, Uncertain) as e:   # nothing is public yet, so a retry is safe
            print(f"{p['id']}: could not prepare, {e}")
            failed = True
            # keep the post "approved" for the next run, until it is too late
            continue
        record(p["id"], status="publishing", container=cid)   # saved before going public
        try:
            mid = api("POST", f"{uid}/media_publish", creation_id=cid)["id"]
        except PublishError as e:
            record(p["id"], status="needs_review", note=str(e))
            print(f"{p['id']}: refused, {e}")
            failed = True
            continue
        except Uncertain as e:
            print(f"{p['id']}: {e}; the next run will check whether it went through")
            failed = True
            continue
        record(p["id"], status="published", media_id=mid)
        recent += 1
        print(f"{p['id']}: published")
    return int(failed)


def wait_for_next(hours, sync=False):
    """GitHub starts scheduled runs hours apart, so a run stays up for a post that is coming soon."""
    end = now() + timedelta(hours=hours)
    while True:
        if sync:   # pick up cancellations and new posts while waiting
            subprocess.run(["git", "-C", str(ROOT), "pull", "--rebase", "-q"], check=True)
        config, approvals, state = load("config.json", {}), load("approvals.json", {}), load("state.json", {})
        times = [when(p) for p in queue() if status_of(p, config, approvals, state) in ("approved", "publishing")]
        if not times or min(times) <= now() or min(times) > end:
            print("Done waiting." if times else "No approved posts coming up.")
            return 0
        time.sleep(max(1, min(WAIT_STEP, (min(times) - now()).total_seconds())))


def insights():
    config, state, out = load("config.json", {}), load("state.json", {}), load("insights.json", {})
    account(config)
    for p in queue():
        mid = state.get(p["id"], {}).get("media_id")
        if not mid:
            continue
        metrics = "views,reach,likes,comments,shares,saved"
        if p["type"] == "reel":
            metrics += ",ig_reels_avg_watch_time"
        try:
            rows = api("GET", f"{mid}/insights", metric=metrics)["data"]
        except (PublishError, Uncertain) as e:
            print(f"{p['id']}: no numbers, {e}")
            continue
        out[p["id"]] = {"checked": now().isoformat(timespec="seconds"),
                        **{r["name"]: r["values"][0]["value"] for r in rows}}
        print(p["id"], out[p["id"]])
    save("insights.json", out)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init").add_argument("dir")
    for c in ("list", "validate", "check", "insights"):
        sub.add_parser(c)
    for c in ("approve", "unapprove"):
        sub.add_parser(c).add_argument("ids", nargs="+")
    w = sub.add_parser("wait")
    w.add_argument("--hours", type=float, default=5)
    w.add_argument("--git-sync", action="store_true")
    d = sub.add_parser("publish-due")
    d.add_argument("--dry-run", action="store_true")
    d.add_argument("--git-sync", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "init":
        here, dest = Path(__file__).resolve(), Path(a.dir)
        if (dest / "queue.json").exists():
            sys.exit("That folder already has a queue.json; nothing copied.")
        shutil.copytree(here.parent.parent / "assets" / "repo-template", dest, dirs_exist_ok=True)
        shutil.copy(here, dest / "publisher.py")
        print(f"Created {dest}. Next: fill in config.json.")
        return 0

    config, approvals, state = load("config.json", {}), load("approvals.json", {}), load("state.json", {})
    if "FILL_IN" in json.dumps(config) or not config:
        if a.cmd in ("publish-due", "wait"):   # scheduled runs stay quiet until setup is done
            print("Not set up yet.")
            return 0
        sys.exit("Fill in config.json first.")
    if config.get("token_created"):
        left = 60 - (now().date() - datetime.fromisoformat(config["token_created"]).date()).days
        if left <= 10:
            print(f"WARNING: the Instagram token expires in about {left} days. Generate a new one.")
    if a.cmd == "list":
        for p in sorted(queue(), key=lambda p: p.get("publish_at", "")):
            print(f"{p['id']:<16} {p['type']:<9} {p['publish_at']:<26} {status_of(p, config, approvals, state)}")
        return 0
    if a.cmd == "validate":
        bad = 0
        for p in queue():
            if state.get(p["id"], {}).get("status") in DONE:
                continue
            for x in problems(p):
                print(f"{p.get('id')}: {x}")
                bad += 1
        print("All good." if not bad else f"{bad} problem(s).")
        return int(bool(bad))
    if a.cmd == "wait":
        return wait_for_next(a.hours, a.git_sync)
    if a.cmd in ("approve", "unapprove"):
        by_id = {p["id"]: p for p in queue()}
        missing = [i for i in a.ids if i not in by_id]
        if missing:
            sys.exit(f"Not in the queue: {', '.join(missing)}")
        for i in a.ids:
            if a.cmd == "unapprove":
                approvals.pop(i, None)
                continue
            if state.get(i):
                sys.exit(f"{i} is already {state[i]['status']}. Use a new id to post it again.")
            bad = problems(by_id[i])
            if bad:
                sys.exit(f"{i} cannot be approved: {'; '.join(bad)}")
            approvals[i] = {"fingerprint": fingerprint(by_id[i], config),
                            "approved_at": now().isoformat(timespec="seconds")}
        save("approvals.json", approvals)
        print(f"{a.cmd}d: {', '.join(a.ids)}")
        return 0
    try:
        if a.cmd == "check":
            account(config)
            print(f"Connected to @{config['username']}.")
            return 0
        return insights() if a.cmd == "insights" else publish_due(a.dry_run, a.git_sync)
    except (PublishError, Uncertain) as e:
        sys.exit(f"Stopped: {e}")


if __name__ == "__main__":
    sys.exit(main())
