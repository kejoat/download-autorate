# download-autorate

<img src="assets/icon.svg" alt="" width="96" align="right">

Keeps your download clients (qBittorrent, SABnzbd) just below what your internet line delivers **right now**, so
big downloads never make video calls, games or browsing slow for everyone else.

Why: a fixed speed limit only works on a line with a fixed speed. LTE/5G, busy cable segments and shared
lines deliver less in the evening and more at night. A limit set for the good hours does nothing in the bad
ones; a limit set for the bad hours wastes the good ones. download-autorate measures the line every second and
moves the clients' limits along with it.

- Reacts within 2–3 seconds when the line gets congested, and probes upward again slowly.
- Works with any router: it only talks to the download clients' own web APIs.
- Python standard library only, one process, about 15–25 MB RAM.
- Runs on the official `python:3.13-alpine` image: no build, no extra packages, read-only, non-root, no capabilities,
  no open ports. No ICMP: the delay is measured with TCP handshakes, so the container needs no `NET_RAW`.
- Puts the original limits back when it stops, and keeps them in a file so a crash never leaves them changed for good.
- Starts in dry-run mode: it only logs what it would set.

## How it works

```text
every TICK (1 s):
  time a TCP handshake to a few public servers (1.1.1.1:443, 9.9.9.9:443, 8.8.8.8:443)
  extra delay = median over the servers of (handshake time − that server's idle baseline)
  read every client's current download/upload rate
  ├─ extra delay > DELAY_THRESHOLD_MS in BLOAT_TICKS of the last WINDOW_TICKS ticks:
  │     the line is congested → limit = min(limit, achieved rate) × DECREASE_FACTOR
  │     (for the direction using the larger share of its maximum, the other only if it carries
  │     at least LOADED_SHARE of its maximum; not more often than every DECREASE_HOLD s)
  ├─ no congestion in the window, INCREASE_DELAY s after the last cut,
  │  and the clients use at least HIGH_LOAD of their limit:
  │     limit × INCREASE_FAST, or × INCREASE_SLOW once it is near the rate where the line last got congested
  └─ otherwise: keep the limit
  limits stay between *_MIN_MBIT and *_MAX_MBIT
```

Why the delay? When a line is full, packets queue up in front of the slowest link (for mobile internet: at the
cell tower). The queue makes every packet slower, long before the speed test numbers drop. Keeping that delay
low is exactly what keeps other traffic fast. The idea is the same as
[cake-autorate](https://github.com/lynxthecat/cake-autorate) for OpenWrt routers, but it acts on the download
clients instead of the router.

Details:

- The **baseline** per server follows a lower handshake time at once and a higher one only very slowly, faster while
  your clients are idle. A permanent route change is therefore learned within minutes, but a congested line is not
  mistaken for the new normal.
- A handshake that times out counts as a large delay. If no server answers at all, the internet is down and nothing changes.
- **Several clients** share one limit: an idle client gets the whole limit, so it can start at full speed. Active clients
  share it in proportion to their current rate, blended a little towards an equal split.
- **Upload** (qBittorrent only) is controlled the same way when `UL_MAX_MBIT` is set. A full upload also slows down
  downloads for everyone, so it is worth setting on lines with a small upload.
- **Hands off:** while qBittorrent's *alternative speed limits* (the turtle icon) are on, the controller does
  nothing. Switch them on when you want to set the speed yourself for a while.
- **Fewer API calls:** a new limit is sent only when it changes by more than `MIN_CHANGE_PCT` percent.
- **Outside changes are undone:** when a client's limit changes to something the controller did not send (a
  speed-limit entry in SABnzbd's scheduler, a value typed into a web UI), the next tick sets its own value again and
  logs `external_change`. Use qBittorrent's alternative limits (above) to take over by hand.

What it cannot do: it cannot tell your downloads apart from other traffic on the line. When someone else fills the
line while your clients are idle, it logs `bloat_not_ours` and leaves the limits alone.

## Requirements

- Docker (TrueNAS SCALE apps, or any Linux host with Docker Compose).
- qBittorrent 4.1+ with the WebUI enabled and/or SABnzbd 3+.
- The container must reach the clients' web UIs (HTTP) and the reflectors on TCP 443.

**Credentials:**

- **qBittorrent 5.2 and newer:** create an API key under **Options › WebUI › API Key** and put it into `QBIT_API_KEY`.
- **Older qBittorrent:** use the WebUI username and password (`QBIT_USERNAME`, `QBIT_PASSWORD`). If the container's
  address is in the WebUI's *bypass authentication* whitelist, no credentials are needed, but do not widen the
  whitelist for this.
- **SABnzbd:** use the API key from **Config › General**, not the NZB key.

**qBittorrent settings that help** (Options › Speed): tick *Apply rate limit to transport overhead* and
*Apply rate limit to µTP protocol*. Turn off *Schedule the use of alternative rate limits*: the scheduler would switch
the controller off during the scheduled hours.

**SABnzbd settings that help:** remove or disable *speedlimit* entries under **Config › Scheduling** (the controller
overrides them within a second anyway, so they only cause log noise), and set **Config › General › Maximum line speed**
to about your line's maximum, so SABnzbd's percentage display makes sense.

## Settings

All settings are environment variables. Speeds are in **Mbit/s**, like your provider and speed tests use.

| Variable | Default | Meaning |
| --- | --- | --- |
| `DL_MAX_MBIT` | *(required)* | Highest download limit: a bit below the best speed your line ever delivers. |
| `DL_MIN_MBIT` | `10` | Lowest download limit. |
| `DL_START_MBIT` | half of max | Limit at start. |
| `UL_MAX_MBIT` | `0` | Highest upload limit; `0` leaves the upload limit alone. |
| `UL_MIN_MBIT` / `UL_START_MBIT` | `1` / half of max | Like the download values. |
| `CLIENTS` | `qbittorrent` | Comma-separated: `qbittorrent`, `sabnzbd`. |
| `QBIT_URL` | | e.g. `http://192.0.2.10:8080`. |
| `QBIT_API_KEY` | | qBittorrent ≥ 5.2 API key. |
| `QBIT_USERNAME`, `QBIT_PASSWORD` | | WebUI login for older versions. |
| `SAB_URL`, `SAB_API_KEY` | | SABnzbd address and full API key. |
| `DRY_RUN` | `1` | `1` = only log what would be set. |
| `LOG_DIR` | | Folder for the rotating `download-autorate.log` and the saved original limits. |
| `RESTORE_ON_EXIT` | `1` | Put the original limits back when the container stops. |
| `REFLECTORS` | `1.1.1.1:443,9.9.9.9:443,8.8.8.8:443` | `HOST:PORT` list for the TCP handshake. Use at least 3, run by different operators. |
| `TICK` | `1` | Seconds between measurements. |
| `DELAY_THRESHOLD_MS` | `30` | Extra delay that counts as congestion. Lower = more headroom, less speed. |
| `WINDOW_TICKS` / `BLOAT_TICKS` | `4` / `2` | Congestion = at least BLOAT_TICKS of the last WINDOW_TICKS ticks above the threshold. |
| `DECREASE_FACTOR` | `0.8` | Cut to this fraction of the achieved rate. |
| `DECREASE_HOLD` | `3` | Seconds between two cuts. |
| `INCREASE_DELAY` | `10` | Seconds after a cut before the limit may grow again. |
| `INCREASE_FAST` / `INCREASE_SLOW` | `1.04` / `1.005` | Growth per tick, slow within 90 % of the last congestion point. |
| `HIGH_LOAD` | `0.75` | Grow only while the clients use at least this fraction of the limit. |
| `LOADED_SHARE` | `0.25` | On congestion the direction using the larger share of its maximum is cut; the other one only if it carries at least this share of its maximum (a trickle of seeding keeps its upload limit). |
| `IDLE_MBIT` | `1` | Below this a direction counts as idle. |
| `MIN_CHANGE_PCT` | `3` | Send a new limit only when it changes by more than this. |
| `LOG_EVERY` | `60` | Seconds between summary lines; `0` = none. |
| `PROBE_TIMEOUT`, `HTTP_TIMEOUT` | `1.5`, `5` | Seconds. |

Any `X` of `QBIT_PASSWORD`, `QBIT_API_KEY`, `SAB_API_KEY` can also come from a file: set `X_FILE` to its path inside
the container (Docker secrets style). That avoids escaping: in Compose files, `$` must be written as `$$`.

## How-to: TrueNAS SCALE (custom app)

Replace `POOL` with your pool name.

**1. Create the folders and download the script.**

```sh
sudo mkdir -p /mnt/POOL/apps/download-autorate/app /mnt/POOL/apps/download-autorate/data
cd /mnt/POOL/apps/download-autorate/app
sudo curl -fsSLO "https://raw.githubusercontent.com/kejoat/download-autorate/main/app/download_autorate.py"
sudo chown -R 568:568 /mnt/POOL/apps/download-autorate
```

On datasets with NFSv4 ACLs, give the `apps` user read on `app`, modify on `data` and traverse on the parents instead.

**2. Install the app.** **Apps › Discover Apps › ⋮ › Install via YAML**. Name: e.g. `download-autorate`.
Paste [`compose.yaml`](compose.yaml), copied from the raw file and not from a chat or web page: invisible characters
make TrueNAS say *"Invalid YAML provided"*. Then change the volumes, your line's speeds, `CLIENTS`, the URLs and keys.
Keep `DRY_RUN: "1"`. The URLs are the clients' addresses as seen from a container: usually the server's LAN IP and
the WebUI port, not `localhost`.

**3. Check it.** The container name is `ix-<app name>-download-autorate-1`:

```sh
sudo docker exec ix-download-autorate-download-autorate-1 python /app/download_autorate.py --check-clients
sudo docker exec ix-download-autorate-download-autorate-1 python /app/download_autorate.py --probe 20
sudo docker logs -f ix-download-autorate-download-autorate-1
```

`--check-clients` prints each client's rates and limits, or the reason it failed. `--probe` prints the delay
for 20 seconds. Start a big download meanwhile and watch the delay climb: that is what the controller reacts to.

## Check and go live

1. In dry-run mode, watch the log while a download runs. With a full line you should see `decrease` lines,
   and in the per-minute `summary` lines a `dl_limit_mbit` that settles below what the line delivers.
2. Edit the app and set `DRY_RUN: "0"`. From now on the limits move. You can watch them in the client's status
   bar (qBittorrent: the speed limits next to the rates).
3. Stop the app once: the log says `restored` and the client shows its old limits again.

Log events (one JSON object per line):

| Event | Meaning |
| --- | --- |
| `start`, `stop` | with the effective settings (secrets shown as `set`) |
| `originals` | the limits found at start; these come back on stop |
| `decrease` | congestion: old/new limit, achieved rate, measured extra delay |
| `summary` | every `LOG_EVERY` s: average rates, limits, delay median/max, cuts, increases, baselines |
| `override_on` / `override_off` | qBittorrent's alternative limits switched on/off |
| `external_change` | a client's limit was changed by something else; the controller's value is set again |
| `client_error` / `client_ok` | a client stopped/started answering (logged once per change) |
| `restored`, `restore_failed` | original limits put back on stop |

## Troubleshooting

- **`client_error` … `HTTP 403: set QBIT_API_KEY…`**: qBittorrent wants a login. Set the API key (≥ 5.2) or username and password.
- **`login refused (wrong username/password)`**: wrong credentials. After several failures qBittorrent bans the IP for
  a while (`HTTP 403 (IP banned…)`).
- **`API Key Incorrect`** from SABnzbd: you used the NZB key, use the API key.
- **The limit stays at `DL_MIN_MBIT`**: the delay never gets back below the threshold. Run `--probe 60` with all
  downloads paused. If the delay jumps above the threshold even then, your line is jittery: raise `DELAY_THRESHOLD_MS`
  (5G often needs 30–50).
- **The limit stays at `DL_MAX_MBIT` although the line is full**: the threshold is too high for your line, or the
  queue is somewhere the probes do not see. Lower `DELAY_THRESHOLD_MS`, or check that the reflectors are reachable.
- **`no_measurement`**: no reflector answered. The internet is down or TCP 443 to the reflectors is blocked.
- **Limits stayed changed after a hard stop**: the next start finds the saved originals in `LOG_DIR` and puts them back
  on its own clean stop. Without `LOG_DIR`, set the limits by hand.

## Not supported

**JDownloader 2**: a headless JDownloader is only reachable through the MyJDownloader API, which needs AES encryption
(not in Python's standard library). Its old local API has no authentication and is off by default.

## Development

```sh
python -m unittest discover -s tests -v
```

## License

[MIT No Attribution](LICENSE) (MIT-0): use, change and share it for anything, no credit needed.
