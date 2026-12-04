package main

import (
	"encoding/json"
	"testing"
)

func speech(id, text string, final bool) []byte {
	v := map[string]any{"header": map[string]any{"dialog_id": id, "namespace": "SpeechRecognizer", "name": "RecognizeResult"}, "payload": map[string]any{"is_final": final, "results": []map[string]string{{"text": text}}}}
	b, _ := json.Marshal(v)
	return b
}

func TestFinalOnlyNoReplayNoDouble(t *testing.T) {
	l := listener{routes: map[string]string{"執行照明一號": "scene-one"}, seen: map[string]bool{}}
	var calls []string
	dispatch := func(s string) { calls = append(calls, s) }
	l.process(speech("old", "執行照明一號", true), false, dispatch)
	l.process(speech("old", "執行照明一號", true), true, dispatch)
	l.process(speech("new", "執行照明一號", false), true, dispatch)
	if len(calls) != 0 {
		t.Fatal("replayed startup or partial speech")
	}
	l.process(speech("new", "執行 照明一號。", true), true, dispatch)
	l.process(speech("new", "執行照明一號", true), true, dispatch)
	if len(calls) != 1 || calls[0] != "scene-one" {
		t.Fatal("did not dispatch exactly once")
	}
	l.process(speech("other", "不要執行照明一號", true), true, dispatch)
	l.process(speech("native", "開大燈", true), true, dispatch)
	l.process([]byte(`{"header":`), true, dispatch)
	if len(calls) != 1 {
		t.Fatal("matched negation, native command, or incomplete JSON")
	}
	l.process(speech("next", "執行照明一號", true), true, dispatch)
	if len(calls) != 2 {
		t.Fatal("did not handle replacement log with a new dialog")
	}
}
