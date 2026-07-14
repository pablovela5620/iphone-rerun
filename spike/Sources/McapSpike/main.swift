import Darwin
import Foundation
import MCAP
import SensorProto
import SwiftProtobuf

private let videoTopic = "video"
private let imuTopic = "imu"
private let videoRate = 30
private let imuRate = 100
private let nanosecondsPerSecond: UInt64 = 1_000_000_000
private let defaultDirectory = URL(fileURLWithPath: "/tmp/mcap-spike", isDirectory: true)

private enum SpikeError: Error, CustomStringConvertible {
    case invalidArguments(String)
    case descriptorNotFound([String])
    case countMismatch(topic: String, expected: Int, actual: Int)

    var description: String {
        switch self {
        case .invalidArguments(let message):
            return message
        case .descriptorNotFound(let paths):
            return "descriptor_set.binpb not found; checked: \(paths.joined(separator: ", "))"
        case .countMismatch(let topic, let expected, let actual):
            return "readback mismatch for \(topic): expected \(expected), got \(actual)"
        }
    }
}

private final class FileWritable: IWritable {
    private let handle: FileHandle
    private var byteCount: UInt64 = 0

    init(url: URL) throws {
        FileManager.default.createFile(atPath: url.path, contents: nil)
        handle = try FileHandle(forWritingTo: url)
    }

    deinit {
        try? handle.close()
    }

    func position() -> UInt64 {
        byteCount
    }

    func write(_ data: Data) async {
        do {
            try handle.write(contentsOf: data)
            byteCount += UInt64(data.count)
        } catch {
            fatalError("MCAP file write failed: \(error)")
        }
    }
}

private struct FileReadable: IRandomAccessReadable {
    let handle: FileHandle

    func size() -> UInt64 {
        (try? handle.seekToEnd()) ?? 0
    }

    func read(offset: UInt64, length: UInt64) -> Data? {
        do {
            try handle.seek(toOffset: offset)
            return try handle.read(upToCount: Int(length))
        } catch {
            return nil
        }
    }
}

private struct Counts {
    var messagesByTopic: [String: Int] = [:]
    var protobufBytesByTopic: [String: UInt64] = [:]

    var totalMessages: Int {
        messagesByTopic.values.reduce(0, +)
    }

    var totalProtobufBytes: UInt64 {
        protobufBytesByTopic.values.reduce(0, +)
    }
}

private struct WorkloadResult {
    let counts: Counts
    let fileBytes: UInt64
    let wallSeconds: Double
    let peakRSSBytes: UInt64
}

private enum Mode {
    case write(durationSeconds: Int, output: URL, crash: Bool)
    case count(URL)
}

private func parseArguments(_ arguments: [String]) throws -> Mode {
    if arguments.first == "--count" {
        guard arguments.count == 2 else {
            throw SpikeError.invalidArguments("usage: mcap-spike --count <file>")
        }
        return .count(URL(fileURLWithPath: arguments[1]))
    }

    var duration = 60
    var crash = false
    var output: URL?
    var index = 0
    while index < arguments.count {
        switch arguments[index] {
        case "--crash":
            crash = true
            index += 1
        case "--duration":
            guard index + 1 < arguments.count,
                  let value = Int(arguments[index + 1]), value > 0
            else {
                throw SpikeError.invalidArguments("--duration requires a positive integer")
            }
            duration = value
            index += 2
        case "--output":
            guard index + 1 < arguments.count else {
                throw SpikeError.invalidArguments("--output requires a path")
            }
            output = URL(fileURLWithPath: arguments[index + 1])
            index += 2
        default:
            throw SpikeError.invalidArguments("unknown argument: \(arguments[index])")
        }
    }

    if crash && duration < 31 {
        throw SpikeError.invalidArguments("--crash requires --duration of at least 31 seconds")
    }
    let filename = crash ? "crashed.mcap" : "spike.mcap"
    return .write(
        durationSeconds: duration,
        output: output ?? defaultDirectory.appendingPathComponent(filename),
        crash: crash
    )
}

private func descriptorSetData() throws -> Data {
    let sourceURL = URL(fileURLWithPath: #filePath)
    let repositoryURL = sourceURL
        .deletingLastPathComponent() // McapSpike
        .deletingLastPathComponent() // Sources
        .deletingLastPathComponent() // spike
    let currentURL = URL(fileURLWithPath: FileManager.default.currentDirectoryPath, isDirectory: true)
    let candidates = [
        repositoryURL.appendingPathComponent("src/iphone_rerun/v1/descriptor_set.binpb"),
        currentURL.appendingPathComponent("../src/iphone_rerun/v1/descriptor_set.binpb"),
        currentURL.appendingPathComponent("src/iphone_rerun/v1/descriptor_set.binpb"),
    ]
    for candidate in candidates where FileManager.default.fileExists(atPath: candidate.path) {
        return try Data(contentsOf: candidate)
    }
    throw SpikeError.descriptorNotFound(candidates.map(\.path))
}

private func randomData(count: Int) -> Data {
    var data = Data(count: count)
    data.withUnsafeMutableBytes { bytes in
        if let address = bytes.baseAddress {
            arc4random_buf(address, count)
        }
    }
    return data
}

private func identity(streamID: String, sequence: UInt64, timestamp: UInt64) -> IphoneRerun_V1_SampleIdentity {
    var value = IphoneRerun_V1_SampleIdentity()
    value.nodeID = "00000000-0000-0000-0000-000000000001"
    value.streamID = streamID
    value.sessionID = "mcap-spike-session"
    value.streamEpoch = 1
    value.sequence = sequence
    value.captureID = sequence
    value.sourceTimestampNs = Int64(timestamp)
    value.clockDomainID = "synthetic_monotonic"
    return value
}

private func videoData(index: Int, timestamp: UInt64) throws -> Data {
    var sample = IphoneRerun_V1_VideoSample()
    sample.identity = identity(streamID: "video/wide", sequence: UInt64(index + 1), timestamp: timestamp)
    sample.keyframe = index % videoRate == 0
    sample.codecConfigID = 1
    sample.sendTimestampNs = Int64(timestamp + 500_000)
    sample.payload = randomData(count: sample.keyframe ? 20_000 : 16_600)
    return try sample.serializedData()
}

private func imuData(index: Int, timestamp: UInt64) throws -> Data {
    let phase = Double(index) / Double(imuRate)
    var sample = IphoneRerun_V1_ImuSample()
    sample.identity = identity(streamID: "imu/motion", sequence: UInt64(index + 1), timestamp: timestamp)
    sample.accelX = sin(phase) * 0.08
    sample.accelY = cos(phase) * 0.06
    sample.accelZ = 1.0 + sin(phase * 0.5) * 0.02
    sample.gyroX = cos(phase * 1.7) * 0.12
    sample.gyroY = sin(phase * 1.3) * 0.09
    sample.gyroZ = cos(phase * 0.7) * 0.04
    return try sample.serializedData()
}

private func peakRSSBytes() -> UInt64 {
    var usage = rusage()
    guard getrusage(RUSAGE_SELF, &usage) == 0 else { return 0 }
    // Darwin reports ru_maxrss in bytes (Linux reports KiB).
    return UInt64(usage.ru_maxrss)
}

private func fileSize(_ url: URL) throws -> UInt64 {
    let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
    return (attributes[.size] as? NSNumber)?.uint64Value ?? 0
}

private func printCounts(_ counts: Counts, prefix: String) {
    let videoCount = counts.messagesByTopic[videoTopic, default: 0]
    let imuCount = counts.messagesByTopic[imuTopic, default: 0]
    let videoBytes = counts.protobufBytesByTopic[videoTopic, default: 0]
    let imuBytes = counts.protobufBytesByTopic[imuTopic, default: 0]
    print("\(prefix)_MESSAGES \(counts.totalMessages)")
    print("\(prefix)_VIDEO_MESSAGES \(videoCount)")
    print("\(prefix)_IMU_MESSAGES \(imuCount)")
    print("\(prefix)_PROTOBUF_BYTES \(counts.totalProtobufBytes)")
    print("\(prefix)_VIDEO_PROTOBUF_BYTES \(videoBytes)")
    print("\(prefix)_IMU_PROTOBUF_BYTES \(imuBytes)")
}

private func countMessages(at url: URL) throws -> Counts {
    let handle = try FileHandle(forReadingFrom: url)
    defer { try? handle.close() }
    let reader = try MCAPRandomAccessReader(FileReadable(handle: handle))
    let iterator = reader.messageIterator()
    var counts = Counts()
    while let message = try iterator.next() {
        let topic = reader.channelsById[message.channelID]?.topic ?? "channel-\(message.channelID)"
        counts.messagesByTopic[topic, default: 0] += 1
        counts.protobufBytesByTopic[topic, default: 0] += UInt64(message.data.count)
    }
    return counts
}

private func writeWorkload(durationSeconds: Int, output: URL, crash: Bool) async throws -> WorkloadResult {
    try FileManager.default.createDirectory(
        at: output.deletingLastPathComponent(),
        withIntermediateDirectories: true
    )
    if FileManager.default.fileExists(atPath: output.path) {
        try FileManager.default.removeItem(at: output)
    }

    let writable = try FileWritable(url: output)
    let writer = MCAPWriter(writable, MCAPWriter.Options(useChunks: true, compressChunk: nil))
    let descriptor = try descriptorSetData()
    let start = ContinuousClock.now

    await writer.start(library: "iphone-rerun-mcap-spike", profile: "")
    let videoSchema = await writer.addSchema(
        name: IphoneRerun_V1_VideoSample.protoMessageName,
        encoding: "protobuf",
        data: descriptor
    )
    let imuSchema = await writer.addSchema(
        name: IphoneRerun_V1_ImuSample.protoMessageName,
        encoding: "protobuf",
        data: descriptor
    )
    let videoChannel = await writer.addChannel(
        schemaID: videoSchema,
        topic: videoTopic,
        messageEncoding: "protobuf",
        metadata: [:]
    )
    let imuChannel = await writer.addChannel(
        schemaID: imuSchema,
        topic: imuTopic,
        messageEncoding: "protobuf",
        metadata: [:]
    )

    let durationNanoseconds = UInt64(durationSeconds) * nanosecondsPerSecond
    let crashNanoseconds = 30 * nanosecondsPerSecond
    var videoIndex = 0
    var imuIndex = 0
    var nextVideoTime: UInt64 = 0
    var nextImuTime: UInt64 = 0
    var counts = Counts()

    while min(nextVideoTime, nextImuTime) < durationNanoseconds {
        let nextTimestamp = min(nextVideoTime, nextImuTime)
        if crash && nextTimestamp >= crashNanoseconds {
            let elapsed = start.duration(to: ContinuousClock.now)
            print("MODE crash")
            print("CRASH_AT_DATA_SECONDS 30")
            print("OUTPUT \(output.path)")
            print("TOTAL_BYTES \(writable.position())")
            print("WALL_SECONDS \(String(format: "%.6f", elapsed.seconds))")
            print("PEAK_RSS_BYTES \(peakRSSBytes())")
            printCounts(counts, prefix: "WRITTEN")
            fflush(stdout)
            _exit(9)
        }

        if nextVideoTime <= nextImuTime {
            let data = try videoData(index: videoIndex, timestamp: nextVideoTime)
            await writer.addMessage(
                Message(
                    channelID: videoChannel,
                    sequence: UInt32(videoIndex),
                    logTime: nextVideoTime,
                    publishTime: nextVideoTime,
                    data: data
                )
            )
            counts.messagesByTopic[videoTopic, default: 0] += 1
            counts.protobufBytesByTopic[videoTopic, default: 0] += UInt64(data.count)
            videoIndex += 1
            nextVideoTime = UInt64(videoIndex) * nanosecondsPerSecond / UInt64(videoRate)
        } else {
            let data = try imuData(index: imuIndex, timestamp: nextImuTime)
            await writer.addMessage(
                Message(
                    channelID: imuChannel,
                    sequence: UInt32(imuIndex),
                    logTime: nextImuTime,
                    publishTime: nextImuTime,
                    data: data
                )
            )
            counts.messagesByTopic[imuTopic, default: 0] += 1
            counts.protobufBytesByTopic[imuTopic, default: 0] += UInt64(data.count)
            imuIndex += 1
            nextImuTime = UInt64(imuIndex) * nanosecondsPerSecond / UInt64(imuRate)
        }
    }

    await writer.end()
    let elapsed = start.duration(to: ContinuousClock.now)
    return WorkloadResult(
        counts: counts,
        fileBytes: try fileSize(output),
        wallSeconds: elapsed.seconds,
        peakRSSBytes: peakRSSBytes()
    )
}

private extension Duration {
    var seconds: Double {
        let components = self.components
        return Double(components.seconds) + Double(components.attoseconds) / 1e18
    }
}

@main
private enum McapSpike {
    static func main() async {
        do {
            switch try parseArguments(Array(CommandLine.arguments.dropFirst())) {
            case .count(let url):
                let counts = try countMessages(at: url)
                print("MODE count")
                print("INPUT \(url.path)")
                print("TOTAL_BYTES \(try fileSize(url))")
                printCounts(counts, prefix: "COUNTED")

            case .write(let duration, let output, let crash):
                let result = try await writeWorkload(durationSeconds: duration, output: output, crash: crash)
                let readback = try countMessages(at: output)
                for topic in [videoTopic, imuTopic] {
                    let expected = result.counts.messagesByTopic[topic, default: 0]
                    let actual = readback.messagesByTopic[topic, default: 0]
                    guard expected == actual else {
                        throw SpikeError.countMismatch(topic: topic, expected: expected, actual: actual)
                    }
                }
                print("MODE normal")
                print("DURATION_SECONDS \(duration)")
                print("OUTPUT \(output.path)")
                print("TOTAL_BYTES \(result.fileBytes)")
                print("WALL_SECONDS \(String(format: "%.6f", result.wallSeconds))")
                let megabytesPerSecond = Double(result.fileBytes) / 1_000_000 / result.wallSeconds
                print("WRITE_MBPS \(String(format: "%.3f", megabytesPerSecond))")
                print("PEAK_RSS_BYTES \(result.peakRSSBytes)")
                printCounts(result.counts, prefix: "WRITTEN")
                printCounts(readback, prefix: "READBACK")
                print("VERIFY PASS")
            }
        } catch {
            fputs("ERROR \(error)\n", stderr)
            exit(1)
        }
    }
}
