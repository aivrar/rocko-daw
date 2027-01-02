/* Rocko DAW studio DSP kernel. Self-contained C99, no allocation, no globals.
 *
 * Every stereo processor has the same shape:
 *
 *     void rocko_<name>_process(double *l, double *r, int64_t n, const double *p, double *s);
 *
 * l and r are processed in place. p is a read-only plan of coefficients and s is the complete
 * processor state. Both are flat arrays of doubles laid out by src/kernel/__init__.py, which
 * holds the reference Python version of each function. Because the state has no pointers, a
 * render can be checkpointed on one backend and resumed on the other.
 *
 * All processors are strictly sequential: splitting a signal into blocks never changes a sample.
 * Positions called "frame" are timeline positions and may be negative during a pre-roll.
 *
 * Build: gcc -std=c99 -O3 -ffp-contract=off -shared -fPIC rocko_dsp.c -o librocko_dsp.so -lm
 * Contraction stays off so that results do not depend on whether the CPU has fused multiply-add.
 */
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

#if defined(_WIN32)
#define API __declspec(dllexport)
#else
#define API __attribute__((visibility("default")))
#endif

#define PI 3.14159265358979323846
#define TAU 6.28318530717958647692

API int32_t rocko_abi_version(void) { return 1; }

static inline double dmax(double a, double b) { return a > b ? a : b; }
static inline double frac(double x) { return x - floor(x); }
static inline double to_db(double x) { return x > 1e-9 ? 20.0 * log10(x) : -180.0; }
static inline double from_db(double x) { return pow(10.0, x / 20.0); }

/* Keeps decaying feedback loops out of the slow denormal range. */
static inline double flush(double x) { return fabs(x) < 1e-30 ? 0.0 : x; }

static inline int64_t wrap(int64_t i, int64_t n)
{
    i %= n;
    return i < 0 ? i + n : i;
}

/* ------------------------------------------------------------------ biquads */

enum { LOWPASS, HIGHPASS, BANDPASS, PEAK, LOWSHELF, HIGHSHELF, NOTCH, ALLPASS };

/* Audio EQ Cookbook from cos(w0) and sin(w0), normalized to a0 = 1. */
static void design(int kind, double c, double s, double q, double gain_db, double *out)
{
    double alpha = s / (2.0 * q);
    double a = pow(10.0, gain_db / 40.0);
    double b0, b1, b2, a0 = 1.0 + alpha, a1 = -2.0 * c, a2 = 1.0 - alpha;
    switch (kind) {
    case LOWPASS:
        b0 = b2 = (1.0 - c) / 2.0;
        b1 = 1.0 - c;
        break;
    case HIGHPASS:
        b0 = b2 = (1.0 + c) / 2.0;
        b1 = -(1.0 + c);
        break;
    case BANDPASS:
        b0 = alpha;
        b1 = 0.0;
        b2 = -alpha;
        break;
    case PEAK:
        b0 = 1.0 + alpha * a;
        b1 = -2.0 * c;
        b2 = 1.0 - alpha * a;
        a0 = 1.0 + alpha / a;
        a2 = 1.0 - alpha / a;
        break;
    case LOWSHELF:
    case HIGHSHELF: {
        double sign = kind == LOWSHELF ? 1.0 : -1.0;
        double beta = 2.0 * sqrt(a) * alpha;
        double u = a + 1.0, v = a - 1.0;
        b0 = a * (u - sign * v * c + beta);
        b1 = 2.0 * a * (sign * v - u * c);
        b2 = a * (u - sign * v * c - beta);
        a0 = u + sign * v * c + beta;
        a1 = -2.0 * (sign * v + u * c);
        a2 = u + sign * v * c - beta;
        break;
    }
    case NOTCH:
        b0 = b2 = 1.0;
        b1 = -2.0 * c;
        break;
    default: /* ALLPASS */
        b0 = 1.0 - alpha;
        b1 = -2.0 * c;
        b2 = 1.0 + alpha;
        break;
    }
    out[0] = b0 / a0;
    out[1] = b1 / a0;
    out[2] = b2 / a0;
    out[3] = a1 / a0;
    out[4] = a2 / a0;
}

API void rocko_biquad_design(int32_t kind, double sr, double hz, double q, double gain_db, double *out)
{
    double w = TAU * (hz < 0.45 * sr ? hz : 0.45 * sr) / sr;
    design(kind, cos(w), sin(w), q, gain_db, out);
}

/* Transposed direct form II. */
static inline double biquad(const double *c, double *z, double x)
{
    double y = c[0] * x + z[0];
    z[0] = flush(c[1] * x - c[3] * y + z[1]);
    z[1] = flush(c[2] * x - c[4] * y);
    return y;
}

API void rocko_biquad_mono(double *x, int64_t n, const double *p, double *z)
{
    for (int64_t i = 0; i < n; i++)
        x[i] = biquad(p, z, x[i]);
}

/* p: b0 b1 b2 a1 a2. s: two state values per channel. */
API void rocko_biquad_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    rocko_biquad_mono(l, n, p, s);
    rocko_biquad_mono(r, n, p, s + 2);
}

/* ------------------------------------------------------------- parametric EQ */

/* p: count, attack, release, 0, then 24 values per band:
 *    kind, mode (0 stereo, 1 mid, 2 side), dynamic, gain, threshold, slope, cos, sin, q,
 *    5 static coefficients, 5 detector coefficients.
 * s: frame, then 16 values per band: 4 filter, 4 detector, envelope, 5 live coefficients, reduction. */
API void rocko_eq_pro_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    int count = (int)p[0];
    int64_t frame = (int64_t)s[0];
    for (int b = 0; b < count; b++) {
        const double *q = p + 4 + 24 * b;
        double *z = s + 1 + 16 * b;
        int kind = (int)q[0], mode = (int)q[1], dynamic = q[2] != 0.0;
        for (int64_t i = 0; i < n; i++) {
            double x = l[i], y = r[i], mid = 0.0, side = 0.0;
            if (mode) {
                mid = 0.5 * (x + y);
                side = 0.5 * (x - y);
                x = mode == 1 ? mid : side;
            }
            if (dynamic) {
                if (wrap(frame + i, 16) == 0) {
                    double over = to_db(z[8]) - q[4];
                    z[14] = over > 0.0 ? over * q[5] : 0.0;
                    design(kind, q[6], q[7], q[8], q[3] - z[14], z + 9);
                }
                double level = fabs(biquad(q + 14, z + 4, x));
                if (!mode)
                    level = dmax(level, fabs(biquad(q + 14, z + 6, y)));
                z[8] = level + (level > z[8] ? p[1] : p[2]) * (z[8] - level);
            }
            x = biquad(z + 9, z, x);
            if (!mode) {
                l[i] = x;
                r[i] = biquad(z + 9, z + 2, y);
            } else if (mode == 1) {
                l[i] = x + side;
                r[i] = x - side;
            } else {
                l[i] = mid + x;
                r[i] = mid - x;
            }
        }
    }
    s[0] = (double)(frame + n);
}

/* ---------------------------------------------------------------- dynamics */

/* Gain reduction in dB for a level `over` dB above the threshold, with a quadratic knee. */
static inline double knee_reduction(double over, double knee, double slope)
{
    if (2.0 * over <= -knee)
        return 0.0;
    if (2.0 * over < knee)
        return slope * (over + 0.5 * knee) * (over + 0.5 * knee) / (2.0 * knee);
    return slope * over;
}

/* p: mode (0 VCA, 1 opto, 2 FET), threshold, slope, knee, attack, release, slow release, memory
 *    pole, RMS pole, RMS mix, makeup, mix, lookahead frames, detector high-pass on, 5 coefficients.
 * s: 4 detector filter, mean square, reduction, held, hold, memory, position, then two delay lines.
 * kl and kr are the external detector signal, or NULL to listen to the input. */
API void rocko_comp_pro_process(double *l, double *r, int64_t n, const double *p, double *s,
                                const double *kl, const double *kr)
{
    int mode = (int)p[0];
    int64_t look = (int64_t)p[12], pos = (int64_t)s[9];
    double *line_l = s + 10, *line_r = s + 10 + look;
    double square = s[4], red = s[5], held = s[6], hold = s[7], memory = s[8];
    for (int64_t i = 0; i < n; i++) {
        double x = kl ? kl[i] : l[i], y = kr ? kr[i] : r[i];
        if (p[13] != 0.0) {
            x = biquad(p + 14, s, x);
            y = biquad(p + 14, s + 2, y);
        }
        double peak = dmax(fabs(x), fabs(y));
        double energy = 0.5 * (x * x + y * y);
        square = energy + p[8] * (square - energy);
        /* The RMS reading is scaled so that a sine reads the same as its peak. */
        double level = peak + p[9] * (sqrt(2.0 * square) - peak);
        double target = knee_reduction(to_db(level) - p[1], p[3], p[2]);
        if (target >= held) {
            held = target;
            hold = (double)look;
        } else if (hold > 0.0) {
            hold -= 1.0;
        } else {
            held = target;
        }
        double pole = p[4];
        if (held <= red)
            pole = mode == 1 ? p[5] + (p[6] - p[5]) * memory / (memory + 6.0) : p[5];
        red = flush(held + pole * (red - held));
        memory = flush(red + p[7] * (memory - red));

        x = l[i];
        y = r[i];
        if (look) {
            double a = line_l[pos], b = line_r[pos];
            line_l[pos] = x;
            line_r[pos] = y;
            x = a;
            y = b;
            if (++pos == look)
                pos = 0;
        }
        double gain = from_db(-red);
        double u = x * gain, v = y * gain;
        if (mode == 2) {
            double color = 0.35 * red / (red + 6.0);
            u += color * (tanh(1.5 * u) / 1.5 - u);
            v += color * (tanh(1.5 * v) / 1.5 - v);
        }
        l[i] = x + p[11] * (u * p[10] - x);
        r[i] = y + p[11] * (v * p[10] - y);
    }
    s[4] = square;
    s[5] = red;
    s[6] = held;
    s[7] = hold;
    s[8] = memory;
    s[9] = (double)pos;
}

static inline double twice(const double *c, double *z, double x)
{
    return biquad(c, z + 2, biquad(c, z, x));
}

/* Four Linkwitz-Riley bands. All-pass filters line up the phase, so unity bands sum flat.
 * p: attack, release, knee, mix, coefficients of lowpass and highpass at mid, low and high, the
 *    all-pass at high and low, then threshold, slope, gain and 0 per band.
 * s: 28 filter values per channel, 4 reductions. */
API void rocko_multiband_comp_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    const double *c = p + 4, *band = p + 44;
    double *io[2] = {l, r};
    for (int64_t i = 0; i < n; i++) {
        double split[2][4];
        for (int ch = 0; ch < 2; ch++) {
            double *z = s + 28 * ch, x = io[ch][i];
            double low = biquad(c + 30, z + 8, twice(c, z, x));
            double high = biquad(c + 35, z + 10, twice(c + 5, z + 4, x));
            split[ch][0] = twice(c + 10, z + 12, low);
            split[ch][1] = twice(c + 15, z + 16, low);
            split[ch][2] = twice(c + 20, z + 20, high);
            split[ch][3] = twice(c + 25, z + 24, high);
        }
        double x = 0.0, y = 0.0;
        for (int b = 0; b < 4; b++) {
            const double *q = band + 4 * b;
            double level = to_db(dmax(fabs(split[0][b]), fabs(split[1][b])));
            double target = knee_reduction(level - q[0], p[2], q[1]);
            double red = s[56 + b];
            red = flush(target + (target > red ? p[0] : p[1]) * (red - target));
            s[56 + b] = red;
            double gain = 1.0 + p[3] * (from_db(-red) * q[2] - 1.0);
            x += split[0][b] * gain;
            y += split[1][b] * gain;
        }
        l[i] = x;
        r[i] = y;
    }
}

/* Differential envelopes: how far a fast follower runs ahead of a slow one is the attack, and
 * how far it falls below a slowly released one is the sustain.
 * p: fast attack, release, slow attack, slow release, gain pole, attack dB, sustain dB, mix.
 * s: fast, slow attack, slow release, gain in dB. */
API void rocko_transient_shaper_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    double fast = s[0], slow = s[1], tail = s[2], gain = s[3];
    for (int64_t i = 0; i < n; i++) {
        double x = dmax(fabs(l[i]), fabs(r[i]));
        fast = flush(x + (x > fast ? p[0] : p[1]) * (fast - x));
        slow = flush(fast + (fast > slow ? p[2] : p[1]) * (slow - fast));
        tail = fast > tail ? fast : flush(fast + p[3] * (tail - fast));
        double attack = 20.0 * log10((fast + 1e-6) / (slow + 1e-6)) / 9.0;
        double sustain = 20.0 * log10((tail + 1e-6) / (fast + 1e-6)) / 9.0;
        attack = attack < 0.0 ? 0.0 : attack > 1.0 ? 1.0 : attack;
        sustain = sustain < 0.0 ? 0.0 : sustain > 1.0 ? 1.0 : sustain;
        double target = attack * p[5] + sustain * p[6];
        gain = target + p[4] * (gain - target);
        double k = 1.0 + p[7] * (from_db(gain) - 1.0);
        l[i] *= k;
        r[i] *= k;
    }
    s[0] = fast;
    s[1] = slow;
    s[2] = tail;
    s[3] = gain;
}

/* p: threshold, slope, range, attack, release, 5 lowpass, 5 highpass. s: 8 per channel, envelope, reduction. */
API void rocko_deesser_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    double level = s[16], red = s[17];
    for (int64_t i = 0; i < n; i++) {
        double low_l = twice(p + 5, s, l[i]), high_l = twice(p + 10, s + 4, l[i]);
        double low_r = twice(p + 5, s + 8, r[i]), high_r = twice(p + 10, s + 12, r[i]);
        double x = dmax(fabs(high_l), fabs(high_r));
        level = flush(x + (x > level ? p[3] : p[4]) * (level - x));
        red = (to_db(level) - p[0]) * p[1];
        red = red < 0.0 ? 0.0 : red > p[2] ? p[2] : red;
        double gain = from_db(-red);
        l[i] = low_l + high_l * gain;
        r[i] = low_r + high_r * gain;
    }
    s[16] = level;
    s[17] = red;
}

/* ------------------------------------------------------------------ stereo */

/* p: side gain, mono lock on, left gain, right gain, 5 highpass, 5 all-pass. s: 4 highpass, 2 all-pass.
 * The all-pass gives the mid channel the phase of the crossover that removes low side content. */
API void rocko_ms_imager_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    for (int64_t i = 0; i < n; i++) {
        double mid = 0.5 * (l[i] + r[i]), side = 0.5 * (l[i] - r[i]) * p[0];
        if (p[1] != 0.0) {
            side = twice(p + 4, s, side);
            mid = biquad(p + 9, s + 4, mid);
        }
        l[i] = (mid + side) * p[2];
        r[i] = (mid - side) * p[3];
    }
}

/* Four-point Hermite interpolation `delay` >= 3 frames behind `frame`. */
static inline double read_hermite(const double *line, int64_t size, int64_t frame, double delay)
{
    double at = (double)frame - delay;
    int64_t i = (int64_t)floor(at);
    double t = at - (double)i;
    double a = line[wrap(i - 1, size)], b = line[wrap(i, size)];
    double c = line[wrap(i + 1, size)], d = line[wrap(i + 2, size)];
    double c1 = 0.5 * (c - a), c2 = a - 2.5 * b + 2.0 * c - 0.5 * d, c3 = 0.5 * (d - a) + 1.5 * (b - c);
    return ((c3 * t + c2) * t + c1) * t + b;
}

static inline double read_linear(const double *line, int64_t size, int64_t frame, double delay)
{
    double at = (double)frame - delay;
    int64_t i = (int64_t)floor(at);
    double t = at - (double)i;
    return line[wrap(i, size)] * (1.0 - t) + line[wrap(i + 1, size)] * t;
}

/* p: mode (0 chorus, 1 flanger, 2 phaser, 3 auto-pan), cycles per frame, depth, feedback, stages, right
 *    phase in cycles, wet, center delay, delay swing, line size, lowest phaser frequency over the
 *    sample rate, log of the sweep ratio.
 * s: frame, 2 feedback values, 12 all-pass values per channel, two delay lines. */
API void rocko_mod_fx_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    int mode = (int)p[0], stages = (int)p[4];
    int64_t frame = (int64_t)s[0], size = (int64_t)p[9];
    double *io[2] = {l, r}, wet = p[6];
    for (int64_t i = 0; i < n; i++, frame++) {
        for (int ch = 0; ch < 2; ch++) {
            double x = io[ch][i], y;
            if (mode == 3) {
                /* A quarter cycle between the channels is a constant-power pan. */
                double turn = frac((double)frame * p[1]) + (ch ? p[5] - 0.25 : 0.0);
                double angle = (p[2] * sin(TAU * turn) + 1.0) * PI / 4.0;
                y = x * 1.4142135623730951 * (ch ? sin(angle) : cos(angle));
            } else {
                double lfo = sin(TAU * (frac((double)frame * p[1]) + (ch ? p[5] : 0.0)));
                if (mode == 2) {
                    double t = tan(PI * p[10] * exp(p[11] * p[2] * (0.5 + 0.5 * lfo)));
                    double a = (t - 1.0) / (t + 1.0), *z = s + 3 + 12 * ch;
                    y = x + p[3] * s[1 + ch];
                    for (int k = 0; k < stages; k++) {
                        double v = a * y + z[k];
                        z[k] = flush(y - a * v);
                        y = v;
                    }
                    s[1 + ch] = y;
                } else {
                    double *line = s + 27 + size * ch;
                    y = read_hermite(line, size, frame, p[7] + p[8] * lfo);
                    line[wrap(frame, size)] = flush(x + p[3] * y);
                }
            }
            io[ch][i] = x + wet * (y - x);
        }
    }
    s[0] = (double)frame;
}

/* ------------------------------------------------------------------- delay */

/* p: mode (0 stereo, 1 ping-pong, 2 tape), left and right delay, feedback, drive, wow and flutter
 *    swing, wow and flutter cycles per frame, duck depth, duck attack, duck release, duck reference,
 *    wet, 5 highpass, 5 lowpass, line size.
 * s: frame, 4 highpass, 4 lowpass, duck envelope, two lines. */
API void rocko_delay_pro_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    int mode = (int)p[0];
    int64_t frame = (int64_t)s[0], size = (int64_t)p[24];
    double feedback = p[3], drive = p[4], wet = p[13], env = s[9];
    double *line[2] = {s + 10, s + 10 + size};
    for (int64_t i = 0; i < n; i++, frame++) {
        double tap[2];
        for (int ch = 0; ch < 2; ch++) {
            double delay = p[1 + ch], y;
            if (p[5] != 0.0 || p[6] != 0.0) {
                double quarter = ch ? 0.25 : 0.0;
                delay += p[5] * (1.0 + sin(TAU * (frac((double)frame * p[7]) + quarter)))
                       + p[6] * (1.0 + sin(TAU * (frac((double)frame * p[8]) + quarter)));
                y = read_linear(line[ch], size, frame, delay);
            } else {
                y = line[ch][wrap(frame - (int64_t)delay, size)];
            }
            y = biquad(p + 19, s + 5 + 2 * ch, biquad(p + 14, s + 1 + 2 * ch, y));
            tap[ch] = drive > 0.0 ? tanh(drive * y) / drive : y;
        }
        double x = l[i], y = r[i], in_l = x + feedback * tap[0], in_r = y + feedback * tap[1];
        if (mode == 1) {
            in_l = 0.5 * (x + y) + feedback * tap[1];
            in_r = feedback * tap[0];
        }
        int64_t at = wrap(frame, size);
        line[0][at] = flush(in_l);
        line[1][at] = flush(in_r);
        double level = dmax(fabs(x), fabs(y)) / p[12];
        level = level > 1.0 ? 1.0 : level;
        env = flush(level + (level > env ? p[10] : p[11]) * (env - level));
        double gain = wet * (1.0 - p[9] * env);
        l[i] = (1.0 - wet) * x + gain * tap[0];
        r[i] = (1.0 - wet) * y + gain * tap[1];
    }
    s[0] = (double)frame;
    s[9] = env;
}

/* ------------------------------------------------------------------ reverb */

static void hadamard8(double *v)
{
    for (int h = 1; h < 8; h *= 2)
        for (int i = 0; i < 8; i += 2 * h)
            for (int j = i; j < i + h; j++) {
                double a = v[j], b = v[j + h];
                v[j] = a + b;
                v[j + h] = a - b;
            }
    for (int i = 0; i < 8; i++)
        v[i] *= 0.35355339059327373;
}

/* Modulated 8x8 feedback delay network behind a pre-delay, a low cut and four all-pass diffusers.
 * p: wet, pre-delay, input gain, output gain, damping pole, modulation swing, shimmer, pitch window,
 *    shortest pitch delay, diffusion, 5 low cut, then 8 each of lengths, feedback gains, LFO cycles per
 *    frame, LFO phases and line sizes, then 4 left and 4 right diffuser lengths, pitch line size.
 * s: frame, 4 low cut, 8 damping, 2 pre-delay lines, 8 diffusers, 8 lines, 2 pitch lines. */
API void rocko_fdn_reverb_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    const double *length = p + 15, *gains = p + 23, *speed = p + 31, *phase = p + 39, *sizes = p + 47;
    const double *diffuser = p + 55;
    int64_t frame = (int64_t)s[0], pre = (int64_t)p[1], window = (int64_t)p[7], nearest = (int64_t)p[8];
    int64_t pitch_size = (int64_t)p[63];
    double *damp = s + 5, *at = s + 13, *pre_line[2], *ap[2][4], *line[8], *pitch[2];
    double wet = p[0], g = p[9];
    for (int ch = 0; ch < 2; ch++, at += pre)
        pre_line[ch] = at;
    for (int k = 0; k < 8; k++) {
        ap[k / 4][k % 4] = at;
        at += (int64_t)diffuser[k];
    }
    for (int k = 0; k < 8; k++) {
        line[k] = at;
        at += (int64_t)sizes[k];
    }
    pitch[0] = at;
    pitch[1] = at + pitch_size;

    for (int64_t i = 0; i < n; i++, frame++) {
        double in[2] = {l[i], r[i]}, v[8];
        for (int ch = 0; ch < 2; ch++) {
            double x = in[ch];
            if (pre) {
                double *cell = pre_line[ch] + wrap(frame, pre), old = *cell;
                *cell = x;
                x = old;
            }
            x = biquad(p + 10, s + 1 + 2 * ch, x);
            for (int k = 0; k < 4; k++) {
                double *cell = ap[ch][k] + wrap(frame, (int64_t)diffuser[4 * ch + k]), old = *cell;
                double w = x - g * old;
                *cell = flush(w);
                x = old + g * w;
            }
            in[ch] = x * p[2];
        }
        for (int k = 0; k < 8; k++) {
            double y;
            if (p[5] > 0.0)
                y = read_linear(line[k], (int64_t)sizes[k], frame,
                                length[k] + p[5] * sin(TAU * (frac((double)frame * speed[k]) + phase[k])));
            else
                y = line[k][wrap(frame - (int64_t)length[k], (int64_t)sizes[k])];
            damp[k] = y + p[4] * (damp[k] - y);
            v[k] = damp[k] * gains[k];
        }
        double out_l = damp[0] - damp[2] + damp[4] - damp[6];
        double out_r = damp[1] - damp[3] + damp[5] - damp[7];
        hadamard8(v);
        if (p[6] > 0.0) {
            /* Two heads read at double speed and cross-fade, which raises part of the loop an octave. */
            for (int ch = 0; ch < 2; ch++) {
                double y = 0.0;
                for (int head = 0; head < 2; head++) {
                    int64_t step = wrap(frame + head * (window / 2), window);
                    double w = sin(PI * (double)step / (double)window);
                    y += w * w * pitch[ch][wrap(frame - nearest - window + step, pitch_size)];
                }
                pitch[ch][wrap(frame, pitch_size)] = flush(v[ch]);
                v[ch] += p[6] * (y - v[ch]);
            }
        }
        for (int k = 0; k < 8; k++)
            line[k][wrap(frame, (int64_t)sizes[k])] = flush(v[k] + (k & 4 ? -in[k & 1] : in[k & 1]));
        l[i] = (1.0 - wet) * l[i] + wet * p[3] * out_l;
        r[i] = (1.0 - wet) * r[i] + wet * p[3] * out_r;
    }
    s[0] = (double)frame;
}

/* ------------------------------------------------------ partitioned convolution */

/* In-place radix-2 transform of n interleaved complex values. tw holds n/2 pairs of cos, -sin. */
static void fft(double *z, int64_t n, const double *tw, int inverse)
{
    for (int64_t i = 1, j = 0; i < n; i++) {
        int64_t bit = n >> 1;
        for (; j & bit; bit >>= 1)
            j ^= bit;
        j ^= bit;
        if (i < j) {
            double a = z[2 * i], b = z[2 * i + 1];
            z[2 * i] = z[2 * j];
            z[2 * i + 1] = z[2 * j + 1];
            z[2 * j] = a;
            z[2 * j + 1] = b;
        }
    }
    for (int64_t size = 2; size <= n; size *= 2) {
        int64_t half = size / 2, step = n / size;
        for (int64_t i = 0; i < n; i += size)
            for (int64_t j = 0; j < half; j++) {
                double c = tw[2 * j * step], d = tw[2 * j * step + 1];
                double *a = z + 2 * (i + j), *b = a + 2 * half;
                if (inverse)
                    d = -d;
                double x = b[0] * c - b[1] * d, y = b[0] * d + b[1] * c;
                b[0] = a[0] - x;
                b[1] = a[1] - y;
                a[0] += x;
                a[1] += y;
            }
    }
}

#define CONV_BLOCK 512

/* Spectra of two real signals of 2 * CONV_BLOCK samples: bins 0..CONV_BLOCK of a, then of b. */
static void pair_spectra(const double *a, const double *b, const double *tw, double *out)
{
    enum { N = 2 * CONV_BLOCK };
    double z[2 * N], *second = out + 2 * (CONV_BLOCK + 1);
    for (int i = 0; i < N; i++) {
        z[2 * i] = a[i];
        z[2 * i + 1] = b[i];
    }
    fft(z, N, tw, 0);
    for (int k = 0; k <= CONV_BLOCK; k++) {
        int m = (N - k) % N;
        out[2 * k] = 0.5 * (z[2 * k] + z[2 * m]);
        out[2 * k + 1] = 0.5 * (z[2 * k + 1] - z[2 * m + 1]);
        second[2 * k] = 0.5 * (z[2 * k + 1] + z[2 * m + 1]);
        second[2 * k + 1] = 0.5 * (z[2 * m] - z[2 * k]);
    }
}

/* Transform both channels of an impulse response of parts * CONV_BLOCK frames. */
API void rocko_convolution_prepare(const double *l, const double *r, int64_t parts, const double *tw, double *out)
{
    double a[2 * CONV_BLOCK] = {0.0}, b[2 * CONV_BLOCK] = {0.0};
    for (int64_t i = 0; i < parts; i++) {
        memcpy(a, l + i * CONV_BLOCK, CONV_BLOCK * sizeof(double));
        memcpy(b, r + i * CONV_BLOCK, CONV_BLOCK * sizeof(double));
        pair_spectra(a, b, tw, out + i * 4 * (CONV_BLOCK + 1));
    }
}

/* Uniform overlap-save convolution, delayed by one block.
 * p: partitions, wet, twiddles, response spectra. s: fill, newest partition, input history of two
 *    blocks per channel, output of one block per channel, input spectra. */
API void rocko_convolution_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    enum { B = CONV_BLOCK, BINS = 4 * (CONV_BLOCK + 1) };
    int64_t parts = (int64_t)p[0], fill = (int64_t)s[0], newest = (int64_t)s[1];
    const double *tw = p + 2, *response = tw + 2 * B;
    double *in_l = s + 2, *in_r = in_l + 2 * B, *out_l = in_r + 2 * B, *out_r = out_l + B, *spectra = out_r + B;
    double wet = p[1];
    for (int64_t i = 0; i < n; i++) {
        double x = l[i], y = r[i];
        l[i] = (1.0 - wet) * in_l[fill] + wet * out_l[fill];
        r[i] = (1.0 - wet) * in_r[fill] + wet * out_r[fill];
        in_l[B + fill] = x;
        in_r[B + fill] = y;
        if (++fill < B)
            continue;
        fill = 0;
        newest = (newest + 1) % parts;
        pair_spectra(in_l, in_r, tw, spectra + newest * BINS);
        double sum[BINS] = {0.0}, z[4 * B];
        for (int64_t k = 0; k < parts; k++) {
            const double *h = response + k * BINS, *v = spectra + wrap(newest - k, parts) * BINS;
            for (int j = 0; j < BINS; j += 2) {
                sum[j] += h[j] * v[j] - h[j + 1] * v[j + 1];
                sum[j + 1] += h[j] * v[j + 1] + h[j + 1] * v[j];
            }
        }
        /* Pack both real outputs into one complex signal: a + ib. */
        const double *a = sum, *b = sum + 2 * (B + 1);
        for (int k = 0; k <= B; k++) {
            z[2 * (k % (2 * B))] = a[2 * k] - b[2 * k + 1];
            z[2 * (k % (2 * B)) + 1] = a[2 * k + 1] + b[2 * k];
            if (k > 0 && k < B) {
                int m = 2 * B - k;
                z[2 * m] = a[2 * k] + b[2 * k + 1];
                z[2 * m + 1] = b[2 * k] - a[2 * k + 1];
            }
        }
        fft(z, 2 * B, tw, 1);
        for (int k = 0; k < B; k++) {
            out_l[k] = z[2 * (B + k)] / (2 * B);
            out_r[k] = z[2 * (B + k) + 1] / (2 * B);
        }
        memmove(in_l, in_l + B, B * sizeof(double));
        memmove(in_r, in_r + B, B * sizeof(double));
    }
    s[0] = (double)fill;
    s[1] = (double)newest;
}

/* ------------------------------------------------- oversampled nonlinearities */

#define CHUNK 256
#define H1 16 /* Half length of the steep half-band filter between 1x and 2x. */
#define H2 6  /* Half length of the one between 2x and 4x, where the signal leaves more room. */
#define OS_STATE (6 * H1 + 6 * H2)
#define OS_DELAY (2 * H1 + H2)

/* Half-band interpolation. Even outputs are the delayed input, odd ones come from h symmetric taps. */
static void up2x(const double *x, int n, double *tail, int h, const double *t, double *y)
{
    double b[2 * H1 + 2 * CHUNK], sum[2 * CHUNK];
    memcpy(b, tail, 2 * h * sizeof(double));
    memcpy(b + 2 * h, x, n * sizeof(double));
    for (int m = 0; m < n; m++)
        sum[m] = t[0] * (b[h + m] + b[h + m + 1]);
    for (int j = 1; j < h; j++)
        for (int m = 0; m < n; m++)
            sum[m] += t[j] * (b[h + m - j] + b[h + m + j + 1]);
    for (int m = 0; m < n; m++) {
        y[2 * m] = b[h + m];
        y[2 * m + 1] = 2.0 * sum[m];
    }
    memcpy(tail, b + n, 2 * h * sizeof(double));
}

static void down2x(const double *x, int n, double *tail, int h, const double *t, double *y)
{
    double b[4 * H1 + 4 * CHUNK], sum[2 * CHUNK];
    memcpy(b, tail, 4 * h * sizeof(double));
    memcpy(b + 4 * h, x, 2 * n * sizeof(double));
    for (int m = 0; m < n; m++)
        sum[m] = t[0] * (b[2 * h + 2 * m - 1] + b[2 * h + 2 * m + 1]);
    for (int j = 1; j < h; j++)
        for (int m = 0; m < n; m++)
            sum[m] += t[j] * (b[2 * h + 2 * m - 2 * j - 1] + b[2 * h + 2 * m + 2 * j + 1]);
    for (int m = 0; m < n; m++)
        y[m] = 0.5 * b[2 * h + 2 * m] + sum[m];
    memcpy(tail, b + 2 * n, 4 * h * sizeof(double));
}

static inline double shape(int kind, double u)
{
    switch (kind) {
    case 0: /* tape */
        return tanh(u);
    case 1: /* tube */
        return u >= 0.0 ? 1.0 - exp(-u) : 0.8 * (exp(u / 0.8) - 1.0);
    case 2: /* triode */
        return u >= 0.0 ? u / (1.0 + u) : u / (1.0 - 1.6 * u);
    default: /* fuzz */
        u = 2.0 * u;
        return sin((u > 1.0 ? 1.0 : u < -1.0 ? -1.0 : u) * PI / 2.0);
    }
}

typedef void (*shaper)(double *x, int n, const double *p, double *s);

/* Run f on x at factor times the sample rate. t holds H1 then H2 taps. */
static void oversampled(double *x, int n, int factor, const double *t, double *s, shaper f, const double *p, double *fs)
{
    double a[2 * CHUNK], b[4 * CHUNK];
    double *up1 = s, *up2 = up1 + 2 * H1, *down2 = up2 + 2 * H2, *down1 = down2 + 4 * H2;
    if (factor == 1) {
        f(x, n, p, fs);
        return;
    }
    up2x(x, n, up1, H1, t, a);
    if (factor == 4) {
        up2x(a, 2 * n, up2, H2, t + H1, b);
        f(b, 4 * n, p, fs);
        down2x(b, 2 * n, down2, H2, t + H1, a);
    } else {
        f(a, 2 * n, p, fs);
    }
    down2x(a, n, down1, H1, t, x);
}

/* Blend with the dry signal, delayed by the latency of the oversampling filters. */
static void mix_dry(double *x, const double *dry, int n, double *tail, int delay, double wet)
{
    double b[OS_DELAY + CHUNK];
    memcpy(b, tail, delay * sizeof(double));
    memcpy(b + delay, dry, n * sizeof(double));
    for (int i = 0; i < n; i++)
        x[i] = b[i] + wet * (x[i] - b[i]);
    memcpy(tail, b + n, delay * sizeof(double));
}

static void saturate(double *x, int n, const double *p, double *s)
{
    int kind = (int)p[0];
    (void)s;
    for (int i = 0; i < n; i++)
        x[i] = (shape(kind, p[1] * x[i] + p[2]) - p[3]) * p[4];
}

/* p: shape, drive, bias, offset, gain, wet, oversampling, DC pole, latency, 5 tone, 22 taps.
 * s per channel: oversampler, dry delay, 2 DC blocker, 2 tone. */
API void rocko_saturator_os_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    double *io[2] = {l, r}, dry[CHUNK];
    for (int ch = 0; ch < 2; ch++, s += OS_STATE + OS_DELAY + 4) {
        double *z = s + OS_STATE + OS_DELAY;
        for (int64_t at = 0; at < n; at += CHUNK) {
            double *x = io[ch] + at;
            int m = (int)(n - at < CHUNK ? n - at : CHUNK);
            memcpy(dry, x, m * sizeof(double));
            oversampled(x, m, (int)p[6], p + 14, s, saturate, p, NULL);
            for (int i = 0; i < m; i++) {
                double y = x[i] - z[0] + p[7] * z[1];
                z[0] = x[i];
                z[1] = flush(y);
                x[i] = biquad(p + 9, z + 2, y);
            }
            mix_dry(x, dry, m, s + OS_STATE, (int)p[8], p[5]);
        }
    }
}

/* One tube stage after another, each behind its own high-pass and low-pass. */
static void preamp(double *x, int n, const double *p, double *s)
{
    int stages = (int)p[0];
    for (int k = 0; k < stages; k++) {
        const double *q = p + 32 + 16 * k;
        for (int i = 0; i < n; i++) {
            double y = biquad(q + 8, s + 4 * k + 2, biquad(q + 3, s + 4 * k, x[i]));
            x[i] = shape(1, q[0] * y + q[1]) - q[2];
        }
    }
}

/* p: stages, post filters, output gain, wet, oversampling, latency, 0, 0, 22 taps, 2 unused, then 16 values
 *    for each of 4 stages (gain, bias, offset, 5 highpass, 5 lowpass), then 5 for each of 12 post filters.
 * s per channel: oversampler, dry delay, 16 stage, 24 post. */
API void rocko_amp_cab_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    double *io[2] = {l, r}, dry[CHUNK];
    int filters = (int)p[1];
    for (int ch = 0; ch < 2; ch++, s += OS_STATE + OS_DELAY + 40) {
        double *stage = s + OS_STATE + OS_DELAY, *post = stage + 16;
        for (int64_t at = 0; at < n; at += CHUNK) {
            double *x = io[ch] + at;
            int m = (int)(n - at < CHUNK ? n - at : CHUNK);
            memcpy(dry, x, m * sizeof(double));
            oversampled(x, m, (int)p[4], p + 8, s, preamp, p, stage);
            for (int k = 0; k < filters; k++)
                rocko_biquad_mono(x, m, p + 96 + 5 * k, post + 2 * k);
            for (int i = 0; i < m; i++)
                x[i] *= p[2];
            mix_dry(x, dry, m, s + OS_STATE, (int)p[5], p[3]);
        }
    }
}

static inline double noise01(int64_t k)
{
    uint32_t h = (uint32_t)((uint64_t)k * 2654435769u);
    h ^= h >> 16;
    h *= 2246822519u;
    h ^= h >> 13;
    return h / 4294967296.0;
}

/* p: levels, hold length, jitter, wet. s: frame, last sampled cell, held left and right.
 * Sampling instants depend only on the timeline, so a render can start anywhere. */
API void rocko_bitcrusher_pro_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    int64_t frame = (int64_t)s[0];
    for (int64_t i = 0; i < n; i++, frame++) {
        double cell = floor((double)frame / p[1]);
        if (cell > s[1] && (double)frame >= p[1] * (cell + p[2] * noise01((int64_t)cell))) {
            s[1] = cell;
            s[2] = floor(l[i] * p[0] + 0.5) / p[0];
            s[3] = floor(r[i] * p[0] + 0.5) / p[0];
        }
        l[i] += p[3] * (s[2] - l[i]);
        r[i] += p[3] * (s[3] - r[i]);
    }
    s[0] = (double)frame;
}

/* ------------------------------------------------------- true-peak limiter */

#define TP_TAPS 32

static inline double dot(const double *a, const double *b, int n)
{
    double x = 0.0, y = 0.0, z = 0.0, w = 0.0;
    for (int i = 0; i < n; i += 4) {
        x += a[i] * b[i];
        y += a[i + 1] * b[i + 1];
        z += a[i + 2] * b[i + 2];
        w += a[i + 3] * b[i + 3];
    }
    return (x + y) + (z + w);
}

/* Envelope values are rounded up to this grid, which makes the running sums exact. */
#define GRID 68719476736.0 /* 2^36 */

/* Stereo-linked brickwall limiter. Output sample i is input sample i - latency.
 * p: ceiling, ramp, span, release pole, latency, oversampling, 0, 0, 3 kernels of 32 taps and 3 of 16
 *    for the points 1/4, 1/2 and 3/4 of the way to the next sample.
 * s: count, release, 2 sums, queue head, queue length, reduction, 0, 31 samples of history per channel,
 *    two ramps, queue values, queue positions, two delay lines. */
API void rocko_true_peak_limiter_process(double *l, double *r, int64_t n, const double *p, double *s)
{
    int64_t count = (int64_t)s[0], ramp = (int64_t)p[1], span = (int64_t)p[2], latency = (int64_t)p[4];
    int64_t head = (int64_t)s[4], length = (int64_t)s[5];
    int factor = (int)p[5];
    double ceiling = p[0], release = s[1], sum1 = s[2], sum2 = s[3], e = s[6];
    double *history[2] = {s + 8, s + 8 + TP_TAPS - 1}, *box1 = s + 8 + 2 * (TP_TAPS - 1), *box2 = box1 + ramp;
    double *values = box2 + ramp, *positions = values + span, *line_l = positions + span, *line_r = line_l + latency;
    double *io[2] = {l, r}, b[2][TP_TAPS - 1 + CHUNK];
    for (int64_t at = 0; at < n; at += CHUNK) {
        int m = (int)(n - at < CHUNK ? n - at : CHUNK);
        for (int ch = 0; ch < 2; ch++) {
            memcpy(b[ch], history[ch], (TP_TAPS - 1) * sizeof(double));
            memcpy(b[ch] + TP_TAPS - 1, io[ch] + at, m * sizeof(double));
            memcpy(history[ch], b[ch] + m, (TP_TAPS - 1) * sizeof(double));
        }
        for (int i = 0; i < m; i++, count++) {
            double peak = 0.0;
            for (int ch = 0; ch < 2; ch++) {
                const double *x = b[ch] + i;
                peak = dmax(peak, fabs(x[TP_TAPS / 2 - 1]));
                if (factor > 1)
                    for (int k = factor == 4 ? 0 : 1; k < (factor == 4 ? 3 : 2); k++) {
                        peak = dmax(peak, fabs(dot(x, p + 8 + 32 * k, 32)));
                        peak = dmax(peak, fabs(dot(x + 8, p + 104 + 16 * k, 16)));
                    }
            }
            double need = peak > ceiling ? 1.0 - ceiling / peak : 0.0;
            /* Sliding maximum over the last `span` frames. Expire first, so the queue never overflows. */
            if (length && positions[head] <= (double)(count - span)) {
                head = (head + 1) % span;
                length--;
            }
            while (length && values[(head + length - 1) % span] <= need)
                length--;
            values[(head + length) % span] = need;
            positions[(head + length) % span] = (double)count;
            length++;
            release = dmax(values[head], release * p[3]);
            if (release < 1e-6)
                release = 0.0;
            double v = ceil(release * GRID) / GRID;
            double *cell = box1 + count % ramp;
            sum1 += v - *cell;
            *cell = v;
            v = ceil(sum1 / (double)ramp * GRID) / GRID;
            cell = box2 + count % ramp;
            sum2 += v - *cell;
            *cell = v;
            e = sum2 / (double)ramp;

            int64_t pos = count % latency;
            double x = line_l[pos], y = line_r[pos];
            line_l[pos] = l[at + i];
            line_r[pos] = r[at + i];
            l[at + i] = x * (1.0 - e);
            r[at + i] = y * (1.0 - e);
        }
    }
    s[0] = (double)count;
    s[1] = release;
    s[2] = sum1;
    s[3] = sum2;
    s[4] = (double)head;
    s[5] = (double)length;
    s[6] = e;
}

/* ---------------------------------------------- inserts from before v1.7, bit for bit */

API void rocko_mix(double *x, const double *dry, int64_t n, double wet)
{
    for (int64_t i = 0; i < n; i++)
        x[i] = (1 - wet) * dry[i] + wet * x[i];
}

/* p: limiter, threshold, slope, attack, release, floor. kl and kr may be NULL. Returns the envelope. */
API double rocko_dynamics(double *l, double *r, int64_t n, const double *p, double level,
                          const double *kl, const double *kr)
{
    for (int64_t i = 0; i < n; i++) {
        double peak = kl ? dmax(fabs(kl[i]), fabs(kr[i])) : dmax(fabs(l[i]), fabs(r[i]));
        level = peak + (peak > level ? p[3] : p[4]) * (level - peak);
        if (level > p[1]) {
            double gain = p[1] / level;
            if (p[0] == 0.0)
                gain = dmax(p[5], pow(gain, p[2]));
            l[i] *= gain;
            r[i] *= gain;
        }
    }
    return level;
}

API void rocko_delay(double *x, int64_t n, int64_t frame, double *line, int64_t size, double feedback,
                     const double *c, double *z)
{
    int64_t pos = wrap(frame, size);
    for (int64_t i = 0; i < n; i++) {
        double y = biquad(c, z, line[pos]);
        line[pos] = x[i] + feedback * y;
        x[i] = y;
        if (++pos == size)
            pos = 0;
    }
}

API void rocko_chorus(double *x, int64_t n, int64_t frame, double *line, int64_t size, double speed,
                      double depth, double base, double phase)
{
    for (int64_t i = 0; i < n; i++, frame++) {
        double delay = base + depth * sin(speed * (double)frame + phase);
        int64_t whole = (int64_t)delay;
        double part = delay - (double)whole;
        int64_t j = wrap(frame - whole, size);
        double in = x[i];
        x[i] = line[j] * (1 - part) + line[j ? j - 1 : size - 1] * part;
        line[wrap(frame, size)] = in;
    }
}

/* One damped comb, added to out. Returns the damping state. */
API double rocko_comb(const double *x, double *out, int64_t n, int64_t frame, double *line, int64_t size,
                      double feedback, double damp)
{
    int64_t pos = wrap(frame, size);
    for (int64_t i = 0; i < n; i++) {
        double tap = line[pos];
        damp = 0.75 * tap + 0.25 * damp;
        line[pos] = x[i] * 0.25 + feedback * damp;
        out[i] += tap;
        if (++pos == size)
            pos = 0;
    }
    return damp;
}

API void rocko_allpass(double *x, int64_t n, int64_t frame, double *line, int64_t size)
{
    int64_t pos = wrap(frame, size);
    for (int64_t i = 0; i < n; i++) {
        double y = line[pos] - 0.5 * x[i];
        line[pos] = x[i] + 0.5 * y;
        x[i] = y;
        if (++pos == size)
            pos = 0;
    }
}

API void rocko_saturate(double *x, int64_t n, double drive, double norm)
{
    for (int64_t i = 0; i < n; i++)
        x[i] = tanh(drive * (x[i] + 0.07 * x[i] * x[i])) / norm;
}

/* Returns the held value. hold = 1 quantizes every sample. */
API double rocko_crush(double *x, int64_t n, int64_t frame, double levels, int64_t hold, double held)
{
    for (int64_t i = 0; i < n; i++) {
        if (hold == 1 || wrap(frame + i, hold) == 0)
            held = floor(x[i] * levels + 0.5) / levels;
        x[i] = held;
    }
    return held;
}
