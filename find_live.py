import sys, requests
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36", "Accept": "application/json"}

candidates = [
    "stakes", "roshtein", "classybeef", "peterpark", "nadia", "amouranth", "ludwig",
    "sypherpk", "cloakzy", "courage", "nickeh30", "symfuhny", "diegosaurs",
    "n3on", "ishowspeed", "duke", "fousey", "dankquan", "flex", "distractedguy",
]

live = []
for slug in candidates:
    try:
        r = requests.get(f"https://kick.com/api/v2/channels/{slug}", headers=headers, timeout=6)
        if r.status_code == 200:
            ls = r.json().get("livestream")
            if ls:
                v = ls.get("viewer_count", 0)
                title = ls.get("session_title", "")[:50]
                live.append((slug, v, title))
    except Exception:
        pass

live.sort(key=lambda x: -x[1])
if live:
    print("LIVE KICK STREAMERS:")
    for slug, v, title in live:
        print(f"  {slug:<22} {v:>8,}  {title}")
else:
    print("No live streamers found in this list.")
