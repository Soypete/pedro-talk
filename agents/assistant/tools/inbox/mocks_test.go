package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

// The eval suite's mail mocks are this CLI's own output for the fixture inbox, at
// the suite's own time.
// UPDATE_MOCKS=1 rewrites them.
func TestEvalMocksAreCLIOutput(t *testing.T) {
	old := now
	now = func() time.Time { return time.Date(2026, 12, 6, 22, 0, 0, 0, time.UTC) }
	defer func() { now = old }()
	for name, args := range map[string][]string{
		"inbox-newest":  {"search", "--limit", "10"},
		"inbox-day":     {"search", "--since-days", "1", "--limit", "10"},
		"inbox-podcast": {"search", "--query", "podcast", "--since-days", "7", "--limit", "10"},
		"inbox-sponsor": {"search", "--query", "sponsor", "--since-days", "7", "--limit", "10"},
		"inbox-renewal": {"search", "--query", "renewal", "--since-days", "7", "--limit", "10"},
		"inbox-casey":   {"search", "--query", "casey", "--since-days", "7", "--limit", "10"},
		"inbox-quinn":   {"search", "--query", "quinn", "--since-days", "7", "--limit", "10"},
		"inbox-theo":    {"search", "--query", "theo", "--since-days", "7", "--limit", "10"},
		"inbox-vera":    {"search", "--query", "vera", "--since-days", "7", "--limit", "10"},
	} {
		code, out, errs := runCLI(t, nil, append([]string{"--fixture", "fixtures/inbox.json"}, args...)...)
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
