#!/usr/bin/env bash
# LFM3, Pedro's ears and voice, on this Mac:
#   lfm.sh install   llama.cpp and the model files, then one real test
#   lfm.sh start   the listening server on 127.0.0.1:9931. It keeps running
#   lfm.sh stop    stops the server that "start" started, and no other
. "$(dirname "$0")/lib.sh"

# Speaking uses the Q8_0 mmproj. Listening uses the Q4_0 one, because that is what
# "llama serve -hf LiquidAI/LFM3-Audio-2B-GGUF:Q4_K_M" took in all our tests.
MODEL=LFM3-Audio-2B-Q4_K_M.gguf LISTEN=mmproj-LFM3-Audio-2B-Q4_0.gguf
PID_FILE=$PEDRO_HOME/run/lfm-$LFM_PORT.pid

REPO=${LFM_URL:-https://huggingface.co/LiquidAI/LFM3-Audio-2B-GGUF/resolve/$LFM_REV}
FILES=${LFM_FILES:-"$MODEL 9a773289bd321ed879cd3a76545f6aca506e403851a45fb315420aee45625be2
mmproj-LFM3-Audio-2B-Q8_0.gguf 2b6648b1fd48af16aa0877b0592b144d15070783673e038a379fdbc51d40e365
$LISTEN 467a1ee5512a3faba79bf04e789a838959cc48c72a802bf6d9cb951a77736cfc"}

llama_cpp() {
	local build=0
	if ! has llama; then
		has brew || die "Homebrew is missing. Install it from https://brew.sh and run make lfm again."
		echo "installing llama.cpp..."
		brew install llama.cpp
	elif build=$(llama_build) && [ "${build:-0}" -lt "$MIN_LLAMA_BUILD" ]; then
		echo "llama.cpp build ${build:-unknown} is too old for LFM3, upgrading..."
		brew upgrade llama.cpp
	fi
	build=$(llama_build)
	[ "${build:-0}" -ge "$MIN_LLAMA_BUILD" ] || die "llama.cpp is still too old (build ${build:-unknown}, need $MIN_LLAMA_BUILD). Is another one first in PATH? $(command -v llama)"
	has llama-tts || die "llama-tts is missing. It comes with brew's llama.cpp."
	if [ "$build" -eq "$MIN_LLAMA_BUILD" ]; then
		echo "llama.cpp build $build: the one Pedro was tested with"
	else
		echo "llama.cpp build $build: newer than the tested $MIN_LLAMA_BUILD. The test below tells if it works."
	fi
}

sum_ok() { [ "$(shasum -a 256 "$1" | cut -d' ' -f1)" = "$2" ]; }
# set_aside FILE: keep a wrong file under another name. Nothing is deleted here.
set_aside() { mv "$1" "$1.wrong-$(date +%s)"; }

models() {
	mkdir -p "$PEDRO_MODELS"
	local name sum file
	while read -r name sum; do
		file=$PEDRO_MODELS/$name
		if [ -f "$file" ]; then
			sum_ok "$file" "$sum" && { echo "$name: here, checksum right"; continue; }
			echo "$name: wrong checksum, downloading it again"
			set_aside "$file"
		fi
		echo "$name: downloading..."
		# -C -: a download that was cut off goes on where it stopped.
		curl -fL --retry 3 --progress-bar -C - -o "$file.part" "$REPO/$name" ||
			die "the download stopped. Run make lfm again: it goes on from there."
		sum_ok "$file.part" "$sum" || { set_aside "$file.part"; die "$name has the wrong checksum, so it is not used. Run make lfm again."; }
		mv "$file.part" "$file"
		echo "$name: checksum right"
	done <<<"$FILES"
}

# serve PORT LOG: starts the server in the background and waits. Its pid is in $SERVER.
serve() {
	[ -f "$PEDRO_MODELS/$MODEL" ] && [ -f "$PEDRO_MODELS/$LISTEN" ] || die "LFM3 is not here yet. Run: make lfm"
	has llama || die "llama.cpp is missing. Run: make lfm"
	nohup llama serve -m "$PEDRO_MODELS/$MODEL" -mm "$PEDRO_MODELS/$LISTEN" --temp 0 -c 8192 \
		--host 127.0.0.1 --port "$1" --alias lfm3-audio-2b </dev/null >"$2" 2>&1 &
	SERVER=$!
	for _ in $(seq 1 120); do
		up "http://127.0.0.1:$1/health" && return 0
		kill -0 "$SERVER" 2>/dev/null || break
		sleep 1
	done
	kill "$SERVER" 2>/dev/null || true
	die "LFM3 did not start; see $2"
}

try() {
	# A server of its own: the one on LFM_PORT may have other files.
	local port=$((LFM_PORT + 10)) log=$PEDRO_HOME/logs/lfm3-test.log
	port_used "$port" && die "port $port is in use, and the test needs it"
	mkdir -p "$PEDRO_HOME/logs"
	sync_python
	echo "testing: LFM3 says a sentence into a file and listens to it..."
	serve "$port" "$log"
	trap 'kill "$SERVER" 2>/dev/null || true' EXIT
	"$PY" "$SOL/setup/pedro_checks.py" lfm "$PEDRO_MODELS" "http://127.0.0.1:$port" ||
		die "LFM3 did not understand itself, so don't use it like this. Tested: build $MIN_LLAMA_BUILD. Here: build $(llama_build). Log: $log"
	echo "LFM3 works."
}

start() {
	if lfm_up; then echo "LFM3 $LFM_PORT: up"; return; fi
	port_used "$LFM_PORT" && die "port $LFM_PORT is in use by another program: lsof -nP -iTCP:$LFM_PORT -sTCP:LISTEN"
	mkdir -p "$PEDRO_HOME/run" "$PEDRO_HOME/logs"
	echo "starting LFM3 on $LFM_PORT..."
	serve "$LFM_PORT" "$PEDRO_HOME/logs/lfm3-$LFM_PORT.log"
	echo "$SERVER" >"$PID_FILE"
	echo "LFM3 $LFM_PORT: up (make lfm-stop stops it)"
}

stop() {
	local pid=""
	[ ! -f "$PID_FILE" ] || pid=$(cat "$PID_FILE")
	# The number may belong to another program by now.
	if [ -n "$pid" ] && ps -o command= -p "$pid" | grep -q -- "--port $LFM_PORT "; then
		kill "$pid"
		for _ in $(seq 1 20); do kill -0 "$pid" 2>/dev/null || break; sleep 0.5; done
		echo "LFM3 $LFM_PORT: stopped"
	elif lfm_up; then
		echo "LFM3 $LFM_PORT is up, but make did not start it, so it stays up."
	else
		echo "LFM3 $LFM_PORT: was not running"
	fi
}

case "${1:-}" in
install) llama_cpp; models; try; echo "Next: make config" ;;
start) start ;;
stop) stop ;;
*) die "usage: lfm.sh install|start|stop" ;;
esac
