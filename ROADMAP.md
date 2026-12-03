# Ezra Transcribe web roadmap

## Implemented

- Upload, resume, process, review, and download via one browser-based workflow.
- Profile-local job history, server-checked ownership, and automatic expiry.
- Configurable finite resource limits and an operator intake pause.
- Synthetic movie-length validation on an isolated host. The 4 GiB limit is a configured upper bound, not a performance or throughput promise.

## Public pilot

The hosted app is live. The public route passed a synthetic interrupted/resumed upload, real inference and TXT/SRT/VTT exports, profile isolation and deletion. Admission at exactly 4 GiB was accepted and one byte over was rejected; a full near-limit transfer on the hosted instance is still pending.

## Next public priorities

1. Run a full near-limit synthetic upload on the public host, including interruption and resume.
2. Measure the impact of larger jobs on shared hardware and adapt admission based on evidence.
3. Check real phones, difficult media and captions, and screen-reader workflows. Improve error recovery and launch documentation from measured results.

Private desktop tooling, meeting capture, and integrations are outside this web release.
