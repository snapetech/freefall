import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient

struct BackgroundScrollTests {
    @Test func scrollFractionUsesOriginalPixelsAndClamps() {
        // Scroll down 200 px in 1000 px scrollable range starting at 0.2 -> 0.4.
        #expect(AXScrollBar.targetFraction(current: 0.2, deltaPx: 200, visibleLength: 500, contentLength: 1500) == 0.4)
        // Small pixel deltas stay distinct (unlike rounded wheel lines).
        let d1 = AXScrollBar.targetFraction(current: 0.0, deltaPx: 1, visibleLength: 500, contentLength: 1500)!
        let d40 = AXScrollBar.targetFraction(current: 0.0, deltaPx: 40, visibleLength: 500, contentLength: 1500)!
        let d59 = AXScrollBar.targetFraction(current: 0.0, deltaPx: 59, visibleLength: 500, contentLength: 1500)!
        #expect(d1 < d40 && d40 < d59)
        // Clamping at bottom and top.
        #expect(AXScrollBar.targetFraction(current: 0.9, deltaPx: 500, visibleLength: 500, contentLength: 1500) == 1.0)
        #expect(AXScrollBar.targetFraction(current: 0.1, deltaPx: -500, visibleLength: 500, contentLength: 1500) == 0.0)
        // No scrollable overflow returns nil.
        #expect(AXScrollBar.targetFraction(current: 0.0, deltaPx: 100, visibleLength: 500, contentLength: 500) == nil)
        #expect(AXScrollBar.targetFraction(current: 0.0, deltaPx: 100, visibleLength: 600, contentLength: 500) == nil)
    }

    @Test func choosesNearestScrollAreaFromNestedElement() {
        var outerWrites: [Double] = []
        var innerWrites: [Double] = []

        let outer = AXScrollArea(
            role: "AXScrollArea",
            verticalBar: {
                AXScrollBar(
                    visibleLength: 500, contentLength: 1500,
                    isSettable: { true }, readValue: { 0.0 },
                    setValue: { outerWrites.append($0); return true }
                )
            },
            horizontalBar: { nil },
            parent: { nil }
        )
        let inner = AXScrollArea(
            role: "AXScrollArea",
            verticalBar: {
                AXScrollBar(
                    visibleLength: 200, contentLength: 600,
                    isSettable: { true }, readValue: { 0.25 },
                    setValue: { innerWrites.append($0); return true }
                )
            },
            horizontalBar: { nil },
            parent: { outer }
        )
        let leaf = AXScrollArea(
            role: "AXStaticText",
            verticalBar: { nil },
            horizontalBar: { nil },
            parent: { inner }
        )

        let result = BackgroundScroll.perform(dx: 0, dy: 100, scrollArea: leaf, webArea: nil)
        #expect(result == AXScrollResult(movedAxes: [.y], skippedAxes: []))
        #expect(innerWrites == [0.5])
        #expect(outerWrites.isEmpty)
    }

    @Test func webAreaPicksFirstElementPastEdgeInBothDirections() {
        let viewport = CGRect(x: 0, y: 100, width: 800, height: 400) // bottom = 500
        let candidates = [
            AXScrollCandidate(frame: CGRect(x: 0, y: 40, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { true }),
            AXScrollCandidate(frame: CGRect(x: 0, y: 80, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { true }), // maxY=110 overlaps top
            AXScrollCandidate(frame: CGRect(x: 0, y: 200, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { true }),
            AXScrollCandidate(frame: CGRect(x: 0, y: 500, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { true }), // clamped bottom edge
            AXScrollCandidate(frame: CGRect(x: 0, y: 560, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { true }),
        ]

        let down = AXScrollWebArea.pickCandidate(from: candidates, viewport: viewport, axis: .y, deltaPx: 120)
        #expect(down?.frame.minY == 500)

        let up = AXScrollWebArea.pickCandidate(from: candidates, viewport: viewport, axis: .y, deltaPx: -120)
        #expect(up?.frame.minY == 80) // partially clipped above viewport.minY (100)

        let fullyAbove = candidates.filter { $0.frame.maxY <= viewport.minY }
        let upStrict = AXScrollWebArea.pickCandidate(from: fullyAbove, viewport: viewport, axis: .y, deltaPx: -120)
        #expect(upStrict?.frame.minY == 40)
    }

    @Test func webAreaBreaksClampedEdgeTiesInForwardDOMOrder() {
        let viewport = CGRect(x: 0, y: 100, width: 800, height: 400) // top = 100, bottom = 500
        var pickedDown: String?
        var pickedUp: String?

        // Chromium clamps all off-screen below-viewport nodes to minY == viewport.maxY,
        // and above-viewport nodes can tie at maxY == viewport.minY.
        let candidates = [
            AXScrollCandidate(frame: CGRect(x: 0, y: 70, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { pickedUp = "top-of-doc"; return true }),
            AXScrollCandidate(frame: CGRect(x: 0, y: 70, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { pickedUp = "just-above-viewport"; return true }),
            AXScrollCandidate(frame: CGRect(x: 0, y: 200, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { true }),
            AXScrollCandidate(frame: CGRect(x: 0, y: 500, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { pickedDown = "just-below-viewport"; return true }),
            AXScrollCandidate(frame: CGRect(x: 0, y: 500, width: 100, height: 30), canScrollToVisible: true, scrollToVisible: { pickedDown = "page-footer"; return true }),
        ]

        let down = AXScrollWebArea.pickCandidate(from: candidates, viewport: viewport, axis: .y, deltaPx: 200)
        #expect(down?.scrollToVisible() == true)
        #expect(pickedDown == "just-below-viewport")

        let up = AXScrollWebArea.pickCandidate(from: candidates, viewport: viewport, axis: .y, deltaPx: -200)
        #expect(up?.scrollToVisible() == true)
        #expect(pickedUp == "just-above-viewport")
    }

    @Test func traverseForwardVisitsTopToBottomDOMOrder() {
        struct FakeNode {
            let name: String
            let kids: [FakeNode]
        }
        let tree = [
            FakeNode(name: "lead", kids: [FakeNode(name: "p1", kids: []), FakeNode(name: "p2", kids: [])]),
            FakeNode(name: "body", kids: [FakeNode(name: "p3", kids: [])]),
            FakeNode(name: "footer", kids: []),
        ]
        let names = AXScrollWebArea.traverseForward(roots: tree, maxNodes: 10, children: \.kids).map(\.name)
        #expect(names == ["lead", "p1", "p2", "body", "p3", "footer"])
        let bounded = AXScrollWebArea.traverseForward(roots: tree, maxNodes: 3, children: \.kids).map(\.name)
        #expect(bounded == ["lead", "p1", "p2"])
    }

    @Test func webAreaRespectsStepLimitAndDeadline() {
        let viewport = CGRect(x: 0, y: 0, width: 800, height: 400)
        var calls = 0
        var refY: CGFloat = 200
        let web = AXScrollWebArea(
            viewport: viewport,
            readCandidates: {
                [AXScrollCandidate(
                    frame: CGRect(x: 0, y: 400, width: 100, height: 30),
                    canScrollToVisible: true,
                    scrollToVisible: { calls += 1; refY -= 20; return true }
                )]
            },
            readReferenceOrigin: { CGPoint(x: 0, y: refY) },
            maxSteps: 3,
            deadlineSeconds: 10
        )
        #expect(web.scroll(axis: .y, deltaPx: 500, now: { 0 }))
        #expect(calls == 3)

        // Deadline expired after first call stops immediately.
        var deadlineCalls = 0
        var tick: TimeInterval = 0
        var refY2: CGFloat = 200
        let deadlineWeb = AXScrollWebArea(
            viewport: viewport,
            readCandidates: {
                [AXScrollCandidate(
                    frame: CGRect(x: 0, y: 400, width: 100, height: 30),
                    canScrollToVisible: true,
                    scrollToVisible: { deadlineCalls += 1; refY2 -= 20; tick += 2.0; return true }
                )]
            },
            readReferenceOrigin: { CGPoint(x: 0, y: refY2) },
            maxSteps: 8,
            deadlineSeconds: 1.5
        )
        #expect(deadlineWeb.scroll(axis: .y, deltaPx: 500, now: { tick }))
        #expect(deadlineCalls == 1)
    }

    @Test func twoAxisPartialSuccessDoesNotTriggerFullFallback() {
        // Vertical bar succeeds; horizontal bar is missing/unsupported.
        var yWrites: [Double] = []
        let area = AXScrollArea(
            role: "AXScrollArea",
            verticalBar: {
                AXScrollBar(
                    visibleLength: 500, contentLength: 1500,
                    isSettable: { true }, readValue: { 0.1 },
                    setValue: { yWrites.append($0); return true }
                )
            },
            horizontalBar: { nil },
            parent: { nil }
        )

        let result = BackgroundScroll.perform(dx: 120, dy: 200, scrollArea: area, webArea: nil)
        #expect(result.handled)
        #expect(result.movedAxes == [.y])
        #expect(result.skippedAxes == [.x])
        #expect(yWrites.count == 1)
        #expect(abs(yWrites[0] - 0.3) < 1e-9)
    }

    @Test func fallsBackWhenNeitherPathApplies() {
        let nonScrollArea = AXScrollArea(
            role: "AXWindow",
            verticalBar: { nil },
            horizontalBar: { nil },
            parent: { nil }
        )
        let result = BackgroundScroll.perform(dx: 0, dy: 120, scrollArea: nonScrollArea, webArea: nil)
        #expect(!result.handled)
        #expect(result.movedAxes.isEmpty)
        #expect(result.skippedAxes == [.y])
    }
}
