<p><img src="public_web/ezra-sparrow.png" width="92" alt="Ezra sparrow"></p>

# Ezra Transcribe

Turn audio and video into text. Upload one file, review the transcript or captions, and download the result as TXT, SRT, or VTT. No account is needed. This repository contains the standalone web app. The hosted web app is live as a monitored pilot.

[Try Ezra Transcribe](https://transcribe.r3dth3ging3rlabs.com/) · [Project page](https://r3dth3ging3rlabs.com/projects/ezra-transcribe/) · [How the web app handles files](docs/PRIVACY.md) · [Deploy and operate it](docs/DEPLOYMENT.md) · [Roadmap](ROADMAP.md)

## What it does

- Accepts supported audio and video, including MP4, MOV, MKV, WebM, MP3, WAV, and FLAC. The default limit is **4 GiB per file and 3 hours of media**; the app displays its actual configured limits.
- Uploads in resumable 4 MiB chunks. Return to the same browser profile and reselect the original file to continue a saved partial upload while it is still available.
- Detects language or uses one you choose. Review captions, select an audio track when using caption mode, and export a copy.
- Keeps each browser profile's server-backed job history separate. No account sync, public share links, or live recording features are included.

FFmpeg extracts audio in an isolated process. whisper.cpp with Whisper Small Multilingual performs transcription on the host. The app does not require a third-party transcription API. Transcripts are machine-generated: always review important names, figures, and captions.

## Hosted pilot

The public route was verified with a resumable 8 MiB synthetic upload, real transcription and TXT/SRT/VTT downloads. We checked deletion, browser-profile isolation, and the 4 GiB admission boundary. The live upload and download flow also passed in a 390 px desktop Edge viewport; that is not a physical-phone test. A 1 GiB, two-hour synthetic file completed end to end on a separate preview host, not the public host. Sustained capacity, full near-limit transfers, and physical iOS and Android coverage are still being measured.

## Develop locally

Use Python 3.11+ and Node.js 22+. The unit tests do not need a GPU or model weights.

```sh
python3 -B -m unittest discover
node --test tests/public-web.test.mjs
```

For an isolated browser fixture with temporary data and **canned output**, see the [local development instructions](docs/DEPLOYMENT.md#local-browser-fixture). Production requires Linux, a tested NVIDIA CUDA runtime, and a dedicated HTTPS ingress.

## Repository scope

Application source and the Ezra artwork are included. Runtime binaries, model weights, deployment secrets, visitor data, and recordings are not included. Third-party tools and models have their own terms. Public visibility itself does not grant a reuse license.
