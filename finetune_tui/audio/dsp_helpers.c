/*
 * Real-time audio pipeline in C — no Python GIL needed.
 *
 * Ring buffer + IO proc (BlackHole capture) + render callback (speaker output).
 * Python calls init/cleanup and reads metering; all real-time work is in C.
 *
 * Build: cc -O2 -shared -o dsp_helpers.dylib dsp_helpers.c \
 *        -framework CoreAudio -framework AudioToolbox
 */

#include <string.h>
#include <math.h>
#include <stdatomic.h>
#include <CoreAudio/CoreAudio.h>
#include <AudioToolbox/AudioToolbox.h>

/* ---- Ring buffer (single producer, single consumer) ---- */

#define RING_CAPACITY 131072  /* float samples (~1.4s stereo at 48kHz) */

static float ring_buf[RING_CAPACITY];
static _Atomic long ring_write_pos = 0;
static _Atomic long ring_read_pos  = 0;

static void ring_write(const float *src, int n_samples) {
    long wp = atomic_load_explicit(&ring_write_pos, memory_order_relaxed);
    long rp = atomic_load_explicit(&ring_read_pos, memory_order_relaxed);
    /* Drop oldest on overflow */
    if (wp + n_samples - rp > RING_CAPACITY)
        atomic_store_explicit(&ring_read_pos, wp + n_samples - RING_CAPACITY,
                              memory_order_relaxed);
    int wp_mod = (int)(wp % RING_CAPACITY);
    int first = n_samples;
    if (wp_mod + n_samples > RING_CAPACITY)
        first = RING_CAPACITY - wp_mod;
    memcpy(ring_buf + wp_mod, src, first * sizeof(float));
    if (first < n_samples)
        memcpy(ring_buf, src + first, (n_samples - first) * sizeof(float));
    atomic_store_explicit(&ring_write_pos, wp + n_samples, memory_order_release);
}

static int ring_read(float *dst, int n_samples) {
    long wp = atomic_load_explicit(&ring_write_pos, memory_order_acquire);
    long rp = atomic_load_explicit(&ring_read_pos, memory_order_relaxed);
    long avail = wp - rp;
    if (avail <= 0) return 0;
    int to_read = n_samples < (int)avail ? n_samples : (int)avail;
    int rp_mod = (int)(rp % RING_CAPACITY);
    int first = to_read;
    if (rp_mod + to_read > RING_CAPACITY)
        first = RING_CAPACITY - rp_mod;
    memcpy(dst, ring_buf + rp_mod, first * sizeof(float));
    if (first < to_read)
        memcpy(dst + first, ring_buf, (to_read - first) * sizeof(float));
    atomic_store_explicit(&ring_read_pos, rp + to_read, memory_order_relaxed);
    return to_read;
}

/* ---- Shared state (set by Python, read by C callbacks) ---- */

static _Atomic float g_volume = 1.0f;
static _Atomic int   g_muted  = 0;
static _Atomic float g_meter_l = 0.0f;
static _Atomic float g_meter_r = 0.0f;

/* Diagnostics */
static _Atomic long g_write_total = 0;  /* total samples written */
static _Atomic long g_read_total  = 0;  /* total samples read */
static _Atomic int  g_underruns   = 0;  /* render callbacks with no data */

void set_volume(float vol)  { atomic_store(&g_volume, vol); }
void set_muted(int muted)   { atomic_store(&g_muted, muted); }
float get_meter_l(void)     { return atomic_load(&g_meter_l); }
float get_meter_r(void)     { return atomic_load(&g_meter_r); }
long  get_write_total(void) { return atomic_load(&g_write_total); }
long  get_read_total(void)  { return atomic_load(&g_read_total); }
int   get_underruns(void)   { return atomic_load(&g_underruns); }

/* ---- BlackHole IO proc (capture) ---- */

static OSStatus blackhole_io_proc(
        AudioObjectID device,
        const AudioTimeStamp *now,
        const AudioBufferList *input_data,
        const AudioTimeStamp *input_time,
        AudioBufferList *output_data,
        const AudioTimeStamp *output_time,
        void *client_data) {
    if (!input_data || input_data->mNumberBuffers == 0)
        return 0;
    const AudioBuffer *buf = &input_data->mBuffers[0];
    if (!buf->mData || buf->mDataByteSize == 0)
        return 0;
    int n_samples = buf->mDataByteSize / sizeof(float);
    ring_write((const float *)buf->mData, n_samples);
    atomic_fetch_add_explicit(&g_write_total, n_samples, memory_order_relaxed);
    return 0;
}

/* ---- Speaker render callback (playback) ---- */

/* Temp buffer for interleaved read (avoid malloc in real-time) */
static float render_temp[8192];

static OSStatus speaker_render(
        void *ref_con,
        AudioUnitRenderActionFlags *flags,
        const AudioTimeStamp *timestamp,
        UInt32 bus,
        UInt32 n_frames,
        AudioBufferList *io_data) {
    if (!io_data || io_data->mNumberBuffers == 0)
        return 0;

    float vol = atomic_load_explicit(&g_muted, memory_order_relaxed)
                ? 0.0f
                : atomic_load_explicit(&g_volume, memory_order_relaxed);

    int n_ring_samples = n_frames * 2;  /* stereo interleaved */
    if (n_ring_samples > 8192) n_ring_samples = 8192;

    int read = ring_read(render_temp, n_ring_samples);
    int read_frames = read / 2;
    atomic_fetch_add_explicit(&g_read_total, read, memory_order_relaxed);
    if (read == 0)
        atomic_fetch_add_explicit(&g_underruns, 1, memory_order_relaxed);

    UInt32 n_bufs = io_data->mNumberBuffers;
    AudioBuffer *buf0 = &io_data->mBuffers[0];
    UInt32 out_ch = buf0->mNumberChannels;
    if (!buf0->mData) return 0;

    if (n_bufs >= 2 && out_ch == 1) {
        /* Non-interleaved: buf0 = L, buf1 = R */
        AudioBuffer *buf1 = &io_data->mBuffers[1];
        float *out_l = (float *)buf0->mData;
        float *out_r = buf1->mData ? (float *)buf1->mData : out_l;
        memset(out_l, 0, n_frames * sizeof(float));
        memset(out_r, 0, n_frames * sizeof(float));
        if (vol == 1.0f) {
            for (int i = 0; i < read_frames; i++) {
                out_l[i] = render_temp[i * 2];
                out_r[i] = render_temp[i * 2 + 1];
            }
        } else if (vol > 0.0f) {
            for (int i = 0; i < read_frames; i++) {
                out_l[i] = render_temp[i * 2]     * vol;
                out_r[i] = render_temp[i * 2 + 1] * vol;
            }
        }
    } else if (out_ch >= 2) {
        /* Interleaved */
        memset(buf0->mData, 0, buf0->mDataByteSize);
        if (vol == 1.0f) {
            memcpy(buf0->mData, render_temp, read * sizeof(float));
        } else if (vol > 0.0f) {
            float *out = (float *)buf0->mData;
            for (int i = 0; i < read; i++)
                out[i] = render_temp[i] * vol;
        }
    } else {
        /* Mono */
        float *out = (float *)buf0->mData;
        memset(out, 0, n_frames * sizeof(float));
        for (int i = 0; i < read_frames; i++)
            out[i] = (render_temp[i*2] + render_temp[i*2+1]) * 0.5f * vol;
    }

    /* Metering (subsampled, from pre-volume temp data) */
    if (read_frames > 4) {
        float sum_l = 0, sum_r = 0;
        int step = read_frames > 64 ? read_frames / 16 : 1;
        int count = 0;
        for (int i = 0; i < read_frames; i += step) {
            float l = render_temp[i * 2];
            float r = render_temp[i * 2 + 1];
            sum_l += l * l;
            sum_r += r * r;
            count++;
        }
        if (count > 0) {
            atomic_store_explicit(&g_meter_l, sqrtf(sum_l / count),
                                  memory_order_relaxed);
            atomic_store_explicit(&g_meter_r, sqrtf(sum_r / count),
                                  memory_order_relaxed);
        }
    }
    return 0;
}

/* ---- Python-callable: get function pointers for registration ---- */

typedef OSStatus (*IOProcPtr)(AudioObjectID, const AudioTimeStamp *,
    const AudioBufferList *, const AudioTimeStamp *,
    AudioBufferList *, const AudioTimeStamp *, void *);

typedef OSStatus (*RenderPtr)(void *, AudioUnitRenderActionFlags *,
    const AudioTimeStamp *, UInt32, UInt32, AudioBufferList *);

IOProcPtr  get_blackhole_io_proc(void) { return blackhole_io_proc; }
RenderPtr  get_speaker_render(void)    { return speaker_render; }

/* ---- Legacy helpers (kept for compatibility) ---- */

void deinterleave_scale(const float *src, float *left, float *right,
                        int frames, float vol) {
    if (vol == 1.0f) {
        for (int i = 0; i < frames; i++) {
            left[i]  = src[i * 2];
            right[i] = src[i * 2 + 1];
        }
    } else if (vol == 0.0f) {
        memset(left,  0, frames * sizeof(float));
        memset(right, 0, frames * sizeof(float));
    } else {
        for (int i = 0; i < frames; i++) {
            left[i]  = src[i * 2]     * vol;
            right[i] = src[i * 2 + 1] * vol;
        }
    }
}

void scale_buffer(float *buf, int n_samples, float vol) {
    if (vol == 1.0f) return;
    if (vol == 0.0f) { memset(buf, 0, n_samples * sizeof(float)); return; }
    for (int i = 0; i < n_samples; i++) buf[i] *= vol;
}

void metering_interleaved(const float *src, int frames,
                          float *rms_left, float *rms_right) {
    float sum_l = 0, sum_r = 0;
    int step = frames > 64 ? frames / 16 : 1;
    int count = 0;
    for (int i = 0; i < frames; i += step) {
        float l = src[i * 2], r = src[i * 2 + 1];
        sum_l += l * l; sum_r += r * r; count++;
    }
    if (count > 0) {
        *rms_left = sum_l / count; *rms_right = sum_r / count;
    } else {
        *rms_left = *rms_right = 0;
    }
}
