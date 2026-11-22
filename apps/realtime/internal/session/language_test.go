package session

import (
	"testing"

	"callcenter/realtime/internal/backend"
)

func TestTTSLanguage(t *testing.T) {
	cases := []struct{ text, agent, want string }{
		{"Namaste, how can I help?", "hi-IN", "en-IN"},
		{"नमस्ते, मैं आपकी कैसे मदद कर सकता हूँ?", "en-IN", "hi-IN"},
		{"तुमचं स्वागत आहे", "mr-IN", "mr-IN"},
		{"வணக்கம், எப்படி உதவலாம்?", "en-IN", "ta-IN"},
		{"నమస్కారం", "hi-IN", "te-IN"},
		{"ਸਤ ਸ੍ਰੀ ਅਕਾਲ", "en-IN", "pa-IN"},
		{"12345", "ta-IN", "ta-IN"},
		{"", "", "en-IN"},
		{"سلام", "ur-IN", "hi-IN"},
		{"নমস্কার", "as-IN", "bn-IN"},
		{"12345", "as-IN", "bn-IN"},
		{"", "ne-IN", "hi-IN"},
		{"ᱥᱟᱱᱛᱟᱲᱤ", "en-IN", "hi-IN"},
		{"ꯃꯤꯇꯩ", "en-IN", "bn-IN"},
	}
	for _, c := range cases {
		if got := ttsLanguage(c.text, c.agent); got != c.want {
			t.Errorf("ttsLanguage(%q,%q)=%q want %q", c.text, c.agent, got, c.want)
		}
	}
}

// An agent saved with a language Sarvam does not speak (from when other providers were offered) is spoken in
// English (India); Indian languages stay as they are.
func TestIndianLanguage(t *testing.T) {
	cases := map[string]string{"fr": "en-IN", "en-US": "en-IN", "": "en-IN", "hi-IN": "hi-IN", "en-IN": "en-IN", "as-IN": "as-IN"}
	for in, want := range cases {
		if got := indianLanguage(in); got != want {
			t.Errorf("indianLanguage(%q) = %q, want %q", in, got, want)
		}
	}
}

// A config naming a voice provider other than Sarvam (an old ElevenLabs agent) speaks with the default Sarvam voice.
func TestSarvamVoiceFallsBackForOtherProviders(t *testing.T) {
	if got := sarvamVoice(&backend.CallConfig{TTSProvider: "elevenlabs", Voice: "21m00Tcm4TlvDq8ikWAM"}); got != defaultSarvamVoice {
		t.Errorf("elevenlabs voice = %q, want %q", got, defaultSarvamVoice)
	}
	for _, provider := range []string{"", "sarvam"} {
		if got := sarvamVoice(&backend.CallConfig{TTSProvider: provider, Voice: "shubh"}); got != "shubh" {
			t.Errorf("provider %q voice = %q, want shubh", provider, got)
		}
	}
}
