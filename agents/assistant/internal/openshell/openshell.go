// Package openshell recognizes OpenShell's credential placeholders.
package openshell

import (
	"regexp"
	"strconv"
	"strings"
)

// revisionRe is the optional part before the variable's name: a revision
// (v<nonzero uint64>_) or a stable handle (s<64 lowercase hex>_).
var revisionRe = regexp.MustCompile(`^(?:v([1-9][0-9]*)_|s[0-9a-f]{64}_)?$`)

// IsPlaceholder reports whether v is a placeholder OpenShell 0.1.11 issues for
// the variable name (crates/openshell-core/src/secrets.rs). The sandbox holds
// only the placeholder; OpenShell's proxy puts the real value in.
func IsPlaceholder(v, name string) bool {
	rest, ok := strings.CutPrefix(v, "openshell:resolve:env:")
	if !ok {
		return false
	}
	rev, ok := strings.CutSuffix(rest, name)
	if !ok {
		return false
	}
	m := revisionRe.FindStringSubmatch(rev)
	if m == nil {
		return false
	}
	if m[1] != "" {
		if _, err := strconv.ParseUint(m[1], 10, 64); err != nil {
			return false
		}
	}
	return true
}
