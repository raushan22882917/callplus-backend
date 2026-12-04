package vobiz

import (
	"encoding/base64"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

func TestBridgeMulawAndClearAudio(t *testing.T) {
	up := websocket.Upgrader{CheckOrigin: func(r *http.Request) bool { return true }}
	engMsgs := make(chan map[string]any, 10)

	engSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := up.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer c.Close()
		for {
			var msg map[string]any
			if err := c.ReadJSON(&msg); err != nil {
				return
			}
			engMsgs <- msg
			if msg["event"] == "media" {
				_ = c.WriteJSON(map[string]any{
					"event": "media",
					"media": map[string]any{"payload": base64.StdEncoding.EncodeToString([]byte{0x7f, 0x7e})},
				})
				_ = c.WriteJSON(map[string]any{"event": "clear"})
			}
		}
	}))
	defer engSrv.Close()

	cfg := Config{
		EngineURL: "ws" + strings.TrimPrefix(engSrv.URL, "http"),
		Start: func(streamKey, callID, from, to string) (*CallInfo, error) {
			if streamKey != "k1" || callID != "c1" || from != "+91111" || to != "+91222" {
				t.Fatalf("unexpected start args: %s %s %s %s", streamKey, callID, from, to)
			}
			return &CallInfo{CallID: "db-call-1", TenantID: "t1"}, nil
		},
	}

	vbSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		c, err := up.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		Handle(c, "k1", CallMeta{From: "+91111", To: "+91222"}, cfg)
	}))
	defer vbSrv.Close()

	vbConn, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(vbSrv.URL, "http"), nil)
	if err != nil {
		t.Fatal(err)
	}
	defer vbConn.Close()

	if err := vbConn.WriteJSON(map[string]any{
		"event": "start",
		"start": map[string]any{
			"callId":   "c1",
			"streamId": "s1",
			"mediaFormat": map[string]any{
				"encoding":   "audio/x-mulaw",
				"sampleRate": 8000,
			},
		},
	}); err != nil {
		t.Fatal(err)
	}

	startMsg := <-engMsgs
	if startMsg["event"] != "start" {
		t.Fatalf("expected start, got %v", startMsg)
	}

	if err := vbConn.WriteJSON(map[string]any{
		"event": "media",
		"media": map[string]any{"payload": base64.StdEncoding.EncodeToString([]byte{0x10, 0x20})},
	}); err != nil {
		t.Fatal(err)
	}

	mediaMsg := <-engMsgs
	if mediaMsg["event"] != "media" {
		t.Fatalf("expected media, got %v", mediaMsg)
	}

	_ = vbConn.SetReadDeadline(time.Now().Add(2 * time.Second))
	var out1, out2 map[string]any
	if err := vbConn.ReadJSON(&out1); err != nil {
		t.Fatal(err)
	}
	if out1["event"] != "playAudio" || out1["streamId"] != "s1" {
		t.Fatalf("expected playAudio, got %v", out1)
	}
	if err := vbConn.ReadJSON(&out2); err != nil {
		t.Fatal(err)
	}
	if out2["event"] != "clearAudio" || out2["streamId"] != "s1" {
		t.Fatalf("expected clearAudio, got %v", out2)
	}
}
