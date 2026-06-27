# 📹 stream-clip-detector

![Python](https://img.shields.io/badge/Python-3776AB?style=flat-square&logo=python&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-007808?style=flat-square&logo=ffmpeg&logoColor=white)
![NumPy](https://img.shields.io/badge/NumPy-013243?style=flat-square&logo=numpy&logoColor=white)
![SciPy](https://img.shields.io/badge/SciPy-8CAAE6?style=flat-square&logo=scipy&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=flat-square)

A **multi-threaded live-stream monitor** that detects hype moments in real time and automatically turns them into ready-to-post clips. It watches one or more streams, scores the action as it happens, and when something pops, it cuts, captions, and exports the clip on its own.

Detection combines **statistical hype scoring (Z-score)** on engagement signals with **audio spike analysis**, so it catches both chat-driven and crowd-reaction moments — not just one or the other.

---

## ✨ Features

- **Real-time multi-stream monitoring** — each stream runs on its own worker thread
- **Z-score hype detection** — flags moments that are statistically abnormal vs. the rolling baseline, instead of relying on fixed thresholds
- **Audio spike analysis weighted at 30%** of the final hype score, blended with engagement signals
- **Dual-format auto-clipping** from a single detected moment:
  - **Vertical** clips, **20–35s** (Shorts / Reels / TikTok)
  - **Standard** clips, **40–55s** (landscape highlights)
- **Burned-in text overlays** rendered via FFmpeg (titles, captions, branding)
- **Campaign-driven** — define what to watch and how to clip it in JSON, no code changes
- **Per-stream logging** for tuning detection sensitivity over time

---

## 🧱 Architecture overview

```
                ┌────────────────────────────┐
                │     Campaign loader         │
                │  (campaigns/*.json)         │
                └──────────────┬──────────────┘
                               │ spawns one worker per stream
        ┌──────────────────────┼──────────────────────┐
        ▼                      ▼                        ▼
┌───────────────┐     ┌───────────────┐        ┌───────────────┐
│ Stream worker │     │ Stream worker │   ...  │ Stream worker │
│  (thread)     │     │  (thread)     │        │  (thread)     │
└──────┬────────┘     └───────────────┘        └───────────────┘
       │
       ▼
┌───────────────────────────────┐
│  Hype scorer                  │
│  • Z-score on engagement      │
│  • audio spike analysis (30%) │
└──────────────┬────────────────┘
               │ moment detected
               ▼
┌───────────────────────────────┐
│  Clip generator (FFmpeg)      │
│  • vertical  20–35s            │
│  • standard  40–55s            │
│  • burned-in text overlays     │
└──────────────┬────────────────┘
               ▼
            clips/
```

### Project structure

```
stream-clip-detector/
├── clips/          # Generated clips (vertical + standard)
├── campaigns/      # JSON campaign definitions (what to watch, how to clip)
├── overlays/       # Overlay assets and text-overlay templates
├── logs/           # Per-stream detection and processing logs
├── requirements.txt
├── .gitignore
└── LICENSE
```

---

## 🛠️ Tech stack

| Layer | Technology |
| --- | --- |
| Language | Python 3.10+ |
| Concurrency | `threading` (one worker per monitored stream) |
| Numerical / stats | NumPy, SciPy (Z-score, signal analysis) |
| Audio + video | FFmpeg via `ffmpeg-python` |
| HTTP / APIs | `requests` |
| Config & secrets | JSON campaigns + `python-dotenv` |

---

## 🎯 How detection works

1. Each stream worker maintains a **rolling window** of engagement metrics and audio levels.
2. The hype scorer computes a **Z-score** for current activity against that rolling baseline.
3. An **audio spike score** is calculated independently and contributes **30%** to the blended hype score.
4. When the blended score crosses the campaign's sensitivity threshold, a **moment** is emitted with a timestamp and padding window.
5. The clip generator pulls the surrounding footage and renders **both** a vertical and a standard cut, with burned-in overlays from the campaign config.

---

## ⚙️ Setup

> ⚠️ Setup instructions are a placeholder and will be expanded.

```bash
# 1. Clone the repo
git clone https://github.com/portal-source/stream-clip-detector.git
cd stream-clip-detector

# 2. Create a virtual environment
python -m venv .venv
source .venv/bin/activate   # On Windows: .venv\Scripts\activate

# 3. Install dependencies
pip install -r requirements.txt

# 4. Configure a campaign
cp campaigns/example_campaign.json campaigns/my_campaign.json   # then edit

# 5. Run
python -m stream_clip_detector --campaign campaigns/my_campaign.json
```

You'll need **FFmpeg** available on your `PATH`. Stream access credentials go in a `.env` file.

---

## 📄 License

Released under the [MIT License](LICENSE).
