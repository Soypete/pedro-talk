package main

// The assistant contract, v1: one request line in on stdin, one result line
// out on stdout. The rules and the shared fixtures are in
// testdata/assistant/README.md, copied from the Python side
// (pedro_agents/contract.py). Every line is checked the same way on both
// sides and refused with the same code, the first that applies:
// line_too_long, not_json, bad_schema, wrong_keys, bad_value,
// bad_combination, wrong_correlation_id.
//
// Parsing uses encoding/json/jsontext from encoding/json/v2, which refuses
// repeated keys (at any depth), invalid UTF-8 and lone surrogates. Values
// are then checked by hand, member by member, so a key match is exact,
// including case, and integers keep their written form.

import (
	"bytes"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	requestSchema = "pedro.assistant-request/v1"
	resultSchema  = "pedro.assistant-result/v1"

	maxLineBytes     = 64 << 10 // newline included
	maxTaskChars     = 2000
	maxSayChars      = 500
	maxSayBytes      = 512
	maxReminderChars = 120
	maxDraftChars    = 4000
	maxHistory       = 3
	maxActive        = 20
	maxTimeZoneChars = 64
)

// ContractError is a refused line. It carries a fixed code, never content.
type ContractError struct{ Code string }

func (e *ContractError) Error() string { return e.Code }

func contractErr(code string) error { return &ContractError{code} }

// Request is a decoded assistant request.
type Request struct {
	CorrelationID string         `json:"correlation_id"`
	Task          string         `json:"task"`
	Context       RequestContext `json:"context"`
}

type RequestContext struct {
	Now      string       `json:"now"`
	TimeZone string       `json:"time_zone"`
	History  []Exchange   `json:"history"`
	Active   []ActiveItem `json:"active"`
}

type Exchange struct {
	Owner string `json:"owner"`
	Pedro string `json:"pedro"`
}

// ActiveItem is a reminder (fires_at, text) or a workflow (operation,
// daily_at).
type ActiveItem struct {
	ID        string `json:"id"`
	Kind      string `json:"kind"`
	FiresAt   string `json:"fires_at,omitzero"`
	Text      string `json:"text,omitzero"`
	Operation string `json:"operation,omitzero"`
	DailyAt   string `json:"daily_at,omitzero"`
}

// Result is an assistant result. Reason, Proposal and Draft are written as
// null when nil.
type Result struct {
	CorrelationID string    `json:"correlation_id"`
	Status        string    `json:"status"`
	Say           string    `json:"say"`
	Reason        *string   `json:"reason"`
	Proposal      *Proposal `json:"proposal"`
	Draft         *Draft    `json:"draft"`
}

type Proposal struct {
	Operation string    `json:"operation"`
	Arguments Arguments `json:"arguments"`
}

// Arguments holds the fields of one operation: set_reminder (in_minutes or
// at, text), schedule_workflow (operation, daily_at) or cancel_workflow
// (workflow_id).
type Arguments struct {
	InMinutes  *int64  `json:"in_minutes,omitempty"`
	At         *string `json:"at,omitempty"`
	Text       string  `json:"text,omitzero"`
	Operation  string  `json:"operation,omitzero"`
	DailyAt    string  `json:"daily_at,omitzero"`
	WorkflowID string  `json:"workflow_id,omitzero"`
}

type Draft struct {
	Platform string `json:"platform"`
	Text     string `json:"text"`
}

var (
	correlationRe = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,63}$`)
	reasonRe      = regexp.MustCompile(`^[a-z][a-z0-9_]{0,63}$`)
	clockRe       = regexp.MustCompile(`^([01][0-9]|2[0-3]):[0-5][0-9]$`)
	itemIDRe      = regexp.MustCompile(`^wf-[0-9]{1,6}$`)
	timeZoneRe    = regexp.MustCompile(`^[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*$`)
	timestampRe   = regexp.MustCompile(`^20[0-9]{2}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9][+-](0[0-9]|1[0-4]):[0-5][0-9]$`)
	integerRe     = regexp.MustCompile(`^-?(0|[1-9][0-9]*)$`)
)

var readOperations = []string{"read_email_summary", "list_calendar_events"}

// DecodeRequest checks one request line (the trailing newline is optional).
func DecodeRequest(line []byte) (Request, error) {
	o, err := parseLine(line, requestSchema)
	if err != nil {
		return Request{}, err
	}
	var c checker
	c.request(o)
	if err := c.err(); err != nil {
		return Request{}, err
	}
	var r Request
	if err := json.Unmarshal(mustObject(o), &r); err != nil {
		return Request{}, contractErr("bad_value")
	}
	return r, nil
}

// DecodeResult checks run-task's answer to the request with correlationID.
func DecodeResult(line []byte, correlationID string) (Result, error) {
	r, err := decodeResult(line)
	if err != nil {
		return Result{}, err
	}
	if r.CorrelationID != correlationID {
		return Result{}, contractErr("wrong_correlation_id")
	}
	return r, nil
}

func decodeResult(line []byte) (Result, error) {
	o, err := parseLine(line, resultSchema)
	if err != nil {
		return Result{}, err
	}
	var c checker
	c.result(o)
	if err := c.err(); err != nil {
		return Result{}, err
	}
	var r Result
	if err := json.Unmarshal(mustObject(o), &r); err != nil {
		return Result{}, contractErr("bad_value")
	}
	return r, nil
}

// EncodeResult writes r as one result line, newline included, after
// checking it with the same rules as DecodeResult.
func EncodeResult(r Result) ([]byte, error) {
	body, err := json.Marshal(r)
	if err != nil {
		return nil, contractErr("bad_value")
	}
	line := make([]byte, 0, len(body)+40)
	line = append(line, `{"schema":"`+resultSchema+`",`...)
	line = append(line, body[1:]...)
	line = append(line, '\n')
	if len(line) > maxLineBytes {
		return nil, contractErr("line_too_long")
	}
	if _, err := decodeResult(line); err != nil {
		return nil, err
	}
	return line, nil
}

// object is one JSON object, its members still raw.
type object map[string]jsontext.Value

func mustObject(o object) []byte {
	b, _ := json.Marshal(o, jsontext.AllowDuplicateNames(false))
	return b
}

// parseLine applies the line rules and the schema check, and returns the
// object without "schema".
func parseLine(line []byte, schema string) (object, error) {
	if len(line) > maxLineBytes {
		return nil, contractErr("line_too_long")
	}
	body := bytes.TrimSuffix(line, []byte("\n"))
	if bytes.ContainsAny(body, "\n\r") {
		return nil, contractErr("not_json")
	}
	v := jsontext.Value(body)
	// IsValid refuses repeated keys, invalid UTF-8, lone surrogates, NaN
	// and anything after the value.
	if !v.IsValid() || v.Kind() != '{' {
		return nil, contractErr("not_json")
	}
	var o object
	if err := json.Unmarshal(body, &o); err != nil {
		return nil, contractErr("not_json")
	}
	s, ok := o["schema"]
	delete(o, "schema")
	if got, isStr := str(s); !ok || !isStr || got != schema {
		return nil, contractErr("bad_schema")
	}
	return o, nil
}

// checker collects what is wrong in a line, as kinds of fault, and gives the
// one code for the whole line: wrong_keys if any key is missing or unknown,
// else bad_combination if every fault is a combination, else bad_value.
// A model's combination rules run only when nothing inside it is wrong.
type checker struct{ keys, values, combos int }

func (c *checker) faults() int { return c.keys + c.values + c.combos }

func (c *checker) err() error {
	switch {
	case c.faults() == 0:
		return nil
	case c.keys > 0:
		return contractErr("wrong_keys")
	case c.values == 0:
		return contractErr("bad_combination")
	default:
		return contractErr("bad_value")
	}
}

// members checks o's keys: every required key present, nothing outside
// required and optional. It returns whether o is a JSON object.
func (c *checker) members(v jsontext.Value, required []string, optional ...string) (object, bool) {
	o, ok := obj(v)
	if !ok {
		c.values++
		return nil, false
	}
	c.keysOf(o, required, optional...)
	return o, true
}

// keysOf counts each missing required key and each key outside required and
// optional.
func (c *checker) keysOf(o object, required []string, optional ...string) {
	for _, k := range required {
		if _, ok := o[k]; !ok {
			c.keys++
		}
	}
	for k := range o {
		if !contains(required, k) && !contains(optional, k) {
			c.keys++
		}
	}
}

// field runs check on o[k] when it is present (a missing key is already a
// key fault).
func (c *checker) field(o object, k string, check func(jsontext.Value) bool) {
	if v, ok := o[k]; ok && !check(v) {
		c.values++
	}
}

func (c *checker) request(o object) {
	c.keysOf(o, []string{"correlation_id", "task", "context"})
	c.field(o, "correlation_id", matches(correlationRe))
	c.field(o, "task", task)
	if v, ok := o["context"]; ok {
		c.context(v)
	}
}

func (c *checker) context(v jsontext.Value) {
	o, ok := c.members(v, []string{"now", "time_zone", "history", "active"})
	if !ok {
		return
	}
	c.field(o, "now", timestamp)
	c.field(o, "time_zone", func(v jsontext.Value) bool {
		s, ok := str(v)
		return ok && utf8.RuneCountInString(s) <= maxTimeZoneChars && timeZoneRe.MatchString(s)
	})
	if v, ok := o["history"]; ok {
		c.list(v, maxHistory, func(item jsontext.Value) {
			e, ok := c.members(item, []string{"owner", "pedro"})
			if ok {
				c.field(e, "owner", task)
				c.field(e, "pedro", say)
			}
		})
	}
	if v, ok := o["active"]; ok {
		c.list(v, maxActive, c.activeItem)
	}
}

// list checks an array of at most max items. Too many items is one value
// fault and the items are not checked.
func (c *checker) list(v jsontext.Value, max int, item func(jsontext.Value)) {
	var items []jsontext.Value
	if v.Kind() != '[' || json.Unmarshal(v, &items) != nil || len(items) > max {
		c.values++
		return
	}
	for _, it := range items {
		item(it)
	}
}

// tagged reads the discriminator k of a tagged union: a missing tag is a key
// fault, an unknown one a value fault. It returns the object and the tag
// when the tag is one of tags.
func (c *checker) tagged(v jsontext.Value, k string, tags ...string) (object, string, bool) {
	o, ok := obj(v)
	if !ok {
		c.values++
		return nil, "", false
	}
	t, present := o[k]
	if !present {
		c.keys++
		return nil, "", false
	}
	s, ok := str(t)
	if !ok || !contains(tags, s) {
		c.values++
		return nil, "", false
	}
	return o, s, true
}

func (c *checker) activeItem(v jsontext.Value) {
	_, kind, ok := c.tagged(v, "kind", "reminder", "workflow")
	if !ok {
		return
	}
	if kind == "reminder" {
		o, _ := c.members(v, []string{"id", "kind", "fires_at", "text"})
		c.field(o, "id", matches(itemIDRe))
		c.field(o, "fires_at", timestamp)
		c.field(o, "text", reminderText)
		return
	}
	o, _ := c.members(v, []string{"id", "kind", "operation", "daily_at"})
	c.field(o, "id", matches(itemIDRe))
	c.field(o, "operation", oneOf(readOperations...))
	c.field(o, "daily_at", matches(clockRe))
}

func (c *checker) result(o object) {
	before := c.faults()
	c.keysOf(o, []string{"correlation_id", "status", "say", "reason", "proposal", "draft"})
	c.field(o, "correlation_id", matches(correlationRe))
	c.field(o, "status", oneOf("ok", "refused", "error"))
	c.field(o, "say", say)
	c.field(o, "reason", nullOr(matches(reasonRe)))
	if v, ok := o["proposal"]; ok && v.Kind() != 'n' {
		c.proposal(v)
	}
	if v, ok := o["draft"]; ok && v.Kind() != 'n' {
		d, ok := c.members(v, []string{"platform", "text"})
		if ok {
			c.field(d, "platform", oneOf("linkedin", "bluesky"))
			c.field(d, "text", draftText)
		}
	}
	if c.faults() > before {
		return
	}
	status, _ := str(o["status"])
	hasReason := o["reason"].Kind() != 'n'
	hasProposal := o["proposal"].Kind() != 'n'
	hasDraft := o["draft"].Kind() != 'n'
	if (status == "ok") == hasReason {
		c.combos++
	}
	if hasProposal && hasDraft {
		c.combos++
	}
	if status != "ok" && (hasProposal || hasDraft) {
		c.combos++
	}
}

func (c *checker) proposal(v jsontext.Value) {
	_, op, ok := c.tagged(v, "operation", "set_reminder", "schedule_workflow", "cancel_workflow")
	if !ok {
		return
	}
	o, _ := c.members(v, []string{"operation", "arguments"})
	args, present := o["arguments"]
	if !present {
		return
	}
	switch op {
	case "set_reminder":
		before := c.faults()
		a, ok := c.members(args, []string{"text"}, "in_minutes", "at")
		if !ok {
			return
		}
		c.field(a, "in_minutes", nullOr(intIn(1, 10080)))
		c.field(a, "at", nullOr(matches(clockRe)))
		c.field(a, "text", reminderText)
		if c.faults() > before {
			return
		}
		inMinutes := a["in_minutes"] != nil && a["in_minutes"].Kind() != 'n'
		at := a["at"] != nil && a["at"].Kind() != 'n'
		if inMinutes == at {
			c.combos++
		}
	case "schedule_workflow":
		a, ok := c.members(args, []string{"operation", "daily_at"})
		if ok {
			c.field(a, "operation", oneOf(readOperations...))
			c.field(a, "daily_at", matches(clockRe))
		}
	case "cancel_workflow":
		a, ok := c.members(args, []string{"workflow_id"})
		if ok {
			c.field(a, "workflow_id", matches(itemIDRe))
		}
	}
}

// Value rules.

func obj(v jsontext.Value) (object, bool) {
	if v.Kind() != '{' {
		return nil, false
	}
	var o object
	if json.Unmarshal(v, &o) != nil {
		return nil, false
	}
	return o, true
}

func str(v jsontext.Value) (string, bool) {
	if v.Kind() != '"' {
		return "", false
	}
	var s string
	if json.Unmarshal(v, &s) != nil {
		return "", false
	}
	return s, true
}

func matches(re *regexp.Regexp) func(jsontext.Value) bool {
	return func(v jsontext.Value) bool {
		s, ok := str(v)
		return ok && re.MatchString(s)
	}
}

func oneOf(values ...string) func(jsontext.Value) bool {
	return func(v jsontext.Value) bool {
		s, ok := str(v)
		return ok && contains(values, s)
	}
}

func nullOr(check func(jsontext.Value) bool) func(jsontext.Value) bool {
	return func(v jsontext.Value) bool { return v.Kind() == 'n' || check(v) }
}

// intIn accepts an integer written without a fraction or exponent.
func intIn(lo, hi int64) func(jsontext.Value) bool {
	return func(v jsontext.Value) bool {
		if v.Kind() != '0' || !integerRe.Match(v) || len(v) > 6 {
			return false
		}
		var n int64
		return json.Unmarshal(v, &n) == nil && n >= lo && n <= hi
	}
}

const timestampLayout = "2006-01-02T15:04:05-07:00"

func timestamp(v jsontext.Value) bool {
	s, ok := str(v)
	if !ok || !timestampRe.MatchString(s) {
		return false
	}
	_, err := time.Parse(timestampLayout, s) // refuses February 30
	return err == nil
}

func textRule(maxChars int, noURL bool, allowed string) func(jsontext.Value) bool {
	return func(v jsontext.Value) bool {
		s, ok := str(v)
		return ok && utf8.RuneCountInString(s) <= maxChars && visible(s, allowed) && (!noURL || !strings.Contains(s, "://"))
	}
}

var (
	task         = textRule(maxTaskChars, false, " ")
	reminderText = textRule(maxReminderChars, true, " ")
	draftText    = textRule(maxDraftChars, false, " \n‍") // a zero-width joiner is part of many emoji
	sayText      = textRule(maxSayChars, true, " ")
)

func say(v jsontext.Value) bool {
	s, _ := str(v)
	return sayText(v) && len(s) <= maxSayBytes
}

// hidden: control, format (bidi, zero-width), surrogate, private-use and
// every separator.
var hidden = []*unicode.RangeTable{unicode.Cc, unicode.Cf, unicode.Cs, unicode.Co, unicode.Zl, unicode.Zp, unicode.Zs}

// visible: not blank (only spaces and newlines), and no hidden character or
// U+FFFD outside allowed.
func visible(s, allowed string) bool {
	if strings.Trim(s, " \n") == "" {
		return false
	}
	for _, r := range s {
		if strings.ContainsRune(allowed, r) {
			continue
		}
		if r == utf8.RuneError || unicode.In(r, hidden...) {
			return false
		}
	}
	return true
}

func contains(list []string, s string) bool {
	for _, x := range list {
		if x == s {
			return true
		}
	}
	return false
}
