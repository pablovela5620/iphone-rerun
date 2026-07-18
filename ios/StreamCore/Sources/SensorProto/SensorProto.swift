// SensorProto holds the generated Protobuf messages and gRPC stubs for the
// authoritative proto tree in `proto/`. Regenerate with `pixi run codegen`;
// everything under Generated/ is machine-written.

import Foundation

public enum SensorProtoResources {
    public static func descriptorSet() throws -> Data {
        guard let url = Bundle.module.url(forResource: "descriptor_set", withExtension: "binpb") else {
            throw CocoaError(.fileNoSuchFile)
        }
        return try Data(contentsOf: url)
    }
}
