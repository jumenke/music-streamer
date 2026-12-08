"""Settings: command line, environment variables (MS_*) and configuration files.

Precedence: command line, then environment variables, then configuration files, then built-in defaults.
The files contain NAME=VALUE lines like a .env file, with the names of the settings (PORT, TITLE, …);
as environment variables the same settings carry the prefix MS_ (MS_PORT, MS_TITLE, …). For older
files the MS_ names work inside the files too.

Configuration files, unless --config/MS_CONFIG names one: in a source checkout the standard
configuration config.env plus an optional .env with personal overrides (both in the project folder);
for an installed package ~/.config/music-streamer/config.env.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__

DEFAULT_SITES = ["youtube.com", "youtu.be", "youtube-nocookie.com", "soundcloud.com", "snd.sc"]
SYSTEM_DATA_DIR = Path("/var/lib/music-streamer")
PROJECT_DIR = Path(__file__).resolve().parents[2]   # project folder when running from a checkout
STANDARD_CONFIG = "config.env"
LOCAL_CONFIG = ".env"


def default_data_dir() -> Path:
    """As a service (root or existing system folder): /var/lib/music-streamer, otherwise in the home folder."""
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    if is_root or (SYSTEM_DATA_DIR.is_dir() and os.access(SYSTEM_DATA_DIR, os.W_OK)):
        return SYSTEM_DATA_DIR
    base = os.environ.get("XDG_DATA_HOME") or os.path.join("~", ".local", "share")
    return Path(base).expanduser() / "music-streamer"


def user_config_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join("~", ".config")
    return Path(base).expanduser() / "music-streamer" / STANDARD_CONFIG


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8088
    data_dir: Path = field(default_factory=default_data_dir)
    title: str = "Music Streamer"
    # Language of the web interface (default for every browser) and of the log: auto, de or en
    language: str = "auto"
    # Base URL under which the speakers reach the server (empty = detect automatically)
    public_url: str | None = None
    # Fixed IP addresses of speakers, in case automatic discovery (mDNS) does not work
    speaker_hosts: list[str] = field(default_factory=list)
    discovery: bool = True
    allowed_sites: list[str] = field(default_factory=lambda: list(DEFAULT_SITES))
    # Additional host names for the web interface (DNS rebinding protection), "*" = no check
    allowed_hosts: list[str] = field(default_factory=list)
    # "USER:PASSWORD" or empty
    auth: str = ""
    max_duration_min: int = 90
    max_filesize_mb: int = 400
    cache_max_gb: float = 5.0
    # At most this many titles stay in the cache (0 = only the size limit counts)
    cache_max_files: int = 5
    # This many titles after the current one are downloaded in advance
    prefetch: int = 1
    queue_limit: int = 500
    playlist_limit: int = 50
    history_limit: int = 50
    download_workers: int = 2
    log_level: str = "INFO"
    ytdlp: str = "yt-dlp"
    ffmpeg: str | None = "ffmpeg"
    ffprobe: str | None = "ffprobe"
    js_runtime: str | None = None

    @property
    def max_duration(self) -> int:
        return self.max_duration_min * 60

    @property
    def cache_max_bytes(self) -> int:
        return int(self.cache_max_gb * 1024**3)

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def state_file(self) -> Path:
        return self.data_dir / "state.json"

    @classmethod
    def load(cls, argv: list[str] | None = None) -> "Config":
        return load(argv)


@dataclass(frozen=True)
class Option:
    name: str            # field in Config, on the command line --name (with - instead of _)
    env: str             # environment variable and key in the configuration file
    kind: str            # str, path, int, float, bool, list or a choice "A|B|C"
    help: str
    lo: float | None = None
    hi: float | None = None

    @property
    def key(self) -> str:
        """Name in the configuration file: the environment variable without MS_ (MS_PORT -> PORT)."""
        return self.env[3:] if self.env.startswith("MS_") else self.env


OPTIONS = (
    Option("host", "MS_HOST", "str", "address to listen on (0.0.0.0 = all)"),
    Option("port", "MS_PORT", "int", "port of the web interface", 0, 65535),
    Option("data_dir", "MS_DATA_DIR", "path", "folder for the cache and the playlist"),
    Option("title", "MS_TITLE", "str", "name shown at the top of the web interface"),
    Option("language", "MS_LANGUAGE", "auto|de|en",
           "language: auto = web interface in the browser's language, log in the system language; "
           "de or en = this language (everyone can still switch the web interface)"),
    Option("log_level", "MS_LOG_LEVEL", "DEBUG|INFO|WARNING|ERROR", "log level"),
    Option("discovery", "MS_DISCOVERY", "bool", "find speakers automatically via mDNS"),
    Option("speaker_hosts", "MS_SPEAKER_HOSTS", "list", "fixed IP addresses of speakers, comma-separated"),
    Option("public_url", "MS_PUBLIC_URL", "str",
           "address under which the speakers reach this server, e.g. http://192.168.1.10:8088 (empty = automatic)"),
    Option("auth", "MS_AUTH", "str", "login as USER:PASSWORD (empty = no login)"),
    Option("allowed_hosts", "MS_ALLOWED_HOSTS", "list",
           "additional host names for the web interface, DNS rebinding protection (* = no check)"),
    Option("allowed_sites", "MS_ALLOWED_SITES", "list", "sites links may come from (* = everything yt-dlp supports)"),
    Option("queue_limit", "MS_QUEUE_LIMIT", "int", "at most this many titles in the playlist", 1, 10_000),
    Option("playlist_limit", "MS_PLAYLIST_LIMIT", "int", "take at most this many titles from an imported playlist", 1, 500),
    Option("history_limit", "MS_HISTORY_LIMIT", "int", "this many played titles stay in the history", 5, 500),
    Option("max_duration_min", "MS_MAX_DURATION_MIN", "int", "longest allowed title in minutes", 1, 24 * 60),
    Option("max_filesize_mb", "MS_MAX_FILESIZE_MB", "int", "largest allowed file per title in MB", 10, 100_000),
    Option("cache_max_files", "MS_CACHE_MAX_FILES", "int", "at most this many titles stay in the cache (0 = only the size counts)",
           0, 1_000_000),
    Option("cache_max_gb", "MS_CACHE_MAX_GB", "float", "size of the cache in GB", 0.1, 100_000),
    Option("prefetch", "MS_PREFETCH", "int", "download this many titles after the current one in advance", 0, 20),
    Option("download_workers", "MS_DOWNLOAD_WORKERS", "int", "download this many titles at the same time", 1, 6),
    Option("ytdlp", "MS_YTDLP", "str", "path to yt-dlp (empty = find automatically)"),
    Option("ffmpeg", "MS_FFMPEG", "str", "path to ffmpeg (empty = find automatically)"),
    Option("ffprobe", "MS_FFPROBE", "str", "path to ffprobe (empty = find automatically)"),
    Option("js_runtime", "MS_JS_RUNTIME", "str",
           "JavaScript runtime for yt-dlp, e.g. deno:/usr/local/bin/deno (empty = find automatically)"),
)
AUTO_DETECT = {"ytdlp", "ffmpeg", "ffprobe", "js_runtime"}
# Known in configuration files, but not for the server itself (read by the Docker start script)
OTHER_KEYS = {"YTDLP_AUTO_UPDATE"}
# Variables Docker Compose itself reads from .env; no warning for those
FOREIGN_PREFIXES = ("COMPOSE_", "DOCKER_")
# Set in the Docker image: Docker Compose hands config.env and .env to the container as environment
# variables, so there the settings are also read from the environment without the MS_ prefix
PLAIN_ENV_SWITCH = "MS_READ_PLAIN_ENV"


class ConfigError(Exception):
    pass


def parse_bool(raw: str) -> bool:
    value = raw.strip().lower()
    if value in ("1", "true", "yes", "ja", "on"):
        return True
    if value in ("0", "false", "no", "nein", "off"):
        return False
    raise ConfigError("expected 1 or 0 (or true/false, on/off)")


def parse_list(raw: str) -> list[str]:
    return [part.strip().lower() for part in re.split(r"[,;\s]+", raw) if part.strip()]


def convert(option: Option, raw: str):
    kind = option.kind
    try:
        if kind == "bool":
            return parse_bool(raw)
        if kind == "list":
            return parse_list(raw)
        if kind in ("int", "float"):
            value = int(raw) if kind == "int" else float(raw.replace(",", "."))
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError
        elif "|" in kind:
            for choice in kind.split("|"):
                if raw.strip().lower() == choice.lower():
                    return choice
            raise ConfigError("allowed: " + kind.replace("|", ", "))
        else:
            return raw
    except ValueError:
        raise ConfigError("not a number") from None
    if option.lo is not None and value < option.lo or option.hi is not None and value > option.hi:
        clamped = min(max(value, option.lo), option.hi)
        print(f"music_streamer: {option.key}={raw} is outside {option.lo:g}–{option.hi:g}, using {clamped:g}",
              file=sys.stderr)
        value = type(value)(clamped)
    return value


def read_config_file(path: Path | str) -> dict[str, str]:
    """NAME=VALUE lines; empty lines and lines starting with # or ; are comments. Returns the values by
    the name of the setting (PORT); the names with MS_ from older files are accepted as well."""
    try:
        lines = Path(path).expanduser().read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file {path}: {exc.strerror or exc}") from None
    known = {option.key for option in OPTIONS} | OTHER_KEYS
    values = {}
    for number, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f"{path}, line {number}: expected NAME=VALUE")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        name = key[3:] if key.startswith("MS_") and key[3:] in known else key
        if name not in known and not key.startswith(FOREIGN_PREFIXES):
            print(f"music_streamer: {path}, line {number}: unknown setting {key} (typo?)", file=sys.stderr)
        values[name] = value
    return values


def config_files(explicit: str | None) -> list[Path]:
    """Configuration files in load order; values from later files override earlier ones."""
    if explicit:
        return [Path(explicit).expanduser().absolute()]
    standard = PROJECT_DIR / STANDARD_CONFIG
    if standard.is_file():   # running from a source checkout
        return [path for path in (standard, PROJECT_DIR / LOCAL_CONFIG) if path.is_file()]
    user = user_config_file()
    return [user] if user.is_file() else []


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="music-streamer",
        description="LAN jukebox for YouTube and SoundCloud links. The [brackets] name the setting in the "
                    "configuration file; as an environment variable it carries the prefix MS_ (PORT -> MS_PORT).",
        epilog=f"Configuration files: {STANDARD_CONFIG} and {LOCAL_CONFIG} in the project folder (source checkout) "
               f"or {user_config_file()} (installed package), or the file given with --config.")
    for option in OPTIONS:
        text = f"{option.help} [{option.key}]"
        if option.name == "speaker_hosts":
            parser.add_argument("--speaker", dest=option.name, action="append", metavar="IP",
                                help=f"IP address of a speaker, can be given several times [{option.key}]")
            continue
        flag = "--" + option.name.replace("_", "-")
        if option.kind == "bool":
            parser.add_argument(flag, dest=option.name, action=argparse.BooleanOptionalAction, help=text)
        else:
            metavar = "{" + option.kind.replace("|", ",") + "}" if "|" in option.kind else \
                {"int": "N", "float": "NUMBER", "list": "LIST", "path": "FOLDER"}.get(option.kind, "TEXT")
            parser.add_argument(flag, dest=option.name, metavar=metavar, help=text)
    parser.add_argument("--config", metavar="FILE",
                        help="read the settings from this file instead of the standard configuration [MS_CONFIG]")
    parser.add_argument("--print-config", action="store_true",
                        help="print the settings in effect (usable as a configuration file) and exit")
    parser.add_argument("--version", action="version", version=f"music-streamer {__version__}")
    return parser


def load(argv: list[str] | None = None) -> Config:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg, files = resolve(args)
    except ConfigError as exc:
        parser.exit(2, f"music_streamer: {exc}\n")
    if args.print_config:
        try:
            print_config(cfg, files)
        except BrokenPipeError:   # e.g. with "| head"
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(0)
    return cfg


def resolve(args: argparse.Namespace) -> tuple[Config, list[Path]]:
    files = config_files(args.config or os.environ.get("MS_CONFIG", "").strip() or None)
    file_values: dict[str, tuple[str, Path]] = {}   # name -> (value, folder of the file it came from)
    for path in files:
        for key, value in read_config_file(path).items():
            file_values[key] = (value, path.parent)
    plain_env = os.environ.get(PLAIN_ENV_SWITCH, "").strip().lower() in ("1", "true", "yes", "on")
    cfg = Config()
    explicit = set()
    for option in OPTIONS:
        cli = getattr(args, option.name)
        base = None
        if cli is not None:
            if isinstance(cli, bool):
                setattr(cfg, option.name, cli)
                continue
            # on the command line, lists may be comma-separated or given several times
            raw = ",".join(cli) if isinstance(cli, list) else cli
            source = "--" + option.name.replace("_", "-")
        else:
            raw, source = (os.environ.get(option.env) or "").strip(), option.env
            if not raw and plain_env:
                raw, source = (os.environ.get(option.key) or "").strip(), option.key
            if not raw and option.key in file_values:
                raw, base = file_values[option.key][0].strip(), file_values[option.key][1]
                source = option.key
        if not raw:
            continue
        explicit.add(option.name)
        try:
            value = convert(option, str(raw))
        except ConfigError as exc:
            raise ConfigError(f"{source}={raw!r}: {exc}") from None
        if option.kind == "path":
            # relative paths in a configuration file are relative to the folder of that file
            value = (base / Path(value).expanduser()) if base else Path(value).expanduser()
        setattr(cfg, option.name, value)

    cfg.data_dir = Path(cfg.data_dir).expanduser()
    if cfg.public_url:
        cfg.public_url = cfg.public_url.rstrip("/")
        if not re.match(r"^https?://[^/\s]+$", cfg.public_url):
            raise ConfigError(f"PUBLIC_URL={cfg.public_url!r}: expected e.g. http://192.168.1.10:8088 (without a path)")
    else:
        cfg.public_url = None
    if cfg.auth:
        user, sep, password = cfg.auth.partition(":")
        if not (user and sep and password):
            raise ConfigError("AUTH needs the form USER:PASSWORD")
    # Tools: empty = find automatically
    if "ytdlp" not in explicit:
        cfg.ytdlp = _find_ytdlp()
    if "ffmpeg" not in explicit:
        cfg.ffmpeg = shutil.which("ffmpeg")
    if "ffprobe" not in explicit:
        cfg.ffprobe = shutil.which("ffprobe")
    if "js_runtime" not in explicit:
        cfg.js_runtime = _find_js_runtime()
    return cfg, files


def print_config(cfg: Config, files: list[Path]) -> None:
    source = ("read from " + ", ".join(str(p) for p in files)) if files else "no configuration file, built-in defaults"
    print(f"# Music Streamer {__version__} – {source}")
    for option in OPTIONS:
        value = getattr(cfg, option.name)
        if option.name == "auth" and value:
            value = value.partition(":")[0] + ":***"
        elif isinstance(value, bool):
            value = "1" if value else "0"
        elif isinstance(value, list):
            value = ",".join(value)
        elif isinstance(value, float):
            value = f"{value:g}"
        value = "" if value is None else str(value)
        if re.search(r"[\s#\"'\\$]", value):
            value = f"'{value}'"
        print(f"\n# {option.help}\n{option.key}={value}")


def _find_ytdlp() -> str:
    # Prefer the yt-dlp from the same virtual environment as this service
    candidate = Path(sys.executable).parent / "yt-dlp"
    if candidate.exists():
        return str(candidate)
    return shutil.which("yt-dlp") or "yt-dlp"


def _find_js_runtime() -> str | None:
    """yt-dlp needs a JavaScript runtime for YouTube (Deno preferred, otherwise Node ≥ 22)."""
    deno = shutil.which("deno")
    if deno:
        return f"deno:{deno}"
    node = shutil.which("node")
    if node:
        try:
            out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=5).stdout
            major = int(out.strip().lstrip("v").split(".")[0])
            if major >= 22:
                return f"node:{node}"
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None
