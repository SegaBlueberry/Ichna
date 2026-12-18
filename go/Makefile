GO ?= go
WASM := host/plugins/cull/age.wasm
GUEST := guests/cull-age

.PHONY: all build guest host test clean

all: guest host

# Build the Cull age guest as a WASI reactor. Go's wasm output is large, so only
# the gzip archive is committed; the raw module stays a build artifact.
guest:
	cd $(GUEST) && GOOS=wasip1 GOARCH=wasm $(GO) build -buildmode=c-shared \
		-trimpath -ldflags='-s -w' -o ../../$(WASM) .
	gzip -9 -c $(WASM) > $(WASM).gz
	rm -f $(WASM)

host:
	$(GO) build -trimpath -o bin/ichna-host ./cmd/ichna-host

test:
	$(GO) test ./...

clean:
	rm -rf bin $(WASM)
