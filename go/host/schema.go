package host

import (
	"bytes"
	"fmt"

	"github.com/santhosh-tekuri/jsonschema/v6"
)

var schemaURLs = map[string]string{
	"cull": "urn:ichna:cull-plugin:1",
}

// validateSchema checks a manifest against the published contract. The schema
// is the same file the Python host loads; the embedded copy is kept equal by a
// test so the two runners cannot drift.
func validateSchema(hostName string, raw []byte) error {
	want, ok := contracts[hostName]
	if !ok {
		return fmt.Errorf("unknown host %q", hostName)
	}
	schemaRaw, err := content.ReadFile(want.schema)
	if err != nil {
		return fmt.Errorf("schema unreadable")
	}
	document, err := jsonschema.UnmarshalJSON(bytes.NewReader(schemaRaw))
	if err != nil {
		return fmt.Errorf("schema invalid: %w", err)
	}
	compiler := jsonschema.NewCompiler()
	url := schemaURLs[hostName]
	if err := compiler.AddResource(url, document); err != nil {
		return fmt.Errorf("schema resource: %w", err)
	}
	schema, err := compiler.Compile(url)
	if err != nil {
		return fmt.Errorf("schema compile: %w", err)
	}
	instance, err := jsonschema.UnmarshalJSON(bytes.NewReader(raw))
	if err != nil {
		return fmt.Errorf("manifest invalid: %w", err)
	}
	if err := schema.Validate(instance); err != nil {
		return fmt.Errorf("manifest does not satisfy %s: %w", url, err)
	}
	return nil
}

// SchemaBytes returns an embedded schema for tests and for operators who want to
// inspect the exact contract a runner enforces.
func SchemaBytes(hostName string) ([]byte, error) {
	want, ok := contracts[hostName]
	if !ok {
		return nil, fmt.Errorf("unknown host %q", hostName)
	}
	return content.ReadFile(want.schema)
}
