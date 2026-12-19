// Command resolvemodel writes a Pi agent's model provider from its Kei model
// profile.
//
//	KEI_RUNTIME_TOKEN=... resolvemodel --socket <kei.sock> --out <pi-agent-dir> \
//	    --worktree <worktree> [--agent-id UUID] [--profile-id UUID]
//	kei-proxy model profile --metadata-only | resolvemodel --profile-json - \
//	    --out <pi-agent-dir> --worktree <worktree> [--agent-id UUID] [--profile-id UUID]
//
// With --profile-json (a file, or - for stdin) it reads the profile that
// `kei-proxy model profile --metadata-only` printed instead of asking the
// socket, and needs no token: it refuses to run if KEI_RUNTIME_TOKEN is set
// (token_not_allowed). The OpenShell sandbox image uses this form, so only
// kei-proxy ever holds the runtime credential (cmd/runtask). The same checks
// apply; the profile must have status "active".
//
// It asks the running kei-proxy for the selected profile with
// GET /v1/model-config on its owner-only Unix socket. That route needs the
// runtime token, which comes only from the environment (scripts/resolve-model.sh
// loads it from proxy.env) and is sent only as the Authorization header on the
// socket. It then writes <pi-agent-dir>/models.json (mode 0600, dir 0700) with
// one provider, kei-model-profile: the endpoint, the model id and the
// OpenAI Chat Completions API kind, plus how Pi gets the key:
//
//   - auth_type none: the literal placeholder "kei-no-auth" (Pi needs a value
//     to list the model; the endpoint is expected to ignore it).
//   - auth_type api_key: never a key. The socket's deprecated key (credential,
//     api_key) is refused, because a model key
//     must never pass through this program. Pi gets a "!command" that reads the
//     profile's secret_ref with the operator's own cloud identity when it needs
//     the key: aws secretsmanager, az keyvault or gcloud secrets. The key is
//     never in Pi's environment or in any file.
//
// Fails closed with one reason code on stderr (exit 1), never printing a token,
// key or daemon message: bad_path, config_in_worktree, pi_dir_unsafe,
// token_missing, bad_socket, bad_agent_id, bad_profile_id,
// kei_proxy_not_running, kei_unauthorized, kei_unavailable,
// model_profile_missing, model_profile_revoked, profile_mismatch,
// agent_mismatch, model_credential_in_listing, bad_endpoint, bad_model,
// auth_type_unsupported, secret_ref_missing, secret_ref_unsupported,
// key_command_not_found, key_command_in_worktree, write_failed,
// token_not_allowed, model_profile_unavailable (--profile-json empty or
// unreadable). Any earlier
// models.json is removed first, so a failed start never reuses an old profile.
// Exit 2 on bad usage.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
)

// Provider is the Pi provider id; kei-lime-pi's model-profile option uses the
// same id and shape (src/model-profile.ts).
const Provider = "kei-model-profile"

const (
	noAuthKey = "kei-no-auth"
	maxBody   = 64 << 10
	timeout   = 10 * time.Second
)

var (
	uuidRe = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
	// Paths go into single-quoted shell words (the pane command, Pi's
	// "!command"): only characters that need no quoting.
	safePathRe = regexp.MustCompile(`^/[A-Za-z0-9._/-]+$`)
	// A model id becomes a Pi argv word: no leading dash, no spaces.
	modelRe = regexp.MustCompile(`^[A-Za-z0-9._:/@+][A-Za-z0-9._:/@+-]{0,255}$`)

	awsRefRe   = regexp.MustCompile(`^aws-secrets-manager://([a-z]{2}(?:-[a-z]+)+-[0-9])/([A-Za-z0-9/_+=.@-]{1,512})$`)
	azureRefRe = regexp.MustCompile(`^https://[A-Za-z0-9-]{3,24}\.vault\.azure\.net/secrets/[A-Za-z0-9-]{1,127}(?:/[A-Za-z0-9]{1,64})?$`)
	gcpRefRe   = regexp.MustCompile(`^projects/([a-z0-9-]{1,63})/secrets/([A-Za-z0-9_-]{1,255})(?:/versions/(latest|[0-9]{1,10}))?$`)
)

type refusal struct{ reason, detail string }

func (r refusal) Error() string {
	if r.detail == "" {
		return r.reason
	}
	return r.reason + ": " + r.detail
}

func refuse(reason, format string, a ...any) error {
	return refusal{reason, fmt.Sprintf(format, a...)}
}

func main() {
	os.Exit(run(os.Args[1:], os.Getenv, exec.LookPath, os.Stderr))
}

type config struct {
	socket, out, worktree, agentID, profileID, profileJSON string
}

// stdin is read for --profile-json -; tests replace it.
var stdin io.Reader = os.Stdin

func run(args []string, getenv func(string) string, lookPath func(string) (string, error), stderr io.Writer) int {
	fs := flag.NewFlagSet("resolvemodel", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	var c config
	fs.StringVar(&c.socket, "socket", "", "")
	fs.StringVar(&c.out, "out", "", "")
	fs.StringVar(&c.worktree, "worktree", "", "")
	fs.StringVar(&c.agentID, "agent-id", "", "")
	fs.StringVar(&c.profileID, "profile-id", "", "")
	fs.StringVar(&c.profileJSON, "profile-json", "", "")
	if err := fs.Parse(args); err != nil || fs.NArg() != 0 || (c.socket == "") == (c.profileJSON == "") || c.out == "" || c.worktree == "" {
		fmt.Fprintln(stderr, "usage: resolvemodel (--socket PATH | --profile-json FILE|-) --out DIR --worktree DIR [--agent-id UUID] [--profile-id UUID]")
		return 2
	}
	model, auth, err := resolve(c, getenv, lookPath)
	if err != nil {
		var r refusal
		if !errors.As(err, &r) {
			r = refusal{"write_failed", ""}
		}
		fmt.Fprintln(stderr, "resolvemodel: "+r.Error())
		return 1
	}
	fmt.Fprintf(stderr, "resolvemodel: model_ok: provider %s, model %s, auth_type %s\n", Provider, model, auth)
	return 0
}

func resolve(c config, getenv func(string) string, lookPath func(string) (string, error)) (string, string, error) {
	out, wt, err := checkPaths(c.out, c.worktree)
	if err != nil {
		return "", "", err
	}
	target := filepath.Join(out, "models.json")
	if err := os.Remove(target); err != nil && !os.IsNotExist(err) {
		return "", "", refuse("pi_dir_unsafe", "cannot remove the old models.json")
	}
	if c.agentID != "" && !uuidRe.MatchString(c.agentID) {
		return "", "", refuse("bad_agent_id", "--agent-id must be a UUID")
	}
	if c.profileID != "" && !uuidRe.MatchString(c.profileID) {
		return "", "", refuse("bad_profile_id", "--profile-id must be a UUID")
	}
	var mc *modelConfig
	if c.profileJSON != "" {
		if _, set := lookup(getenv, "KEI_RUNTIME_TOKEN"); set {
			return "", "", refuse("token_not_allowed", "--profile-json needs no runtime token; do not pass KEI_RUNTIME_TOKEN")
		}
		body, err := readProfile(c.profileJSON)
		if err != nil {
			return "", "", err
		}
		if mc, err = validateProfile(body, c); err != nil {
			return "", "", err
		}
	} else {
		token := getenv("KEI_RUNTIME_TOKEN")
		if strings.TrimSpace(token) == "" {
			return "", "", refuse("token_missing", "KEI_RUNTIME_TOKEN is not set (scripts/resolve-model.sh loads it from proxy.env)")
		}
		if !filepath.IsAbs(c.socket) {
			return "", "", refuse("bad_socket", "--socket must be an absolute path")
		}
		body, err := fetch(c, token)
		if err != nil {
			return "", "", err
		}
		if mc, err = validate(body, c); err != nil {
			return "", "", err
		}
	}
	apiKey := noAuthKey
	if mc.AuthType == "api_key" {
		if apiKey, err = keyCommand(mc.SecretRef, wt, lookPath); err != nil {
			return "", "", err
		}
	}
	if err := writeConfig(out, target, mc.Endpoint, mc.Model, apiKey); err != nil {
		return "", "", err
	}
	return mc.Model, mc.AuthType, nil
}

// checkPaths makes the Pi agent dir (0700, owned by this user, not a symlink)
// after checking that it is not the worktree or inside it.
func checkPaths(outArg, wtArg string) (string, string, error) {
	if !safePathRe.MatchString(outArg) || !safePathRe.MatchString(wtArg) {
		return "", "", refuse("bad_path", "--out and --worktree must be absolute and use only A-Z a-z 0-9 . _ / -")
	}
	wt, err := filepath.EvalSymlinks(filepath.Clean(wtArg))
	if err != nil {
		return "", "", refuse("bad_path", "--worktree does not exist")
	}
	out, err := realish(filepath.Clean(outArg))
	if err != nil {
		return "", "", refuse("pi_dir_unsafe", "cannot resolve --out")
	}
	if within(out, wt) {
		return "", "", refuse("config_in_worktree", "the Pi agent dir must be outside the worktree")
	}
	if !safePathRe.MatchString(out) {
		return "", "", refuse("bad_path", "--out resolves to a path with characters that need quoting")
	}
	if st, err := os.Lstat(outArg); err == nil && !st.IsDir() {
		return "", "", refuse("pi_dir_unsafe", "--out exists and is not a directory")
	}
	old := syscall.Umask(0o077)
	err = os.MkdirAll(out, 0o700)
	syscall.Umask(old)
	if err != nil {
		return "", "", refuse("pi_dir_unsafe", "cannot create --out")
	}
	st, err := os.Lstat(out)
	if err != nil || !st.IsDir() {
		return "", "", refuse("pi_dir_unsafe", "--out is not a directory")
	}
	if sys, ok := st.Sys().(*syscall.Stat_t); !ok || int(sys.Uid) != os.Getuid() {
		return "", "", refuse("pi_dir_unsafe", "--out is not owned by you")
	}
	if err := os.Chmod(out, 0o700); err != nil {
		return "", "", refuse("pi_dir_unsafe", "cannot chmod --out")
	}
	// Re-check after creation: nothing may have moved it into the worktree.
	if again, err := filepath.EvalSymlinks(out); err != nil || again != out || within(out, wt) {
		return "", "", refuse("pi_dir_unsafe", "--out moved")
	}
	return out, wt, nil
}

// realish resolves symlinks in the longest existing prefix of p. A final
// component that is a symlink is reported as unsafe: the Pi agent dir must be
// a real directory.
func realish(p string) (string, error) {
	if st, err := os.Lstat(p); err == nil && st.Mode()&os.ModeSymlink != 0 {
		return "", errors.New("symlink")
	}
	rest := ""
	cur := p
	for {
		if r, err := filepath.EvalSymlinks(cur); err == nil {
			return filepath.Join(r, rest), nil
		}
		parent := filepath.Dir(cur)
		if parent == cur {
			return "", errors.New("no existing ancestor")
		}
		rest = filepath.Join(filepath.Base(cur), rest)
		cur = parent
	}
}

func within(p, dir string) bool {
	return p == dir || strings.HasPrefix(p, dir+string(filepath.Separator))
}

func fetch(c config, token string) ([]byte, error) {
	client := &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{
			Proxy: nil,
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				var d net.Dialer
				return d.DialContext(ctx, "unix", c.socket)
			},
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	q := url.Values{}
	if c.agentID != "" {
		q.Set("agent_id", c.agentID)
	}
	if c.profileID != "" {
		q.Set("profile_id", c.profileID)
	}
	u := "http://kei-proxy/v1/model-config"
	if len(q) > 0 {
		u += "?" + q.Encode()
	}
	req, err := http.NewRequest(http.MethodGet, u, nil)
	if err != nil {
		return nil, refuse("kei_unavailable", "")
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Accept", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		var op *net.OpError
		if errors.As(err, &op) && op.Op == "dial" {
			return nil, refuse("kei_proxy_not_running", "nothing answers on %s", c.socket)
		}
		return nil, refuse("kei_unavailable", "request failed")
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, maxBody+1))
	if err != nil || len(body) > maxBody {
		return nil, refuse("kei_unavailable", "response unreadable or too large")
	}
	switch {
	case resp.StatusCode == http.StatusUnauthorized:
		return nil, refuse("kei_unauthorized", "kei-proxy refused the runtime token in proxy.env")
	case resp.StatusCode != http.StatusOK:
		return nil, refuse("kei_unavailable", "HTTP %d", resp.StatusCode)
	}
	return body, nil
}

// modelConfig is the GET /v1/model-config body (kei-connector-runtime
// serve.go modelConfigResponse). Credential and APIKey are only read to
// refuse a response that carries a key.
type modelConfig struct {
	Status     string           `json:"status"`
	AgentID    string           `json:"agent_id"`
	ProfileID  string           `json:"profile_id"`
	Model      string           `json:"model"`
	Endpoint   string           `json:"endpoint"`
	AuthType   string           `json:"auth_type"`
	SecretRef  string           `json:"secret_ref"`
	Credential *string          `json:"credential"`
	APIKey     *json.RawMessage `json:"api_key"`
}

func validate(body []byte, c config) (*modelConfig, error) {
	var mc modelConfig
	if err := json.Unmarshal(body, &mc); err != nil {
		return nil, refuse("kei_unavailable", "response is not JSON")
	}
	switch mc.Status {
	case "":
	case "no_profile":
		return nil, refuse("model_profile_missing", "no active model profile is assigned to the selected agent")
	case "profile_revoked":
		return nil, refuse("model_profile_revoked", "the selected model profile is not active")
	default:
		return nil, refuse("kei_unavailable", "unknown status")
	}
	// A model key must never pass through this program, so a key from the
	// socket is refused and never used. kei-proxy 0.9.1 and the
	// compatibility window send it; start kei-proxy with
	// KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=false (start-kei-proxy.sh does).
	if (mc.Credential != nil && *mc.Credential != "") || mc.APIKey != nil {
		return nil, refuse("model_credential_in_listing", "kei-proxy returned the model key; use kei-proxy >= 0.10.0 with KEI_PROXY_MODEL_CREDENTIAL_IN_LISTINGS=false")
	}
	return check(&mc, c)
}

// lookup reports whether getenv's variable is set. getenv cannot tell an
// empty value from an unset one, so an empty value counts as unset.
func lookup(getenv func(string) string, k string) (string, bool) {
	v := getenv(k)
	return v, v != ""
}

// readProfile reads the --profile-json input (a file, or - for stdin), at
// most 64 KiB.
func readProfile(name string) ([]byte, error) {
	var r io.Reader = stdin
	if name != "-" {
		f, err := os.Open(name)
		if err != nil {
			return nil, refuse("model_profile_unavailable", "cannot open --profile-json")
		}
		defer f.Close()
		r = f
	}
	body, err := io.ReadAll(io.LimitReader(r, maxBody+1))
	if err != nil || len(body) > maxBody {
		return nil, refuse("model_profile_unavailable", "--profile-json is unreadable or too large")
	}
	if len(strings.TrimSpace(string(body))) == 0 {
		return nil, refuse("model_profile_unavailable", "--profile-json is empty (kei-proxy model profile printed nothing)")
	}
	return body, nil
}

// cliProfile is what `kei-proxy model profile --metadata-only` prints
// (kei-connector-runtime runtime/model_profile.go ModelProfile). APIKey is
// only read to refuse output that carries a key (the deprecated non
// --metadata-only form).
type cliProfile struct {
	ProfileID    string           `json:"profile_id"`
	AgentID      string           `json:"agent_id"`
	Endpoint     string           `json:"endpoint"`
	DefaultModel string           `json:"default_model"`
	AuthType     string           `json:"auth_type"`
	Status       string           `json:"status"`
	SecretRef    string           `json:"secret_ref"`
	APIKey       *json.RawMessage `json:"api_key"`
}

func validateProfile(body []byte, c config) (*modelConfig, error) {
	var p cliProfile
	if err := json.Unmarshal(body, &p); err != nil {
		return nil, refuse("kei_unavailable", "kei-proxy model profile output is not JSON")
	}
	if p.APIKey != nil {
		return nil, refuse("model_credential_in_listing", "kei-proxy model profile printed the model key; run it with --metadata-only")
	}
	if p.Status != "active" {
		return nil, refuse("model_profile_revoked", "the selected model profile is not active")
	}
	return check(&modelConfig{ProfileID: p.ProfileID, AgentID: p.AgentID, Model: p.DefaultModel,
		Endpoint: p.Endpoint, AuthType: p.AuthType, SecretRef: p.SecretRef}, c)
}

// check applies the checks both inputs share: the selected profile and
// agent, the model id, the endpoint and the auth type.
func check(mc *modelConfig, c config) (*modelConfig, error) {
	if c.profileID != "" && !strings.EqualFold(mc.ProfileID, c.profileID) {
		return nil, refuse("profile_mismatch", "kei-proxy returned a different profile")
	}
	if c.agentID != "" && !strings.EqualFold(mc.AgentID, c.agentID) {
		return nil, refuse("agent_mismatch", "kei-proxy returned a different agent")
	}
	if !modelRe.MatchString(mc.Model) {
		return nil, refuse("bad_model", "model id is empty or has characters Pi's flags cannot take")
	}
	ep, err := endpoint(mc.Endpoint)
	if err != nil {
		return nil, err
	}
	mc.Endpoint = ep
	switch mc.AuthType {
	case "none":
	case "api_key":
		if mc.SecretRef == "" {
			return nil, refuse("secret_ref_missing", "the api_key profile names no secret_ref")
		}
	default:
		return nil, refuse("auth_type_unsupported", "auth_type must be none or api_key")
	}
	return mc, nil
}

func endpoint(raw string) (string, error) {
	u, err := url.Parse(raw)
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" || u.User != nil ||
		u.RawQuery != "" || u.Fragment != "" || u.Opaque != "" || strings.ContainsAny(raw, " \t\r\n\"'\\$`") {
		return "", refuse("bad_endpoint", "the profile endpoint must be an http(s) URL without credentials, query or fragment")
	}
	return strings.TrimSuffix(u.String(), "/"), nil
}

// keyCommand is Pi's "!command" that prints the key from secretRef with the
// operator's own cloud identity. Pi runs it with /bin/sh when it first needs
// the key and keeps the output in memory. The CLI is resolved now, to an
// absolute path outside the worktree, so a binary on Pi's PATH (the
// worktree's .agent/bin comes first there) cannot stand in for it. Every
// value is single-quoted and restricted to characters that need no quoting.
func keyCommand(ref, wt string, lookPath func(string) (string, error)) (string, error) {
	var cli string
	var args func(bin string) string
	switch {
	case awsRefRe.MatchString(ref):
		m := awsRefRe.FindStringSubmatch(ref)
		cli = "aws"
		args = func(bin string) string {
			return fmt.Sprintf("'%s' secretsmanager get-secret-value --region '%s' --secret-id '%s' --query SecretString --output text", bin, m[1], m[2])
		}
	case azureRefRe.MatchString(ref):
		cli = "az"
		args = func(bin string) string {
			return fmt.Sprintf("'%s' keyvault secret show --id '%s' --query value --output tsv", bin, ref)
		}
	case gcpRefRe.MatchString(ref):
		m := gcpRefRe.FindStringSubmatch(ref)
		version := m[3]
		if version == "" {
			version = "latest"
		}
		cli = "gcloud"
		args = func(bin string) string {
			return fmt.Sprintf("'%s' secrets versions access '%s' --secret '%s' --project '%s'", bin, version, m[2], m[1])
		}
	default:
		return "", refuse("secret_ref_unsupported", "secret_ref is not an aws-secrets-manager://, Azure Key Vault or GCP Secret Manager reference this template reads")
	}
	bin, err := lookPath(cli)
	if err != nil {
		return "", refuse("key_command_not_found", "%s is not on PATH (needed to read the profile's secret_ref)", cli)
	}
	if !filepath.IsAbs(bin) || !safePathRe.MatchString(bin) {
		return "", refuse("bad_path", "the %s path must be absolute and use only A-Z a-z 0-9 . _ / -", cli)
	}
	if within(bin, wt) {
		return "", refuse("key_command_in_worktree", "%s resolves inside the worktree", cli)
	}
	if real, err := filepath.EvalSymlinks(bin); err == nil && within(real, wt) {
		return "", refuse("key_command_in_worktree", "%s resolves inside the worktree", cli)
	}
	return "!" + args(bin), nil
}

type piModel struct {
	ID string `json:"id"`
}

type piProvider struct {
	BaseURL string    `json:"baseUrl"`
	API     string    `json:"api"`
	APIKey  string    `json:"apiKey"`
	Models  []piModel `json:"models"`
}

type piModels struct {
	Providers map[string]piProvider `json:"providers"`
}

func writeConfig(dir, target, ep, model, apiKey string) error {
	b, err := json.MarshalIndent(piModels{Providers: map[string]piProvider{
		Provider: {BaseURL: ep, API: "openai-completions", APIKey: apiKey, Models: []piModel{{ID: model}}},
	}}, "", "  ")
	if err != nil {
		return refuse("write_failed", "")
	}
	tmp, err := os.CreateTemp(dir, ".models-*.json")
	if err != nil {
		return refuse("write_failed", "cannot create a file in --out")
	}
	defer os.Remove(tmp.Name())
	if err := tmp.Chmod(0o600); err != nil {
		tmp.Close()
		return refuse("write_failed", "")
	}
	if _, err := tmp.Write(append(b, '\n')); err != nil {
		tmp.Close()
		return refuse("write_failed", "")
	}
	if err := tmp.Close(); err != nil {
		return refuse("write_failed", "")
	}
	if err := os.Rename(tmp.Name(), target); err != nil {
		return refuse("write_failed", "")
	}
	return nil
}
