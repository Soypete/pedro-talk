package main

import (
	"encoding/json"
	"errors"
	"flag"
	"io"
	"regexp"
	"strings"
	"unicode"

	"github.com/HaikeiLabs/pi-agent-template/internal/keiops"
)

const (
	exitOK     = 0
	exitUsage  = 2
	exitSource = 3

	defaultSinceDays = 7

	defaultFixture = "tools/inbox/fixtures/inbox.json"
)

var idPattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)

// cliError carries an exit code and a fixed reason string.
type cliError struct {
	code   int
	reason string
	detail string // Kei's reason code, a safe snake_case token
	google string // one of googleReasons
}

func (e *cliError) Error() string { return e.reason }

func usageErr(reason string) error { return &cliError{code: exitUsage, reason: reason} }

// sourceErr maps a source failure: a Kei refusal keeps its fixed reason and
// exit code; anything else is source_error (no provider text is printed).
func sourceErr(err error) error {
	var ke *keiops.Error
	if errors.As(err, &ke) {
		return &cliError{code: ke.Exit, reason: ke.Reason, detail: ke.Detail}
	}
	if errors.Is(err, errNotFound) {
		return &cliError{code: exitSource, reason: "not_found"}
	}
	var ge *gmailStatusError
	if errors.As(err, &ge) {
		return &cliError{code: exitSource, reason: ge.Error(), google: ge.reason}
	}
	return &cliError{code: exitSource, reason: "source_error"}
}

func fail(stderr io.Writer, err error) int {
	var ce *cliError
	if !errors.As(err, &ce) {
		ce = &cliError{code: exitSource, reason: "source_error"}
	}
	body := map[string]string{"error": ce.reason}
	if ce.detail != "" {
		body["kei_reason"] = ce.detail
	}
	if ce.google != "" {
		body["google_reason"] = ce.google
	}
	b, _ := json.Marshal(body)
	stderr.Write(append(b, '\n'))
	return ce.code
}

func newFlagSet(name string) *flag.FlagSet {
	fs := flag.NewFlagSet(name, flag.ContinueOnError)
	fs.SetOutput(io.Discard)
	return fs
}

func validQuery(q string) bool {
	if len([]rune(q)) > 200 {
		return false
	}
	for _, r := range q {
		if !unicode.IsPrint(r) {
			return false
		}
	}
	return true
}

// run is the whole CLI: an allowlist of subcommands and flags. Anything else
// is a usage error (exit 2). Output is JSON on stdout; errors are JSON on stderr.
func run(args []string, stdout, stderr io.Writer, lookup func(string) (string, bool)) int {
	out, err := dispatch(args, lookup)
	if err != nil {
		return fail(stderr, err)
	}
	b, _ := json.Marshal(out)
	stdout.Write(append(b, '\n'))
	return exitOK
}

func dispatch(args []string, lookup func(string) (string, bool)) (any, error) {
	g := newFlagSet("inbox")
	source := g.String("source", "fixture", "")
	fixture := g.String("fixture", defaultFixture, "")
	if err := g.Parse(args); err != nil {
		return nil, usageErr("invalid_flag")
	}
	if *source != "fixture" && *source != "gmail" {
		return nil, usageErr("invalid_source")
	}
	rest := g.Args()
	if len(rest) == 0 {
		return nil, usageErr("usage")
	}
	switch rest[0] {
	case "search":
		return doSearch(rest[1:], *source, *fixture, lookup)
	case "get":
		return doGet(rest[1:], *source, *fixture, lookup)
	}
	return nil, usageErr("unknown_subcommand")
}

// doSearch finds messages with the words of --query, or without one lists the
// newest of the inbox. "more" says that the limit left messages out.
func doSearch(args []string, source, fixture string, lookup func(string) (string, bool)) (any, error) {
	fs := newFlagSet("search")
	query := fs.String("query", "", "")
	limit := fs.Int("limit", 10, "")
	since := fs.Int("since-days", defaultSinceDays, "")
	if err := fs.Parse(args); err != nil {
		return nil, usageErr("invalid_flag")
	}
	if fs.NArg() > 0 {
		return nil, usageErr("usage")
	}
	if !validQuery(*query) {
		return nil, usageErr("invalid_query")
	}
	if *limit < 1 || *limit > 50 {
		return nil, usageErr("invalid_limit")
	}
	if *since < 1 || *since > 30 {
		return nil, usageErr("invalid_since_days")
	}
	words := strings.TrimSpace(*query)
	var items []message
	var more bool
	var err error
	if source == "gmail" {
		c, cerr := newGmailClient(lookup)
		if cerr != nil {
			return nil, sourceErr(cerr)
		}
		items, more, err = c.search(words, *limit, *since)
	} else {
		items, more, err = fixtureSearch(fixture, words, *limit, *since)
	}
	if err != nil {
		return nil, sourceErr(err)
	}
	return map[string]any{"items": items, "more": more}, nil
}

func doGet(args []string, source, fixture string, lookup func(string) (string, bool)) (any, error) {
	fs := newFlagSet("get")
	id := fs.String("id", "", "")
	if err := fs.Parse(args); err != nil {
		return nil, usageErr("invalid_flag")
	}
	if fs.NArg() > 0 {
		return nil, usageErr("usage")
	}
	if !idPattern.MatchString(*id) {
		return nil, usageErr("invalid_id")
	}
	var m message
	var err error
	if source == "gmail" {
		c, cerr := newGmailClient(lookup)
		if cerr != nil {
			return nil, sourceErr(cerr)
		}
		m, err = c.fetch(*id, true)
	} else {
		m, err = fixtureGet(fixture, *id)
	}
	if err != nil {
		return nil, sourceErr(err)
	}
	return map[string]any{"item": m}, nil
}
