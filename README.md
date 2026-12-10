# icecast-stats

Listener statistics for an Icecast 2.4 stream: who is listening now, how many over time,
from where, and which connections are probably not people.

- Polls Icecast's admin API every minute and keeps **one row per connection per minute** in
  SQLite, so the history can be re-analysed when the rules below improve.
- Serves a small page (no internet needed to view it) and a JSON API from the same process.
- Python standard library only. `geoip2` is optional, for countries, cities and networks.
- Runs on Windows (scheduled task, no window, starts at boot) or Linux (systemd).

## What the page shows

| | |
|---|---|
| **Listening now** | connections counted as probably real (listeners + relays) that have lasted at least `MIN_SECONDS` |
| **Connections now** | everything connected to Icecast, including bots |
| **Peak listeners** | highest probably-real count in the chosen range, with its time |
| **Unique real IPs** | distinct probably-real IP addresses in the range |
| **Chart** | probably real and not real, per minute (or per bucket for long ranges) |
| **Connected now** | IP, place, network, time connected, type, player |
| **Countries** | unique probably-real IPs per country |

### Type of each connection

The test is automatic: no list of "our" or "known" addresses to maintain.

1. **Player name** of scripts, crawlers and monitors (`curl`, `python`, `wget`, `…bot`,
   `monitor`, empty…) → *not real*. (`okhttp` is deliberately *not* on the list: many Android
   radio apps use it.)
2. **Data-centre address**, from the public [X4BNet lists_vpn](https://github.com/X4BNet/lists_vpn)
   data-centre list (re-downloaded weekly) → *not real*. People at home, at work, on mobile or in a
   café come from ordinary ISPs.
3. **Streaming software** (`Lavf/…` = ffmpeg, `GStreamer`, a bare `Mozilla/5.0`) connected
   for `LONG_HOURS` (12 h) or more → *not real*, for the whole connection.

A *not real* connection that stays up `LONG_HOURS` or more is shown as **relay**: restreamers,
app proxies and recorders that may carry listeners we can't see. Relays **count as probably real**.
Connections younger than `MIN_SECONDS` show as *new* and don't count yet.

The whole history is re-checked at every start, hourly for recent rows, and fully again when a
new data-centre list arrives.

## Install on Windows

Needs Python 3.8+ from [python.org](https://www.python.org/downloads/) (not the Microsoft Store
version) and an elevated PowerShell.

1. Put this repository somewhere permanent, e.g. `C:\icecast-stats` (`git clone` or download the ZIP).
2. Run the installer once. It creates `icecast-stats.env`, readable by SYSTEM and Administrators only,
   and stops:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\windows\install.ps1
   ```
3. Fill in `icecast-stats.env` (Icecast URL, admin user and password, `BIND` = this PC's LAN IP,
   `PORT`), e.g. `notepad .\icecast-stats.env`.
4. Run the installer again, with `-WithGeoIP` to add countries and networks:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\windows\install.ps1 -WithGeoIP
   ```

The installer:

- refuses `BIND=0.0.0.0` and public addresses (the page shows listener IPs and has no password);
- opens the firewall for `PORT` on `BIND`, **from the local subnet only** (`-AllowFrom 10.0.0.0/24`
  to choose);
- creates the scheduled task **icecast-stats**: runs `app\run.py` with `pythonw.exe` (no window) as
  SYSTEM, **at every boot**, whether or not anyone logs in. `run.py` restarts the logger 10 s after
  it stops for any reason;
- with `-WithGeoIP`: installs `geoip2` and downloads this month's free
  [DB-IP Lite](https://db-ip.com/db/lite.php) files into `data\`. Re-run it now and then to refresh them.

Re-running the installer is safe: use it after updating the code or changing settings.
`windows\uninstall.ps1` removes the task and firewall rule and keeps the data.

**Power cuts:** the task starts when Windows starts. For the PC itself to switch back on after
a power cut, set *Restore on AC power loss* (or similar: *AC Back*, *After Power Failure → Power On*)
to **On** in the BIOS/UEFI setup. The installer can't do that part.

Handy commands (elevated PowerShell):

```powershell
Stop-ScheduledTask icecast-stats; Start-ScheduledTask icecast-stats   # restart
Get-Content .\data\icecast-stats.log -Tail 20                          # recent log
```

## Install on Linux (systemd)

```sh
sudo git clone https://github.com/radiouniversidadedecoimbra/icecast-stats /opt/icecast-stats
sudo install -m 600 /opt/icecast-stats/icecast-stats.env.example /etc/icecast-stats.env
sudoedit /etc/icecast-stats.env
sudo apt install python3-geoip2        # optional: countries and networks
sudo cp /opt/icecast-stats/linux/icecast-stats.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now icecast-stats
journalctl -u icecast-stats -f
```

Data goes to `/var/lib/icecast-stats` (put the `.mmdb` geolocation files there too). Open the
page's port in the firewall for your LAN only.

## Settings

All settings are in `icecast-stats.env`; see [`icecast-stats.env.example`](icecast-stats.env.example).
The main ones: `ICECAST_URL`, `ICECAST_USER`, `ICECAST_PASS`, `BIND`, `PORT`, `POLL_SECONDS`,
`MIN_SECONDS`, `RETENTION_DAYS`, `LONG_HOURS`.

## Files

```
app/icecast_stats.py   logger + web server
app/index.html         the page (read from disk on every request: edits need no restart)
app/run.py             Windows launcher: loads the settings, logs, restarts on exit
windows/               install.ps1, uninstall.ps1
linux/                 systemd unit
data/                  (created, not in git) stats.db, log, geolocation files, data-centre list
icecast-stats.env      (created, not in git) settings incl. the password
```

## API

`GET /api/stats?hours=24` returns JSON: `series` (`[time, all, probably real]`), `current`
(connections in the last poll, with `kind` = listener / relay / bot), `countries`, `peak_real`,
`unique_real_ips`, `last_poll`, and the settings in use.

## Credits

Geolocation: [IP Geolocation by DB-IP](https://db-ip.com) (CC BY 4.0), or MaxMind GeoLite2.
Data-centre ranges: [X4BNet/lists_vpn](https://github.com/X4BNet/lists_vpn).
