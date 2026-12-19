package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connection"
	contracts "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/contracts/v1"
	"github.com/HaikeiLabs/pi-agent-template/internal/keiops"
	"google.golang.org/protobuf/proto"
)

const releasedTok = "released-tok-91ad"

// fakeCaller stands in for keiops: it records the operations authorized and
// hands fn a connection to a fake Gmail holding a "released" credential.
type fakeCaller struct {
	srv *httptest.Server
	ops []string
	err error
}

func (f *fakeCaller) Call(_ context.Context, op connection.Op, _ proto.Message, fn func(connection.HTTP) error) error {
	f.ops = append(f.ops, op.ID)
	if f.err != nil {
		return f.err
	}
	conn, err := connection.NewHTTP(f.srv.URL, &contracts.Connection{Name: "user_oauth", Kind: contracts.ConnectionKind_CONNECTION_KIND_HTTP_BEARER}, releasedTok, f.srv.Client())
	if err != nil {
		return err
	}
	return fn(conn)
}

func withCaller(t *testing.T, c keiops.Caller, cerr error) {
	t.Helper()
	old := newGmailCaller
	newGmailCaller = func(func(string) (string, bool)) (keiops.Caller, error) { return c, cerr }
	t.Cleanup(func() { newGmailCaller = old })
}

type fakeGmail struct {
	paths   []string
	queries []string
}

func (g *fakeGmail) server(t *testing.T, from, subject, html string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		g.paths = append(g.paths, r.URL.Path)
		g.queries = append(g.queries, r.URL.RawQuery)
		if r.Header.Get("Authorization") != "Bearer "+releasedTok {
			w.WriteHeader(401)
			return
		}
		switch r.URL.Path {
		case "/gmail/v1/users/me/messages":
			w.Write([]byte(`{"messages":[{"id":"m1","threadId":"t1"}]}`))
		case "/gmail/v1/users/me/messages/m1":
			body := base64.URLEncoding.EncodeToString([]byte(html))
			hdrs, _ := json.Marshal([]map[string]string{{"name": "From", "value": from}, {"name": "Subject", "value": subject}})
			w.Write([]byte(`{"id":"m1","snippet":"Hello world","internalDate":"1767225600000","payload":{"mimeType":"text/html","headers":` + string(hdrs) + `,"body":{"data":"` + body + `"}}}`))
		default:
			w.WriteHeader(404)
		}
	}))
	t.Cleanup(srv.Close)
	return srv
}

func TestGmailSearchAndGetThroughKei(t *testing.T) {
	g := &fakeGmail{}
	f := &fakeCaller{srv: g.server(t, "Ada Example <ada@example.com>", "Re: pitch &amp; plan", "<p>Hello <b>world</b></p>")}
	withCaller(t, f, nil)
	code, out, errs := runCLI(t, nil, "--source", "gmail", "search", "--query", "hello", "--limit", "5")
	if code != 0 {
		t.Fatalf("exit %d %s", code, errs)
	}
	it := parseItems(t, out)
	if len(it) != 1 || it[0].From != "Ada Example <ada@example.com>" || it[0].Subject != "Re: pitch & plan" || it[0].Body != "" {
		t.Fatalf("items %s", out)
	}
	if strings.Join(f.ops, ",") != "gmail.messages.list,gmail.messages.get" {
		t.Fatalf("operations authorized: %v", f.ops)
	}
	if g.paths[0] != "/gmail/v1/users/me/messages" || !strings.Contains(g.queries[0], "newer_than%3A7d") || !strings.Contains(g.queries[0], "max_results=5") {
		t.Fatalf("list request %s?%s", g.paths[0], g.queries[0])
	}
	if !strings.Contains(g.queries[1], "format=metadata") {
		t.Fatalf("search fetch must be metadata only: %s", g.queries[1])
	}
	if strings.Contains(out+errs, releasedTok) {
		t.Fatal("credential printed")
	}

	f.ops = nil
	code, out, _ = runCLI(t, nil, "--source", "gmail", "get", "--id", "m1")
	var r struct{ Item item }
	json.Unmarshal([]byte(out), &r)
	if code != 0 || r.Item.Body != "Hello world" || r.Item.Date != "2026-01-01T00:00:00Z" {
		t.Fatalf("get: %d %s", code, out)
	}
	if strings.Join(f.ops, ",") != "gmail.messages.get" || !strings.Contains(g.queries[len(g.queries)-1], "format=full") {
		t.Fatalf("get ops %v query %s", f.ops, g.queries[len(g.queries)-1])
	}
}

// The newest messages come from the inbox only (so not from spam, trash or the
// archive), with the same two read operations as a search.
func TestGmailSearchWithoutQuery(t *testing.T) {
	var list []string
	body := `{"messages":[{"id":"m1"}]}`
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet {
			t.Errorf("%s %s", r.Method, r.URL)
		}
		if r.URL.Path == "/gmail/v1/users/me/messages" {
			list = append(list, r.URL.Query().Get("q"))
			w.Write([]byte(body))
			return
		}
		w.Write([]byte(`{"id":"` + strings.TrimPrefix(r.URL.Path, "/gmail/v1/users/me/messages/") + `","internalDate":"1767225600000"}`))
	}))
	defer srv.Close()
	f := &fakeCaller{srv: srv}
	withCaller(t, f, nil)
	search := func(args ...string) string {
		t.Helper()
		code, out, errs := runCLI(t, nil, append([]string{"--source", "gmail", "search"}, args...)...)
		if code != 0 {
			t.Fatalf("exit %d %s", code, errs)
		}
		return out
	}
	if out := search(); len(parseItems(t, out)) != 1 || more(t, out) {
		t.Errorf("one message: %s", out)
	}
	if got := strings.Join(f.ops, ","); got != "gmail.messages.list,gmail.messages.get" {
		t.Errorf("operations authorized: %s", got)
	}
	search("--since-days", "1")
	search("--query", "hello")
	if got := strings.Join(list, "|"); got != "in:inbox newer_than:7d|in:inbox newer_than:1d|hello newer_than:7d" {
		t.Errorf("Gmail queries %s", got)
	}
	// Gmail has another page, or sent more ids than asked for.
	body = `{"messages":[{"id":"m1"}],"nextPageToken":"p2"}`
	if out := search(); !more(t, out) {
		t.Errorf("next page: %s", out)
	}
	body = `{"messages":[{"id":"m1"},{"id":"m2"}]}`
	if out := search("--limit", "1"); len(parseItems(t, out)) != 1 || !more(t, out) {
		t.Errorf("more ids than the limit: %s", out)
	}
	body = `{"resultSizeEstimate":0}`
	if out := search(); strings.TrimSpace(out) != `{"items":[],"more":false}` {
		t.Errorf("empty inbox: %s", out)
	}
}

func TestGmailProviderFailures(t *testing.T) {
	g := &fakeGmail{}
	f := &fakeCaller{srv: g.server(t, "a", "b", "c")}
	withCaller(t, f, nil)
	oldWait := retryWait
	retryWait = time.Millisecond
	t.Cleanup(func() { retryWait = oldWait })
	code, _, errs := runCLI(t, nil, "--source", "gmail", "get", "--id", "nope")
	if code != 3 || strings.TrimSpace(errs) != `{"error":"not_found"}` {
		t.Fatalf("404: %d %s", code, errs)
	}
	for _, tc := range []struct {
		status     int
		body, want string
	}{
		{500, "provider secret text", `{"error":"gmail_http_500"}`},
		{403, `{"error":{"message":"provider secret text","details":[{"reason":"SERVICE_DISABLED"}]}}`, `{"error":"gmail_http_403","google_reason":"service_disabled"}`},
		{403, `{"error":{"errors":[{"reason":"insufficientPermissions","message":"provider secret text"}]}}`, `{"error":"gmail_http_403","google_reason":"scope_insufficient"}`},
		{401, `{"error":{"errors":[{"reason":"provider secret text"}]}}`, `{"error":"gmail_http_401"}`},
	} {
		bad := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.WriteHeader(tc.status)
			w.Write([]byte(tc.body))
		}))
		withCaller(t, &fakeCaller{srv: bad}, nil)
		for _, args := range [][]string{{"search", "--query", "x"}, {"get", "--id", "abc"}} {
			code, out, errs := runCLI(t, nil, append([]string{"--source", "gmail"}, args...)...)
			if code != 3 || out != "" || strings.TrimSpace(errs) != tc.want {
				t.Errorf("%d %v: %d %q %s", tc.status, args, code, out, errs)
			}
		}
		bad.Close()
	}
}

// One retry for a timeout, 429 or 5xx, once for the whole command. Every other
// failure is final, and a retry is not authorized or released again.
func TestGmailRetriesOnce(t *testing.T) {
	oldWait, oldAttempt := retryWait, attemptTimeout
	retryWait, attemptTimeout = time.Millisecond, 100*time.Millisecond
	t.Cleanup(func() { retryWait, attemptTimeout = oldWait, oldAttempt })
	const slow = -1
	for _, tc := range []struct {
		name    string
		answers []int // one per request; 200 after the last
		args    string
		want    string // the error, or "" for success
		calls   int
	}{
		{"list 503", []int{503}, "search", "", 4},
		{"list 429", []int{429}, "search", "", 4},
		{"list times out", []int{slow}, "search", "", 4},
		{"list 500 twice", []int{500, 500}, "search", `{"error":"gmail_http_500"}`, 2},
		{"list 429 twice", []int{429, 429}, "search", `{"error":"gmail_http_429"}`, 2},
		{"one message 502", []int{200, 502}, "search", "", 4},
		{"two messages 502: one retry in all", []int{200, 502, 200, 502}, "search", `{"error":"gmail_http_502"}`, 4},
		{"get 504", []int{504}, "get --id m1", "", 2},
		{"get times out", []int{slow}, "get --id m1", "", 2},
		{"get 503 then 403", []int{503, 403}, "get --id m1", `{"error":"gmail_http_403"}`, 2},
		{"get 401", []int{401}, "get --id m1", `{"error":"gmail_http_401"}`, 1},
		{"get 403", []int{403}, "get --id m1", `{"error":"gmail_http_403"}`, 1},
		{"get 404", []int{404}, "get --id m1", `{"error":"not_found"}`, 1},
		{"get 400", []int{400}, "get --id m1", `{"error":"gmail_http_400"}`, 1},
		// The second request only asks for Google's reason, it is not a retry.
		{"list 401", []int{401, 401}, "search", `{"error":"gmail_http_401"}`, 2},
		{"list 403", []int{403, 403}, "search", `{"error":"gmail_http_403"}`, 2},
		{"list 403, then fine", []int{403}, "search", `{"error":"gmail_http_403"}`, 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var calls atomic.Int32
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				status := 200
				if n := int(calls.Add(1)); n <= len(tc.answers) {
					status = tc.answers[n-1]
				}
				switch {
				case status == slow:
					<-r.Context().Done()
				case status != 200:
					w.WriteHeader(status)
				case r.URL.Path == "/gmail/v1/users/me/messages":
					w.Write([]byte(`{"messages":[{"id":"m1"},{"id":"m2"}]}`))
				default:
					w.Write([]byte(`{"id":"m1","internalDate":"1767225600000"}`))
				}
			}))
			defer srv.Close()
			f := &fakeCaller{srv: srv}
			withCaller(t, f, nil)
			code, out, errs := runCLI(t, nil, append([]string{"--source", "gmail"}, strings.Fields(tc.args)...)...)
			if strings.TrimSpace(errs) != tc.want || (code == 0) != (tc.want == "") {
				t.Errorf("exit %d %s%s", code, out, errs)
			}
			if code == 0 && tc.args == "search" && (len(parseItems(t, out)) != 2 || len(f.ops) != 3) {
				t.Errorf("%d operations authorized: %s", len(f.ops), out)
			}
			if n := int(calls.Load()); n != tc.calls {
				t.Errorf("%d requests to Gmail, want %d", n, tc.calls)
			}
		})
	}
}

func TestGmailKeiRefusalsExitWithFixedReasons(t *testing.T) {
	cases := []struct {
		err  error
		code int
		want string
	}{
		{&keiops.Error{Reason: "kei_denied", Exit: 4, Detail: "tool_not_registered"}, 4, `{"error":"kei_denied","kei_reason":"tool_not_registered"}`},
		{&keiops.Error{Reason: "kei_enrollment_required", Exit: 5}, 5, `{"error":"kei_enrollment_required"}`},
		{&keiops.Error{Reason: "kei_connect_required", Exit: 5}, 5, `{"error":"kei_connect_required"}`},
		{&keiops.Error{Reason: "kei_unavailable", Exit: 3, Detail: "proxy_unavailable"}, 3, `{"error":"kei_unavailable","kei_reason":"proxy_unavailable"}`},
	}
	g := &fakeGmail{}
	srv := g.server(t, "a", "b", "c")
	for _, tc := range cases {
		f := &fakeCaller{srv: srv, err: tc.err}
		withCaller(t, f, nil)
		for _, args := range [][]string{{"search", "--query", "x"}, {"get", "--id", "m1"}} {
			code, out, errs := runCLI(t, nil, append([]string{"--source", "gmail"}, args...)...)
			if code != tc.code || out != "" || strings.TrimSpace(errs) != tc.want {
				t.Fatalf("%v %v: %d %q %s", tc.err, args, code, out, errs)
			}
		}
	}
	if len(g.paths) != 0 {
		t.Fatal("Gmail was called after a refusal")
	}
}

// The real keiops constructor runs when no fake is installed: a runtime
// credential in the environment refuses before anything is contacted, and
// GMAIL_ACCESS_TOKEN is ignored (no token path remains).
func TestGmailRealCallerRefusesRuntimeCredential(t *testing.T) {
	env := map[string]string{"KEI_RUNTIME_TOKEN": "planted-777", "KEI_RUNTIME_SOCKET_PATH": "/tmp/x.sock", "KEI_GMAIL_CONNECTOR_ID": "conn-1", "GMAIL_ACCESS_TOKEN": "gmail-planted-888"}
	code, out, errs := runCLI(t, env, "--source", "gmail", "search", "--query", "x")
	if code != 3 || out != "" || strings.TrimSpace(errs) != `{"error":"kei_env_forbidden","kei_reason":"KEI_RUNTIME_TOKEN"}` {
		t.Fatalf("%d %q %s", code, out, errs)
	}
	if strings.Contains(errs, "planted") {
		t.Fatal("value printed")
	}
	env = map[string]string{"GMAIL_ACCESS_TOKEN": "gmail-planted-888"}
	code, _, errs = runCLI(t, env, "--source", "gmail", "get", "--id", "m1")
	if code != 3 || strings.TrimSpace(errs) != `{"error":"kei_socket_missing"}` {
		t.Fatalf("token-only env: %d %s", code, errs)
	}
}
