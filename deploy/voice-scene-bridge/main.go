// Listen to final native ASR events without taking ownership of the microphone.
package main

import (
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net/http"
	"net/url"
	"os"
	"strings"
	"time"
	"unicode"
)

type config struct {
	// Exact phrases only. URLs are secret, per-scene HA webhooks.
	Routes map[string]string `json:"routes"`
}
type event struct {
	Header struct {
		DialogID  string `json:"dialog_id"`
		ID        string `json:"id"`
		Namespace string `json:"namespace"`
		Name      string `json:"name"`
	} `json:"header"`
	Payload struct {
		Final   bool `json:"is_final"`
		Results []struct {
			Text string `json:"text"`
		} `json:"results"`
	} `json:"payload"`
}
type listener struct {
	routes map[string]string
	seen   map[string]bool
	order  []string
}

func normalize(s string) string {
	return strings.Map(func(r rune) rune {
		if unicode.IsSpace(r) || unicode.IsPunct(r) {
			return -1
		}
		return r
	}, s)
}

// Process a complete snapshot: logs can be truncated or replaced each dialog.
// Remember dialog IDs rather than offsets; startup snapshots are never executed.
func (l *listener) process(data []byte, armed bool, dispatch func(string)) {
	for _, line := range bytes.Split(data, []byte{'\n'}) {
		var e event
		if json.Unmarshal(line, &e) != nil || e.Header.Namespace != "SpeechRecognizer" || e.Header.Name != "RecognizeResult" || !e.Payload.Final {
			continue
		}
		id := e.Header.DialogID
		if id == "" {
			continue
		}
		if l.seen[id] {
			continue
		}
		l.seen[id] = true
		l.order = append(l.order, id)
		if len(l.order) > 4096 {
			delete(l.seen, l.order[0])
			l.order = l.order[1:]
		}
		if !armed || len(e.Payload.Results) == 0 {
			continue
		}
		// Never guess from alternatives, partial matches, or the assistant's reply.
		if endpoint, ok := l.routes[normalize(e.Payload.Results[0].Text)]; ok {
			dispatch(endpoint)
		}
	}
}

// haHost is the only Home Assistant host webhook targets may point to.
var haHost = func() string {
	if h := os.Getenv("MISOUND_HA_HOST"); h != "" {
		return h
	}
	return "home.example.com"
}()

func main() {
	path := flag.String("log", "/tmp/mico_aivs_lab/instruction.log", "native instruction log")
	configPath := flag.String("config", "", "private JSON route config")
	live := flag.Bool("execute", false, "send requests (default: dry run)")
	flag.Parse()
	data, err := os.ReadFile(*configPath)
	if err != nil {
		log.Fatal("無法讀取轉接設定")
	}
	var c config
	if json.Unmarshal(data, &c) != nil || len(c.Routes) == 0 {
		log.Fatal("轉接設定格式錯誤或沒有口令")
	}
	l := listener{routes: map[string]string{}, seen: map[string]bool{}}
	for phrase, endpoint := range c.Routes {
		u, err := url.Parse(endpoint)
		if err != nil || u.Scheme != "https" || u.Hostname() != haHost || u.User != nil || !strings.HasPrefix(u.Path, "/api/webhook/") || u.RawQuery != "" || u.Fragment != "" {
			log.Fatal("只允許指定 HA 主機的 HTTPS webhook")
		}
		n := normalize(phrase)
		if n == "" || l.routes[n] != "" {
			log.Fatal("口令不可空白或重複")
		}
		l.routes[n] = endpoint
	}
	client := &http.Client{Timeout: 8 * time.Second, CheckRedirect: func(_ *http.Request, _ []*http.Request) error { return http.ErrUseLastResponse }}
	armed := false
	log.Printf("語音場景轉接啟動，執行模式=%t", *live)
	for {
		data, err := os.ReadFile(*path)
		if err != nil {
			// After a missing log, seed the next snapshot to avoid replaying old speech.
			armed = false
		} else if len(data) <= 2*1024*1024 {
			l.process(data, armed, func(endpoint string) {
				if !*live {
					log.Print("辨識到專用口令；試跑模式，未執行場景")
					return
				}
				resp, err := client.Post(endpoint, "application/json", strings.NewReader("{}"))
				if err != nil {
					log.Print("場景送出失敗或結果未知；不自動重送")
					return
				}
				resp.Body.Close()
				if resp.StatusCode >= 200 && resp.StatusCode < 300 {
					log.Print("HA 已接收場景請求；實際執行結果請查看 HA")
				} else {
					log.Print(fmt.Sprintf("HA 未接受場景請求（HTTP %d）；不自動重送", resp.StatusCode))
				}
			})
			armed = true
		}
		time.Sleep(300 * time.Millisecond)
	}
}
