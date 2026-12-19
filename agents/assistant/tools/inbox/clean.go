package main

import "github.com/HaikeiLabs/pi-agent-template/internal/cleantext"

// The inbox's names for the cleaning it shares with the other tools.
var (
	cleanText  = cleantext.Text
	plain      = cleantext.Plain
	snippetOf  = cleantext.Snippet
	headerText = cleantext.Header
)
