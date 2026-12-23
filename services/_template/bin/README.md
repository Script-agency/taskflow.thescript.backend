# Taskflow extension template

Copy this directory into `services/<extension-name>/bin`, update `manifest.json`,
and implement the extension in `main.py`. The HTTP contract includes `/health`
and authenticated `POST /__events`.
