import Foundation
import CoreMedia
import CoreVideo
import Synchronization
import Testing
@testable import StreamCore

// MARK: - Camera preview

@Test func previewRotationMatchesSensorNativeLandscapeRightConvention() {
    #expect(PreviewInterfaceOrientation.portrait.rotationRadians == .pi / 2)
    #expect(PreviewInterfaceOrientation.landscapeRight.rotationRadians == 0)
    #expect(PreviewInterfaceOrientation.landscapeLeft.rotationRadians == .pi)
    #expect(PreviewInterfaceOrientation.portraitUpsideDown.rotationRadians == -.pi / 2)
}

@Test func arkitPreviewSamplePreservesDimensionsAttachmentsAndFormatCache() throws {
    var firstStorage: CVPixelBuffer?
    var secondStorage: CVPixelBuffer?
    #expect(CVPixelBufferCreate(
        kCFAllocatorDefault, 32, 18, kCVPixelFormatType_32BGRA, nil, &firstStorage
    ) == kCVReturnSuccess)
    #expect(CVPixelBufferCreate(
        kCFAllocatorDefault, 32, 18, kCVPixelFormatType_32BGRA, nil, &secondStorage
    ) == kCVReturnSuccess)
    let firstPixelBuffer = try #require(firstStorage)
    let secondPixelBuffer = try #require(secondStorage)
    let factory = PreviewSampleBufferFactory()

    let first = try factory.makeSampleBuffer(
        imageBuffer: firstPixelBuffer,
        presentationTimeStamp: CMTime(seconds: 1.25, preferredTimescale: 1_000_000_000)
    )
    let cachedFormat = try #require(factory.cachedFormatDescription)
    let second = try factory.makeSampleBuffer(
        imageBuffer: secondPixelBuffer,
        presentationTimeStamp: CMTime(seconds: 2.5, preferredTimescale: 1_000_000_000)
    )

    let dimensions = CMVideoFormatDescriptionGetDimensions(
        try #require(CMSampleBufferGetFormatDescription(first))
    )
    #expect(dimensions.width == 32)
    #expect(dimensions.height == 18)
    #expect(factory.cachedFormatDescription === cachedFormat)
    #expect(CMSampleBufferGetFormatDescription(second) === cachedFormat)
    let attachments = try #require(
        CMSampleBufferGetSampleAttachmentsArray(first, createIfNecessary: false)
            as? [[CFString: Any]]
    )
    let displayImmediately = attachments.first?[kCMSampleAttachmentKey_DisplayImmediately] as? Bool
    #expect(displayImmediately == true)
}

@Test func previewSampleRebuildsFormatForSameDimensionsWithDifferentPixelFormat() throws {
    var bgraStorage: CVPixelBuffer?
    var argbStorage: CVPixelBuffer?
    #expect(CVPixelBufferCreate(
        kCFAllocatorDefault, 32, 18, kCVPixelFormatType_32BGRA, nil, &bgraStorage
    ) == kCVReturnSuccess)
    #expect(CVPixelBufferCreate(
        kCFAllocatorDefault, 32, 18, kCVPixelFormatType_32ARGB, nil, &argbStorage
    ) == kCVReturnSuccess)
    let bgra = try #require(bgraStorage)
    let argb = try #require(argbStorage)
    let factory = PreviewSampleBufferFactory()

    let first = try factory.makeSampleBuffer(imageBuffer: bgra, presentationTimeStamp: .zero)
    let firstFormat = try #require(CMSampleBufferGetFormatDescription(first))
    let second = try factory.makeSampleBuffer(imageBuffer: argb, presentationTimeStamp: .zero)
    let secondFormat = try #require(CMSampleBufferGetFormatDescription(second))

    #expect(firstFormat !== secondFormat)
    #expect(CMFormatDescriptionGetMediaSubType(firstFormat) == kCVPixelFormatType_32BGRA)
    #expect(CMFormatDescriptionGetMediaSubType(secondFormat) == kCVPixelFormatType_32ARGB)
    #expect(factory.cachedFormatDescription === secondFormat)
}

@Test func turboLookupTableHasExpectedEndpointsAndHueProgression() {
    #expect(TurboColormap.lookupTable.count == 256)
    #expect(TurboColormap.lookupTable.first == TurboColor(red: 35, green: 23, blue: 27))
    #expect(TurboColormap.lookupTable.last == TurboColor(red: 144, green: 13, blue: 0))
    let cool = TurboColormap.lookupTable[64]
    let middle = TurboColormap.lookupTable[128]
    let warm = TurboColormap.lookupTable[192]
    #expect(cool.blue > cool.red)
    #expect(middle.green > middle.blue)
    #expect(warm.red > warm.blue)
}

@Test func depthPreviewNormalizerExcludesInvalidZeroAndGuardsConstantFrames() {
    let varied = packedDepth([0, 900, 1_800, 0])
    #expect(DepthPreviewNormalizer.validRange(in: varied) == 900...1_800)
    let constantRange = DepthPreviewNormalizer.validRange(in: packedDepth([1_200, 1_200]))
    #expect(constantRange == 1_200...1_200)
    #expect(DepthPreviewNormalizer.lookupIndex(for: 1_200, range: 1_200...1_200) == 128)
    #expect(DepthPreviewNormalizer.validRange(in: packedDepth([0, 0])) == nil)
}

@Test func depthPreviewColorizerProducesIOSurfaceBGRAAtDepthDimensions() throws {
    let pixelBuffer = try DepthPreviewColorizer().colorize(packedDepth([0, 500, 1_000, 2_000], width: 2))
    #expect(CVPixelBufferGetWidth(pixelBuffer) == 2)
    #expect(CVPixelBufferGetHeight(pixelBuffer) == 2)
    #expect(CVPixelBufferGetPixelFormatType(pixelBuffer) == kCVPixelFormatType_32BGRA)
    #expect(CVPixelBufferGetIOSurface(pixelBuffer) != nil)
}

@Test func depthPreviewColorizerReusesPoolForMatchingDimensions() throws {
    let colorizer = DepthPreviewColorizer()
    _ = try colorizer.colorize(packedDepth([500, 1_000], width: 2))
    _ = try colorizer.colorize(packedDepth([1_500, 2_000], width: 2))
    #expect(colorizer.poolCreationCount == 1)
}

@Test func depthPreviewColorizerRebuildsPoolWhenDimensionsChange() throws {
    let colorizer = DepthPreviewColorizer()
    _ = try colorizer.colorize(packedDepth([500, 1_000], width: 2))
    _ = try colorizer.colorize(packedDepth([500, 1_000, 1_500], width: 3))
    #expect(colorizer.poolCreationCount == 2)
}

@Test func depthPreviewColorizerSerializesConcurrentAlternatingDimensions() throws {
    let colorizer = DepthPreviewColorizer()
    let failures = Mutex<[String]>([])
    let iterations = 400

    DispatchQueue.concurrentPerform(iterations: iterations) { index in
        let width = index.isMultiple(of: 2) ? 2 : 3
        let height = index.isMultiple(of: 2) ? 2 : 1
        let values = (0..<(width * height)).map { UInt16(500 + $0) }
        do {
            let pixelBuffer = try colorizer.colorize(packedDepth(values, width: width))
            if CVPixelBufferGetWidth(pixelBuffer) != width
                || CVPixelBufferGetHeight(pixelBuffer) != height {
                failures.withLock {
                    $0.append(
                        "input=\(width)x\(height), output="
                            + "\(CVPixelBufferGetWidth(pixelBuffer))x"
                            + "\(CVPixelBufferGetHeight(pixelBuffer))"
                    )
                }
            }
        } catch {
            failures.withLock { $0.append(String(describing: error)) }
        }
    }

    #expect(failures.withLock { $0 }.isEmpty)
    #expect((1...iterations).contains(colorizer.poolCreationCount))
    _ = try colorizer.colorize(packedDepth([500, 1_000], width: 2))
    let settledPoolCreationCount = colorizer.poolCreationCount
    _ = try colorizer.colorize(packedDepth([1_500, 2_000], width: 2))
    #expect(colorizer.poolCreationCount == settledPoolCreationCount)
}

@Test func latestFrameHandoffReplacesAnOccupiedSlotWithTheLatestFrame() throws {
    let processingStarted = DispatchSemaphore(value: 0)
    let releaseProcessing = DispatchSemaphore(value: 0)
    let receivedTwo = DispatchSemaphore(value: 0)
    let factory = PreviewSampleBufferFactory()
    let receivedWidths = Mutex<[Int]>([])
    let handoff = LatestFrameHandoff<PackedDepthBuffer>(
        label: "com.emve.iphonererun.latest-frame-handoff.test",
        processor: { depth, timestamp in
        if depth.width == 1 {
            processingStarted.signal()
            releaseProcessing.wait()
        }
        var storage: CVPixelBuffer?
        CVPixelBufferCreate(
            kCFAllocatorDefault, depth.width, 1, kCVPixelFormatType_32BGRA, nil, &storage
        )
        return try factory.makeSampleBuffer(
            imageBuffer: #require(storage), presentationTimeStamp: timestamp
        )
        },
        errorHandler: { _ in }
    )
    let target: LatestFrameHandoff<PackedDepthBuffer>.Target = { sample in
        let width = CVPixelBufferGetWidth(CMSampleBufferGetImageBuffer(sample)!)
        let count = receivedWidths.withLock { values in
            values.append(width)
            return values.count
        }
        if count == 2 { receivedTwo.signal() }
    }

    handoff.submit(packedDepth([1], width: 1), presentationTimeStamp: .zero, target: target)
    #expect(processingStarted.wait(timeout: .now() + 1) == .success)
    handoff.submit(packedDepth([1, 2], width: 2), presentationTimeStamp: .zero, target: target)
    handoff.submit(packedDepth([1, 2, 3], width: 3), presentationTimeStamp: .zero, target: target)
    releaseProcessing.signal()
    #expect(receivedTwo.wait(timeout: .now() + 1) == .success)
    #expect(receivedWidths.withLock { $0 } == [1, 3])
}

@Test func cameraPreviewFactoryProducesSampleBuffer() throws {
    var storage: CVPixelBuffer?
    CVPixelBufferCreate(
        kCFAllocatorDefault, 3, 2, kCVPixelFormatType_32BGRA, nil, &storage
    )
    let received = DispatchSemaphore(value: 0)
    let dimensions = Mutex<(width: Int, height: Int)?>(nil)
    let errors = Mutex<[String]>([])
    let handoff = LatestFrameHandoff<CVPixelBuffer>.cameraPreview(
        labelSuffix: "camera-factory-test",
        onError: { error in
            errors.withLock { $0.append(String(describing: error)) }
        }
    )
    handoff.submit(try #require(storage), presentationTimeStamp: .zero) { sample in
        guard let imageBuffer = CMSampleBufferGetImageBuffer(sample) else { return }
        dimensions.withLock {
            $0 = (CVPixelBufferGetWidth(imageBuffer), CVPixelBufferGetHeight(imageBuffer))
        }
        received.signal()
    }

    #expect(received.wait(timeout: .now() + 1) == .success)
    #expect(dimensions.withLock { $0 }?.width == 3)
    #expect(dimensions.withLock { $0 }?.height == 2)
    #expect(errors.withLock { $0 }.isEmpty)
}

@Test func depthPreviewFactoryProducesSampleBuffer() {
    let received = DispatchSemaphore(value: 0)
    let dimensions = Mutex<(width: Int, height: Int)?>(nil)
    let errors = Mutex<[String]>([])
    let handoff = LatestFrameHandoff<PackedDepthBuffer>.depthPreview(
        labelSuffix: "depth-factory-test",
        onError: { error in
            errors.withLock { $0.append(String(describing: error)) }
        }
    )
    handoff.submit(packedDepth([500, 1_000], width: 2), presentationTimeStamp: .zero) { sample in
        guard let imageBuffer = CMSampleBufferGetImageBuffer(sample) else { return }
        dimensions.withLock {
            $0 = (CVPixelBufferGetWidth(imageBuffer), CVPixelBufferGetHeight(imageBuffer))
        }
        received.signal()
    }

    #expect(received.wait(timeout: .now() + 1) == .success)
    #expect(dimensions.withLock { $0 }?.width == 2)
    #expect(dimensions.withLock { $0 }?.height == 1)
    #expect(errors.withLock { $0 }.isEmpty)
}

private func packedDepth(_ values: [UInt16], width: Int? = nil) -> PackedDepthBuffer {
    let width = width ?? values.count
    let height = values.count / width
    var data = Data(count: values.count * 2)
    data.withUnsafeMutableBytes { (bytes: UnsafeMutableRawBufferPointer) in
        for (index, value) in values.enumerated() {
            bytes[index * 2] = UInt8(truncatingIfNeeded: value)
            bytes[index * 2 + 1] = UInt8(truncatingIfNeeded: value >> 8)
        }
    }
    return PackedDepthBuffer(width: width, height: height, rowStrideBytes: width * 2, data: data)
}

// MARK: - Bounded queue

@Test func boundedQueuePreservesFIFOOrder() async {
    let queue = BoundedSampleQueue<Int>(capacity: 3)
    queue.enqueue(1)
    queue.enqueue(2)
    #expect(await queue.next() == 1)
    #expect(await queue.next() == 2)
    #expect(queue.count == 0)
}

@Test func boundedQueueEvictsOldestAndCountsDrops() async {
    let queue = BoundedSampleQueue<Int>(capacity: 2)
    queue.enqueue(1)
    queue.enqueue(2)
    queue.enqueue(3)
    #expect(queue.count == 2)
    #expect(queue.dropCount == 1)
    #expect(await queue.next() == 2)
    #expect(await queue.next() == 3)
}

@Test func boundedQueueDiscardAllReturnsCount() {
    let queue = BoundedSampleQueue<Int>(capacity: 3)
    queue.enqueue(1)
    queue.enqueue(2)
    #expect(queue.discardAll() == 2)
    #expect(queue.count == 0)
    #expect(queue.dropCount == 0)
}

@Test func boundedQueueWakesSuspendedConsumer() async {
    let queue = BoundedSampleQueue<Int>(capacity: 1)
    let consumer = Task { await queue.next() }
    await Task.yield()
    queue.enqueue(42)
    #expect(await consumer.value == 42)
}

@Test func nodeClockUsesMachAbsoluteDomain() {
    let before = NodeClock.nowNanoseconds()
    let after = NodeClock.nowNanoseconds()
    #expect(NodeClock.clockDomainID == "mach_absolute")
    #expect(after >= before)
}

// MARK: - Depth conversion

@Test func depthMetersConvertToPackedUInt16MillimetersWithNearestEvenRounding() {
    let values: [Float] = [
        0, -1, .nan, .infinity, -.infinity,
        0.000_5, 0.001_5, 0.002_5, 1.234_5, 65.534_5, 65.535, 65.535_5, 65.536,
    ]
    let converted = values.withUnsafeBufferPointer { buffer in
        DepthConversion.uint16MillimetersLE(
            values: buffer,
            width: values.count,
            height: 1,
            sourceRowStride: values.count
        )
    }

    #expect(converted.rowStrideBytes == values.count * 2)
    #expect(converted.data == Data([
        0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
        0, 0, 2, 0, 2, 0, 210, 4, 254, 255, 255, 255, 0, 0, 0, 0,
    ]))
}

@Test func depthConversionHonorsSourceStrideAndPacksOutputRows() {
    let values: [Float] = [0.001, 0.002, 99, 99, 1.000, 2.500, 99, 99]
    let converted = values.withUnsafeBufferPointer { buffer in
        DepthConversion.uint16MillimetersLE(
            values: buffer,
            width: 2,
            height: 2,
            sourceRowStride: 4
        )
    }

    #expect(converted.rowStrideBytes == 4)
    #expect(converted.data == Data([1, 0, 2, 0, 232, 3, 196, 9]))
}

@Test func float16DepthExpandsToTightlyPackedFloat32Rows() {
    let source: [Float16] = [1.0, 2.5, 99.0, 3.25, 4.0, 99.0]
    let result = source.withUnsafeBufferPointer {
        DepthConversion.float32Meters(values: $0, width: 2, height: 2, sourceRowStride: 3)
    }
    #expect(result == [1.0, 2.5, 3.25, 4.0])
}

@Test func float16DirectDepthPackingMatchesTwoPassReferenceForStridedValues() {
    let source: [Float16] = [
        .nan, .infinity, -.infinity, 99,
        -1, 0, 0.0015, 99,
        65.5, 65.56, Float16.greatestFiniteMagnitude, 99,
    ]
    let direct = source.withUnsafeBufferPointer {
        DepthConversion.uint16MillimetersLE(
            values: $0, width: 3, height: 3, sourceRowStride: 4
        )
    }
    let float32 = source.withUnsafeBufferPointer {
        DepthConversion.float32Meters(
            values: $0, width: 3, height: 3, sourceRowStride: 4
        )
    }
    let reference = float32.withUnsafeBufferPointer {
        DepthConversion.uint16MillimetersLE(
            values: $0, width: 3, height: 3, sourceRowStride: 3
        )
    }

    #expect(direct == reference)
}

@Test func lidarMulticamSelectionRequiresPairingAndDepthFormat() {
    let eligible = DualCameraDepthCandidate(
        isLidar: true, pairedWithUltraWide: true, width: 1280, height: 720,
        supports30FPS: true, isMultiCamSupported: true,
        depthFloat16PixelCounts: [256 * 192, 320 * 240]
    )
    #expect(DualCameraDepthPolicy.eligible(eligible))
    #expect(!DualCameraDepthPolicy.eligible(DualCameraDepthCandidate(
        isLidar: true, pairedWithUltraWide: false, width: 1280, height: 720,
        supports30FPS: true, isMultiCamSupported: true,
        depthFloat16PixelCounts: [256 * 192]
    )))
    #expect(!DualCameraDepthPolicy.eligible(DualCameraDepthCandidate(
        isLidar: true, pairedWithUltraWide: true, width: 1280, height: 720,
        supports30FPS: true, isMultiCamSupported: true,
        depthFloat16PixelCounts: []
    )))
    #expect(DualCameraDepthPolicy.largestDepthFormatIndex(
        pixelCounts: eligible.depthFloat16PixelCounts
    ) == 1)
}

@Test func depthOutputWiringIsRequestedOnlyForEligibleRunningCapture() {
    #expect(DualCameraDepthPolicy.shouldWireDepthOutput(
        depthEnabled: true, sessionRunning: true, lidarActive: true, hasDepthOutput: false
    ))
    #expect(!DualCameraDepthPolicy.shouldWireDepthOutput(
        depthEnabled: false, sessionRunning: true, lidarActive: true, hasDepthOutput: false
    ))
    #expect(!DualCameraDepthPolicy.shouldWireDepthOutput(
        depthEnabled: true, sessionRunning: false, lidarActive: true, hasDepthOutput: false
    ))
    #expect(!DualCameraDepthPolicy.shouldWireDepthOutput(
        depthEnabled: true, sessionRunning: true, lidarActive: false, hasDepthOutput: false
    ))
    #expect(!DualCameraDepthPolicy.shouldWireDepthOutput(
        depthEnabled: true, sessionRunning: true, lidarActive: true, hasDepthOutput: true
    ))
}

@Test func replacementDualRuntimeResetsDepthAfterDualArkitDualLifecycle() {
    let dualCapabilities = NodeCapabilities(streams: [
        NodeStreamCapability(streamID: NodeRuntimeStream.videoWide, supported: true),
        NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
        NodeStreamCapability(streamID: NodeRuntimeStream.depthLidar, supported: true),
    ])
    var firstDual = dualCapabilities.initialAppliedConfiguration()
    firstDual.streams[firstDual.streams.firstIndex {
        $0.streamID == NodeRuntimeStream.depthLidar
    }!].enabled = true
    #expect(firstDual.streamEnabled(NodeRuntimeStream.depthLidar))

    let arkit = NodeCapabilities(streams: [
        NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
        NodeStreamCapability(streamID: NodeRuntimeStream.depth, supported: true),
    ]).initialAppliedConfiguration()
    #expect(!arkit.streamEnabled(NodeRuntimeStream.depth))

    let replacementDual = dualCapabilities.initialAppliedConfiguration()
    let replacementDepthEnabled = replacementDual.streamEnabled(NodeRuntimeStream.depthLidar)
    #expect(!replacementDepthEnabled)
    #expect(!DualCameraDepthPolicy.shouldWireDepthOutput(
        depthEnabled: replacementDepthEnabled,
        sessionRunning: false,
        lidarActive: true,
        hasDepthOutput: false
    ))
}

@Test func dualLidarCapabilityAdvertisesDisabledDepthWithoutConfidence() {
    let noLidar = NodeCapabilities(streams: [
        NodeStreamCapability(streamID: NodeRuntimeStream.videoWide, supported: true),
        NodeStreamCapability(streamID: NodeRuntimeStream.videoUltraWide, supported: true),
        NodeStreamCapability(streamID: NodeRuntimeStream.depth, supported: false),
        NodeStreamCapability(streamID: NodeRuntimeStream.confidence, supported: false),
    ])
    #expect(noLidar.protobuf.streams.map(\.streamID) == [
        "video/wide", "video/ultrawide", "depth/arkit", "confidence/arkit",
    ])

    let lidar = NodeCapabilities(streams: noLidar.streams + [
        NodeStreamCapability(streamID: NodeRuntimeStream.depthLidar, supported: true),
    ])
    let applied = lidar.initialAppliedConfiguration()
    #expect(lidar.protobuf.streams.last?.streamID == "depth/lidar")
    #expect(applied.streams.first { $0.streamID == "depth/lidar" }?.enabled == false)
    #expect(!lidar.streams.contains { $0.streamID == "confidence/lidar" })
}

// MARK: - Backoff

@Test func backoffDoublesToCapWithoutJitter() {
    var schedule = BackoffSchedule(base: 0.5, cap: 8.0, jitterFraction: 0, random: { _ in 0 })
    let delays = (0..<6).map { _ in schedule.nextDelay() }
    #expect(delays == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0])
    schedule.reset()
    #expect(schedule.nextDelay() == 0.5)
}

@Test func backoffJitterStaysBounded() {
    var low = BackoffSchedule(base: 0.5, cap: 8.0, jitterFraction: 0.2, random: { $0.lowerBound })
    var high = BackoffSchedule(base: 0.5, cap: 8.0, jitterFraction: 0.2, random: { $0.upperBound })
    #expect(low.nextDelay() == 0.4)
    #expect(high.nextDelay() == 0.6)
}

// MARK: - Annex-B

@Test func avccToAnnexBWithParameterSetsOnKeyframe() throws {
    let sps = Data([0x67, 0x42, 0x00, 0x1E])
    let pps = Data([0x68, 0xCE, 0x38, 0x80])
    let idr = Data([0x65, 0x11, 0x22])
    let avcc = Data([0x00, 0x00, 0x00, 0x03]) + idr
    let annexB = try AnnexB.accessUnit(
        fromAVCC: avcc, nalLengthSize: 4, parameterSets: [sps, pps], isKeyframe: true
    )
    let expected = AnnexB.startCode + sps + AnnexB.startCode + pps + AnnexB.startCode + idr
    #expect(annexB == expected)
}

@Test func avccToAnnexBNonKeyframeSkipsParameterSets() throws {
    let nonIDR = Data([0x41, 0x9A, 0x00])
    let avcc = Data([0x00, 0x00, 0x00, 0x03]) + nonIDR
    let annexB = try AnnexB.accessUnit(
        fromAVCC: avcc, nalLengthSize: 4, parameterSets: [Data([0x67])], isKeyframe: false
    )
    #expect(annexB == AnnexB.startCode + nonIDR)
}

@Test func avccMultipleNALUnits() throws {
    let nalA = Data([0x41, 0x01])
    let nalB = Data([0x41, 0x02, 0x03])
    let avcc = Data([0x00, 0x00, 0x00, 0x02]) + nalA + Data([0x00, 0x00, 0x00, 0x03]) + nalB
    let annexB = try AnnexB.accessUnit(
        fromAVCC: avcc, nalLengthSize: 4, parameterSets: [], isKeyframe: false
    )
    #expect(annexB == AnnexB.startCode + nalA + AnnexB.startCode + nalB)
}

@Test func avccTruncatedNALThrows() {
    let avcc = Data([0x00, 0x00, 0x00, 0x09, 0x41])
    #expect(throws: AnnexB.ConversionError.truncatedNALUnit) {
        _ = try AnnexB.accessUnit(fromAVCC: avcc, nalLengthSize: 4, parameterSets: [], isKeyframe: false)
    }
}

@Test func avccSubdataSliceParsesCorrectly() throws {
    // Regression guard: Data slices keep their parent's indices; the parser
    // must use startIndex-relative offsets.
    let full = Data([0xFF, 0xFF]) + Data([0x00, 0x00, 0x00, 0x01, 0x65])
    let slice = full[2...]
    let annexB = try AnnexB.accessUnit(
        fromAVCC: slice, nalLengthSize: 4, parameterSets: [], isKeyframe: false
    )
    #expect(annexB == AnnexB.startCode + Data([0x65]))
}
