package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"io"
	"net/url"
	"regexp"
	"strings"
	"time"
	"unicode"

	"github.com/HaikeiLabs/pi-agent-template/internal/cleantext"
	"github.com/HaikeiLabs/pi-agent-template/internal/keiops"
)

const (
	exitOK     = 0
	exitUsage  = 2
	exitSource = 3

	defaultLimit    = 5
	maxLimit        = 5
	maxQueryRunes   = 200
	maxSnippetRunes = 300

	defaultFixture = "tools/web/fixtures/web.json"
)

// result is one search result as a provider gives it: untrusted text.
type result struct {
	Title   string `json:"title"`
	URL     string `json:"url"`
	Date    string `json:"date"` // starts with YYYY-MM-DD, or is ignored
	Snippet string `json:"snippet"`
}

// provider is a search service. It returns results best first; the caller
// cleans them and applies the limit.
type provider interface {
	search(ctx context.Context, query string, limit int) ([]result, error)
}

// item is a cleaned result. It has the site's name but no URL.
type item struct {
	Title   string `json:"title"`
	Site    string `json:"site"`
	Date    string `json:"date"`
	Snippet string `json:"snippet"`
}

// cliError carries an exit code and a fixed reason string.
type cliError struct {
	code   int
	reason string
	detail string // Kei's reason code, a safe snake_case token
}

func (e *cliError) Error() string { return e.reason }

func usageErr(reason string) error  { return &cliError{code: exitUsage, reason: reason} }
func sourceErr(reason string) error { return &cliError{code: exitSource, reason: reason} }

// run is the whole CLI: an allowlist of subcommands and flags. Output is JSON
// on stdout; an error is JSON on stderr with a fixed code, never provider text.
func run(args []string, stdout, stderr io.Writer, lookup func(string) (string, bool)) int {
	out, err := dispatch(args, lookup)
	if err != nil {
		return fail(stderr, err)
	}
	b, _ := json.Marshal(out)
	stdout.Write(append(b, '\n'))
	return exitOK
}

func fail(stderr io.Writer, err error) int {
	var ke *keiops.Error
	var ce *cliError
	switch {
	case errors.As(err, &ke):
		ce = &cliError{code: ke.Exit, reason: ke.Reason, detail: ke.Detail}
	case !errors.As(err, &ce):
		ce = &cliError{code: exitSource, reason: "search_unavailable"}
	}
	body := map[string]string{"error": ce.reason}
	if ce.detail != "" {
		body["kei_reason"] = ce.detail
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

func dispatch(args []string, lookup func(string) (string, bool)) (any, error) {
	g := newFlagSet("web")
	source := g.String("source", "fixture", "")
	fixture := g.String("fixture", defaultFixture, "")
	if err := g.Parse(args); err != nil {
		return nil, usageErr("invalid_flag")
	}
	if *source != "fixture" && *source != "brave" {
		return nil, usageErr("invalid_source")
	}
	rest := g.Args()
	if len(rest) == 0 {
		return nil, usageErr("usage")
	}
	if rest[0] != "search" {
		return nil, usageErr("unknown_subcommand")
	}
	fs := newFlagSet("search")
	query := fs.String("query", "", "")
	limit := fs.Int("limit", defaultLimit, "")
	if err := fs.Parse(rest[1:]); err != nil {
		return nil, usageErr("invalid_flag")
	}
	if fs.NArg() > 0 {
		return nil, usageErr("usage")
	}
	words := strings.TrimSpace(*query)
	if words == "" || len([]rune(words)) > maxQueryRunes || strings.ContainsFunc(*query, func(r rune) bool { return !unicode.IsPrint(r) }) {
		return nil, usageErr("invalid_query")
	}
	if *limit < 1 || *limit > maxLimit {
		return nil, usageErr("invalid_limit")
	}
	var p provider = fixtureSearch{*fixture}
	if *source == "brave" {
		var err error
		if p, err = newBrave(lookup); err != nil {
			return nil, err
		}
	}
	found, err := p.search(context.Background(), words, *limit)
	if err != nil {
		return nil, err
	}
	items := []item{}
	for _, r := range found[:min(len(found), *limit)] {
		items = append(items, clean(r))
	}
	return map[string]any{"items": items}, nil
}

var siteRe = regexp.MustCompile(`^[a-z0-9.-]{1,253}$`)

func clean(r result) item {
	it := item{Title: cleantext.Snippet(r.Title), Snippet: cleantext.Truncate(cleantext.Plain(r.Snippet), maxSnippetRunes)}
	if u, err := url.Parse(r.URL); err == nil && (u.Scheme == "https" || u.Scheme == "http") {
		if h := strings.TrimPrefix(strings.ToLower(u.Hostname()), "www."); siteRe.MatchString(h) {
			it.Site = h
		}
	}
	if len(r.Date) >= len(time.DateOnly) {
		if d, err := time.Parse(time.DateOnly, r.Date[:len(time.DateOnly)]); err == nil {
			it.Date = d.Format(time.DateOnly)
		}
	}
	return it
}
