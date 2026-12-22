import AVFoundation
import Foundation
import Testing
@testable import FreefallClient

@Test func voicePlayerResumesRenderingAfterTheEngineOrPlayerStops() throws {
    let player = VoicePlayer()
    try player.engine.enableManualRenderingMode(.offline, format: player.format, maximumFrameCount: 256)
    defer { player.stop() }
    let pcm = Data(repeating: 0x20, count: 512)
    let output = try #require(AVAudioPCMBuffer(pcmFormat: player.format, frameCapacity: 256))

    func expectPlayback() throws {
        try #require(player.engine.isRunning)
        #expect(try player.engine.renderOffline(256, to: output) == .success)
        let samples = try #require(output.floatChannelData).pointee
        let rendered = UnsafeBufferPointer(start: samples, count: Int(output.frameLength))
        #expect(rendered.contains { abs($0) > 0.1 })
    }

    player.play(pcm)
    try expectPlayback()
    player.engine.stop()
    player.play(pcm)
    try expectPlayback()
    player.flush()
    player.play(pcm)
    try expectPlayback()
}
