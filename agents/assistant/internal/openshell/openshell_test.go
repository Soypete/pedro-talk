package openshell

import (
	"strings"
	"testing"
)

func TestIsPlaceholder(t *testing.T) {
	const p = "openshell:resolve:env:"
	for v, want := range map[string]bool{
		p + "A_KEY":    true,
		p + "v7_A_KEY": true,
		p + "s" + strings.Repeat("0a", 32) + "_A_KEY": true,
		"":                                false,
		"real-key-123":                    false,
		p + "B_KEY":                       false,
		p + "v0_A_KEY":                    false,
		p + "v99999999999999999999_A_KEY": false,
		p + "A_KEY\n":                     false,
		" " + p + "A_KEY":                 false,
		p + "AxKEY":                       false,
	} {
		if got := IsPlaceholder(v, "A_KEY"); got != want {
			t.Errorf("IsPlaceholder(%q) = %v, want %v", v, got, want)
		}
	}
}
