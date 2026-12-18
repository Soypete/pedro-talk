package piflags

import (
	"os"
	"path/filepath"
	"reflect"
	"testing"
)

func TestFlagsOrderAndModel(t *testing.T) {
	got := Flags("/g/guard.ts", "/k", "m1")
	want := []string{
		"--no-skills", "--skill", "./skill", "--no-context-files", "--no-mcp",
		"--no-extensions", "-e", "/g/guard.ts", "-e", "/k", "--tools", "bash,read,write",
		"--append-system-prompt", "./skill/SKILL.md", "--session-dir", "./.agent/sessions",
		"--provider", Provider, "--model", "m1",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %q\nwant %q", got, want)
	}
	if n := len(Flags("/g", "/k", "")); n != len(want)-4 {
		t.Fatalf("no model: %d flags", n)
	}
}

func TestProfileModel(t *testing.T) {
	dir := t.TempDir()
	write := func(s string) string {
		p := filepath.Join(dir, "models.json")
		if err := os.WriteFile(p, []byte(s), 0o600); err != nil {
			t.Fatal(err)
		}
		return p
	}
	if m, r := ProfileModel(write(`{"providers":{"kei-model-profile":{"models":[{"id":"glm:5"}]}}}`)); m != "glm:5" || r != "" {
		t.Fatalf("got %q %q", m, r)
	}
	for _, bad := range []string{
		`{"providers":{"other":{"models":[{"id":"x"}]}}}`,
		`{"providers":{"kei-model-profile":{"models":[{"id":"-x"}]}}}`,
		`{"providers":{"kei-model-profile":{"models":[]}}}`,
		`nope`,
	} {
		if _, r := ProfileModel(write(bad)); r != "model_config_invalid" {
			t.Fatalf("%s: %q", bad, r)
		}
	}
	if _, r := ProfileModel(filepath.Join(dir, "missing")); r != "model_config_missing" {
		t.Fatalf("missing: %q", r)
	}
}

func TestSandboxFlags(t *testing.T) {
	got := SandboxFlags("/g/guard.ts", "/k", "/c/convlog.ts", "m1")
	want := []string{
		"--no-skills", "--skill", "./skill", "--no-context-files", "--no-mcp",
		"--no-extensions", "-e", "/g/guard.ts", "-e", "/k", "-e", "/c/convlog.ts",
		"--tools", "bash,read,write", "--append-system-prompt", "./skill/SKILL.md",
		"--no-session", "--provider", Provider, "--model", "m1",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("got %q\nwant %q", got, want)
	}
	for _, f := range got {
		if f == "--session-dir" {
			t.Fatal("sandbox flags keep a session file")
		}
	}
}
