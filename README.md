# Powerlens

A large desktop widget for macOS that shows where your MacBook's power goes, in plain language.

- **Battery at a glance**: charge level, real mAh in the battery vs. what a full charge holds, capacity lost to wear, and how much was charged since you plugged in.
- **Charger vs. Mac vs. battery**: how much power the charger is actually delivering, how much the Mac is using, how much goes into the battery, and how much is lost as heat.
- **When it'll be full (or empty)**: a clock time worked out from your typical charging or drain speed over the last 5 minutes, recalculated every minute.
- **Top apps**: each app's share of the Mac's power right now or since start, in watts or watt-hours. Click an app for a plain explanation, including how much battery life it costs you.
- **Last 30 minutes** chart of power use and battery flow.

Everything updates every 15 seconds. The widget sits on your desktop behind your windows (like Apple's widgets), with a menu bar item for its settings.

## Requirements

- A Mac laptop running macOS 14 or later
- Xcode Command Line Tools (`xcode-select --install`), which provide `swiftc` and `python3`

Full Xcode isn't needed.

## Build and install

```bash
cd app
bash build.sh
cp -R Powerlens.app /Applications/
open /Applications/Powerlens.app
```

## Using it

- **Move it**: drag it by anything above the app list. It remembers where you put it.
- **App details**: click an app in the list. Hover over numbers and headings for explanations.
- **Menu bar item** (⚡): show or hide the widget, keep it above your windows, background darkness, width (Standard 342 pt matches Apple's Extra-Large Portrait widgets), open the full browser dashboard, open at login, quit.

## How it works

`app/main.swift` is the SwiftUI widget. On launch it starts the bundled `powerlens_monitor.py`, which reads:

- `ioreg` (AppleSmartBattery): battery charge, capacity, voltage, current, charger input and system load
- `top`: each process's Energy Impact, grouped under its app like Activity Monitor does

The monitor serves this as JSON on `http://127.0.0.1:8765/api/state` (local only; nothing leaves your Mac) plus a detailed dashboard at `http://localhost:8765`. Logs go to `~/Library/Application Support/Powerlens/`.

You can also run the monitor on its own:

```bash
python3 powerlens_monitor.py            # battery, charger and per-app estimates
sudo python3 powerlens_monitor.py       # adds measured CPU/GPU power via powermetrics
python3 powerlens_monitor.py --demo     # simulated data, to preview the dashboard anywhere
```

If a monitor is already running on port 8765 (for example one you started with `sudo`), the widget uses it instead of starting its own.

## About the numbers

- **Battery, charger and Mac totals** are real readings from the battery's controller.
- **Per-app watts are estimates.** Without `sudo`, each app's power is modelled from macOS's Energy Impact score (about 1.5 W per fully busy CPU core), capped so apps never exceed what the Mac is actually drawing. With `sudo`, the chip's measured CPU+GPU power is split between apps instead.
- **"Screen & hardware"** is the part no app is responsible for: display, memory, storage, radios and the Mac's baseline.
- **Powerlens's own cost** is measured exactly from the CPU time of the monitor and every command it runs. It's typically around 0.1 W.

## Development

`Powerlens --snapshot out.png [dark] [total] [expand]` renders the widget with live data to a PNG and exits, which is handy for checking layout changes without looking at the screen.
