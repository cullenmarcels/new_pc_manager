# PC Monitor Workbench

A focused, accurate Windows hardware monitoring tool: a desktop tray application (`PC-Monitor.exe`) plus a LAN web workbench.
Sensors are read directly (no HWiNFO / AIDA64 dependency); values that cannot be read are shown as `—` and never fabricated.

## Quick Start

1. Double-click `dist\PC-Monitor.exe` (admin manifest; triggers UAC — CPU temperature/power, fan speed and memory clock need elevated access to the kernel driver).
2. On first launch it requests a firewall rule for the service port (default 188; editable in the window with hot-switching, persisted to `%APPDATA%\PC-Monitor\config.json`).
3. The window shows the LAN/local addresses. Tray menu: Show Main Window (default) / Open Monitor Page / Copy LAN Address / Change Port… / Re-detect Sensors / Export Diagnostic Report / Start with Windows / Exit.
4. Alternatively run `start-lan.bat` (self-elevates via UAC) to start `server.py` from source, then open `http://<host-ip>:188/`.
5. If the PawnIO kernel driver is missing, "Re-detect Sensors" or the Hardware Inventory panel offers an install action (bundled `vendor/pawnio/PawnIO_setup.exe`, offline).

## Interface Languages

The UI supports **Simplified Chinese / Traditional Chinese / English** at runtime (no restart needed):

- On first launch, the desktop app uses the current Windows user's display language. On first visit, the dashboard uses the browser's preferred language. Unsupported languages fall back to Simplified Chinese.
- Use the desktop window's top-right language button or the tray's **Language** menu. The desktop app and the dashboard opened via **Open Monitor Page** share the last manual choice, which is saved in `%APPDATA%\PC-Monitor\config.json` and applied while both are running.
- Dashboards opened via a LAN address store their language in the current browser. Use the three-button selector in the dashboard's top bar to switch languages.
- Source strings remain Simplified Chinese in code; `i18n.json` maps them to English phrases and Traditional Chinese characters/terms at runtime. Code comments and docstrings are in English.

## Features

- **Desktop window** (`app.py`, tkinter + pystray tray): staged startup status, uptime, LAN/local address cards, service port setting, sensor access list, "Start with Windows" toggle, Hardware Inventory panel (three groups + re-detect + export diagnostics), single-instance detection and window restore.
- **Web workbench** (`pc-monitor-workbench.html`, served by `server.py`):
  - CPU card: temperature / load / package power plus fan speed in the subtitle; second line "Current Frequency xxxx MHz".
  - Memory card: usage plus dynamic memory controller clock (same basis as CPU-Z, e.g. 1592.2 MHz); falls back to the SMBIOS configured value with an explicit label when dynamic clock is unavailable.
  - GPU card: temperature, power (discrete cards), core clock, memory clock, fan; supports AMD ADL (OverdriveN / Overdrive5 / PMLog) and NVIDIA NVML; integrated GPUs never fabricate power or VRAM clock.
  - Real-time temperature chart, power breakdown, component status table (CPU / GPU / Memory / Main Disk, including main disk temperature), real-time network throughput, interface status list, alerts and events, threshold dialog, responsive mobile layout.
- **Data sources** (`server.py`):
  - CPU temperature: AMD SMN `0x59800` (`AMDFamily17.bin`); Intel MSR DTS `0x1B1/0x1A2` (`IntelMSR.bin`).
  - CPU power: AMD MSR `0xC001029B` energy counter delta (ESU scaling); Intel RAPL `0x606/0x611`.
  - CPU current frequency: MSR `0xC0010293` current P-state multiplier × measured BCLK; falls back to the Windows performance-counter effective frequency without PawnIO.
  - Memory clock: AMD SMN `0x50200 | (channel << 20)` ratio × measured BCLK (DDR4 `bits[6:0]/3`, DDR5 `bits[15:0]/100`); measured BCLK derives from RDTSC vs. nominal P0 frequency (includes spread-spectrum, e.g. 99.51 MHz).
  - CPU fan speed: PawnIO `LpcIO.bin` reads the Super I/O (ITE IT86xx/IT87xx incl. IT8772E/F, Nuvoton NCT677x/679x, NCT668x eSIO); calls `ioctl_find_bars` inside config mode to unlock HWM ports, probes both 0x2E/0x4E slots and all channels, takes the first non-zero reading; `fans.cpuChannels` in `/api/sensors` exposes every raw channel reading.
  - GPU: AMD ADL (`atiadlxx.dll`, OverdriveN temperature, PMLog power/clocks/fan); NVIDIA NVML (`nvml.dll`).
  - Other: PDH performance counters (CPU load/effective frequency, GPU utilization, disk throughput/busy, network throughput), `GlobalMemoryStatusEx`, SMBIOS Type 0/1/2/17 (`GetSystemFirmwareTable`), main disk temperature (`StorageDeviceTemperatureProperty`, readable without admin on NVMe).
- **Diagnostics**: `/api/health`, `/api/sensors`, `/api/inventory`; `collect_inventory()` / `inventory_text()` feed both the desktop Hardware Inventory panel and the diagnostic report (`pc-monitor-diagnostics.txt`).

## Directory Layout

```
new pc managemer/
├─ dist/PC-Monitor.exe          Ready-to-run PyInstaller single file (33.88 MB, built 16:39)
├─ app.py                       Desktop entry: tray + main window + hardware inventory window + embedded server
├─ server.py                    Collection service + page hosting + all sensor implementations
├─ pc-monitor-workbench.html    Monitoring front end (single file, no external dependencies; embeds zh-Hant / en runtime translation)
├─ i18n.json                    Translation tables: English phrase map, Traditional Chinese phrases/characters
├─ ui_i18n.py                   Desktop UI translation helper (widget tree translation + config persistence)
├─ pawnio_client.py             PawnIO driver/module access wrapper
├─ make_icon.py / assets/       Icon generator and assets (pcmon.ico / pcmon.png)
├─ vendor/pawnio/               PawnIO installer + modules (AMDFamily17.bin / IntelMSR.bin / LpcIO.bin)
├─ vendor/ref/                  Reference source snippets (LibreHardwareMonitor and others)
├─ build-exe.bat                One-click rebuild (PyInstaller with absolute paths and embedded resources)
├─ start-lan.bat                Start the service from source (self-elevates via UAC)
├─ setup-pawnio.bat             Standalone PawnIO driver installer (includes size/signature checks)
├─ test_compat.py               Compatibility and sensor logic tests (fake device stubs; AMD/Intel/NVIDIA/ADL/Super I/O/SMN)
├─ test_page.js                 Page rendering tests (Node DOM stub + three snapshot profiles)
├─ probe*.py / *_report.txt     On-device probe scripts and historical probe results (PawnIO/ADL/GPU power/ACPI)
├─ gpu_load.html                Early GPU load verification page
├─ docs/                        Development logs (consolidated from working memory)
└─ .workbuddy/memory/           Original working memory logs (English)
```

## Build and Test

```bat
:: Rebuild (requires local Python 3.12 + PyInstaller)
build-exe.bat

:: Compatibility tests
python test_compat.py

:: Page rendering tests (requires Node)
node test_page.js <snapshot.json> apu|nvidia|amd-dgpu
```

## Known Limits

- Test machines include a Beelink SER 5800H (APU iGPU, no Super I/O) and a desktop with an AMD Ryzen 9 5950X, Radeon RX 6900 XT, and MSI X570 motherboard.
- Intel CPUs and NVIDIA discrete GPUs are covered by unit tests and simulation. Hardware support and Super I/O fan readings depend on the installed devices and drivers.
- Without the kernel driver (PawnIO) or without admin rights, CPU temperature/power, CPU current frequency, dynamic memory clock and fan speed use documented fallbacks and label their source.
- GPU power is available only on AMD discrete cards exposing PMLog ASIC_POWER/GFX_POWER or on NVIDIA cards via NVML; APU iGPUs do not provide it.
- Port 188 is below 1024; Windows allows binding it. If occupied, the window prompts for a different port.

## Version Timeline (state at end of 2026-12-28)

| Time | Change |
|---|---|
| 16:39 | Removed multiplier and BCLK from page, desktop app and inventory; only current frequency remains; rebuilt `dist/PC-Monitor.exe` (33.88 MB) |
| 16:30 | Added CPU current frequency (app + page); memory controller clock switched to CPU-Z-equivalent measured-BCLK basis |
| 16:18 | Added fan speed to CPU card subtitle |
| 16:09 | Dynamic memory clock + Super I/O fan speed fix (`ioctl_find_bars`, dual slots, multi-channel) |
| 15:47 | Component table alignment fix + memory now shows frequency |
| 15:20 | Port 188, thresholds 95/102, main disk temperature, GPU clocks, rebuild |
