package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"

	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connection"
	gmail "github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/gmail/v1"
	"github.com/HaikeiLabs/kei-connector-contracts/gen/go/kei/connectors/gmail/v1/gmailops"
	"github.com/HaikeiLabs/pi-agent-template/internal/keiops"
)

// Gmail is reached only through Kei (internal/keiops): every call is
// authorized on the agent's kei-proxy socket as a generated gmail operation,
// and the daemon releases the provider credential for that call only. This
// CLI never reads a token from its environment.

const (
	gmailTimeout    = 10 * time.Second
	gmailMaxRespLen = 1 << 20
)

var (
	// retryWait is the pause before the one retry.
	retryWait = 300 * time.Millisecond
	// attemptTimeout bounds a first try, so that a retry fits in gmailTimeout.
	attemptTimeout = 5 * time.Second
)

// newGmailCaller builds the Kei caller. Tests replace it.
var newGmailCaller = func(lookup func(string) (string, bool)) (keiops.Caller, error) {
	return keiops.NewGmailCaller(lookup)
}

type gmailClient struct {
	caller  keiops.Caller
	retried bool
}

var errTimeout = errors.New("request timed out")

// requestErr replaces an error of the connection. It never wraps it: provider
// and URL text stay out.
func requestErr(err error) error {
	var ne net.Error
	if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &ne) && ne.Timeout()) {
		return errTimeout
	}
	return errors.New("request failed")
}

// mayPass reports a failure that may be gone in a moment: a timeout, 429 or 5xx.
func mayPass(err error) bool {
	var ge *gmailStatusError
	if errors.As(err, &ge) {
		return ge.status == http.StatusTooManyRequests || ge.status >= 500
	}
	return errors.Is(err, errTimeout)
}

// read runs one Gmail request, and once more if its failure may pass. A command
// has one retry in all. Only for requests that change nothing.
func (c *gmailClient) read(ctx context.Context, request func(context.Context) error) error {
	if c.retried {
		return request(ctx)
	}
	first, cancel := context.WithTimeout(ctx, attemptTimeout)
	defer cancel()
	err := request(first)
	if !mayPass(err) {
		return err
	}
	c.retried = true
	select {
	case <-ctx.Done():
		return err
	case <-time.After(retryWait):
	}
	return request(ctx)
}

func newGmailClient(lookup func(string) (string, bool)) (*gmailClient, error) {
	c, err := newGmailCaller(lookup)
	if err != nil {
		return nil, err
	}
	return &gmailClient{caller: c}, nil
}

type gmailMsg struct {
	ID           string    `json:"id"`
	Snippet      string    `json:"snippet"`
	InternalDate string    `json:"internalDate"`
	Payload      gmailPart `json:"payload"`
}

type gmailPart struct {
	MimeType string                         `json:"mimeType"`
	Headers  []struct{ Name, Value string } `json:"headers"`
	Body     struct{ Data string }          `json:"body"`
	Parts    []gmailPart                    `json:"parts"`
}

func (p gmailPart) header(name string) string {
	for _, h := range p.Headers {
		if strings.EqualFold(h.Name, name) {
			return h.Value
		}
	}
	return ""
}

// text returns the first text/plain body, else the first text/html body.
func (p gmailPart) text(mime string) string {
	if p.MimeType == mime && p.Body.Data != "" {
		if b, err := base64.URLEncoding.DecodeString(p.Body.Data); err == nil {
			return string(b)
		}
		if b, err := base64.RawURLEncoding.DecodeString(p.Body.Data); err == nil {
			return string(b)
		}
	}
	for _, c := range p.Parts {
		if s := c.text(mime); s != "" {
			return s
		}
	}
	return ""
}

func (m gmailMsg) toMessage(withBody bool) message {
	date := ""
	if ms, err := strconv.ParseInt(m.InternalDate, 10, 64); err == nil {
		date = time.UnixMilli(ms).UTC().Format(time.RFC3339)
	}
	out := message{ID: m.ID, From: headerText(m.Payload.header("From")), Subject: headerText(m.Payload.header("Subject")), Date: date, Snippet: snippetOf(m.Snippet)}
	if withBody {
		body := m.Payload.text("text/plain")
		if body == "" {
			body = m.Payload.text("text/html")
		}
		if body == "" {
			body = m.Snippet
		}
		out.Body = cleanText(body)
	}
	return out
}

// gmailStatusError is an answer from Gmail that is not a success: its status
// and, if Google named one of googleReasons, that code. Never provider text.
type gmailStatusError struct {
	status int
	reason string
}

func (e *gmailStatusError) Error() string { return fmt.Sprintf("gmail_http_%d", e.status) }

// googleReasons are the Google error codes that may be shown.
var googleReasons = map[string]string{
	"SERVICE_DISABLED":                "service_disabled",
	"ACCESS_TOKEN_SCOPE_INSUFFICIENT": "scope_insufficient",
	"ACCESS_TOKEN_EXPIRED":            "token_expired",
	"CREDENTIALS_MISSING":             "credentials_missing",
	"RATE_LIMIT_EXCEEDED":             "rate_limit_exceeded",
	"accessNotConfigured":             "service_disabled",
	"insufficientPermissions":         "scope_insufficient",
	"authError":                       "token_invalid",
	"failedPrecondition":              "failed_precondition",
	"domainPolicy":                    "domain_policy",
}

func googleReason(body []byte) string {
	type code struct {
		Reason string `json:"reason"`
	}
	var b struct {
		Error struct {
			Details []code `json:"details"`
			Errors  []code `json:"errors"`
		} `json:"error"`
	}
	if json.Unmarshal(body, &b) != nil {
		return ""
	}
	for _, c := range append(b.Error.Details, b.Error.Errors...) {
		if r := googleReasons[c.Reason]; r != "" {
			return r
		}
	}
	return ""
}

// fetch runs gmail.messages.get. The generated GetMessage response carries
// only id, thread, snippet and date, so the call is made on the released
// connection with Gmail's format parameter to read headers (and the body).
func (c *gmailClient) fetch(id string, withBody bool) (message, error) {
	ctx, cancel := context.WithTimeout(context.Background(), gmailTimeout)
	defer cancel()
	format := "metadata"
	if withBody {
		format = "full"
	}
	p := url.Values{"format": {format}}
	if !withBody {
		p["metadataHeaders"] = []string{"From", "Subject"}
	}
	var m gmailMsg
	get := func(conn connection.HTTP) func(context.Context) error {
		return func(ctx context.Context) error {
			status, _, body, err := conn.Do(ctx, http.MethodGet, "/gmail/v1/users/me/messages/"+url.PathEscape(id), p, nil)
			if err != nil {
				return requestErr(err)
			}
			if status == http.StatusNotFound {
				return errNotFound
			}
			if status != http.StatusOK {
				return &gmailStatusError{status: status, reason: googleReason(body)}
			}
			if len(body) > gmailMaxRespLen {
				return errors.New("response too large")
			}
			return json.Unmarshal(body, &m)
		}
	}
	err := c.caller.Call(ctx, gmailops.OpGetMessage, &gmail.GetMessageRequest{UserId: "me", MessageId: id}, func(conn connection.HTTP) error {
		return c.read(ctx, get(conn))
	})
	if err != nil {
		return message{}, err
	}
	return m.toMessage(withBody), nil
}

// search runs gmail.messages.list (generated operation), then a metadata
// fetch per message. Gmail lists the newest first. Without a query only the
// inbox is listed; Gmail leaves spam and trash out of both. more says that
// limit left messages out.
func (c *gmailClient) search(query string, limit, sinceDays int) (items []message, more bool, err error) {
	ctx, cancel := context.WithTimeout(context.Background(), gmailTimeout)
	defer cancel()
	if query == "" {
		query = "in:inbox"
	}
	q := fmt.Sprintf("%s newer_than:%dd", query, sinceDays)
	n := int32(limit)
	req := &gmail.ListMessagesRequest{UserId: "me", Q: &q, MaxResults: &n}
	var ids []string
	list := func(conn connection.HTTP) func(context.Context) error {
		return func(ctx context.Context) error {
			resp, err := gmailops.New(conn).ListMessages(ctx, req)
			var ce *connection.Error
			if errors.As(err, &ce) && ce.Status >= 400 {
				failed := &gmailStatusError{status: ce.Status}
				if !mayPass(failed) {
					// The generated error has no body. Ask once more, only to learn Google's
					// reason code; nothing else of the answer is kept.
					_, _, body, _ := conn.Do(ctx, http.MethodGet, "/gmail/v1/users/me/messages", url.Values{"maxResults": {"1"}}, nil)
					failed.reason = googleReason(body)
				}
				return failed
			}
			if err != nil {
				return requestErr(err)
			}
			for _, m := range resp.GetMessages() {
				ids = append(ids, m.GetId())
			}
			more = resp.GetNextPageToken() != ""
			return nil
		}
	}
	err = c.caller.Call(ctx, gmailops.OpListMessages, req, func(conn connection.HTTP) error {
		return c.read(ctx, list(conn))
	})
	if err != nil {
		return nil, false, err
	}
	if len(ids) > limit {
		ids, more = ids[:limit], true
	}
	items = []message{}
	for _, id := range ids {
		if !idPattern.MatchString(id) {
			return nil, false, errors.New("invalid message id")
		}
		msg, err := c.fetch(id, false)
		if err != nil {
			return nil, false, err
		}
		items = append(items, msg)
	}
	return items, more, nil
}
