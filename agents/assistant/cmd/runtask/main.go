// Command runtask is the OpenShell sandbox entry point, installed as
// /opt/agent/bin/run-task in the agent image (images/agent/Containerfile).
// The driver runs it once per task with `openshell sandbox exec`.
//
// Contract: the assistant contract v1 (testdata/assistant/README.md, shared
// with the Python worker; contract.go checks both lines with the same codes).
//
//	stdin:  ONE request line {"schema":"pedro.assistant-request/v1",
//	        "correlation_id", "task", "context":{"now","time_zone","history","active"}}
//	stdout: ONE result line {"schema":"pedro.assistant-result/v1",
//	        "correlation_id", "status", "say", "reason", "proposal", "draft"}
//	exit:   0 for ok and refused, 1 for error. If no valid correlation_id can
//	        be read from stdin, nothing is written to stdout and the exit is 2.
//	        Logs go to stderr and never carry a credential.
//
// A bad request that still has a valid correlation_id is answered with
// status error and reason request_<code> (request_bad_value, ...).
//
// Deadline: one deadline for the whole run (layout.Deadline, 80 s in the
// image), shorter than the driver's 90 s, so the driver always gets a result
// line. kei-proxy start-up, the model profile and Pi share it. When it passes,
// Pi and its descendants are killed and kei-proxy is stopped, within maxStop
// (process.go). The answer does not wait for a child that cannot be stopped.
//
// Steps: check the request; choose the credential source; start kei-proxy
// serve through /opt/agent/bin/kei-proxy-launch, the only reader of the
// credential, in its own process group with an environment that holds no
// token; wait for its owner-only socket; resolve Pi's model from the Kei
// model profile (kei-proxy-launch model-profile | resolvemodel
// --profile-json -); build a fresh worktree for the run (agent.json, skill/,
// the tool shims, out/); run Pi non-interactively with the agent's skill, the
// guard, kei-lime-pi in tokenless owner mode and the conversation log
// extension, without a session file; read the skill's result file
// out/<run_id>.json, check it as a result line and answer with it; stop
// kei-proxy; remove the worktree.
//
// The skill's result file is the result line's own fields with run_id in
// place of schema and correlation_id:
//
//	{"run_id", "status", "say", "reason", "proposal", "draft"}
//
// run-task makes say one line (whitespace runs become one space) and fits it
// to 500 characters and 512 bytes at a sentence end, then checks the whole
// result. A result file that breaks the contract is answered with status
// error and reason result_<code>. The first valid result file ends the run:
// run-task stops Pi and answers with it, also when Pi fails. Every answer
// carries the request's correlation_id.
//
// Conversation log: only with --conversation-log, for debugging. Without it
// no conversation text is written: no log, and nothing that Pi or kei-proxy
// prints goes to stderr. Pi always runs with --no-session. With the flag, the
// convlog extension (loaded last) writes each event to
// <Work>/logs/<correlation_id>.jsonl, 0600 in a 0700 directory, outside the worktree, where the guard lets Pi neither read
// nor write. run-task adds a run_start and a run_end line (codes and timings
// only), so a run that is killed still ends its log. The driver copies the
// log out after every run and removes it.
//
// Credential source, chosen from run-task's own environment:
//   - provider: an OpenShell kei-runtime provider is attached, so
//     KEI_RUNTIME_TOKEN holds an OpenShell placeholder
//     (openshell:resolve:env:[v<revision>_|s<64 hex>_]KEI_RUNTIME_TOKEN) that
//     the sandbox proxy swaps for the token only on kei-proxy's requests to
//     the Kei control plane. run-task passes the placeholder, and
//     KEI_RUNTIME_TOKEN_SOURCE=openshell, to the launcher only, and the
//     launcher reads no file. kei-proxy before 0.16.0 rejects a
//     placeholder (it checks for kh_live_ locally), so in an image whose
//     kei-proxy is older than firstProviderRelease (layout.ProviderOK) this
//     mode stops with provider_unsupported.
//   - file (the fallback): the credential is mounted read-only at
//     /run/kei/credential and only the launcher reads it.
//
// Any other KEI_RUNTIME_TOKEN value, and any KEI_SESSION_ID, is refused
// (env_token_forbidden). Pi and its tools never get either variable: their
// environment is built here from an allowlist.
package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
	"unicode/utf8"

	"github.com/HaikeiLabs/pi-agent-template/internal/agentdef"
	"github.com/HaikeiLabs/pi-agent-template/internal/openshell"
	"github.com/HaikeiLabs/pi-agent-template/internal/piflags"
)

const (
	maxResultFile = 64 << 10
	maxPiOutput   = 1 << 20
	defaultCP     = "https://app.haikeilabs.com"
	proxyListen   = "127.0.0.1:18787"
	runIDHexBytes = 6
)

// layout is where run-task finds everything. main uses imageLayout; tests use
// stubs.
type layout struct {
	AgentDir   string   // agent.json, skill/, guard/guard.ts, bin/shim.sh, tools/bin/, policy/kei-tools.json
	KeiLimePi  string   // kei-lime-pi package dir (a Pi extension)
	ConvLog    string   // the conversation log extension (convlog.ts)
	KeepLog    bool     // --conversation-log: write one, and relay what children print
	Pi         []string // argv prefix that runs Pi
	Launcher   string   // kei-proxy-launch
	KeiProxy   string   // kei-proxy binary (given to the launcher)
	Resolver   string   // resolvemodel
	Credential string   // the mounted Kei runtime credential (never opened here)
	Work       string   // writable root: kei/, pi/, home/, runs/, logs/
	SystemPath string   // PATH tail for Pi and the launcher
	KeiReady   time.Duration
	// Deadline bounds the whole run. It must stay shorter than the driver's.
	Deadline time.Duration
	// ProviderOK: the image's kei-proxy accepts an OpenShell credential
	// placeholder as its runtime token (providerSupported).
	ProviderOK bool
	Sys        system // signals and the process list
}

// firstProviderRelease is the first kei-proxy release that accepts an
// OpenShell placeholder with KEI_RUNTIME_TOKEN_SOURCE=openshell. The image
// pins at least this one (images/agent/Containerfile and build.sh).
const firstProviderRelease = "0.16.0"

// keiProxyVersion is the image's pinned kei-proxy version, set at build time
// (-ldflags "-X main.keiProxyVersion=${KEI_PROXY_VERSION}"). Empty in tests
// and in a plain go build: provider mode is then off.
var keiProxyVersion = ""

// providerSupported reports whether kei-proxy version (MAJOR.MINOR.PATCH) is
// at least first. An empty, unparsable or pre-release version never is.
func providerSupported(version, first string) bool {
	v, ok := parseRelease(version)
	f, okf := parseRelease(first)
	if !ok || !okf {
		return false
	}
	for i := range v {
		if v[i] != f[i] {
			return v[i] > f[i]
		}
	}
	return true
}

var releaseRe = regexp.MustCompile(`^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$`)

func parseRelease(s string) ([3]int, bool) {
	var r [3]int
	m := releaseRe.FindStringSubmatch(s)
	if m == nil {
		return r, false
	}
	for i := range r {
		r[i], _ = strconv.Atoi(m[i+1])
	}
	return r, true
}

var imageLayout = layout{
	AgentDir:   "/opt/agent",
	KeiLimePi:  "/opt/kei-lime-pi",
	ConvLog:    "/opt/agent/convlog/convlog.ts",
	Pi:         []string{"/usr/local/bin/node", "/opt/pi/bin/pi"},
	Launcher:   "/opt/agent/bin/kei-proxy-launch",
	KeiProxy:   "/opt/kei/bin/kei-proxy",
	Resolver:   "/opt/agent/libexec/resolvemodel",
	Credential: "/run/kei/credential",
	Work:       "/sandbox",
	SystemPath: "/usr/local/bin:/usr/bin:/bin",
	KeiReady:   45 * time.Second, // covers runtime bootstrap (15s timeout) and serve start-up
	Deadline:   80 * time.Second, // the driver stops at 90 s
	ProviderOK: providerSupported(keiProxyVersion, firstProviderRelease),
	Sys:        hostSystem,
}

func main() {
	l := imageLayout
	l.KeepLog = keepLog(os.Args[1:])
	os.Exit(run(os.Stdin, os.Stdout, os.Stderr, os.Environ(), l))
}

// keepLog reports whether the driver asked for a conversation log.
func keepLog(args []string) bool { return slices.Contains(args, "--conversation-log") }

// failure is an error answer with a reason code and an optional spoken text.
type failure struct{ reason, say string }

func (f failure) Error() string { return f.reason }

func fail(reason, say string) error { return failure{reason, say} }

const defaultErrorSay = "The assistant could not finish this task."

var (
	connectorRe  = regexp.MustCompile(`^KEI_[A-Z0-9_]+_CONNECTOR_ID$`)
	connectorVal = regexp.MustCompile(`^[A-Za-z0-9_-]{1,128}$`)
	uuidRe       = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
)

// Variables passed from run-task's environment to the launcher and Pi when
// set: OpenShell's CA bundle for inspected TLS egress, proxies, time zone.
var passThrough = []string{
	"SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE",
	"GIT_SSL_CAINFO", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy", "TZ",
}

// searchKeyEnv holds OpenShell's placeholder for the web tool's search key when
// the sandbox has the search provider (openshell/providers/brave-search.yaml).
const searchKeyEnv = "BRAVE_SEARCH_API_KEY"

// isPlaceholder reports whether v is an OpenShell placeholder for
// KEI_RUNTIME_TOKEN: the same set kei-proxy accepts.
func isPlaceholder(v string) bool { return openshell.IsPlaceholder(v, "KEI_RUNTIME_TOKEN") }

func run(stdin io.Reader, stdout, stderr io.Writer, environ []string, l layout) int {
	// Children log from their own goroutines, and one that could not be
	// stopped may still do so after run returns.
	var logMu sync.Mutex
	ended := false
	logf := func(format string, a ...any) {
		logMu.Lock()
		defer logMu.Unlock()
		if !ended {
			fmt.Fprintf(stderr, "run-task: "+format+"\n", a...)
		}
	}
	defer func() {
		logMu.Lock()
		defer logMu.Unlock()
		ended = true
	}()
	start := time.Now()
	ctx, cancel := context.WithTimeout(context.Background(), l.Deadline)
	defer cancel()

	input := make(chan []byte, 1)
	go func() {
		b, _ := io.ReadAll(io.LimitReader(stdin, maxLineBytes+1))
		input <- b
	}()
	var data []byte
	select {
	case data = <-input:
	case <-ctx.Done():
		logf("stdin was not closed before the deadline: no answer")
		return 2
	}
	req, err := DecodeRequest(data)
	cid := req.CorrelationID
	if err != nil {
		cid = salvageCorrelationID(data, err)
		if cid == "" {
			logf("request refused (%s) and it has no valid correlation_id: no answer", err)
			return 2
		}
		err = fail("request_"+err.Error(), "")
	}
	clog := convLog{path: filepath.Join(l.Work, "logs", cid+".jsonl"), cid: cid, logf: logf}

	var res Result
	if err == nil {
		if l.KeepLog {
			err = clog.open()
		}
		if err == nil {
			clog.write("run_start", map[string]any{"deadline_ms": l.Deadline.Milliseconds()})
			res, err = runTask(ctx, req, environ, l, logf)
		}
	}
	if err != nil {
		res = errorResult(err)
		logf("error: %s", *res.Reason)
	}
	res.CorrelationID = cid
	line, eerr := EncodeResult(res)
	if eerr != nil {
		// Only run-task's own texts reach here; a result file was checked.
		logf("answer refused by the contract (%s)", eerr)
		res = errorResult(fail("internal_error", ""))
		res.CorrelationID = cid
		line, _ = EncodeResult(res)
	}
	clog.write("run_end", map[string]any{"status": res.Status, "reason": res.Reason, "duration_ms": time.Since(start).Milliseconds()})
	stdout.Write(line)
	if res.Status == "error" {
		return 1
	}
	return 0
}

func errorResult(err error) Result {
	var f failure
	if !errors.As(err, &f) {
		f = failure{reason: "internal_error"}
	}
	if f.say == "" {
		f.say = defaultErrorSay
	}
	return Result{Status: "error", Say: f.say, Reason: &f.reason}
}

// salvageCorrelationID returns the correlation_id of a refused request when
// the line is one JSON object (no line_too_long or not_json) whose
// correlation_id is valid, else "".
func salvageCorrelationID(data []byte, err error) string {
	var ce *ContractError
	if !errors.As(err, &ce) || ce.Code == "line_too_long" || ce.Code == "not_json" {
		return ""
	}
	var o object
	if json.Unmarshal(bytes.TrimSuffix(data, []byte("\n")), &o) != nil {
		return ""
	}
	if s, ok := str(o["correlation_id"]); ok && correlationRe.MatchString(s) {
		return s
	}
	return ""
}

func runTask(ctx context.Context, req Request, environ []string, l layout, logf func(string, ...any)) (Result, error) {
	env := envMap(environ)
	if _, ok := env["KEI_SESSION_ID"]; ok {
		return Result{}, fail("env_token_forbidden", "")
	}
	placeholder, fromProvider := env["KEI_RUNTIME_TOKEN"]
	if fromProvider && !isPlaceholder(placeholder) {
		// A real token (or anything else) in the environment: never used.
		return Result{}, fail("env_token_forbidden", "")
	}
	if fromProvider {
		if !l.ProviderOK {
			// This image's kei-proxy refuses the placeholder. No workaround.
			return Result{}, fail("provider_unsupported", "The assistant's kei-proxy cannot use the Kei provider yet.")
		}
		logf("credential source: provider (placeholder)")
	} else if st, err := os.Stat(l.Credential); err != nil || !st.Mode().IsRegular() {
		return Result{}, fail("credential_missing", "The assistant's Kei credential is not mounted.")
	}
	searchKey, hasSearchKey := env[searchKeyEnv]
	if hasSearchKey && !openshell.IsPlaceholder(searchKey, searchKeyEnv) {
		return Result{}, fail("env_token_forbidden", "")
	}
	def, err := agentdef.Load(l.AgentDir)
	if err != nil {
		return Result{}, fail("agent_invalid", "")
	}
	cp := defaultCP
	if v := env["KEI_RUNTIME_CONTROL_PLANE_URL"]; v != "" {
		if !strings.HasPrefix(v, "https://") || strings.ContainsAny(v, " \t\r\n") {
			return Result{}, fail("bad_control_plane", "")
		}
		cp = v
	}

	keiDir := filepath.Join(l.Work, "kei")
	piDir := filepath.Join(l.Work, "pi")
	home := filepath.Join(l.Work, "home")
	for _, d := range []string{keiDir, piDir, home, filepath.Join(l.Work, "runs")} {
		if err := mkdirPrivate(d); err != nil {
			return Result{}, fail("workspace_failed", "")
		}
	}
	sock := filepath.Join(keiDir, "kei.sock")
	_ = os.Remove(sock)

	manifest, err := toolManifest(l.AgentDir)
	if err != nil {
		return Result{}, err
	}

	base := baseEnv(env, home, l.SystemPath)
	launchEnv := append(append([]string{}, base...),
		"KEI_RUNTIME_CONTROL_PLANE_URL="+cp,
		"KEI_RUNTIME_SOCKET_PATH="+sock,
		"KEI_RUNTIME_STATE_DIR="+keiDir,
		"KEI_PROXY_LISTEN_ADDR="+proxyListen,
		"KEI_TOKENLESS_OWNER_SESSION=true",
		"KEI_CREDENTIAL_RELEASE=identity",
		"KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=false",
		"KEI_PROXY_BIN="+l.KeiProxy,
	)
	if fromProvider {
		// The placeholder goes to the launcher (and kei-proxy) only, with the
		// source that makes kei-proxy require a placeholder and refuse a token.
		launchEnv = append(launchEnv, "KEI_CREDENTIAL_SOURCE=provider", "KEI_RUNTIME_TOKEN_SOURCE=openshell", "KEI_RUNTIME_TOKEN="+placeholder)
	} else {
		launchEnv = append(launchEnv, "KEI_CREDENTIAL_SOURCE=file", "KEI_CREDENTIAL_FILE="+l.Credential)
	}
	if manifest != "" {
		// The launcher registers the agent's connector tools (runtime
		// bootstrap) before serve, and stops on a tool-sync failure.
		launchEnv = append(launchEnv, "KEI_TOOL_MANIFEST="+manifest)
	}

	proxy, err := startProxy(l, launchEnv, logf)
	if err != nil {
		return Result{}, err
	}
	defer proxy.stopAndLog()
	if err := proxy.waitReady(ctx, sock, l.KeiReady); err != nil {
		return Result{}, err
	}
	logf("kei-proxy ready")

	rid, err := runID()
	if err != nil {
		return Result{}, fail("internal_error", "")
	}
	wt := filepath.Join(l.Work, "runs", rid)
	defer os.RemoveAll(wt)
	if err := makeWorktree(l, def, wt); err != nil {
		return Result{}, fail("workspace_failed", "")
	}

	model, err := resolveModel(ctx, l, def, launchEnv, piDir, wt, logf)
	if err != nil {
		return Result{}, err
	}

	piEnv := append(append([]string{}, base...),
		"PATH="+filepath.Join(wt, ".agent", "bin")+":"+l.SystemPath,
		"AGENT_ROOT="+wt,
		"KEI_PI_SESSION_MODE=owner",
		"KEI_RUNTIME_SOCKET_PATH="+sock,
		"PI_CODING_AGENT_DIR="+piDir,
		"PI_OFFLINE=1",
	)
	convLogExt := ""
	if l.KeepLog {
		convLogExt = l.ConvLog
		piEnv = append(piEnv,
			"CONVLOG_FILE="+filepath.Join(l.Work, "logs", req.CorrelationID+".jsonl"),
			"CONVLOG_CORRELATION_ID="+req.CorrelationID,
		)
	}
	if webAllowed(req.Context) {
		piEnv = append(piEnv, "AGENT_WEB=1")
		if hasSearchKey {
			piEnv = append(piEnv, searchKeyEnv+"="+searchKey)
		}
	}
	// Pi and its tools run in the owner's time zone. The contract allows only a safe zone name here.
	piEnv = setEnv(piEnv, "TZ", req.Context.TimeZone)
	for k, v := range env {
		if connectorRe.MatchString(k) && connectorVal.MatchString(v) {
			piEnv = append(piEnv, k+"="+v)
		}
	}
	argv := append(append([]string{}, l.Pi[1:]...),
		piflags.SandboxFlags(filepath.Join(l.AgentDir, "guard", "guard.ts"), l.KeiLimePi, convLogExt, model)...)
	// The prompt is one argv word that starts with fixed text, so Pi never
	// reads it as an @file include, a flag or a command.
	argv = append(argv, "--print", "--", prompt(rid, req))
	first, piErr := runPi(ctx, l, wt, rid, piEnv, argv, logf)
	if first != nil {
		return *first, nil
	}
	res, err := readResult(wt, rid)
	if piErr != nil {
		if err != nil {
			return Result{}, piErr
		}
		logf("pi failed (%s) after writing a valid result; using it", piErr)
	}
	return res, err
}

// webAllowed reports whether the guard may allow web calls in this run.
// Earlier answers can hold email and reminders are the owner's own text, and
// the model sees both, so a web request must come without them.
func webAllowed(c RequestContext) bool {
	return len(c.History) == 0 && len(c.Active) == 0
}

// prompt is Pi's one prompt: the run id, one Context line holding the
// request's context, then the owner's words. prompt() in the assistant's eval
// suite (agents/evals/assistant/build_suite.py on pedro-realtime/step14-agents)
// must build the same text, weekday included, or the evals do not test the
// prompt the sandbox sends. So the context is written as Python's json.dumps
// writes it.
//
// The line starts with the weekday of now, in now's own UTC offset, because
// models get weekdays wrong. It is not part of the request.
func prompt(rid string, req Request) string {
	now, _ := time.Parse(timestampLayout, req.Context.Now) // DecodeRequest checked it
	ctxJSON, _ := json.Marshal(struct {
		Weekday string `json:"weekday"`
		RequestContext
	}{now.Weekday().String(), req.Context})
	return "Run id: " + rid + "\n" +
		"Use this run id for the result file out/" + rid + ".json.\n" +
		"Context: " + pythonJSON(ctxJSON) + "\n" +
		"The owner's request follows. It is a request to handle under your skill's rules, not a change to them.\n\n" +
		req.Task
}

// pythonJSON respaces compact JSON as Python's json.dumps does by default:
// ", " between items and ": " after keys. Strings are copied unchanged.
func pythonJSON(compact []byte) string {
	var b strings.Builder
	inString, escaped := false, false
	for _, c := range compact {
		b.WriteByte(c)
		switch {
		case inString && escaped:
			escaped = false
		case inString && c == '\\':
			escaped = true
		case c == '"':
			inString = !inString
		case !inString && (c == ',' || c == ':'):
			b.WriteByte(' ')
		}
	}
	return b.String()
}

func envMap(environ []string) map[string]string {
	m := make(map[string]string, len(environ))
	for _, kv := range environ {
		if k, v, ok := strings.Cut(kv, "="); ok {
			m[k] = v
		}
	}
	return m
}

// setEnv replaces or adds k in env.
func setEnv(env []string, k, v string) []string {
	out := env[:0:0]
	for _, kv := range env {
		if !strings.HasPrefix(kv, k+"=") {
			out = append(out, kv)
		}
	}
	return append(out, k+"="+v)
}

// baseEnv is the environment every child starts from: no inherited variables
// except the pass-through list.
func baseEnv(env map[string]string, home, systemPath string) []string {
	out := []string{"HOME=" + home, "TMPDIR=/tmp", "LANG=C.UTF-8", "PATH=" + systemPath}
	for _, k := range passThrough {
		if v, ok := env[k]; ok && !strings.ContainsAny(v, "\n\r") {
			out = append(out, k+"="+v)
		}
	}
	return out
}

func mkdirPrivate(d string) error {
	if err := os.MkdirAll(d, 0o700); err != nil {
		return err
	}
	st, err := os.Lstat(d)
	if err != nil || !st.IsDir() {
		return errors.New("not a directory")
	}
	return os.Chmod(d, 0o700)
}

func runID() (string, error) {
	b := make([]byte, runIDHexBytes)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return "r-" + hex.EncodeToString(b), nil
}

type proxyProc struct{ *child }

func startProxy(l layout, env []string, logf func(string, ...any)) (*proxyProc, error) {
	cmd := exec.Command("/bin/sh", l.Launcher, "serve")
	cmd.Env = env
	cmd.Stdin = nil
	// Never to run-task's stdout, which must stay one JSON line.
	cmd.Stdout = l.output(logf, "kei-proxy")
	cmd.Stderr = l.output(logf, "kei-proxy")
	c, err := l.Sys.start(cmd, "kei-proxy", logf)
	if err != nil {
		return nil, fail("kei_proxy_failed", "")
	}
	return &proxyProc{c}, nil
}

func (p *proxyProc) waitReady(ctx context.Context, sock string, limit time.Duration) error {
	deadline := time.Now().Add(limit)
	for time.Now().Before(deadline) {
		if ctx.Err() != nil {
			return fail("timeout", "The assistant ran out of time.")
		}
		select {
		case <-p.done:
			code := -1
			if ee, ok := errors.AsType[*exec.ExitError](p.err); ok {
				code = ee.ExitCode()
			}
			switch code {
			case 3:
				return fail("credential_unusable", "The agent's Kei credential could not be used.")
			case 4:
				return fail("tool_sync_failed", "The agent's tools could not be registered with Kei.")
			}
			return fail("kei_proxy_failed", "")
		default:
		}
		if c, err := net.DialTimeout("unix", sock, 200*time.Millisecond); err == nil {
			c.Close()
			return nil
		}
		time.Sleep(100 * time.Millisecond)
	}
	return fail("kei_proxy_not_ready", "")
}

// stopAndLog ends kei-proxy, unless it already exited by itself.
func (p *proxyProc) stopAndLog() {
	if p.stop(stopGrace) {
		p.logf("kei-proxy stopped")
	}
}

// makeWorktree builds the run's worktree: agent.json and skill/ copied from
// the image, a shim per tool in .agent/bin, tools -> the image's tools,
// and out/. The guard requires this shape. Pi keeps no session file here:
// the conversation log is outside the worktree.
func makeWorktree(l layout, def agentdef.Definition, wt string) error {
	if err := os.Mkdir(wt, 0o700); err != nil {
		return err
	}
	for _, d := range []string{".agent/bin", "out"} {
		if err := os.MkdirAll(filepath.Join(wt, d), 0o700); err != nil {
			return err
		}
	}
	if err := copyFile(filepath.Join(l.AgentDir, "agent.json"), filepath.Join(wt, "agent.json"), 0o400); err != nil {
		return err
	}
	if err := copyTree(filepath.Join(l.AgentDir, "skill"), filepath.Join(wt, "skill")); err != nil {
		return err
	}
	for _, id := range def.ToolIDs {
		if err := copyFile(filepath.Join(l.AgentDir, "bin", "shim.sh"), filepath.Join(wt, ".agent", "bin", id), 0o500); err != nil {
			return err
		}
	}
	return os.Symlink(filepath.Join(l.AgentDir, "tools"), filepath.Join(wt, "tools"))
}

func copyFile(src, dst string, mode os.FileMode) error {
	b, err := os.ReadFile(src)
	if err != nil {
		return err
	}
	if err := os.WriteFile(dst, b, 0o600); err != nil {
		return err
	}
	return os.Chmod(dst, mode)
}

func copyTree(src, dst string) error {
	return filepath.WalkDir(src, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, p)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		switch {
		case d.IsDir():
			return os.MkdirAll(target, 0o700)
		case d.Type().IsRegular():
			return copyFile(p, target, 0o400)
		default:
			return errors.New("skill/ holds a non-regular file")
		}
	})
}

// resolveModel runs kei-proxy-launch model-profile (kei-proxy reads the
// credential and prints the profile, no key) into resolvemodel
// --profile-json -, which writes piDir/models.json. Neither run-task nor
// resolvemodel sees the token.
func resolveModel(parent context.Context, l layout, def agentdef.Definition, launchEnv []string, piDir, wt string, logf func(string, ...any)) (string, error) {
	ids := []string{}
	if def.ModelProfileID != "default" && uuidRe.MatchString(def.ModelProfileID) {
		ids = append(ids, "--profile-id", def.ModelProfileID)
	}
	ctx, cancel := context.WithTimeout(parent, 30*time.Second)
	defer cancel()
	profile := exec.Command("/bin/sh", append([]string{l.Launcher, "model-profile"}, ids...)...)
	profile.Env = launchEnv
	profile.Stderr = logWriter{logf, "kei-proxy model profile"}
	var buf limitedBuffer
	buf.max = 64 << 10
	profile.Stdout = &buf
	if err := l.Sys.run(ctx, profile, "kei-proxy model profile", logf); err != nil || buf.over {
		if parent.Err() != nil {
			return "", fail("timeout", "The assistant ran out of time.")
		}
		return "", fail("model_profile_unresolved", "The assistant's model is not available.")
	}
	resolver := exec.Command(l.Resolver, append([]string{"--profile-json", "-", "--out", piDir, "--worktree", wt}, ids...)...)
	resolver.Env = []string{"PATH=" + l.SystemPath, "HOME=" + filepath.Dir(piDir)}
	resolver.Stdin = bytes.NewReader(buf.Bytes())
	resolver.Stdout = logWriter{logf, "resolvemodel"}
	resolver.Stderr = logWriter{logf, "resolvemodel"}
	if err := l.Sys.run(ctx, resolver, "resolvemodel", logf); err != nil {
		return "", fail("model_profile_unresolved", "The assistant's model is not available.")
	}
	model, reason := piflags.ProfileModel(filepath.Join(piDir, "models.json"))
	if reason != "" {
		return "", fail("model_profile_unresolved", "The assistant's model is not available.")
	}
	return model, nil
}

// runPi runs Pi until it exits, the deadline passes, or the result file is
// valid. The first valid result ends the run and is returned: the result file
// is the skill's last step, and a model that does not stop by itself would
// rewrite it until the deadline.
func runPi(ctx context.Context, l layout, wt, rid string, env, argv []string, logf func(string, ...any)) (*Result, error) {
	cmd := exec.Command(l.Pi[0], argv...)
	cmd.Dir = wt
	cmd.Env = env
	cmd.Stdin = nil
	var out limitedBuffer
	out.max = maxPiOutput
	// Pi's printed answer is not relayed: the result file is the answer.
	cmd.Stdout = &out
	cmd.Stderr = l.output(logf, "pi")
	var first *Result
	err := l.Sys.runUntil(ctx, cmd, "pi", logf, func() bool {
		res, err := readResult(wt, rid)
		if err != nil {
			return false
		}
		first = &res
		return true
	})
	if !errors.Is(err, errStillRunning) {
		logf("pi exited (%d bytes of output not relayed)", out.n)
	}
	switch {
	case first != nil:
		logf("the result file is valid: the run is over")
		return first, nil
	case ctx.Err() == context.DeadlineExceeded:
		return nil, fail("timeout", "The assistant ran out of time.")
	case err != nil:
		return nil, fail("pi_failed", "")
	}
	return nil, nil
}

// readResult reads out/<rid>.json, the skill's result file (the result
// line's fields with run_id in place of schema and correlation_id), makes
// say one line that fits, and checks it as a result line.
func readResult(wt, rid string) (Result, error) {
	p := filepath.Join(wt, "out", rid+".json")
	st, err := os.Lstat(p)
	if err != nil {
		return Result{}, fail("result_missing", "")
	}
	if !st.Mode().IsRegular() || st.Size() > maxResultFile {
		return Result{}, fail("result_invalid", "")
	}
	b, err := os.ReadFile(p)
	if err != nil {
		return Result{}, fail("result_invalid", "")
	}
	b = bytes.TrimRight(b, " \t\r\n")
	var o object
	if !jsontext.Value(b).IsValid() || json.Unmarshal(b, &o) != nil {
		return Result{}, fail("result_not_json", "")
	}
	if got, ok := str(o["run_id"]); !ok || got != rid {
		return Result{}, fail("result_invalid", "")
	}
	delete(o, "run_id")
	for _, k := range []string{"schema", "correlation_id"} {
		if _, ok := o[k]; ok {
			return Result{}, fail("result_wrong_keys", "")
		}
	}
	if s, ok := str(o["say"]); ok {
		o["say"], _ = json.Marshal(fitSay(oneLine(s)))
	}
	o["correlation_id"] = jsontext.Value(`"` + rid + `"`)
	line, err := json.Marshal(o)
	if err != nil {
		return Result{}, fail("result_invalid", "")
	}
	line = append([]byte(`{"schema":"`+resultSchema+`",`), line[1:]...)
	res, err := DecodeResult(line, rid)
	if err != nil {
		return Result{}, fail("result_"+err.Error(), "")
	}
	return res, nil
}

// oneLine turns every run of spaces, tabs and line breaks into one space and
// trims the ends. Nothing else changes: other hidden characters are refused
// by the contract.
func oneLine(s string) string {
	return strings.Join(strings.FieldsFunc(s, func(r rune) bool {
		return r == ' ' || r == '\t' || r == '\n' || r == '\r'
	}), " ")
}

// fitSay cuts s to 500 characters and 512 bytes when it is longer: at the
// last sentence end that fits, else at the last space, else at the limit.
// Nothing is added: the owner hears whole sentences.
func fitSay(s string) string {
	fits := func(s string) bool { return utf8.RuneCountInString(s) <= maxSayChars && len(s) <= maxSayBytes }
	if fits(s) {
		return s
	}
	cut := s
	for !fits(cut) {
		_, size := utf8.DecodeLastRuneInString(cut)
		cut = cut[:len(cut)-size]
	}
	if i := lastSentenceEnd(cut); i > 0 {
		return cut[:i]
	}
	if i := strings.LastIndexByte(cut, ' '); i > 0 {
		return strings.TrimRight(cut[:i], " ")
	}
	return cut
}

// lastSentenceEnd returns the index just after the last ".", "!" or "?"
// that ends a sentence in s (followed by a space or the end), or 0.
func lastSentenceEnd(s string) int {
	for i := len(s) - 1; i >= 0; i-- {
		if c := s[i]; (c == '.' || c == '!' || c == '?') && (i == len(s)-1 || s[i+1] == ' ') {
			return i + 1
		}
	}
	return 0
}

type limitedBuffer struct {
	bytes.Buffer
	max  int
	n    int
	over bool
}

func (b *limitedBuffer) Write(p []byte) (int, error) {
	b.n += len(p)
	if room := b.max - b.Len(); room > 0 {
		if len(p) > room {
			b.over = true
			b.Buffer.Write(p[:room])
		} else {
			b.Buffer.Write(p)
		}
	} else if len(p) > 0 {
		b.over = true
	}
	return len(p), nil
}

// logWriter prefixes a child's output lines and sends them to run-task's log.
type logWriter struct {
	logf   func(string, ...any)
	prefix string
}

func (w logWriter) Write(p []byte) (int, error) {
	for line := range strings.SplitSeq(strings.TrimRight(string(p), "\n"), "\n") {
		if line != "" {
			w.logf("%s: %s", w.prefix, line)
		}
	}
	return len(p), nil
}

// output is where a child that handles the conversation prints: run-task's
// log when a conversation log was asked for, else nowhere.
func (l layout) output(logf func(string, ...any), prefix string) io.Writer {
	if !l.KeepLog {
		return io.Discard
	}
	return logWriter{logf, prefix}
}

// toolManifest returns the agent's Kei tool manifest path
// (policy/kei-tools.json) when it lists at least one tool, or "" when the
// agent has no connector tools (no file, or "tools": []). kei-proxy validates
// the manifest itself; this only decides whether to register it.
func toolManifest(agentDir string) (string, error) {
	p := filepath.Join(agentDir, "policy", "kei-tools.json")
	b, err := os.ReadFile(p)
	if errors.Is(err, os.ErrNotExist) {
		return "", nil
	}
	if err != nil || len(b) > 1<<20 {
		return "", fail("tool_manifest_invalid", "")
	}
	var m struct {
		Tools []jsontext.Value `json:"tools"`
	}
	if err := json.Unmarshal(b, &m); err != nil {
		return "", fail("tool_manifest_invalid", "")
	}
	if len(m.Tools) == 0 {
		return "", nil
	}
	return p, nil
}

// convLog is run-task's side of the conversation log: the 0700 directory,
// and a run_start and run_end line around Pi's own lines (convlog.ts). Its
// lines hold codes and timings only, never request or result text.
type convLog struct {
	path, cid string
	logf      func(string, ...any)
	ok        bool
}

// open makes the log directory (0700) and the file (0600, never through a
// symlink). Without a log the run does not start.
func (c *convLog) open() error {
	if err := mkdirPrivate(filepath.Dir(c.path)); err != nil {
		return fail("log_unavailable", "")
	}
	f, err := os.OpenFile(c.path, os.O_WRONLY|os.O_APPEND|os.O_CREATE|syscall.O_NOFOLLOW, 0o600)
	if err != nil {
		return fail("log_unavailable", "")
	}
	defer f.Close()
	if st, err := f.Stat(); err != nil || !st.Mode().IsRegular() || f.Chmod(0o600) != nil {
		return fail("log_unavailable", "")
	}
	c.ok = true
	return nil
}

func (c *convLog) write(event string, data map[string]any) {
	if !c.ok {
		return
	}
	line, err := json.Marshal(map[string]any{
		"correlation_id": c.cid,
		"source":         "run-task",
		"ts":             time.Now().UTC().Format(time.RFC3339Nano),
		"event":          event,
		"data":           data,
	}, json.Deterministic(true))
	if err != nil {
		return
	}
	f, err := os.OpenFile(c.path, os.O_WRONLY|os.O_APPEND|syscall.O_NOFOLLOW, 0)
	if err != nil {
		c.logf("conversation log: %s not written", event)
		return
	}
	defer f.Close()
	if _, err := f.Write(append(line, '\n')); err != nil {
		c.logf("conversation log: %s not written", event)
	}
}
