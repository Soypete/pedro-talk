package main

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

var jsonBlock = regexp.MustCompile("(?s)```json\n(.*?)\n```")

// The template's example skill, and the docs that repeat its result file,
// show only result files that run-task accepts under the assistant contract.
func TestExampleResultFilesPassTheContract(t *testing.T) {
	for _, doc := range []string{"../../skill/SKILL.md", "../../docs/how-it-works.md"} {
		b, err := os.ReadFile(doc)
		if err != nil {
			t.Fatal(err)
		}
		n := 0
		for _, m := range jsonBlock.FindAllStringSubmatch(string(b), -1) {
			if !strings.Contains(m[1], `"run_id"`) {
				continue
			}
			n++
			const rid = "r-0123456789ab"
			wt := t.TempDir()
			if err := os.Mkdir(filepath.Join(wt, "out"), 0o700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(wt, "out", rid+".json"), []byte(m[1]), 0o600); err != nil {
				t.Fatal(err)
			}
			res, err := readResult(wt, rid)
			if err != nil {
				t.Errorf("%s: example result refused (%s):\n%s", doc, err, m[1])
				continue
			}
			if res.Proposal != nil || res.Draft != nil {
				t.Errorf("%s: the example agent neither proposes nor drafts:\n%s", doc, m[1])
			}
		}
		if n == 0 {
			t.Errorf("%s shows no result file", doc)
		}
	}
}
