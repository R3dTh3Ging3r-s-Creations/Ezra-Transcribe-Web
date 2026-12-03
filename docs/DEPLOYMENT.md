# Deploy and operate Ezra Transcribe

The service is designed for Linux with Python 3.11+, a validated NVIDIA CUDA setup, a trusted local HTTPS reverse proxy, FFmpeg and ffprobe, bubblewrap, and a CUDA-enabled whisper.cpp build. The repository does not include binaries or a model download. Use known sources and verify versions, paths and model integrity before exposing uploads. The reference inference configuration uses a CUDA-enabled whisper.cpp 1.9.5 command-line build and the Whisper Small Multilingual `ggml-small.bin` with SHA-256 `1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b`. Treat driver, CUDA, FFmpeg, sandbox and ingress settings as part of a separately recorded, tested deployable configuration.

## Local browser fixture

Run the tests in the README first. For synthetic UI validation, use a disposable HTTPS certificate/key for loopback and run:

```sh
python3 -B public_launch.py --fixture --fixture-result --port 8787 \
  --fixture-cert /absolute/path/loopback.crt \
  --fixture-key /absolute/path/loopback.key
```

Trust the temporary loopback certificate in a disposable browser profile, then open `https://127.0.0.1:8787/`. This starts a separate loopback-only server with ephemeral data and canned transcription. Do not submit actual media to a fixture or expose it beyond loopback.

## Production outline

1. Install an immutable app tree and reviewed media tools. Use the [sample systemd unit](../ops/public/ezra-transcribe-public.service) and [environment template](../ops/public/public.env.example) as examples, not a complete ingress configuration. Point to the installed native tools, chosen GPU UUID and exact trained model. The launcher verifies the checksum of the supported Whisper Small model.
2. Use a dedicated non-root service user and mode 0700 state directory. Create `.ezra-public-root` there containing exactly `ezra-public-v1` plus a newline. Use new state only. Keep the runtime, configuration, sockets and guest state separate from other apps. Verify clock synchronization. As the service user, run `python3 -B public_launch.py --check` with the production settings; this checks prerequisites and starts neither inference nor a listener.
3. Configure the intended canonical HTTPS origin and a dedicated local proxy identity that can connect to `/run/ezra-transcribe-public/http.sock`. The worker checks the peer UID. Preserve the exact request Host and Origin headers. Do not allow direct clients to reach the socket. Bound request time, connections and admission, forbid shared caches for job and upload responses, and exclude content, cookies and identifiers from operational logs. Allow the 4 MiB upload chunks but do not allow unbounded bodies.
4. Before opening intake, prove empty-first startup, browser ownership, upload/resume, processing and exports, physical cleanup and expiry, isolation from other apps, disk safety, and resource behavior at the intended caps. Test on real desktop and mobile devices; test both stopping intake and taking the public route offline. Prepare a recovery copy of code, verified runtime and non-secret configuration, never visitor data. Restore it with empty disposable state and test it.
5. Operate with ready, bounded capacity. Before announcing a launch, perform an outside-in TLS and synthetic browser smoke test against the intended URL, and recheck storage and error rates. Use the [file handling policy](PRIVACY.md) to validate exact configured behavior.

## Operator controls

The app initializes intake closed. Under the app service identity, run `python3 -B ops/public/control_intake.py --data /absolute/dedicated/root status`. Use the same command with `freeze` to pause intake and `reopen` only after verification and operator approval. A freeze bounds existing transfers; it does not grant new leases. Leave result access and background cleanup intact during a normal pause. For a privacy incident, isolate the public route at ingress and serve a static maintenance response without forwarding to another app.

## Hosted pilot and qualification

The official hosted service is open as a monitored pilot. Verified checks include a synthetic 8 MiB resume through HTTPS, actual inference and TXT/SRT/VTT, browser-profile isolation, terminal source purge, deletion and rejection above the 4 GiB admission cutoff. The full-size transfer, sustained shared-hardware load and physical mobile checks remain open. Do not read pilot availability as a published performance or concurrency guarantee, or use it to waive the deployment checks for other installations.

## Default policy

4 GiB per file, up to three hours, in 4 MiB chunks. Incomplete-upload reservations share an 8 GiB budget. Filesystem free-space limits, a fixed-size queue, per-workspace reservations and bounded worker deadlines still apply. Operator overrides use the `EZRA_PUBLIC_<FIELD>` variables from `PublicPolicy`; verify the resulting browser policy before changing capacity.
