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
    let rank: Int?
    let name, agent, resource, state, elapsed, limit, reason: String
    // Keep the same color when other jobs start or finish.
    var cpuColor: Color { Color(hue: (Double(id) * 0.618034).truncatingRemainder(dividingBy: 1), saturation: 0.60, brightness: 0.93) }
    var waiting: Bool { !active }
    var active: Bool { state == "RUNNING" || state == "COMPLETING" }
    static let gpu = hex(0x478eea)
    var tint: Color { resource == "exclusive" ? .purple : usesGPU ? Job.gpu : hex(0x30ad83) }
    var summary: String { "#\(id) \(name) · \(agent) · P\(priority) · \(state.lowercased()) · \(active ? "\(elapsed) / \(limit)" : reason)" }

    /// "HH:MM:SS" or "MM:SS" in seconds. No limit is infinity; a trailing "~" marks a limit that is only a guess.
    static func seconds(_ text: String) -> Double {
        text.replacingOccurrences(of: "~", with: "").split(separator: ":").reduce(0) { $0 * 60 + (Double($1) ?? .infinity) }
    }
    var softLimit: Bool { limit.hasSuffix("~") }
    var usesGPU: Bool { resource != "cpu" }
    var shares: Bool { resource == "share" }
    var note: String { resource == "exclusive" ? " · GPU + CPU" : shares ? " · shares the GPU" : "" }
    /// The daemon's rule (sched.conflicts): an exclusive job shares with nothing, and the GPU takes one job and one
    /// --share job beside it, unless the first is the owner's (priority 0).
    func conflicts(_ other: Job) -> Bool {
        if resource == "exclusive" || other.resource == "exclusive" { return true }
        let ordinary = [self, other].filter { !$0.shares }
        return usesGPU && other.usesGPU && (ordinary.count != 1 || ordinary[0].priority == 0)
    }
}

struct Proc: Decodable { let name: String, cores: Double }
struct Watts: Decodable { let cpu: Double?, gpu: Double?, ane: Double?, dram: Double?, system: Double? }
/// A process holding a Neural Engine connection; `job` is the matcha job whose process group it is in.
struct AneClient: Decodable { let name: String, job: Int?, job_name: String? }
/// How busy the machine is (the page samples ps, the graphics driver, IOReport and SMC every few seconds). Percent of the
/// whole machine; power in watts; the Neural Engine in watts where macOS reads them, else in GB/s of memory traffic.
struct Usage: Decodable {
    let at: Double?
    let cpu: Double?, gpu: Double?, gpu_gb: Double?, cores: Int?, cpu_1m: Double?, gpu_1m: Double?
    let hist: [[Double?]]?  // [cpu %, gpu %, ane (W, else GB/s), total W, free memory %] per sample, oldest first
    let top: [Proc]?
    let power_w: Watts?, total_w: Double?, ane_gbs: Double?, ane_clients: [AneClient]?
    let memory_free_pct: Int?
    let job_cores: [String: Double]?
}
/// What the page's /api answers. Not named State: before Xcode 27 that would hide SwiftUI's @State.
struct Snapshot: Decodable {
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

func summarize(_ st: Snapshot?) -> Summary {
    guard let st else {
        return Summary(color: .systemGray, headline: "matcha offline", detail: "Start matcha web on port \(port)")
    }
    let detail = "\(st.jobs.filter(\.active).count) running · \(st.jobs.filter(\.waiting).count) waiting"
    let onGPU = st.jobs.filter { $0.active && $0.usesGPU }, gpu = onGPU.first { !$0.shares } ?? onGPU.first
    if let who = gpu?.agent ?? st.holder {
        let label = gpu?.resource == "exclusive" ? "Exclusive" : "GPU"
        return Summary(color: .systemOrange, headline: "\(label) · \(who)", detail: detail)
    }
    return Summary(color: .systemGreen, headline: "GPU unbooked", detail: detail)
}

final class Model: ObservableObject {
    @Published var state: Snapshot? { didSet { lastUsage = state?.usage ?? lastUsage } }
    /// The page withholds a reading once it is old, as on a machine too busy to take one. Show the last one with its time.
    private(set) var lastUsage: Usage?
    @Published var updated: Date?
    var changed: (() -> Void)?

    func poll() {
        var req = URLRequest(url: apiURL)
        req.timeoutInterval = 4
        URLSession.shared.dataTask(with: req) { data, _, _ in
            let st = data.flatMap { try? JSONDecoder().decode(Snapshot.self, from: $0) }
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

/// The CPU meter: each running job, then the busiest programs outside the jobs, then everything else and the idle part.
/// `end` is a fraction of the whole machine. The readings of processes and of the machine are taken at slightly
/// different moments, so fit the slices inside the busy part.
struct CPUSlice {
    let end: CGFloat
    let color: Color
    let label: String

    static func slices(_ jobs: [Job], _ usage: Usage) -> [Self] {
        guard let cpu = usage.cpu, let cores = usage.cores, cores > 0 else { return [] }
        let capacity = Double(cores)
        let busy = min(max(cpu / 100, 0), 1) * capacity
        var parts = [(cores: Double, color: Color, who: String)]()
        for job in jobs.filter(\.active).sorted(by: { $0.id < $1.id }) {
            guard let used = usage.job_cores?[String(job.id)] else { continue }
            parts.append((used, job.cpuColor, "#\(job.id) \(job.name) · \(job.agent)"))
        }
        for (i, app) in (usage.top ?? []).enumerated() {
            parts.append((app.cores, outside.opacity(i % 2 == 0 ? 0.65 : 0.45), "\(app.name) · not a job"))
        }
        let sum = parts.reduce(0) { $0 + $1.cores }
        let scale = sum > busy ? busy / sum : 1
        if sum < busy { parts.append((busy - sum, outside.opacity(0.25), "everything else")) }
        var slices = [Self](), end = 0.0
        for part in parts {
            end += part.cores * scale / capacity
            slices.append(Self(end: end, color: part.color, label: String(format: "≈%.2f cores · ", part.cores) + part.who))
        }
        slices.append(Self(end: 1, color: .primary.opacity(0.1), label: String(format: "Idle · %.2f cores", capacity - busy)))
        return slices
    }
    private static let outside = hex(0x67b29d)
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
    let st: Snapshot, u: Usage
    var old: Bool { st.usage == nil }
    var body: some View {
        let holders = Array(Set(st.jobs.filter { $0.active && $0.usesGPU }.map(\.agent))).sorted()
        let hist = u.hist ?? []
        let cores = u.cpu.flatMap { c in u.cores.map { String(format: " · %.1f of %d cores", c / 100 * Double($0), $0) } } ?? ""
        let ane = aneValue(u), aneSeries = hist.map { $0.count > 2 ? $0[2] : nil }
        let aneTop = max(ane.unit == "W" ? 5 : 20, (aneSeries.compactMap { $0 }.max() ?? 0) * 1.1)
        let powerSeries = hist.map { $0.count > 3 ? $0[3] : nil }
        let powerTop = max(100, (powerSeries.compactMap { $0 }.max() ?? 0) * 1.1)
        Card(title: old ? "In use" : "In use now",
             trailing: old ? "last reading \(u.at.map { fmt(Date(timeIntervalSince1970: $0), "HH:mm:ss") } ?? "")" : "line: last 10 min") {
            percentMeter("GPU", now: u.gpu, mean: u.gpu_1m, values: hist.map { $0.count > 1 ? $0[1] : nil }, color: hex(0x3b6fd8),
                         holders: holders, extra: u.gpu_gb.map { String(format: " · %.1f GB", $0) } ?? "")
            percentMeter("CPU", now: u.cpu, mean: u.cpu_1m, values: hist.map { $0.first ?? nil }, color: hex(0x2f9e6b),
                         holders: [st.jobs.contains(where: \.active) ? "Hover for details" : "System"], extra: cores, slices: CPUSlice.slices(st.jobs, u))
            if let free = u.memory_free_pct {
                let used = Double(100 - free), gb = Double(ProcessInfo.processInfo.physicalMemory) / 1_073_741_824
                Meter(name: "MEM", share: used / 100, text: "\(100 - free)%", values: hist.map { $0.count > 4 ? $0[4].map { 100 - $0 } : nil },
                      color: hex(0xe0679a), detail: String(format: "%d%% free · %.0f of %.0f GB in use", free, used / 100 * gb, gb))
            }
            if u.power_w != nil {
                Meter(name: "ANE", share: (ane.value ?? 0) / aneTop, text: ane.value.map { String(format: "%.1f %@", $0, ane.unit) } ?? "?", values: aneSeries,
                      top: aneTop, color: hex(0x8a5fd0), detail: aneWho(u) + (ane.unit == "W" ? "" : " · memory traffic, macOS gives no watts"))
                Meter(name: "PWR", share: (u.total_w ?? 0) / powerTop, text: u.total_w.map { String(format: "%.0f W", $0) } ?? "?", values: powerSeries,
                      top: powerTop, color: hex(0xd9822b),
                      detail: powerDetail(u))
            }
            if let top = u.top, !top.isEmpty {
                Text("outside jobs (cores): " + top.prefix(3).map { String(format: "%@ %.1f", $0.name, $0.cores) }.joined(separator: " · "))
                    .font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(1)
            }
        }
    }
}

struct Header: View {
    let st: Snapshot?
    var body: some View {
        let s = summarize(st)
        HStack {
            Circle().fill(Color(nsColor: s.color)).frame(width: 10, height: 10)
            Text(s.headline).font(.headline).lineLimit(1)
            Spacer()
            Text(s.detail).font(.caption).foregroundStyle(.secondary)
        }
    }
}

/// A job on the time axis, in seconds from now; infinity where the time is not known.
struct Slot { let job: Job, start: Double, end: Double }

/// When each job runs at the latest, in queue order: every job is taken to use its whole time limit, so most start earlier.
/// A job that joins the queue with a higher priority can still delay the others.
func plan(_ st: Snapshot) -> [Slot] {
    let active = st.jobs.filter(\.active)
    let external = st.holder != nil && !active.contains(where: \.usesGPU)  // the GPU is taken outside matcha, for how long is not known
    var slots = active.map { Slot(job: $0, start: -Job.seconds($0.elapsed), end: max(0, Job.seconds($0.limit) - Job.seconds($0.elapsed))) }
    for job in st.jobs.filter({ $0.rank != nil }).sorted(by: { $0.rank! < $1.rank! }) {
        // A CPU job also waits while jobs of a higher priority fill the CPUs.
        let ahead = slots.filter { $0.job.conflicts(job) || (!job.usesGPU && $0.job.priority < job.priority) }
        let start = external && job.usesGPU ? .infinity : ahead.map(\.end).max() ?? 0
        slots.append(Slot(job: job, start: start, end: start + Job.seconds(job.limit)))
    }
    return slots
}

func span(_ seconds: Double) -> String {
    let m = Int((seconds / 60).rounded(.up))
    return m < 60 ? "\(m) min" : m % 60 == 0 ? "\(m / 60) h" : "\(m / 60) h \(m % 60) min"
}

/// The time axis: the runs so far take a fixed share on the left, the rest reaches to the end of the last job.
struct Axis {
    static let past = 0.12
    let end: Double
    func x(_ t: Double, _ width: CGFloat) -> CGFloat { width * min(1, max(0, Axis.past + (1 - Axis.past) * t / end)) }
    /// Round steps, at most four of them.
    var ticks: [Double] {
        let steps = [5, 10, 15, 30, 60, 120, 180, 360, 720, 1440].map { $0 * 60.0 }
        return Array(stride(from: 0, through: end, by: steps.first { end / $0 <= 4 } ?? end / 4))
    }
}

/// A stretch of one row. Jobs that overlap share it.
struct Block {
    var start: Double, end: Double, slots: [Slot]

    static func blocks(_ slots: [Slot]) -> [Block] {
        let running = slots.filter(\.job.active)
        var out = [Block]()
        if let start = running.map(\.start).min(), let end = running.map(\.end).max() { out.append(Block(start: start, end: end, slots: running)) }
        for s in slots where !s.job.active && s.start.isFinite {
            if let last = out.last, !last.slots[0].job.active, s.start < last.end {
                out[out.count - 1].end = max(last.end, s.end)
                out[out.count - 1].slots.append(s)
            } else { out.append(Block(start: s.start, end: s.end, slots: [s])) }
        }
        return out
    }

    var text: String {
        guard slots.count == 1, let s = slots.first else {
            return "\(slots.count) jobs: " + slots.map(\.job.name).joined(separator: ", ")
        }
        let j = s.job, both = j.note
        if j.active { return "#\(j.id) \(j.name)\(both) · \(j.state == "COMPLETING" ? "stopping" : "\(j.elapsed) / \(j.limit)") · P\(j.priority)" }
        return "#\(j.id) \(j.name)\(both) · by \(fmt(Date(timeIntervalSinceNow: s.start), s.start < 86400 ? "HH:mm" : "MMM d HH:mm")) · limit \(j.limit) · P\(j.priority) · \(j.reason)"
    }
}

/// A row of the timeline: one agent's jobs on one resource.
struct Row {
    let lane: String, agent: String
    var slots: [Slot]
    var key: String { lane + agent }
}

struct Track: View {
    let row: Row, axis: Axis
    @Binding var pointer: Pointer?
    struct Pointer { let row: String, x, width: CGFloat }

    static func hit(_ p: Pointer, _ row: Row, _ axis: Axis) -> Block? {
        Block.blocks(row.slots).last { b in
            let left = axis.x(b.start, p.width)
            return p.x >= left - 1 && p.x <= max(axis.x(b.end, p.width), left + 3)
        }
    }

    var body: some View {
        let slots = row.slots, blocks = Block.blocks(slots), running = slots.filter(\.job.active).count, unknown = slots.filter { $0.start.isInfinite }.count
        HStack(spacing: 6) {
            Text(row.agent).foregroundStyle(.secondary).truncationMode(.middle).frame(width: 112, alignment: .leading)
            Text(running > 0 ? "\(running)" : "").frame(width: 16, alignment: .trailing)
            GeometryReader { g in
                Canvas { ctx, size in
                    ctx.fill(Path(CGRect(origin: .zero, size: size)), with: .color(.primary.opacity(0.05)))
                    let now = axis.x(0, size.width)
                    for b in blocks {
                        let left = axis.x(b.start, size.width), right = axis.x(b.end, size.width)
                        let rect = CGRect(x: left, y: 2, width: max(3, right - left - 1), height: size.height - 4)
                        let job = b.slots[0].job
                        ctx.fill(Path(roundedRect: rect, cornerRadius: 2), with: .color(job.active ? job.tint.opacity(0.45) : .secondary.opacity(0.4)))
                        if job.active { ctx.fill(Path(roundedRect: CGRect(x: left, y: 2, width: max(3, now - left), height: size.height - 4), cornerRadius: 2), with: .color(job.tint)) }
                        // A name only where all of it fits; the pointer shows the others.
                        let label = ctx.resolve(Text(b.slots.count == 1 ? job.name : "\(b.slots.count) jobs").font(.system(size: 9)).foregroundColor(.primary))
                        let room = CGRect(x: max(left, job.active ? now : left), y: 0, width: 0, height: size.height)
                        if label.measure(in: size).width + 8 < rect.maxX - room.minX {
                            ctx.draw(label, at: CGPoint(x: room.minX + 4, y: size.height / 2), anchor: .leading)
                        }
                    }
                    if unknown > 0 {
                        ctx.draw(Text("\(unknown) queued, start not known").font(.system(size: 9)).foregroundColor(.secondary),
                                 at: CGPoint(x: size.width - 4, y: size.height / 2), anchor: .trailing)
                    }
                    ctx.fill(Path(CGRect(x: now, y: 0, width: 1, height: size.height)), with: .color(.primary))
                }
                .contentShape(Rectangle())
                .onContinuousHover { phase in
                    if case .active(let p) = phase { pointer = Pointer(row: row.key, x: p.x, width: g.size.width) } else { pointer = nil }
                }
            }
        }
        .frame(height: 18)
        .help(slots.map(\.job.summary).joined(separator: "\n"))
    }
}

/// Who has the GPU and the CPU and what follows, a row per agent, from the runs so far to the end of the queue.
struct Timeline: View {
    let st: Snapshot
    @State private var pointer: Track.Pointer?
    private let maxRows = 8  // so the panel fits the screen; further agents scroll

    func rows(_ lane: String, _ slots: [Slot]) -> [Row] {
        slots.reduce(into: []) { out, s in
            if let i = out.firstIndex(where: { $0.agent == s.job.agent }) { out[i].slots.append(s) } else { out.append(Row(lane: lane, agent: s.job.agent, slots: [s])) }
        }
    }

    func lane(_ name: String, _ status: String, _ rows: [Row], _ axis: Axis) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Text(name).fontWeight(.semibold)
                Spacer()
                Text(status).foregroundStyle(.secondary).truncationMode(.middle)
            }
            ForEach(rows, id: \.key) { Track(row: $0, axis: axis, pointer: $pointer) }
        }
    }

    var body: some View {
        let slots = plan(st), active = slots.filter(\.job.active), queued = slots.count - active.count
        let onGPU = active.filter(\.job.usesGPU), gpu = onGPU.first { !$0.job.shares } ?? onGPU.first, cpu = active.filter { $0.job.resource == "cpu" }
        let last = slots.map(\.end).max() ?? 0, guess = slots.contains(where: \.job.softLimit)
        let axis = Axis(end: max(600, slots.map(\.end).filter(\.isFinite).max() ?? 0))
        let gpuRows = rows("GPU", slots.filter(\.job.usesGPU)), cpuRows = rows("CPU", slots.filter { !$0.job.usesGPU })
        let note = pointer.flatMap { p in (gpuRows + cpuRows).first { $0.key == p.row }.flatMap { Track.hit(p, $0, axis) }?.text }
        let gpuStatus = gpu.map { $0.job.name + ($0.end.isFinite ? " · \($0.job.softLimit ? "about" : "up to") \(span($0.end)) left" : " · no time limit") + (onGPU.count > 1 ? " · +\(onGPU.count - 1) shared" : "") }
            ?? st.holder.map { "held by \($0) outside matcha" } ?? "free"
        let cpuStatus = gpu?.job.resource == "exclusive" ? "held by \(gpu!.job.name)" : cpu.isEmpty ? "free" : "\(cpu.count) running"
        let lanes = VStack(alignment: .leading, spacing: 6) {
            lane("GPU", gpuStatus, gpuRows, axis)
            lane("CPU", cpuStatus, cpuRows, axis)
        }
        VStack(alignment: .leading, spacing: 4) {
            if !slots.isEmpty {
                Canvas { ctx, size in
                    for t in axis.ticks {
                        let label = ctx.resolve(Text(t == 0 ? "now" : t < 3600 ? "+\(Int(t / 60))m" : "+\((t / 3600).formatted())h").foregroundColor(.secondary))
                        let x = axis.x(t, size.width)
                        if x + label.measure(in: size).width <= size.width { ctx.draw(label, at: CGPoint(x: x, y: size.height / 2), anchor: .leading) }
                    }
                }.frame(height: 12).padding(.leading, 140)
            }
            if gpuRows.count + cpuRows.count > maxRows {
                ScrollView { lanes }.frame(height: CGFloat(maxRows) * 20 + 44)  // the headings, and half a row to show that it scrolls
            } else { lanes }
            if !slots.isEmpty {
                HStack {
                    Text(note ?? "\(queued) queued").foregroundStyle(note == nil ? .secondary : .primary)
                    if note == nil {
                        Spacer()
                        if last.isFinite { Text("all done \(guess ? "in about" : "within") \(span(last))").foregroundStyle(.secondary) }
                    }
                }.frame(height: 14)
            }
        }.font(.system(size: 10)).monospacedDigit().lineLimit(1).onDisappear { pointer = nil }
    }
}

/// Jobs that wait for something other than their turn. When there are more than fit, the last line is cut in half to show that the list scrolls.
struct HeldList: View {
    let jobs: [Job]
    private let maxLines = 3

    var body: some View {
        let lines = VStack(spacing: 1) {
            ForEach(jobs) { job in
                HStack(spacing: 5) {
                    Circle().fill(job.tint).frame(width: 6, height: 6)
                    Text(job.name).truncationMode(.middle)
                    Spacer(minLength: 2)
                    Text(job.reason).foregroundStyle(.secondary)
                }.frame(height: 16).help(job.summary)
            }
        }
        VStack(alignment: .leading, spacing: 2) {
            Text("On hold \(jobs.count)").fontWeight(.semibold)
            if jobs.count > maxLines { ScrollView { lines }.frame(height: (CGFloat(maxLines) + 0.5) * 17) } else { lines }
        }.font(.system(size: 10)).lineLimit(1)
    }
}

struct ScheduleCard: View {
    let st: Snapshot
    var body: some View {
        let held = st.jobs.filter { $0.waiting && $0.rank == nil }
        Card(title: "Schedule", trailing: st.jobs.contains { $0.rank != nil } ? "gray: latest times, from the limits" : "") {
            Timeline(st: st)
            if !held.isEmpty { HeldList(jobs: held) }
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
                ScheduleCard(st: st)
                if let u = model.lastUsage { UsageCard(st: st, u: u) }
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
        Timer.scheduledTimer(withTimeInterval: pollSeconds, repeats: true) { [weak self] _ in self?.model.poll() }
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
func fetchOnce() -> Snapshot? {
    guard let data = try? Data(contentsOf: apiURL) else { return nil }
    return try? JSONDecoder().decode(Snapshot.self, from: data)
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
