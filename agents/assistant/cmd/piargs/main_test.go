package main

import (
	"bytes"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func runArgs(t *testing.T, args []string, env map[string]string) (int, string, string) {
	t.Helper()
	var out, errb bytes.Buffer
	code := run(args, func(k string) string { return env[k] }, &out, &errb)
	return code, out.String(), errb.String()
}

// agentDir returns a temp dir holding guard/guard.ts and the guard's absolute path.
func agentDir(t *testing.T) (string, string) {
	t.Helper()
	dir := t.TempDir()
	guard := filepath.Join(dir, "guard", "guard.ts")
	if err := os.MkdirAll(filepath.Dir(guard), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(guard, []byte("export default function () {}\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	return dir, guard
}

func TestPiArgsExact(t *testing.T) {
	lime := t.TempDir()
	dir, guard := agentDir(t)
	code, out, _ := runArgs(t, []string{dir}, map[string]string{"KEI_LIME_PI": lime})
	if code != 0 {
		t.Fatalf("exit %d", code)
	}
	want := []string{
		"--no-skills", "--skill", "./skill", "--no-context-files", "--no-mcp",
		"--no-extensions", "-e", guard, "-e", lime, "--tools", "bash,read,write",
		"--append-system-prompt", "./skill/SKILL.md",
		"--session-dir", "./.agent/sessions",
	}
	got := strings.Split(strings.TrimSuffix(out, "\n"), "\n")
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %q\nwant %q", got, want)
	}
}

func TestPiArgsGuardIsAbsoluteForRelativeDir(t *testing.T) {
	dir, guard := agentDir(t)
	t.Chdir(filepath.Dir(dir))
	code, out, _ := runArgs(t, []string{filepath.Base(dir)}, map[string]string{"KEI_LIME_PI": t.TempDir()})
	if code != 0 {
		t.Fatalf("exit %d", code)
	}
	if !strings.Contains(out, "-e\n"+guard+"\n-e\n") {
		t.Fatalf("guard %s not given as an absolute -e before kei-lime-pi:\n%s", guard, out)
	}
}

func TestPiArgsNoGuard(t *testing.T) {
	for name, setup := range map[string]func(string){
		"missing": func(string) {},
		"isdir": func(d string) {
			_ = os.MkdirAll(filepath.Join(d, "guard", "guard.ts"), 0o755)
		},
	} {
		dir := t.TempDir()
		setup(dir)
		code, out, errb := runArgs(t, []string{dir}, map[string]string{"KEI_LIME_PI": t.TempDir()})
		if code != 1 || out != "" || !strings.Contains(errb, "guard_not_found") {
			t.Errorf("%s: code=%d out=%q err=%q, want 1, no output, guard_not_found", name, code, out, errb)
		}
	}
}

func TestPiArgsNoKeiLimePi(t *testing.T) {
	for name, env := range map[string]map[string]string{
		"unset":   {},
		"notadir": {"KEI_LIME_PI": "/nonexistent/kei-lime-pi"},
	} {
		dir, _ := agentDir(t)
		code, out, _ := runArgs(t, []string{dir}, env)
		if code != 1 || out != "" {
			t.Errorf("%s: code=%d out=%q, want 1 and no output", name, code, out)
		}
	}
}

func TestPiArgsUsage(t *testing.T) {
	if code, _, _ := runArgs(t, nil, nil); code != 2 {
		t.Fatalf("code %d, want 2", code)
	}
}

// writeModels writes a Pi models.json in the shape cmd/resolvemodel writes.
func writeModels(t *testing.T, body string) string {
	t.Helper()
	p := filepath.Join(t.TempDir(), "models.json")
	if err := os.WriteFile(p, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestPiArgsSelectsTheKeiProfileModel(t *testing.T) {
	lime := t.TempDir()
	dir, _ := agentDir(t)
	models := writeModels(t, `{"providers":{"kei-model-profile":{"baseUrl":"http://llama.local:8000/v1","api":"openai-completions","apiKey":"kei-no-auth","models":[{"id":"nvidia/GLM-5.3-Flash"}]}}}`)
	code, out, errb := runArgs(t, []string{dir, "--models", models}, map[string]string{"KEI_LIME_PI": lime})
	if code != 0 {
		t.Fatalf("exit %d: %s", code, errb)
	}
	got := strings.Split(strings.TrimSuffix(out, "\n"), "\n")
	tail := got[len(got)-4:]
	if want := []string{"--provider", "kei-model-profile", "--model", "nvidia/GLM-5.3-Flash"}; !reflect.DeepEqual(tail, want) {
		t.Fatalf("tail %q, want %q", tail, want)
	}
}

func TestPiArgsRefusesABadModelsFile(t *testing.T) {
	cases := map[string]string{
		"not json":        `{`,
		"other provider":  `{"providers":{"openai":{"models":[{"id":"gpt-4.1"}]}}}`,
		"two providers":   `{"providers":{"kei-model-profile":{"models":[{"id":"m"}]},"openai":{"models":[{"id":"x"}]}}}`,
		"two models":      `{"providers":{"kei-model-profile":{"models":[{"id":"a"},{"id":"b"}]}}}`,
		"no models":       `{"providers":{"kei-model-profile":{"models":[]}}}`,
		"flag-like model": `{"providers":{"kei-model-profile":{"models":[{"id":"--api-key"}]}}}`,
		"spaced model":    `{"providers":{"kei-model-profile":{"models":[{"id":"a b"}]}}}`,
	}
	for name, body := range cases {
		dir, _ := agentDir(t)
		code, out, errb := runArgs(t, []string{dir, "--models", writeModels(t, body)}, map[string]string{"KEI_LIME_PI": t.TempDir()})
		if code != 1 || out != "" || !strings.Contains(errb, "model_config_invalid") {
			t.Errorf("%s: code=%d out=%q err=%q, want 1, no output, model_config_invalid", name, code, out, errb)
		}
	}
	dir, _ := agentDir(t)
	code, out, errb := runArgs(t, []string{dir, "--models", "/nonexistent/models.json"}, map[string]string{"KEI_LIME_PI": t.TempDir()})
	if code != 1 || out != "" || !strings.Contains(errb, "model_config_missing") {
		t.Errorf("missing: code=%d out=%q err=%q", code, out, errb)
	}
	if code, _, _ := runArgs(t, []string{dir, "--models"}, nil); code != 2 {
		t.Errorf("--models without a file: code %d, want 2", code)
	}
}
