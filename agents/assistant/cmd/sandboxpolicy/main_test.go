package main

import (
	"bytes"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

const modelURL = "https://models.example.test/v1"

func gen(t *testing.T, args ...string) (int, string, string) {
	t.Helper()
	var out, errb bytes.Buffer
	code := run(args, &out, &errb)
	return code, out.String(), errb.String()
}

type policy struct {
	Version    int `json:"version"`
	Filesystem struct {
		IncludeWorkdir bool     `json:"include_workdir"`
		ReadOnly       []string `json:"read_only"`
		ReadWrite      []string `json:"read_write"`
	} `json:"filesystem"`
	Landlock        map[string]string `json:"landlock"`
	Process         map[string]string `json:"process"`
	NetworkPolicies map[string]struct {
		Name      string `json:"name"`
		Endpoints []struct {
			Host        string   `json:"host"`
			Port        int      `json:"port"`
			Protocol    string   `json:"protocol"`
			Enforcement string   `json:"enforcement"`
			Access      string   `json:"access"`
			AllowedIPs  []string `json:"allowed_ips"`
			Rules       []struct {
				Allow struct{ Method, Path string } `json:"allow"`
			} `json:"rules"`
		} `json:"endpoints"`
		Binaries []struct{ Path string } `json:"binaries"`
	} `json:"network_policies"`
}

func parse(t *testing.T, s string) policy {
	t.Helper()
	var p policy
	dec := json.NewDecoder(strings.NewReader(s))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&p); err != nil {
		t.Fatalf("policy JSON: %v\n%s", err, s)
	}
	return p
}

// The tests use a fixed agent, written here, not this repo's agent, so they
// pass unchanged in any repo made from the template, whatever its tools. Only
// TestCommittedExampleIsCurrent reads the real agent.
const (
	fixtureAgentJSON = `{"id":"fixture","version":"0.1.0","instructions":"skill/SKILL.md","modelProfileId":"default","toolIds":["inbox"],"keiGroup":"pi-agent-fixture"}`
	fixtureKeiTools  = `{"schema":"kei.tool-manifest/v3","tools":[{"name":"inbox.gmail_read","service":"gmail","source":"pi_agent_template","operation_class":"read","route":{"harness_executor":{"executor":"pi-agent-template","registration":"inbox.gmail_read"}},"enabled":true}]}`
)

// fixedAgent is the test agent: one tool, inbox, on the gmail service.
func fixedAgent(t *testing.T) string { return agentWith(t, fixtureKeiTools) }

// agentWith writes the fixed agent (agent.json, skill/, tools/inbox/) into a
// temp dir with the given kei-tools.json ("" for none).
func agentWith(t *testing.T, keiTools string) string {
	t.Helper()
	dir := t.TempDir()
	for _, d := range []string{"skill", "tools/inbox", "policy"} {
		if err := os.MkdirAll(filepath.Join(dir, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	files := map[string]string{"agent.json": fixtureAgentJSON, "skill/SKILL.md": "---\nname: fixture\ndescription: test agent\n---\n# Fixture\n"}
	if keiTools != "" {
		files["policy/kei-tools.json"] = keiTools
	}
	for f, body := range files {
		if err := os.WriteFile(filepath.Join(dir, f), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	return dir
}

func TestAgentPolicy(t *testing.T) {
	code, out, msg := gen(t, "--agent", fixedAgent(t), "--model-endpoint", modelURL, "--model-allowed-ip", "100.64.0.10")
	if code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
	p := parse(t, out)
	if p.Version != 1 || p.Filesystem.IncludeWorkdir || p.Landlock["compatibility"] != "hard_requirement" || p.Process["run_as_user"] != "1000" {
		t.Fatalf("header %+v", p)
	}
	for _, rw := range p.Filesystem.ReadWrite {
		if strings.HasPrefix(rw, "/opt") || strings.HasPrefix(rw, "/run") || rw == "/" {
			t.Fatalf("writable %s", rw)
		}
	}
	for _, want := range []string{"/opt/agent", "/run/kei", "/opt/kei", "/opt/pi", "/opt/kei-lime-pi"} {
		if !contains(p.Filesystem.ReadOnly, want) {
			t.Fatalf("read_only lacks %s", want)
		}
	}
	if len(p.NetworkPolicies) != 3 {
		t.Fatalf("rules %v", p.NetworkPolicies)
	}
	// One binary per rule; run-task, shells and bash are in no rule.
	bins := map[string]string{}
	for name, r := range p.NetworkPolicies {
		if len(r.Binaries) != 1 {
			t.Fatalf("%s binaries %v", name, r.Binaries)
		}
		bins[name] = r.Binaries[0].Path
		for _, e := range r.Endpoints {
			if e.Protocol != "rest" || e.Enforcement != "NETWORK_ENFORCEMENT_MODE_ENFORCE" {
				t.Fatalf("%s endpoint %+v", name, e)
			}
		}
	}
	if bins["kei_control_plane"] != keiProxyBin || bins["model"] != nodeBin || bins["tool_inbox_gmail"] != "/opt/agent/tools/bin/inbox-real" {
		t.Fatalf("binaries %v", bins)
	}
	kp := p.NetworkPolicies["kei_control_plane"].Endpoints
	if len(kp) != 1 || kp[0].Host != "app.haikeilabs.com" || kp[0].Port != 443 || kp[0].Access != "NETWORK_ACCESS_PRESET_FULL" {
		t.Fatalf("kei endpoint %+v", kp)
	}
	m := p.NetworkPolicies["model"].Endpoints
	if len(m) != 1 || m[0].Host != "models.example.test" || m[0].Access != "" || len(m[0].AllowedIPs) != 1 || m[0].AllowedIPs[0] != "100.64.0.10/32" {
		t.Fatalf("model endpoint %+v", m)
	}
	if len(m[0].Rules) != 2 || m[0].Rules[0].Allow.Method != "GET" || m[0].Rules[0].Allow.Path != "/v1/models" ||
		m[0].Rules[1].Allow.Method != "POST" || m[0].Rules[1].Allow.Path != "/v1/chat/completions" {
		t.Fatalf("model rules %+v", m[0].Rules)
	}
	g := p.NetworkPolicies["tool_inbox_gmail"].Endpoints
	if len(g) != 1 || g[0].Host != "gmail.googleapis.com" || len(g[0].Rules) != 2 || g[0].Rules[0].Allow.Method != "GET" || g[0].Rules[1].Allow.Method != "GET" {
		t.Fatalf("gmail %+v", g)
	}
}

func TestNoConnectorMeansNoToolRule(t *testing.T) {
	for _, tools := range []string{"", `{"schema":"kei.tool-manifest/v3","tools":[]}`} {
		code, out, msg := gen(t, "--agent", agentWith(t, tools), "--model-endpoint", modelURL)
		if code != 0 {
			t.Fatalf("exit %d: %s", code, msg)
		}
		p := parse(t, out)
		if len(p.NetworkPolicies) != 2 || p.NetworkPolicies["model"].Endpoints[0].AllowedIPs != nil {
			t.Fatalf("rules %v", p.NetworkPolicies)
		}
	}
}

func TestRefusals(t *testing.T) {
	unknown := agentWith(t, `{"tools":[{"name":"inbox.read","service":"outlook"}]}`)
	cases := []struct {
		reason string
		args   []string
	}{
		{"unknown_service", []string{"--agent", unknown, "--model-endpoint", modelURL}},
		{"kei_tools_invalid", []string{"--agent", agentWith(t, `{"tools":[{"name":"noprefix","service":"gmail"}]}`), "--model-endpoint", modelURL}},
		{"kei_tools_invalid", []string{"--agent", agentWith(t, `nope`), "--model-endpoint", modelURL}},
		{"agent_invalid", []string{"--agent", t.TempDir(), "--model-endpoint", modelURL}},
		{"bad_model_endpoint", []string{"--agent", fixedAgent(t), "--model-endpoint", "http://models.example.test/v1"}},
		{"bad_model_endpoint", []string{"--agent", fixedAgent(t), "--model-endpoint", "https://u:p@models.example.test/v1"}},
		{"bad_model_endpoint", []string{"--agent", fixedAgent(t), "--model-endpoint", "https://models.example.test/v1?x=1"}},
		{"bad_model_endpoint", []string{"--agent", fixedAgent(t), "--model-endpoint", "https://*.example.test/v1"}},
		{"bad_allowed_ip", []string{"--agent", fixedAgent(t), "--model-endpoint", modelURL, "--model-allowed-ip", "127.0.0.1/32"}},
		{"bad_allowed_ip", []string{"--agent", fixedAgent(t), "--model-endpoint", modelURL, "--model-allowed-ip", "169.254.169.254"}},
		{"bad_allowed_ip", []string{"--agent", fixedAgent(t), "--model-endpoint", modelURL, "--model-allowed-ip", "0.0.0.0/0"}},
		{"bad_allowed_ip", []string{"--agent", fixedAgent(t), "--model-endpoint", modelURL, "--model-allowed-ip", "nope"}},
		{"bad_allowed_ip", []string{"--agent", fixedAgent(t), "--model-endpoint", "https://10.1.2.3/v1"}},
		{"bad_control_plane", []string{"--agent", fixedAgent(t), "--model-endpoint", modelURL, "--control-plane", "http://kei.example.test"}},
	}
	for _, tc := range cases {
		code, out, msg := gen(t, tc.args...)
		if code != 1 || out != "" || !strings.HasPrefix(msg, "sandboxpolicy: "+tc.reason) {
			t.Fatalf("%v: exit %d %q, want %s", tc.args, code, msg, tc.reason)
		}
	}
	if code, _, _ := gen(t, "--agent", fixedAgent(t)); code != 2 {
		t.Fatalf("missing endpoint: exit %d", code)
	}
}

func TestModelPortAndPath(t *testing.T) {
	code, out, _ := gen(t, "--agent", fixedAgent(t), "--model-endpoint", "https://10.1.2.3:8443/openai/v1/", "--model-allowed-ip", "10.1.2.3/32")
	if code != 0 {
		t.Fatal(code)
	}
	m := parse(t, out).NetworkPolicies["model"].Endpoints[0]
	if m.Host != "10.1.2.3" || m.Port != 8443 || m.Rules[1].Allow.Path != "/openai/v1/chat/completions" {
		t.Fatalf("%+v", m)
	}
}

// The YAML form says the same as the JSON form, and the openshell CLI
// accepts it (when it is installed; CI skips this part).
func TestYAMLMatchesAndLints(t *testing.T) {
	code, y, _ := gen(t, "--agent", fixedAgent(t), "--model-endpoint", modelURL, "--model-allowed-ip", "100.64.0.10/32", "--format", "yaml")
	if code != 0 {
		t.Fatal(code)
	}
	for _, want := range []string{
		"filesystem_policy:", "compatibility: hard_requirement", `run_as_user: "1000"`,
		`- path: "/opt/kei/bin/kei-proxy"`, `- path: "/usr/local/bin/node"`, `- path: "/opt/agent/tools/bin/inbox-real"`,
		`allowed_ips: ["100.64.0.10/32"]`, "method: POST", `path: "/v1/chat/completions"`, "enforcement: enforce",
	} {
		if !strings.Contains(y, want) {
			t.Fatalf("yaml lacks %q:\n%s", want, y)
		}
	}
	cli := os.Getenv("OPENSHELL_CLI")
	if cli == "" {
		var err error
		if cli, err = exec.LookPath("openshell"); err != nil {
			t.Skip("openshell CLI not installed; set OPENSHELL_CLI to lint")
		}
	}
	f := filepath.Join(t.TempDir(), "p.yaml")
	if err := os.WriteFile(f, []byte(y), 0o644); err != nil {
		t.Fatal(err)
	}
	out, err := exec.Command(cli, "policy", "lint", f).CombinedOutput()
	if err != nil {
		t.Fatalf("openshell policy lint: %v\n%s", err, out)
	}
}

// policy/openshell/example.json and .yaml are this generator's output for
// the template agent with a placeholder model endpoint.
func TestCommittedExampleIsCurrent(t *testing.T) {
	args := []string{"--agent", "../..", "--model-endpoint", modelURL, "--model-allowed-ip", "100.64.0.10/32"}
	for _, f := range []struct{ file, format string }{{"example.json", "json"}, {"example.yaml", "yaml"}} {
		_, out, _ := gen(t, append(args, "--format", f.format)...)
		b, err := os.ReadFile(filepath.Join("..", "..", "policy", "openshell", f.file))
		if err != nil {
			t.Fatal(err)
		}
		if string(b) != out {
			t.Fatalf("policy/openshell/%s is stale; regenerate it (see policy/openshell/README.md)", f.file)
		}
	}
}

// With --kei-provider the kei-runtime provider profile supplies kei-proxy's
// control-plane rule (exact routes), so the policy has none of its own.
func TestKeiProviderDropsControlPlaneRule(t *testing.T) {
	code, out, msg := gen(t, "--agent", fixedAgent(t), "--model-endpoint", modelURL, "--kei-provider")
	if code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
	p := parse(t, out)
	if _, ok := p.NetworkPolicies["kei_control_plane"]; ok || len(p.NetworkPolicies) != 2 {
		t.Fatalf("rules %v", p.NetworkPolicies)
	}
	for _, r := range p.NetworkPolicies {
		if r.Binaries[0].Path == keiProxyBin {
			t.Fatal("a kei-proxy rule is left")
		}
	}
	_, y, _ := gen(t, "--agent", fixedAgent(t), "--model-endpoint", modelURL, "--kei-provider", "--format", "yaml")
	if strings.Contains(y, "kei_control_plane") || strings.Contains(y, keiProxyBin) {
		t.Fatal("yaml keeps the control-plane rule")
	}
}

func TestSearchServiceReachesOnePathOfOneHost(t *testing.T) {
	code, out, msg := gen(t, "--agent", agentWith(t, strings.NewReplacer(`"service":"gmail"`, `"service":"brave_search"`).Replace(fixtureKeiTools)), "--model-endpoint", modelURL)
	if code != 0 {
		t.Fatalf("exit %d: %s", code, msg)
	}
	r, ok := parse(t, out).NetworkPolicies["tool_inbox_brave_search"]
	if !ok || len(r.Endpoints) != 1 || len(r.Binaries) != 1 || r.Binaries[0].Path != "/opt/agent/tools/bin/inbox-real" {
		t.Fatalf("%+v", r)
	}
	e := r.Endpoints[0]
	if e.Host != "api.search.brave.com" || e.Port != 443 || e.Access != "" || len(e.Rules) != 1 || e.Rules[0].Allow.Method != "GET" || e.Rules[0].Allow.Path != "/res/v1/web/search" {
		t.Fatalf("%+v", e)
	}
}
