# Stream Clip A

Open-source (MIT) website that turns long videos into short clips for social media.

## Features
| | Guest | Signed in |
|---|---|---|
| Upload or paste a link | yes | yes |
| Cut by clip length or exact times | yes | yes |
| Clips per run | 3 | 40 |
| Output | 720x1280 | up to 1080p; 9:16, 4:5, 1:1, 16:9 |
| Framing options, headline, handle, .srt captions | | yes |
| Smart cuts on pauses, audio levelling, zip download, history | | yes |

## Run it
Needs Python 3.9+ and [ffmpeg](https://ffmpeg.org/download.html).

    pip install -r requirements.txt   # yt-dlp, for YouTube/Vimeo etc. links
    python app.py                     # open http://127.0.0.1:8000

Or with Docker:

    docker build -t stream-clip-a .
    docker run -p 8000:8000 -v stream-clip-a-data:/app/data stream-clip-a

## Settings (environment variables)
`HOST`, `PORT`, `STREAMCLIPA_MAX_MB` (2048), `STREAMCLIPA_MAX_MINUTES` (180), `STREAMCLIPA_HTTPS=1` (secure cookies behind HTTPS).

## Before putting it on the public internet
This is a small self-hosted app. Put it behind a reverse proxy with HTTPS and request/rate limits, and watch disk space
(signed-in users' files are kept; guest files are removed after 24 hours, when another job finishes).
There is no email verification or password reset. One video renders at a time.
Link imports depend on yt-dlp; keep it updated. Sites may block server downloads or forbid them in their terms.
Only clip content you own or have permission to reuse.

## Test
    python tests/test_app.py
