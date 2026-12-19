package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"testing"
)

const (
	token     = "tok-planted-7c41"
	profileID = "00000000-0000-4000-8000-0000000c0001"
	agentID   = "00000000-0000-4000-8000-0000000c0002"
	leakedKey = "sk-sentinel-planted"
)

// fixture bodies, in the shape of kei-connector-runtime testdata/model-config.
var (
	authNone          = `{"agent_id":"","profile_id":"p-none","model":"llama-3.3-70b","endpoint":"http://llama.local:8000/v1","auth_type":"none","credential":"","is_default":false}`
	apiKeyRef         = `{"agent_id":"` + agentID + `","profile_id":"` + profileID + `","model":"gpt-4.1","endpoint":"https://api.openai.com/v1","auth_type":"api_key","credential_source":"reference","secret_ref":"aws-secrets-manager://us-east-1/prod/discord/openai","is_default":true}`
	apiKeyWindow      = `{"agent_id":"` + agentID + `","profile_id":"` + profileID + `","model":"gpt-4.1","endpoint":"https://api.openai.com/v1","auth_type":"api_key","credential_source":"reference","secret_ref":"aws-secrets-manager://us-east-1/prod/discord/openai","credential":"` + leakedKey + `","deprecations":["model_credential_in_listing"],"is_default":true}`
	apiKeyUnavailable = `{"agent_id":"` + agentID + `","profile_id":"` + profileID + `","model":"gpt-4.1","endpoint":"https://api.openai.com/v1","auth_type":"api_key","credential_source":"reference","secret_ref":"aws-secrets-manager://us-east-1/prod/discord/openai","credential_error":"credential_unavailable","is_default":true}`
)

type served struct {
	status int
	body   string
	header http.Header
}

type seen struct {
	auth, path, method, query string
	n                         int
}

// stubProxy serves GET /v1/model-config on a unix socket (a short path: macOS
// limits sun_path to 104 bytes).
func stubProxy(t *testing.T, resp served) (string, *seen) {
	t.Helper()
	d, err := os.MkdirTemp("/tmp", "rm")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(d) })
	sock := filepath.Join(d, "k.sock")
	ln, err := net.Listen("unix", sock)
	if err != nil {
		t.Fatal(err)
	}
	s := &seen{}
	srv := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		s.n++
		s.auth, s.path, s.method, s.query = r.Header.Get("Authorization"), r.URL.Path, r.Method, r.URL.RawQuery
		for k, v := range resp.header {
			w.Header()[k] = v
		}
		w.WriteHeader(resp.status)
		_, _ = w.Write([]byte(resp.body))
	})}
	go func() { _ = srv.Serve(ln) }()
	t.Cleanup(func() { _ = srv.Close() })
	return sock, s
}

type tenv struct {
	vars map[string]string
	path map[string]string // name -> absolute path
}

func (e tenv) getenv(k string) string { return e.vars[k] }
func (e tenv) lookPath(n string) (string, error) {
	if p, ok := e.path[n]; ok {
		return p, nil
	}
	return "", errors.New("not found")
}

// layout returns an agent dir with a worktree and the Pi agent dir outside it.
func layout(t *testing.T) (wt, out string) {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	wt = filepath.Join(root, "wt")
	if err := os.MkdirAll(wt, 0o755); err != nil {
		t.Fatal(err)
	}
	return wt, filepath.Join(root, "agent", ".agent", "pi")
}

func defaultEnv() tenv {
	return tenv{vars: map[string]string{"KEI_RUNTIME_TOKEN": token}, path: map[string]string{
		"aws": "/usr/local/bin/aws", "az": "/usr/local/bin/az", "gcloud": "/usr/local/bin/gcloud",
	}}
}

func resolveRun(t *testing.T, env tenv, args ...string) (int, string) {
	t.Helper()
	var errb bytes.Buffer
	code := run(args, env.getenv, env.lookPath, &errb)
	msg := errb.String()
	if strings.Contains(msg, token) || strings.Contains(msg, leakedKey) {
		t.Fatalf("stderr holds a secret")
	}
	return code, msg
}

func readConfig(t *testing.T, out string) (map[string]any, string) {
	t.Helper()
	b, err := os.ReadFile(filepath.Join(out, "models.json"))
	if err != nil {
		t.Fatalf("models.json: %v", err)
	}
	if strings.Contains(string(b), token) || strings.Contains(string(b), leakedKey) {
		t.Fatal("models.json holds a secret")
	}
	var m map[string]any
	if err := json.Unmarshal(b, &m); err != nil {
		t.Fatalf("models.json is not JSON: %v", err)
	}
	return m, string(b)
}

func provider(t *testing.T, m map[string]any) map[string]any {
	t.Helper()
	if len(m) != 1 {
		t.Fatalf("top-level keys %v, want providers only", keys(m))
	}
	ps, _ := m["providers"].(map[string]any)
	if len(ps) != 1 || ps["kei-model-profile"] == nil {
		t.Fatalf("providers %v, want kei-model-profile only", keys(ps))
	}
	p := ps["kei-model-profile"].(map[string]any)
	if got, want := keys(p), []string{"api", "apiKey", "baseUrl", "models"}; !reflect.DeepEqual(got, want) {
		t.Fatalf("provider keys %v, want %v", got, want)
	}
	return p
}

func keys(m map[string]any) []string {
	var ks []string
	for k := range m {
		ks = append(ks, k)
	}
	sort.Strings(ks)
	return ks
}

func mode(t *testing.T, p string) os.FileMode {
	t.Helper()
	st, err := os.Stat(p)
	if err != nil {
		t.Fatal(err)
	}
	return st.Mode().Perm()
}

func TestAuthNoneWritesEndpointAndModelOnly(t *testing.T) {
	sock, s := stubProxy(t, served{status: 200, body: authNone})
	wt, out := layout(t)
	code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt)
	if code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
	if s.method != "GET" || s.path != "/v1/model-config" || s.query != "" {
		t.Fatalf("request %s %s?%s", s.method, s.path, s.query)
	}
	if s.auth != "Bearer "+token {
		t.Fatal("request did not carry the runtime token as a bearer header")
	}
	m, _ := readConfig(t, out)
	p := provider(t, m)
	if p["baseUrl"] != "http://llama.local:8000/v1" || p["api"] != "openai-completions" || p["apiKey"] != "kei-no-auth" {
		t.Fatalf("provider %v", p)
	}
	if got := p["models"]; !reflect.DeepEqual(got, []any{map[string]any{"id": "llama-3.3-70b"}}) {
		t.Fatalf("models %v", got)
	}
	if mode(t, filepath.Join(out, "models.json")) != 0o600 || mode(t, out) != 0o700 {
		t.Fatalf("modes file %v dir %v, want 600/700", mode(t, filepath.Join(out, "models.json")), mode(t, out))
	}
	if !strings.Contains(msg, "model_ok") {
		t.Fatalf("stderr %q", msg)
	}
}

func TestSelectionFlagsAreForwarded(t *testing.T) {
	sock, s := stubProxy(t, served{status: 200, body: apiKeyRef})
	wt, out := layout(t)
	code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt, "--agent-id", agentID, "--profile-id", profileID)
	if code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
	if s.query != "agent_id="+agentID+"&profile_id="+profileID {
		t.Fatalf("query %q", s.query)
	}
}

func TestAPIKeyUsesCommandFormFromSecretRef(t *testing.T) {
	cases := map[string]struct{ ref, want string }{
		"aws": {"aws-secrets-manager://us-east-1/prod/discord/openai",
			"!'/usr/local/bin/aws' secretsmanager get-secret-value --region 'us-east-1' --secret-id 'prod/discord/openai' --query SecretString --output text"},
		"azure": {"https://kv-pi1.vault.azure.net/secrets/openai-key",
			"!'/usr/local/bin/az' keyvault secret show --id 'https://kv-pi1.vault.azure.net/secrets/openai-key' --query value --output tsv"},
		"azure-version": {"https://kv-pi1.vault.azure.net/secrets/openai-key/0123abcd",
			"!'/usr/local/bin/az' keyvault secret show --id 'https://kv-pi1.vault.azure.net/secrets/openai-key/0123abcd' --query value --output tsv"},
		"gcp": {"projects/my-proj/secrets/openai",
			"!'/usr/local/bin/gcloud' secrets versions access 'latest' --secret 'openai' --project 'my-proj'"},
		"gcp-version": {"projects/123456/secrets/openai/versions/7",
			"!'/usr/local/bin/gcloud' secrets versions access '7' --secret 'openai' --project '123456'"},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			body := strings.Replace(apiKeyRef, "aws-secrets-manager://us-east-1/prod/discord/openai", c.ref, 1)
			sock, _ := stubProxy(t, served{status: 200, body: body})
			wt, out := layout(t)
			code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt)
			if code != 0 {
				t.Fatalf("exit %d: %s", code, msg)
			}
			m, _ := readConfig(t, out)
			p := provider(t, m)
			if p["apiKey"] != c.want {
				t.Fatalf("apiKey\n got %q\nwant %q", p["apiKey"], c.want)
			}
			if p["baseUrl"] != "https://api.openai.com/v1" {
				t.Fatalf("baseUrl %v", p["baseUrl"])
			}
		})
	}
}

func TestCredentialErrorStillUsesTheReference(t *testing.T) {
	sock, _ := stubProxy(t, served{status: 200, body: apiKeyUnavailable})
	wt, out := layout(t)
	if code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt); code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
}

// writeStale leaves a models.json from an earlier start, which a failed
// resolution must remove (a profile change or revocation applies on restart).
func writeStale(t *testing.T, out string) {
	t.Helper()
	if err := os.MkdirAll(out, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(out, "models.json"), []byte(`{"providers":{}}`), 0o600); err != nil {
		t.Fatal(err)
	}
}

func refused(t *testing.T, out string, code int, msg, reason string) {
	t.Helper()
	if code != 1 || !strings.Contains(msg, reason) {
		t.Fatalf("code %d msg %q, want 1 and %s", code, msg, reason)
	}
	if _, err := os.Stat(filepath.Join(out, "models.json")); !os.IsNotExist(err) {
		t.Fatalf("models.json left after refusal %s", reason)
	}
}

func TestRefusals(t *testing.T) {
	sub := func(old, repl string) string { return strings.Replace(authNone, old, repl, 1) }
	subKey := func(old, repl string) string { return strings.Replace(apiKeyRef, old, repl, 1) }
	cases := map[string]struct {
		resp   served
		reason string
	}{
		"key in listing from 0.9.1 or the window": {served{200, apiKeyWindow, nil}, "model_credential_in_listing"},
		"api_key field":      {served{200, subKey(`"is_default":true`, `"api_key":"`+leakedKey+`","is_default":true`), nil}, "model_credential_in_listing"},
		"credential on none": {served{200, sub(`"credential":""`, `"credential":"`+leakedKey+`"`), nil}, "model_credential_in_listing"},
		"ftp endpoint":       {served{200, sub("http://llama.local:8000/v1", "ftp://llama.local/v1"), nil}, "bad_endpoint"},
		"file endpoint":      {served{200, sub("http://llama.local:8000/v1", "file:///etc/passwd"), nil}, "bad_endpoint"},
		"userinfo endpoint":  {served{200, sub("http://llama.local:8000/v1", "https://u:p@llama.local/v1"), nil}, "bad_endpoint"},
		"query endpoint":     {served{200, sub("http://llama.local:8000/v1", "https://llama.local/v1?k=v"), nil}, "bad_endpoint"},
		"relative endpoint":  {served{200, sub("http://llama.local:8000/v1", "/v1"), nil}, "bad_endpoint"},
		"dollar endpoint":    {served{200, sub("http://llama.local:8000/v1", "http://llama.local/$HOME"), nil}, "bad_endpoint"},
		"empty endpoint":     {served{200, sub("http://llama.local:8000/v1", ""), nil}, "bad_endpoint"},
		"oauth auth_type":    {served{200, sub(`"auth_type":"none"`, `"auth_type":"oauth"`), nil}, "auth_type_unsupported"},
		"missing auth_type":  {served{200, sub(`"auth_type":"none",`, ``), nil}, "auth_type_unsupported"},
		"model flag-like":    {served{200, sub(`"llama-3.3-70b"`, `"--api-key"`), nil}, "bad_model"},
		"model with space":   {served{200, sub(`"llama-3.3-70b"`, `"a b"`), nil}, "bad_model"},
		"model empty":        {served{200, sub(`"llama-3.3-70b"`, `""`), nil}, "bad_model"},
		"no secret_ref":      {served{200, subKey(`"secret_ref":"aws-secrets-manager://us-east-1/prod/discord/openai",`, ``), nil}, "secret_ref_missing"},
		"vault scheme":       {served{200, subKey("aws-secrets-manager://us-east-1/prod/discord/openai", "vault://kv/openai"), nil}, "secret_ref_unsupported"},
		"quote in ref":       {served{200, subKey("prod/discord/openai", "prod/it's"), nil}, "secret_ref_unsupported"},
		"shell in ref":       {served{200, subKey("prod/discord/openai", "a;rm -rf ~"), nil}, "secret_ref_unsupported"},
		"azure lookalike":    {served{200, subKey("aws-secrets-manager://us-east-1/prod/discord/openai", "https://kv.vault.azure.net.evil.example/secrets/x"), nil}, "secret_ref_unsupported"},
		"no profile":         {served{200, `{"status":"no_profile"}`, nil}, "model_profile_missing"},
		"revoked":            {served{200, `{"status":"profile_revoked"}`, nil}, "model_profile_revoked"},
		"unauthorized":       {served{401, `{"error":{"code":"invalid_runtime_token"}}`, nil}, "kei_unauthorized"},
		"server error":       {served{503, `{"error":"x"}`, nil}, "kei_unavailable"},
		"redirect":           {served{302, ``, http.Header{"Location": {"http://example.invalid/"}}}, "kei_unavailable"},
		"not json":           {served{200, `<html>`, nil}, "kei_unavailable"},
		"too large":          {served{200, `{"x":"` + strings.Repeat("a", 70000) + `"}`, nil}, "kei_unavailable"},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			sock, _ := stubProxy(t, c.resp)
			wt, out := layout(t)
			writeStale(t, out)
			code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt)
			refused(t, out, code, msg, c.reason)
		})
	}
}

func TestProfileMismatch(t *testing.T) {
	sock, _ := stubProxy(t, served{status: 200, body: apiKeyRef})
	wt, out := layout(t)
	other := "00000000-0000-4000-8000-0000000c0009"
	code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt, "--profile-id", other)
	refused(t, out, code, msg, "profile_mismatch")
	code, msg = resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt, "--agent-id", other)
	refused(t, out, code, msg, "agent_mismatch")
}

func TestKeyCommandChecks(t *testing.T) {
	sock, _ := stubProxy(t, served{status: 200, body: apiKeyRef})
	wt, out := layout(t)
	env := defaultEnv()
	delete(env.path, "aws")
	code, msg := resolveRun(t, env, "--socket", sock, "--out", out, "--worktree", wt)
	refused(t, out, code, msg, "key_command_not_found")

	env = defaultEnv()
	env.path["aws"] = filepath.Join(wt, ".agent", "bin", "aws")
	code, msg = resolveRun(t, env, "--socket", sock, "--out", out, "--worktree", wt)
	refused(t, out, code, msg, "key_command_in_worktree")

	env = defaultEnv()
	env.path["aws"] = "/opt/it's/aws"
	code, msg = resolveRun(t, env, "--socket", sock, "--out", out, "--worktree", wt)
	refused(t, out, code, msg, "bad_path")
}

func TestPiDirInsideWorktreeIsRefusedBeforeAnyRequest(t *testing.T) {
	sock, s := stubProxy(t, served{status: 200, body: authNone})
	wt, _ := layout(t)
	for _, out := range []string{wt, filepath.Join(wt, ".agent", "pi"), filepath.Join(wt, "x", "..", ".pi")} {
		code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt)
		if code != 1 || !strings.Contains(msg, "config_in_worktree") {
			t.Fatalf("%s: code %d msg %q", out, code, msg)
		}
		if _, err := os.Stat(filepath.Join(out, "models.json")); !os.IsNotExist(err) {
			t.Fatalf("%s: models.json written in the worktree", out)
		}
	}
	// Through a symlink that resolves into the worktree.
	root := filepath.Dir(wt)
	link := filepath.Join(root, "link")
	if err := os.Symlink(wt, link); err != nil {
		t.Fatal(err)
	}
	code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", filepath.Join(link, "pi"), "--worktree", wt)
	if code != 1 || !(strings.Contains(msg, "config_in_worktree") || strings.Contains(msg, "pi_dir_unsafe")) {
		t.Fatalf("symlinked out: code %d msg %q", code, msg)
	}
	if s.n != 0 {
		t.Fatalf("%d requests made before the path checks", s.n)
	}
}

func TestPiDirUnsafe(t *testing.T) {
	sock, _ := stubProxy(t, served{status: 200, body: authNone})
	wt, out := layout(t)
	if err := os.MkdirAll(filepath.Dir(out), 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(t.TempDir(), out); err != nil {
		t.Fatal(err)
	}
	code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt)
	if code != 1 || !strings.Contains(msg, "pi_dir_unsafe") {
		t.Fatalf("code %d msg %q", code, msg)
	}
	// A path that cannot be single-quoted safely into Pi's flags.
	code, msg = resolveRun(t, defaultEnv(), "--socket", sock, "--out", filepath.Join(filepath.Dir(wt), "it's"), "--worktree", wt)
	if code != 1 || !strings.Contains(msg, "bad_path") {
		t.Fatalf("code %d msg %q", code, msg)
	}
}

func TestPiDirModeIsTightened(t *testing.T) {
	sock, _ := stubProxy(t, served{status: 200, body: authNone})
	wt, out := layout(t)
	if err := os.MkdirAll(out, 0o755); err != nil {
		t.Fatal(err)
	}
	if code, msg := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt); code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
	if mode(t, out) != 0o700 {
		t.Fatalf("dir mode %v", mode(t, out))
	}
}

func TestInputRefusals(t *testing.T) {
	sock, s := stubProxy(t, served{status: 200, body: authNone})
	wt, out := layout(t)
	env := defaultEnv()
	delete(env.vars, "KEI_RUNTIME_TOKEN")
	code, msg := resolveRun(t, env, "--socket", sock, "--out", out, "--worktree", wt)
	refused(t, out, code, msg, "token_missing")
	code, msg = resolveRun(t, defaultEnv(), "--socket", "rel.sock", "--out", out, "--worktree", wt)
	refused(t, out, code, msg, "bad_socket")
	code, msg = resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt, "--agent-id", "default")
	refused(t, out, code, msg, "bad_agent_id")
	code, msg = resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt, "--profile-id", "x")
	refused(t, out, code, msg, "bad_profile_id")
	if s.n != 0 {
		t.Fatalf("%d requests made despite bad input", s.n)
	}
	if code, _ := resolveRun(t, defaultEnv(), "--socket", sock); code != 2 {
		t.Fatalf("usage exit %d", code)
	}
	if code, _ := resolveRun(t, defaultEnv(), "--socket", sock, "--out", out, "--worktree", wt, "extra"); code != 2 {
		t.Fatalf("usage exit %d", code)
	}
}

func TestKeiProxyDown(t *testing.T) {
	wt, out := layout(t)
	writeStale(t, out)
	code, msg := resolveRun(t, defaultEnv(), "--socket", "/tmp/rm-no-such-dir/k.sock", "--out", out, "--worktree", wt)
	refused(t, out, code, msg, "kei_proxy_not_running")
}
