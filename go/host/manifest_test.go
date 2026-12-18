package host

import (
	"encoding/json"
	"os"
	"reflect"
	"testing"
)

func TestLoadShippedPlugin(t *testing.T) {
	plugins, err := Load()
	if err != nil {
		t.Fatalf("Load: %v", err)
	}
	if len(plugins) != 1 {
		t.Fatalf("got %d plugins, want 1", len(plugins))
	}
	plugin := plugins[0]
	if plugin.Host != "cull" || plugin.Manifest.ID != "age" {
		t.Fatalf("unexpected plugin %s/%s", plugin.Host, plugin.Manifest.ID)
	}
	if plugin.Manifest.Kind != "policy" || plugin.Manifest.Mode != "evaluate" {
		t.Fatalf("unexpected contract: %+v", plugin.Manifest)
	}
	if plugin.Manifest.RedactionProfile != "metadata" {
		t.Fatalf("a policy must see metadata only")
	}
	if len(plugin.Manifest.Capabilities) != 0 {
		t.Fatalf("a policy must declare no capabilities")
	}
}

func TestGetUnknownPlugin(t *testing.T) {
	if _, err := Get("missing"); err == nil {
		t.Fatal("expected an unknown plugin error")
	}
}

func TestEmbeddedSchemasMatchThePublishedContract(t *testing.T) {
	for name, relative := range map[string]string{
		"cull":   "../../schema/cull-plugin-v1.schema.json",
		"stele":  "../../schema/stele-plugin-v1.schema.json",
		"mnemai": "../../schema/mnemai-plugin-v1.schema.json",
	} {
		embedded, err := SchemaBytes(name)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		published, err := os.ReadFile(relative)
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		var left, right any
		if err := json.Unmarshal(embedded, &left); err != nil {
			t.Fatalf("%s embedded: %v", name, err)
		}
		if err := json.Unmarshal(published, &right); err != nil {
			t.Fatalf("%s published: %v", name, err)
		}
		if !reflect.DeepEqual(left, right) {
			t.Fatalf("%s schema copy has drifted from schema/%s", name, relative)
		}
	}
}

func TestSchemaRejectsWrongContract(t *testing.T) {
	raw := []byte(`{"contract":"ichna.stele.plugin","version":1,"id":"age",` +
		`"kind":"policy","mode":"evaluate","redaction_profile":"metadata",` +
		`"description":"bad","capabilities":[]}`)
	if err := validateSchema("cull", raw); err == nil {
		t.Fatal("expected the schema to reject a Stele contract as a Cull plugin")
	}
}

func TestSafeCapability(t *testing.T) {
	cases := map[string]bool{
		"~/":            true,
		"~/.local/x.db": true,
		"~":             true,
		"/etc/passwd":   false,
		"~/../etc":      false,
		"~/.local/../x": false,
		"relative":      false,
	}
	for path, want := range cases {
		if got := safeCapability(Capability{Kind: "sqlite.read", Path: path}); got != want {
			t.Errorf("safeCapability(%q) = %v, want %v", path, got, want)
		}
	}
}
