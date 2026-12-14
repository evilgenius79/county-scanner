"""Configuration loading (YAML -> dataclasses with defaults)."""
from __future__ import annotations

import dataclasses
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


@dataclass
class ServerCfg:
    host: str = "0.0.0.0"
    port: int = 8080
    site_name: str = "Scanner"
    site_subtitle: str = "Live public-safety radio"
    public_url: str = ""             # the address visitors use, e.g. https://scanner.example.org; written into
                                     # link previews, the sitemap, alerts and Facebook posts
    contact: str = ""                # how to reach the owner, shown on the privacy page ("the X page on Facebook")
    share_image: str = ""            # picture shown when a link is shared (1200x630 PNG); empty = the built-in one
    admin_token: str = ""            # empty disables admin endpoints
    # Optional second token for the ingest scripts: accepted only from loopback and only on the
    # announce / retranscribe routes. Empty = off (the scripts then need the full admin token).
    ingest_token: str = ""
    max_body_bytes: int = 65536      # larger request bodies get 413
    max_live_listeners: int = 50
    live_stream: bool = True         # serve live audio as an MP3 stream too (/live.mp3): plays with the phone locked
    live_stream_kbps: int = 48
    cors_origins: list[str] = field(default_factory=list)
    # only these peer networks may connect at all (tunnel host, LAN, Tailscale, localhost)
    allowed_networks: list[str] = field(default_factory=lambda: [
        "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"])
    trusted_proxies: list[str] = field(default_factory=lambda: ["127.0.0.1/32"])  # hosts whose CF-Connecting-IP is trusted
    rate_limit_per_sec: float = 15.0
    rate_limit_burst: int = 60
    max_ws_per_ip: int = 4
    # bot handling (applied only to public traffic arriving through the trusted proxy / Cloudflare)
    block_bots: bool = True              # 403 AI-crawler, SEO-scraper and generic HTTP-tool user-agents
    block_empty_user_agent: bool = True  # 403 requests with no User-Agent header (browsers always send one)
    log_bots: bool = True                # record identified bots (seen and blocked) for the admin view
    # 403 any visitor whose Cloudflare CF-IPCountry is in this list (ISO 3166-1 alpha-2, upper-case).
    # Applies to page loads AND the live-audio WebSocket. Empty = block nothing. Default blocks the
    # hosting-farm scraper sources seen in the admin map (China, Turkey, South Korea).
    block_countries: list[str] = field(default_factory=lambda: ["CN", "TR", "KR"])


@dataclass
class ScannerCfg:
    port: str = "auto"               # "COM5", "auto" (probe all ports with MDL), or "" to disable
    baud: int = 115200
    poll_interval: float = 0.15      # seconds between GLG polls
    rssi_every: int = 3              # send PWR every N GLG polls
    reconnect_delay: float = 5.0
    simulate: bool = False


@dataclass
class AudioCfg:
    device: str = ""                 # substring of input device name, integer index, or "" for default
    sample_rate: int = 16000         # capture rate; Whisper wants 16 kHz mono
    block_ms: int = 32               # capture block size (ms)
    gain: float = 1.0
    vad_threshold_db: float = -45.0  # fallback squelch when no serial data
    hang_time: float = 1.0           # seconds of silence/closed squelch that ends a transmission
    pre_roll: float = 0.35           # seconds of audio kept before the detected start
    min_duration: float = 0.7        # discard shorter clips
    max_duration: float = 180.0      # force-split very long transmissions


@dataclass
class RecordingCfg:
    dir: str = "recordings"
    format: str = "mp3"              # mp3 | opus | wav
    bitrate: str = "48k"
    keep_wav: bool = False
    ffmpeg: str = "ffmpeg"


@dataclass
class TranscriptionCfg:
    enabled: bool = True
    model: str = "large-v3-turbo"
    device: str = "cuda"             # cuda | cpu | auto
    compute_type: str = "float16"    # float16 | int8_float16 | int8
    cpu_fallback: bool = True
    language: str = "en"
    beam_size: int = 5
    vad_filter: bool = True
    enhance_audio: bool = False      # band-pass, tone removal and normalisation before Whisper (A/B: mixed)
    county_prompts: bool = False     # per-county road/town hint prompts (A/B: mixed, can leak on bad audio)
    initial_prompt: str = (
        "Police, fire and EMS dispatch radio traffic. Unit numbers, ten-codes, "
        "street names and plate numbers."
    )
    drop_silent: bool = True         # delete the clip + record when Whisper finds no speech in it
    min_avg_logprob: float = -1.2    # drop segments below this
    max_no_speech_prob: float = 0.75
    min_peak_db: float = -45.0       # a clip peaking below this (dBFS) is a dead input: skip Whisper
    keep_speech_seconds: float = 2.5  # detected speech needed to keep a clip whose text a guard removed
    max_backlog: int = 500           # clips waiting in RAM for transcription
    hallucination_phrases: list[str] = field(default_factory=lambda: [
        "thank you", "thanks for watching", "subtitles by", "you", "bye", "amara.org",
    ])


@dataclass
class SpectrumCfg:
    fft_size: int = 1024
    fps: int = 20
    max_freq: int = 5000             # Hz shown on the waterfall
    floor_db: float = -90.0
    ceil_db: float = -20.0


@dataclass
class DatabaseCfg:
    path: str = "data/scanner.db"


@dataclass
class HealthCfg:
    check_interval: float = 30.0     # seconds between health checks
    silent_peak_db: float = -50.0    # median clip peak below this = no audio reaching the recorder
    silent_clips: int = 20           # ...taken over this many recent scanner clips (normal ~ -3 dBFS, dead jack ~ -68)
    # source -> hours without a new clip before raising an alarm; sources not listed are not watched.
    # "scanner" covers the Uniden (sources scanner + vad): its longest quiet night so far is ~3.2 h.
    # Paused side feeds stay out until they are running again, e.g. {"scanner": 6, "sdr-air": 24}.
    stale_hours: dict = field(default_factory=lambda: {"scanner": 6.0})
    serial_down_minutes: float = 5.0  # scanner data link down this long
    stt_loading_minutes: float = 10.0  # transcriber still loading its model after this long
    site_notes: bool = True          # post an automatic note on the live page while a problem is active


@dataclass
class AICfg:
    """Claude API features (scanner_server/ai.py). Nothing is sent anywhere until `enabled` is true AND a
    key is present (here, or in the ANTHROPIC_API_KEY environment variable when api_key_from_env is true)."""
    enabled: bool = False
    api_key: str = ""                # never shown by any endpoint or log
    workspace_id: str = ""           # needed when the key is not tied to one workspace (wrkspc_...)
    api_key_from_env: bool = False   # true = take the key from the ANTHROPIC_API_KEY environment variable instead
    bulk_model: str = "claude-haiku-5-5"   # per-clip clean-up and incident grouping (hundreds of calls a day)
    smart_model: str = "claude-opus-5-5"   # daily summary and ask-the-archive (a handful of calls a day)
    daily_budget_usd: float = 5.0    # estimated spend per local day; when reached, AI work stops until midnight
    enrich: bool = True              # per clip: corrected transcript, call type, location, "unclear audio" flag
    skip_cb: bool = True             # leave CB chatter alone
    backfill_days: float = 1.0       # clips this far back that the Claude pass has not seen are worked through
                                     # whenever the queue is empty (survives restarts); raise it to do old history
    context_clips: int = 5           # earlier clips on the same channel given as context
    context_minutes: float = 10.0
    incidents: bool = True           # group related clips into incidents
    incident_every_minutes: float = 10.0
    incident_window_hours: float = 3.0    # an incident with no new clip for this long is closed
    summaries: bool = True           # "what happened today" text
    summary_every_hours: float = 3.0
    ask: bool = True                 # ask-the-archive
    ask_public: bool = True          # ...also for visitors (the /ask page), within the three limits below
    ask_public_model: str = "claude-sonnet-5-5"
    ask_public_daily_usd: float = 2.0     # visitor questions stop for the day at this estimated spend
    ask_public_per_hour: int = 6          # questions per visitor per hour
    summary_min_minutes: float = 60.0     # today's summary is rewritten this soon when new incidents have come in
    map_online_lookup: bool = True   # street addresses the local map data cannot place go to OpenStreetMap's search
    alert_min_severity: int = 3      # 0 routine .. 3 major; incidents at or above this raise an alert
    alert_ntfy_url: str = ""         # e.g. https://ntfy.sh/<your-private-topic>; empty = no push notifications
    alert_include_location: bool = True


@dataclass
class FacebookCfg:
    """Automatic posts to the site's Facebook Page (scanner_server/facebook.py). The Page itself is connected
    on the admin page; its token is kept in the database, not here."""
    enabled: bool = True
    graph_version: str = "v27.0"
    min_severity: int = 2            # the admin page can raise this to major only
    min_clips: int = 2               # a significant incident is posted once a second transmission confirms it
    max_age_minutes: int = 60        # never post an incident that started longer ago than this
    daily_hour: int = 7              # yesterday's summary is posted at or after this hour


@dataclass
class PushCfg:
    """Alerts to visitors' phones and browsers (scanner_server/push.py). Visitors opt in on the /alerts page."""
    enabled: bool = True
    min_severity: int = 2            # 2 significant, 3 major; each visitor can also ask for major only
    min_clips: int = 2               # a significant incident is announced once it has this many transmissions
                                     # (a major one goes out at once)
    max_age_minutes: float = 60.0    # an incident older than this when it qualifies is not announced
    contact: str = ""                # who the push services may contact about this sender: an https address or
                                     # mailto:you@example.org; empty = server.public_url
    max_subscribers: int = 5000


@dataclass
class AreaCfg:
    """The place the station covers. Everything is optional: with nothing set the site says "the local area",
    the map opens on the whole world and the AI gets no local hints."""
    name: str = ""                   # "Adams County"
    state: str = ""                  # "Ohio"
    main_town: str = ""              # where an address with no town named most likely is ("Springfield")
    lat: float = 0.0                 # centre of the map page
    lon: float = 0.0
    zoom: int = 10
    bbox: list = field(default_factory=list)   # south, west, north, east: what tools/fetch_osm_geo.py downloads
    geo_file: str = "data/osm/area_geo.json"   # where that download is kept
    towns: list = field(default_factory=list)  # offered on the alerts page: [name, lat, lon, radius_km] each
    radio_notes: str = ""            # local radio habits told to the AI (codes, how units and roads are named)
    agencies: dict = field(default_factory=dict)   # county name -> agency names, for the optional Whisper hints

    @property
    def label(self) -> str:
        return self.name or "the local area"

    @property
    def place(self) -> str:
        return ", ".join(x for x in (self.name, self.state) if x) or "the local area"


@dataclass
class Config:
    server: ServerCfg = field(default_factory=ServerCfg)
    area: AreaCfg = field(default_factory=AreaCfg)
    scanner: ScannerCfg = field(default_factory=ScannerCfg)
    audio: AudioCfg = field(default_factory=AudioCfg)
    recording: RecordingCfg = field(default_factory=RecordingCfg)
    transcription: TranscriptionCfg = field(default_factory=TranscriptionCfg)
    spectrum: SpectrumCfg = field(default_factory=SpectrumCfg)
    database: DatabaseCfg = field(default_factory=DatabaseCfg)
    health: HealthCfg = field(default_factory=HealthCfg)
    ai: AICfg = field(default_factory=AICfg)
    push: PushCfg = field(default_factory=PushCfg)
    facebook: FacebookCfg = field(default_factory=FacebookCfg)
    base_dir: Path = field(default_factory=Path.cwd)

    def resolve(self, p: str) -> Path:
        path = Path(p)
        return path if path.is_absolute() else self.base_dir / path


def _merge(dc: Any, data: dict[str, Any] | None) -> Any:
    if not data:
        return dc
    for f in dataclasses.fields(dc):
        if f.name in data and data[f.name] is not None:
            cur = getattr(dc, f.name)
            if dataclasses.is_dataclass(cur):
                _merge(cur, data[f.name])
            else:
                setattr(dc, f.name, type(cur)(data[f.name]) if not isinstance(cur, list) else list(data[f.name]))
    return dc


def load_config(path: str | os.PathLike | None) -> Config:
    cfg = Config()
    if path and Path(path).exists():
        with open(path, "r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        _merge(cfg, raw)
        cfg.base_dir = Path(path).resolve().parent
    return cfg
