package keiops

import (
	"path/filepath"
	"testing"

	"github.com/haikeilabs/agentware/go/toolspec"
)

// policy/kei-tools.json is the manifest kei-proxy registers at start-up. It
// must parse with the Agentware SDK and register exactly the two read tools
// keiops authorizes as, and nothing that writes.
func TestToolManifestRegistersOnlyTheTwoReadTools(t *testing.T) {
	manifest, err := toolspec.LoadManifestV4(filepath.Join("..", "..", "policy", "kei-tools.json"))
	if err != nil {
		t.Fatalf("manifest: %v", err)
	}
	specs := manifest.Tools
	want := map[string]string{GmailReadTool: "gmail", "web.search": "brave_search"}
	if len(specs) != len(want) {
		t.Fatalf("tools = %d, want %d", len(specs), len(want))
	}
	for _, s := range specs {
		if svc, ok := want[s.Name]; !ok || s.Service != svc {
			t.Errorf("tool %q service %q", s.Name, s.Service)
		}
		if s.OperationClass != "read" || s.Route == nil || s.Route.HarnessExecutor == nil {
			t.Errorf("tool %q class %q route %+v", s.Name, s.OperationClass, s.Route)
		}
		delete(want, s.Name)
	}
}
