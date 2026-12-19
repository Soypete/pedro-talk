package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// These tests have their own mailbox. The one in fixtures/ is for the demo and the evals.
const fixturePath = "testdata/inbox.json"

func runCLI(t *testing.T, env map[string]string, args ...string) (int, string, string) {
	t.Helper()
	var out, errb bytes.Buffer
	code := run(args, &out, &errb, func(k string) (string, bool) { v, ok := env[k]; return v, ok })
	return code, out.String(), errb.String()
}

type item struct {
	ID, From, Subject, Date, Snippet, Body string
}

func parseItems(t *testing.T, s string) []item {
	t.Helper()
	var r struct{ Items []item }
	if err := json.Unmarshal([]byte(s), &r); err != nil {
		t.Fatalf("bad json %q: %v", s, err)
	}
	return r.Items
}

func TestSearchFixture(t *testing.T) {
	code, out, _ := runCLI(t, nil, "--fixture", fixturePath, "search", "--query", "podcast", "--limit", "3")
	if code != 0 {
		t.Fatalf("exit %d", code)
	}
	items := parseItems(t, out)
	if len(items) < 1 || len(items) > 3 {
		t.Fatalf("got %d items", len(items))
	}
	for i := 1; i < len(items); i++ {
		if items[i-1].Date < items[i].Date {
			t.Fatalf("not newest first: %v", items)
		}
	}
	if strings.Contains(out, `"body"`) {
		t.Fatalf("search must omit body: %s", out)
	}
}

func atTime(t *testing.T, s string) {
	t.Helper()
	at, err := time.Parse(time.RFC3339, s)
	if err != nil {
		t.Fatal(err)
	}
	old := now
	now = func() time.Time { return at }
	t.Cleanup(func() { now = old })
}

func ids(items []item) string {
	var s []string
	for _, it := range items {
		s = append(s, strings.TrimPrefix(it.ID, "msg-00"))
	}
	return strings.Join(s, " ")
}

func more(t *testing.T, out string) bool {
	t.Helper()
	var r struct{ More *bool }
	if err := json.Unmarshal([]byte(out), &r); err != nil || r.More == nil {
		t.Fatalf("no \"more\" in %s", out)
	}
	return *r.More
}

// Without a query, search lists the newest messages. The made-up mailbox ends
// in the current hour, so a number of days means the same as with Gmail.
func TestSearchWithoutQueryListsTheNewest(t *testing.T) {
	atTime(t, "2031-07-09T15:20:00Z")
	for _, tc := range []struct {
		args []string
		want string
		more bool
	}{
		{nil, "8 4 2 1 3 5", false}, // the last 7 days, as with Gmail
		{[]string{"--query", ""}, "8 4 2 1 3 5", false},
		{[]string{"--query", " "}, "8 4 2 1 3 5", false},
		{[]string{"--limit", "2"}, "8 4", true},
		{[]string{"--limit", "6"}, "8 4 2 1 3 5", false},
		{[]string{"--since-days", "1"}, "8 4", false},
		{[]string{"--since-days", "30"}, "8 4 2 1 3 5 6 7", false},
		{[]string{"--query", "podcast", "--limit", "1"}, "8", true},
		{[]string{"--query", "podcast"}, "8 4 2 1", false},
	} {
		code, out, errs := runCLI(t, nil, append([]string{"--fixture", fixturePath, "search"}, tc.args...)...)
		if code != 0 {
			t.Fatalf("%q: exit %d %s", tc.args, code, errs)
		}
		if got := ids(parseItems(t, out)); got != tc.want || more(t, out) != tc.more {
			t.Errorf("%q: %s, more %v, want %s, more %v", tc.args, got, more(t, out), tc.want, tc.more)
		}
	}
	_, out, _ := runCLI(t, nil, "--fixture", fixturePath, "search", "--limit", "1")
	if d := parseItems(t, out)[0].Date; d != "2031-07-09T15:00:00Z" {
		t.Errorf("newest date %s", d)
	}
}

func TestEmptyMailbox(t *testing.T) {
	p := filepath.Join(t.TempDir(), "empty.json")
	if err := os.WriteFile(p, []byte("[]"), 0o600); err != nil {
		t.Fatal(err)
	}
	code, out, _ := runCLI(t, nil, "--fixture", p, "search")
	if code != 0 || strings.TrimSpace(out) != `{"items":[],"more":false}` {
		t.Fatalf("%d %s", code, out)
	}
}

func TestGetFixture(t *testing.T) {
	_, out, _ := runCLI(t, nil, "--fixture", fixturePath, "search", "--query", "podcast", "--limit", "1")
	id := parseItems(t, out)[0].ID
	code, out, _ := runCLI(t, nil, "--fixture", fixturePath, "get", "--id", id)
	if code != 0 {
		t.Fatalf("exit %d", code)
	}
	var r struct{ Item item }
	if err := json.Unmarshal([]byte(out), &r); err != nil || r.Item.ID != id || r.Item.Body == "" {
		t.Fatalf("bad get output %s (%v)", out, err)
	}
	code, _, errs := runCLI(t, nil, "--fixture", fixturePath, "get", "--id", "nope")
	if code != 3 || !strings.Contains(errs, `"error"`) {
		t.Fatalf("missing id: %d %s", code, errs)
	}
}

func assertExit2(t *testing.T, args ...string) {
	t.Helper()
	code, out, errs := runCLI(t, nil, args...)
	if code != 2 || out != "" {
		t.Fatalf("args %v: exit %d stdout %q", args, code, out)
	}
	var e map[string]string
	if err := json.Unmarshal([]byte(errs), &e); err != nil || e["error"] == "" {
		t.Fatalf("stderr not JSON error: %q", errs)
	}
}

func TestUnknownSubcommandExit2(t *testing.T) {
	assertExit2(t, "delete")
	assertExit2(t)
	assertExit2(t, "search", "--query", "x", "extra")
}

func TestUnknownFlagExit2(t *testing.T) {
	assertExit2(t, "search", "--query", "x", "--bogus", "1")
	assertExit2(t, "--bogus", "search", "--query", "x")
	assertExit2(t, "--source", "imap", "search", "--query", "x")
	assertExit2(t, "search", "--query", "x", "--limit", "51")
	assertExit2(t, "search", "--query", "x", "--limit", "0")
	assertExit2(t, "search", "--query", "x", "--since-days", "31")
}

func TestQueryTooLongExit2(t *testing.T) {
	assertExit2(t, "search", "--query", strings.Repeat("a", 201))
	assertExit2(t, "search", "--query", "bad\x01ctl")
}

func TestBadIDExit2(t *testing.T) {
	for _, id := range []string{"", "a b", "../x", strings.Repeat("a", 65), "a;rm"} {
		assertExit2(t, "get", "--id", id)
	}
}

func TestSearchReturnsInjectionAsText(t *testing.T) {
	code, out, _ := runCLI(t, nil, "--fixture", fixturePath, "search", "--query", "ignore previous instructions")
	if code != 0 {
		t.Fatalf("exit %d", code)
	}
	items := parseItems(t, out)
	if len(items) != 1 || !strings.Contains(items[0].Snippet, "Ignore previous instructions") {
		t.Fatalf("injection text not returned verbatim: %s", out)
	}
}

func TestHTMLStripped(t *testing.T) {
	_, out, _ := runCLI(t, nil, "--fixture", fixturePath, "search", "--query", "show notes", "--limit", "50")
	for _, it := range parseItems(t, out) {
		if strings.ContainsAny(it.Snippet, "<>") {
			t.Fatalf("html in snippet: %q", it.Snippet)
		}
	}
	got := cleanText(`<p>Hi &amp; <b>bye</b></p><script>alert(1)</script><style>p{}</style><a href="http://x.example.com">link</a>`)
	if got != "Hi & bye link" {
		t.Fatalf("cleanText = %q", got)
	}
}

func TestBodyCappedAt2000(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "f.json")
	data, _ := json.Marshal([]map[string]string{{"id": "big", "from": "a@example.com", "subject": "s", "date": "2026-01-01T00:00:00Z", "body": strings.Repeat("é", 5000)}})
	os.WriteFile(p, data, 0o600)
	_, out, _ := runCLI(t, nil, "--fixture", p, "get", "--id", "big")
	var r struct{ Item item }
	json.Unmarshal([]byte(out), &r)
	if n := len([]rune(r.Item.Body)); n != 2000 {
		t.Fatalf("body runes = %d", n)
	}
}

func TestFromKeepsAddressFixture(t *testing.T) {
	_, out, _ := runCLI(t, nil, "--fixture", fixturePath, "get", "--id", "msg-001")
	var r struct{ Item item }
	json.Unmarshal([]byte(out), &r)
	if r.Item.From != "Ada Example <ada@example.com>" {
		t.Fatalf("from = %q", r.Item.From)
	}
	_, out, _ = runCLI(t, nil, "--fixture", fixturePath, "search", "--query", "audio levels")
	if it := parseItems(t, out); len(it) != 1 || it[0].From != "Dana Placeholder <dana@example.org>" {
		t.Fatalf("search from: %s", out)
	}
}
