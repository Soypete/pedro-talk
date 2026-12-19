// Package agentdef loads and validates a template agent's agent.json.
package agentdef

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

const (
	maxFileSize         = 16 * 1024
	maxTools            = 4
	requiredInstruction = "skill/SKILL.md"
)

var (
	idRe      = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`)
	versionRe = regexp.MustCompile(`^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$`)
	toolRe    = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,31}$`)
	groupRe   = regexp.MustCompile(`^[a-z][a-z0-9-]{0,62}$`)
	uuidRe    = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
)

// reserved holds names a tool id may not take: anything bash runs before or
// instead of the .agent/bin shim (builtins, keywords), exec wrappers that run
// another program, shells and interpreters, and binaries Pi puts ahead of PATH
// (~/.pi/agent/bin holds pi, fd and rg). Keep in sync with guard/rules.ts RESERVED.
var reserved = func() map[string]bool {
	m := map[string]bool{}
	for _, n := range strings.Fields(`
		alias bg bind break builtin caller case cd command compgen complete compopt
		continue coproc declare dirs disown do done echo elif else enable esac eval
		exec exit export false fc fg fi for function getopts hash help history if in
		jobs kill let local logout mapfile popd printf pushd pwd read readarray
		readonly return select set shift shopt source suspend test then time times
		trap true type typeset ulimit umask unalias unset until wait while
		env xargs nice nohup timeout sudo doas su stdbuf setsid chroot nsenter
		unshare busybox sh bash zsh dash ksh fish python python3 node perl ruby pi
		fd rg kei-proxy`) {
		m[n] = true
	}
	return m
}()

// Definition is the parsed agent.json.
type Definition struct {
	ID             string   `json:"id"`
	Version        string   `json:"version"`
	Instructions   string   `json:"instructions"`
	ModelProfileID string   `json:"modelProfileId"`
	ToolIDs        []string `json:"toolIds"`
	KeiGroup       string   `json:"keiGroup"`
	// ProxyPort is the loopback TCP port of this agent's own kei-proxy
	// (scripts/start-kei-proxy.sh). Optional; 0 means unset.
	ProxyPort int `json:"proxyPort,omitempty"`
}

// Error is a validation failure with a stable machine-readable Reason.
type Error struct {
	Reason string
	Detail string
}

func (e *Error) Error() string {
	if e.Detail == "" {
		return e.Reason
	}
	return e.Reason + ": " + e.Detail
}

func fail(reason, format string, args ...any) error {
	return &Error{Reason: reason, Detail: fmt.Sprintf(format, args...)}
}

// Load reads and validates root/agent.json.
func Load(root string) (Definition, error) {
	var def Definition

	f, err := os.Open(filepath.Join(root, "agent.json"))
	if err != nil {
		if errors.Is(err, fs.ErrNotExist) {
			return def, fail("not_found", "agent.json not found in %s", root)
		}
		return def, fail("unreadable", "%v", err)
	}
	defer f.Close()

	data, err := io.ReadAll(io.LimitReader(f, maxFileSize+1))
	if err != nil {
		return def, fail("unreadable", "%v", err)
	}
	if len(data) > maxFileSize {
		return def, fail("unreadable", "agent.json exceeds %d bytes", maxFileSize)
	}

	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&def); err != nil {
		if strings.HasPrefix(err.Error(), "json: unknown field") {
			return Definition{}, fail("unknown_field", "%v", err)
		}
		return Definition{}, fail("invalid_json", "%v", err)
	}
	if _, err := dec.Token(); err != io.EOF {
		return Definition{}, fail("invalid_json", "unexpected data after top-level value")
	}

	if err := validate(root, def); err != nil {
		return Definition{}, err
	}
	return def, nil
}

func validate(root string, def Definition) error {
	if !idRe.MatchString(def.ID) {
		return fail("bad_id", "id %q must match %s", def.ID, idRe)
	}
	if !versionRe.MatchString(def.Version) {
		return fail("bad_version", "version %q must be MAJOR.MINOR.PATCH", def.Version)
	}
	if def.Instructions != requiredInstruction {
		return fail("bad_instructions", "instructions must be %q, got %q", requiredInstruction, def.Instructions)
	}
	if st, err := os.Stat(filepath.Join(root, filepath.FromSlash(def.Instructions))); err != nil || !st.Mode().IsRegular() {
		return fail("bad_instructions", "%s does not exist", def.Instructions)
	}
	if def.ModelProfileID != "default" && !uuidRe.MatchString(def.ModelProfileID) {
		return fail("bad_model_profile", "modelProfileId must be a UUID or \"default\"")
	}
	if n := len(def.ToolIDs); n < 1 || n > maxTools {
		return fail("bad_tools", "toolIds must contain 1-%d entries, got %d", maxTools, n)
	}
	seen := make(map[string]bool, len(def.ToolIDs))
	for _, id := range def.ToolIDs {
		if !toolRe.MatchString(id) {
			return fail("bad_tools", "tool id %q must match %s", id, toolRe)
		}
		if reserved[id] {
			return fail("reserved_tool", "tool id %q is a shell builtin, keyword, wrapper or shadowed name", id)
		}
		if seen[id] {
			return fail("bad_tools", "duplicate tool id %q", id)
		}
		seen[id] = true
	}
	for _, id := range def.ToolIDs {
		if st, err := os.Stat(filepath.Join(root, "tools", id)); err != nil || !st.IsDir() {
			return fail("missing_tool_dir", "tools/%s/ does not exist", id)
		}
	}
	if !groupRe.MatchString(def.KeiGroup) {
		return fail("bad_group", "keiGroup %q must match %s", def.KeiGroup, groupRe)
	}
	if def.ProxyPort != 0 && (def.ProxyPort < 1024 || def.ProxyPort > 65535) {
		return fail("bad_proxy_port", "proxyPort must be 1024-65535, got %d", def.ProxyPort)
	}
	return nil
}
