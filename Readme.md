# vds_sync

A Klipper / Z-Mod plugin for the FlashForge VDS filament dryer. On a Creator 5 / 5 Pro it sets each dryer chamber's material on the printer's own VDS screen from the material of the tools fed from that chamber, so the screen shows that material's recommended drying temperature and time. You press Start on the screen. The sync never starts drying.

Made for the Creator 5 / 5 Pro with Z-Mod and the stock screen. Tested on a Creator 5 Pro with stock firmware 2.0.2 and a VDS with firmware V1.0.5.

### Firmware support

| Printer | Stock firmware | Material sync |
|---|---|---|
| Creator 5 Pro | 2.0.2 | tested |
| Creator 5 Pro | 2.0.0, 1.9.9 | should work, not tested |
| Creator 5 | 2.0.2, 2.0.0, 1.9.9 | should work, not tested (that the Creator 5 has a working VDS port is not verified) |

"Should work" comes from a static comparison of each version's stock screen program with the tested one. Any other screen build (for example 2.0.1) is detected and the sync refuses with `stock screen build <md5> is not supported, please report it`. Status, start and stop don't depend on the build. Please [open an issue](https://github.com/EdenNelson/vds-sync/issues) with your printer, firmware version and the result, whether it worked or not.

### Tested on the printer (screen on)

- `VDS_STATUS`, `VDS_START`, `VDS_STOP`, with the stock screen sharing the port
- `VDS_MAP` from the console and as a dialog, the 2-spools-per-chamber limit, the auto sync button
- `VDS_SYNC` and auto sync: chamber materials set on the stock screen and shown on its chamber pages and in Dual Dry; empty tools ignored; PAHT-CF, ASA-CF and BVOH named correctly; a sync refused while chambers were drying, and while the printer was busy after a restart

### Tested on the printer (screen off, `DISPLAY_OFF`)

- Exclusive port use, `VDS_STATUS`, `VDS_START` / `VDS_STOP`, `VDS_DEHUMIDIFY` off and on
- `VDS_SYNC` (writes `device_config.conf` only; the stock screen loads it at its next start) and auto sync after a material change made with Z-Mod's `CHANGE_ZCOLOR`
- Stop on a Klipper shutdown (`M112`) with a chamber running

### Not tested on the printer yet

- A USB RS-485 adapter
- Behaviour during a print (the "printer busy" refusal was seen only after a restart)
- Vanilla Klipper: not tested, and no test is planned. Reports are welcome.

## Z-Mod

1. Run `PLUGINS` and turn on vds_sync. If your Z-Mod's plugin list doesn't have it yet, add this to `mod_data/user.moonraker.conf` and run `ENABLE_PLUGIN name=vds_sync` instead (if you later turn it on from `PLUGINS`, delete this block first):
   ```ini
   [update_manager vds_sync]
   type: git_repo
   channel: stable
   path: /root/printer_data/config/mod_data/plugins/vds_sync
   origin: https://github.com/EdenNelson/vds-sync.git
   is_system_service: False
   primary_branch: main
   ```
   Updates come as tagged releases through the update manager. After an update, restart Klipper (`FIRMWARE_RESTART`, not while printing) to load the new version.
2. Creator 5 / 5 Pro: plug the VDS into the printer as usual. The native screen can stay on (see "Shared port" below).
3. Run `VDS_MAP` and choose, for each tool, the chamber its spool sits in (A, B, or none if it is not in the dryer). The choice is saved across restarts. Tools are numbered 1–4, as on the screen.
4. Optional: copy options from [vds_sync.cfg](vds_sync.cfg) into `mod_data/user.cfg` under `[vds_sync]`. Once `VDS_AUTO_SYNC` or the dialog button has been used, the saved switch wins over `auto_sync:`. Before `DISABLE_PLUGIN name=vds_sync`, remove that section again.
5. If a Klipper reinstall removes the module, Klipper stops with `Section 'vds_sync' is not a valid config section` and runs no macros until the config loads. In the Fluidd / Mainsail config editor, delete the `[include plugins/vds_sync/vds_sync.cfg]` line from `mod_data/plugins.cfg` and any `[vds_sync]` section from `mod_data/user.cfg`, restart Klipper, then run `ENABLE_PLUGIN name=vds_sync` again.

Vanilla Klipper (untested): put `vds_sync.py` in `klippy/extras/`, then add `[vds_sync]` with `serial:` set to a USB RS-485 adapter. `VDS_SYNC` needs the Creator 5 stock screen and reports an error without it.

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

A chamber's materials are the types of the tools mapped to it with `VDS_MAP` that have filament loaded. With the screen on, the types are read from the screen's own `filament.json` with the screen's material list. With the screen off, they come from Z-Mod's `zmod_color`, which named materials from PAHT-CF onwards wrongly on the Creator 5 before Z-Mod 1.7.9; use 1.7.9 or later with the screen off. An empty tool (shown as "/" on the screen) counts as nothing, and a chamber with no loaded tools is not changed. The temperature and time come from the screen's own table (`/usr/data/firmwareRes/config/filament_drying.conf`, edited when you change a material's values on the screen). When a chamber holds different materials, the one with the lowest drying temperature is chosen so that no spool softens; on a tie, the longer time. A chamber with a material that is not in the table is not changed. A chamber that is drying is not changed either, as on the screen.

Auto sync acts once per change: a filament load or unload, or a material change, on any tool mapped to a chamber, or a `VDS_MAP` change that leaves a loaded tool in the chamber. Loading filament counts even when the chamber's materials look the same, because the screen gives a loaded tool its last material; if that is wrong, set the right one on the screen and auto sync runs again. A change has to be seen in 3 checks 5 s apart (10–15 s) before it counts. With the screen sharing the port, it waits until the printer is idle, and a sync that fails because the printer or the dryer link was busy is tried again. Other errors (for example an unsupported screen build) are reported once per change. A material you pick on the screen afterwards is kept. Nothing is synced right after a Klipper restart.

The screen shows the synced material, with its temperature and time, the next time a VDS page is opened (the chamber pages and Dual Dry); if one was open during the sync, leave it and open it again. Pick a material once on the screen before the first sync (that creates `device_config.conf`).

Status for Fluidd / Mainsail / Home Assistant: `printer.vds_sync`, with `connected`, `mode` (shared/exclusive), `waiting`, `version`, `auto_sync`, `tools_a` / `tools_b`, `material_a` / `material_b` (last synced since Klipper started; not updated by a choice on the screen), `chamber_a` and `chamber_b` (state, mode, humidity, temperature, minutes_left, dehumidify, usage_minutes, and the fault flags).

## Shared port (Creator 5 / 5 Pro, screen on)

With the native screen on, the stock screen program (firmwareExe) keeps the dryer port open and polls the dryer about 9 times a second. RS-485 allows only one talker at a time, and the stock program offers no dryer API. So for each exchange, the plugin briefly freezes the stock program, talks to the dryer, and resumes it:

- Each exchange pauses the screen, usually for under 1 s and at most about 2.5 s (when the stock program is slow to stop).
- Status is read every 30 s (`shared_poll_interval`) and after each command.
- **Nothing is frozen while the printer is printing or busy**, nor for 60 s after the toolhead was last busy, nor in the first 10 s after Klipper starts. Dryer commands and syncs are refused then, and auto sync waits until the printer is idle.
- If the bus carries anything other than plain status replies when the plugin wants to talk (a command from the stock VDS tab, a dryer firmware update), the plugin writes nothing, gives the bytes back to the stock program and waits a minute. A command sent at that moment is refused with "stock screen is talking to the dryer, try again". If the dryer stops answering, the plugin waits 5 minutes before trying again.
- The bytes the stock program was owed are returned to it before it resumes.
- If Klipper is killed mid-exchange, a small watchdog process resumes the stock program at once. If that watchdog cannot run, nothing is frozen and the dryer link pauses ("resume guard not running") until it can.
- The stock VDS tab keeps working and shows what the plugin started.
- A sync freezes the screen program for a moment and writes the chamber's material into it, at an address known for each supported build (any other build is refused), and into `device_config.conf`. None of the screen program's code is run. With the screen off, only `device_config.conf` is written; the screen reads it when it starts.

With the screen off (`DISPLAY_OFF`), or with a USB RS-485 adapter (`serial: /dev/ttyUSB0`; CH340, CP2102 or PL2303, since the C5 kernel has no FTDI driver), the plugin owns the port and reads status every 2 s (`poll_interval`). With an adapter, `VDS_SYNC` works only with the screen off.

## Things to know

- The dryer has its own protections: over-temperature, sensor faults, the fan check and a watchdog. It keeps running when Klipper restarts (`RESTART`, `FIRMWARE_RESTART`) or loses the link, so use `VDS_STOP` to stop it. On a Klipper shutdown (an error or `M112`), the plugin stops both chambers if the link still works. `VDS_STOP` works in shutdown state too.
- A command that gets no answer in time is reported as failed and is then never sent later: a `VDS_START` that returned an error does not start the dryer afterwards.
- The temperature the dryer reports is a display value. It reads exactly the target when within ±2 °C, so do not use it as a safety check.
- The dryer accepts only 45–85 °C and 60–2880 minutes. It ignores anything else silently, and the plugin rejects such values before sending them.
- Don't splice another controller (for example an ESPHome board) into the dryer cable: the dryer's bus takes one controller.
- The plugin only ever sends status, version, start, stop and dehumidify commands. It never sends commands that change dryer firmware or factory settings.

## Tests

`python3 -m unittest discover -s tests` uses a simulated dryer, so no printer or dryer is needed. One test (bytes returned to the stock program) needs root and is skipped otherwise; it passes on the printer.

## License

GPLv3
