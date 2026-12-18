// Package cleantext cleans untrusted text (email, web results) before a model
// reads it. It never fetches or follows anything found in the text.
package cleantext

import (
	"html"
	"regexp"
	"strings"
	"unicode"
)

const (
	maxTextRunes    = 2000
	maxSnippetRunes = 200
)

var (
	reBlocks = regexp.MustCompile(`(?is)<(script|style)\b.*?</(script|style)\s*>`)
	reTags   = regexp.MustCompile(`(?s)<[^>]*>`)
	reSpace  = regexp.MustCompile(`\s+`)
)

// Text strips HTML, decodes entities, drops control characters,
// collapses whitespace and caps the result at 2000 characters.
func Text(s string) string {
	return Truncate(Plain(s), maxTextRunes)
}

// Plain is Text without the length limit.
func Plain(s string) string {
	s = reBlocks.ReplaceAllString(s, " ")
	s = reTags.ReplaceAllString(s, " ")
	s = html.UnescapeString(s)
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) && !unicode.IsSpace(r) {
			return -1
		}
		return r
	}, s)
	return strings.TrimSpace(reSpace.ReplaceAllString(s, " "))
}

// Snippet is Text with at most 200 characters.
func Snippet(s string) string { return Truncate(Plain(s), maxSnippetRunes) }

// Truncate cuts s after n characters.
func Truncate(s string, n int) string {
	r := []rune(s)
	if len(r) <= n {
		return s
	}
	return string(r[:n])
}

// Header cleans a header value (From, Subject). It does not strip tags,
// so "Name <addr@example.com>" keeps the sender address; it only decodes
// entities, drops control characters, collapses whitespace and caps length.
func Header(s string) string {
	s = html.UnescapeString(s)
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) && !unicode.IsSpace(r) {
			return -1
		}
		return r
	}, s)
	return Truncate(strings.TrimSpace(reSpace.ReplaceAllString(s, " ")), 200)
}
