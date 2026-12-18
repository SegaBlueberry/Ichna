// Command cull-age is the WASM guest for Ichna's Cull age policy.
//
// It implements ABI ichna-json-v1:
//
//	alloc(size) -> pointer
//	dealloc(pointer, size)
//	run(pointer, length) -> (pointer << 32) | length
//
// The host writes a JSON request into guest memory, calls run once, and reads the
// JSON response. The guest is pure logic: it opens no file, reaches no network,
// and receives provenance and timestamps but never record text.
package main

import (
	"encoding/json"
	"time"
	"unsafe"
)

const (
	defaultRetentionDays = 180
	maxRequestBytes      = 32 << 20
)

type request struct {
	Records []record `json:"records"`
	Options options  `json:"options"`
}

type record struct {
	ID   string `json:"id"`
	Time string `json:"time"`
}

type options struct {
	RetentionDays *int   `json:"retention_days"`
	Now           string `json:"now"`
}

type decision struct {
	ID        string  `json:"id"`
	Decision  string  `json:"decision"`
	Reason    string  `json:"reason"`
	ExpiresAt *string `json:"expires_at"`
}

type response struct {
	Decisions []decision `json:"decisions"`
}

// buffers keeps every allocation reachable. Go's collector does not move heap
// objects today, but holding the slice also stops a collection between alloc
// and the host's write into guest memory.
var buffers = make(map[uint32][]byte)

//go:wasmexport alloc
func alloc(size uint32) uint32 {
	if size == 0 {
		size = 1
	}
	buffer := make([]byte, size)
	pointer := uint32(uintptr(unsafe.Pointer(&buffer[0])))
	buffers[pointer] = buffer
	return pointer
}

//go:wasmexport dealloc
func dealloc(pointer uint32, size uint32) {
	delete(buffers, pointer)
}

//go:wasmexport run
func run(pointer uint32, length uint32) uint64 {
	if pointer == 0 || length == 0 || length > maxRequestBytes {
		return emit(response{Decisions: []decision{}})
	}
	raw := unsafe.Slice((*byte)(unsafe.Pointer(uintptr(pointer))), length)
	var input request
	if err := json.Unmarshal(raw, &input); err != nil {
		return emit(response{Decisions: []decision{}})
	}
	return emit(evaluate(input))
}

func emit(value response) uint64 {
	encoded, err := json.Marshal(value)
	if err != nil {
		encoded = []byte(`{"decisions":[]}`)
	}
	pointer := alloc(uint32(len(encoded)))
	copy(buffers[pointer], encoded)
	return uint64(pointer)<<32 | uint64(len(encoded))
}

func evaluate(input request) response {
	retention := defaultRetentionDays
	if input.Options.RetentionDays != nil {
		retention = *input.Options.RetentionDays
	}
	now := time.Now().UTC()
	if parsed, ok := parseTime(input.Options.Now); ok {
		now = parsed
	}
	cutoff := now.AddDate(0, 0, -retention)
	decisions := make([]decision, 0, len(input.Records))
	for _, item := range input.Records {
		state, reason := "keep", "unknown-time"
		if moment, ok := parseTime(item.Time); ok {
			if moment.Before(cutoff) {
				state, reason = "drop", "older-than-retention"
			} else {
				state, reason = "keep", "within-retention"
			}
		}
		decisions = append(decisions, decision{
			ID:        item.ID,
			Decision:  state,
			Reason:    reason,
			ExpiresAt: nil,
		})
	}
	return response{Decisions: decisions}
}

// parseTime accepts the archive's canonical UTC form and the common variants a
// plugin might receive. Anything ambiguous stays unknown, and the host keeps it.
func parseTime(value string) (time.Time, bool) {
	if value == "" {
		return time.Time{}, false
	}
	layouts := []string{
		time.RFC3339Nano,
		"2006-01-02T15:04:05.999999999",
		"2006-01-02 15:04:05.999999999Z07:00",
		"2006-01-02 15:04:05.999999999",
		"2006-01-02",
	}
	for _, layout := range layouts {
		moment, err := time.Parse(layout, value)
		if err == nil {
			return moment.UTC(), true
		}
	}
	return time.Time{}, false
}

func main() {}
