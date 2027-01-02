// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "PioneerAPI",
    platforms: [.iOS(.v18), .macOS(.v15)],
    products: [
        .library(name: "GeneratedAPI", type: .dynamic, targets: ["GeneratedAPI"]),
    ],
    dependencies: [
        .package(url: "https://github.com/apple/swift-openapi-generator", exact: "1.14.4"),
        .package(url: "https://github.com/apple/swift-openapi-runtime", exact: "1.13.4"),
    ],
    targets: [
        .target(
            name: "GeneratedAPI",
            dependencies: [.product(name: "OpenAPIRuntime", package: "swift-openapi-runtime")],
            path: "PioneerAPI",
            exclude: [
                "Tests", "openapi-generator-config.yaml", "prepare_openapi.py", "test_prepare_openapi.py",
                "extend_enums.py", "test_extend_enums.py",
            ],
            sources: ["Generated", "Support"]
        ),
        .target(
            name: "HandwrittenApp",
            dependencies: ["GeneratedAPI"],
            path: "PioneerSquare/PioneerSquare",
            exclude: ["Assets.xcassets", "PioneerSquareApp.swift"]
        ),
        .testTarget(
            name: "PioneerAPITests",
            dependencies: ["GeneratedAPI", "HandwrittenApp"],
            path: "PioneerAPI/Tests",
            resources: [.copy("Fixtures")]
        ),
    ]
)
