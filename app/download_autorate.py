#!/usr/bin/env python3
# SPDX-License-Identifier: MIT-0
# https://github.com/kejoat/download-autorate
"""download-autorate: keep download clients just below what the internet line delivers right now.

Lines whose speed changes with the time of day or the radio conditions (LTE/5G, busy cable segments) make a fixed
speed limit useless: too high in the evening, wasteful at night. This controller measures the round-trip time to a
few public servers every TICK seconds. When downloads fill the line, queues build up and the delay rises above the
idle baseline; the controller then lowers the global limits of the download clients right away. While the
delay stays low and the clients use most of their limit, it raises the limits again, slowly near the
speed where the line last got congested. The result is a limit that follows the line and leaves headroom for
everything else in the household (video calls, games, browsing).

Clients: qBittorrent (download + upload limit, WebUI API) and SABnzbd (download limit, API).
Standard library only; all settings come from environment variables (see README.md).

Usage
  download_autorate.py                  run the controller loop
  download_autorate.py --check-clients  read-only: print rates and limits of every client as JSON
  download_autorate.py --probe N        measure the delay N times (no client access) and print it
  download_autorate.py --print-config   print the effective settings (secrets redacted)
  download_autorate.py --health         container health check (status file fresh?)
  --dry-run                             force DRY_RUN=1 for this run

Exit codes: 0 ok, 2 configuration error, 3 a client is not reachable or refused the login, 4 health check failed.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime as dt
import http.cookiejar
import json
import logging
import logging.handlers
import math
import os
import re
import signal
import socket
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field

MBIT = 125_000  # bytes per second in one Mbit/s
DEFAULT_REFLECTORS = "1.1.1.1:443,9.9.9.9:443,8.8.8.8:443"
EXIT_OK, EXIT_CONFIG, EXIT_CLIENT, EXIT_HEALTH = 0, 2, 3, 4
ALPHA_BASE_DOWN = 0.9  # baseline follows a lower RTT almost at once ...
AUTH_BACKOFF_START, AUTH_BACKOFF_MAX = 30.0, 600.0  # seconds between retries after refused credentials
USER_AGENT = "download-autorate"


# ------------------------------------------------------------------------------ configuration

class ConfigError(Exception):
    pass


def _env(name: str, default: str) -> str:
    value = os.environ.get(name, "").strip()
    return value if value else default


def _num(name: str, default: float, minimum: float = 0.0, maximum: float = math.inf) -> float:
    raw = _env(name, str(default))
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a number") from None
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name}={raw} must be between {minimum} and {maximum}")
    return value


def _int(name: str, default: int, minimum: int = 0) -> int:
    value = _num(name, default, minimum)
    if value != int(value):
        raise ConfigError(f"{name}={value} must be a whole number")
    return int(value)


def _bool(name: str, default: bool) -> bool:
    raw = _env(name, "1" if default else "0").lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name}={raw!r} must be 0 or 1")


def _secret(name: str) -> str:
    """NAME from the environment, or the content of the file named by NAME_FILE (Docker secrets style)."""
    value = os.environ.get(name, "").strip()
    if value:
        return value
    path = os.environ.get(name + "_FILE", "").strip()
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError as e:
        raise ConfigError(f"{name}_FILE: cannot read {path}: {e.strerror or e}") from None


def parse_reflectors(spec: str) -> list:
    out = []
    for part in filter(None, (p.strip() for p in spec.split(","))):
        host, _, port = part.rpartition(":")
        if not host or not port.isdigit():
            raise ConfigError(f"reflector {part!r} must look like HOST:PORT")
        out.append(part)
    if not out:
        raise ConfigError("REFLECTORS is empty")
    return out


@dataclass
class Config:
    dl_min_mbit: float = 10.0
    dl_max_mbit: float = 0.0
    dl_start_mbit: float = 0.0          # 0 = half of DL_MAX_MBIT
    ul_min_mbit: float = 1.0
    ul_max_mbit: float = 0.0            # 0 = leave the upload limit alone
    ul_start_mbit: float = 0.0
    tick: float = 1.0
    reflectors: list = field(default_factory=lambda: parse_reflectors(DEFAULT_REFLECTORS))
    probe_timeout: float = 1.5
    delay_threshold_ms: float = 30.0
    window_ticks: int = 4
    bloat_ticks: int = 2
    decrease_factor: float = 0.8
    decrease_hold: float = 3.0
    increase_delay: float = 10.0
    increase_fast: float = 1.04
    increase_slow: float = 1.005
    high_load: float = 0.75
    loaded_share: float = 0.25
    idle_mbit: float = 1.0
    alpha_base_up: float = 0.001
    alpha_base_up_idle: float = 0.01
    share_mix: float = 0.2
    min_change_pct: float = 3.0
    clients: list = field(default_factory=lambda: ["qbittorrent"])
    qbit_url: str = ""
    qbit_username: str = ""
    qbit_password: str = ""
    qbit_api_key: str = ""
    sab_url: str = ""
    sab_api_key: str = ""
    http_timeout: float = 5.0
    dry_run: bool = True
    restore_on_exit: bool = True
    log_every: int = 60
    status_file: str = "/tmp/download-autorate.status"
    state_dir: str = ""
    log_dir: str = ""
    log_max_bytes: int = 1_000_000
    log_backups: int = 5

    @property
    def dl_min(self) -> float:
        return self.dl_min_mbit * MBIT

    @property
    def dl_max(self) -> float:
        return self.dl_max_mbit * MBIT

    @property
    def ul_min(self) -> float:
        return self.ul_min_mbit * MBIT

    @property
    def ul_max(self) -> float:
        return self.ul_max_mbit * MBIT

    @property
    def idle(self) -> float:
        return self.idle_mbit * MBIT

    @classmethod
    def from_env(cls) -> "Config":
        log_dir = _env("LOG_DIR", "")
        clients = [c.strip().lower() for c in _env("CLIENTS", "qbittorrent").split(",") if c.strip()]
        cfg = cls(
            dl_min_mbit=_num("DL_MIN_MBIT", 10, 0.1),
            dl_max_mbit=_num("DL_MAX_MBIT", 0),
            dl_start_mbit=_num("DL_START_MBIT", 0),
            ul_min_mbit=_num("UL_MIN_MBIT", 1, 0.1),
            ul_max_mbit=_num("UL_MAX_MBIT", 0),
            ul_start_mbit=_num("UL_START_MBIT", 0),
            tick=_num("TICK", 1.0, 0.2, 10),
            reflectors=parse_reflectors(_env("REFLECTORS", DEFAULT_REFLECTORS)),
            probe_timeout=_num("PROBE_TIMEOUT", 1.5, 0.2, 10),
            delay_threshold_ms=_num("DELAY_THRESHOLD_MS", 30, 1),
            window_ticks=_int("WINDOW_TICKS", 4, 1),
            bloat_ticks=_int("BLOAT_TICKS", 2, 1),
            decrease_factor=_num("DECREASE_FACTOR", 0.8, 0.1, 0.99),
            decrease_hold=_num("DECREASE_HOLD", 3),
            increase_delay=_num("INCREASE_DELAY", 10),
            increase_fast=_num("INCREASE_FAST", 1.04, 1.0, 2.0),
            increase_slow=_num("INCREASE_SLOW", 1.005, 1.0, 2.0),
            high_load=_num("HIGH_LOAD", 0.75, 0.1, 1.0),
            loaded_share=_num("LOADED_SHARE", 0.25, 0.0, 1.0),
            idle_mbit=_num("IDLE_MBIT", 1.0, 0.01),
            alpha_base_up=_num("ALPHA_BASE_UP", 0.001, 0.0, 1.0),
            alpha_base_up_idle=_num("ALPHA_BASE_UP_IDLE", 0.01, 0.0, 1.0),
            share_mix=_num("SHARE_MIX", 0.2, 0.0, 1.0),
            min_change_pct=_num("MIN_CHANGE_PCT", 3, 0, 50),
            clients=clients,
            qbit_url=_env("QBIT_URL", ""),
            qbit_username=_env("QBIT_USERNAME", ""),
            qbit_password=_secret("QBIT_PASSWORD"),
            qbit_api_key=_secret("QBIT_API_KEY"),
            sab_url=_env("SAB_URL", ""),
            sab_api_key=_secret("SAB_API_KEY"),
            http_timeout=_num("HTTP_TIMEOUT", 5, 0.5, 60),
            dry_run=_bool("DRY_RUN", True),
            restore_on_exit=_bool("RESTORE_ON_EXIT", True),
            log_every=_int("LOG_EVERY", 60, 0),
            status_file=_env("STATUS_FILE", "/tmp/download-autorate.status"),
            state_dir=_env("STATE_DIR", log_dir),
            log_dir=log_dir,
            log_max_bytes=_int("LOG_MAX_BYTES", 1_000_000, 10_000),
            log_backups=_int("LOG_BACKUPS", 5, 1),
        )
        cfg.validate()
        return cfg

    def validate(self) -> None:
        if self.dl_max_mbit <= 0:
            raise ConfigError("DL_MAX_MBIT is required: the best download speed the line ever reaches, in Mbit/s")
        if self.dl_min_mbit >= self.dl_max_mbit:
            raise ConfigError("DL_MIN_MBIT must be smaller than DL_MAX_MBIT")
        if self.ul_max_mbit and self.ul_min_mbit >= self.ul_max_mbit:
            raise ConfigError("UL_MIN_MBIT must be smaller than UL_MAX_MBIT (or UL_MAX_MBIT 0 to leave upload alone)")
        if self.bloat_ticks > self.window_ticks:
            raise ConfigError("BLOAT_TICKS must not be larger than WINDOW_TICKS")
        if not self.clients:
            raise ConfigError("CLIENTS is empty")
        for name in self.clients:
            if name not in ("qbittorrent", "sabnzbd"):
                raise ConfigError(f"unknown client {name!r} in CLIENTS (qbittorrent, sabnzbd)")
        if "qbittorrent" in self.clients and not self.qbit_url:
            raise ConfigError("QBIT_URL is required for client qbittorrent")
        if "sabnzbd" in self.clients and not (self.sab_url and self.sab_api_key):
            raise ConfigError("SAB_URL and SAB_API_KEY are required for client sabnzbd")


# ------------------------------------------------------------------------------ logging

LOG_FILE_NAME = "download-autorate.log"
STATE_FILE_NAME = "download-autorate.state.json"
_file_log: logging.Logger | None = None


def log(event: str, level: str = "info", **fields) -> None:
    """One JSON object per line on stdout (container log) and, if LOG_DIR is set, in a rotating file."""
    rec = {"ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "level": level, "event": event}
    rec.update(fields)
    line = json.dumps(rec, ensure_ascii=False, default=str)
    print(line, flush=True)
    if _file_log is not None:
        _file_log.info(line)


def setup_file_log(cfg: Config) -> str | None:
    global _file_log
    if not cfg.log_dir:
        return None
    path = os.path.join(cfg.log_dir, LOG_FILE_NAME)
    try:
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=cfg.log_max_bytes, backupCount=cfg.log_backups, encoding="utf-8")
    except OSError as e:
        return f"cannot write {path}: {e.strerror or e}"
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("download-autorate")
    logger.handlers[:] = [handler]
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logging.raiseExceptions = False
    _file_log = logger
    return None


def mbit(bps: float | None) -> float | None:
    return None if bps is None else round(bps / MBIT, 1)


def same_limit(a: float, b: float) -> bool:
    """Two limits in bytes/s are the same within client rounding (SABnzbd works in KiB/s): 2 KiB/s or 1 %."""
    return abs(a - b) <= max(2048.0, 0.01 * max(a, b))


# ------------------------------------------------------------------------------ delay measurement

def tcp_rtt(target: str, timeout: float) -> tuple:
    """Time a TCP handshake to HOST:PORT. Returns ("ok", ms), ("timeout", ms) or ("error", detail).

    The SYN travels the upload queue and the SYN-ACK the download queue, so a full line in either
    direction shows up as extra delay. No ICMP, so the container needs no NET_RAW capability."""
    host, _, port = target.rpartition(":")
    start = time.monotonic()
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            pass
    except (socket.timeout, TimeoutError):
        return "timeout", timeout * 1000.0
    except OSError as e:
        return "error", f"{type(e).__name__}: {e}"[:100]
    return "ok", (time.monotonic() - start) * 1000.0


class Reflectors:
    def __init__(self, targets: list, timeout: float, probe=tcp_rtt):
        self.targets = targets
        self.timeout = timeout
        self.probe = probe
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=len(targets))

    def measure(self) -> dict:
        futures = {t: self.pool.submit(self.probe, t, self.timeout) for t in self.targets}
        return {t: f.result() for t, f in futures.items()}


class DelayMonitor:
    """Per-reflector RTT baseline and the current extra delay (median over the reflectors)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.base: dict = {}

    def update(self, results: dict, idle: bool) -> float | None:
        """Feed one round of results. Returns the median extra delay in ms, or None if no reflector answered."""
        deltas, answered = [], 0
        alpha_up = self.cfg.alpha_base_up_idle if idle else self.cfg.alpha_base_up
        for target, (status, value) in results.items():
            if status == "ok":
                answered += 1
                base = self.base.get(target)
                if base is None:
                    self.base[target] = value
                    deltas.append(0.0)
                    continue
                delta = value - base
                deltas.append(delta)
                if delta < 0:
                    self.base[target] = base + ALPHA_BASE_DOWN * delta
                else:
                    # Upward steps are capped at the threshold: a burst of 400 ms spikes from other traffic
                    # must not drag the baseline up (that would hide our own congestion for a while), while a
                    # real permanent change (new route) is still learned within minutes.
                    self.base[target] = base + alpha_up * min(delta, self.cfg.delay_threshold_ms)
            elif status == "timeout":
                deltas.append(value)  # a lost handshake counts as a large delay
        if answered == 0:
            return None
        return statistics.median(deltas)


# ------------------------------------------------------------------------------ download clients

class ClientError(Exception):
    pass


class ClientAuthError(ClientError):
    """The client answered but refused the credentials."""


def http_detail(e: urllib.error.HTTPError) -> str:
    """Status plus the start of the answer's text: clients explain a 403 there (wrong key, IP banned, ...)."""
    try:
        text = e.read(400).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - the body is only a hint
        text = ""
    text = " ".join(re.sub(r"<[^>]+>", " ", text).split())[:160]
    return f"HTTP {e.code}" + (f" ({text})" if text else "")


def credential_hint(value: str, prefix: str = "", length: int = 0, hexdigits: bool = False) -> str:
    """Describe a key's shape without showing it, to catch placeholders and copy/paste accidents."""
    if not value:
        return "not set"
    if value.startswith("<") or any(ch.isspace() for ch in value):
        return "looks like a placeholder or contains spaces"
    problems = []
    if prefix and not value.startswith(prefix):
        problems.append(f"does not start with {prefix}")
    if length and len(value) != length:
        problems.append(f"{len(value)} characters, expected {length}")
    if hexdigits and not all(ch in "0123456789abcdefABCDEF" for ch in value):
        problems.append("not hexadecimal")
    return "set, " + ("; ".join(problems) if problems else "format looks right")


@dataclass
class Sample:
    dl: float                 # current download rate, bytes/s
    ul: float                 # current upload rate, bytes/s
    dl_limit: float           # current download limit, bytes/s (0 = none)
    ul_limit: float           # current upload limit, bytes/s (0 = none)
    override: bool = False    # the user switched the client to its own slow mode: hands off
    restore: str = ""         # client-specific value to restore the original limits


class QBittorrent:
    """qBittorrent WebUI API v2: global limits in bytes/s, 0 = unlimited."""

    name = "qbittorrent"
    uploads = True

    def __init__(self, url: str, username: str = "", password: str = "", api_key: str = "", timeout: float = 5.0,
                 opener=None):
        self.base = url.rstrip("/")
        self.username, self.password, self.api_key = username, password, api_key
        self.timeout = timeout
        self.opener = opener or urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        # Referer = scheme://host:port, which satisfies the WebUI's CSRF check.
        self.headers = {"Referer": self.base, "User-Agent": USER_AGENT}
        if api_key:
            self.headers["Authorization"] = f"Bearer {api_key}"
        self.logged_in = False

    def login(self) -> None:
        body = urllib.parse.urlencode({"username": self.username, "password": self.password}).encode()
        req = urllib.request.Request(self.base + "/api/v2/auth/login", data=body, headers=self.headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8", "replace").strip()
        except urllib.error.HTTPError as e:
            raise ClientAuthError(f"qbittorrent login refused: {http_detail(e)}") from None
        except (urllib.error.URLError, OSError) as e:
            raise ClientError(f"qbittorrent not reachable: {getattr(e, 'reason', e)}") from None
        if text == "Fails.":  # qBittorrent before 5.2 answers 200 + "Fails." on a wrong password
            raise ClientAuthError("qbittorrent login refused (wrong username/password)")
        self.logged_in = True

    def _call(self, path: str, data: dict | None = None, retry: bool = True) -> str:
        if self.username and not self.api_key and not self.logged_in:
            self.login()
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        req = urllib.request.Request(f"{self.base}/api/v2/{path}", data=body, headers=self.headers)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                if retry and self.username and not self.api_key:  # session expired: log in again once
                    self.logged_in = False
                    return self._call(path, data, retry=False)
                hint = "check QBIT_API_KEY" if self.api_key else "set QBIT_API_KEY or QBIT_USERNAME/QBIT_PASSWORD"
                raise ClientAuthError(f"qbittorrent {path}: {http_detail(e)}: {hint}") from None
            raise ClientError(f"qbittorrent {path}: {http_detail(e)}") from None
        except (urllib.error.URLError, OSError) as e:
            raise ClientError(f"qbittorrent {path}: {getattr(e, 'reason', e)}") from None

    def read(self) -> Sample:
        try:
            info = json.loads(self._call("transfer/info"))
            alt = self._call("transfer/speedLimitsMode").strip() == "1"
            dl_limit, ul_limit = float(info["dl_rate_limit"]), float(info["up_rate_limit"])
            return Sample(dl=float(info["dl_info_speed"]), ul=float(info["up_info_speed"]),
                          dl_limit=dl_limit, ul_limit=ul_limit, override=alt,
                          restore=f"{int(dl_limit)},{int(ul_limit)}")
        except (ValueError, KeyError, TypeError) as e:
            raise ClientError(f"qbittorrent transfer/info: unexpected answer ({e})") from None

    def set(self, dl: float | None = None, ul: float | None = None) -> None:
        if dl is not None:
            self._call("transfer/setDownloadLimit", {"limit": int(dl)})
        if ul is not None:
            self._call("transfer/setUploadLimit", {"limit": int(ul)})

    def restore(self, token: str) -> None:
        dl, ul = (int(x) for x in token.split(","))
        self.set(dl, ul)


class Sabnzbd:
    """SABnzbd API: download limit only (Usenet does not upload)."""

    name = "sabnzbd"
    uploads = False

    def __init__(self, url: str, api_key: str, timeout: float = 5.0, opener=None):
        self.base = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.opener = opener or urllib.request.build_opener()

    def _call(self, params: dict) -> dict:
        query = urllib.parse.urlencode(dict(params, output="json", apikey=self.api_key))
        req = urllib.request.Request(f"{self.base}/api?{query}", headers={"User-Agent": USER_AGENT})
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            cls = ClientAuthError if e.code in (401, 403) else ClientError
            raise cls(f"sabnzbd mode={params.get('mode')}: {http_detail(e)}") from None
        except (urllib.error.URLError, OSError) as e:
            raise ClientError(f"sabnzbd mode={params.get('mode')}: {getattr(e, 'reason', e)}") from None
        except ValueError:
            raise ClientError(f"sabnzbd mode={params.get('mode')}: answer is not JSON") from None
        if isinstance(data, dict) and data.get("error"):
            cls = ClientAuthError if "key" in str(data["error"]).lower() else ClientError
            raise cls(f"sabnzbd mode={params.get('mode')}: {data['error']} (needs the full API key, "
                      "not the NZB key)")
        return data

    def read(self) -> Sample:
        try:
            q = self._call({"mode": "queue", "limit": "1"})["queue"]
            dl = float(q.get("kbpersec") or 0) * 1024
            limit = float(q.get("speedlimit_abs") or 0)
            pct = str(q.get("speedlimit", "")).strip()
        except (ValueError, KeyError, TypeError) as e:
            raise ClientError(f"sabnzbd queue: unexpected answer ({e})") from None
        unlimited = limit <= 0 or pct in ("", "0", "100")
        return Sample(dl=dl, ul=0.0, dl_limit=0.0 if unlimited else limit, ul_limit=0.0,
                      restore="0" if unlimited else self.value(limit))

    @staticmethod
    def value(bps: float) -> str:
        """SABnzbd speedlimit value: "0" = no limit, otherwise KiB/s with a K suffix ("1–100" alone = percent)."""
        return "0" if bps <= 0 else f"{max(1, round(bps / 1024))}K"

    def set(self, dl: float | None = None, ul: float | None = None) -> None:
        if dl is not None:
            self._call({"mode": "config", "name": "speedlimit", "value": self.value(dl)})

    def restore(self, token: str) -> None:
        self._call({"mode": "config", "name": "speedlimit", "value": token or "0"})


def make_clients(cfg: Config) -> list:
    out = []
    for name in cfg.clients:
        if name == "qbittorrent":
            out.append(QBittorrent(cfg.qbit_url, cfg.qbit_username, cfg.qbit_password, cfg.qbit_api_key,
                                   cfg.http_timeout))
        elif name == "sabnzbd":
            out.append(Sabnzbd(cfg.sab_url, cfg.sab_api_key, cfg.http_timeout))
    return out


# ------------------------------------------------------------------------------ controller

@dataclass
class Direction:
    name: str
    lo: float
    hi: float
    limit: float
    ceiling: float | None = None  # achieved rate when the line last got congested

    def decrease(self, achieved: float, factor: float) -> bool:
        before = self.limit
        self.ceiling = achieved
        self.limit = max(self.lo, min(self.limit, achieved) * factor)
        return self.limit != before

    def increase(self, fast: float, slow: float) -> bool:
        if self.ceiling is not None and self.limit > 1.1 * self.ceiling:
            self.ceiling = None  # well past the old congestion point without trouble: the line got better
        near = self.ceiling is not None and self.limit >= 0.9 * self.ceiling
        before = self.limit
        self.limit = min(self.hi, self.limit * (slow if near else fast))
        return self.limit != before


def allocate(total: float, rates: dict, idle: float, mix: float) -> dict:
    """Split one global limit between clients. Idle clients get the whole limit (so they can start at once);
    active clients share it in proportion to their current rate, blended with an equal split (mix) so a
    client that is held back can grow over time."""
    active = {n: r for n, r in rates.items() if r >= idle}
    out = {n: total for n in rates}
    if len(active) <= 1:
        return out
    s = sum(active.values())
    for n, r in active.items():
        out[n] = total * ((1 - mix) * r / s + mix / len(active))
    return out


class Controller:
    def __init__(self, cfg: Config, clients: list, reflectors, clock=time.monotonic, sleep=time.sleep):
        self.cfg = cfg
        self.clients = clients
        self.reflectors = reflectors
        self.clock = clock
        self.sleep = sleep
        self.delay = DelayMonitor(cfg)
        self.dl = Direction("download", cfg.dl_min, cfg.dl_max,
                            cfg.dl_start_mbit * MBIT if cfg.dl_start_mbit else max(cfg.dl_min, cfg.dl_max / 2))
        self.ul = None
        if cfg.ul_max_mbit:
            self.ul = Direction("upload", cfg.ul_min, cfg.ul_max,
                                cfg.ul_start_mbit * MBIT if cfg.ul_start_mbit else max(cfg.ul_min, cfg.ul_max / 2))
        self.window = collections.deque(maxlen=cfg.window_ticks)
        self.last_decrease = -math.inf
        self.applied: dict = {}       # client -> (dl, ul) last sent
        self.seen: dict = {}          # client -> (dl_limit, ul_limit) the client reported last tick
        self.originals: dict = {}     # client -> Sample.restore token
        self.client_state: dict = {}  # client -> "ok" | error text (log only on change)
        self.backoff: dict = {}       # client -> (no request before, current wait) after refused credentials
        self.override = False
        self.state = "starting"
        self.last_delta = None
        self.state_path = os.path.join(cfg.state_dir, STATE_FILE_NAME) if cfg.state_dir else ""
        self._load_state()
        self._reset_stats()

    # -- persistent originals (survive a hard kill, so a restart never adopts our own throttled limits)
    def _load_state(self) -> None:
        if not self.state_path:
            return
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if data.get("dirty"):
            self.originals = dict(data.get("originals", {}))
            log("originals_loaded", originals=self.originals, note="previous run did not restore; using its originals")

    def _save_state(self, dirty: bool) -> None:
        if not self.state_path:
            return
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"dirty": dirty, "originals": self.originals}, fh)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log("state_not_saved", "warning", reason=f"{e.strerror or e}")

    # -- statistics for the periodic summary
    def _reset_stats(self) -> None:
        self.stats = {"ticks": 0, "bloated": 0, "bloated_while_idle": 0, "no_measurement": 0, "decreases": 0, "increases": 0,
                      "delta_max": None, "deltas": collections.deque(maxlen=3600), "dl": 0.0, "ul": 0.0, "sets": 0,
                      "external": 0}
        self.stats_since = self.clock()

    def _note_client(self, name: str, problem: str | None) -> None:
        new = problem or "ok"
        if self.client_state.get(name) != new:
            if problem:
                log("client_error", "warning", client=name, reason=problem)
            elif name in self.client_state:
                log("client_ok", client=name)
            self.client_state[name] = new

    def read_clients(self) -> dict:
        samples = {}
        now = self.clock()
        for c in self.clients:
            until, wait = self.backoff.get(c.name, (0.0, 0.0))
            if now < until:
                continue
            try:
                s = c.read()
            except ClientAuthError as e:
                # Refused credentials: wait before asking again (30 s doubling up to 10 min). Retrying every tick
                # would get the container's IP banned by qBittorrent after a few failures.
                wait = min(AUTH_BACKOFF_MAX, wait * 2 if wait else AUTH_BACKOFF_START)
                self.backoff[c.name] = (now + wait, wait)
                self._note_client(c.name, f"{e} (next try in {wait:.0f} s, then less often)")
                continue
            except ClientError as e:
                self._note_client(c.name, str(e))
                continue
            self.backoff.pop(c.name, None)
            self._note_client(c.name, None)
            samples[c.name] = s
            if c.name not in self.originals and not s.override:
                self.originals[c.name] = s.restore
                log("originals", client=c.name, dl_limit_mbit=mbit(s.dl_limit), ul_limit_mbit=mbit(s.ul_limit))
                if not self.cfg.dry_run:
                    self._save_state(dirty=True)
        return samples

    # -- one tick
    def tick(self) -> str:
        cfg = self.cfg
        results = self.reflectors.measure()
        samples = self.read_clients()
        total_dl = sum(s.dl for s in samples.values())
        total_ul = sum(s.ul for s in samples.values()) if self.ul else 0.0
        idle = total_dl < cfg.idle and total_ul < cfg.idle
        delta = self.delay.update(results, idle)
        self.last_delta = delta

        st = self.stats
        st["ticks"] += 1
        st["dl"] += total_dl
        st["ul"] += total_ul
        if delta is None:
            st["no_measurement"] += 1
            self.window.clear()
            self.state = "no_measurement"
            return self.state
        st["deltas"].append(delta)
        st["delta_max"] = delta if st["delta_max"] is None else max(st["delta_max"], delta)
        bloated = delta > cfg.delay_threshold_ms
        st["bloated"] += bloated
        st["bloated_while_idle"] += bloated and idle  # someone else fills the line
        self.window.append(bloated)

        override = any(s.override for s in samples.values())
        if override != self.override:
            log("override_on" if override else "override_off",
                note="alternative speed limits active in the client: hands off" if override else "resuming control")
            self.override = override
        if override:
            self.state = "override"
            return self.state
        if not samples:
            self.state = "no_clients"
            return self.state

        now = self.clock()
        self.state = "steady"
        if sum(self.window) >= cfg.bloat_ticks and now - self.last_decrease >= cfg.decrease_hold:
            changed = []
            for d, achieved in self._cut_candidates(total_dl, total_ul):
                before = d.limit
                if d.decrease(achieved, cfg.decrease_factor):
                    changed.append({"dir": d.name, "from_mbit": mbit(before), "to_mbit": mbit(d.limit),
                                    "achieved_mbit": mbit(achieved)})
            self.last_decrease = now
            if changed:
                st["decreases"] += 1
                self.state = "decrease"
                log("decrease", delay_ms=round(delta, 1), changes=changed, dry_run=cfg.dry_run)
            else:
                self.state = "bloat_not_ours"
        elif not any(self.window) and now - self.last_decrease >= cfg.increase_delay:
            for d, achieved in ((self.dl, total_dl), (self.ul, total_ul)):
                if d is not None and achieved >= cfg.high_load * d.limit and d.increase(cfg.increase_fast,
                                                                                         cfg.increase_slow):
                    st["increases"] += 1
                    self.state = "increase"
        self.apply(samples)
        return self.state

    def _cut_candidates(self, total_dl: float, total_ul: float) -> list:
        """Directions to cut on congestion: the one using the largest share of its maximum (most likely the
        cause), plus the other only if it carries at least LOADED_SHARE of its maximum. A trickle of seeding
        upload next to a big download must not lose its limit."""
        active = [(d, a) for d, a in ((self.dl, total_dl), (self.ul, total_ul)) if d is not None and a >= self.cfg.idle]
        if not active:
            return []
        top = max(active, key=lambda x: x[1] / x[0].hi)[0]
        return [(d, a) for d, a in active if d is top or a >= self.cfg.loaded_share * d.hi]

    def _due(self, name: str, idx: int, value: float | None) -> bool:
        """Send a limit only if it changed noticeably (fewer API calls and config writes in the client),
        but always when it reaches a bound, so the client never stays a few percent off its min/max."""
        if value is None:
            return False
        prev = self.applied.get(name, (None, None))[idx]
        if prev is None:
            return True
        d = self.dl if idx == 0 else self.ul
        if value != prev and d is not None and value in (d.lo, d.hi):
            return True
        return abs(value - prev) > self.cfg.min_change_pct / 100 * prev

    def _check_external(self, name: str, sample: Sample) -> None:
        """Forget what we sent when the client's own limit changed to something we did not send (a scheduler
        entry in the client, a click in its UI, another tool), so apply() sends our value again at once.
        Only a *change* of the reported limit counts: a client that always reports a slightly different
        value than it was given (rounding, percent display) triggers at most one extra send, not a loop."""
        now = (sample.dl_limit, sample.ul_limit)
        before = self.seen.get(name)
        self.seen[name] = now
        sent = self.applied.get(name)
        if before is None or sent is None:
            return
        for idx, direction in ((0, "download"), (1, "upload")):
            if sent[idx] is None or same_limit(now[idx], before[idx]) or same_limit(now[idx], sent[idx]):
                continue
            log("external_change", client=name, direction=direction, sent_mbit=mbit(sent[idx]),
                client_mbit=mbit(now[idx]) if now[idx] else "unlimited",
                note="limit changed outside download-autorate (client scheduler or UI): setting ours again")
            self.stats["external"] += 1
            self.applied[name] = (None, sent[1]) if idx == 0 else (sent[0], None)
            sent = self.applied[name]

    def apply(self, samples: dict) -> None:
        dl_alloc = allocate(self.dl.limit, {n: s.dl for n, s in samples.items()}, self.cfg.idle, self.cfg.share_mix)
        uploaders = {c.name for c in self.clients if c.uploads}
        ul_alloc = {}
        if self.ul is not None:
            ul_alloc = allocate(self.ul.limit, {n: s.ul for n, s in samples.items() if n in uploaders},
                                self.cfg.idle, self.cfg.share_mix)
        for c in self.clients:
            if c.name not in samples:
                continue
            self._check_external(c.name, samples[c.name])
            dl, ul = dl_alloc.get(c.name), ul_alloc.get(c.name)
            dl = dl if self._due(c.name, 0, dl) else None
            ul = ul if self._due(c.name, 1, ul) else None
            if dl is None and ul is None:
                continue
            prev = self.applied.get(c.name, (None, None))
            self.applied[c.name] = (dl if dl is not None else prev[0], ul if ul is not None else prev[1])
            self.stats["sets"] += 1
            if self.cfg.dry_run:
                continue
            try:
                c.set(dl, ul)
            except ClientError as e:
                self.applied.pop(c.name, None)  # unknown state: send again next time
                self._note_client(c.name, f"set failed: {e}")

    def restore(self) -> None:
        if self.cfg.dry_run or not self.cfg.restore_on_exit:
            return
        ok = True
        for c in self.clients:
            token = self.originals.get(c.name)
            if token is None:
                continue
            try:
                c.restore(token)
                log("restored", client=c.name, value=token)
            except ClientError as e:
                ok = False
                log("restore_failed", "error", client=c.name, reason=str(e))
        if ok:
            self._save_state(dirty=False)

    # -- reporting
    def summary(self) -> None:
        st = self.stats
        n = max(1, st["ticks"])
        deltas = st["deltas"]
        log("summary", seconds=round(self.clock() - self.stats_since), ticks=st["ticks"],
            dl_mbit=mbit(st["dl"] / n), ul_mbit=mbit(st["ul"] / n) if self.ul else None,
            dl_limit_mbit=mbit(self.dl.limit), ul_limit_mbit=mbit(self.ul.limit) if self.ul else None,
            dl_ceiling_mbit=mbit(self.dl.ceiling), delay_ms_median=round(statistics.median(deltas), 1) if deltas else None,
            delay_ms_max=round(st["delta_max"], 1) if st["delta_max"] is not None else None,
            bloated_ticks=st["bloated"], bloated_while_idle=st["bloated_while_idle"],
            no_measurement=st["no_measurement"], decreases=st["decreases"],
            increases=st["increases"], sets=st["sets"], external_changes=st["external"], state=self.state, dry_run=self.cfg.dry_run,
            baseline_ms={t: round(b, 1) for t, b in self.delay.base.items()})
        self._reset_stats()

    def write_status(self) -> None:
        data = {"ts": time.time(), "state": self.state, "dl_limit_mbit": mbit(self.dl.limit),
                "ul_limit_mbit": mbit(self.ul.limit) if self.ul else None,
                "delay_ms": None if self.last_delta is None else round(self.last_delta, 1),
                "dry_run": self.cfg.dry_run, "tick": self.cfg.tick, "clients": self.client_state}
        try:
            tmp = self.cfg.status_file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, self.cfg.status_file)
        except OSError:
            pass

    def run(self) -> None:
        log("start", config=redacted_config(self.cfg))
        try:
            while True:
                started = self.clock()
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001 - the loop must survive anything
                    log("tick_failed", "error", reason=f"{type(e).__name__}: {e}")
                self.write_status()
                if self.cfg.log_every and self.clock() - self.stats_since >= self.cfg.log_every:
                    self.summary()
                self.sleep(max(0.05, self.cfg.tick - (self.clock() - started)))
        finally:
            self.restore()
            log("stop")


# ------------------------------------------------------------------------------ CLI

def redacted_config(cfg: Config) -> dict:
    data = asdict(cfg)
    for key in ("qbit_password", "qbit_api_key", "sab_api_key"):
        data[key] = "set" if data[key] else ""
    return data


def health(cfg: Config) -> int:
    try:
        with open(cfg.status_file, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return EXIT_HEALTH
    # one tick can take the probe timeout plus a few HTTP timeouts when a client hangs
    max_age = max(60.0, 10 * cfg.tick + cfg.probe_timeout + 4 * len(cfg.clients) * cfg.http_timeout)
    return EXIT_OK if time.time() - float(data.get("ts", 0)) < max_age else EXIT_HEALTH


def credential_hints(cfg: Config, name: str) -> dict:
    if name == "qbittorrent":
        if cfg.qbit_api_key:
            return {"api_key": credential_hint(cfg.qbit_api_key, prefix="qbt_", length=32)}
        if cfg.qbit_username:
            return {"username": "set", "password": "set" if cfg.qbit_password else "not set"}
        return {"credentials": "none (works only if the WebUI bypasses authentication for this container)"}
    # SABnzbd keys are 32 characters; not always hex digits (a working key failed a hex check on 5.1.3)
    return {"api_key": credential_hint(cfg.sab_api_key, length=32)}


def check_clients(cfg: Config) -> int:
    rc, out = EXIT_OK, {}
    for c in make_clients(cfg):
        out[c.name] = credential_hints(cfg, c.name)
        try:
            s = c.read()
            out[c.name].update(dl_mbit=mbit(s.dl), ul_mbit=mbit(s.ul), dl_limit_mbit=mbit(s.dl_limit),
                               ul_limit_mbit=mbit(s.ul_limit), alternative_limits_on=s.override,
                               restore_value=s.restore)
        except ClientError as e:
            out[c.name]["error"] = str(e)
            rc = EXIT_CLIENT
    print(json.dumps(out, indent=2))
    return rc


def probe(cfg: Config, rounds: int) -> int:
    refl = Reflectors(cfg.reflectors, cfg.probe_timeout)
    mon = DelayMonitor(cfg)
    for i in range(rounds):
        started = time.monotonic()
        res = refl.measure()
        delta = mon.update(res, idle=True)
        rtts = {t: round(v, 1) if s == "ok" else (s if s == "timeout" else v) for t, (s, v) in res.items()}
        print(json.dumps({"round": i + 1, "delay_ms": None if delta is None else round(delta, 1), "rtt_ms": rtts,
                          "baseline_ms": {t: round(b, 1) for t, b in mon.base.items()}}), flush=True)
        time.sleep(max(0.05, cfg.tick - (time.monotonic() - started)))
    return EXIT_OK


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description="Keep download clients below what the internet line delivers.")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--check-clients", action="store_true", help="read-only: print the clients' rates and limits")
    group.add_argument("--probe", type=int, metavar="N", help="measure the delay N times and print it")
    group.add_argument("--print-config", action="store_true", help="print the effective settings")
    group.add_argument("--health", action="store_true", help="container health check")
    ap.add_argument("--dry-run", action="store_true", help="force DRY_RUN=1")
    args = ap.parse_args(argv)

    try:
        cfg = Config.from_env()
    except ConfigError as e:
        log("config_error", "error", reason=str(e))
        return EXIT_CONFIG
    if args.dry_run:
        cfg.dry_run = True
    if args.health:
        return health(cfg)
    if args.print_config:
        print(json.dumps(redacted_config(cfg), indent=2))
        return EXIT_OK
    if args.check_clients:
        return check_clients(cfg)
    if args.probe:
        return probe(cfg, args.probe)

    problem = setup_file_log(cfg)
    if problem:
        log("log_file_disabled", "warning", reason=problem)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # docker stop: leave through finally → restore
    ctl = Controller(cfg, make_clients(cfg), Reflectors(cfg.reflectors, cfg.probe_timeout))
    try:
        ctl.run()
    except KeyboardInterrupt:
        pass
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
