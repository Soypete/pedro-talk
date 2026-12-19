package keiops

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"regexp"
	"time"

	"github.com/haikeilabs/agentware/go/kei/evaluator"
	"github.com/haikeilabs/agentware/go/kei/runtimesocket"
)

// ownerSocket is a tokenless client of kei-proxy's owner-only Unix socket.
// It implements operations.Authorizer (the surface Agentware's operation
// Runner needs) for kei-lime-pi's owner mode: requests carry no
// Authorization header and no X-Kei-Session, so the daemon binds them to the
// installation owner's session. Only POST /v1/authorize and
// POST /v1/credentials:release are tokenless on the socket, and those are the
// only routes it calls.
//
// Agentware's runtimesocket.Client is not used for transport because it
// always sends KEI_RUNTIME_TOKEN and a named session (it refuses to send
// without the token). The request bodies, schemas and result types are
// Agentware's (runtimesocket constants, ReleaseRequest, ReleaseResult).
type ownerSocket struct {
	path    string
	timeout time.Duration
	http    *http.Client
}

const maxSocketResponse = 1 << 20

func newOwnerSocket(path string) *ownerSocket {
	s := &ownerSocket{path: path, timeout: runtimesocket.DefaultTimeout}
	s.http = &http.Client{
		Transport: &http.Transport{
			Proxy: nil, // ambient HTTP(S)_PROXY must never reroute a socket request
			DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
				var d net.Dialer
				return d.DialContext(ctx, "unix", s.path)
			},
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	return s
}

// errUnavailable is a transport failure or a malformed answer: the Runner
// turns any error from Authorize/ReleaseCredential into a deny.
var errUnavailable = errors.New("kei-proxy socket unavailable")

var safeCode = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)

// refusalCode is the daemon's error code for a non-2xx answer, when it is a
// well-formed snake_case token ("" otherwise). Messages are never read.
func refusalCode(body []byte) string {
	var parsed struct {
		Error any `json:"error"`
	}
	if json.Unmarshal(body, &parsed) != nil {
		return ""
	}
	code := ""
	switch e := parsed.Error.(type) {
	case map[string]any:
		code, _ = e["code"].(string)
	case string:
		code = e
	}
	if !safeCode.MatchString(code) {
		return ""
	}
	return code
}

// post sends one tokenless request. A 2xx JSON object is returned as the
// answer; a 4xx with a safe error code is returned as refused (the daemon
// refused this caller: a deny, not an outage); anything else is
// errUnavailable.
func (s *ownerSocket) post(ctx context.Context, path string, body map[string]any) (answer map[string]any, refused string, err error) {
	ctx, cancel := context.WithTimeout(ctx, s.timeout)
	defer cancel()
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(body); err != nil {
		return nil, "", errUnavailable
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://kei-proxy"+path, &buf)
	if err != nil {
		return nil, "", errUnavailable
	}
	req.Header.Set("Content-Type", "application/json")
	res, err := s.http.Do(req)
	if err != nil {
		return nil, "", errUnavailable
	}
	defer res.Body.Close()
	data, err := io.ReadAll(io.LimitReader(res.Body, maxSocketResponse+1))
	if err != nil || len(data) > maxSocketResponse {
		return nil, "", errUnavailable
	}
	if res.StatusCode < 200 || res.StatusCode > 299 {
		if res.StatusCode >= 400 && res.StatusCode <= 499 {
			if code := refusalCode(data); code != "" {
				return nil, code, nil
			}
		}
		return nil, "", errUnavailable
	}
	if err := json.Unmarshal(data, &answer); err != nil || answer == nil {
		return nil, "", errUnavailable
	}
	return answer, "", nil
}

func putIf(body map[string]any, k, v string) {
	if v != "" {
		body[k] = v
	}
}

// Authorize sends kei.authorize-request/v1 with no user, agent or workspace:
// the daemon takes the subject from the owner session.
func (s *ownerSocket) Authorize(ctx context.Context, req evaluator.AuthorizeRequest) (map[string]any, error) {
	if (req.ConnectorID == "") != (req.Capability == "") || (req.ConnectorID != "" && req.Resource == "") {
		return nil, fmt.Errorf("authorize: %w", runtimesocket.ErrInvalidAuthorize)
	}
	body := map[string]any{"schema": runtimesocket.AuthorizeRequestSchema, "tool": req.Tool}
	if req.ConnectorID != "" {
		body["connector"] = map[string]string{"connector_id": req.ConnectorID, "capability": req.Capability}
	}
	putIf(body, "action", req.Action)
	putIf(body, "resource", req.Resource)
	putIf(body, "span_id", req.SpanID)
	putIf(body, "parent_span", req.ParentSpan)
	putIf(body, "framework", req.Framework)
	putIf(body, "tool_args_digest", req.ToolArgsDigest)
	putIf(body, "binding_version", req.BindingVersion)
	if req.DelegationDepth > 0 {
		body["delegation_depth"] = req.DelegationDepth
	}
	if req.ToolArgs != nil {
		body["tool_args"] = req.ToolArgs
	}
	if req.ToolContext != nil {
		body["tool_context"] = req.ToolContext
	}
	answer, refused, err := s.post(ctx, "/v1/authorize", body)
	if err != nil {
		return nil, err
	}
	if refused != "" {
		// The daemon refused the caller (tokenless owner mode off, no owner
		// subject in the bundle, ...): a deny with that code.
		return map[string]any{"schema": runtimesocket.AuthorizeResponseSchema, "decision": "deny", "reason_code": refused}, nil
	}
	if _, ok := answer["decision"].(string); !ok || answer["schema"] != runtimesocket.AuthorizeResponseSchema {
		return nil, errUnavailable
	}
	return answer, nil
}

// ReleaseCredential sends kei.credential-release-request/v1. userID is
// ignored: the owner session names the subject.
func (s *ownerSocket) ReleaseCredential(ctx context.Context, _ string, req runtimesocket.ReleaseRequest) (*runtimesocket.ReleaseResult, error) {
	if (req.ConnectorID == "") != (req.Capability == "") || (req.ConnectorID == "" && (req.Tool == "" || req.ToolArgs == nil)) {
		return nil, fmt.Errorf("release credential: %w", runtimesocket.ErrInvalidRelease)
	}
	body := map[string]any{"schema": runtimesocket.CredentialReleaseRequestSchema, "resource": req.Resource}
	if req.ConnectorID != "" {
		body["connector"] = map[string]string{"connector_id": req.ConnectorID, "capability": req.Capability}
	}
	putIf(body, "tool", req.Tool)
	putIf(body, "span_id", req.SpanID)
	putIf(body, "parent_span", req.ParentSpan)
	putIf(body, "framework", req.Framework)
	putIf(body, "tool_args_digest", req.ToolArgsDigest)
	if req.DelegationDepth > 0 {
		body["delegation_depth"] = req.DelegationDepth
	}
	if req.ToolArgs != nil {
		body["tool_args"] = req.ToolArgs
	}
	if req.ToolContext != nil {
		body["tool_context"] = req.ToolContext
	}
	answer, refused, err := s.post(ctx, "/v1/credentials:release", body)
	if err != nil {
		return nil, err
	}
	if refused != "" {
		return &runtimesocket.ReleaseResult{Decision: "deny", ReasonCode: refused}, nil
	}
	dec, _ := answer["decision"].(string)
	if dec == "" || answer["schema"] != runtimesocket.CredentialReleaseResponseSchema {
		return nil, errUnavailable
	}
	out := &runtimesocket.ReleaseResult{Decision: dec}
	out.ReasonCode, _ = answer["reason_code"].(string)
	out.BundleState, _ = answer["bundle_state"].(string)
	out.PolicyID, _ = answer["policy_id"].(string)
	if c, ok := answer["credential"].(map[string]any); ok {
		cred := &runtimesocket.Credential{}
		cred.ConnectorID, _ = c["connector_id"].(string)
		cred.Issuer, _ = c["issuer"].(string)
		cred.Resource, _ = c["resource"].(string)
		cred.AccountModel, _ = c["account_model"].(string)
		cred.AccessToken, _ = c["access_token"].(string)
		cred.ExpiresAt, _ = c["expires_at"].(string)
		out.Credential = cred
	}
	return out, nil
}
