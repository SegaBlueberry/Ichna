package host

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"time"

	"github.com/tetratelabs/wazero"
	"github.com/tetratelabs/wazero/imports/wasi_snapshot_preview1"
)

const (
	maxRequestBytes  = 32 << 20
	maxResponseBytes = 32 << 20
	maxRecords       = 100_000
	callTimeout      = 15 * time.Second
)

// Record is the metadata-only view a Cull policy may receive. Text is absent by
// construction, not by convention.
type Record struct {
	ID        string `json:"id"`
	Time      string `json:"time"`
	Source    string `json:"source"`
	Kind      string `json:"kind"`
	Host      string `json:"host"`
	SessionID string `json:"session_id"`
}

// Options are the policy inputs the core supplies.
type Options struct {
	RetentionDays *int   `json:"retention_days,omitempty"`
	Now           string `json:"now,omitempty"`
}

// Decision is one validated keep/drop result.
type Decision struct {
	ID        string  `json:"id"`
	Decision  string  `json:"decision"`
	Reason    string  `json:"reason"`
	ExpiresAt *string `json:"expires_at"`
}

// Result is a complete decision set plus a fixed error code, never an echoed
// guest message.
type Result struct {
	Decisions []Decision `json:"decisions"`
	Error     string     `json:"error,omitempty"`
}

type guestRequest struct {
	Records []Record `json:"records"`
	Options Options  `json:"options"`
}

type guestResponse struct {
	Decisions []Decision `json:"decisions"`
}

// Decide runs the policy guest and validates its output. A missing, malformed,
// unavailable or errored decision keeps the record, because drop is destructive.
func (p Plugin) Decide(ctx context.Context, records []Record, options Options) (Result, error) {
	if p.Manifest.Mode != "evaluate" {
		return Result{}, fmt.Errorf("plugin %s is not a policy", p.Manifest.ID)
	}
	if len(records) > maxRecords {
		return Result{}, fmt.Errorf("record set exceeds the host bound")
	}
	if options.RetentionDays != nil && *options.RetentionDays < 0 {
		return Result{}, fmt.Errorf("retention days must be nonnegative")
	}
	ids := make(map[string]bool, len(records))
	clean := make([]Record, 0, len(records))
	for _, record := range records {
		if record.ID == "" {
			return Result{}, fmt.Errorf("record without an id")
		}
		if ids[record.ID] {
			return Result{}, fmt.Errorf("duplicate record id %s", record.ID)
		}
		ids[record.ID] = true
		clean = append(clean, record)
	}
	request, err := json.Marshal(guestRequest{Records: clean, Options: options})
	if err != nil {
		return Result{}, fmt.Errorf("request encoding failed")
	}
	if len(request) > maxRequestBytes {
		return Result{}, fmt.Errorf("request exceeds the host bound")
	}
	raw, err := p.runGuest(ctx, request)
	if err != nil {
		return keepAll(clean, "policy-error"), nil
	}
	var response guestResponse
	if err := json.Unmarshal(raw, &response); err != nil {
		return keepAll(clean, "invalid-decision"), nil
	}
	if response.Decisions == nil {
		return keepAll(clean, "invalid-decision"), nil
	}
	return sanitize(clean, response.Decisions), nil
}

// runGuest implements ABI ichna-json-v1: alloc, write, run, read, dealloc.
func (p Plugin) runGuest(ctx context.Context, request []byte) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, callTimeout)
	defer cancel()
	runtime := wazero.NewRuntime(ctx)
	defer runtime.Close(ctx)
	if _, err := wasi_snapshot_preview1.Instantiate(ctx, runtime); err != nil {
		return nil, fmt.Errorf("wasi: %w", err)
	}
	compiled, err := runtime.CompileModule(ctx, p.guest)
	if err != nil {
		return nil, fmt.Errorf("compile: %w", err)
	}
	module, err := runtime.InstantiateModule(ctx, compiled, wazero.NewModuleConfig())
	if err != nil {
		return nil, fmt.Errorf("instantiate: %w", err)
	}
	defer module.Close(ctx)
	// Go builds a WASI reactor with -buildmode=c-shared: initialize the runtime
	// before calling any exported function.
	if initialize := module.ExportedFunction("_initialize"); initialize != nil {
		if _, err := initialize.Call(ctx); err != nil {
			return nil, fmt.Errorf("initialize: %w", err)
		}
	}
	alloc := module.ExportedFunction("alloc")
	dealloc := module.ExportedFunction("dealloc")
	run := module.ExportedFunction("run")
	memory := module.Memory()
	if alloc == nil || dealloc == nil || run == nil || memory == nil {
		return nil, fmt.Errorf("guest does not export the ichna-json-v1 ABI")
	}
	results, err := alloc.Call(ctx, uint64(len(request)))
	if err != nil || len(results) != 1 {
		return nil, fmt.Errorf("alloc: %w", err)
	}
	pointer := uint32(results[0])
	if pointer == 0 || !memory.Write(pointer, request) {
		return nil, fmt.Errorf("guest memory rejected the request")
	}
	results, err = run.Call(ctx, uint64(pointer), uint64(len(request)))
	if err != nil || len(results) != 1 {
		return nil, fmt.Errorf("run: %w", err)
	}
	packed := results[0]
	outPointer := uint32(packed >> 32)
	outLength := uint32(packed)
	if outLength > maxResponseBytes {
		return nil, fmt.Errorf("response exceeds the host bound")
	}
	output, ok := memory.Read(outPointer, outLength)
	if !ok {
		return nil, fmt.Errorf("guest returned an unreadable response")
	}
	copied := bytes.Clone(output)
	_, _ = dealloc.Call(ctx, uint64(outPointer), uint64(outLength))
	_, _ = dealloc.Call(ctx, uint64(pointer), uint64(len(request)))
	return copied, nil
}

func keepAll(records []Record, reason string) Result {
	decisions := make([]Decision, 0, len(records))
	for _, record := range records {
		decisions = append(decisions, Decision{
			ID: record.ID, Decision: "keep", Reason: reason, ExpiresAt: nil,
		})
	}
	return Result{Decisions: decisions, Error: reason}
}

func sanitize(records []Record, raw []Decision) Result {
	allowed := make(map[string]bool, len(records))
	for _, record := range records {
		allowed[record.ID] = true
	}
	byID := make(map[string]Decision, len(raw))
	for _, item := range raw {
		if !allowed[item.ID] {
			continue
		}
		if item.Decision != "keep" && item.Decision != "drop" {
			continue
		}
		if item.Reason == "" || len(item.Reason) > 200 {
			continue
		}
		byID[item.ID] = item
	}
	decisions := make([]Decision, 0, len(records))
	for _, record := range records {
		if item, ok := byID[record.ID]; ok {
			decisions = append(decisions, item)
		} else {
			decisions = append(decisions, Decision{
				ID: record.ID, Decision: "keep", Reason: "no-decision", ExpiresAt: nil,
			})
		}
	}
	return Result{Decisions: decisions}
}
