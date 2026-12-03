# Maintaining the public web repository

Update this repository as the standalone web release. Include only source needed by the web server and browser client, approved brand assets, public documentation, example configuration and synthetic tests. Do not import whole histories, deployment state, runtime binaries, model weights, real media, credentials or unrelated application code. This repository is not a backup of a particular deployment.

When preparing a release:

1. In a clean checkout, review the exact file and history diff. Inspect added assets and metadata, scan the complete outgoing history and worktree for secrets and internal deployment details, and check new third-party code or assets for provenance and applicable terms.
2. Test with `python3 -B -m unittest discover` and `node --test tests/public-web.test.mjs`. Exercise the local HTTPS fixture when changing routing, cookie or browser behavior. Verify real inference separately with known synthetic fixtures before asserting host compatibility.
3. Keep media processing, admission, workspace and retention behavior aligned with the intended release. Reconfirm settings advertised to visitors, and record the exact source, runtime, ingress revision, and test scope in the operator's release record.
4. Publish hosted links only after the service is independently reachable and a synthetic upload and export work through the intended HTTPS route. Update public docs if policy, supported inputs, or availability change.

The project sparrow PNG and orange E SVG originate in the project's initial brand assets and are included as app branding. Runtime tools, model weights and their distribution terms are separate from this source snapshot.
