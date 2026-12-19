package agentdef

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const validJSON = `{"id":"example","version":"0.1.0","instructions":"skill/SKILL.md","modelProfileId":"default","toolIds":["inbox"],"keiGroup":"pi-agent-example"}`

// setup builds a repo root with skill/SKILL.md, tools/inbox and tools/other,
// and writes agentJSON (when non-empty) as agent.json.
func setup(t *testing.T, agentJSON string) string {
	t.Helper()
	root := t.TempDir()
	for _, d := range []string{"skill", "tools/inbox", "tools/other", "tools/a", "tools/b", "tools/c", "tools/d", "tools/e"} {
		if err := os.MkdirAll(filepath.Join(root, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(root, "skill/SKILL.md"), []byte("---\nname: x\n---\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if agentJSON != "" {
		if err := os.WriteFile(filepath.Join(root, "agent.json"), []byte(agentJSON), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return root
}

func reasonOf(t *testing.T, err error) string {
	t.Helper()
	var ae *Error
	if !errors.As(err, &ae) {
		t.Fatalf("want *Error, got %T: %v", err, err)
	}
	return ae.Reason
}

func TestLoad(t *testing.T) {
	with := func(old, new string) string { return strings.Replace(validJSON, old, new, 1) }
	cases := []struct {
		name   string
		json   string
		mutate func(t *testing.T, root string)
		reason string
	}{
		{name: "valid", json: validJSON},
		{name: "valid uuid profile", json: with(`"default"`, `"123e4567-e89b-12d3-a456-426614174000"`)},
		{name: "not_found", json: "", reason: "not_found"},
		{name: "unreadable", json: validJSON, reason: "unreadable", mutate: func(t *testing.T, root string) {
			p := filepath.Join(root, "agent.json")
			if err := os.Remove(p); err != nil {
				t.Fatal(err)
			}
			if err := os.Mkdir(p, 0o755); err != nil {
				t.Fatal(err)
			}
		}},
		{name: "unreadable too large", json: validJSON + strings.Repeat(" ", 17*1024), reason: "unreadable"},
		{name: "invalid_json", json: `{"id":`, reason: "invalid_json"},
		{name: "invalid_json trailing", json: validJSON + `{}`, reason: "invalid_json"},
		{name: "unknown_field", json: with(`"keiGroup"`, `"extra":1,"keiGroup"`), reason: "unknown_field"},
		{name: "bad_id uppercase", json: with(`"id":"example"`, `"id":"Example"`), reason: "bad_id"},
		{name: "bad_id too long", json: with(`"id":"example"`, `"id":"a`+strings.Repeat("b", 32)+`"`), reason: "bad_id"},
		{name: "bad_id empty", json: with(`"id":"example"`, `"id":""`), reason: "bad_id"},
		{name: "bad_version", json: with(`0.1.0`, `0.1`), reason: "bad_version"},
		{name: "bad_version leading zero", json: with(`0.1.0`, `01.1.0`), reason: "bad_version"},
		{name: "bad_instructions other path", json: with(`skill/SKILL.md`, `skill/OTHER.md`), reason: "bad_instructions"},
		{name: "bad_instructions missing file", json: validJSON, reason: "bad_instructions", mutate: func(t *testing.T, root string) {
			if err := os.Remove(filepath.Join(root, "skill/SKILL.md")); err != nil {
				t.Fatal(err)
			}
		}},
		{name: "bad_model_profile", json: with(`"default"`, `"not-a-uuid"`), reason: "bad_model_profile"},
		{name: "bad_tools empty", json: with(`["inbox"]`, `[]`), reason: "bad_tools"},
		{name: "bad_tools bad id", json: with(`["inbox"]`, `["Inbox"]`), reason: "bad_tools"},
		{name: "missing_tool_dir", json: with(`["inbox"]`, `["ghost"]`), reason: "missing_tool_dir"},
		{name: "bad_group", json: with(`pi-agent-example`, `Pi_Agent`), reason: "bad_group"},
		{name: "valid proxyPort", json: with(`"keiGroup"`, `"proxyPort":18085,"keiGroup"`)},
		{name: "bad_proxy_port privileged", json: with(`"keiGroup"`, `"proxyPort":80,"keiGroup"`), reason: "bad_proxy_port"},
		{name: "bad_proxy_port too high", json: with(`"keiGroup"`, `"proxyPort":70000,"keiGroup"`), reason: "bad_proxy_port"},
		{name: "bad_proxy_port negative", json: with(`"keiGroup"`, `"proxyPort":-1,"keiGroup"`), reason: "bad_proxy_port"},
		{name: "bad_proxy_port string", json: with(`"keiGroup"`, `"proxyPort":"18085","keiGroup"`), reason: "invalid_json"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			root := setup(t, tc.json)
			if tc.mutate != nil {
				tc.mutate(t, root)
			}
			def, err := Load(root)
			if tc.reason == "" {
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				if def.ID != "example" || def.Version != "0.1.0" || def.Instructions != "skill/SKILL.md" ||
					def.KeiGroup != "pi-agent-example" || len(def.ToolIDs) != 1 || def.ToolIDs[0] != "inbox" {
					t.Fatalf("unexpected definition: %+v", def)
				}
				return
			}
			if err == nil {
				t.Fatalf("want reason %q, got nil error", tc.reason)
			}
			if got := reasonOf(t, err); got != tc.reason {
				t.Fatalf("reason = %q, want %q (%v)", got, tc.reason, err)
			}
		})
	}
}

func TestLoadRejectsInstructionsOutsideSkill(t *testing.T) {
	root := setup(t, strings.Replace(validJSON, "skill/SKILL.md", "../x/SKILL.md", 1))
	_, err := Load(root)
	if err == nil || reasonOf(t, err) != "bad_instructions" {
		t.Fatalf("want bad_instructions, got %v", err)
	}
}

func TestLoadRejectsDuplicateTools(t *testing.T) {
	root := setup(t, strings.Replace(validJSON, `["inbox"]`, `["inbox","inbox"]`, 1))
	_, err := Load(root)
	if err == nil || reasonOf(t, err) != "bad_tools" {
		t.Fatalf("want bad_tools, got %v", err)
	}
}

func TestLoadRejectsFiveTools(t *testing.T) {
	root := setup(t, strings.Replace(validJSON, `["inbox"]`, `["a","b","c","d","e"]`, 1))
	_, err := Load(root)
	if err == nil || reasonOf(t, err) != "bad_tools" {
		t.Fatalf("want bad_tools, got %v", err)
	}
}

func TestLoadAcceptsFourTools(t *testing.T) {
	root := setup(t, strings.Replace(validJSON, `["inbox"]`, `["a","b","c","d"]`, 1))
	if _, err := Load(root); err != nil {
		t.Fatal(err)
	}
}

func TestLoadRejectsReservedTools(t *testing.T) {
	for _, id := range []string{"eval", "exec", "command", "builtin", "time", "source", "read", "printf", "env", "xargs", "sudo", "sh", "bash", "python3", "node", "pi", "fd", "rg", "kei-proxy"} {
		root := setup(t, strings.Replace(validJSON, `["inbox"]`, `["inbox","`+id+`"]`, 1))
		// A tools/<id>/ dir exists, so only the reserved check can reject it.
		if err := os.MkdirAll(filepath.Join(root, "tools", id), 0o755); err != nil {
			t.Fatal(err)
		}
		_, err := Load(root)
		if err == nil || reasonOf(t, err) != "reserved_tool" {
			t.Errorf("%s: want reserved_tool, got %v", id, err)
		}
	}
}

func TestReservedIsNotEmptyAndExcludesInbox(t *testing.T) {
	if len(reserved) < 90 || reserved["inbox"] {
		t.Fatalf("reserved has %d entries, inbox=%v", len(reserved), reserved["inbox"])
	}
}
