import AppKit
import ApplicationServices
import Foundation
import FreefallCore

/// Accessibility scroll support for macOS Background mode (#2673).
/// Posted `CGEvent` scroll-wheel events sent via `postToPid` are ignored by
/// Safari, TextEdit, and Chrome; setting the scroll area's `AXValue` or
/// invoking `AXScrollToVisible` on web-area elements moves content in the
/// background without touching the real pointer or focus.
enum AXScrollAxis: String, CaseIterable, Sendable {
    case x
    case y
}

/// Testable seam for one axis of an `AXScrollArea` scroll bar.
struct AXScrollBar {
    var visibleLength: Double
    var contentLength: Double
    var isSettable: () -> Bool
    var readValue: () -> Double?
    var setValue: (Double) -> Bool

    var scrollableLength: Double { max(0, contentLength - visibleLength) }

    /// Computes the target `0...1` `AXValue` fraction for a pixel delta.
    /// Returns `nil` when there is no scrollable overflow.
    static func targetFraction(current: Double, deltaPx: Int, visibleLength: Double, contentLength: Double) -> Double? {
        let scrollable = contentLength - visibleLength
        guard scrollable > 0, deltaPx != 0 else { return nil }
        let clampedCurrent = min(1.0, max(0.0, current))
        return min(1.0, max(0.0, clampedCurrent + Double(deltaPx) / scrollable))
    }

    /// Applies `deltaPx` directly via `AXValue`.
    /// Returns `true` when the scroll bar accepted the update (or was already clamped at the target edge).
    func scroll(by deltaPx: Int) -> Bool {
        guard deltaPx != 0, scrollableLength > 0, isSettable(), let current = readValue() else { return false }
        guard let next = Self.targetFraction(
            current: current,
            deltaPx: deltaPx,
            visibleLength: visibleLength,
            contentLength: contentLength
        ) else { return false }
        let clampedCurrent = min(1.0, max(0.0, current))
        if abs(next - clampedCurrent) < 1e-6 { return true }
        return setValue(next)
    }
}

/// One `AXScrollArea` candidate with optional horizontal/vertical scroll bars.
struct AXScrollArea {
    var role: String
    var verticalBar: () -> AXScrollBar?
    var horizontalBar: () -> AXScrollBar?
    var parent: () -> AXScrollArea?

    func bar(for axis: AXScrollAxis) -> AXScrollBar? {
        switch axis {
        case .x: horizontalBar()
        case .y: verticalBar()
        }
    }

    /// Walks up from `start` (inclusive) to find the nearest `AXScrollArea`
    /// exposing a bar for `axis`. Bounded to prevent pathological AX cycles.
    static func nearest(from start: AXScrollArea, axis: AXScrollAxis, maxDepth: Int = 12) -> AXScrollArea? {
        var current: AXScrollArea? = start
        for _ in 0..<maxDepth {
            guard let node = current else { break }
            if node.role == "AXScrollArea", node.bar(for: axis) != nil {
                return node
            }
            current = node.parent()
        }
        return nil
    }
}

/// A candidate element inside a scroll-bar-less web area (Chromium/Electron).
struct AXScrollCandidate {
    var frame: CGRect
    var canScrollToVisible: Bool
    var scrollToVisible: () -> Bool
}

/// Testable seam for `AXScrollToVisible` scrolling on web areas without scroll bars.
struct AXScrollWebArea {
    var viewport: CGRect
    /// Returns the current ordered candidates inside the web area.
    var readCandidates: () -> [AXScrollCandidate]
    /// Returns a visible reference element's origin (used to measure displacement).
    var readReferenceOrigin: () -> CGPoint?
    var maxSteps: Int = 8
    var deadlineSeconds: TimeInterval = 1.5

    /// Picks the first candidate just past the viewport edge in the requested
    /// direction (assuming `candidates` is in forward top-to-bottom /
    /// left-to-right DOM order). Handles Chromium's clamped edge coordinates
    /// where off-screen elements tie at `minY == viewport.maxY` (scroll down
    /// picks the first tied element; scroll up picks the last tied element).
    static func pickCandidate(
        from candidates: [AXScrollCandidate],
        viewport: CGRect,
        axis: AXScrollAxis,
        deltaPx: Int
    ) -> AXScrollCandidate? {
        guard deltaPx != 0 else { return nil }
        let eligible = candidates.filter(\.canScrollToVisible)
        let tolerance: CGFloat = 1.0
        switch (axis, deltaPx > 0) {
        case (.y, true):  // scroll down -> first element below viewport bottom (ties keep first)
            return eligible
                .filter { $0.frame.minY >= viewport.maxY - tolerance || $0.frame.maxY > viewport.maxY + tolerance }
                .min { $0.frame.minY < $1.frame.minY }
        case (.y, false): // scroll up -> last element above viewport top (ties keep last)
            return eligible
                .filter { $0.frame.maxY <= viewport.minY + tolerance || $0.frame.minY < viewport.minY - tolerance }
                .max { $0.frame.maxY <= $1.frame.maxY }
        case (.x, true):  // scroll right -> first element past viewport right (ties keep first)
            return eligible
                .filter { $0.frame.minX >= viewport.maxX - tolerance || $0.frame.maxX > viewport.maxX + tolerance }
                .min { $0.frame.minX < $1.frame.minX }
        case (.x, false): // scroll left -> last element past viewport left (ties keep last)
            return eligible
                .filter { $0.frame.maxX <= viewport.minX + tolerance || $0.frame.minX < viewport.minX - tolerance }
                .max { $0.frame.maxX <= $1.frame.maxX }
        }
    }

    /// Walks a tree in forward pre-order (first child first), bounded by `maxNodes`.
    /// Forward order is essential for Chromium/Electron: off-screen elements tie
    /// at the clamped viewport edge, so reverse traversal picks the page footer.
    static func traverseForward<Node>(
        roots: [Node],
        maxNodes: Int,
        children: (Node) -> [Node]
    ) -> [Node] {
        var out: [Node] = []
        var stack = Array(roots.reversed())
        while let n = stack.popLast(), out.count < maxNodes {
            out.append(n)
            stack.append(contentsOf: children(n).reversed())
        }
        return out
    }

    /// Invokes `AXScrollToVisible` repeatedly until the reference element has
    /// moved by at least `abs(deltaPx)`, no candidate progresses, or the step
    /// limit / deadline is reached. Returns `true` if at least one step moved.
    func scroll(axis: AXScrollAxis, deltaPx: Int, now: () -> TimeInterval) -> Bool {
        guard deltaPx != 0, maxSteps > 0 else { return false }
        let targetDistance = Double(abs(deltaPx))
        let startOrigin = readReferenceOrigin()
        let deadline = now() + deadlineSeconds
        var moved = false

        for _ in 0..<maxSteps {
            if now() >= deadline { break }
            let beforeOrigin = readReferenceOrigin()
            guard let candidate = Self.pickCandidate(
                from: readCandidates(),
                viewport: viewport,
                axis: axis,
                deltaPx: deltaPx
            ) else { break }
            guard candidate.scrollToVisible() else { break }
            moved = true

            guard let start = startOrigin, let after = readReferenceOrigin() else {
                // Without a measurable reference element, stop after one step
                // rather than overshooting blindly.
                break
            }
            if let before = beforeOrigin {
                let stepDelta = axis == .y ? abs(after.y - before.y) : abs(after.x - before.x)
                if stepDelta < 1.0 { break }
            }
            let totalDelta = axis == .y ? abs(Double(after.y - start.y)) : abs(Double(after.x - start.x))
            if totalDelta >= targetDistance { break }
        }
        return moved
    }
}

/// Outcome of attempting an AX-first scroll across one or both axes.
struct AXScrollResult: Equatable, Sendable {
    var movedAxes: [AXScrollAxis]
    var skippedAxes: [AXScrollAxis]

    /// True whenever at least one axis was handled by AX. Callers MUST NOT
    /// replay the full wheel `CGEvent` when this is true, even if another axis
    /// was skipped — doing so would double-scroll the handled axis (#2673).
    var handled: Bool { !movedAxes.isEmpty }
}

enum BackgroundScroll {
    /// Attempts each non-zero axis using the nearest `AXScrollArea` scroll bar
    /// first, then an `AXScrollToVisible` web area if present.
    /// Uses original pixel deltas (`dx`, `dy`), never rounded wheel lines.
    static func perform(
        dx: Int,
        dy: Int,
        scrollArea: AXScrollArea?,
        webArea: AXScrollWebArea?,
        now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    ) -> AXScrollResult {
        var moved: [AXScrollAxis] = []
        var skipped: [AXScrollAxis] = []

        let requested: [(AXScrollAxis, Int)] = [(.x, dx), (.y, dy)].filter { $0.1 != 0 }
        for (axis, delta) in requested {
            if let area = scrollArea.flatMap({ AXScrollArea.nearest(from: $0, axis: axis) }),
               let bar = area.bar(for: axis),
               bar.scroll(by: delta)
            {
                moved.append(axis)
                continue
            }
            if let web = webArea, web.scroll(axis: axis, deltaPx: delta, now: now) {
                moved.append(axis)
                continue
            }
            skipped.append(axis)
        }
        return AXScrollResult(movedAxes: moved, skippedAxes: skipped)
    }
}

// MARK: - Live AXNode adapters

extension AXScrollBar {
    fileprivate static func live(bar: AXNode, area: AXNode, axis: AXScrollAxis) -> AXScrollBar? {
        guard let areaFrame = area.frame else { return nil }
        let visible = axis == .y ? Double(areaFrame.height) : Double(areaFrame.width)
        guard visible > 0 else { return nil }

        let contentNode = (area.attr(kAXContentsAttribute) as? [AXUIElement]).flatMap { $0.first.map(AXNode.init) }
            ?? area.children.first { $0.role != "AXScrollBar" }
        let contentFrame = contentNode?.frame
        let content = contentFrame.map { axis == .y ? Double($0.height) : Double($0.width) } ?? 0
        guard content > visible else { return nil }

        return AXScrollBar(
            visibleLength: visible,
            contentLength: content,
            isSettable: { bar.isSettable(kAXValueAttribute) },
            readValue: { (bar.attr(kAXValueAttribute) as? NSNumber)?.doubleValue },
            setValue: { bar.set(kAXValueAttribute, NSNumber(value: $0)) }
        )
    }
}

extension AXScrollArea {
    static func live(from node: AXNode) -> AXScrollArea {
        AXScrollArea(
            role: node.role,
            verticalBar: {
                node.node(kAXVerticalScrollBarAttribute).flatMap { AXScrollBar.live(bar: $0, area: node, axis: .y) }
            },
            horizontalBar: {
                node.node(kAXHorizontalScrollBarAttribute).flatMap { AXScrollBar.live(bar: $0, area: node, axis: .x) }
            },
            parent: { node.parent.map(AXScrollArea.live(from:)) }
        )
    }
}

extension AXScrollWebArea {
    static func live(from hit: AXNode, maxDepth: Int = 12, maxNodes: Int = 1000) -> AXScrollWebArea? {
        var current: AXNode? = hit
        var webArea: AXNode?
        for _ in 0..<maxDepth {
            guard let n = current else { break }
            if n.role == "AXWebArea" {
                webArea = n
                break
            }
            current = n.parent
        }
        guard let root = webArea, let viewport = root.frame, !viewport.isEmpty else { return nil }

        func collectCandidates() -> [(AXNode, CGRect)] {
            traverseForward(roots: root.children, maxNodes: maxNodes, children: \.children).compactMap { n in
                guard let f = n.frame, !f.isEmpty else { return nil }
                return (n, f)
            }
        }

        // Capture a stable reference element currently inside the viewport.
        let initialRef = collectCandidates().first { _, f in
            viewport.intersects(f) && f.height > 0 && f.height < viewport.height
        }?.0

        return AXScrollWebArea(
            viewport: viewport,
            readCandidates: {
                collectCandidates().map { node, frame in
                    AXScrollCandidate(
                        frame: frame,
                        canScrollToVisible: node.actions.contains("AXScrollToVisible"),
                        scrollToVisible: { node.perform("AXScrollToVisible") }
                    )
                }
            },
            readReferenceOrigin: { initialRef?.frame?.origin }
        )
    }
}
