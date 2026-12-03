# Ezra Transcribe web roadmap

## Implemented

- Upload, resume, process, review, and download via one browser-based workflow.
- Profile-local job history, server-checked ownership, and automatic expiry.
- Configurable finite resource limits and an operator intake pause.
- Synthetic movie-length validation on an isolated host. The 4 GiB limit is a configured upper bound, not a performance or throughput promise.

## Next public priorities

1. Verify the exact deployed host and ingress with synthetic workloads, including a near-limit interruption and resume.
2. Measure the impact of larger jobs on shared hardware and adapt admission based on evidence.
3. Check real phones, difficult media and captions, and screen-reader workflows. Improve error recovery and launch documentation from measured results.

Private desktop tooling, meeting capture, and integrations are outside this web release.
