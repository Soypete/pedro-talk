// Package keiops runs a tool's connector operations through Kei with the
// Agentware SDK, in kei-lime-pi's tokenless owner mode.
//
// A Caller authorizes one generated connector operation on the agent's
// kei-proxy socket (KEI_RUNTIME_SOCKET_PATH), has the daemon release the
// scoped provider credential for exactly that call, and hands the caller an
// already authenticated connection to the provider. The Kei runtime
// credential is never read: a process that has KEI_RUNTIME_TOKEN or
// KEI_SESSION_ID in its environment is refused.
//
// Fail closed: every refusal is an *Error with a fixed Reason and exit code.
// Errors never carry daemon messages, provider text or a credential; Detail
// is at most Kei's snake_case reason code.
package keiops

import (
	"context"
	"errors"
	"net/http"
	"regexp"
	"time"

	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connection"
	_ "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/gmail/v1" // registers the gmail contract
	contracts "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/contracts/v1"
	"github.com/haikeilabs/agentware/go/kei/operations"
	"github.com/haikeilabs/agentware/go/middleware"
	"google.golang.org/protobuf/proto"
	"google.golang.org/protobuf/types/known/emptypb"
)

const (
	// SocketPathEnv is the agent's kei-proxy socket (start-herdr sets it).
	SocketPathEnv = "KEI_RUNTIME_SOCKET_PATH"
	// GmailConnectorEnv names the installed Gmail connector (its ID in the
	// policy bundle). Not a secret.
	GmailConnectorEnv = "KEI_GMAIL_CONNECTOR_ID"
	// GmailReadTool is the tool name Gmail reads are authorized as. It is
	// registered by policy/kei-tools.json (harness_executor route) and needs
	// a `kei policy create --allow tool:inbox.gmail_read --connector <gmail>`
	// permit for the credential to be released.
	GmailReadTool = "inbox.gmail_read"

	// Exit codes for a refusal.
	ExitUnavailable = 3 // configuration or kei-proxy unavailable
	ExitDenied      = 4 // Kei denied the call
	ExitUserAction  = 5 // the user must enroll or connect the provider account
)

// ownerLabel is the Runner's subject label. It is never sent: the daemon
// binds tokenless calls to the installation owner.
const ownerLabel = "installation-owner"

// Error is a fail-closed refusal.
type Error struct {
	Reason string // fixed: kei_env_forbidden, kei_socket_missing, ...
	Exit   int
	Detail string // Kei's reason code, when it is a safe token
}

func (e *Error) Error() string {
	if e.Detail != "" {
		return e.Reason + ": " + e.Detail
	}
	return e.Reason
}

// Caller runs one governed connector operation. fn receives the released,
// authenticated connection and makes the provider call; its error is
// returned as is. A refusal before fn runs is an *Error.
type Caller interface {
	Call(ctx context.Context, op connection.Op, req proto.Message, fn func(conn connection.HTTP) error) error
}

type options struct {
	baseURL string
}

// Option customizes NewGmailCaller.
type Option func(*options)

// WithBaseURL replaces the provider origin (tests only).
func WithBaseURL(u string) Option { return func(o *options) { o.baseURL = u } }

var connectorIDPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)

const providerTimeout = 10 * time.Second

// NewGmailCaller builds a Caller for read-only Gmail operations from the
// environment (lookup is os.LookupEnv in production).
func NewGmailCaller(lookup func(string) (string, bool), opts ...Option) (Caller, error) {
	sock, err := ownerSocketPath(lookup)
	if err != nil {
		return nil, err
	}
	installed, _ := lookup(GmailConnectorEnv)
	if !connectorIDPattern.MatchString(installed) {
		return nil, &Error{Reason: "kei_connector_not_configured", Exit: ExitUnavailable}
	}
	o := options{}
	for _, opt := range opts {
		opt(&o)
	}
	contract, ok := contracts.LookupConnector("gmail")
	if !ok {
		return nil, &Error{Reason: "kei_connector_not_configured", Exit: ExitUnavailable}
	}
	var spec *contracts.Connection
	for _, c := range contract.GetConnections() {
		if c.GetName() == "user_oauth" {
			spec = c
		}
	}
	if spec == nil {
		return nil, &Error{Reason: "kei_connector_not_configured", Exit: ExitUnavailable}
	}
	base := o.baseURL
	if base == "" {
		base = spec.GetBaseUrl()
	}
	if base == "" {
		base = contract.GetBaseUrl()
	}
	httpClient := &http.Client{
		Timeout: providerTimeout,
		// The released connection only ever talks to the provider origin.
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	runner := operations.NewRunner(newOwnerSocket(sock), ownerLabel, operations.ConnectorConfig{
		ConnectorID:          "gmail",
		InstalledConnectorID: installed,
		ConnectionName:       spec.GetName(),
		Conn:                 spec,
		BaseURL:              base,
	}, operations.WithHTTPClient(httpClient))
	return &caller{runner: runner, tool: GmailReadTool}, nil
}

type caller struct {
	runner *operations.Runner
	tool   string
}

func (c *caller) Call(ctx context.Context, op connection.Op, req proto.Message, fn func(conn connection.HTTP) error) error {
	var fnErr error
	_, err := operations.Run[proto.Message, *emptypb.Empty](ctx, c.runner, middleware.CallerContext{}, op,
		func(conn any) (*emptypb.Empty, error) {
			h, ok := conn.(connection.HTTP)
			if !ok {
				return nil, &Error{Reason: "kei_unavailable", Exit: ExitUnavailable}
			}
			fnErr = fn(h)
			return &emptypb.Empty{}, fnErr
		}, req, operations.WithToolCall(c.tool, nil, nil))
	if err == nil {
		return nil
	}
	if fnErr != nil {
		return fnErr
	}
	return refusal(err)
}

// refusal maps a Runner error (no provider call was made) to an *Error.
func refusal(err error) error {
	var ke *Error
	if errors.As(err, &ke) {
		return ke
	}
	var enroll *operations.EnrollmentRequiredError
	if errors.As(err, &enroll) {
		return &Error{Reason: "kei_enrollment_required", Exit: ExitUserAction}
	}
	var connect *operations.ConnectRequiredError
	if errors.As(err, &connect) {
		return &Error{Reason: "kei_connect_required", Exit: ExitUserAction}
	}
	var denied *operations.OperationDeniedError
	if errors.As(err, &denied) {
		code := denied.ReasonCode
		if !safeCode.MatchString(code) {
			code = "denied"
		}
		switch code {
		case "proxy_unavailable", "credential_release_failed":
			return &Error{Reason: "kei_unavailable", Exit: ExitUnavailable, Detail: code}
		}
		return &Error{Reason: "kei_denied", Exit: ExitDenied, Detail: code}
	}
	return &Error{Reason: "kei_unavailable", Exit: ExitUnavailable}
}
