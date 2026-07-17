import SensorProto

public extension IphoneRerun_V1_AppliedConfiguration {
    func streamEnabled(_ streamID: String) -> Bool {
        streams.first { $0.streamID == streamID }?.enabled == true
    }
}
