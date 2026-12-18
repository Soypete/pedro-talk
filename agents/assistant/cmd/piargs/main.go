// Command piargs prints the Pi CLI flags for a template agent, one per line.
//
//	KEI_LIME_PI=/path/to/kei-lime-pi piargs <dir> [--models <pi-agent-dir>/models.json]
//
// <dir> is the agent's repo or worktree; its guard/guard.ts is loaded as a Pi
// extension ahead of kei-lime-pi so the local allowlist runs first.
// With --models (the file cmd/resolvemodel wrote from the Kei model profile),
// it also prints --provider kei-model-profile --model <id>, so Pi uses the
// profile's model. The file must hold exactly that provider with one model.
// Exit 1 if KEI_LIME_PI is unset or not a directory, <dir>/guard/guard.ts is
// missing, or the models file is missing (model_config_missing) or not in
// that shape (model_config_invalid); 2 on bad usage.
package main

import (
	"fmt"
	"io"
	"os"
	"path/filepath"

	"github.com/HaikeiLabs/pi-agent-template/internal/piflags"
)

func main() {
	os.Exit(run(os.Args[1:], os.Getenv, os.Stdout, os.Stderr))
}

func run(args []string, getenv func(string) string, stdout, stderr io.Writer) int {
	models := ""
	switch {
	case len(args) == 3 && args[1] == "--models" && args[2] != "":
		models = args[2]
	case len(args) != 1:
		fmt.Fprintln(stderr, "usage: piargs <dir> [--models FILE]")
		return 2
	}
	if st, err := os.Stat(args[0]); err != nil || !st.IsDir() {
		fmt.Fprintln(stderr, "piargs: dir_not_found")
		return 1
	}
	guard, err := filepath.Abs(filepath.Join(args[0], "guard", "guard.ts"))
	if err != nil {
		fmt.Fprintln(stderr, "piargs: guard_not_found")
		return 1
	}
	if st, err := os.Stat(guard); err != nil || !st.Mode().IsRegular() {
		fmt.Fprintln(stderr, "piargs: guard_not_found")
		return 1
	}
	lime := getenv("KEI_LIME_PI")
	if lime == "" {
		fmt.Fprintln(stderr, "piargs: KEI_LIME_PI is not set")
		return 1
	}
	if st, err := os.Stat(lime); err != nil || !st.IsDir() {
		fmt.Fprintln(stderr, "piargs: KEI_LIME_PI is not a directory")
		return 1
	}
	model := ""
	if models != "" {
		var reason string
		if model, reason = piflags.ProfileModel(models); reason != "" {
			fmt.Fprintln(stderr, "piargs: "+reason)
			return 1
		}
	}
	flags := piflags.Flags(guard, lime, model)
	for _, f := range flags {
		fmt.Fprintln(stdout, f)
	}
	return 0
}
