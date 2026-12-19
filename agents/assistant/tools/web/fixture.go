package main

import (
	"context"
	"encoding/json"
	"os"
	"sort"
	"strings"
	"time"
	"unicode"

	"github.com/HaikeiLabs/pi-agent-template/internal/cleantext"
)

// now is the clock. Tests replace it.
var now = time.Now

// fixtureSearch searches the made-up results in a file. Their dates are moved
// by the same number of days, so that the newest one is from today.
type fixtureSearch struct{ path string }

// search returns the results that have at least half of the query's words,
// those with the most words first.
func (f fixtureSearch) search(_ context.Context, query string, _ int) ([]result, error) {
	b, err := os.ReadFile(f.path)
	if err != nil {
		return nil, sourceErr("search_unavailable")
	}
	var all []result
	if err := json.Unmarshal(b, &all); err != nil {
		return nil, sourceErr("search_unavailable")
	}
	var newest time.Time
	for _, r := range all {
		if d, err := time.Parse(time.DateOnly, r.Date); err == nil && d.After(newest) {
			newest = d
		}
	}
	move := now().UTC().Truncate(24 * time.Hour).Sub(newest)
	want := wordsOf(query)
	hits := map[string]int{}
	var out []result
	for _, r := range all {
		have := map[string]bool{}
		for _, w := range wordsOf(cleantext.Plain(r.Title + " " + r.Snippet)) {
			have[w] = true
		}
		n := 0
		for _, w := range want {
			if have[w] {
				n++
			}
		}
		if n == 0 || 2*n < len(want) {
			continue
		}
		if d, err := time.Parse(time.DateOnly, r.Date); err == nil {
			r.Date = d.Add(move).Format(time.DateOnly)
		}
		hits[r.URL] = n
		out = append(out, r)
	}
	sort.SliceStable(out, func(i, j int) bool { return hits[out[i].URL] > hits[out[j].URL] })
	return out, nil
}

func wordsOf(s string) []string {
	return strings.FieldsFunc(strings.ToLower(s), func(r rune) bool { return !unicode.IsLetter(r) && !unicode.IsDigit(r) })
}
