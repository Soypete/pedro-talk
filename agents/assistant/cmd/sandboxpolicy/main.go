// Command sandboxpolicy writes an agent's OpenShell sandbox policy.
//
//	sandboxpolicy --agent <dir> --model-endpoint https://<host>[:port]/v1
//	    [--model-allowed-ip CIDR]... [--control-plane https://app.haikeilabs.com]
//	    [--kei-provider]
//	    [--format json|yaml]
//
// json (default) is the protobuf JSON the gateway API takes
// (openshell.v1 SandboxPolicy: "filesystem", enum names), which the driver
// passes in SandboxSpec.policy; yaml is the file format of
// `openshell sandbox create --policy` ("filesystem_policy"). Both say the
// same thing:
//
//   - filesystem: the image read-only (/opt/agent, /opt/kei, /opt/kei-lime-pi,
//     /opt/pi), the mounted credential dir /run/kei read-only, the system
//     paths, and only /sandbox, /tmp and /dev/null writable. An explicit
//     policy replaces OpenShell's defaults, so every path the workload needs
//     is listed. Landlock is a hard requirement.
//   - process: UID and GID 1000 (the image's USER).
//   - network, deny by default, per binary. OpenShell matches a binary and its
//     parent processes, so run-task (the parent of both) is in no rule, and
//     kei-proxy and Pi are siblings:
//     kei-proxy (/opt/kei/bin/kei-proxy) -> the control plane :443 only;
//     node (Pi) -> the model endpoint, GET <base>/models and
//     POST <base>/chat/completions only, with allowed_ips for a private
//     address; each tool's CLI (/opt/agent/tools/bin/<id>-real) -> its
//     connector's API hosts only (from policy/kei-tools.json; gmail ->
//     gmail.googleapis.com GET messages list/get). A tool with no Kei
//     connector tool gets no rule. An unknown connector service is refused.
//
// Exit 1 with one reason code on stderr: agent_invalid, kei_tools_invalid,
// unknown_service, bad_model_endpoint, bad_allowed_ip, bad_control_plane.
// Exit 2 on bad usage.
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"

	"github.com/HaikeiLabs/pi-agent-template/internal/agentdef"
)

// Image paths (images/agent/Containerfile). Keep in sync with cmd/runtask.
const (
	keiProxyBin = "/opt/kei/bin/kei-proxy"
	nodeBin     = "/usr/local/bin/node"
	toolBinDir  = "/opt/agent/tools/bin"
	sandboxUID  = "1000"
)

var (
	readOnly  = []string{"/bin", "/usr", "/lib", "/etc", "/proc", "/dev/urandom", "/opt/agent", "/opt/kei", "/opt/kei-lime-pi", "/opt/pi", "/run/kei"}
	readWrite = []string{"/sandbox", "/tmp", "/dev/null"}
	hostRe    = regexp.MustCompile(`^[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*$`)
	pathRe    = regexp.MustCompile(`^(/[A-Za-z0-9._~-]+)*$`)
)

// rule is a REST allow rule.
type rule struct{ method, path string }

// endpoint is one host:port, REST-inspected and enforced. With no rules it
// uses the full-access preset.
type endpoint struct {
	host       string
	port       int
	rules      []rule
	allowedIPs []string
}

type netRule struct {
	name      string
	endpoints []endpoint
	binary    string
}

// services maps a Kei connector service (policy/kei-tools.json "service") to
// the API endpoints its tool CLI calls. Add a service here before a tool
// uses it: an unknown service is refused, never guessed.
var services = map[string][]endpoint{
	"gmail": {{host: "gmail.googleapis.com", port: 443, rules: []rule{
		{"GET", "/gmail/v1/users/me/messages"},
		{"GET", "/gmail/v1/users/me/messages/*"},
	}}},
	// The web tool. Same host and path as openshell/providers/brave-search.yaml.
	"brave_search": {{host: "api.search.brave.com", port: 443, rules: []rule{
		{"GET", "/res/v1/web/search"},
	}}},
}

type refusal struct{ reason, detail string }

func (r refusal) Error() string { return r.reason + ": " + r.detail }

func refuse(reason, format string, a ...any) error {
	return refusal{reason, fmt.Sprintf(format, a...)}
}

type multi []string

func (m *multi) String() string     { return strings.Join(*m, ",") }
func (m *multi) Set(v string) error { *m = append(*m, v); return nil }

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("sandboxpolicy", flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	agent := fs.String("agent", "", "")
	model := fs.String("model-endpoint", "", "")
	cp := fs.String("control-plane", "https://app.haikeilabs.com", "")
	keiProvider := fs.Bool("kei-provider", false, "")
	format := fs.String("format", "json", "")
	var ips multi
	fs.Var(&ips, "model-allowed-ip", "")
	if err := fs.Parse(args); err != nil || fs.NArg() != 0 || *agent == "" || *model == "" || (*format != "json" && *format != "yaml") {
		fmt.Fprintln(stderr, "usage: sandboxpolicy --agent DIR --model-endpoint URL [--model-allowed-ip CIDR]... [--control-plane URL] [--kei-provider] [--format json|yaml]")
		return 2
	}
	rules, err := build(*agent, *model, ips, *cp)
	if err == nil && *keiProvider {
		// The attached kei-runtime provider profile contributes kei-proxy's
		// control-plane rule, with its exact routes. A full-access rule here
		// would widen it, so leave it out.
		kept := rules[:0]
		for _, r := range rules {
			if r.name != "kei_control_plane" {
				kept = append(kept, r)
			}
		}
		rules = kept
	}
	if err != nil {
		var r refusal
		if !errors.As(err, &r) {
			r = refusal{"internal_error", ""}
		}
		fmt.Fprintln(stderr, "sandboxpolicy: "+r.Error())
		return 1
	}
	if *format == "yaml" {
		_, _ = io.WriteString(stdout, renderYAML(rules))
	} else {
		_, _ = stdout.Write(renderJSON(rules))
	}
	return 0
}

func build(agentDir, model string, ips []string, cp string) ([]netRule, error) {
	def, err := agentdef.Load(agentDir)
	if err != nil {
		return nil, refuse("agent_invalid", "%v", err)
	}
	cpHost, cpPort, _, err := httpsURL(cp)
	if err != nil {
		return nil, refuse("bad_control_plane", "%s must be https://host[:port]", cp)
	}
	mHost, mPort, mBase, err := httpsURL(model)
	if err != nil {
		return nil, refuse("bad_model_endpoint", "--model-endpoint must be https://host[:port][/path] without credentials, query or fragment")
	}
	var allowed []string
	for _, ip := range ips {
		p, err := netip.ParsePrefix(ip)
		if err != nil {
			a, aerr := netip.ParseAddr(ip)
			if aerr != nil {
				return nil, refuse("bad_allowed_ip", "%q is not an IP or CIDR", ip)
			}
			p = netip.PrefixFrom(a, a.BitLen())
		}
		a := p.Masked().Addr()
		if a.IsLoopback() || a.IsLinkLocalUnicast() || a.IsUnspecified() || a.IsMulticast() || p.Bits() < 8 {
			return nil, refuse("bad_allowed_ip", "%q is loopback, link-local, unspecified or too broad", ip)
		}
		allowed = append(allowed, p.Masked().String())
	}
	if a, err := netip.ParseAddr(mHost); err == nil && a.IsPrivate() && len(allowed) == 0 {
		return nil, refuse("bad_allowed_ip", "a private model address needs --model-allowed-ip")
	}

	rules := []netRule{
		{name: "kei_control_plane", binary: keiProxyBin, endpoints: []endpoint{{host: cpHost, port: cpPort}}},
		{name: "model", binary: nodeBin, endpoints: []endpoint{{host: mHost, port: mPort, allowedIPs: allowed, rules: []rule{
			{"GET", mBase + "/models"},
			{"POST", mBase + "/chat/completions"},
		}}}},
	}
	tools, err := connectorServices(agentDir)
	if err != nil {
		return nil, err
	}
	for _, id := range def.ToolIDs {
		svcs := tools[id]
		sort.Strings(svcs)
		for _, svc := range svcs {
			eps, ok := services[svc]
			if !ok {
				return nil, refuse("unknown_service", "tool %s uses connector service %q, which sandboxpolicy has no endpoints for", id, svc)
			}
			rules = append(rules, netRule{name: "tool_" + strings.ReplaceAll(id, "-", "_") + "_" + svc, binary: toolBinDir + "/" + id + "-real", endpoints: eps})
		}
	}
	return rules, nil
}

// httpsURL splits an https URL into host, port (443 by default) and its path
// without a trailing slash.
func httpsURL(raw string) (string, int, string, error) {
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "https" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Opaque != "" || strings.ContainsAny(raw, " \t\r\n\"'\\$`*") {
		return "", 0, "", errors.New("bad url")
	}
	host := u.Hostname()
	if host == "" || (!hostRe.MatchString(host) && net.ParseIP(host) == nil) {
		return "", 0, "", errors.New("bad host")
	}
	port := 443
	if p := u.Port(); p != "" {
		n, err := strconv.Atoi(p)
		if err != nil || n < 1 || n > 65535 {
			return "", 0, "", errors.New("bad port")
		}
		port = n
	}
	base := strings.TrimSuffix(u.EscapedPath(), "/")
	if !pathRe.MatchString(base) {
		return "", 0, "", errors.New("bad path")
	}
	return strings.ToLower(host), port, base, nil
}

// connectorServices maps each tool id to the services of its Kei connector
// tools: policy/kei-tools.json tools named "<toolId>.<name>". A missing file
// means no connector tools.
func connectorServices(agentDir string) (map[string][]string, error) {
	b, err := os.ReadFile(filepath.Join(agentDir, "policy", "kei-tools.json"))
	if errors.Is(err, os.ErrNotExist) {
		return map[string][]string{}, nil
	}
	if err != nil {
		return nil, refuse("kei_tools_invalid", "unreadable")
	}
	var m struct {
		Tools []struct {
			Name    string `json:"name"`
			Service string `json:"service"`
			Enabled *bool  `json:"enabled"`
		} `json:"tools"`
	}
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, refuse("kei_tools_invalid", "not JSON")
	}
	out := map[string][]string{}
	for _, t := range m.Tools {
		if t.Enabled != nil && !*t.Enabled {
			continue
		}
		id, _, ok := strings.Cut(t.Name, ".")
		if !ok || t.Service == "" {
			return nil, refuse("kei_tools_invalid", "tool %q needs a <toolId>.<name> name and a service", t.Name)
		}
		if !contains(out[id], t.Service) {
			out[id] = append(out[id], t.Service)
		}
	}
	return out, nil
}

func contains(s []string, v string) bool {
	for _, x := range s {
		if x == v {
			return true
		}
	}
	return false
}

// renderJSON writes protobuf JSON (openshell.v1 SandboxPolicy field names and
// enum names), keys in a fixed order.
func renderJSON(rules []netRule) []byte {
	type allow struct {
		Method string `json:"method"`
		Path   string `json:"path"`
	}
	type l7 struct {
		Allow allow `json:"allow"`
	}
	type ep struct {
		Host        string   `json:"host"`
		Port        int      `json:"port"`
		Protocol    string   `json:"protocol"`
		Enforcement string   `json:"enforcement"`
		Access      string   `json:"access,omitempty"`
		Rules       []l7     `json:"rules,omitempty"`
		AllowedIPs  []string `json:"allowed_ips,omitempty"`
	}
	type bin struct {
		Path string `json:"path"`
	}
	type nr struct {
		Name      string `json:"name"`
		Endpoints []ep   `json:"endpoints"`
		Binaries  []bin  `json:"binaries"`
	}
	nps := map[string]nr{}
	for _, r := range rules {
		var eps []ep
		for _, e := range r.endpoints {
			x := ep{Host: e.host, Port: e.port, Protocol: "rest", Enforcement: "NETWORK_ENFORCEMENT_MODE_ENFORCE", AllowedIPs: e.allowedIPs}
			if len(e.rules) == 0 {
				x.Access = "NETWORK_ACCESS_PRESET_FULL"
			}
			for _, rr := range e.rules {
				x.Rules = append(x.Rules, l7{allow{rr.method, rr.path}})
			}
			eps = append(eps, x)
		}
		nps[r.name] = nr{Name: r.name, Endpoints: eps, Binaries: []bin{{r.binary}}}
	}
	doc := struct {
		Version         int `json:"version"`
		Filesystem      any `json:"filesystem"`
		Landlock        any `json:"landlock"`
		Process         any `json:"process"`
		NetworkPolicies any `json:"network_policies"`
	}{
		Version: 1,
		Filesystem: struct {
			IncludeWorkdir bool     `json:"include_workdir"`
			ReadOnly       []string `json:"read_only"`
			ReadWrite      []string `json:"read_write"`
		}{false, readOnly, readWrite},
		Landlock:        map[string]string{"compatibility": "hard_requirement"},
		Process:         map[string]string{"run_as_user": sandboxUID, "run_as_group": sandboxUID},
		NetworkPolicies: nps,
	}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetIndent("", "  ")
	enc.SetEscapeHTML(false)
	_ = enc.Encode(doc)
	return buf.Bytes()
}

// renderYAML writes the `openshell sandbox create --policy` YAML form.
func renderYAML(rules []netRule) string {
	var b strings.Builder
	q := strconv.Quote
	list := func(xs []string) string {
		var parts []string
		for _, x := range xs {
			parts = append(parts, q(x))
		}
		return "[" + strings.Join(parts, ", ") + "]"
	}
	b.WriteString("# Generated by cmd/sandboxpolicy; do not edit by hand.\n")
	b.WriteString("version: 1\n")
	b.WriteString("filesystem_policy:\n  include_workdir: false\n")
	b.WriteString("  read_only: " + list(readOnly) + "\n")
	b.WriteString("  read_write: " + list(readWrite) + "\n")
	b.WriteString("landlock:\n  compatibility: hard_requirement\n")
	b.WriteString("process:\n  run_as_user: " + q(sandboxUID) + "\n  run_as_group: " + q(sandboxUID) + "\n")
	b.WriteString("network_policies:\n")
	for _, r := range rules {
		b.WriteString("  " + r.name + ":\n    name: " + r.name + "\n    endpoints:\n")
		for _, e := range r.endpoints {
			b.WriteString("      - host: " + q(e.host) + "\n")
			b.WriteString("        port: " + strconv.Itoa(e.port) + "\n")
			b.WriteString("        protocol: rest\n        enforcement: enforce\n")
			if len(e.allowedIPs) > 0 {
				b.WriteString("        allowed_ips: " + list(e.allowedIPs) + "\n")
			}
			if len(e.rules) == 0 {
				b.WriteString("        access: full\n")
				continue
			}
			b.WriteString("        rules:\n")
			for _, rr := range e.rules {
				b.WriteString("          - allow:\n              method: " + rr.method + "\n              path: " + q(rr.path) + "\n")
			}
		}
		b.WriteString("    binaries:\n      - path: " + q(r.binary) + "\n")
	}
	return b.String()
}
