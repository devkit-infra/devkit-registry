//go:build ignore

// delivery prepares and deploys the optional GitLab delivery pipeline.
// Run from the service root:
//
//	go run ./scripts/delivery.go build
//	go run ./scripts/delivery.go prepare
//	go run ./scripts/delivery.go deploy
package main

import (
	"bytes"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const outDir = "output/delivery"

type jobSpec struct {
	Name           string `json:"name"`
	Schedule       string `json:"schedule"`
	TimeoutSeconds int    `json:"timeout_seconds"`
	Description    string `json:"description,omitempty"`
}

type release struct {
	Service     string `json:"service"`
	Environment string `json:"environment"`
	Commit      string `json:"commit"`
	PipelineID  int64  `json:"pipeline_id"`
	Image       string `json:"image"`
}

func main() {
	if len(os.Args) != 2 {
		fmt.Fprintln(os.Stderr, "usage: go run ./scripts/delivery.go build|prepare|deploy") //devkit:lint-ignore use-zlog -- standalone CI command output
		os.Exit(2)
	}
	var err error
	switch os.Args[1] {
	case "build":
		err = buildImage()
	case "prepare":
		err = prepare()
	case "deploy":
		err = deploy()
	default:
		err = fmt.Errorf("unknown command %q", os.Args[1])
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "delivery:", err) //devkit:lint-ignore use-zlog -- standalone CI command output
		os.Exit(1)
	}
}

func env(name, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(name)); v != "" {
		return v
	}
	return fallback
}

func required(name string) (string, error) {
	v := strings.TrimSpace(os.Getenv(name))
	if v == "" {
		return "", fmt.Errorf("%s is required", name)
	}
	return v, nil
}

func run(dir string, extra []string, name string, args ...string) error {
	cmd := exec.Command(name, args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), extra...)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if err := cmd.Run(); err != nil {
		return fmt.Errorf("%s: %w", name, err)
	}
	return nil
}

func output(dir string, extra []string, name string, args ...string) (string, error) {
	cmd := exec.Command(name, args...)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), extra...)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	b, err := cmd.Output()
	if err != nil {
		details := strings.TrimSpace(stderr.String())
		if name == "git" {
			details = strings.TrimSpace(details + "\n" + strings.TrimSpace(string(b)))
		}
		return "", fmt.Errorf("%s: %w: %s", name, err, details)
	}
	return string(b), nil
}

func readJSON(path string, v any) error {
	b, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	if err := dec.Decode(v); err != nil {
		return fmt.Errorf("%s: %w", path, err)
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		return fmt.Errorf("%s: trailing data", path)
	}
	return nil
}

func writeJSON(path string, v any) error {
	b, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(b, '\n'), 0o644)
}

var (
	dnsName    = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)
	digestRE   = regexp.MustCompile(`^sha256:[a-f0-9]{64}$`)
	repository = regexp.MustCompile(`^[a-z0-9][a-z0-9._:/-]*$`)
)

func serviceName() (string, error) {
	s, err := required("DELIVERY_SERVICE")
	if err != nil {
		return "", err
	}
	// Helm release names are at most 53 characters.
	if !dnsName.MatchString(s) || len(s) > 53 {
		return "", fmt.Errorf("invalid DELIVERY_SERVICE %q", s)
	}
	return s, nil
}

func imageRepository(service string) (string, error) {
	r := env("DELIVERY_IMAGE", "")
	if r == "" {
		base, err := required("CI_REGISTRY_IMAGE")
		if err != nil {
			return "", errors.New("set DELIVERY_IMAGE or enable the GitLab container registry")
		}
		r = base
	}
	if !repository.MatchString(r) || strings.Contains(r, "//") || strings.HasSuffix(r, "/") {
		return "", fmt.Errorf("invalid image repository %q (service %s)", r, service)
	}
	host, _, ok := strings.Cut(r, "/")
	if !ok || (!strings.ContainsAny(host, ".:") && host != "localhost") {
		return "", fmt.Errorf("image repository %q must include a registry host", r)
	}
	return r, nil
}

func imageTag() (string, error) {
	sha, err := required("CI_COMMIT_SHA")
	if err != nil {
		return "", err
	}
	pipeline, err := required("CI_PIPELINE_ID")
	if err != nil {
		return "", err
	}
	if !regexp.MustCompile(`^[a-f0-9]{40}([a-f0-9]{24})?$`).MatchString(sha) {
		return "", errors.New("invalid CI_COMMIT_SHA")
	}
	if _, err := strconv.ParseUint(pipeline, 10, 63); err != nil {
		return "", errors.New("invalid CI_PIPELINE_ID")
	}
	return sha + "-" + pipeline, nil
}

func buildImage() error {
	service, err := serviceName()
	if err != nil {
		return err
	}
	repo, err := imageRepository(service)
	if err != nil {
		return err
	}
	tag, err := imageTag()
	if err != nil {
		return err
	}
	tmp, err := os.MkdirTemp("", "delivery-build-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)

	host, _, _ := strings.Cut(repo, "/")
	user := env("DELIVERY_REGISTRY_USER", os.Getenv("CI_REGISTRY_USER"))
	pass := env("DELIVERY_REGISTRY_PASSWORD", os.Getenv("CI_REGISTRY_PASSWORD"))
	if user == "" || pass == "" {
		return errors.New("container registry credentials are required")
	}
	if env("DELIVERY_REGISTRY_USER", "") == "" && host != os.Getenv("CI_REGISTRY") {
		return errors.New("DELIVERY_REGISTRY_USER and DELIVERY_REGISTRY_PASSWORD are required for another registry")
	}
	dockerDir := filepath.Join(tmp, "docker")
	if err := os.MkdirAll(dockerDir, 0o700); err != nil {
		return err
	}
	auth := base64.StdEncoding.EncodeToString([]byte(user + ":" + pass))
	if err := writeJSON(filepath.Join(dockerDir, "config.json"), map[string]any{
		"auths": map[string]any{host: map[string]string{"auth": auth}},
	}); err != nil {
		return err
	}
	if err := os.Chmod(filepath.Join(dockerDir, "config.json"), 0o600); err != nil {
		return err
	}

	if err := os.MkdirAll(outDir, 0o755); err != nil {
		return err
	}
	metadata := filepath.Join(outDir, "buildkit-metadata.json")
	_ = os.Remove(metadata)

	args := []string{}
	command := "buildctl-daemonless.sh"
	if addr := os.Getenv("BUILDKIT_HOST"); addr != "" {
		command = "buildctl"
		args = append(args, "--addr", addr)
	}
	args = append(args,
		"build",
		"--frontend", "dockerfile.v0",
		"--local", "context=.",
		"--local", "dockerfile=.",
		"--opt", "build-arg:BINARY_FROM=build",
		"--opt", "build-arg:GOPRIVATE="+os.Getenv("GOPRIVATE"),
		"--output", "type=image,name="+repo+":"+tag+",push=true",
		"--metadata-file", metadata,
		"--progress", "plain",
	)
	if token := os.Getenv("CI_JOB_TOKEN"); token != "" {
		server, err := required("CI_SERVER_HOST")
		if err != nil {
			return err
		}
		netrc := filepath.Join(tmp, "netrc")
		content := fmt.Sprintf("machine %s login gitlab-ci-token password %s\n", server, token)
		if err := os.WriteFile(netrc, []byte(content), 0o600); err != nil {
			return err
		}
		args = append(args, "--secret", "id=netrc,src="+netrc)
	}
	if platform := os.Getenv("DELIVERY_PLATFORM"); platform != "" {
		args = append(args, "--opt", "platform="+platform)
	}
	if err := run("", []string{"DOCKER_CONFIG=" + dockerDir}, command, args...); err != nil {
		return err
	}
	var meta map[string]any
	if err := readJSON(metadata, &meta); err != nil {
		return err
	}
	digest, _ := meta["containerimage.digest"].(string)
	if !digestRE.MatchString(digest) {
		return errors.New("BuildKit did not return a valid image digest")
	}
	return writeJSON(filepath.Join(outDir, "image.json"), map[string]string{
		"repository": repo,
		"tag":        tag,
		"digest":     digest,
	})
}

func parseJobs(path string) ([]jobSpec, error) {
	var raw map[string]json.RawMessage
	if err := readJSON(path, &raw); err != nil {
		return nil, err
	}
	b, ok := raw["jobs"]
	if !ok || bytes.Equal(bytes.TrimSpace(b), []byte("null")) {
		return nil, fmt.Errorf("%s: jobs array is missing", path)
	}
	var jobs []jobSpec
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&jobs); err != nil {
		return nil, fmt.Errorf("%s: %w", path, err)
	}
	seen := map[string]bool{}
	for _, j := range jobs {
		if !dnsName.MatchString(j.Name) {
			return nil, fmt.Errorf("invalid job name %q", j.Name)
		}
		if seen[j.Name] {
			return nil, fmt.Errorf("duplicate job %q", j.Name)
		}
		seen[j.Name] = true
		if len(strings.Fields(j.Schedule)) != 5 {
			return nil, fmt.Errorf("job %s: schedule must have five fields", j.Name)
		}
		if j.TimeoutSeconds <= 0 {
			return nil, fmt.Errorf("job %s: timeout_seconds must be positive", j.Name)
		}
	}
	if jobs == nil {
		jobs = []jobSpec{}
	}
	return jobs, nil
}

func copyTree(src, dst string) error {
	return filepath.WalkDir(src, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(src, path)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		if !d.Type().IsRegular() {
			return fmt.Errorf("%s is not a regular file", path)
		}
		b, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		return os.WriteFile(target, b, 0o644)
	})
}

func migrationEnabled() (bool, error) {
	switch mode := env("DELIVERY_MIGRATE", "auto"); mode {
	case "true":
		return true, nil
	case "false":
		return false, nil
	case "auto":
		files, err := filepath.Glob("migrations/*.up.sql")
		return len(files) > 0, err
	default:
		return false, fmt.Errorf("DELIVERY_MIGRATE must be auto, true or false, got %q", mode)
	}
}

func deployMode() (string, error) {
	mode := env("DELIVERY_MODE", "argocd")
	if mode != "argocd" && mode != "helm" {
		return "", fmt.Errorf("DELIVERY_MODE must be argocd or helm, got %q", mode)
	}
	return mode, nil
}

func helmArgs(chart string) []string {
	return []string{
		chart,
		"-f", filepath.Join(chart, "values.yaml"),
		"-f", filepath.Join(chart, "values-environment.yaml"),
		"-f", filepath.Join(chart, "values-release.yaml"),
	}
}

func prepare() error {
	service, err := serviceName()
	if err != nil {
		return err
	}
	environment := env("DELIVERY_ENV", "prod")
	if environment != "dev" && environment != "uat" && environment != "prod" {
		return fmt.Errorf("DELIVERY_ENV must be dev, uat or prod, got %q", environment)
	}
	mode, err := deployMode()
	if err != nil {
		return err
	}
	jobs, err := parseJobs(filepath.Join(outDir, "jobs.json"))
	if err != nil {
		return err
	}
	var image map[string]string
	if err := readJSON(filepath.Join(outDir, "image.json"), &image); err != nil {
		return err
	}
	if !repository.MatchString(image["repository"]) || !digestRE.MatchString(image["digest"]) || image["tag"] == "" {
		return errors.New("invalid image metadata")
	}
	migrate, err := migrationEnabled()
	if err != nil {
		return err
	}
	pipeline, err := strconv.ParseInt(os.Getenv("CI_PIPELINE_ID"), 10, 64)
	if err != nil || pipeline <= 0 {
		return errors.New("invalid CI_PIPELINE_ID")
	}
	commit, err := required("CI_COMMIT_SHA")
	if err != nil {
		return err
	}

	chart := filepath.Join(outDir, "chart")
	if err := os.RemoveAll(chart); err != nil {
		return err
	}
	if err := copyTree("deploy/helm", chart); err != nil {
		return err
	}
	overrides, err := os.ReadFile(filepath.Join("deploy", "environments", environment+".yaml"))
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(chart, "values-environment.yaml"), overrides, 0o644); err != nil {
		return err
	}
	values := map[string]any{
		"environment": environment,
		"deployMode":  mode,
		"image": map[string]any{
			"repository": image["repository"],
			"tag":        image["tag"],
			"digest":     image["digest"],
		},
		"jobs":      jobs,
		"migration": map[string]any{"enabled": migrate},
	}
	if err := writeJSON(filepath.Join(chart, "values-release.yaml"), values); err != nil {
		return err
	}
	rel := release{
		Service:     service,
		Environment: environment,
		Commit:      commit,
		PipelineID:  pipeline,
		Image:       image["repository"] + "@" + image["digest"],
	}
	if err := writeJSON(filepath.Join(chart, "delivery.json"), rel); err != nil {
		return err
	}

	lint := append([]string{"lint"}, helmArgs(chart)...)
	if err := run("", nil, "helm", lint...); err != nil {
		return err
	}
	namespace := env("DELIVERY_NAMESPACE", service+"-"+environment)
	args := append([]string{"template", service}, helmArgs(chart)...)
	args = append(args, "--namespace", namespace)
	manifests, err := output("", nil, "helm", args...)
	if err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(outDir, "kubernetes.yaml"), []byte(manifests), 0o644); err != nil {
		return err
	}
	cron := ""
	if len(jobs) > 0 {
		args = append(args, "--show-only", "templates/cronjobs.yaml")
		cron, err = output("", nil, "helm", args...)
		if err != nil {
			return err
		}
	}
	return os.WriteFile(filepath.Join(outDir, "cronjobs.yaml"), []byte(cron), 0o644)
}

func deploy() error {
	service, err := serviceName()
	if err != nil {
		return err
	}
	chart := filepath.Join(outDir, "chart")
	var rel release
	if err := readJSON(filepath.Join(chart, "delivery.json"), &rel); err != nil {
		return err
	}
	if rel.Service != service || rel.Commit != os.Getenv("CI_COMMIT_SHA") ||
		rel.Environment != env("DELIVERY_ENV", "prod") ||
		strconv.FormatInt(rel.PipelineID, 10) != os.Getenv("CI_PIPELINE_ID") {
		return errors.New("deployment artifacts do not belong to this pipeline")
	}
	var values struct {
		DeployMode string `json:"deployMode"`
	}
	if err := readJSON(filepath.Join(chart, "values-release.yaml"), &values); err != nil {
		return err
	}
	mode, err := deployMode()
	if err != nil {
		return err
	}
	if values.DeployMode != mode {
		return errors.New("DELIVERY_MODE differs from the prepared chart")
	}
	namespace := env("DELIVERY_NAMESPACE", service+"-"+rel.Environment)
	if !dnsName.MatchString(namespace) {
		return fmt.Errorf("invalid DELIVERY_NAMESPACE %q", namespace)
	}
	if mode == "helm" {
		if _, err := required("KUBECONFIG"); err != nil {
			return err
		}
		args := append([]string{"upgrade", "--install", service}, helmArgs(chart)...)
		args = append(args, "--namespace", namespace, "--wait", "--wait-for-jobs", "--timeout", "45m")
		return run("", nil, "helm", args...)
	}
	return deployArgo(chart, rel, namespace)
}

func httpsURL(name, value string) (*url.URL, error) {
	u, err := url.Parse(value)
	if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return nil, fmt.Errorf("%s must be an HTTPS URL without credentials, query or fragment", name)
	}
	return u, nil
}

func gitopsPath(rel release) (string, error) {
	p := env("DELIVERY_GITOPS_PATH", rel.Service+"/"+rel.Environment)
	if filepath.IsAbs(p) || strings.Contains(p, "\\") || filepath.ToSlash(filepath.Clean(p)) != p {
		return "", fmt.Errorf("invalid DELIVERY_GITOPS_PATH %q", p)
	}
	for _, part := range strings.Split(p, "/") {
		if part == "" || part == "." || part == ".." || part == ".git" {
			return "", fmt.Errorf("invalid DELIVERY_GITOPS_PATH %q", p)
		}
	}
	return p, nil
}

func checkNoSymlinks(root, rel string) error {
	current := root
	for _, part := range strings.Split(rel, "/") {
		current = filepath.Join(current, part)
		info, err := os.Lstat(current)
		if os.IsNotExist(err) {
			return nil
		}
		if err != nil {
			return err
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("deployment path %s contains a symbolic link", rel)
		}
	}
	return nil
}

func deployArgo(chart string, rel release, namespace string) error {
	repo, err := required("DELIVERY_GITOPS_REPO")
	if err != nil {
		return err
	}
	if _, err := httpsURL("DELIVERY_GITOPS_REPO", repo); err != nil {
		return err
	}
	if _, err := required("DELIVERY_GITOPS_TOKEN"); err != nil {
		return err
	}
	argo, err := newArgo(rel)
	if err != nil {
		return err
	}
	path, err := gitopsPath(rel)
	if err != nil {
		return err
	}
	branch := env("DELIVERY_GITOPS_BRANCH", "main")
	if strings.HasPrefix(branch, "-") {
		return errors.New("invalid DELIVERY_GITOPS_BRANCH")
	}

	// Check the target application before changing the deployment repository.
	app, err := argo.get(false)
	if err != nil {
		return err
	}
	if err := checkApplication(app, repo, branch, path, namespace); err != nil {
		return err
	}

	tmp, err := os.MkdirTemp("", "delivery-gitops-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(tmp)
	askpass := filepath.Join(tmp, "askpass")
	script := `#!/bin/sh
case "$1" in
  *Username*) printf '%s\n' "${DELIVERY_GITOPS_USER:-oauth2}" ;;
  *) printf '%s\n' "$DELIVERY_GITOPS_TOKEN" ;;
esac
`
	if err := os.WriteFile(askpass, []byte(script), 0o700); err != nil {
		return err
	}
	gitEnv := []string{"GIT_ASKPASS=" + askpass, "GIT_TERMINAL_PROMPT=0"}
	work := filepath.Join(tmp, "repo")
	git := func(dir string, args ...string) (string, error) {
		return output(dir, gitEnv, "git", append([]string{"-c", "credential.helper="}, args...)...)
	}
	if _, err := git("", "clone", "--depth", "1", "--branch", branch, "--", repo, work); err != nil {
		return err
	}
	if err := checkNoSymlinks(work, path); err != nil {
		return err
	}
	dest := filepath.Join(work, filepath.FromSlash(path))
	previous := filepath.Join(dest, "delivery.json")
	if info, err := os.Lstat(previous); err == nil {
		if !info.Mode().IsRegular() {
			return errors.New("previous delivery.json is not a regular file")
		}
		var old release
		if err := readJSON(previous, &old); err != nil {
			return err
		}
		if old.Service != rel.Service || old.Environment != rel.Environment {
			return errors.New("deployment path belongs to another service or environment")
		}
		if old.PipelineID > rel.PipelineID && env("DELIVERY_ALLOW_OLDER", "false") != "true" {
			return fmt.Errorf("pipeline %d is older than deployed pipeline %d; set DELIVERY_ALLOW_OLDER=true for a rollback", rel.PipelineID, old.PipelineID)
		}
	} else if !os.IsNotExist(err) {
		return err
	} else if entries, err := os.ReadDir(dest); err == nil && len(entries) > 0 {
		return errors.New("deployment path already contains files not managed by this pipeline")
	}

	if err := os.RemoveAll(dest); err != nil {
		return err
	}
	absChart, err := filepath.Abs(chart)
	if err != nil {
		return err
	}
	if err := copyTree(absChart, dest); err != nil {
		return err
	}
	if _, err := git(work, "add", "-A", "--", path); err != nil {
		return err
	}
	status, err := git(work, "status", "--porcelain", "--", path)
	if err != nil {
		return err
	}
	if strings.TrimSpace(status) != "" {
		message := fmt.Sprintf("deploy %s %s to %s", rel.Service, rel.Commit, rel.Environment)
		if _, err := git(work, "-c", "user.name=devkit delivery", "-c", "user.email=devkit-delivery@localhost", "commit", "-m", message); err != nil {
			return err
		}
		// A concurrent push fails this deployment instead of overwriting another change.
		if _, err := git(work, "push", "origin", "HEAD:refs/heads/"+branch); err != nil {
			return err
		}
	}
	revision, err := git(work, "rev-parse", "HEAD")
	if err != nil {
		return err
	}
	return argo.syncAndWait(strings.TrimSpace(revision))
}

type argoApp struct {
	Spec struct {
		Source struct {
			RepoURL        string `json:"repoURL"`
			TargetRevision string `json:"targetRevision"`
			Path           string `json:"path"`
			Helm           struct {
				ValueFiles []string `json:"valueFiles"`
			} `json:"helm"`
		} `json:"source"`
		Destination struct {
			Namespace string `json:"namespace"`
		} `json:"destination"`
	} `json:"spec"`
	Status struct {
		Sync struct {
			Status   string `json:"status"`
			Revision string `json:"revision"`
		} `json:"sync"`
		Health struct {
			Status string `json:"status"`
		} `json:"health"`
		OperationState *struct {
			Phase     string `json:"phase"`
			Message   string `json:"message"`
			StartedAt string `json:"startedAt"`
			Operation struct {
				Info []argoInfo `json:"info"`
				Sync struct {
					Revision string `json:"revision"`
				} `json:"sync"`
			} `json:"operation"`
			SyncResult struct {
				Revision string `json:"revision"`
			} `json:"syncResult"`
		} `json:"operationState"`
	} `json:"status"`
}

type argoInfo struct {
	Name  string `json:"name"`
	Value string `json:"value"`
}

type argoClient struct {
	base    string
	app     string
	query   url.Values
	token   string
	client  *http.Client
	timeout time.Duration
	poll    time.Duration
}

func newArgo(rel release) (*argoClient, error) {
	base, err := required("ARGOCD_SERVER")
	if err != nil {
		return nil, err
	}
	if _, err := httpsURL("ARGOCD_SERVER", base); err != nil {
		return nil, err
	}
	token, err := required("ARGOCD_AUTH_TOKEN")
	if err != nil {
		return nil, err
	}
	app := env("ARGOCD_APP", rel.Service+"-"+rel.Environment)
	if !dnsName.MatchString(app) {
		return nil, fmt.Errorf("invalid ARGOCD_APP %q", app)
	}
	timeout, err := time.ParseDuration(env("DELIVERY_TIMEOUT", "45m"))
	if err != nil || timeout <= 0 {
		return nil, errors.New("invalid DELIVERY_TIMEOUT")
	}
	poll, err := time.ParseDuration(env("DELIVERY_POLL_INTERVAL", "5s"))
	if err != nil || poll <= 0 {
		return nil, errors.New("invalid DELIVERY_POLL_INTERVAL")
	}
	q := url.Values{}
	if ns := os.Getenv("ARGOCD_APP_NAMESPACE"); ns != "" {
		q.Set("appNamespace", ns)
	}
	if p := os.Getenv("ARGOCD_PROJECT"); p != "" {
		q.Set("project", p)
	}
	var transport http.RoundTripper
	if caFile := os.Getenv("ARGOCD_CA_FILE"); caFile != "" {
		pem, err := os.ReadFile(caFile)
		if err != nil {
			return nil, fmt.Errorf("ARGOCD_CA_FILE: %w", err)
		}
		pool, err := x509.SystemCertPool()
		if err != nil {
			pool = x509.NewCertPool()
		}
		if !pool.AppendCertsFromPEM(pem) {
			return nil, errors.New("ARGOCD_CA_FILE contains no certificates")
		}
		t := http.DefaultTransport.(*http.Transport).Clone() //devkit:lint-ignore no-direct-middleware -- CI calls the Argo CD API
		t.TLSClientConfig = &tls.Config{RootCAs: pool, MinVersion: tls.VersionTLS12}
		transport = t
	}
	return &argoClient{
		base:  strings.TrimRight(base, "/"),
		app:   app,
		query: q,
		token: token,
		client: &http.Client{ //devkit:lint-ignore no-direct-middleware -- CI calls the Argo CD API
			Transport: transport,
			Timeout:   30 * time.Second,
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		timeout: timeout,
		poll:    poll,
	}, nil
}

func (a *argoClient) request(method, suffix string, refresh bool, body any) (*argoApp, error) {
	q := url.Values{}
	for k, v := range a.query {
		q[k] = append([]string(nil), v...)
	}
	if refresh {
		q.Set("refresh", "normal")
	}
	var data io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, err
		}
		data = bytes.NewReader(b)
	}
	u := a.base + "/api/v1/applications/" + url.PathEscape(a.app) + suffix
	if len(q) > 0 {
		u += "?" + q.Encode()
	}
	req, err := http.NewRequest(method, u, data) //devkit:lint-ignore no-direct-middleware -- CI calls the Argo CD API
	if err != nil {
		return nil, err
	}
	req.Header.Set("Authorization", "Bearer "+a.token)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := a.client.Do(req) //devkit:lint-ignore no-direct-middleware -- CI calls the Argo CD API
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil, &httpError{status: resp.StatusCode, message: strings.TrimSpace(string(b[:min(len(b), 1000)]))}
	}
	var app argoApp
	if err := json.Unmarshal(b, &app); err != nil {
		return nil, fmt.Errorf("Argo CD response: %w", err)
	}
	return &app, nil
}

type httpError struct {
	status  int
	message string
}

func (e *httpError) Error() string {
	return fmt.Sprintf("Argo CD returned HTTP %d: %s", e.status, e.message)
}

func (a *argoClient) get(refresh bool) (*argoApp, error) {
	return a.request(http.MethodGet, "", refresh, nil)
}

func sameRepo(a, b string) bool {
	norm := func(s string) string {
		return strings.TrimSuffix(strings.TrimRight(s, "/"), ".git")
	}
	return norm(a) == norm(b)
}

func checkApplication(app *argoApp, repo, branch, path, namespace string) error {
	src := app.Spec.Source
	if !sameRepo(src.RepoURL, repo) || src.Path != path || src.TargetRevision != branch {
		return errors.New("Argo CD application source does not match the deployment repository, branch and path")
	}
	if app.Spec.Destination.Namespace != namespace {
		return errors.New("Argo CD application destination does not match DELIVERY_NAMESPACE")
	}
	want := []string{"values.yaml", "values-environment.yaml", "values-release.yaml"}
	if strings.Join(src.Helm.ValueFiles, "\n") != strings.Join(want, "\n") {
		return errors.New("Argo CD application must use values.yaml, values-environment.yaml and values-release.yaml, in that order")
	}
	return nil
}

func operationRunning(app *argoApp) bool {
	op := app.Status.OperationState
	return op != nil && (op.Phase == "Running" || op.Phase == "Terminating")
}

func operationFingerprint(app *argoApp) string {
	if app.Status.OperationState == nil {
		return ""
	}
	b, _ := json.Marshal(app.Status.OperationState)
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func (a *argoClient) syncAndWait(revision string) error {
	deadline := time.Now().Add(a.timeout)
	marker := fmt.Sprintf("%d", time.Now().UnixNano())
	requested := false
	previous := ""

	for time.Now().Before(deadline) {
		app, err := a.get(!requested)
		if err != nil {
			return err
		}
		op := app.Status.OperationState

		if !requested {
			if operationRunning(app) {
				time.Sleep(a.poll)
				continue
			}
			previous = operationFingerprint(app)
			body := map[string]any{
				"name":     a.app,
				"revision": revision,
				"prune":    true,
				"info":     []argoInfo{{Name: "devkit-delivery", Value: marker}},
			}
			if ns := a.query.Get("appNamespace"); ns != "" {
				body["appNamespace"] = ns
			}
			if p := a.query.Get("project"); p != "" {
				body["project"] = p
			}
			if _, err := a.request(http.MethodPost, "/sync", false, body); err != nil {
				// An automated sync may have started between the read and the request.
				current, getErr := a.get(false)
				if getErr == nil && operationRunning(current) {
					time.Sleep(a.poll)
					continue
				}
				return err
			}
			requested = true
			time.Sleep(a.poll)
			continue
		}

		if op != nil && operationFingerprint(app) != previous {
			opRevision := op.SyncResult.Revision
			if opRevision == "" {
				opRevision = op.Operation.Sync.Revision
			}
			if opRevision == revision {
				switch op.Phase {
				case "Failed", "Error":
					return fmt.Errorf("Argo CD sync %s: %s", op.Phase, op.Message)
				case "Succeeded":
					if app.Status.Sync.Status == "Synced" && app.Status.Sync.Revision == revision &&
						app.Status.Health.Status == "Healthy" {
						fmt.Println("Argo CD deployed and verified revision", revision) //devkit:lint-ignore use-zlog -- standalone CI command output
						return nil
					}
				}
			} else if opRevision != "" && !operationRunning(app) {
				return fmt.Errorf("Argo CD synchronized another revision %s instead of %s", opRevision, revision)
			}
		}
		time.Sleep(a.poll)
	}
	return fmt.Errorf("timed out waiting for Argo CD to deploy and verify revision %s", revision)
}
