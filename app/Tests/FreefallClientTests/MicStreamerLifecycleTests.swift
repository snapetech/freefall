import AVFoundation
import Foundation
import Testing
@testable import FreefallClient

/// Synthetic microphone lifecycle: no audio device, tap or permission prompt.
@Suite struct MicStreamerLifecycleTests {
    final class FakeBackend: AudioInputBackend {
        enum StartFailure: Error { case failed }

        let format = AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1)!
        var calls: [String] = []
        var handlers: [(AVAudioPCMBuffer) -> Void] = []
        var startError: Error?
        var selectedDevice: UInt32?
        var onStart: (() -> Void)?
        var onStop: (() -> Void)?
        var onRemoveTap: (() -> Void)?

        func selectDevice(_ deviceID: UInt32?) { selectedDevice = deviceID }
        func tapFormat() -> AVAudioFormat { format }

        func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) {
            calls.append("installTap")
            handlers.append(handler)
        }

        func start() throws {
            calls.append("start")
            onStart?()
            if let startError { throw startError }
        }

        func stop() {
            calls.append("stop")
            onStop?()
        }
        func removeTap() {
            calls.append("removeTap")
            onRemoveTap?()
        }
    }

    final class Recorder {
        let lock = NSLock()
        let firstCallback = DispatchSemaphore(value: 0)
        var stopped = false
        var lateChunks = 0
        var lateLevels = 0
        var signaled = false

        func reset() {
            lock.withLock {
                stopped = false
                lateChunks = 0
                lateLevels = 0
                signaled = false
            }
        }

        func level() {
            var signal = false
            lock.withLock {
                if stopped { lateLevels += 1 }
                if !signaled { signaled = true; signal = true }
            }
            if signal { firstCallback.signal() }
        }

        func chunk() {
            var signal = false
            lock.withLock {
                if stopped { lateChunks += 1 }
                if !signaled { signaled = true; signal = true }
            }
            if signal { firstCallback.signal() }
        }
    }

    func buffer(seconds: Double = 0.02, amplitude: Float = 0.4) -> AVAudioPCMBuffer {
        let rate = 24_000.0
        let fmt = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1)!
        let n = AVAudioFrameCount(rate * seconds)
        let b = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: n)!
        b.frameLength = n
        let p = b.floatChannelData![0]
        for i in 0..<Int(n) { p[i] = amplitude * Float(sin(2 * .pi * 440 * Double(i) / rate)) }
        return b
    }

    @Test func stopStopsEngineBeforeRemovingTap() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        mic.deviceID = 7
        try mic.start()
        #expect(mic.running)
        #expect(backend.selectedDevice == 7)

        mic.stop()
        #expect(!mic.running)
        #expect(backend.calls == ["installTap", "start", "stop", "removeTap"])
    }

    @Test func failedStartRemovesTapAndDropsItsBuffers() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var chunks: [Data] = []
        var levels = 0
        mic.onChunk = { chunk in lock.withLock { chunks.append(chunk) } }
        mic.onLevel = { _ in lock.withLock { levels += 1 } }

        backend.startError = FakeBackend.StartFailure.failed
        #expect(throws: FakeBackend.StartFailure.self) { try mic.start() }
        #expect(!mic.running)
        #expect(backend.calls == ["installTap", "start", "removeTap"])

        let failedTap = try #require(backend.handlers.last)
        failedTap(buffer())
        mic.drainOutputForTesting()
        let (failedChunks, failedLevels) = lock.withLock { (chunks, levels) }
        #expect(failedChunks.isEmpty)
        #expect(failedLevels == 0)

        backend.startError = nil
        try mic.start()
        #expect(mic.running)
        #expect(backend.calls == ["installTap", "start", "removeTap", "installTap", "start"])

        let liveTap = try #require(backend.handlers.last)
        liveTap(buffer(seconds: 0.01))

        mic.stop()
        let (liveChunks, liveLevels) = lock.withLock { (chunks, levels) }
        #expect(liveLevels == 1)
        #expect(liveChunks.count == 1)  // 10 ms stays pending until stop
        #expect(liveChunks[0].count > 0 && liveChunks[0].count < 1_920)  // only the 10 ms live press
    }

    @Test func earlyTapBeforeFailedStartIsDiscarded() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var chunks: [Data] = []
        var levels = 0
        mic.onChunk = { chunk in lock.withLock { chunks.append(chunk) } }
        mic.onLevel = { _ in lock.withLock { levels += 1 } }

        let early = buffer(seconds: 0.041)
        backend.startError = FakeBackend.StartFailure.failed
        backend.onStart = { backend.handlers.last?(early) }
        #expect(throws: FakeBackend.StartFailure.self) { try mic.start() }
        backend.onStart = nil
        #expect(!mic.running)
        #expect(backend.calls == ["installTap", "start", "removeTap"])

        mic.drainOutputForTesting()
        let failed = lock.withLock { (chunks: chunks, levels: levels) }
        #expect(failed.chunks.isEmpty)
        #expect(failed.levels == 0)

        backend.startError = nil
        try mic.start()
        #expect(mic.running)
        let liveTap = try #require(backend.handlers.last)
        liveTap(buffer(seconds: 0.01))
        mic.stop()

        let next = lock.withLock { (chunks: chunks, levels: levels) }
        #expect(next.levels == 1)
        #expect(next.chunks.count == 1)
        #expect(next.chunks[0].count > 0 && next.chunks[0].count < 1_920)
    }

    @Test func repeatedStopIsIdempotent() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var chunks: [Data] = []
        mic.onChunk = { chunk in lock.withLock { chunks.append(chunk) } }
        try mic.start()
        backend.handlers[0](buffer())
        mic.stop()

        #expect(lock.withLock { chunks.count } == 1)
        let callsAfterFirstStop = backend.calls
        mic.stop()
        mic.stop()

        #expect(backend.calls == callsAfterFirstStop)
        #expect(backend.calls.filter { $0 == "stop" }.count == 1)
        #expect(backend.calls.filter { $0 == "removeTap" }.count == 1)
        #expect(lock.withLock { chunks.count } == 1)
        #expect(!mic.running)
    }

    @Test func twoPressesTearDownInOrderAndFlushSeparateAudio() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var chunks: [Data] = []
        mic.onChunk = { chunk in lock.withLock { chunks.append(chunk) } }

        try mic.start()
        backend.handlers[0](buffer(seconds: 0.02))
        mic.stop()
        #expect(backend.calls == ["installTap", "start", "stop", "removeTap"])
        #expect(lock.withLock { chunks.count } == 1)

        // A short second press starts clean: no pending samples from press one.
        try mic.start()
        backend.handlers[1](buffer(seconds: 0.01, amplitude: 0.1))
        mic.stop()
        #expect(backend.calls == ["installTap", "start", "stop", "removeTap",
                                  "installTap", "start", "stop", "removeTap"])
        let emitted = lock.withLock { chunks }
        #expect(emitted.count == 2)
        #expect(emitted[1].count > 0 && emitted[1].count < emitted[0].count)
        #expect(emitted[1] != emitted[0])
    }

    @Test func lateTapCallbackFromEarlierPressIsIgnored() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var chunks: [Data] = []
        var levels = 0
        mic.onChunk = { chunk in lock.withLock { chunks.append(chunk) } }
        mic.onLevel = { _ in lock.withLock { levels += 1 } }

        try mic.start()
        let press1 = try #require(backend.handlers.last)
        press1(buffer(seconds: 0.02))
        mic.stop()
        let press1State = lock.withLock { (chunks: chunks, levels: levels) }
        #expect(press1State.levels == 1)
        #expect(press1State.chunks.count == 1)
        let chunksAfterPress1 = press1State.chunks.count
        let levelsAfterPress1 = press1State.levels

        // Late callback after stop.
        press1(buffer(seconds: 0.02))
        mic.drainOutputForTesting()
        #expect(lock.withLock { (chunks.count, levels) } == (chunksAfterPress1, levelsAfterPress1))

        // Late callback after the next press has started.
        try mic.start()
        let press2 = try #require(backend.handlers.last)
        press1(buffer(seconds: 0.02))
        mic.drainOutputForTesting()
        #expect(lock.withLock { (chunks.count, levels) } == (chunksAfterPress1, levelsAfterPress1))

        press2(buffer(seconds: 0.01, amplitude: 0.1))

        // Old callback must not pollute press two's pending tail either.
        press1(buffer(seconds: 0.02))
        mic.stop()
        let press2State = lock.withLock { (chunks: chunks, levels: levels) }
        #expect(press2State.levels == levelsAfterPress1 + 1)
        #expect(press2State.chunks.count == chunksAfterPress1 + 1)
        #expect(press2State.chunks.last!.count < press1State.chunks[0].count)
    }

    @Test func finalTapDuringStopCompletesChunkBeforeTail() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var chunks: [Data] = []
        mic.onChunk = { chunk in lock.withLock { chunks.append(chunk) } }

        try mic.start()
        let tap = try #require(backend.handlers.last)
        tap(buffer(seconds: 0.030, amplitude: 0))
        // This tap begins inside backend.stop(), before the engine is quiescent.
        let last = buffer(seconds: 0.011)
        backend.onStop = { tap(last) }
        mic.stop()

        // 30 ms of silence followed by 10 ms of tone, then the last 1 ms.
        let emitted = lock.withLock { chunks }
        try #require(emitted.map(\.count) == [1_920, 48])
        #expect(emitted[0].prefix(1_440).allSatisfy { $0 == 0 })
        #expect(emitted[0].dropFirst(1_440).contains { $0 != 0 })
        #expect(emitted[1].contains { $0 != 0 })
    }

    @Test func inFlightFullChunkEmitsBeforeStopTail() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let recorderLock = NSLock()
        let fullChunkEntered = DispatchSemaphore(value: 0)
        let releaseFullChunk = DispatchSemaphore(value: 0)
        let stopDetachedTap = DispatchSemaphore(value: 0)
        let fullChunkBytes = 1_920  // 40 ms at 24 kHz PCM16
        var chunks: [Data] = []
        var blockedFullChunk = false
        var stopReturned = false
        var lateChunks = 0

        backend.onRemoveTap = { stopDetachedTap.signal() }
        mic.onChunk = { chunk in
            let block = recorderLock.withLock {
                if chunk.count == fullChunkBytes && !blockedFullChunk {
                    blockedFullChunk = true
                    return true
                }
                return false
            }
            if block {
                fullChunkEntered.signal()
                releaseFullChunk.wait()
            }
            recorderLock.withLock {
                if stopReturned { lateChunks += 1 }
                chunks.append(chunk)
            }
        }

        try mic.start()
        let handler = try #require(backend.handlers.last)
        let buf = buffer(seconds: 0.041)  // one full chunk and some pending
        let tapDone = DispatchGroup()
        tapDone.enter()
        // Dedicated OS threads avoid starving behind Swift Testing's cooperative pool on small CI runners.
        Thread {
            handler(buf)
            tapDone.leave()
        }.start()
        #expect(fullChunkEntered.wait(timeout: .now() + .seconds(5)) == .success)

        let stopDone = DispatchGroup()
        stopDone.enter()
        Thread {
            mic.stop()
            stopDone.leave()
        }.start()
        #expect(stopDetachedTap.wait(timeout: .now() + .seconds(5)) == .success)
        // stop() must drain outputQueue until the in-flight full chunk finishes.
        #expect(stopDone.wait(timeout: .now() + .milliseconds(30)) == .timedOut)
        releaseFullChunk.signal()

        #expect(stopDone.wait(timeout: .now() + .seconds(5)) == .success)
        tapDone.wait()

        let (emitted, late) = recorderLock.withLock {
            stopReturned = true
            return (chunks, lateChunks)
        }
        #expect(late == 0)
        try #require(emitted.count == 2)
        #expect(emitted[0].count == fullChunkBytes)
        #expect(emitted[1].count > 0 && emitted[1].count < fullChunkBytes)

        // A tap callback arriving after stop() returns emits nothing.
        handler(buf)
        mic.drainOutputForTesting()
        let (afterStop, lateAfterStop) = recorderLock.withLock { (chunks, lateChunks) }
        #expect(lateAfterStop == 0)
        #expect(afterStop.count == 2)
    }

    @Test func concurrentTapCallbacksRacingStopEmitNothingAfterStopReturns() throws {
        let backend = FakeBackend()
        let mic = MicStreamer(backend: backend)
        let recorder = Recorder()
        mic.onLevel = { _ in recorder.level() }
        mic.onChunk = { _ in recorder.chunk() }

        let buf = buffer(seconds: 0.041)  // one full chunk and some pending
        for _ in 0..<8 {
            recorder.reset()
            try mic.start()
            let handler = try #require(backend.handlers.last)
            let firing = DispatchGroup()
            for _ in 0..<4 {
                firing.enter()
                Thread {
                    handler(buf)
                    firing.leave()
                }.start()
            }
            #expect(recorder.firstCallback.wait(timeout: .now() + .seconds(5)) == .success)

            mic.stop()
            recorder.lock.withLock { recorder.stopped = true }
            firing.wait()
            mic.drainOutputForTesting()

            #expect(!mic.running)
            let (lateChunks, lateLevels) = recorder.lock.withLock {
                (recorder.lateChunks, recorder.lateLevels)
            }
            #expect(lateChunks == 0)
            #expect(lateLevels == 0)
        }
    }

    final class SpyOfflineBackend: AudioInputBackend {
        let inner = AVAudioEngineInputBackend()
        private let lock = NSLock()
        private var taps = 0
        let allTapsArrived = DispatchSemaphore(value: 0)
        let expectedTaps: Int
        var onRemoveTap: (() -> Void)?

        init(expectedTaps: Int) { self.expectedTaps = expectedTaps }

        func selectDevice(_ deviceID: UInt32?) { inner.selectDevice(deviceID) }
        func tapFormat() -> AVAudioFormat { inner.tapFormat() }
        func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) {
            inner.installTap(format: format) { [weak self] buf in
                handler(buf)
                guard let self else { return }
                let reached = self.lock.withLock {
                    self.taps += 1
                    return self.taps == self.expectedTaps
                }
                if reached { self.allTapsArrived.signal() }
            }
        }
        func start() throws { try inner.start() }
        func stop() { inner.stop() }
        func removeTap() {
            inner.removeTap()
            onRemoveTap?()
        }
    }

    struct OfflineCapture {
        let levels: Int
        let audio: Data
        let releasedAt: UInt64
        let stoppingAt: UInt64
        let releasedInTime: Bool
    }

    /// Offline manual rendering at 24 kHz: three 100 ms blocks, signal only in the last.
    func offlineCapture(holdFirstLevel: Bool) throws -> OfflineCapture {
        let spy = SpyOfflineBackend(expectedTaps: 3)
        let engine = spy.inner.engine
        let mic = MicStreamer(backend: spy)
        let fmt = try #require(AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1))
        try engine.enableManualRenderingMode(.offline, format: fmt, maximumFrameCount: 1024)
        let input = try #require(AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 1024))
        let output = try #require(AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: 1024))
        var offset = 0
        let ok = engine.inputNode.setManualRenderingInputPCMFormat(fmt) { n in
            input.frameLength = n
            for i in 0..<Int(n) {
                input.floatChannelData![0][i] = offset + i < 4800 ? 0 : 0.5
            }
            offset += Int(n)
            return input.audioBufferList
        }
        try #require(ok)
        engine.connect(engine.inputNode, to: engine.mainMixerNode, format: fmt)

        let lock = NSLock()
        let entered = DispatchSemaphore(value: 0)
        let release = DispatchSemaphore(value: 0)
        var levels = 0
        var pcm = Data()
        var releasedAt: UInt64 = 0
        var releasedInTime = false
        mic.onLevel = { _ in
            let first = lock.withLock {
                levels += 1
                return levels == 1
            }
            if first && holdFirstLevel {
                entered.signal()
                let result = release.wait(timeout: .now() + 2)
                lock.withLock {
                    releasedAt = DispatchTime.now().uptimeNanoseconds
                    releasedInTime = result == .success
                }
            }
        }
        mic.onChunk = { packet in
            lock.withLock { pcm.append(packet) }
        }
        try mic.start()
        defer {
            release.signal()
            mic.stop()
        }
        for n in [1024, 1024, 1024, 1024, 1024, 1024, 1024, 32] {
            let status = try engine.renderOffline(AVAudioFrameCount(n), to: output)
            try #require(status == .success && output.frameLength == n)
        }
        try #require(offset == 7200)
        if holdFirstLevel {
            try #require(entered.wait(timeout: .now() + 2) == .success)
            // All three tap buffers reach handleTap even while the first callback is still held.
            try #require(spy.allTapsArrived.wait(timeout: .now() + 2) == .success)
            // Release after backend.stop() + backend.removeTap() so stop() deterministically drains outputQueue.
            spy.onRemoveTap = { release.signal() }
        } else {
            try #require(spy.allTapsArrived.wait(timeout: .now() + 2) == .success)
        }
        let stoppingAt = DispatchTime.now().uptimeNanoseconds
        mic.stop()
        let (released, calls, audio) = lock.withLock { (releasedAt, levels, pcm) }
        return OfflineCapture(levels: calls, audio: audio, releasedAt: released,
                              stoppingAt: stoppingAt, releasedInTime: releasedInTime)
    }

    @Test func slowCallbackDoesNotDropQueuedOfflineAudioDuringStop() throws {
        let result = try offlineCapture(holdFirstLevel: true)
        #expect(result.releasedInTime)
        try #require(result.releasedAt > result.stoppingAt)
        #expect(result.levels == 3)
        #expect(result.audio.count / 2 == 7200)
        #expect(result.audio.contains { $0 != 0 })
    }

    @Test func offlineCaptureWithoutBacklogDeliversAllSamples() throws {
        let result = try offlineCapture(holdFirstLevel: false)
        #expect(result.levels == 3)
        #expect(result.audio.count / 2 == 7200)
        #expect(result.audio.contains { $0 != 0 })
    }
}
