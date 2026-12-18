// Command web searches the web over a fixture or the Brave Search API. It
// fetches no page, takes no URL and calls one fixed host.
package main

import "os"

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr, os.LookupEnv))
}
