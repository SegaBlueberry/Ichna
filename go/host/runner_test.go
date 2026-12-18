package host

import (
	"context"
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func fixture(t *testing.T) (Plugin, []Record, Options) {
	t.Helper()
	plugin, err := Get("age")
	if err != nil {
		t.Fatalf("Get: %v", err)
	}
	raw, err := os.ReadFile("testdata/age-records.json")
	if err != nil {
		t.Fatalf("records: %v", err)
	}
	var records []Record
	if err := json.Unmarshal(raw, &records); err != nil {
		t.Fatalf("records: %v", err)
	}
	days := 180
	return plugin, records, Options{RetentionDays: &days, Now: "2026-06-01T00:00:00.000000Z"}
}

func TestAgeMatchesThePythonReference(t *testing.T) {
	plugin, records, options := fixture(t)
	result, err := plugin.Decide(context.Background(), records, options)
	if err != nil {
		t.Fatalf("Decide: %v", err)
	}
	if result.Error != "" {
		t.Fatalf("unexpected error code %q", result.Error)
	}
	raw, err := os.ReadFile("testdata/age-decisions.json")
	if err != nil {
		t.Fatalf("golden: %v", err)
	}
	var golden Result
	if err := json.Unmarshal(raw, &golden); err != nil {
		t.Fatalf("golden: %v", err)
	}
	if !reflect.DeepEqual(result.Decisions, golden.Decisions) {
		t.Fatalf("Go host decisions differ from the Python reference\n got: %s\nwant: %s",
			mustJSON(t, result.Decisions), mustJSON(t, golden.Decisions))
	}
}

func TestNegativeRetentionIsRejected(t *testing.T) {
	plugin, records, options := fixture(t)
	days := -1
	options.RetentionDays = &days
	if _, err := plugin.Decide(context.Background(), records, options); err == nil {
		t.Fatal("expected negative retention to be rejected")
	}
}

func TestDuplicateAndEmptyIDsAreRejected(t *testing.T) {
	plugin, records, options := fixture(t)
	if _, err := plugin.Decide(context.Background(), []Record{records[0], records[0]}, options); err == nil {
		t.Fatal("expected duplicate ids to be rejected")
	}
	if _, err := plugin.Decide(context.Background(), []Record{{ID: ""}}, options); err == nil {
		t.Fatal("expected an empty id to be rejected")
	}
}

func TestCorruptGuestKeepsEveryRecord(t *testing.T) {
	plugin := Plugin{Manifest: Manifest{ID: "age", Mode: "evaluate"},
		guest: []byte("not a wasm module")}
	result, err := plugin.Decide(context.Background(),
		[]Record{{ID: "one", Time: "2000-01-01T00:00:00Z"}}, Options{})
	if err != nil {
		t.Fatalf("Decide: %v", err)
	}
	if result.Error != "policy-error" {
		t.Fatalf("error code = %q, want policy-error", result.Error)
	}
	if result.Decisions[0].Decision != "keep" {
		t.Fatalf("a broken guest must keep the record")
	}
}

func TestMalformedDecisionsKeep(t *testing.T) {
	records := []Record{{ID: "one"}, {ID: "two"}}
	raw := []Decision{
		{ID: "one", Decision: "delete-everything", Reason: "bad"},
		{ID: "missing", Decision: "drop", Reason: "older-than-retention"},
		{ID: "two", Decision: "drop", Reason: ""},
	}
	result := sanitize(records, raw)
	for _, decision := range result.Decisions {
		if decision.Decision != "keep" {
			t.Fatalf("malformed decisions must keep every record: %+v", result.Decisions)
		}
	}
}

func TestSanitizeKeepsMissingDecision(t *testing.T) {
	records := []Record{{ID: "one"}}
	result := sanitize(records, []Decision{})
	if result.Decisions[0].Decision != "keep" || result.Decisions[0].Reason != "no-decision" {
		t.Fatalf("missing decision must keep: %+v", result.Decisions[0])
	}
}

func mustJSON(t *testing.T, value any) string {
	t.Helper()
	encoded, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return string(encoded)
}
