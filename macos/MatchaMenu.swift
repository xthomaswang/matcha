// Read-only menu bar companion for "matcha web". No daemon or GPU access.
import AppKit
import SwiftUI

let port = UInt16(ProcessInfo.processInfo.environment["MATCHA_WEB_PORT"] ?? "") ?? 8765
let pageURL = URL(string: "http://127.0.0.1:\(port)/")!
let apiURL = pageURL.appendingPathComponent("api")
let pollSeconds = 5.0
let panelWidth: CGFloat = 432

struct Job: Decodable, Identifiable {
    let id, priority: Int
    let started_at, ended_at: Double?
    let rank: Int?, age: String?
    let name, agent, resource, state, elapsed, limit, reason: String
    // Keep the same color when other jobs start or finish.
    var cpuColor: Color { Color(hue: (Double(id) * 0.618034).truncatingRemainder(dividingBy: 1), saturation: 0.60, brightness: 0.93) }
    var waiting: Bool { !active }
    var active: Bool { state == "RUNNING" || state == "COMPLETING" }
}

struct Proc: Decodable { let name: String, cores: Double }
struct Watts: Decodable { let cpu: Double?, gpu: Double?, ane: Double?, dram: Double?, system: Double? }
/// A process holding a Neural Engine connection; `job` is the matcha job whose process group it is in.
struct AneClient: Decodable { let name: String, job: Int?, job_name: String? }
/// How busy the machine is (the page samples ps, the graphics driver, IOReport and SMC every few seconds). Percent of the
/// whole machine; power in watts; the Neural Engine in watts where macOS reads them, else in GB/s of memory traffic.
struct Usage: Decodable {
    let cpu: Double?, gpu: Double?, gpu_gb: Double?, cores: Int?, cpu_1m: Double?, gpu_1m: Double?
    let hist: [[Double?]]?  // [cpu %, gpu %, ane (W, else GB/s), total W] per sample, oldest first
    let top: [Proc]?
    let power_w: Watts?, total_w: Double?, ane_gbs: Double?, ane_clients: [AneClient]?
    let memory_free_pct: Int?
    let job_cores: [String: Double]?
}
struct State: Decodable {
    let jobs: [Job], holder: String?, usage: Usage?
}

func fmt(_ d: Date, _ pattern: String) -> String {
    let f = DateFormatter()
    f.dateFormat = pattern
    return f.string(from: d)
}
func hex(_ v: UInt32) -> Color {
    Color(red: Double((v >> 16) & 0xff) / 255, green: Double((v >> 8) & 0xff) / 255, blue: Double(v & 0xff) / 255)
}

struct Summary {
    let color: NSColor
    let headline, detail: String
}

func summarize(_ st: State?) -> Summary {
    guard let st else {
        return Summary(color: .systemGray, headline: "matcha offline", detail: "Start matcha web on port \(port)")
    }
    let detail = "\(st.jobs.filter(\.active).count) running · \(st.jobs.filter(\.waiting).count) waiting"
    let gpu = st.jobs.first { $0.active && $0.resource != "cpu" }
    if let who = gpu?.agent ?? st.holder {
        let label = gpu?.resource == "exclusive" ? "Exclusive" : "GPU"
        return Summary(color: .systemOrange, headline: "\(label) · \(who)", detail: detail)
    }
    return Summary(color: .systemGreen, headline: "GPU unbooked", detail: detail)
}

struct Day: Decodable {
    let jobs: [Job]
}

final class Model: ObservableObject {
    @Published var today: [Job]?
    private var loadedDay = Date.distantPast

    func loadDay() {
        guard Date().timeIntervalSince(loadedDay) > 15 else { return }
        loadedDay = Date()
        URLSession.shared.dataTask(with: apiURL.appendingPathComponent("today")) { data, _, _ in
            let day = data.flatMap { try? JSONDecoder().decode(Day.self, from: $0) }
            DispatchQueue.main.async { self.today = day?.jobs }
        }.resume()
    }

    @Published var state: State?
    @Published var updated: Date?
    var changed: (() -> Void)?

    func poll() {
        var req = URLRequest(url: apiURL)
        req.timeoutInterval = 4
        URLSession.shared.dataTask(with: req) { data, _, _ in
            let st = data.flatMap { try? JSONDecoder().decode(State.self, from: $0) }
            DispatchQueue.main.async {
                self.state = st
                self.updated = st == nil ? nil : Date()
                self.changed?()
            }
        }.resume()
    }
}

// --- the panel ---

struct Card<Content: View>: View {
    let title: String
    let trailing: String
    @ViewBuilder let content: Content
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Text(title.uppercased()).font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary)
                Spacer()
                Text(trailing).font(.system(size: 10)).foregroundStyle(.secondary)
            }
            content
        }
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 8).fill(Color.primary.opacity(0.05)))
    }
}

struct Bar: View {  // a filled capsule: share 0...1
    let share: Double
    let color: Color
    var body: some View {
        GeometryReader { g in
            ZStack(alignment: .leading) {
                Capsule().fill(Color.primary.opacity(0.1))
                Capsule().fill(color).frame(width: g.size.width * min(1, max(0, share)))
            }
        }
        .frame(height: 6)
    }
}

struct Spark: View {  // values 0...top as a line, oldest left
    let values: [Double?]
    let color: Color
    var top = 100.0
    var body: some View {
        GeometryReader { g in
            Path { p in
                var pen = false
                for (i, v) in values.enumerated() {
                    guard let v else { pen = false; continue }
                    let pt = CGPoint(x: g.size.width * CGFloat(i) / CGFloat(max(1, values.count - 1)),
                                     y: g.size.height * (1 - CGFloat(min(max(v, 0), top) / top)))
                    if pen { p.addLine(to: pt) } else { p.move(to: pt) }
                    pen = true
                }
            }
            .stroke(color, lineWidth: 1)
        }
    }
}

/// End positions use fractions of total CPU capacity. ps and host ticks have different
/// averaging windows, so fit the slices inside the actual busy portion of the meter.
struct CPUSlice {
    let end: CGFloat
    let color: Color
    let label: String

    static func slices(_ jobs: [Job], _ usage: Usage) -> [Self] {
        guard let cpu = usage.cpu, let cores = usage.cores, cores > 0 else { return [] }
        let capacity = Double(cores)
        let busy = min(max(cpu / 100, 0), 1) * capacity
        let samples = jobs.filter(\.active).sorted { $0.id < $1.id }.compactMap { job -> (Job, Double)? in
            guard let v = usage.job_cores?[String(job.id)] else { return nil }
            return (job, v)
        }
        let sum = samples.reduce(0) { $0 + $1.1 }
        let scale = sum > busy ? busy / sum : 1
        var slices = [Self]()
        var end = 0.0
        for (job, value) in samples {
            end += value * scale / capacity
            let label = String(format: "≈%.2f cores", value) + " · #\(job.id) \(job.name) · \(job.agent)"
            slices.append(Self(end: end, color: job.cpuColor, label: label))
        }
        if sum < busy {
            slices.append(Self(end: busy / capacity, color: hex(0x67b29d).opacity(0.48),
                               label: String(format: "Other CPU activity · ≈%.2f cores", busy - sum)))
        }
        slices.append(Self(end: 1, color: .primary.opacity(0.1), label: String(format: "Idle · %.2f cores", capacity - busy)))
        return slices
    }
}

struct CPUBar: View {
    let slices: [CPUSlice]
    @Binding var pointer: CGFloat?
    var body: some View {
        GeometryReader { g in
            HStack(spacing: 0) {
                ForEach(slices.indices, id: \.self) { i in
                    let start = i == 0 ? 0 : slices[i-1].end
                    let width = max(0, slices[i].end - start)
                    slices[i].color.frame(width: g.size.width * width)
                }
            }
            .frame(height: 8).clipShape(Capsule())
            .frame(height: 16).contentShape(Rectangle())
            .onContinuousHover { phase in
                switch phase {
                case .active(let point): pointer = point.x / max(1, g.size.width)
                case .ended: pointer = nil
                }
            }
            .help(slices.map(\.label).joined(separator: "\n"))
        }.frame(height: 16)
    }
}

struct Meter: View {  // one row of the card: a bar, its value, the last ten minutes, and a line of detail
    let name: String, share: Double, text: String, values: [Double?]
    var top = 100.0
    let color: Color, detail: String
    var slices = [CPUSlice]()
    @State private var pointer: CGFloat?
    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(spacing: 8) {
                Text(name).font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary).frame(width: 28, alignment: .leading)
                if slices.isEmpty {
                    Bar(share: share, color: color)
                } else {
                    CPUBar(slices: slices, pointer: $pointer)
                }
                Text(text).font(.system(size: 11, weight: .semibold).monospacedDigit()).frame(width: 58, alignment: .trailing)
                Spark(values: values, color: color, top: top).frame(width: 70, height: 14)
            }
            let part = pointer.flatMap { x in slices.first { $0.end > x } }
            HStack(spacing: 4) {
                if let part { Circle().fill(part.color).frame(width: 7, height: 7) }
                Text(part?.label ?? detail).font(.system(size: 10)).lineLimit(1).truncationMode(.middle)
                    .foregroundStyle(part == nil ? Color.secondary : Color.primary)
            }.padding(.leading, 36)
        }
    }
}

/// A GPU or CPU row: percent, who holds the lane, the one-minute mean.
func percentMeter(_ name: String, now: Double?, mean: Double?, values: [Double?], color: Color, holders: [String], extra: String, slices: [CPUSlice] = []) -> Meter {
    return Meter(name: name, share: (now ?? 0) / 100, text: now.map { "\(Int($0.rounded()))%" } ?? "?", values: values, color: color,
                 detail: (holders.isEmpty ? "unbooked" : holders.joined(separator: ", ")) + (mean.map { " · 1 min \(Int($0.rounded()))%" } ?? "")
                     + extra, slices: slices)
}

/// The Neural Engine as a number and its unit: watts where macOS gives them, else the memory traffic.
func aneValue(_ u: Usage) -> (value: Double?, unit: String) {
    if let w = u.power_w?.ane { return (w, "W") }
    return (u.ane_gbs, "GB/s")
}

func watts(_ v: Double?) -> String { v.map { String(format: "%.1f W", $0) } ?? "n/a" }

/// The parts of the total that add up to it: CPU, GPU, ANE (only when macOS gives its watts), DRAM, and with the
/// whole-machine reading the rest (screen, SSD, fans, the rest of the chip, power conversion).
func powerDetail(_ u: Usage) -> String {
    let p = u.power_w
    var parts = ["CPU \(watts(p?.cpu))", "GPU \(watts(p?.gpu))"] + (p?.ane.map { ["ANE \(watts($0))"] } ?? []) + ["DRAM \(watts(p?.dram))"]
    if let sys = p?.system {
        parts.append("other \(watts(max(0, sys - [p?.cpu, p?.gpu, p?.ane, p?.dram].compactMap { $0 }.reduce(0, +))))")
    }
    return parts.joined(separator: " · ")
}

/// Who has the Neural Engine: the matcha jobs, else the processes holding it; "idle" while it moves nothing.
func aneWho(_ u: Usage) -> String {
    let v = aneValue(u)
    guard let reading = v.value else { return "unavailable" }
    guard reading >= (v.unit == "W" ? 0.3 : 0.5) else { return "idle" }
    let clients = u.ane_clients ?? []
    let jobs = clients.compactMap { c in c.job.map { "#\($0) \(c.job_name ?? "")" } }
    let names = clients.map(\.name)
    return (jobs.isEmpty ? Array(Set(names)).sorted() : Array(Set(jobs)).sorted()).prefix(3).joined(separator: ", ").nonEmpty ?? "no client listed"
}

extension String { var nonEmpty: String? { isEmpty ? nil : self } }

struct UsageCard: View {
    let st: State, u: Usage
    var body: some View {
        let holders = { (l: String) -> [String] in
            Array(Set(st.jobs.filter { $0.active && ($0.resource == l || $0.resource == "exclusive") }.map(\.agent))).sorted()
        }
        let hist = u.hist ?? []
        let cores = u.cpu.flatMap { c in u.cores.map { String(format: " · %.1f of %d cores", c / 100 * Double($0), $0) } } ?? ""
        let ane = aneValue(u), aneSeries = hist.map { $0.count > 2 ? $0[2] : nil }
        let aneTop = max(ane.unit == "W" ? 5 : 20, (aneSeries.compactMap { $0 }.max() ?? 0) * 1.1)
        let powerSeries = hist.map { $0.count > 3 ? $0[3] : nil }
        let powerTop = max(100, (powerSeries.compactMap { $0 }.max() ?? 0) * 1.1)
        Card(title: "In use now", trailing: "line: last 10 min") {
            percentMeter("GPU", now: u.gpu, mean: u.gpu_1m, values: hist.map { $0.count > 1 ? $0[1] : nil }, color: hex(0x3b6fd8),
                         holders: holders("gpu"), extra: u.gpu_gb.map { String(format: " · %.1f GB", $0) } ?? "")
            percentMeter("CPU", now: u.cpu, mean: u.cpu_1m, values: hist.map { $0.first ?? nil }, color: hex(0x2f9e6b),
                         holders: [st.jobs.contains(where: \.active) ? "Hover for jobs" : "System"], extra: cores, slices: CPUSlice.slices(st.jobs, u))
            if u.power_w != nil {
                Meter(name: "ANE", share: (ane.value ?? 0) / aneTop, text: ane.value.map { String(format: "%.1f %@", $0, ane.unit) } ?? "?", values: aneSeries,
                      top: aneTop, color: hex(0x8a5fd0), detail: aneWho(u) + (ane.unit == "W" ? "" : " · memory traffic, macOS gives no watts"))
                Meter(name: "PWR", share: (u.total_w ?? 0) / powerTop, text: u.total_w.map { String(format: "%.0f W", $0) } ?? "?", values: powerSeries,
                      top: powerTop, color: hex(0xd9822b),
                      detail: powerDetail(u))
            }
            if let top = u.top, !top.isEmpty {
                Text("busiest (cores): " + top.prefix(3).map { String(format: "%@ %.1f", $0.name, $0.cores) }.joined(separator: " · "))
                    .font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(1)
            }
        }
    }
}

struct Header: View {
    let st: State?
    var body: some View {
        let s = summarize(st)
        HStack {
            Circle().fill(Color(nsColor: s.color)).frame(width: 10, height: 10)
            Text(s.headline).font(.headline).lineLimit(1)
            Spacer()
            Text(s.detail).font(.caption).foregroundStyle(.secondary)
        }
        if let free = st?.usage?.memory_free_pct {
            Text("Memory free · \(free)%").font(.caption).foregroundStyle(.secondary)
        }
    }
}

// Layout by queue position so an exclusive booking spans the GPU and CPU rows once.
struct ScheduleGrid: View {
    let st: State
    private let rowHeight: CGFloat = 76
    private let gap: CGFloat = 6

    func tile(_ job: Job?, resource: String, running: Bool) -> some View {
        let shared = resource == "exclusive"
        let tint = shared ? Color.purple : hex(resource == "gpu" ? 0x478eea : 0x30ad83)
        let external = running && resource == "gpu" && job == nil ? st.holder : nil
        let filled = job != nil || external != nil
        let shape = RoundedRectangle(cornerRadius: 7)
        return VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 5) {
                if shared {
                    Image(systemName: "lock.fill").foregroundStyle(tint)
                    Text("EXCLUSIVE")
                } else {
                    Circle().fill(tint).frame(width: 6, height: 6)
                    Text(resource.uppercased())
                }
                Spacer()
                if let job { Text("P\(job.priority)").foregroundStyle(.secondary) }
            }.fontWeight(.semibold)
            if let j = job {
                if shared {
                    Text("GPU + CPU").foregroundStyle(.secondary)
                    Spacer()
                }
                HStack(spacing: 4) {
                    if let rank = j.rank {
                        Text("\(rank)").fontWeight(.bold)
                            .frame(width: 14, height: 14).background(Circle().fill(tint.opacity(0.24)))
                    }
                    Text(j.name).font(.system(size: 12, weight: .semibold)).truncationMode(.middle)
                }
                HStack(spacing: 4) {
                    if running { Circle().fill(j.cpuColor).frame(width: 6, height: 6) }
                    Text("#\(String(j.id)) · \(j.agent)").truncationMode(.middle)
                }
                if shared { Spacer() }
                if j.state == "COMPLETING" {
                    Text("Stopping")
                } else if running {
                    Text("\(j.elapsed) / \(j.limit)").monospacedDigit().foregroundStyle(.secondary)
                } else if shared {
                    Text(j.reason).font(.system(size: 11, weight: .semibold)).lineLimit(2)
                    if let age = j.age { Text("Queued \(age)").monospacedDigit().foregroundStyle(.secondary) }
                } else {
                    HStack(spacing: 4) {
                        Text(j.reason)
                        Spacer(minLength: 0)
                        if let age = j.age { Text(age).monospacedDigit() }
                    }.foregroundStyle(.secondary)
                }
            } else if let external {
                Text(external).fontWeight(.medium)
                Text("External GPU lock").foregroundStyle(.secondary)
            } else {
                Text(running ? "Available" : "No jobs queued").foregroundStyle(.secondary)
            }
        }
        .font(.system(size: 10)).lineLimit(1)
        .padding(.horizontal, 9).padding(.vertical, 7)
        .frame(maxWidth: .infinity, alignment: .leading)
        .frame(height: shared ? 2 * rowHeight + gap : rowHeight)
        .background(shape.fill(tint.opacity(!filled ? 0 : running ? 0.15 : 0.07)))
        .overlay(shape.strokeBorder(filled ? tint.opacity(0.55) : Color.secondary.opacity(0.24),
                                    style: StrokeStyle(lineWidth: 1, dash: filled ? [] : [3, 3])))
        .help(job.map { "#\($0.id) \($0.name) · \($0.agent) · \($0.state.lowercased()) · \($0.reason)" } ?? "")
    }

    @ViewBuilder
    func column(_ jobs: [Job], running: Bool, resources: [String]) -> some View {
        if let first = jobs.first, first.resource == "exclusive" {
            tile(first, resource: "exclusive", running: running)
        } else {
            VStack(spacing: gap) {
                ForEach(resources, id: \.self) { resource in
                    tile(jobs.first { $0.resource == resource }, resource: resource, running: running)
                }
            }
        }
    }

    func overflow(_ job: Job) -> some View {
        HStack(spacing: 5) {
            if job.active { Circle().fill(job.cpuColor).frame(width: 6, height: 6) }
            if job.resource == "exclusive" { Image(systemName: "lock.fill").foregroundStyle(.purple) }
            Text(job.resource.uppercased()).fontWeight(.medium)
            Text("#\(String(job.id)) \(job.name)").truncationMode(.middle)
            Spacer(minLength: 2)
            if job.resource == "exclusive" && job.waiting { Text(job.reason) }
            Text(job.rank.map { "Queue \($0)" } ?? "Running")
            Text("· P\(job.priority)")
        }.frame(height: 16).font(.system(size: 10)).foregroundStyle(.secondary)
         .lineLimit(1).help("\(job.name) · \(job.agent) · \(job.reason)")
    }

    var body: some View {
        let active = st.jobs.filter(\.active)
        let pending = st.jobs.filter { $0.rank != nil }
        // A later exclusive stays in queue order below the leading jobs, never in both lanes.
        let front = pending.first?.resource == "exclusive" ? Array(pending.prefix(1)) :
            Array(pending.prefix { $0.resource != "exclusive" })
        let lanes = ["gpu", "cpu"].filter { lane in
            (lane == "gpu" && st.holder != nil) ||
            (active + front).contains { $0.resource == lane || $0.resource == "exclusive" }
        }
        if lanes.isEmpty {
            Text("No bookings").font(.caption).foregroundStyle(.secondary)
        } else {
            let shown = Set(lanes.flatMap { lane in
                [active, front].compactMap { group in
                    group.first { $0.resource == lane || $0.resource == "exclusive" }?.id
                }
            })
            let extra = (active + pending).filter { !shown.contains($0.id) }
            HStack(spacing: gap) {
                column(active, running: true, resources: lanes)
                Image(systemName: "arrow.right").font(.caption).foregroundStyle(.secondary)
                column(front, running: false, resources: lanes)
            }
            if extra.count > 2 {
                ScrollView { VStack(spacing: 1) { ForEach(extra) { overflow($0) } } }.frame(height: 36)
            } else {
                ForEach(extra) { overflow($0) }
            }
        }
    }
}

/// Recorded time on this Mac, clipped at midnight. Never extend a run to its time limit.
struct DayStrip: View {
    let jobs: [Job]
    @State private var pointer: CGPoint?

    var body: some View {
        let now = Date()
        let day = Calendar.current.dateInterval(of: .day, for: now)!
        let zero = day.start.timeIntervalSince1970
        let runs = jobs.filter { $0.started_at != nil && ($0.ended_at ?? now.timeIntervalSince1970) > zero }
        VStack(alignment: .leading, spacing: 3) {
            HStack {
                Text("Today").fontWeight(.semibold)
                Spacer()
                Text("\(runs.count) runs").foregroundStyle(.secondary)
            }
            GeometryReader { g in
                let width = g.size.width - 32
                let second = day.duration / max(1, width)
                let gpu = (pointer?.y ?? 0) < 12
                let at = zero + ((pointer?.x ?? 0) - 32) * second
                let hits = runs.filter { j in
                    (j.resource == "exclusive" || j.resource == (gpu ? "gpu" : "cpu")) &&
                    (j.started_at ?? 0) <= at && (j.ended_at ?? now.timeIntervalSince1970) + second >= at
                }
                VStack(alignment: .leading, spacing: 4) {
                    ForEach(["gpu", "cpu"], id: \.self) { lane in
                        HStack(spacing: 0) {
                            Text(lane.uppercased()).frame(width: 32, alignment: .leading)
                            Canvas { ctx, size in
                                ctx.fill(Path(CGRect(origin: .zero, size: size)), with: .color(.primary.opacity(0.07)))
                                for j in runs where j.resource == lane || j.resource == "exclusive" {
                                    let start = max(0, ((j.started_at ?? zero) - zero) / second)
                                    let end = ((j.ended_at ?? now.timeIntervalSince1970) - zero) / second
                                    let ink = j.resource == "exclusive" ? Color.purple : hex(lane == "gpu" ? 0x478eea : 0x30ad83)
                                    let rect = CGRect(x: start, y: 0, width: max(1, end - start), height: size.height)
                                    ctx.fill(Path(rect), with: .color(ink.opacity(j.active ? 1 : 0.65)))
                                }
                                let x = (now.timeIntervalSince1970 - zero) / second
                                ctx.fill(Path(CGRect(x: x, y: 0, width: 1, height: size.height)), with: .color(.orange))
                            }.frame(height: 9).clipShape(RoundedRectangle(cornerRadius: 2))
                        }
                    }
                    if let point = pointer, point.x >= 32 {
                        let names = hits.map { "#\($0.id) \($0.name)" }.joined(separator: " · ")
                        Text(fmt(Date(timeIntervalSince1970: at), "HH:mm") + "   " + (names.isEmpty ? "—" : names))
                            .lineLimit(1).monospacedDigit()
                    } else {
                        HStack {
                            Text("00:00"); Spacer(); Text("06"); Spacer(); Text("12"); Spacer(); Text("18"); Spacer(); Text("24:00")
                        }.padding(.leading, 32)
                    }
                }
                .contentShape(Rectangle())
                .onContinuousHover { phase in
                    if case .active(let p) = phase { pointer = p } else { pointer = nil }
                }
            }.frame(height: 42).foregroundStyle(.secondary)
        }.font(.system(size: 10))
    }
}

struct ScheduleCard: View {
    let st: State
    let today: [Job]?
    var body: some View {
        let held = st.jobs.filter { $0.waiting && $0.rank == nil }
        Card(title: "Schedule", trailing: "Running → Queue order") {
            ScheduleGrid(st: st)
            if let today {
                Divider()
                DayStrip(jobs: today + st.jobs.filter(\.active))
            }
            if !held.isEmpty {
                Text("On hold · " + held.map { "#\($0.id) \($0.reason)" }.joined(separator: " · "))
                    .font(.caption).foregroundStyle(.secondary).lineLimit(2)
            }
        }
    }
}

struct Panel: View {
    @ObservedObject var model: Model
    var quit: () -> Void = { NSApp.terminate(nil) }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            Header(st: model.state)
            if let st = model.state {
                ScheduleCard(st: st, today: model.today)
                if let u = st.usage { UsageCard(st: st, u: u) }
            }
            HStack {
                Button { NSWorkspace.shared.open(pageURL) } label: {
                    Label("Dashboard", systemImage: "arrow.up.right.square").font(.caption)
                }.buttonStyle(.plain).foregroundStyle(.secondary)
                Spacer()
                Text(model.updated.map { "updated \(fmt($0, "HH:mm:ss"))" } ?? "not updated")
                    .font(.system(size: 10).monospacedDigit()).foregroundStyle(.secondary)
                Button(action: quit) { Image(systemName: "power").font(.system(size: 11)) }
                    .buttonStyle(.plain).foregroundStyle(.secondary).help("Quit matcha menu")
            }
        }
        .padding(14)
        .frame(width: panelWidth)
    }
}

// --- the menu bar item: a chip icon and a dot ---

final class Dot: NSView {
    var color: NSColor = .systemGray { didSet { needsDisplay = true } }
    override func draw(_ dirty: NSRect) {
        color.setFill()
        NSBezierPath(ovalIn: bounds.insetBy(dx: 0.5, dy: 0.5)).fill()
    }
}

final class Controller: NSObject {
    let status = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
    let popover = NSPopover()
    let model = Model()
    let dot = Dot(frame: NSRect(x: 0, y: 0, width: 7, height: 7))
    var outsideClicks: Any?  // closes the panel on a click in another app or the desktop, which .transient misses for a menu bar app

    override init() {
        super.init()
        if let button = status.button {
            let icon = NSImage(systemSymbolName: "cpu", accessibilityDescription: "matcha queue")?
                .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: 15, weight: .regular))
            icon?.isTemplate = true
            button.image = icon
            button.target = self
            button.action = #selector(toggle)
            dot.frame.origin = NSPoint(x: button.bounds.width - 9, y: 2)
            dot.autoresizingMask = [.minXMargin, .maxYMargin]
            button.addSubview(dot)
        }
        let host = NSHostingController(rootView: Panel(model: model))
        host.sizingOptions = .preferredContentSize
        popover.contentViewController = host
        popover.behavior = .transient
        model.changed = { [weak self] in self?.paint() }
        paint()
        model.poll()
        Timer.scheduledTimer(withTimeInterval: pollSeconds, repeats: true) { [weak self] _ in
            self?.model.poll()
            if self?.popover.isShown == true { self?.model.loadDay() }
        }
    }

    func paint() {
        let s = summarize(model.state)
        dot.color = s.color
        let pct = { (v: Double?) in v.map { "\(Int($0.rounded()))%" } ?? "?" }
        let use = model.state?.usage.map { u -> String in
            let ane = aneValue(u)
            return "\nin use: GPU \(pct(u.gpu)) · CPU \(pct(u.cpu))" + (u.power_w == nil ? "" :
                " · ANE " + (ane.value.map { String(format: "%.1f %@", $0, ane.unit) } ?? "?") + (u.total_w.map { String(format: " · %.0f W", $0) } ?? ""))
        } ?? ""
        status.button?.toolTip = "matcha · \(s.headline) — \(s.detail)\(use)"
    }

    @objc func toggle() {
        guard let button = status.button else { return }
        if popover.isShown {
            close()
        } else {
            model.poll()
            model.loadDay()
            popover.show(relativeTo: button.bounds, of: button, preferredEdge: .minY)
            NSApp.activate()
            popover.contentViewController?.view.window?.makeKey()
            outsideClicks = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] _ in
                self?.close()
            }
        }
    }

    func close() {
        popover.performClose(nil)
        if let monitor = outsideClicks {
            NSEvent.removeMonitor(monitor)
            outsideClicks = nil
        }
    }
}

// Read a single snapshot for diagnostics or a preview without installing a status item.
func fetchOnce() -> State? {
    guard let data = try? Data(contentsOf: apiURL) else { return nil }
    return try? JSONDecoder().decode(State.self, from: data)
}

let args = CommandLine.arguments
if args.contains("--print") {
    let st = fetchOnce()
    let s = summarize(st)
    print("\(s.headline) — \(s.detail)")
    if let u = st?.usage {
        print("  in use: gpu \(u.gpu.map { String($0) } ?? "?")% cpu \(u.cpu.map { String($0) } ?? "?")% (1 min: gpu \(u.gpu_1m.map { String($0) } ?? "?")% cpu \(u.cpu_1m.map { String($0) } ?? "?")%)")
    }
    if let u = st?.usage, u.power_w != nil {
        let ane = aneValue(u)
        print("  power: \(u.total_w.map { String($0) } ?? "?") W · ane \(ane.value.map { String($0) } ?? "?") \(ane.unit), \(aneWho(u)) · cpu \(watts(u.power_w?.cpu)) gpu \(watts(u.power_w?.gpu)) dram \(watts(u.power_w?.dram))")
    }
    exit(st == nil ? 2 : 0)
}
if let i = args.firstIndex(of: "--snapshot"), i + 1 < args.count {
    let dark = args.contains("--dark")
    let model = Model()
    model.state = fetchOnce()
    if let data = try? Data(contentsOf: apiURL.appendingPathComponent("today")) {
        model.today = try? JSONDecoder().decode(Day.self, from: data).jobs
    }
    model.updated = Date()
    MainActor.assumeIsolated {
        let view = Panel(model: model)
            .background(dark ? Color(white: 0.16) : Color(white: 0.97))
            .environment(\.colorScheme, dark ? .dark : .light)
        let r = ImageRenderer(content: view)
        r.scale = 2
        guard let cg = r.cgImage,
              let png = NSBitmapImageRep(cgImage: cg).representation(using: .png, properties: [:]) else { exit(3) }
        try? png.write(to: URL(fileURLWithPath: args[i + 1]))
    }
    exit(model.state == nil ? 2 : 0)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // no Dock icon, no app menu
let controller = Controller()
app.run()
