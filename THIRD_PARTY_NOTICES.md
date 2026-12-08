# Third-party software

The Music Streamer itself is licensed under the MIT License (see [LICENSE](LICENSE)). It uses software from other projects. Of these, only the Archivo font is part of the repository; everything else is installed by `install.sh` or the `Dockerfile` from the official sources.

## Included in the repository

| Component | Author | License | License text |
|---|---|---|---|
| Archivo (font) | The Archivo Project Authors | SIL Open Font License 1.1 | `app/music_streamer/web/fonts/OFL-Archivo.txt` |

The icon `icon.svg` and the silent file `silence.mp3` belong to the project.

## Python packages

Direct dependencies from `requirements.txt` and the packages they pull in (versions checked in December 2026):

| Package | License |
|---|---|
| aiohttp | Apache-2.0 AND MIT |
| aiohappyeyeballs | PSF-2.0 |
| aiosignal, frozenlist, multidict, propcache, yarl | Apache-2.0 |
| attrs | MIT |
| PyChromecast | MIT |
| casttube | MIT |
| ifaddr | MIT |
| protobuf | BSD-3-Clause |
| zeroconf | LGPL-2.1-or-later |
| yt-dlp | Unlicense |
| yt-dlp-ejs | Unlicense AND MIT AND ISC |
| brotli | MIT |
| certifi | MPL-2.0 |
| charset-normalizer | MIT |
| idna | BSD-3-Clause |
| mutagen | GPL-2.0-or-later |
| pycryptodomex | BSD-2-Clause, partly public domain |
| requests | Apache-2.0 |
| urllib3 | MIT |
| websockets | BSD-3-Clause |

## Programs

| Program | License | Used for |
|---|---|---|
| yt-dlp | Unlicense | downloads the audio, runs as a separate process |
| FFmpeg | LGPL-2.1-or-later; the Debian/Ubuntu packages contain GPL parts (then GPL-2.0-or-later) | converts audio |
| Deno | MIT | JavaScript runtime yt-dlp needs for YouTube |
| Python | PSF-2.0 | runtime |

## What this means for redistribution

- Apart from the font, the repository contains no code from these projects. The packages are fetched from PyPI and the distribution's package sources during installation. The Music Streamer's MIT License is compatible with all licenses listed.
- yt-dlp (and with it mutagen) is called as a separate program, not linked into the Music Streamer's code.
- Publishing only the source code and the `Dockerfile` does not redistribute the third-party software: everybody builds their own image.
- Whoever distributes a **ready-built Docker image**, e.g. through a registry, also distributes FFmpeg and mutagen (GPL), zeroconf (LGPL) and certifi (MPL) inside it. Their terms then apply: include the license texts and make the source code of the packages available, for example by pointing to the Ubuntu and PyPI source packages of exactly the versions used.
