"""
MLB.tv Ad Muter v2
====================
Dual-detection ad muter using:
  1. Volume analysis via Windows Audio API (pycaw) — rolling baseline + spike detection
  2. Speech recognition via Vosk + WASAPI loopback — ad keyword scanning

Install:
  pip install pycaw pystray pillow comtypes vosk pyaudiowpatch

Vosk model (run once):
  python -c "import vosk; vosk.Model(model_name='vosk-model-small-en-us-0.15')"

  Or manually download from https://alphacephei.com/vosk/models
  and extract to a folder, then set VOSK_MODEL_PATH below.
"""

import time
import threading
import collections
import json
import os
import ctypes
from ctypes import POINTER, cast
import comtypes
from comtypes import CLSCTX_ALL, GUID
from pycaw.pycaw import AudioUtilities, IAudioMeterInformation, ISimpleAudioVolume
from PIL import Image, ImageDraw
import pystray

# Optional imports — graceful degradation if not installed
try:
    import pyaudiowpatch as pyaudio
    HAS_PYAUDIO = True
except ImportError:
    HAS_PYAUDIO = False

try:
    from vosk import Model, KaldiRecognizer, SetLogLevel
    HAS_VOSK = True
except ImportError:
    HAS_VOSK = False


# ─────────────────────────────────────────────
#  Config
# ─────────────────────────────────────────────
class Config:
    BROWSER_NAMES = ["chrome.exe", "firefox.exe", "msedge.exe", "brave.exe", "opera.exe"]
    POLL_MS = 50

    # Rolling average
    ROLLING_WINDOW_SEC = 10
    ROLLING_SAMPLES = int(ROLLING_WINDOW_SEC * (1000 / POLL_MS))

    # Silence detection
    SILENCE_THRESHOLD = 0.008
    SILENCE_DURATION_SEC = 1.2

    # Ad detection (volume)
    AD_VOLUME_MULTIPLIER = 1.6
    AD_CONFIRM_DURATION_SEC = 2.0

    # Unmute detection
    UNMUTE_NORMAL_TOLERANCE = 1.3
    UNMUTE_CONFIRM_SEC = 4.0

    # Pause protection
    PAUSE_GRACE_SEC = 8.0

    # Mute strategy: set volume near-zero instead of true mute
    # so WASAPI loopback still captures audio for speech detection
    MUTE_VOLUME = 0.005  # 0.5% — inaudible but still flowing

    # Sensitivity
    SENSITIVITY = "medium"

    # ── Speech detection ──
    SPEECH_ENABLED = True
    VOSK_MODEL_PATH = None  # None = auto-download small model
    KEYWORD_WINDOW_SEC = 8  # scan last N seconds of transcript

    # Keywords → instantly confirm ad (even without volume spike)
    AD_KEYWORDS = []

    # Keywords → confirms game content (suppress false mutes)
    GAME_KEYWORDS = []


# ─────────────────────────────────────────────
#  Keywords JSON (hot-reloadable)
# ─────────────────────────────────────────────
KEYWORDS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keywords.json")

DEFAULT_KEYWORDS = {
    "ad_keywords": [
        "visit", "go to", "head to", "check out", "download the app",
        "sign up", "order now", "get started", "learn more", "find out",
        "promo code", "use code", "discount", "limited time", "special offer",
        "exclusive deal", "for only", "starting at", "just pay", "free trial",
        "money back", "percent off", "half off", "buy one", "act now",
        "brought to you by", "sponsored by", "presented by", "thanks to our sponsor",
        "official sponsor", "proud partner",
        "dot com", "dot org", "dot net", ".com", ".org",
        "insurance", "coverage", "your local dealer", "ask your doctor",
        "side effects", "talk to your doctor",
        "test drive", "starting msrp", "miles per gallon",
        "stream every game", "subscribe now", "premium tier"
    ],
    "game_keywords": [
        "strike", "ball", "foul", "out at", "safe at", "home run",
        "double play", "ground ball", "fly ball", "line drive",
        "pitch", "fastball", "slider", "curveball", "changeup", "cutter",
        "batter", "pitcher", "runner", "base hit", "single", "double", "triple",
        "inning", "top of the", "bottom of the", "count is",
        "on deck", "at bat", "batting", "pitching change",
        "replay", "challenge", "overturned", "confirmed", "stands",
        "bullpen", "warming up", "mound visit"
    ]
}

_keywords_last_modified = 0


def load_keywords(log_fn=None):
    """Load keywords from JSON file. Creates default file if missing."""
    global _keywords_last_modified

    # Create default file on first run
    if not os.path.exists(KEYWORDS_FILE):
        with open(KEYWORDS_FILE, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_KEYWORDS, f, indent=2)
        if log_fn:
            log_fn(f"Created {os.path.basename(KEYWORDS_FILE)} with defaults")

    try:
        mtime = os.path.getmtime(KEYWORDS_FILE)
        if mtime <= _keywords_last_modified:
            return False  # no changes

        with open(KEYWORDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)

        Config.AD_KEYWORDS = [kw.lower().strip() for kw in data.get("ad_keywords", []) if kw.strip()]
        Config.GAME_KEYWORDS = [kw.lower().strip() for kw in data.get("game_keywords", []) if kw.strip()]
        _keywords_last_modified = mtime

        if log_fn:
            log_fn(f"Keywords loaded: {len(Config.AD_KEYWORDS)} ad, {len(Config.GAME_KEYWORDS)} game")
        return True

    except Exception as e:
        if log_fn:
            log_fn(f"Error loading keywords: {e}")
        # Fall back to defaults if file is broken
        if not Config.AD_KEYWORDS:
            Config.AD_KEYWORDS = [kw.lower() for kw in DEFAULT_KEYWORDS["ad_keywords"]]
            Config.GAME_KEYWORDS = [kw.lower() for kw in DEFAULT_KEYWORDS["game_keywords"]]
        return False


SENSITIVITY_PRESETS = {
    "low":    {"SILENCE_THRESHOLD": 0.005, "AD_VOLUME_MULTIPLIER": 2.0, "SILENCE_DURATION_SEC": 2.0, "AD_CONFIRM_DURATION_SEC": 3.0},
    "medium": {"SILENCE_THRESHOLD": 0.008, "AD_VOLUME_MULTIPLIER": 1.6, "SILENCE_DURATION_SEC": 1.2, "AD_CONFIRM_DURATION_SEC": 2.0},
    "high":   {"SILENCE_THRESHOLD": 0.012, "AD_VOLUME_MULTIPLIER": 1.3, "SILENCE_DURATION_SEC": 0.8, "AD_CONFIRM_DURATION_SEC": 1.5},
}


def apply_sensitivity(level):
    preset = SENSITIVITY_PRESETS.get(level, SENSITIVITY_PRESETS["medium"])
    for key, val in preset.items():
        setattr(Config, key, val)
    Config.SENSITIVITY = level


# ─────────────────────────────────────────────
#  Speech Detector (Vosk + WASAPI Loopback)
# ─────────────────────────────────────────────
class SpeechDetector:
    """
    Captures system audio via WASAPI loopback and runs Vosk speech-to-text.
    Maintains a rolling window of recent transcript text and scans for keywords.
    """

    def __init__(self, log_fn=None):
        self.running = False
        self.enabled = False
        self._log = log_fn or print
        self._lock = threading.Lock()

        # Rolling transcript: list of (timestamp, text) tuples
        self._transcript_buffer = collections.deque(maxlen=200)

        # Signals for the state machine
        self.ad_keyword_detected = False
        self.game_keyword_detected = False
        self.last_ad_keyword = ""
        self.last_game_keyword = ""
        self._ad_keyword_time = 0
        self._game_keyword_time = 0

    def start(self):
        if not HAS_PYAUDIO or not HAS_VOSK:
            missing = []
            if not HAS_PYAUDIO:
                missing.append("pyaudiowpatch")
            if not HAS_VOSK:
                missing.append("vosk")
            self._log(f"Speech detection disabled (install: {', '.join(missing)})")
            return

        self.running = True
        self.enabled = True
        thread = threading.Thread(target=self._run, daemon=True)
        thread.start()

    def _run(self):
        try:
            self._log("Loading Vosk model...")
            SetLogLevel(-1)  # suppress vosk logs

            if Config.VOSK_MODEL_PATH and os.path.isdir(Config.VOSK_MODEL_PATH):
                model = Model(Config.VOSK_MODEL_PATH)
            else:
                # Auto-download small model (~40MB, one-time)
                model = Model(model_name="vosk-model-small-en-us-0.15")
            self._log("Vosk model loaded")

            # Find WASAPI loopback device
            p = pyaudio.PyAudio()
            wasapi_info = None

            try:
                default_speakers = p.get_default_wasapi_loopback()
                wasapi_info = default_speakers
                self._log(f"Loopback device: {wasapi_info['name']}")
            except Exception:
                # Fallback: scan for any loopback device
                for i in range(p.get_device_count()):
                    dev = p.get_device_info_by_index(i)
                    if dev.get("isLoopbackDevice", False):
                        wasapi_info = dev
                        self._log(f"Loopback fallback: {dev['name']}")
                        break

            if not wasapi_info:
                self._log("No WASAPI loopback device found — speech detection disabled")
                self.enabled = False
                return

            # Vosk needs 16kHz mono 16-bit PCM
            target_rate = 16000
            device_rate = int(wasapi_info["defaultSampleRate"])
            channels = wasapi_info["maxInputChannels"]

            recognizer = KaldiRecognizer(model, target_rate)
            recognizer.SetWords(False)  # we only need text, not word timing

            # Open loopback stream
            chunk_size = 4096
            stream = p.open(
                format=pyaudio.paInt16,
                channels=channels,
                rate=device_rate,
                input=True,
                input_device_index=int(wasapi_info["index"]),
                frames_per_buffer=chunk_size,
            )

            self._log("Speech recognition active — listening for ad keywords")

            import struct

            last_reload_check = 0

            while self.running:
                # Hot-reload keywords every 10 seconds
                now = time.time()
                if now - last_reload_check > 10:
                    load_keywords(self._log)
                    last_reload_check = now

                try:
                    data = stream.read(chunk_size, exception_on_overflow=False)
                except Exception:
                    time.sleep(0.1)
                    continue

                # Convert to mono if stereo (manual, no audioop needed)
                if channels > 1:
                    samples = struct.unpack(f"<{len(data)//2}h", data)
                    mono = []
                    for i in range(0, len(samples), channels):
                        avg = sum(samples[i:i+channels]) // channels
                        mono.append(avg)
                    data = struct.pack(f"<{len(mono)}h", *mono)

                # Resample if device rate != 16kHz (linear interpolation)
                if device_rate != target_rate:
                    samples = struct.unpack(f"<{len(data)//2}h", data)
                    ratio = target_rate / device_rate
                    new_len = int(len(samples) * ratio)
                    resampled = []
                    for i in range(new_len):
                        src = i / ratio
                        idx = int(src)
                        frac = src - idx
                        if idx + 1 < len(samples):
                            val = int(samples[idx] * (1 - frac) + samples[idx + 1] * frac)
                        else:
                            val = samples[min(idx, len(samples) - 1)]
                        resampled.append(max(-32768, min(32767, val)))
                    data = struct.pack(f"<{len(resampled)}h", *resampled)

                # Auto-gain normalization: amplify quiet audio (e.g. during "mute")
                # so Vosk can still recognize speech even at near-zero volume
                samples = struct.unpack(f"<{len(data)//2}h", data)
                if samples:
                    peak_sample = max(abs(s) for s in samples)
                    if peak_sample > 10:  # skip true silence
                        target_peak = 24000  # ~73% of int16 max, safe headroom
                        gain = min(target_peak / peak_sample, 200)  # cap gain at 200×
                        if gain > 1.5:  # only amplify if meaningfully quiet
                            samples = tuple(max(-32768, min(32767, int(s * gain))) for s in samples)
                            data = struct.pack(f"<{len(samples)}h", *samples)

                # Feed to recognizer
                if recognizer.AcceptWaveform(data):
                    result = json.loads(recognizer.Result())
                    text = result.get("text", "").strip()
                    if text:
                        self._process_text(text)
                else:
                    partial = json.loads(recognizer.PartialResult())
                    text = partial.get("partial", "").strip()
                    if text and len(text) > 15:
                        self._process_text(text, is_partial=True)

            stream.stop_stream()
            stream.close()
            p.terminate()

        except Exception as e:
            self._log(f"Speech detection error: {e}")
            self.enabled = False

    def _process_text(self, text, is_partial=False):
        now = time.time()
        text_lower = text.lower()

        with self._lock:
            if not is_partial:
                self._transcript_buffer.append((now, text_lower))

            # Scan for ad keywords
            for kw in Config.AD_KEYWORDS:
                if kw in text_lower:
                    self.ad_keyword_detected = True
                    self.last_ad_keyword = kw
                    self._ad_keyword_time = now
                    prefix = "~" if is_partial else "✓"
                    self._log(f"  {prefix} AD KEYWORD: \"{kw}\" in \"{text}\"")
                    return  # one match is enough

            # Scan for game keywords
            for kw in Config.GAME_KEYWORDS:
                if kw in text_lower:
                    self.game_keyword_detected = True
                    self.last_game_keyword = kw
                    self._game_keyword_time = now
                    if not is_partial:
                        self._log(f"  ✓ GAME KEYWORD: \"{kw}\" in \"{text}\"")
                    return

    def get_signals(self):
        """
        Returns (ad_detected, game_detected) based on recent keyword window.
        Signals expire after KEYWORD_WINDOW_SEC.
        """
        now = time.time()
        window = Config.KEYWORD_WINDOW_SEC

        with self._lock:
            ad = self.ad_keyword_detected and (now - self._ad_keyword_time < window)
            game = self.game_keyword_detected and (now - self._game_keyword_time < window)

            # Reset stale signals
            if not ad:
                self.ad_keyword_detected = False
            if not game:
                self.game_keyword_detected = False

        return ad, game

    def stop(self):
        self.running = False


# ─────────────────────────────────────────────
#  States
# ─────────────────────────────────────────────
class State:
    WATCHING = "watching"
    SILENCE_DETECTED = "silence"
    CONFIRMING_AD = "confirming"
    MUTED = "muted"
    MUTED_SILENCE = "muted_sil"
    CONFIRMING_UNMUTE = "unm_conf"


# ─────────────────────────────────────────────
#  Ad Muter (volume + speech)
# ─────────────────────────────────────────────
class AdMuter:
    def __init__(self, speech_detector=None):
        self.running = False
        self.state = State.WATCHING
        self.is_muted = False
        self.baseline = 0.0
        self.current_peak = 0.0
        self.rolling_buffer = collections.deque(maxlen=Config.ROLLING_SAMPLES)
        self.status_text = "Starting..."
        self.log_lines = collections.deque(maxlen=50)
        self.speech = speech_detector

        # Timing trackers
        self._silence_start = None
        self._spike_start = None
        self._normal_start = None
        self._grace_start = None

        # Audio session
        self._volume = None
        self._meter = None
        self._session_name = None
        self._saved_volume = 1.0  # stores real volume before "muting"

    # ── Session discovery ──
    def _find_session(self):
        sessions = AudioUtilities.GetAllSessions()
        for s in sessions:
            if s.Process and s.Process.name().lower() in Config.BROWSER_NAMES:
                self._volume = s.SimpleAudioVolume
                self._meter = s._ctl.QueryInterface(IAudioMeterInformation)
                self._session_name = s.Process.name()
                return True
        return False

    # ── Mute controls (volume-based, not true mute) ──
    def _mute(self, reason=""):
        if self._volume and not self.is_muted:
            # Save current volume, then drop to near-zero
            # Audio still flows through mixer → loopback captures it → Vosk can hear
            try:
                self._saved_volume = self._volume.GetMasterVolume()
            except Exception:
                self._saved_volume = 1.0
            self._volume.SetMasterVolume(Config.MUTE_VOLUME, None)
            self.is_muted = True
            self._log(f"AD DETECTED → MUTED{' (' + reason + ')' if reason else ''}")

    def _unmute(self, reason=""):
        if self._volume and self.is_muted:
            # Restore saved volume
            self._volume.SetMasterVolume(self._saved_volume, None)
            self.is_muted = False
            self._log(f"CONTENT BACK → UNMUTED{' (' + reason + ')' if reason else ''}")

    def force_toggle(self):
        if self.is_muted:
            self._unmute("manual")
            self.state = State.WATCHING
        else:
            self._mute("manual")
            self.state = State.MUTED

    def _log(self, msg):
        entry = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.log_lines.append(entry)
        print(entry)

    # ── Baseline ──
    def _update_baseline(self, peak):
        if peak > Config.SILENCE_THRESHOLD:
            self.rolling_buffer.append(peak)
        if len(self.rolling_buffer) > 10:
            self.baseline = sum(self.rolling_buffer) / len(self.rolling_buffer)

    def _is_silent(self, peak):
        return peak < Config.SILENCE_THRESHOLD

    def _is_loud(self, peak):
        return self.baseline > 0 and peak > (self.baseline * Config.AD_VOLUME_MULTIPLIER)

    def _is_normal(self, peak):
        if self.baseline <= 0:
            return False
        return Config.SILENCE_THRESHOLD < peak < (self.baseline * Config.UNMUTE_NORMAL_TOLERANCE)

    # ── Speech signals ──
    def _get_speech(self):
        """Returns (ad_keyword, game_keyword) booleans."""
        if self.speech and self.speech.enabled:
            return self.speech.get_signals()
        return False, False

    # ── State machine ──
    def _tick(self, peak):
        now = time.time()
        self.current_peak = peak
        speech_ad, speech_game = self._get_speech()

        # ─── SPEECH OVERRIDE: ad keyword detected at any time → instant mute ───
        if not self.is_muted and speech_ad and not speech_game:
            kw = self.speech.last_ad_keyword if self.speech else ""
            self._mute(f"keyword: \"{kw}\"")
            self.state = State.MUTED
            self._silence_start = None
            self._spike_start = None
            self._grace_start = None
            return

        # ─── SPEECH OVERRIDE: game keyword while confirming → cancel mute ───
        if self.state in (State.SILENCE_DETECTED, State.CONFIRMING_AD) and speech_game:
            kw = self.speech.last_game_keyword if self.speech else ""
            self._log(f"Game keyword \"{kw}\" → cancelling ad detection")
            self.state = State.WATCHING
            self._silence_start = None
            self._spike_start = None
            self._grace_start = None
            self._update_baseline(peak)
            return

        # ─── SPEECH OVERRIDE: game keyword while muted → fast unmute ───
        if self.is_muted and speech_game and not speech_ad:
            kw = self.speech.last_game_keyword if self.speech else ""
            self._unmute(f"keyword: \"{kw}\"")
            self.state = State.WATCHING
            self._silence_start = None
            self._normal_start = None
            self._update_baseline(peak)
            return

        # ─── Normal volume-based state machine ───
        if self.state == State.WATCHING:
            self._update_baseline(peak)
            if self._is_silent(peak):
                if not self._silence_start:
                    self._silence_start = now
                elif now - self._silence_start > Config.SILENCE_DURATION_SEC:
                    self.state = State.SILENCE_DETECTED
                    self._grace_start = now
                    self._silence_start = None
                    self._log(f"Silence dip detected (baseline={self.baseline:.4f})")
            else:
                self._silence_start = None

        elif self.state == State.SILENCE_DETECTED:
            if self._is_loud(peak):
                self.state = State.CONFIRMING_AD
                self._spike_start = now
                self._grace_start = None
            elif self._is_normal(peak):
                self._log("Pause detected (normal audio resumed) → no mute")
                self.state = State.WATCHING
                self._grace_start = None
                self._update_baseline(peak)
            elif self._grace_start and now - self._grace_start > Config.PAUSE_GRACE_SEC:
                self._log("Grace period expired → back to watching")
                self.state = State.WATCHING
                self._grace_start = None

        elif self.state == State.CONFIRMING_AD:
            if self._is_loud(peak):
                if now - self._spike_start > Config.AD_CONFIRM_DURATION_SEC:
                    self._mute("volume spike")
                    self.state = State.MUTED
                    self._spike_start = None
            else:
                self._log("Volume spike didn't sustain → back to watching")
                self.state = State.WATCHING
                self._spike_start = None
                self._update_baseline(peak)

        elif self.state == State.MUTED:
            if self._is_silent(peak):
                if not self._silence_start:
                    self._silence_start = now
                elif now - self._silence_start > Config.SILENCE_DURATION_SEC:
                    self.state = State.MUTED_SILENCE
                    self._silence_start = None
                    self._log("Silence during ad (possible ad ending)")
            else:
                self._silence_start = None

        elif self.state == State.MUTED_SILENCE:
            if self._is_normal(peak):
                self.state = State.CONFIRMING_UNMUTE
                self._normal_start = now
            elif self._is_loud(peak):
                self.state = State.MUTED
                self._log("Still loud after silence → still ads")
            elif self._is_silent(peak):
                pass

        elif self.state == State.CONFIRMING_UNMUTE:
            if self._is_normal(peak):
                if now - self._normal_start > Config.UNMUTE_CONFIRM_SEC:
                    self._unmute("normal volume resumed")
                    self.state = State.WATCHING
                    self._normal_start = None
                    self._update_baseline(peak)
            elif self._is_loud(peak):
                self.state = State.MUTED
                self._normal_start = None
                self._log("Spike during unmute confirm → still ads")
            else:
                self._normal_start = None
                self.state = State.MUTED

    # ── Status ──
    def get_status(self):
        state_labels = {
            State.WATCHING: "▶ Watching",
            State.SILENCE_DETECTED: "⏸ Silence Dip",
            State.CONFIRMING_AD: "⚠ Confirming Ad",
            State.MUTED: "🔇 MUTED (Ad)",
            State.MUTED_SILENCE: "🔇 Muted → Silence",
            State.CONFIRMING_UNMUTE: "🔊 Unmuting...",
        }
        label = state_labels.get(self.state, self.state)
        speech_status = ""
        if self.speech and self.speech.enabled:
            speech_status = "  🎤 ON"
        return f"{label}{speech_status}  |  peak={self.current_peak:.4f}  base={self.baseline:.4f}  sens={Config.SENSITIVITY}"

    # ── Main loop ──
    def start(self):
        comtypes.CoInitialize()
        self.running = True
        self._log("Looking for browser audio session...")

        try:
            self._run_loop()
        finally:
            comtypes.CoUninitialize()

    def _run_loop(self):
        while self.running:
            if not self._meter:
                if not self._find_session():
                    self.status_text = "No browser audio session found"
                    time.sleep(2)
                    continue
                self._log(f"Attached to {self._session_name}")

            try:
                peak = self._meter.GetPeakValue()
                self._tick(peak)
                self.status_text = self.get_status()

                # Heartbeat every 5 seconds
                now = time.time()
                if not hasattr(self, '_last_heartbeat'):
                    self._last_heartbeat = now
                if now - self._last_heartbeat >= 5.0:
                    state_labels = {
                        State.WATCHING: "WATCHING", State.SILENCE_DETECTED: "SILENCE",
                        State.CONFIRMING_AD: "CONFIRM AD", State.MUTED: "MUTED",
                        State.MUTED_SILENCE: "MUTED+SIL", State.CONFIRMING_UNMUTE: "UNMUTING",
                    }
                    label = state_labels.get(self.state, self.state)
                    bar_len = min(int(peak * 200), 40)
                    bar = "█" * bar_len + "░" * (40 - bar_len)

                    speech_tag = ""
                    if self.speech and self.speech.enabled:
                        ad_s, game_s = self._get_speech()
                        if ad_s:
                            speech_tag = f"  AD:\"{self.speech.last_ad_keyword}\""
                        elif game_s:
                            speech_tag = f"  GAME:\"{self.speech.last_game_keyword}\""

                    print(f"  {label:<13} |{bar}| peak={peak:.4f}  base={self.baseline:.4f}{speech_tag}")
                    self._last_heartbeat = now

            except Exception as e:
                self._log(f"Session lost ({e}), reconnecting...")
                self._meter = None
                self._volume = None
                self.state = State.WATCHING
                time.sleep(2)
                continue

            time.sleep(Config.POLL_MS / 1000)

    def stop(self):
        if self.is_muted:
            self._unmute()
        self.running = False
        if self.speech:
            self.speech.stop()


# ─────────────────────────────────────────────
#  System Tray
# ─────────────────────────────────────────────
def create_icon_image(color):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([8, 8, 56, 56], fill=color, outline="white", width=2)
    draw.arc([20, 2, 44, 62], start=200, end=340, fill="red", width=2)
    draw.arc([20, 2, 44, 62], start=20, end=160, fill="red", width=2)
    return img


def build_tray(muter):
    icon_normal = create_icon_image("#2E7D32")
    icon_muted = create_icon_image("#C62828")

    def get_icon():
        return icon_muted if muter.is_muted else icon_normal

    def on_toggle(icon, item):
        muter.force_toggle()
        icon.icon = get_icon()

    def set_sensitivity(level):
        def handler(icon, item):
            apply_sensitivity(level)
            muter._log(f"Sensitivity → {level}")
            Config.ROLLING_SAMPLES = int(Config.ROLLING_WINDOW_SEC * (1000 / Config.POLL_MS))
            muter.rolling_buffer = collections.deque(muter.rolling_buffer, maxlen=Config.ROLLING_SAMPLES)
        return handler

    def toggle_speech(icon, item):
        if muter.speech:
            if muter.speech.enabled:
                muter.speech.running = False
                muter.speech.enabled = False
                muter._log("Speech detection disabled")
            else:
                muter.speech.start()
                muter._log("Speech detection enabled")

    def on_quit(icon, item):
        muter.stop()
        icon.stop()

    def is_sensitivity(level):
        def check(item):
            return Config.SENSITIVITY == level
        return check

    def is_speech_on(item):
        return muter.speech and muter.speech.enabled

    menu = pystray.Menu(
        pystray.MenuItem(
            lambda text: muter.get_status(),
            None,
            enabled=False
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(
            lambda text: "Unmute" if muter.is_muted else "Mute",
            on_toggle
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Sensitivity", pystray.Menu(
            pystray.MenuItem("Low  (fewer triggers)", set_sensitivity("low"), checked=is_sensitivity("low"), radio=True),
            pystray.MenuItem("Medium (balanced)", set_sensitivity("medium"), checked=is_sensitivity("medium"), radio=True),
            pystray.MenuItem("High (aggressive)", set_sensitivity("high"), checked=is_sensitivity("high"), radio=True),
        )),
        pystray.MenuItem(
            lambda text: "Speech Detection (ON)" if is_speech_on(None) else "Speech Detection (OFF)",
            toggle_speech,
        ),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )

    icon = pystray.Icon("mlb_muter", icon_normal, "MLB Ad Muter", menu)

    def icon_updater():
        while muter.running:
            try:
                icon.icon = get_icon()
            except:
                pass
            time.sleep(1)

    threading.Thread(target=icon_updater, daemon=True).start()
    return icon


# ─────────────────────────────────────────────
#  Entry Point
# ─────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 55)
    print("  MLB.tv Ad Muter v2")
    print("  Volume analysis + speech keyword detection")
    print("  Right-click tray icon to adjust settings")
    print("=" * 55)

    apply_sensitivity("medium")

    # Load keywords from JSON (creates keywords.json if missing)
    log_fn = lambda msg: print(f"[{time.strftime('%H:%M:%S')}] {msg}")
    load_keywords(log_fn)

    # Initialize speech detector
    speech = SpeechDetector(log_fn=log_fn)
    if Config.SPEECH_ENABLED:
        speech.start()
    else:
        print("Speech detection disabled in config")

    # Initialize muter with speech reference
    muter = AdMuter(speech_detector=speech)

    # Run monitor in background thread
    monitor_thread = threading.Thread(target=muter.start, daemon=True)
    monitor_thread.start()

    # Tray on main thread
    tray = build_tray(muter)
    tray.run()