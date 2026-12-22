import AppKit
import SwiftUI
import Testing
@testable import FreefallClient

/// Exercise the shared overlay host without a window, display or input event.
@MainActor @Test func aFullDisplayLayerDoesNotResizeItsPanelForSafeAreaChanges() {
    let size = CGSize(width: 800, height: 600)
    let host = FirstClickHostingView(rootView: Color.clear.frame(width: size.width, height: size.height))
    host.frame = CGRect(origin: .zero, size: size)
    for top: CGFloat in [0, 40, 0] {
        host.additionalSafeAreaInsets = NSEdgeInsets(top: top, left: 0, bottom: 0, right: 0)
        host.layoutSubtreeIfNeeded()
        #expect(host.window == nil)
        #expect(host.frame.size == size)
        #expect(host.intrinsicContentSize == NSSize(width: NSView.noIntrinsicMetric, height: NSView.noIntrinsicMetric))
    }
    #expect(host.safeAreaRegions.isEmpty)
    #expect(host.sizingOptions.isEmpty)
    #expect(host.acceptsFirstMouse(for: nil))
}
