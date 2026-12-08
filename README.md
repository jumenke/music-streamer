# Music Streamer

A jukebox for the home network. Whoever opens the page enters their name and can drop YouTube or SoundCloud links into a shared playlist or simply search for songs. The server caches every title in advance and plays it on the chosen speaker, for example a Xiaomi Mi Smart Speaker. Alternatively the music plays in the browser.

![Music Streamer in the browser: the current song on the left, the shared playlist on the right](docs/screenshots/desktop.png)

- **One playlist for everybody:** a colour band on every request shows who asked for it, and next to it when it was added. Reorder right in the list: drag the handle on the left (mouse or finger) or tap the arrows; with the keyboard, use the handle with arrow up/down, Home and End. Plus shuffle, repeat and re-queue from the history.
- **Caching:** yt-dlp downloads the current and the next title in advance, ffmpeg converts them to M4A or MP3. The colour band fills up like a progress bar meanwhile. Only the last 5 titles stay in the cache; older ones are deleted automatically, the current title never.
- **Speakers:** all Chromecast-enabled devices on the network are found automatically, including speaker groups from the Google Home app. Pause, volume and voice commands on the device show up in the interface.
- **Listening along:** with "Listen along" the music also plays in sync in your own browser. With "Browser only" that is the only output.
- **Invite with a QR code:** the **Invite** button at the top shows a QR code with the address of the page. Guests scan it with their phone camera and can request songs right away.
- **German and English:** the interface follows the language of each browser; everyone can switch between Deutsch and English at the bottom of the page. The log uses the language of the server.
- **Runs as a service** (systemd or Docker) and starts by itself after every reboot. yt-dlp is updated automatically every day. For trying it out, it also runs straight from the folder.
- **Password on request,** plus DNS rebinding protection, a playlist limit and one standard configuration file for all settings.

## Installation

You need a computer on the same network as the speakers. There are three ways: Docker, an installation as a systemd service (Debian/Ubuntu, x86_64 or ARM64, also a Raspberry Pi with a 64-bit system), or a [direct start](#direct-start-without-docker-and-systemd) from the folder.

### With Docker

```bash
git clone https://github.com/jumenke/music-streamer.git
cd music-streamer
docker compose up -d --build
```

The interface is then available at `http://<server-IP>:8088`. This needs Docker with Compose 2.24 or newer. The container takes its settings from the standard configuration `config.env` and from `.env`, if it exists (see [Configuration](#configuration)).

- The container uses the **host network** (`network_mode: host`). Only then does speaker discovery via mDNS work and the speakers reach the server directly. This works on Linux, not with Docker Desktop for Windows or macOS.
- It runs **without root**, with a read-only file system and without extra privileges. Cache and playlist live in the volume `music-streamer-data`.
- **yt-dlp updates itself:** at startup and daily afterwards, into its own environment in the data volume. With `YTDLP_AUTO_UPDATE=0` in `config.env` it stays at the version from the image.
- At around 700 MB the image is fairly large, mostly because of ffmpeg.

```bash
docker compose logs -f                        # log
git pull && docker compose up -d --build      # update (playlist and cache stay)
docker compose down                           # stop
docker compose down -v                        # stop and delete the data
```

**Port below 1024 (e.g. 88):** a service without root may not open ports below 1024 inside the container. Either stay with port 8088, or use port forwarding in `compose.yaml` instead of the host network (`ports: ["88:8088"]` instead of `network_mode: host`). Automatic discovery then no longer finds the speakers: put their IPs into `SPEAKER_HOSTS` and set `PUBLIC_URL=http://<server-IP>:88`. If you open the interface by the computer's name rather than its IP, also add the name to `ALLOWED_HOSTS`, because without the host network the container does not know it.

### As a systemd service

```bash
git clone https://github.com/jumenke/music-streamer.git
cd music-streamer
sudo ./install.sh
```

At the end the script shows the address, e.g. `http://192.168.1.10:88`. Everybody on the network opens it in a browser, on phones too.

The script installs ffmpeg, its own Python environment with yt-dlp and pychromecast, and Deno, which yt-dlp needs for YouTube. If the system Python is older than 3.11 (e.g. Ubuntu 22.04), the script brings Python 3.12 via `uv`. The service runs as its own user `musicstreamer` without root privileges; for port 88 it only gets `CAP_NET_BIND_SERVICE`. A timer updates yt-dlp daily.

```bash
sudo ./install.sh --port 8088                                     # other port
sudo ./install.sh --speaker 192.168.1.31 --speaker 192.168.1.32   # speakers by IP
sudo ./install.sh --title "Party Jukebox"                         # own name
```

The settings are in `/etc/music-streamer/config.env`, created from the standard configuration `config.env` on the first install and readable only by root and the service. After changing it: `sudo systemctl restart music-streamer`.

An **update** is `git pull` and running `sudo ./install.sh` again. Playlist, cache and settings are kept.

```bash
sudo /opt/music-streamer/uninstall.sh           # remove service and program, keep the data
sudo /opt/music-streamer/uninstall.sh --purge   # remove everything
```

### Direct start (without Docker and systemd)

For trying it out, or on a computer that only plays music now and then. You need Python 3.11 or newer, ffmpeg and, for YouTube, Deno (or Node.js 22 or newer). Runs on Linux and macOS.

```bash
sudo apt install python3-venv ffmpeg            # macOS: brew install ffmpeg deno
curl -fsSL https://deno.land/install.sh | sh    # Deno, if your package manager does not have it

git clone https://github.com/jumenke/music-streamer.git
cd music-streamer
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/music-streamer
```

The interface then runs on port 8088; the address for the browser is printed in the log. Cache and playlist go to `~/.local/share/music-streamer`. Started like this, the Music Streamer reads the standard configuration `config.env` and `.env` from the folder. Without installing anything: `pip install -r requirements.txt`, then start `python -m music_streamer` in the `app` folder.

`pipx install .` or `uv tool install .` also work; the command is then simply `music-streamer`. Such an installed package does not know the project folder, so it reads `~/.config/music-streamer/config.env` instead – copy `config.env` there.

Every setting also works as an option, e.g. `music-streamer --port 9000 --title Party --prefetch 3`. `music-streamer --help` lists them all.

## Configuration

`config.env` is the standard configuration. It lists every setting with its default value and an explanation. The Music Streamer reads it automatically when it runs from the project folder, Docker Compose reads it, and the systemd installer copies it to `/etc/music-streamer/config.env`.

Personal settings – a password, say – are best kept in a file called `.env` next to it. Its values override `config.env`, and it is listed in `.gitignore`, so it never ends up in git:

```bash
# .env
AUTH=alex:secret
PREFETCH=3
```

In the files the settings have plain names (`PORT`, `TITLE`, …). As environment variables the same settings carry the prefix `MS_` (`MS_PORT=9000`), so they cannot collide with other programs. Files from older versions with `MS_` names inside keep working.

Precedence, highest first: command-line options, environment variables, `.env`, `config.env`, built-in defaults. Where the settings live:

- **direct start from the folder:** `config.env` and `.env` in the project folder
- **Docker:** the same two files, after changes `docker compose up -d`
- **systemd:** `/etc/music-streamer/config.env`, after changes `sudo systemctl restart music-streamer`
- **installed package (pipx, uv):** `~/.config/music-streamer/config.env`

With `--config FILE` (or `MS_CONFIG=FILE`) the Music Streamer reads only that file instead. `--print-config` prints the settings in effect in the same format, so the output works as a configuration file too; passwords show up as `***`:

```bash
music-streamer --print-config
music-streamer --print-config > ~/.config/music-streamer/config.env   # starting point for an installed package
```

File format: one setting per line as `NAME=VALUE`, as in a `.env` file. An empty value means the built-in default, comments go on their own lines, values containing spaces go in single quotes. Relative paths are relative to the file they appear in. Invalid values stop the start with a message, values outside the allowed range are adjusted with a warning, and misspelled names cause a warning.

| Setting (environment: `MS_` + name) | Option | Default | Meaning |
|---|---|---|---|
| `HOST` | `--host` | `0.0.0.0` | address to listen on (`127.0.0.1` = this computer only) |
| `PORT` | `--port` | `8088` (systemd installation: `88`) | port of the web interface |
| `DATA_DIR` | `--data-dir` | `/var/lib/music-streamer` or `~/.local/share/music-streamer` | cache and playlist |
| `TITLE` | `--title` | `Music Streamer` | name shown at the top of the interface |
| `LANGUAGE` | `--language` | `auto` | `de` or `en`; `auto` = interface in each browser's language, log in the system language (see [Languages](#languages)) |
| `LOG_LEVEL` | `--log-level` | `INFO` | `DEBUG` for more details in the log |
| `DISCOVERY` | `--no-discovery` | on | find speakers automatically via mDNS |
| `SPEAKER_HOSTS` | `--speaker IP` | empty | IP addresses of speakers, in case automatic discovery does not find them |
| `PUBLIC_URL` | `--public-url` | automatic | address under which the speakers reach the server |
| `AUTH` | `--auth` | empty | login as `USER:PASSWORD` (see [Security](#security)) |
| `ALLOWED_HOSTS` | `--allowed-hosts` | empty | additional host names for the interface (see [Security](#security)) |
| `ALLOWED_SITES` | `--allowed-sites` | YouTube, SoundCloud | sites links may come from; `*` = everything yt-dlp supports |
| `QUEUE_LIMIT` | `--queue-limit` | `500` | at most this many titles in the playlist |
| `PLAYLIST_LIMIT` | `--playlist-limit` | `50` | take at most this many titles from an imported playlist |
| `HISTORY_LIMIT` | `--history-limit` | `50` | this many played titles stay in the history |
| `MAX_DURATION_MIN` | `--max-duration-min` | `90` | longest allowed title in minutes |
| `MAX_FILESIZE_MB` | `--max-filesize-mb` | `400` | largest allowed file per title |
| `CACHE_MAX_FILES` | `--cache-max-files` | `5` | at most this many titles stay in the cache (`0` = no limit on the number) |
| `CACHE_MAX_GB` | `--cache-max-gb` | `5` | size of the cache (`0.5` works too); older titles are also deleted beyond it |
| `PREFETCH` | `--prefetch` | `1` | download this many titles after the current one in advance (`0` = only the current one) |
| `DOWNLOAD_WORKERS` | `--download-workers` | `2` | download this many titles at the same time |
| `YTDLP`, `FFMPEG`, `FFPROBE` | `--ytdlp` etc. | automatic | paths to the tools |
| `JS_RUNTIME` | `--js-runtime` | automatic | JavaScript runtime for yt-dlp, e.g. `deno:/usr/local/bin/deno` |
| `YTDLP_AUTO_UPDATE` | – | `1` | Docker only: update yt-dlp at startup and daily |

## Usage

1. Open the page and enter your name. It appears on all your requests.
2. Paste a link (YouTube video, YouTube playlist, SoundCloud track or set) or just type title and band and press **Search**.
3. Choose the speaker under **Playing on**. The first request starts automatically as soon as it is cached.
4. **Listen along** also plays the music on your own device. With "Browser only", playback starts only when someone is listening and pauses when nobody listens any more.
5. **Invite** shows a QR code for the guests. It contains `PUBLIC_URL` if set, otherwise the address you opened the page with; on the server itself (`localhost`) it uses the computer's LAN address instead. **Copy link** copies the address.

<p>
  <img src="docs/screenshots/phone-playlist.png" alt="Music Streamer on a phone: request field and the shared playlist" width="280">
  &nbsp;&nbsp;
  <img src="docs/screenshots/phone-invite.png" alt="Music Streamer on a phone: the Invite dialog with its QR code" width="280">
</p>

Keys on a computer: space = pause/play, `/` = jump to the request field.

### Languages

The interface is available in German and English. Without a setting (`LANGUAGE=auto`) every browser gets its own language, and anything that is neither German nor English gets English. Everyone can switch at the bottom of the page (in the name dialog too); the choice is kept in a cookie for that browser. Messages from the server (errors, notices on speakers or titles) appear in each person's language as well.

`LANGUAGE=de` or `LANGUAGE=en` sets the language for everyone who has not picked one themselves, and for the log. With `auto` the log follows the system language (`LANG`).

The translations live in `app/music_streamer/lang/de.json` and `en.json`, one flat list of texts per language (`ui.*` for the interface, `msg.*` for messages, `log.*` for the log). `tests/i18n_test.py` checks that both are complete and that every text used in the code exists.

## Troubleshooting

**Check the log:** `journalctl -u music-streamer -f` or `docker compose logs -f`

**Speakers are not found.** Discovery uses mDNS (UDP 5353) and only works within the same network or VLAN. The install script opens the port and mDNS in an active `ufw`/`firewalld`; with Docker you have to do that yourself. If the server is in a different subnet than the speakers, put their IPs into `SPEAKER_HOSTS`. The Google Home app shows the IPs under device → settings → device information. Best give the speakers fixed IPs in the router.

**The speaker cannot find the file** (error message when playing). The speaker fetches the music directly from the server. If the server has several network cards, set `PUBLIC_URL=http://<server-IP>:<port>`.

**YouTube links fail.** YouTube changes often. With the systemd installation, run `sudo /opt/music-streamer/update.sh --deno`, which updates yt-dlp and Deno; with Docker, restart the container (`docker compose restart`) or rebuild the image. Individual videos may be private, age-restricted or blocked in your country; the title then says so.

**"Port already in use".** Another program uses the port, e.g. a Kerberos service on port 88. Choose another port (`--port 8088` or `PORT`).

## Security

- **Without a password, everyone on the network may request music, control playback and choose the speaker.** That is the default and meant for home networks. With `AUTH=USER:PASSWORD` the browser asks for a login. The speakers need no password: they get audio links with a signature that is only valid for that file. After 10 failed logins within 10 minutes the IP address is blocked for 10 minutes. The connection is not encrypted (plain HTTP), so do not use an important password. Never expose the port to the internet in your router.
- **DNS rebinding protection:** the interface only answers under IP addresses, `localhost` and the computer's name (also with `.local`, `.lan`, `.fritz.box`, `.home.arpa` etc.) and the name in `PUBLIC_URL`. Otherwise a crafted web page opened by someone on the home network could control the jukebox through its own domain name. If the interface is reachable under another name, e.g. through a reverse proxy, add it to `ALLOWED_HOSTS`.
- Changes through the interface need a custom header, so other web pages cannot trigger anything. The server rejects invalid numbers (such as `NaN`), the playlist has an upper limit (`QUEUE_LIMIT`), and there are at most 200 live connections at once.
- Links are only loaded from the allowed sites. Titles from imported playlists and addresses from metadata must point to an allowed site as well; thumbnails only come via HTTPS. With `ALLOWED_SITES=*` this check is gone: then anyone on the network can make the server fetch arbitrary addresses, devices on your own LAN included.
- yt-dlp and ffmpeg run as separate processes without a shell and never see the password. The interface has a Content Security Policy that only allows its own scripts.
- The service can only write to its own data folder (`/var/lib/music-streamer` or the Docker volume). The settings file of the systemd installation is readable only by root and the service.

## Cache behaviour

The cache is deliberately small so the server does not fill up its disk:

- Only the current title and the next `PREFETCH` titles of the playlist are downloaded (default 1), not the whole playlist. When the playlist moves on, the next title is downloaded.
- At most `CACHE_MAX_FILES` files stay (default 5). When a sixth one arrives, the one not played for the longest time is deleted. The size limit `CACHE_MAX_GB` applies on top.
- The current title and the prefetched ones are protected and never deleted.
- At startup the service trims a cache that is too large back to the limit.
- Anyone who wants to play a deleted title again simply gets it downloaded anew from the history.

## YouTube playlists

A whole playlist goes into the jukebox the same way as a single title: paste the link into the request field (or use the API, `POST /api/items` with `{"url": "..."}`). The link must have the form `https://www.youtube.com/playlist?list=…`. A video link with `&list=…` appended adds just that one video. SoundCloud sets work the same way.

- The import runs in the background: the request shows up right away as a placeholder, yt-dlp fetches the list of titles (without the audio), and then all titles appear at that spot in playlist order.
- At most `PLAYLIST_LIMIT` titles are taken over (default 50), and the playlist never grows beyond `QUEUE_LIMIT`.
- The whole playlist is not downloaded at once; as described above, only the current and the next title are. Each title is downloaded only once, even if it is in the jukebox several times.
- Private, blocked or too long titles are skipped with a message on the title, the rest keeps playing.

## Legal notes

- **License:** MIT, see [LICENSE](LICENSE). [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) lists the third-party software the Music Streamer uses and its licenses.
- **For private use only.** The Music Streamer downloads audio with yt-dlp from the sites whose links you paste and plays it on your home network. The terms of service of YouTube and SoundCloud generally only allow downloading content through the platform's own features. In Germany, the Higher Regional Court of Hamburg (OLG Hamburg, judgment of 21 November 2024, case no. 5 U 54/23) classified the method YouTube uses to obscure where its videos are stored as an effective technological protection measure under § 95a of the German Copyright Act (UrhG). Whether and how you use the Music Streamer is your responsibility.
- **No public performance.** Playing music in a restaurant, a shop, a club house or at a public event requires a licence – in Germany through GEMA.
- **Data protection:** the names entered and the playlist are stored only on your own server (`state.json`). The browser loads thumbnails directly from YouTube's servers.
- **Trademarks:** YouTube, SoundCloud, Google Cast, Chromecast, Google Home and Xiaomi are trademarks of their respective owners. This project is not affiliated with any of these companies.

## Development and tests

For development (Python ≥ 3.11, ffmpeg):

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cd app && ../venv/bin/python -m music_streamer --data-dir ../data
```

The `tests/` folder contains:

| Test | Checks | Requirements |
|---|---|---|
| `cache_test.py` | cache: at most 5 titles, only the current and the next one in advance, cleanup at startup | none (no network, no speakers) |
| `playlist_test.py` | playlist import: order, background import, no duplicate downloads | none |
| `security_test.py` | host name check, login and blocking, signed audio links, invalid numbers, playlist limit, link checks, settings and the standard configuration | none |
| `i18n_test.py` | both translations complete, every text used in the code exists, language choice, the page in both languages | none |
| `invite_test.py` | QR code encoder and the address in the invitation | none (with `zxing-cpp` installed the codes are decoded as well) |
| `flow_test.py` | flows in browser mode: autostart, pause, jumping, repeat, error cases | a running server with `MS_PREFETCH=4` and four short titles that are already cached |
| `cast_test.py` | speaker control against two simulated Chromecast devices (`fake_cast.py`) | as above, plus `fake_cast.py` on 127.0.0.2 and 127.0.0.3 and `MS_SPEAKER_HOSTS=127.0.0.2,127.0.0.3` |
| `ui_e2e.py` | the real interface with two people in the browser | as for `cast_test.py`, plus Playwright and a test server for audio files on 127.0.0.1:9876 |

```bash
venv/bin/python tests/cache_test.py
venv/bin/python tests/playlist_test.py
venv/bin/python tests/security_test.py
venv/bin/python tests/i18n_test.py
venv/bin/python tests/invite_test.py
```

The server tests need no real YouTube links: serve short MP3 files through a local web server (`python3 -m http.server 9876`), start the server with `MS_ALLOWED_SITES=*` and add the file links as requests.

| Path (systemd installation) | Contents |
|---|---|
| `/opt/music-streamer/app` | program (Python, aiohttp) and web interface |
| `/opt/music-streamer/venv` | Python environment with yt-dlp, pychromecast, aiohttp |
| `/opt/music-streamer/bin/deno` | JavaScript runtime for yt-dlp |
| `/etc/music-streamer/config.env` | settings (readable only by root and the service) |
| `/var/lib/music-streamer` | cache (`cache/`) and playlist (`state.json`) |

Ports used: the port of the web interface (TCP, also for the audio sent to the speakers) and 5353/udp for speaker discovery. Connections to the speakers go out on 8009/tcp.
