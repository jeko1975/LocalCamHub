# SPDX-License-Identifier: LicenseRef-LocalCamHub-GPL-3.0-only-with-HCNetSDK-exception
"""Private G.726 16 kbit/s (2-bit ADPCM) codec matching the measured HCNetSDK frame.

No camera, socket, audio device or SDK access. Measured on HCNetSDK V6.1.9.4 x64
(see docs/integration/audio.md and test_audio_codec_sdk_fixtures.json):

* one encoder frame is 640 bytes of signed little-endian PCM16 (320 samples, 8 kHz)
  and produces 80 bytes; one decoder frame is 80 bytes -> 640 PCM bytes;
* the SDK encoder first maps PCM16 to G.711 mu-law (the same quantizer as
  camera_native_audio) and runs ITU-T G.726 on that 8-bit input, i.e. the
  14-bit value ``ulaw_to_linear(code) >> 2``;
* four 2-bit codes per byte, the first sample in the most significant bits;
* the SDK decoder uses the mu-law output path with synchronous tandem
  adjustment and returns the mu-law expansion as PCM16;
* the SDK ``byReset`` flag keeps the zero-predictor coefficients b[].

The arithmetic follows the ITU-T G.726 fixed-point algorithm (structure of the
public-domain Sun Microsystems reference, 16-bit intermediate truncations kept).
"""
from localcamhub_app.cameras.hikvision.camera_native_audio import AudioCodecError, _data, _decode_mulaw, _encode_mulaw
import struct

FRAME_SAMPLES = 320
PCM_FRAME_BYTES = FRAME_SAMPLES * 2
G726_FRAME_BYTES = FRAME_SAMPLES // 4
BITS_PER_SAMPLE = 2

# ITU-T G.726 tables for the 16 kbit/s (2-bit) quantizer.
_QTAB_16 = (261,)
_DQLNTAB_16 = (116, 365, 365, 116)
_WITAB_16 = (-704, 14048, 14048, -704)
_FITAB_16 = (0x000, 0xE00, 0xE00, 0x000)


def _s16(value):
    value &= 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


def _top_bit(value):
    return value.bit_length() - 1 if value > 0 else -1


def _fmult(an, srn):
    anmag = an if an > 0 else ((-an) & 0x1FFF)
    anexp = _top_bit(anmag) - 5
    if anmag == 0:
        anmant = 32
    elif anexp >= 0:
        anmant = anmag >> anexp
    else:
        anmant = anmag << -anexp
    wanexp = anexp + ((srn >> 6) & 0xF) - 13
    wanmant = (anmant * (srn & 0x3F) + 0x30) >> 4
    retval = ((wanmant << wanexp) & 0x7FFF) if wanexp >= 0 else (wanmant >> -wanexp)
    return -retval if (an ^ srn) < 0 else retval


def _float_word(value):
    """Sun reference FLOAT A/B conversion to 4-bit exponent + 6-bit mantissa."""
    if value >= 0:
        exp = _top_bit(value) + 1
        return (exp << 6) + ((value << 6) >> exp)
    mag = -value
    exp = _top_bit(mag) + 1
    return _s16((exp << 6) + ((mag << 6) >> exp) - 0x400)


class G726State:
    """ITU-T G.726 predictor/quantizer state (one direction, one stream)."""
    __slots__ = ('yl', 'yu', 'dms', 'dml', 'ap', 'a', 'b', 'pk', 'dq', 'sr', 'td')

    def __init__(self):
        self.reset()

    def reset(self):
        self.yl = 34816
        self.yu = 544
        self.dms = 0
        self.dml = 0
        self.ap = 0
        self.a = [0, 0]
        self.b = [0] * 6
        self.pk = [0, 0]
        self.dq = [32] * 6
        self.sr = [32, 32]
        self.td = 0

    def sdk_reset(self):
        """Measured SDK ``byReset`` semantics: every field returns to the reset
        state except the six zero-predictor coefficients b[], which are kept.
        A newly created SDK handle with reset on the first frame is a full reset."""
        keep = list(self.b)
        self.reset()
        self.b = keep

    def snapshot(self):
        return (self.yl, self.yu, self.dms, self.dml, self.ap, tuple(self.a), tuple(self.b),
                tuple(self.pk), tuple(self.dq), tuple(self.sr), self.td)

    def _predict(self):
        # Sun reference: sezi, sez, sei and se are 16-bit shorts.
        sezi = _s16(sum(_fmult(self.b[i] >> 2, self.dq[i]) for i in range(6)))
        sez = sezi >> 1
        sei = _s16(sezi + _fmult(self.a[1] >> 2, self.sr[1]) + _fmult(self.a[0] >> 2, self.sr[0]))
        return sez, sei >> 1

    def _step_size(self):
        if self.ap >= 256:
            return self.yu
        y = self.yl >> 6
        dif = self.yu - y
        al = self.ap >> 2
        if dif > 0:
            y += (dif * al) >> 6
        elif dif < 0:
            y += (dif * al + 0x3F) >> 6
        return y

    def _update(self, y, wi, fi, dq, sr, dqsez):
        pk0 = 1 if dqsez < 0 else 0
        mag = dq & 0x7FFF
        ylint = self.yl >> 15
        ylfrac = (self.yl >> 10) & 0x1F
        thr = (31 << 10) if ylint > 9 else ((32 + ylfrac) << ylint)
        dqthr = (thr + (thr >> 1)) >> 1
        tr = bool(self.td) and mag > dqthr
        self.yu = y + ((wi - y) >> 5)
        if self.yu < 544:
            self.yu = 544
        elif self.yu > 5120:
            self.yu = 5120
        self.yl += self.yu + ((-self.yl) >> 6)
        a2p = 0
        if tr:
            self.a = [0, 0]
            self.b = [0] * 6
        else:
            pks1 = pk0 ^ self.pk[0]
            a2p = self.a[1] - (self.a[1] >> 7)
            if dqsez != 0:
                fa1 = self.a[0] if pks1 else -self.a[0]
                if fa1 < -8191:
                    a2p -= 0x100
                elif fa1 > 8191:
                    a2p += 0xFF
                else:
                    a2p += fa1 >> 5
                if pk0 ^ self.pk[1]:
                    if a2p <= -12160:
                        a2p = -12288
                    elif a2p >= 12416:
                        a2p = 12288
                    else:
                        a2p -= 0x80
                elif a2p <= -12416:
                    a2p = -12288
                elif a2p >= 12160:
                    a2p = 12288
                else:
                    a2p += 0x80
            self.a[1] = a2p
            self.a[0] -= self.a[0] >> 8
            if dqsez != 0:
                self.a[0] += -192 if pks1 else 192
            a1ul = 15360 - a2p
            if self.a[0] < -a1ul:
                self.a[0] = -a1ul
            elif self.a[0] > a1ul:
                self.a[0] = a1ul
            for i in range(6):
                self.b[i] -= self.b[i] >> 8
                if mag:
                    self.b[i] += 128 if (dq ^ self.dq[i]) >= 0 else -128
        self.dq[1:] = self.dq[:5]
        if mag == 0:
            self.dq[0] = 0x20 if dq >= 0 else _s16(0xFC20)
        else:
            exp = _top_bit(mag) + 1
            word = (exp << 6) + ((mag << 6) >> exp)
            self.dq[0] = word if dq >= 0 else _s16(word - 0x400)
        self.sr[1] = self.sr[0]
        if sr == 0:
            self.sr[0] = 0x20
        elif sr > -32768:
            self.sr[0] = _float_word(sr)
        else:
            self.sr[0] = _s16(0xFC20)
        self.pk[1] = self.pk[0]
        self.pk[0] = pk0
        if tr:
            self.td = 0
        elif a2p < -11776:
            self.td = 1
        else:
            self.td = 0
        self.dms += (fi - self.dms) >> 5
        self.dml += ((fi << 2) - self.dml) >> 7
        if tr:
            self.ap = 256
        elif y < 1536 or self.td or abs((self.dms << 2) - self.dml) >= (self.dml >> 3):
            self.ap += (0x200 - self.ap) >> 4
        else:
            self.ap += (-self.ap) >> 4

    @staticmethod
    def _reconstruct(sign, dqln, y):
        dql = dqln + (y >> 2)
        if dql < 0:
            return -0x8000 if sign else 0
        dex = (dql >> 7) & 15
        dqt = 128 + (dql & 127)
        dq = (dqt << 7) >> (14 - dex)
        return dq - 0x8000 if sign else dq

    def encode(self, sl):
        """Encode one 14-bit linear sample; returns the 2-bit code."""
        sez, se = self._predict()
        d = _s16(sl - se)
        y = self._step_size()
        i = self._quantize(d, y)
        dq = self._reconstruct(i & 2, _DQLNTAB_16[i], y)
        sr = _s16((se - (dq & 0x3FFF)) if dq < 0 else (se + dq))
        self._update(y, _WITAB_16[i], _FITAB_16[i], dq, sr, _s16(sr + sez - se))
        return i

    def _quantize(self, d, y):
        dqm = abs(d)
        exp = _top_bit(dqm >> 1) + 1
        mant = ((dqm << 7) >> exp) & 0x7F
        dln = (exp << 7) + mant - (y >> 2)
        i = 0 if dln < _QTAB_16[0] else 1
        return 3 - i if d < 0 else i

    def decode(self, code):
        """Decode one 2-bit code; returns the G.711 mu-law output code.

        Reference decoder path with mu-law output and synchronous tandem
        adjustment (ITU-T G.726 section 4.2.7), as measured on the SDK.
        """
        i = code & 3
        sez, se = self._predict()
        y = self._step_size()
        dq = self._reconstruct(i & 2, _DQLNTAB_16[i], y)
        sr = _s16((se - (dq & 0x3FFF)) if dq < 0 else (se + dq))
        self._update(y, _WITAB_16[i], _FITAB_16[i], dq, sr, _s16(sr - se + sez))
        return _tandem_adjust_ulaw(sr, se, y, i, self._quantize)


def _linear_to_ulaw_reference(pcm):
    """Sun reference linear2ulaw (two's-complement magnitude), used by the SDK
    G.726 decoder output; differs from the SDK G.711 encoder for negatives."""
    if pcm < 0:
        pcm = 0x84 - pcm
        mask = 0x7F
    else:
        pcm += 0x84
        mask = 0xFF
    seg = max(0, pcm.bit_length() - 8)
    if seg >= 8:
        return 0x7F ^ mask
    return (((seg << 4) | ((pcm >> (seg + 3)) & 0xF)) ^ mask) & 0xFF


def _tandem_adjust_ulaw(sr, se, y, i, quantize):
    if sr <= -32768:
        sr = 0
    sp = _linear_to_ulaw_reference(sr << 2)
    dx = _s16((_decode_mulaw(sp) >> 2) - se)
    sign = 2
    identifier = quantize(dx, y)
    if identifier == i:
        return sp
    im = i ^ sign
    imx = identifier ^ sign
    if imx > im:
        if sp & 0x80:
            return 0x7E if sp == 0xFF else sp + 1
        return 0 if sp == 0 else sp - 1
    if sp & 0x80:
        return 0x80 if sp == 0x80 else sp - 1
    return 0xFE if sp == 0x7F else sp + 1


def pack_codes(codes):
    """Four 2-bit codes per byte, first code in the most significant bits."""
    if len(codes) % 4:
        raise AudioCodecError('G.726 16 kbit/s packing requires a multiple of four codes.')
    return bytes((codes[n] << 6) | (codes[n + 1] << 4) | (codes[n + 2] << 2) | codes[n + 3]
                 for n in range(0, len(codes), 4))


def unpack_codes(data):
    return [(byte >> shift) & 3 for byte in data for shift in (6, 4, 2, 0)]


def encode_samples(state, samples):
    """Encode PCM16 sample values (G.711 mu-law pre-quantized, as the SDK does)."""
    return [state.encode(_decode_mulaw(_encode_mulaw(sample)) >> 2) for sample in samples]


class G726Encoder:
    """Stateful 16 kbit/s encoder: 640 PCM16 bytes -> 80 bytes per frame.

    A new instance starts from the ITU-T reset state (the SDK equivalent is a new
    handle with ``byReset=1`` on the first frame). State continues across frames
    of one instance and covers exactly 320 samples per frame. ``reset=True``
    applies the measured SDK reset (``G726State.sdk_reset``). The SDK itself
    encodes a process-dependent number of samples past the 640-byte input and
    advances its state with them (see audio.md); that over-read is not copied.
    """
    def __init__(self):
        self.state = G726State()

    def encode_frame(self, pcm, reset=False):
        if type(reset) is not bool:
            raise AudioCodecError('G.726 reset flag must be boolean.')
        data = _data(pcm)
        if len(data) != PCM_FRAME_BYTES:
            raise AudioCodecError('A G.726 PCM frame requires 640 bytes.')
        if reset:
            self.state.sdk_reset()
        return pack_codes(encode_samples(self.state, [s for (s,) in struct.iter_unpack('<h', data)]))


class G726Decoder:
    """Stateful 16 kbit/s decoder: 80 bytes -> 640 PCM16 bytes per frame.

    Output is the reference mu-law output path (tandem adjustment) expanded to
    PCM16 by G.711 mu-law decoding, as measured against the SDK decoder. State
    continues across frames; ``reset=True`` applies the measured SDK reset.
    """
    def __init__(self):
        self.state = G726State()

    def decode_frame(self, encoded, reset=False):
        if type(reset) is not bool:
            raise AudioCodecError('G.726 reset flag must be boolean.')
        data = _data(encoded)
        if len(data) != G726_FRAME_BYTES:
            raise AudioCodecError('A G.726 frame requires 80 bytes.')
        if reset:
            self.state.sdk_reset()
        return b''.join(struct.pack('<h', _decode_mulaw(self.state.decode(code)))
                        for code in unpack_codes(data))
