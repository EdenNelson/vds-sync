# vds_sync

A Klipper / Z-Mod plugin for the FlashForge VDS filament dryer. On a Creator 5 / 5 Pro it sets each dryer chamber's material on the printer's own VDS screen from the material of the tools fed from that chamber, so the screen shows that material's recommended drying temperature and time. You press Start on the screen. The sync never starts drying.

> Hardware-tested on a Creator 5 Pro (firmware 2.0.2, dryer V1.0.5): status, start and stop with the screen on, the VDS_MAP dialog, and the chamber material write itself (tested by hand). VDS_SYNC and auto sync as a whole are tested against a simulated dryer only.

## Z-Mod

1. Until vds_sync is in the Z-Mod plugin catalog, add it to `mod_data/user.moonraker.conf`, then run `ENABLE_PLUGIN name=vds_sync`:
   ```ini
   [update_manager vds_sync]
   type: git_repo
   channel: dev
   path: /root/printer_data/config/mod_data/plugins/vds_sync
   origin: https://github.com/EdenNelson/vds-sync.git
   is_system_service: False
   primary_branch: main
   ```
2. Creator 5 / 5 Pro: plug the VDS into the printer as usual. The native screen can stay on (see "Shared port" below).
3. Run `VDS_MAP` and choose, for each tool, the chamber its spool sits in (A, B, or none if it is not in the dryer). The choice is saved across restarts. Tools are numbered 1–4, as on the screen.
4. Optional: copy options from [vds_sync.cfg](vds_sync.cfg) into `mod_data/user.cfg` under `[vds_sync]`. Before `DISABLE_PLUGIN name=vds_sync`, remove that section again.
5. If a Klipper update or reinstall removes the module (Klipper reports `Section 'vds_sync' is not a valid config section`), run `ENABLE_PLUGIN name=vds_sync` again.

Vanilla Klipper: put `vds_sync.py` in `klippy/extras/`, then add `[vds_sync]` with `serial:` set to a USB RS-485 adapter.

## Commands

| Command | Action |
|---|---|
| `VDS_STATUS` | State, temperature, humidity, minutes left and faults for each chamber |
| `VDS_START CHAMBER=A\|B\|BOTH TEMP=45..85 TIME=60..2880` | Start drying (TIME in minutes) |
| `VDS_STOP CHAMBER=A\|B\|BOTH` | Stop drying |
| `VDS_DEHUMIDIFY CHAMBER=A\|B\|BOTH ENABLE=0\|1` | The dryer's own dehumidify mode: when the chamber is idle and humidity rises above its threshold, the dryer heats that chamber to 50 °C by itself |
| `VDS_MAP` | Dialog: for each tool, the chamber its spool sits in (A / B / none) |
| `VDS_MAP TOOL=n CHAMBER=A\|B\|NONE` | Set it from the console or a macro; at most 2 spools per chamber |
| `VDS_SYNC [CHAMBER=A\|B\|BOTH]` | Set the screen's chamber material from that chamber's tools (default: every chamber with tools mapped). Does not start drying |
| `VDS_AUTO_SYNC ENABLE=0\|1` | On/off switch (saved): sync a chamber by itself when its tools' materials change. Also a button in the `VDS_MAP` dialog |

A chamber's materials are the types of the tools mapped to it with `VDS_MAP` that have filament loaded. An empty tool (shown as "/" on the screen) counts as nothing, and a chamber with no loaded tools is not changed. The temperature and time come from the screen's own table (`/usr/data/firmwareRes/config/filament_drying.conf`, edited when you change a material's values on the screen). When a chamber holds different materials, the one with the lowest drying temperature is chosen so that no spool softens; on a tie, the longer time. A chamber with a material that is not in the table is not changed. A chamber that is drying is not changed either, as on the screen.

Auto sync acts once per change (a material change has to be seen 3 times in a row, 15 s, before it counts), and only when the printer is idle. A material you pick on the screen afterwards is kept. Nothing is synced right after a Klipper restart.

The screen shows the synced material, with its temperature and time, the next time a VDS page is opened (the chamber pages and Dual Dry); if one was open during the sync, leave it and open it again. Pick a material once on the screen before the first sync (that creates `device_config.conf`).

Status for Fluidd / Mainsail / Home Assistant: `printer.vds_sync`, with `connected`, `mode` (shared/exclusive), `waiting`, `version`, `auto_sync`, `tools_a` / `tools_b`, `material_a` / `material_b` (last synced), `chamber_a` and `chamber_b` (state, mode, humidity, temperature, minutes_left, dehumidify, usage_minutes, and the fault flags).

## Shared port (Creator 5 / 5 Pro, screen on)

With the native screen on, the stock screen program (firmwareExe) keeps the dryer port open and polls the dryer about 9 times a second. RS-485 allows only one talker at a time, and the stock program offers no dryer API. So for each exchange, the plugin briefly freezes the stock program, talks to the dryer, and resumes it:

- Each exchange pauses the screen for 0.3–1 s.
- Status is read every 30 s (`shared_poll_interval`) and after each command.
- **Nothing is frozen while the printer is printing or busy**, nor for 60 s after the toolhead was last busy, nor in the first 10 s after Klipper starts. Dryer commands and syncs are refused then, and auto sync waits until the printer is idle.
- If the bus carries anything other than plain status replies when the plugin wants to talk (a command from the stock VDS tab, a dryer firmware update), the plugin writes nothing and tries again later. If the dryer stops answering, the plugin waits 5 minutes before trying again.
- The bytes the stock program was owed are returned to it before it resumes.
- If Klipper is killed mid-exchange, a small watchdog process resumes the stock program at once.
- The stock VDS tab keeps working and shows what the plugin started.
- A sync freezes the screen program for a moment and writes the chamber's material into it, at a fixed address checked for firmware 2.0.2 (any other build is refused), and into `device_config.conf`. None of the screen program's code is run. With the screen off, only `device_config.conf` is written; the screen reads it when it starts.

With the screen off (`DISPLAY_OFF`), or with a USB RS-485 adapter (`serial: /dev/ttyUSB0`; CH340, CP2102 or PL2303, since the C5 kernel has no FTDI driver), the plugin owns the port and reads status every 2 s (`poll_interval`).

## Things to know

- The dryer has its own protections: over-temperature, sensor faults, the fan check and a watchdog. It keeps running when Klipper restarts (`RESTART`, `FIRMWARE_RESTART`) or loses the link, so use `VDS_STOP` to stop it. On a Klipper shutdown (an error or `M112`), the plugin stops any running chamber if the link still works. `VDS_STOP` works in shutdown state too.
- The temperature the dryer reports is a display value. It reads exactly the target when within ±2 °C, so do not use it as a safety check.
- The dryer accepts only 45–85 °C and 60–2880 minutes. It ignores anything else silently, and the plugin rejects such values before sending them.
- The plugin only ever sends status, version, start, stop and dehumidify commands. It never sends commands that change dryer firmware or factory settings.

## Tests

`python3 -m unittest discover -s tests` uses a simulated dryer, so no printer or dryer is needed.

## License

GPLv3
