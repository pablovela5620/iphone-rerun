// swift-tools-version:6.0
// Disposable V4 spike: official Swift MCAP writer + SwiftProtobuf adapter.
import PackageDescription

let package = Package(
    name: "McapSpike",
    platforms: [.macOS(.v15)],
    dependencies: [
        .package(url: "https://github.com/foxglove/mcap.git", revision: "bb46eee0c0566c9f4800f6b5e33bed8cc0fdda0f"),  // main (post releases/swift/v1.0.0: fixes the swift-collections pin)
        .package(url: "https://github.com/apple/swift-protobuf.git", from: "1.28.0"),
        .package(path: "../ios/StreamCore"),
    ],
    targets: [
        .executableTarget(
            name: "McapSpike",
            dependencies: [
                .product(name: "MCAP", package: "mcap"),
                .product(name: "SwiftProtobuf", package: "swift-protobuf"),
                .product(name: "SensorProto", package: "StreamCore"),
            ]
        )
    ]
)
