package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"github.com/HaikeiLabs/pi-agent-template/internal/keiops"
	"github.com/HaikeiLabs/pi-agent-template/internal/openshell"
)

const (
	// searchTool is the tool Kei decides on (policy/kei-tools.json).
	searchTool = "web.search"
	// braveKeyEnv holds OpenShell's placeholder for the key, never the key.
	braveKeyEnv = "BRAVE_SEARCH_API_KEY"
	maxResponse = 256 << 10
)

// Tests replace these.
var (
	braveOrigin    = "https://api.search.brave.com"
	requestTimeout = 5 * time.Second
)

// brave is the Brave Search API: one GET per search, after Kei allowed it.
type brave struct {
	lookup func(string) (string, bool)
	key    string
}

func newBrave(lookup func(string) (string, bool)) (provider, error) {
	key, _ := lookup(braveKeyEnv)
	if key == "" {
		return nil, sourceErr("search_key_missing")
	}
	if !openshell.IsPlaceholder(key, braveKeyEnv) {
		return nil, sourceErr("search_key_forbidden")
	}
	return brave{lookup, key}, nil
}

func (b brave) search(ctx context.Context, query string, limit int) ([]result, error) {
	if err := keiops.AuthorizeTool(ctx, b.lookup, searchTool); err != nil {
		return nil, err
	}
	q := url.Values{
		"q":                {query},
		"count":            {strconv.Itoa(limit)},
		"result_filter":    {"web"},
		"safesearch":       {"strict"}, // answers are read aloud
		"text_decorations": {"false"},
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, braveOrigin+"/res/v1/web/search?"+q.Encode(), nil)
	if err != nil {
		return nil, sourceErr("search_unavailable")
	}
	req.Header.Set("Accept", "application/json")
	req.Header.Set("X-Subscription-Token", b.key)
	client := &http.Client{
		Timeout:       requestTimeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	res, err := client.Do(req)
	if err != nil {
		return nil, sourceErr("search_unavailable")
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return nil, sourceErr(fmt.Sprintf("search_http_%d", res.StatusCode))
	}
	body, err := io.ReadAll(io.LimitReader(res.Body, maxResponse+1))
	if err != nil || len(body) > maxResponse {
		return nil, sourceErr("search_unavailable")
	}
	var answer struct {
		Web struct {
			Results []struct {
				Title       string `json:"title"`
				URL         string `json:"url"`
				Description string `json:"description"`
				PageAge     string `json:"page_age"`
			} `json:"results"`
		} `json:"web"`
	}
	if err := json.Unmarshal(body, &answer); err != nil {
		return nil, sourceErr("search_unavailable")
	}
	var out []result
	for _, r := range answer.Web.Results {
		out = append(out, result{Title: r.Title, URL: r.URL, Date: r.PageAge, Snippet: r.Description})
	}
	return out, nil
}
