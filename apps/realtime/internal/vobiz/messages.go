// Package vobiz bridges Vobiz Audio Streams WebSocket (https://www.vobiz.ai/docs/introduction)
// to the call engine. Vobiz streams mu-law 8kHz or 16-bit L16 PCM as JSON events (start, media,
// playedStream, clearedAudio, stop), and accepts playAudio + clearAudio back. The call engine
// speaks Twilio's mu-law Media Streams shape, so the bridge translates between the two.
package vobiz

import "encoding/json"

// inbound is every event Vobiz sends us.
type inbound struct {
	Event    string     `json:"event"`
	StreamID string     `json:"streamId,omitempty"`
	Start    *startBody `json:"start,omitempty"`
	Media    *mediaBody `json:"media,omitempty"`
	Stop     *stopBody  `json:"stop,omitempty"`
	Name     string     `json:"name,omitempty"`
}

type startBody struct {
	StreamID         string            `json:"streamId"`
	CallID           string            `json:"callId"`
	AccountID        string            `json:"accountId,omitempty"`
	From             string            `json:"from,omitempty"`
	To               string            `json:"to,omitempty"`
	Tracks           []string          `json:"tracks,omitempty"`
	MediaFormat      *mediaFormat      `json:"mediaFormat,omitempty"`
	CustomParameters map[string]string `json:"customParameters,omitempty"`
}

type mediaFormat struct {
	Encoding   string `json:"encoding"`
	SampleRate int    `json:"sampleRate"`
}

type mediaBody struct {
	Track     string          `json:"track,omitempty"`
	Chunk     json.RawMessage `json:"chunk,omitempty"`
	Timestamp json.RawMessage `json:"timestamp,omitempty"`
	Payload   string          `json:"payload"` // base64 audio
}

type stopBody struct {
	CallID string `json:"callId,omitempty"`
	Reason string `json:"reason,omitempty"`
}

// Messages we send to Vobiz.

type outPlayAudio struct {
	Event    string            `json:"event"`
	StreamID string            `json:"streamId"`
	Media    outPlayAudioMedia `json:"media"`
}

type outPlayAudioMedia struct {
	ContentType string `json:"contentType"`
	SampleRate  int    `json:"sampleRate"`
	Payload     string `json:"payload"`
}

type outCheckpoint struct {
	Event    string `json:"event"`
	StreamID string `json:"streamId"`
	Name     string `json:"name"`
}

type outClearAudio struct {
	Event    string `json:"event"`
	StreamID string `json:"streamId"`
}
