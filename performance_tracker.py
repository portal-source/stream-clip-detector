"""
performance_tracker.py — Closed-loop performance feedback for the clipper.

A platform-agnostic record of how each posted clip ACTUALLY performed, so the
system can learn which streamers / tiers / moment-types / hooks / lengths convert.

Two layers:
  • Learning layer (shared)  — one performance.json, one feature set for all platforms.
  • Ingestion layer (per-platform):
       YouTube   — automatic, via the official YouTube Analytics API (your own channel).
       TikTok    — manual entry now; TikTok Display API later (needs a business account).
       Instagram — manual entry now; Instagram Graph API later (needs a business account).

Nothing here scrapes TikTok or Instagram. YouTube numbers come from Google's
official Analytics API for your own channel.

CLI:
    python performance_tracker.py --sync     # pull YouTube stats + refresh features
    python performance_tracker.py --report   # print an insights summary
"""

import json
import re
import sys
import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from config import CONFIG

CLIPS_BASE   = Path(CONFIG.get("output_dir", "./clips"))
QUEUE_DIR    = CLIPS_BASE / "queue"
POSTED_DIR   = CLIPS_BASE / "posted"
ARCHIVED_DIR = CLIPS_BASE / "archived"
PERF_FILE    = CLIPS_BASE / "performance.json"

PLATFORMS = ("youtube", "tiktok", "instagram")

# Analytics uses a separate scope + token so it never disturbs the upload flow.
ANALYTICS_SCOPES = ["https://www.googleapis.com/auth/yt-analytics.readonly"]
ANALYTICS_TOKEN  = "youtube_analytics_token.pickle"


# ─── Store ────────────────────────────────────────────────────────────────────

def _load() -> dict:
    try:
        with open(PERF_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save(store: dict):
    PERF_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(PERF_FILE, "w", encoding="utf-8") as f:
        json.dump(store, f, indent=2)


def _now() -> str:
    return datetime.datetime.now().isoformat()


def _video_id(url: str) -> str | None:
    """Extract a YouTube video id from a watch / shorts / youtu.be URL."""
    if not url:
        return None
    m = re.search(r"(?:v=|/shorts/|youtu\.be/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else None


# ─── Clip discovery ───────────────────────────────────────────────────────────

def _iter_post_data():
    """Yield (slug, post_data dict) for every known clip across all clip dirs."""
    for base in (POSTED_DIR, QUEUE_DIR, ARCHIVED_DIR):
        if not base.exists():
            continue
        for d in base.iterdir():
            pd = d / "post_data.json"
            if d.is_dir() and pd.exists():
                try:
                    with open(pd, encoding="utf-8") as f:
                        yield d.name, json.load(f)
                except Exception:
                    continue


def _post_status_url(data: dict, platform: str) -> str:
    st = (data.get("post_status") or {}).get(platform)
    if isinstance(st, dict):
        return st.get("post_url") or st.get("url") or ""
    return ""


def sync_all_clips() -> int:
    """
    Refresh the feature columns of every clip from its post_data.json and make
    sure a row exists in the store. Captures the YouTube video_id once a clip is
    posted so the analytics sync can find it later. Returns the clip count.
    """
    store = _load()
    for slug, data in _iter_post_data():
        specs = data.get("video_specs") or {}
        row = store.setdefault(slug, {})
        row.update({
            "streamer":        data.get("streamer", ""),
            "tier":            specs.get("hype_tier") or data.get("hype_tier"),
            "moment_type":     specs.get("moment_type", "unknown"),
            "game_tag":        data.get("game_tag"),
            "hook":            (data.get("captions") or {}).get("hook_text_overlay", ""),
            "tiktok_duration": specs.get("tiktok_duration_seconds"),
            # The YouTube upload is the shorts cut, so retention is normalised by THIS length
            "shorts_duration": specs.get("shorts_duration_seconds"),
            "hype_score":      specs.get("hype_score"),
            "manual_rating":   data.get("manual_rating"),   # "good"/"bad"/None — operator label
            "created_at":      data.get("created_at"),
        })
        platforms = row.setdefault("platforms", {})
        # Capture YouTube video id from the post status URL if we don't have it yet
        yt = platforms.setdefault("youtube", {})
        if not yt.get("video_id"):
            vid = _video_id(_post_status_url(data, "youtube"))
            if vid:
                yt["video_id"] = vid
    _save(store)
    return len(store)


# ─── Manual ingestion (TikTok / Instagram / manual YouTube) ───────────────────

def record_manual(slug: str, platform: str, views: int,
                  likes: int | None = None, comments: int | None = None) -> bool:
    """Record manually-entered metrics for a clip on a platform. Returns success."""
    if platform not in PLATFORMS:
        return False
    store = _load()
    row = store.get(slug)
    if row is None:
        # Pull features in case sync hasn't run for this clip yet
        sync_all_clips()
        store = _load()
        row = store.get(slug)
        if row is None:
            return False
    entry = row.setdefault("platforms", {}).setdefault(platform, {})
    entry["views"] = int(views)
    if likes is not None:
        entry["likes"] = int(likes)
    if comments is not None:
        entry["comments"] = int(comments)
    entry["updated_at"] = _now()
    entry["source"] = "manual"
    _save(store)
    return True


# ─── YouTube Analytics ingestion (automatic) ──────────────────────────────────

def _get_analytics_creds():
    """OAuth for the YouTube Analytics API. Separate token from the uploader so the
    two never interfere. Reuses client_secrets.json. Returns creds or None."""
    try:
        import pickle
        from google.auth.transport.requests import Request
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        print("[Perf] google-auth libraries not installed — cannot sync YouTube.")
        return None

    secrets = Path(CONFIG.get("youtube_credentials_file", "client_secrets.json"))
    if not secrets.exists():
        print(f"[Perf] {secrets} not found — cannot sync YouTube analytics.")
        return None

    token_path = Path(ANALYTICS_TOKEN)
    creds = None
    if token_path.exists():
        with open(token_path, "rb") as f:
            creds = pickle.load(f)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            print("[Perf] Opening browser to authorise YouTube Analytics (read-only)...")
            flow = InstalledAppFlow.from_client_secrets_file(str(secrets), ANALYTICS_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_path, "wb") as f:
            pickle.dump(creds, f)
    return creds


def sync_youtube() -> dict:
    """
    Pull views / likes / average-view-% for every clip that has a YouTube video id.
    Returns {"updated": n, "error": str|None}.
    """
    try:
        from googleapiclient.discovery import build
    except ImportError:
        return {"updated": 0, "error": "google-api-python-client not installed"}

    sync_all_clips()           # make sure video ids are captured first
    store = _load()
    targets = {slug: row["platforms"]["youtube"]["video_id"]
               for slug, row in store.items()
               if row.get("platforms", {}).get("youtube", {}).get("video_id")}
    if not targets:
        return {"updated": 0, "error": "No uploaded YouTube clips to sync yet."}

    creds = _get_analytics_creds()
    if creds is None:
        return {"updated": 0, "error": "YouTube Analytics not authorised."}

    yta = build("youtubeAnalytics", "v2", credentials=creds)
    today = datetime.date.today().isoformat()
    updated = 0

    for slug, video_id in targets.items():
        try:
            resp = yta.reports().query(
                ids="channel==MINE",
                startDate="2005-01-01",
                endDate=today,
                metrics="views,likes,comments,averageViewPercentage",
                filters=f"video=={video_id}",
            ).execute()
            rows = resp.get("rows") or []
            if not rows:
                continue
            views, likes, comments, avg_pct = (rows[0] + [0, 0, 0, 0])[:4]
            yt = store[slug]["platforms"]["youtube"]
            yt.update({
                "views": int(views), "likes": int(likes), "comments": int(comments),
                "avg_view_pct": round(float(avg_pct), 1),
                "updated_at": _now(), "source": "api",
            })
            updated += 1
        except Exception as e:
            print(f"[Perf] {slug}: analytics query failed — {e}")

    _save(store)
    return {"updated": updated, "error": None}


# ─── Insights (the learning output) ───────────────────────────────────────────

def _avg(nums):
    nums = [n for n in nums if n is not None]
    return round(sum(nums) / len(nums), 1) if nums else 0.0


def _std(nums, mean):
    nums = [n for n in nums if n is not None]
    if len(nums) < 2:
        return 0.0
    return (sum((n - mean) ** 2 for n in nums) / (len(nums) - 1)) ** 0.5


# Tuning constants for the learning layer
SHRINK_K          = 5      # pseudo-count: pulls small-sample groups toward the global mean
CONFIDENT_N       = 8      # a group needs this many clips before we trust / act on it
MIN_VIEWS_FOR_RET = 20     # ignore retention from clips that barely got shown


def _compute_quality(store: dict) -> tuple[float, float]:
    """
    Write a per-clip quality_score onto every clip that has YouTube data.

    Quality = retention z-score, normalised WITHIN a duration bucket. Raw views are
    deliberately NOT the quality signal: on a fresh channel views measure how much
    YouTube chose to distribute the clip (cold-start luck), whereas average-view-%
    measures whether the clip itself held attention — which is what transfers across
    streamers, platforms and time. Longer clips always retain a lower %, so we
    z-score within length buckets to compare fairly.

    Returns (global_retention_mean, global_retention_std).
    """
    def yt(r): return r.get("platforms", {}).get("youtube", {})

    pool = [(r, yt(r)) for r in store.values()
            if yt(r).get("avg_view_pct") and yt(r).get("views", 0) >= MIN_VIEWS_FOR_RET]

    # Bucket by the uploaded (shorts) length in 10s bins
    buckets: dict = {}
    for r, y in pool:
        dur = r.get("shorts_duration") or 45
        b = int(dur // 10)
        buckets.setdefault(b, []).append(y["avg_view_pct"])

    bucket_stats = {}
    for b, vals in buckets.items():
        m = sum(vals) / len(vals)
        bucket_stats[b] = (m, _std(vals, m), len(vals))

    all_ret = [y["avg_view_pct"] for _, y in pool]
    global_mean = sum(all_ret) / len(all_ret) if all_ret else 0.0
    global_std  = _std(all_ret, global_mean)

    for r, y in pool:
        dur = r.get("shorts_duration") or 45
        b = int(dur // 10)
        m, sd, n = bucket_stats.get(b, (global_mean, global_std, 0))
        # Only trust a bucket's own baseline once it has a few clips; else use global
        if n < 4 or sd == 0:
            m, sd = global_mean, global_std
        r["quality_score"] = round((y["avg_view_pct"] - m) / sd, 2) if sd else 0.0

    # Clear stale scores on clips that lost their data
    for r in store.values():
        if "quality_score" in r and not (yt(r).get("avg_view_pct")
                                         and yt(r).get("views", 0) >= MIN_VIEWS_FOR_RET):
            r["quality_score"] = None

    return round(global_mean, 1), round(global_std, 1)


def insights() -> dict:
    """Aggregate the store into a confidence-aware learning summary.

    Every group estimate is Bayesian-shrunk toward the global mean so a streamer
    with 3 lucky clips doesn't outrank one with 20 solid ones, and each group
    reports its sample size + whether it has crossed the confidence threshold.
    """
    sync_all_clips()
    store = _load()
    global_ret, _ = _compute_quality(store)
    _save(store)   # persist quality scores

    def yt(r):  return r.get("platforms", {}).get("youtube", {})
    rows = list(store.values())
    has_data = [(s, r) for s, r in store.items() if yt(r).get("avg_view_pct")]

    top_views = sorted(has_data, key=lambda x: yt(x[1]).get("views", 0), reverse=True)[:5]
    best_qual = sorted([p for p in has_data if p[1].get("quality_score") is not None],
                       key=lambda x: x[1].get("quality_score", -9), reverse=True)[:5]

    def group_by(key):
        buckets: dict = {}
        for r in rows:
            k = r.get(key)
            if k is None or not yt(r).get("avg_view_pct"):
                continue
            buckets.setdefault(k, []).append(r)
        out = []
        for k, items in buckets.items():
            n   = len(items)
            ret = [yt(i).get("avg_view_pct") for i in items]
            ret_mean = _avg(ret)
            # Shrink the group's retention toward the global mean by SHRINK_K pseudo-counts
            shrunk = round((sum(x for x in ret if x is not None) + SHRINK_K * global_ret)
                           / (n + SHRINK_K), 1)
            out.append({
                "key":           k,
                "clips":         n,
                "avg_views":     _avg([yt(i).get("views") for i in items]),
                "avg_retention": ret_mean,
                "shrunk":        shrunk,
                "confident":     n >= CONFIDENT_N,
            })
        return sorted(out, key=lambda x: x["shrunk"], reverse=True)

    def fmt(pair):
        slug, r = pair
        y = yt(r)
        return {
            "slug": slug, "streamer": r.get("streamer", ""),
            "moment_type": r.get("moment_type", ""), "tier": r.get("tier"),
            "views": y.get("views", 0), "retention": y.get("avg_view_pct", 0),
            "quality": r.get("quality_score"),
        }

    by_streamer = group_by("streamer")

    # Actionable recommendations — only for groups we have enough data to trust
    recommendations = []
    for g in by_streamer:
        if not g["confident"]:
            continue
        delta = g["shrunk"] - global_ret
        if delta <= -5:
            recommendations.append({"streamer": g["key"], "action": "down",
                                    "detail": f"{g['shrunk']}% vs {global_ret}% avg (n={g['clips']})"})
        elif delta >= 5:
            recommendations.append({"streamer": g["key"], "action": "up",
                                    "detail": f"{g['shrunk']}% vs {global_ret}% avg (n={g['clips']})"})

    return {
        "total_clips":      len(store),
        "synced_youtube":   len(has_data),
        "global_retention": global_ret,
        "top_views":        [fmt(p) for p in top_views],
        "best_retention":   [fmt(p) for p in best_qual],
        "by_streamer":      by_streamer,
        "by_tier":          group_by("tier"),
        "by_moment_type":   group_by("moment_type"),
        "recommendations":  recommendations,
        "training":         training_summary(),
    }


# ─── Per-streamer controller ──────────────────────────────────────────────────

TUNING_FILE        = CLIPS_BASE / "streamer_tuning.json"
TUNING_SENSITIVITY = 0.03   # each 1% retention above/below avg moves the threshold 3%
TUNING_MIN         = 0.8    # most we'll loosen thresholds (clip more)
TUNING_MAX         = 1.3    # most we'll tighten thresholds (clip less)
MANUAL_MIN         = 5      # min good/bad ratings on a streamer before we act on them
MANUAL_SENSITIVITY = 0.8    # how hard the good-rate moves the threshold


def compute_streamer_tuning() -> dict:
    """Per-streamer threshold factors from YouTube RETENTION (objective, post-launch).
    Dormant until a streamer has CONFIDENT_N clips with data. Manual good/bad ratings do
    NOT feed this — they tune the global moment-quality bar (see compute_quality_threshold)."""
    data = insights()
    global_ret = data["global_retention"]
    factors = {}
    for g in data["by_streamer"]:
        if not g["confident"]:
            continue
        delta  = g["shrunk"] - global_ret
        factor = max(TUNING_MIN, min(TUNING_MAX, 1.0 - delta * TUNING_SENSITIVITY))
        factors[str(g["key"]).lower()] = round(factor, 3)
    try:
        with open(TUNING_FILE, "w", encoding="utf-8") as f:
            json.dump(factors, f, indent=2)
    except Exception as e:
        print(f"[Perf] Could not write tuning file: {e}")
    return factors


QUALITY_FILE           = CLIPS_BASE / "learned_threshold.json"
QUALITY_MIN_RATED      = 8    # ratings total before the global bar activates
PER_STREAMER_MIN_RATED = 10   # ratings on ONE streamer before they get their own bar


def _rating_of(r):
    """Numeric 1-5 rating for a clip. Accepts a numeric manual_rating, or maps legacy
    strings ('good'->5, 'bad'->1) for backward compatibility. None if unrated."""
    rt = r.get("manual_rating")
    if isinstance(rt, (int, float)):
        return float(rt)
    if rt == "good":
        return 5.0
    if rt == "bad":
        return 1.0
    return None


def training_summary() -> dict:
    """Snapshot of how the bot's learning is going, for the dashboard."""
    store = _load()
    ratings = [_rating_of(r) for r in store.values() if _rating_of(r) is not None]
    qbar, per = None, {}
    try:
        lt = json.loads(QUALITY_FILE.read_text(encoding="utf-8"))
        qbar = lt.get("min_hype_score")
        per = lt.get("per_streamer") or {}
    except Exception:
        pass
    return {
        "n_rated":      len(ratings),
        "avg_rating":   round(sum(ratings) / len(ratings), 1) if ratings else 0.0,
        "dist":         {str(i): sum(1 for x in ratings if round(x) == i) for i in range(1, 6)},
        "quality_bar":  qbar,
        "per_streamer": per,
    }


def compute_quality_threshold() -> dict:
    """
    Learn a GLOBAL minimum hype-score from your good/bad ratings — how strong a moment
    must be before it's worth clipping, calibrated to your taste. This trains the
    DETECTOR's pickiness about what counts as a good hype moment, independent of streamer.

    If your "bad" clips cluster at lower hype scores than your "good" ones, the bar rises
    to the midpoint between them, filtering the weak moments out. Writes
    learned_threshold.json (read by the pipeline's quality gate every clip).
    """
    sync_all_clips()
    store = _load()
    rated = [(_rating_of(r), r["hype_score"], (r.get("streamer") or "").lower())
             for r in store.values()
             if _rating_of(r) is not None and r.get("hype_score") is not None]

    base_min = float(CONFIG.get("clip_min_hype_score", 1.0))

    def _bar(pairs):
        """Midpoint bar from a list of (rating, hype) pairs; None if not enough signal."""
        keep = [h for (rt, h) in pairs if rt >= 4]   # 4-5 stars: worth posting
        skip = [h for (rt, h) in pairs if rt <= 2]   # 1-2 stars: weak moments
        if not (keep and skip):
            return None, len(keep), len(skip)
        avg_keep = sum(keep) / len(keep)
        avg_skip = sum(skip) / len(skip)
        if avg_keep <= avg_skip:
            return None, len(keep), len(skip)
        # Clips weaker than the midpoint lean "skip" — filter them. Never below the
        # config floor; never above avg_keep.
        return round(max(base_min, min((avg_keep + avg_skip) / 2.0, avg_keep)), 2), len(keep), len(skip)

    # Global bar (all ratings pooled)
    g_pairs = [(rt, h) for (rt, h, s) in rated]
    g_bar, n_keep, n_skip = (_bar(g_pairs) if len(rated) >= QUALITY_MIN_RATED
                             else (None, 0, 0))

    # Per-streamer bars: a streamer with enough of their OWN ratings gets their own
    # line (their chat may run hotter/colder than average). Others use the global bar.
    per = {}
    by_s = {}
    for rt, h, s in rated:
        if s:
            by_s.setdefault(s, []).append((rt, h))
    for s, pairs in by_s.items():
        if len(pairs) >= PER_STREAMER_MIN_RATED:
            b, _, _ = _bar(pairs)
            if b is not None:
                per[s] = b

    result = {"min_hype_score": g_bar, "per_streamer": per,
              "n_rated": len(rated), "n_keep": n_keep, "n_skip": n_skip}
    try:
        with open(QUALITY_FILE, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=2)
    except Exception as e:
        print(f"[Perf] Could not write quality threshold: {e}")
    return result


# ─── CLI ──────────────────────────────────────────────────────────────────────

def _print_report():
    data = insights()
    print(f"\n  Performance - {data['total_clips']} clips tracked, "
          f"{data['synced_youtube']} with YouTube stats\n")

    if data["top_views"]:
        print("  Top by views:")
        for c in data["top_views"]:
            print(f"    {c['views']:>7,}  {c['retention']:>5}%  "
                  f"{c['streamer']:<16} {c['moment_type']}")
    if data["best_retention"]:
        print("\n  Best retention (≥30 views):")
        for c in data["best_retention"]:
            print(f"    {c['retention']:>5}%  {c['views']:>7,}  "
                  f"{c['streamer']:<16} {c['moment_type']}")
    if data["by_streamer"]:
        print("\n  By streamer (avg views | avg retention):")
        for g in data["by_streamer"]:
            print(f"    {g['key']:<16} {g['clips']:>3} clips  "
                  f"{g['avg_views']:>8,.0f}  {g['avg_retention']:>5}%")
    if data["by_moment_type"]:
        print("\n  By moment type:")
        for g in data["by_moment_type"]:
            print(f"    {str(g['key']):<14} {g['clips']:>3} clips  "
                  f"{g['avg_views']:>8,.0f}  {g['avg_retention']:>5}%")
    print()


if __name__ == "__main__":
    if "--sync" in sys.argv:
        n = sync_all_clips()
        print(f"[Perf] Refreshed features for {n} clips.")
        result = sync_youtube()
        if result["error"]:
            print(f"[Perf] YouTube sync: {result['error']}")
        else:
            print(f"[Perf] YouTube sync: updated {result['updated']} clips.")
        factors = compute_streamer_tuning()
        if factors:
            print(f"[Perf] Streamer tuning updated: {factors}")
        else:
            print("[Perf] Streamer tuning: no streamer has enough data yet (dormant).")
        _print_report()
    elif "--report" in sys.argv:
        _print_report()
    else:
        print("Usage: python performance_tracker.py [--sync | --report]")
