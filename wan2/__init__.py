"""Wan2.2-Wan2-Control renderer (reference image + driving video -> 720×1280 at 30fps), ported from the temo repo.

adapter.py, installer.py and plate_key.py run in the app's main venv (render queue, auto-install, plate cache key).
Everything else runs only in the engine's own env (engines/Wan2/.venv), inside wan2/render_server.py."""
