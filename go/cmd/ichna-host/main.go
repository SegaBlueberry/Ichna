// Command ichna-host is the Go/Wazero runner for Ichna plugin manifests.
//
// It is a reference runner, not the Ichna core: it validates the published
// manifest contract, executes a reviewed WASM guest and returns decisions. It
// never opens the archive and never deletes a record.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"

	"github.com/SegaBlueberry/Ichna/go/host"
)

const version = "0.1.0"

func main() {
	if err := run(os.Args[1:], os.Stdout, os.Stderr); err != nil {
		fmt.Fprintf(os.Stderr, "ichna-host: %v\n", err)
		os.Exit(1)
	}
}

func run(args []string, stdout, stderr io.Writer) error {
	if len(args) == 0 {
		usage(stderr)
		return errors.New("missing command")
	}
	switch args[0] {
	case "list":
		return list(stdout)
	case "inspect":
		if len(args) != 2 {
			return errors.New("usage: ichna-host inspect ID")
		}
		return inspect(stdout, args[1])
	case "validate":
		return validate(stdout)
	case "plan":
		return plan(args[1:], stdout)
	case "version":
		fmt.Fprintf(stdout, "ichna-host %s\n", version)
		return nil
	case "help", "-h", "--help":
		usage(stdout)
		return nil
	default:
		usage(stderr)
		return fmt.Errorf("unknown command %q", args[0])
	}
}

func usage(writer io.Writer) {
	fmt.Fprintln(writer, `Usage: ichna-host COMMAND

Commands:
  list                 List reviewed plugins
  inspect ID           Print one manifest as JSON
  validate             Validate every shipped manifest
  plan [options]       Run the age policy over metadata records
  version              Print the runner version

plan options:
  --input FILE         JSON array of records, or - for stdin (default -)
  --retention-days N   Retention window in days (default 180)
  --now RFC3339        Override the policy clock
  --decisions          Include per-record decisions in the output
  --output FILE        Write the full result JSON to FILE`)
}

func list(stdout io.Writer) error {
	plugins, err := host.Load()
	if err != nil {
		return err
	}
	for _, plugin := range plugins {
		manifest := plugin.Manifest
		fmt.Fprintf(stdout, "%s\t%s\t%s/%s\t%s\n", manifest.ID, plugin.Host,
			manifest.Kind, manifest.Mode, manifest.Description)
	}
	return nil
}

func inspect(stdout io.Writer, id string) error {
	plugin, err := host.Get(id)
	if err != nil {
		return err
	}
	encoded, err := plugin.ManifestJSON()
	if err != nil {
		return err
	}
	_, err = fmt.Fprintln(stdout, string(encoded))
	return err
}

func validate(stdout io.Writer) error {
	plugins, err := host.Load()
	if err != nil {
		return err
	}
	fmt.Fprintf(stdout, "validated %d plugin manifest(s)\n", len(plugins))
	return nil
}

type summary struct {
	Policy    string          `json:"policy"`
	Records   int             `json:"records"`
	Keep      int             `json:"keep"`
	Drop      int             `json:"drop"`
	Reasons   map[string]int  `json:"reasons"`
	Error     string          `json:"error,omitempty"`
	Decisions []host.Decision `json:"decisions,omitempty"`
}

func plan(args []string, stdout io.Writer) error {
	flags := flag.NewFlagSet("plan", flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	input := flags.String("input", "-", "JSON array of metadata records")
	retention := flags.Int("retention-days", 180, "retention window in days")
	now := flags.String("now", "", "override the policy clock (RFC3339)")
	include := flags.Bool("decisions", false, "include per-record decisions")
	output := flags.String("output", "", "write the full result JSON to this file")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if *retention < 0 {
		return errors.New("retention days must be nonnegative")
	}
	if flags.NArg() != 0 {
		return errors.New("plan takes no positional arguments")
	}
	records, err := readRecords(*input)
	if err != nil {
		return err
	}
	plugin, err := host.Get("age")
	if err != nil {
		return err
	}
	result, err := plugin.Decide(context.Background(), records, host.Options{
		RetentionDays: retention,
		Now:           *now,
	})
	if err != nil {
		return err
	}
	report := summarize(plugin.Manifest.ID, records, result)
	if *include {
		report.Decisions = result.Decisions
	}
	encoded, err := json.MarshalIndent(report, "", "  ")
	if err != nil {
		return err
	}
	encoded = append(encoded, '\n')
	if *output != "" {
		if err := os.WriteFile(*output, encoded, 0o600); err != nil {
			return err
		}
	}
	_, err = stdout.Write(encoded)
	return err
}

func readRecords(path string) ([]host.Record, error) {
	var reader io.Reader = os.Stdin
	if path != "-" {
		file, err := os.Open(path)
		if err != nil {
			return nil, fmt.Errorf("input: %w", err)
		}
		defer file.Close()
		reader = file
	}
	var records []host.Record
	decoder := json.NewDecoder(io.LimitReader(reader, 32<<20))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&records); err != nil {
		return nil, fmt.Errorf("input must be a JSON array of metadata records: %w", err)
	}
	if records == nil {
		records = []host.Record{}
	}
	return records, nil
}

func summarize(policy string, records []host.Record, result host.Result) summary {
	report := summary{
		Policy:  policy,
		Records: len(records),
		Reasons: map[string]int{},
		Error:   result.Error,
	}
	for _, decision := range result.Decisions {
		report.Reasons[decision.Reason]++
		if decision.Decision == "drop" {
			report.Drop++
		} else {
			report.Keep++
		}
	}
	return report
}
