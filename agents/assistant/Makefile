.PHONY: build test

build:
	go build -o tools/bin/inbox-real ./tools/inbox
	install -m 755 bin/strip-run.sh tools/bin/inbox-run
	go build -o tools/bin/web-real ./tools/web
	install -m 755 bin/strip-run.sh tools/bin/web-run

test:
	go test ./...
	bash scripts/test/start_test.sh
	bash scripts/test/provider_test.sh
	bash test/shim_test.sh
	cd guard && npm ci --ignore-scripts --no-audit --no-fund && npm run typecheck && npx tsx --test *.test.ts
	cd convlog && npm ci --ignore-scripts --no-audit --no-fund && npm run typecheck && node --test convlog.test.ts
	cd ../.. && uv run --frozen pytest -q agents/evals/assistant
