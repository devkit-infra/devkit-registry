//go:build ignore

// check-local-replace fails when a committed go.mod replaces a module with a
// local path. Run it from the service root:
//
//	go run ./scripts/check-local-replace.go
//
// Local development uses the project's go.work; CI and container builds fetch
// published module versions.
package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strings"
)

type module struct {
	Path    string
	Version string
}

func git(args ...string) ([]byte, error) {
	cmd := exec.Command("git", args...)
	cmd.Stderr = os.Stderr
	return cmd.Output()
}

func fail(format string, args ...any) {
	fmt.Fprintf(os.Stderr, "check-local-replace: "+format+"\n", args...) //devkit:lint-ignore use-zlog -- standalone CI command output
	os.Exit(1)
}

func main() {
	list, err := git("ls-tree", "-r", "-z", "--name-only", "HEAD")
	if err != nil {
		fail("cannot list committed files: %v", err)
	}
	tmp, err := os.MkdirTemp("", "check-local-replace-")
	if err != nil {
		fail("%v", err)
	}
	defer os.RemoveAll(tmp)

	status := 0
	found := false
	for _, raw := range bytes.Split(list, []byte{0}) {
		name := string(raw)
		if name == "" || path.Base(name) != "go.mod" {
			continue
		}
		if name == "go.mod" {
			found = true
		}
		content, err := git("show", "HEAD:"+name)
		if err != nil {
			fmt.Fprintf(os.Stderr, "check-local-replace: cannot read committed %s: %v\n", name, err) //devkit:lint-ignore use-zlog -- standalone CI command output
			status = 1
			continue
		}
		file := filepath.Join(tmp, "go.mod")
		if err := os.WriteFile(file, content, 0o600); err != nil {
			fmt.Fprintln(os.Stderr, "check-local-replace:", err) //devkit:lint-ignore use-zlog -- standalone CI command output
			status = 1
			continue
		}
		cmd := exec.Command("go", "mod", "edit", "-json", file)
		cmd.Dir = tmp
		cmd.Env = append(os.Environ(), "GOWORK=off", "GOFLAGS=", "GOTOOLCHAIN=local")
		cmd.Stderr = os.Stderr
		out, err := cmd.Output()
		if err != nil {
			fmt.Fprintf(os.Stderr, "check-local-replace: cannot parse committed %s: %v\n", name, err) //devkit:lint-ignore use-zlog -- standalone CI command output
			status = 1
			continue
		}
		var parsed struct {
			Replace []struct {
				Old module
				New module
			}
		}
		if err := json.Unmarshal(out, &parsed); err != nil {
			fmt.Fprintf(os.Stderr, "check-local-replace: cannot parse %s: %v\n", name, err) //devkit:lint-ignore use-zlog -- standalone CI command output
			status = 1
			continue
		}
		for _, r := range parsed.Replace {
			p := r.New.Path
			// A replacement without a version is a local directory, whether
			// relative or absolute.
			if r.New.Version == "" || strings.HasPrefix(p, "./") || strings.HasPrefix(p, "../") ||
				strings.HasPrefix(p, "/") || strings.HasPrefix(p, `.\`) || strings.HasPrefix(p, `..\`) {
				fmt.Fprintf(os.Stderr, "%s: local replace %s => %s is not allowed in a commit\n", name, r.Old.Path, p) //devkit:lint-ignore use-zlog -- standalone CI command output
				status = 1
			}
		}
	}
	if !found {
		fmt.Fprintln(os.Stderr, "check-local-replace: no committed go.mod at the service root") //devkit:lint-ignore use-zlog -- standalone CI command output
		status = 1
	}
	if status != 0 {
		fmt.Fprintln(os.Stderr, "Publish the shared library with a version tag and require that version in go.mod; use the project's go.work for local development.") //devkit:lint-ignore use-zlog -- standalone CI command output
	}
	os.RemoveAll(tmp)
	os.Exit(status)
}
