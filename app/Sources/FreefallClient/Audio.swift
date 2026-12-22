import AudioToolbox
import AVFoundation
import Combine
import Foundation

/// Converts any PCM buffer to 24 kHz mono 16-bit little-endian samples.
public final class PCMConverter {
    public static let outputFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24_000, channels: 1, interleaved: true)!
    let converter: AVAudioConverter

    public init?(from input: AVAudioFormat) {
        guard let c = AVAudioConverter(from: input, to: Self.outputFormat) else { return nil }
        // A discrete microphone layout has no speaker positions for a mono
        // downmix. Core Audio may return full buffers of zeros in that case.
        // Take the first input channel, leaving standard layouts unchanged.
        if input.channelCount > 1,
           input.channelLayout?.layoutTag == (kAudioChannelLayoutTag_DiscreteInOrder | input.channelCount) {
            c.channelMap = [0]
        }
        converter = c
    }

    public func convert(_ buffer: AVAudioPCMBuffer) -> [Int16] {
        let ratio = Self.outputFormat.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio + 32)
        guard let out = AVAudioPCMBuffer(pcmFormat: Self.outputFormat, frameCapacity: capacity) else { return [] }
        var fed = false
        var err: NSError?
        converter.convert(to: out, error: &err) { _, status in
            if fed {
                status.pointee = .noDataNow
                return nil
            }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        guard err == nil, let p = out.int16ChannelData else { return [] }
        return Array(UnsafeBufferPointer(start: p[0], count: Int(out.frameLength)))
    }
}

/// Collects samples and emits fixed-size chunks (default 40 ms at 24 kHz).
public struct PCMChunker {
    public let samplesPerChunk: Int
    var pending: [Int16] = []

    public init(chunkMs: Int = 40, sampleRate: Int = 24_000) {
        precondition((20...40).contains(chunkMs), "chunks are 20-40 ms")
        samplesPerChunk = sampleRate * chunkMs / 1000
    }

    /// Little-endian PCM16 chunks ready to send.
    public mutating func push(_ samples: [Int16]) -> [Data] {
        pending += samples
        var out: [Data] = []
        while pending.count >= samplesPerChunk {
            let chunk = pending.prefix(samplesPerChunk)
            pending.removeFirst(samplesPerChunk)
            out.append(Self.littleEndian(Array(chunk)))
        }
        return out
    }

    public mutating func flush() -> Data? {
        guard !pending.isEmpty else { return nil }
        defer { pending.removeAll() }
        return Self.littleEndian(pending)
    }

    public static func littleEndian(_ s: [Int16]) -> Data {
        var d = Data(capacity: s.count * 2)
        for v in s {
            let u = UInt16(bitPattern: v)
            d.append(UInt8(u & 0xFF))
            d.append(UInt8(u >> 8))
        }
        return d
    }
}

/// RMS level in 0...1 (dBFS -50...0 mapped linearly), drives the listening rings.
public enum AudioLevel {
    public static func rms(_ s: [Int16]) -> Double {
        guard !s.isEmpty else { return 0 }
        var sum = 0.0
        for v in s { let f = Double(v) / 32768; sum += f * f }
        return (sum / Double(s.count)).squareRoot()
    }

    public static func level(_ s: [Int16]) -> Double {
        let r = rms(s)
        guard r > 0 else { return 0 }
        let db = 20 * log10(r)
        return min(1, max(0, (db + 50) / 50))
    }
}

/// Request access without opening an audio stream.
@MainActor
public final class MicrophonePermission: ObservableObject {
    @Published public private(set) var status: AVAuthorizationStatus
    @Published public private(set) var requesting = false
    private let readStatus: () -> AVAuthorizationStatus
    private let request: () async -> Bool

    public convenience init() {
        self.init(readStatus: { MicStreamer.permission },
                  request: { await AVCaptureDevice.requestAccess(for: .audio) })
    }

    init(readStatus: @escaping () -> AVAuthorizationStatus, request: @escaping () async -> Bool) {
        self.readStatus = readStatus
        self.request = request
        status = readStatus()
    }

    public func refresh() {
        let current = readStatus()
        if current != status { status = current }
    }

    public func resolve(openSettings: () -> Void) async {
        guard !requesting else { return }
        refresh()
        guard status == .notDetermined else {
            openSettings()
            return
        }
        requesting = true
        defer { requesting = false }
        _ = await request()
        refresh()
    }
}

/// The microphone stream `AppState` drives. `MicStreamer` is the real one;
/// tests substitute a fake that records calls and feeds synthetic PCM.
public protocol MicrophoneStreaming: AnyObject {
    /// Runs off the audio thread on an internal serial queue; must not block on the main thread or call `stop()` synchronously.
    var onChunk: ((Data) -> Void)? { get set }
    /// Runs off the audio thread on an internal serial queue; must not block on the main thread or call `stop()` synchronously.
    var onLevel: ((Double) -> Void)? { get set }
    var deviceID: UInt32? { get set }
    func start() throws
    func stop()
}

/// The audio input calls `MicStreamer` makes, so tests can drive the
/// lifecycle offline without opening a microphone.
protocol AudioInputBackend: AnyObject {
    func selectDevice(_ deviceID: UInt32?)
    func tapFormat() -> AVAudioFormat
    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void)
    func start() throws
    func stop()
    func removeTap()
}

/// The real microphone input backed by `AVAudioEngine`.
final class AVAudioEngineInputBackend: AudioInputBackend {
    let engine = AVAudioEngine()

    func selectDevice(_ deviceID: UInt32?) {
        if var id = deviceID, let unit = engine.inputNode.audioUnit {
            // A device that vanished since Settings listed it: keep the default.
            _ = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0,
                                     &id, UInt32(MemoryLayout<UInt32>.size))
        }
    }

    func tapFormat() -> AVAudioFormat {
        let input = engine.inputNode
        return MicStreamer.tapFormat(hardware: input.inputFormat(forBus: 0), node: input.outputFormat(forBus: 0))
    }

    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) {
        engine.inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { buf, _ in handler(buf) }
    }

    func start() throws { try engine.start() }

    func stop() { engine.stop() }

    func removeTap() { engine.inputNode.removeTap(onBus: 0) }
}

/// Microphone -> 24 kHz mono PCM16 chunks. Starting it opens the mic (and may
/// prompt for permission); nothing starts it until the user holds the talk key.
public final class MicStreamer: MicrophoneStreaming {
    private let backend: any AudioInputBackend
    private let lock = NSLock()
    private let outputQueue = DispatchQueue(label: "ai.freefall.mic-output")
    private var _running = false
    private var converter: PCMConverter?
    private var chunker = PCMChunker()
    private var activeGeneration: UInt64 = 0
    // Tap batches that arrive before backend.start() returns; published only on success.
    private var startingBatches: [(level: Double, chunks: [Data])]?
    private var _onChunk: ((Data) -> Void)?
    private var _onLevel: ((Double) -> Void)?
    public var onChunk: ((Data) -> Void)? {
        get { lock.withLock { _onChunk } }
        set { lock.withLock { _onChunk = newValue } }
    }
    public var onLevel: ((Double) -> Void)? {
        get { lock.withLock { _onLevel } }
        set { lock.withLock { _onLevel = newValue } }
    }
    public var running: Bool { lock.withLock { _running } }
    /// Core Audio device to open; nil = the system default input.
    public var deviceID: UInt32?

    public init() { backend = AVAudioEngineInputBackend() }

    init(backend: any AudioInputBackend) { self.backend = backend }

    public static var permission: AVAuthorizationStatus { AVCaptureDevice.authorizationStatus(for: .audio) }

    public func start() throws {
        guard !lock.withLock({ _running }) else { return }
        backend.selectDevice(deviceID)
        let fmt = backend.tapFormat()
        let gen: UInt64 = lock.withLock {
            activeGeneration &+= 1
            chunker = PCMChunker()
            converter = PCMConverter(from: fmt)
            startingBatches = []
            return activeGeneration
        }
        backend.installTap(format: fmt) { [weak self] buf in self?.handleTap(buf, generation: gen) }
        do {
            try backend.start()
        } catch {
            lock.withLock {
                activeGeneration &+= 1
                converter = nil
                chunker = PCMChunker()
                startingBatches = nil
            }
            // Left in place, this tap makes the next start install a second
            // one on bus 0, and AVAudioEngine raises an uncaught exception.
            backend.removeTap()
            throw error
        }
        lock.withLock {
            _running = true
            let batches = startingBatches
            startingBatches = nil
            if let batches {
                let onLevel = _onLevel
                let onChunk = _onChunk
                for batch in batches {
                    outputQueue.async {
                        onLevel?(batch.level)
                        for c in batch.chunks { onChunk?(c) }
                    }
                }
            }
        }
    }

    /// The format the microphone tap is installed with: the input hardware's
    /// own (public #1207). After a switch to the saved device, the node's
    /// output format can still carry the output device's rate (44.1 kHz with
    /// the input at 48 kHz), and installTap then raises "format mismatch" and
    /// the mic never starts. `PCMConverter` resamples either way. The node's
    /// format stays the fallback when the hardware reports none.
    static func tapFormat(hardware: AVAudioFormat, node: AVAudioFormat) -> AVAudioFormat {
        hardware.sampleRate > 0 && hardware.channelCount > 0 ? hardware : node
    }

    public func stop() {
        let wasRunning: Bool = lock.withLock {
            guard _running else { return false }
            _running = false
            return true
        }
        guard wasRunning else { return }
        // Stop the audio engine before removing the tap so Core Audio is not rendering while the tap is detached (#2285).
        backend.stop()
        backend.removeTap()
        let (tail, onChunk): (Data?, ((Data) -> Void)?) = lock.withLock {
            activeGeneration &+= 1
            let tail = chunker.flush()
            converter = nil
            startingBatches = nil
            return (tail, _onChunk)
        }
        // Let callbacks already queued emit in order before our tail and before stop() returns.
        outputQueue.sync {}
        if let tail { onChunk?(tail) }
    }

    func drainOutputForTesting() { outputQueue.sync {} }

    /// Public so tests can feed generated buffers without a microphone.
    public func handle(_ buf: AVAudioPCMBuffer) {
        let emission: (level: Double, chunks: [Data], onLevel: ((Double) -> Void)?, onChunk: ((Data) -> Void)?)? = lock.withLock {
            if converter == nil { converter = PCMConverter(from: buf.format) }
            guard let converter else { return nil }
            let samples = converter.convert(buf)
            guard !samples.isEmpty else { return nil }
            return (AudioLevel.level(samples), chunker.push(samples), _onLevel, _onChunk)
        }
        guard let emission else { return }
        emission.onLevel?(emission.level)
        for c in emission.chunks { emission.onChunk?(c) }
    }

    func handleTap(_ buf: AVAudioPCMBuffer, generation: UInt64) {
        lock.withLock {
            guard generation == activeGeneration, let converter else { return }
            let samples = converter.convert(buf)
            guard !samples.isEmpty else { return }
            let batch = (level: AudioLevel.level(samples), chunks: chunker.push(samples))
            if startingBatches != nil {
                startingBatches?.append(batch)
                return
            }
            let onLevel = _onLevel
            let onChunk = _onChunk
            outputQueue.async {
                onLevel?(batch.level)
                for c in batch.chunks { onChunk?(c) }
            }
        }
    }
}

/// Watches whether PCM is still arriving while capture is active. Pure and
/// clock-injected so tests can drive stalls and recoveries without waiting.
/// Any PCM counts, including silence: only missing callbacks are a stall.
public struct MicrophoneAudioWatch: Equatable, Sendable {
    public static let defaultTimeout: TimeInterval = 2.0
    public let timeout: TimeInterval
    private var startedAt: TimeInterval?
    private var lastPCM: TimeInterval?
    private var warned = false

    public init(timeout: TimeInterval = Self.defaultTimeout) { self.timeout = timeout }

    public var isActive: Bool { startedAt != nil }

    public mutating func start(now: TimeInterval) {
        startedAt = now
        lastPCM = nil
        warned = false
    }

    public mutating func stop() {
        startedAt = nil
        lastPCM = nil
        warned = false
    }

    /// A PCM callback arrived. Returns true when this ends a stall that was
    /// already warned about, so the caller can clear the warning once.
    @discardableResult
    public mutating func pcm(now: TimeInterval) -> Bool {
        guard startedAt != nil else { return false }
        lastPCM = now
        let recovered = warned
        warned = false
        return recovered
    }

    /// While a warned stall goes on: seconds since the last PCM (or since
    /// capture started). nil when there is no warned stall.
    public func stalledFor(now: TimeInterval) -> TimeInterval? {
        guard let start = startedAt, warned else { return nil }
        return now - (lastPCM ?? start)
    }

    /// True once per stall, when no PCM arrived for `timeout` seconds since
    /// capture started or the last callback.
    public mutating func check(now: TimeInterval) -> Bool {
        guard let start = startedAt, !warned else { return false }
        guard now - (lastPCM ?? start) >= timeout else { return false }
        warned = true
        return true
    }
}
