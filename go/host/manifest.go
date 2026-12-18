// Package host implements Ichna's Go/Wazero plugin runner.
//
// The runner serves the same JSON manifest contract as the Python reference
// host. Discovery is an explicit reviewed allowlist: a plugin is code the
// operator runs, so the shipped set is embedded rather than scanned from a
// writable directory.
//
// The runner implements the Cull policy class. A policy guest receives metadata-only
// records and returns keep/drop decisions; the host validates every decision and
// treats anything it cannot prove as keep. Ichna core still owns deletion.
package host

import (
	"bytes"
	"compress/gzip"
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"path"
	"sort"
)

//go:embed plugins/cull/age.json plugins/cull/age.wasm.gz schemas/*.json
var content embed.FS

type entry struct {
	host     string
	id       string
	manifest string
	guest    string
}

// Discovery is explicit and ordered. Adding a plugin means adding its manifest,
// its guest and one line here in review.
var shipped = []entry{
	{host: "cull", id: "age", manifest: "plugins/cull/age.json", guest: "plugins/cull/age.wasm.gz"},
}

var contracts = map[string]contract{
	"cull": {
		schema:   "schemas/cull-plugin-v1.schema.json",
		contract: "ichna.cull.plugin",
		kind:     "policy",
		mode:     "evaluate",
		profile:  "metadata",
	},
	"stele": {
		schema:   "schemas/stele-plugin-v1.schema.json",
		contract: "ichna.stele.plugin",
		kind:     "sink",
		mode:     "export",
		profile:  "prose",
	},
	"mnemai": {
		schema:   "schemas/mnemai-plugin-v1.schema.json",
		contract: "ichna.mnemai.plugin",
		kind:     "chat",
		mode:     "ingest",
		profile:  "prose",
	},
}

type contract struct {
	schema   string
	contract string
	kind     string
	mode     string
	profile  string
}

// Capability is one host capability a manifest declares.
type Capability struct {
	Kind string `json:"kind"`
	Path string `json:"path"`
}

// Manifest is the parsed, schema-validated plugin manifest.
type Manifest struct {
	Contract         string       `json:"contract"`
	Version          int          `json:"version"`
	ID               string       `json:"id"`
	Kind             string       `json:"kind"`
	Mode             string       `json:"mode"`
	RedactionProfile string       `json:"redaction_profile"`
	Description      string       `json:"description"`
	Capabilities     []Capability `json:"capabilities"`
}

// Plugin is one validated manifest plus its embedded guest.
type Plugin struct {
	Host     string
	Manifest Manifest
	guest    []byte
}

// ErrUnknownPlugin is returned when an id is not in the reviewed allowlist.
var ErrUnknownPlugin = errors.New("unknown plugin")

// Load validates and returns every shipped plugin.
func Load() ([]Plugin, error) {
	plugins := make([]Plugin, 0, len(shipped))
	seen := map[string]bool{}
	for _, item := range shipped {
		plugin, err := loadOne(item)
		if err != nil {
			return nil, err
		}
		key := item.host + "/" + item.id
		if seen[key] {
			return nil, fmt.Errorf("duplicate plugin %s", key)
		}
		seen[key] = true
		plugins = append(plugins, plugin)
	}
	sort.Slice(plugins, func(i, j int) bool {
		if plugins[i].Host != plugins[j].Host {
			return plugins[i].Host < plugins[j].Host
		}
		return plugins[i].Manifest.ID < plugins[j].Manifest.ID
	})
	return plugins, nil
}

// Get returns the plugin with the given id.
func Get(id string) (Plugin, error) {
	plugins, err := Load()
	if err != nil {
		return Plugin{}, err
	}
	for _, plugin := range plugins {
		if plugin.Manifest.ID == id {
			return plugin, nil
		}
	}
	return Plugin{}, fmt.Errorf("%w: %s", ErrUnknownPlugin, id)
}

func loadOne(item entry) (Plugin, error) {
	want, ok := contracts[item.host]
	if !ok {
		return Plugin{}, fmt.Errorf("plugin %s: unknown host %q", item.id, item.host)
	}
	raw, err := content.ReadFile(item.manifest)
	if err != nil {
		return Plugin{}, fmt.Errorf("plugin %s: manifest unreadable", item.id)
	}
	var manifest Manifest
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&manifest); err != nil {
		return Plugin{}, fmt.Errorf("plugin %s: invalid manifest: %w", item.id, err)
	}
	if manifest.ID != item.id {
		return Plugin{}, fmt.Errorf("plugin %s: manifest id %q does not match", item.id, manifest.ID)
	}
	if manifest.Contract != want.contract || manifest.Kind != want.kind ||
		manifest.Mode != want.mode || manifest.RedactionProfile != want.profile {
		return Plugin{}, fmt.Errorf("plugin %s: manifest does not match the %s contract", item.id, item.host)
	}
	if manifest.Capabilities == nil {
		manifest.Capabilities = []Capability{}
	}
	for _, capability := range manifest.Capabilities {
		if !safeCapability(capability) {
			return Plugin{}, fmt.Errorf("plugin %s: capability path escapes home", item.id)
		}
	}
	if item.host == "cull" && len(manifest.Capabilities) != 0 {
		return Plugin{}, fmt.Errorf("plugin %s: a policy must not declare capabilities", item.id)
	}
	if err := validateSchema(item.host, raw); err != nil {
		return Plugin{}, fmt.Errorf("plugin %s: %w", item.id, err)
	}
	compressed, err := content.ReadFile(item.guest)
	if err != nil {
		return Plugin{}, fmt.Errorf("plugin %s: guest unreadable", item.id)
	}
	reader, err := gzip.NewReader(bytes.NewReader(compressed))
	if err != nil {
		return Plugin{}, fmt.Errorf("plugin %s: guest archive invalid", item.id)
	}
	guest, err := io.ReadAll(io.LimitReader(reader, 16<<20))
	_ = reader.Close()
	if err != nil {
		return Plugin{}, fmt.Errorf("plugin %s: guest archive invalid", item.id)
	}
	if len(guest) < 8 || !bytes.Equal(guest[:4], []byte{0x00, 0x61, 0x73, 0x6d}) {
		return Plugin{}, fmt.Errorf("plugin %s: guest is not a WebAssembly module", item.id)
	}
	return Plugin{Host: item.host, Manifest: manifest, guest: guest}, nil
}

func safeCapability(capability Capability) bool {
	if capability.Path == "~" {
		return true
	}
	if len(capability.Path) < 2 || capability.Path[:2] != "~/" {
		return false
	}
	relative := capability.Path[2:]
	if relative == "" {
		return true
	}
	return !path.IsAbs(relative) && path.Clean(relative) == relative &&
		!bytes.Contains([]byte(relative), []byte(".."))
}

// ManifestJSON returns the validated manifest as canonical JSON for inspection.
func (p Plugin) ManifestJSON() ([]byte, error) {
	return json.MarshalIndent(p.Manifest, "", "  ")
}
