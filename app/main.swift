// Powerlens: a large desktop widget that shows where your Mac's power goes.
// Shows live battery flow, charger input and per-app power, pinned to the desktop.
// It reads http://127.0.0.1:8765/api/state and starts the bundled monitor script if
// nothing is answering there. Run the script yourself with sudo for chip power.

import AppKit
import Combine
import ServiceManagement
import SwiftUI

/// Width choices (Standard matches macOS Extra-Large Portrait widgets); height is fixed.
let widthOptions: [(String, CGFloat)] = [("Standard", 342), ("Wide", 400), ("Wider", 460)]
var widgetWidth: CGFloat { UserDefaults.standard.object(forKey: "width") as? CGFloat ?? 400 }
var widgetSize: NSSize { NSSize(width: widgetWidth, height: 702) }
/// Extra room beyond the standard width is shared by the app-name column and the bars.
var nameColumn: CGFloat { 112 + max(0, widgetWidth - 342) / 2 }   // other half widens the bars
let apiURL = URL(string: "http://127.0.0.1:8765/api/state")!
let dashboardURL = URL(string: "http://localhost:8765")!

// MARK: - Data

func num(_ v: Any?) -> Double? {
    guard let n = v as? NSNumber else { return nil }
    let d = n.doubleValue
    return d.isFinite ? d : nil
}

struct AppUse: Identifiable {
    let name: String
    let impact: Double
    let estW: Double?
    var isApp = true
    var id: String { name }
}

struct Snapshot {
    var pct: Double?
    var external = false
    var full = false
    var inW: Double?
    var loadW: Double?
    var battW: Double?
    var lossW: Double?
    var chipW: Double?
    var adapter = ""
    var adapterRated: Double?
    var minutesToFull: Double?
    var minutesToEmpty: Double?
    var rawCur: Double?
    var rawMax: Double?
    var design: Double?
    var amperage: Double?
    var tempC: Double?
    var cycles: Int?
    var fullWh: Double?
    var voltageV: Double?
    var started: Double?
    var totals: [(name: String, wh: Double, isApp: Bool)] = []
    var consumedWh: Double?
    var fullChargeMah: Double?      // what a full charge holds today
    var sessionStartMah: Double?    // charge when this plug-in session started
    var sessionStartT: Double?
    var etaDate: Date?            // when the battery will be full/empty (our own estimate)
    var etaUpdated: Date?
    var apps: [AppUse] = []
    var loadHist: [(t: Double, w: Double)] = []
    var battHist: [(t: Double, w: Double)] = []
    var serverTime: Double = 0
    var method: String?
    var isRoot = false
    var error: String?

    static func parse(_ d: [String: Any]) -> Snapshot {
        var s = Snapshot()
        let n = d["now"] as? [String: Any] ?? [:]
        s.pct = num(n["pct"])
        s.external = (n["external"] as? Bool) ?? false
        s.full = (n["full"] as? Bool) ?? false
        s.inW = num(n["in_w"])
        s.loadW = num(n["load_w"])
        s.battW = num(n["batt_w"])
        s.lossW = num(n["loss_w"])
        s.adapter = (n["adapter_name"] as? String) ?? ""
        s.adapterRated = num(n["adapter_rated_w"])
        s.minutesToFull = num(n["minutes_to_full"])
        s.minutesToEmpty = num(n["minutes_to_empty"])
        s.rawCur = num(n["raw_cur_mah"])
        s.rawMax = num(n["raw_max_mah"])
        s.design = num(n["design_mah"])
        s.amperage = num(n["amperage_ma"])
        s.tempC = num(n["temp_c"])
        s.fullWh = num(n["full_wh"])
        s.voltageV = num(n["voltage_v"])
        s.started = num(d["started"])
        s.consumedWh = num(d["consumed_wh"])
        s.fullChargeMah = num(n["full_charge_mah"])
        if let cs = d["current_session"] as? [String: Any] {
            s.sessionStartMah = num(cs["start_mah"])
            s.sessionStartT = num(cs["start_t"])
        }
        for t in (d["app_totals"] as? [[String: Any]]) ?? [] {
            if let name = t["name"] as? String, let wh = num(t["est_wh"]) { s.totals.append((name, wh, (t["is_app"] as? Bool) ?? true)) }
        }
        s.cycles = num(n["cycles"]).map { Int($0) }
        s.chipW = num((d["chip"] as? [String: Any])?["chip_w"])
        s.method = d["method"] as? String
        s.isRoot = ((d["caps"] as? [String: Any])?["root"] as? Bool) ?? false
        s.error = d["error"] as? String
        s.serverTime = num(d["server_time"]) ?? Date().timeIntervalSince1970
        for a in (d["apps_now"] as? [[String: Any]]) ?? [] {
            guard let name = a["name"] as? String else { continue }
            s.apps.append(AppUse(name: name, impact: num(a["impact"]) ?? 0, estW: num(a["est_w"]), isApp: (a["is_app"] as? Bool) ?? true))
        }
        let from = s.serverTime - 30 * 60
        for p in (d["history"] as? [[String: Any]]) ?? [] {
            guard let t = num(p["t"]), t >= from else { continue }
            if let w = num(p["load_w"]) { s.loadHist.append((t, w)) }
            if let w = num(p["batt_w"]) { s.battHist.append((t, w)) }
        }
        return s
    }

    var charging: Bool { external && (battW ?? 0) > 0.1 }
    var draining: Bool { (battW ?? 0) < -0.1 }

    var headline: String {
        if charging { return "Charging at \(fmtW(battW))" }
        if external && draining { return "Plugged in, draining \(fmtW(-(battW ?? 0)))" }
        if external { return full ? "Plugged in, fully charged" : "Plugged in, holding" }
        return "On battery, using \(fmtW(loadW))"
    }

    var timeLeft: String? {
        if charging {
            var m = minutesToFull
            if m == nil, let mx = rawMax, let c = rawCur, let a = amperage, a > 0 { m = (mx - c) / a * 60 }
            return m.map { "\(fmtDur($0)) to full" }
        }
        if draining {
            var m = minutesToEmpty
            if m == nil, let c = rawCur, let a = amperage, a < 0 { m = c / -a * 60 }
            return m.map { "\(fmtDur($0)) left" }
        }
        return nil
    }

    var subline: String {
        var parts: [String] = []
        if let t = timeLeft { parts.append(t) }
        if external {
            var c = adapter.isEmpty ? "Charger" : adapter
            if let r = adapterRated { c += " (\(Int(r)) W)" }
            parts.append(c)
        }
        return parts.isEmpty ? "Battery" : parts.joined(separator: " · ")
    }

    var loss: Double? {
        if let l = lossW { return l }
        guard external, let i = inW, let l = loadW else { return nil }
        let v = i - l - max(battW ?? 0, 0)
        return v > 0.05 ? v : nil
    }

    var appsW: Double { apps.compactMap(\.estW).reduce(0, +) }

    /// Watts expressed as % of this battery per hour (what people can relate to).
    func perHour(_ w: Double?) -> Double? {
        guard let w, let f = fullWh, f > 1 else { return nil }
        return w / f * 100
    }

    var status: String {
        if charging { return "Charging" }
        if external && draining { return "Plugged in, but draining" }
        if external { return full ? "Fully charged" : "Plugged in, not charging" }
        return "On battery"
    }

    var timeLine: String {
        if let d = etaDate, charging || draining {
            let mins = max(1, d.timeIntervalSinceNow / 60)
            return charging ? "Full around \(fmtClock(d))\nin \(fmtDur(mins))" : "Empty around \(fmtClock(d))\n\(fmtDur(mins)) left"
        }
        if charging, let t = timeLeft { return "Full in about " + t.replacingOccurrences(of: " to full", with: "") }
        if draining, let t = timeLeft { return "About \(t) of battery left" }
        if external && !full { return "macOS may be pausing to protect the battery" }
        return external ? "Running on the charger" : "Estimating time left…"
    }

    /// One plain sentence that explains the numbers. **bold** renders as bold.
    var story: String {
        let use = fmtW(loadW)
        if charging {
            var t = "Your charger is sending **\(fmtW(inW))**. The Mac uses **\(use)** of it and **\(fmtW(battW))** goes into the battery."
            if let l = loss, l > 0.3 { t += " About **\(fmtW(l))** is lost as heat." }
            return t
        }
        if external && draining {
            return "Your charger sends **\(fmtW(inW))**, but the Mac needs **\(use)**, so the battery covers the other **\(fmtW(-(battW ?? 0)))** and slowly drains."
        }
        if external { return "Your Mac is running on the charger, using **\(use)**. The battery isn't charging right now." }
        if let r = perHour(loadW) {
            return "Your Mac is using **\(use)** from the battery. At this pace that's about **\(fmtPct(r))** of your battery every hour."
        }
        return "Your Mac is using **\(use)** from the battery."
    }
    var health: Double? {
        guard let m = rawMax, let d = design, d > 0 else { return nil }
        return m / d * 100
    }
}

func fmtW(_ v: Double?) -> String {
    guard let v, v.isFinite else { return "—" }
    return abs(v) < 10 ? String(format: "%.1f W", v) : String(format: "%.0f W", v)
}

func fmtPct(_ v: Double) -> String {
    let a = abs(v)
    return a < 0.1 ? "<0.1%" : a < 10 ? String(format: "%.1f%%", a) : String(format: "%.0f%%", a)
}

/// Small power figures need more precision than fmtW gives.
func fmtSmallW(_ w: Double) -> String {
    w < 0.01 ? "<0.01 W" : w < 1 ? String(format: "%.2f W", w) : fmtW(w)
}

func fmtWh(_ wh: Double) -> String {
    wh < 0.001 ? "<0.001 Wh" : wh < 0.01 ? String(format: "%.3f Wh", wh) : wh < 1 ? String(format: "%.2f Wh", wh) : wh < 10 ? String(format: "%.1f Wh", wh) : String(format: "%.0f Wh", wh)
}

func fmtInt(_ v: Double) -> String { Int(v.rounded()).formatted() }

func fmtClock(_ d: Date) -> String {
    let f = DateFormatter()
    f.timeStyle = .short
    f.dateStyle = .none
    let t = f.string(from: d)
    if Calendar.current.isDateInToday(d) { return t }
    if Calendar.current.isDateInTomorrow(d) { return "tomorrow " + t }
    f.dateFormat = "EEE"
    return f.string(from: d) + " " + t
}

func fmtDur(_ minutes: Double) -> String {
    let m = Int(minutes.rounded())
    return m >= 60 ? "\(m / 60) h \(m % 60) min" : "\(m) min"
}

// MARK: - Monitor connection

final class Monitor: ObservableObject {
    @Published var snap: Snapshot?
    @Published var message = "Starting the power monitor…"
    private var timer: Timer?
    private var child: Process?
    private var failures = 0

    func start() {
        poll()
        // everything refreshes every 15 s
        timer = Timer.scheduledTimer(withTimeInterval: 15, repeats: true) { [weak self] _ in self?.poll() }
    }

    func poll() {
        let req = URLRequest(url: apiURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 2.5)
        URLSession.shared.dataTask(with: req) { data, _, _ in
            let obj = data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            DispatchQueue.main.async { self.handle(obj) }
        }.resume()
    }

    private func handle(_ obj: [String: Any]?) {
        guard let obj else {
            failures += 1
            if child?.isRunning != true { launchServer() }
            if failures > 8 {
                message = "Can't reach the monitor. Check that python3 works, or run powerlens_monitor.py yourself."
                snap = nil
            }
            return
        }
        failures = 0
        var s = Snapshot.parse(obj)
        s.apps = smooth(s.apps)
        updateETA(&s)
        snap = s
        if s.pct == nil { message = s.error ?? "Reading the battery…" }
    }

    private var eta: (date: Date, charging: Bool, at: Date)?

    /// Our own "full at / empty at" time: typical (median) battery flow over the last 5 minutes,
    /// recalculated once a minute so it doesn't jump around. Charging slows above 80%,
    /// so that part is assumed to run at 60% of the current speed.
    private func updateETA(_ s: inout Snapshot) {
        guard s.charging || s.draining else { eta = nil; return }
        if let e = eta, e.charging == s.charging, Date().timeIntervalSince(e.at) < 60 {
            s.etaDate = e.date; s.etaUpdated = e.at; return
        }
        guard let full = s.fullWh, let pct = s.pct else { return }
        let recent = s.battHist.filter { $0.t >= s.serverTime - 300 }.map(\.w)
        var hours: Double?
        if recent.count >= 4 {                    // ~1 min of data at minimum (one reading per 15 s)
            // median, not mean: one launch spike or a stale sensor value shouldn't swing the estimate
            let sorted = recent.sorted()
            let avg = sorted[sorted.count / 2]
            if s.charging, avg > 0.2 {
                let to80 = max(0, 80 - pct) / 100 * full / avg
                let rest = (100 - max(pct, 80)) / 100 * full / (avg * 0.6)
                hours = to80 + rest
            } else if s.draining, avg < -0.2 {
                hours = pct / 100 * full / -avg
            }
        }
        if let h = hours, h.isFinite, h < 48 {
            let now = Date()
            eta = (now.addingTimeInterval(h * 3600), s.charging, now)
            s.etaDate = eta!.date; s.etaUpdated = now
        } else {
            eta = nil                                // not enough history yet: fall back to macOS's own estimate
        }
    }

    // Moving average per app, so the list doesn't reshuffle on every 1-second spike.
    private var ema: [String: (impact: Double, w: Double?, isApp: Bool)] = [:]

    private func smooth(_ apps: [AppUse]) -> [AppUse] {
        let a = 0.5          // readings arrive every 15 s, so weight each one more
        var seen = Set<String>()
        for x in apps {
            seen.insert(x.name)
            if let o = ema[x.name] {
                let w = x.estW.map { n in (o.w ?? n) + a * (n - (o.w ?? n)) }
                ema[x.name] = (o.impact + a * (x.impact - o.impact), w, x.isApp)
            } else {
                ema[x.name] = (x.impact, x.estW, x.isApp)
            }
        }
        for (k, o) in ema where !seen.contains(k) {          // apps that went quiet fade out
            let i = o.impact * (1 - a)
            ema[k] = i < 0.1 ? nil : (i, o.w.map { $0 * (1 - a) }, o.isApp)
        }
        return ema.map { AppUse(name: $0.key, impact: $0.value.impact, estW: $0.value.w, isApp: $0.value.isApp) }
            .sorted { $0.impact != $1.impact ? $0.impact > $1.impact : $0.name < $1.name }
    }

    private func launchServer() {
        guard let script = Bundle.main.path(forResource: "powerlens_monitor", ofType: "py") else {
            message = "The monitor script is missing from the app."
            return
        }
        let dir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Powerlens")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let logURL = dir.appendingPathComponent("monitor.log")
        FileManager.default.createFile(atPath: logURL.path, contents: nil)
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        p.arguments = [script, "--no-open", "--interval", "15", "--data-dir", dir.path]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = (try? FileHandle(forWritingTo: logURL)) ?? FileHandle.nullDevice
        do { try p.run(); child = p } catch { message = "Couldn't start python3: \(error.localizedDescription)" }
    }

    func stop() { if child?.isRunning == true { child?.terminate() } }
}

// MARK: - Views

let cIn = Color(red: 0.36, green: 0.55, blue: 1.0)
let cUse = Color(red: 0.95, green: 0.64, blue: 0.23)
let cApps = Color(red: 0.88, green: 0.50, blue: 0.10)
let cBatt = Color(red: 0.17, green: 0.76, blue: 0.66)
let cLoss = Color(red: 0.94, green: 0.42, blue: 0.39)
let cSys = Color.gray.opacity(0.55)

struct WidgetView: View {
    @ObservedObject var mon: Monitor
    var body: some View {
        Group {
            if let s = mon.snap, s.pct != nil {
                Content(s: s)
            } else {
                VStack(spacing: 12) {
                    Image(systemName: "bolt.batteryblock").font(.system(size: 36)).foregroundStyle(.secondary)
                    Text(mon.message).multilineTextAlignment(.center).foregroundStyle(.secondary)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }
}

struct Content: View {
    let s: Snapshot
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 14) {
                BatteryRing(pct: s.pct ?? 0, charging: s.charging).frame(width: 66, height: 66)
                    .help("Battery charge level")
                VStack(alignment: .leading, spacing: 2) {
                    Text(s.status).font(.system(size: 17, weight: .semibold)).lineLimit(1)
                    Text(s.timeLine).font(.system(size: 12.5)).foregroundStyle(.secondary).lineLimit(2)
                        .fixedSize(horizontal: false, vertical: true)
                        .help(s.etaUpdated.map { "Worked out from your typical \(s.charging ? "charging" : "drain") speed over the last 5 minutes, recalculated every minute (last at \(fmtClock($0))).\(s.charging ? " Charging slows down after 80%, which is included." : "")" }
                              ?? "macOS's own estimate. The widget switches to its own once it has a little history.")
                    if s.external {
                        Text(chargerText).font(.system(size: 11)).foregroundStyle(.tertiary).lineLimit(1)
                    }
                }
                Spacer(minLength: 0)
            }

            CapacityBar(s: s)

            Text(.init(s.story))
                .font(.system(size: 13))
                .fixedSize(horizontal: false, vertical: true)
                .lineSpacing(2)

            FlowBar(s: s)

            HStack(spacing: 8) {
                rateTile
                Tile(label: "Mac is using", value: fmtW(s.loadW),
                     caption: s.perHour(s.loadW).map { "≈ \(fmtPct($0)) per hour" } ?? "whole computer",
                     color: cUse,
                     help: "Total power the whole Mac needs right now: chip, screen, Wi-Fi, storage and everything else.")
                thirdTile
            }

            PowerChart(s: s)

            AppsList(s: s)
            Text("Click an app for details · hover over any number for an explanation")
                .font(.system(size: 10.5)).foregroundStyle(.tertiary)
        }
    }

    var chargerText: String {
        var c = s.adapter.isEmpty ? "Charger" : s.adapter
        if let r = s.adapterRated { c += ", rated \(Int(r)) W" }
        return c
    }

    var rateTile: some View {
        let r = s.perHour(s.battW)
        let value: String, caption: String
        if s.charging { value = r.map { "+" + fmtPct($0) } ?? fmtW(s.battW); caption = r != nil ? "per hour" : "into battery" }
        else if s.draining { value = r.map { "−" + fmtPct($0) } ?? fmtW(abs(s.battW ?? 0)); caption = r != nil ? "per hour" : "out of battery" }
        else { value = "0%"; caption = "holding steady" }
        return Tile(label: s.charging ? "Charge rate" : "Drain rate", value: value, caption: caption,
                    color: cBatt,
                    help: "How fast the battery level is going up or down, in % of a full battery per hour. Right now \(fmtW(abs(s.battW ?? 0))) is going \((s.battW ?? 0) >= 0 ? "into" : "out of") the battery.")
    }

    @ViewBuilder var thirdTile: some View {
        if s.external {
            Tile(label: "From charger", value: fmtW(s.inW),
                 caption: s.adapterRated.map { "of \(Int($0)) W max" } ?? "after the cable",
                 color: cIn,
                 help: "Power actually arriving from the charger. It's usually below the charger's rating, especially with power banks.")
        } else {
            Tile(label: "Health", value: s.health.map { String(format: "%.0f%%", $0) } ?? "—",
                 caption: s.cycles.map { "\($0) cycles" } ?? "of when new",
                 color: cIn,
                 help: "How much the battery can hold compared with when it was new. Below about 80% you'll notice shorter battery life.")
        }
    }
}

/// The battery as mAh: what's in it, what was charged since plugging in, room left, and capacity lost to wear.
struct CapacityBar: View {
    let s: Snapshot
    var body: some View {
        if let cur = s.rawCur, let full = s.fullChargeMah ?? s.rawMax, full > 0 {
            let design = max(s.design ?? full, full)
            let charged = s.sessionStartMah.map { max(0, cur - $0) } ?? 0
            let since = s.sessionStartT.map { fmtClock(Date(timeIntervalSince1970: $0)) } ?? ""
            let parts: [(w: Double, color: Color, label: String, help: String)] = [
                (max(0, cur - charged), cBatt.opacity(0.45), charged > 0 ? "Already in \(fmtInt(cur - charged))" : "In battery \(fmtInt(cur))",
                 "Charge that was already in the battery."),
                (charged, cBatt, "Charged \(fmtInt(charged)) since \(since)", "Charge added since you plugged in (or since the widget started, if that was later)."),
                (max(0, full - cur), Color.primary.opacity(0.10), s.external ? "Still to charge \(fmtInt(full - cur))" : "Used up \(fmtInt(full - cur))",
                 s.external ? "Room left before the battery is full." : "Charge used since the battery was last full."),
                (max(0, design - full), Color.primary.opacity(0.035), "Lost to wear \(fmtInt(design - full))",
                 "Capacity the battery has lost with age compared with when it was new (\(fmtInt(design)) mAh)."),
            ].filter { $0.w >= 1 }
            VStack(alignment: .leading, spacing: 5) {
                HStack(alignment: .firstTextBaseline, spacing: 5) {
                    Text("\(fmtInt(cur)) of \(fmtInt(full)) mAh").font(.system(size: 13.5, weight: .semibold)).monospacedDigit()
                    Text("in the battery").font(.system(size: 11)).foregroundStyle(.secondary)
                    Spacer(minLength: 0)
                    if charged >= 1 {
                        Text("+\(fmtInt(charged)) mAh").font(.system(size: 12, weight: .semibold)).foregroundStyle(cBatt).monospacedDigit()
                    }
                }
                .help("Real readings from the battery: how much charge it holds right now, out of what a full charge holds today.")
                GeometryReader { g in
                    let gaps = CGFloat(max(0, parts.count - 1))
                    HStack(spacing: 1) {
                        ForEach(Array(parts.enumerated()), id: \.offset) { _, p in
                            Rectangle().fill(p.color)
                                .overlay(p.label.hasPrefix("Lost") ? Rectangle().strokeBorder(Color.primary.opacity(0.18), style: StrokeStyle(lineWidth: 1, dash: [2, 2])) : nil)
                                .frame(width: max(2, (g.size.width - gaps) * p.w / design))
                                .help("\(p.label) mAh. \(p.help)")
                        }
                    }
                }
                .frame(height: 10)
                .clipShape(RoundedRectangle(cornerRadius: 4))
                LazyVGrid(columns: [GridItem(.flexible(), alignment: .leading), GridItem(.flexible(), alignment: .leading)],
                          alignment: .leading, spacing: 3) {
                    ForEach(Array(parts.enumerated()), id: \.offset) { _, p in
                        Legend(color: p.color == Color.primary.opacity(0.035) ? Color.primary.opacity(0.15) : p.color, text: p.label).help(p.help)
                    }
                }
            }
        }
    }
}

struct BatteryRing: View {
    let pct: Double
    let charging: Bool
    var color: Color { pct <= 15 ? cLoss : pct <= 35 ? cUse : cBatt }
    var body: some View {
        ZStack {
            Circle().stroke(Color.primary.opacity(0.1), lineWidth: 7)
            Circle().trim(from: 0, to: max(0.01, min(1, pct / 100)))
                .stroke(color, style: StrokeStyle(lineWidth: 7, lineCap: .round))
                .rotationEffect(.degrees(-90))
                .animation(.easeOut(duration: 0.6), value: pct)
            VStack(spacing: -2) {
                if charging { Image(systemName: "bolt.fill").font(.system(size: 10)).foregroundStyle(color) }
                Text("\(Int(pct.rounded()))%").font(.system(size: 17, weight: .bold, design: .rounded)).monospacedDigit()
            }
        }
    }
}

struct Seg: Identifiable { let id = UUID(); let label: String; let w: Double; let color: Color; let help: String }

struct FlowBar: View {
    let s: Snapshot
    var segs: [Seg] {
        var out: [Seg] = []
        let load = s.loadW ?? 0
        let apps = min(s.appsW, load)
        if apps > 0.02 {
            out.append(Seg(label: "Apps", w: apps, color: cApps,
                           help: "Estimated power your apps are using, from how hard each one is working. The list below splits it by app."))
        }
        if load - apps > 0.02 {
            out.append(Seg(label: apps > 0.02 ? "Screen & system" : "Running the Mac", w: load - apps, color: cSys,
                           help: "The screen, memory, storage, Wi-Fi and the Mac's baseline needs."))
        }
        if s.external {
            if (s.battW ?? 0) > 0.02 {
                out.append(Seg(label: "Into battery", w: s.battW!, color: cBatt, help: "Power being stored in the battery."))
            }
            if let l = s.loss, l > 0.05 {
                out.append(Seg(label: "Lost as heat", w: l, color: cLoss, help: "Power lost turning the charger's power into battery charge. Some loss is normal."))
            }
        }
        return out
    }
    var body: some View {
        let parts = segs
        let total = max(parts.reduce(0) { $0 + $1.w }, 0.001)
        VStack(alignment: .leading, spacing: 6) {
            Text(s.external ? "Where the charger's power goes" : "Where the battery's power goes")
                .font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
            GeometryReader { g in
                HStack(spacing: 2) {
                    ForEach(parts) { p in
                        RoundedRectangle(cornerRadius: 3).fill(p.color)
                            .frame(width: max(3, (g.size.width - CGFloat(parts.count - 1) * 2) * p.w / total))
                            .help("\(p.label): \(fmtW(p.w)). \(p.help)")
                    }
                }
                .animation(.easeOut(duration: 0.6), value: parts.map(\.w))
            }
            .frame(height: 12)
            .clipShape(RoundedRectangle(cornerRadius: 5))
            LazyVGrid(columns: [GridItem(.flexible(), alignment: .leading), GridItem(.flexible(), alignment: .leading)],
                      alignment: .leading, spacing: 4) {
                ForEach(parts) { p in
                    Legend(color: p.color, text: "\(p.label) \(fmtW(p.w))").help(p.help)
                }
            }
        }
    }
}

struct Legend: View {
    let color: Color
    let text: String
    var body: some View {
        HStack(spacing: 4) {
            RoundedRectangle(cornerRadius: 2).fill(color).frame(width: 8, height: 8)
            Text(text).font(.system(size: 10.5)).foregroundStyle(.secondary).lineLimit(1).monospacedDigit()
        }
    }
}

struct Tile: View {
    let label: String
    let value: String
    let caption: String
    let color: Color
    let help: String
    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            HStack(spacing: 4) {
                Circle().fill(color).frame(width: 6, height: 6)
                Text(label).font(.system(size: 10.5)).foregroundStyle(.secondary).lineLimit(1)
            }
            Text(value).font(.system(size: 17, weight: .semibold, design: .rounded)).monospacedDigit().lineLimit(1)
            Text(caption).font(.system(size: 10)).foregroundStyle(.tertiary).lineLimit(1)
        }
        .padding(.horizontal, 10).padding(.vertical, 7)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(RoundedRectangle(cornerRadius: 10).fill(Color.primary.opacity(0.06)))
        .help(help)
    }
}

struct PowerChart: View {
    let s: Snapshot
    var body: some View {
        let peak = s.loadHist.map(\.w).max()
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text("Power use, last 30 minutes").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                Spacer()
                if let peak { Text("peak \(fmtW(peak))").font(.system(size: 10.5)).foregroundStyle(.tertiary) }
            }
            Sparkline(load: s.loadHist, batt: s.battHist, end: s.serverTime).frame(height: 50)
                .help("Orange: power the Mac is using. Green: battery flow, above the dotted line means charging, below means draining.")
            HStack(spacing: 12) {
                Legend(color: cUse, text: "Mac is using")
                Legend(color: cBatt, text: "Battery (above line = charging)")
                Spacer()
                Text("now").font(.system(size: 10)).foregroundStyle(.tertiary)
            }
        }
    }
}

struct Sparkline: View {
    let load: [(t: Double, w: Double)]
    let batt: [(t: Double, w: Double)]
    let end: Double
    var body: some View {
        GeometryReader { g in
            let all = load.map(\.w) + batt.map(\.w)
            let lo = min(0, all.min() ?? 0), hi = max(1, all.max() ?? 1)
            let range = max(hi - lo, 0.001)
            let t0 = end - 30 * 60
            let pad: CGFloat = 4
            let x = { (t: Double) in CGFloat((t - t0) / (end - t0)) * g.size.width }
            let y = { (v: Double) in pad + CGFloat((hi - v) / range) * (g.size.height - 2 * pad) }
            ZStack {
                RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.04))
                Path { p in p.move(to: CGPoint(x: 0, y: y(0))); p.addLine(to: CGPoint(x: g.size.width, y: y(0))) }
                    .stroke(Color.primary.opacity(0.18), style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                line(batt, x, y).stroke(cBatt, style: StrokeStyle(lineWidth: 1.6, lineJoin: .round))
                line(load, x, y).stroke(cUse, style: StrokeStyle(lineWidth: 2, lineJoin: .round))
                if load.count < 6 {
                    Text("Building up history…").font(.system(size: 11)).foregroundStyle(.secondary)
                }
            }
        }
    }
    func line(_ pts: [(t: Double, w: Double)], _ x: (Double) -> CGFloat, _ y: (Double) -> CGFloat) -> Path {
        Path { p in
            for (i, pt) in pts.enumerated() {
                let c = CGPoint(x: x(pt.t), y: y(pt.w))
                if i == 0 { p.move(to: c) } else { p.addLine(to: c) }
            }
        }
    }
}

var snapshotMode = false   // ImageRenderer can't draw ScrollView contents

final class DragZone { static var noDragTop: CGFloat = .infinity }   // y where the Apps list starts

final class ScrollState: ObservableObject {        // (@State needs a macro plugin the CLT lacks)
    static let shared = ScrollState()
    @Published var topRow: Int?
    @Published var showTotal = false
    @Published var expanded: String?          // app whose details are open
    static var snapshotExpandFirst = false
}

struct AppItem { let name: String; let value: Double; let label: String; let energy: String; let detail: String; let level: Int; let tip: String }

struct AppsList: View {
    let s: Snapshot
    @ObservedObject var scroll = ScrollState.shared

    var since: String { s.started.map { fmtClock(Date(timeIntervalSince1970: $0)) } ?? "the widget started" }
    static let servicesName = "macOS services"
    static let maxRows = 20

    /// Each app's share of everything the Mac is using (now) or has used (since start).
    var items: [AppItem] {
        var rows: [AppItem] = []
        if scroll.showTotal {
            guard let total = s.consumedWh, total > 0.0001 else { return [] }
            let apps = s.totals.filter { $0.isApp && $0.wh > 0 }
            let services = s.totals.filter { !$0.isApp }.reduce(0) { $0 + $1.wh }
            for t in apps { rows.append(row(t.name, share: t.wh / total * 100, energy: fmtWh(t.wh), wh: t.wh, now: false)) }
            if services > 0 { rows.append(row(Self.servicesName, share: services / total * 100, energy: fmtWh(services), wh: services, now: false)) }
        } else {
            guard let load = s.loadW, load > 0.05 else { return [] }
            let apps = s.apps.filter { $0.isApp }
            let services = s.apps.filter { !$0.isApp }.compactMap(\.estW).reduce(0, +)
            for a in apps {
                guard let w = a.estW else { continue }
                rows.append(row(a.name, share: w / load * 100, energy: fmtSmallW(w), watts: w, now: true))
            }
            if services > 0 { rows.append(row(Self.servicesName, share: services / load * 100, energy: fmtSmallW(services), watts: services, now: true)) }
        }
        return Array(rows.sorted { $0.value > $1.value }.prefix(Self.maxRows))
    }

    func row(_ name: String, share: Double, energy: String, watts: Double? = nil, wh: Double? = nil, now: Bool) -> AppItem {
        let label = share < 0.1 ? "<0.1%" : share < 10 ? String(format: "%.1f%%", share) : String(format: "%.0f%%", share)
        var detail: String
        var level = 0
        if now {
            let w = watts ?? 0
            level = w > 2 ? 2 : w >= 0.5 ? 1 : 0
            detail = "Using \(energy) right now, \(label) of your Mac's power."
            // battery life it costs: full battery at the Mac's current draw, with vs. without this app
            if let f = s.fullWh, let load = s.loadW, load - w > 0.1 {
                let mins = (f / (load - w) - f / load) * 60
                detail += mins < 1 ? " Costs less than a minute of battery life per full charge."
                                   : " Costs about \(fmtDur(mins)) of battery life per full charge."
            }
            if name == Self.servicesName {
                detail += level == 2 ? " Unusually high: macOS may be indexing or updating; it usually settles down on its own."
                                     : " Normal background work by macOS; nothing to close."
            } else {
                detail += [" Low: nothing to worry about.",
                           " Noticeable: close it if you're not using it.",
                           " High: drains the battery fast, so check what it's doing."][level]
            }
        } else {
            detail = "Used \(energy) since \(since), \(label) of all the energy your Mac used."
            if let f = s.fullWh, f > 1, let wh { detail += " That's \(fmtPct(wh / f * 100)) of a full battery." }
        }
        if name == Self.servicesName { detail += " Combines background parts of macOS such as WindowServer, Spotlight and launchd." }
        return AppItem(name: name, value: share, label: label, energy: energy, detail: detail, level: level, tip: detail)
    }

    /// What isn't assigned to any app: the screen, memory, storage, radios and the Mac's base load.
    var hardwareShare: Double? {
        if scroll.showTotal {
            guard let total = s.consumedWh, total > 0.0001 else { return nil }
            return max(0, 100 - s.totals.reduce(0) { $0 + $1.wh } / total * 100)
        }
        guard let load = s.loadW, load > 0.05 else { return nil }
        return max(0, 100 - s.appsW / load * 100)
    }

    var caption: String {
        let base: String
        if scroll.showTotal {
            base = "Since \(since) · Wh = energy used so far · click an app for details" + (s.fullWh.map { String(format: " (full battery ≈ %.0f Wh)", $0) } ?? "")
        } else {
            base = "Right now · W = power being used at this moment · click an app for details"
        }
        return base + (hardwareShare.map { String(format: " · screen & hardware: %.0f%%", $0) } ?? "")
    }

    var body: some View {
        let list = items
        let maxValue = max(list.map(\.value).max() ?? 1, 0.001)
        VStack(alignment: .leading, spacing: 5) {
            HStack(spacing: 6) {
                Text("Top apps").font(.system(size: 11, weight: .medium)).foregroundStyle(.secondary)
                Text("\(list.count)").font(.system(size: 10.5)).foregroundStyle(.tertiary).monospacedDigit()
                Spacer()
                ModeToggle(showTotal: $scroll.showTotal)
                StepButton(symbol: "chevron.up", help: "Scroll up") { step(-4, list.count) }
                StepButton(symbol: "chevron.down", help: "Scroll down") { step(4, list.count) }
            }
            Text(caption).font(.system(size: 10.5)).foregroundStyle(.tertiary).lineLimit(2)
                .help("Estimates. Each app's watts are modelled from macOS's Energy Impact score (about 1.5 W per busy CPU core); run the monitor with sudo for measured chip power. Screen & hardware is the part no app is responsible for. Everything in the widget refreshes every 15 seconds.")
            if !list.isEmpty {
                HStack(spacing: 8) {
                    Text("App").frame(width: 16 + 8 + nameColumn, alignment: .leading)
                    Spacer()
                    Text("Share").frame(width: 46, alignment: .trailing)
                        .help(scroll.showTotal ? "Part of all the energy your Mac has used since the widget started."
                                               : "Part of everything your Mac is using right now.")
                    Text(scroll.showTotal ? "Energy" : "Power").frame(width: 62, alignment: .trailing)
                        .help(scroll.showTotal
                              ? "Energy used so far, in watt-hours (Wh). 1 Wh is 1 watt for 1 hour. Your whole battery holds roughly 60 Wh."
                              : "Power being used right now, in watts (W). Higher means the battery drains faster.")
                }
                .font(.system(size: 10, weight: .medium)).foregroundStyle(.tertiary)
                .padding(.trailing, 8)
            }
            if list.isEmpty {
                Text(scroll.showTotal ? "Totals appear after the first few readings." : "Waiting for the first reading…")
                    .font(.system(size: 12)).foregroundStyle(.secondary)
            }
            if snapshotMode {
                VStack(alignment: .leading, spacing: 7) {
                    ForEach(Array(list.prefix(6).enumerated()), id: \.offset) { i, a in
                        AppRowView(rank: i + 1, item: a, maxValue: maxValue)
                    }
                }
                .padding(.trailing, 8)
                .frame(maxHeight: .infinity, alignment: .top)
                .clipped()
            } else {
                ScrollView(.vertical) {
                    LazyVStack(alignment: .leading, spacing: 7) {
                        ForEach(Array(list.enumerated()), id: \.offset) { i, a in
                            AppRowView(rank: i + 1, item: a, maxValue: maxValue)
                        }
                    }
                    .scrollTargetLayout()
                    .padding(.trailing, 8)
                }
                .scrollPosition(id: $scroll.topRow, anchor: .top)
                .frame(maxHeight: .infinity)
            }
        }
        .onGeometryChange(for: CGFloat.self, of: { $0.frame(in: .global).minY }) { DragZone.noDragTop = $0 }
    }

    func step(_ d: Int, _ count: Int) {
        guard count > 0 else { return }
        let j = max(0, min(count - 1, (scroll.topRow ?? 0) + d))
        withAnimation(.easeOut(duration: 0.25)) { scroll.topRow = j }
    }
}

struct ModeToggle: View {
    @Binding var showTotal: Bool
    var body: some View {
        HStack(spacing: 0) {
            seg("Now", selected: !showTotal, help: "Each app's share of what your Mac is using right now") { showTotal = false }
            seg("Since start", selected: showTotal, help: "Each app's share of all the energy used since the widget started") { showTotal = true }
        }
        .padding(2)
        .background(RoundedRectangle(cornerRadius: 6).fill(Color.primary.opacity(0.08)))
    }
    func seg(_ t: String, selected: Bool, help: String, action: @escaping () -> Void) -> some View {
        Button(action: { action(); ScrollState.shared.topRow = 0 }) {
            Text(t).font(.system(size: 10.5, weight: selected ? .semibold : .regular))
                .padding(.horizontal, 7).frame(height: 16)
                .background(RoundedRectangle(cornerRadius: 4).fill(selected ? Color.primary.opacity(0.14) : .clear))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
    }
}

struct StepButton: View {
    let symbol: String
    let help: String
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            Image(systemName: symbol).font(.system(size: 10, weight: .semibold))
                .frame(width: 22, height: 18)
                .background(RoundedRectangle(cornerRadius: 5).fill(Color.primary.opacity(0.08)))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
    }
}

struct AppRowView: View {
    let rank: Int
    let item: AppItem
    let maxValue: Double
    @ObservedObject var scroll = ScrollState.shared

    var isOpen: Bool { scroll.expanded == item.name || (ScrollState.snapshotExpandFirst && rank == 1) }
    var levelColor: Color { item.level == 2 ? cLoss : item.level == 1 ? cUse : Color.secondary }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                Text("\(rank)").font(.system(size: 10.5)).foregroundStyle(.tertiary).monospacedDigit()
                    .frame(width: 16, alignment: .trailing)
                HStack(spacing: 3) {
                    Text(item.name).font(.system(size: 12.5)).lineLimit(1)
                    Image(systemName: isOpen ? "chevron.up" : "chevron.down")
                        .font(.system(size: 7.5, weight: .semibold)).foregroundStyle(.tertiary)
                }
                .frame(width: nameColumn, alignment: .leading)
                GeometryReader { g in
                    ZStack(alignment: .leading) {
                        Capsule().fill(Color.primary.opacity(0.07))
                        Capsule().fill(item.level == 2 ? cLoss : cApps)
                            .frame(width: max(3, g.size.width * min(1, item.value / maxValue)))
                    }
                }
                .frame(height: 6)
                Text(item.label)
                    .font(.system(size: 12, weight: .medium)).monospacedDigit().lineLimit(1)
                    .frame(width: 46, alignment: .trailing)
                Text(item.energy)
                    .font(.system(size: 11.5, weight: item.level > 0 ? .semibold : .regular))
                    .foregroundStyle(levelColor).monospacedDigit().lineLimit(1)
                    .frame(width: 62, alignment: .trailing)
            }
            .frame(height: 16)
            if isOpen {
                Text(item.detail)
                    .font(.system(size: 11)).foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.horizontal, 8).padding(.vertical, 6)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.06)))
                    .padding(.leading, 24)
            }
        }
        .contentShape(Rectangle())
        .onTapGesture {
            withAnimation(.easeOut(duration: 0.2)) { scroll.expanded = isOpen ? nil : item.name }
        }
        .help(item.tip)
    }
}

// MARK: - Window and menu bar

final class DragHostingView<V: View>: NSHostingView<V> {
    override var mouseDownCanMoveWindow: Bool {
        guard let e = window?.currentEvent else { return true }
        let p = convert(e.locationInWindow, from: nil)
        let fromTop = isFlipped ? p.y : bounds.height - p.y
        return fromTop < DragZone.noDragTop
    }
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

func roundedMask(_ r: CGFloat) -> NSImage {
    let e = r * 2 + 1
    let img = NSImage(size: NSSize(width: e, height: e), flipped: false) { rect in
        NSColor.black.setFill()
        NSBezierPath(roundedRect: rect, xRadius: r, yRadius: r).fill()
        return true
    }
    img.capInsets = NSEdgeInsets(top: r, left: r, bottom: r, right: r)
    img.resizingMode = .stretch
    return img
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    let mon = Monitor()
    var window: NSWindow!
    let tint = NSView()
    /// Background darkness levels for the menu: (title, black overlay opacity)
    let shades: [(String, CGFloat)] = [("Light", 0.0), ("Dark", 0.4), ("Darker", 0.65), ("Darkest", 0.8)]
    var shade: CGFloat {
        get { defaults.object(forKey: "shade") as? CGFloat ?? 0.65 }
        set { defaults.set(newValue, forKey: "shade") }
    }
    var statusItem: NSStatusItem!
    var bag = Set<AnyCancellable>()
    let defaults = UserDefaults.standard

    func applicationDidFinishLaunching(_ note: Notification) {
        migrateFromPowerWidget()
        window = NSWindow(contentRect: NSRect(origin: .zero, size: widgetSize), styleMask: [.borderless],
                          backing: .buffered, defer: false)
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = true
        window.isMovableByWindowBackground = true
        window.isReleasedWhenClosed = false
        window.allowsToolTipsWhenApplicationIsInactive = true   // the widget app is never "active"
        window.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle, .fullScreenNone]

        let fx = NSVisualEffectView(frame: NSRect(origin: .zero, size: widgetSize))
        fx.material = .hudWindow
        fx.blendingMode = .behindWindow
        fx.state = .active
        fx.maskImage = roundedMask(24)
        let host = DragHostingView(rootView: WidgetView(mon: mon))
        host.frame = fx.bounds
        host.autoresizingMask = [.width, .height]
        tint.frame = fx.bounds
        tint.autoresizingMask = [.width, .height]
        tint.wantsLayer = true
        fx.addSubview(tint)                     // black overlay sits between the glass and the content
        applyShade()
        fx.addSubview(host)
        window.contentView = fx

        if !window.setFrameUsingName("Powerlens") { resetPosition() }
        // the saved frame may be from an older size: keep the saved top-left corner, use the current size
        let f = window.frame
        window.setFrame(NSRect(x: f.minX, y: f.maxY - widgetSize.height, width: widgetSize.width, height: widgetSize.height), display: false)
        window.setFrameAutosaveName("Powerlens")
        applyLevel()
        if defaults.object(forKey: "hidden") as? Bool != true { window.orderFrontRegardless() }
        window.invalidateShadow()

        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        statusItem.button?.image = NSImage(systemSymbolName: "bolt.batteryblock", accessibilityDescription: "Power")
        statusItem.button?.imagePosition = .imageLeading
        statusItem.menu = buildMenu()
        mon.$snap.receive(on: RunLoop.main).sink { [weak self] s in self?.updateStatus(s) }.store(in: &bag)

        mon.start()
    }

    func applicationWillTerminate(_ note: Notification) { mon.stop() }

    /// The app used to be called PowerWidget: bring over its settings and logged history once.
    func migrateFromPowerWidget() {
        guard !defaults.bool(forKey: "migratedFromPowerWidget") else { return }
        if let old = UserDefaults(suiteName: "local.powerwidget") {
            let keys = ["width": "width", "shade": "shade", "onTop": "onTop", "hidden": "hidden",
                        "NSWindow Frame PowerWidget": "NSWindow Frame Powerlens"]
            for (from, to) in keys where defaults.object(forKey: to) == nil {
                if let v = old.object(forKey: from) { defaults.set(v, forKey: to) }
            }
        }
        let fm = FileManager.default
        let base = fm.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        let oldDir = base.appendingPathComponent("PowerWidget"), newDir = base.appendingPathComponent("Powerlens")
        if fm.fileExists(atPath: oldDir.path), !fm.fileExists(atPath: newDir.path) { try? fm.moveItem(at: oldDir, to: newDir) }
        defaults.set(true, forKey: "migratedFromPowerWidget")
    }

    var onTop: Bool { defaults.bool(forKey: "onTop") }

    func applyLevel() {
        window.level = onTop ? .floating
            : NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
    }

    func resetPosition() {
        let vf = (NSScreen.main ?? NSScreen.screens[0]).visibleFrame
        window.setFrameOrigin(NSPoint(x: vf.maxX - widgetSize.width - 24, y: vf.maxY - widgetSize.height - 24))
    }

    func updateStatus(_ s: Snapshot?) {
        guard let s, s.pct != nil else { statusItem.button?.title = ""; return }
        let w = s.charging ? s.battW : s.loadW
        statusItem.button?.title = " " + fmtW(w)
        statusItem.button?.image = NSImage(systemSymbolName: s.charging ? "bolt.fill" : "bolt.batteryblock",
                                           accessibilityDescription: "Power")
        statusItem.menu?.item(withTag: 1)?.title = "\(Int((s.pct ?? 0).rounded()))% · \(s.headline)"
    }

    func buildMenu() -> NSMenu {
        let m = NSMenu()
        let info = NSMenuItem(title: "Reading the battery…", action: nil, keyEquivalent: "")
        info.tag = 1
        info.isEnabled = false
        m.addItem(info)
        m.addItem(.separator())
        m.addItem(item("Show widget", #selector(toggleShown), state: defaults.object(forKey: "hidden") as? Bool != true))
        m.addItem(item("Keep on top of windows", #selector(toggleOnTop), state: onTop))
        let bg = NSMenuItem(title: "Background", action: nil, keyEquivalent: "")
        let sub = NSMenu()
        for (i, sh) in shades.enumerated() {
            let it = item(sh.0, #selector(pickShade(_:)), state: abs(sh.1 - shade) < 0.01)
            it.tag = 100 + i
            sub.addItem(it)
        }
        bg.submenu = sub
        m.addItem(bg)
        let wd = NSMenuItem(title: "Width", action: nil, keyEquivalent: "")
        let wsub = NSMenu()
        for (i, w) in widthOptions.enumerated() {
            let it = item("\(w.0) (\(Int(w.1)) pt)", #selector(pickWidth(_:)), state: abs(w.1 - widgetWidth) < 0.5)
            it.tag = 200 + i
            wsub.addItem(it)
        }
        wd.submenu = wsub
        m.addItem(wd)
        m.addItem(item("Move to top-right corner", #selector(resetPos)))
        m.addItem(item("Open full dashboard", #selector(openDashboard)))
        m.addItem(item("Open at login", #selector(toggleLogin), state: SMAppService.mainApp.status == .enabled))
        m.addItem(.separator())
        m.addItem(item("Quit Powerlens", #selector(quit), key: "q"))
        return m
    }

    func item(_ title: String, _ sel: Selector, state: Bool? = nil, key: String = "") -> NSMenuItem {
        let i = NSMenuItem(title: title, action: sel, keyEquivalent: key)
        i.target = self
        if let state { i.state = state ? .on : .off }
        return i
    }

    @objc func toggleShown(_ sender: NSMenuItem) {
        let show = !window.isVisible
        if show { window.orderFrontRegardless() } else { window.orderOut(nil) }
        defaults.set(!show, forKey: "hidden")
        sender.state = show ? .on : .off
    }

    @objc func toggleOnTop(_ sender: NSMenuItem) {
        defaults.set(!onTop, forKey: "onTop")
        applyLevel()
        sender.state = onTop ? .on : .off
    }

    @objc func resetPos() { resetPosition() }

    func applyShade() {
        // Light keeps the system look; the darker levels force dark mode so text stays white
        window.appearance = shade > 0 ? NSAppearance(named: .darkAqua) : nil
        tint.layer?.backgroundColor = NSColor.black.withAlphaComponent(shade).cgColor
    }

    @objc func pickWidth(_ sender: NSMenuItem) {
        defaults.set(widthOptions[sender.tag - 200].1, forKey: "width")
        applySize()
        mon.objectWillChange.send()            // redraw with the new column widths
        sender.menu?.items.forEach { $0.state = $0 == sender ? .on : .off }
    }

    /// Resize to the chosen width, keeping the top-left corner where it is.
    func applySize() {
        let f = window.frame
        window.setFrame(NSRect(x: f.minX, y: f.maxY - widgetSize.height, width: widgetSize.width, height: widgetSize.height), display: true)
        window.invalidateShadow()
    }

    @objc func pickShade(_ sender: NSMenuItem) {
        shade = shades[sender.tag - 100].1
        applyShade()
        sender.menu?.items.forEach { $0.state = $0 == sender ? .on : .off }
    }
    @objc func openDashboard() { NSWorkspace.shared.open(dashboardURL) }

    @objc func toggleLogin(_ sender: NSMenuItem) {
        do {
            if SMAppService.mainApp.status == .enabled { try SMAppService.mainApp.unregister() }
            else { try SMAppService.mainApp.register() }
        } catch {
            let a = NSAlert()
            a.messageText = "Couldn't change the login item"
            a.informativeText = "\(error.localizedDescription)\n\nMoving Powerlens into your Applications folder usually fixes this."
            a.runModal()
        }
        sender.state = SMAppService.mainApp.status == .enabled ? .on : .off
    }

    @objc func quit() { NSApp.terminate(nil) }
}

// Debug: `Powerlens --snapshot out.png [dark]` renders the widget with live data and exits.
if let i = CommandLine.arguments.firstIndex(of: "--snapshot"), i + 1 < CommandLine.arguments.count {
    let out = URL(fileURLWithPath: CommandLine.arguments[i + 1])
    let dark = CommandLine.arguments.contains("dark")
    snapshotMode = true
    ScrollState.shared.showTotal = CommandLine.arguments.contains("total")
    ScrollState.snapshotExpandFirst = CommandLine.arguments.contains("expand")
    let mon = Monitor()
    mon.start()
    DispatchQueue.main.asyncAfter(deadline: .now() + 10) {
        let view = WidgetView(mon: mon)
            .frame(width: widgetSize.width, height: widgetSize.height, alignment: .top)
            .background(dark ? Color(white: 0.16) : Color(white: 0.95))
            .environment(\.colorScheme, dark ? .dark : .light)
        let r = ImageRenderer(content: view)
        r.scale = 2
        if let img = r.nsImage, let tiff = img.tiffRepresentation,
           let png = NSBitmapImageRep(data: tiff)?.representation(using: .png, properties: [:]) {
            try? png.write(to: out)
        }
        mon.stop()
        exit(0)
    }
    RunLoop.main.run()
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
