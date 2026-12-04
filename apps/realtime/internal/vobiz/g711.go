package vobiz

// G.711 mu-law <-> 16-bit linear PCM. Used as a fallback if Vobiz sends audio/x-l16 inbound.

const (
	muBias = 0x84
	muClip = 32635
)

// pcm16ToMulaw compresses 16-bit little-endian PCM into mu-law. A trailing odd byte is dropped.
func pcm16ToMulaw(in []byte) []byte {
	out := make([]byte, len(in)/2)
	for i := range out {
		s := int16(uint16(in[2*i]) | uint16(in[2*i+1])<<8)
		out[i] = mulawEncode(s)
	}
	return out
}

func mulawEncode(s int16) byte {
	sample := int(s)
	sign := 0
	if sample < 0 {
		sample = -sample
		sign = 0x80
	}
	if sample > muClip {
		sample = muClip
	}
	sample += muBias
	exponent := 7
	for mask := 0x4000; sample&mask == 0 && exponent > 0; mask >>= 1 {
		exponent--
	}
	mantissa := (sample >> (exponent + 3)) & 0x0F
	return ^byte(sign | exponent<<4 | mantissa)
}

// downsample16kTo8k halves 16-bit little-endian PCM from 16 kHz to 8 kHz by averaging each
// pair of samples (a simple low-pass, enough for speech recognition on a phone line).
func downsample16kTo8k(in []byte) []byte {
	pairs := len(in) / 4
	out := make([]byte, pairs*2)
	for i := 0; i < pairs; i++ {
		a := int32(int16(uint16(in[4*i]) | uint16(in[4*i+1])<<8))
		c := int32(int16(uint16(in[4*i+2]) | uint16(in[4*i+3])<<8))
		v := uint16(int16((a + c) / 2))
		out[2*i] = byte(v)
		out[2*i+1] = byte(v >> 8)
	}
	return out
}
