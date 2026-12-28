// Package agentimage holds the offline checks of the sandbox image's build
// files (Containerfile, build.sh, kei-proxy-launch, _manifestcheck).
package agentimage

import (
	"bytes"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func read(t *testing.T, p string) string {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

func TestContainerfileStatic(t *testing.T) {
	cf := read(t, "Containerfile")
	// Bases are pinned by digest, and every FROM uses one of them.
	for _, arg := range []string{"NODE_IMAGE", "GO_IMAGE"} {
		re := regexp.MustCompile(`(?m)^ARG ` + arg + `=docker\.io/library/[a-z0-9.-]+:[a-z0-9.-]+@sha256:[0-9a-f]{64}$`)
		if !re.MatchString(cf) {
			t.Fatalf("%s is not pinned by digest", arg)
		}
	}
	for _, line := range regexp.MustCompile(`(?m)^FROM .*$`).FindAllString(cf, -1) {
		if !strings.HasPrefix(line, "FROM ${NODE_IMAGE}") && !strings.HasPrefix(line, "FROM ${GO_IMAGE}") {
			t.Fatalf("unpinned %q", line)
		}
	}
	// The pins the owner set.
	for _, want := range []string{"ARG KEI_PROXY_VERSION=0.16.1", "ARG KEI_LIME_PI_COMMIT=a31beab", "ARG PI_VERSION=1.5.2"} {
		if !strings.Contains(cf, want) {
			t.Fatalf("missing pin %q", want)
		}
	}
	// run-task learns the pinned kei-proxy version at build time; provider
	// mode follows it (cmd/runtask providerSupported). Every stage that
	// declares the version declares the same one.
	runtimeStage := cf[strings.Index(cf, "AS runtime\n"):]
	runtimeStage = runtimeStage[:strings.Index(runtimeStage, "\nFROM ")]
	for _, want := range []string{"ARG KEI_PROXY_VERSION=0.16.1", `-ldflags "-s -w -X main.keiProxyVersion=${KEI_PROXY_VERSION}" -o /out/run-task ./cmd/runtask`} {
		if !strings.Contains(runtimeStage, want) {
			t.Fatalf("the runtime stage lacks %q", want)
		}
	}
	for _, m := range regexp.MustCompile(`(?m)^ARG KEI_PROXY_VERSION=(.*)$`).FindAllStringSubmatch(cf, -1) {
		if m[1] != "0.16.1" {
			t.Fatalf("KEI_PROXY_VERSION %q in one stage", m[1])
		}
	}
	// Non-root, a read-only /opt, the credential only as a mount point.
	if !regexp.MustCompile(`(?m)^USER 1000:1000$`).MatchString(cf) {
		t.Fatal("no USER 1000:1000")
	}
	if strings.LastIndex(cf, "USER 1000:1000") < strings.LastIndex(cf, "\nRUN ") {
		t.Fatal("a RUN comes after USER: the final image must end as uid 1000")
	}
	for _, want := range []string{
		"chmod -R u+rwX,go+rX,go-w /opt/agent",
		"mkdir -p /run/kei /sandbox",
		"chown 1000:1000 /sandbox && chmod 0700 /sandbox",
		"COPY policy/kei-tools.json /opt/agent/policy/kei-tools.json",
		"go run ./cmd/agent-manifestcheck /check/kei-tools.json /check/agent.json",
		"npm ci --omit=dev --ignore-scripts",
		"rm -f /usr/local/bin/npm /usr/local/bin/npx",
		"COPY --from=template images/agent/kei-proxy-launch /opt/agent/bin/kei-proxy-launch",
		"COPY --from=runtime /out/run-task /opt/agent/bin/run-task",
		// run-task's layout.ConvLog: the conversation log extension and its redaction.
		"COPY --from=template convlog/convlog.ts convlog/redact.ts convlog/web.ts /opt/agent/convlog/",
		// Pi and the tools run with TZ from the request; the slim image has no
		// zoneinfo, so every Go tool embeds the time zone database.
		"ENV CGO_ENABLED=0 GOFLAGS=\"-mod=readonly -tags=timetzdata\" GOPROXY=file:///gomod GOSUMDB=off GOTOOLCHAIN=local",
		// The driver copies logs out with find, cat and rm.
		"for b in find cat rm; do command -v \"$b\" >/dev/null || exit 1; done",
	} {
		if !strings.Contains(cf, want) {
			t.Fatalf("Containerfile lacks %q", want)
		}
	}
	// No secret is baked in: no credential-like ENV/ARG, no COPY of the
	// credential, its mount point stays empty.
	for line := range strings.SplitSeq(cf, "\n") {
		if regexp.MustCompile(`^(ENV|ARG)\b.*(TOKEN|SECRET|PASSWORD|CREDENTIAL|API_KEY|KEI_SESSION_ID)`).MatchString(line) {
			t.Fatalf("credential-like build setting: %q", line)
		}
		if strings.HasPrefix(line, "COPY") && (strings.Contains(line, "/run/kei") || strings.Contains(line, "credential") || strings.Contains(line, ".env")) {
			t.Fatalf("COPY of a credential path: %q", line)
		}
	}
	if strings.Contains(cf, "kh_live_") {
		t.Fatal("a kh_live_ value in the Containerfile")
	}
}

func TestBuildScriptStatic(t *testing.T) {
	b := read(t, "build.sh")
	for _, want := range []string{
		"git ls-files -co --exclude-standard",
		`(^|/)(\.agent|\.git|node_modules|out)(/|$)`,
		"proxy_rev=${KEI_PROXY_REV:-proxy-v0.16.1}",
		"proxy_version=${KEI_PROXY_VERSION:-0.16.1}",
		`--build-arg "KEI_PROXY_VERSION=$proxy_version"`,
		"lime_rev=${KEI_LIME_PI_REV:-a31beab}",
		"go run ./cmd/agent-manifestcheck",
		"refusing to build",
	} {
		if !strings.Contains(b, want) {
			t.Fatalf("build.sh lacks %q", want)
		}
	}
}

// `kei harness sync --manifest` takes only v2 manifests (route as a string)
// and rejects this template's v3 manifest; tools are registered by kei-proxy
// runtime bootstrap. No build or runtime file may call it.
func TestNoHarnessSync(t *testing.T) {
	for _, f := range []string{"Containerfile", "build.sh", "kei-proxy-launch", "../../scripts/start-kei-proxy.sh", "../../cmd/runtask/main.go"} {
		if strings.Contains(read(t, f), "harness sync") {
			t.Fatalf("%s uses kei harness sync", f)
		}
	}
}

// The launcher registers tools with runtime bootstrap before serve and
// treats kei-proxy's stderr-only tool-sync failure as fatal (exit 4).
func TestLauncherToolSync(t *testing.T) {
	l := read(t, "kei-proxy-launch")
	for _, want := range []string{
		`"$bin" runtime bootstrap`,
		`'^runtime bootstrap: tool sync:'`,
		`'^runtime bootstrap: tool manifest:'`,
		`fail "tool_sync_failed: kei-proxy runtime bootstrap did not register the tools" 4`,
	} {
		if !strings.Contains(l, want) {
			t.Fatalf("launcher lacks %q", want)
		}
	}
	if strings.Index(l, "runtime bootstrap >") > strings.Index(l, `serve) exec "$bin" serve`) {
		t.Fatal("serve is exec'd before bootstrap")
	}
}

// manifestChecker builds _manifestcheck inside a git archive of the pinned
// kei-connector-runtime (so it calls kei-proxy's real LoadToolManifest).
// Skipped without a checkout: the module is private.
func manifestChecker(t *testing.T) string {
	t.Helper()
	repo := os.Getenv("KEI_CONNECTOR_RUNTIME")
	if repo == "" {
		t.Skip("set KEI_CONNECTOR_RUNTIME to a kei-connector-runtime checkout to run the manifest checks")
	}
	if _, err := os.Stat(filepath.Join(repo, ".git")); err != nil {
		t.Skip("no kei-connector-runtime checkout; set KEI_CONNECTOR_RUNTIME to run the manifest checks")
	}
	tag := os.Getenv("KEI_PROXY_REV")
	if tag == "" {
		tag = "020b39b423e2eb6e4f19848814fdb3ccc175275c"
	}
	src := t.TempDir()
	archive := exec.Command("git", "-C", repo, "archive", "--format=tar", tag)
	untar := exec.Command("tar", "-x", "-C", src)
	var err error
	if untar.Stdin, err = archive.StdoutPipe(); err != nil {
		t.Fatal(err)
	}
	if err := untar.Start(); err != nil {
		t.Fatal(err)
	}
	if err := archive.Run(); err != nil {
		t.Fatalf("git archive %s: %v", tag, err)
	}
	if err := untar.Wait(); err != nil {
		t.Fatal(err)
	}
	dir := filepath.Join(src, "cmd", "agent-manifestcheck")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "main.go"), []byte(read(t, filepath.Join("_manifestcheck", "main.go"))), 0o644); err != nil {
		t.Fatal(err)
	}
	bin := filepath.Join(t.TempDir(), "agent-manifestcheck")
	build := exec.Command("go", "build", "-o", bin, "./cmd/agent-manifestcheck")
	build.Dir = src
	build.Env = append(os.Environ(), "GOFLAGS=-mod=mod")
	if out, err := build.CombinedOutput(); err != nil {
		t.Fatalf("build checker: %v\n%s", err, out)
	}
	return bin
}

func TestToolManifestWithKeiProxyLoader(t *testing.T) {
	bin := manifestChecker(t)
	dir := t.TempDir()
	agent := filepath.Join(dir, "agent.json")
	// A fixed agent for the made-up manifests below, not this repo's agent.
	if err := os.WriteFile(agent, []byte(`{"id":"example","toolIds":["inbox"]}`), 0o644); err != nil {
		t.Fatal(err)
	}
	const tool = `"name":"inbox.gmail_read","service":"gmail","source":"pi_agent_template","operation_class":"read"`
	const route = `"route":{"harness_executor":{"executor":"pi-agent-template","registration":"inbox.gmail_read"}}`
	cases := []struct {
		name, body string
		ok         bool
	}{
		{"repo manifest", read(t, filepath.Join("..", "..", "policy", "kei-tools.json")), true},
		{"no connector tools (socials)", `{"schema":"kei.tool-manifest/v4","tools":[]}`, true},
		{"v4 with sync_mode merge", `{"schema":"kei.tool-manifest/v4","sync_mode":"merge","tools":[]}`, true},
		{"v4 with a bad sync_mode", `{"schema":"kei.tool-manifest/v4","sync_mode":"all","tools":[]}`, false},
		{"v4 harness tool with plan", `{"schema":"kei.tool-manifest/v4","tools":[{` + tool + `,` + route + `,"plan":{}}]}`, false},
		{"v3 (Kei no longer accepts it)", `{"schema":"kei.tool-manifest/v3","tools":[]}`, false},
		{"v2 string route", `{"schema":"kei.tool-manifest/v2","tools":[{` + tool + `,"route":"harness_executor"}]}`, false},
		{"no route", `{"schema":"kei.tool-manifest/v4","tools":[{` + tool + `}]}`, false},
		{"no service", `{"schema":"kei.tool-manifest/v4","tools":[{"name":"inbox.gmail_read","source":"s","operation_class":"read",` + route + `}]}`, false},
		{"hyphen in source", `{"schema":"kei.tool-manifest/v4","tools":[{"name":"inbox.gmail_read","service":"gmail","source":"pi-agent-template","operation_class":"read",` + route + `}]}`, false},
		{"unknown field", `{"schema":"kei.tool-manifest/v4","tools":[],"extra":1}`, false},
		{"tool not in toolIds", `{"schema":"kei.tool-manifest/v4","tools":[{"name":"socials.post","service":"x","source":"s","operation_class":"read",` + route + `}]}`, false},
	}
	for _, tc := range cases {
		p := filepath.Join(dir, "m.json")
		if err := os.WriteFile(p, []byte(tc.body), 0o644); err != nil {
			t.Fatal(err)
		}
		a := agent
		if tc.name == "repo manifest" {
			// The repo's own manifest goes with the repo's own agent.json,
			// whatever its tools.
			a = filepath.Join("..", "..", "agent.json")
		}
		var stderr bytes.Buffer
		cmd := exec.Command(bin, p, a)
		cmd.Stderr = &stderr
		err := cmd.Run()
		if (err == nil) != tc.ok {
			t.Fatalf("%s: err %v, want ok=%v: %s", tc.name, err, tc.ok, stderr.String())
		}
	}
}
