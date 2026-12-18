package keiops

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connection"
	gmail "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/gmail/v1"
	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/gmail/v1/gmailops"
)

const (
	releasedToken = "released-provider-token-7c1e"
	plantedToken  = "planted-runtime-token-4b2d"
)

// fakeDaemon is a kei-proxy stand-in on a Unix socket. It records every
// request's path, auth headers and body, and answers from the handlers.
type fakeDaemon struct {
	mu        sync.Mutex
	requests  []recorded
	authorize func() (int, any)
	release   func() (int, any)
}

type recorded struct {
	Path, Authorization, Session string
	Body                         map[string]any
}

func (d *fakeDaemon) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	b, _ := io.ReadAll(r.Body)
	var body map[string]any
	_ = json.Unmarshal(b, &body)
	d.mu.Lock()
	d.requests = append(d.requests, recorded{r.URL.Path, r.Header.Get("Authorization"), r.Header.Get("X-Kei-Session"), body})
	d.mu.Unlock()
	var status int
	var answer any
	switch r.URL.Path {
	case "/v1/authorize":
		status, answer = d.authorize()
	case "/v1/credentials:release":
		status, answer = d.release()
	default:
		status, answer = 404, map[string]any{"error": map[string]string{"code": "not_found"}}
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(answer)
}

func allowAuthorize() (int, any) {
	return 200, map[string]any{"schema": "kei.authorize-response/v1", "decision": "allow"}
}

func allowRelease() (int, any) {
	return 200, map[string]any{
		"schema": "kei.credential-release-response/v1", "decision": "allow", "bundle_state": "fresh",
		"credential": map[string]any{"connector_id": "conn-1", "access_token": releasedToken, "account_model": "per_user"},
	}
}

// startDaemon serves d on a socket under a short /tmp dir (sun_path limit).
func startDaemon(t *testing.T, d *fakeDaemon) string {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "keiops")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(dir) })
	sock := filepath.Join(dir, "kei.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{Handler: d}
	go srv.Serve(ln)
	t.Cleanup(func() { srv.Close() })
	return sock
}

// provider is a fake Gmail; it records the Authorization header it got.
func provider(t *testing.T, gotAuth *string) *httptest.Server {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		*gotAuth = r.Header.Get("Authorization")
		w.Write([]byte(`{"messages":[{"id":"m1","thread_id":"t1"}]}`))
	}))
	t.Cleanup(srv.Close)
	return srv
}

func env(m map[string]string) func(string) (string, bool) {
	return func(k string) (string, bool) { v, ok := m[k]; return v, ok }
}

func newTestCaller(t *testing.T, vars map[string]string, baseURL string) (Caller, error) {
	t.Helper()
	return NewGmailCaller(env(vars), WithBaseURL(baseURL))
}

func listOnce(c Caller) (*gmail.ListMessagesResponse, error) {
	var out *gmail.ListMessagesResponse
	q := "x"
	err := c.Call(context.Background(), gmailops.OpListMessages, &gmail.ListMessagesRequest{UserId: "me", Q: &q}, func(conn connection.HTTP) error {
		var err error
		out, err = gmailops.New(conn).ListMessages(context.Background(), &gmail.ListMessagesRequest{UserId: "me", Q: &q})
		return err
	})
	return out, err
}

func wantKeiError(t *testing.T, err error, reason string, exit int) *Error {
	t.Helper()
	var ke *Error
	if !errors.As(err, &ke) {
		t.Fatalf("want *keiops.Error %s, got %T", reason, err)
	}
	if ke.Reason != reason || ke.Exit != exit {
		t.Fatalf("got %s/%d (%s), want %s/%d", ke.Reason, ke.Exit, ke.Detail, reason, exit)
	}
	for _, s := range []string{releasedToken, plantedToken} {
		if strings.Contains(err.Error(), s) || strings.Contains(ke.Detail, s) {
			t.Fatal("error text holds a credential")
		}
	}
	return ke
}

func TestRefusesRuntimeCredentialOrSessionInEnvironment(t *testing.T) {
	for _, k := range []string{"KEI_RUNTIME_TOKEN", "KEI_SESSION_ID"} {
		for _, v := range []string{plantedToken, ""} {
			vars := map[string]string{SocketPathEnv: "/tmp/x/kei.sock", GmailConnectorEnv: "conn-1", k: v}
			_, err := newTestCaller(t, vars, "")
			wantKeiError(t, err, "kei_env_forbidden", ExitUnavailable)
		}
	}
}

func TestRefusesMissingOrRelativeSocket(t *testing.T) {
	for _, vars := range []map[string]string{
		{GmailConnectorEnv: "conn-1"},
		{GmailConnectorEnv: "conn-1", SocketPathEnv: ""},
		{GmailConnectorEnv: "conn-1", SocketPathEnv: "rel/kei.sock"},
	} {
		_, err := newTestCaller(t, vars, "")
		wantKeiError(t, err, "kei_socket_missing", ExitUnavailable)
	}
}

func TestRefusesMissingOrInvalidConnectorID(t *testing.T) {
	for _, vars := range []map[string]string{
		{SocketPathEnv: "/tmp/x/kei.sock"},
		{SocketPathEnv: "/tmp/x/kei.sock", GmailConnectorEnv: ""},
		{SocketPathEnv: "/tmp/x/kei.sock", GmailConnectorEnv: "kei://connectors/c/f"},
		{SocketPathEnv: "/tmp/x/kei.sock", GmailConnectorEnv: "a b"},
	} {
		_, err := newTestCaller(t, vars, "")
		wantKeiError(t, err, "kei_connector_not_configured", ExitUnavailable)
	}
}

func TestAuthorizeReleaseThenCallTokenless(t *testing.T) {
	d := &fakeDaemon{authorize: allowAuthorize, release: allowRelease}
	sock := startDaemon(t, d)
	var gotAuth string
	p := provider(t, &gotAuth)
	c, err := newTestCaller(t, map[string]string{SocketPathEnv: sock, GmailConnectorEnv: "conn-1"}, p.URL)
	if err != nil {
		t.Fatal(err)
	}
	out, err := listOnce(c)
	if err != nil {
		t.Fatalf("call: %v", err)
	}
	if len(out.GetMessages()) != 1 || out.GetMessages()[0].GetId() != "m1" {
		t.Fatalf("messages: %v", out)
	}
	if gotAuth != "Bearer "+releasedToken {
		t.Fatal("provider did not get the released credential")
	}
	if len(d.requests) != 2 || d.requests[0].Path != "/v1/authorize" || d.requests[1].Path != "/v1/credentials:release" {
		t.Fatalf("daemon requests: %d", len(d.requests))
	}
	for _, r := range d.requests {
		if r.Authorization != "" || r.Session != "" {
			t.Fatalf("%s carried Authorization or X-Kei-Session: owner mode is tokenless", r.Path)
		}
	}
	a := d.requests[0].Body
	if a["schema"] != "kei.authorize-request/v1" || a["tool"] != GmailReadTool || a["resource"] != "users/me" {
		t.Fatalf("authorize body: %v", a)
	}
	for _, k := range []string{"user_id", "invoking_subject", "agent_id"} {
		if _, ok := a[k]; ok {
			t.Fatalf("authorize body names %s", k)
		}
	}
	// A permit that names the connector matches only when authorize names it too.
	target, _ := a["connector"].(map[string]any)
	if len(target) != 2 || target["connector_id"] != "conn-1" || target["capability"] != "gmail.messages.list" {
		t.Fatalf("authorize connector: %v", a["connector"])
	}
	r := d.requests[1].Body
	conn, _ := r["connector"].(map[string]any)
	if r["schema"] != "kei.credential-release-request/v1" || r["tool"] != GmailReadTool || r["resource"] != "users/me" ||
		conn["connector_id"] != "conn-1" || conn["capability"] != "gmail.messages.list" {
		t.Fatalf("release body: %v", r)
	}
}

func TestDenialsMapToFixedReasons(t *testing.T) {
	deny := func(code string) func() (int, any) {
		return func() (int, any) {
			return 200, map[string]any{"schema": "kei.authorize-response/v1", "decision": "deny", "reason_code": code, "reason": "provider said: secret text"}
		}
	}
	cases := []struct {
		name      string
		authorize func() (int, any)
		release   func() (int, any)
		reason    string
		exit      int
		detail    string
	}{
		{"policy deny", deny("tool_not_registered"), allowRelease, "kei_denied", ExitDenied, "tool_not_registered"},
		{"unsafe reason code", deny("Bad Code!"), allowRelease, "kei_denied", ExitDenied, "denied"},
		{"enrollment", func() (int, any) {
			return 200, map[string]any{"schema": "kei.authorize-response/v1", "decision": "deny", "reason_code": "enrollment_required", "enrollment": map[string]any{"url": "https://claim.example/once"}}
		}, allowRelease, "kei_enrollment_required", ExitUserAction, ""},
		{"connect", func() (int, any) {
			return 200, map[string]any{"schema": "kei.authorize-response/v1", "decision": "deny", "reason_code": "connect_required", "connect": map[string]any{"url": "https://connect.example/once"}}
		}, allowRelease, "kei_connect_required", ExitUserAction, ""},
		{"tokenless refused", func() (int, any) {
			return 401, map[string]any{"error": map[string]string{"code": "invalid_runtime_token", "message": "runtime authentication failed"}}
		}, allowRelease, "kei_denied", ExitDenied, "invalid_runtime_token"},
		{"owner subject missing", func() (int, any) {
			return 403, map[string]any{"error": map[string]string{"code": "owner_subject_unavailable"}}
		}, allowRelease, "kei_denied", ExitDenied, "owner_subject_unavailable"},
		{"release deny", allowAuthorize, func() (int, any) {
			return 200, map[string]any{"schema": "kei.credential-release-response/v1", "decision": "deny", "reason_code": "connector_not_named"}
		}, "kei_denied", ExitDenied, "connector_not_named"},
		{"release route missing", allowAuthorize, func() (int, any) {
			return 404, map[string]any{"error": map[string]string{"code": "not_found"}}
		}, "kei_denied", ExitDenied, "not_found"},
		{"malformed authorize", func() (int, any) { return 200, map[string]any{"decision": "allow"} }, allowRelease, "kei_unavailable", ExitUnavailable, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			d := &fakeDaemon{authorize: tc.authorize, release: tc.release}
			sock := startDaemon(t, d)
			var gotAuth string
			p := provider(t, &gotAuth)
			c, err := newTestCaller(t, map[string]string{SocketPathEnv: sock, GmailConnectorEnv: "conn-1"}, p.URL)
			if err != nil {
				t.Fatal(err)
			}
			called := false
			err = c.Call(context.Background(), gmailops.OpListMessages, &gmail.ListMessagesRequest{UserId: "me"}, func(connection.HTTP) error {
				called = true
				return nil
			})
			ke := wantKeiError(t, err, tc.reason, tc.exit)
			if tc.detail != "" && ke.Detail != tc.detail {
				t.Fatalf("detail %q, want %q", ke.Detail, tc.detail)
			}
			if strings.Contains(err.Error(), "secret text") || strings.Contains(err.Error(), "example") {
				t.Fatal("error text holds daemon or provider text")
			}
			if called || gotAuth != "" {
				t.Fatal("the provider call ran after a refusal")
			}
		})
	}
}

func TestDaemonDownIsUnavailable(t *testing.T) {
	dir, _ := os.MkdirTemp("/tmp", "keiops")
	defer os.RemoveAll(dir)
	c, err := newTestCaller(t, map[string]string{SocketPathEnv: filepath.Join(dir, "none.sock"), GmailConnectorEnv: "conn-1"}, "")
	if err != nil {
		t.Fatal(err)
	}
	_, err = listOnce(c)
	wantKeiError(t, err, "kei_unavailable", ExitUnavailable)
}

func TestProviderErrorPassesThroughUnchanged(t *testing.T) {
	d := &fakeDaemon{authorize: allowAuthorize, release: allowRelease}
	sock := startDaemon(t, d)
	c, err := newTestCaller(t, map[string]string{SocketPathEnv: sock, GmailConnectorEnv: "conn-1"}, "https://gmail.googleapis.com")
	if err != nil {
		t.Fatal(err)
	}
	sentinel := errors.New("not found")
	err = c.Call(context.Background(), gmailops.OpGetMessage, &gmail.GetMessageRequest{UserId: "me", MessageId: "m1"}, func(connection.HTTP) error { return sentinel })
	if !errors.Is(err, sentinel) {
		t.Fatalf("want the callback's error, got %v", err)
	}
	var ke *Error
	if errors.As(err, &ke) {
		t.Fatal("a provider error is not a Kei refusal")
	}
}
