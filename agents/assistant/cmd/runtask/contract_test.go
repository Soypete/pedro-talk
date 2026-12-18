package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json/v2"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const fixtureDir = "testdata/assistant"

// TestFixturesMatchSource fails when a fixture changed here instead of in the
// source repository (testdata/assistant/SOURCE records the copy).
func TestFixturesMatchSource(t *testing.T) {
	src, err := os.ReadFile(filepath.Join(fixtureDir, "SOURCE"))
	if err != nil {
		t.Fatal(err)
	}
	seen := 0
	for line := range strings.SplitSeq(string(src), "\n") {
		sum, name, ok := strings.Cut(line, "  ")
		if !ok || len(sum) != 64 {
			continue
		}
		b, err := os.ReadFile(filepath.Join(fixtureDir, name))
		if err != nil {
			t.Fatal(err)
		}
		got := sha256.Sum256(b)
		if hex.EncodeToString(got[:]) != sum {
			t.Errorf("%s differs from the recorded source copy", name)
		}
		seen++
	}
	if seen != 5 {
		t.Fatalf("SOURCE lists %d files, want 5", seen)
	}
}

func fixtureLines(t *testing.T, name string) [][]byte {
	t.Helper()
	f, err := os.Open(filepath.Join(fixtureDir, name))
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	var lines [][]byte
	r := bufio.NewReader(f)
	for {
		line, err := r.ReadBytes('\n')
		if len(line) > 0 {
			lines = append(lines, line)
		}
		if err != nil {
			break
		}
	}
	if len(lines) == 0 {
		t.Fatalf("%s is empty", name)
	}
	return lines
}

type badCase struct {
	Name  string `json:"name"`
	Error string `json:"error"`
	Line  string `json:"line"`
}

func badCases(t *testing.T, name string) []badCase {
	t.Helper()
	var out []badCase
	for _, l := range fixtureLines(t, name) {
		var c badCase
		if err := json.Unmarshal(bytes.TrimSuffix(l, []byte("\n")), &c, json.RejectUnknownMembers(true)); err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		out = append(out, c)
	}
	return out
}

func codeOf(err error) string {
	var ce *ContractError
	if errors.As(err, &ce) {
		return ce.Code
	}
	if err == nil {
		return ""
	}
	return "not a ContractError: " + err.Error()
}

func TestRequestFixtures(t *testing.T) {
	for i, line := range fixtureLines(t, "request.good.jsonl") {
		req, err := DecodeRequest(line)
		if err != nil {
			t.Errorf("good request %d refused: %s", i+1, codeOf(err))
			continue
		}
		if !correlationRe.MatchString(req.CorrelationID) || req.Task == "" {
			t.Errorf("good request %d decoded badly: %+v", i+1, req)
		}
	}
	for _, c := range badCases(t, "request.bad.jsonl") {
		_, err := DecodeRequest([]byte(c.Line + "\n"))
		if got := codeOf(err); got != c.Error {
			t.Errorf("bad request %s: got %q, want %q", c.Name, got, c.Error)
		}
	}
}

func TestResultFixtures(t *testing.T) {
	for i, line := range fixtureLines(t, "result.good.jsonl") {
		var head struct {
			CorrelationID string `json:"correlation_id"`
		}
		if err := json.Unmarshal(bytes.TrimSuffix(line, []byte("\n")), &head); err != nil {
			t.Fatal(err)
		}
		res, err := DecodeResult(line, head.CorrelationID)
		if err != nil {
			t.Errorf("good result %d refused: %s", i+1, codeOf(err))
			continue
		}
		// What run-task writes must decode to the same result.
		again, err := EncodeResult(res)
		if err != nil {
			t.Errorf("good result %d: encode: %s", i+1, codeOf(err))
			continue
		}
		res2, err := DecodeResult(again, head.CorrelationID)
		if err != nil {
			t.Errorf("good result %d: re-decode: %s\n%s", i+1, codeOf(err), again)
			continue
		}
		if !equalResult(res, res2) {
			t.Errorf("good result %d: round trip changed it\n%+v\n%+v", i+1, res, res2)
		}
		if _, err := DecodeResult(line, "someone-else"); codeOf(err) != "wrong_correlation_id" {
			t.Errorf("good result %d for another request: %s", i+1, codeOf(err))
		}
	}
	for _, c := range badCases(t, "result.bad.jsonl") {
		_, err := DecodeResult([]byte(c.Line+"\n"), "0123456789abcdef")
		if got := codeOf(err); got != c.Error {
			t.Errorf("bad result %s: got %q, want %q", c.Name, got, c.Error)
		}
	}
}

func equalResult(a, b Result) bool {
	ja, _ := json.Marshal(a)
	jb, _ := json.Marshal(b)
	return bytes.Equal(ja, jb)
}

// Cases the shared fixtures do not hold.
func TestContractEdges(t *testing.T) {
	good := fixtureLines(t, "request.good.jsonl")[0]
	long := append(bytes.Repeat([]byte(" "), maxLineBytes-len(good)+1), good...)
	if _, err := DecodeRequest(long); codeOf(err) != "line_too_long" {
		t.Errorf("65537 bytes: %s", codeOf(err))
	}
	exact := append(bytes.Repeat([]byte(" "), maxLineBytes-len(good)), good...)
	if _, err := DecodeRequest(exact); err != nil {
		t.Errorf("65536 bytes with newline: %s", codeOf(err))
	}
	if _, err := DecodeRequest(bytes.TrimSuffix(good, []byte("\n"))); err != nil {
		t.Errorf("no trailing newline: %s", codeOf(err))
	}
	for name, line := range map[string]string{
		"crlf":        strings.TrimSuffix(string(good), "\n") + "\r\n",
		"two_newline": string(good) + "\n",
		"bad_utf8":    strings.Replace(string(good), "today", "\xff", 1),
		"nan":         `{"schema":"pedro.assistant-request/v1","correlation_id":NaN}`,
	} {
		if _, err := DecodeRequest([]byte(line)); codeOf(err) != "not_json" {
			t.Errorf("%s: %s", name, codeOf(err))
		}
	}
	cid := `"correlation_id":"0123456789abcdef"`
	ctx := `"context":{"now":"2026-02-30T15:00:00-07:00","time_zone":"America/Denver","history":[],"active":[]}`
	if _, err := DecodeRequest([]byte(`{"schema":"pedro.assistant-request/v1",` + cid + `,"task":"x",` + ctx + `}`)); codeOf(err) != "bad_value" {
		t.Errorf("February 30: %s", codeOf(err))
	}
	// A key error anywhere wins over a value error elsewhere.
	if _, err := DecodeRequest([]byte(`{"schema":"pedro.assistant-request/v1",` + cid + `,"task":"",` + `"context":{"now":"x","time_zone":"UTC","history":[],"active":[],"extra":1}}`)); codeOf(err) != "wrong_keys" {
		t.Errorf("key and value errors: %s", codeOf(err))
	}
	res := func(body string) error {
		_, err := DecodeResult([]byte(`{"schema":"pedro.assistant-result/v1",`+cid+`,`+body+`}`), "0123456789abcdef")
		return err
	}
	// A combination error inside a field that is otherwise fine, next to a
	// value error: bad_value.
	if err := res(`"status":"ok","say":"","reason":null,"proposal":{"operation":"set_reminder","arguments":{"text":"x"}},"draft":null`); codeOf(err) != "bad_value" {
		t.Errorf("combination plus value: %s", codeOf(err))
	}
	if err := res(`"status":"ok","say":"Fine.","reason":null,"proposal":{"operation":"set_reminder","arguments":{"in_minutes":5,"at":null,"text":"x"}},"draft":null`); err != nil {
		t.Errorf("null trigger is absent: %s", codeOf(err))
	}
	if err := res(`"status":"ok","say":"Fine.","reason":null,"proposal":{"operation":"set_reminder","arguments":{"in_minutes":2e1,"text":"x"}},"draft":null`); codeOf(err) != "bad_value" {
		t.Errorf("exponent: %s", codeOf(err))
	}
	if err := res(`"status":"ok","say":"Fine.","reason":null,"proposal":null,"draft":{"platform":"bluesky","text":"line one\nline two 👩‍💻"}`); err != nil {
		t.Errorf("draft newline and ZWJ: %s", codeOf(err))
	}
}

func TestEncodeResultRefusesInvalid(t *testing.T) {
	reason := "Not A Code"
	if _, err := EncodeResult(Result{CorrelationID: "abc", Status: "refused", Say: "No.", Reason: &reason}); codeOf(err) != "bad_value" {
		t.Fatalf("got %s", codeOf(err))
	}
	if _, err := EncodeResult(Result{CorrelationID: "abc", Status: "error", Say: "No."}); codeOf(err) != "bad_combination" {
		t.Fatalf("error without reason: %s", codeOf(err))
	}
}
