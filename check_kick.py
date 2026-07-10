import requests, json, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json",
}

for slug in ["mammal", "greg", "flipping", "woox", "odablock"]:
    r = requests.get(f"https://kick.com/api/v2/channels/{slug}", headers=headers, timeout=10)
    if r.status_code == 200:
        d = r.json()
        # Print the keys and key values we care about
        user = d.get("user", {})
        print(f"\nkick.com/{slug}")
        print(f"  user keys: {list(user.keys())}")
        print(f"  username: {user.get('username')}  bio: {str(user.get('bio',''))[:60]}")
        print(f"  followers: {d.get('followers_count', d.get('followersCount', 'KEY_NOT_FOUND'))}")
        print(f"  channel_description: {str(d.get('channel_description',''))[:80]}")
