package keiops

import (
	"context"
	"errors"
	"testing"
)

func TestAuthorizeTool(t *testing.T) {
	answer := func(status int, body any) func() (int, any) { return func() (int, any) { return status, body } }
	decision := func(d, code string) func() (int, any) {
		return answer(200, map[string]any{"schema": "kei.authorize-response/v1", "decision": d, "reason_code": code})
	}
	for _, tc := range []struct {
		name         string
		authorize    func() (int, any)
		reason, code string
		exit         int
	}{
		{"allow", allowAuthorize, "", "", 0},
		{"permit, as kei-proxy says it", decision("permit", ""), "", "", 0},
		{"deny", decision("deny", "no_matching_policy"), "kei_denied", "no_matching_policy", ExitDenied},
		{"deny with unsafe text", decision("deny", "Some <text>"), "kei_denied", "denied", ExitDenied},
		{"any other decision", decision("unmatched", ""), "kei_denied", "denied", ExitDenied},
		{"caller refused", answer(403, map[string]any{"error": map[string]string{"code": "owner_session_required"}}), "kei_denied", "owner_session_required", ExitDenied},
		{"daemon failure", answer(500, map[string]any{}), "kei_unavailable", "", ExitUnavailable},
		{"wrong schema", answer(200, map[string]any{"decision": "allow"}), "kei_unavailable", "", ExitUnavailable},
	} {
		t.Run(tc.name, func(t *testing.T) {
			d := &fakeDaemon{authorize: tc.authorize}
			err := AuthorizeTool(context.Background(), env(map[string]string{SocketPathEnv: startDaemon(t, d)}), "web.search")
			if tc.reason == "" {
				if err != nil {
					t.Fatal(err)
				}
			} else {
				var ke *Error
				if !errors.As(err, &ke) || ke.Reason != tc.reason || ke.Detail != tc.code || ke.Exit != tc.exit {
					t.Fatalf("got %#v", err)
				}
			}
			if len(d.requests) != 1 || d.requests[0].Path != "/v1/authorize" || d.requests[0].Authorization != "" || d.requests[0].Session != "" {
				t.Fatalf("requests %+v", d.requests)
			}
			// Only the tool is named: no connector, and no words of the call.
			if b := d.requests[0].Body; len(b) != 2 || b["tool"] != "web.search" {
				t.Fatalf("body %v", b)
			}
		})
	}
}

func TestAuthorizeToolEnvironment(t *testing.T) {
	for _, tc := range []struct {
		vars   map[string]string
		reason string
	}{
		{map[string]string{}, "kei_socket_missing"},
		{map[string]string{SocketPathEnv: "kei.sock"}, "kei_socket_missing"},
		{map[string]string{SocketPathEnv: "/nonexistent/kei.sock", "KEI_RUNTIME_TOKEN": plantedToken}, "kei_env_forbidden"},
		{map[string]string{SocketPathEnv: "/nonexistent/kei.sock", "KEI_SESSION_ID": "s"}, "kei_env_forbidden"},
		{map[string]string{SocketPathEnv: "/nonexistent/kei.sock"}, "kei_unavailable"},
	} {
		var ke *Error
		if err := AuthorizeTool(context.Background(), env(tc.vars), "web.search"); !errors.As(err, &ke) || ke.Reason != tc.reason || ke.Exit != ExitUnavailable {
			t.Errorf("%v: %v", tc.vars, err)
		}
	}
}
