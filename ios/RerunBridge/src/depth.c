#include <aom/aom_encoder.h>
#include <aom/aomcx.h>
#include <stdlib.h>

typedef struct {
    aom_codec_ctx_t codec;
    aom_image_t image;
    int64_t frame;
} Depth;

void depth_free(Depth *d) {
    if (!d) return;
    aom_img_free(&d->image);
    aom_codec_destroy(&d->codec);
    free(d);
}

Depth *depth_new(unsigned width, unsigned height) {
    aom_codec_iface_t *av1 = aom_codec_av1_cx();
    aom_codec_enc_cfg_t cfg;
    if (aom_codec_enc_config_default(av1, &cfg, AOM_USAGE_REALTIME)) return NULL;
    cfg.g_w = width;
    cfg.g_h = height;
    cfg.g_threads = 1;
    cfg.g_lag_in_frames = 0;
    cfg.g_timebase = (aom_rational_t){1, 30};
    cfg.g_bit_depth = AOM_BITS_10;
    cfg.g_input_bit_depth = 10;
    cfg.monochrome = 1;
    cfg.rc_end_usage = AOM_Q;
    cfg.kf_max_dist = 10;
    Depth *d = calloc(1, sizeof(Depth));
    if (!d || aom_codec_enc_init(&d->codec, av1, &cfg, AOM_CODEC_USE_HIGHBITDEPTH)) {
        free(d);
        return NULL;
    }
    if (aom_codec_control(&d->codec, AOME_SET_CPUUSED, 8) ||
        aom_codec_control(&d->codec, AV1E_SET_COLOR_RANGE, AOM_CR_FULL_RANGE) ||
        aom_codec_control(&d->codec, AV1E_SET_LOSSLESS, 1) ||
        !aom_img_alloc(&d->image, AOM_IMG_FMT_I42016, width, height, 16)) {
        depth_free(d);
        return NULL;
    }
    d->image.monochrome = 1;
    d->image.range = AOM_CR_FULL_RANGE;
    return d;
}

const uint8_t *depth_encode(Depth *d, const uint8_t *src, unsigned stride, size_t *size) {
    for (unsigned y = 0; y < d->image.d_h; y++, src += stride) {
        uint16_t *row = (uint16_t *)(d->image.planes[0] + y * d->image.stride[0]);
        for (unsigned x = 0; x < d->image.d_w; x++) {
            unsigned mm = src[2*x] | (src[2*x+1] << 8);
            // Reserve zero for invalid depth. Eight millimetres per code covers the LiDAR range.
            row[x] = mm > 8184 ? 1023 : mm > 0 && mm < 8 ? 1 : (mm + 4) / 8;
        }
    }
    if (aom_codec_encode(&d->codec, &d->image, d->frame++, 1, 0)) return NULL;
    aom_codec_iter_t iter = NULL;
    const aom_codec_cx_pkt_t *pkt;
    while ((pkt = aom_codec_get_cx_data(&d->codec, &iter))) {
        if (pkt->kind == AOM_CODEC_CX_FRAME_PKT) {
            *size = pkt->data.frame.sz;
            return pkt->data.frame.buf;
        }
    }
    return NULL;
}
