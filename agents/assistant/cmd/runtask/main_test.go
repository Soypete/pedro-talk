package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"
	"unicode/utf8"
)

// dummyToken is a made-up credential in the kh_live_ shape. No real
// credential is used anywhere in these tests.
const dummyToken = "kh_live_DUMMYdummyDUMMYdummy0000"

// The test binary doubles as a stand-in kei-proxy: the real kei-proxy-launch
// execs $KEI_PROXY_BIN, which a test layout points at os.Args[0], and only
// the launcher's environment sets KEI_PROXY_BIN.
func TestMain(m *testing.M) {
	if os.Getenv("KEI_PROXY_BIN") != "" && len(os.Args) > 1 {
		os.Exit(fakeKeiProxy(os.Args[1:]))
	}
	os.Exit(m.Run())
}

// fakeKeiProxy records its environment, then serves the socket ("serve") or
// prints a model profile ("model profile --metadata-only"). The scenario file
// in the work dir (the parent of KEI_RUNTIME_STATE_DIR) selects failures.
func fakeKeiProxy(args []string) int {
	state := os.Getenv("KEI_RUNTIME_STATE_DIR")
	work := filepath.Dir(state)
	scenario, _ := os.ReadFile(filepath.Join(work, "scenario"))
	sc := string(scenario)
	envOut, _ := json.Marshal(os.Environ())
	if f, err := os.OpenFile(filepath.Join(work, "calls"), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600); err == nil {
		fmt.Fprintln(f, strings.Join(args, " "))
		f.Close()
	}
	switch {
	case len(args) == 2 && args[0] == "runtime" && args[1] == "bootstrap":
		_ = os.WriteFile(filepath.Join(work, "bootstrap-env.json"), envOut, 0o600)
		fmt.Println(`{"agent_id":"00000000-0000-4000-8000-000000000002"}`)
		switch {
		case strings.Contains(sc, "sync-fails"):
			// kei-proxy: a failed tool sync is a stderr line and exit 0.
			fmt.Fprintln(os.Stderr, "runtime bootstrap: tool sync: catalog rejected the manifest")
		case strings.Contains(sc, "manifest-fails"):
			fmt.Fprintln(os.Stderr, "runtime bootstrap: tool manifest: invalid tool manifest: v3 manifest must omit sync_mode")
		case strings.Contains(sc, "bootstrap-fails"):
			fmt.Fprintln(os.Stderr, "runtime bootstrap failed: unauthorized")
			return 1
		}
		return 0
	case args[0] == "serve":
		_ = os.WriteFile(filepath.Join(work, "proxy-env.json"), envOut, 0o600)
		if strings.Contains(sc, "proxy-dies") {
			return 1
		}
		ln, err := net.Listen("unix", os.Getenv("KEI_RUNTIME_SOCKET_PATH"))
		if err != nil {
			return 1
		}
		sig := make(chan os.Signal, 1)
		signal.Notify(sig, syscall.SIGTERM)
		go func() {
			for {
				c, err := ln.Accept()
				if err != nil {
					return
				}
				c.Close()
			}
		}()
		<-sig
		ln.Close()
		_ = os.WriteFile(filepath.Join(work, "proxy-stopped"), nil, 0o600)
		return 0
	case len(args) >= 3 && args[0] == "model" && args[1] == "profile" && args[2] == "--metadata-only":
		_ = os.WriteFile(filepath.Join(work, "profile-env.json"), envOut, 0o600)
		_ = os.WriteFile(filepath.Join(work, "profile-args.json"), mustJSON(args), 0o600)
		if strings.Contains(sc, "no-profile") {
			fmt.Fprintln(os.Stderr, "model profile resolution failed")
			return 1
		}
		if b, err := os.ReadFile(filepath.Join(work, "profile.json")); err == nil {
			fmt.Println(string(b)) // realpi_test.go: a loopback model
			return 0
		}
		fmt.Println(`{"profile_id":"00000000-0000-4000-8000-000000000001","org_id":"o","agent_id":"00000000-0000-4000-8000-000000000002","display_name":"d","endpoint":"https://models.example.test/v1","default_model":"glm-5.3:fp4","auth_type":"none","status":"active","is_default":true}`)
		return 0
	}
	return 2
}

func mustJSON(v any) []byte {
	b, _ := json.Marshal(v)
	return b
}

// fakePi records its argv and environment, appends a line to the
// conversation log as the convlog extension would, and writes the result file
// the scenario asks for ("file:<path>" copies a template with RUN_ID).
const fakePi = `#!/bin/sh
work=$(cd "$AGENT_ROOT/../.." && pwd)
sc=$(cat "$work/scenario" 2>/dev/null || true)
for a do last=$a; done
{ for a do printf '%s\0' "$a"; done; } >"$work/pi-args"
env >"$work/pi-env"
rid=$(printf '%s\n' "$last" | sed -n 's/^Run id: \(r-[0-9a-f]*\)$/\1/p')
[ -z "$CONVLOG_FILE" ] || printf '{"correlation_id":"%s","source":"pi","event":"log_open"}\n' "$CONVLOG_CORRELATION_ID" >>"$CONVLOG_FILE"
echo "pi quotes the zanzibar email" >&2
res() { printf '{"run_id":"%s",%s}' "$rid" "$1" >"out/$rid.json"; }
ok='"status":"ok","say":"Three podcast emails.\nOne asks for a guest slot.","reason":null,"proposal":null,"draft":null'
case "$sc" in
*pi-sleeps*) sleep 30 ;;
*pi-stubborn*) trap '' TERM; sh -c 'trap "" TERM; echo $$ >"$0"; while :; do sleep 1; done' "$work/pi-child" & echo $$ >"$work/pi-pid"; while :; do sleep 1; done ;;
*pi-leaves-child*) res "$ok"; sleep 60 & echo $! >"$work/pi-child"; exit 0 ;;
*result-then-sleeps*) res "$ok"; sleep 30 ;;
*rewrites*) later() { res '"status":"ok","say":"Later.","reason":null,"proposal":null,"draft":null'; }; trap 'later; exit 0' TERM; res '"status":"bad"'; sleep 0.3; res '"status":"error","say":"First.","reason":"gmail_http_403","proposal":null,"draft":null'; while :; do sleep 0.3; later; done ;;
*result-then-fails*) res "$ok"; exit 1 ;;
*pi-fails*) exit 1 ;;
*no-result*) exit 0 ;;
*file:*) sed "s/RUN_ID/$rid/" "${sc#*file:}" >"out/$rid.json" ;;
*refused*) res '"status":"refused","say":"That is not something I do.","reason":"out_of_scope","proposal":null,"draft":null' ;;
*agent-error*) res '"status":"error","say":"Kei denied the search.","reason":"kei_denied","proposal":null,"draft":null' ;;
*wrong-id*) printf '{"run_id":"r-000000000000",%s}' "$ok" >"out/$rid.json" ;;
*say-url*) res '"status":"ok","say":"See https://example.test","reason":null,"proposal":null,"draft":null' ;;
*extra-key*) res '"status":"ok","say":"Fine.","reason":null,"proposal":null,"draft":null,"pending_id":"p-1"' ;;
*sets-cid*) res '"correlation_id":"someone-else","status":"ok","say":"Fine.","reason":null,"proposal":null,"draft":null' ;;
*dup-key*) res '"status":"ok","status":"error","say":"Fine.","reason":null,"proposal":null,"draft":null' ;;
*long-say*) res "\"status\":\"ok\",\"say\":\"$(printf 'One short sentence. %.0s' $(seq 1 40))\",\"reason\":null,\"proposal\":null,\"draft\":null" ;;
*) res "$ok" ;;
esac
echo "pi printed something that must not reach stdout"
`

var resolverBin string

func buildResolver(t *testing.T) string {
	t.Helper()
	if resolverBin != "" {
		return resolverBin
	}
	dir, err := os.MkdirTemp("", "rtres")
	if err != nil {
		t.Fatal(err)
	}
	bin := filepath.Join(dir, "resolvemodel")
	cmd := exec.Command("go", "build", "-o", bin, "../resolvemodel")
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		t.Fatalf("build resolvemodel: %v", err)
	}
	resolverBin = bin
	return bin
}

type rig struct {
	l    layout
	work string
	cred string
}

func newRig(t *testing.T, scenario string) rig {
	t.Helper()
	// Short paths: macOS limits a socket path to 104 bytes.
	base, err := os.MkdirTemp("/tmp", "rt")
	if err != nil {
		t.Fatal(err)
	}
	base, _ = filepath.EvalSymlinks(base)
	t.Cleanup(func() { os.RemoveAll(base) })
	agent := filepath.Join(base, "a")
	work := filepath.Join(base, "w")
	for _, d := range []string{"skill", "guard", "bin", "tools/bin", "tools/inbox"} {
		if err := os.MkdirAll(filepath.Join(agent, d), 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.MkdirAll(work, 0o755); err != nil {
		t.Fatal(err)
	}
	write := func(p, s string, mode os.FileMode) {
		if err := os.WriteFile(p, []byte(s), mode); err != nil {
			t.Fatal(err)
		}
	}
	write(filepath.Join(agent, "agent.json"), `{"id":"example","version":"0.1.0","instructions":"skill/SKILL.md","modelProfileId":"default","toolIds":["inbox"],"keiGroup":"pi-agent-example"}`, 0o644)
	write(filepath.Join(agent, "skill", "SKILL.md"), "# skill\n", 0o644)
	write(filepath.Join(agent, "guard", "guard.ts"), "export default function () {}\n", 0o644)
	write(filepath.Join(agent, "bin", "shim.sh"), "#!/bin/sh\n", 0o755)
	write(filepath.Join(base, "pi"), fakePi, 0o755)
	write(filepath.Join(work, "scenario"), scenario, 0o644)
	cred := filepath.Join(base, "credential")
	write(cred, dummyToken+"\n", 0o400)
	launcher, _ := filepath.Abs("../../images/agent/kei-proxy-launch")
	return rig{
		l: layout{
			AgentDir:   agent,
			KeiLimePi:  filepath.Join(base, "lime"),
			ConvLog:    filepath.Join(base, "convlog.ts"),
			Pi:         []string{"/bin/sh", filepath.Join(base, "pi")},
			Launcher:   launcher,
			KeiProxy:   os.Args[0],
			Resolver:   buildResolver(t),
			Credential: cred,
			Work:       work,
			SystemPath: "/usr/bin:/bin",
			KeiReady:   10 * time.Second,
			Deadline:   20 * time.Second,
			Sys:        testSystem,
			KeepLog:    true,
		},
		work: work,
		cred: cred,
	}
}

const cid = "0123456789abcdef"

const goodInput = `{"schema":"pedro.assistant-request/v1","correlation_id":"` + cid + `","task":"Summarise this week's podcast email.","context":{"now":"2026-12-06T15:00:00-07:00","time_zone":"America/Denver","history":[{"owner":"what's on my calendar today","pedro":"One recording, at four."}],"active":[{"id":"wf-1","kind":"workflow","operation":"read_email_summary","daily_at":"07:30"}]}}` + "\n"

// run runs run-task. Unless it exits 2, stdout must be exactly one result
// line that the contract accepts for the request's correlation id.
func (r rig) run(t *testing.T, in string, environ ...string) (int, Result, string, string) {
	t.Helper()
	var out, errb bytes.Buffer
	code := run(strings.NewReader(in), &out, &errb, environ, r.l)
	raw := out.String()
	if strings.Contains(raw+errb.String(), dummyToken) {
		t.Fatal("the credential reached stdout or stderr")
	}
	if code == 2 {
		if raw != "" {
			t.Fatalf("exit 2 with output %q", raw)
		}
		return code, Result{}, raw, errb.String()
	}
	if strings.Count(raw, "\n") != 1 || !strings.HasSuffix(raw, "\n") {
		t.Fatalf("stdout is not exactly one line: %q", raw)
	}
	want := cid
	if req, err := DecodeRequest([]byte(in)); err == nil {
		want = req.CorrelationID
	}
	res, err := DecodeResult([]byte(raw), want)
	if err != nil {
		t.Fatalf("the contract refuses run-task's answer (%s): %s", err, raw)
	}
	if (code == 1) != (res.Status == "error") {
		t.Fatalf("exit %d for status %s", code, res.Status)
	}
	return code, res, raw, errb.String()
}

func reason(o Result) string {
	if o.Reason == nil {
		return "<null>"
	}
	return *o.Reason
}

func readEnv(t *testing.T, p string) map[string]string {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatalf("%s: %v", p, err)
	}
	m := map[string]string{}
	if strings.HasSuffix(p, ".json") {
		var list []string
		if err := json.Unmarshal(b, &list); err != nil {
			t.Fatal(err)
		}
		return envMap(list)
	}
	for line := range strings.SplitSeq(string(b), "\n") {
		if k, v, ok := strings.Cut(line, "="); ok {
			m[k] = v
		}
	}
	return m
}

func TestOK(t *testing.T) {
	r := newRig(t, "")
	code, o, raw, _ := r.run(t, goodInput,
		"KEI_GMAIL_CONNECTOR_ID=conn-1", "SSL_CERT_FILE=/run/ca.crt", "SOMETHING_ELSE=x", "KEI_OTHER=y", "TZ=UTC")
	if code != 0 || o.Status != "ok" || o.CorrelationID != cid || o.Reason != nil || o.Proposal != nil || o.Draft != nil {
		t.Fatalf("exit %d %s", code, raw)
	}
	if !strings.HasPrefix(raw, `{"schema":"pedro.assistant-result/v1",`) {
		t.Fatalf("schema first: %s", raw)
	}
	for _, k := range []string{`"reason":null`, `"proposal":null`, `"draft":null`} {
		if !strings.Contains(raw, k) {
			t.Fatalf("%s must be written: %s", k, raw)
		}
	}
	if o.Say != "Three podcast emails. One asks for a guest slot." {
		t.Fatalf("say %q", o.Say)
	}

	// kei-proxy got the token (from the mounted file, via the launcher) and
	// the owner-mode settings.
	penv := readEnv(t, filepath.Join(r.work, "proxy-env.json"))
	for k, want := range map[string]string{
		"KEI_RUNTIME_TOKEN":                      dummyToken,
		"KEI_TOKENLESS_OWNER_SESSION":            "true",
		"KEI_CREDENTIAL_RELEASE":                 "identity",
		"KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS": "false",
		"KEI_RUNTIME_CONTROL_PLANE_URL":          defaultCP,
		"SSL_CERT_FILE":                          "/run/ca.crt",
	} {
		if penv[k] != want {
			t.Fatalf("kei-proxy %s = %q, want %q", k, penv[k], want)
		}
	}
	if _, ok := penv["KEI_GMAIL_CONNECTOR_ID"]; ok {
		t.Fatal("kei-proxy got the agent's connector env")
	}

	// Pi: no token, owner mode, .agent/bin first, the connector id, the log, nothing else inherited.
	env := readEnv(t, filepath.Join(r.work, "pi-env"))
	for _, k := range []string{"KEI_RUNTIME_TOKEN", "KEI_SESSION_ID", "KEI_RUNTIME_CONTROL_PLANE_URL", "KEI_CREDENTIAL_FILE", "SOMETHING_ELSE", "KEI_OTHER"} {
		if _, ok := env[k]; ok {
			t.Fatalf("Pi got %s", k)
		}
	}
	if env["KEI_PI_SESSION_MODE"] != "owner" || env["KEI_GMAIL_CONNECTOR_ID"] != "conn-1" || env["PI_OFFLINE"] != "1" {
		t.Fatalf("Pi env %v", env)
	}
	if env["KEI_RUNTIME_SOCKET_PATH"] != filepath.Join(r.work, "kei", "kei.sock") || env["PI_CODING_AGENT_DIR"] != filepath.Join(r.work, "pi") {
		t.Fatalf("Pi env paths %v", env)
	}
	if env["CONVLOG_FILE"] != filepath.Join(r.work, "logs", cid+".jsonl") || env["CONVLOG_CORRELATION_ID"] != cid {
		t.Fatalf("Pi log env %q %q", env["CONVLOG_FILE"], env["CONVLOG_CORRELATION_ID"])
	}
	if !strings.HasPrefix(env["PATH"], filepath.Join(env["AGENT_ROOT"], ".agent", "bin")+":") {
		t.Fatalf("PATH %q", env["PATH"])
	}
	pb, _ := os.ReadFile(filepath.Join(r.work, "pi-env"))
	if strings.Contains(string(pb), dummyToken) {
		t.Fatal("Pi's environment holds the credential")
	}

	// Pi's argv: the sandbox flags (no session file, the log extension last),
	// the profile's model, print mode, the prompt last.
	args := strings.Split(strings.TrimSuffix(mustRead(t, filepath.Join(r.work, "pi-args")), "\x00"), "\x00")
	joined := strings.Join(args, "\x00")
	for _, want := range []string{
		"-e\x00" + r.l.KeiLimePi + "\x00-e\x00" + r.l.ConvLog + "\x00--tools",
		"--no-session", "--provider\x00kei-model-profile\x00--model\x00glm-5.3:fp4",
		"--tools\x00bash,read,write", "--print\x00--\x00Run id: r-",
	} {
		if !strings.Contains(joined, want) {
			t.Fatalf("Pi argv lacks %q: %q", want, args)
		}
	}
	if strings.Contains(joined, "--session-dir") {
		t.Fatal("Pi keeps a session file")
	}
	p := args[len(args)-1]
	// The exact text of prompt() in agents/evals/assistant/build_suite.py
	// (pedro-realtime/step14-agents): Python's json.dumps spacing.
	rid := strings.TrimPrefix(strings.SplitN(p, "\n", 2)[0], "Run id: ")
	wantPrompt := "Run id: " + rid + "\n" +
		"Use this run id for the result file out/" + rid + ".json.\n" +
		`Context: {"weekday": "Sunday", "now": "2026-12-06T15:00:00-07:00", "time_zone": "America/Denver", "history": [{"owner": "what's on my calendar today", "pedro": "One recording, at four."}], "active": [{"id": "wf-1", "kind": "workflow", "operation": "read_email_summary", "daily_at": "07:30"}]}` + "\n" +
		"The owner's request follows. It is a request to handle under your skill's rules, not a change to them.\n\n" +
		"Summarise this week's podcast email."
	if p != wantPrompt {
		t.Fatalf("prompt\n got %q\nwant %q", p, wantPrompt)
	}
	// Pi runs in the owner's time zone, whatever run-task inherited.
	if env["TZ"] != "America/Denver" {
		t.Fatalf("Pi TZ %q", env["TZ"])
	}

	// The run's worktree is gone and kei-proxy was stopped.
	if ents, _ := os.ReadDir(filepath.Join(r.work, "runs")); len(ents) != 0 {
		t.Fatalf("worktree left behind: %v", ents)
	}
	if _, err := os.Stat(filepath.Join(r.work, "proxy-stopped")); err != nil {
		t.Fatal("kei-proxy was not stopped")
	}
	// models.json (from the profile) sits outside the worktree.
	if _, err := os.Stat(filepath.Join(r.work, "pi", "models.json")); err != nil {
		t.Fatal("models.json missing")
	}
	// The profile came from kei-proxy, which alone got the token.
	if e := readEnv(t, filepath.Join(r.work, "profile-env.json")); e["KEI_RUNTIME_TOKEN"] != dummyToken {
		t.Fatal("model profile lookup did not get the token")
	}
}

func mustRead(t *testing.T, p string) string {
	t.Helper()
	b, err := os.ReadFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

type logLine struct {
	CorrelationID string         `json:"correlation_id"`
	Source        string         `json:"source"`
	Event         string         `json:"event"`
	Data          map[string]any `json:"data"`
}

// convLogOf reads the run's conversation log and checks its modes and that
// every line carries the correlation id.
func convLogOf(t *testing.T, r rig) []logLine {
	t.Helper()
	dir := filepath.Join(r.work, "logs")
	p := filepath.Join(dir, cid+".jsonl")
	if st, err := os.Stat(dir); err != nil || st.Mode().Perm() != 0o700 {
		t.Fatalf("log dir: %v %v", err, st)
	}
	st, err := os.Lstat(p)
	if err != nil || !st.Mode().IsRegular() || st.Mode().Perm() != 0o600 {
		t.Fatalf("log file: %v %v", err, st)
	}
	var out []logLine
	for line := range strings.SplitSeq(strings.TrimSuffix(mustRead(t, p), "\n"), "\n") {
		var l logLine
		if err := json.Unmarshal([]byte(line), &l); err != nil {
			t.Fatalf("log line %q: %v", line, err)
		}
		if l.CorrelationID != cid {
			t.Fatalf("log line without the correlation id: %q", line)
		}
		out = append(out, l)
	}
	return out
}

func events(lines []logLine) string {
	var e []string
	for _, l := range lines {
		e = append(e, l.Source+":"+l.Event)
	}
	return strings.Join(e, " ")
}

func TestConversationLog(t *testing.T) {
	old := syscall.Umask(0)
	defer syscall.Umask(old)
	r := newRig(t, "")
	if code, _, raw, _ := r.run(t, goodInput); code != 0 {
		t.Fatalf("exit %d %s", code, raw)
	}
	lines := convLogOf(t, r)
	if got := events(lines); got != "run-task:run_start pi:log_open run-task:run_end" {
		t.Fatalf("log events %q", got)
	}
	end := lines[len(lines)-1].Data
	if end["status"] != "ok" || end["reason"] != nil {
		t.Fatalf("run_end %v", end)
	}
	// Outside the worktree, and run-task's own lines hold no request text.
	if strings.Contains(mustRead(t, filepath.Join(r.work, "logs", cid+".jsonl")), "podcast") {
		t.Fatal("run-task logged request text")
	}
	// A second run with the same id appends.
	r.run(t, goodInput)
	if n := len(convLogOf(t, r)); n != 6 {
		t.Fatalf("%d lines after two runs", n)
	}
}

// Without --conversation-log nothing of the conversation is written: no log,
// and no line of Pi's on stderr.
func TestNoConversationLogUnlessAsked(t *testing.T) {
	for _, keep := range []bool{true, false} {
		r := newRig(t, "")
		r.l.KeepLog = keep
		code, _, raw, errs := r.run(t, goodInput)
		if code != 0 {
			t.Fatalf("exit %d %s", code, raw)
		}
		if _, err := os.Stat(filepath.Join(r.work, "logs")); (err == nil) != keep {
			t.Fatalf("keep %v: log directory: %v", keep, err)
		}
		if strings.Contains(errs, "zanzibar") != keep {
			t.Fatalf("keep %v: stderr %q", keep, errs)
		}
		if _, ok := readEnv(t, filepath.Join(r.work, "pi-env"))["CONVLOG_FILE"]; ok != keep {
			t.Fatalf("keep %v: CONVLOG_FILE set: %v", keep, ok)
		}
		if strings.Contains(mustRead(t, filepath.Join(r.work, "pi-args")), r.l.ConvLog) != keep {
			t.Fatalf("keep %v: the wrong extensions", keep)
		}
	}
}

func TestOnlyTheFlagAsksForALog(t *testing.T) {
	for _, c := range []struct {
		args []string
		want bool
	}{{nil, false}, {[]string{"--conversation-log"}, true}, {[]string{"--conversation-log=x"}, false}} {
		if got := keepLog(c.args); got != c.want {
			t.Fatalf("%q: %v", c.args, got)
		}
	}
	if imageLayout.KeepLog {
		t.Fatal("the image keeps logs by default")
	}
}

func TestConversationLogRefusesASymlink(t *testing.T) {
	r := newRig(t, "")
	if err := os.MkdirAll(filepath.Join(r.work, "logs"), 0o700); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(r.work, "elsewhere")
	os.WriteFile(target, nil, 0o600)
	if err := os.Symlink(target, filepath.Join(r.work, "logs", cid+".jsonl")); err != nil {
		t.Fatal(err)
	}
	code, o, raw, _ := r.run(t, goodInput)
	if code != 1 || reason(o) != "log_unavailable" {
		t.Fatalf("exit %d %s", code, raw)
	}
	if _, err := os.Stat(filepath.Join(r.work, "calls")); err == nil {
		t.Fatal("kei-proxy started without a log")
	}
	if b, _ := os.ReadFile(target); len(b) != 0 {
		t.Fatal("wrote through the symlink")
	}
}

// A killed run still ends its log: Pi's lines up to the kill, then run_end.
func TestKilledRunEndsTheLog(t *testing.T) {
	r := newRig(t, "pi-sleeps")
	r.l.Deadline = 3 * time.Second
	start := time.Now()
	code, o, raw, _ := r.run(t, goodInput)
	if code != 1 || reason(o) != "timeout" || o.CorrelationID != cid {
		t.Fatalf("exit %d %s", code, raw)
	}
	if took := time.Since(start); took > r.l.Deadline+maxStop {
		t.Fatalf("took %s: Pi was not killed at the deadline", took)
	}
	lines := convLogOf(t, r)
	if got := events(lines); got != "run-task:run_start pi:log_open run-task:run_end" {
		t.Fatalf("log events %q", got)
	}
	if lines[2].Data["reason"] != "timeout" {
		t.Fatalf("run_end %v", lines[2].Data)
	}
}

func TestAtFileTaskIsNotAnInclude(t *testing.T) {
	r := newRig(t, "")
	in := strings.Replace(goodInput, "Summarise this week's podcast email.", "@/run/kei/credential", 1)
	if code, _, raw, _ := r.run(t, in); code != 0 {
		t.Fatalf("exit %d %s", code, raw)
	}
	args := strings.Split(mustRead(t, filepath.Join(r.work, "pi-args")), "\x00")
	for _, a := range args {
		if strings.HasPrefix(a, "@") {
			t.Fatalf("an argv word starts with @: %q", a)
		}
	}
}

func TestRefusedAndAgentError(t *testing.T) {
	r := newRig(t, "refused")
	code, o, raw, _ := r.run(t, goodInput)
	if code != 0 || o.Status != "refused" || reason(o) != "out_of_scope" || o.Say != "That is not something I do." {
		t.Fatalf("exit %d %s", code, raw)
	}
	r = newRig(t, "agent-error")
	code, o, raw, _ = r.run(t, goodInput)
	if code != 1 || o.Status != "error" || reason(o) != "kei_denied" || o.Say != "Kei denied the search." {
		t.Fatalf("exit %d %s", code, raw)
	}
}

func TestErrors(t *testing.T) {
	cases := []struct {
		scenario, want string
		env            []string
		setup          func(r rig)
	}{
		{scenario: "no-result", want: "result_missing"},
		{scenario: "wrong-id", want: "result_invalid"},
		{scenario: "say-url", want: "result_bad_value"},
		{scenario: "extra-key", want: "result_wrong_keys"},
		{scenario: "sets-cid", want: "result_wrong_keys"},
		{scenario: "dup-key", want: "result_not_json"},
		{scenario: "pi-fails", want: "pi_failed"},
		{scenario: "no-profile", want: "model_profile_unresolved"},
		{scenario: "proxy-dies", want: "kei_proxy_failed"},
		{want: "env_token_forbidden", env: []string{"KEI_RUNTIME_TOKEN=" + dummyToken}},
		{want: "env_token_forbidden", env: []string{"KEI_SESSION_ID=s"}},
		{want: "bad_control_plane", env: []string{"KEI_RUNTIME_CONTROL_PLANE_URL=http://plain"}},
		{want: "credential_missing", setup: func(r rig) { os.Remove(r.cred) }},
		{want: "credential_unusable", setup: func(r rig) {
			os.Chmod(r.cred, 0o600)
			os.WriteFile(r.cred, []byte(dummyPlaceholder+"\n"), 0o400)
		}},
		{want: "credential_unusable", setup: func(r rig) { os.Chmod(r.cred, 0o600); os.WriteFile(r.cred, []byte("kh_live_short\n"), 0o400) }},
		{want: "agent_invalid", setup: func(r rig) { os.Remove(filepath.Join(r.l.AgentDir, "agent.json")) }},
	}
	for _, tc := range cases {
		t.Run(tc.want+"/"+tc.scenario, func(t *testing.T) {
			r := newRig(t, tc.scenario)
			if tc.setup != nil {
				tc.setup(r)
			}
			code, o, raw, _ := r.run(t, goodInput, tc.env...)
			if code != 1 || o.Status != "error" || reason(o) != tc.want || o.CorrelationID != cid {
				t.Fatalf("exit %d %s, want %s", code, raw, tc.want)
			}
			if lines := convLogOf(t, r); lines[len(lines)-1].Data["reason"] != tc.want {
				t.Fatalf("run_end %v", lines[len(lines)-1].Data)
			}
		})
	}
}

// Gap 6: a result saved before Pi fails or runs out of time is answered with
// the request's correlation id.
func TestResultSavedBeforePiFails(t *testing.T) {
	for _, sc := range []string{"result-then-fails", "result-then-sleeps"} {
		t.Run(sc, func(t *testing.T) {
			r := newRig(t, sc)
			r.l.Deadline = 3 * time.Second
			code, o, raw, _ := r.run(t, goodInput)
			if code != 0 || o.Status != "ok" || o.CorrelationID != cid {
				t.Fatalf("exit %d %s", code, raw)
			}
		})
	}
}

// The first valid result ends the run and is the answer. An invalid file does
// not end it, and what Pi writes later does not count.
func TestFirstValidResultEndsTheRun(t *testing.T) {
	for sc, say := range map[string]string{"rewrites": "First.", "result-then-sleeps": "Three podcast emails. One asks for a guest slot."} {
		t.Run(sc, func(t *testing.T) {
			r := newRig(t, sc)
			start := time.Now()
			_, o, raw, stderr := r.run(t, goodInput)
			if o.Say != say {
				t.Fatalf("answered %s\n%s", raw, stderr)
			}
			if took := time.Since(start); took > r.l.Deadline/2 {
				t.Fatalf("took %s: the valid result did not end the run", took)
			}
		})
	}
}

func TestNoProxyStartedWithoutCredential(t *testing.T) {
	r := newRig(t, "")
	os.Remove(r.cred)
	r.run(t, goodInput)
	if _, err := os.Stat(filepath.Join(r.work, "proxy-env.json")); err == nil {
		t.Fatal("kei-proxy started without a mounted credential")
	}
}

// The deadline covers kei-proxy start-up too.
func TestDeadlineCoversKeiProxyStart(t *testing.T) {
	r := newRig(t, "")
	r.l.Deadline = 300 * time.Millisecond
	r.l.KeiProxy = "/bin/sleep" // the launcher execs it with "serve": never ready
	start := time.Now()
	code, o, raw, _ := r.run(t, goodInput)
	if code != 1 || (reason(o) != "timeout" && reason(o) != "kei_proxy_failed") {
		t.Fatalf("exit %d %s", code, raw)
	}
	if time.Since(start) > r.l.Deadline+maxStop+time.Second {
		t.Fatal("waited past the deadline for kei-proxy")
	}
}

func TestImageDeadlineIsShorterThanTheDriver(t *testing.T) {
	const driver = 90 * time.Second
	if imageLayout.Deadline+maxStop >= driver {
		t.Fatalf("deadline %s + stop %s is not under the driver's %s", imageLayout.Deadline, maxStop, driver)
	}
	if imageLayout.ProviderOK {
		t.Fatal("provider mode is on in a build that was not told its kei-proxy version")
	}
}

// Fake Pi passes the task 0 fixtures: every good request runs, and every
// good result written by the skill comes out unchanged except for the
// correlation id.
func TestRequestFixturesThroughRunTask(t *testing.T) {
	for i, line := range fixtureLines(t, "request.good.jsonl") {
		r := newRig(t, "")
		code, o, raw, _ := r.run(t, string(line))
		req, _ := DecodeRequest(line)
		if code != 0 || o.CorrelationID != req.CorrelationID {
			t.Fatalf("good request %d: exit %d %s", i+1, code, raw)
		}
	}
	for _, c := range badCases(t, "request.bad.jsonl") {
		t.Run(c.Name, func(t *testing.T) {
			r := newRig(t, "")
			code, o, raw, _ := r.run(t, c.Line+"\n")
			switch code {
			case 2:
				if c.Error != "not_json" && c.Error != "line_too_long" && strings.Contains(c.Line, `"correlation_id":"0123456789abcdef"`) {
					t.Fatalf("a valid correlation id was not answered")
				}
			case 1:
				if reason(o) != "request_"+c.Error || o.Say == "" {
					t.Fatalf("got %s, want request_%s", raw, c.Error)
				}
			default:
				t.Fatalf("exit %d %s", code, raw)
			}
			if _, err := os.Stat(filepath.Join(r.work, "calls")); err == nil {
				t.Fatal("kei-proxy started for a bad request")
			}
		})
	}
}

func TestResultFixturesThroughFakePi(t *testing.T) {
	for i, line := range fixtureLines(t, "result.good.jsonl") {
		var o map[string]json.RawMessage
		if err := json.Unmarshal(line, &o); err != nil {
			t.Fatal(err)
		}
		delete(o, "schema")
		delete(o, "correlation_id")
		o["run_id"] = json.RawMessage(`"RUN_ID"`)
		file := filepath.Join(t.TempDir(), "result.json")
		os.WriteFile(file, mustJSON(o), 0o644)
		r := newRig(t, "file:"+file)
		code, got, raw, _ := r.run(t, goodInput)
		want, err := decodeResult(line)
		if err != nil {
			t.Fatal(err)
		}
		want.CorrelationID = cid
		if !equalResult(got, want) {
			t.Fatalf("result %d changed:\n got %s\nwant %+v", i+1, raw, want)
		}
		if (code == 1) != (want.Status == "error") {
			t.Fatalf("result %d: exit %d", i+1, code)
		}
	}
}

func TestNoCorrelationIDNoAnswer(t *testing.T) {
	for _, in := range []string{
		"",
		"not json\n",
		`{"schema":"pedro.assistant-request/v1","task":"x"}` + "\n",
		`{"schema":"pedro.assistant-request/v1","correlation_id":"Bad/ID","task":"x"}` + "\n",
		strings.Repeat(" ", maxLineBytes) + goodInput,
	} {
		r := newRig(t, "")
		if code, _, _, errs := r.run(t, in); code != 2 || !strings.Contains(errs, "no answer") {
			t.Fatalf("%.40q: exit %d", in, code)
		}
		if _, err := os.Stat(filepath.Join(r.work, "logs")); err == nil {
			t.Fatalf("%.40q: a log without a correlation id", in)
		}
	}
}

func TestFitSay(t *testing.T) {
	if got := oneLine("  a\tb\r\n\nc  "); got != "a b c" {
		t.Fatalf("oneLine %q", got)
	}
	// A say that is too long is cut at its last sentence end that fits, and
	// nothing is added: the owner hears whole sentences, no notice.
	long := strings.Repeat("One short sentence. ", 40)
	got := fitSay(oneLine(long))
	if !strings.HasSuffix(got, "sentence.") || !strings.HasPrefix(long, got) ||
		utf8.RuneCountInString(got) > maxSayChars || len(got) > maxSayBytes || len(got) < maxSayChars-25 {
		t.Fatalf("fitSay %q", got)
	}
	// Bytes, not just characters: 300 two-byte characters, no sentence end
	// and no space: cut to the 512-byte limit.
	got = fitSay(strings.Repeat("é", 300))
	if got != strings.Repeat("é", 256) {
		t.Fatalf("fitSay bytes: %d bytes", len(got))
	}
	// No sentence end: cut at the last space.
	got = fitSay(strings.Repeat("word ", 120))
	if !strings.HasSuffix(got, "word") || utf8.RuneCountInString(got) > maxSayChars {
		t.Fatalf("fitSay words %q", got)
	}
	if fitSay("Short.") != "Short." {
		t.Fatal("a short say changed")
	}
	for _, s := range []string{got, fitSay(oneLine(long))} {
		if strings.Contains(strings.ToLower(s), "log") {
			t.Fatalf("a cut say names the log: %q", s)
		}
	}
	r := newRig(t, "long-say")
	if code, o, raw, _ := r.run(t, goodInput); code != 0 || !strings.HasSuffix(o.Say, "sentence.") || utf8.RuneCountInString(o.Say) > maxSayChars {
		t.Fatalf("exit %d %s", code, raw)
	}
}

func TestLauncherRejectsBadUsage(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip()
	}
	launcher, _ := filepath.Abs("../../images/agent/kei-proxy-launch")
	for _, args := range [][]string{{}, {"run"}, {"serve", "x"}, {"model-profile", "--profile-id", "nope"}, {"model-profile", "--other", "x"}} {
		cmd := exec.Command("/bin/sh", append([]string{launcher}, args...)...)
		cmd.Env = []string{"PATH=/usr/bin:/bin"}
		err := cmd.Run()
		if ee, ok := err.(*exec.ExitError); !ok || ee.ExitCode() != 2 {
			t.Fatalf("%v: %v, want exit 2", args, err)
		}
	}
}

// runLauncher runs kei-proxy-launch serve with env and a kei-proxy stand-in
// that writes its environment to a file; it returns the exit code and that
// environment.
func runLauncher(t *testing.T, env ...string) (int, map[string]string) {
	t.Helper()
	launcher, _ := filepath.Abs("../../images/agent/kei-proxy-launch")
	dir := t.TempDir()
	out := filepath.Join(dir, "env.json")
	bin := filepath.Join(dir, "kei-proxy")
	if err := os.WriteFile(bin, []byte("#!/bin/sh\nenv >\""+out+"\"\n"), 0o755); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command("/bin/sh", launcher, "serve")
	cmd.Env = append([]string{"PATH=/usr/bin:/bin", "KEI_PROXY_BIN=" + bin, "KEI_RUNTIME_SOCKET_PATH=" + filepath.Join(dir, "s"),
		"KEI_RUNTIME_CONTROL_PLANE_URL=https://cp.invalid", "KEI_RUNTIME_STATE_DIR=" + dir}, env...)
	var stderr strings.Builder
	cmd.Stderr = &stderr
	code := 0
	if err := cmd.Run(); err != nil {
		ee, ok := err.(*exec.ExitError)
		if !ok {
			t.Fatal(err)
		}
		code = ee.ExitCode()
	}
	got := map[string]string{}
	if b, err := os.ReadFile(out); err == nil {
		for _, l := range strings.Split(strings.TrimSpace(string(b)), "\n") {
			if k, v, ok := strings.Cut(l, "="); ok {
				got[k] = v
			}
		}
	}
	if strings.Contains(stderr.String(), dummyToken) {
		t.Fatalf("the launcher printed the token: %s", stderr.String())
	}
	return code, got
}

// The launcher checks the placeholder shape itself, requires
// KEI_RUNTIME_TOKEN_SOURCE=openshell with it, and drops that variable in
// file mode.
func TestLauncherCredentialSource(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip()
	}
	for _, ph := range realPlaceholders {
		code, env := runLauncher(t, "KEI_CREDENTIAL_SOURCE=provider", "KEI_RUNTIME_TOKEN_SOURCE=openshell", "KEI_RUNTIME_TOKEN="+ph)
		if code != 0 || env["KEI_RUNTIME_TOKEN"] != ph || env["KEI_RUNTIME_TOKEN_SOURCE"] != "openshell" {
			t.Fatalf("%q: exit %d, token source %q", ph, code, env["KEI_RUNTIME_TOKEN_SOURCE"])
		}
	}
	for _, v := range notPlaceholders {
		if strings.Contains(v, "\n") {
			continue // the stand-in's env dump is line based
		}
		if code, env := runLauncher(t, "KEI_CREDENTIAL_SOURCE=provider", "KEI_RUNTIME_TOKEN_SOURCE=openshell", "KEI_RUNTIME_TOKEN="+v); code != 3 || len(env) != 0 {
			t.Fatalf("%q: exit %d, want 3 and no kei-proxy", v, code)
		}
	}
	for _, src := range []string{"", "KEI_RUNTIME_TOKEN_SOURCE=", "KEI_RUNTIME_TOKEN_SOURCE=env", "KEI_RUNTIME_TOKEN_SOURCE=OPENSHELL"} {
		env := []string{"KEI_CREDENTIAL_SOURCE=provider", "KEI_RUNTIME_TOKEN=" + dummyPlaceholder}
		if src != "" {
			env = append(env, src)
		}
		if code, got := runLauncher(t, env...); code != 2 || len(got) != 0 {
			t.Fatalf("provider mode with %q: exit %d, want 2 and no kei-proxy", src, code)
		}
	}
	cred := filepath.Join(t.TempDir(), "credential")
	if err := os.WriteFile(cred, []byte(dummyToken+"\n"), 0o400); err != nil {
		t.Fatal(err)
	}
	code, env := runLauncher(t, "KEI_CREDENTIAL_SOURCE=file", "KEI_CREDENTIAL_FILE="+cred, "KEI_RUNTIME_TOKEN_SOURCE=openshell", "KEI_RUNTIME_TOKEN="+dummyPlaceholder)
	if code != 0 || env["KEI_RUNTIME_TOKEN"] != dummyToken {
		t.Fatalf("file mode: exit %d", code)
	}
	if v, ok := env["KEI_RUNTIME_TOKEN_SOURCE"]; ok {
		t.Fatalf("file mode kept KEI_RUNTIME_TOKEN_SOURCE=%q", v)
	}
}

const goodManifest = `{"schema":"kei.tool-manifest/v3","tools":[{"name":"inbox.gmail_read","service":"gmail","source":"pi-agent-template","operation_class":"read","route":{"harness_executor":{"executor":"pi-agent-template","registration":"inbox.gmail_read"}},"enabled":true}]}`

func withManifest(t *testing.T, r rig, body string) string {
	t.Helper()
	dir := filepath.Join(r.l.AgentDir, "policy")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	p := filepath.Join(dir, "kei-tools.json")
	if err := os.WriteFile(p, []byte(body), 0o644); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestToolManifestBootstrapsBeforeServe(t *testing.T) {
	r := newRig(t, "")
	p := withManifest(t, r, goodManifest)
	code, o, raw, _ := r.run(t, goodInput)
	if code != 0 || o.Status != "ok" {
		t.Fatalf("exit %d %s", code, raw)
	}
	calls := mustRead(t, filepath.Join(r.work, "calls"))
	if !strings.HasPrefix(calls, "runtime bootstrap\nserve\n") {
		t.Fatalf("kei-proxy calls %q, want bootstrap then serve", calls)
	}
	be := readEnv(t, filepath.Join(r.work, "bootstrap-env.json"))
	if be["KEI_TOOL_MANIFEST"] != p || be["KEI_RUNTIME_TOKEN"] != dummyToken {
		t.Fatalf("bootstrap env: manifest %q", be["KEI_TOOL_MANIFEST"])
	}
	if _, ok := readEnv(t, filepath.Join(r.work, "pi-env"))["KEI_TOOL_MANIFEST"]; ok {
		t.Fatal("Pi got KEI_TOOL_MANIFEST")
	}
}

func TestNoConnectorToolsNoBootstrap(t *testing.T) {
	for _, body := range []string{"", `{"schema":"kei.tool-manifest/v3","tools":[]}`} {
		r := newRig(t, "")
		if body != "" {
			withManifest(t, r, body)
		}
		if code, _, raw, _ := r.run(t, goodInput); code != 0 {
			t.Fatalf("exit %d %s", code, raw)
		}
		if _, err := os.Stat(filepath.Join(r.work, "bootstrap-env.json")); err == nil {
			t.Fatal("bootstrap ran for an agent with no connector tools")
		}
		if _, ok := readEnv(t, filepath.Join(r.work, "proxy-env.json"))["KEI_TOOL_MANIFEST"]; ok {
			t.Fatal("serve got KEI_TOOL_MANIFEST")
		}
	}
}

// A tool-sync failure is only a stderr line from kei-proxy (exit 0); the
// launcher must stop there: no serve, no Pi.
func TestToolSyncFailureStopsBeforePi(t *testing.T) {
	for _, sc := range []string{"sync-fails", "manifest-fails", "bootstrap-fails"} {
		t.Run(sc, func(t *testing.T) {
			r := newRig(t, sc)
			withManifest(t, r, goodManifest)
			code, o, raw, errs := r.run(t, goodInput)
			if code != 1 || reason(o) != "tool_sync_failed" {
				t.Fatalf("exit %d %s\n%s", code, raw, errs)
			}
			for _, f := range []string{"pi-args", "pi-env", "proxy-env.json"} {
				if _, err := os.Stat(filepath.Join(r.work, f)); err == nil {
					t.Fatalf("%s exists: serve or Pi started after a failed tool sync", f)
				}
			}
		})
	}
}

func TestToolManifestUnreadable(t *testing.T) {
	r := newRig(t, "")
	withManifest(t, r, "not json")
	if code, o, raw, _ := r.run(t, goodInput); code != 1 || reason(o) != "tool_manifest_invalid" {
		t.Fatalf("exit %d %s", code, raw)
	}
}

// The placeholder shapes OpenShell 0.1.11 issues for KEI_RUNTIME_TOKEN
// (crates/openshell-core/src/secrets.rs) and kei-proxy 0.16.0
// accepts: canonical, revision-scoped, stable handle. All made up.
const dummyPlaceholder = "openshell:resolve:env:v3_KEI_RUNTIME_TOKEN"

var realPlaceholders = []string{
	"openshell:resolve:env:KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:v1_KEI_RUNTIME_TOKEN",
	dummyPlaceholder,
	"openshell:resolve:env:v18446744073709551615_KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:s" + strings.Repeat("0123456789abcdef", 4) + "_KEI_RUNTIME_TOKEN",
}

// Near misses: kei-proxy refuses each, so run-task does too.
var notPlaceholders = []string{
	"",
	"openshell:resolve:",
	"openshell:resolve:env:",
	"openshell:resolve:x y",
	"openshell:other:abc",
	"openshell:resolve:env:v1abcdef",
	"openshell:resolve:env:v1:KEI_RUNTIME_TOKEN:0123abcd",
	"openshell:resolve:env:v0_KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:v01_KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:v_KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:v18446744073709551616_KEI_RUNTIME_TOKEN", // past uint64
	"openshell:resolve:env:s" + strings.Repeat("0123456789abcdef", 4)[:63] + "_KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:s" + strings.Repeat("0123456789ABCDEF", 4) + "_KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:v1_v2_KEI_RUNTIME_TOKEN",
	"openshell:resolve:env:v1_OTHER_TOKEN",
	"openshell:resolve:env:KEI_RUNTIME_TOKEN_X",
	"openshell:resolve:env:kei_runtime_token",
	"openshell:resolve:env:KEI_RUNTIME_TOKEN\n",
	" openshell:resolve:env:KEI_RUNTIME_TOKEN",
	"Bearer " + dummyToken,
	dummyToken,
}

func TestIsPlaceholder(t *testing.T) {
	for _, v := range realPlaceholders {
		if !isPlaceholder(v) {
			t.Errorf("%q refused", v)
		}
	}
	for _, v := range notPlaceholders {
		if isPlaceholder(v) {
			t.Errorf("%q accepted", v)
		}
	}
}

// With a kei-runtime provider attached, KEI_RUNTIME_TOKEN holds an OpenShell
// placeholder. An image built with a kei-proxy before 0.16.0, which rejects
// it, stops with provider_unsupported and starts nothing.
func TestProviderUnsupportedStopsBeforeKeiProxy(t *testing.T) {
	r := newRig(t, "")
	code, o, raw, _ := r.run(t, goodInput, "KEI_RUNTIME_TOKEN="+dummyPlaceholder)
	if code != 1 || reason(o) != "provider_unsupported" {
		t.Fatalf("exit %d %s", code, raw)
	}
	if _, err := os.Stat(filepath.Join(r.work, "calls")); err == nil {
		t.Fatal("kei-proxy ran in provider mode with an unsupported kei-proxy")
	}
}

// piEnvHolds reports a Pi environment entry that names the token source or
// holds the placeholder.
func piEnvHolds(env map[string]string, placeholder string) string {
	for k, v := range env {
		if k == "KEI_RUNTIME_TOKEN_SOURCE" || k == "KEI_RUNTIME_TOKEN" || strings.Contains(v, placeholder) || strings.Contains(v, "openshell:resolve") {
			return k
		}
	}
	return ""
}

// When the image's kei-proxy accepts placeholders: the launcher reads no
// file (even one that is mounted), kei-proxy gets the placeholder and
// KEI_RUNTIME_TOKEN_SOURCE=openshell (bootstrap and serve), Pi gets neither.
func TestProviderModeReadsNoFile(t *testing.T) {
	for _, ph := range realPlaceholders {
		t.Run(ph, func(t *testing.T) {
			r := newRig(t, "")
			r.l.ProviderOK = true
			withManifest(t, r, goodManifest)
			if err := os.Chmod(r.cred, 0o000); err != nil { // reading it would fail
				t.Fatal(err)
			}
			code, o, raw, errs := r.run(t, goodInput, "KEI_RUNTIME_TOKEN="+ph, "KEI_GMAIL_CONNECTOR_ID=conn-1")
			if code != 0 || o.Status != "ok" {
				t.Fatalf("exit %d %s\n%s", code, raw, errs)
			}
			for _, f := range []string{"proxy-env.json", "bootstrap-env.json"} {
				penv := readEnv(t, filepath.Join(r.work, f))
				if penv["KEI_RUNTIME_TOKEN"] != ph || penv["KEI_CREDENTIAL_SOURCE"] != "provider" || penv["KEI_RUNTIME_TOKEN_SOURCE"] != "openshell" {
					t.Fatalf("%s: credential source %q, token source %q", f, penv["KEI_CREDENTIAL_SOURCE"], penv["KEI_RUNTIME_TOKEN_SOURCE"])
				}
				if _, ok := penv["KEI_CREDENTIAL_FILE"]; ok {
					t.Fatalf("%s: provider mode passed the credential file path", f)
				}
			}
			if k := piEnvHolds(readEnv(t, filepath.Join(r.work, "pi-env")), ph); k != "" {
				t.Fatalf("Pi got %s", k)
			}
		})
	}
	// No mount at all is fine in provider mode.
	r2 := newRig(t, "")
	r2.l.ProviderOK = true
	os.Remove(r2.cred)
	if code, _, raw, _ := r2.run(t, goodInput, "KEI_RUNTIME_TOKEN="+dummyPlaceholder); code != 0 {
		t.Fatalf("provider mode without a mount: exit %d %s", code, raw)
	}
}

// File mode: the launcher drops any inherited KEI_RUNTIME_TOKEN and uses the
// mounted file. KEI_RUNTIME_TOKEN_SOURCE stays unset, even when the driver
// sets it: kei-proxy would refuse the real token with it.
func TestFileModeSource(t *testing.T) {
	r := newRig(t, "")
	withManifest(t, r, goodManifest)
	if code, _, raw, _ := r.run(t, goodInput, "KEI_RUNTIME_TOKEN_SOURCE=openshell", "KEI_GMAIL_CONNECTOR_ID=conn-1"); code != 0 {
		t.Fatalf("exit %d %s", code, raw)
	}
	for _, f := range []string{"proxy-env.json", "bootstrap-env.json"} {
		penv := readEnv(t, filepath.Join(r.work, f))
		if penv["KEI_CREDENTIAL_SOURCE"] != "file" || penv["KEI_RUNTIME_TOKEN"] != dummyToken {
			t.Fatalf("%s: file mode env: source %q", f, penv["KEI_CREDENTIAL_SOURCE"])
		}
		if v, ok := penv["KEI_RUNTIME_TOKEN_SOURCE"]; ok {
			t.Fatalf("%s: file mode set KEI_RUNTIME_TOKEN_SOURCE=%q", f, v)
		}
	}
	if k := piEnvHolds(readEnv(t, filepath.Join(r.work, "pi-env")), dummyPlaceholder); k != "" {
		t.Fatalf("Pi got %s", k)
	}
}

func TestNonPlaceholderTokenRefused(t *testing.T) {
	for _, v := range notPlaceholders {
		r := newRig(t, "")
		r.l.ProviderOK = true
		if code, o, raw, _ := r.run(t, goodInput, "KEI_RUNTIME_TOKEN="+v); code != 1 || reason(o) != "env_token_forbidden" {
			t.Fatalf("%q: exit %d %s", v, code, raw)
		}
		if _, err := os.Stat(filepath.Join(r.work, "calls")); err == nil {
			t.Fatalf("%q: kei-proxy ran", v)
		}
	}
}

// Provider mode is on only for a kei-proxy release that accepts a
// placeholder: 0.16.0 and later.
func TestProviderSupported(t *testing.T) {
	for _, tc := range []struct {
		version, first string
		want           bool
	}{
		{"0.14.0", "", false},
		{"0.15.0", "", false},
		{"", "", false},
		{"", "0.16.0", false},
		{"0.14.0", "0.16.0", false},
		{"0.15.0", "0.16.0", false},
		{"0.15.9", "0.16.0", false},
		{"0.16.0", "0.16.0", true},
		{"0.16.1", "0.16.0", true},
		{"0.17.0", "0.16.0", true},
		{"1.0.0", "0.16.0", true},
		{"0.16.0-rc.1", "0.16.0", false},
		{"v0.16.0", "0.16.0", false},
		{"proxy-v0.16.0", "0.16.0", false},
		{"0.16", "0.16.0", false},
		{"0.16.0", "junk", false},
	} {
		if got := providerSupported(tc.version, tc.first); got != tc.want {
			t.Errorf("providerSupported(%q, %q) = %v, want %v", tc.version, tc.first, got, tc.want)
		}
	}
	for v, want := range map[string]bool{"0.14.0": false, "0.15.0": false, "0.16.0": true} {
		if providerSupported(v, firstProviderRelease) != want {
			t.Fatalf("kei-proxy %s: provider mode %v, want %v", v, !want, want)
		}
	}
	if imageLayout.ProviderOK != providerSupported(keiProxyVersion, firstProviderRelease) {
		t.Fatal("imageLayout.ProviderOK does not follow the pinned kei-proxy version")
	}
}

// The weekday is the one of now's own date, whatever zone this process or UTC is in.
func TestPromptWeekday(t *testing.T) {
	local := time.Local
	t.Cleanup(func() { time.Local = local })
	for _, zone := range []*time.Location{time.UTC, time.FixedZone("", -7*3600), time.FixedZone("", 14*3600)} {
		time.Local = zone
		for now, want := range map[string]string{
			"2026-12-06T15:00:00-07:00": "Sunday",
			"2026-12-06T23:59:59-07:00": "Sunday", // Monday in UTC
			"2026-12-07T00:00:00-07:00": "Monday",
			"2026-12-07T00:30:00+05:30": "Monday", // Sunday in UTC
			"2026-12-07T13:59:59+14:00": "Monday", // Sunday in UTC
			"2026-12-31T23:59:59+00:00": "Thursday",
			"2028-02-29T12:00:00+01:00": "Tuesday",
		} {
			got := prompt("r-0123456789ab", Request{Context: RequestContext{Now: now}})
			if line := `Context: {"weekday": "` + want + `", "now": "` + now + `", `; !strings.Contains(got, line) {
				t.Errorf("local zone %v: prompt lacks %s\n%s", zone, line, got)
			}
		}
	}
}

func TestPythonJSON(t *testing.T) {
	for in, want := range map[string]string{
		`{"a":"x,y: z","b":[1,2],"c":{}}`: `{"a": "x,y: z", "b": [1, 2], "c": {}}`,
		`{"q":"say \"a\",\"b\":c"}`:       `{"q": "say \"a\",\"b\":c"}`,
		`[]`:                              `[]`,
	} {
		if got := pythonJSON([]byte(in)); got != want {
			t.Errorf("%s: got %s", in, got)
		}
	}
}

// Pi gets AGENT_WEB only for a request without earlier answers and without
// reminders, and never from run-task's own environment.
func TestWebOnlyWithoutPrivateContext(t *testing.T) {
	const history = `[{"owner":"any email","pedro":"One, from the bank."}]`
	const active = `[{"id":"wf-3","kind":"reminder","fires_at":"2026-12-06T15:20:00-07:00","text":"call the clinic"}]`
	for _, tc := range []struct {
		name, history, active string
		web                   bool
	}{
		{"neither", "[]", "[]", true},
		{"history", history, "[]", false},
		{"active", "[]", active, false},
		{"both", history, active, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newRig(t, "")
			in := `{"schema":"pedro.assistant-request/v1","correlation_id":"` + cid + `","task":"Weather in Port Avel?","context":{"now":"2026-12-06T15:00:00-07:00","time_zone":"America/Denver","history":` + tc.history + `,"active":` + tc.active + `}}` + "\n"
			if code, res, _, stderr := r.run(t, in, "AGENT_WEB=1"); code != 0 {
				t.Fatalf("exit %d %+v\n%s", code, res, stderr)
			}
			v, ok := readEnv(t, filepath.Join(r.work, "pi-env"))["AGENT_WEB"]
			if ok != tc.web || (ok && v != "1") {
				t.Fatalf("AGENT_WEB = %q (set: %v), want set: %v", v, ok, tc.web)
			}
		})
	}
}

// Pi gets the search key's placeholder only when web is allowed. A real key in
// the environment stops the run.
func TestSearchKey(t *testing.T) {
	const ph = "openshell:resolve:env:v2_BRAVE_SEARCH_API_KEY"
	web := strings.Replace(goodInput, goodInput[strings.Index(goodInput, `"history":`):], `"history":[],"active":[]}}`+"\n", 1)
	for _, tc := range []struct {
		name, in, key, want string
	}{
		{"web", web, ph, ph},
		{"private", goodInput, ph, ""},
		{"no provider", web, "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			r := newRig(t, "")
			var env []string
			if tc.key != "" {
				env = append(env, "BRAVE_SEARCH_API_KEY="+tc.key)
			}
			if code, res, _, stderr := r.run(t, tc.in, env...); code != 0 {
				t.Fatalf("exit %d %+v\n%s", code, res, stderr)
			}
			if got := readEnv(t, filepath.Join(r.work, "pi-env"))["BRAVE_SEARCH_API_KEY"]; got != tc.want {
				t.Fatalf("Pi has %q, want %q", got, tc.want)
			}
			if _, ok := readEnv(t, filepath.Join(r.work, "proxy-env.json"))["BRAVE_SEARCH_API_KEY"]; ok {
				t.Fatal("kei-proxy has the search key's variable")
			}
		})
	}
	for _, in := range []string{web, goodInput} {
		r := newRig(t, "")
		_, res, raw, stderr := r.run(t, in, "BRAVE_SEARCH_API_KEY=made-up-real-key")
		if reason(res) != "env_token_forbidden" || strings.Contains(raw+stderr, "made-up-real-key") {
			t.Fatalf("%+v\n%s", res, stderr)
		}
		if _, err := os.Stat(filepath.Join(r.work, "pi-env")); err == nil {
			t.Fatal("Pi ran")
		}
	}
}
