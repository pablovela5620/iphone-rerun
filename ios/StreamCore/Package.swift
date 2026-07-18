// swift-tools-version:6.0
import PackageDescription

let package = Package(
    name: "StreamCore",
    platforms: [.iOS(.v18), .macOS(.v15)],
    products: [
        .library(name: "StreamCore", targets: ["StreamCore"]),
        .library(name: "SensorProto", targets: ["SensorProto"]),
        .library(name: "LocalRecorder", targets: ["LocalRecorder"]),
    ],
    dependencies: [
        .package(url: "https://github.com/grpc/grpc-swift-2.git", from: "2.0.0"),
        .package(url: "https://github.com/grpc/grpc-swift-nio-transport.git", from: "2.0.0"),
        .package(url: "https://github.com/grpc/grpc-swift-protobuf.git", from: "2.0.0"),
        .package(url: "https://github.com/apple/swift-protobuf.git", from: "1.28.0"),
        .package(url: "https://github.com/foxglove/mcap.git", revision: "bb46eee0c0566c9f4800f6b5e33bed8cc0fdda0f"),
    ],
    targets: [
        // Generated Protobuf messages and gRPC stubs (pixi run codegen).
        .target(
            name: "SensorProto",
            dependencies: [
                .product(name: "GRPCCore", package: "grpc-swift-2"),
                .product(name: "GRPCProtobuf", package: "grpc-swift-protobuf"),
                .product(name: "SwiftProtobuf", package: "swift-protobuf"),
            ],
            resources: [
                // FileDescriptorSet embedded as the MCAP schema record (V4).
                .copy("Resources/descriptor_set.binpb")
            ]
        ),
        // Transport-independent node logic: Annex-B conversion, backoff,
        // bounded sample queue, and the gRPC node runtime. Kept in the
        // package so it is testable with `swift test` on macOS.
        .target(
            name: "LocalRecorder",
            dependencies: [
                "SensorProto",
                .product(name: "MCAP", package: "mcap"),
                .product(name: "SwiftProtobuf", package: "swift-protobuf"),
            ]
        ),
        .target(
            name: "StreamCore",
            dependencies: [
                "SensorProto",
                "LocalRecorder",
                .product(name: "GRPCCore", package: "grpc-swift-2"),
                .product(name: "GRPCNIOTransportHTTP2", package: "grpc-swift-nio-transport"),
            ]
        ),
        .testTarget(
            name: "LocalRecorderTests",
            dependencies: ["LocalRecorder", "SensorProto"]
        ),
        .testTarget(
            name: "StreamCoreTests",
            dependencies: [
                "StreamCore",
                "SensorProto",
                .product(name: "GRPCInProcessTransport", package: "grpc-swift-2"),
            ]
        ),
    ]
)
