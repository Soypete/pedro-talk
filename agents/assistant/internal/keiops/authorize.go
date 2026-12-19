package keiops

import (
	"context"
	"path/filepath"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
)

// AuthorizeTool asks kei-proxy whether the owner may call a registered tool
// that uses no connector. nil means allowed; anything else is an *Error. Only
// the tool's name is sent, never the words of the call.
func AuthorizeTool(ctx context.Context, lookup func(string) (string, bool), tool string) error {
	sock, err := ownerSocketPath(lookup)
	if err != nil {
		return err
	}
	answer, err := newOwnerSocket(sock).Authorize(ctx, evaluator.AuthorizeRequest{Tool: tool})
	if err != nil {
		return &Error{Reason: "kei_unavailable", Exit: ExitUnavailable}
	}
	// The words Agentware's evaluator accepts; kei-proxy 0.16.0 says permit.
	if d := answer["decision"]; d == "allow" || d == "permit" {
		return nil
	}
	code, _ := answer["reason_code"].(string)
	if !safeCode.MatchString(code) {
		code = "denied"
	}
	return &Error{Reason: "kei_denied", Exit: ExitDenied, Detail: code}
}

// ownerSocketPath is the agent's kei-proxy socket. A process that holds a Kei
// runtime credential or a named session is refused.
func ownerSocketPath(lookup func(string) (string, bool)) (string, error) {
	for _, k := range []string{"KEI_RUNTIME_TOKEN", "KEI_SESSION_ID"} {
		if _, ok := lookup(k); ok {
			return "", &Error{Reason: "kei_env_forbidden", Exit: ExitUnavailable, Detail: k}
		}
	}
	sock, _ := lookup(SocketPathEnv)
	if sock == "" || !filepath.IsAbs(sock) {
		return "", &Error{Reason: "kei_socket_missing", Exit: ExitUnavailable}
	}
	return sock, nil
}
