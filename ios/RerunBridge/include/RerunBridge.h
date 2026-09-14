#ifndef IPHONE_RERUN_BRIDGE_H
#define IPHONE_RERUN_BRIDGE_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
/* All calls are serialized by the Swift owner. Buffers are copied before return.
 * Returns zero on success. Errors are copied into the supplied UTF-8 buffer.
 * Times are nanoseconds: synchronized session time and original device time. */
typedef struct IRRecording IRRecording;
IRRecording *ir_open(const char *file_path, const char *application_id,
    const char *recording_id, const char *preview_url, char *error, size_t error_capacity);
int32_t ir_log_video(IRRecording *, const char *entity, int64_t time_ns, int64_t source_ns,
    const uint8_t *bytes, size_t length, uint8_t keyframe, char *error, size_t error_capacity);
int32_t ir_log_depth_png(IRRecording *, const char *entity, int64_t time_ns, int64_t source_ns,
    const uint8_t *bytes, size_t length, char *error, size_t error_capacity);
int32_t ir_log_confidence(IRRecording *, const char *entity, int64_t time_ns, int64_t source_ns,
    const uint8_t *bytes, size_t length, uint32_t width, uint32_t height, char *error, size_t error_capacity);
int32_t ir_log_transform(IRRecording *, const char *entity, int64_t time_ns, int64_t source_ns,
    const float translation_xyz[3], const float quaternion_xyzw[4], char *error, size_t error_capacity);
int32_t ir_log_pinhole(IRRecording *, const char *entity, int64_t time_ns, int64_t source_ns,
    float fx, float fy, float cx, float cy, uint32_t width, uint32_t height, char *error, size_t error_capacity);
int32_t ir_log_scalar(IRRecording *, const char *entity, int64_t time_ns, int64_t source_ns,
    double value, char *error, size_t error_capacity);
int32_t ir_log_text(IRRecording *, const char *entity, int64_t time_ns, int64_t source_ns,
    const char *text, const char *level, char *error, size_t error_capacity);
int32_t ir_log_world(IRRecording *, const char *entity, char *error, size_t error_capacity);
/* preview_error: 0 healthy, 1 local preview flush timeout (archive remains active). */
typedef struct { uint64_t preview_bytes; uint64_t preview_dropped; uint64_t preview_queued_bytes; uint64_t preview_connected; uint64_t preview_dropped_video_frames; uint64_t preview_error; } IRStats;
void ir_stats(const IRRecording *, IRStats *output);
int32_t ir_flush(IRRecording *, char *error, size_t error_capacity);
/* Close consumes the handle even on failure. */
int32_t ir_close(IRRecording *, char *error, size_t error_capacity);
#ifdef __cplusplus
}
#endif
#endif
