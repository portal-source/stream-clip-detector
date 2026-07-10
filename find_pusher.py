import requests

headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# Try different endpoints for live streamers
for endpoint in [
    "https://kick.com/api/v2/livestreams?page=1&limit=5",
    "https://kick.com/api/v1/livestreams?page=1&limit=5",
    "https://kick.com/api/v2/channels/featured",
]:
    r = requests.get(endpoint, headers=headers, timeout=10)
    print(f"{endpoint} -> {r.status_code}")
    if r.status_code == 200:
        data = r.json()
        print(str(data)[:400])
        break
