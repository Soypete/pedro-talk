package keiops

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/haikeilabs/agentware/go/toolspec"
)

// policy/kei-tools.json is the manifest kei-proxy registers at start-up
// (runtime bootstrap with KEI_TOOL_MANIFEST; images/agent checks it with
// kei-proxy's own loader). Whatever tools this repo's agent has, the
// manifest parses with the Agentware SDK, and each tool is "<toolId>.<name>"
// for a toolId in agent.json, with a harness-executor route. When the agent
// has the inbox tool, keiops' Gmail tool is registered.
func TestRepoToolManifest(t *testing.T) {
	b, err := os.ReadFile(filepath.Join("..", "..", "agent.json"))
	if err != nil {
		t.Fatal(err)
	}
	var agent struct {
		ToolIDs []string `json:"toolIds"`
	}
	if err := json.Unmarshal(b, &agent); err != nil {
		t.Fatal(err)
	}
	p := filepath.Join("..", "..", "policy", "kei-tools.json")
	if _, err := os.Stat(p); os.IsNotExist(err) {
		t.Skip("this agent has no connector tools")
	}
	manifest, err := toolspec.LoadManifestV4(p)
	if err != nil {
		t.Fatalf("manifest: %v", err)
	}
	specs := manifest.Tools
	var names []string
	for _, s := range specs {
		id, _, ok := strings.Cut(s.Name, ".")
		if !ok || !slices.Contains(agent.ToolIDs, id) {
			t.Fatalf("tool %q is not <toolId>.<name> for a toolId in agent.json %v", s.Name, agent.ToolIDs)
		}
		if s.Route == nil || s.Route.HarnessExecutor == nil {
			t.Fatalf("tool %q has no harness_executor route", s.Name)
		}
		names = append(names, s.Name)
	}
	if slices.Contains(agent.ToolIDs, "inbox") && !slices.Contains(names, GmailReadTool) {
		t.Fatalf("the agent has inbox but the manifest lacks %s: %v", GmailReadTool, names)
	}
	if slices.Contains(agent.ToolIDs, "web") && !slices.Contains(names, "web.search") {
		t.Fatalf("the agent has web but the manifest lacks web.search: %v", names)
	}
}

// A fixed Gmail manifest registers exactly the tool keiops authorizes as.
func TestGmailToolManifest(t *testing.T) {
	p := filepath.Join(t.TempDir(), "kei-tools.json")
	const m = `{"schema":"kei.tool-manifest/v4","tools":[{"name":"inbox.gmail_read","service":"gmail","source":"pi_agent_template","operation_class":"read","route":{"harness_executor":{"executor":"pi-agent-template","registration":"inbox.gmail_read"}},"description":"Read-only Gmail","enabled":true}]}`
	if err := os.WriteFile(p, []byte(m), 0o644); err != nil {
		t.Fatal(err)
	}
	manifest, err := toolspec.LoadManifestV4(p)
	if err != nil {
		t.Fatalf("manifest: %v", err)
	}
	specs := manifest.Tools
	if len(specs) != 1 {
		t.Fatalf("tools = %d, want 1", len(specs))
	}
	s := specs[0]
	if s.Name != GmailReadTool || s.OperationClass != "read" || s.Route == nil || s.Route.HarnessExecutor == nil {
		t.Fatalf("tool %q class %q route %+v", s.Name, s.OperationClass, s.Route)
	}
}
