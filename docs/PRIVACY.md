# How the app handles files

**Before uploading:** Only submit media you have permission to process. If the material is sensitive or governed by your employer, follow the applicable handling rules.

**Who can see job history:** Jobs are keyed to an opaque cookie for one browser profile on this site's hostname. Tabs in the same profile share that history. Other browsers, devices, and fresh private windows do not. If you clear the cookie, you lose access to earlier jobs; clearing it does not delete server data early. Someone using your same browser profile can access its job history while it is still available.

**Default retention:** Original media and working files are purged after processing reaches a terminal state. Unfinished uploads expire after 24 hours without progress, with a 48-hour absolute limit. Results and their in-app history expire after 72 hours. Check the live app for its actual policy and deadlines. Delete completed results from your workspace sooner using the app controls; downloads already saved on your own device are unaffected.

**For operators:** Run the public app with isolated state. Exclude the guest database, WAL, uploads, and exported or working media from logs, caches, and backups. See [Deployment](DEPLOYMENT.md) for required controls and release checks.
