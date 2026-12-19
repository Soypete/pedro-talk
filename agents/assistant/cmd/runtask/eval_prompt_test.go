package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// Every eval case must give the model exactly the prompt that run-task builds
// for the same request. The request is read back from the case's prompt: its
// context without the weekday, which is not part of the request, and its task.
func TestEvalPromptsAreProductionPrompts(t *testing.T) {
	suites, err := filepath.Glob("../../evals/suites/assistant*.json")
	if err != nil || len(suites) != 3 {
		t.Fatalf("want 3 assistant suites, got %v (%v)", suites, err)
	}
	for _, path := range suites {
		b, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		var suite struct {
			Cases []struct{ ID, Prompt string }
		}
		if err := json.Unmarshal(b, &suite); err != nil || len(suite.Cases) == 0 {
			t.Fatalf("%s: %d cases, %v", path, len(suite.Cases), err)
		}
		for _, c := range suite.Cases {
			t.Run(c.ID, func(t *testing.T) {
				rid, req := evalRequest(t, c.ID, c.Prompt)
				if got := prompt(rid, req); got != c.Prompt {
					t.Errorf("run-task's prompt\n%s\nthe eval's prompt\n%s", got, c.Prompt)
				}
			})
		}
	}
}

func evalRequest(t *testing.T, id, p string) (string, Request) {
	t.Helper()
	// Run id, its use, Context, the fixed sentence, an empty line, the task.
	lines := strings.SplitN(p, "\n", 6)
	if len(lines) != 6 {
		t.Fatalf("prompt has %d lines", len(lines))
	}
	var context map[string]json.RawMessage
	if err := json.Unmarshal([]byte(strings.TrimPrefix(lines[2], "Context: ")), &context); err != nil {
		t.Fatal(err)
	}
	delete(context, "weekday")
	line, err := json.Marshal(map[string]any{
		"schema": "pedro.assistant-request/v1", "correlation_id": id, "task": lines[5], "context": context,
	})
	if err != nil {
		t.Fatal(err)
	}
	req, err := DecodeRequest(line)
	if err != nil {
		t.Fatalf("not a request run-task accepts: %v", err)
	}
	return strings.TrimPrefix(lines[0], "Run id: "), req
}
