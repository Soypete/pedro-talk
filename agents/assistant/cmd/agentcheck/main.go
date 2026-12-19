// Command agentcheck validates a template repo's agent.json.
package main

import (
	"errors"
	"fmt"
	"os"

	"github.com/HaikeiLabs/pi-agent-template/internal/agentdef"
)

func main() {
	os.Exit(run(os.Args[1:]))
}

func run(args []string) int {
	if len(args) > 1 {
		fmt.Fprintln(os.Stderr, "usage: agentcheck [dir]")
		return 2
	}
	dir := "."
	if len(args) == 1 {
		dir = args[0]
	}
	def, err := agentdef.Load(dir)
	if err != nil {
		var ae *agentdef.Error
		if errors.As(err, &ae) {
			fmt.Fprintf(os.Stderr, "invalid: %s\n", ae)
		} else {
			fmt.Fprintf(os.Stderr, "invalid: %v\n", err)
		}
		return 1
	}
	fmt.Printf("ok: %s %s (tools: %v)\n", def.ID, def.Version, def.ToolIDs)
	return 0
}
