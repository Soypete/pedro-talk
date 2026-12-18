# Pedro on this Mac. The scripts are in setup/.
# REBUILD=1         make pi builds the image again
# NAME=...          is added to the session folder of make demo
# TALK_KEY=alt_r    another talk key than in the settings, for this run
# DEBUG=1           make demo writes the conversation down. Without it, nothing you say is saved
export NAME TALK_KEY MODEL DEBUG REBUILD
.DEFAULT_GOAL := help
.PHONY: help check lfm config pi key-test mic-test audio demo demo-gmail demo-moshi pi-model lfm-start lfm-stop sessions test

help: ## this list
	@sed -nE 's/^([a-z-]+):.*## (.*)/  make \1|\2/p' $(MAKEFILE_LIST) | column -t -s '|'
check: ## what is missing on this Mac (changes nothing)
	@setup/check.sh
lfm: ## install LFM3, Pedro's ears and voice, and test it
	@setup/lfm.sh install
config: ## this Mac's microphone, speaker and addresses
	@setup/run.sh config
pi: ## Pi's image and its two sandboxes
	@setup/pi.sh
key-test: ## does Pedro see the space bar
	@setup/run.sh key-test
mic-test: ## does Pedro hear you
	@setup/run.sh mic-test
audio: ## choose another microphone or speaker, and test for echo
	@setup/run.sh audio
demo: ## talk with Pedro: made-up mailbox, real web search. Ctrl-C stops it
	@setup/demo.sh
demo-gmail: ## the same with your real Gmail, read only; asks first
	@setup/demo.sh --real-gmail
demo-moshi: ## the same as make demo, with Moshi for small talk
	@setup/demo.sh --with-moshi
pi-model: ## MODEL=glm or MODEL=qwen: which model Pi uses
	@setup/run.sh pi-model
lfm-start: ## start LFM3, Pedro's ears (make demo does it too)
	@setup/lfm.sh start
lfm-stop: ## stop LFM3
	@setup/lfm.sh stop
sessions: ## the newest session folders
	@setup/run.sh sessions
test: ## the tests; no model, microphone or account
	uv run --frozen --extra live --extra openshell pytest -q
