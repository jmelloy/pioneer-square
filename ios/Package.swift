// swift-tools-version: 6.2
import PackageDescription

// Validation only: the Xcode app and its raw-swiftc checks remain dependency-free.
let package = Package(
    name: "OpenAPIPilot",
    platforms: [.macOS(.v15)],
    dependencies: [
        .package(url: "https://github.com/apple/swift-openapi-generator", exact: "1.14.4"),
        .package(url: "https://github.com/apple/swift-openapi-runtime", exact: "1.13.4"),
    ],
    targets: [
        .target(
            name: "PilotTypes",
            dependencies: [.product(name: "OpenAPIRuntime", package: "swift-openapi-runtime")],
            path: "OpenAPIPilot/Generated"
        ),
        .target(
            name: "HandwrittenApp",
            path: "PioneerSquare/PioneerSquare",
            exclude: ["Assets.xcassets", "PioneerSquareApp.swift"]
        ),
        .testTarget(
            name: "OpenAPIPilotTests",
            dependencies: ["PilotTypes", "HandwrittenApp"],
            path: "OpenAPIPilot/Tests",
            resources: [.copy("Fixtures")]
        ),
    ]
)
