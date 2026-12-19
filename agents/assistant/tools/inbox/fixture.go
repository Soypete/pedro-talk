package main

import (
	"encoding/json"
	"errors"
	"os"
	"sort"
	"strings"
	"time"
)

type message struct {
	ID      string `json:"id"`
	From    string `json:"from"`
	Subject string `json:"subject"`
	Date    string `json:"date"`
	Snippet string `json:"snippet"`
	Body    string `json:"body,omitempty"`
}

type fixtureMsg struct {
	ID, From, Subject, Date, Body string
}

var errNotFound = errors.New("not_found")

// now is the clock. Tests replace it.
var now = time.Now

// loadFixture reads the made-up mailbox, newest first. Its dates are moved by
// the same amount, so that the newest message arrived in the current hour:
// "today" and --since-days then mean what they mean with Gmail.
func loadFixture(path string) ([]fixtureMsg, error) {
	b, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	var ms []fixtureMsg
	if err := json.Unmarshal(b, &ms); err != nil {
		return nil, err
	}
	at := make([]time.Time, len(ms))
	var newest time.Time
	for i, m := range ms {
		d, err := time.Parse(time.RFC3339, m.Date)
		if err != nil {
			return nil, err
		}
		at[i] = d
		if d.After(newest) {
			newest = d
		}
	}
	move := now().UTC().Truncate(time.Hour).Sub(newest)
	for i := range ms {
		ms[i].Date = at[i].Add(move).UTC().Format(time.RFC3339)
	}
	sort.SliceStable(ms, func(i, j int) bool { return ms[i].Date > ms[j].Date })
	return ms, nil
}

func toMessage(m fixtureMsg, withBody bool) message {
	out := message{ID: m.ID, From: headerText(m.From), Subject: headerText(m.Subject), Date: m.Date, Snippet: snippetOf(m.Body)}
	if withBody {
		out.Body = cleanText(m.Body)
	}
	return out
}

// fixtureSearch matches query case-insensitively against from, subject and
// body; an empty one matches all. more says that limit left matches out.
func fixtureSearch(path, query string, limit, sinceDays int) (items []message, more bool, err error) {
	ms, err := loadFixture(path)
	if err != nil {
		return nil, false, err
	}
	cutoff := now().UTC().AddDate(0, 0, -sinceDays).Format(time.RFC3339)
	q := strings.ToLower(query)
	items = []message{}
	for _, m := range ms {
		hay := strings.ToLower(m.From + " " + m.Subject + " " + plain(m.Body))
		if m.Date < cutoff || !strings.Contains(hay, q) {
			continue
		}
		if len(items) == limit {
			return items, true, nil
		}
		items = append(items, toMessage(m, false))
	}
	return items, false, nil
}

func fixtureGet(path, id string) (message, error) {
	ms, err := loadFixture(path)
	if err != nil {
		return message{}, err
	}
	for _, m := range ms {
		if m.ID == id {
			return toMessage(m, true), nil
		}
	}
	return message{}, errNotFound
}
