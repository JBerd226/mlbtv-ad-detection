# MLB.tv Ad Muter

A Windows system tray app that automatically mutes your browser during MLB.tv ad breaks using audio level detection — no browser extensions or DOM interaction needed.

## Setup

```bash
pip install -r requirements.txt
python mlb_ad_muter.py
```

## How It Works

The app uses Windows Audio API (`pycaw`) to monitor your browser's audio output at the OS level. `GetPeakValue()` continues to report real audio levels even while the app is muted, so detection never stops.

### Detection Logic (State Machine)

```
WATCHING → silence dip → SILENCE_DETECTED
                              ├── audio returns at NORMAL level → was a pause → back to WATCHING
                              ├── audio returns LOUDER than baseline → CONFIRMING_AD
                              │       ├── stays loud → AD CONFIRMED → MUTED
                              │       └── drops back → false alarm → WATCHING
                              └── grace period expires → WATCHING

MUTED → silence dip → MUTED_SILENCE
                          ├── audio at normal level → CONFIRMING_UNMUTE
                          │       ├── stays normal → UNMUTED → WATCHING
                          │       └── spikes loud → still ads → MUTED
                          └── audio loud again → still ads → MUTED
```

### Double Fallback (Pause Protection)

The key problem: a batter stepping out, a pitching change, or a replay pause also creates silence. Without protection, every pause would trigger a mute.

The fix: silence alone never triggers mute. After silence, the app watches *what comes next*:

- **Silence → loud spike (>1.6× baseline)** = ad break → mute
- **Silence → normal volume** = game pause → do nothing
- **Silence → nothing for 8 seconds** = just quiet → reset

### Rolling Baseline

The app maintains a rolling average of the last ~10 seconds of non-silent, non-ad audio. This adapts to different broadcast volumes, different games, and volume changes you make during the stream.

## System Tray

Right-click the baseball icon in your system tray:

- **Status line** — current state, peak level, baseline, sensitivity
- **Mute/Unmute** — manual toggle override
- **Sensitivity** — Low / Medium / High presets
  - **Low**: fewer false triggers, may miss some ad transitions
  - **Medium**: balanced (default)
  - **High**: aggressive, catches more ads but may trigger on loud crowd noise
- **Quit** — stops monitoring and unmutes if currently muted

The tray icon changes color: **green** = watching, **red** = muted.

## Tuning Tips

- Watch the console output during a game to see peak values and baseline
- If it mutes during exciting plays (crowd noise spikes), lower sensitivity
- If it misses ad transitions, raise sensitivity
- Ad audio is typically 1.5-2× louder than game audio — the multiplier defaults to 1.6×
