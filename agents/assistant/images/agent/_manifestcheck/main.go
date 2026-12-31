// Command agent-manifestcheck validates an agent's Kei tool manifest
// (policy/kei-tools.json) with kei-proxy's own loader, at the pinned
// kei-connector-runtime version, plus the template's rules.
//
// It is not part of this module (the leading "_" keeps it out of ./...):
// images/agent/build.sh copies it into the pinned kei-connector-runtime
// source as cmd/agent-manifestcheck and runs it there before the image build,
// and the Containerfile runs it again in the kei-proxy stage. It reads only
// the two files named; it registers nothing and needs no credential.
//
//	agent-manifestcheck <kei-tools.json> <agent.json>
//
// Rules: runtime.LoadToolManifest accepts the file (kei-proxy's strict v3/v4
// check, the one `runtime bootstrap` applies before a tool sync); the schema
// is kei.tool-manifest/v4 (Kei stopped accepting v3 on 2026-12-11), with no
// plan; every tool has a
// harness_executor route (no connector_binding), a service, a source and an
// operation_class; and every tool name is "<toolId>.<name>" for a toolId in
// agent.json. "tools": [] (an agent with no connector tools) is valid.
// Exit 0 when valid, 1 with one line on stderr otherwise, 2 on bad usage.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"strings"

	keiruntime "github.com/HaikeiLabs/kei-connector-runtime/runtime"
)

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: agent-manifestcheck <kei-tools.json> <agent.json>")
		os.Exit(2)
	}
	if err := check(os.Args[1], os.Args[2]); err != nil {
		fmt.Fprintln(os.Stderr, "agent-manifestcheck: "+err.Error())
		os.Exit(1)
	}
	fmt.Println("agent-manifestcheck: ok")
}

func check(manifestPath, agentPath string) error {
	m, err := keiruntime.LoadToolManifest(manifestPath)
	if err != nil {
		return fmt.Errorf("kei-proxy rejects the manifest: %w", err)
	}
	if m.Schema != keiruntime.ToolManifestSchemaV4 {
		return fmt.Errorf("schema must be %s: Kei no longer accepts %s", keiruntime.ToolManifestSchemaV4, keiruntime.ToolManifestSchemaV3)
	}
	b, err := os.ReadFile(agentPath)
	if err != nil {
		return fmt.Errorf("read agent.json: %w", err)
	}
	var agent struct {
		ToolIDs []string `json:"toolIds"`
	}
	if err := json.Unmarshal(b, &agent); err != nil {
		return fmt.Errorf("decode agent.json: %w", err)
	}
	ids := map[string]bool{}
	for _, id := range agent.ToolIDs {
		ids[id] = true
	}
	for i, td := range m.Tools {
		p := fmt.Sprintf("tools[%d]", i)
		if td.Route == nil || td.Route.HarnessExecutor == nil || td.Route.ConnectorBinding != nil {
			return fmt.Errorf("%s: needs a harness_executor route (and no connector_binding)", p)
		}
		if td.Service == "" || td.Source == "" || td.OperationClass == "" {
			return fmt.Errorf("%s: needs service, source and operation_class", p)
		}
		id, _, ok := strings.Cut(td.Name, ".")
		if !ok || !ids[id] {
			return fmt.Errorf("%s: name must be <toolId>.<name> for a toolId in agent.json", p)
		}
	}
	return nil
}
