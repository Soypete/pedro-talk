package main

import (
	"bytes"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const placeholder = "openshell:resolve:env:v3_BRAVE_SEARCH_API_KEY"

func TestMain(m *testing.M) {
	now = func() time.Time { return time.Date(2026, 12, 8, 10, 0, 0, 0, time.UTC) }
	os.Exit(m.Run())
}

func cli(vars map[string]string, args ...string) (int, string, string) {
	var out, errb bytes.Buffer
	code := run(args, &out, &errb, func(k string) (string, bool) { v, ok := vars[k]; return v, ok })
	return code, out.String(), errb.String()
}

func fixtureCLI(t *testing.T, args ...string) (int, string, string) {
	t.Helper()
	return cli(nil, append([]string{"--fixture", "fixtures/web.json"}, args...)...)
}

type answer struct {
	Items []struct{ Title, Site, Date, Snippet string }
}

func parse(t *testing.T, s string) answer {
	t.Helper()
	var a answer
	if err := json.Unmarshal([]byte(s), &a); err != nil {
		t.Fatalf("%v: %q", err, s)
	}
	return a
}

func TestUsage(t *testing.T) {
	for want, cases := range map[string][][]string{
		"usage":              {{}, {"search", "--query", "a", "b"}},
		"unknown_subcommand": {{"fetch"}, {"get", "--url", "https://x.example"}, {"weather", "--place", "a"}},
		"invalid_flag":       {{"search", "--url", "https://x.example"}, {"search", "--host", "x"}, {"search", "--limit", "x"}},
		"invalid_query":      {{"search"}, {"search", "--query", "  "}, {"search", "--query", strings.Repeat("a", 201)}, {"search", "--query", "a\nb"}},
		"invalid_limit":      {{"search", "--query", "a", "--limit", "0"}, {"search", "--query", "a", "--limit", "6"}},
	} {
		for _, args := range cases {
			if code, out, errs := fixtureCLI(t, args...); code != 2 || out != "" || errs != `{"error":"`+want+`"}`+"\n" {
				t.Errorf("%q: exit %d %q %q, want %s", args, code, out, errs, want)
			}
		}
	}
	if code, _, errs := cli(nil, "--source", "google", "search", "--query", "a"); code != 2 || !strings.Contains(errs, "invalid_source") {
		t.Errorf("exit %d %s", code, errs)
	}
}

func TestFixtureSearch(t *testing.T) {
	code, out, errs := fixtureCLI(t, "search", "--query", "latest news Port Avel")
	a := parse(t, out)
	if code != 0 || errs != "" || len(a.Items) != 3 {
		t.Fatalf("exit %d %s %s", code, out, errs)
	}
	first := a.Items[0]
	if first.Site != "avel-courier.example" || strings.Contains(first.Snippet, "<") || first.Date != "2026-12-08" {
		t.Errorf("%+v", first)
	}
	if strings.Contains(out, "://") {
		t.Errorf("a URL in %s", out)
	}
	if _, out, _ = fixtureCLI(t, "search", "--query", "port avel", "--limit", "1"); len(parse(t, out).Items) != 1 {
		t.Errorf("limit 1: %s", out)
	}
	if code, out, _ = fixtureCLI(t, "search", "--query", "zebra insurance"); code != 0 || out != `{"items":[]}`+"\n" {
		t.Errorf("nothing found: exit %d %s", code, out)
	}
}

// live runs the CLI with the Brave source against loopback stand-ins for
// kei-proxy (which answers decision) and the search API (handler).
type live struct {
	vars     map[string]string
	requests []*http.Request
	tools    []string
}

func newLive(t *testing.T, decision string, handler http.HandlerFunc) *live {
	t.Helper()
	l := &live{}
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		l.requests = append(l.requests, r)
		handler(w, r)
	}))
	t.Cleanup(srv.Close)
	old := braveOrigin
	braveOrigin = srv.URL
	t.Cleanup(func() { braveOrigin = old })

	dir, err := os.MkdirTemp("/tmp", "web") // a socket path must be short
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	sock := filepath.Join(dir, "kei.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	kei := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body struct{ Tool string }
		_ = json.NewDecoder(r.Body).Decode(&body)
		l.tools = append(l.tools, r.URL.Path+" "+body.Tool)
		io.WriteString(w, `{"schema":"kei.authorize-response/v1","decision":"`+decision+`","reason_code":"no_matching_policy"}`)
	})}
	go kei.Serve(ln)
	t.Cleanup(func() { kei.Close() })
	l.vars = map[string]string{"KEI_RUNTIME_SOCKET_PATH": sock, "BRAVE_SEARCH_API_KEY": placeholder}
	return l
}

func (l *live) cli(args ...string) (int, string, string) {
	return cli(l.vars, append([]string{"--source", "brave"}, args...)...)
}

func TestLiveSearch(t *testing.T) {
	l := newLive(t, "permit", func(w http.ResponseWriter, r *http.Request) {
		io.WriteString(w, `{"web":{"results":[
			{"title":"A &amp; <b>B</b>","url":"https://www.news.example/a?token=1","description":"One\u0007 <script>x()</script>two","page_age":"2026-12-07T08:00:00","extra":1},
			{"title":"No date","url":"javascript:alert(1)","description":"`+strings.Repeat("x", 900)+`","page_age":"yesterday"},
			{"title":"Third","url":"https://third.example"}]}}`)
	})
	code, out, errs := l.cli("search", "--query", "port avel & more", "--limit", "2")
	a := parse(t, out)
	if code != 0 || len(a.Items) != 2 {
		t.Fatalf("exit %d %s %s", code, out, errs)
	}
	if it := a.Items[0]; it.Title != "A & B" || it.Site != "news.example" || it.Date != "2026-12-07" || it.Snippet != "One two" {
		t.Errorf("%+v", it)
	}
	if it := a.Items[1]; it.Site != "" || it.Date != "" || len(it.Snippet) != 300 {
		t.Errorf("%+v", it)
	}
	if len(l.requests) != 1 || len(l.tools) != 1 || l.tools[0] != "/v1/authorize web.search" {
		t.Fatalf("%d requests, Kei saw %v", len(l.requests), l.tools)
	}
	r := l.requests[0]
	if r.Method != "GET" || r.URL.Path != "/res/v1/web/search" || r.Header.Get("X-Subscription-Token") != placeholder {
		t.Errorf("%s %s", r.Method, r.URL)
	}
	q := r.URL.Query()
	if q.Get("q") != "port avel & more" || q.Get("count") != "2" || q.Get("result_filter") != "web" || q.Get("text_decorations") != "false" {
		t.Errorf("query %v", q)
	}
	if strings.Contains(r.URL.String(), "openshell") || strings.Contains(out+errs, "openshell") {
		t.Error("the key's placeholder left its header")
	}
}

func TestLiveSearchNothingFound(t *testing.T) {
	for _, body := range []string{`{}`, `{"web":{}}`, `{"web":{"results":[]}}`} {
		l := newLive(t, "permit", func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, body) })
		if code, out, _ := l.cli("search", "--query", "a"); code != 0 || out != `{"items":[]}`+"\n" {
			t.Errorf("%s: exit %d %s", body, code, out)
		}
	}
}

// Every failure is one fixed code, and nothing of the provider's answer is
// printed. A redirect is not followed.
func TestLiveFailures(t *testing.T) {
	status := func(n int) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Location", "/elsewhere")
			w.WriteHeader(n)
			io.WriteString(w, "provider text")
		}
	}
	for _, tc := range []struct {
		name    string
		handler http.HandlerFunc
		want    string
	}{
		{"redirect", status(302), "http_302"},
		{"bad key", status(422), "http_422"},
		{"limit", status(429), "http_429"},
		{"down", status(503), "http_503"},
		{"not JSON", func(w http.ResponseWriter, r *http.Request) { io.WriteString(w, "provider text") }, "unavailable"},
		{"too large", func(w http.ResponseWriter, r *http.Request) {
			io.WriteString(w, `{"pad":"`+strings.Repeat("x", maxResponse)+`"}`)
		}, "unavailable"},
		{"too slow", func(w http.ResponseWriter, r *http.Request) { time.Sleep(300 * time.Millisecond) }, "unavailable"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if tc.name == "too slow" {
				old := requestTimeout
				requestTimeout = 50 * time.Millisecond
				t.Cleanup(func() { requestTimeout = old })
			}
			l := newLive(t, "permit", tc.handler)
			if code, out, errs := l.cli("search", "--query", "a"); code != 3 || out != "" || errs != `{"error":"search_`+tc.want+`"}`+"\n" {
				t.Errorf("exit %d %q %q", code, out, errs)
			}
			if len(l.requests) != 1 {
				t.Errorf("%d requests", len(l.requests))
			}
		})
	}
}

func TestKeiDecidesBeforeAnyRequest(t *testing.T) {
	l := newLive(t, "deny", func(http.ResponseWriter, *http.Request) {})
	if code, _, errs := l.cli("search", "--query", "a"); code != 4 || errs != `{"error":"kei_denied","kei_reason":"no_matching_policy"}`+"\n" {
		t.Errorf("exit %d %s", code, errs)
	}
	if len(l.requests) != 0 || len(l.tools) != 1 {
		t.Errorf("%d requests, Kei saw %v", len(l.requests), l.tools)
	}
}

// The CLI sends only a placeholder. A real key in the environment is refused,
// before Kei is asked, and never printed.
func TestSearchKeyMustBeAPlaceholder(t *testing.T) {
	for key, want := range map[string]string{"": "search_key_missing", "BSA-real-key": "search_key_forbidden"} {
		l := newLive(t, "permit", func(http.ResponseWriter, *http.Request) {})
		l.vars["BRAVE_SEARCH_API_KEY"] = key
		if code, out, errs := l.cli("search", "--query", "a"); code != 3 || out != "" || errs != `{"error":"`+want+`"}`+"\n" {
			t.Errorf("exit %d %q %q", code, out, errs)
		}
		if len(l.requests)+len(l.tools) != 0 {
			t.Errorf("%d requests, Kei saw %v", len(l.requests), l.tools)
		}
	}
}

func TestOrigin(t *testing.T) {
	if braveOrigin != "https://api.search.brave.com" {
		t.Error("the fixed host changed: change cmd/sandboxpolicy, openshell/providers and the docs with it")
	}
}
