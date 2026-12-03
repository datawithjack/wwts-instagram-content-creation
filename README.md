# Moved

This pipeline now lives in the stats-app monorepo as `content/`, with its history:
https://github.com/datawithjack/windsurf-world-tour-stats-app/tree/dev/content

Its open issues were transferred there (#470). Photos are no longer in git: run
`python sync_photos.py` from `content/` to pull them from R2.

Do not commit here. This repo is archived once the VM worker goes live from the
monorepo (windsurf-world-tour-stats-app#472).
