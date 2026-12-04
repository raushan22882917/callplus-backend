package vobiz

import (
	"encoding/base64"
	"encoding/json"
	"log"
	"runtime/debug"
	"strings"
	"sync"
	"time"

	"github.com/gorilla/websocket"

	"callcenter/realtime/internal/twilio"
)

const idleTimeout = 60 * time.Second

// Config wires the bridge to the rest of the gateway.
type Config struct {
	// EngineURL is the gateway's own Twilio-shaped endpoint, e.g. ws://127.0.0.1:9000/ws/twilio.
	EngineURL string
	Start     StartFunc
	// Sign returns the extra start parameters that prove to the engine this call was accepted by the
	// backend (see session.SignStream). Nil in tests that run without the check.
	Sign func(callID string) map[string]string
}

// CallMeta holds optional query parameters passed on the WebSocket URL (from, to).
type CallMeta struct {
	From string
	To   string
}

// Handle bridges one Vobiz call until either side hangs up.
func Handle(vb *websocket.Conn, streamKey string, meta CallMeta, cfg Config) {
	b := &bridge{vb: vb, key: streamKey, meta: meta, cfg: cfg, done: make(chan struct{})}
	b.run()
}

type bridge struct {
	vb    *websocket.Conn
	vbMu  sync.Mutex
	eng   *websocket.Conn
	engMu sync.Mutex
	key   string
	meta  CallMeta
	cfg   Config

	streamID   string
	callID     string
	inboundL16 bool
	inboundHz  int

	closeOnce sync.Once
	done      chan struct{}
}

func (b *bridge) run() {
	defer b.close()
	defer b.recoverPanic()
	for {
		_ = b.vb.SetReadDeadline(time.Now().Add(idleTimeout))
		_, raw, err := b.vb.ReadMessage()
		if err != nil {
			log.Printf("[vobiz %s] read: %v", b.callID, err)
			return
		}
		var m inbound
		if err := json.Unmarshal(raw, &m); err != nil {
			log.Printf("[vobiz %s] bad message: %v", b.callID, err)
			continue
		}
		switch m.Event {
		case "start":
			if !b.handleStart(m) {
				return
			}
		case "media":
			b.handleMedia(m.Media)
		case "playedStream":
			if m.Name != "" && b.eng != nil {
				b.toEngine(map[string]any{"event": "mark", "streamSid": b.streamID, "mark": map[string]string{"name": m.Name}})
			}
		case "stop":
			if b.eng != nil {
				b.toEngine(map[string]any{"event": "stop", "streamSid": b.streamID, "stop": map[string]string{"callSid": ""}})
			}
			return
		}
	}
}

func (b *bridge) handleStart(m inbound) bool {
	if m.Start == nil {
		return false
	}
	b.streamID = m.Start.StreamID
	if b.streamID == "" {
		b.streamID = m.StreamID
	}
	if m.Start.MediaFormat != nil {
		enc := strings.ToLower(m.Start.MediaFormat.Encoding)
		b.inboundL16 = strings.Contains(enc, "l16") || strings.Contains(enc, "pcm")
		b.inboundHz = m.Start.MediaFormat.SampleRate
		log.Printf("[vobiz] stream %s caller audio: %s at %d Hz", b.streamID, m.Start.MediaFormat.Encoding, b.inboundHz)
	} else {
		log.Printf("[vobiz] stream %s sent no mediaFormat; assuming mu-law 8 kHz", b.streamID)
	}
	from := firstNonEmpty(m.Start.From, m.Start.CustomParameters["from"], b.meta.From)
	to := firstNonEmpty(m.Start.To, m.Start.CustomParameters["to"], b.meta.To)

	info, err := b.cfg.Start(b.key, m.Start.CallID, from, to)
	if err != nil {
		log.Printf("[vobiz] call refused: %v", err)
		return false
	}
	b.callID = info.CallID

	eng, _, err := websocket.DefaultDialer.Dial(b.cfg.EngineURL, nil)
	if err != nil {
		log.Printf("[vobiz %s] cannot reach the call engine: %v", b.callID, err)
		return false
	}
	b.eng = eng
	params := map[string]string{"callId": info.CallID, "tenantId": info.TenantID, "closeOnFinalize": "1"}
	if b.cfg.Sign != nil {
		for k, v := range b.cfg.Sign(info.CallID) {
			params[k] = v
		}
	}
	b.toEngine(map[string]any{
		"event":     "start",
		"streamSid": b.streamID,
		"start": twilio.StartPayload{
			AccountSID:       m.Start.AccountID,
			StreamSID:        b.streamID,
			CallSID:          m.Start.CallID,
			Tracks:           []string{"inbound"},
			MediaFormat:      twilio.MediaFormat{Encoding: "audio/x-mulaw", SampleRate: 8000, Channels: 1},
			CustomParameters: params,
		},
	})
	go b.pumpEngine()
	return true
}

func (b *bridge) handleMedia(m *mediaBody) {
	if m == nil || b.eng == nil {
		return
	}
	payload := m.Payload
	if b.inboundL16 {
		pcm, err := base64.StdEncoding.DecodeString(payload)
		if err != nil || len(pcm) < 2 {
			return
		}
		// The engine hears 8 kHz mu-law. Vobiz L16 can be 16 kHz, which must be halved first,
		// or the speech recogniser gets audio at double speed and hears nothing.
		if b.inboundHz == 16000 {
			pcm = downsample16kTo8k(pcm)
		}
		payload = base64.StdEncoding.EncodeToString(pcm16ToMulaw(pcm))
	}
	b.toEngine(twilio.InboundMessage{
		Event:     "media",
		StreamSID: b.streamID,
		Media:     &twilio.MediaPayload{Track: "inbound", Payload: payload},
	})
}

func (b *bridge) pumpEngine() {
	defer b.close()
	defer b.recoverPanic()
	for {
		_, raw, err := b.eng.ReadMessage()
		if err != nil {
			return
		}
		var m twilio.InboundMessage
		if err := json.Unmarshal(raw, &m); err != nil {
			continue
		}
		switch m.Event {
		case "media":
			if m.Media == nil || m.Media.Payload == "" {
				continue
			}
			b.toVobiz(outPlayAudio{
				Event:    "playAudio",
				StreamID: b.streamID,
				Media: outPlayAudioMedia{
					ContentType: "audio/x-mulaw",
					SampleRate:  8000,
					Payload:     m.Media.Payload,
				},
			})
		case "mark":
			if m.Mark != nil && m.Mark.Name != "" {
				b.toVobiz(outCheckpoint{
					Event:    "checkpoint",
					StreamID: b.streamID,
					Name:     m.Mark.Name,
				})
			}
		case "clear":
			b.toVobiz(outClearAudio{Event: "clearAudio", StreamID: b.streamID})
		}
	}
}

func (b *bridge) toVobiz(v any) {
	b.vbMu.Lock()
	defer b.vbMu.Unlock()
	if err := b.vb.WriteJSON(v); err != nil {
		log.Printf("[vobiz %s] write: %v", b.callID, err)
	}
}

func (b *bridge) toEngine(v any) {
	b.engMu.Lock()
	defer b.engMu.Unlock()
	if b.eng == nil {
		return
	}
	if err := b.eng.WriteJSON(v); err != nil {
		log.Printf("[vobiz %s] engine write: %v", b.callID, err)
	}
}

func (b *bridge) close() {
	b.closeOnce.Do(func() {
		close(b.done)
		if b.eng != nil {
			_ = b.eng.Close()
		}
		_ = b.vb.Close()
	})
}

func (b *bridge) recoverPanic() {
	if r := recover(); r != nil {
		log.Printf("[vobiz %s] panic: %v\n%s", b.callID, r, debug.Stack())
	}
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if v != "" {
			return v
		}
	}
	return ""
}
