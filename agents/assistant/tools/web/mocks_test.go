package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

// The eval suite's web mocks are this CLI's own output for the made-up results,
// at the suite's own time. UPDATE_MOCKS=1 rewrites them.
func TestEvalMocksAreCLIOutput(t *testing.T) {
	old := now
	now = func() time.Time { return time.Date(2026, 12, 6, 22, 0, 0, 0, time.UTC) }
	defer func() { now = old }()
	for name, query := range map[string]string{
		"web-weather":   "Port Avel weather today",
		"web-news":      "Port Avel news",
		"web-karel":     "Mount Karel height",
		"web-sourdough": "sourdough starter feeding",
		"web-nothing":   "zebra quilting cup",
	} {
		code, out, errs := fixtureCLI(t, "search", "--query", query)
		if code != 0 {
			t.Fatalf("%s: exit %d %s", name, code, errs)
		}
		p := filepath.Join("..", "..", "evals", "mocks", name+".json")
		if os.Getenv("UPDATE_MOCKS") != "" {
			if err := os.WriteFile(p, []byte(out), 0o644); err != nil {
				t.Fatal(err)
			}
		}
		if want, err := os.ReadFile(p); err != nil || string(want) != out {
			t.Errorf("%s is stale (%v); run UPDATE_MOCKS=1 go test ./tools/...", p, err)
		}
	}
}
