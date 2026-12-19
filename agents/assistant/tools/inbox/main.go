// Command inbox is a read-only email search/get CLI over a fixture or Gmail
// (through Kei: internal/keiops).
package main

import "os"

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr, os.LookupEnv))
}
