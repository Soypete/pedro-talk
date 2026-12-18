#!/usr/bin/env bash
# The small make targets.
#   run.sh config          ask for this Mac's names and addresses and write Pedro's config files
#   run.sh pi-model        MODEL=glm or qwen: which model Pi uses, set in Kei
#   run.sh key-test        does macOS let this terminal see the talk key. Nothing is saved
#   run.sh mic-test        does Pedro hear you. Nothing is saved
#   run.sh audio           choose the microphone and the speaker, and test for echo
#   run.sh sessions        the newest session folders
. "$(dirname "$0")/lib.sh"
case "${1:-}" in
config)
	sync_python
	settings ask
	"$SOL/setup/certs.sh"
	echo "Next: make pi"
	;;
pi-model)
	case "${MODEL:-}" in glm | qwen) ;; *) die "use: make pi-model MODEL=glm   or   make pi-model MODEL=qwen" ;; esac
	has kei || die "kei is missing (docs/setup.md, Programs)"
	sync_python
	settings pi-model "$MODEL"
	;;
key-test)
	sync_python
	exec "$PY" "$SOL/setup/pedro_checks.py" key
	;;
mic-test)
	[ -f "$DEMO/voice.json" ] || die "Run make config first."
	sync_python
	exec "$PY" "$SOL/setup/pedro_checks.py" mic "$DEMO/voice.json"
	;;
audio)
	! pgrep -f 'bin/pedro-(worker|voice|bridge)( |$)' >/dev/null || die "stop Pedro first (Ctrl-C in its window)"
	sync_python
	settings audio
	;;
sessions)
	[ -d "$PEDRO_HOME/sessions" ] || die "there are no sessions yet"
	echo "in $PEDRO_HOME/sessions, newest first. Those made with DEBUG=1 have a summary.md and are private: they can hold email."
	ls -1t "$PEDRO_HOME/sessions" | sed -n 1,10p
	;;
*) die "usage: run.sh config|pi-model|key-test|mic-test|audio|sessions" ;;
esac
