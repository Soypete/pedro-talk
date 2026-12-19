// Package piflags builds the Pi CLI flags for a template agent. cmd/piargs
// (herdr) and cmd/runtask (the OpenShell sandbox image) both use it, so the
// two runtimes load the same extensions, tools and skill.
package piflags

import (
	"encoding/json"
	"os"
	"regexp"
)

// Provider is the Pi provider id cmd/resolvemodel writes (kei-lime-pi uses
// the same id for its model-profile option).
const Provider = "kei-model-profile"

// A model id becomes a Pi argv word: no leading dash, no spaces (the same
// rule as cmd/resolvemodel).
var modelRe = regexp.MustCompile(`^[A-Za-z0-9._:/@+][A-Za-z0-9._:/@+-]{0,255}$`)

// Flags returns Pi's flags, relative to Pi's working directory (the agent
// worktree, which holds skill/ and .agent/sessions): no discovered skills,
// context files, MCP or extensions; the guard extension, then kei-lime-pi;
// only the bash, read and write tools; the agent's skill. With a non-empty
// model it also selects the Kei model profile provider and that model.
// Pi's session file goes to .agent/sessions (herdr, cmd/piargs).
func Flags(guard, keiLimePi, model string) []string {
	return build([]string{guard, keiLimePi}, []string{"--session-dir", "./.agent/sessions"}, model)
}

// SandboxFlags is Flags for the OpenShell sandbox (cmd/runtask): Pi keeps no
// session file (--no-session), and the conversation log extension convLog, if
// not empty, is loaded last, so it records what the other extensions let through. The log
// is written outside the worktree, where the guard lets Pi neither read nor
// write.
func SandboxFlags(guard, keiLimePi, convLog, model string) []string {
	extensions := []string{guard, keiLimePi}
	if convLog != "" {
		extensions = append(extensions, convLog)
	}
	return build(extensions, []string{"--no-session"}, model)
}

func build(extensions, session []string, model string) []string {
	flags := []string{
		"--no-skills", "--skill", "./skill",
		"--no-context-files", "--no-mcp", "--no-extensions",
	}
	for _, e := range extensions {
		flags = append(flags, "-e", e)
	}
	flags = append(flags,
		"--tools", "bash,read,write",
		"--append-system-prompt", "./skill/SKILL.md",
	)
	flags = append(flags, session...)
	if model != "" {
		flags = append(flags, "--provider", Provider, "--model", model)
	}
	return flags
}

// ProfileModel returns the one model id of the kei-model-profile provider in
// a Pi models.json, or a reason code: model_config_missing (unreadable) or
// model_config_invalid (any other provider, not exactly one model, or a model
// id that cannot be a Pi argv word).
func ProfileModel(path string) (string, string) {
	b, err := os.ReadFile(path)
	if err != nil {
		return "", "model_config_missing"
	}
	var m struct {
		Providers map[string]struct {
			Models []struct {
				ID string `json:"id"`
			} `json:"models"`
		} `json:"providers"`
	}
	if err := json.Unmarshal(b, &m); err != nil || len(m.Providers) != 1 {
		return "", "model_config_invalid"
	}
	p, ok := m.Providers[Provider]
	if !ok || len(p.Models) != 1 || !modelRe.MatchString(p.Models[0].ID) {
		return "", "model_config_invalid"
	}
	return p.Models[0].ID, ""
}
