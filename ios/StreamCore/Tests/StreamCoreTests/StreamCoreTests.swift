import Foundation
import Testing
@testable import StreamCore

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
