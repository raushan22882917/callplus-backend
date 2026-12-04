package vobiz

import "testing"

func TestDownsample16kTo8kHalvesTheSamplesAndAveragesPairs(t *testing.T) {
	// Four 16-bit little-endian samples: 100, 300, -200, -400.
	in := []byte{100, 0, 44, 1, 0x38, 0xff, 0x70, 0xfe}
	out := downsample16kTo8k(in)
	if len(out) != 4 {
		t.Fatalf("want 2 samples (4 bytes), got %d bytes", len(out))
	}
	first := int16(uint16(out[0]) | uint16(out[1])<<8)
	second := int16(uint16(out[2]) | uint16(out[3])<<8)
	if first != 200 || second != -300 {
		t.Fatalf("want 200 and -300, got %d and %d", first, second)
	}
}

func TestTwentyMillisecondsOf16kL16BecomesOnePhoneFrame(t *testing.T) {
	// 20 ms of 16 kHz L16 is 640 bytes; the engine expects 160 bytes of 8 kHz mu-law.
	if got := len(pcm16ToMulaw(downsample16kTo8k(make([]byte, 640)))); got != 160 {
		t.Fatalf("want 160 mu-law bytes, got %d", got)
	}
}
