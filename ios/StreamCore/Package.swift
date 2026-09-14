// swift-tools-version:6.0
import PackageDescription
let package = Package(
    name: "StreamCore",
    platforms: [.iOS(.v18), .macOS(.v15)],
    products: [.library(name: "StreamCore", targets: ["StreamCore"])],
    targets: [
        .binaryTarget(name: "CRerunBridge", path: "Artifacts/RerunBridge.xcframework"),
        .target(name: "StreamCore", dependencies: ["CRerunBridge"], linkerSettings: [
            .linkedFramework("Security"), .linkedFramework("SystemConfiguration")
        ]),
        .testTarget(name: "CaptureTests", dependencies: ["StreamCore"], path: "Tests/CaptureTests")
    ]
)
