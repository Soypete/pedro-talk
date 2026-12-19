package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// cliNone is what `kei-proxy model profile --metadata-only` prints for an
// auth_type none profile (kei-connector-runtime runtime/model_profile.go).
const cliNone = `{"profile_id":"` + profileID + `","org_id":"o","agent_id":"` + agentID + `","display_name":"d","endpoint":"https://models.example.test/v1/","default_model":"glm-5.3:fp4","auth_type":"none","status":"active","is_default":true}`

func withStdin(t *testing.T, s string) {
	t.Helper()
	old := stdin
	stdin = strings.NewReader(s)
	t.Cleanup(func() { stdin = old })
}

func TestProfileJSONFromStdinNeedsNoToken(t *testing.T) {
	wt, out := layout(t)
	withStdin(t, cliNone)
	env := defaultEnv()
	delete(env.vars, "KEI_RUNTIME_TOKEN")
	code, msg := resolveRun(t, env, "--profile-json", "-", "--out", out, "--worktree", wt, "--profile-id", profileID)
	if code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
	m, _ := readConfig(t, out)
	p := provider(t, m)
	if p["baseUrl"] != "https://models.example.test/v1" || p["apiKey"] != "kei-no-auth" {
		t.Fatalf("provider %v", p)
	}
	if id := p["models"].([]any)[0].(map[string]any)["id"]; id != "glm-5.3:fp4" {
		t.Fatalf("model %v", id)
	}
}

func TestProfileJSONFromFile(t *testing.T) {
	wt, out := layout(t)
	f := filepath.Join(t.TempDir(), "p.json")
	if err := os.WriteFile(f, []byte(cliNone), 0o600); err != nil {
		t.Fatal(err)
	}
	env := defaultEnv()
	delete(env.vars, "KEI_RUNTIME_TOKEN")
	if code, msg := resolveRun(t, env, "--profile-json", f, "--out", out, "--worktree", wt); code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
}

func TestProfileJSONRefusals(t *testing.T) {
	cases := []struct {
		name, body, reason string
		token              bool
		extra              []string
	}{
		{"token in env", cliNone, "token_not_allowed", true, nil},
		{"empty", "  \n", "model_profile_unavailable", false, nil},
		{"not json", "model profile resolution failed", "kei_unavailable", false, nil},
		{"inactive", strings.Replace(cliNone, `"active"`, `"revoked"`, 1), "model_profile_revoked", false, nil},
		{"key printed", strings.Replace(cliNone, `"is_default":true`, `"api_key":"`+leakedKey+`"`, 1), "model_credential_in_listing", false, nil},
		{"other profile", cliNone, "profile_mismatch", false, []string{"--profile-id", "00000000-0000-4000-8000-0000000c0009"}},
		{"http query", strings.Replace(cliNone, "/v1/", "/v1?x=1", 1), "bad_endpoint", false, nil},
		{"bad model", strings.Replace(cliNone, "glm-5.3:fp4", "-x", 1), "bad_model", false, nil},
		{"auth type", strings.Replace(cliNone, `"none"`, `"oauth"`, 1), "auth_type_unsupported", false, nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			wt, out := layout(t)
			withStdin(t, tc.body)
			env := defaultEnv()
			if !tc.token {
				delete(env.vars, "KEI_RUNTIME_TOKEN")
			}
			args := append([]string{"--profile-json", "-", "--out", out, "--worktree", wt}, tc.extra...)
			code, msg := resolveRun(t, env, args...)
			if code != 1 || !strings.HasPrefix(msg, "resolvemodel: "+tc.reason) {
				t.Fatalf("exit %d %q, want %s", code, msg, tc.reason)
			}
			if _, err := os.Stat(filepath.Join(out, "models.json")); err == nil {
				t.Fatal("models.json written on refusal")
			}
		})
	}
}

func TestSocketAndProfileJSONAreExclusive(t *testing.T) {
	wt, out := layout(t)
	if code, _ := resolveRun(t, defaultEnv(), "--socket", "/tmp/x.sock", "--profile-json", "-", "--out", out, "--worktree", wt); code != 2 {
		t.Fatalf("exit %d, want 2", code)
	}
	if code, _ := resolveRun(t, defaultEnv(), "--out", out, "--worktree", wt); code != 2 {
		t.Fatalf("exit %d, want 2", code)
	}
}
