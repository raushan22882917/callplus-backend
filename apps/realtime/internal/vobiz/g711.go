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
