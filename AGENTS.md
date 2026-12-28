# Repository Guidelines

## Project Structure

PC Monitor Workbench is a Windows hardware monitor with a desktop tray app and a LAN dashboard. `app.py` owns the Tkinter window, tray, and embedded service startup. `server.py` collects sensors and serves the dashboard and JSON APIs. `pawnio_client.py` wraps the PawnIO driver. `pc-monitor-workbench.html` contains the dashboard’s HTML, CSS, and JavaScript.

Tests live at the root in `test_compat.py` and `test_page.js`. `assets/` holds the desktop icons, `vendor/pawnio/` holds the installer and driver modules, and `vendor/ref/` holds reference implementations. Development logs live in `docs/`. The packaged executable lives at `dist/PC-Monitor.exe`.

## Build and Run

- `python app.py` launches the desktop app from source. Install Pillow and pystray for tray support.
- `python server.py 188` runs the service directly. Open `http://127.0.0.1:188/` for the dashboard. Use an elevated terminal when checking PawnIO-backed sensors.
- `build-exe.bat` packages the desktop app with PyInstaller. Check that the batch file’s hard-coded Python 3.12 path matches your installation before building.

## Coding Style

Use four spaces in Python and follow the existing `snake_case` function and `PascalCase` class names. Use two spaces and `camelCase` for new dashboard JavaScript. Preserve sensor units and source labels. Represent unavailable readings as `None` in Python and `null` in JSON so the dashboard can show `—`.

## Testing

- Run `python test_compat.py` on Windows. Add sensor regression cases using the existing fake devices and descriptive `check(...)` labels. Cover the unavailable-reading path when changing a provider fallback.
- Save a running service’s `/api/sensors` response as `snapshot.json`. Run `node test_page.js snapshot.json apu` and repeat with `nvidia` and `amd-dgpu`. The script uses a stub DOM to exercise dashboard rendering.

## Commits and Pull Requests

Use short, imperative commit subjects such as `Fix GPU power fallback`. In pull requests, summarize the change, link the issue when applicable, and report the checks you ran. For sensor changes, identify the hardware or simulated profile used. Include screenshots for visible desktop or dashboard changes.
