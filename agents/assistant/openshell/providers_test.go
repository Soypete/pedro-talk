// Package openshell holds checks of the OpenShell provider profiles in
// openshell/providers.
package openshell

import (
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

const profile = "providers/kei-runtime.yaml"

func readFile(t *testing.T, p string) string {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

var ruleRe = regexp.MustCompile(`(?m)^\s+- allow: \{ method: (GET|POST|PUT|DELETE|PATCH), path: "([^"]+)" \}$`)

func rules(t *testing.T) map[string]string {
	t.Helper()
	m := map[string]string{}
	for _, r := range ruleRe.FindAllStringSubmatch(readFile(t, profile), -1) {
		m[r[2]] = r[1]
	}
	return m
}

func TestKeiRuntimeProfileShape(t *testing.T) {
	p := readFile(t, profile)
	for _, want := range []string{
		"id: kei-runtime\n", "category: other\n",
		"  - name: runtime_token\n", "    env_vars: [KEI_RUNTIME_TOKEN]\n", "    required: true\n",
		"    auth_style: bearer\n", "    header_name: authorization\n",
		"  - host: app.haikeilabs.com\n", "    port: 443\n", "    protocol: rest\n", "    enforcement: enforce\n",
	} {
		if !strings.Contains(p, want) {
			t.Fatalf("profile lacks %q", want)
		}
	}
	// The binary is the image's kei-proxy and nothing else.
	if !strings.Contains(p, "\nbinaries: [/opt/kei/bin/kei-proxy]\n") {
		t.Fatal("binaries must be exactly [/opt/kei/bin/kei-proxy]")
	}
	if !strings.Contains(readFile(t, "../images/agent/Containerfile"), "/opt/kei/bin/kei-proxy") {
		t.Fatal("the Containerfile no longer installs /opt/kei/bin/kei-proxy")
	}
	// No access preset, no path wider than one segment (comments aside).
	if !strings.Contains(p, "\n    path: \"/api/v1/**\"\n") {
		t.Fatal("the endpoint must bind the credential to /api/v1/**")
	}
	var body []string
	for line := range strings.SplitSeq(p, "\n") {
		if l := strings.TrimSpace(line); !strings.HasPrefix(l, "#") && l != `path: "/api/v1/**"` {
			body = append(body, line)
		}
	}
	if b := strings.Join(body, "\n"); strings.Contains(b, "access:") || strings.Contains(b, "**") {
		t.Fatal("no access preset and no ** in the kei-runtime profile")
	}
	r := rules(t)
	if len(r) != 22 {
		t.Fatalf("%d rules, want 22", len(r))
	}
	// Every rule is documented in the header with its source location.
	for path := range r {
		doc := strings.NewReplacer("/*/services/*", "/<user>/services/<service>",
			"model-profiles/*", "model-profiles/<profile id>",
			"connectorCredentials/*:resolve", "connectorCredentials/<connector id>:resolve",
			"organizations/*/workspaces/*/data-connectors/*/", "organizations/<org>/workspaces/<ws>/data-connectors/<connector>/").Replace(path)
		if !regexp.MustCompile(`(?m)^#\s+` + r[path] + `\s+` + regexp.QuoteMeta(doc) + `(\s|$)`).MatchString(p) {
			t.Fatalf("rule %s %s is not in the header list", r[path], path)
		}
	}
}

// uncalled are client paths kei-proxy has code for but no command calls, at
// proxy-v0.16.0 (its docs/openshell.md "Control-plane endpoints"): no rule
// allows them.
var uncalled = map[string]bool{
	"/api/v1/runtime/subject-attributes:resolve": true, // runtime/policy_client.go ResolveSubject
}

// Every control-plane path literal kei-proxy has, at the pinned tag, is
// covered by a rule unless no command calls it. Needs a kei-connector-runtime
// checkout (private).
func TestKeiRuntimeProfileCoversKeiProxy(t *testing.T) {
	home, _ := os.UserHomeDir()
	repo := os.Getenv("KEI_CONNECTOR_RUNTIME")
	if repo == "" {
		repo = filepath.Join(home, "code", "haikei", "kei-connector-runtime")
	}
	tag := os.Getenv("KEI_PROXY_REV")
	if tag == "" {
		tag = "020b39b423e2eb6e4f19848814fdb3ccc175275c"
	}
	if _, err := os.Stat(filepath.Join(repo, ".git")); err != nil {
		t.Skipf("no checkout at %s; set KEI_CONNECTOR_RUNTIME", repo)
	}
	coversKeiProxy(t, repo, tag)
}

func coversKeiProxy(t *testing.T, repo, ref string) {
	out, err := exec.Command("git", "-C", repo, "grep", "-hoE", `"/api/v1/[^"]*"`, ref, "--", "*.go", ":!*_test.go").Output()
	if err != nil {
		t.Fatalf("git grep: %v", err)
	}
	// In commented-out code at proxy-v0.16.0 (runtime/model_profile.go:245-334).
	excluded := map[string]bool{`"/api/v1/model-profiles/"`: true, `"/api/v1/model-profiles/resolve/"`: true}
	r := rules(t)
	for lit := range strings.FieldsSeq(string(out)) {
		if excluded[lit] {
			continue
		}
		l := strings.Trim(lit, `"`)
		covered := false
		for path := range r {
			// "*" is one path segment (or the rest of one, as in "*:resolve").
			glob := regexp.MustCompile("^" + strings.ReplaceAll(regexp.QuoteMeta(path), `\*`, `[^/]+`) + "$")
			if path == l || glob.MatchString(l) || (strings.HasSuffix(l, "/") && strings.HasPrefix(path, l)) {
				covered = true
			}
		}
		switch {
		case uncalled[l] && covered:
			t.Errorf("a rule allows %s, which no kei-proxy command calls", l)
		case !uncalled[l] && !covered:
			t.Errorf("kei-proxy %s calls %s, which no rule covers", ref, l)
		}
	}
}

func TestKeiRuntimeProfileLints(t *testing.T) {
	cli := os.Getenv("OPENSHELL_CLI")
	if cli == "" {
		var err error
		if cli, err = exec.LookPath("openshell"); err != nil {
			t.Skip("openshell CLI not installed; set OPENSHELL_CLI")
		}
	}
	// lint checks against the gateway too: once the profile is imported, its
	// only diagnostic is "already exists" (update it with scripts/update-kei-profile.sh).
	out, err := exec.Command(cli, "provider", "profile", "lint", "-f", profile).CombinedOutput()
	if err == nil {
		return
	}
	if strings.Contains(string(out), "No active gateway") {
		t.Skip("openshell has no active gateway (profile lint needs one); set XDG_CONFIG_HOME or select a gateway")
	}
	var errs []string
	for line := range strings.SplitSeq(string(out), "\n") {
		if strings.HasPrefix(strings.TrimSpace(line), "error ") && !strings.Contains(line, "already exists") {
			errs = append(errs, line)
		}
	}
	if len(errs) > 0 || !strings.Contains(string(out), "already exists") {
		t.Fatalf("lint: %v\n%s", err, out)
	}
	t.Log("profile already imported on this gateway; no other lint errors")
}
