package main

// The pinned kei-proxy release, run by the real kei-proxy-launch with a
// made-up OpenShell placeholder against a loopback control plane. Never real
// Kei; temporary HOME and state dirs.

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/HaikeiLabs/pi-agent-template/internal/keiops"
)

// keiProxyPin is the version the image pins (images/agent/Containerfile).
func keiProxyPin(t *testing.T) string {
	t.Helper()
	cf, err := os.ReadFile("../../images/agent/Containerfile")
	if err != nil {
		t.Fatal(err)
	}
	m := regexp.MustCompile(`(?m)^ARG KEI_PROXY_VERSION=(.+)$`).FindSubmatch(cf)
	if m == nil {
		t.Fatal("no KEI_PROXY_VERSION in the Containerfile")
	}
	return string(m[1])
}

// The image as pinned has provider mode on.
func TestPinnedKeiProxySupportsTheProvider(t *testing.T) {
	if v := keiProxyPin(t); !providerSupported(v, firstProviderRelease) {
		t.Fatalf("pinned kei-proxy %s is older than %q: the image would stop with provider_unsupported", v, firstProviderRelease)
	}
}

// pinnedKeiProxy is the pinned kei-proxy: the published binary named by
// KEI_PROXY_RELEASE_BIN, or one built from the release tag in a
// kei-connector-runtime checkout (private), as the image does. Skipped with
// neither.
func pinnedKeiProxy(t *testing.T) string {
	t.Helper()
	if runtime.GOOS == "windows" {
		t.Skip()
	}
	pin := keiProxyPin(t)
	bin := os.Getenv("KEI_PROXY_RELEASE_BIN")
	if bin == "" {
		bin = buildKeiProxy(t, pin)
	}
	cmd := exec.Command(bin, "--version")
	cmd.Env = []string{"HOME=" + t.TempDir(), "PATH=/usr/bin:/bin"}
	out, err := cmd.CombinedOutput()
	if err != nil || strings.TrimSpace(string(out)) != "kei-proxy "+pin {
		t.Fatalf("%s --version: %v %q, want kei-proxy %s", bin, err, out, pin)
	}
	return bin
}

func buildKeiProxy(t *testing.T, version string) string {
	t.Helper()
	repo := os.Getenv("KEI_CONNECTOR_RUNTIME")
	if repo == "" {
		home, _ := os.UserHomeDir()
		repo = filepath.Join(home, "code", "haikei", "kei-connector-runtime")
	}
	tag := "proxy-v" + version
	if err := exec.Command("git", "-C", repo, "rev-parse", "-q", "--verify", tag+"^{commit}").Run(); err != nil {
		t.Skipf("no %s in %s; set KEI_PROXY_RELEASE_BIN or KEI_CONNECTOR_RUNTIME", tag, repo)
	}
	dir := t.TempDir()
	tarball := filepath.Join(dir, "src.tar")
	src := filepath.Join(dir, "src")
	if err := os.Mkdir(src, 0o755); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{
		{"git", "-C", repo, "archive", "--format=tar", "-o", tarball, tag},
		{"tar", "-x", "-f", tarball, "-C", src},
	} {
		if out, err := exec.Command(args[0], args[1:]...).CombinedOutput(); err != nil {
			t.Fatalf("%v: %v\n%s", args, err, out)
		}
	}
	bin := filepath.Join(dir, "kei-proxy")
	cmd := exec.Command("go", "build", "-trimpath", "-tags", "netgo", "-ldflags", "-X main.version="+version, "-o", bin, "./cmd/kei-proxy")
	cmd.Dir = src
	cmd.Env = append(os.Environ(), "GOWORK=off", "GOFLAGS=-mod=readonly", "CGO_ENABLED=0")
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("go build %s: %v\n%s", tag, err, out)
	}
	return bin
}

type cpRequest struct{ method, path, auth, rest string }

// loopbackCP is a stand-in Kei control plane on 127.0.0.1 that records every
// request.
type loopbackCP struct {
	*httptest.Server
	mu   sync.Mutex
	reqs []cpRequest
}

func newLoopbackCP(t *testing.T) *loopbackCP {
	cp := &loopbackCP{}
	bundle := testBundle() // one version, one digest: a new one would be a replay
	cp.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		h := r.Header.Clone()
		h.Del("Authorization")
		cp.mu.Lock()
		cp.reqs = append(cp.reqs, cpRequest{r.Method, r.URL.Path, r.Header.Get("Authorization"), fmt.Sprint(r.RequestURI, h, string(body))})
		cp.mu.Unlock()
		switch r.Method + " " + r.URL.Path {
		case "GET /api/v1/runtime/whoami":
			fmt.Fprint(w, `{"id":"inst-fixture-0001","org_id":"org-fixture-0001","workspace_id":"ws-fixture-0001","agent_id":"00000000-0000-4000-8000-000000000002","platform":"cli","status":"active","binding_status":"verified"}`)
		case "POST /api/v1/runtime:heartbeat":
			w.WriteHeader(http.StatusNoContent)
		case "GET /api/v1/runtime/policy-bundles/current":
			b := bundle
			w.Header().Set("Content-Type", "application/vnd.kei.policy-bundle.v2+json")
			w.Header().Set("ETag", fmt.Sprintf(`"sha256:%x"`, sha256.Sum256(b)))
			w.Header().Set("Kei-Policy-Bundle-Version", "1")
			_, _ = w.Write(b)
		case "POST /api/v1/connectorCredentials:resolve":
			fmt.Fprint(w, `{"credentials":[],"failures":[]}`)
		case "PUT /api/v1/runtime/tools":
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("X-Kei-Tool-Manifest-Schema", "kei.tool-manifest/v3")
			w.Header().Set("X-Kei-Supported-Tool-Manifest-Schemas", "kei.tool-manifest/v3")
			fmt.Fprint(w, `{"added":1,"updated":0,"removed":0,"unchanged":0}`)
		default:
			http.NotFound(w, r)
		}
	}))
	t.Cleanup(cp.Close)
	return cp
}

// gmailManifest is one Gmail read tool, as policy/kei-tools.json has it.
const gmailManifest = `{"schema":"kei.tool-manifest/v3","tools":[{"name":"inbox.gmail_read","service":"gmail","source":"pi_agent_template","operation_class":"read","route":{"harness_executor":{"executor":"pi-agent-template","registration":"inbox.gmail_read"}},"description":"Read-only Gmail","enabled":true}]}`

// testBundle is a minimal unsigned v2 policy bundle for the fixture
// installation: the Gmail tool with no policy (so its calls are denied), the
// web search tool with a permit for the owner's group, the owner as subject.
func testBundle() []byte {
	now := time.Now().UTC()
	b, _ := json.Marshal(map[string]any{
		"schema": "kei.policy-bundle/v2", "bundle_id": "pi-agent-template-test", "bundle_version": 1, "policy_revision": 1, "issuer": "kei-policy-catalog",
		"audience":  map[string]any{"installation_id": "inst-fixture-0001", "org_id": "org-fixture-0001", "workspace_id": "ws-fixture-0001"},
		"issued_at": now.Format(time.RFC3339Nano), "not_after": now.Add(time.Hour).Format(time.RFC3339Nano),
		"refresh":            map[string]any{"poll_interval_seconds": 60, "stale_after_seconds": 300},
		"subject_resolution": map[string]any{"mode": "bundle", "max_cache_seconds": 0},
		"subject":            map[string]any{"user_id": "u-owner", "email": "owner@example.test", "groups": []string{"members"}},
		"policy_set": map[string]any{
			"schema": "kei.policy-set/v2", "org_id": "org-fixture-0001", "workspace_id": "ws-fixture-0001", "match_semantics": "kei.match/v2",
			"evaluation": map[string]any{"precedence": []string{"priority_desc", "deny_before_permit", "policy_id_asc"}, "checks": "per_capability_first_match_and", "default": "deny"},
			"tools": []any{map[string]any{
				"name": "inbox.gmail_read", "source": "pi_agent_template", "operation_class": "read",
				"route": map[string]any{"harness_executor": map[string]any{"executor": "pi-agent-template", "registration": "inbox.gmail_read"}},
			}, map[string]any{
				"name": "web.search", "source": "pi_agent_template", "operation_class": "read",
				"route": map[string]any{"harness_executor": map[string]any{"executor": "pi-agent-template", "registration": "web.search"}},
			}},
			"checks": []any{}, "tool_policies": []any{map[string]any{
				"policy_id": "p-web", "name": "web search", "effect": "permit", "priority": 100,
				"scope":    map[string]any{"org_id": "org-fixture-0001", "workspace_id": "ws-fixture-0001", "agent_id": nil},
				"selector": map[string]any{"source_principal": "group:members", "tool": "web.search"},
			}},
			"harness_match_semantics": "kei.harness-match/v1", "harness_policies": []any{},
		},
		"agent_connector_bindings": []any{},
		"identities":               []any{},
	})
	return b
}

func (cp *loopbackCP) seen() []cpRequest {
	cp.mu.Lock()
	defer cp.mu.Unlock()
	return append([]cpRequest(nil), cp.reqs...)
}

func (cp *loopbackCP) saw(method, path string) bool {
	for _, r := range cp.seen() {
		if r.method == method && r.path == path {
			return true
		}
	}
	return false
}

// launcherEnv is the launcher's whole environment, as run-task builds it, in
// fresh HOME and state dirs; the socket path stays short for macOS.
func launcherEnv(t *testing.T, bin, cpURL string, extra ...string) (env []string, sock, state string) {
	t.Helper()
	base, err := os.MkdirTemp("/tmp", "kp")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(base) })
	home, state := filepath.Join(base, "home"), filepath.Join(base, "kei")
	for _, d := range []string{home, state} {
		if err := os.Mkdir(d, 0o700); err != nil {
			t.Fatal(err)
		}
	}
	sock = filepath.Join(state, "kei.sock")
	return append([]string{
		"PATH=/usr/bin:/bin",
		"HOME=" + home,
		"TMPDIR=" + base,
		"KEI_PROXY_BIN=" + bin,
		"KEI_RUNTIME_CONTROL_PLANE_URL=" + cpURL,
		"KEI_RUNTIME_SOCKET_PATH=" + sock,
		"KEI_RUNTIME_STATE_DIR=" + state,
		"KEI_PROXY_LISTEN_ADDR=127.0.0.1:0",
		"KEI_TOKENLESS_OWNER_SESSION=true",
		"KEI_CREDENTIAL_RELEASE=identity",
		"KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=false",
	}, extra...), sock, state
}

func launcherPath(t *testing.T) string {
	p, err := filepath.Abs("../../images/agent/kei-proxy-launch")
	if err != nil {
		t.Fatal(err)
	}
	return p
}

// socketClient talks HTTP to the kei-proxy socket.
func socketClient(sock string) *http.Client {
	return &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, "unix", sock)
		},
	}}
}

// Provider mode: the launcher registers the tools (runtime bootstrap) and
// starts serve with the placeholder. Every control-plane request carries it
// in Authorization and nowhere else; the socket serves run-task's and the
// tools' tokenless calls and refuses the token-only routes.
func TestPinnedKeiProxyWithAPlaceholder(t *testing.T) {
	bin := pinnedKeiProxy(t)
	for _, ph := range []string{
		"openshell:resolve:env:v7_KEI_RUNTIME_TOKEN",
		"openshell:resolve:env:s" + strings.Repeat("0123456789abcdef", 4) + "_KEI_RUNTIME_TOKEN",
	} {
		t.Run(ph[:24], func(t *testing.T) {
			cp := newLoopbackCP(t)
			manifest := filepath.Join(t.TempDir(), "kei-tools.json")
			if err := os.WriteFile(manifest, []byte(gmailManifest), 0o644); err != nil {
				t.Fatal(err)
			}
			env, sock, state := launcherEnv(t, bin, cp.URL,
				"KEI_CREDENTIAL_SOURCE=provider", "KEI_RUNTIME_TOKEN_SOURCE=openshell", "KEI_RUNTIME_TOKEN="+ph,
				"KEI_TOOL_MANIFEST="+manifest)
			cmd := exec.Command("/bin/sh", launcherPath(t), "serve")
			cmd.Env = env
			var stderr bytes.Buffer
			cmd.Stdout, cmd.Stderr = &stderr, &stderr
			if err := cmd.Start(); err != nil {
				t.Fatal(err)
			}
			done := make(chan struct{})
			var waitErr error
			go func() { waitErr = cmd.Wait(); close(done) }()
			t.Cleanup(func() {
				_ = cmd.Process.Signal(syscall.SIGTERM)
				select {
				case <-done:
				case <-time.After(10 * time.Second):
					_ = cmd.Process.Kill()
					<-done
				}
			})

			c := socketClient(sock)
			deadline := time.Now().Add(30 * time.Second)
			for {
				// Ready as run-task's waitReady sees it: the socket answers.
				// (/healthz wants a model profile this stand-in has not got.)
				if resp, err := c.Get("http://unix/healthz"); err == nil {
					resp.Body.Close()
					break
				}
				select {
				case <-done:
					t.Fatalf("the launcher exited (%v) before serve answered:\n%s", waitErr, stderr.String())
				default:
				}
				if time.Now().After(deadline) {
					t.Fatalf("serve never answered on its socket:\n%s", stderr.String())
				}
				time.Sleep(100 * time.Millisecond)
			}

			// Bootstrap registered the tools with the placeholder.
			if !cp.saw("GET", "/api/v1/runtime/whoami") || !cp.saw("PUT", "/api/v1/runtime/tools") {
				t.Fatalf("control plane saw %v", cp.seen())
			}
			do := func(method, path, body string) (int, string) {
				req, _ := http.NewRequest(method, "http://unix"+path, strings.NewReader(body))
				resp, err := c.Do(req)
				if err != nil {
					t.Fatalf("%s %s: %v", method, path, err)
				}
				defer resp.Body.Close()
				b, _ := io.ReadAll(io.LimitReader(resp.Body, 4<<10))
				return resp.StatusCode, string(b)
			}
			// The calls this template makes on the socket (keiops, the
			// kei-lime-pi owner mode) are served without a token, as the
			// owner, once the owner session is up (after the bundle loads):
			// authorize gets a policy decision (deny: the bundle has no
			// policy), release reaches its request check.
			var code int
			var body string
			for end := time.Now().Add(10 * time.Second); ; time.Sleep(100 * time.Millisecond) {
				code, body = do("POST", "/v1/authorize", `{"schema":"kei.authorize-request/v1","tool":"inbox.gmail_read"}`)
				if code == http.StatusOK || time.Now().After(end) {
					break
				}
			}
			if code != http.StatusOK || !strings.Contains(body, `"decision":"deny"`) {
				t.Fatalf("tokenless authorize = %d %s, want the owner's policy decision", code, body)
			}
			// A permit for the tool alone, without a connector, is enough for
			// the web tool's call.
			lookup := func(k string) (string, bool) { return sock, k == keiops.SocketPathEnv }
			if err := keiops.AuthorizeTool(context.Background(), lookup, "web.search"); err != nil {
				t.Fatalf("web.search with a permit for the owner's group: %v", err)
			}
			if err := keiops.AuthorizeTool(context.Background(), lookup, "web.other"); err == nil {
				t.Fatal("a tool without a permit was allowed")
			}
			if code, body = do("POST", "/v1/credentials:release", `{}`); code != http.StatusBadRequest || !strings.Contains(body, "invalid_request") {
				t.Fatalf("tokenless credentials:release = %d %s, want it served (and the empty request refused)", code, body)
			}
			// Token-only routes, which the template does not use, answer 401.
			for _, r := range []struct{ method, path string }{
				{"GET", "/v1/model-config"}, {"GET", "/v1/models"}, {"GET", "/v1/session"}, {"POST", "/v1/tools:register"},
			} {
				if code, _ := do(r.method, r.path, `{}`); code != http.StatusUnauthorized {
					t.Errorf("socket %s %s = %d, want 401", r.method, r.path, code)
				}
			}

			_ = cmd.Process.Signal(syscall.SIGTERM)
			select {
			case <-done:
			case <-time.After(10 * time.Second):
				t.Fatal("serve did not stop on SIGTERM")
			}
			reqs := cp.seen()
			if len(reqs) == 0 {
				t.Fatal("no control-plane request")
			}
			for _, r := range reqs {
				if r.auth != "Bearer "+ph {
					t.Errorf("%s %s Authorization = %q, want the placeholder", r.method, r.path, r.auth)
				}
				if strings.Contains(r.rest, "openshell:resolve") {
					t.Errorf("%s %s carries the placeholder outside Authorization", r.method, r.path)
				}
			}
			for _, f := range dirFiles(t, state) {
				if b, _ := os.ReadFile(f); bytes.Contains(b, []byte("openshell:resolve")) {
					t.Errorf("%s holds the placeholder", f)
				}
			}
			if strings.Contains(stderr.String(), "openshell:resolve") {
				t.Errorf("the placeholder was logged:\n%s", stderr.String())
			}
		})
	}
}

// With KEI_RUNTIME_TOKEN_SOURCE=openshell, kei-proxy refuses a real
// token before any request. File mode's launcher unsets the variable, so the
// mounted token still works when the driver passed it.
func TestPinnedKeiProxyTokenSource(t *testing.T) {
	bin := pinnedKeiProxy(t)

	cp := newLoopbackCP(t)
	env, _, _ := launcherEnv(t, bin, cp.URL, "KEI_RUNTIME_TOKEN_SOURCE=openshell", "KEI_RUNTIME_TOKEN="+dummyToken)
	cmd := exec.Command(bin, "runtime", "bootstrap")
	cmd.Env = env
	out, err := cmd.CombinedOutput()
	if err == nil || !strings.Contains(string(out), "KEI_RUNTIME_TOKEN_SOURCE") {
		t.Fatalf("a real token with the openshell source: %v\n%s", err, out)
	}
	if strings.Contains(string(out), dummyToken) {
		t.Fatal("the refusal printed the token")
	}
	if n := len(cp.seen()); n != 0 {
		t.Fatalf("%d requests sent before the refusal", n)
	}

	cp = newLoopbackCP(t)
	cred := filepath.Join(t.TempDir(), "credential")
	if err := os.WriteFile(cred, []byte(dummyToken+"\n"), 0o400); err != nil {
		t.Fatal(err)
	}
	// The launcher's model-profile command is the shortest file-mode run
	// that reaches the control plane (the stand-in has no profile: 404).
	env, _, _ = launcherEnv(t, bin, cp.URL,
		"KEI_CREDENTIAL_SOURCE=file", "KEI_CREDENTIAL_FILE="+cred, "KEI_RUNTIME_TOKEN_SOURCE=openshell")
	cmd = exec.Command("/bin/sh", launcherPath(t), "model-profile")
	cmd.Env = env
	out, _ = cmd.CombinedOutput()
	if strings.Contains(string(out), "KEI_RUNTIME_TOKEN_SOURCE") {
		t.Fatalf("file mode kept the openshell source:\n%s", out)
	}
	reqs := cp.seen()
	if len(reqs) == 0 {
		t.Fatalf("file mode sent nothing:\n%s", out)
	}
	for _, r := range reqs {
		if r.auth != "Bearer "+dummyToken {
			t.Errorf("%s %s Authorization is not the mounted token", r.method, r.path)
		}
	}
}

func dirFiles(t *testing.T, dir string) []string {
	var out []string
	_ = filepath.WalkDir(dir, func(p string, d os.DirEntry, err error) error {
		if err == nil && d.Type().IsRegular() {
			out = append(out, p)
		}
		return nil
	})
	return out
}
